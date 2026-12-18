\echo Use "ALTER EXTENSION sensor_compress UPDATE TO '1.1'" to load this file. \quit

-- Keep the original signature and OID for existing applications and views.
CREATE OR REPLACE FUNCTION sensor_compress.pack(times bigint[], readings double precision[])
RETURNS bytea AS 'MODULE_PATHNAME', 'sc_pack_v2'
LANGUAGE C IMMUTABLE STRICT PARALLEL SAFE;

CREATE FUNCTION sensor_compress.pack(times bigint[], readings double precision[], policy text)
RETURNS bytea AS 'MODULE_PATHNAME', 'sc_pack_v2'
LANGUAGE C IMMUTABLE STRICT PARALLEL SAFE;

CREATE FUNCTION sensor_compress.block_info(
    payload bytea, start_ns bigint DEFAULT 0, stop_ns bigint DEFAULT 9223372036854775807
) RETURNS jsonb AS 'MODULE_PATHNAME', 'sc_block_info'
LANGUAGE C IMMUTABLE STRICT PARALLEL SAFE;

CREATE FUNCTION sensor_compress.repack(payload bytea, policy text DEFAULT 'auto')
RETURNS bytea LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE
BEGIN ATOMIC
    SELECT sensor_compress.pack(array_agg(p.time_ns ORDER BY p.ord),
                                array_agg(p.value ORDER BY p.ord), policy)
    FROM sensor_compress.unpack(payload) WITH ORDINALITY p(time_ns,value,ord);
END;

CREATE FUNCTION sensor_compress._write(
    dest regclass, src regclass, channel bigint, times bigint[], readings double precision[], policy text
) RETURNS bigint
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    input_sql text;
    written bigint;
BEGIN
    IF policy IS NULL OR policy NOT IN ('auto','seek','legacy') THEN
        RAISE EXCEPTION 'expected auto, seek or legacy' USING ERRCODE = '22023';
    END IF;
    IF src IS NULL THEN
        IF channel IS NULL OR times IS NULL OR readings IS NULL
            OR cardinality(times) = 0 OR cardinality(times) <> cardinality(readings)
            OR array_ndims(times) <> 1 OR array_ndims(readings) <> 1 THEN
            RAISE EXCEPTION 'expected a channel and two matching nonempty vectors'
                USING ERRCODE = '22023';
        END IF;
        input_sql := 'SELECT $1 AS stream_id, t AS time_ns, v AS value, 0 AS origin, pos
                      FROM unnest($2, $3) WITH ORDINALITY AS p(t, v, pos)';
    ELSE
        IF (SELECT count(*) FROM pg_attribute
            WHERE attrelid = src AND attnum > 0 AND NOT attisdropped AND
                  ((attname IN ('stream_id', 'time_ns') AND atttypid = 'bigint'::regtype)
                   OR (attname = 'value' AND atttypid = 'double precision'::regtype))) <> 3 THEN
            RAISE EXCEPTION 'source requires stream_id bigint, time_ns bigint, value double precision'
                USING ERRCODE = '42804';
        END IF;
        input_sql := format(
            'SELECT stream_id, time_ns, value, tableoid AS origin, ctid AS pos FROM %s', src);
    END IF;

    EXECUTE format($insert$
        WITH input AS (%s), numbered AS (
            SELECT stream_id, time_ns, value, time_ns / 10000000000 AS slot,
                   row_number() OVER (
                       PARTITION BY stream_id, time_ns / 10000000000
                       ORDER BY time_ns, origin, pos
                   ) AS rn
            FROM input
        ), inserted AS (
            INSERT INTO %s (stream_id, lo_ns, hi_ns, point_count, payload)
            SELECT stream_id, min(time_ns), max(time_ns), count(*)::smallint,
                   sensor_compress.pack(array_agg(time_ns ORDER BY rn),
                                        array_agg(value ORDER BY rn), $4)
            FROM numbered
            GROUP BY stream_id, slot, (rn - 1) / 256
            ORDER BY stream_id, slot, (rn - 1) / 256
            RETURNING point_count
        )
        SELECT coalesce(sum(point_count), 0) FROM inserted
    $insert$, input_sql, dest) INTO written USING channel, times, readings, policy;
    RETURN written;
END
$$;

CREATE FUNCTION sensor_compress.append(
    dest regclass, stream_id bigint, times bigint[], readings double precision[], policy text
) RETURNS bigint LANGUAGE sql VOLATILE STRICT
RETURN sensor_compress._write(dest, NULL, stream_id, times, readings, policy);

CREATE FUNCTION sensor_compress.compress_into(src regclass, dest regclass, policy text)
RETURNS bigint LANGUAGE sql VOLATILE STRICT
RETURN sensor_compress._write(dest, src, NULL, NULL, NULL, policy);

CREATE OR REPLACE FUNCTION sensor_compress._write(
    dest regclass, src regclass, channel bigint, times bigint[], readings double precision[]
) RETURNS bigint LANGUAGE sql VOLATILE
RETURN sensor_compress._write(dest, src, channel, times, readings, 'auto');

-- Only the caller's visible rows are considered. Keep existing bytes on ties
-- in auto mode and use physical row identity within this statement only.
CREATE FUNCTION sensor_compress.recompress(store regclass, policy text DEFAULT 'auto')
RETURNS bigint LANGUAGE plpgsql STRICT SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    changed bigint;
BEGIN
    IF policy NOT IN ('auto','seek','legacy') THEN
        RAISE EXCEPTION 'expected auto, seek or legacy' USING ERRCODE = '22023';
    END IF;
    EXECUTE format($query$
        WITH candidates AS MATERIALIZED (
            SELECT tableoid, ctid, sensor_compress.repack(payload, $1) AS packed
            FROM %1$s
        )
        UPDATE %1$s AS b SET payload = c.packed
        FROM candidates AS c
        WHERE b.tableoid = c.tableoid AND b.ctid = c.ctid
          AND CASE WHEN $1 = 'auto' THEN octet_length(c.packed) < octet_length(b.payload)
                   ELSE c.packed <> b.payload END
    $query$, store) USING policy;
    GET DIAGNOSTICS changed = ROW_COUNT;
    RETURN changed;
END
$$;

-- The order of readings is part of the log's persistent decoding contract.
CREATE FUNCTION sensor_compress.compress_log(data bytea, readings double precision[])
RETURNS bytea AS 'MODULE_PATHNAME', 'sc_compress_log'
LANGUAGE C IMMUTABLE STRICT PARALLEL SAFE;

CREATE FUNCTION sensor_compress.decompress_log(data bytea, readings double precision[])
RETURNS bytea AS 'MODULE_PATHNAME', 'sc_decompress_log'
LANGUAGE C IMMUTABLE STRICT PARALLEL SAFE;
