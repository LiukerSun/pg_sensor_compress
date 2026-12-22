/*
 * SCT2 keeps timestamps, fixed-width residuals and float8 corrections separate.
 * Only the headers of non-overlapping segments are visited. SCZ2 has the same
 * body in one additional Zstd frame, for streams where that saves more space.
 */
#include "codec.h"
#include "common/int.h"
#include "miscadmin.h"

#define STRIDE 16
#define SEGMENT_MAX 256
/* Bounds d*i*t + 4*c*i*(t-i) well inside int64, including untrusted input. */
#define MAX_COEFF (INT64CONST(1) << 43)

enum Model { BASE, LINEAR, QUADRATIC, DECAY, RAW };

typedef struct
{
    int bytes;
    unsigned char code;
} Layout;

typedef struct
{
    int first;
    int n;
    int bytes;
    int vbytes;
    Layout gaps;
    Layout corrections;
    enum Model model;
    int width;
    int64 base;
    int64 step;
    int64 d;
    int64 c;
} Segment;

typedef struct
{
    uint64 ticks[MAX_POINTS];
    uint64 gaps[MAX_POINTS];
    int64 grid[MAX_POINTS];
    uint64 corrections[MAX_POINTS];
    const double *values;
} Input;

typedef struct
{
    const unsigned char *bits;
    int bytes;
    int width;
    bool patched;
    uint64 exceptions[SEGMENT_MAX];
} Column;

static inline int
num_bits(uint64 x)
{
    return x ? 64 - __builtin_clzll(x) : 0;
}

static inline int
varbytes(uint64 x)
{
    return Max(1, (num_bits(x) + 6) / 7);
}

static inline int
packed_size(int n, int width)
{
    return (n * width + 7) / 8;
}

/* Sparse exceptions let a single large gap or bit correction keep its full
 * precision without widening the field at every other position. */
static Layout
choose_layout(const uint64 *a, int n)
{
    int costs[65] = {0};
    int largest = 0;
    int extra = 0;
    Layout best;

    for (int i = 0; i < n; i++)
    {
        int bits = num_bits(a[i]);

        costs[bits] += 1 + varbytes(a[i]);
        largest = Max(largest, bits);
    }
    best.bytes = 1 + packed_size(n, largest);
    best.code = largest;
    for (int b = largest - 1; b >= 0; b--)
    {
        int size;

        extra += costs[b + 1];
        size = 1 + packed_size(n, b) + extra;
        if (size < best.bytes)
        {
            best.bytes = size;
            best.code = 128 | b;
        }
    }
    return best;
}

static void
write_bits(StringInfo out, const uint64 *a, int n, int width)
{
    int bytes = packed_size(n, width);
    unsigned char *dst;

    if (width == 0)
        return;
    enlargeStringInfo(out, bytes);
    dst = (unsigned char *) out->data + out->len;
    memset(dst, 0, bytes);
    for (int i = 0; i < n; i++)
    {
        int pos = i * width;
        int left = width;
        uint64 x = a[i];

        while (left)
        {
            int take = Min(left, 8 - (pos & 7));

            dst[pos >> 3] |= (x & ((1U << take) - 1)) << (pos & 7);
            x >>= take;
            pos += take;
            left -= take;
        }
    }
    out->len += bytes;
    out->data[out->len] = '\0';
}

static void
write_column(StringInfo out, const uint64 *a, int n, Layout plan)
{
    int width = plan.code & 127;

    appendStringInfoChar(out, plan.code);
    write_bits(out, a, n, width);
    if (plan.code & 128)
        for (int i = 0; i < n; i++)
            if (num_bits(a[i]) > width)
            {
                appendStringInfoChar(out, i);
                put_uint(out, a[i]);
            }
}

/* Four half-lives, sampled every quarter half-life in Q16. Interpolate using
 * integers so reconstruction does not depend on the server's math library. */
static int64
prediction(enum Model model, int i, int t, int64 d, int64 c)
{
    static const int decay[] = {65536,55109,46341,38968,32768,27554,23170,
        19484,16384,13777,11585,9742,8192,6889,5793,4871,4096};

    if (model == BASE || i == 0)
        return 0;
    if (model == LINEAR)
        return d * i / t;
    if (model == QUADRATIC)
        return (d * i * t + 4 * c * i * (t-i)) / (t*t);
    if (i == t)
        return d;
    else
    {
        int k = 16*i / t;
        int r = 16*i % t;
        int level = decay[k] + (decay[k+1] - decay[k]) * r / t;

        return d * (65536 - level) / 61440;
    }
}

static void
try_model(Segment *s, int64 origin, const int64 *units, int64 step,
          enum Model model, int64 d, int64 c)
{
    int64 low = 0;
    int64 high = 0;
    int64 base;
    int width;
    int bytes;

    if (d < -MAX_COEFF || d > MAX_COEFF || c < -MAX_COEFF || c > MAX_COEFF)
        return;
    /* The residual range can only grow. Even a one-byte base and the
     * smallest possible residual width must improve the current winner. */
    bytes = 2 + varbytes(step) + s->corrections.bytes;
    if (model != BASE)
        bytes += varbytes(zigzag(d));
    if (model == QUADRATIC)
        bytes += varbytes(zigzag(c));
    if (bytes + 1 >= s->vbytes)
        return;
    for (int i = 1; i < s->n; i++)
    {
        int64 z = units[i] - prediction(model, i, s->n-1, d, c);

        low = Min(low, z);
        high = Max(high, z);
        if ((i & 15) == 0 &&
            bytes + 1 + packed_size(s->n, num_bits(high - low)) >= s->vbytes)
            return;
    }
    /* Keep every grid value minus base (and its inverse) representable. */
    if (pg_mul_s64_overflow(low, step, &base) ||
        pg_add_s64_overflow(origin, base, &base) ||
        base < MAX_GRID - PG_INT64_MAX)
        return;
    width = num_bits(high - low);
    bytes += varbytes(zigzag(base)) + packed_size(s->n, width);
    if (bytes < s->vbytes)
    {
        s->model = model;
        s->width = width;
        s->base = base;
        s->step = step;
        s->d = d;
        s->c = c;
        s->vbytes = bytes;
    }
}

static void
fit_values(Segment *s, const Input *in)
{
    const int64 *y = in->grid + s->first;
    int n = s->n;
    int t = n - 1;
    int64 step = 0;
    int64 units[SEGMENT_MAX];
    double slope = 0;
    double curve = 0;
    double variance = 0;
    int64 d;
    int64 c;

    s->model = RAW;
    s->vbytes = 1 + 8*n;
    for (int i = 0; i < n; i++)
    {
        int64 diff;

        if (y[i] == PG_INT64_MIN)
            return;
        diff = y[i] - y[0];
        if (step != 1)
            step = gcd64(step, diff < 0 ? -diff : diff);
    }
    s->corrections = choose_layout(in->corrections + s->first, n);
    /* All predictors use precisely the same integral quotient. */
    for (int i = 0; i < n; ++i)
        units[i] = step > 1 ? (y[i] - y[0]) / step : y[i] - y[0];
    try_model(s, y[0], units, step ? step : 1, BASE, 0, 0);
    if (!step || n < 4)
        return;

    /* Fit on centered orthogonal basis vectors. Only the encoder uses floating
     * point here. Coefficients are rounded once and the decoder uses integers. */
    for (int i = 0; i < n; i++)
    {
        double z = units[i];
        double w = i * (t-i) - t * (t-1) / 6.0;

        slope += (2*i-t) * z;
        curve += w * z;
        variance += w * w;
    }
    d = (int64) round(6 * slope / (n * (n+1)));
    c = (int64) round(t * t * curve / (4 * variance));
    try_model(s, y[0], units, step, LINEAR, d, 0);
    try_model(s, y[0], units, step, QUADRATIC, d, c);
    try_model(s, y[0], units, step, DECAY, units[t], 0);
    /* Least squares minimizes mean error. Endpoint interpolation can
     * instead minimize the maximum residual width on a noisy ramp. */
    if (units[t] != d)
        try_model(s, y[0], units, step, LINEAR, units[t], 0);
}

static Segment
plan_segment(const Input *in, int first, int end)
{
    Segment s = {0};
    const uint64 *gaps = in->gaps + first;
    uint64 lo = in->ticks[first];
    uint64 span = in->ticks[end-1] - lo;

    s.first = first;
    s.n = end - first;
    /* A zero-length time column means a regular grid, including all ties. */
    for (int i = 1; i < s.n-1; i++)
        if (gaps[i] != gaps[0])
        {
            s.gaps = choose_layout(gaps, s.n-1);
            break;
        }
    fit_values(&s, in);
    s.bytes = 1 + varbytes(lo) + varbytes(span) + varbytes(s.gaps.bytes) +
              varbytes(s.vbytes) + s.gaps.bytes + s.vbytes;
    return s;
}

static void
write_segment(StringInfo buf, const Input *in, const Segment *s)
{
    int start = buf->len;
    int first = s->first;
    int n = s->n;

    appendStringInfoChar(buf, n-1);
    put_uint(buf, in->ticks[first]);
    put_uint(buf, in->ticks[first+n-1] - in->ticks[first]);
    put_uint(buf, s->gaps.bytes);
    put_uint(buf, s->vbytes);
    if (s->gaps.bytes)
        write_column(buf, in->gaps + first, n-1, s->gaps);
    appendStringInfoChar(buf, s->model);
    if (s->model == RAW)
    {
        for (int i = first; i < first+n; i++)
        {
            uint64 bits = pg_hton64(float_bits(in->values[i]));

            appendBinaryStringInfo(buf, (char *) &bits, 8);
        }
    }
    else
    {
        uint64 offsets[SEGMENT_MAX];

        put_uint(buf, zigzag(s->base));
        put_uint(buf, s->step);
        if (s->model != BASE)
            put_uint(buf, zigzag(s->d));
        if (s->model == QUADRATIC)
            put_uint(buf, zigzag(s->c));
        appendStringInfoChar(buf, s->width);
        for (int i = 0; i < n; i++)
        {
            int64 pred = prediction(s->model, i, n-1, s->d, s->c);

            offsets[i] = (in->grid[first+i] - s->base) / s->step - pred;
        }
        write_bits(buf, offsets, n, s->width);
        write_column(buf, in->corrections + first, n, s->corrections);
    }
    if (buf->len - start != s->bytes)
        elog(ERROR, "sensor_compress segment size mismatch");
}

void
sc_encode_indexed(StringInfo buf, const int64 *times, const double *values,
                  int n, int max_segment)
{
    Input *in = palloc0(sizeof(Input));
    Segment *path = palloc0((n+1) * sizeof(Segment));
    int *cost = palloc0((n+1) * sizeof(int));
    int ends[MAX_POINTS / STRIDE + 1];
    int count = 0;
    uint64 unit = 0;

    in->values = values;
    for (int i = 0; i < n; i++)
    {
        double x = values[i];

        if (times[i] < 0 || times[i] == PG_INT64_MAX ||
            (i && times[i] < times[i-1]))
            ereport(ERROR, (errcode(ERRCODE_INVALID_PARAMETER_VALUE),
                            errmsg("expected sorted timestamps in [0, 9223372036854775807)")));
        if (i)
            unit = gcd64(unit, times[i] - times[i-1]);
        if (!isfinite(x) || fabs(x) > MAX_GRID / SCALE)
            in->grid[i] = PG_INT64_MIN;
        else
        {
            int64 q = (int64) round(x * SCALE);

            in->grid[i] = q;
            in->corrections[i] = zigzag(float_bits(x) - float_bits(q / SCALE));
        }
    }
    if (!unit)
        unit = 1;
    for (int i = 0; i < n; i++)
    {
        in->ticks[i] = (times[i] - times[0]) / unit;
        if (i)
            in->gaps[i-1] = in->ticks[i] - in->ticks[i-1];
    }

    /* Shortest path through candidate cut positions, charging every header,
     * model parameter, exception and padding byte before optional outer Zstd. */
    for (int k = 0; k < n; k += STRIDE)
    {
        int end = Min(k + STRIDE, n);
        int first = Max(0, k + STRIDE - max_segment);

        CHECK_FOR_INTERRUPTS();
        cost[end] = INT_MAX;
        for (; first < end; first += STRIDE)
        {
            Segment s = plan_segment(in, first, end);

            if (cost[first] + s.bytes < cost[end])
            {
                path[end] = s;
                cost[end] = cost[first] + s.bytes;
            }
        }
    }
    for (int end = n; end > 0; end = path[end].first)
        ends[count++] = end;
    put_uint(buf, n);
    put_uint(buf, times[0]);
    put_uint(buf, unit);
    while (count)
        write_segment(buf, in, &path[ends[--count]]);
}

static const unsigned char *
take(Reader *r, uint64 n)
{
    const unsigned char *data = r->pos;

    if (n > (uint64) (r->end - r->pos))
        sc_corrupt();
    r->pos += n;
    return data;
}

static uint64
read_bits(const unsigned char *data, int bytes, int width, int index)
{
    uint64 x = 0;
    int pos = index * width;
    int shift = 0;

    if (!width)
        return 0;
    /* Avoid byte-at-a-time extraction for common small deltas. Never read
     * past the packed field, including at the end of a truncated frame. */
    if (width <= 25 && (pos >> 3) + sizeof(uint32) <= bytes)
    {
        uint32 word;

        memcpy(&word, data + (pos >> 3), sizeof(word));
#ifdef WORDS_BIGENDIAN
        word = pg_bswap32(word);
#endif
        return (word >> (pos & 7)) & ((1U << width) - 1);
    }
    while (shift < width)
    {
        int size = Min(width-shift, 8-(pos & 7));
        unsigned int part = (data[pos >> 3] >> (pos & 7)) & ((1U << size)-1);

        x |= (uint64) part << shift;
        shift += size;
        pos += size;
    }
    return x;
}

static void
read_column(Reader *r, Column *col, int n)
{
    unsigned char code = *take(r, 1);
    int last = -1;

    col->width = code & 127;
    col->patched = (code & 128) != 0;
    if (col->width > 64)
        sc_corrupt();
    col->bytes = packed_size(n, col->width);
    col->bits = take(r, col->bytes);
    if (col->patched)
    {
        memset(col->exceptions, 0, n * sizeof(uint64));
        while (r->pos < r->end)
        {
            int i = *take(r, 1);
            uint64 value = get_uint(r);

            if (i <= last || i >= n || num_bits(value) <= col->width)
                sc_corrupt();
            col->exceptions[i] = value;
            last = i;
        }
    }
    if (r->pos != r->end)
        sc_corrupt();
}

static inline uint64
column_value(const Column *col, int i)
{
    if (col->patched && col->exceptions[i])
        return col->exceptions[i];
    return read_bits(col->bits, col->bytes, col->width, i);
}

static void
scan_values(Reader r, ScanStats *scan, const int64 *times, int n, int left, int right)
{
    int model = *take(&r, 1);

    if (model > RAW)
        sc_corrupt();
    scan->models[model]++;
    scan->decoded += right - left;
    if (model == RAW)
    {
        if (r.end - r.pos != n * 8)
            sc_corrupt();
        for (int i = left; i < right; i++)
        {
            uint64 bits;
            double value;

            memcpy(&bits, r.pos + i*8, 8);
            bits = pg_ntoh64(bits);
            memcpy(&value, &bits, 8);
            emit_point(scan, times[i], value, scan->points - n + i);
        }
    }
    else
    {
        int64 base = (int64) unzigzag(get_uint(&r));
        uint64 step = get_uint(&r);
        int64 d = model != BASE ? (int64) unzigzag(get_uint(&r)) : 0;
        int64 c = model == QUADRATIC ? (int64) unzigzag(get_uint(&r)) : 0;
        int width = *take(&r, 1);
        const unsigned char *bits;
        Column corrections;

        if (!step || step > 2 * MAX_GRID || width > 63 ||
            d < -MAX_COEFF || d > MAX_COEFF || c < -MAX_COEFF || c > MAX_COEFF)
            sc_corrupt();
        bits = take(&r, packed_size(n, width));
        read_column(&r, &corrections, n);
        for (int i = left; i < right; i++)
        {
            int64 offset = (int64) read_bits(bits, packed_size(n, width), width, i);
            int64 pred = prediction(model, i, n-1, d, c);
            int64 units;
            int64 diff;
            int64 q;
            uint64 exact;
            double value;

            if (pg_add_s64_overflow(offset, pred, &units) ||
                pg_mul_s64_overflow(units, (int64) step, &diff) ||
                pg_add_s64_overflow(base, diff, &q) || q < -MAX_GRID || q > MAX_GRID)
                sc_corrupt();
            exact = float_bits(q / SCALE) + unzigzag(column_value(&corrections, i));
            memcpy(&value, &exact, 8);
            emit_point(scan, times[i], value, scan->points - n + i);
        }
    }
}

void
sc_scan_indexed(Reader *r, ScanStats *scan)
{
    uint64 total = get_uint(r);
    uint64 origin = get_uint(r);
    uint64 unit = get_uint(r);
    uint64 previous = 0;
    uint64 max_tick;

    if (!total || total > MAX_POINTS || origin >= PG_INT64_MAX || !unit || unit >= PG_INT64_MAX)
        sc_corrupt();
    max_tick = (PG_INT64_MAX - 1 - origin) / unit;
    while (scan->points < total)
    {
        int n = *take(r, 1) + 1;
        uint64 lo = get_uint(r);
        uint64 span = get_uint(r);
        uint64 tlen = get_uint(r);
        uint64 vlen = get_uint(r);
        Reader tr;
        Reader vr;
        int64 times[SEGMENT_MAX];
        Column gaps;
        uint64 tick = lo;
        int left = 0;
        int right;

        if (n > total - scan->points || lo < previous || lo > max_tick ||
            span > max_tick - lo || (!scan->points && lo) ||
            (n == 1 && (span || tlen)) || !vlen)
            sc_corrupt();
        tr.pos = take(r, tlen);
        tr.end = tr.pos + tlen;
        vr.pos = take(r, vlen);
        vr.end = vr.pos + vlen;
        previous = lo + span;
        scan->points += n;
        scan->segments++;
        if (scan->start == scan->stop || origin + previous * unit < (uint64) scan->start ||
            origin + lo * unit >= (uint64) scan->stop)
            continue;
        scan->matched++;
        if (tlen)
            read_column(&tr, &gaps, n-1);
        times[0] = origin + lo * unit;
        for (int i = 1; i < n; i++)
        {
            uint64 gap = tlen ? column_value(&gaps, i-1) : span / (n-1);

            if (gap > previous - tick)
                sc_corrupt();
            tick += gap;
            times[i] = origin + tick * unit;
        }
        if (tick != previous)
            sc_corrupt();
        while (left < n && times[left] < scan->start)
            left++;
        right = left;
        while (right < n && times[right] < scan->stop)
            right++;
        scan_values(vr, scan, times, n, left, right);
    }
}
