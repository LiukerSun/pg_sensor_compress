\echo Use "ALTER EXTENSION sensor_compress UPDATE TO '1.8.7'" to load this file. \quit

-- New write policies produce the same SCC1 directory and SCV1 frames.
-- The planner and reader retain the existing SQL bindings.

CREATE OR REPLACE FUNCTION sensor_compress._write(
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
        -- A complete, ordered single block needs neither row numbering
        -- nor array reconstruction. Compare at most 256 timestamps. Keep
        -- the public pack validation and the target's RETURNING semantics.
        IF cardinality(times) <= 256 AND array_lower(times,1) = 1
           AND times[1] / 10000000000 = times[cardinality(times)] / 10000000000 THEN
            IF pg_catalog.array_sort(times) = times THEN
                EXECUTE format($one$
                    WITH inserted AS (
                        INSERT INTO %s (stream_id, lo_ns, hi_ns, point_count, payload)
                        VALUES ($1, $2[1], $2[cardinality($2)], cardinality($2)::smallint,
                                sensor_compress.pack($2, $3, $4))
                        RETURNING point_count
                    )
                    SELECT coalesce(sum(point_count),0) FROM inserted
                $one$, dest) INTO written USING channel, times, readings, policy;
                RETURN written;
            END IF;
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
