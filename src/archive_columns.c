/* SCC1: independent, checksummed binary columns in an EXTERNAL bytea.
 * The planner supplies a conservative mask. A plain view always reads all
 * fields. Offsets derive from checked lengths, never from Datum pointers. */
#include "postgres.h"
#include "access/detoast.h"
#include "access/htup_details.h"
#include "access/parallel.h"
#include "access/stratnum.h"
#include "access/xact.h"
#include "catalog/pg_collation_d.h"
#include "catalog/pg_proc.h"
#include "catalog/pg_type_d.h"
#include "common/hashfn.h"
#include "common/int.h"
#include "lib/ilist.h"
#include "libpq/pqformat.h"
#include "mb/pg_wchar.h"
#include "miscadmin.h"
#include "port/pg_bitutils.h"
#include "port/pg_crc32c.h"
#include "port/simd.h"
#include "portability/instr_time.h"
#include "utils/acl.h"
#include "utils/array.h"
#include "utils/builtins.h"
#include "utils/fmgroids.h"
#include "utils/fmgrprotos.h"
#include "utils/guc.h"
#include "utils/json.h"
#include "utils/lsyscache.h"
#include "utils/memutils.h"
#include "utils/numeric.h"
#include "utils/timestamp.h"
#include "utils/typcache.h"
#include "codec.h"
#include "archive_group.h"
#include "archive_topn.h"

PG_FUNCTION_INFO_V1(sc_columnar_supported);
PG_FUNCTION_INFO_V1(sc_binary_size);
PG_FUNCTION_INFO_V1(sc_column_encode);
PG_FUNCTION_INFO_V1(sc_verify_columns);
PG_FUNCTION_INFO_V1(sc_integer_stats);
PG_FUNCTION_INFO_V1(sc_archive_rows);
PG_FUNCTION_INFO_V1(sc_archive_project);
PG_FUNCTION_INFO_V1(sc_archive_group);
PG_FUNCTION_INFO_V1(sc_archive_aggregate_rows);
PG_FUNCTION_INFO_V1(sc_archive_integer_totals);
PG_FUNCTION_INFO_V1(sc_archive_key);
PG_FUNCTION_INFO_V1(sc_archive_metrics);
PG_FUNCTION_INFO_V1(sc_archive_cache_clear);
PG_FUNCTION_INFO_V1(sc_archive_regexp_replace);
PG_FUNCTION_INFO_V1(sc_archive_length);

#define PREFIX 16              /* magic, directory CRC, rows, columns */
#define ENTRY 16               /* wire type, typmod, raw and packed sizes */
#define MAX_ROWS 100000
#define BUCKETS 512

/* Only these built-ins are allowed in the parallel reader. Array positions
 * are permanent wire IDs. Never reorder, even when adding new types. */
static const Oid wire_types[] = {
    InvalidOid, BOOLOID, INT2OID, INT4OID, INT8OID, FLOAT4OID, FLOAT8OID,
    DATEOID, TIMEOID, TIMESTAMPOID, TIMESTAMPTZOID, NUMERICOID,
    TEXTOID, VARCHAROID, BPCHAROID, BYTEAOID, UUIDOID
};

typedef struct
{
    uint64 requests, packed, decoded, raw, restored, in_place, dense;
    int32 last_offset, last_length;
} ColumnStats;

typedef struct
{
    uint64 trials, saved, fast_rows, dense_text, dense_reuses;
    uint64 single_rows, literal_rows, literal_reuses, verified_rows, stats_rows;
    uint64 verify_ns, stats_ns;
    uint64 blocks, headers, legacy, full, placeholders, external;
    uint64 filtered, scanned, selected, empty, skipped, filter_columns, filter_ns;
    uint64 projected, emitted, output_columns, summarized, aggregate_ns;
    uint64 hits, misses, bypasses, evictions, invalidations, reused;
    uint64 size_ns, encode_ns, compress_ns, decompress_ns, restore_ns, emit_ns;
    uint64 slice_ns, lookup_ns, compare_ns, comparisons;
    uint64 tuple_hits, tuple_builds, tuple_bypasses, subset_hits;
    uint64 oversize, parallel_bypasses;
    uint64 admissions, admission_skips, admission_probes, admission_reuses;
    uint64 copy_bytes, skipped_copy_bytes;
    uint64 text_calls, text_hits, text_bypass, text_ns, text_allocated;
    uint64 prefix_keys, prefix_hits;
    Size cache_peak;
    ColumnStats col[MaxTupleAttributeNumber];
} Metrics;

static Metrics metrics;
static bool enable_cache;
static bool adaptive_admission;
static bool cache_tuples;
static uint64 next_identity = 1;
static bool enable_writes;
static bool fast_output;
static bool literal_like;
static int compression;
static const struct config_enum_entry compression_options[] = {
    {"balanced", SC_BALANCED, false},
    {"fast", SC_FAST, false},
    {"compact", SC_COMPACT, false},
    {NULL, 0, false}
};
static bool enable_timing;
static int cache_kb;
static Size used_bytes;
static Size tuple_bytes;
static int entries;
static dlist_head lru;
static dlist_head buckets[BUCKETS];

/* Direct-mapped hints about recent access, including misses we did not
 * cache. Never keep Datum or context pointers here. The byte clock measures
 * the approximate cost of vectors accessed since the previous request.
 * A collision can only influence admission, never establish a cache hit. */
typedef struct
{
    uint64 position;
    uint32 tag;
} AdmissionHint;

static struct
{
    AdmissionHint hints[256];
    uint64 position;
    uint32 pressure;
    Oid role;
} admission;

static inline instr_time
timer_start(void)
{
    instr_time start;

    INSTR_TIME_SET_ZERO(start);
    if (enable_timing)
        INSTR_TIME_SET_CURRENT(start);
    return start;
}

static inline void
timer_stop(instr_time start, uint64 *nanoseconds)
{
    if (enable_timing)
    {
        instr_time end;

        INSTR_TIME_SET_CURRENT(end);
        INSTR_TIME_SUBTRACT(end, start);
        *nanoseconds += INSTR_TIME_GET_NANOSEC(end);
    }
}

typedef struct
{
    MemoryContext context, tuple_context;
    dlist_node recent, bucket;
    Size bytes, tuple_size;
    Oid role, rowtype, type;
    int att, out, typmod, nrows, rawlen;
    bytea *packed;
    bool compact, hit, complete;
    uint64 identity;
    uint64 *keys;
    HeapTuple *tuples;
    int nkeys, width;
    Datum *values;
    bool *nulls;
} Vector;

typedef struct
{
    int att;
    int strategy;
    int64 bound;
    int64 *members;
    text *pattern;
    bool isnull;
} RowFilter;

/* A separate, bounded memo per expression state. No global Datum pointers:
 * fn_mcxt owns the slots, including on ERROR or cancellation. The input
 * bytes, not a hash or collation key, establish equality. */
#define TEXT_SETS 116
#define TEXT_WAYS 8
#define TEXT_SLOT_BYTES 1024
typedef struct
{
    uint32 hash;
    uint16 len, result, offset;
} TextSlot;

typedef struct
{
    char *data;
    int used, count;
    TextSlot slots[TEXT_WAYS];  /* metadata only, most recently used first */
} TextSet;

typedef struct
{
    Oid role;
    bool bypass;
    int probes, hits;
    int separators;
    char delimiter;
    TextSet sets[TEXT_SETS];
} TextMemo;

StaticAssertDecl(sizeof(TextMemo) + TEXT_SETS * TEXT_SLOT_BYTES <= 132 * 1024,
                 "text expression memory budget exceeded");

/* In an anchored expression ending in D.*$, all captures are fixed by
 * the prefix through the kth delimiter D if every occurrence of D before
 * the suffix is mandatory and no other atom can consume it. Recognize only
 * this small subset of the three-argument PostgreSQL ARE syntax. No flags,
 * alternatives, backrefs in the pattern, lookaround or whole-match output.
 * Matching and replacement on a miss always use the full PostgreSQL call. */
static void
prefix_rule(TextMemo *memo, text *pattern, text *replacement)
{
    const char *p = VARDATA_ANY(pattern);
    const char *r = VARDATA_ANY(replacement);
    int n = VARSIZE_ANY_EXHDR(pattern);
    int depth = 0;
    int separators = 0;
    char delim;

    if (GetDatabaseEncoding() != PG_UTF8 || n < 5 || p[0] != '^' ||
        memcmp(p + n - 3, ".*$", 3) != 0)
        return;
    delim = p[n-4];
    if (!strchr("/:,;=@#% ", delim))
        return;
    for (int i = 0; i < VARSIZE_ANY_EXHDR(replacement); ++i)
        if (r[i] == '\\' && (++i == VARSIZE_ANY_EXHDR(replacement) ||
                             r[i] < '1' || r[i] > '9'))
            return;
    for (int i = 1; i < n - 3; ++i)
    {
        char ch = p[i];

        if (ch == delim)
        {
            if (depth || p[i+1] == '?')
                return;
            ++separators;
        }
        else if (ch == '(')
        {
            ++depth;
            if (p[i+1] == '?')
            {
                if (p[i+2] != ':')
                    return;
                i += 2;
            }
        }
        else if (ch == ')')
        {
            if (--depth < 0)
                return;
        }
        else if (ch == '[')
        {
            if (i + 3 >= n - 3 || p[i+1] != '^' || p[i+2] != delim || p[i+3] != ']')
                return;
            i += 3;
            if (p[i+1] == '+' || p[i+1] == '*')
                ++i;
        }
        else if (ch == '\\' && p[i+1] == '.')
            ++i;
        else if (!((ch >= 'a' && ch <= 'z') || (ch >= 'A' && ch <= 'Z') ||
                   (ch >= '0' && ch <= '9') || strchr("_-/:,;=@#% ?", ch)))
            return;
    }
    if (depth == 0)
    {
        memo->delimiter = delim;
        memo->separators = separators;
    }
}

static inline int
prefix_length(const TextMemo *memo, const char *data, int len)
{
    const char *p = data;

    for (int i = 0; i < memo->separators; ++i)
    {
        p = memchr(p, memo->delimiter, data + len - p);
        if (!p)
            return 0;
        ++p;
    }
    return p - data;
}

/* Keep payloads stationary on hits. Evict the least recently used records
 * only on insertion. Offsets are relative to a single lazily allocated set. */
static void
remember_text(TextSet *set, uint32 hash, text *input, int len, text *out, int bytes)
{
    TextSlot *slot;

    while (set->count == TEXT_WAYS || set->used + len + bytes > TEXT_SLOT_BYTES)
    {
        TextSlot *last = &set->slots[--set->count];
        int size = last->len + last->result;

        set->used -= size;
        memmove(set->data + last->offset, set->data + last->offset + size,
                set->used - last->offset);
        for (int i = 0; i < set->count; ++i)
            if (set->slots[i].offset > last->offset)
                set->slots[i].offset -= size;
    }
    memmove(set->slots + 1, set->slots, set->count * sizeof(TextSlot));
    ++set->count;
    slot = &set->slots[0];
    slot->hash = hash;
    slot->offset = set->used;
    slot->len = len;
    slot->result = bytes;
    memcpy(set->data + set->used, VARDATA_ANY(input), len);
    memcpy(set->data + set->used + len, VARDATA_ANY(out), bytes);
    set->used += len + bytes;
}

Datum
sc_archive_regexp_replace(PG_FUNCTION_ARGS)
{
    FmgrInfo *fl = fcinfo->flinfo;
    TextMemo *memo = fl->fn_extra;
    TextSet *set = NULL;
    uint32 hash = 0;
    bool prefix = false;
    Oid original = F_REGEXP_REPLACE_TEXT_TEXT_TEXT;
    text *input = NULL;
    int len = 0;
    Datum result;
    instr_time start = timer_start();

    if (!memo || memo->role != GetUserId())
    {
        FuncExpr *fn = (FuncExpr *) fl->fn_expr;

        /* Also check direct SQL calls and already prepared statements. */
        if (object_aclcheck(ProcedureRelationId, original, GetUserId(), ACL_EXECUTE) != ACLCHECK_OK)
            aclcheck_error(ACLCHECK_NO_PRIV, OBJECT_FUNCTION, get_func_name(original));
        if (!memo)
        {
            fl->fn_extra = memo = MemoryContextAllocZero(fl->fn_mcxt, sizeof(TextMemo));
            metrics.text_allocated += sizeof(TextMemo);
        }
        else
            memo->bypass = true;
        memo->role = GetUserId();
        if (!fn || !IsA(fn, FuncExpr) || list_length(fn->args) != 3 ||
            !IsA(lsecond(fn->args), Const) || !IsA(lthird(fn->args), Const))
            memo->bypass = true;
        else if (!memo->bypass &&
                 toast_raw_datum_size(PG_GETARG_DATUM(1)) <= TEXT_SLOT_BYTES + VARHDRSZ &&
                 toast_raw_datum_size(PG_GETARG_DATUM(2)) <= TEXT_SLOT_BYTES + VARHDRSZ)
            prefix_rule(memo, PG_GETARG_TEXT_PP(1), PG_GETARG_TEXT_PP(2));
    }
    ++metrics.text_calls;
    if (!memo->bypass &&
        toast_raw_datum_size(PG_GETARG_DATUM(0)) <= TEXT_SLOT_BYTES + VARHDRSZ)
    {
        input = PG_GETARG_TEXT_PP(0);
        len = VARSIZE_ANY_EXHDR(input);
        if (memo->separators)
        {
            int end = prefix_length(memo, VARDATA_ANY(input), len);

            if (end)
            {
                ++metrics.prefix_keys;
                prefix = true;
                len = end;
            }
        }
        hash = hash_bytes((unsigned char *) VARDATA_ANY(input), len);
        set = &memo->sets[hash % TEXT_SETS];
        /* Stop hashing high-cardinality inputs after a short sample. */
        if (memo->probes < 256 && ++memo->probes == 256 && memo->hits < 16)
            memo->bypass = true;
        for (int i = 0; i < set->count; ++i)
        {
            TextSlot slot = set->slots[i];
            const char *data = set->data + slot.offset;

            if (slot.hash != hash || slot.len != len ||
                memcmp(data, VARDATA_ANY(input), len) != 0)
                continue;
            if (i)
            {
                memmove(set->slots + 1, set->slots, i * sizeof(TextSlot));
                set->slots[0] = slot;
            }
            ++metrics.text_hits;
            metrics.prefix_hits += prefix;
            if (memo->hits < 16)
                ++memo->hits;
            /* A subsequent collision must not mutate an earlier result. */
            result = PointerGetDatum(cstring_to_text_with_len(data + len, slot.result));
            timer_stop(start, &metrics.text_ns);
            return result;
        }
    }
    result = DirectFunctionCall3Coll(textregexreplace_noopt, PG_GET_COLLATION(),
                                     PG_GETARG_DATUM(0), PG_GETARG_DATUM(1),
                                     PG_GETARG_DATUM(2));
    if (set)
    {
        text *out = DatumGetTextPP(result);
        int bytes = VARSIZE_ANY_EXHDR(out);

        /* Non-matches return the original input, including its suffix.
         * Never share such a result, even if the key spans the full input. */
        if (bytes <= TEXT_SLOT_BYTES - len &&
            !(prefix && bytes == VARSIZE_ANY_EXHDR(input) &&
              memcmp(VARDATA_ANY(out), VARDATA_ANY(input), bytes) == 0))
        {
            if (!set->data)
            {
                set->data = MemoryContextAlloc(fl->fn_mcxt, TEXT_SLOT_BYTES);
                metrics.text_allocated += TEXT_SLOT_BYTES;
            }
            remember_text(set, hash, input, len, out, bytes);
        }
        else
            ++metrics.text_bypass;
    }
    else
        ++metrics.text_bypass;
    timer_stop(start, &metrics.text_ns);
    return result;
}

/* Persist a byte-order independent UTF8 key. Only equality is safe.
 * Hash collisions admit extra rows, rechecked by the original SQL. */
static int64
device_fingerprint(Datum value)
{
    text *str = DatumGetTextPP(value);
    const unsigned char *p = (const unsigned char *) VARDATA_ANY(str);
    Size len = VARSIZE_ANY_EXHDR(str);
    uint64 key = UINT64CONST(14695981039346656037);

    for (Size i = 0; i < len; ++i)
        key = (key ^ p[i]) * UINT64CONST(1099511628211);
    if ((Pointer) str != DatumGetPointer(value))
        pfree(str);
    return (int64) key;
}

static inline int64
ordered_value(Oid type, Datum value)
{
    switch (type)
    {
        case TEXTOID:
        case VARCHAROID: return device_fingerprint(value);
        case INT2OID: return DatumGetInt16(value);
        case INT4OID:
        case DATEOID: return DatumGetInt32(value);
        case INT8OID:
        case TIMESTAMPOID:
        case TIMESTAMPTZOID: return DatumGetInt64(value);
        default:
            ereport(ERROR, (errcode(ERRCODE_DATATYPE_MISMATCH),
                            errmsg("unsupported archive predicate type")));
    }
    pg_unreachable();
}

Datum
sc_archive_key(PG_FUNCTION_ARGS)
{
    Oid type = get_fn_expr_argtype(fcinfo->flinfo, 0);

    PG_RETURN_INT64(ordered_value(type, PG_GETARG_DATUM(0)));
}

/* The SQL reader is callable directly. Validate every index and strategy
 * before using the program, even though the hook normally builds it. */
static int
parse_filters(ArrayType *program, ArrayType *bounds, TupleDesc desc,
              bytea *mask, RowFilter *filters)
{
    Datum *values;
    bool *nulls;
    Datum *patterns = NULL;
    bool *missing = NULL;
    int ntext = 0;
    int nf = 0;
    int len;

    if (bounds)
    {
        if (!program || ARR_NDIM(bounds) != 1 || ARR_ELEMTYPE(bounds) != TEXTOID ||
            ARR_DIMS(bounds)[0] > SC_MAX_FILTERS)
            sc_corrupt();
        deconstruct_array(bounds, TEXTOID, -1, false, TYPALIGN_INT,
                          &patterns, &missing, &ntext);
    }
    if (!program)
        return 0;
    if (!mask || ARR_NDIM(program) != 1 || ARR_ELEMTYPE(program) != INT8OID ||
        ARR_DIMS(program)[0] > SC_MAX_FILTERS * (3 + SC_MAX_IN))
        sc_corrupt();
    deconstruct_array(program, INT8OID, 8, FLOAT8PASSBYVAL, TYPALIGN_DOUBLE,
                      &values, &nulls, &len);
    for (int i = 0; i < len;)
    {
        RowFilter *filter;
        int64 att, strategy;
        Oid type;

        if (len - i < 3 || nf >= SC_MAX_FILTERS || nulls[i] || nulls[i+1])
            sc_corrupt();
        filter = &filters[nf++];
        att = DatumGetInt64(values[i]);
        strategy = DatumGetInt64(values[i+1]);
        if (att < 1 || att > desc->natts || !VARDATA_ANY(mask)[att-1] ||
            strategy < BTLessStrategyNumber || strategy > SC_INT_IN)
            sc_corrupt();
        type = TupleDescAttr(desc, att-1)->atttypid;
        if ((strategy <= BTGreaterStrategyNumber && !sc_ordered_type(type) &&
             !(strategy == BTEqualStrategyNumber && sc_text_type(type))) ||
            (strategy >= SC_INT_NE && !sc_integer_type(type)))
            sc_corrupt();
        filter->att = att-1;
        filter->strategy = strategy;
        filter->isnull = nulls[i+2];
        filter->bound = filter->isnull ? 0 : DatumGetInt64(values[i+2]);
        i += 3;
        if (strategy == SC_INT_IN)
        {
            int64 n = filter->bound;
            int count = 0;

            if (filter->isnull || n < 0 || n > SC_MAX_IN || n > len - i)
                sc_corrupt();
            filter->members = palloc(sizeof(int64) * n);
            /* Only TRUE passes WHERE. NULL members cannot add a match. */
            for (int j = 0; j < n; ++j, ++i)
                if (!nulls[i])
                    filter->members[count++] = DatumGetInt64(values[i]);
            filter->bound = count;
        }
        else if (strategy >= SC_TEXT_NE && strategy <= SC_TEXT_NOT_LIKE)
        {
            int64 index = filter->bound;

            if (!sc_text_type(TupleDescAttr(desc, att-1)->atttypid) ||
                filter->isnull || index < 0 || index >= ntext)
                sc_corrupt();
            filter->isnull = missing[index];
            if (!filter->isnull)
                filter->pattern = DatumGetTextPP(patterns[index]);
        }
    }
    return nf;
}

/* A bounded conjunction of safe predicates is the only input here.
 * Try cheap checks before LIKE, and positive matches before exclusions.
 * Keep the original order within each class and read each column once. */
static int
filter_rank(const RowFilter *f)
{
    if (f->isnull || f->strategy == SC_IS_NULL || f->strategy == SC_IS_NOT_NULL)
        return 0;
    if (f->strategy == SC_TEXT_NOT_LIKE)
        return 3;
    if (f->strategy == SC_TEXT_LIKE)
        return 2;
    return 1;
}

static int
order_filters(RowFilter *filters, int nf, int *order, bool *filtering)
{
    int count = 0;

    for (int i = 1; i < nf; ++i)
    {
        RowFilter item = filters[i];
        int j = i;

        while (j > 0 && filter_rank(&item) < filter_rank(&filters[j-1]))
        {
            filters[j] = filters[j-1];
            --j;
        }
        filters[j] = item;
    }
    for (int i = 0; i < nf; ++i)
    {
        int att = filters[i].att;

        if (!filtering[att])
        {
            filtering[att] = true;
            order[count++] = att;
        }
    }
    return count;
}

/* On valid UTF8 each non-continuation byte starts exactly one character.
 * Count characters, including combining characters, just like length(text).
 * No unaligned word access or read past the last byte of a short varlena. */
Datum
sc_archive_length(PG_FUNCTION_ARGS)
{
    text *value = PG_GETARG_TEXT_PP(0);
    const uint8 *p = (const uint8 *) VARDATA_ANY(value);
    int n = VARSIZE_ANY_EXHDR(value);
    int chars = n;

    if (GetDatabaseEncoding() != PG_UTF8)
        chars = pg_mbstrlen_with_len((const char *) p, n);
    else
    {
#ifndef USE_NO_SIMD
        while (n >= (int) sizeof(Vector8))
        {
            Vector8 v;

            vector8_load(&v, p);
            if (vector8_is_highbit_set(v))
            {
                Vector8 cont = vector8_eq(v & vector8_broadcast(0xc0), vector8_broadcast(0x80));

                chars -= pg_popcount32(vector8_highbit_mask(cont));
            }
            p += sizeof(Vector8);
            n -= sizeof(Vector8);
        }
#endif
        for (int i = 0; i < n; ++i)
            chars -= (p[i] & 0xc0) == 0x80;
    }
    PG_FREE_IF_COPY(value, 0);
    PG_RETURN_INT32(chars);
}

/* The planner accepts only deterministic collations. UTF8 continuation
 * bytes cannot start a valid UTF8 literal. Restrict the fast search to
 * short literals so repeated partial matches have bounded cost. */
typedef struct
{
    const char *bytes;
    int len;
    bool leading, trailing;
} LikeLiteral;

static bool
parse_literal(LikeLiteral *lit, const char *p, int len)
{
    if (!literal_like || GetDatabaseEncoding() != PG_UTF8)
        return false;
    lit->leading = len && *p == '%';
    while (len && *p == '%')
        ++p, --len;
    lit->trailing = len ? p[len-1] == '%' : lit->leading;
    while (len && p[len-1] == '%')
        --len;
    lit->bytes = p;
    lit->len = len;
    return len <= 64 && !memchr(p, '_', len) && !memchr(p, '\\', len) && !memchr(p, '%', len);
}

static inline bool
match_literal(const LikeLiteral *lit, const char *s, int n)
{
    int len = lit->len;
    const char *p = lit->bytes;
    int left = n - len + 1;

    if (left <= 0)
        return false;
    if (!lit->leading)
        return (lit->trailing || n == len) && !memcmp(s, p, len);
    if (!lit->trailing)
        return !memcmp(s + n - len, p, len);
    if (!len)
        return true;
    if (len == 1)
        return memchr(s, *p, n) != NULL;
#ifndef USE_NO_SIMD
    /* Both loads stay within the current string, even at the final
     * candidate. A hit is only a hint, always verify the full literal. */
    while (left >= (int) sizeof(Vector8))
    {
        Vector8 first, last;

        vector8_load(&first, (const uint8 *) s);
        vector8_load(&last, (const uint8 *) (s + len - 1));
        if (vector8_is_highbit_set(vector8_eq(first, vector8_broadcast(p[0])) &
                                   vector8_eq(last, vector8_broadcast(p[len-1]))))
        {
            for (int j = 0; j < (int) sizeof(Vector8); ++j)
                if (s[j] == *p && !memcmp(s+j, p, len))
                    return true;
        }
        s += sizeof(Vector8);
        left -= sizeof(Vector8);
    }
#endif
    while (left > 0)
    {
        const char *hit = memchr(s, *p, left);

        if (!hit)
            break;
        if (!memcmp(hit, p, len))
            return true;
        left -= (hit - s) + 1;
        s = hit + 1;
    }
    return false;
}

static int
select_text(Vector *v, const RowFilter *f, int *rows, int count)
{
    int kept = 0;
    int len;
    LikeLiteral lit;
    bool literal;
    const char *prev = NULL;
    int prevlen = -1;
    bool previous = false;

    if (f->isnull)
        return 0;
    len = VARSIZE_ANY_EXHDR(f->pattern);
    /* A dangling escape can raise an error. Defer to the original WHERE. */
    if (f->strategy != SC_TEXT_NE && len && VARDATA_ANY(f->pattern)[len-1] == '\\')
        return count;
    literal = f->strategy != SC_TEXT_NE && parse_literal(&lit, VARDATA_ANY(f->pattern), len);
    for (int i = 0; i < count; ++i)
    {
        int r = rows[i];
        bool match;
        text *value;

        if ((i & 1023) == 0)
            CHECK_FOR_INTERRUPTS();
        if (v->nulls[r])
            continue;
        value = (text *) DatumGetPointer(v->values[r]);
        if (f->strategy == SC_TEXT_NE)
            match = VARSIZE_ANY_EXHDR(value) != len ||
                (len && memcmp(VARDATA_ANY(value), VARDATA_ANY(f->pattern), len) != 0);
        else
        {
            if (literal)
            {
                int n = VARSIZE_ANY_EXHDR(value);
                const char *s = VARDATA_ANY(value);

                ++metrics.literal_rows;
                if (prevlen == n && !memcmp(s, prev, n))
                {
                    ++metrics.literal_reuses;
                    match = previous;
                }
                else
                {
                    match = match_literal(&lit, s, n);
                    prev = s;
                    prevlen = n;
                    previous = match;
                }
            }
            else
                match = DatumGetBool(DirectFunctionCall2Coll(textlike, C_COLLATION_OID,
                                     v->values[r], PointerGetDatum(f->pattern)));
            if (f->strategy == SC_TEXT_NOT_LIKE)
                match = !match;
        }
        if (match)
            rows[kept++] = r;
    }
    return kept;
}

/* Refine the ordered row number list in place. The NULL result of a
 * strict comparison cannot pass a WHERE conjunction. */
static int
select_rows(Vector *v, const RowFilter *f, int *rows, int count)
{
    int kept = 0;

    if (f->strategy >= SC_TEXT_NE && f->strategy <= SC_TEXT_NOT_LIKE)
        return select_text(v, f, rows, count);
    for (int i = 0; i < count; ++i)
    {
        int r = rows[i];
        bool match;
        int64 x;

        if (f->strategy == SC_IS_NULL || f->strategy == SC_IS_NOT_NULL)
            match = v->nulls[r] == (f->strategy == SC_IS_NULL);
        else
        {
            if (f->isnull || v->nulls[r])
                continue;
            x = ordered_value(v->type, v->values[r]);
            switch (f->strategy)
            {
                case BTLessStrategyNumber: match = x < f->bound; break;
                case BTLessEqualStrategyNumber: match = x <= f->bound; break;
                case BTEqualStrategyNumber: match = x == f->bound; break;
                case BTGreaterEqualStrategyNumber: match = x >= f->bound; break;
                case BTGreaterStrategyNumber: match = x > f->bound; break;
                case SC_INT_NE: match = x != f->bound; break;
                case SC_INT_IN:
                    match = false;
                    for (int j = 0; j < f->bound; ++j)
                        if (f->members[j] == x)
                        {
                            match = true;
                            break;
                        }
                    break;
                default: sc_corrupt();
            }
        }
        if (match)
            rows[kept++] = r;
    }
    return kept;
}

static inline uint32
read32(const char *src)
{
    uint32 val;

    memcpy(&val, src, 4);
    return pg_ntoh32(val);
}

static uint32
directory_crc(const char *data, int len)
{
    pg_crc32c crc;

    INIT_CRC32C(crc);
    COMP_CRC32C(crc, data + 8, len - 8);
    FIN_CRC32C(crc);
    return pg_hton32(crc);
}

static int
wire_type(Oid oid)
{
    for (int i = 1; i < lengthof(wire_types); ++i)
        if (wire_types[i] == oid)
            return i;
    return 0;
}

static bool
supported(TupleDesc desc)
{
    if (GetDatabaseEncoding() != PG_UTF8 || desc->natts < 1)
        return false;
    for (int i = 0; i < desc->natts; ++i)
    {
        Form_pg_attribute a = TupleDescAttr(desc, i);

        if (a->attisdropped || !wire_type(a->atttypid))
            return false;
    }
    return true;
}

Datum
sc_columnar_supported(PG_FUNCTION_ARGS)
{
    TupleDesc desc = lookup_rowtype_tupdesc(PG_GETARG_OID(0), -1);
    bool result = supported(desc);

    ReleaseTupleDesc(desc);
    PG_RETURN_BOOL(result);
}

static void
deform(Datum row, TupleDesc desc, Datum *values, bool *nulls)
{
    HeapTupleData tuple = {0};

    tuple.t_data = DatumGetHeapTupleHeader(row);
    tuple.t_len = HeapTupleHeaderGetDatumLength(tuple.t_data);
    heap_deform_tuple(&tuple, desc, values, nulls);
}

/* Fixed-width wire values use the native PostgreSQL binary protocol width.
 * Text and bytea store the server bytes, independent of client_encoding. */
static Size
value_size(Form_pg_attribute a, Datum value)
{
    if (a->attlen > 0)
        return a->attlen;
    if (a->atttypid == NUMERICOID)
    {
        bytea *sent = DatumGetByteaP(DirectFunctionCall1(numeric_send, value));
        Size size = VARSIZE(sent);

        pfree(sent);
        return size;
    }
    return toast_raw_datum_size(value);
}

Datum
sc_binary_size(PG_FUNCTION_ARGS)
{
    instr_time start = timer_start();
    Oid type = get_fn_expr_argtype(fcinfo->flinfo, 0);
    TupleDesc desc = lookup_rowtype_tupdesc(type, -1);
    Datum values[MaxTupleAttributeNumber];
    bool nulls[MaxTupleAttributeNumber];
    Size size = desc->natts;     /* at most one presence byte per column */

    if (!supported(desc))
        elog(ERROR, "unsupported archive row descriptor");
    deform(PG_GETARG_DATUM(0), desc, values, nulls);
    for (int i = 0; i < desc->natts; ++i)
        if (!nulls[i])
            size += value_size(TupleDescAttr(desc, i), values[i]);
    ReleaseTupleDesc(desc);
    if (size > MAX_BYTES)
        ereport(ERROR, (errcode(ERRCODE_PROGRAM_LIMIT_EXCEEDED),
                        errmsg("binary archive row exceeds 8 MiB")));
    timer_stop(start, &metrics.size_ns);
    PG_RETURN_INT32(size);
}

static void
write_value(StringInfo dst, Form_pg_attribute a, Datum v)
{
    if (a->attlen < 0)
    {
        bytea *b = a->atttypid == NUMERICOID
            ? DatumGetByteaP(DirectFunctionCall1(numeric_send, v)) : DatumGetByteaPP(v);
        int len = VARSIZE_ANY_EXHDR(b);

        pq_sendint32(dst, len);
        appendBinaryStringInfo(dst, VARDATA_ANY(b), len);
        return;
    }
    switch (a->attlen)
    {
        case 1: pq_sendbyte(dst, DatumGetBool(v)); break;
        case 2: pq_sendint16(dst, DatumGetInt16(v)); break;
        case 4: pq_sendint32(dst, DatumGetUInt32(v)); break;
        case 8: pq_sendint64(dst, DatumGetInt64(v)); break;
        case 16: appendBinaryStringInfo(dst, DatumGetPointer(v), 16); break;
        default: sc_corrupt();
    }
}

Datum
sc_column_encode(PG_FUNCTION_ARGS)
{
    instr_time start = timer_start();
    ArrayType *array = PG_GETARG_ARRAYTYPE_P(0);
    TupleDesc desc = lookup_rowtype_tupdesc(ARR_ELEMTYPE(array), -1);
    int n = ArrayGetNItems(ARR_NDIM(array), ARR_DIMS(array));
    int width = desc->natts;
    int bitmap = (n + 7) / 8;
    int header = PREFIX + width * ENTRY;
    Size total = (Size) bitmap * width;
    MemoryContext temp;
    StringInfoData *columns;
    StringInfoData out;
    Datum *rows;
    bool *absent;
    uint32 crc;

    if ((Size) n * width > MAX_BYTES || ARR_NDIM(array) != 1 || ARR_LBOUND(array)[0] != 1 ||
        n < 1 || n > MAX_ROWS || !supported(desc))
        ereport(ERROR, (errcode(ERRCODE_INVALID_PARAMETER_VALUE),
                        errmsg("invalid binary archive input")));
    deconstruct_array(array, ARR_ELEMTYPE(array), -1, false, TYPALIGN_DOUBLE,
                      &rows, &absent, &n);
    columns = palloc(sizeof(StringInfoData) * width);
    for (int i = 0; i < width; ++i)
    {
        initStringInfo(&columns[i]);
        enlargeStringInfo(&columns[i], bitmap);
        memset(columns[i].data, 0, bitmap);
        columns[i].len = bitmap;
    }
    temp = AllocSetContextCreate(CurrentMemoryContext, "archive encode row", ALLOCSET_SMALL_SIZES);
    for (int r = 0; r < n; ++r)
    {
        MemoryContext old = MemoryContextSwitchTo(temp);
        Datum values[MaxTupleAttributeNumber];
        bool nulls[MaxTupleAttributeNumber];

        CHECK_FOR_INTERRUPTS();
        if (absent[r])
            sc_corrupt();
        deform(rows[r], desc, values, nulls);
        for (int i = 0; i < width; ++i)
        {
            StringInfo dst = &columns[i];
            int before = dst->len;

            if (nulls[i])
                continue;
            dst->data[r / 8] |= 1 << (r % 8);
            write_value(dst, TupleDescAttr(desc, i), values[i]);
            total += dst->len - before;
            if (total > MAX_BYTES)
                ereport(ERROR, (errcode(ERRCODE_PROGRAM_LIMIT_EXCEEDED),
                                errmsg("binary archive exceeds 8 MiB")));
        }
        MemoryContextSwitchTo(old);
        MemoryContextReset(temp);
    }
    MemoryContextDelete(temp);
    timer_stop(start, &metrics.encode_ns);
    start = timer_start();

    sc_compress_columns(columns, width, compression, &metrics.trials, &metrics.saved);
    pq_begintypsend(&out);
    appendBinaryStringInfo(&out, "SCC1", 4);
    pq_sendint32(&out, 0);
    pq_sendint32(&out, n);
    pq_sendint32(&out, width);
    for (int i = 0; i < width; ++i)
    {
        Form_pg_attribute a = TupleDescAttr(desc, i);
        bytea *b = (bytea *) columns[i].data;

        pq_sendint32(&out, wire_type(a->atttypid));
        pq_sendint32(&out, a->atttypmod);
        pq_sendint32(&out, columns[i].len);
        pq_sendint32(&out, VARSIZE(b) - VARHDRSZ);
    }
    crc = directory_crc(out.data + VARHDRSZ, header);
    memcpy(out.data + VARHDRSZ + 4, &crc, 4);
    for (int i = 0; i < width; ++i)
    {
        bytea *b = (bytea *) columns[i].data;

        appendBinaryStringInfo(&out, VARDATA(b), VARSIZE(b) - VARHDRSZ);
        pfree(b);
    }
    ReleaseTupleDesc(desc);
    timer_stop(start, &metrics.compress_ns);
    PG_RETURN_BYTEA_P(pq_endtypsend(&out));
}

/* A cached vector owns its Datums. Detach it during use, so neither an
 * eviction nor ERROR during another column's decode can leave dangling
 * pointers. The query's scratch context then owns cleanup on every error. */
static void
detach(Vector *v)
{
    dlist_delete(&v->recent);
    dlist_delete(&v->bucket);
    used_bytes -= v->bytes;
    tuple_bytes -= v->tuple_size;
    --entries;
}

static void
trim_cache(Size limit)
{
    while (used_bytes > limit)
    {
        Vector *v = dlist_tail_element(Vector, recent, &lru);

        detach(v);
        MemoryContextDelete(v->context);
        ++metrics.evictions;
    }
}

static void
reset_admission(void)
{
    memset(&admission, 0, sizeof(admission));
}

static void
clear_cache(void)
{
    reset_admission();
    metrics.invalidations += entries;
    trim_cache(0);
}

static void
assign_cache(bool enabled, void *extra)
{
    if (!enabled)
        clear_cache();
}

/* Tuple copies are optional. Drop only the child contexts, keeping exact
 * vector identities usable under a smaller budget or after SET ... = off. */
static void
drop_tuple_copies(Size limit)
{
    dlist_iter it;

    dlist_reverse_foreach(it, &lru)
    {
        Vector *v = dlist_container(Vector, recent, it.cur);

        if (!tuple_bytes || used_bytes <= limit)
            break;
        if (!v->tuple_context)
            continue;
        MemoryContextDelete(v->tuple_context);
        v->tuple_context = NULL;
        v->keys = NULL;
        v->tuples = NULL;
        used_bytes -= v->tuple_size;
        tuple_bytes -= v->tuple_size;
        v->bytes -= v->tuple_size;
        v->tuple_size = 0;
    }
}

static void
assign_tuples(bool enabled, void *extra)
{
    if (!enabled)
        drop_tuple_copies(0);
}

static void
assign_admission(bool enabled, void *extra)
{
    reset_admission();
}

static void
assign_budget(int kb, void *extra)
{
    reset_admission();
    drop_tuple_copies((Size) kb * 1024);
    trim_cache((Size) kb * 1024);
}

void
sc_init_columns(void)
{
    sc_init_groups();
    dlist_init(&lru);
    for (int i = 0; i < BUCKETS; ++i)
        dlist_init(&buckets[i]);
    DefineCustomEnumVariable("sensor_compress.archive_compression",
                             "Choose Zstandard strategies for new SCC1 columns.", NULL,
                             &compression, SC_BALANCED, compression_options, PGC_USERSET, 0,
                             NULL, NULL, NULL);
    DefineCustomBoolVariable("sensor_compress.enable_columnar_writes",
                             "Write SCC1 on eligible, configured archives.", NULL,
                             &enable_writes, true, PGC_USERSET, 0, NULL, NULL, NULL);
    DefineCustomBoolVariable("sensor_compress.enable_archive_fast_output",
                             "Use fixed offsets for eligible dense archive projections.", NULL,
                             &fast_output, true, PGC_USERSET, 0, NULL, NULL, NULL);
    DefineCustomBoolVariable("sensor_compress.enable_archive_literal_like",
                             "Match simple UTF8 LIKE patterns directly on archive text.", NULL,
                             &literal_like, true, PGC_USERSET, 0, NULL, NULL, NULL);
    DefineCustomBoolVariable("sensor_compress.enable_archive_timing",
                             "Collect binary codec phase timings for this backend.", NULL,
                             &enable_timing, false, PGC_USERSET, 0, NULL, NULL, NULL);
    DefineCustomBoolVariable("sensor_compress.enable_archive_cache",
                             "Cache decoded archive columns in this backend.", NULL,
                             &enable_cache, false, PGC_USERSET, 0, NULL, assign_cache, NULL);
    DefineCustomBoolVariable("sensor_compress.enable_archive_cache_admission",
                             "Limit cache insertions for scans larger than the session budget.",
                             NULL, &adaptive_admission, true, PGC_USERSET, 0,
                             NULL, assign_admission, NULL);
    DefineCustomBoolVariable("sensor_compress.enable_archive_tuple_cache",
                             "Reuse complete rows after exact column cache hits.", NULL,
                             &cache_tuples, true, PGC_USERSET, 0, NULL, assign_tuples, NULL);
    DefineCustomIntVariable("sensor_compress.archive_cache_kb",
                            "Maximum retained column memory per backend.", NULL,
                            &cache_kb, 16384, 0, 1048576, PGC_USERSET, GUC_UNIT_KB,
                            NULL, assign_budget, NULL);
}

Datum
sc_archive_cache_clear(PG_FUNCTION_ARGS)
{
    int count = entries;

    clear_cache();
    PG_RETURN_INT32(count);
}

static dlist_head *
bucket_for(bytea *packed, int att)
{
    /* CRC is an index hint only. Compare every visible byte on hits. */
    return &buckets[(read32(VARDATA(packed) + 4) ^ att) % BUCKETS];
}

/* Observe both hits and full misses. A large sequential scan must not
 * acquire a short reuse distance just because most insertions were skipped.
 * Include the prospective packed copy on misses, exclude optional tuples. */
static bool
admit_vector(Vector *v, bytea *packed)
{
    Size limit = (Size) cache_kb * 1024;
    Size charge;
    uint32 tag, probe;
    AdmissionHint *hint;
    bool recent;

    if (!adaptive_admission)
        return true;
    if (admission.role != v->role)
    {
        reset_admission();
        admission.role = v->role;
    }
    charge = v->hit ? v->bytes - v->tuple_size : MemoryContextMemAllocated(v->context, false);
    if (!v->hit)
    {
        /* No admission policy can make an oversized vector fit. Do not
         * pollute the history or charge this as a policy skip. */
        if (charge > limit)
        {
            ++metrics.bypasses;
            ++metrics.oversize;
            return false;
        }
        charge += VARSIZE(packed);
    }
    tag = hash_combine(hash_combine(v->rowtype, v->att), read32(VARDATA(packed) + 4));
    hint = &admission.hints[hash_bytes_uint32(tag) % lengthof(admission.hints)];
    admission.position += charge;
    recent = hint->position && hint->tag == tag &&
        admission.position - hint->position <= limit;
    hint->position = admission.position;
    hint->tag = tag;
    if (v->hit || charge <= limit - used_bytes)
        return true;
    if (recent)
    {
        ++metrics.admission_reuses;
        return true;
    }
    /* Sample one in 32 unfamiliar requests under pressure. If even the
     * least recent vector had a verified hit, defer the first three probes
     * of each four. Repeated requests can still re-enter immediately. */
    probe = admission.pressure++;
    if (probe % 32 == 0 && (!entries || !dlist_tail_element(Vector, recent, &lru)->hit ||
                            (probe / 32) % 4 == 3))
    {
        ++metrics.admission_probes;
        return true;
    }
    ++metrics.bypasses;
    ++metrics.admission_skips;
    metrics.skipped_copy_bytes += VARSIZE(packed);
    return false;
}

static void
retain(Vector *v)
{
    Size limit = (Size) cache_kb * 1024;

    if (!v->packed)
        return;
    v->bytes = MemoryContextMemAllocated(v->context, true);
    if (v->bytes > limit)
    {
        ++metrics.bypasses;
        ++metrics.oversize;
        return;
    }
    trim_cache(limit - v->bytes);
    MemoryContextSetParent(v->context, TopMemoryContext);
    dlist_push_head(&lru, &v->recent);
    dlist_push_head(bucket_for(v->packed, v->att), &v->bucket);
    used_bytes += v->bytes;
    tuple_bytes += v->tuple_size;
    metrics.cache_peak = Max(metrics.cache_peak, used_bytes);
    if (!v->hit)
        ++metrics.admissions;
    ++entries;
}

/* The caller has consumed and checked the four wire length bytes before
 * data. A short varlena needs no alignment, a four-byte header does. */
static inline Datum
vector_text(char *data, int len, int *in_place)
{
    if (len <= VARATT_SHORT_MAX - VARHDRSZ_SHORT)
    {
        SET_VARSIZE_SHORT(data - VARHDRSZ_SHORT, len + VARHDRSZ_SHORT);
        ++*in_place;
        return PointerGetDatum(data - VARHDRSZ_SHORT);
    }
    if (PointerIsAligned(data, uint32))
    {
        SET_VARSIZE(data - VARHDRSZ, len + VARHDRSZ);
        ++*in_place;
        return PointerGetDatum(data - VARHDRSZ);
    }
    return PointerGetDatum(cstring_to_text_with_len(data, len));
}

static Datum
read_value(Form_pg_attribute a, StringInfo src, int *in_place)
{
    int len = a->attlen;
    const char *p;

    if (len < 0)
        len = pq_getmsgint(src, 4);
    if (len < 0 || len > src->len - src->cursor)
        sc_corrupt();
    p = pq_getmsgbytes(src, len);
    switch (a->atttypid)
    {
        case BOOLOID:
            if (*p != 0 && *p != 1)
                sc_corrupt();
            return BoolGetDatum(*p);
        case INT2OID:
        {
            uint16 u;

            memcpy(&u, p, 2);
            return Int16GetDatum((int16) pg_ntoh16(u));
        }
        case INT4OID:
        case FLOAT4OID:
            return Int32GetDatum((int32) read32(p));
        case INT8OID:
        case FLOAT8OID:
        {
            uint64 u;

            memcpy(&u, p, 8);
            return Int64GetDatum((int64) pg_ntoh64(u));
        }
        case TEXTOID:
        case VARCHAROID:
        case BPCHAROID:
            if (len && !pg_verify_mbstr(PG_UTF8, p, len, true))
                sc_corrupt();
            if (a->atttypmod >= VARHDRSZ)
            {
                int chars = pg_mbstrlen_with_len(p, len);

                if (chars > a->atttypmod - VARHDRSZ ||
                    (a->atttypid == BPCHAROID && chars != a->atttypmod - VARHDRSZ))
                    sc_corrupt();
            }
            if (in_place)
                return vector_text(src->data + src->cursor - len, len, in_place);
            return PointerGetDatum(cstring_to_text_with_len(p, len));
        case BYTEAOID:
            return PointerGetDatum(cstring_to_text_with_len(p, len));
        case UUIDOID:
        {
            char *copy = palloc(16);

            memcpy(copy, p, 16);
            return PointerGetDatum(copy);
        }
        default:
        {
            StringInfoData field;
            Datum result;
            PGFunction recv;

            switch (a->atttypid)
            {
                case NUMERICOID: recv = numeric_recv; break;
                case DATEOID: recv = date_recv; break;
                case TIMEOID: recv = time_recv; break;
                case TIMESTAMPOID: recv = timestamp_recv; break;
                case TIMESTAMPTZOID: recv = timestamptz_recv; break;
                default: sc_corrupt();
            }
            initReadOnlyStringInfo(&field, unconstify(char *, p), len);
            result = DirectFunctionCall3(recv, PointerGetDatum(&field),
                                         ObjectIdGetDatum(InvalidOid),
                                         Int32GetDatum(a->atttypmod));
            if (field.cursor != len)
                sc_corrupt();
            return result;
        }
    }
}

static bool
all_present(StringInfo src, int n)
{
    for (int i = 0; i < n / 8; ++i)
        if ((unsigned char) src->data[i] != 0xff)
            return false;
    if (n % 8 && (unsigned char) src->data[n / 8] != (1 << (n % 8)) - 1)
        return false;
    return true;
}

/* A single pass over an unbounded text/varchar stream. Check every length
 * before advancing, including the last record. Preserve UTF8 validation. */
static void
decode_text(Vector *v, StringInfo src, int *in_place)
{
    char *p = src->data + src->cursor;
    char *end = src->data + src->len;
    const char *previous = NULL;
    uint32 previous_len = 0;

    memset(v->nulls, false, v->nrows * sizeof(bool));
    for (int i = 0; i < v->nrows; ++i)
    {
        uint32 len;

        if (end - p < 4)
            sc_corrupt();
        len = read32(p);
        p += 4;
        if (len > end - p)
            sc_corrupt();
        /* The vector owns both the immutable bytes and any aligned copy.
         * A byte-identical run needs only one UTF8 check and one Datum. */
        if (previous && len == previous_len && !memcmp(p, previous, len))
        {
            v->values[i] = v->values[i-1];
            ++metrics.dense_reuses;
        }
        else
        {
            if (len && !pg_verify_mbstr(PG_UTF8, p, len, true))
                sc_corrupt();
            v->values[i] = vector_text(p, len, in_place);
            previous = p;
            previous_len = len;
        }
        p += len;
    }
    src->cursor = p - src->data;
}

/* Full projections with no NULLs have a contiguous fixed-width payload.
 * Check the exact length and presence bitmap once. Keep typmod rounding,
 * sparse selections and nullable columns on the normal receive path. */
static bool
decode_dense(Form_pg_attribute a, Vector *v, StringInfo src)
{
    int n = v->nrows;
    Oid type = a->atttypid;
    bool timestamp = (type == TIMESTAMPOID || type == TIMESTAMPTZOID) && a->atttypmod < 0;
    const char *data = src->data + src->cursor;

    if (!(sc_integer_type(type) || timestamp || type == FLOAT4OID || type == FLOAT8OID) ||
        src->len - src->cursor != n * a->attlen || !all_present(src, n))
        return false;
    memset(v->nulls, false, n * sizeof(bool));
    if (a->attlen == 8)
    {
        for (int i = 0; i < n; ++i)
        {
            uint64 bits;
            int64 value;

            memcpy(&bits, data + i * 8, 8);
            value = (int64) pg_ntoh64(bits);
            if (timestamp && !TIMESTAMP_NOT_FINITE(value) && !IS_VALID_TIMESTAMP(value))
                sc_corrupt();
            v->values[i] = Int64GetDatum(value);
        }
    }
    else if (a->attlen == 4)
    {
        for (int i = 0; i < n; ++i)
            v->values[i] = Int32GetDatum((int32) read32(data + i * 4));
    }
    else
    {
        for (int i = 0; i < n; ++i)
        {
            uint16 bits;

            memcpy(&bits, data + i * 2, 2);
            v->values[i] = Int16GetDatum((int16) pg_ntoh16(bits));
        }
    }
    src->cursor = src->len;
    return true;
}

static Vector *
decode_vector(bytea *packed, int rawlen, Oid rowtype, Form_pg_attribute a,
              int att, int n, ColumnStats *stats, const int *rows, int kept,
              bool predicate, bool verifying)
{
    MemoryContext context, old;
    Vector *v;
    bytea *raw;
    instr_time start;
    StringInfoData src;
    int next = 0;
    bool reuse_text = kept == n && sc_text_type(a->atttypid);
    int in_place = 0;
    bool cache = !verifying && enable_cache && cache_kb > 0;

    if (cache && (IsParallelWorker() || IsInParallelMode()))
    {
        cache = false;
        ++metrics.parallel_bypasses;
    }
    if (cache && (Size) n * (sizeof(Datum) + sizeof(bool)) + VARSIZE(packed) > (Size) cache_kb * 1024)
    {
        cache = false;
        ++metrics.oversize;
    }

    if (cache)
    {
        dlist_iter it;

        start = timer_start();
        dlist_foreach(it, bucket_for(packed, att))
        {
            v = dlist_container(Vector, bucket, it.cur);
            if (v->att == att && v->rowtype == rowtype && v->role == GetUserId() &&
                v->type == a->atttypid && v->typmod == a->atttypmod &&
                v->nrows == n && v->rawlen == rawlen &&
                VARSIZE(v->packed) == VARSIZE(packed))
            {
                bool equal;

                timer_stop(start, &metrics.lookup_ns);
                start = timer_start();
                equal = memcmp(VARDATA(v->packed), VARDATA(packed),
                               VARSIZE(packed) - VARHDRSZ) == 0;
                timer_stop(start, &metrics.compare_ns);
                ++metrics.comparisons;
                start = timer_start();
                if (!equal)
                    continue;
                v->hit = true;
                (void) admit_vector(v, packed);
                detach(v);
                MemoryContextSetParent(v->context, CurrentMemoryContext);
                timer_stop(start, &metrics.lookup_ns);
                ++metrics.hits;
                metrics.reused += rawlen;
                return v;
            }
        }
        timer_stop(start, &metrics.lookup_ns);
        ++metrics.misses;
        /* A hit is a complete vector, so it can be indexed by any row
         * list. Never insert or promote a newly decoded sparse vector. */
        if (kept < n)
        {
            ++metrics.bypasses;
            cache = false;
        }
    }
    else
        ++metrics.bypasses;

    context = AllocSetContextCreate(CurrentMemoryContext, "archive vector", ALLOCSET_SMALL_SIZES);
    old = MemoryContextSwitchTo(context);
    start = timer_start();
    raw = sc_decompress_body("SCV1", PointerGetDatum(packed), rawlen);
    timer_stop(start, &metrics.decompress_ns);
    start = timer_start();
    if (VARSIZE(raw) != rawlen + VARHDRSZ)
        sc_corrupt();
    initReadOnlyStringInfo(&src, VARDATA(raw), rawlen);
    src.cursor = (n + 7) / 8;
    ++stats->decoded;
    stats->raw += rawlen;
    v = palloc0(sizeof(Vector));
    v->context = context;
    v->role = GetUserId();
    v->rowtype = rowtype;
    v->att = att;
    v->type = a->atttypid;
    v->typmod = a->atttypmod;
    v->nrows = n;
    v->rawlen = rawlen;
    /* Further predicates can shrink the row list again. Preserve the source
     * indexes for their values. Only final output columns can pack densely. */
    v->complete = kept == n;
    v->compact = !predicate && kept < n;
    v->values = palloc0(sizeof(Datum) * (v->compact ? kept : n));
    v->nulls = palloc(sizeof(bool) * (v->compact ? kept : n));
    if (reuse_text && a->atttypmod < 0 && all_present(&src, n))
    {
        decode_text(v, &src, &in_place);
        stats->restored += n;
        metrics.dense_text += n;
        next = n;
    }
    else if (kept == n && decode_dense(a, v, &src))
    {
        stats->restored += n;
        stats->dense += n;
        next = n;
    }
    for (int r = next; r < n; ++r)
    {
        bool absent = !(src.data[r / 8] & (1 << (r % 8)));
        int pos = v->compact ? next : r;

        if (kept < n && (next == kept || rows[next] != r))
        {
            /* Skip the wire representation without invoking type input,
             * copying text, or allocating Datums for rejected rows. */
            if (!absent)
            {
                int len = a->attlen;

                if (len < 0)
                {
                    if (src.len - src.cursor < 4)
                        sc_corrupt();
                    len = read32(src.data + src.cursor);
                    src.cursor += 4;
                }
                if (len < 0 || len > src.len - src.cursor)
                    sc_corrupt();
                src.cursor += len;
            }
            continue;
        }
        v->nulls[pos] = absent;
        if (!absent)
        {
            v->values[pos] = read_value(a, &src, reuse_text ? &in_place : NULL);
            ++stats->restored;
        }
        ++next;
    }
    if (src.cursor != src.len || next != kept)
        sc_corrupt();
    stats->in_place += in_place;
    if (!in_place)
        pfree(raw);
    if (cache && admit_vector(v, packed))
    {
        if (next_identity)
            v->identity = next_identity++;
        v->packed = palloc(VARSIZE(packed));
        memcpy(v->packed, packed, VARSIZE(packed));
        metrics.copy_bytes += VARSIZE(packed);
    }
    MemoryContextSwitchTo(old);
    timer_stop(start, &metrics.restore_ns);
    return v;
}

/* One transition per selected integer column. Keep common sums in int64.
 * Flush to PostgreSQL numeric before overflow, including for INT64_MIN.
 * The final SUM cast and AVG division still belong to PostgreSQL. */
typedef struct
{
    int32 count;
    int64 sum;
    Numeric carry;
} IntegerTotal;

static Numeric
exact_sum(IntegerTotal *t)
{
    Numeric chunk = int64_to_numeric(t->sum);
    Numeric result;

    if (!t->carry)
        return chunk;
    result = numeric_add_opt_error(t->carry, chunk, NULL);
    pfree(t->carry);
    pfree(chunk);
    return result;
}

static inline void
add_integer(IntegerTotal *t, int64 value)
{
    int64 sum;

    ++t->count;
    if (unlikely(pg_add_s64_overflow(t->sum, value, &sum)))
    {
        t->carry = exact_sum(t);
        t->sum = value;
    }
    else
        t->sum = sum;
}

/* Exact integer statistics for the common case with no float/numeric
 * columns. Return SQL NULL for the existing general-purpose SQL path.
 * This produces the same [count,min,max,sum] JSONB, including empty sums. */
Datum
sc_integer_stats(PG_FUNCTION_ARGS)
{
    instr_time start = timer_start();
    ArrayType *items = PG_GETARG_ARRAYTYPE_P(0);
    Oid type = ARR_ELEMTYPE(items);
    int n = ArrayGetNItems(ARR_NDIM(items), ARR_DIMS(items));
    TupleDesc desc;
    IntegerTotal *totals;
    int64 *lo, *hi;
    int *atts;
    int count = 0;
    Datum *rows;
    bool *missing;
    StringInfoData buf;

    if (!OidIsValid(get_typ_typrelid(type)) || n < 1 || n > MAX_ROWS)
        PG_RETURN_NULL();
    desc = lookup_rowtype_tupdesc(type, -1);
    if (!supported(desc) || (Size) n * desc->natts > MAX_BYTES)
    {
        ReleaseTupleDesc(desc);
        PG_RETURN_NULL();
    }
    atts = palloc(sizeof(int) * desc->natts);
    for (int i = 0; i < desc->natts; ++i)
    {
        Oid oid = TupleDescAttr(desc, i)->atttypid;

        if (oid == NUMERICOID || oid == FLOAT4OID || oid == FLOAT8OID)
        {
            ReleaseTupleDesc(desc);
            PG_RETURN_NULL();
        }
        if (sc_integer_type(oid))
            atts[count++] = i;
    }
    totals = palloc0(sizeof(IntegerTotal) * count);
    lo = palloc(sizeof(int64) * count);
    hi = palloc(sizeof(int64) * count);
    deconstruct_array(items, type, -1, false, TYPALIGN_DOUBLE, &rows, &missing, &n);
    for (int r = 0; r < n && count; ++r)
    {
        Datum values[MaxTupleAttributeNumber];
        bool nulls[MaxTupleAttributeNumber];

        CHECK_FOR_INTERRUPTS();
        if (missing[r])
            continue;
        deform(rows[r], desc, values, nulls);
        for (int j = 0; j < count; ++j)
        {
            int att = atts[j];
            int64 x;

            if (nulls[att])
                continue;
            x = ordered_value(TupleDescAttr(desc, att)->atttypid, values[att]);
            if (!totals[j].count || x < lo[j])
                lo[j] = x;
            if (!totals[j].count || x > hi[j])
                hi[j] = x;
            add_integer(&totals[j], x);
        }
    }
    initStringInfo(&buf);
    appendStringInfoChar(&buf, '{');
    for (int j = 0; j < count; ++j)
    {
        if (j)
            appendStringInfoChar(&buf, ',');
        escape_json(&buf, NameStr(TupleDescAttr(desc, atts[j])->attname));
        if (!totals[j].count)
            appendStringInfoString(&buf, ":[0,null,null,null]");
        else
        {
            char *sum = DatumGetCString(DirectFunctionCall1(numeric_out,
                                        NumericGetDatum(exact_sum(&totals[j]))));

            appendStringInfo(&buf, ":[%d,\"" INT64_FORMAT "\",\"" INT64_FORMAT "\",\"%s\"]",
                             totals[j].count, lo[j], hi[j], sum);
        }
    }
    appendStringInfoChar(&buf, '}');
    ReleaseTupleDesc(desc);
    metrics.stats_rows += n;
    timer_stop(start, &metrics.stats_ns);
    return DirectFunctionCall1(jsonb_in, CStringGetDatum(buf.data));
}

static void
emit_totals(ReturnSetInfo *rs, IntegerTotal *totals, int n)
{
    int width = rs->setDesc->natts;
    Datum *values = palloc0(width * sizeof(Datum));
    bool *nulls = palloc0(width * sizeof(bool));
    instr_time start = timer_start();

    for (int i = 0; i < width; i += 2)
    {
        IntegerTotal *t = &totals[i / 2];

        values[i] = Int32GetDatum(t->count);
        if (t->count)
            values[i+1] = NumericGetDatum(exact_sum(t));
        else
            nulls[i+1] = true;
    }
    timer_stop(start, &metrics.aggregate_ns);
    start = timer_start();
    tuplestore_putvalues(rs->setResult, rs->setDesc, values, nulls);
    timer_stop(start, &metrics.emit_ns);
    metrics.summarized += n;
    ++metrics.emitted;
    metrics.output_columns += width;
}

static void
legacy_rows(ReturnSetInfo *rs, Datum payload, Oid rowtype, int expected,
            TupleDesc desc, const int *map, IntegerTotal *totals, ScGroup *group)
{
    bytea *body = sc_decompress_body("SCB1", payload, MAX_BYTES);
    int len = VARSIZE(body) - VARHDRSZ;
    ArrayType *array;
    Datum *rows;
    bool *absent;
    Datum *values = NULL;
    bool *nulls = NULL;
    int n;

    if (!pg_verify_mbstr(PG_UTF8, VARDATA(body), len, true))
        sc_corrupt();
    array = DatumGetArrayTypeP(OidInputFunctionCall(F_ARRAY_IN,
                                pnstrdup(VARDATA(body), len), rowtype, -1));
    if (ARR_NDIM(array) != 1 || ARR_DIMS(array)[0] != expected || expected < 1)
        sc_corrupt();
    deconstruct_array(array, rowtype, -1, false, TYPALIGN_DOUBLE, &rows, &absent, &n);
    if (map || group)
    {
        values = palloc(sizeof(Datum) * desc->natts);
        nulls = palloc(sizeof(bool) * desc->natts);
    }
    for (int r = 0; r < n; ++r)
    {
        HeapTupleData tuple = {0};

        if (absent[r])
            sc_corrupt();
        tuple.t_data = DatumGetHeapTupleHeader(rows[r]);
        tuple.t_len = HeapTupleHeaderGetDatumLength(tuple.t_data);
        if (map || group)
        {
            /* SCB1 always restores the entire row. Reduce integers or pack
             * the selected columns left for the native executor. */
            heap_deform_tuple(&tuple, desc, values, nulls);
            if (group)
            {
                if (sc_group_legacy(group, values, nulls))
                {
                    ++metrics.emitted;
                    metrics.output_columns += rs->setDesc->natts;
                }
                continue;
            }
            if (totals)
            {
                for (int i = 0; i < desc->natts; ++i)
                    if (map[i] >= 0 && !nulls[i])
                        add_integer(&totals[map[i]],
                                    ordered_value(TupleDescAttr(desc, i)->atttypid, values[i]));
                continue;
            }
            for (int i = 0; i < desc->natts; ++i)
                if (map[i] >= 0)
                {
                    values[map[i]] = values[i];
                    nulls[map[i]] = nulls[i];
                }
            tuplestore_putvalues(rs->setResult, rs->setDesc, values, nulls);
        }
        else
            tuplestore_puttuple(rs->setResult, &tuple);
    }
    ++metrics.legacy;
}

/* Cache one projection per anchor, never query results. Every vector
 * must first hit by exact visible bytes, type, role and layout in this
 * backend. A serial is a lifetime identity, not a content fingerprint.
 * Evicted siblings can never validate an old projection by address reuse.
 * The child context is charged to the normal LRU budget and follows the
 * detached anchor on ERROR. Never promote sparse or newly decoded data. */
static bool
emit_cached(ReturnSetInfo *rs, Vector **vectors, int count, int n, int kept, const int *rows,
            Datum *values, bool *nulls)
{
    Vector *anchor;
    Size limit = (Size) cache_kb * 1024;
    Size occupied = used_bytes;
    MemoryContext child, old;
    HeapTuple *tuples;
    uint64 *identity;

    if (!enable_cache || !cache_tuples || !count || !kept || !next_identity)
        return false;
    anchor = vectors[0];
    for (int j = 0; j < count; ++j)
    {
        Vector *v = vectors[j];

        if (!v->hit || v->compact || !v->identity)
            return false;
        if (VARSIZE(v->packed) > VARSIZE(anchor->packed))
            anchor = v;
        occupied += v->bytes;
    }
    if (anchor->tuples)
    {
        if (anchor->nkeys != count || anchor->width != rs->setDesc->natts)
            return false;
        for (int j = 0; j < count; ++j)
            if (anchor->keys[j] != vectors[j]->identity)
                return false;
        /* Only reuse tuples from a complete, previously verified projection.
         * Always evaluate the current filters and use their source row IDs. */
        for (int r = 0; r < kept; ++r)
        {
            CHECK_FOR_INTERRUPTS();
            tuplestore_puttuple(rs->setResult, anchor->tuples[rows ? rows[r] : r]);
        }
        if (kept == n)
            metrics.tuple_hits += n;
        else
            metrics.subset_hits += kept;
        return true;
    }

    /* Give the original vectors priority. Reserve headroom before
     * allocating; very wide rows can exceed the estimate, so check
     * actual bytes as well before committing the child to the LRU. */
    if (kept != n || occupied + (Size) n * (80 + count * 8) > limit * 3 / 4)
        return false;
    child = AllocSetContextCreate(anchor->context, "archive vector", ALLOCSET_SMALL_SIZES);
    old = MemoryContextSwitchTo(child);
    identity = palloc(sizeof(uint64) * count);
    tuples = palloc(sizeof(HeapTuple) * n);
    for (int j = 0; j < count; ++j)
        identity[j] = vectors[j]->identity;
    for (int r = 0; r < n; ++r)
    {
        CHECK_FOR_INTERRUPTS();
        for (int j = 0; j < count; ++j)
        {
            Vector *v = vectors[j];

            values[v->out] = v->values[r];
            nulls[v->out] = v->nulls[r];
        }
        tuples[r] = heap_form_tuple(rs->setDesc, values, nulls);
        tuplestore_puttuple(rs->setResult, tuples[r]);
    }
    MemoryContextSwitchTo(old);
    if (occupied + MemoryContextMemAllocated(child, true) > limit * 3 / 4)
    {
        MemoryContextDelete(child);
        ++metrics.tuple_bypasses;
    }
    else
    {
        anchor->keys = identity;
        anchor->nkeys = count;
        anchor->tuples = tuples;
        anchor->tuple_context = child;
        anchor->tuple_size = MemoryContextMemAllocated(child, true);
        anchor->width = rs->setDesc->natts;
        metrics.tuple_builds += n;
    }
    return true;
}

/* For dense, non-null, by-value projections, PostgreSQL's aligned offsets
 * are constant throughout a block. One trailing inline text field may vary
 * in size. Use the same scratch tuple for all rows. tuplestore_puttuple
 * copies it before returning. Nullable, partly decoded predicates and wider layouts fall back. */
static bool
emit_dense(ReturnSetInfo *rs, Vector **vectors, int count, int n, int kept, const int *rows)
{
    TupleDesc desc = rs->setDesc;
    Vector *fields[16] = {0};
    int offsets[16], lengths[16];
    int fixed = count;
    int prefix = MAXALIGN(SizeofHeapTupleHeader);
    int capacity;
    HeapTupleData tuple = {0};
    HeapTupleHeader header;

    if (!fast_output || !kept || !count || count > lengthof(fields) || count != desc->natts)
        return false;
    /* For one integer column the vector already is a Datum/null pair
     * per row. Let the tuplestore build its minimal tuple directly. */
    if (count == 1 && vectors[0]->out == 0 && sc_integer_type(vectors[0]->type) &&
        vectors[0]->type == TupleDescAttr(desc, 0)->atttypid &&
        !TupleDescAttr(desc, 0)->attisdropped)
    {
        Vector *v = vectors[0];

        for (int r = 0; r < kept; ++r)
        {
            int pos = v->compact || !rows ? r : rows[r];

            if ((r & 1023) == 0)
                CHECK_FOR_INTERRUPTS();
            tuplestore_putvalues(rs->setResult, desc, v->values + pos, v->nulls + pos);
        }
        metrics.single_rows += kept;
        return true;
    }
    for (int j = 0; j < count; ++j)
    {
        Vector *v = vectors[j];

        if ((!v->complete && !v->compact) || v->out < 0 || v->out >= count || fields[v->out] ||
            memchr(v->nulls, true, (v->compact ? kept : n) * sizeof(bool)))
            return false;
        fields[v->out] = v;
    }
    for (int j = 0; j < count; ++j)
    {
        Form_pg_attribute a = TupleDescAttr(desc, j);

        if (a->attisdropped || a->atttypid != fields[j]->type)
            return false;
        if (j == count - 1 && sc_text_type(a->atttypid))
        {
            --fixed;
            break;
        }
        if (!a->attbyval || a->attlen <= 0)
            return false;
        offsets[j] = att_align_nominal(prefix, a->attalign);
        lengths[j] = a->attlen;
        prefix = offsets[j] + a->attlen;
    }
    capacity = prefix + (fixed == count ? 0 : 256);
    tuple.t_data = header = palloc0(capacity);
    header->t_hoff = MAXALIGN(SizeofHeapTupleHeader);
    HeapTupleHeaderSetNatts(header, count);
    HeapTupleHeaderSetTypeId(header, desc->tdtypeid);
    HeapTupleHeaderSetTypMod(header, desc->tdtypmod);
    if (fixed != count)
        header->t_infomask |= HEAP_HASVARWIDTH;
    for (int r = 0; r < kept; ++r)
    {
        int pos = rows ? rows[r] : r;

        if ((r & 1023) == 0)
            CHECK_FOR_INTERRUPTS();
        tuple.t_len = prefix;
        if (fixed != count)
        {
            Vector *v = fields[fixed];
            text *str = DatumGetTextPP(v->values[v->compact ? r : pos]);
            int offset = VARATT_IS_SHORT(str) ? prefix : INTALIGN(prefix);
            int len = VARSIZE_ANY(str);

            tuple.t_len = offset + len;
            if (tuple.t_len > capacity)
            {
                capacity = Max(2 * capacity, tuple.t_len);
                tuple.t_data = header = repalloc(header, capacity);
            }
            /* A previous short varlena can occupy long-header padding. */
            if (offset != prefix)
                memset((char *) header + prefix, 0, offset - prefix);
            memcpy((char *) header + offset, str, len);
        }
        for (int j = 0; j < fixed; ++j)
        {
            Vector *v = fields[j];

            store_att_byval((char *) header + offsets[j], v->values[v->compact ? r : pos], lengths[j]);
        }
        HeapTupleHeaderSetDatumLength(header, tuple.t_len);
        tuplestore_puttuple(rs->setResult, &tuple);
    }
    pfree(header);
    metrics.fast_rows += kept;
    return true;
}

/* Compare the actual decoded values, not just compressed or wire bytes.
 * Float sign bits and NaN payloads, bpchar padding and numeric scale must
 * survive. Compare only the storage width, ignoring unused Datum bits. */
static bool
same_field(Form_pg_attribute a, Datum left, Datum right)
{
    bytea *x, *y;

    switch (a->attlen)
    {
        case 1: return DatumGetBool(left) == DatumGetBool(right);
        case 2: return DatumGetInt16(left) == DatumGetInt16(right);
        case 4: return DatumGetUInt32(left) == DatumGetUInt32(right);
        case 8: return DatumGetInt64(left) == DatumGetInt64(right);
        case 16: return memcmp(DatumGetPointer(left), DatumGetPointer(right), 16) == 0;
        case -1: break;
        default: sc_corrupt();
    }
    if (a->atttypid == NUMERICOID)
    {
        x = DatumGetByteaP(DirectFunctionCall1(numeric_send, left));
        y = DatumGetByteaP(DirectFunctionCall1(numeric_send, right));
    }
    else
    {
        x = DatumGetByteaPP(left);
        y = DatumGetByteaPP(right);
    }
    return VARSIZE_ANY_EXHDR(x) == VARSIZE_ANY_EXHDR(y) &&
        !memcmp(VARDATA_ANY(x), VARDATA_ANY(y), VARSIZE_ANY_EXHDR(x));
}

static void
verify_vectors(TupleDesc desc, Datum *original, Vector **vectors, int n)
{
    MemoryContext tmp = AllocSetContextCreate(CurrentMemoryContext, "archive compare row",
                                              ALLOCSET_SMALL_SIZES);
    MemoryContext old = MemoryContextSwitchTo(tmp);

    for (int r = 0; r < n; ++r)
    {
        Datum values[MaxTupleAttributeNumber];
        bool nulls[MaxTupleAttributeNumber];

        CHECK_FOR_INTERRUPTS();
        deform(original[r], desc, values, nulls);
        for (int j = 0; j < desc->natts; ++j)
        {
            Vector *v = vectors[j];

            if (v->att != j || v->nulls[r] != nulls[j] ||
                (!nulls[j] && !same_field(TupleDescAttr(desc, j), values[j], v->values[r])))
                ereport(ERROR, (errcode(ERRCODE_DATA_EXCEPTION),
                                errmsg("archive round-trip check failed"),
                                errdetail("Row %d, column %d.", r + 1, j + 1)));
        }
        MemoryContextReset(tmp);
    }
    MemoryContextSwitchTo(old);
    MemoryContextDelete(tmp);
    metrics.verified_rows += n;
}

static void
read_columns(ReturnSetInfo *rs, Datum payload, Oid rowtype, int expected,
             bytea *mask, bool placeholder, ArrayType *program, ArrayType *bounds,
             TupleDesc desc, const int *map, IntegerTotal *totals, Datum *original, ScGroup *group)
{
    int width = desc->natts;
    int header = PREFIX + width * ENTRY;
    Size length;
    bytea *directory;
    const char *data;
    uint32 crc;
    int n;
    Size offset = header, total = 0;
    Vector **vectors;
    RowFilter filters[SC_MAX_FILTERS];
    bool *filtering = palloc0(width * sizeof(bool));
    int *rows = NULL;
    int *order, *offsets;
    int nf, npred, nread, kept;
    int count = 0;
    instr_time start;
    Datum *values = palloc0(sizeof(Datum) * rs->setDesc->natts);
    bool *nulls = palloc(sizeof(bool) * rs->setDesc->natts);

    memset(nulls, true, sizeof(bool) * rs->setDesc->natts);
    ++metrics.blocks;
    if (placeholder)
    {
        ++metrics.placeholders;
        tuplestore_putvalues(rs->setResult, rs->setDesc, values, nulls);
        return;
    }
    if (!supported(desc) || (mask && VARSIZE_ANY_EXHDR(mask) != width))
        ereport(ERROR, (errcode(ERRCODE_DATATYPE_MISMATCH),
                        errmsg("invalid archive descriptor or projection")));
    nf = parse_filters(program, bounds, desc, mask, filters);
    length = toast_raw_datum_size(payload) - VARHDRSZ;
    if (length < 4 || length > MAX_BYTES * 2)
        sc_corrupt();
    start = timer_start();
    directory = PG_DETOAST_DATUM_SLICE(payload, 0, header);
    timer_stop(start, &metrics.slice_ns);
    data = VARDATA(directory);
    if (memcmp(data, "SCB1", 4) == 0)
    {
        if (original)
            sc_corrupt();
        legacy_rows(rs, payload, rowtype, expected, desc, map, totals, group);
        return;
    }
    if (VARSIZE(directory) != header + VARHDRSZ || memcmp(data, "SCC1", 4) != 0)
        sc_corrupt();
    crc = directory_crc(data, header);
    n = read32(data + 8);
    if (memcmp(data + 4, &crc, 4) != 0 || read32(data + 12) != width ||
        n < 1 || n > MAX_ROWS || (expected != -1 && expected != n) ||
        (Size) n * width > MAX_BYTES)
        sc_corrupt();
    metrics.headers += header;
    if (VARATT_IS_EXTERNAL_ONDISK(DatumGetPointer(payload)))
        ++metrics.external;
    if (!mask)
        ++metrics.full;

    order = palloc(sizeof(int) * width);
    offsets = palloc(sizeof(int) * width);
    npred = order_filters(filters, nf, order, filtering);
    nread = npred;
    /* Validate the entire directory before fetching even one stream. */
    for (int i = 0; i < width; ++i)
    {
        Form_pg_attribute a = TupleDescAttr(desc, i);
        const char *entry = data + PREFIX + ENTRY * i;
        uint32 raw = read32(entry + 8);
        uint32 packed = read32(entry + 12);

        if (read32(entry) != wire_type(a->atttypid) ||
            (int32) read32(entry + 4) != a->atttypmod ||
            raw < (n + 7) / 8 || raw > MAX_BYTES - total ||
            packed <= HEADER_SIZE || packed > length - offset)
            sc_corrupt();
        offsets[i] = offset;
        if ((!mask || VARDATA_ANY(mask)[i]) && !filtering[i])
            order[nread++] = i;
        total += raw;
        offset += packed;
    }
    if (offset != length)
        sc_corrupt();
    vectors = palloc(sizeof(Vector *) * width);
    if (nf)
    {
        rows = palloc(sizeof(int) * n);
        for (int r = 0; r < n; ++r)
            rows[r] = r;
        ++metrics.filtered;
        metrics.scanned += n;
    }
    kept = n;
    /* The same sorted source row numbers drive all predicate and output
     * decoders. A zero count skips every remaining TOAST slice. */
    for (int j = 0; j < nread; ++j)
    {
        int i = order[j];
        int packed = read32(data + PREFIX + ENTRY * i + 12);
        ColumnStats *stats = &metrics.col[i];
        bytea *part;
        Vector *v;

        if (!kept)
        {
            metrics.skipped += nread - j;
            break;
        }
        CHECK_FOR_INTERRUPTS();
        start = timer_start();
        part = PG_DETOAST_DATUM_SLICE(payload, offsets[i], packed);
        timer_stop(start, &metrics.slice_ns);
        if (VARSIZE(part) != packed + VARHDRSZ)
            sc_corrupt();
        ++stats->requests;
        stats->packed += packed;
        stats->last_offset = offsets[i];
        stats->last_length = packed;
        v = decode_vector(part, read32(data + PREFIX + ENTRY * i + 8), rowtype,
                          TupleDescAttr(desc, i), i, n, stats, rows, kept, j < npred, original != NULL);
        /* A cached vector can be reused in a different projection. */
        v->out = map ? map[i] : i;
        pfree(part);
        if (totals)
        {
            IntegerTotal *t = &totals[v->out];

            Assert(!nf && !v->compact);
            start = timer_start();
            for (int r = 0; r < n; ++r)
            {
                if ((r & 1023) == 0)
                    CHECK_FOR_INTERRUPTS();
                if (!v->nulls[r])
                    add_integer(t, ordered_value(v->type, v->values[r]));
            }
            timer_stop(start, &metrics.aggregate_ns);
            /* No later tuple references this vector. Keep only the
             * running totals unless the ordinary cache retains it. */
            if (v->packed)
                retain(v);
            else
                MemoryContextDelete(v->context);
            continue;
        }
        vectors[count++] = v;
        if (j < npred)
        {
            ++metrics.filter_columns;
            start = timer_start();
            for (int k = 0; k < nf && kept; ++k)
                if (filters[k].att == i)
                    kept = select_rows(v, &filters[k], rows, kept);
            timer_stop(start, &metrics.filter_ns);
        }
    }
    if (nf)
    {
        metrics.selected += kept;
        if (kept == 0)
            ++metrics.empty;
    }
    if (totals)
        return;
    if (original)
    {
        if (count != width || kept != n)
            sc_corrupt();
        verify_vectors(desc, original, vectors, n);
        return;
    }
    if (group)
    {
        start = timer_start();
        for (int j = 0; j < count; ++j)
        {
            Vector *v = vectors[j];

            sc_group_bind(group, v->att+1, v->values, v->nulls);
        }
        kept = sc_group_run(group, n);
        metrics.emitted += kept;
        metrics.output_columns += (uint64) kept * rs->setDesc->natts;
        timer_stop(start, &metrics.aggregate_ns);
        for (int j = 0; j < count; ++j)
            retain(vectors[j]);
        return;
    }
    metrics.emitted += kept;
    metrics.output_columns += (uint64) kept * rs->setDesc->natts;
    start = timer_start();
    if (emit_cached(rs, vectors, count, n, kept, rows, values, nulls) ||
        emit_dense(rs, vectors, count, n, kept, rows))
        kept = 0;  /* Already sent all rows to the tuplestore. */
    for (int r = 0; r < kept; ++r)
    {
        CHECK_FOR_INTERRUPTS();
        for (int j = 0; j < count; ++j)
        {
            Vector *v = vectors[j];
            int pos = (v->compact || !rows) ? r : rows[r];

            values[v->out] = v->values[pos];
            nulls[v->out] = v->nulls[pos];
        }
        tuplestore_putvalues(rs->setResult, rs->setDesc, values, nulls);
    }
    timer_stop(start, &metrics.emit_ns);
    for (int j = 0; j < count; ++j)
        retain(vectors[j]);
}

/* Use the normal SCC1 directory, CRC, decompressor and type receivers.
 * A verification never uses or seeds the backend cache. The entire scratch
 * context goes away before the next block. No SRF or second array. */
Datum
sc_verify_columns(PG_FUNCTION_ARGS)
{
    instr_time start = timer_start();
    ArrayType *items = PG_GETARG_ARRAYTYPE_P(1);
    Oid type = ARR_ELEMTYPE(items);
    int n = ArrayGetNItems(ARR_NDIM(items), ARR_DIMS(items));
    ReturnSetInfo rs = {0};
    MemoryContext scratch, old;
    Datum *rows;
    bool *missing;

    if (n < 1 || n > MAX_ROWS || ARR_NDIM(items) != 1 || ARR_LBOUND(items)[0] != 1 ||
        !OidIsValid(get_typ_typrelid(type)))
        sc_corrupt();
    rs.setDesc = lookup_rowtype_tupdesc(type, -1);
    scratch = AllocSetContextCreate(CurrentMemoryContext, "archive verify", ALLOCSET_DEFAULT_SIZES);
    old = MemoryContextSwitchTo(scratch);
    deconstruct_array(items, type, -1, false, TYPALIGN_DOUBLE, &rows, &missing, &n);
    if (memchr(missing, true, n * sizeof(bool)))
        sc_corrupt();
    read_columns(&rs, PG_GETARG_DATUM(0), type, n, NULL, false, NULL, NULL,
                 rs.setDesc, NULL, NULL, rows, NULL);
    MemoryContextSwitchTo(old);
    MemoryContextDelete(scratch);
    ReleaseTupleDesc(rs.setDesc);
    timer_stop(start, &metrics.verify_ns);
    PG_RETURN_VOID();
}

Datum
sc_archive_rows(PG_FUNCTION_ARGS)
{
    ReturnSetInfo *rs = (ReturnSetInfo *) fcinfo->resultinfo;
    Oid rowtype = get_element_type(get_fn_expr_argtype(fcinfo->flinfo, 1));
    MemoryContext scratch, old;

    if (PG_ARGISNULL(0) || !OidIsValid(get_typ_typrelid(rowtype)))
        sc_corrupt();
    InitMaterializedSRF(fcinfo, MAT_SRF_USE_EXPECTED_DESC);
    if (rs->setDesc->tdtypeid != rowtype)
        sc_corrupt();
    scratch = AllocSetContextCreate(CurrentMemoryContext, "archive block", ALLOCSET_DEFAULT_SIZES);
    old = MemoryContextSwitchTo(scratch);
    read_columns(rs, PG_GETARG_DATUM(0), rowtype, PG_ARGISNULL(3) ? -1 : PG_GETARG_INT32(3),
                 PG_ARGISNULL(7) ? NULL : PG_GETARG_BYTEA_PP(7),
                 !PG_ARGISNULL(8) && PG_GETARG_BOOL(8),
                 PG_NARGS() > 9 && !PG_ARGISNULL(9) ? PG_GETARG_ARRAYTYPE_P(9) : NULL,
                 NULL, rs->setDesc, NULL, NULL, NULL, NULL);
    MemoryContextSwitchTo(old);
    MemoryContextDelete(scratch);
    PG_RETURN_NULL();
}

Datum
sc_archive_group(PG_FUNCTION_ARGS)
{
    ReturnSetInfo *rs = (ReturnSetInfo *) fcinfo->resultinfo;
    Oid rowtype = get_element_type(get_fn_expr_argtype(fcinfo->flinfo, 1));
    MemoryContext scratch, old;
    TupleDesc source;
    ScGroup *group;
    bytea *mask;

    if (PG_ARGISNULL(0) || PG_ARGISNULL(2) || PG_ARGISNULL(3) || PG_ARGISNULL(4) ||
        !OidIsValid(get_typ_typrelid(rowtype)) ||
        PG_GETARG_INT32(2) < 1 || PG_GETARG_INT32(2) > MAX_ROWS)
        sc_corrupt();
    InitMaterializedSRF(fcinfo, MAT_SRF_USE_EXPECTED_DESC);
    scratch = AllocSetContextCreate(CurrentMemoryContext, "archive block groups", ALLOCSET_DEFAULT_SIZES);
    old = MemoryContextSwitchTo(scratch);
    source = lookup_rowtype_tupdesc(rowtype, -1);
    mask = palloc0(VARHDRSZ + source->natts);
    SET_VARSIZE(mask, VARHDRSZ + source->natts);
    group = sc_group_prepare(fcinfo, source, rs, mask);
    ++metrics.projected;
    read_columns(rs, PG_GETARG_DATUM(0), rowtype, PG_GETARG_INT32(2), mask,
                 false, NULL, NULL, source, NULL, NULL, NULL, group);
    ReleaseTupleDesc(source);
    MemoryContextSwitchTo(old);
    MemoryContextDelete(scratch);
    PG_RETURN_NULL();
}

typedef enum { PROJECT_ROWS, AGGREGATE_ROWS, INTEGER_TOTALS } ProjectionKind;

/* SETOF record can also be called directly. Match every output slot
 * against the real composite type before constructing even one tuple. */
static Datum
projected_rows(FunctionCallInfo fcinfo, ProjectionKind kind)
{
    ReturnSetInfo *rs = (ReturnSetInfo *) fcinfo->resultinfo;
    Oid rowtype = get_element_type(get_fn_expr_argtype(fcinfo->flinfo, 1));
    MemoryContext scratch, old;
    TupleDesc source;
    bytea *mask;
    bool aggregate = kind != PROJECT_ROWS;
    bool covered = aggregate && !PG_ARGISNULL(4) && PG_GETARG_BOOL(4);
    IntegerTotal *totals = NULL;
    int *map;
    int count = 0;

    if (PG_ARGISNULL(0) || PG_ARGISNULL(2) || PG_ARGISNULL(3) ||
        !OidIsValid(get_typ_typrelid(rowtype)) || PG_GETARG_INT32(2) < 1)
        sc_corrupt();
    InitMaterializedSRF(fcinfo, MAT_SRF_USE_EXPECTED_DESC);
    scratch = AllocSetContextCreate(CurrentMemoryContext, "archive block", ALLOCSET_DEFAULT_SIZES);
    old = MemoryContextSwitchTo(scratch);
    source = lookup_rowtype_tupdesc(rowtype, -1);
    mask = PG_GETARG_BYTEA_PP(3);
    if (VARSIZE_ANY_EXHDR(mask) != source->natts)
        sc_corrupt();
    map = palloc(sizeof(int) * source->natts);
    for (int i = 0; i < source->natts; ++i)
    {
        Form_pg_attribute in = TupleDescAttr(source, i);
        Form_pg_attribute out;

        map[i] = -1;
        if (!VARDATA_ANY(mask)[i])
            continue;
        if (VARDATA_ANY(mask)[i] != 1 || count >= rs->setDesc->natts)
            sc_corrupt();
        out = TupleDescAttr(rs->setDesc, count);
        if (kind == INTEGER_TOTALS)
        {
            Form_pg_attribute sum;

            if (in->attisdropped || !sc_integer_type(in->atttypid) ||
                out->attisdropped || out->atttypid != INT4OID || count+1 >= rs->setDesc->natts)
                sc_corrupt();
            sum = TupleDescAttr(rs->setDesc, count+1);
            if (sum->attisdropped || sum->atttypid != NUMERICOID || sum->atttypmod != -1)
                sc_corrupt();
            map[i] = count / 2;
            count += 2;
            continue;
        }
        if (out->attisdropped || out->atttypid != in->atttypid ||
            out->atttypmod != in->atttypmod)
            sc_corrupt();
        map[i] = count++;
    }
    if (!count || count != rs->setDesc->natts)
        sc_corrupt();
    if (kind == INTEGER_TOTALS && !covered)
        totals = palloc0(sizeof(IntegerTotal) * (count / 2));
    ++metrics.projected;
    /* Missing statistics can make the coverage expression NULL. Only
     * true permits skipping the payload. The native aggregate applies any
     * time bounds itself, so it needs no reader-side filter program. */
    read_columns(rs, PG_GETARG_DATUM(0), rowtype, PG_GETARG_INT32(2), mask,
                 covered,
                 aggregate || PG_ARGISNULL(4) ? NULL : PG_GETARG_ARRAYTYPE_P(4),
                 aggregate || PG_ARGISNULL(5) ? NULL : PG_GETARG_ARRAYTYPE_P(5), source, map, totals, NULL, NULL);
    if (totals)
        emit_totals(rs, totals, PG_GETARG_INT32(2));
    ReleaseTupleDesc(source);
    MemoryContextSwitchTo(old);
    MemoryContextDelete(scratch);
    PG_RETURN_NULL();
}

Datum
sc_archive_project(PG_FUNCTION_ARGS)
{
    return projected_rows(fcinfo, PROJECT_ROWS);
}

Datum
sc_archive_aggregate_rows(PG_FUNCTION_ARGS)
{
    return projected_rows(fcinfo, AGGREGATE_ROWS);
}

Datum
sc_archive_integer_totals(PG_FUNCTION_ARGS)
{
    return projected_rows(fcinfo, INTEGER_TOTALS);
}

/* Per-backend counters. Resetting the counters does not flush the cache. */
Datum
sc_archive_metrics(PG_FUNCTION_ARGS)
{
    StringInfoData json;
    bool first = true;

    initStringInfo(&json);
    appendStringInfoChar(&json, '{');
    sc_group_metrics(&json, PG_GETARG_BOOL(0));
    sc_topn_metrics(&json, PG_GETARG_BOOL(0));
    appendStringInfo(&json,
        "\"blocks\":" UINT64_FORMAT ",\"directory_bytes\":" UINT64_FORMAT
        ",\"legacy\":" UINT64_FORMAT ",\"full\":" UINT64_FORMAT
        ",\"placeholders\":" UINT64_FORMAT ",\"external\":" UINT64_FORMAT
        ",\"projected_blocks\":" UINT64_FORMAT ",\"emitted_rows\":" UINT64_FORMAT
        ",\"emitted_fields\":" UINT64_FORMAT ",\"summarized_rows\":" UINT64_FORMAT
        ",\"filter_blocks\":" UINT64_FORMAT ",\"filter_input_rows\":" UINT64_FORMAT
        ",\"filter_output_rows\":" UINT64_FORMAT ",\"empty_blocks\":" UINT64_FORMAT
        ",\"skipped_columns\":" UINT64_FORMAT ",\"filter_columns\":" UINT64_FORMAT
        ",\"hits\":" UINT64_FORMAT ",\"misses\":" UINT64_FORMAT
        ",\"bypasses\":" UINT64_FORMAT ",\"evictions\":" UINT64_FORMAT
        ",\"invalidations\":" UINT64_FORMAT ",\"reused_bytes\":" UINT64_FORMAT
        ",\"comparisons\":" UINT64_FORMAT ",\"tuple_hit_rows\":" UINT64_FORMAT
        ",\"tuple_build_rows\":" UINT64_FORMAT ",\"tuple_bypasses\":" UINT64_FORMAT
        ",\"tuple_subset_rows\":" UINT64_FORMAT
        ",\"cache_limit_bytes\":%zu,\"cache_peak_bytes\":%zu"
        ",\"vector_cache_bytes\":%zu,\"tuple_cache_bytes\":%zu"
        ",\"oversize_bypasses\":" UINT64_FORMAT ",\"parallel_bypasses\":" UINT64_FORMAT
        ",\"cache_admissions\":" UINT64_FORMAT ",\"admission_skips\":" UINT64_FORMAT
        ",\"admission_probes\":" UINT64_FORMAT ",\"admission_reuses\":" UINT64_FORMAT
        ",\"cache_copy_bytes\":" UINT64_FORMAT ",\"skipped_copy_bytes\":" UINT64_FORMAT
        ",\"compression_trials\":" UINT64_FORMAT ",\"compression_saved_bytes\":" UINT64_FORMAT
        ",\"fast_output_rows\":" UINT64_FORMAT ",\"dense_text_rows\":" UINT64_FORMAT
        ",\"dense_text_reuses\":" UINT64_FORMAT
        ",\"single_output_rows\":" UINT64_FORMAT ",\"literal_like_rows\":" UINT64_FORMAT
        ",\"literal_like_reuses\":" UINT64_FORMAT ",\"verified_rows\":" UINT64_FORMAT
        ",\"integer_stats_rows\":" UINT64_FORMAT ",\"text_allocated_bytes\":" UINT64_FORMAT
        ",\"regexp_prefix_keys\":" UINT64_FORMAT ",\"regexp_prefix_hits\":" UINT64_FORMAT
        ",\"regexp_calls\":" UINT64_FORMAT
        ",\"regexp_hits\":" UINT64_FORMAT ",\"regexp_bypasses\":" UINT64_FORMAT
        ",\"cache_bytes\":%zu,\"entries\":%d,\"timing_ns\":{"
        "\"verify\":" UINT64_FORMAT ",\"stats\":" UINT64_FORMAT ",\"regexp\":" UINT64_FORMAT ","
        "\"slice\":" UINT64_FORMAT ",\"lookup\":" UINT64_FORMAT
        ",\"compare\":" UINT64_FORMAT ","
        "\"size\":" UINT64_FORMAT ",\"encode\":" UINT64_FORMAT
        ",\"compress\":" UINT64_FORMAT ",\"decompress\":" UINT64_FORMAT
        ",\"restore\":" UINT64_FORMAT ",\"emit\":" UINT64_FORMAT
        ",\"filter\":" UINT64_FORMAT ",\"aggregate\":" UINT64_FORMAT "},\"columns\":{",
        metrics.blocks, metrics.headers, metrics.legacy, metrics.full,
        metrics.placeholders, metrics.external, metrics.projected, metrics.emitted,
        metrics.output_columns, metrics.summarized, metrics.filtered, metrics.scanned,
        metrics.selected, metrics.empty, metrics.skipped, metrics.filter_columns,
        metrics.hits, metrics.misses,
        metrics.bypasses, metrics.evictions, metrics.invalidations,
        metrics.reused, metrics.comparisons, metrics.tuple_hits, metrics.tuple_builds,
        metrics.tuple_bypasses, metrics.subset_hits,
        (Size) cache_kb * 1024, metrics.cache_peak, used_bytes - tuple_bytes, tuple_bytes,
        metrics.oversize, metrics.parallel_bypasses,
        metrics.admissions, metrics.admission_skips, metrics.admission_probes,
        metrics.admission_reuses, metrics.copy_bytes, metrics.skipped_copy_bytes,
        metrics.trials, metrics.saved, metrics.fast_rows, metrics.dense_text, metrics.dense_reuses,
        metrics.single_rows, metrics.literal_rows, metrics.literal_reuses,
        metrics.verified_rows, metrics.stats_rows,
        metrics.text_allocated, metrics.prefix_keys, metrics.prefix_hits,
        metrics.text_calls, metrics.text_hits, metrics.text_bypass,
        used_bytes, entries, metrics.verify_ns, metrics.stats_ns, metrics.text_ns, metrics.slice_ns, metrics.lookup_ns,
        metrics.compare_ns, metrics.size_ns, metrics.encode_ns,
        metrics.compress_ns, metrics.decompress_ns, metrics.restore_ns, metrics.emit_ns, metrics.filter_ns,
        metrics.aggregate_ns);
    for (int i = 0; i < lengthof(metrics.col); ++i)
    {
        ColumnStats *c = &metrics.col[i];

        if (!c->requests)
            continue;
        appendStringInfo(&json,
            "%s\"%d\":{\"requests\":" UINT64_FORMAT ",\"packed\":" UINT64_FORMAT
            ",\"decoded\":" UINT64_FORMAT ",\"raw\":" UINT64_FORMAT
            ",\"restored\":" UINT64_FORMAT ",\"in_place\":" UINT64_FORMAT ",\"dense\":" UINT64_FORMAT
            ",\"last_offset\":%d,\"last_length\":%d}",
            first ? "" : ",", i + 1, c->requests, c->packed, c->decoded, c->raw,
            c->restored, c->in_place, c->dense, c->last_offset, c->last_length);
        first = false;
    }
    appendStringInfoString(&json, "}}");
    if (PG_GETARG_BOOL(0))
    {
        memset(&metrics, 0, sizeof(metrics));
        metrics.cache_peak = used_bytes;
    }
    return DirectFunctionCall1(jsonb_in, CStringGetDatum(json.data));
}
