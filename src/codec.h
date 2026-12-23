#ifndef SENSOR_COMPRESS_CODEC_H
#define SENSOR_COMPRESS_CODEC_H

#include "postgres.h"
#include "funcapi.h"
#include "catalog/pg_type_d.h"
#include "lib/stringinfo.h"
#include "port/pg_bswap.h"
#include <math.h>

#define MAX_POINTS 2048
#define MAX_BYTES (8U * 1024 * 1024)
#define MAX_SERIES (64U + MAX_POINTS * 30U)
#define HEADER_SIZE 8
#define SCALE 1000000000.0
#define MAX_GRID INT64CONST(4503599627370496)

/* Private planner/reader protocol. Strategies 1..5 are the built-in
 * btree strategies, never a function pointer or a catalog lookup. */
#define SC_MAX_FILTERS 16
#define SC_IS_NULL 6
#define SC_IS_NOT_NULL 7
/* For these strategies the third word indexes a separate text[] argument. */
#define SC_TEXT_NE 8
#define SC_TEXT_LIKE 9
#define SC_TEXT_NOT_LIKE 10
#define SC_INT_NE 11
/* The third word is a length followed by that many integer keys. */
#define SC_INT_IN 12
#define SC_MAX_IN 32
static inline bool
sc_integer_type(Oid type)
{
    return type == INT2OID || type == INT4OID || type == INT8OID;
}

static inline bool
sc_text_type(Oid type)
{
    return type == TEXTOID || type == VARCHAROID;
}

static inline bool
sc_ordered_type(Oid type)
{
    return sc_integer_type(type) || type == DATEOID ||
        type == TIMESTAMPOID || type == TIMESTAMPTZOID;
}

typedef struct
{
    const unsigned char *pos;
    const unsigned char *end;
} Reader;

typedef struct
{
    ReturnSetInfo *result;
    int64 start;
    int64 stop;
    const char *format;
    int points;
    int segments;
    int matched;
    int decoded;
    int models[5];
    /* Optional projection buffer for the multi-field MQTT reader. */
    int64 *times;
    double *values;
    int first;
    int count;
} ScanStats;

pg_noreturn void sc_corrupt(void);
void sc_init_columns(void);
typedef enum { SC_BALANCED, SC_FAST, SC_COMPACT } ColumnCompression;
void sc_compress_columns(StringInfoData *columns, int width, ColumnCompression policy,
                         uint64 *trials, uint64 *saved);
bytea *sc_pack_arrays(const int64 *times, const double *values, int n, bool legacy, bool seek);
void sc_scan_block(Datum arg, ScanStats *scan);
bytea *sc_compress_body(const char *tag, const char *src, Size len, int level);
bytea *sc_decompress_body(const char *tag, Datum arg, Size limit);
void sc_encode_indexed(StringInfo buf, const int64 *times, const double *values,
                       int n, int max_segment);
void sc_scan_indexed(Reader *r, ScanStats *scan);

/* Use unsigned arithmetic even for IEEE bit differences crossing the sign bit. */
static inline uint64
zigzag(uint64 bits)
{
    return (bits << 1) ^ (0 - (bits >> 63));
}

static inline uint64
unzigzag(uint64 v)
{
    return (v >> 1) ^ (0 - (v & 1));
}

static inline void
put_uint(StringInfo dst, uint64 v)
{
    while (v >= 128)
    {
        appendStringInfoCharMacro(dst, (v & 127) | 128);
        v >>= 7;
    }
    appendStringInfoCharMacro(dst, v);
}

static inline uint64
get_uint(Reader *r)
{
    uint64 value = 0;

    for (int shift = 0; shift <= 63; shift += 7)
    {
        unsigned char b;

        if (r->pos == r->end)
            sc_corrupt();
        b = *r->pos++;
        if (shift == 63 && b > 1)
            sc_corrupt();
        value |= ((uint64) (b & 127)) << shift;
        if (b < 128)
            return value;
    }
    sc_corrupt();
}

static inline uint64
gcd64(uint64 a, uint64 b)
{
    while (b)
    {
        uint64 rem = a % b;

        a = b;
        b = rem;
    }
    return a;
}

static inline uint64
float_bits(double x)
{
    uint64 bits;

    memcpy(&bits, &x, sizeof(bits));
    return bits;
}

static inline void
emit_point(ScanStats *scan, int64 time_ns, double value, int index)
{
    if (scan->values)
    {
        if (!scan->count)
            scan->first = index;
        if (index != scan->first + scan->count || index >= MAX_POINTS)
            sc_corrupt();
        scan->times[scan->count] = time_ns;
        scan->values[scan->count++] = value;
    }
    if (scan->result)
    {
        Datum row[2] = {Int64GetDatum(time_ns), Float8GetDatum(value)};
        bool nulls[2] = {false, false};

        tuplestore_putvalues(scan->result->setResult, scan->result->setDesc, row, nulls);
    }
}

#endif
