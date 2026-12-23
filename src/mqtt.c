/*
 * MQTT numeric projections. The original byte stream stays in the archive.
 * A sorted block shares one time axis, even when samples have different keys.
 * Non-numeric fields and over-limit paths are always recoverable from the archive.
 */
#include "codec.h"
#include "utils/array.h"
#include "utils/builtins.h"
#include "utils/jsonb.h"
#include "utils/numeric.h"
#include "miscadmin.h"

PG_FUNCTION_INFO_V1(sc_mqtt_encode);
PG_FUNCTION_INFO_V1(sc_mqtt_scan);

#define ROWS 256
#define FIELDS 128
#define PATH_BYTES 256
#define MAX_DETAIL (2 * 1024 * 1024)
#define HAS_BIT(mask,i) ((mask)[(i)/8] & (1u << ((i)%8)))

enum Encoding { PRIMARY, ZERO, CONSTANT, SERIES, SPARSE = 128 };

typedef struct
{
    char name[PATH_BYTES];
    double value[ROWS];
    unsigned char present[ROWS/8];
    int count;
} Metric;

typedef struct
{
    int used;
    bool limited;
    Metric *fields[FIELDS];
    StringInfoData path;
} Projection;

static int
compare_fields(const void *left, const void *right)
{
    const Metric *a = *(Metric *const *) left;
    const Metric *b = *(Metric *const *) right;
    int first = strcmp(a->name, "main_monitor_data") == 0;
    int second = strcmp(b->name, "main_monitor_data") == 0;

    return first == second ? strcmp(a->name, b->name) : second - first;
}

static void
record_number(Projection *p, JsonbValue *v, int row)
{
    const char *key = p->path.data;
    double x;
    Metric *field = NULL;

    /* Timestamps are handled as integers by the SQL time extractor. Receive
     * clocks and counters belong to the original transport metadata. */
    if (!strcmp(key, "m_ts") || !strcmp(key, "time_ns") ||
        !strcmp(key, "receive") || !strcmp(key, "receive_ts") ||
        !strcmp(key, "microsecond"))
        return;
    if (v->type == jbvNumeric)
    {
        x = DatumGetFloat8(DirectFunctionCall1(numeric_float8_no_overflow,
                                              NumericGetDatum(v->val.numeric)));
        if (!isfinite(x))
        {
            p->limited = true;
            return;
        }
    }
    else if (v->type == jbvBool)
        x = v->val.boolean ? 1.0 : 0.0;
    else
        return;

    for (int j = 0; j < p->used; j++)
        if (!strcmp(key, p->fields[j]->name))
        {
            field = p->fields[j];
            break;
        }
    if (!field)
    {
        if (p->used == FIELDS)
        {
            p->limited = true;
            return;
        }
        field = palloc0(sizeof(*field));
        strlcpy(field->name, key, sizeof(field->name));
        p->fields[p->used++] = field;
    }
    field->value[row] = x;
    field->present[row/8] |= 1u << (row%8);
    field->count++;
}

/* Paths use JSON Pointer escaping, with no initial slash. Empty components
 * are kept distinct. The outer telemetry array is expanded by the caller. */
static void
flatten(Projection *p, JsonbContainer *container, int row, int depth)
{
    JsonbIterator *it;
    JsonbIteratorToken tok;
    JsonbValue v;
    int index = 0;
    int mark = p->path.len;
    bool scalar = JsonContainerIsScalar(container);

    if (depth > 24)
    {
        p->limited = true;
        return;
    }
    it = JsonbIteratorInit(container);
    while ((tok = JsonbIteratorNext(&it, &v, true)) != WJB_DONE)
    {
        if (tok != WJB_KEY && tok != WJB_ELEM)
            continue;
        p->path.len = mark;
        p->path.data[mark] = '\0';
        if (depth)
            appendStringInfoChar(&p->path, '/');
        if (tok == WJB_KEY)
        {
            if (v.val.string.len >= PATH_BYTES)
            {
                p->limited = true;
                JsonbIteratorNext(&it, &v, true);
                continue;
            }
            for (int k = 0; k < v.val.string.len; k++)
            {
                char ch = v.val.string.val[k];

                if (ch == '/' || ch == '~')
                    appendStringInfoString(&p->path, ch == '/' ? "~1" : "~0");
                else
                    appendStringInfoChar(&p->path, ch);
            }
            if (JsonbIteratorNext(&it, &v, true) != WJB_VALUE)
                sc_corrupt();
        }
        else if (scalar)
            appendStringInfoString(&p->path, "value");
        else
            appendStringInfo(&p->path, "%d", index++);
        if (p->path.len >= PATH_BYTES)
        {
            p->limited = true;
            continue;
        }
        if (v.type == jbvBinary)
            flatten(p, v.val.binary.data, row, depth+1);
        else
            record_number(p, &v, row);
    }
    p->path.len = mark;
    p->path.data[mark] = '\0';
}

static void
write_field(StringInfo out, Metric *m, Metric *primary, int n)
{
    int flags = m->count == n ? 0 : SPARSE;
    int encoding = PRIMARY;
    uint64 fixed = 0;
    bool seen = false;
    bytea *packed = NULL;

    if (m != primary && memcmp(m->value, primary->value, n*sizeof(double)))
    {
        for (int i = 0; i < n; i++)
        {
            if (!HAS_BIT(m->present, i))
                continue;
            if (seen && fixed != float_bits(m->value[i]))
            {
                encoding = SERIES;
                break;
            }
            fixed = float_bits(m->value[i]);
            seen = true;
            encoding = fixed ? CONSTANT : ZERO;
        }
        if (encoding == SERIES)
        {
            int64 offsets[ROWS];

            for (int i = 0; i < n; i++)
                offsets[i] = i;
            packed = sc_pack_arrays(offsets, m->value, n, false, false);
        }
    }
    appendStringInfoChar(out, flags | encoding);
    if (flags)
        appendBinaryStringInfo(out, (char *) m->present, (n+7)/8);
    if (encoding == CONSTANT)
    {
        fixed = pg_hton64(fixed);
        appendBinaryStringInfo(out, (char *) &fixed, sizeof(fixed));
    }
    if (packed)
    {
        put_uint(out, VARSIZE(packed)-VARHDRSZ);
        appendBinaryStringInfo(out, VARDATA(packed), VARSIZE(packed)-VARHDRSZ);
    }
}

Datum
sc_mqtt_encode(PG_FUNCTION_ARGS)
{
    ArrayType *ts = PG_GETARG_ARRAYTYPE_P(0);
    ArrayType *samples = PG_GETARG_ARRAYTYPE_P(1);
    ArrayType *refs = PG_GETARG_ARRAYTYPE_P(2);
    ArrayIterator it;
    Projection p = {0};
    int n = ArrayGetNItems(ARR_NDIM(ts),ARR_DIMS(ts));
    const int64 *loc = (const int64 *) ARR_DATA_PTR(refs);
    int64 previous = 0;
    int64 sample = 0;
    StringInfoData body;
    double zeros[ROWS] = {0};
    Datum paths[FIELDS];
    Datum result[4];
    bool nulls[4] = {false};
    TupleDesc desc;

    if (n < 1 || n > ROWS || ArrayGetNItems(ARR_NDIM(samples),ARR_DIMS(samples)) != n ||
        ArrayGetNItems(ARR_NDIM(refs),ARR_DIMS(refs)) != n ||
        array_contains_nulls(ts) || array_contains_nulls(samples) || array_contains_nulls(refs))
        ereport(ERROR, (errcode(ERRCODE_INVALID_PARAMETER_VALUE),
                        errmsg("expected 1..256 matching MQTT rows")));
    initStringInfo(&p.path);
    initStringInfo(&body);
    it = array_create_iterator(samples, 0, NULL);
    put_uint(&body, n);
    for (int i = 0; i < n; i++)
    {
        Jsonb *doc;
        Datum item;
        bool isnull;
        int64 msg = loc[i] >> 32;
        int64 pos = loc[i] & UINT64CONST(0xffffffff);

        if (msg < 1 || msg > 65535 || pos < 1 || pos > PG_INT32_MAX)
            ereport(ERROR,(errcode(ERRCODE_INVALID_PARAMETER_VALUE),
                           errmsg("invalid MQTT message or sample position")));
        put_uint(&body, (zigzag(msg - previous)<<1) | (pos != sample+1));
        if (pos != sample+1)
            put_uint(&body, zigzag(pos - sample));
        previous = msg;
        sample = pos;
        if (!array_iterate(it, &item, &isnull) || isnull)
            sc_corrupt();
        doc = DatumGetJsonbP(item);
        CHECK_FOR_INTERRUPTS();
        flatten(&p, &doc->root, i, 0);
    }
    array_free_iterator(it);
    qsort(p.fields,p.used,sizeof(Metric *),compare_fields);
    put_uint(&body, p.used);
    for (int j = 0; j < p.used; j++)
    {
        paths[j] = CStringGetTextDatum(p.fields[j]->name);
        write_field(&body,p.fields[j],p.fields[0],n);
    }
    if (body.len > MAX_DETAIL)
        elog(ERROR, "oversized MQTT projection");
    result[0] = PointerGetDatum(construct_array_builtin(paths,p.used,TEXTOID));
    result[1] = PointerGetDatum(sc_pack_arrays((const int64 *) ARR_DATA_PTR(ts),
                   p.used ? p.fields[0]->value : zeros, n, false, false));
    result[2] = PointerGetDatum(sc_compress_body("SCM1",body.data,body.len,3));
    result[3] = BoolGetDatum(p.limited);
    if (get_call_result_type(fcinfo,NULL,&desc) != TYPEFUNC_COMPOSITE)
        elog(ERROR, "expected a composite MQTT block");
    PG_RETURN_DATUM(HeapTupleGetDatum(heap_form_tuple(desc,result,nulls)));
}

static const unsigned char *
consume(Reader *r, uint64 count)
{
    const unsigned char *pos = r->pos;

    if (count > (uint64)(r->end - pos))
        sc_corrupt();
    r->pos += count;
    return pos;
}

static void
read_field(Reader *r, ScanStats *s, int field, const unsigned char **mask)
{
    for (int j = 1; j <= field; j++)
    {
        int flag = *consume(r,1);
        int kind = flag & ~SPARSE;
        const unsigned char *present = (flag & SPARSE) ? consume(r,(s->points+7)/8) : NULL;

        if (j == field)
            *mask = present;
        if (kind == SERIES)
        {
            uint64 size = get_uint(r);
            const unsigned char *start = consume(r,size);

            if (j == field)
            {
                ScanStats extra = {0};
                bytea *packed = cstring_to_text_with_len((const char *)start,size);

                extra.start = s->first;
                extra.stop = s->first + s->count;
                extra.times = palloc(MAX_POINTS*sizeof(int64));
                extra.values = palloc(MAX_POINTS*sizeof(double));
                sc_scan_block(PointerGetDatum(packed),&extra);
                if (extra.points != s->points || extra.first != s->first || extra.count != s->count)
                    sc_corrupt();
                s->values = extra.values;
            }
        }
        else if (kind == ZERO || kind == CONSTANT)
        {
            uint64 bits = 0;

            if (kind == CONSTANT)
                memcpy(&bits,consume(r,8),8);
            bits = pg_ntoh64(bits);
            if (j == field)
                for (int i = 0; i < s->count; i++)
                    memcpy(&s->values[i], &bits, 8);
        }
        else if (kind != PRIMARY)
            sc_corrupt();
    }
}

Datum
sc_mqtt_scan(PG_FUNCTION_ARGS)
{
    ScanStats s = {0};
    int field = PG_GETARG_INT32(2);
    int32 messages[ROWS];
    int32 positions[ROWS];
    int64 msg = 0;
    int64 sample = 0;
    const unsigned char *mask = NULL;
    Reader r;
    bytea *details;
    uint64 columns;
    ReturnSetInfo *rs = (ReturnSetInfo *) fcinfo->resultinfo;

    InitMaterializedSRF(fcinfo, MAT_SRF_USE_EXPECTED_DESC);
    s.start = PG_GETARG_INT64(3);
    s.stop = PG_GETARG_INT64(4);
    s.times = palloc(MAX_POINTS*sizeof(int64));
    s.values = palloc(MAX_POINTS*sizeof(double));
    sc_scan_block(PG_GETARG_DATUM(0), &s);
    if (!s.count)
        PG_RETURN_NULL();
    details = sc_decompress_body("SCM1",PG_GETARG_DATUM(1),MAX_DETAIL);
    r.pos = (const unsigned char *) VARDATA(details);
    r.end = (const unsigned char *) details + VARSIZE(details);
    if (s.points > ROWS || get_uint(&r) != s.points)
        sc_corrupt();
    for (int i = 0; i < s.points; i++)
    {
        uint64 code = get_uint(&r);
        int64 delta = (code & 1) ? (int64) unzigzag(get_uint(&r)) : 1;

        if (code > 262143 || delta < -PG_INT32_MAX || delta > PG_INT32_MAX)
            sc_corrupt();
        msg += (int64) unzigzag(code >> 1);
        sample += delta;
        if (msg < 1 || msg > 65535 || sample < 1 || sample > PG_INT32_MAX)
            sc_corrupt();
        messages[i] = msg;
        positions[i] = sample;
    }
    columns = get_uint(&r);
    if (columns > FIELDS || field < 1 || field > columns)
        sc_corrupt();
    read_field(&r, &s, field, &mask);
    for (int i = 0; i < s.count; i++)
    {
        int pos = s.first+i;
        Datum row[4] = {Int64GetDatum(s.times[i]), Float8GetDatum(s.values[i]),
                        Int32GetDatum(messages[pos]), Int32GetDatum(positions[pos])};
        bool nulls[4] = {false};

        if (!mask || HAS_BIT(mask,pos))
            tuplestore_putvalues(rs->setResult, rs->setDesc, row, nulls);
    }
    PG_RETURN_NULL();
}
