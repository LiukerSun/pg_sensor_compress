/* PostgreSQL owns the rows and indexes. This codec owns one bounded block. */
#include "postgres.h"
#include "fmgr.h"
#include "funcapi.h"
#include "access/detoast.h"
#include "common/int.h"
#include "lib/stringinfo.h"
#include "port/pg_bswap.h"
#include "port/pg_crc32c.h"
#include "utils/array.h"
#include "utils/builtins.h"

#include <math.h>
#include <zstd.h>
#include "utils/jsonb.h"
#include "utils/hsearch.h"
#include "common/shortest_dec.h"
#include "miscadmin.h"
#include "codec.h"

PG_MODULE_MAGIC;

PG_FUNCTION_INFO_V1(sc_pack);
PG_FUNCTION_INFO_V1(sc_unpack);
PG_FUNCTION_INFO_V1(sc_compress_bytes);
PG_FUNCTION_INFO_V1(sc_decompress_bytes);

PG_FUNCTION_INFO_V1(sc_pack_v2);
PG_FUNCTION_INFO_V1(sc_block_info);
PG_FUNCTION_INFO_V1(sc_compress_log);
PG_FUNCTION_INFO_V1(sc_decompress_log);
PG_FUNCTION_INFO_V1(sc_mqtt_archive);
PG_FUNCTION_INFO_V1(sc_mqtt_restore);

enum ValueMode { RAW_BITS, FROM_FIRST, FROM_PREVIOUS };

pg_noreturn void
sc_corrupt(void)
{
    ereport(ERROR, (errcode(ERRCODE_INVALID_BINARY_REPRESENTATION),
                    errmsg("invalid or damaged sensor_compress block")));
    pg_unreachable();
}

static void
check_size(Datum arg, Size limit)
{
    if (toast_raw_datum_size(arg) > limit + VARHDRSZ)
        ereport(ERROR, (errcode(ERRCODE_PROGRAM_LIMIT_EXCEEDED),
                        errmsg("sensor_compress input exceeds %zu bytes", limit)));
}

/* The CRC covers the uncompressed body, including the numeric encoding mode. */
static uint32
checksum(const void *data, Size len)
{
    pg_crc32c crc;

    INIT_CRC32C(crc);
    COMP_CRC32C(crc, data, len);
    FIN_CRC32C(crc);
    return pg_hton32(crc);
}

static bytea *
compress_frame(ZSTD_CCtx *ctx, const char *tag, const char *src, Size len, int level,
               uint32 crc)
{
    Size bound = ZSTD_compressBound(len);
    bytea *result = palloc(VARHDRSZ + HEADER_SIZE + bound);
    char *out = VARDATA(result);
    Size size;

    memcpy(out, tag, 4);
    memcpy(out + 4, &crc, 4);
    if (ctx)
        size = ZSTD_compressCCtx(ctx, out + HEADER_SIZE, bound, src, len, level);
    else
        size = ZSTD_compress(out + HEADER_SIZE, bound, src, len, level);
    if (ZSTD_isError(size))
        ereport(ERROR, (errmsg("Zstandard compression failed: %s", ZSTD_getErrorName(size))));
    SET_VARSIZE(result, VARHDRSZ + HEADER_SIZE + size);
    return result;
}

bytea *
sc_compress_body(const char *tag, const char *src, Size len, int level)
{
    return compress_frame(NULL, tag, src, len, level, checksum(src, len));
}

/* A context lasts one block, never a transaction or backend. Each call to
 * compressCCtx starts an independent frame with no dictionary or history.
 * Preserve the original raw lengths for the SCC1 directory. */
void
sc_compress_columns(StringInfoData *columns, int width, ColumnCompression policy,
                    uint64 *trials, uint64 *saved)
{
    ZSTD_CCtx *ctx = ZSTD_createCCtx();

    if (!ctx)
        ereport(ERROR, (errcode(ERRCODE_OUT_OF_MEMORY),
                        errmsg("cannot allocate Zstandard compression context")));
    PG_TRY();
    {
        for (int i = 0; i < width; ++i)
        {
            const char *data = columns[i].data;
            int len = columns[i].len;
            uint32 crc = checksum(data, len);
            bytea *best;

            CHECK_FOR_INTERRUPTS();
            best = compress_frame(ctx, "SCV1", data, len, policy == SC_FAST ? 1 : 9, crc);
            if (policy == SC_COMPACT)
            {
                static const int levels[] = {1, 16};
                Size original = VARSIZE(best);

                for (int j = 0; j < lengthof(levels); ++j)
                {
                    bytea *candidate;

                    CHECK_FOR_INTERRUPTS();
                    candidate = compress_frame(ctx, "SCV1", data, len, levels[j], crc);
                    ++*trials;
                    if (VARSIZE(candidate) < VARSIZE(best))
                    {
                        pfree(best);
                        best = candidate;
                    }
                    else
                        pfree(candidate);
                }
                *saved += original - VARSIZE(best);
            }
            pfree(columns[i].data);
            columns[i].data = (char *) best;
        }
    }
    PG_FINALLY();
    {
        ZSTD_freeCCtx(ctx);
    }
    PG_END_TRY();
}

bytea *
sc_decompress_body(const char *tag, Datum arg, Size limit)
{
    bytea *src;
    const char *data;
    Size len;
    unsigned long long size;
    uint32 crc;
    bytea *out;
    Size actual;

    check_size(arg, HEADER_SIZE + ZSTD_compressBound(limit));
    src = DatumGetByteaPP(arg);
    len = VARSIZE_ANY_EXHDR(src);
    data = VARDATA_ANY(src);
    if (len <= HEADER_SIZE || memcmp(data, tag, 4) != 0)
        sc_corrupt();
    memcpy(&crc, data + 4, 4);
    data += HEADER_SIZE;
    len -= HEADER_SIZE;

    /* Reject unknown sizes, concatenated frames and excessive allocations. */
    size = ZSTD_getFrameContentSize(data, len);
    if (size > limit || ZSTD_findFrameCompressedSize(data, len) != len)
        sc_corrupt();
    out = palloc(VARHDRSZ + size);
    actual = ZSTD_decompress(VARDATA(out), size, data, len);
    if (ZSTD_isError(actual) || actual != size || checksum(VARDATA(out), size) != crc)
        sc_corrupt();
    SET_VARSIZE(out, VARHDRSZ + size);
    return out;
}

Datum
sc_compress_bytes(PG_FUNCTION_ARGS)
{
    bytea *data;

    check_size(PG_GETARG_DATUM(0), MAX_BYTES);
    data = PG_GETARG_BYTEA_PP(0);
    /* Archive writes trade some CPU for smaller, separately readable chunks. */
    PG_RETURN_BYTEA_P(sc_compress_body("SCB1", VARDATA_ANY(data), VARSIZE_ANY_EXHDR(data), 9));
}

Datum
sc_decompress_bytes(PG_FUNCTION_ARGS)
{
    PG_RETURN_BYTEA_P(sc_decompress_body("SCB1", PG_GETARG_DATUM(0), MAX_BYTES));
}

static void
encode_times(StringInfo buf, const int64 *times, int n)
{
    uint64 unit = 0;

    for (int i = 0; i < n; i++)
    {
        if (times[i] < 0 || times[i] == PG_INT64_MAX ||
            (i > 0 && times[i] < times[i-1]))
            ereport(ERROR, (errcode(ERRCODE_INVALID_PARAMETER_VALUE),
                            errmsg("expected sorted timestamps in [0, 9223372036854775807)")));
        if (i > 0)
            unit = gcd64(unit, times[i] - times[i-1]);
    }
    if (!unit)
        unit = 1;
    put_uint(buf, n);
    put_uint(buf, times[0]);
    put_uint(buf, unit);
    for (int i = 1; i < n; i++)
        put_uint(buf, (times[i] - times[i-1]) / unit);
}

/* Model the decimal grid, then store corrections for exact float8 recovery. */
static bytea *
encode_grid(StringInfo body, const double *values, int n)
{
    int64 *q = palloc(sizeof(int64) * n);
    int64 step = 0;
    StringInfoData relative;
    StringInfoData delta;

    for (int i = 0; i < n; i++)
    {
        double scaled;

        if (!isfinite(values[i]) || fabs(values[i]) > MAX_GRID / SCALE)
            return NULL;
        scaled = round(values[i] * SCALE);
        q[i] = (int64) scaled;
        if (i)
        {
            int64 diff = q[i] - q[0];

            step = gcd64(step, diff < 0 ? -diff : diff);
        }
    }
    if (!step)
        step = 1;
    initStringInfo(&relative);
    initStringInfo(&delta);
    for (int i = 1; i < n; i++)
    {
        put_uint(&relative, zigzag((q[i] - q[0]) / step));
        put_uint(&delta, zigzag((q[i] - q[i-1]) / step));
    }
    put_uint(body, delta.len < relative.len ? FROM_PREVIOUS : FROM_FIRST);
    put_uint(body, zigzag(q[0]));
    put_uint(body, step);
    if (delta.len < relative.len)
        appendBinaryStringInfo(body, delta.data, delta.len);
    else
        appendBinaryStringInfo(body, relative.data, relative.len);
    for (int i = 0; i < n; i++)
        put_uint(body, zigzag(float_bits(values[i]) - float_bits(q[i] / SCALE)));
    return sc_compress_body("SCT1", body->data, body->len, 3);
}

static bytea *
pack_block(FunctionCallInfo fcinfo, bool legacy, bool seek)
{
    ArrayType *timestamps;
    ArrayType *readings;
    int n;

    for (int arg = 0; arg < 2; arg++)
        check_size(PG_GETARG_DATUM(arg), MAX_POINTS * 9 + 64);
    timestamps = PG_GETARG_ARRAYTYPE_P(0);
    readings = PG_GETARG_ARRAYTYPE_P(1);
    if (ARR_NDIM(timestamps) != 1 || ARR_NDIM(readings) != 1 ||
        ARR_DIMS(timestamps)[0] != ARR_DIMS(readings)[0] ||
        ARR_DIMS(timestamps)[0] < 1 || ARR_DIMS(timestamps)[0] > MAX_POINTS ||
        array_contains_nulls(timestamps) || array_contains_nulls(readings))
        ereport(ERROR, (errcode(ERRCODE_INVALID_PARAMETER_VALUE),
                        errmsg("expected two one-dimensional arrays of 1..%d matching non-null entries",
                               MAX_POINTS)));
    n = ARR_DIMS(timestamps)[0];
    return sc_pack_arrays((const int64 *) ARR_DATA_PTR(timestamps),
                          (const double *) ARR_DATA_PTR(readings), n, legacy, seek);
}

bytea *
sc_pack_arrays(const int64 *times, const double *values, int n, bool legacy, bool seek)
{
    int prefix;
    StringInfoData body;
    bytea *raw;
    bytea *grid;
    bytea *best = NULL;
    bytea *indexed;
    uint32 crc;

    initStringInfo(&body);
    if (!seek)
    {
        encode_times(&body, times, n);
        prefix = body.len;
        put_uint(&body, RAW_BITS);
        for (int i = 0; i < n; i++)
        {
            uint64 bits = pg_hton64(float_bits(values[i]));

            appendBinaryStringInfo(&body, (const char *) &bits, sizeof(bits));
        }
        raw = sc_compress_body("SCT1", body.data, body.len, 3);
        body.len = prefix;
        body.data[prefix] = '\0';
        grid = encode_grid(&body, values, n);
        best = grid && VARSIZE(grid) < VARSIZE(raw) ? grid : raw;
        if (legacy)
            return best;
        resetStringInfo(&body);
    }
    sc_encode_indexed(&body, times, values, n, seek ? 64 : 256);
    if (!seek)
    {
        bytea *compact = sc_compress_body("SCZ2", body.data, body.len, 3);

        if (VARSIZE(compact) < VARSIZE(best))
            best = compact;
        if (VARSIZE(best) < VARHDRSZ + HEADER_SIZE + body.len)
            return best;
    }
    indexed = palloc(VARHDRSZ + HEADER_SIZE + body.len);
    SET_VARSIZE(indexed, VARHDRSZ + HEADER_SIZE + body.len);
    memcpy(VARDATA(indexed), "SCT2", 4);
    crc = checksum(body.data, body.len);
    memcpy(VARDATA(indexed) + 4, &crc, 4);
    memcpy(VARDATA(indexed) + HEADER_SIZE, body.data, body.len);
    return indexed;
}

Datum
sc_pack(PG_FUNCTION_ARGS)
{
    PG_RETURN_BYTEA_P(pack_block(fcinfo, true, false));
}

Datum
sc_pack_v2(PG_FUNCTION_ARGS)
{
    char *policy = PG_NARGS() == 3 ? text_to_cstring(PG_GETARG_TEXT_PP(2)) : "auto";
    bool legacy = strcmp(policy, "legacy") == 0;
    bool seek = strcmp(policy, "seek") == 0;

    if (!legacy && !seek && strcmp(policy, "auto") != 0)
        ereport(ERROR, (errcode(ERRCODE_INVALID_PARAMETER_VALUE),
                        errmsg("expected auto, seek or legacy")));
    PG_RETURN_BYTEA_P(pack_block(fcinfo, legacy, seek));
}

static void
decode_times(Reader *r, int64 *times, int n)
{
    uint64 first = get_uint(r);
    uint64 unit = get_uint(r);

    if (first >= PG_INT64_MAX || unit == 0 || unit >= PG_INT64_MAX)
        sc_corrupt();
    times[0] = (int64) first;
    for (int i = 1; i < n; i++)
    {
        uint64 ticks = get_uint(r);

        if (ticks > (PG_INT64_MAX - 1 - times[i-1]) / unit)
            sc_corrupt();
        times[i] = times[i-1] + ticks * unit;
    }
}

static void
decode_values(Reader *r, double *values, int n)
{
    uint64 mode = get_uint(r);

    if (mode == RAW_BITS)
    {
        if (r->end - r->pos != n * 8)
            sc_corrupt();
        for (int i = 0; i < n; i++)
        {
            uint64 bits;

            memcpy(&bits, r->pos, 8);
            r->pos += 8;
            bits = pg_ntoh64(bits);
            memcpy(values + i, &bits, 8);
        }
    }
    else if (mode == FROM_FIRST || mode == FROM_PREVIOUS)
    {
        int64 base = (int64) unzigzag(get_uint(r));
        uint64 step = get_uint(r);
        int64 q = base;

        if (base < -MAX_GRID || base > MAX_GRID || !step || step > 2 * MAX_GRID)
            sc_corrupt();
        values[0] = base / SCALE;
        for (int i = 1; i < n; i++)
        {
            int64 units = (int64) unzigzag(get_uint(r));
            int64 diff;
            int64 origin = mode == FROM_FIRST ? base : q;

            if (pg_mul_s64_overflow(units, (int64) step, &diff) ||
                pg_add_s64_overflow(origin, diff, &q) || q < -MAX_GRID || q > MAX_GRID)
                sc_corrupt();
            values[i] = q / SCALE;
        }
        for (int i = 0; i < n; i++)
        {
            uint64 bits = float_bits(values[i]) + unzigzag(get_uint(r));

            memcpy(values + i, &bits, 8);
        }
    }
    else
        sc_corrupt();
}

void
sc_scan_block(Datum arg, ScanStats *scan)
{
    bytea *src;
    const char *data;
    Size len;
    Reader input;
    bool legacy;

    if (scan->start < 0 || scan->start > scan->stop)
        ereport(ERROR, (errcode(ERRCODE_INVALID_PARAMETER_VALUE),
                        errmsg("invalid time range")));
    check_size(arg, HEADER_SIZE + ZSTD_compressBound(MAX_SERIES));
    src = DatumGetByteaPP(arg);
    data = VARDATA_ANY(src);
    len = VARSIZE_ANY_EXHDR(src);
    if (len <= HEADER_SIZE)
        sc_corrupt();
    legacy = memcmp(data, "SCT1", 4) == 0;
    if (memcmp(data, "SCT2", 4) == 0)
    {
        uint32 crc;

        scan->format = "SCT2";
        memcpy(&crc, data + 4, 4);
        data += HEADER_SIZE;
        len -= HEADER_SIZE;
        if (len > MAX_SERIES || crc != checksum(data, len))
            sc_corrupt();
    }
    else
    {
        bytea *body;

        scan->format = legacy ? "SCT1" : "SCZ2";
        body = sc_decompress_body(scan->format, PointerGetDatum(src), MAX_SERIES);
        data = VARDATA(body);
        len = VARSIZE(body) - VARHDRSZ;
    }
    input.pos = (const unsigned char *) data;
    input.end = input.pos + len;
    if (legacy)
    {
        uint64 n = get_uint(&input);
        int64 *times;
        double *values;

        if (n == 0 || n > MAX_POINTS)
            sc_corrupt();
        times = palloc(n * sizeof(int64));
        values = palloc(n * sizeof(double));
        decode_times(&input, times, n);
        decode_values(&input, values, n);
        scan->points = scan->decoded = n;
        scan->matched = scan->segments = 1;
        for (int i = 0; i < n && times[i] < scan->stop; i++)
            if (times[i] >= scan->start)
                emit_point(scan, times[i], values[i], i);
    }
    else
        sc_scan_indexed(&input, scan);
    if (input.pos != input.end)
        sc_corrupt();
}

Datum
sc_unpack(PG_FUNCTION_ARGS)
{
    ScanStats scan = {0};

    InitMaterializedSRF(fcinfo, MAT_SRF_USE_EXPECTED_DESC);
    scan.result = (ReturnSetInfo *) fcinfo->resultinfo;
    scan.start = PG_GETARG_INT64(1);
    scan.stop = PG_GETARG_INT64(2);
    sc_scan_block(PG_GETARG_DATUM(0), &scan);
    PG_RETURN_NULL();
}

Datum
sc_block_info(PG_FUNCTION_ARGS)
{
    ScanStats scan = {0};
    char *json;

    scan.start = PG_GETARG_INT64(1);
    scan.stop = PG_GETARG_INT64(2);
    sc_scan_block(PG_GETARG_DATUM(0), &scan);
    json = psprintf("{\"format\":\"%s\",\"points\":%d,\"segments\":%d,"
                    "\"segments_read\":%d,\"values_decoded\":%d,"
                    "\"base\":%d,\"linear\":%d,\"quadratic\":%d,\"decay\":%d,\"raw\":%d}",
                    scan.format, scan.points, scan.segments, scan.matched, scan.decoded,
                    scan.models[0], scan.models[1], scan.models[2], scan.models[3], scan.models[4]);
    return DirectFunctionCall1(jsonb_in, CStringGetDatum(json));
}

/*
 * Optional SCL1 log dictionary. A zero marker references the exact decimal
 * spelling of a reading by its position. Keep SCB1 for binary input, spelling
 * mismatches or a smaller independent encoding. The inner CRC authenticates
 * neither party: it detects an inconsistent dictionary during reconstruction.
 */
typedef struct
{
    char token[DOUBLE_SHORTEST_DECIMAL_LEN];
    int index;
} TokenEntry;

static const double *
log_dictionary(Datum arg, int *n)
{
    ArrayType *a;

    check_size(arg, MAX_BYTES + 64);
    a = DatumGetArrayTypeP(arg);
    if (ARR_NDIM(a) > 1 || array_contains_nulls(a))
        ereport(ERROR, (errcode(ERRCODE_INVALID_PARAMETER_VALUE),
                        errmsg("expected a vector of non-null readings")));
    *n = ARR_NDIM(a) ? ARR_DIMS(a)[0] : 0;
    return (const double *) ARR_DATA_PTR(a);
}

static inline bool
number_char(unsigned char c)
{
    return (c >= '0' && c <= '9') || c == '-' || c == '+' ||
           c == '.' || c == 'e' || c == 'E';
}

static HTAB *
build_tokens(const double *dict, int n)
{
    HASHCTL ctl = {0};
    HTAB *tokens;

    ctl.keysize = DOUBLE_SHORTEST_DECIMAL_LEN;
    ctl.entrysize = sizeof(TokenEntry);
    ctl.hcxt = CurrentMemoryContext;
    tokens = hash_create("sensor log tokens", n, &ctl, HASH_BLOBS | HASH_ELEM | HASH_CONTEXT);
    for (int i = 0; i < n; i++)
    {
        char key[DOUBLE_SHORTEST_DECIMAL_LEN] = {0};
        TokenEntry *entry;
        bool found;
        int len;

        if ((i & 4095) == 0)
            CHECK_FOR_INTERRUPTS();
        if (!isfinite(dict[i]))
            continue;
        len = double_to_shortest_decimal_bufn(dict[i], key);
        if (len < 6 || len >= DOUBLE_SHORTEST_DECIMAL_LEN)
            continue;
        memset(key + len, 0, sizeof(key) - len);
        entry = hash_search(tokens, key, HASH_ENTER, &found);
        if (!found)
            entry->index = i;
    }
    return tokens;
}

Datum
sc_compress_log(PG_FUNCTION_ARGS)
{
    bytea *independent;
    bytea *src;
    const char *p;
    const char *end;
    const char *literal;
    int n;
    const double *dict = log_dictionary(PG_GETARG_DATUM(1), &n);
    HTAB *tokens;
    StringInfoData body;
    uint32 original_crc;
    int previous = 0;
    bytea *shared;

    check_size(PG_GETARG_DATUM(0), MAX_BYTES);
    src = PG_GETARG_BYTEA_PP(0);
    literal = p = VARDATA_ANY(src);
    end = p + VARSIZE_ANY_EXHDR(src);
    independent = sc_compress_body("SCB1", p, end-p, 9);
    if (!n || memchr(p, 0, end-p))
        PG_RETURN_BYTEA_P(independent);
    tokens = build_tokens(dict,n);
    initStringInfo(&body);
    original_crc = checksum(p, end-p);
    appendBinaryStringInfo(&body, (char *) &original_crc, 4);
    while (p < end)
    {
        const char *begin;
        char key[DOUBLE_SHORTEST_DECIMAL_LEN] = {0};
        TokenEntry *entry;

        if (!number_char(*p))
        {
            p++;
            continue;
        }
        begin = p;
        while (p < end && number_char(*p))
            p++;
        if (p-begin < 6 || p-begin >= DOUBLE_SHORTEST_DECIMAL_LEN)
            continue;
        memcpy(key, begin, p-begin);
        entry = hash_search(tokens, key, HASH_FIND, NULL);
        if (!entry)
            continue;
        appendBinaryStringInfo(&body, literal, begin-literal);
        appendStringInfoChar(&body, 0);
        put_uint(&body, zigzag(entry->index - previous));
        previous = entry->index;
        literal = p;
    }
    hash_destroy(tokens);
    if (literal == VARDATA_ANY(src))
        PG_RETURN_BYTEA_P(independent);
    appendBinaryStringInfo(&body, literal, end-literal);
    if (body.len > MAX_BYTES)
        PG_RETURN_BYTEA_P(independent);
    shared = sc_compress_body("SCL1", body.data, body.len, 9);
    PG_RETURN_BYTEA_P(VARSIZE(shared) < VARSIZE(independent) ? shared : independent);
}

Datum
sc_decompress_log(PG_FUNCTION_ARGS)
{
    bytea *src;
    bytea *body;
    uint32 expected;
    Reader r;
    int n;
    const double *dict;
    int64 index = 0;
    StringInfoData raw;

    check_size(PG_GETARG_DATUM(0), HEADER_SIZE + ZSTD_compressBound(MAX_BYTES));
    src = PG_GETARG_BYTEA_PP(0);
    if (VARSIZE_ANY_EXHDR(src) >= 4 && memcmp(VARDATA_ANY(src), "SCB1", 4) == 0)
        PG_RETURN_BYTEA_P(sc_decompress_body("SCB1", PointerGetDatum(src), MAX_BYTES));
    dict = log_dictionary(PG_GETARG_DATUM(1), &n);
    body = sc_decompress_body("SCL1", PointerGetDatum(src), MAX_BYTES);
    if (VARSIZE(body) < VARHDRSZ + 4)
        sc_corrupt();
    memcpy(&expected, VARDATA(body), 4);
    r.pos = (const unsigned char *) VARDATA(body) + 4;
    r.end = (const unsigned char *) body + VARSIZE(body);
    initStringInfo(&raw);
    while (r.pos < r.end)
    {
        const unsigned char *mark = memchr(r.pos, 0, r.end-r.pos);
        const unsigned char *limit = mark ? mark : r.end;
        char spelling[DOUBLE_SHORTEST_DECIMAL_LEN];
        int len;
        int64 delta;

        if (limit - r.pos > MAX_BYTES - raw.len)
            sc_corrupt();
        appendBinaryStringInfo(&raw, (const char *) r.pos, limit-r.pos);
        if (!mark)
            break;
        r.pos = mark+1;
        delta = (int64) unzigzag(get_uint(&r));
        if (pg_add_s64_overflow(index, delta, &index) || index < 0 || index >= n)
            sc_corrupt();
        len = double_to_shortest_decimal_bufn(dict[index], spelling);
        if (len > MAX_BYTES - raw.len)
            sc_corrupt();
        appendBinaryStringInfo(&raw, spelling, len);
    }
    if (checksum(raw.data, raw.len) != expected)
        ereport(ERROR, (errcode(ERRCODE_INVALID_BINARY_REPRESENTATION),
                        errmsg("sensor log dictionary does not reproduce the original bytes")));
    PG_RETURN_BYTEA_P(cstring_to_text_with_len(raw.data, raw.len));
}

/*
 * SCJ1 is a reversible byte transform, independent of JSON key names. Move
 * reading references, fractional Unix clocks and short unsigned counters to
 * their own streams. Repeated keys, punctuation, whitespace and strings stay
 * together for Zstd. Only replace tokens whose spelling is unambiguous.
 */
enum MqttStream { REF, CLOCKS, COUNTERS, TEMPLATE };

static const int64 *
clock_dictionary(Datum arg, int n)
{
    ArrayType *a;

    check_size(arg, MAX_BYTES+64);
    a = DatumGetArrayTypeP(arg);
    if (ARR_NDIM(a) > 1 || ArrayGetNItems(ARR_NDIM(a),ARR_DIMS(a)) != n ||
        array_contains_nulls(a))
        ereport(ERROR, (errcode(ERRCODE_INVALID_PARAMETER_VALUE),
                        errmsg("MQTT clocks and readings must have matching lengths")));
    return (const int64 *) ARR_DATA_PTR(a);
}

static bool
decimal_token(const char *s, int len, bool clock, int64 *value)
{
    int64 x = 0;

    if (clock ? (len < 12 || len > 18 || s[10] != '.' || s[len-1] == '0')
              : (len < 3 || len > 6))
        return false;
    if (s[0] == '0')
        return false;
    for (int i = 0; i < len; i++)
    {
        if (clock && i == 10)
            continue;
        if (s[i] < '0' || s[i] > '9')
            return false;
        x = x*10 + s[i]-'0';
    }
    if (clock)
        for (int i = len; i < 18; i++)
            x *= 10;
    *value = x;
    return true;
}

Datum
sc_mqtt_archive(PG_FUNCTION_ARGS)
{
    bytea *best = DatumGetByteaP(sc_compress_log(fcinfo));
    bytea *src = PG_GETARG_BYTEA_PP(0);
    const char *p = VARDATA_ANY(src);
    const char *end = p + VARSIZE_ANY_EXHDR(src);
    const char *literal = p;
    int n;
    const double *dict = log_dictionary(PG_GETARG_DATUM(1), &n);
    const int64 *times = clock_dictionary(PG_GETARG_DATUM(2),n);
    int previous = 0;
    int64 last_tick = 0;
    int64 last_int = 0;
    HTAB *tokens;
    StringInfoData streams[TEMPLATE+1];
    StringInfoData body;
    uint32 crc;
    bytea *packed;

    if (end-p < 64 || !n || memchr(p,0,end-p))
        PG_RETURN_BYTEA_P(best);
    tokens = build_tokens(dict,n);
    for (int i = 0; i <= TEMPLATE; i++)
        initStringInfo(&streams[i]);
    crc = checksum(p,end-p);
    while (p < end)
    {
        const char *begin;
        int len;
        TokenEntry *entry = NULL;
        int64 x;
        char code;

        if (!number_char(*p))
        {
            p++;
            continue;
        }
        begin = p++;
        while (p < end && number_char(*p))
            p++;
        len = p-begin;
        if (len >= 6 && len < DOUBLE_SHORTEST_DECIMAL_LEN)
        {
            char key[DOUBLE_SHORTEST_DECIMAL_LEN] = {0};

            memcpy(key,begin,len);
            entry = hash_search(tokens,key,HASH_FIND,NULL);
        }
        if (entry)
        {
            code = 'V';
            put_uint(&streams[REF],zigzag(entry->index-previous));
            previous = entry->index;
        }
        else if (decimal_token(begin,len,true,&x))
        {
            int64 delta = x-last_tick;
            int64 alternative = x-times[previous]/100;

            code = 'T';
            if (zigzag(alternative) < zigzag(delta))
            {
                code = 'D';
                delta = alternative;
            }
            put_uint(&streams[CLOCKS],zigzag(delta));
            last_tick = x;
        }
        else if (decimal_token(begin,len,false,&x))
        {
            code = 'I';
            put_uint(&streams[COUNTERS],zigzag(x-last_int));
            last_int = x;
        }
        else
            continue;
        appendBinaryStringInfo(&streams[TEMPLATE],literal,begin-literal);
        appendStringInfoChar(&streams[TEMPLATE],0);
        appendStringInfoChar(&streams[TEMPLATE],code);
        literal = p;
    }
    hash_destroy(tokens);
    appendBinaryStringInfo(&streams[TEMPLATE],literal,end-literal);
    initStringInfo(&body);
    appendBinaryStringInfo(&body,(char *) &crc,4);
    for (int i = 0; i <= TEMPLATE; i++)
    {
        put_uint(&body,streams[i].len);
        appendBinaryStringInfo(&body,streams[i].data,streams[i].len);
    }
    if (body.len > MAX_BYTES)
        PG_RETURN_BYTEA_P(best);
    packed = sc_compress_body("SCJ1",body.data,body.len,9);
    PG_RETURN_BYTEA_P(VARSIZE(packed) < VARSIZE(best) ? packed : best);
}

Datum
sc_mqtt_restore(PG_FUNCTION_ARGS)
{
    bytea *src;
    bytea *body;
    uint32 expected;
    const int64 *times;
    const double *dict;
    int n;
    int64 index = 0;
    int64 last_tick = 0;
    int64 last_int = 0;
    Reader in;
    Reader streams[TEMPLATE+1];
    Reader *shape = &streams[TEMPLATE];
    StringInfoData raw;

    check_size(PG_GETARG_DATUM(0), HEADER_SIZE+ZSTD_compressBound(MAX_BYTES));
    src = PG_GETARG_BYTEA_PP(0);
    if (VARSIZE_ANY_EXHDR(src) < 4 || memcmp(VARDATA_ANY(src),"SCJ1",4))
        return sc_decompress_log(fcinfo);
    dict = log_dictionary(PG_GETARG_DATUM(1),&n);
    times = clock_dictionary(PG_GETARG_DATUM(2),n);
    body = sc_decompress_body("SCJ1",PointerGetDatum(src),MAX_BYTES);
    if (VARSIZE(body) < VARHDRSZ+4 || !n)
        sc_corrupt();
    memcpy(&expected,VARDATA(body),4);
    in.pos = (const unsigned char *) VARDATA(body)+4;
    in.end = (const unsigned char *) body+VARSIZE(body);
    for (int i = 0; i <= TEMPLATE; i++)
    {
        uint64 len = get_uint(&in);

        if (len > (uint64)(in.end-in.pos))
            sc_corrupt();
        streams[i].pos = in.pos;
        in.pos += len;
        streams[i].end = in.pos;
    }
    if (in.pos != in.end)
        sc_corrupt();
    initStringInfo(&raw);
    while (shape->pos < shape->end)
    {
        const unsigned char *mark = memchr(shape->pos,0,shape->end-shape->pos);
        const unsigned char *limit = mark ? mark : shape->end;
        unsigned char code;
        int64 delta;
        char token[64];
        int len;

        if (limit-shape->pos > MAX_BYTES-raw.len)
            sc_corrupt();
        appendBinaryStringInfo(&raw,(const char *)shape->pos,limit-shape->pos);
        if (!mark)
            break;
        if (shape->end-mark < 2)
            sc_corrupt();
        code = mark[1];
        shape->pos = mark+2;
        if (code == 'V')
        {
            delta = (int64) unzigzag(get_uint(&streams[REF]));
            if (pg_add_s64_overflow(index,delta,&index) || index < 0 || index >= n)
                sc_corrupt();
            len = double_to_shortest_decimal_bufn(dict[index],token);
        }
        else if (code == 'T' || code == 'D')
        {
            int64 base = code == 'D' ? times[index]/100 : last_tick;

            delta = (int64) unzigzag(get_uint(&streams[CLOCKS]));
            if (pg_add_s64_overflow(base,delta,&last_tick) ||
                last_tick < INT64CONST(10000000000000000) ||
                last_tick >= INT64CONST(100000000000000000))
                sc_corrupt();
            len = snprintf(token,sizeof(token),INT64_FORMAT ".%07d",
                           last_tick/10000000,(int)(last_tick%10000000));
            while (len > 11 && token[len-1] == '0')
                len--;
        }
        else if (code == 'I')
        {
            delta = (int64) unzigzag(get_uint(&streams[COUNTERS]));
            if (pg_add_s64_overflow(last_int,delta,&last_int) || last_int < 100 || last_int > 999999)
                sc_corrupt();
            len = snprintf(token,sizeof(token),"%d",(int)last_int);
        }
        else
            sc_corrupt();
        if (len > MAX_BYTES-raw.len)
            sc_corrupt();
        appendBinaryStringInfo(&raw,token,len);
    }
    for (int i = 0; i < TEMPLATE; i++)
        if (streams[i].pos != streams[i].end)
            sc_corrupt();
    if (checksum(raw.data,raw.len) != expected)
        sc_corrupt();
    PG_RETURN_BYTEA_P(cstring_to_text_with_len(raw.data,raw.len));
}
