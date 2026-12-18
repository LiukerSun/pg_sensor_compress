\echo Use "CREATE EXTENSION sensor_compress" to load this file. \quit

CREATE FUNCTION sensor_compress.pack(times bigint[], readings double precision[])
RETURNS bytea AS 'MODULE_PATHNAME', 'sc_pack'
LANGUAGE C IMMUTABLE STRICT PARALLEL SAFE;

CREATE FUNCTION sensor_compress.unpack(
    payload bytea, start_ns bigint DEFAULT 0, stop_ns bigint DEFAULT 9223372036854775807
) RETURNS TABLE(time_ns bigint, value double precision)
AS 'MODULE_PATHNAME', 'sc_unpack'
LANGUAGE C IMMUTABLE STRICT PARALLEL SAFE ROWS 128;

CREATE FUNCTION sensor_compress.compress_bytes(data bytea)
RETURNS bytea AS 'MODULE_PATHNAME', 'sc_compress_bytes'
LANGUAGE C IMMUTABLE STRICT PARALLEL SAFE;

CREATE FUNCTION sensor_compress.decompress_bytes(data bytea)
RETURNS bytea AS 'MODULE_PATHNAME', 'sc_decompress_bytes'
LANGUAGE C IMMUTABLE STRICT PARALLEL SAFE;

-- Create ordinary user-owned tables outside the extension's installation script.
CREATE PROCEDURE sensor_compress.create_store(schema_name text, table_name text)
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    EXECUTE format($ddl$
        CREATE TABLE %I.%I (
            block_id bigint GENERATED ALWAYS AS IDENTITY,
            stream_id bigint NOT NULL,
            lo_ns bigint NOT NULL CHECK (lo_ns >= 0),
            hi_ns bigint NOT NULL CHECK (hi_ns >= lo_ns AND hi_ns < 9223372036854775807),
            slot bigint GENERATED ALWAYS AS (lo_ns / 10000000000) STORED,
            point_count smallint NOT NULL CHECK (point_count BETWEEN 1 AND 256),
            payload bytea STORAGE EXTERNAL NOT NULL,
            CHECK (lo_ns / 10000000000 = hi_ns / 10000000000),
            PRIMARY KEY (stream_id, slot, lo_ns, block_id)
        )
    $ddl$, schema_name, table_name);
END
$$;

-- Both entry points use the same windowing, ordering and splitting policy.
-- The only interpolated relation names come from regclass under a fixed path.
CREATE FUNCTION sensor_compress._write(
    dest regclass, src regclass, channel bigint, times bigint[], readings double precision[]
) RETURNS bigint
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    input_sql text;
    written bigint;
BEGIN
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
                                        array_agg(value ORDER BY rn))
            FROM numbered
            GROUP BY stream_id, slot, (rn - 1) / 256
            ORDER BY stream_id, slot, (rn - 1) / 256
            RETURNING point_count
        )
        SELECT coalesce(sum(point_count), 0) FROM inserted
    $insert$, input_sql, dest) INTO written USING channel, times, readings;
    RETURN written;
END
$$;

CREATE FUNCTION sensor_compress.append(
    dest regclass, stream_id bigint, times bigint[], readings double precision[]
) RETURNS bigint LANGUAGE sql VOLATILE STRICT
RETURN sensor_compress._write(dest, NULL, stream_id, times, readings);

CREATE FUNCTION sensor_compress.compress_into(src regclass, dest regclass)
RETURNS bigint LANGUAGE sql VOLATILE STRICT
RETURN sensor_compress._write(dest, src, NULL, NULL, NULL);

CREATE FUNCTION sensor_compress.read(
    store regclass, channel bigint, start_ns bigint, stop_ns bigint
) RETURNS TABLE(time_ns bigint, value double precision)
LANGUAGE plpgsql STABLE STRICT SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    IF start_ns < 0 OR start_ns > stop_ns THEN
        RAISE EXCEPTION 'invalid time range' USING ERRCODE = '22023';
    END IF;
    IF start_ns = stop_ns THEN
        RETURN;
    END IF;
    RETURN QUERY EXECUTE format($query$
        SELECT p.time_ns, p.value
        FROM %s AS b
        CROSS JOIN LATERAL sensor_compress.unpack(b.payload, $2, $3)
            WITH ORDINALITY AS p(time_ns, value, pos)
        WHERE b.stream_id = $1
          AND b.slot BETWEEN $2 / 10000000000 AND ($3 - 1) / 10000000000
          AND b.lo_ns < $3 AND b.hi_ns >= $2
        ORDER BY p.time_ns, b.block_id, p.pos
    $query$, store) USING channel, start_ns, stop_ns;
END
$$;

CREATE FUNCTION sensor_compress.read(store regclass, channel bigint, at_ns bigint)
RETURNS TABLE(time_ns bigint, value double precision) LANGUAGE sql STABLE STRICT
BEGIN ATOMIC
    SELECT * FROM sensor_compress.read(store, channel, at_ns, at_ns + 1);
END;
