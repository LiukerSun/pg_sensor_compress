/* Transparent scalar aggregates on the two arms of a 1.4 archive view.
 *
 * Keep the rewritten view, its relation locks, permissions and snapshot.
 * Full blocks emit a single placeholder row plus partial aggregates. Other
 * blocks still run the original decoder. No SPI or catalog DDL in planning.
 */
#include "postgres.h"
#include "fmgr.h"

#include "access/stratnum.h"
#include "catalog/dependency.h"
#include "catalog/namespace.h"
#include "catalog/pg_class.h"
#include "catalog/pg_collation_d.h"
#include "access/htup_details.h"
#include "catalog/pg_proc.h"
#include "commands/extension.h"
#include "nodes/makefuncs.h"
#include "nodes/nodeFuncs.h"
#include "optimizer/planner.h"
#include "parser/parse_coerce.h"
#include "parser/parsetree.h"
#include "utils/builtins.h"
#include "utils/fmgroids.h"
#include "utils/guc.h"
#include "utils/lsyscache.h"
#include "utils/typcache.h"

static planner_hook_type previous_planner;
static bool enable_archive_stats = true;

typedef struct
{
    RangeTblEntry *view;
    Query *set;
    SetOperationStmt *op;
    Query *hot;
    Query *cold;
    FuncExpr *unnest;
    FuncExpr *read;
    Var *stats;
    Var *nrows;
    Var *lo;
    Var *hi;
    Oid rowrel;
    int time_att;
    Node *whole;
    Bitmapset *needed;
} Archive;

enum Field { NVALUES, LOW, HIGH, TOTAL };

static bool
simple_select(Query *q)
{
    return q->commandType == CMD_SELECT && !q->hasSubLinks &&
        !q->hasWindowFuncs && !q->hasTargetSRFs && !q->hasRowSecurity &&
        !q->groupClause && !q->groupingSets && !q->havingQual &&
        !q->distinctClause && !q->sortClause && !q->cteList &&
        !q->limitOffset && !q->limitCount && !q->rowMarks;
}

/* Only the view shape emitted by configure_archive can supply block facts.
 * In particular, never replace an arbitrary function or a filtered join. */
static bool
match_archive(Query *q, Archive *a)
{
    RangeTblEntry *left, *right, *blocks, *rows;
    RangeTblFunction *rtf;
    JoinExpr *join;
    FuncExpr *read;
    Const *time;
    Oid ext;
    int i;
    ListCell *cell;

    if (!q->hasAggs || !simple_select(q) || q->setOperations ||
        list_length(q->rtable) != 1 || list_length(q->jointree->fromlist) != 1 ||
        !IsA(linitial(q->jointree->fromlist), RangeTblRef))
        return false;
    a->view = linitial_node(RangeTblEntry, q->rtable);
    if (a->view->rtekind != RTE_SUBQUERY || a->view->relkind != RELKIND_VIEW ||
        a->view->security_barrier || a->view->securityQuals)
        return false;
    a->set = a->view->subquery;
    if (!simple_select(a->set) || !a->set->setOperations || !IsA(a->set->setOperations, SetOperationStmt)
        || list_length(a->set->rtable) != 2)
        return false;
    a->op = (SetOperationStmt *) a->set->setOperations;
    if (a->op->op != SETOP_UNION || !a->op->all ||
        !IsA(a->op->larg, RangeTblRef) || !IsA(a->op->rarg, RangeTblRef) ||
        ((RangeTblRef *) a->op->larg)->rtindex != 1 ||
        ((RangeTblRef *) a->op->rarg)->rtindex != 2)
        return false;
    left = rt_fetch(1, a->set->rtable);
    right = rt_fetch(2, a->set->rtable);
    if (left->rtekind != RTE_SUBQUERY || right->rtekind != RTE_SUBQUERY)
        return false;
    a->hot = left->subquery;
    a->cold = right->subquery;
    if (!simple_select(a->hot) || !simple_select(a->cold) ||
        a->hot->hasAggs || a->cold->hasAggs ||
        a->hot->setOperations || a->cold->setOperations ||
        list_length(a->hot->rtable) != 1 || list_length(a->cold->rtable) != 3 ||
        a->hot->jointree->quals || a->cold->jointree->quals ||
        list_length(a->cold->jointree->fromlist) != 1 ||
        !IsA(linitial(a->cold->jointree->fromlist), JoinExpr))
        return false;
    join = linitial_node(JoinExpr, a->cold->jointree->fromlist);
    if (join->jointype != JOIN_INNER || join->quals ||
        !IsA(join->larg, RangeTblRef) || !IsA(join->rarg, RangeTblRef) ||
        ((RangeTblRef *) join->larg)->rtindex != 1 ||
        ((RangeTblRef *) join->rarg)->rtindex != 2)
        return false;
    blocks = rt_fetch(1, a->cold->rtable);
    rows = rt_fetch(2, a->cold->rtable);
    if (blocks->rtekind != RTE_RELATION || blocks->tablesample ||
        blocks->securityQuals || rows->rtekind != RTE_FUNCTION ||
        rows->funcordinality || list_length(rows->functions) != 1)
        return false;
    rtf = linitial_node(RangeTblFunction, rows->functions);
    if (!IsA(rtf->funcexpr, FuncExpr))
        return false;
    a->unnest = (FuncExpr *) rtf->funcexpr;
    if (a->unnest->funcid != F_UNNEST_ANYARRAY ||
        !IsA(linitial(a->unnest->args), FuncExpr))
        return false;
    read = (FuncExpr *) linitial(a->unnest->args);
    if (list_length(read->args) != 7 ||
        get_func_namespace(read->funcid) != get_namespace_oid("sensor_compress", true) ||
        strcmp(get_func_name(read->funcid), "_archive_read") != 0)
        return false;
    ext = get_extension_oid("sensor_compress", true);
    if (!OidIsValid(ext) || getExtensionOfObject(ProcedureRelationId, read->funcid) != ext)
        return false;
    /* The archive table has the same layout for new and upgraded archives. */
    for (i = 0; i < 6; ++i)
    {
        static const int attrs[] = {7, 0, 8, 6, 4, 5};
        Node *arg = list_nth(read->args, i);

        if (i == 1)
            continue;
        if (!IsA(arg, Var) || ((Var *) arg)->varno != 1 ||
            ((Var *) arg)->varattno != attrs[i] || ((Var *) arg)->varlevelsup != 0)
            return false;
    }
    if (!IsA(list_nth(read->args, 6), Const))
        return false;
    time = (Const *) list_nth(read->args, 6);
    if (time->consttype != INT4OID || time->constisnull)
        return false;
    a->read = read;
    a->stats = list_nth(read->args, 2);
    a->nrows = list_nth(read->args, 3);
    a->lo = list_nth(read->args, 4);
    a->hi = list_nth(read->args, 5);
    a->time_att = DatumGetInt32(time->constvalue);
    a->rowrel = get_typ_typrelid(get_element_type(read->funcresulttype));
    if (!OidIsValid(a->rowrel) || a->time_att < 1 ||
        a->time_att > list_length(a->cold->targetList))
        return false;
    i = 0;
    foreach(cell, a->cold->targetList)
    {
        TargetEntry *te = lfirst_node(TargetEntry, cell);
        Var *v = (Var *) te->expr;

        ++i;
        if (!IsA(v, Var) || v->varno != 2 || v->varattno != i ||
            v->varlevelsup || te->resjunk ||
            (i == a->time_att && v->vartype != a->lo->vartype))
            return false;
    }
    return i == list_length(a->hot->targetList) && i == list_length(a->set->targetList);
}

static Expr *
call2(Oid f, Oid type, Expr *x, Expr *y)
{
    return (Expr *) makeFuncExpr(f, type, list_make2(x, y), InvalidOid,
                                 InvalidOid, COERCE_EXPLICIT_CALL);
}

static Expr *
int4_const(int32 n)
{
    return (Expr *) makeConst(INT4OID, -1, InvalidOid, sizeof(int32),
                              Int32GetDatum(n), false, true);
}

static Expr *
choose(Node *condition, Expr *yes, Expr *no)
{
    CaseExpr *c = makeNode(CaseExpr);
    CaseWhen *w = makeNode(CaseWhen);

    Assert(exprType((Node *) yes) == exprType((Node *) no));
    w->expr = (Expr *) condition;
    w->result = yes;
    w->location = -1;
    c->args = list_make1(w);
    c->casetype = exprType((Node *) yes);
    c->defresult = no;
    c->location = -1;
    return (Expr *) c;
}

static Expr *
field_name(Archive *a, int att)
{
    char *key = get_attname(a->rowrel, att, false);

    return (Expr *) makeConst(TEXTOID, -1, DEFAULT_COLLATION_OID, -1,
                              CStringGetTextDatum(key), false, false);
}

static Expr *
field(Archive *a, int att, enum Field slot, Oid type)
{
    CoerceViaIO *cast = makeNode(CoerceViaIO);
    Expr *array = call2(F_JSONB_OBJECT_FIELD, JSONBOID, (Expr *) copyObject(a->stats),
                        field_name(a, att));

    cast->arg = call2(F_JSONB_ARRAY_ELEMENT_TEXT, TEXTOID, array, int4_const(slot));
    cast->resulttype = type;
    cast->coerceformat = COERCE_EXPLICIT_CAST;
    cast->location = -1;
    return (Expr *) cast;
}

/* Accept exactly the built-in aggregate signatures, never overloads. */
static bool
check_aggregate(Archive *a, Aggref *agg)
{
    TargetEntry *te;
    Var *v;
    bool numeric;

    if (agg->aggdistinct || agg->aggorder || agg->aggfilter ||
        agg->aggdirectargs || agg->agglevelsup)
        return false;
    if (agg->aggfnoid == F_COUNT_)
        return agg->aggstar;
    if (list_length(agg->args) != 1)
        return false;
    te = linitial_node(TargetEntry, agg->args);
    if (!IsA(te->expr, Var))
        return false;
    v = (Var *) te->expr;
    if (v->varno != 1 || v->varlevelsup || v->varattno < 1 ||
        v->varattno > list_length(a->cold->targetList))
        return false;
    numeric = v->vartype == INT2OID || v->vartype == INT4OID ||
              v->vartype == INT8OID || v->vartype == NUMERICOID ||
              v->vartype == FLOAT4OID || v->vartype == FLOAT8OID;
    switch (agg->aggfnoid)
    {
        case F_COUNT_ANY:
        case F_MIN_INT2: case F_MIN_INT4: case F_MIN_INT8:
        case F_MAX_INT2: case F_MAX_INT4: case F_MAX_INT8:
        case F_MIN_FLOAT4: case F_MIN_FLOAT8: case F_MIN_NUMERIC:
        case F_MAX_FLOAT4: case F_MAX_FLOAT8: case F_MAX_NUMERIC:
        case F_MIN_TIMESTAMP: case F_MIN_TIMESTAMPTZ: case F_MIN_DATE:
        case F_MAX_TIMESTAMP: case F_MAX_TIMESTAMPTZ: case F_MAX_DATE:
            if (v->varattno == a->time_att)
                return true;
            break;
        case F_SUM_INT2: case F_SUM_INT4: case F_SUM_INT8: case F_SUM_NUMERIC:
        case F_AVG_INT2: case F_AVG_INT4: case F_AVG_INT8:
        case F_AVG_FLOAT4: case F_AVG_FLOAT8: case F_AVG_NUMERIC:
            break;
        default:
            return false;
    }
    if (!numeric)
        return false;
    a->needed = bms_add_member(a->needed, v->varattno);
    return true;
}

/* A lower bound must hold at lo for complete coverage and at hi for any
 * overlap. An upper bound is the reverse. Preserve the exact SQL operator. */
static bool
time_bounds(Archive *a, Node *qual)
{
    OpExpr *op, *whole, *overlap;
    Var *key;
    Node *bound;
    int strategy;
    Oid family;
    bool lower;

    if (!qual)
        return true;
    if (is_andclause(qual))
    {
        ListCell *lc;

        foreach(lc, ((BoolExpr *) qual)->args)
            if (!time_bounds(a, lfirst(lc)))
                return false;
        return true;
    }
    if (!IsA(qual, OpExpr))
        return false;
    op = (OpExpr *) qual;
    if (list_length(op->args) != 2 || !IsA(linitial(op->args), Var) ||
        op->opno >= FirstNormalObjectId)
        return false;
    key = (Var *) linitial(op->args);
    bound = lsecond(op->args);
    if (key->varno != 1 || key->varattno != a->time_att || key->varlevelsup ||
        !(IsA(bound, Const) || (IsA(bound, Param) && ((Param *) bound)->paramkind == PARAM_EXTERN)))
        return false;
    family = lookup_type_cache(key->vartype, TYPECACHE_BTREE_OPFAMILY)->btree_opf;
    if (!OidIsValid(family))
        return false;
    strategy = get_op_opfamily_strategy(op->opno, family);
    lower = strategy == BTGreaterStrategyNumber || strategy == BTGreaterEqualStrategyNumber;
    if (!lower && strategy != BTLessStrategyNumber && strategy != BTLessEqualStrategyNumber)
        return false;
    whole = copyObject(op);
    overlap = copyObject(op);
    linitial(whole->args) = copyObject(lower ? a->lo : a->hi);
    linitial(overlap->args) = copyObject(lower ? a->hi : a->lo);
    a->whole = make_and_qual(a->whole, (Node *) whole);
    a->cold->jointree->quals = make_and_qual(a->cold->jointree->quals, (Node *) overlap);
    return true;
}

/* Project a partial value from BOTH UNION ALL arms. These slots exist only
 * in the private tree passed to the native planner, not in the SQL view. */
static Expr *
slot(Archive *a, Expr *hot, Expr *cold)
{
    int pos = list_length(a->set->targetList) + 1;
    Oid type = exprType((Node *) hot);
    char *name = psprintf("__sc_partial_%d", pos);
    int i;

    Assert(type == exprType((Node *) cold));
    for (i = 0; i < 2; ++i)
    {
        RangeTblEntry *arm = rt_fetch(i+1, a->set->rtable);
        TargetEntry *te = makeTargetEntry(i == 0 ? hot : cold, pos, name, false);

        arm->subquery->targetList = lappend(arm->subquery->targetList, te);
        arm->eref->colnames = lappend(arm->eref->colnames, makeString(pstrdup(name)));
    }
    a->op->colTypes = lappend_oid(a->op->colTypes, type);
    a->op->colTypmods = lappend_int(a->op->colTypmods, -1);
    a->op->colCollations = lappend_oid(a->op->colCollations, InvalidOid);
    a->set->targetList = lappend(a->set->targetList,
        makeTargetEntry((Expr *) makeVar(1, pos, type, -1, InvalidOid, 0), pos, name, false));
    a->view->eref->colnames = lappend(a->view->eref->colnames, makeString(pstrdup(name)));
    return (Expr *) makeVar(1, pos, type, -1, InvalidOid, 0);
}

static Expr *
cast_value(Expr *value, Oid type)
{
    return (Expr *) coerce_to_target_type(NULL, (Node *) value, exprType((Node *) value),
                                          type, -1, COERCION_EXPLICIT,
                                          COERCE_EXPLICIT_CAST, -1);
}

static Expr *
one_row(Query *arm, int att, enum Field f, Oid type)
{
    TargetEntry *te;
    Expr *v;

    if (att == 0)
        return int4_const(1);
    te = list_nth_node(TargetEntry, arm->targetList, att - 1);
    v = copyObject(te->expr);
    if (f == NVALUES)
    {
        NullTest *test = makeNode(NullTest);

        test->arg = v;
        test->nulltesttype = IS_NULL;
        test->location = -1;
        return choose((Node *) test, int4_const(0), int4_const(1));
    }
    if (f == TOTAL)
        return cast_value(v, type);
    return v;
}

static Expr *
partial(Archive *a, int att, enum Field f, Oid type)
{
    Expr *block;
    Expr *hot = one_row(a->hot, att, f, type);
    Expr *raw = one_row(a->cold, att, f, type);

    if (f == NVALUES && (att == 0 || att == a->time_att))
        block = (Expr *) copyObject(a->nrows);
    else if (att == a->time_att && (f == LOW || f == HIGH))
        block = (Expr *) copyObject(f == LOW ? a->lo : a->hi);
    else
        block = field(a, att, f, type);
    return slot(a, hot, choose(copyObject(a->whole), block, raw));
}

static Expr *
aggregate(Aggref *source, Oid fn, Oid type, Expr *value)
{
    Aggref *agg = copyObject(source);

    agg->aggfnoid = fn;
    agg->aggtype = type;
    agg->aggstar = false;
    agg->aggtranstype = InvalidOid;
    agg->aggargtypes = list_make1_oid(exprType((Node *) value));
    agg->args = list_make1(makeTargetEntry(value, 1, NULL, false));
    return (Expr *) agg;
}

static Expr *
merge_aggregate(Archive *a, Aggref *agg)
{
    int att = 0;
    Oid fn = agg->aggfnoid;
    Oid type = agg->aggtype;
    Expr *n;
    CoalesceExpr *coalesce;

    if (!agg->aggstar)
        att = ((Var *) linitial_node(TargetEntry, agg->args)->expr)->varattno;
    switch (fn)
    {
        case F_MIN_INT2: case F_MIN_INT4: case F_MIN_INT8:
        case F_MIN_FLOAT4: case F_MIN_FLOAT8: case F_MIN_NUMERIC:
        case F_MIN_TIMESTAMP: case F_MIN_TIMESTAMPTZ: case F_MIN_DATE:
            return aggregate(agg, fn, type, partial(a, att, LOW, type));
        case F_MAX_INT2: case F_MAX_INT4: case F_MAX_INT8:
        case F_MAX_FLOAT4: case F_MAX_FLOAT8: case F_MAX_NUMERIC:
        case F_MAX_TIMESTAMP: case F_MAX_TIMESTAMPTZ: case F_MAX_DATE:
            return aggregate(agg, fn, type, partial(a, att, HIGH, type));
        case F_SUM_INT2: case F_SUM_INT4: case F_SUM_INT8: case F_SUM_NUMERIC:
            /* Preserve bigint output for sum(int2/int4) and numeric for
             * sum(int8/numeric). No coalesce: SUM(empty) must be NULL. */
            return cast_value(aggregate(agg, F_SUM_NUMERIC, NUMERICOID,
                                        partial(a, att, TOTAL, NUMERICOID)), type);
        default:
            break;
    }
    n = aggregate(agg, F_SUM_INT4, INT8OID, partial(a, att, NVALUES, INT4OID));
    if (fn == F_COUNT_ || fn == F_COUNT_ANY)
    {
        coalesce = makeNode(CoalesceExpr);
        coalesce->coalescetype = INT8OID;
        coalesce->args = list_make2(n, cast_value(int4_const(0), INT8OID));
        coalesce->location = -1;
        return (Expr *) coalesce;
    }
    /* Empty and all-NULL inputs have a NULL numerator. Both division
     * functions are strict. Always combine sums and counts, not averages. */
    return call2(type == NUMERICOID ? F_NUMERIC_DIV : F_FLOAT8DIV, type,
                 aggregate(agg, type == NUMERICOID ? F_SUM_NUMERIC : F_SUM_FLOAT8,
                           type, partial(a, att, TOTAL, type)),
                 cast_value(n, type));
}

static bool
rewrite_aggregates(Query *q)
{
    Archive a = {0};
    ListCell *lc;
    ArrayExpr *placeholder;
    int att = -1;

    if (!match_archive(q, &a))
        return false;
    /* Two extra slots per AVG is the upper bound. Avoid overwide plans. */
    if (list_length(a.set->targetList) + 2 * list_length(q->targetList) > MaxTupleAttributeNumber)
        return false;
    foreach(lc, q->targetList)
    {
        TargetEntry *te = lfirst_node(TargetEntry, lc);

        if (te->resjunk || !IsA(te->expr, Aggref) ||
            !check_aggregate(&a, (Aggref *) te->expr))
            return false;
    }
    if (!time_bounds(&a, q->jointree->quals))
        return false;

    /* NULL statistics (pre-upgrade blocks) and absent fields fall back to
     * decoding. COUNT(*) and time endpoints need only the original header. */
    while ((att = bms_next_member(a.needed, att)) >= 0)
        a.whole = make_and_qual(a.whole,
            (Node *) call2(F_JSONB_EXISTS, BOOLOID, (Expr *) copyObject(a.stats),
                           field_name(&a, att)));
    if (a.whole == NULL)
        a.whole = makeBoolConst(true, false);

    foreach(lc, q->targetList)
    {
        TargetEntry *te = lfirst_node(TargetEntry, lc);

        te->expr = merge_aggregate(&a, (Aggref *) te->expr);
    }
    if (q->jointree->quals)
    {
        /* Keep the original predicate for hot and decoded rows. A covered
         * block's first time is a witness that also satisfies the predicate. */
        TargetEntry *te = list_nth_node(TargetEntry, a.cold->targetList, a.time_att - 1);

        te->expr = choose(copyObject(a.whole), (Expr *) copyObject(a.lo), te->expr);
    }
    placeholder = makeNode(ArrayExpr);
    placeholder->array_typeid = a.read->funcresulttype;
    placeholder->element_typeid = get_element_type(placeholder->array_typeid);
    placeholder->elements = list_make1(makeNullConst(placeholder->element_typeid,
                                                     -1, InvalidOid));
    placeholder->location = -1;
    linitial(a.unnest->args) = choose(a.whole, (Expr *) placeholder, (Expr *) a.read);
    return true;
}

static PlannedStmt *
archive_planner(Query *parse, const char *text, int options, ParamListInfo params)
{
    if (enable_archive_stats && parse->hasAggs && list_length(parse->rtable) == 1 &&
        simple_select(parse) &&
        linitial_node(RangeTblEntry, parse->rtable)->rtekind == RTE_SUBQUERY &&
        linitial_node(RangeTblEntry, parse->rtable)->relkind == RELKIND_VIEW)
    {
        Query *candidate = copyObject(parse);

        if (rewrite_aggregates(candidate))
            parse = candidate;
    }
    if (previous_planner)
        return previous_planner(parse, text, options, params);
    return standard_planner(parse, text, options, params);
}

PGDLLEXPORT void _PG_init(void);

void
_PG_init(void)
{
    DefineCustomBoolVariable("sensor_compress.enable_archive_stats",
                             "Use block statistics for simple archive aggregates.",
                             NULL, &enable_archive_stats, true, PGC_USERSET,
                             0, NULL, NULL, NULL);
    previous_planner = planner_hook;
    planner_hook = archive_planner;
}
