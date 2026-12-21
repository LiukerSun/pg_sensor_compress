\set ECHO none
\set ON_ERROR_STOP 1
BEGIN;
SET LOCAL client_min_messages=warning;
SET LOCAL plpgsql.check_asserts=on;
SET LOCAL max_parallel_workers_per_gather=0;
SET LOCAL plan_cache_mode=force_generic_plan;
CREATE EXTENSION sensor_compress VERSION '1.6';
LOAD 'sensor_compress';
CREATE TEMP TABLE d(ts int, device varchar(50), body text, value int);
INSERT INTO d SELECT i,CASE WHEN i<10 THEN '仪表甲' WHEN i<20 THEN '' WHEN i<30 THEN 'abc' END,
    CASE WHEN i%7<>0 THEN repeat('p',i)||i END,i%3 FROM generate_series(0,39)i;
CREATE TEMP TABLE reference AS TABLE d;
CALL sensor_compress.configure_archive('d','ts',0,10,'s');
DO $$ BEGIN ASSERT sensor_compress.compress_expired('d')=40; END $$;
ALTER EXTENSION sensor_compress UPDATE TO '1.6.1';
CALL sensor_compress.configure_device_index('d','device');
PREPARE pick(varchar) AS SELECT array_agg(ts ORDER BY ts) FROM d_all WHERE device=$1;
DO $$
DECLARE v text; got int[]; m jsonb;
BEGIN
    ASSERT sensor_compress._archive_key('a'::text)=-5808556873153909620;
    ASSERT sensor_compress._archive_key('a'::varchar)=sensor_compress._archive_key('a'::text);
    ASSERT sensor_compress._archive_key(-42)=-42;
    ASSERT (SELECT count(*) FROM d_all WHERE device='仪表甲')=10;
    ASSERT sensor_compress.backfill_device_index('d',2)=2;
    ASSERT (SELECT count(*) FROM d_all WHERE device='abc')=10;
    ASSERT sensor_compress.backfill_device_index('d')=2;
    ASSERT sensor_compress.backfill_device_index('d')=0;
    FOREACH v IN ARRAY ARRAY['仪表甲','abc','ABC','',NULL] LOOP
        EXECUTE format('EXECUTE pick(%L)',v) INTO got;
        ASSERT got IS NOT DISTINCT FROM (SELECT array_agg(ts ORDER BY ts) FROM reference WHERE device=v);
    END LOOP;
    PERFORM sensor_compress.archive_metrics(true);
    PERFORM body FROM d_all WHERE device IN ('仪表甲','abc',NULL);
    m:=sensor_compress.archive_metrics(true);
    ASSERT (m->>'blocks')::int=2,m::text;
    PERFORM body FROM d_all WHERE device='missing';
    ASSERT (sensor_compress.archive_metrics(true)->>'blocks')::int=0;
    ASSERT (SELECT count(*) FROM d_all WHERE device IS NULL)=10;
    ASSERT (SELECT count(*) FROM d_all WHERE device>='abc')=
           (SELECT count(*) FROM reference WHERE device>='abc');
    ASSERT (SELECT count(*) FROM d_all WHERE upper(device)='ABC')=10;
    -- An additional candidate, as from a fingerprint collision, cannot add rows.
    UPDATE d_sc_blocks SET device_ids=device_ids||ARRAY[sensor_compress._archive_key('abc'::text)];
    ASSERT (SELECT count(*) FROM d_all WHERE 'abc'=device)=10;
END $$;
DEALLOCATE pick;
CREATE TEMP TABLE letters(ts int, name text, body text);
INSERT INTO letters VALUES (1,'x','one'),(2,'二','two'),(3,NULL,NULL),(4,'x','x');
CALL sensor_compress.configure_archive('letters','ts',0,10,'s');
CALL sensor_compress.configure_device_index('letters','name',true);
DO $$ BEGIN
    ASSERT sensor_compress.compress_expired('letters')=4;
    ASSERT (SELECT count(*) FROM letters_sc_blocks)=3;
    ASSERT (SELECT array_agg(body ORDER BY ts) FROM letters_all WHERE name='x')=ARRAY['one','x'];
END $$;

-- On ICU installations, case-insensitive equality must bypass bytewise keys.
DO $$ BEGIN
    BEGIN
        CREATE COLLATION pg_temp.sc_ignore_case
            (provider=icu,locale='und-u-ks-level2',deterministic=false);
    EXCEPTION WHEN feature_not_supported THEN
        RETURN;
    END;
    CREATE TEMP TABLE folded(ts int, name text COLLATE pg_temp.sc_ignore_case);
    INSERT INTO folded VALUES (1,'a'),(2,'A'),(3,'b'),(4,'B');
    CALL sensor_compress.configure_archive('folded','ts',0,1,'s');
    CALL sensor_compress.configure_device_index('folded','name',true);
    ASSERT sensor_compress.compress_expired('folded')=4;
    ASSERT (SELECT array_agg(ts ORDER BY ts) FROM folded_all WHERE name='a')=ARRAY[1,2];
    ASSERT (SELECT array_agg(ts ORDER BY ts) FROM folded_all WHERE name IN ('a','b'))=ARRAY[1,2,3,4];
END $$;

-- Invalid directory fields with a *valid* CRC must not reach the decoder.
CREATE TYPE pg_temp.bad_row AS (ts int, device varchar(49), body text, value int);
DO $$
DECLARE payload1 bytea; broken bytea; position1 int;
BEGIN
    SELECT payload INTO payload1 FROM d_sc_blocks LIMIT 1;
    BEGIN
        PERFORM sensor_compress._archive_decode(payload1,ARRAY[]::bad_row[]);
        RAISE EXCEPTION 'type modifier mismatch accepted';
    EXCEPTION WHEN invalid_binary_representation THEN NULL;
    END;
    FOREACH position1 IN ARRAY ARRAY[13,25,29,77] LOOP
        broken:=overlay(payload1 placing int4send(2147483647) from position1 for 4);
        broken:=overlay(broken placing substring(int8send(crc32c(substring(broken from 9 for 72))) from 5)
                        from 5 for 4);
        BEGIN
            PERFORM sensor_compress._archive_decode(broken,ARRAY[]::d_sc_row[]);
            RAISE EXCEPTION 'out of range directory field accepted';
        EXCEPTION WHEN invalid_binary_representation THEN NULL;
        END;
    END LOOP;
END $$;

SET LOCAL sensor_compress.enable_archive_cache=on;
SET LOCAL sensor_compress.enable_archive_timing=on;
SET LOCAL sensor_compress.archive_cache_kb=8192;
DO $$
DECLARE m jsonb; a text[]; b text[];
BEGIN
    SELECT array_agg(body ORDER BY ts) INTO b FROM reference;
    FOR i IN 1..4 LOOP
        PERFORM sensor_compress.archive_metrics(true);
        SELECT array_agg(body ORDER BY ts) INTO a FROM d_all;
        ASSERT a IS NOT DISTINCT FROM b;
    END LOOP;
    m:=sensor_compress.archive_metrics(true);
    ASSERT (m->>'tuple_hit_rows')::int=40 AND (m->>'hits')::int=8,m::text;
    ASSERT (m->>'cache_bytes')::bigint<=8192*1024;
    ASSERT (m->>'cache_limit_bytes')::bigint=8192*1024
       AND (m->>'cache_peak_bytes')::bigint>=(m->>'cache_bytes')::bigint
       AND (m->>'tuple_cache_bytes')::bigint>0
       AND (m->>'cache_bytes')::bigint=(m->>'vector_cache_bytes')::bigint+
           (m->>'tuple_cache_bytes')::bigint,m::text;
    ASSERT (m->'timing_ns') ?& ARRAY['slice','lookup','compare','emit'];
    SELECT array_agg(body ORDER BY ts) INTO a FROM d_all WHERE ts>=3 AND ts<6;
    ASSERT a IS NOT DISTINCT FROM b[4:6];
    m:=sensor_compress.archive_metrics(true);
    ASSERT (m->>'tuple_hit_rows')::int=0 AND (m->>'tuple_subset_rows')::int=3,m::text;
    SELECT array_agg(body ORDER BY ts) INTO a FROM d_all WHERE ts IN (4,6,8);
    ASSERT a IS NOT DISTINCT FROM ARRAY[b[5],b[7],b[9]];
    ASSERT (sensor_compress.archive_metrics(true)->>'tuple_subset_rows')::int=3;
    SET LOCAL sensor_compress.enable_archive_tuple_cache=off;
    m:=sensor_compress.archive_metrics(true);
    ASSERT (m->>'tuple_cache_bytes')::int=0 AND (m->>'vector_cache_bytes')::int>0;
    PERFORM ts,body FROM d_all;
    ASSERT (sensor_compress.archive_metrics(true)->>'tuple_hit_rows')::int=0;
    SET LOCAL sensor_compress.enable_archive_tuple_cache=on;
    PERFORM ts,body FROM d_all;
    m:=sensor_compress.archive_metrics(true);
    ASSERT (m->>'tuple_cache_bytes')::int>0;
    PERFORM set_config('sensor_compress.archive_cache_kb',
        ceil((m->>'vector_cache_bytes')::numeric/1024)::text,true);
    m:=sensor_compress.archive_metrics(true);
    ASSERT (m->>'tuple_cache_bytes')::int=0 AND (m->>'vector_cache_bytes')::int>0;
    SET LOCAL sensor_compress.archive_cache_kb=8192;
END $$;
-- Reuse the large body column but change its sibling. A cached row is
-- valid only if the lifetime identity of *every* column matches.
SAVEPOINT sibling;
TRUNCATE d_sc_blocks RESTART IDENTITY;
INSERT INTO d SELECT ts+100,device,body,value FROM reference;
DO $$ BEGIN
    ASSERT sensor_compress.compress_expired('d')=40;
    FOR i IN 1..4 LOOP
        ASSERT NOT EXISTS(SELECT ts+100,body FROM reference EXCEPT ALL SELECT ts,body FROM d_all);
    END LOOP;
    ASSERT (sensor_compress.archive_metrics()->>'cache_bytes')::bigint<=8192*1024;
END $$;
ROLLBACK TO sibling;
SAVEPOINT reuse;
TRUNCATE d_sc_blocks RESTART IDENTITY;
INSERT INTO d SELECT ts,device,'changed-'||ts,value FROM reference;
DO $$ BEGIN
    ASSERT sensor_compress.compress_expired('d')=40;
    ASSERT (SELECT bool_and(body='changed-'||ts) FROM d_all);
END $$;
ROLLBACK TO reuse;
DO $$ BEGIN
    ASSERT NOT EXISTS(TABLE reference EXCEPT ALL TABLE d_all);
END $$;
DROP TABLE d CASCADE;
DROP TABLE IF EXISTS d_sc_blocks CASCADE;
DROP TYPE IF EXISTS d_sc_row CASCADE;
CREATE TEMP TABLE d(ts int, device text, body text, value int);
INSERT INTO d VALUES(1,'new','new data',9);
CALL sensor_compress.configure_archive('d','ts',0,10,'s');
DO $$ BEGIN
    ASSERT sensor_compress.compress_expired('d')=1;
    ASSERT (SELECT body FROM d_all)='new data';
    SET LOCAL sensor_compress.archive_cache_kb=0;
    ASSERT (sensor_compress.archive_metrics()->>'cache_bytes')::int=0;
END $$;
ROLLBACK;
\echo archive performance tests passed
