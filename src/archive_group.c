/* Bounded block-local grouping. Each output row represents a disjoint
 * subset of this block. When the table stops paying for itself, flush it
 * once and return singleton states for the remaining input, in one pass. */
#include "postgres.h"
#include "archive_group.h"
#include "codec.h"

#include "catalog/pg_collation_d.h"
#include "common/hashfn.h"
#include "miscadmin.h"
#include "nodes/makefuncs.h"
#include "port/pg_bitutils.h"
#include "utils/array.h"
#include "utils/builtins.h"
#include "utils/fmgrprotos.h"
#include "utils/guc.h"
#include "utils/lsyscache.h"
#include "utils/memutils.h"
#include "utils/numeric.h"
#include "utils/timestamp.h"
#include "utils/varlena.h"

bool sc_enable_groups;
static int group_kb;

static struct
{
    uint64 blocks, inputs, passed, outputs, distinct_blocks, regex_rows;
    uint64 high_cardinality, budget_stops, legacy_rows, repeated_rows;
    Size peak;
} counters;

typedef struct
{
    ScGroupOp op;
    int att;
    Oid type;
    Datum *values;
    bool *nulls;
    bool textkey;
} GroupField;

typedef struct
{
    uint32 hash;
    int index;                 /* one-based, zero denotes empty */
} GroupBucket;

struct ScGroup
{
    ReturnSetInfo *rs;
    int nkeys, width;
    GroupField fields[SG_MAX_FIELDS];
    GroupField filter;
    FmgrInfo *regexp;
    MemoryContext temp;
    Datum pattern, replacement;
    Datum minutes[60];
    GroupBucket *table;
    uint32 mask;
    int limit, used;
    Datum *states;
    bool *missing;
    char *arena;
    Size available;
    bool repeat_text;
};

void
sc_init_groups(void)
{
    DefineCustomBoolVariable("sensor_compress.enable_archive_preaggregation",
                             "Group repeated keys inside each archive block.", NULL,
                             &sc_enable_groups, true, PGC_USERSET, 0, NULL, NULL, NULL);
    DefineCustomIntVariable("sensor_compress.archive_group_kb",
                            "Maximum hash table, group state and expression key storage per block.",
                            NULL, &group_kb, 512, 0, 8192, PGC_USERSET, GUC_UNIT_KB,
                            NULL, NULL, NULL);
}

void
sc_group_metrics(StringInfo json, bool reset)
{
    appendStringInfo(json,
        "\"group_blocks\":" UINT64_FORMAT ",\"group_input_rows\":" UINT64_FORMAT
        ",\"group_output_rows\":" UINT64_FORMAT ",\"group_passthrough_rows\":" UINT64_FORMAT
        ",\"group_distinct_blocks\":" UINT64_FORMAT ",\"group_regex_rows\":" UINT64_FORMAT
        ",\"group_high_cardinality\":" UINT64_FORMAT ",\"group_budget_stops\":" UINT64_FORMAT
        ",\"group_repeated_rows\":" UINT64_FORMAT
        ",\"group_legacy_rows\":" UINT64_FORMAT ",\"group_peak_bytes\":%zu,",
        counters.blocks, counters.inputs, counters.outputs, counters.passed,
        counters.distinct_blocks, counters.regex_rows, counters.high_cardinality,
        counters.budget_stops, counters.repeated_rows, counters.legacy_rows, counters.peak);
    if (reset)
        memset(&counters, 0, sizeof(counters));
}

/* The regexp memo belongs to this expression, across all blocks. Permit
 * reuse only for Const arguments in the actual calling expression. Direct
 * SQL calls with varying arguments retain the helper's ordinary bypass. */
static FmgrInfo *
group_regexp(FunctionCallInfo fcinfo)
{
    FmgrInfo *outer = fcinfo->flinfo;
    FmgrInfo *info = outer->fn_extra;

    if (!info)
    {
        MemoryContext old = MemoryContextSwitchTo(outer->fn_mcxt);
        FuncExpr *call = (FuncExpr *) outer->fn_expr;

        info = palloc0(sizeof(FmgrInfo));
        info->fn_mcxt = outer->fn_mcxt;
        if (call && IsA(call, FuncExpr) && list_length(call->args) == 7 &&
            IsA(list_nth(call->args, 5), Const) && IsA(list_nth(call->args, 6), Const))
        {
            FuncExpr *expr = makeNode(FuncExpr);

            expr->args = list_make3(makeNullConst(TEXTOID, -1, DEFAULT_COLLATION_OID),
                                     list_nth(call->args, 5), list_nth(call->args, 6));
            info->fn_expr = (Node *) expr;
        }
        outer->fn_extra = info;
        MemoryContextSwitchTo(old);
    }
    return info;
}

static Form_pg_attribute
group_attribute(TupleDesc source, bytea *mask, int att)
{
    if (att < 1 || att > source->natts || TupleDescAttr(source, att-1)->attisdropped)
        sc_corrupt();
    VARDATA(mask)[att-1] = 1;
    return TupleDescAttr(source, att-1);
}

ScGroup *
sc_group_prepare(FunctionCallInfo fcinfo, TupleDesc source, ReturnSetInfo *rs, bytea *mask)
{
    ScGroup *g = palloc0(sizeof(ScGroup));
    ArrayType *array = PG_GETARG_ARRAYTYPE_P(3);
    int32 *ops;
    bool distinct = false;

    g->rs = rs;
    g->width = rs->setDesc->natts;
    if (g->width < 1 || g->width > SG_MAX_FIELDS || ARR_ELEMTYPE(array) != INT4OID ||
        ARR_NDIM(array) != 1 || ARR_HASNULL(array) || ARR_DIMS(array)[0] != 2*g->width)
        sc_corrupt();
    ops = (int32 *) ARR_DATA_PTR(array);
    g->filter.att = PG_GETARG_INT32(4);
    if (g->filter.att && !sc_text_type(group_attribute(source, mask, g->filter.att)->atttypid))
        sc_corrupt();
    for (int j = 0; j < g->width; ++j)
    {
        GroupField *f = &g->fields[j];
        Form_pg_attribute out = TupleDescAttr(rs->setDesc, j);
        Form_pg_attribute in = NULL;
        Oid result;
        int32 typmod = -1;

        f->op = ops[2*j];
        f->att = ops[2*j+1];
        if (f->op != SG_COUNT)
        {
            in = group_attribute(source, mask, f->att);
            f->type = in->atttypid;
        }
        switch (f->op)
        {
            case SG_KEY:
            case SG_DISTINCT:
                if (!sc_integer_type(f->type) && !sc_text_type(f->type))
                    sc_corrupt();
                if (f->op == SG_DISTINCT)
                    distinct = true;
                result = f->type;
                typmod = in->atttypmod;
                break;
            case SG_MINUTE:
                if (f->type != TIMESTAMPOID)
                    sc_corrupt();
                result = NUMERICOID;
                break;
            case SG_REGEX:
                if (!sc_text_type(f->type) || g->regexp || PG_ARGISNULL(5) || PG_ARGISNULL(6) ||
                    !get_collation_isdeterministic(DEFAULT_COLLATION_OID))
                    sc_corrupt();
                g->pattern = PG_GETARG_DATUM(5);
                g->replacement = PG_GETARG_DATUM(6);
                g->regexp = group_regexp(fcinfo);
                g->temp = AllocSetContextCreate(CurrentMemoryContext, "archive grouped expression",
                                                ALLOCSET_SMALL_SIZES);
                result = TEXTOID;
                break;
            case SG_COUNT:
                if (f->att != 0)
                    sc_corrupt();
                result = INT4OID;
                break;
            case SG_NONNULL:
                result = INT4OID;
                break;
            case SG_SUM:
                if (f->type != INT2OID && f->type != INT4OID)
                    sc_corrupt();
                result = INT8OID;
                break;
            case SG_LENGTH:
                if (!sc_text_type(f->type))
                    sc_corrupt();
                result = INT8OID;
                break;
            case SG_MIN:
                if (f->type != TEXTOID || !get_collation_isdeterministic(DEFAULT_COLLATION_OID))
                    sc_corrupt();
                result = TEXTOID;
                break;
            default:
                sc_corrupt();
        }
        if (out->attisdropped || result != out->atttypid || out->atttypmod != typmod)
            sc_corrupt();
        if (f->op <= SG_DISTINCT)
        {
            if (j != g->nkeys || ++g->nkeys > SG_MAX_KEYS)
                sc_corrupt();
            f->textkey = sc_text_type(result);
        }
    }
    if (!g->nkeys)
        sc_corrupt();
    /* Fold runs only when the raw text determines every key, transition
     * and predicate. A common regexp prefix alone is not sufficient. */
    g->repeat_text = g->nkeys == 1 && g->fields[0].textkey &&
        (!g->filter.att || g->filter.att == g->fields[0].att);
    for (int i = 1; i < g->width; ++i)
        if (g->fields[i].att && g->fields[i].att != g->fields[0].att)
            g->repeat_text = false;
    ++counters.blocks;
    counters.distinct_blocks += distinct;
    return g;
}

void
sc_group_bind(ScGroup *g, int att, Datum *values, bool *nulls)
{
    for (int j = 0; j <= g->width; ++j)
    {
        GroupField *f = j == g->width ? &g->filter : &g->fields[j];

        if (att == f->att)
        {
            f->values = values;
            f->nulls = nulls;
        }
    }
}

/* Use a power-of-two directory at <= 75% occupancy. Original text keys
 * borrow immutable block vectors. Computed keys live in a bounded arena. */
static void
allocate_groups(ScGroup *g, int n)
{
    Size budget = (Size) Min(work_mem, group_kb) * 1024;
    Size row = g->width * (sizeof(Datum) + sizeof(bool));
    int limit = Min(n, (int) (budget / (row + 2*sizeof(GroupBucket))));
    Size size;
    uint32 buckets;

    if (!sc_enable_groups || n < 16)
        return;
    if (limit < 16)
    {
        ++counters.budget_stops;
        return;
    }
    do
    {
        buckets = pg_nextpower2_32(limit + (limit+2)/3);
        size = buckets * sizeof(GroupBucket) + limit * row;
        if (size <= budget && (!g->regexp || size <= budget*3/4))
            break;
        limit /= 2;
    } while (limit >= 16);
    if (limit < 16)
    {
        ++counters.budget_stops;
        return;
    }
    g->limit = limit;
    g->mask = buckets-1;
    g->table = palloc0(buckets * sizeof(GroupBucket));
    g->states = palloc(sizeof(Datum) * limit * g->width);
    g->missing = palloc(sizeof(bool) * limit * g->width);
    if (g->regexp)
    {
        g->available = Min(budget - size, (Size) limit * 64);
        g->arena = palloc(g->available);
        size += g->available;
    }
    counters.peak = Max(counters.peak, size);
}

static inline bool
key_equal(ScGroup *g, int pos, Datum *keys, bool *missing)
{
    for (int j = 0; j < g->nkeys; ++j)
    {
        Datum x = g->states[pos+j];

        if (missing[j] != g->missing[pos+j])
            return false;
        if (missing[j] || x == keys[j])
            continue;
        if (!g->fields[j].textkey)
            return false;
        {
            text *a = (text *) DatumGetPointer(x);
            text *b = (text *) DatumGetPointer(keys[j]);

            if (VARSIZE_ANY_EXHDR(a) != VARSIZE_ANY_EXHDR(b) ||
                memcmp(VARDATA_ANY(a), VARDATA_ANY(b), VARSIZE_ANY_EXHDR(a)))
                return false;
        }
    }
    return true;
}

static inline void
form_keys(ScGroup *g, int r, Datum *keys, bool *missing)
{
    for (int j = 0; j < g->nkeys; ++j)
    {
        GroupField *f = &g->fields[j];
        Datum v;

        missing[j] = f->nulls[r];
        v = missing[j] ? (Datum) 0 : f->values[r];
        if (!missing[j] && f->op == SG_MINUTE)
        {
            Timestamp t = DatumGetTimestamp(v);

            if (TIMESTAMP_NOT_FINITE(t))
                missing[j] = true;
            else
            {
                int64 us = t % USECS_PER_HOUR;

                v = Int32GetDatum((us < 0 ? us + USECS_PER_HOUR : us) / USECS_PER_MINUTE);
            }
        }
        else if (!missing[j] && f->op == SG_REGEX)
        {
            LOCAL_FCINFO(call, 3);
            MemoryContext old = MemoryContextSwitchTo(g->temp);

            InitFunctionCallInfoData(*call, g->regexp, 3, DEFAULT_COLLATION_OID, NULL, NULL);
            call->args[0].value = v;
            call->args[1].value = g->pattern;
            call->args[2].value = g->replacement;
            call->args[0].isnull = call->args[1].isnull = call->args[2].isnull = false;
            v = PointerGetDatum(DatumGetTextPP(sc_archive_regexp_replace(call)));
            ++counters.regex_rows;
            MemoryContextSwitchTo(old);
        }
        keys[j] = missing[j] ? (Datum) 0 : v;
    }
}

/* Limit a collision chain even on adversarial inputs. Hashes never prove
 * equality. A failed insertion never consumes the current row. */
static inline int
find_group(ScGroup *g, Datum *keys, bool *missing, bool *fresh)
{
    uint32 hash = 0;

    for (int j = 0; j < g->nkeys; ++j)
    {
        uint32 part;

        if (missing[j])
            part = 0xf7314a21;
        else if (g->fields[j].textkey)
        {
            text *s = (text *) DatumGetPointer(keys[j]);
            part = hash_bytes((const unsigned char *) VARDATA_ANY(s), VARSIZE_ANY_EXHDR(s));
        }
        else
        {
            uint64 x = (uint64) keys[j];
            part = hash_bytes_uint32((uint32) (x ^ (x >> 32)));
        }
        hash = hash_combine(hash, part);
    }
    for (int probe = 0; probe < 48; ++probe)
    {
        GroupBucket *b = &g->table[(hash + probe) & g->mask];
        int pos;

        if (!b->index)
        {
            if (g->used >= g->limit)
                return -1;
            pos = g->used * g->width;
            for (int j = 0; j < g->nkeys; ++j)
            {
                Datum val = keys[j];

                if (!missing[j] && g->fields[j].op == SG_REGEX)
                {
                    Size size = VARSIZE_ANY(DatumGetPointer(val));

                    if (MAXALIGN(size) > g->available)
                        return -1;
                    memcpy(g->arena, DatumGetPointer(val), size);
                    val = PointerGetDatum(g->arena);
                    g->arena += MAXALIGN(size);
                    g->available -= MAXALIGN(size);
                }
                g->states[pos+j] = val;
                g->missing[pos+j] = missing[j];
            }
            b->index = ++g->used;
            b->hash = hash;
            *fresh = true;
            return pos;
        }
        pos = (b->index-1) * g->width;
        if (b->hash == hash && key_equal(g, pos, keys, missing))
        {
            *fresh = false;
            return pos;
        }
    }
    return -1;
}

static inline void
transition(ScGroup *g, int r, Datum *state, bool *missing, bool fresh, int repeats)
{
    for (int j = g->nkeys; j < g->width; ++j)
    {
        GroupField *f = &g->fields[j];
        bool absent = f->op != SG_COUNT && f->nulls[r];
        Datum v = absent || f->op == SG_COUNT ? 0 : f->values[r];

        if (f->op == SG_COUNT || f->op == SG_NONNULL)
        {
            state[j] = Int32GetDatum((fresh ? 0 : DatumGetInt32(state[j])) + (absent ? 0 : repeats));
            missing[j] = false;
        }
        else if (absent)
        {
            if (fresh)
            {
                missing[j] = true;
                state[j] = 0;
            }
        }
        else if (f->op == SG_MIN)
        {
            if (fresh || missing[j] ||
                DatumGetBool(DirectFunctionCall2Coll(text_lt, DEFAULT_COLLATION_OID, v, state[j])))
                state[j] = v;
            missing[j] = false;
        }
        else
        {
            /* The block limit is 100,000 and each addend fits in int32. */
            int64 x = f->op == SG_LENGTH ? DatumGetInt32(DirectFunctionCall1(sc_archive_length, v)) :
                (f->type == INT2OID ? DatumGetInt16(v) : DatumGetInt32(v));

            state[j] = Int64GetDatum(x * repeats + (fresh || missing[j] ? 0 : DatumGetInt64(state[j])));
            missing[j] = false;
        }
    }
}

static inline void
send_state(ScGroup *g, Datum *state, bool *missing)
{
    for (int j = 0; j < g->nkeys; ++j)
        if (g->fields[j].op == SG_MINUTE && !missing[j])
        {
            int m = DatumGetInt32(state[j]);

            if (!g->minutes[m])
                g->minutes[m] = NumericGetDatum(int64_to_numeric(m));
            state[j] = g->minutes[m];
        }
    tuplestore_putvalues(g->rs->setResult, g->rs->setDesc, state, missing);
    ++counters.outputs;
}

static void
flush_groups(ScGroup *g)
{
    for (int i = 0; i < g->used; ++i)
    {
        if (!(i & 1023))
            CHECK_FOR_INTERRUPTS();
        send_state(g, g->states+i*g->width, g->missing+i*g->width);
    }
    g->used = g->limit = 0;
}

static inline bool
accept_row(ScGroup *g, int r)
{
    return !g->filter.att || (!g->filter.nulls[r] &&
        VARSIZE_ANY_EXHDR(DatumGetPointer(g->filter.values[r])) != 0);
}

int
sc_group_run(ScGroup *g, int n)
{
    Datum keys[SG_MAX_FIELDS];
    bool missing[SG_MAX_FIELDS];
    int seen = 0;
    int next_probe = 128;
    uint64 before = counters.outputs;

    allocate_groups(g, n);
    for (int r = 0; r < n; ++r)
    {
        int pos = -1;
        bool fresh = false;

        if (!(r & 1023))
            CHECK_FOR_INTERRUPTS();
        if (!accept_row(g, r))
            continue;
        ++counters.inputs;
        form_keys(g, r, keys, missing);
        if (g->limit)
        {
            pos = find_group(g, keys, missing, &fresh);
            if (pos < 0)
            {
                ++counters.budget_stops;
                flush_groups(g);
            }
        }
        if (pos >= 0)
        {
            int repeats = 1;

            if (g->repeat_text && !g->fields[0].nulls[r])
            {
                GroupField *f = g->fields;
                text *s = (text *) DatumGetPointer(f->values[r]);
                int len = VARSIZE_ANY_EXHDR(s);

                while (r+repeats < n && !f->nulls[r+repeats])
                {
                    text *other = (text *) DatumGetPointer(f->values[r+repeats]);

                    if (other != s && (VARSIZE_ANY_EXHDR(other) != len ||
                        memcmp(VARDATA_ANY(s), VARDATA_ANY(other), len)))
                        break;
                    if (!(repeats & 1023))
                        CHECK_FOR_INTERRUPTS();
                    ++repeats;
                }
                counters.inputs += repeats-1;
                counters.repeated_rows += repeats-1;
            }
            transition(g, r, g->states+pos, g->missing+pos, fresh, repeats);
            r += repeats-1;
            seen += repeats;
            if (seen >= next_probe)
            {
                next_probe = seen + 128;
                if (g->used * 16 >= seen * 15)
                {
                    ++counters.high_cardinality;
                    flush_groups(g);
                }
            }
        }
        else
        {
            transition(g, r, keys, missing, true, 1);
            send_state(g, keys, missing);
            ++counters.passed;
        }
        if (g->temp)
            MemoryContextReset(g->temp);
    }
    flush_groups(g);
    return (int) (counters.outputs - before);
}

/* A legacy composite already exists as a row. Give it the same singleton
 * state as a hot row, with the same strict text predicate. */
bool
sc_group_legacy(ScGroup *g, Datum *values, bool *nulls)
{
    Datum keys[SG_MAX_FIELDS];
    bool missing[SG_MAX_FIELDS];

    for (int j = 0; j <= g->width; ++j)
    {
        GroupField *f = j == g->width ? &g->filter : &g->fields[j];

        if (f->att)
        {
            f->values = values + f->att - 1;
            f->nulls = nulls + f->att - 1;
        }
    }
    if (accept_row(g, 0))
    {
        form_keys(g, 0, keys, missing);
        transition(g, 0, keys, missing, true, 1);
        send_state(g, keys, missing);
        ++counters.legacy_rows;
        ++counters.inputs;
        ++counters.passed;
        if (g->temp)
            MemoryContextReset(g->temp);
        return true;
    }
    return false;
}
