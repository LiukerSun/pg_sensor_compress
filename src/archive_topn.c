/* Exact count-ranked groups over a bounded, projected integer input.
 *
 * Keep PostgreSQL's original Aggregate, Sort and Limit. The scan below
 * Aggregate sees the entire Append, including hot rows. It either replays
 * every row of the winning keys, or every input row in original order.
 * It never estimates counts or runs the child twice on a budget miss.
 */
#include "postgres.h"
#include "archive_topn.h"
#include "archive_group.h"
#include "codec.h"

#include "commands/explain.h"
#include "commands/explain_format.h"
#include "common/hashfn.h"
#include "executor/executor.h"
#include "miscadmin.h"
#include "nodes/extensible.h"
#include "nodes/makefuncs.h"
#include "nodes/nodeFuncs.h"
#include "optimizer/optimizer.h"
#include "utils/fmgroids.h"
#include "utils/guc.h"
#include "utils/lsyscache.h"
#include "utils/memutils.h"

#define TOPN_COLS 8
#define TOPN_KEYS 4
#define TOPN_MAX 1024
#define TOPN_NAME "Archive Top-N"

static int topn_kb;
static create_upper_paths_hook_type previous_upper;

typedef struct
{
    Query *query;
    int limit;
} TopRequest;

static TopRequest active;

static struct
{
    uint64 scans, inputs, groups, winners, outputs, fallbacks;
    Size peak;
} counters;

typedef struct
{
    CustomScanState css;
    PlanState *child;
    int limit;
    int key_mask;
    int width;
    int key_bytes;
    int offsets[TOPN_COLS];
    int lengths[TOPN_COLS];
    int stride;
    int capacity;
    Size bytes;
    int *directory;
    int mask;
    int *counts;
    int *owner;
    int *heap;
    char *rows;
    int buffered, cursor;
    int groups, winners;
    uint64 inputs, outputs;
    bool built, fallback;
} TopState;

static Plan *top_plan(PlannerInfo *, RelOptInfo *, CustomPath *, List *, List *, List *);
static Node *top_create(CustomScan *);
static void top_begin(CustomScanState *, EState *, int);
static TupleTableSlot *top_exec(CustomScanState *);
static void top_end(CustomScanState *);
static void top_rescan(CustomScanState *);
static void top_explain(CustomScanState *, List *, ExplainState *);

static const CustomPathMethods path_methods = {
    .CustomName = TOPN_NAME,
    .PlanCustomPath = top_plan
};
static const CustomScanMethods scan_methods = {
    .CustomName = TOPN_NAME,
    .CreateCustomScanState = top_create
};
static const CustomExecMethods exec_methods = {
    .CustomName = TOPN_NAME,
    .BeginCustomScan = top_begin,
    .ExecCustomScan = top_exec,
    .EndCustomScan = top_end,
    .ReScanCustomScan = top_rescan,
    .ExplainCustomScan = top_explain
};

/* Restrict the grouping expressions as well as the transition inputs.
 * Integer arithmetic is still evaluated by the child on every input row. */
static bool
integer_keys(Query *q)
{
    RangeTblEntry *group;
    ListCell *lc;

    if (list_length(q->rtable) != 2)
        return false;
    group = lsecond_node(RangeTblEntry, q->rtable);
    if (group->rtekind != RTE_GROUP)
        return false;
    foreach(lc, group->groupexprs)
    {
        Node *expr = lfirst(lc);
        OpExpr *op;
        Oid fn;

        if (!sc_integer_type(exprType(expr)))
            return false;
        if (IsA(expr, Var))
            continue;
        if (!IsA(expr, OpExpr))
            return false;
        op = (OpExpr *) expr;
        fn = get_opcode(op->opno);
        if ((fn != F_INT2PL && fn != F_INT4PL && fn != F_INT8PL &&
             fn != F_INT2MI && fn != F_INT4MI && fn != F_INT8MI) ||
            list_length(op->args) != 2 || !IsA(linitial(op->args), Var) ||
            !IsA(lsecond(op->args), Const))
            return false;
    }
    return true;
}

/* For composite integer keys only. Keep the single-key block path.
 * No grouping sets, filtered/ordered aggregates, tiebreakers,
 * WITH TIES or variable bounds. Only built-in count(*) determines rank. */
int
sc_topn_limit(Query *q)
{
    SortGroupClause *sort;
    Const *limit;
    int64 n;
    bool ranked = false;
    ListCell *lc;

    if (!topn_kb || list_length(q->groupClause) < 2 || list_length(q->groupClause) > TOPN_KEYS ||
        list_length(q->sortClause) != 1 || q->groupingSets || q->havingQual ||
        q->jointree->quals || q->distinctClause || q->hasWindowFuncs ||
        q->hasTargetSRFs || q->hasSubLinks || q->cteList || q->rowMarks ||
        q->limitOffset || q->limitOption != LIMIT_OPTION_COUNT ||
        !q->limitCount || !integer_keys(q))
        return 0;
    /* LIMIT 10 parses as the implicit int4-to-int8 conversion. Do not
     * evaluate arbitrary expressions or substitute a bound parameter. */
    if (IsA(q->limitCount, Const))
    {
        limit = (Const *) q->limitCount;
        if (limit->constisnull || limit->consttype != INT8OID)
            return 0;
        n = DatumGetInt64(limit->constvalue);
    }
    else if (IsA(q->limitCount, FuncExpr))
    {
        FuncExpr *fn = (FuncExpr *) q->limitCount;

        if (fn->funcid != F_INT8_INT4 || list_length(fn->args) != 1 ||
            !IsA(linitial(fn->args), Const))
            return 0;
        limit = linitial_node(Const, fn->args);
        if (limit->constisnull || limit->consttype != INT4OID)
            return 0;
        n = DatumGetInt32(limit->constvalue);
    }
    else
        return 0;
    if (n <= 0 || n > TOPN_MAX)
        return 0;
    sort = linitial_node(SortGroupClause, q->sortClause);
    if (get_opcode(sort->sortop) != F_INT8GT)
        return 0;
    foreach(lc, q->targetList)
    {
        TargetEntry *te = lfirst_node(TargetEntry, lc);
        Aggref *a;

        if (IsA(te->expr, Var))
        {
            if (((Var *) te->expr)->varno != 2 || !sc_integer_type(exprType((Node *) te->expr)))
                return 0;
            continue;
        }
        if (!IsA(te->expr, Aggref))
            return 0;
        a = (Aggref *) te->expr;
        if (a->aggdistinct || a->aggorder || a->aggfilter || a->aggdirectargs || a->agglevelsup)
            return 0;
        if (a->aggfnoid == F_COUNT_ && a->aggstar)
        {
            if (te->ressortgroupref == sort->tleSortGroupRef)
                ranked = true;
        }
        else if ((a->aggfnoid != F_SUM_INT2 && a->aggfnoid != F_SUM_INT4 &&
                  a->aggfnoid != F_AVG_INT2 && a->aggfnoid != F_AVG_INT4) ||
                 list_length(a->args) != 1 ||
                 !IsA(linitial_node(TargetEntry, a->args)->expr, Var))
            return 0;
    }
    return ranked ? (int) n : 0;
}

/* A nested planner invocation must not inherit a limit. The identity check
 * also declines the optimization when another hook replaces the Query. */
PlannedStmt *
sc_plan_topn(planner_hook_type planner, Query *query, const char *text,
             int options, ParamListInfo params, int limit)
{
    TopRequest saved = active;
    PlannedStmt *result;

    active.query = query;
    active.limit = limit;
    PG_TRY();
    {
        result = planner ? planner(query, text, options, params) :
            standard_planner(query, text, options, params);
    }
    PG_FINALLY();
    {
        active = saved;
    }
    PG_END_TRY();
    return result;
}

/* Budget the directory at <= 2/3 occupancy. Use the same bound when
 * planning and executing, as a prepared statement's work_mem can change. */
static int
top_capacity(int limit, int stride, int *buckets)
{
    int budget = Min(work_mem, topn_kb) * 1024;
    int fixed = limit * sizeof(int);
    int unit = stride + 2 * sizeof(int);
    int best = 0;

    for (int b = 32; b <= budget / (int) sizeof(int); b *= 2)
    {
        int left = budget - fixed - b * (int) sizeof(int);
        int n = Min(left / unit, b * 2 / 3);

        if (n > best)
        {
            best = n;
            *buckets = b;
        }
    }
    return best > limit ? best : 0;
}

/* At this point PostgreSQL has already chosen the projection needed by
 * the aggregate, including evaluated integer expressions. Match its real
 * grouping references, not the order in the SQL target list. */
static int
key_mask(AggPath *agg)
{
    PathTarget *target = agg->subpath->pathtarget;
    ListCell *lc;
    int mask = 0;
    int stride = 2;
    int buckets;

    if (!target->sortgrouprefs || list_length(target->exprs) > TOPN_COLS ||
        !agg->groupClause || list_length(agg->groupClause) > TOPN_KEYS)
        return 0;
    foreach(lc, target->exprs)
    {
        Oid type = exprType(lfirst(lc));

        if (!sc_integer_type(type))
            return 0;
        stride += get_typlen(type);
    }
    if (agg->subpath->rows >= top_capacity(active.limit, stride, &buckets))
        return 0;
    foreach(lc, agg->groupClause)
    {
        SortGroupClause *cl = lfirst_node(SortGroupClause, lc);
        Oid eq = get_opcode(cl->eqop);
        int pos;

        if (!cl->tleSortGroupRef || (eq != F_INT2EQ && eq != F_INT4EQ && eq != F_INT8EQ))
            return 0;
        for (pos = 0; pos < list_length(target->exprs); ++pos)
            if (target->sortgrouprefs[pos] == cl->tleSortGroupRef)
                break;
        if (pos == list_length(target->exprs) || (mask & (1 << pos)))
            return 0;
        mask |= 1 << pos;
    }
    return mask;
}

static void
top_paths(PlannerInfo *root, UpperRelationKind stage, RelOptInfo *input,
          RelOptInfo *output, void *extra)
{
    ListCell *lc;

    if (previous_upper)
        previous_upper(root, stage, input, output, extra);
    if (stage != UPPERREL_GROUP_AGG || root->parse != active.query)
        return;
    foreach(lc, output->pathlist)
    {
        AggPath *agg;
        Path *child;
        CustomPath *path;
        int mask;

        if (!IsA(lfirst(lc), AggPath))
            continue;
        agg = lfirst_node(AggPath, lc);
        child = agg->subpath;
        if (agg->aggstrategy != AGG_HASHED || agg->aggsplit != AGGSPLIT_SIMPLE ||
            agg->qual || child->param_info || child->parallel_aware ||
            (!IsA(child, AppendPath) && !IsA(child, ProjectionPath)))
            continue;
        mask = key_mask(agg);
        if (!mask)
            continue;
        path = makeNode(CustomPath);
        path->path = *child;
        NodeSetTag(path, T_CustomPath);
        path->path.pathtype = T_CustomScan;
        path->path.parallel_safe = false;
        path->custom_paths = list_make1(child);
        path->custom_private = list_make2(makeInteger(active.limit), makeInteger(mask));
        path->methods = &path_methods;
        agg->subpath = &path->path;
        agg->path.parallel_safe = false;
    }
}

void
sc_init_topn(void)
{
    DefineCustomIntVariable("sensor_compress.archive_topn_kb",
                            "Maximum per-scan buffer for integer groups ranked by count.",
                            NULL, &topn_kb, 4096, 0, 16384, PGC_USERSET, GUC_UNIT_KB,
                            NULL, NULL, NULL);
    RegisterCustomScanMethods(&scan_methods);
    previous_upper = create_upper_paths_hook;
    create_upper_paths_hook = top_paths;
}

static Plan *
top_plan(PlannerInfo *root, RelOptInfo *rel, CustomPath *path, List *tlist,
         List *clauses, List *children)
{
    CustomScan *node = makeNode(CustomScan);
    Plan *child = linitial(children);

    node->methods = &scan_methods;
    node->custom_plans = children;
    node->custom_private = path->custom_private;
    node->custom_scan_tlist = copyObject(child->targetlist);
    node->scan.plan.targetlist = tlist;
    /* Custom children must supply the exact projection we keyed above.
     * Leave any unexpected target layout on the full replay path. */
    if (list_length(child->targetlist) != list_length(path->path.pathtarget->exprs))
        node->custom_private = list_make2(makeInteger(0), makeInteger(0));
    else
    {
        ListCell *lc;

        foreach(lc, child->targetlist)
        {
            TargetEntry *te = lfirst_node(TargetEntry, lc);
            int i = foreach_current_index(lc);

            if (te->resno != i + 1 ||
                !equal(te->expr, list_nth(path->path.pathtarget->exprs, i)))
            {
                node->custom_private = list_make2(makeInteger(0), makeInteger(0));
                break;
            }
        }
    }
    return &node->scan.plan;
}

static Node *
top_create(CustomScan *scan)
{
    TopState *s = palloc0(sizeof(TopState));

    NodeSetTag(s, T_CustomScanState);
    s->css.methods = &exec_methods;
    return (Node *) s;
}

/* One allocation covers the hash directory, owner and count arrays,
 * selection heap and packed rows. Use at most 2/3 directory occupancy. */
static void
top_allocate(TopState *s)
{
    int buckets = 0;

    if (!sc_enable_groups || !s->width || !s->limit)
        return;
    s->capacity = top_capacity(s->limit, s->stride, &buckets);
    if (!s->capacity)
        return;
    s->bytes = (s->limit + buckets) * sizeof(int) +
        s->capacity * (s->stride + 2 * sizeof(int));
    s->directory = MemoryContextAlloc(s->css.ss.ps.state->es_query_cxt, s->bytes);
    memset(s->directory, 0, buckets * sizeof(int));
    s->mask = buckets - 1;
    s->owner = s->directory + buckets;
    s->counts = s->owner + s->capacity;
    s->heap = s->counts + s->capacity;
    s->rows = (char *) (s->heap + s->limit);
    counters.peak = Max(counters.peak, s->bytes);
}

static void
top_begin(CustomScanState *node, EState *estate, int flags)
{
    CustomScan *plan = (CustomScan *) node->ss.ps.plan;
    TopState *s = (TopState *) node;
    TupleDesc desc;

    s->limit = intVal(linitial(plan->custom_private));
    s->key_mask = intVal(lsecond(plan->custom_private));
    s->child = ExecInitNode(linitial(plan->custom_plans), estate, flags);
    node->custom_ps = list_make1(s->child);
    desc = ExecGetResultType(s->child);
    if (desc->natts > TOPN_COLS || s->key_mask >= (1 << desc->natts))
        return;
    /* Key bytes precede payload bytes. Each has its own NULL bitmap so
     * nullable aggregate inputs never split an otherwise equal key. */
    for (int pass = 0; pass < 2; ++pass)
    {
        ++s->stride;
        for (int i = 0; i < desc->natts; ++i)
        {
            Form_pg_attribute a = TupleDescAttr(desc, i);

            if (!sc_integer_type(a->atttypid) || !a->attbyval)
                return;
            if (((s->key_mask & (1 << i)) != 0) == (pass == 0))
            {
                s->offsets[i] = s->stride;
                s->lengths[i] = a->attlen;
                s->stride += a->attlen;
            }
        }
        if (pass == 0)
            s->key_bytes = s->stride;
    }
    s->width = desc->natts;
}

static inline void
pack_row(TopState *s, char *row, TupleTableSlot *slot)
{
    slot_getallattrs(slot);
    row[0] = row[s->key_bytes] = 0;
    for (int i = 0; i < s->width; ++i)
    {
        char *p = row + s->offsets[i];
        Datum v;

        if (slot->tts_isnull[i])
        {
            row[(s->key_mask & (1 << i)) ? 0 : s->key_bytes] |= 1 << i;
            v = 0;
        }
        else
            v = slot->tts_values[i];
        if (s->lengths[i] == 8)
        {
            int64 x = DatumGetInt64(v);
            memcpy(p, &x, sizeof(x));
        }
        else if (s->lengths[i] == 4)
        {
            int32 x = DatumGetInt32(v);
            memcpy(p, &x, sizeof(x));
        }
        else
        {
            int16 x = DatumGetInt16(v);
            memcpy(p, &x, sizeof(x));
        }
    }
}

static TupleTableSlot *
unpack_row(TopState *s, char *row)
{
    TupleTableSlot *slot = s->css.ss.ss_ScanTupleSlot;
    uint8 missing = row[0] | row[s->key_bytes];

    ExecClearTuple(slot);
    for (int i = 0; i < s->width; ++i)
    {
        char *p = row + s->offsets[i];

        slot->tts_isnull[i] = (missing & (1 << i)) != 0;
        if (s->lengths[i] == 8)
        {
            int64 x;
            memcpy(&x, p, sizeof(x));
            slot->tts_values[i] = Int64GetDatum(x);
        }
        else if (s->lengths[i] == 4)
        {
            int32 x;
            memcpy(&x, p, sizeof(x));
            slot->tts_values[i] = Int32GetDatum(x);
        }
        else
        {
            int16 x;
            memcpy(&x, p, sizeof(x));
            slot->tts_values[i] = Int16GetDatum(x);
        }
    }
    return ExecStoreVirtualTuple(slot);
}

/* A group is identified by the index of its first row. Even the row that
 * triggers a collision bailout is already available for exact replay. */
static bool
count_row(TopState *s, TupleTableSlot *slot)
{
    int pos = s->buffered++;
    char *row = s->rows + pos * s->stride;
    uint32 hash;

    pack_row(s, row, slot);
    hash = hash_bytes((const unsigned char *) row, s->key_bytes);
    for (int j = 0; j < 96; ++j)
    {
        int *entry = &s->directory[(hash + j) & s->mask];
        int first = *entry - 1;

        if (first < 0)
        {
            *entry = pos + 1;
            s->owner[pos] = pos;
            s->counts[pos] = 1;
            ++s->groups;
            return true;
        }
        if (!memcmp(row, s->rows + first * s->stride, s->key_bytes))
        {
            s->owner[pos] = first;
            ++s->counts[first];
            return true;
        }
    }
    return false;
}

/* Rank by frequency alone. SQL permits any K members of a boundary tie
 * here. Keep qualifying representatives and replay their source
 * rows in input order. Secondary sort keys and WITH TIES never get here. */
static void
select_groups(TopState *s)
{
    int *heap = s->heap;
    int *counts = s->counts;
    int size = 0;

    for (int i = 0; i < s->buffered; ++i)
    {
        int at;

        if (!(i & 1023))
            CHECK_FOR_INTERRUPTS();
        if (s->owner[i] != i)
            continue;
        if (size < s->limit)
        {
            at = size++;
            while (at && counts[heap[(at-1)/2]] > counts[i])
            {
                heap[at] = heap[(at-1)/2];
                at = (at-1)/2;
            }
        }
        else
        {
            if (counts[i] <= counts[heap[0]])
                continue;
            at = 0;
            while (2*at+1 < size)
            {
                int child = 2*at+1;

                if (child+1 < size && counts[heap[child+1]] < counts[heap[child]])
                    ++child;
                if (counts[heap[child]] >= counts[i])
                    break;
                heap[at] = heap[child];
                at = child;
            }
        }
        heap[at] = i;
    }
    for (int i = 0; i < size; ++i)
        counts[heap[i]] = -1;
    s->winners = size;
}

static void
top_build(TopState *s)
{
    ++counters.scans;
    top_allocate(s);
    while (s->buffered < s->capacity)
    {
        TupleTableSlot *slot = ExecProcNode(s->child);

        if (TupIsNull(slot))
        {
            select_groups(s);
            counters.groups += s->groups;
            counters.winners += s->winners;
            return;
        }
        ++s->inputs;
        ++counters.inputs;
        if (!count_row(s, slot))
            break;
    }
    s->fallback = true;
    ++counters.fallbacks;
}

static TupleTableSlot *
top_next(ScanState *node)
{
    TopState *s = (TopState *) node;

    if (!s->built)
    {
        top_build(s);
        s->built = true;
    }
    while (s->cursor < s->buffered)
    {
        int i = s->cursor++;

        if (!(i & 1023))
            CHECK_FOR_INTERRUPTS();
        if (s->fallback || s->counts[s->owner[i]] < 0)
        {
            ++counters.outputs;
            ++s->outputs;
            return unpack_row(s, s->rows + i * s->stride);
        }
    }
    if (s->fallback)
    {
        TupleTableSlot *slot = ExecProcNode(s->child);

        if (!TupIsNull(slot))
        {
            ++s->inputs;
            ++s->outputs;
            ++counters.inputs;
            ++counters.outputs;
            return ExecCopySlot(node->ss_ScanTupleSlot, slot);
        }
    }
    return ExecClearTuple(node->ss_ScanTupleSlot);
}

static bool
top_recheck(ScanState *node, TupleTableSlot *slot)
{
    return true;
}

static TupleTableSlot *
top_exec(CustomScanState *node)
{
    return ExecScan(&node->ss, top_next, top_recheck);
}

static void
top_end(CustomScanState *node)
{
    TopState *s = (TopState *) node;

    ExecEndNode(s->child);
    if (s->directory)
        pfree(s->directory);
}

static void
top_rescan(CustomScanState *node)
{
    TopState *s = (TopState *) node;

    ExecScanReScan(&node->ss);
    if (!s->child->chgParam)
        ExecReScan(s->child);
    if (s->directory)
        pfree(s->directory);
    s->directory = NULL;
    s->buffered = s->cursor = s->groups = s->winners = s->capacity = 0;
    s->inputs = s->outputs = s->bytes = 0;
    s->built = s->fallback = false;
}

static void
top_explain(CustomScanState *node, List *ancestors, ExplainState *es)
{
    TopState *s = (TopState *) node;

    ExplainPropertyInteger("Group Limit", NULL, s->limit, es);
    if (!es->analyze)
        return;
    ExplainPropertyUInteger("Input Rows", NULL, s->inputs, es);
    if (!s->fallback)
        ExplainPropertyInteger("Input Groups", NULL, s->groups, es);
    ExplainPropertyInteger("Selected Groups", NULL, s->winners, es);
    ExplainPropertyUInteger("Buffer Bytes", NULL, s->bytes, es);
    ExplainPropertyBool("Full Replay", s->fallback, es);
}

void
sc_topn_metrics(StringInfo json, bool reset)
{
    appendStringInfo(json,
        "\"topn_scans\":" UINT64_FORMAT ",\"topn_input_rows\":" UINT64_FORMAT
        ",\"topn_groups\":" UINT64_FORMAT ",\"topn_selected_groups\":" UINT64_FORMAT
        ",\"topn_output_rows\":" UINT64_FORMAT ",\"topn_fallbacks\":" UINT64_FORMAT
        ",\"topn_peak_bytes\":%zu,",
        counters.scans, counters.inputs, counters.groups, counters.winners,
        counters.outputs, counters.fallbacks, counters.peak);
    if (reset)
        memset(&counters, 0, sizeof(counters));
}
