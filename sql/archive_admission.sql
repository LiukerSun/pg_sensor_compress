\set ECHO none
\set ON_ERROR_STOP 1
BEGIN;
SET LOCAL client_min_messages=warning;
SET LOCAL plpgsql.check_asserts=on;
SET LOCAL max_parallel_workers_per_gather=0;
CREATE EXTENSION sensor_compress VERSION '1.8.4';
LOAD 'sensor_compress';
CREATE TEMP TABLE streams(ts int, x bigint, t timestamp, tz timestamptz, rounded timestamp(2),
    blank int, f real, g double precision, small_value smallint);
INSERT INTO streams
    SELECT i,-1234567890123::bigint+i,
           CASE WHEN i=0 THEN '-infinity'::timestamp ELSE '2001-01-01'::timestamp+i*interval '1 microsecond' END,
           CASE WHEN i=1 THEN 'infinity'::timestamptz ELSE '1970-01-01 UTC'::timestamptz-i*interval '1 day' END,
           '2001-01-01'::timestamp+i*interval '1 ms',nullif(i%13,0),
           CASE WHEN i=0 THEN 'NaN'::real ELSE -i::real END,
           CASE WHEN i=2 THEN '-Infinity'::float8 ELSE i::float8 END,i-400
    FROM generate_series(0,831) i;
CREATE TEMP TABLE original AS SELECT record_send(s) AS bytes FROM streams s;
CALL sensor_compress.configure_archive('streams','ts',0,13,'s',true);
DO $$ BEGIN ASSERT sensor_compress.compress_expired('streams')=832; END $$;
ALTER EXTENSION sensor_compress UPDATE TO '1.8.5';
DO $$ DECLARE m jsonb; BEGIN
    ASSERT current_setting('sensor_compress.enable_archive_cache')='off';
    ASSERT current_setting('sensor_compress.enable_archive_cache_admission')='on';
    PERFORM sensor_compress.archive_metrics(true);
    PERFORM * FROM streams_all;
    m:=sensor_compress.archive_metrics(true);
    ASSERT (m->>'blocks')::int=64 AND (m->>'cache_copy_bytes')::int=0;
    FOR i IN 1..9 LOOP
        ASSERT (m->'columns'->i::text->>'dense')::int=
            CASE WHEN i IN (5,6) THEN 0 ELSE 832 END,m::text;
    END LOOP;
    ASSERT NOT EXISTS(TABLE original EXCEPT ALL SELECT record_send(s) FROM streams_all s);
    ASSERT NOT EXISTS(SELECT record_send(s) FROM streams_all s EXCEPT ALL TABLE original);
END $$;

-- Valid frame and directory checksums cannot make an out-of-range timestamp valid.
CREATE TYPE pg_temp.invalid_ts AS (t timestamp);
DO $$ DECLARE packed bytea; directory bytea; payload bytea; BEGIN
    packed:=overlay(sensor_compress.compress_bytes(decode('01','hex') ||
         int8send(9223372036854775806)) placing 'SCV1'::bytea from 1);
    directory:=int4send(1)||int4send(1)||int4send(9)||int4send(-1)||int4send(9)||int4send(length(packed));
    payload:='SCC1'::bytea||substring(int8send(crc32c(directory)) from 5)||directory||packed;
    BEGIN
        PERFORM sensor_compress._archive_decode(payload,ARRAY[]::invalid_ts[]);
        RAISE EXCEPTION 'invalid timestamp accepted';
    EXCEPTION WHEN invalid_binary_representation THEN NULL;
    END;
END $$;

SET LOCAL sensor_compress.enable_archive_cache=on;
SET LOCAL sensor_compress.enable_archive_tuple_cache=off;
SET LOCAL sensor_compress.archive_cache_kb=12;
DO $$ DECLARE m jsonb; ordinary jsonb; expected bigint; got numeric; reused int:=0; BEGIN
    SELECT sum(-1234567890123::bigint+i) INTO expected FROM generate_series(0,831) i;
    SET LOCAL sensor_compress.enable_archive_cache_admission=off;
    PERFORM sensor_compress.archive_metrics(true);
    FOR i IN 1..3 LOOP
        SELECT sum(x+0) INTO got FROM streams_all;
        ASSERT got=expected;
    END LOOP;
    ordinary:=sensor_compress.archive_metrics(true);
    ASSERT (ordinary->>'evictions')::int>0 AND (ordinary->>'admission_skips')::int=0;
    ASSERT (ordinary->>'cache_copy_bytes')::int>0;
    PERFORM sensor_compress.archive_cache_clear();
    SET LOCAL sensor_compress.enable_archive_cache_admission=on;
    PERFORM sensor_compress.archive_metrics(true);
    FOR i IN 1..3 LOOP
        SELECT sum(x+0) INTO got FROM streams_all;
        ASSERT got=expected;
    END LOOP;
    m:=sensor_compress.archive_metrics(true);
    ASSERT (m->>'admission_skips')::int>0 AND (m->>'admission_probes')::int>0,m::text;
    ASSERT (m->>'cache_copy_bytes')::int + (m->>'skipped_copy_bytes')::int
        <= (ordinary->>'cache_copy_bytes')::int;
    ASSERT (m->>'cache_copy_bytes')::int < (ordinary->>'cache_copy_bytes')::int;
    ASSERT (m->>'evictions')::int < (ordinary->>'evictions')::int;
    ASSERT (m->>'cache_peak_bytes')::int<=12288;
    -- A tight working set can displace the scan. Resetting counters must not
    -- reset the admission history or inhibit exact hits on the retained data.
    FOR i IN 1..5 LOOP
        SELECT sum(ts+0) INTO got FROM streams_all WHERE ts<13;
        ASSERT got=78;
        m:=sensor_compress.archive_metrics(true);
        reused:=reused+(m->>'admission_reuses')::int;
    END LOOP;
    ASSERT reused>0;
    ASSERT (m->>'hits')::int>0 AND (m->>'misses')::int=0,m::text;
    SET LOCAL sensor_compress.archive_cache_kb=1024;
    PERFORM x FROM streams_all;
    PERFORM sensor_compress.archive_metrics(true);
    PERFORM x FROM streams_all;
    m:=sensor_compress.archive_metrics(true);
    ASSERT (m->>'hits')::int=64 AND (m->>'cache_copy_bytes')::int=0,m::text;
    ASSERT sensor_compress.archive_cache_clear()>0;
    ASSERT (sensor_compress.archive_metrics(true)->>'cache_bytes')::int=0;
    -- The predicate decodes an entire block. Its single matching value of
    -- x must never be admitted as if it contained all thirteen rows.
    FOR i IN 1..2 LOOP
        SELECT x INTO STRICT got FROM streams_all WHERE ts=0;
        ASSERT got=-1234567890123;
        m:=sensor_compress.archive_metrics(true);
        ASSERT (m->>'entries')::int=1 AND (m->>'hits')::int=i-1,m::text;
        ASSERT (m#>>'{columns,2,restored}')::int=1 AND (m#>>'{columns,2,dense}')::int=0;
        ASSERT (m->>'admission_skips')::int=0 AND (m->>'cache_admissions')::int=2-i;
    END LOOP;
    PERFORM sensor_compress.archive_cache_clear();
    PERFORM sensor_compress.archive_metrics(true);
    PERFORM x FROM streams_all;
    m:=sensor_compress.archive_metrics(true);
    ASSERT (m->>'hits')::int=0 AND (m->>'cache_admissions')::int=64;
    SET LOCAL sensor_compress.enable_archive_cache=off;
    ASSERT (sensor_compress.archive_metrics()->>'cache_bytes')::int=0;
END $$;
ROLLBACK;
\echo archive admission and dense decoding checks passed
