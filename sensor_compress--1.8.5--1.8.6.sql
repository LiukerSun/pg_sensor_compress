\echo Use "ALTER EXTENSION sensor_compress UPDATE TO '1.8.6'" to load this file. \quit

-- Seconds and whole days have distinct entry points. Old settings views remain
-- untouched on upgrade. The extra column is appended only on explicit opt-in.
CREATE PROCEDURE sensor_compress._bind_archive(
    source_table regclass, time_column text, hot_days integer,
    block_seconds integer, time_unit text, requested_device text, requested_group boolean,
    requested_on_demand boolean, hot_seconds bigint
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
    columnar boolean;
    old_device text;
    device_att integer := 0;
    device_arg text := 'NULL::bigint[]';
    seconds_column boolean := hot_seconds IS NOT NULL;
    zone text := current_setting('TimeZone');
BEGIN
    IF source_table IS NULL OR time_column IS NULL OR time_column = '' THEN
        RAISE EXCEPTION 'a source table and an explicit time column are required'
            USING ERRCODE = '22023';
    END IF;
    IF num_nonnulls(hot_days, hot_seconds) <> 1
       OR hot_days NOT BETWEEN 0 AND 100000
       OR hot_seconds NOT BETWEEN 0 AND 8640000000
       OR block_seconds IS NULL OR block_seconds <= 0 THEN
        RAISE EXCEPTION 'expected one valid retention window and positive block_seconds'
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

    IF coltype = 'date'::regtype AND hot_seconds IS NOT NULL THEN
        IF hot_seconds % 86400 <> 0 THEN
            RAISE EXCEPTION 'date requires whole days' USING ERRCODE = '22023';
        END IF;
        hot_days := (hot_seconds / 86400)::integer;
        hot_seconds := NULL;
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
        seconds_column := seconds_column OR (to_jsonb(previous) ? 'hot_seconds');
        IF requested_on_demand IS NULL THEN
            requested_on_demand := (to_jsonb(previous)->>'on_demand_stats')::boolean;
        END IF;
        old_device := to_jsonb(previous)->>'device_column';
        IF requested_device IS NULL THEN
            requested_device := old_device;
            requested_group := (to_jsonb(previous)->>'group_by_device')::boolean;
        ELSIF old_device IS NOT NULL AND requested_device <> old_device THEN
            -- An old exact set must never be used with a different column.
            RAISE EXCEPTION 'device column is already bound to %', old_device
                USING ERRCODE='55000';
        END IF;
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
    END IF;
    columnar := sensor_compress._columnar_supported(to_regtype(target.row_type));
    IF requested_device IS NOT NULL THEN
        SELECT a.attnum INTO device_att
        FROM pg_attribute a JOIN pg_type t ON t.typrelid=a.attrelid
        WHERE t.oid=to_regtype(target.row_type) AND a.attnum>0 AND NOT a.attisdropped
          AND a.attname::text=requested_device
          AND a.atttypid IN ('int2'::regtype,'int4'::regtype,'int8'::regtype,
                             'text'::regtype,'varchar'::regtype);
        IF NOT columnar OR device_att IS NULL OR requested_device=time_column THEN
            RAISE EXCEPTION 'device index requires a separate integer, text or varchar column on a columnar archive'
                USING ERRCODE='22023';
        END IF;
        IF old_device IS NULL THEN
            -- NULL means unknown, including blocks which predate the binding.
            EXECUTE format('ALTER TABLE %s ADD COLUMN device_ids bigint[]',target.blocks);
            EXECUTE format('CREATE INDEX ON %s USING gin(device_ids)',target.blocks);
            EXECUTE format('CREATE INDEX ON %s(block_id) WHERE device_ids IS NULL',target.blocks);
        END IF;
        device_arg := 'b.device_ids';
    END IF;
    IF need_view OR columnar THEN
        -- Use the dense position in the frozen type, even after DROP COLUMN.
        SELECT attnum INTO STRICT time_att FROM pg_attribute
        WHERE attrelid=(SELECT typrelid FROM pg_type WHERE oid=to_regtype(target.row_type))
          AND attname::text=time_column AND NOT attisdropped;
        IF columnar THEN
            EXECUTE format($ddl$
                CREATE OR REPLACE VIEW %s AS
                SELECT * FROM ONLY %s
                UNION ALL
                SELECT r.* FROM %s b
                CROSS JOIN LATERAL sensor_compress._archive_rows(
                    b.payload, ARRAY[]::%s[], b.column_stats, b.row_count,
                    b.first_time, b.last_time, %s, NULL::bytea, false,
                    NULL::bigint[], %s, %s) AS r
            $ddl$, target.combined, source_table, target.blocks, target.row_type, time_att,
                   device_att, device_arg);
        ELSE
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
    END IF;

    -- Regclass constants in the view maintain dependencies through pg_dump.
    EXECUTE format($ddl$
        CREATE OR REPLACE VIEW %s AS
        SELECT %L::regclass AS source_table, %L::regclass AS blocks_table,
               %L::regclass AS all_rows, %L::text AS time_column,
               %L::integer AS hot_days, %L::integer AS block_seconds,
               %L::text AS time_unit, %L::text AS time_zone, %L::jsonb AS layout,
               %L::boolean AS columnar, %L::text AS device_column,
               %L::boolean AS group_by_device, %L::boolean AS on_demand_stats%s
    $ddl$, target.settings, source_table, target.blocks, target.combined,
           time_column, hot_days, block_seconds, time_unit, zone, target.layout, columnar,
           requested_device, requested_device IS NOT NULL AND coalesce(requested_group,false),
           coalesce(requested_on_demand,false),
           CASE WHEN seconds_column THEN format(', %L::bigint AS hot_seconds',hot_seconds)
                ELSE '' END);
END
$$;

-- Retain the OIDs and signatures of all older entry points.
CREATE OR REPLACE PROCEDURE sensor_compress._bind_archive(
    source_table regclass, time_column text, hot_days integer,
    block_seconds integer, time_unit text, requested_device text, requested_group boolean,
    requested_on_demand boolean
)
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    CALL sensor_compress._bind_archive(source_table,time_column,hot_days,
        block_seconds,time_unit,requested_device,requested_group,requested_on_demand,NULL);
END
$$;

CREATE PROCEDURE sensor_compress.configure_archive_seconds(
    source_table regclass, time_column text, hot_seconds bigint,
    block_seconds integer DEFAULT 3600, time_unit text DEFAULT NULL,
    on_demand_stats boolean DEFAULT NULL
)
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    CALL sensor_compress._bind_archive(source_table,time_column,NULL,
        block_seconds,time_unit,NULL,NULL,on_demand_stats,hot_seconds);
END
$$;

CREATE OR REPLACE PROCEDURE sensor_compress.configure_device_index(
    source_table regclass, device_column text, group_by_device boolean DEFAULT false
)
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    target record;
    cfg record;
BEGIN
    IF source_table IS NULL OR device_column IS NULL OR device_column='' OR group_by_device IS NULL THEN
        RAISE EXCEPTION 'a bound archive and a device column are required' USING ERRCODE='22023';
    END IF;
    EXECUTE format('LOCK TABLE ONLY %s IN SHARE UPDATE EXCLUSIVE MODE',source_table);
    SELECT * INTO target FROM sensor_compress._archive_target(source_table);
    EXECUTE format('SELECT * FROM %s',target.settings) INTO STRICT cfg;
    CALL sensor_compress._bind_archive(source_table,cfg.time_column,cfg.hot_days,
        cfg.block_seconds,cfg.time_unit,device_column,group_by_device,NULL,
        (to_jsonb(cfg)->>'hot_seconds')::bigint);
END
$$;

-- Keep the indexable predicate, time scale and cutoff identical for the
-- read-only backlog query and the writer. Neither path counts the full table.
CREATE FUNCTION sensor_compress._archive_window(source_table regclass)
RETURNS TABLE (
    blocks text, row_type text, blocks_table regclass, time_column text,
    block_seconds integer, columnar boolean, on_demand_stats boolean,
    device_column text, group_by_device boolean,
    bound_type regtype, cutoff text, units bigint, finite_sql text
)
LANGUAGE plpgsql STABLE STRICT SET search_path = pg_catalog, pg_temp
SET DateStyle = 'ISO, YMD' SET TimeZone = 'UTC'
AS $$
DECLARE
    target record;
    cfg record;
    seconds bigint;
    boundary timestamptz;
BEGIN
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

    seconds := (to_jsonb(cfg)->>'hot_seconds')::bigint;
    IF num_nonnulls(cfg.hot_days, seconds) <> 1 OR cfg.hot_days NOT BETWEEN 0 AND 100000
       OR seconds NOT BETWEEN 0 AND 8640000000
       OR (seconds IS NOT NULL AND bound_type = 'date'::regtype) THEN
        RAISE EXCEPTION 'invalid retention setting' USING ERRCODE = '22023';
    END IF;

    blocks := target.blocks;
    row_type := target.row_type;
    blocks_table := cfg.blocks_table;
    time_column := cfg.time_column;
    block_seconds := cfg.block_seconds;
    columnar := coalesce((to_jsonb(cfg)->>'columnar')::boolean, false);
    on_demand_stats := coalesce((to_jsonb(cfg)->>'on_demand_stats')::boolean, false);
    device_column := to_jsonb(cfg)->>'device_column';
    group_by_device := coalesce((to_jsonb(cfg)->>'group_by_device')::boolean, false);
    units := 1;
    finite_sql := '';
    boundary := statement_timestamp() -
        coalesce(seconds, cfg.hot_days::bigint * 86400) * interval '1 second';
    IF cfg.time_unit IS NOT NULL THEN
        units := CASE cfg.time_unit WHEN 's' THEN 1 WHEN 'ms' THEN 1000
                  WHEN 'us' THEN 1000000 WHEN 'ns' THEN 1000000000 END;
        IF units IS NULL OR bound_type NOT IN ('int4'::regtype,'int8'::regtype) THEN
            RAISE EXCEPTION 'invalid integer time unit' USING ERRCODE = '22023';
        END IF;
        -- Integer t < fractional cutoff iff t < ceil(cutoff), even before 1970.
        cutoff := ceil(extract(epoch FROM boundary) * units)::bigint::text;
        bound_type := 'bigint'::regtype;
    ELSE
        IF bound_type = 'date'::regtype THEN
            cutoff := ((statement_timestamp() AT TIME ZONE cfg.time_zone)::date - cfg.hot_days)::text;
        ELSIF bound_type = 'timestamp'::regtype THEN
            cutoff := (boundary AT TIME ZONE cfg.time_zone)::text;
        ELSIF bound_type = 'timestamptz'::regtype THEN
            cutoff := boundary::text;
        ELSE
            RAISE EXCEPTION 'missing time unit' USING ERRCODE = '22023';
        END IF;
        finite_sql := format('AND isfinite(s.%I)', cfg.time_column);
    END IF;
    RETURN NEXT;
END
$$;

CREATE FUNCTION sensor_compress.archive_backlog(source_table regclass)
RETURNS TABLE (cutoff text, oldest text, overdue_seconds numeric)
LANGUAGE plpgsql STABLE STRICT SET search_path = pg_catalog, pg_temp
SET DateStyle = 'ISO, YMD' SET TimeZone = 'UTC'
AS $$
DECLARE
    cfg record;
BEGIN
    SELECT * INTO STRICT cfg FROM sensor_compress._archive_window(source_table);
    cutoff := cfg.cutoff;
    EXECUTE format('SELECT s.%1$I::text FROM ONLY %2$s AS s
                    WHERE s.%1$I < $1::%3$s %4$s ORDER BY s.%1$I LIMIT 1',
                   cfg.time_column,source_table,cfg.bound_type,cfg.finite_sql)
        INTO oldest USING cutoff;
    IF oldest IS NOT NULL THEN
        overdue_seconds := CASE cfg.bound_type
            WHEN 'bigint'::regtype THEN (cutoff::numeric - oldest::numeric) / cfg.units
            WHEN 'date'::regtype THEN (cutoff::date - oldest::date)::numeric * 86400
            WHEN 'timestamp'::regtype THEN extract(epoch FROM cutoff::timestamp)
                                            - extract(epoch FROM oldest::timestamp)
            ELSE extract(epoch FROM cutoff::timestamptz) - extract(epoch FROM oldest::timestamptz)
        END;
    END IF;
    RETURN NEXT;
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
    cfg record;
    tick_sql text;
    stats boolean;
    columnar boolean;
    device text;
    grouping text := '';
    device_expr text := '';
    removed bigint;
    archived bigint;
BEGIN
    IF source_table IS NULL OR batch_size IS NULL OR batch_size NOT BETWEEN 1 AND 100000 THEN
        RAISE EXCEPTION 'expected a table and batch_size in 1..100000' USING ERRCODE = '22023';
    END IF;
    EXECUTE format('LOCK TABLE ONLY %s IN ROW EXCLUSIVE MODE', source_table);
    SELECT * INTO STRICT cfg FROM sensor_compress._archive_window(source_table);
    tick_sql := CASE WHEN cfg.bound_type = 'bigint'::regtype
                     THEN format('s.%I::bigint', cfg.time_column)
                     ELSE format('floor(extract(epoch FROM s.%I))::bigint', cfg.time_column) END;

    -- 1.3 archives remain writable until their owner opts in by reconfiguring.
    stats := NOT cfg.on_demand_stats
             AND EXISTS (SELECT FROM pg_attribute WHERE attrelid=cfg.blocks_table
                         AND attname='column_stats' AND atttypid='jsonb'::regtype
                         AND attnum>0 AND NOT attisdropped);

    -- Pre-1.5 bindings have no columnar setting and keep the old format.
    columnar := cfg.columnar
                AND current_setting('sensor_compress.enable_columnar_writes',true)::boolean IS NOT FALSE;

    device := cfg.device_column;
    IF device IS NOT NULL THEN
        device_expr := ', array_remove(array_agg(DISTINCT device_id ORDER BY device_id),NULL::bigint)';
        IF cfg.group_by_device THEN
            grouping := ', device_id';
        END IF;
    END IF;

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
            RETURNING ROW(s.*)::%9$s AS item, s.ctid AS pos, s.%2$I AS ts, %5$s AS tick%12$s
        ), measured AS (
            SELECT item, pos, ts%13$s,
                   CASE WHEN tick >= 0 THEN tick / $3
                        ELSE -1 - ((-1 - tick) / $3) END AS slot,
                   %10$s AS bytes
            FROM moved
        ), grouped AS (
            SELECT *, sum(bytes) OVER (PARTITION BY slot%14$s ORDER BY ts, pos) / 4194303 AS chunk
            FROM measured
        ), saved AS (
            INSERT INTO %6$s (block_seconds, slot, first_time, last_time, row_count, payload%7$s)
            SELECT $4, slot, min(ts), max(ts), count(*)::integer,
                   sensor_compress.%11$I(array_agg(item ORDER BY ts, pos))%8$s
            FROM grouped
            GROUP BY slot%14$s, chunk, (bytes > 4194303)
            RETURNING row_count
        )
        SELECT (SELECT count(*) FROM moved), coalesce(sum(row_count), 0) FROM saved
    $move$, source_table, cfg.time_column, cfg.bound_type, cfg.finite_sql, tick_sql, cfg.blocks,
           CASE WHEN stats THEN ', column_stats' ELSE '' END ||
               CASE WHEN device IS NULL THEN '' ELSE ', device_ids' END,
           CASE WHEN stats THEN ', sensor_compress._archive_stats(array_agg(item ORDER BY ts, pos))' ELSE '' END || device_expr,
           cfg.row_type,
           CASE WHEN columnar THEN 'sensor_compress._binary_size(item)'
                ELSE 'octet_length(convert_to(ARRAY[item]::text, ''UTF8'')) - 1' END,
           CASE WHEN columnar THEN '_verified_columns' ELSE '_archive_encode' END,
           CASE WHEN device IS NULL THEN '' ELSE format(', sensor_compress._archive_key(s.%I) AS device_id',device) END,
           CASE WHEN device IS NULL THEN '' ELSE ', device_id' END, grouping)
        INTO removed, archived USING batch_size, cfg.cutoff, cfg.block_seconds * cfg.units, cfg.block_seconds;
    IF archived <> removed THEN
        RAISE EXCEPTION 'archive count mismatch: % removed, % archived', removed, archived;
    END IF;
    RETURN archived;
END
$$;
