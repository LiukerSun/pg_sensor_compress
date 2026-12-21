\set ECHO none
\set ON_ERROR_STOP 1
BEGIN;
SET LOCAL client_min_messages = warning;
SET LOCAL plpgsql.check_asserts = on;
SET LOCAL plan_cache_mode = force_generic_plan;
SET LOCAL max_parallel_workers_per_gather = 0;
SET LOCAL TimeZone = 'UTC';
CREATE EXTENSION sensor_compress VERSION '1.6.1';
LOAD 'sensor_compress';
CREATE TEMP TABLE events (
    removed int, ts bigint, device text, v int, small smallint, big bigint,
    amount numeric(20,3), f real, x double precision, unused text
);
ALTER TABLE events DROP COLUMN removed;
CALL sensor_compress.configure_archive('events','ts',0,10,'s');
CREATE TEMP TABLE reference (LIKE events);
INSERT INTO events VALUES
    (0,'a',1,2,9007199254740993,2.001,0.25,3,'a'),
    (2,'b',NULL,4,9007199254740995,1.002,NULL,5,'b');
INSERT INTO reference TABLE events;
DO $$ BEGIN ASSERT sensor_compress.compress_expired('events') = 2; END $$;
CREATE TEMP TABLE original AS TABLE events_sc_blocks;
ALTER EXTENSION sensor_compress UPDATE TO '1.7.0';

-- Old bindings remain writable without reconfiguration. A call that only
-- changes retention, or adds a device index, preserves an explicit choice.
INSERT INTO events VALUES (8,'a',50,3,1,7.125,0.5,8,'c');
INSERT INTO reference TABLE events;
DO $$ BEGIN
    ASSERT sensor_compress.compress_expired('events') = 1;
    ASSERT (SELECT bool_and(column_stats IS NOT NULL) FROM events_sc_blocks);
    BEGIN
        CALL sensor_compress.configure_archive('events','ts',0,10,'s',NULL);
        RAISE EXCEPTION 'accepted NULL policy';
    EXCEPTION WHEN invalid_parameter_value THEN NULL;
    END;
END $$;
CALL sensor_compress.configure_archive('events','ts',0,10,'s',on_demand_stats => true);
CALL sensor_compress.configure_archive('events','ts',1,10,'s');
CALL sensor_compress.configure_device_index('events','device');
INSERT INTO events VALUES
    (10,'a',2,1,42,NULL,1,1,'d'),
    (11,'a',4,3,NULL,4.125,NULL,7,'e'),
    (11,'a',4,3,NULL,4.125,NULL,7,'e'),
    (15,'b',1000,-2,-42,5.003,2,NULL,'f'),
    (20,'b',NULL,NULL,NULL,NULL,NULL,NULL,'g'),
    (21,'a',NULL,NULL,NULL,NULL,NULL,NULL,'h');
INSERT INTO reference TABLE events;
DO $$ BEGIN
    ASSERT (SELECT on_demand_stats AND device_column='device' FROM events_sc_config);
    ASSERT sensor_compress.compress_expired('events') = 6;
    ASSERT (SELECT count(*) FROM events_sc_blocks
            WHERE column_stats IS NULL AND device_ids IS NOT NULL) = 2;
    ASSERT NOT EXISTS (SELECT block_id,payload,column_stats FROM original
                       EXCEPT SELECT block_id,payload,column_stats FROM events_sc_blocks);
END $$;
CALL sensor_compress.configure_archive('events','ts',0,10,'s',false);
INSERT INTO events VALUES
    (30,'a',100,5,55,6.030,6.25,6,'i'),
    (33,'c',10,6,10,2.001,8.5,2,'j'),
    (NULL,'hot',9,1,1,1.001,8.25,NULL,'k');
INSERT INTO reference TABLE events;
DO $$ BEGIN
    ASSERT sensor_compress.compress_expired('events') = 2;
    ASSERT (SELECT NOT on_demand_stats AND device_column='device' FROM events_sc_config);
    ASSERT (SELECT count(*) FROM events_sc_blocks WHERE column_stats IS NULL) = 2;
    ASSERT (SELECT column_stats ? 'v' FROM events_sc_blocks WHERE first_time=30);
END $$;
-- A single missing field must not make a block disappear.
UPDATE events_sc_blocks SET column_stats=column_stats-'v' WHERE first_time=8;
ALTER EXTENSION sensor_compress UPDATE TO '1.8.1';
DO $$ DECLARE total bigint; m jsonb; BEGIN
    PERFORM sensor_compress.archive_metrics(true);
    SELECT sum(v) INTO total FROM events_all;
    ASSERT total = (SELECT sum(v) FROM reference);
    m:=sensor_compress.archive_metrics(true);
    ASSERT (m->>'emitted_rows')::int=7 AND (m->>'emitted_fields')::int=63,m::text;
END $$;
ALTER EXTENSION sensor_compress UPDATE TO '1.8.2';
ALTER EXTENSION sensor_compress UPDATE TO '1.8.3';
-- Only two shared slots, even for a long projection. Mix hot rows,
-- precomputed blocks, missing statistics, and multiple result types.
DO $$ DECLARE got record; want record; m jsonb; stmt text; BEGIN
    SELECT 'SELECT sum(small),sum(-100 + small),sum(small + 3000000000),' ||
           string_agg(format('sum(small + %s)', i), ',') || ' FROM ' INTO stmt
        FROM generate_series(1,89) i;
    EXECUTE stmt || 'reference' INTO want;
    PERFORM sensor_compress.archive_metrics(true);
    EXECUTE stmt || 'events_all' INTO got;
    ASSERT got IS NOT DISTINCT FROM want;
    m:=sensor_compress.archive_metrics(true);
    ASSERT (m->>'placeholders')::int=3 AND (m->>'summarized_rows')::int=6 AND
           (m->>'emitted_fields')::int=4,m::text;
    SET LOCAL sensor_compress.enable_archive_stats=off;
    EXECUTE stmt || 'events_all' INTO got;
    ASSERT got IS NOT DISTINCT FROM want;
    m:=sensor_compress.archive_metrics(true);
    ASSERT (m->>'summarized_rows')::int=0,m::text;
    SET LOCAL sensor_compress.enable_archive_stats=on;
END $$;
-- Upgrade existing views in place. Only three blocks need v, including
-- one with incomplete metadata and one with entirely NULL values.
DO $$ DECLARE got record; want record; m jsonb; BEGIN
    PERFORM sensor_compress.archive_metrics(true);
    SELECT count(*),sum(v),avg(v),count(v) INTO got FROM events_all;
    SELECT count(*),sum(v),avg(v),count(v) INTO want FROM reference;
    ASSERT got IS NOT DISTINCT FROM want;
    m:=sensor_compress.archive_metrics(true);
    ASSERT (m->>'placeholders')::int=2 AND (m->>'summarized_rows')::int=7 AND
           (m->>'emitted_rows')::int=3 AND (m->>'emitted_fields')::int=6,m::text;
    SELECT count(*),sum(v),avg(v),count(v),min(v),max(v) INTO got FROM events_all;
    SELECT count(*),sum(v),avg(v),count(v),min(v),max(v) INTO want FROM reference;
    ASSERT got IS NOT DISTINCT FROM want;
    m:=sensor_compress.archive_metrics(true);
    ASSERT (m->>'projected_blocks')::int=5 AND (m->>'placeholders')::int=2 AND
           (m->>'emitted_rows')::int=7 AND (m->>'emitted_fields')::int=7 AND
           (m#>>'{columns,3,decoded}')::int=3,m::text;
    SET LOCAL sensor_compress.enable_archive_projection=off;
    EXECUTE 'SELECT count(*),sum(v),avg(v),count(v),min(v),max(v) FROM events_all' INTO got;
    ASSERT got IS NOT DISTINCT FROM want;
    m:=sensor_compress.archive_metrics(true);
    ASSERT (m->>'projected_blocks')::int=0 AND (m->>'emitted_fields')::int=63,m::text;
    SET LOCAL sensor_compress.enable_archive_projection=on;
END $$;
DO $$
DECLARE
    lo bigint;
    hi bigint;
    got record;
    want record;
    m jsonb;
    plan json;
    n bigint;
BEGIN
    PERFORM sensor_compress.archive_metrics(true);
    SELECT count(*),count(ts),count(v),min(ts),max(ts),min(v),max(v),sum(v),avg(v)
        INTO got FROM events_all;
    SELECT count(*),count(ts),count(v),min(ts),max(ts),min(v),max(v),sum(v),avg(v)
        INTO want FROM reference;
    ASSERT got IS NOT DISTINCT FROM want;
    m := sensor_compress.archive_metrics(true);
    ASSERT (m->>'blocks')::int=5 AND (m->>'placeholders')::int=2, m::text;
    ASSERT (m->>'emitted_fields')::int=14, m::text;
    ASSERT (m->'columns' ?& ARRAY['1','3']) AND NOT (m->'columns' ?| ARRAY['2','4','5','6','7','8','9']), m::text;
    SELECT count(*) INTO n FROM events_all;
    ASSERT n=12;
    ASSERT (sensor_compress.archive_metrics(true)->>'placeholders')::int=5;
    FOREACH lo IN ARRAY ARRAY[-1,1,8,10,11,12,20,30,35,NULL] LOOP
        FOREACH hi IN ARRAY ARRAY[0,2,9,11,12,17,23,31,34,NULL] LOOP
            SELECT count(*),count(ts),min(ts),max(ts),count(v),sum(v),avg(v),min(v),max(v),
                   sum(small),avg(small),sum(big),avg(big),sum(amount),avg(amount),min(f),max(x),avg(f),avg(x)
              INTO got FROM events_all WHERE ts>=lo AND ts<hi;
            SELECT count(*),count(ts),min(ts),max(ts),count(v),sum(v),avg(v),min(v),max(v),
                   sum(small),avg(small),sum(big),avg(big),sum(amount),avg(amount),min(f),max(x),avg(f),avg(x)
              INTO want FROM reference WHERE ts>=lo AND ts<hi;
            ASSERT got IS NOT DISTINCT FROM want, format('bounds %s .. %s',lo,hi);
        END LOOP;
    END LOOP;
    EXECUTE 'EXPLAIN (ANALYZE, VERBOSE, COSTS OFF, FORMAT JSON)
             SELECT avg(v) FROM events_all' INTO plan;
    ASSERT plan::text LIKE '%_archive_integer_totals%' AND plan::text LIKE '%__sc_partial_%';
    EXECUTE 'EXPLAIN (ANALYZE, VERBOSE, COSTS OFF, FORMAT JSON)
             SELECT avg(v) FROM events_all WHERE ts>1' INTO plan;
    ASSERT plan::text LIKE '%__sc_block_%' AND plan::text LIKE '%__sc_partial_%';
    ASSERT plan::text LIKE '%_archive_aggregate_rows%';
    -- Grouping, DISTINCT and FILTER retain the regular row path.
    SELECT count(DISTINCT device) INTO n FROM events_all;
    ASSERT n=4;
    ASSERT NOT EXISTS (
        SELECT device, sum(v) FILTER (WHERE ts>1) FROM events_all GROUP BY device
        EXCEPT ALL SELECT device, sum(v) FILTER (WHERE ts>1) FROM reference GROUP BY device);
END $$;

-- Header-only aggregates and metadata-covered blocks never need payloads.
SAVEPOINT poison;
UPDATE events_sc_blocks SET payload=''::bytea WHERE first_time=0;
DO $$ DECLARE total bigint; BEGIN
    SELECT sum(v) INTO total FROM events_all;
    ASSERT total = (SELECT sum(v) FROM reference);
    BEGIN
        PERFORM sum(v) FROM events_all WHERE ts>0;
        RAISE EXCEPTION 'partial block failed to read its payload';
    EXCEPTION WHEN invalid_binary_representation THEN NULL;
    END;
END $$;
ROLLBACK TO poison;

-- An old SCB1 payload can coexist with missing statistics. An explicit
-- backfill remains possible without touching the original block payload.
DO $$ DECLARE mean numeric; total bigint; BEGIN
    ASSERT sensor_compress.repack_archive('events',100,false)=5;
    SELECT avg(v) INTO mean FROM events_all WHERE ts>1 AND ts<=32;
    ASSERT mean = (SELECT avg(v) FROM reference WHERE ts>1 AND ts<=32);
    ASSERT sensor_compress.backfill_archive_stats('events')=2;
    ASSERT sensor_compress.backfill_archive_stats('events')=0;
    SELECT sum(v) INTO total FROM events_all;
    ASSERT total = (SELECT sum(v) FROM reference);
END $$;

-- Repeated aggregates share one transition per input column. Exercise
-- both directions of bigint overflow, cancellation, all-NULLs and hot rows.
CREATE TEMP TABLE readings(a smallint, label text, x bigint, ts int, b int, empty_col bigint);
INSERT INTO readings VALUES
    (1,'a',9223372036854775807,0,2147483647,NULL),
    (1,'b',9223372036854775807,1,2147483647,NULL),
    (2,'c',-9223372036854775808,2,NULL,NULL),
    (3,'d',-9223372036854775808,3,-1,NULL),
    (NULL,'e',-9223372036854775808,4,NULL,NULL),
    (5,'f',-9223372036854775808,5,-1,NULL),
    (6,'g',NULL,10,0,NULL);
CREATE TEMP TABLE reading_ref AS TABLE readings;
CALL sensor_compress.configure_archive('readings','ts',0,10,'s',true);
DO $$ BEGIN ASSERT sensor_compress.compress_expired('readings')=7; END $$;
INSERT INTO readings VALUES (1,'hot',42,NULL,1,NULL);
INSERT INTO reading_ref TABLE readings;
DO $$ DECLARE got record; want record; m jsonb; BEGIN
    SELECT sum(b),count(*),avg(a),sum(x),avg(x),count(x),sum(a),avg(b),
           sum(empty_col),count(empty_col),avg(empty_col) INTO want FROM reading_ref;
    SET LOCAL sensor_compress.enable_archive_cache=on;
    FOR i IN 1..3 LOOP
        PERFORM sensor_compress.archive_metrics(true);
        SELECT sum(b),count(*),avg(a),sum(x),avg(x),count(x),sum(a),avg(b),
               sum(empty_col),count(empty_col),avg(empty_col) INTO got FROM readings_all;
        ASSERT got IS NOT DISTINCT FROM want;
        m:=sensor_compress.archive_metrics(true);
        ASSERT (m->>'summarized_rows')::int=7 AND (m->>'emitted_rows')::int=2
           AND (m->>'emitted_fields')::int=16 AND (i=1 OR (m->>'hits')::int=8),m::text;
    END LOOP;
    SET LOCAL sensor_compress.enable_archive_cache=off;
    SELECT sum(x),count(*),avg(b),max(ts) INTO got FROM readings_all WHERE ts>0 AND ts<10;
    SELECT sum(x),count(*),avg(b),max(ts) INTO want FROM reading_ref WHERE ts>0 AND ts<10;
    ASSERT got IS NOT DISTINCT FROM want;
    m:=sensor_compress.archive_metrics(true);
    ASSERT (m->>'summarized_rows')::int=0 AND (m->>'emitted_fields')::int=18,m::text;
    -- Raw readers can be called directly. Check their output descriptor
    -- even on a covered block, before writing a placeholder.
    BEGIN
        PERFORM * FROM readings_sc_blocks, LATERAL sensor_compress._archive_integer_totals(
            payload,ARRAY[]::readings_sc_row[],row_count,decode('000001000000','hex'),true)
            r(n int,s bigint);
        RAISE EXCEPTION 'invalid total type accepted';
    EXCEPTION WHEN invalid_binary_representation THEN NULL;
    END;
    BEGIN
        PERFORM * FROM readings_sc_blocks, LATERAL sensor_compress._archive_integer_totals(
            payload,ARRAY[]::readings_sc_row[],row_count,decode('000100000000','hex'),false)
            r(n int,s numeric);
        RAISE EXCEPTION 'noninteger input accepted';
    EXCEPTION WHEN invalid_binary_representation THEN NULL;
    END;
END $$;
SET LOCAL sensor_compress.enable_columnar_writes=off;
INSERT INTO readings VALUES(7,'legacy',9223372036854775807,20,42,NULL);
INSERT INTO reading_ref VALUES(7,'legacy',9223372036854775807,20,42,NULL);
DO $$ DECLARE got record; want record; m jsonb; BEGIN
    ASSERT sensor_compress.compress_expired('readings')=1;
    PERFORM sensor_compress.archive_metrics(true);
    SELECT sum(b),count(*),avg(a),sum(x),avg(x),count(x),sum(empty_col) INTO got FROM readings_all;
    SELECT sum(b),count(*),avg(a),sum(x),avg(x),count(x),sum(empty_col) INTO want FROM reading_ref;
    ASSERT got IS NOT DISTINCT FROM want;
    m:=sensor_compress.archive_metrics(true);
    ASSERT (m->>'legacy')::int=1 AND (m->>'summarized_rows')::int=8,m::text;
    SELECT sum(4 + a), sum(a), sum(a + 2147450880), sum(a + -2147450880)
        INTO got FROM readings_all;
    SELECT sum(4 + a), sum(a), sum(a + 2147450880), sum(a + -2147450880)
        INTO want FROM reading_ref;
    ASSERT got IS NOT DISTINCT FROM want;
    m:=sensor_compress.archive_metrics(true);
    ASSERT (m->>'legacy')::int=1 AND (m->>'summarized_rows')::int=8,m::text;
    SELECT sum(b + 3000000000), sum(3000000000 + b), sum(b) INTO got FROM readings_all;
    SELECT sum(b + 3000000000), sum(3000000000 + b), sum(b) INTO want FROM reading_ref;
    ASSERT got IS NOT DISTINCT FROM want;
    -- A single unprovable addition or a filtered SUM must keep the entire
    -- original target list. In particular, overflow precedes aggregation.
    BEGIN
        PERFORM sum(a+1),sum(b+1) FROM readings_all;
        RAISE EXCEPTION 'missed int4 overflow';
    EXCEPTION WHEN numeric_value_out_of_range THEN NULL;
    END;
    BEGIN
        PERFORM sum(a+1),sum(a+2147483647) FROM readings_all;
        RAISE EXCEPTION 'missed int2 + int4 overflow';
    EXCEPTION WHEN numeric_value_out_of_range THEN NULL;
    END;
    SELECT sum(a+1),sum(a+1) FILTER (WHERE a=1),sum(DISTINCT a+2)
        INTO got FROM readings_all;
    SELECT sum(a+1),sum(a+1) FILTER (WHERE a=1),sum(DISTINCT a+2)
        INTO want FROM reading_ref;
    ASSERT got IS NOT DISTINCT FROM want;
    DELETE FROM readings;
    DELETE FROM readings_sc_blocks;
    SELECT sum(x),count(*),count(x),avg(b) INTO got FROM readings_all;
    ASSERT got IS NOT DISTINCT FROM ROW(NULL::numeric,0::bigint,0::bigint,NULL::numeric);
    SELECT sum(a+2),sum(3000000000+a) INTO got FROM readings_all;
    ASSERT got IS NOT DISTINCT FROM ROW(NULL::bigint,NULL::numeric);
    INSERT INTO readings(ts) VALUES (NULL),(3);
    ASSERT sensor_compress.compress_expired('readings')=1;
    SELECT sum(a+2),sum(3000000000+a) INTO got FROM readings_all;
    ASSERT got IS NOT DISTINCT FROM ROW(NULL::bigint,NULL::numeric);
END $$;
SET LOCAL sensor_compress.enable_columnar_writes=on;

-- Fresh bindings, legacy untyped parameters and a spilling per-block scan.
CREATE TEMP TABLE samples(ts timestamptz, reading int, label text);
CALL sensor_compress.configure_archive('samples','ts',0,'3600');
DO $$ BEGIN ASSERT (SELECT NOT on_demand_stats FROM samples_sc_config); END $$;
CALL sensor_compress.configure_archive('samples','ts',0,3600,NULL,true);
INSERT INTO samples SELECT timestamptz '2001-01-01' + i * interval '1 second',i,md5(i::text)
    FROM generate_series(1,5000) i;
SET LOCAL work_mem='64kB';
DO $$ DECLARE mean numeric; BEGIN
    ASSERT sensor_compress.compress_expired('samples')=5000;
    ASSERT (SELECT bool_and(column_stats IS NULL) FROM samples_sc_blocks);
    SELECT avg(reading) INTO mean FROM samples_all
            WHERE ts>'2001-01-01 00:00:02+00' AND ts<='2001-01-01 01:00:04+00';
    ASSERT mean=1803.5;
    SET LOCAL sensor_compress.enable_archive_stats=off;
    EXECUTE 'SELECT avg(reading) FROM samples_all' INTO STRICT mean;
    ASSERT mean=2500.5;
END $$;
-- Mix many small blocks on a regular table. PostgreSQL may choose parallel
-- block scans, or run entirely in the leader if no workers are available.
SET LOCAL sensor_compress.enable_archive_stats=on;
SET LOCAL min_parallel_table_scan_size=0;
SET LOCAL parallel_setup_cost=0;
SET LOCAL parallel_tuple_cost=0;
SET LOCAL max_parallel_workers_per_gather=2;
CREATE TABLE sc_agg_many(ts bigint, v numeric, x int, note text);
INSERT INTO sc_agg_many
    SELECT i,CASE WHEN i%11<>1 THEN i*0.333 END,i%13,md5(i::text)
    FROM generate_series(1,2048) i;
CREATE TEMP TABLE many_reference AS TABLE sc_agg_many;
CALL sensor_compress.configure_archive('sc_agg_many','ts',0,8,'s',true);
DO $$ BEGIN ASSERT sensor_compress.compress_expired('sc_agg_many',1024)=1024; END $$;
CALL sensor_compress.configure_archive('sc_agg_many','ts',0,8,'s',false);
DO $$ BEGIN ASSERT sensor_compress.compress_expired('sc_agg_many',1024)=1024; END $$;
ALTER TABLE sc_agg_many_sc_blocks SET (parallel_workers=2);
ANALYZE sc_agg_many_sc_blocks;
ANALYZE sc_agg_many;
DO $$ DECLARE got record; want record; BEGIN
    SELECT count(*),min(ts),max(x),sum(v),avg(v) INTO want
        FROM many_reference WHERE ts>=3 AND ts<2046;
    SELECT count(*),min(ts),max(x),sum(v),avg(v) INTO got
        FROM sc_agg_many_all WHERE ts>=3 AND ts<2046;
    ASSERT got IS NOT DISTINCT FROM want;
    SET LOCAL max_parallel_workers_per_gather=0;
    SELECT count(*),min(ts),max(x),sum(v),avg(v) INTO got
        FROM sc_agg_many_all WHERE ts>=3 AND ts<2046;
    ASSERT got IS NOT DISTINCT FROM want;
END $$;
ROLLBACK;
\echo archive on-demand statistics tests passed
