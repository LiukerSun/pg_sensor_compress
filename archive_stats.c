/* Block pruning, late materialization and aggregates on archive views.
 *
 * Keep the rewritten view, its relation locks, permissions and snapshot.
 * Full blocks with statistics emit a placeholder. For columnar archives a
 * lateral aggregate reduces the remaining blocks one at a time. No SPI or
 * catalog DDL in planning.
 */
#include "postgres.h"
#include "fmgr.h"
#include "codec.h"
#include "archive_group.h"
#include "archive_topn.h"

#include "access/stratnum.h"
#include "access/attmap.h"
#include "catalog/dependency.h"
#include "catalog/namespace.h"
#include "catalog/pg_class.h"
#include "catalog/pg_collation_d.h"
#include "access/htup_details.h"
#include "catalog/pg_proc.h"
#include "catalog/pg_operator_d.h"
#include "miscadmin.h"
#include "optimizer/optimizer.h"
#include "parser/parse_func.h"
#include "commands/extension.h"
#include "nodes/makefuncs.h"
#include "nodes/nodeFuncs.h"
#include "optimizer/planner.h"
#include "optimizer/cost.h"
#include "optimizer/pathnode.h"
#include "optimizer/paths.h"
#include "parser/parse_coerce.h"
#include "parser/parse_relation.h"
#include "parser/parsetree.h"
#include "rewrite/rewriteManip.h"
#include "utils/acl.h"
#include "utils/array.h"
#include "utils/builtins.h"
#include "utils/fmgroids.h"
#include "utils/guc.h"
#include "utils/lsyscache.h"
#include "utils/numeric.h"
#include "utils/typcache.h"

static planner_hook_type previous_planner;
static set_rel_pathlist_hook_type previous_paths;
static int parallel_min_blocks;
static int parallel_max_workers;
static bool enable_text_reuse = true;
static bool enable_archive_stats = true;
static bool enable_projection = true;
static bool enable_late = true;
static bool enable_device_index = true;

typedef struct
{
    RangeTblEntry *view;
    Query *set;
    SetOperationStmt *op;
    Query *hot;
    Query *cold;
    Query *partials;
    AttrMap *input_map;
    bool integer_totals;
    FuncExpr *unnest;
    FuncExpr *read;
    Var *stats;
    Var *nrows;
    Var *lo;
    Var *hi;
    Oid rowrel;
    int time_att;
    int device_att;
    Var *device_ids;
    Oid key_func;
    Oid project_func;
    List *text_bounds;
    int nfilters;
    Node *whole;
    Node *overlap;
    Bitmapset *needed;
} Archive;

enum Field { NVALUES, LOW, HIGH, TOTAL };

static void project_aggregate_input(Archive *a, Query *q);

static bool
simple_select(Query *q)
{
    return q->commandType == CMD_SELECT && !q->hasSubLinks &&
        !q->hasWindowFuncs && !q->hasTargetSRFs && !q->hasRowSecurity &&
        !q->groupClause && !q->groupingSets && !q->havingQual &&
        !q->distinctClause && !q->sortClause && !q->cteList &&
        !q->limitOffset && !q->limitCount && !q->rowMarks;
}

/* PG18 adds a synthetic grouping RTE. It does not introduce another
 * input relation and does not change Vars in the pre-grouping WHERE. */
static bool
one_source(Query *q)
{
    if (list_length(q->rtable) == 1)
        return true;
#if PG_VERSION_NUM >= 180000
    if (list_length(q->rtable) == 2 &&
        lsecond_node(RangeTblEntry, q->rtable)->rtekind == RTE_GROUP)
        return true;
#endif
    return false;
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

    if (q->commandType != CMD_SELECT || q->hasRowSecurity || q->setOperations ||
        !one_source(q) || list_length(q->jointree->fromlist) != 1 ||
        !IsA(linitial(q->jointree->fromlist), RangeTblRef) ||
        linitial_node(RangeTblRef, q->jointree->fromlist)->rtindex != 1)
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
    if (a->unnest->funcid == F_UNNEST_ANYARRAY)
    {
        if (!IsA(linitial(a->unnest->args), FuncExpr))
            return false;
        read = (FuncExpr *) linitial(a->unnest->args);
        if (list_length(read->args) != 7 || strcmp(get_func_name(read->funcid), "_archive_read"))
            return false;
    }
    else
    {
        Const *mask, *stub;

        read = a->unnest;
        a->unnest = NULL;
        if ((list_length(read->args) != 9 && list_length(read->args) != 12) ||
            strcmp(get_func_name(read->funcid), "_archive_rows") ||
            !IsA(list_nth(read->args, 7), Const) || !IsA(list_nth(read->args, 8), Const))
            return false;
        mask = (Const *) list_nth(read->args, 7);
        stub = (Const *) list_nth(read->args, 8);
        if (mask->consttype != BYTEAOID || !mask->constisnull ||
            stub->consttype != BOOLOID || stub->constisnull || DatumGetBool(stub->constvalue))
            return false;
    }
    if (get_func_namespace(read->funcid) != get_namespace_oid("sensor_compress", true))
        return false;
    ext = get_extension_oid("sensor_compress", true);
    if (!OidIsValid(ext) || getExtensionOfObject(ProcedureRelationId, read->funcid) != ext)
        return false;
    if (!a->unnest && list_length(read->args) == 12)
    {
        Node *filters = list_nth(read->args, 9);
        Node *att = list_nth(read->args, 10);
        Node *ids = list_nth(read->args, 11);

        if (!IsA(filters, Const) || !((Const *) filters)->constisnull ||
            !IsA(att, Const) || ((Const *) att)->constisnull ||
            ((Const *) att)->consttype != INT4OID)
            return false;
        a->device_att = DatumGetInt32(((Const *) att)->constvalue);
        if (a->device_att != 0)
        {
            Var *v = (Var *) ids;

            if (a->device_att < 1 || a->device_att > list_length(a->cold->targetList) ||
                !IsA(ids, Var) || v->varno != 1 || v->varlevelsup ||
                v->varattno <= 8 || v->vartype != INT8ARRAYOID ||
                strcmp(get_attname(blocks->relid, v->varattno, false), "device_ids"))
                return false;
            a->device_ids = v;
        }
        else if (!IsA(ids, Const) || !((Const *) ids)->constisnull)
            return false;
    }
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
    a->rowrel = get_typ_typrelid(a->unnest ? get_element_type(read->funcresulttype) :
                                    read->funcresulttype);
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
            v->varlevelsup || te->resjunk || i > list_length(a->op->colTypes) ||
            v->vartype != list_nth_oid(a->op->colTypes, i - 1) ||
            (i == a->device_att && !sc_integer_type(v->vartype) && !sc_text_type(v->vartype)) ||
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

static bool
plain_aggregate(Aggref *agg)
{
    return !agg->aggdistinct && !agg->aggorder && !agg->aggfilter &&
        !agg->aggdirectargs && !agg->agglevelsup;
}

/* Accept exactly the built-in aggregate signatures, never overloads. */
static bool
check_aggregate(Archive *a, Aggref *agg)
{
    TargetEntry *te;
    Var *v;
    bool numeric;

    if (!plain_aggregate(agg))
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

/* These bounds have a single value for the statement. Never transplant
 * row Vars, volatile calls, user-defined operators or subqueries into the
 * archive view, where names and execution multiplicity would differ. */
static bool
safe_bound(Node *node)
{
    if (IsA(node, Const))
        return true;
    if (IsA(node, Param))
        return ((Param *) node)->paramkind == PARAM_EXTERN;
    if (IsA(node, SQLValueFunction))
    {
        switch (((SQLValueFunction *) node)->op)
        {
            case SVFOP_CURRENT_DATE:
            case SVFOP_CURRENT_TIMESTAMP: case SVFOP_CURRENT_TIMESTAMP_N:
            case SVFOP_LOCALTIMESTAMP: case SVFOP_LOCALTIMESTAMP_N:
                return true;
            default:
                return false;
        }
    }
    if (IsA(node, FuncExpr))
    {
        FuncExpr *call = (FuncExpr *) node;
        Oid f = call->funcid;

        /* A numeric column compared with an integer literal often has a
         * parser-inserted cast around the literal. Keep the cast intact. */
        if ((call->funcformat == COERCE_IMPLICIT_CAST ||
             call->funcformat == COERCE_EXPLICIT_CAST) &&
            f < FirstNormalObjectId && list_length(call->args) == 1 &&
            func_volatile(f) == PROVOLATILE_IMMUTABLE)
            return safe_bound(linitial(call->args));
        return f == F_NOW || f == F_TRANSACTION_TIMESTAMP || f == F_STATEMENT_TIMESTAMP;
    }
    if (IsA(node, OpExpr))
    {
        OpExpr *op = (OpExpr *) node;

        if (op->opno >= FirstNormalObjectId || list_length(op->args) != 2)
            return false;
        switch (get_opcode(op->opno))
        {
            case F_DATE_PLI: case F_DATE_MII:
            case F_DATE_PL_INTERVAL: case F_DATE_MI_INTERVAL:
            case F_TIMESTAMP_PL_INTERVAL: case F_TIMESTAMP_MI_INTERVAL:
            case F_TIMESTAMPTZ_PL_INTERVAL: case F_TIMESTAMPTZ_MI_INTERVAL:
                return safe_bound(linitial(op->args)) && safe_bound(lsecond(op->args));
        }
    }
    return false;
}

static bool
stat_column(Archive *a, Var *key)
{
    if (key->varno != 1 || key->varlevelsup || key->varattno < 1 ||
        key->varattno > list_length(a->cold->targetList))
        return false;
    return key->varattno == a->time_att || key->vartype == INT2OID ||
        key->vartype == INT4OID || key->vartype == INT8OID ||
        key->vartype == NUMERICOID || key->vartype == FLOAT4OID ||
        key->vartype == FLOAT8OID;
}

static Expr *
endpoint(Archive *a, Var *v, enum Field f)
{
    if (v->varattno == a->time_att)
        return (Expr *) copyObject(f == LOW ? a->lo : a->hi);
    return field(a, v->varattno, f, v->vartype);
}

/* Unknown bounds must keep the block. SQL NULL for a known min/max means
 * all values are NULL and no strict comparison can produce a matching row. */
static Node *
keep_unknown(Archive *a, Var *v, Node *test)
{
    Expr *known;

    if (v->varattno == a->time_att)
        return test;
    known = call2(F_JSONB_EXISTS, BOOLOID, (Expr *) copyObject(a->stats),
                  field_name(a, v->varattno));
    return (Node *) choose((Node *) known, (Expr *) test, (Expr *) makeBoolConst(true, false));
}

static Node *
compare_bound(Archive *a, Var *v, enum Field f, Oid op, Node *bound)
{
    return (Node *) make_opclause(op, BOOLOID, false, endpoint(a, v, f),
                                  (Expr *) copyObject(bound), InvalidOid, InvalidOid);
}

/* Necessary, never sufficient. The original WHERE stays on individual
 * rows. Prune an AND by any safe term, but an OR needs every alternative. */
static Node *
block_filter(Archive *a, Node *qual)
{
    OpExpr *op;
    Var *v;
    Node *bound, *test;
    Oid oid, family;
    int strategy;

    if (!qual)
        return NULL;
    if (is_andclause(qual) || is_orclause(qual))
    {
        bool any = is_orclause(qual);
        List *args = NIL;
        ListCell *cell;

        foreach(cell, ((BoolExpr *) qual)->args)
        {
            Node *sub = block_filter(a, lfirst(cell));

            if (sub)
                args = lappend(args, sub);
            else if (any)
                return NULL;
        }
        if (!args)
            return NULL;
        if (list_length(args) == 1)
            return linitial(args);
        return (Node *) (any ? make_orclause(args) : make_andclause(args));
    }
    if (IsA(qual, NullTest))
    {
        NullTest *nt = (NullTest *) qual;
        Expr *count;

        if (nt->argisrow || !IsA(nt->arg, Var))
            return NULL;
        v = (Var *) nt->arg;
        if (!stat_column(a, v))
            return NULL;
        if (v->varattno == a->time_att)
            return (Node *) makeBoolConst(nt->nulltesttype == IS_NOT_NULL, false);
        count = field(a, v->varattno, NVALUES, INT4OID);
        test = (Node *) (nt->nulltesttype == IS_NULL
            ? call2(F_INT4LT, BOOLOID, count, (Expr *) copyObject(a->nrows))
            : call2(F_INT4GT, BOOLOID, count, int4_const(0)));
        return keep_unknown(a, v, test);
    }
    if (!IsA(qual, OpExpr))
        return NULL;
    op = (OpExpr *) qual;
    oid = op->opno;
    if (oid >= FirstNormalObjectId || list_length(op->args) != 2)
        return NULL;
    if (IsA(linitial(op->args), Var))
    {
        v = linitial(op->args);
        bound = lsecond(op->args);
    }
    else if (IsA(lsecond(op->args), Var))
    {
        v = lsecond(op->args);
        bound = linitial(op->args);
        oid = get_commutator(oid);
    }
    else
        return NULL;
    if (!OidIsValid(oid) || oid >= FirstNormalObjectId ||
        !stat_column(a, v) || !safe_bound(bound))
        return NULL;
    family = lookup_type_cache(v->vartype, TYPECACHE_BTREE_OPFAMILY)->btree_opf;
    if (!OidIsValid(family))
        return NULL;
    strategy = get_op_opfamily_strategy(oid, family);
    switch (strategy)
    {
        case BTLessStrategyNumber: case BTLessEqualStrategyNumber:
            test = compare_bound(a, v, LOW, oid, bound);
            break;
        case BTGreaterStrategyNumber: case BTGreaterEqualStrategyNumber:
            test = compare_bound(a, v, HIGH, oid, bound);
            break;
        case BTEqualStrategyNumber:
        {
            Oid ltype, rtype, le, ge;

            op_input_types(oid, &ltype, &rtype);
            le = get_opfamily_member(family, ltype, rtype, BTLessEqualStrategyNumber);
            ge = get_opfamily_member(family, ltype, rtype, BTGreaterEqualStrategyNumber);
            if (!OidIsValid(le) || !OidIsValid(ge) ||
                le >= FirstNormalObjectId || ge >= FirstNormalObjectId)
                return NULL;
            test = make_and_qual(compare_bound(a, v, LOW, le, bound),
                                 compare_bound(a, v, HIGH, ge, bound));
            break;
        }
        default:
        {
            Oid eq = get_negator(oid);

            if (!OidIsValid(eq) || get_op_opfamily_strategy(eq, family) != BTEqualStrategyNumber)
                return NULL;
            test = (Node *) make_orclause(list_make2(compare_bound(a, v, LOW, oid, bound),
                                                      compare_bound(a, v, HIGH, oid, bound)));
            break;
        }
    }
    return keep_unknown(a, v, test);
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
        !safe_bound(bound))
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
    a->overlap = make_and_qual(a->overlap, (Node *) overlap);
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

/* Replace the LATERAL reader by a one-row subquery for each block. It
 * either reads exact integer totals or uses native aggregate transitions
 * over a FunctionScan whose tuplestore can spill under work_mem.
 * The WHERE clause is safe here only after time_bounds() has accepted it.
 * The reader is RTE 1 inside the subquery, just like the caller's view. */
static void
begin_block_aggregate(Archive *a, Query *q)
{
    Query *sub = makeNode(Query);
    RangeTblRef *ref = makeNode(RangeTblRef);
    RangeTblEntry *rows = rt_fetch(2, a->cold->rtable);
    ListCell *lc;

    ref->rtindex = 1;
    sub->commandType = CMD_SELECT;
    sub->hasAggs = true;
    sub->rtable = list_make1(rows);
    sub->jointree = makeFromExpr(list_make1(ref), copyObject(q->jointree->quals));
    /* Retain the original column positions for the join and UNION. Only
     * the time witness can be referenced outside this subquery. */
    foreach(lc, a->cold->targetList)
    {
        TargetEntry *te = lfirst_node(TargetEntry, lc);
        Var *v = (Var *) te->expr;
        Expr *out;

        if (v->varattno == a->time_att && q->jointree->quals)
        {
            Aggref *source = (Aggref *) linitial_node(TargetEntry, q->targetList)->expr;
            Var *time = makeVar(1, v->varattno, v->vartype, v->vartypmod, v->varcollid, 0);

            out = aggregate(source, F_ANY_VALUE, v->vartype, (Expr *) time);
        }
        else
            out = (Expr *) makeNullConst(v->vartype, v->vartypmod, v->varcollid);
        sub->targetList = lappend(sub->targetList,
                                 makeTargetEntry(out, te->resno, te->resname, false));
    }
    a->partials = sub;
    project_aggregate_input(a, q);
}

static void
finish_block_aggregate(Archive *a)
{
    ParseState *state = make_parsestate(NULL);
    RangeTblEntry *rows = rt_fetch(2, a->cold->rtable);
    ParseNamespaceItem *item;

    /* Only remap local reader Vars. Keep the outer block arguments and
     * the target positions used by the UNION and time witness intact. */
    if (a->input_map && !a->integer_totals)
    {
        bool whole = false;

        a->partials->targetList = (List *) map_variable_attnos(
            (Node *) a->partials->targetList, 1, 0, a->input_map, InvalidOid, &whole);
        a->partials->jointree->quals = map_variable_attnos(
            a->partials->jointree->quals, 1, 0, a->input_map, InvalidOid, &whole);
        Assert(!whole);
    }
    if (a->input_map)
        free_attrmap(a->input_map);
    /* All arguments referencing the block table are now outer Vars. */
    IncrementVarSublevelsUp((Node *) a->read, 1, 0);
    item = addRangeTableEntryForSubquery(state, a->partials,
                                         copyObject(rows->alias), true, true);
    lsecond(a->cold->rtable) = item->p_rte;
    free_parsestate(state);
}

/* Match the slot types used by the stored statistics. In particular use
 * native integer SUM transitions and widen the result before merging. */
static Expr *
block_partial(Archive *a, Aggref *source, int att, enum Field f, Oid type)
{
    Expr *out;
    int pos = list_length(a->partials->targetList) + 1;

    if (a->integer_totals)
    {
        Assert(att > 0 && (f == TOTAL || f == NVALUES));
        out = (Expr *) makeVar(1, a->input_map->attnums[att-1] + (f == TOTAL),
                                type, -1, InvalidOid, 0);
    }
    else if (att == 0)
        out = cast_value((Expr *) copyObject(source), INT4OID);
    else
    {
        TargetEntry *te = linitial_node(TargetEntry, source->args);
        Expr *input = copyObject(te->expr);
        Oid argtype = exprType((Node *) input);

        if (f == NVALUES)
            out = cast_value(aggregate(source, F_COUNT_ANY, INT8OID, input), INT4OID);
        else if (f == TOTAL)
        {
            if (argtype == INT2OID || argtype == INT4OID)
                out = cast_value(aggregate(source, argtype == INT2OID ? F_SUM_INT2 : F_SUM_INT4,
                                           INT8OID, input), NUMERICOID);
            else if (argtype == INT8OID)
                out = aggregate(source, F_SUM_INT8, NUMERICOID, input);
            else
                out = aggregate(source, type == NUMERICOID ? F_SUM_NUMERIC : F_SUM_FLOAT8,
                                type, cast_value(input, type));
        }
        else
            out = aggregate(source, source->aggfnoid, type, input);
    }
    a->partials->targetList = lappend(a->partials->targetList,
        makeTargetEntry(out, pos, psprintf("__sc_block_%d", pos), false));
    return (Expr *) makeVar(2, pos, type, -1, InvalidOid, 0);
}

static Expr *
partial(Archive *a, Aggref *source, int att, enum Field f, Oid type)
{
    Expr *block;
    Expr *hot = one_row(a->hot, att, f, type);
    Expr *raw;

    /* A summary represents the entire block. COUNT(*) still counts rows. */
    if (a->integer_totals && att == 0)
        return slot(a, hot, (Expr *) copyObject(a->nrows));
    raw = a->partials ? block_partial(a, source, att, f, type)
                      : one_row(a->cold, att, f, type);

    if (f == NVALUES && (att == 0 || att == a->time_att))
        block = (Expr *) copyObject(a->nrows);
    else if (att == a->time_att && (f == LOW || f == HIGH))
        block = (Expr *) copyObject(f == LOW ? a->lo : a->hi);
    else
        block = field(a, att, f, type);
    return slot(a, hot, choose(copyObject(a->whole), block, raw));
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
            return aggregate(agg, fn, type, partial(a, agg, att, LOW, type));
        case F_MAX_INT2: case F_MAX_INT4: case F_MAX_INT8:
        case F_MAX_FLOAT4: case F_MAX_FLOAT8: case F_MAX_NUMERIC:
        case F_MAX_TIMESTAMP: case F_MAX_TIMESTAMPTZ: case F_MAX_DATE:
            return aggregate(agg, fn, type, partial(a, agg, att, HIGH, type));
        case F_SUM_INT2: case F_SUM_INT4: case F_SUM_INT8: case F_SUM_NUMERIC:
            /* Preserve bigint output for sum(int2/int4) and numeric for
             * sum(int8/numeric). No coalesce: SUM(empty) must be NULL. */
            return cast_value(aggregate(agg, F_SUM_NUMERIC, NUMERICOID,
                                        partial(a, agg, att, TOTAL, NUMERICOID)), type);
        default:
            break;
    }
    n = aggregate(agg, F_SUM_INT4, INT8OID, partial(a, agg, att, NVALUES, INT4OID));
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
                           type, partial(a, agg, att, TOTAL, type)),
                 cast_value(n, type));
}

/* A wider result alone is not proof that x+k cannot overflow before SUM.
 * Check the entire source domain, including the endpoints. Only the
 * built-in widening additions with a constant qualify, in either order. */
static Var *
shifted_input(OpExpr *op, Const **shift)
{
    Node *left, *right;
    Oid fn;
    Var *v;
    Const *k;
    int64 bound, lo, hi;

    if (op->opno >= FirstNormalObjectId || list_length(op->args) != 2)
        return NULL;
    fn = get_opcode(op->opno);
    switch (fn)
    {
        case F_INT24PL: case F_INT42PL:
        case F_INT28PL: case F_INT82PL:
        case F_INT48PL: case F_INT84PL:
            break;
        default:
            return NULL;
    }
    /* The replacement no longer calls the original addition. */
    if (object_aclcheck(ProcedureRelationId, fn, GetUserId(), ACL_EXECUTE) != ACLCHECK_OK)
        return NULL;
    left = linitial(op->args);
    right = lsecond(op->args);
    if (IsA(left, Const))
    {
        left = lsecond(op->args);
        right = linitial(op->args);
    }
    if (!IsA(left, Var) || !IsA(right, Const))
        return NULL;
    v = (Var *) left;
    k = (Const *) right;
    if (k->constisnull || k->consttype != op->opresulttype)
        return NULL;
    if (k->consttype == INT4OID)
    {
        bound = DatumGetInt32(k->constvalue);
        lo = PG_INT32_MIN;
        hi = PG_INT32_MAX;
    }
    else
    {
        bound = DatumGetInt64(k->constvalue);
        lo = PG_INT64_MIN;
        hi = PG_INT64_MAX;
    }
    if (bound < lo - (v->vartype == INT2OID ? PG_INT16_MIN : PG_INT32_MIN) ||
        bound > hi - (v->vartype == INT2OID ? PG_INT16_MAX : PG_INT32_MAX))
        return NULL;
    *shift = k;
    return v;
}

/* Match a whole list of SUM(x) and SUM(x+k) without changing the query
 * until every target has passed. The ordinary rewrite handles plain sums. */
static Aggref *
shared_sum(Query *q, List **shifts)
{
    Var *input = NULL;
    bool shifted = false;
    ListCell *lc;

    if (q->jointree->quals)
        return NULL;
    foreach(lc, q->targetList)
    {
        TargetEntry *te = lfirst_node(TargetEntry, lc);
        Aggref *agg;
        Expr *arg;
        Var *v;
        Const *k = NULL;

        if (te->resjunk || !IsA(te->expr, Aggref))
            return NULL;
        agg = (Aggref *) te->expr;
        if (!plain_aggregate(agg) || list_length(agg->args) != 1 ||
            (agg->aggfnoid != F_SUM_INT2 && agg->aggfnoid != F_SUM_INT4 &&
             agg->aggfnoid != F_SUM_INT8) ||
            object_aclcheck(ProcedureRelationId, agg->aggfnoid, GetUserId(), ACL_EXECUTE) != ACLCHECK_OK)
            return NULL;
        arg = linitial_node(TargetEntry, agg->args)->expr;
        if (IsA(arg, Var))
            v = (Var *) arg;
        else if (IsA(arg, OpExpr))
            v = shifted_input((OpExpr *) arg, &k);
        else
            return NULL;
        if (!v || (input && !equal(input, v)))
            return NULL;
        input = v;
        shifted |= k != NULL;
        *shifts = lappend(*shifts, k);
    }
    if (!shifted)
        return NULL;
    return (Aggref *) aggregate((Aggref *) linitial_node(TargetEntry, q->targetList)->expr,
                                input->vartype == INT2OID ? F_SUM_INT2 : F_SUM_INT4,
                                INT8OID, (Expr *) copyObject(input));
}

static void
merge_shared_sum(Archive *a, Query *q, Aggref *base, List *shifts)
{
    int att = ((Var *) linitial_node(TargetEntry, base->args)->expr)->varattno;
    Expr *sum = aggregate(base, F_SUM_NUMERIC, NUMERICOID,
                          partial(a, base, att, TOTAL, NUMERICOID));
    Expr *count = aggregate(base, F_SUM_INT4, INT8OID,
                            partial(a, base, att, NVALUES, INT4OID));
    ListCell *lc, *sc;

    /* Identical Aggrefs share PostgreSQL transition states. Apply offsets
     * only after combining all cold and hot contributions. A NULL base sum
     * remains NULL for empty and all-NULL inputs. */
    forboth(lc, q->targetList, sc, shifts)
    {
        TargetEntry *te = lfirst_node(TargetEntry, lc);
        Const *k = lfirst(sc);
        Expr *value = copyObject(sum);

        if (k)
            value = call2(F_NUMERIC_ADD, NUMERICOID, value,
                          call2(F_NUMERIC_MUL, NUMERICOID,
                                cast_value((Expr *) copyObject(k), NUMERICOID),
                                cast_value(copyObject(count), NUMERICOID)));
        te->expr = cast_value(value, exprType((Node *) te->expr));
    }
}

static bool
rewrite_aggregates(Query *q, Archive a)
{
    ListCell *lc;
    ArrayExpr *placeholder;
    int att = -1;
    List *shifts = NIL;
    Aggref *base = shared_sum(q, &shifts);

    /* Two extra slots per AVG is the upper bound. Avoid overwide plans. */
    if (list_length(a.set->targetList) + 2 * (base ? 1 : list_length(q->targetList)) >
        MaxTupleAttributeNumber)
        return false;
    if (base)
    {
        if (!check_aggregate(&a, base))
            return false;
    }
    else
    {
        foreach(lc, q->targetList)
        {
            TargetEntry *te = lfirst_node(TargetEntry, lc);

            if (te->resjunk || !IsA(te->expr, Aggref) ||
                !check_aggregate(&a, (Aggref *) te->expr))
                return false;
        }
    }
    if (!time_bounds(&a, q->jointree->quals))
        return false;

    a.cold->jointree->quals = a.overlap;
    /* NULL statistics (pre-upgrade blocks) and absent fields fall back to
     * decoding. COUNT(*) and time endpoints need only the original header. */
    while ((att = bms_next_member(a.needed, att)) >= 0)
        a.whole = make_and_qual(a.whole,
            (Node *) call2(F_JSONB_EXISTS, BOOLOID, (Expr *) copyObject(a.stats),
                           field_name(&a, att)));
    if (a.whole == NULL)
        a.whole = makeBoolConst(true, false);

    /* An unqualified header-only query never needs to decode a block. */
    if (!a.unnest)
    {
        lfirst(list_nth_cell(a.read->args, 8)) = copyObject(a.whole);
        if (a.needed || q->jointree->quals)
            begin_block_aggregate(&a, q);
    }

    if (base)
        merge_shared_sum(&a, q, base, shifts);
    else
    {
        foreach(lc, q->targetList)
        {
            TargetEntry *te = lfirst_node(TargetEntry, lc);

            te->expr = merge_aggregate(&a, (Aggref *) te->expr);
        }
    }
    if (q->jointree->quals)
    {
        /* Keep the original predicate for hot and decoded rows. A covered
         * block's first time is a witness that also satisfies the predicate. */
        TargetEntry *te = list_nth_node(TargetEntry, a.cold->targetList, a.time_att - 1);

        te->expr = choose(copyObject(a.whole), (Expr *) copyObject(a.lo), te->expr);
    }
    if (!a.unnest)
    {
        /* Lift the reader's outer Vars only after copying the time witness. */
        if (a.partials)
            finish_block_aggregate(&a);
        return true;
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

/* Walk only the caller, including resjunk sort keys, aggregate filters,
 * window expressions and PG18 grouping expressions. Whole rows, correlated
 * queries and unfamiliar sources keep the original full-width function. */
static bool
collect_columns(Node *node, bytea *mask)
{
    if (!node)
        return false;
    if (IsA(node, Var))
    {
        Var *v = (Var *) node;

        if (v->varlevelsup || v->varattno <= 0)
            return true;
#if PG_VERSION_NUM >= 180000
        if (v->varno == 2) /* the group RTE itself is visited below */
            return false;
#endif
        if (v->varno != 1 || v->varattno > VARSIZE(mask) - VARHDRSZ)
            return true;
        VARDATA(mask)[v->varattno - 1] = 1;
        return false;
    }
    if (IsA(node, Query) || IsA(node, SubLink))
        return true;
    return expression_tree_walker(node, collect_columns, mask);
}

static void
project_columns(Query *q, Archive *a)
{
    int width = list_length(a->cold->targetList);
    bytea *mask;

    if (!enable_projection || a->unnest || q->hasSubLinks || q->cteList)
        return;
    mask = palloc0(VARHDRSZ + width);
    SET_VARSIZE(mask, VARHDRSZ + width);
    if (!query_tree_walker(q, collect_columns, mask, QTW_IGNORE_RT_SUBQUERIES))
        lfirst(list_nth_cell(a->read->args, 7)) =
            makeConst(BYTEAOID, -1, InvalidOid, -1, PointerGetDatum(mask), false, false);
}

/* The reader receives bounded (attribute, strategy, value) triples,
 * with extra keys after an IN header. PostgreSQL supplies current binds.
 * All filters remain on the original SELECT for the executor to recheck. */
static ArrayExpr *
int8_array(List *elements)
{
    ArrayExpr *array = makeNode(ArrayExpr);

    array->array_typeid = INT8ARRAYOID;
    array->element_typeid = INT8OID;
    array->elements = elements;
    array->location = -1;
    return array;
}

static Expr *
int8_const(int64 value)
{
    return (Expr *) makeConst(INT8OID, -1, InvalidOid, sizeof(int64),
                              Int64GetDatum(value), false, FLOAT8PASSBYVAL);
}

/* PostgreSQL relabels varchar as text for built-in text operators. Only
 * remove this binary-compatible implicit cast, never a transformation. */
static Node *
text_arg(Node *node)
{
    if (IsA(node, RelabelType))
    {
        RelabelType *cast = (RelabelType *) node;

        if (cast->relabelformat == COERCE_IMPLICIT_CAST && cast->resulttype == TEXTOID &&
            sc_text_type(exprType((Node *) cast->arg)))
            return (Node *) cast->arg;
    }
    return node;
}

static bool
bytewise_eq(Oid op, Oid collation)
{
    return OidIsValid(collation) && get_opcode(op) == F_TEXTEQ &&
        get_collation_isdeterministic(collation);
}

/* Only change direct grouped expressions in the planner's private copy.
 * Keep the grouping, collation, ordering, HAVING and aggregate machinery
 * entirely in PostgreSQL. Older installations lack the optional helper. */
static void
reuse_text_call(Node *node)
{
    Oid types[] = {TEXTOID, TEXTOID, TEXTOID};
    FuncExpr *fn;
    Var *input;
    Oid helper;

    if (!IsA(node, FuncExpr))
        return;
    fn = (FuncExpr *) node;
    if (fn->funcid != F_REGEXP_REPLACE_TEXT_TEXT_TEXT || !IsA(text_arg(linitial(fn->args)), Var) ||
        !IsA(lsecond(fn->args), Const) || !IsA(lthird(fn->args), Const) ||
        !OidIsValid(fn->inputcollid) || !get_collation_isdeterministic(fn->inputcollid))
        return;
    input = (Var *) text_arg(linitial(fn->args));
    if (input->varno != 1 || input->varlevelsup || input->varattno <= 0 ||
        !sc_text_type(input->vartype))
        return;
    helper = LookupFuncName(list_make2(makeString("sensor_compress"),
                                       makeString("_archive_regexp_replace")),
                            lengthof(types), types, true);
    if (OidIsValid(helper) &&
        getExtensionOfObject(ProcedureRelationId, helper) == get_extension_oid("sensor_compress", true) &&
        object_aclcheck(ProcedureRelationId, fn->funcid, GetUserId(), ACL_EXECUTE) == ACLCHECK_OK &&
        object_aclcheck(ProcedureRelationId, helper, GetUserId(), ACL_EXECUTE) == ACLCHECK_OK)
        fn->funcid = helper;
}

/* Leave expressions and overloads alone. Only a direct length(text)
 * inside an ordinary aggregate over a column of the matched view qualifies. */
static void
group_text_length(TargetEntry *te)
{
    Oid type = TEXTOID;
    Oid helper;
    Aggref *agg;
    Expr *arg;
    FuncExpr *fn;
    Node *input;

    if (!IsA(te->expr, Aggref))
        return;
    agg = (Aggref *) te->expr;
    if (!plain_aggregate(agg) || list_length(agg->args) != 1 ||
        (agg->aggfnoid != F_AVG_INT4 && agg->aggfnoid != F_SUM_INT4 &&
         agg->aggfnoid != F_MIN_INT4 && agg->aggfnoid != F_MAX_INT4))
        return;
    arg = linitial_node(TargetEntry, agg->args)->expr;
    if (!IsA(arg, FuncExpr))
        return;
    fn = (FuncExpr *) arg;
    if (fn->funcid != F_LENGTH_TEXT && fn->funcid != F_CHAR_LENGTH_TEXT &&
        fn->funcid != F_CHARACTER_LENGTH_TEXT)
        return;
    input = text_arg(linitial(fn->args));
    if (!IsA(input, Var) || ((Var *) input)->varno != 1 ||
        ((Var *) input)->varlevelsup || ((Var *) input)->varattno <= 0)
        return;
    helper = LookupFuncName(list_make2(makeString("sensor_compress"),
                                       makeString("_archive_length")), 1, &type, true);
    if (OidIsValid(helper) &&
        getExtensionOfObject(ProcedureRelationId, helper) == get_extension_oid("sensor_compress", true) &&
        object_aclcheck(ProcedureRelationId, fn->funcid, GetUserId(), ACL_EXECUTE) == ACLCHECK_OK &&
        object_aclcheck(ProcedureRelationId, helper, GetUserId(), ACL_EXECUTE) == ACLCHECK_OK)
        fn->funcid = helper;
}

static void
reuse_group_text(Query *q)
{
#if PG_VERSION_NUM >= 180000
    ListCell *lc;
    RangeTblEntry *group;

    if (!enable_text_reuse || !q->groupClause || q->groupingSets || q->hasWindowFuncs ||
        q->hasSubLinks || q->cteList || q->hasTargetSRFs || list_length(q->rtable) != 2)
        return;
    group = lsecond_node(RangeTblEntry, q->rtable);
    /* Bound the number of memo tables even for very wide GROUP BY lists. */
    if (group->rtekind != RTE_GROUP || list_length(group->groupexprs) > 4)
        return;
    foreach(lc, group->groupexprs)
        reuse_text_call(lfirst(lc));
    foreach(lc, q->targetList)
        group_text_length(lfirst_node(TargetEntry, lc));
#endif
}

/* Like int8_avg, divide the exact integer sum by the non-null count.
 * Keeping the numeric projection outside the transitions lets PostgreSQL
 * evaluate it after a bounded sort. No per-group int8[] is needed. */
PG_FUNCTION_INFO_V1(sc_group_mean);

Datum
sc_group_mean(PG_FUNCTION_ARGS)
{
    int64 n = PG_GETARG_INT64(1);

    if (n == 0)
        PG_RETURN_NULL();
    PG_RETURN_NUMERIC(numeric_div_opt_error(int64_to_numeric(PG_GETARG_INT64(0)),
                                            int64_to_numeric(n), NULL));
}

static void
defer_group_means(Query *q)
{
    Oid types[] = {INT8OID, INT8OID};
    Oid helper;
    ListCell *lc;

    if (!enable_archive_stats || !q->groupClause || !q->hasAggs ||
        !q->sortClause || !q->limitCount || q->groupingSets || q->havingQual ||
        q->hasWindowFuncs || q->hasSubLinks || q->hasTargetSRFs || q->hasRowSecurity ||
        q->distinctClause || q->cteList)
        return;

    helper = LookupFuncName(list_make2(makeString("sensor_compress"),
                                       makeString("_group_mean")), 2, types, true);
    if (!OidIsValid(helper) ||
        getExtensionOfObject(ProcedureRelationId, helper) != get_extension_oid("sensor_compress", true) ||
        object_aclcheck(ProcedureRelationId, helper, GetUserId(), ACL_EXECUTE) != ACLCHECK_OK ||
        object_aclcheck(ProcedureRelationId, F_COUNT_ANY, GetUserId(), ACL_EXECUTE) != ACLCHECK_OK)
        return;

    foreach(lc, q->targetList)
    {
        TargetEntry *te = lfirst_node(TargetEntry, lc);
        Aggref *agg;
        Expr *input;
        Oid sum;

        /* Do not change sort keys, evaluate expressions twice, or replace
         * a user aggregate, FILTER, DISTINCT or ordered aggregate. */
        if (te->resjunk || te->ressortgroupref || !IsA(te->expr, Aggref))
            continue;
        agg = (Aggref *) te->expr;
        if ((agg->aggfnoid != F_AVG_INT2 && agg->aggfnoid != F_AVG_INT4) ||
            !plain_aggregate(agg) || list_length(agg->args) != 1)
            continue;
        input = linitial_node(TargetEntry, agg->args)->expr;
        if (!IsA(input, Var) || ((Var *) input)->varno != 1 ||
            ((Var *) input)->varlevelsup || ((Var *) input)->varattno <= 0)
            continue;
        sum = agg->aggfnoid == F_AVG_INT2 ? F_SUM_INT2 : F_SUM_INT4;
        if (object_aclcheck(ProcedureRelationId, agg->aggfnoid, GetUserId(), ACL_EXECUTE) != ACLCHECK_OK ||
            object_aclcheck(ProcedureRelationId, sum, GetUserId(), ACL_EXECUTE) != ACLCHECK_OK)
            continue;
        te->expr = call2(helper, NUMERICOID,
                         aggregate(agg, sum, INT8OID, copyObject(input)),
                         aggregate(agg, F_COUNT_ANY, INT8OID, copyObject(input)));
    }
}

/* Keep the actual operand, including an implicit varchar-to-text cast,
 * for each execution. A device fingerprint cannot prove inequality. */
static Expr *
text_filter(Archive *a, Oid oid, Oid collation, Node *arg, int *strategy)
{
    Node *bound = text_arg(arg);
    int index = list_length(a->text_bounds);

    if (!OidIsValid(a->project_func) || index >= SC_MAX_FILTERS ||
        !OidIsValid(collation) || !get_collation_isdeterministic(collation) ||
        exprType(arg) != TEXTOID ||
        !(IsA(bound, Const) || (IsA(bound, Param) &&
                                ((Param *) bound)->paramkind == PARAM_EXTERN)))
        return NULL;
    switch (get_opcode(oid))
    {
        case F_TEXTNE: *strategy = SC_TEXT_NE; break;
        case F_TEXTLIKE: *strategy = SC_TEXT_LIKE; break;
        case F_TEXTNLIKE: *strategy = SC_TEXT_NOT_LIKE; break;
        default: return NULL;
    }
    a->text_bounds = lappend(a->text_bounds, copyObject(arg));
    return int8_const(index);
}

static Expr *
filter_key(Archive *a, Node *value)
{
    if (!IsA(value, Const) &&
        !(IsA(value, Param) && ((Param *) value)->paramkind == PARAM_EXTERN))
        return NULL;
    if (!sc_ordered_type(exprType(value)) && !sc_text_type(exprType(value)))
        return NULL;
    return (Expr *) makeFuncExpr(a->key_func, INT8OID, list_make1(copyObject(value)),
                                  InvalidOid, InvalidOid, COERCE_EXPLICIT_CALL);
}

static Node *
device_test(Archive *a, List *values)
{
    NullTest *missing = makeNode(NullTest);
    Expr *overlap;

    missing->arg = (Expr *) copyObject(a->device_ids);
    missing->nulltesttype = IS_NULL;
    missing->location = -1;
    overlap = make_opclause(OID_ARRAY_OVERLAP_OP, BOOLOID, false,
                            (Expr *) copyObject(a->device_ids), (Expr *) int8_array(values),
                            InvalidOid, InvalidOid);
    return (Node *) make_orclause(list_make2(overlap, missing));
}

/* IN (1,2) on int8 can widen each item implicitly. A widening cast does
 * not change an integer key. Never unwrap narrowing or user casts. */
static Node *
list_item(Node *item)
{
    if (IsA(item, FuncExpr))
    {
        FuncExpr *cast = (FuncExpr *) item;

        if (cast->funcformat == COERCE_IMPLICIT_CAST &&
            (cast->funcid == F_INT8_INT4 || cast->funcid == F_INT8_INT2 ||
             cast->funcid == F_INT4_INT2))
            return linitial(cast->args);
    }
    return text_arg(item);
}

/* A device index can also prune whole blocks independently of row filtering. */
static Node *
device_list(Archive *a, ScalarArrayOpExpr *op)
{
    Var *v;
    ArrayExpr *arr;
    Node *input;
    List *keys = NIL;
    ListCell *cell;
    Oid family;

    if (!enable_device_index || !a->device_ids || !op->useOr ||
        op->opno >= FirstNormalObjectId || list_length(op->args) != 2 ||
        !IsA(text_arg(linitial(op->args)), Var))
        return NULL;
    v = (Var *) text_arg(linitial(op->args));
    input = lsecond(op->args);
    /* varchar IN ('a','b') can relabel each element of a varchar[].
     * No other element conversion is safe to bypass here. */
    if (IsA(input, ArrayCoerceExpr))
    {
        ArrayCoerceExpr *cast = (ArrayCoerceExpr *) input;

        if (cast->coerceformat != COERCE_IMPLICIT_CAST || cast->resulttype != TEXTARRAYOID ||
            exprType((Node *) cast->arg) != VARCHARARRAYOID ||
            !IsA(cast->elemexpr, RelabelType) ||
            !IsA(text_arg((Node *) cast->elemexpr), CaseTestExpr))
            return NULL;
        input = (Node *) cast->arg;
    }
    if (!IsA(input, ArrayExpr))
        return NULL;
    arr = (ArrayExpr *) input;
    if (v->varno != 1 || v->varlevelsup || v->varattno != a->device_att ||
        !((sc_integer_type(v->vartype) && sc_integer_type(arr->element_typeid)) ||
          (sc_text_type(v->vartype) && sc_text_type(arr->element_typeid) &&
           bytewise_eq(op->opno, op->inputcollid))) ||
        arr->multidims || list_length(arr->elements) > 256)
        return NULL;
    family = lookup_type_cache(v->vartype, TYPECACHE_BTREE_OPFAMILY)->btree_opf;
    if (get_op_opfamily_strategy(op->opno, family) != BTEqualStrategyNumber)
        return NULL;
    foreach(cell, arr->elements)
    {
        Node *item = list_item(lfirst(cell));
        Expr *key;

        if (sc_text_type(v->vartype) != sc_text_type(exprType(item)))
            return NULL;
        key = filter_key(a, item);
        if (!key)
            return NULL;
        keys = lappend(keys, key);
    }
    return keys ? device_test(a, keys) : NULL;
}

/* Only built-in integer equality with ANY semantics. Build the whole
 * disjunction privately: pushing just part of a list can lose rows. */
static bool
integer_list(Archive *a, ScalarArrayOpExpr *op, List **program)
{
    Var *v;
    Node *input;
    List *keys = NIL;
    Oid family;

    if (!op->useOr || op->opno >= FirstNormalObjectId ||
        list_length(op->args) != 2 || !IsA(linitial(op->args), Var))
        return false;
    v = linitial_node(Var, op->args);
    input = lsecond(op->args);
    if (v->varno != 1 || v->varlevelsup || v->varattno <= 0 ||
        v->varattno > list_length(a->cold->targetList) || !sc_integer_type(v->vartype))
        return false;
    family = lookup_type_cache(v->vartype, TYPECACHE_BTREE_OPFAMILY)->btree_opf;
    if (get_op_opfamily_strategy(op->opno, family) != BTEqualStrategyNumber)
        return false;
    if (IsA(input, ArrayExpr))
    {
        ArrayExpr *arr = (ArrayExpr *) input;
        ListCell *lc;

        if (arr->multidims || !sc_integer_type(arr->element_typeid) ||
            list_length(arr->elements) > SC_MAX_IN)
            return false;
        foreach(lc, arr->elements)
        {
            Node *item = list_item(lfirst(lc));
            Expr *key;

            if (!sc_integer_type(exprType(item)) || !(key = filter_key(a, item)))
                return false;
            keys = lappend(keys, key);
        }
    }
    else if (IsA(input, Const) && !((Const *) input)->constisnull)
    {
        ArrayType *arr = DatumGetArrayTypeP(((Const *) input)->constvalue);
        Oid elem = ARR_ELEMTYPE(arr);
        Datum *values;
        bool *nulls, byval;
        int16 len;
        char align;
        int n;

        if (!sc_integer_type(elem) || ARR_NDIM(arr) > 1 ||
            (ARR_NDIM(arr) && ARR_DIMS(arr)[0] > SC_MAX_IN))
            return false;
        get_typlenbyvalalign(elem, &len, &byval, &align);
        deconstruct_array(arr, elem, len, byval, align, &values, &nulls, &n);
        for (int i = 0; i < n; ++i)
            if (!nulls[i])
                keys = lappend(keys, filter_key(a, (Node *) makeConst(
                    elem, -1, InvalidOid, len, values[i], false, byval)));
    }
    else
        return false;
    *program = list_concat(*program, list_make3(int8_const(v->varattno),
                                                int8_const(SC_INT_IN),
                                                int8_const(list_length(keys))));
    *program = list_concat(*program, keys);
    ++a->nfilters;
    return true;
}

static bool
collect_filters(Archive *a, Node *expr, List **program, Node **devices)
{
    Var *v;
    int strategy;
    Expr *key;

    if (is_andclause(expr))
    {
        ListCell *cell;
        bool any = false;

        /* Each conjunct is necessary on its own. Leave other predicates
         * (including entire ORs) to the original executor qual. */
        foreach(cell, ((BoolExpr *) expr)->args)
            if (collect_filters(a, lfirst(cell), program, devices))
                any = true;
        return any;
    }
    if (a->nfilters >= SC_MAX_FILTERS)
        return false;
    if (IsA(expr, ScalarArrayOpExpr))
    {
        *devices = make_and_qual(*devices, device_list(a, (ScalarArrayOpExpr *) expr));
        return integer_list(a, (ScalarArrayOpExpr *) expr, program);
    }
    if (IsA(expr, NullTest))
    {
        NullTest *test = (NullTest *) expr;

        if (test->argisrow || !IsA(test->arg, Var))
            return false;
        v = (Var *) test->arg;
        strategy = test->nulltesttype == IS_NULL ? SC_IS_NULL : SC_IS_NOT_NULL;
        key = int8_const(0);
    }
    else if (IsA(expr, OpExpr))
    {
        OpExpr *op = (OpExpr *) expr;
        Node *bound;
        Oid oid = op->opno;
        Oid family;
        Oid type;
        Node *left, *right, *operand;

        if (list_length(op->args) != 2 || oid >= FirstNormalObjectId)
            return false;
        left = text_arg(linitial(op->args));
        right = text_arg(lsecond(op->args));
        if (IsA(left, Var))
        {
            v = (Var *) left;
            operand = lsecond(op->args);
        }
        else if (IsA(right, Var))
        {
            v = (Var *) right;
            operand = linitial(op->args);
            oid = get_commutator(oid);
        }
        else
            return false;
        bound = text_arg(operand);
        type = exprType(bound);
        if (!OidIsValid(oid) || oid >= FirstNormalObjectId)
            return false;
        if (sc_text_type(v->vartype))
        {
            if (!sc_text_type(type))
                return false;
            if (v->varattno == a->device_att && bytewise_eq(oid, op->inputcollid))
            {
                strategy = BTEqualStrategyNumber;
                key = filter_key(a, bound);
            }
            else
                key = text_filter(a, oid, op->inputcollid, operand, &strategy);
        }
        else
        {
            if (!sc_ordered_type(v->vartype) ||
                (type != v->vartype && !(sc_integer_type(type) && sc_integer_type(v->vartype))))
                return false;
            family = lookup_type_cache(v->vartype, TYPECACHE_BTREE_OPFAMILY)->btree_opf;
            strategy = get_op_opfamily_strategy(oid, family);
            if (strategy < BTLessStrategyNumber || strategy > BTGreaterStrategyNumber)
            {
                Oid eq = get_negator(oid);

                if (!sc_integer_type(v->vartype) || !OidIsValid(eq) ||
                    get_op_opfamily_strategy(eq, family) != BTEqualStrategyNumber)
                    return false;
                strategy = SC_INT_NE;
            }
            key = filter_key(a, bound);
        }
        if (!key)
            return false;
    }
    else
        return false;

    if (v->varno != 1 || v->varlevelsup || v->varattno <= 0 ||
        v->varattno > list_length(a->cold->targetList))
        return false;
    if (enable_device_index && a->device_ids && v->varattno == a->device_att &&
        strategy == BTEqualStrategyNumber && (sc_integer_type(v->vartype) || sc_text_type(v->vartype)))
        *devices = make_and_qual(*devices, device_test(a, list_make1(copyObject(key))));
    *program = list_concat(*program, list_make3(int8_const(v->varattno),
                                                int8_const(strategy), key));
    ++a->nfilters;
    return true;
}

static void
push_filters(Query *q, Archive *a)
{
    Oid arg = ANYELEMENTOID;
    Node *devices = NULL;
    List *program = NIL;
    Const *mask;
    bool pushed;

    if (a->unnest || list_length(a->read->args) != 12 || !q->jointree->quals ||
        q->hasSubLinks || q->cteList || q->hasTargetSRFs ||
        ((!enable_late || !enable_projection) && (!enable_device_index || !a->device_ids)) ||
        contain_volatile_functions(q->jointree->quals))
        return;
    a->key_func = LookupFuncName(list_make2(makeString("sensor_compress"),
                                           makeString("_archive_key")), 1, &arg, true);
    if (!OidIsValid(a->key_func) ||
        getExtensionOfObject(ProcedureRelationId, a->key_func) != get_extension_oid("sensor_compress", true) ||
        object_aclcheck(ProcedureRelationId, a->key_func, GetUserId(), ACL_EXECUTE) != ACLCHECK_OK)
        return;
    pushed = collect_filters(a, q->jointree->quals, &program, &devices);
    if (devices)
        a->cold->jointree->quals = make_and_qual(a->cold->jointree->quals, devices);
    mask = list_nth_node(Const, a->read->args, 7);
    if (pushed && enable_late && !mask->constisnull)
        lfirst(list_nth_cell(a->read->args, 9)) = int8_array(program);
    else
        a->text_bounds = NIL;
}

/* Older SQL installations and roles without EXECUTE on either reader
 * keep the original function and privilege checks. */
static Oid
project_reader(Archive *a, const char *aggregate_name)
{
    Oid types[] = {BYTEAOID, ANYARRAYOID, INT4OID, BYTEAOID, INT8ARRAYOID, TEXTARRAYOID};
    Oid aggtypes[] = {BYTEAOID, ANYARRAYOID, INT4OID, BYTEAOID, BOOLOID};
    const char *name = aggregate_name ? aggregate_name : "_archive_project";
    Oid fn;

    if (a->unnest || (!aggregate_name && list_length(a->read->args) != 12) ||
        list_nth_node(Const, a->read->args, 7)->constisnull)
        return InvalidOid;
    fn = LookupFuncName(list_make2(makeString("sensor_compress"), makeString(pstrdup(name))),
                        aggregate_name ? lengthof(aggtypes) : lengthof(types),
                        aggregate_name ? aggtypes : types, true);
    if (!OidIsValid(fn) ||
        getExtensionOfObject(ProcedureRelationId, fn) != get_extension_oid("sensor_compress", true) ||
        object_aclcheck(ProcedureRelationId, a->read->funcid, GetUserId(), ACL_EXECUTE) != ACLCHECK_OK ||
        object_aclcheck(ProcedureRelationId, fn, GetUserId(), ACL_EXECUTE) != ACLCHECK_OK)
        return InvalidOid;
    return fn;
}

static AttrNumber
project_attribute(RangeTblFunction *rtf, String *name, Oid type, int32 typmod, Oid collation)
{
    rtf->funccolnames = lappend(rtf->funccolnames, name);
    rtf->funccoltypes = lappend_oid(rtf->funccoltypes, type);
    rtf->funccoltypmods = lappend_int(rtf->funccoltypmods, typmod);
    rtf->funccolcollations = lappend_oid(rtf->funccolcollations, collation);
    return ++rtf->funccolcount;
}

static AttrNumber
project_var(RangeTblEntry *rows, RangeTblFunction *rtf, Var *v)
{
    return project_attribute(rtf, list_nth(rows->eref->colnames, v->varattno - 1),
                             v->vartype, v->vartypmod, v->varcollid);
}

/* Only unfiltered, built-in integer counts, sums and averages can share
 * a single exact pair per column. Keep native transitions for all others. */
static bool
can_sum_integers(Query *q)
{
    ListCell *lc;

    if (q->jointree->quals)
        return false;
    foreach(lc, q->targetList)
    {
        Aggref *agg = castNode(Aggref, lfirst_node(TargetEntry, lc)->expr);

        switch (agg->aggfnoid)
        {
            case F_COUNT_: case F_COUNT_ANY:
            case F_SUM_INT2: case F_SUM_INT4: case F_SUM_INT8:
            case F_AVG_INT2: case F_AVG_INT4: case F_AVG_INT8:
                break;
            default:
                return false;
        }
    }
    return true;
}

static void
project_aggregate_input(Archive *a, Query *q)
{
    List *args = a->read->args;
    Const *mask = list_nth_node(Const, args, 7);
    RangeTblEntry *rows = linitial_node(RangeTblEntry, a->partials->rtable);
    RangeTblFunction *rtf = linitial_node(RangeTblFunction, rows->functions);
    bytea *bits;
    bool totals;
    Oid fn;
    int width, count = 0;

    if (mask->constisnull)
        return;
    bits = DatumGetByteaP(mask->constvalue);
    width = VARSIZE(bits) - VARHDRSZ;
    totals = can_sum_integers(q);
    for (int i = 0; i < width; ++i)
    {
        if (!VARDATA(bits)[i])
            continue;
        ++count;
        if (!sc_integer_type(list_nth_oid(a->op->colTypes, i)))
            totals = false;
    }
    if (count * 2 > MaxTupleAttributeNumber)
        totals = false;
    if (!count || (!totals && count == width))
        return;
    fn = project_reader(a, totals ? "_archive_integer_totals" : "_archive_aggregate_rows");
    if (!OidIsValid(fn))
        return;
    a->integer_totals = totals;
    a->partials->hasAggs = !totals;
    a->input_map = make_attrmap(width);
    rtf->funccolcount = 0;
    for (int i = 0; i < width; ++i)
    {
        TargetEntry *te;

        if (!VARDATA(bits)[i])
            continue;
        if (totals)
        {
            a->input_map->attnums[i] = project_attribute(
                rtf, makeString(psprintf("n_%d", i+1)), INT4OID, -1, InvalidOid);
            project_attribute(rtf, makeString(psprintf("sum_%d", i+1)), NUMERICOID, -1, InvalidOid);
            continue;
        }
        te = list_nth_node(TargetEntry, a->cold->targetList, i);
        a->input_map->attnums[i] = project_var(rows, rtf, castNode(Var, te->expr));
    }
    rows->eref->colnames = list_copy(rtf->funccolnames);
    a->read->funcid = fn;
    a->read->funcresulttype = RECORDOID;
    a->read->args = list_make5(linitial(args), lsecond(args), list_nth(args, 3),
                               mask, list_nth(args, 8));
}

/* Compact parallel target, name, type, typmod and collation lists in the
 * private query tree. This also works for IntList and OidList. */
static List *
selected_items(List *items, const char *selected)
{
    int kept = 0;

    for (int i = 0; i < list_length(items); ++i)
        if (selected[i])
            *list_nth_cell(items, kept++) = *list_nth_cell(items, i);
    return list_truncate(items, kept);
}

/* An arm with NULL placeholders forces a full-width Nested Loop and an
 * extra Subquery Scan above it. Keep both UNION ALL arms narrow. A simple
 * outer projection preserves the view's original attribute numbers without
 * touching the caller's grouping expressions or any permission checks. */
static void
narrow_union(Archive *a, const char *selected, int width)
{
    RangeTblEntry *left = rt_fetch(1, a->set->rtable);
    RangeTblEntry *right = rt_fetch(2, a->set->rtable);
    Query *outer;
    RangeTblRef *ref;
    ParseState *state;
    ParseNamespaceItem *item;
    int pos = 0;

    if (a->op->groupClauses || list_length(a->op->colTypes) != width ||
        list_length(a->op->colTypmods) != width || list_length(a->op->colCollations) != width ||
        list_length(left->eref->colnames) != width || list_length(right->eref->colnames) != width)
        return;
    for (int i = 0; i < width; ++i)
    {
        TargetEntry *te = list_nth_node(TargetEntry, a->set->targetList, i);
        TargetEntry *hot = list_nth_node(TargetEntry, a->hot->targetList, i);
        Var *v = (Var *) te->expr;

        if (te->resjunk || hot->resjunk || !IsA(hot->expr, Var) ||
            !IsA(v, Var) || v->varno != 1 || v->varattno != i+1 || v->varlevelsup)
            return;
    }
    outer = makeNode(Query);
    outer->commandType = CMD_SELECT;
    for (int i = 0; i < width; ++i)
    {
        TargetEntry *te = list_nth_node(TargetEntry, a->set->targetList, i);
        Var *v = (Var *) te->expr;
        Expr *value;

        if (selected[i])
        {
            ++pos;
            te->resno = pos;
            v->varattno = v->varattnosyn = pos;
            list_nth_node(TargetEntry, a->hot->targetList, i)->resno = pos;
            list_nth_node(TargetEntry, a->cold->targetList, i)->resno = pos;
            value = (Expr *) copyObject(v);
        }
        else
            value = (Expr *) makeNullConst(v->vartype, v->vartypmod, v->varcollid);
        outer->targetList = lappend(outer->targetList,
                                    makeTargetEntry(value, i+1, te->resname, false));
    }
    a->hot->targetList = selected_items(a->hot->targetList, selected);
    a->cold->targetList = selected_items(a->cold->targetList, selected);
    a->set->targetList = selected_items(a->set->targetList, selected);
    a->op->colTypes = selected_items(a->op->colTypes, selected);
    a->op->colTypmods = selected_items(a->op->colTypmods, selected);
    a->op->colCollations = selected_items(a->op->colCollations, selected);
    left->eref->colnames = selected_items(left->eref->colnames, selected);
    right->eref->colnames = selected_items(right->eref->colnames, selected);

    state = make_parsestate(NULL);
    item = addRangeTableEntryForSubquery(state, a->set, makeAlias("__sc_columns", NIL),
                                        false, true);
    outer->rtable = list_make1(item->p_rte);
    ref = makeNode(RangeTblRef);
    ref->rtindex = 1;
    outer->jointree = makeFromExpr(list_make1(ref), NULL);
    a->view->subquery = outer;
    free_parsestate(state);
}

/* Describe only the selected columns to FunctionScan. */
static void
project_rows(Archive *a)
{
    RangeTblEntry *rows = rt_fetch(2, a->cold->rtable);
    RangeTblFunction *rtf = linitial_node(RangeTblFunction, rows->functions);
    JoinExpr *join = linitial_node(JoinExpr, a->cold->jointree->fromlist);
    List *args = a->read->args;
    Const *mask = list_nth_node(Const, args, 7);
    const char *selected = VARDATA(DatumGetByteaP(mask->constvalue));
    int width = list_length(a->cold->targetList);
    int count = 0;
    Expr *bounds;
    ListCell *cell;

    for (int i = 0; i < width; ++i)
        count += selected[i] != 0;
    if (!count || (count == width && !a->text_bounds))
        return;
    if (a->text_bounds)
    {
        ArrayExpr *array = makeNode(ArrayExpr);

        array->array_typeid = TEXTARRAYOID;
        array->array_collid = DEFAULT_COLLATION_OID;
        array->element_typeid = TEXTOID;
        array->elements = a->text_bounds;
        array->location = -1;
        bounds = (Expr *) array;
    }
    else
        bounds = (Expr *) makeNullConst(TEXTARRAYOID, -1, DEFAULT_COLLATION_OID);
    a->read->funcid = a->project_func;
    a->read->funcresulttype = RECORDOID;
    a->read->args = list_make5(linitial(args), lsecond(args), list_nth(args, 3),
                               mask, list_nth(args, 9));
    a->read->args = lappend(a->read->args, bounds);
    rtf->funccolcount = 0;
    foreach(cell, a->cold->targetList)
    {
        TargetEntry *te = lfirst_node(TargetEntry, cell);
        Var *v = (Var *) te->expr;

        if (!selected[v->varattno - 1])
        {
            te->expr = (Expr *) makeNullConst(v->vartype, v->vartypmod, v->varcollid);
            continue;
        }
        v->varnosyn = v->varno;
        v->varattno = v->varattnosyn = project_var(rows, rtf, v);
    }
    rows->eref->colnames = list_copy(rtf->funccolnames);
    /* The matched CROSS JOIN has no quals or references to its join RTE.
     * Keep both inputs and their indexes, discard the old alias mapping. */
    a->cold->jointree->fromlist = list_make2(join->larg, join->rarg);
    a->cold->rtable = list_truncate(a->cold->rtable, 2);
    if (count < width)
        narrow_union(a, selected, width);
}

/* PostgreSQL retains the final aggregate, DISTINCT, HAVING, ordering and
 * LIMIT. Only the two inputs of the matched UNION ALL become partial
 * states. Do all work on a private copy; a failed match discards it. */
typedef struct
{
    Archive *a;
    Expr *hot[SG_MAX_FIELDS];
    ScGroupOp op[SG_MAX_FIELDS];
    int att[SG_MAX_FIELDS];
    int width;
    int distinct;
    int filter;
    int sums;
    Const *pattern, *replacement;
    bool failed;
} GroupBuild;

static bool
can_execute(Oid fn)
{
    return OidIsValid(fn) &&
        object_aclcheck(ProcedureRelationId, fn, GetUserId(), ACL_EXECUTE) == ACLCHECK_OK;
}

static int
group_source(GroupBuild *b, Node *node)
{
    Var *v;
    TargetEntry *te;

    if (!IsA(node, Var))
        return 0;
    v = (Var *) node;
    if (v->varno != 1 || v->varlevelsup || v->varattno <= 0 ||
        v->varattno > list_length(b->a->hot->targetList))
        return 0;
    te = list_nth_node(TargetEntry, b->a->hot->targetList, v->varattno-1);
    if (te->resjunk || !IsA(te->expr, Var) ||
        exprType((Node *) te->expr) != v->vartype ||
        exprTypmod((Node *) te->expr) != v->vartypmod ||
        exprCollation((Node *) te->expr) != v->varcollid)
        return 0;
    return v->varattno;
}

static Expr *
hot_column(GroupBuild *b, int att)
{
    return copyObject(list_nth_node(TargetEntry, b->a->hot->targetList, att-1)->expr);
}

static Expr *
group_field(GroupBuild *b, ScGroupOp op, int att, Expr *hot)
{
    int j;

    for (j = 0; j < b->width; ++j)
        if (b->op[j] == op && b->att[j] == att)
            break;
    if (j == SG_MAX_FIELDS)
    {
        b->failed = true;
        return hot;
    }
    if (j == b->width)
    {
        b->op[j] = op;
        b->att[j] = att;
        b->hot[j] = hot;
        b->width++;
    }
    return (Expr *) makeVar(1, j+1, exprType((Node *) hot), exprTypmod((Node *) hot),
                             exprCollation((Node *) hot), 0);
}

static bool
group_key_type(Node *expr)
{
    Oid type = exprType(expr);
    Oid coll = exprCollation(expr);

    return sc_integer_type(type) ||
        (sc_text_type(type) && OidIsValid(coll) && get_collation_isdeterministic(coll));
}

static bool
group_key(GroupBuild *b, ListCell *lc, Oid regex)
{
    Node *key = lfirst(lc);
    FuncExpr *fn;
    int att;
    ScGroupOp op;
    Expr *hot;

    if (IsA(key, Const))
        return true;
    att = group_source(b, key);
    if (att && group_key_type(key))
    {
        lfirst(lc) = group_field(b, SG_KEY, att, hot_column(b, att));
        return true;
    }
    if (!IsA(key, FuncExpr))
        return false;
    fn = (FuncExpr *) key;
    if (!can_execute(fn->funcid))
        return false;
    if (fn->funcid == F_EXTRACT_TEXT_TIMESTAMP && list_length(fn->args) == 2 &&
        IsA(linitial(fn->args), Const))
    {
        Const *unit = linitial_node(Const, fn->args);

        att = group_source(b, lsecond(fn->args));
        if (!att || unit->constisnull || unit->consttype != TEXTOID ||
            strcmp(TextDatumGetCString(unit->constvalue), "minute") != 0)
            return false;
        op = SG_MINUTE;
        hot = (Expr *) copyObject(fn);
        lsecond(((FuncExpr *) hot)->args) = hot_column(b, att);
    }
    else if (fn->funcid == regex && list_length(fn->args) == 3 && !b->pattern &&
             fn->inputcollid == DEFAULT_COLLATION_OID &&
             fn->funccollid == DEFAULT_COLLATION_OID &&
             IsA(lsecond(fn->args), Const) && IsA(lthird(fn->args), Const) &&
             can_execute(F_REGEXP_REPLACE_TEXT_TEXT_TEXT) &&
             getExtensionOfObject(ProcedureRelationId, regex) == get_extension_oid("sensor_compress", true))
    {
        att = group_source(b, text_arg(linitial(fn->args)));
        b->pattern = lsecond_node(Const, fn->args);
        b->replacement = lthird_node(Const, fn->args);
        if (!att || b->pattern->constisnull || b->replacement->constisnull ||
            !get_collation_isdeterministic(DEFAULT_COLLATION_OID))
            return false;
        op = SG_REGEX;
        hot = (Expr *) copyObject(fn);
        linitial(((FuncExpr *) hot)->args) = cast_value(hot_column(b, att), TEXTOID);
    }
    else
        return false;
    lfirst(lc) = group_field(b, op, att, hot);
    return true;
}

static int
distinct_key(GroupBuild *b, Aggref *agg)
{
    Node *arg;

    if (agg->aggfnoid != F_COUNT_ANY || list_length(agg->aggdistinct) != 1 ||
        agg->aggfilter || agg->aggorder || agg->aggdirectargs || agg->agglevelsup ||
        list_length(agg->args) != 1)
        return 0;
    arg = (Node *) linitial_node(TargetEntry, agg->args)->expr;
    if (!group_key_type(arg))
        return 0;
    return group_source(b, arg);
}

static Expr *
group_transition(GroupBuild *b, Aggref *agg)
{
    Expr *arg, *hot, *partial_sum, *total, *count;
    ScGroupOp op = SG_SUM;
    int att;
    Oid fn = agg->aggfnoid;

    if (!can_execute(fn))
        return NULL;
    if (agg->aggdistinct)
    {
        Aggref *out;

        if (!b->distinct || distinct_key(b, agg) != b->distinct)
            return NULL;
        /* Different blocks and hot rows may contain the same pair. Never
         * sum local distinct counts. Keep PostgreSQL's original DISTINCT. */
        out = copyObject(agg);
        linitial_node(TargetEntry, out->args)->expr =
            group_field(b, SG_DISTINCT, b->distinct, hot_column(b, b->distinct));
        return (Expr *) out;
    }
    if (!plain_aggregate(agg) || !can_execute(F_SUM_INT4))
        return NULL;
    if (fn == F_COUNT_ && agg->aggstar)
        return aggregate(agg, F_SUM_INT4, INT8OID,
                         group_field(b, SG_COUNT, 0, int4_const(1)));
    if (list_length(agg->args) != 1)
        return NULL;
    arg = linitial_node(TargetEntry, agg->args)->expr;
    att = group_source(b, (Node *) arg);
    if (fn == F_MIN_TEXT && att && agg->inputcollid == DEFAULT_COLLATION_OID &&
        get_collation_isdeterministic(DEFAULT_COLLATION_OID))
        return aggregate(agg, fn, TEXTOID, group_field(b, SG_MIN, att, hot_column(b, att)));
    if ((fn != F_SUM_INT2 && fn != F_SUM_INT4 && fn != F_AVG_INT2 && fn != F_AVG_INT4) ||
        !can_execute(F_SUM_INT8) || !can_execute(F_NUMERIC_INT8) || !can_execute(F_INT8_NUMERIC))
        return NULL;
    if (att)
    {
        ++b->sums;
        hot = hot_column(b, att);
    }
    else if (fn == F_AVG_INT4 && IsA(arg, FuncExpr) && enable_text_reuse)
    {
        FuncExpr *length = (FuncExpr *) arg;
        Oid type = TEXTOID;
        Oid helper = LookupFuncName(list_make2(makeString("sensor_compress"),
                                               makeString("_archive_length")), 1, &type, true);

        if (length->funcid != helper || !can_execute(helper) ||
            getExtensionOfObject(ProcedureRelationId, helper) != get_extension_oid("sensor_compress", true) ||
            list_length(length->args) != 1)
            return NULL;
        att = group_source(b, text_arg(linitial(length->args)));
        if (!att)
            return NULL;
        op = SG_LENGTH;
        hot = copyObject(arg);
        linitial(((FuncExpr *) hot)->args) = cast_value(hot_column(b, att), TEXTOID);
    }
    else
        return NULL;
    partial_sum = group_field(b, op, att, cast_value(hot, INT8OID));
    total = aggregate(agg, F_SUM_INT8, NUMERICOID, partial_sum);
    if (fn == F_SUM_INT2 || fn == F_SUM_INT4)
        return cast_value(total, INT8OID);
    if (!can_execute(F_NUMERIC_DIV))
        return NULL;
    count = group_field(b, SG_NONNULL, att, one_row(b->a->hot, att, NVALUES, INT4OID));
    /* SUM remains NULL for an all-NULL group, so strict numeric division
     * never divides a non-null numerator by a zero count. */
    return call2(F_NUMERIC_DIV, NUMERICOID, total,
                 cast_value(aggregate(agg, F_SUM_INT4, INT8OID, count), NUMERICOID));
}

static Node *
group_mutate(Node *node, GroupBuild *b)
{
    if (!node || b->failed)
        return node;
    if (IsA(node, Aggref))
    {
        Expr *expr = group_transition(b, (Aggref *) node);

        if (!expr)
            b->failed = true;
        return expr ? (Node *) expr : node;
    }
    if (IsA(node, Var))
    {
        Var *v = (Var *) node;

        if (v->varno != 2 || v->varlevelsup || v->varattno <= 0)
            b->failed = true;
        return node;
    }
    if (IsA(node, Query) || IsA(node, SubLink) || IsA(node, GroupingFunc))
    {
        b->failed = true;
        return node;
    }
    return expression_tree_mutator(node, group_mutate, b);
}

static bool
group_filter(GroupBuild *b, Node *qual)
{
    OpExpr *op;
    Const *rhs;
    int att;

    if (!qual)
        return true;
    if (!IsA(qual, OpExpr) || !enable_late)
        return false;
    op = (OpExpr *) qual;
    if (get_opcode(op->opno) != F_TEXTNE || !can_execute(F_TEXTNE) ||
        !OidIsValid(op->inputcollid) || !get_collation_isdeterministic(op->inputcollid) ||
        list_length(op->args) != 2 || !IsA(lsecond(op->args), Const))
        return false;
    rhs = lsecond_node(Const, op->args);
    att = group_source(b, text_arg(linitial(op->args)));
    if (!att || rhs->consttype != TEXTOID || rhs->constisnull ||
        VARSIZE_ANY_EXHDR(DatumGetTextPP(rhs->constvalue)) != 0)
        return false;
    b->filter = att;
    b->a->hot->jointree->quals = copyObject(qual);
    linitial(((OpExpr *) b->a->hot->jointree->quals)->args) =
        cast_value(hot_column(b, att), TEXTOID);
    return true;
}

/* Rebuild both narrow arms together. Retain the original view RTE, locks,
 * permission records, snapshot and lateral dependency on the block row. */
static void
group_arms(GroupBuild *b, Oid reader)
{
    Archive *a = b->a;
    RangeTblEntry *rows = rt_fetch(2, a->cold->rtable);
    RangeTblFunction *rtf = linitial_node(RangeTblFunction, rows->functions);
    JoinExpr *join = linitial_node(JoinExpr, a->cold->jointree->fromlist);
    List *args = a->read->args;
    ArrayExpr *program = makeNode(ArrayExpr);

    program->array_typeid = INT4ARRAYOID;
    program->element_typeid = INT4OID;
    program->location = -1;
    a->hot->targetList = a->cold->targetList = a->set->targetList = NIL;
    a->op->colTypes = a->op->colTypmods = a->op->colCollations = NIL;
    rtf->funccolcount = 0;
    for (int j = 0; j < b->width; ++j)
    {
        Expr *hot = b->hot[j];
        Oid type = exprType((Node *) hot);
        int32 mod = exprTypmod((Node *) hot);
        Oid coll = exprCollation((Node *) hot);
        char *name = psprintf("__sc_group_%d", j+1);
        Expr *cold = (Expr *) makeVar(2, j+1, type, mod, coll, 0);
        Expr *set = (Expr *) makeVar(1, j+1, type, mod, coll, 0);

        program->elements = lappend(program->elements, int4_const(b->op[j]));
        program->elements = lappend(program->elements, int4_const(b->att[j]));
        project_attribute(rtf, makeString(name), type, mod, coll);
        a->hot->targetList = lappend(a->hot->targetList, makeTargetEntry(hot, j+1, name, false));
        a->cold->targetList = lappend(a->cold->targetList, makeTargetEntry(cold, j+1, name, false));
        a->set->targetList = lappend(a->set->targetList, makeTargetEntry(set, j+1, name, false));
        a->op->colTypes = lappend_oid(a->op->colTypes, type);
        a->op->colTypmods = lappend_int(a->op->colTypmods, mod);
        a->op->colCollations = lappend_oid(a->op->colCollations, coll);
    }
    a->view->eref->colnames = list_copy(rtf->funccolnames);
    rows->eref->colnames = list_copy(rtf->funccolnames);
    rt_fetch(1, a->set->rtable)->eref->colnames = list_copy(rtf->funccolnames);
    rt_fetch(2, a->set->rtable)->eref->colnames = list_copy(rtf->funccolnames);
    a->read->funcid = reader;
    a->read->funcresulttype = RECORDOID;
    a->read->inputcollid = DEFAULT_COLLATION_OID;
    a->read->args = list_make5(linitial(args), lsecond(args), list_nth(args, 3),
                               program, int4_const(b->filter));
    a->read->args = lappend(a->read->args, b->pattern ? b->pattern :
                            makeNullConst(TEXTOID, -1, DEFAULT_COLLATION_OID));
    a->read->args = lappend(a->read->args, b->replacement ? b->replacement :
                            makeNullConst(TEXTOID, -1, DEFAULT_COLLATION_OID));
    a->cold->jointree->fromlist = list_make2(join->larg, join->rarg);
    a->cold->rtable = list_truncate(a->cold->rtable, 2);
}

static bool
rewrite_groups(Query *q)
{
#if PG_VERSION_NUM >= 180000
    Oid types[] = {BYTEAOID, ANYARRAYOID, INT4OID, INT4ARRAYOID, INT4OID, TEXTOID, TEXTOID};
    Oid texttypes[] = {TEXTOID, TEXTOID, TEXTOID};
    Oid reader, regex;
    Archive a = {0};
    GroupBuild b = {.a = &a};
    ListCell *lc;

    if (q->groupingSets || q->hasWindowFuncs || q->hasSubLinks || q->hasTargetSRFs ||
        q->distinctClause || q->cteList || q->rowMarks || !match_archive(q, &a) ||
        a.unnest || list_length(a.read->args) != 12 || a.op->groupClauses ||
        !can_execute(a.read->funcid) || !group_filter(&b, q->jointree->quals))
        return false;
    reader = LookupFuncName(list_make2(makeString("sensor_compress"), makeString("_archive_group")),
                            lengthof(types), types, true);
    if (!can_execute(reader) ||
        getExtensionOfObject(ProcedureRelationId, reader) != get_extension_oid("sensor_compress", true))
        return false;
    regex = LookupFuncName(list_make2(makeString("sensor_compress"),
                                      makeString("_archive_regexp_replace")), 3, texttypes, true);
    if (q->groupClause)
    {
        RangeTblEntry *group;

        if (list_length(q->rtable) != 2)
            return false;
        group = lsecond_node(RangeTblEntry, q->rtable);
        if (group->rtekind != RTE_GROUP)
            return false;
        foreach(lc, group->groupexprs)
            if (!group_key(&b, lc, regex))
                return false;
        if (!b.width)
            return false;
    }
    foreach(lc, q->targetList)
    {
        TargetEntry *te = lfirst_node(TargetEntry, lc);

        if (IsA(te->expr, Aggref) && ((Aggref *) te->expr)->aggdistinct)
        {
            int att = distinct_key(&b, (Aggref *) te->expr);

            if (!att || (b.distinct && b.distinct != att))
                return false;
            b.distinct = att;
            (void) group_field(&b, SG_DISTINCT, att, hot_column(&b, att));
        }
        else if (!q->groupClause)
            return false;
    }
    if (!b.width || b.width > SG_MAX_KEYS || (!q->groupClause && q->havingQual))
        return false;
    q->targetList = (List *) group_mutate((Node *) q->targetList, &b);
    q->havingQual = group_mutate(q->havingQual, &b);
    /* Without DISTINCT, widening several plain integer transitions can
     * increase spill on high-cardinality inputs. Retain deferred means. */
    if (b.failed || (!b.distinct && b.sums > 1))
        return false;
    q->jointree->quals = NULL;
    group_arms(&b, reader);
    return true;
#else
    return false;
#endif
}

static PlannedStmt *
archive_planner(Query *parse, const char *text, int options, ParamListInfo params)
{
    int topn = 0;

    if ((enable_archive_stats || enable_projection || enable_device_index) &&
        parse->commandType == CMD_SELECT &&
        parse->jointree &&
        one_source(parse) &&
        linitial_node(RangeTblEntry, parse->rtable)->rtekind == RTE_SUBQUERY &&
        linitial_node(RangeTblEntry, parse->rtable)->relkind == RELKIND_VIEW)
    {
        Query *candidate = copyObject(parse);

        Archive a = {0};

        if (match_archive(candidate, &a))
        {
            reuse_group_text(candidate);
            if (sc_enable_groups && enable_archive_stats && enable_projection &&
                candidate->hasAggs && (candidate->groupClause ||
                (list_length(candidate->targetList) == 1 &&
                 IsA(linitial_node(TargetEntry, candidate->targetList)->expr, Aggref) &&
                 ((Aggref *) linitial_node(TargetEntry, candidate->targetList)->expr)->aggdistinct)))
            {
                topn = sc_topn_limit(candidate);
                if (!topn)
                {
                    Query *trial = copyObject(candidate);

                    if (rewrite_groups(trial))
                    {
                        parse = trial;
                        goto planned;
                    }
                }
            }
            defer_group_means(candidate);
            project_columns(candidate, &a);
            if (!(enable_archive_stats && candidate->hasAggs && simple_select(candidate) &&
                  rewrite_aggregates(candidate, a)))
            {
                a.project_func = project_reader(&a, NULL);
                if (candidate->jointree->quals)
                {
                    if (enable_archive_stats && !contain_volatile_functions(candidate->jointree->quals))
                        a.cold->jointree->quals = block_filter(&a, candidate->jointree->quals);
                    push_filters(candidate, &a);
                }
                if (OidIsValid(a.project_func))
                    project_rows(&a);
            }
            parse = candidate;
        }
    }
planned:
    if (topn)
        return sc_plan_topn(previous_planner, parse, text, options, params, topn);
    if (previous_planner)
        return previous_planner(parse, text, options, params);
    return standard_planner(parse, text, options, params);
}

/* Most bytes reside in TOAST. The main fork alone is often too small for
 * PostgreSQL to propose a parallel scan, even with thousands of streams.
 * Offer a partial path for the exact LATERAL input only. Leave serial and
 * index paths, costs, snapshots and worker allocation to the core planner. */
static void
archive_paths(PlannerInfo *root, RelOptInfo *rel, Index rti, RangeTblEntry *rte)
{
    ListCell *cell;

    if (previous_paths)
        previous_paths(root, rel, rti, rte);
    if (!parallel_min_blocks || !parallel_max_workers || !max_parallel_workers_per_gather ||
        rte->rtekind != RTE_RELATION || rte->relkind != RELKIND_RELATION ||
        rte->tablesample || !rel->consider_parallel || rel->partial_pathlist ||
        rel->lateral_relids || rel->rel_parallel_workers >= 0 ||
        rel->rows < parallel_min_blocks || rel->pages < 2 || IS_DUMMY_REL(rel))
        return;
    foreach(cell, root->parse->rtable)
    {
        RangeTblEntry *other = lfirst_node(RangeTblEntry, cell);
        RangeTblFunction *rtf;
        FuncExpr *fn;
        Var *payload;
        bool projected;
        int workers;

        if (other->rtekind != RTE_FUNCTION || !other->lateral ||
            list_length(other->functions) != 1)
            continue;
        rtf = linitial_node(RangeTblFunction, other->functions);
        if (!IsA(rtf->funcexpr, FuncExpr))
            continue;
        fn = (FuncExpr *) rtf->funcexpr;
        projected = list_length(fn->args) == 6 &&
            strcmp(get_func_name(fn->funcid), "_archive_project") == 0;
        if ((!projected && ((list_length(fn->args) != 9 && list_length(fn->args) != 12) ||
                            strcmp(get_func_name(fn->funcid), "_archive_rows"))) ||
            !IsA(linitial(fn->args), Var) ||
            get_func_namespace(fn->funcid) != get_namespace_oid("sensor_compress", true) ||
            getExtensionOfObject(ProcedureRelationId, fn->funcid) != get_extension_oid("sensor_compress", true))
            continue;
        payload = linitial_node(Var, fn->args);
        if (payload->varno != rti || payload->varattno != 7 || payload->varlevelsup)
            continue;
        if (!projected)
        {
            Node *stub = list_nth(fn->args, 8);

            if (!IsA(stub, Const) || ((Const *) stub)->constisnull ||
                DatumGetBool(((Const *) stub)->constvalue))
                continue;
        }
        workers = Min(max_parallel_workers_per_gather, parallel_max_workers);
        workers = (int) Min(rel->rows / parallel_min_blocks + 1, workers);
        add_partial_path(rel, create_seqscan_path(root, rel, NULL, workers));
        break;
    }
}

PGDLLEXPORT void _PG_init(void);

void
_PG_init(void)
{
    DefineCustomBoolVariable("sensor_compress.enable_archive_stats",
                             "Use block statistics for archive pruning and simple aggregates.",
                             NULL, &enable_archive_stats, true, PGC_USERSET,
                             0, NULL, NULL, NULL);
    sc_init_columns();
    sc_init_topn();
    DefineCustomBoolVariable("sensor_compress.enable_archive_text_reuse",
                             "Reuse repeated built-in text computations within a grouped query.",
                             NULL, &enable_text_reuse, true, PGC_USERSET, 0, NULL, NULL, NULL);
    DefineCustomIntVariable("sensor_compress.archive_parallel_max_workers",
                            "Cap workers on the extra archive scan path (0 disables this path).",
                            NULL, &parallel_max_workers, 4, 0, 4, PGC_USERSET, 0, NULL, NULL, NULL);
    DefineCustomBoolVariable("sensor_compress.enable_archive_late_materialization",
                             "Select qualifying archive row numbers before decoding output columns.",
                             NULL, &enable_late, true, PGC_USERSET, 0, NULL, NULL, NULL);
    DefineCustomBoolVariable("sensor_compress.enable_archive_device_index",
                             "Use exact device membership to prune archive blocks.",
                             NULL, &enable_device_index, true, PGC_USERSET, 0, NULL, NULL, NULL);
    DefineCustomIntVariable("sensor_compress.archive_parallel_min_blocks",
                            "Minimum estimated blocks for an extra parallel path (0 disables).",
                            NULL, &parallel_min_blocks, 64, 0, INT_MAX, PGC_USERSET,
                            0, NULL, NULL, NULL);
    previous_paths = set_rel_pathlist_hook;
    set_rel_pathlist_hook = archive_paths;
    DefineCustomBoolVariable("sensor_compress.enable_archive_projection",
                             "Fetch only required archive columns when safe.",
                             NULL, &enable_projection, true, PGC_USERSET,
                             0, NULL, NULL, NULL);
    previous_planner = planner_hook;
    planner_hook = archive_planner;
}
