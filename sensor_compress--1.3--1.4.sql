\echo Use "ALTER EXTENSION sensor_compress UPDATE TO '1.4'" to load this file. \quit

-- Array slots are [non-null count, min, max, sum]. Use PostgreSQL's text
-- conversions to preserve NaN, infinities, numeric scale and float round trips.
-- The argument is the same array that _archive_encode validates. The heap
-- row type and the frozen archive row type may have different attribute OIDs.
CREATE FUNCTION sensor_compress._archive_stats(items anyarray)
RETURNS jsonb LANGUAGE plpgsql STABLE STRICT
SET search_path = pg_catalog, pg_temp SET extra_float_digits = 3
AS $$
DECLARE
    fields text;
    result jsonb;
BEGIN
    SELECT string_agg(format(
        'jsonb_build_array(count(r.%1$I),min(r.%1$I)::text,max(r.%1$I)::text,sum(r.%1$I::%2$s)::text) AS %1$I',
        a.attname, CASE WHEN a.atttypid IN ('float4'::regtype,'float8'::regtype)
                        THEN 'float8' ELSE 'numeric' END), ', ' ORDER BY a.attnum)
    INTO fields
    FROM pg_type arr JOIN pg_type elem ON elem.oid=arr.typelem
    JOIN pg_attribute a ON a.attrelid=elem.typrelid
    WHERE arr.oid=pg_typeof(items) AND a.attnum>0 AND NOT a.attisdropped
      AND a.atttypid IN ('int2'::regtype,'int4'::regtype,'int8'::regtype,
                         'numeric'::regtype,'float4'::regtype,'float8'::regtype);
    IF fields IS NULL THEN
        RETURN '{}'::jsonb;
    END IF;
    EXECUTE format('SELECT to_jsonb(s.*) FROM (SELECT %s FROM unnest($1) r) s',fields)
       INTO result USING items;
    RETURN result;
EXCEPTION WHEN numeric_value_out_of_range THEN
    -- A nonrepresentable partial sum must not prevent archiving valid rows.
    -- An empty object forces exact row evaluation for numeric queries.
    RETURN '{}'::jsonb;
END
$$;

-- Keep the unoptimized view usable in sessions without the planner hook.
-- Exposing the metadata here also records the view's column dependencies
-- and normal privilege checks. The planner recognizes this exact marker.
CREATE FUNCTION sensor_compress._archive_read(
    payload bytea, row_type anyarray, stats jsonb, n integer,
    lo anycompatible, hi anycompatible, time_att integer
) RETURNS anyarray LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp
AS $$ SELECT sensor_compress._archive_decode($1, $2) $$;

-- Explicit opt-in. Only the retention and window lengths may change in place.
CREATE OR REPLACE PROCEDURE sensor_compress.configure_archive(
    source_table regclass, time_column text, hot_days integer,
    block_seconds integer DEFAULT 3600, time_unit text DEFAULT NULL
)
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    target record;
    previous record;
    coltype regtype;
    attributes text;
    time_att integer;
    need_view boolean;
    zone text := current_setting('TimeZone');
BEGIN
    IF source_table IS NULL OR time_column IS NULL OR time_column = '' THEN
        RAISE EXCEPTION 'a source table and an explicit time column are required'
            USING ERRCODE = '22023';
    END IF;
    IF hot_days IS NULL OR hot_days NOT BETWEEN 0 AND 100000
       OR block_seconds IS NULL OR block_seconds <= 0 THEN
        RAISE EXCEPTION 'hot_days must be 0..100000 and block_seconds must be positive'
            USING ERRCODE = '22023';
    END IF;
    IF NOT EXISTS (SELECT FROM pg_class WHERE oid = source_table
                   AND pg_has_role(relowner, 'USAGE')) THEN
        RAISE EXCEPTION 'only the table owner can configure this archive'
            USING ERRCODE = '42501';
    END IF;
    EXECUTE format('LOCK TABLE ONLY %s IN SHARE UPDATE EXCLUSIVE MODE', source_table);
    SELECT * INTO target FROM sensor_compress._archive_target(source_table);
    SELECT atttypid INTO coltype FROM pg_attribute
    WHERE attrelid = source_table AND attname::text = time_column
      AND attnum > 0 AND NOT attisdropped;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'unknown time column % on %', time_column, source_table
            USING ERRCODE = '42703';
    END IF;
    IF coltype IN ('integer'::regtype, 'bigint'::regtype) THEN
        IF time_unit IS NULL OR time_unit NOT IN ('s', 'ms', 'us', 'ns') THEN
            RAISE EXCEPTION 'integer time columns require time_unit s, ms, us or ns'
                USING ERRCODE = '22023';
        END IF;
    ELSIF coltype NOT IN ('date'::regtype, 'timestamp'::regtype, 'timestamptz'::regtype)
          OR time_unit IS NOT NULL THEN
        RAISE EXCEPTION 'use date, timestamp, timestamptz or an integer with an explicit unit'
            USING ERRCODE = '22023';
    END IF;

    need_view := to_regclass(target.settings) IS NULL;
    IF need_view THEN
        -- Freeze the decoder's column list. Adding a column to the live table
        -- must not make previously verified arrays impossible to read.
        SELECT string_agg(format('%I %s%s', attname, format_type(atttypid, atttypmod),
                   CASE WHEN attcollation = 0 THEN ''
                        ELSE format(' COLLATE %s', attcollation::regcollation) END),
                   ', ' ORDER BY attnum)
        INTO attributes FROM pg_attribute
        WHERE attrelid = source_table AND attnum > 0 AND NOT attisdropped;
        EXECUTE format('CREATE TYPE %s AS (%s)', target.row_type, attributes);
        EXECUTE format($ddl$
            CREATE TABLE %s (
                block_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                block_seconds integer NOT NULL CHECK (block_seconds > 0),
                slot bigint NOT NULL,
                first_time %s NOT NULL,
                last_time %s NOT NULL CHECK (last_time >= first_time),
                row_count integer NOT NULL CHECK (row_count > 0),
                payload bytea STORAGE EXTERNAL NOT NULL,
                column_stats jsonb
            )
        $ddl$, target.blocks, coltype, coltype);
        EXECUTE format('CREATE INDEX ON %s (first_time, last_time)', target.blocks);
    ELSE
        EXECUTE format('SELECT * FROM %s', target.settings) INTO STRICT previous;
        IF previous.source_table IS DISTINCT FROM source_table
           OR previous.blocks_table IS DISTINCT FROM to_regclass(target.blocks)
           OR previous.all_rows IS DISTINCT FROM to_regclass(target.combined)
           OR previous.layout IS DISTINCT FROM target.layout
           OR previous.time_column IS DISTINCT FROM time_column
           OR previous.time_unit IS DISTINCT FROM time_unit THEN
            RAISE EXCEPTION 'archive binding or source schema changed' USING ERRCODE = '55000';
        END IF;
        zone := previous.time_zone;
        IF NOT EXISTS (SELECT FROM pg_attribute WHERE attrelid=previous.blocks_table
                       AND attname='column_stats' AND attnum>0 AND NOT attisdropped) THEN
            -- Explicitly reconfiguring a 1.3 archive opts it in. No table rewrite.
            EXECUTE format('ALTER TABLE %s ADD COLUMN column_stats jsonb',target.blocks);
            need_view := true;
        END IF;
    END IF;

    IF need_view THEN
        -- A lower-only cutoff can seek directly to the most recent blocks.
        EXECUTE format('CREATE INDEX ON %s (last_time)', target.blocks);
        -- Use the dense position in the frozen type, even after DROP COLUMN.
        SELECT attnum INTO STRICT time_att FROM pg_attribute
        WHERE attrelid=(SELECT typrelid FROM pg_type WHERE oid=to_regtype(target.row_type))
          AND attname::text=time_column AND NOT attisdropped;
        EXECUTE format($ddl$
            CREATE OR REPLACE VIEW %s AS
            SELECT * FROM ONLY %s
            UNION ALL
            SELECT r.* FROM %s b
            CROSS JOIN LATERAL unnest(sensor_compress._archive_read(
                b.payload, ARRAY[]::%s[], b.column_stats, b.row_count,
                b.first_time, b.last_time, %s)) AS r
        $ddl$, target.combined, source_table, target.blocks, target.row_type, time_att);
    END IF;

    -- Regclass constants in the view maintain dependencies through pg_dump.
    EXECUTE format($ddl$
        CREATE OR REPLACE VIEW %s AS
        SELECT %L::regclass AS source_table, %L::regclass AS blocks_table,
               %L::regclass AS all_rows, %L::text AS time_column,
               %L::integer AS hot_days, %L::integer AS block_seconds,
               %L::text AS time_unit, %L::text AS time_zone, %L::jsonb AS layout
    $ddl$, target.settings, source_table, target.blocks, target.combined,
           time_column, hot_days, block_seconds, time_unit, zone, target.layout);
END
$$;

-- One call moves at most batch_size rows. Selection, verification, insertion
-- and removal are part of the caller's transaction. No write trigger is used.
CREATE OR REPLACE FUNCTION sensor_compress.compress_expired(
    source_table regclass, batch_size integer DEFAULT 10000
) RETURNS bigint
LANGUAGE plpgsql VOLATILE SET search_path = pg_catalog, pg_temp
SET DateStyle = 'ISO, YMD' SET IntervalStyle = 'postgres' SET TimeZone = 'UTC'
SET extra_float_digits = 3 SET bytea_output = 'hex' SET lc_monetary = 'C'
AS $$
DECLARE
    target record;
    cfg record;
    boundary timestamptz;
    cutoff text;
    bound_type regtype;
    tick_sql text;
    finite_sql text := '';
    units bigint := 1;
    stats boolean;
    removed bigint;
    archived bigint;
BEGIN
    IF source_table IS NULL OR batch_size IS NULL OR batch_size NOT BETWEEN 1 AND 100000 THEN
        RAISE EXCEPTION 'expected a table and batch_size in 1..100000' USING ERRCODE = '22023';
    END IF;
    EXECUTE format('LOCK TABLE ONLY %s IN ROW EXCLUSIVE MODE', source_table);
    SELECT * INTO target FROM sensor_compress._archive_target(source_table);
    IF to_regclass(target.settings) IS NULL THEN
        RAISE EXCEPTION 'configure_archive must first bind a time column for %', source_table
            USING ERRCODE = '55000';
    END IF;
    EXECUTE format('SELECT * FROM %s', target.settings) INTO STRICT cfg;
    IF cfg.source_table IS DISTINCT FROM source_table
       OR cfg.blocks_table IS DISTINCT FROM to_regclass(target.blocks)
       OR cfg.all_rows IS DISTINCT FROM to_regclass(target.combined)
       OR cfg.layout IS DISTINCT FROM target.layout THEN
        RAISE EXCEPTION 'archive binding or source schema changed' USING ERRCODE = '55000';
    END IF;
    SELECT atttypid INTO STRICT bound_type FROM pg_attribute WHERE attrelid = source_table
        AND attname::text = cfg.time_column AND attnum > 0 AND NOT attisdropped;

    -- Compare the bare column with a constant so a normal time index can be used.
    boundary := statement_timestamp() - cfg.hot_days * interval '24 hours';
    IF cfg.time_unit IS NOT NULL THEN
        units := CASE cfg.time_unit WHEN 's' THEN 1 WHEN 'ms' THEN 1000
                  WHEN 'us' THEN 1000000 WHEN 'ns' THEN 1000000000 END;
        cutoff := ceil(extract(epoch FROM boundary) * units)::bigint::text;
        bound_type := 'bigint'::regtype;
        tick_sql := format('s.%I::bigint', cfg.time_column);
    ELSE
        IF bound_type = 'date'::regtype THEN
            cutoff := ((statement_timestamp() AT TIME ZONE cfg.time_zone)::date - cfg.hot_days)::text;
        ELSIF bound_type = 'timestamp'::regtype THEN
            cutoff := (boundary AT TIME ZONE cfg.time_zone)::text;
        ELSE
            cutoff := boundary::text;
        END IF;
        finite_sql := format('AND isfinite(s.%I)', cfg.time_column);
        tick_sql := format('floor(extract(epoch FROM s.%I))::bigint', cfg.time_column);
    END IF;

    -- 1.3 archives remain writable until their owner opts in by reconfiguring.
    stats := EXISTS (SELECT FROM pg_attribute WHERE attrelid=cfg.blocks_table
                     AND attname='column_stats' AND atttypid='jsonb'::regtype
                     AND attnum>0 AND NOT attisdropped);

    -- Use floor division for pre-epoch data without negating INT64_MIN.
    -- In a 4 MiB cumulative-size bucket only the first row can straddle its
    -- lower boundary. Isolate larger rows to respect the codec's 8 MiB limit.
    EXECUTE format($move$
        WITH ready AS (
            SELECT s.ctid FROM ONLY %1$s AS s
            WHERE s.%2$I < $2::%3$s %4$s
            ORDER BY s.%2$I, s.ctid
            LIMIT $1 FOR UPDATE OF s SKIP LOCKED
        ), moved AS (
            DELETE FROM ONLY %1$s AS s USING ready
            WHERE s.ctid = ready.ctid
            RETURNING (s.*)::%1$s AS item, s.ctid AS pos, s.%2$I AS ts, %5$s AS tick
        ), measured AS (
            SELECT item, pos, ts,
                   CASE WHEN tick >= 0 THEN tick / $3
                        ELSE -1 - ((-1 - tick) / $3) END AS slot,
                   octet_length(convert_to(ARRAY[item]::text, 'UTF8')) - 1 AS bytes
            FROM moved
        ), grouped AS (
            SELECT *, sum(bytes) OVER (PARTITION BY slot ORDER BY ts, pos) / 4194303 AS chunk
            FROM measured
        ), saved AS (
            INSERT INTO %6$s (block_seconds, slot, first_time, last_time, row_count, payload%7$s)
            SELECT $4, slot, min(ts), max(ts), count(*)::integer,
                   sensor_compress._archive_encode(array_agg(item ORDER BY ts, pos))%8$s
            FROM grouped
            GROUP BY slot, chunk, (bytes > 4194303)
            RETURNING row_count
        )
        SELECT (SELECT count(*) FROM moved), coalesce(sum(row_count), 0) FROM saved
    $move$, source_table, cfg.time_column, bound_type, finite_sql, tick_sql, target.blocks,
           CASE WHEN stats THEN ', column_stats' ELSE '' END,
           CASE WHEN stats THEN ', sensor_compress._archive_stats(array_agg(item ORDER BY ts, pos))' ELSE '' END)
        INTO removed, archived USING batch_size, cutoff, cfg.block_seconds * units, cfg.block_seconds;
    IF archived <> removed THEN
        RAISE EXCEPTION 'archive count mismatch: % removed, % archived', removed, archived;
    END IF;
    RETURN archived;
END
$$;

-- Limited, resumable migration. Keep the compressed bytes and all block IDs.
CREATE FUNCTION sensor_compress.backfill_archive_stats(
    source_table regclass, batch_size integer DEFAULT 100
) RETURNS bigint LANGUAGE plpgsql VOLATILE
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    target record;
    cfg record;
    updated bigint;
BEGIN
    IF source_table IS NULL OR batch_size IS NULL OR batch_size NOT BETWEEN 1 AND 10000 THEN
        RAISE EXCEPTION 'expected a table and batch_size in 1..10000' USING ERRCODE='22023';
    END IF;
    EXECUTE format('LOCK TABLE ONLY %s IN ACCESS SHARE MODE', source_table);
    SELECT * INTO target FROM sensor_compress._archive_target(source_table);
    EXECUTE format('SELECT * FROM %s',target.settings) INTO STRICT cfg;
    IF cfg.source_table IS DISTINCT FROM source_table
       OR cfg.blocks_table IS DISTINCT FROM to_regclass(target.blocks)
       OR cfg.all_rows IS DISTINCT FROM to_regclass(target.combined)
       OR cfg.layout IS DISTINCT FROM target.layout THEN
        RAISE EXCEPTION 'archive binding or source schema changed' USING ERRCODE='55000';
    END IF;
    IF NOT EXISTS (SELECT FROM pg_attribute WHERE attrelid=cfg.blocks_table
                   AND attname='column_stats' AND attnum>0 AND NOT attisdropped) THEN
        RAISE EXCEPTION 'call configure_archive before backfilling a 1.3 archive'
            USING ERRCODE='55000';
    END IF;
    EXECUTE format($sql$
        WITH todo AS (
            SELECT block_id FROM %1$s WHERE column_stats IS NULL
            ORDER BY block_id LIMIT $1 FOR UPDATE SKIP LOCKED
        )
        UPDATE %1$s b SET column_stats=sensor_compress._archive_stats(
            sensor_compress._archive_decode(b.payload, ARRAY[]::%2$s[]))
        FROM todo WHERE b.block_id=todo.block_id
    $sql$,target.blocks,target.row_type) USING batch_size;
    GET DIAGNOSTICS updated=ROW_COUNT;
    RETURN updated;
END
$$;
