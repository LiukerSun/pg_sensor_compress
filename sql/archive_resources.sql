\set ECHO none
\set ON_ERROR_STOP 1
BEGIN;
SET LOCAL client_min_messages=warning;
SET LOCAL plpgsql.check_asserts=on;
CREATE EXTENSION sensor_compress VERSION '1.8.3';
LOAD 'sensor_compress';
CREATE TABLE resource_readings(ts timestamp, device integer, v integer, detail text);
INSERT INTO resource_readings
    SELECT timestamp '2020-01-01' + i * interval '1 day',d,i%29,
           CASE WHEN i=0 THEN repeat('大',8192) ELSE md5(i::text) END
    FROM generate_series(0,365) i CROSS JOIN generate_series(1,3) d;
CREATE TEMP TABLE resource_reference AS TABLE resource_readings;
CALL sensor_compress.configure_archive('resource_readings','ts',0,86400);
SET LOCAL sensor_compress.enable_columnar_writes=off;
DO $$ BEGIN ASSERT sensor_compress.compress_expired('resource_readings',6)=6; END $$;
SET LOCAL sensor_compress.enable_columnar_writes=on;
DO $$ BEGIN ASSERT sensor_compress.compress_expired('resource_readings',2000)=1092; END $$;
ALTER EXTENSION sensor_compress UPDATE TO '1.8.4';
INSERT INTO resource_readings VALUES(NULL,1,7,'hot');
INSERT INTO resource_reference VALUES(NULL,1,7,'hot');
ANALYZE resource_readings_sc_blocks;
SET LOCAL parallel_setup_cost=0;
SET LOCAL parallel_tuple_cost=0;
SET LOCAL min_parallel_table_scan_size='1GB';
SET LOCAL max_parallel_workers_per_gather=4;
DO $$ DECLARE stmt text; row record; want text[]; got text[]; cap integer; BEGIN
    FOREACH stmt IN ARRAY ARRAY[
        $q$SELECT date_trunc('month',ts),count(*),avg(v) FROM %s
           WHERE device=2 AND ts>='2020-01-01' AND ts<'2021-01-01' GROUP BY 1 ORDER BY 1$q$,
        $q$SELECT device,min(v),max(v),sum(v) FROM %s
           WHERE device IN (1,3) GROUP BY 1 ORDER BY 1$q$,
        $q$SELECT device,date_trunc('day',ts),count(*),sum(v) FROM %s
           GROUP BY 1,2 ORDER BY 1,2$q$,
        $q$SELECT regexp_replace(detail,'[0-9]','x'),count(*) FROM %s
           GROUP BY 1 ORDER BY 1$q$] LOOP
        want:=NULL;
        FOR row IN EXECUTE format(stmt,'resource_reference') LOOP
            want:=array_append(want,row::text);
        END LOOP;
        FOREACH cap IN ARRAY ARRAY[0,1,2,4] LOOP
            PERFORM set_config('sensor_compress.archive_parallel_max_workers',cap::text,true);
            got:=NULL;
            FOR row IN EXECUTE format(stmt,'resource_readings_all') LOOP
                got:=array_append(got,row::text);
            END LOOP;
            ASSERT got IS NOT DISTINCT FROM want,stmt;
        END LOOP;
    END LOOP;
END $$;
-- Roll back only the current batch. Earlier progress is independently resumable.
SET LOCAL max_parallel_workers_per_gather=0;
DO $$ BEGIN ASSERT sensor_compress.repack_archive('resource_readings',1)=1; END $$;
SAVEPOINT interrupted;
DO $$ BEGIN ASSERT sensor_compress.repack_archive('resource_readings',1)=1; END $$;
ROLLBACK TO interrupted;
DO $$ DECLARE m jsonb; BEGIN
    ASSERT sensor_compress.repack_archive('resource_readings',1)=1;
    ASSERT sensor_compress.repack_archive('resource_readings',1)=0;
    ASSERT NOT EXISTS(TABLE resource_reference EXCEPT ALL TABLE resource_readings_all);
    ASSERT NOT EXISTS(TABLE resource_readings_all EXCEPT ALL TABLE resource_reference);
    SET LOCAL sensor_compress.enable_archive_cache=on;
    SET LOCAL sensor_compress.archive_cache_kb=1;
    PERFORM sensor_compress.archive_metrics(true);
    ASSERT (SELECT max(length(detail)) FROM resource_readings_all)=8192;
    m:=sensor_compress.archive_metrics(true);
    ASSERT (m->>'cache_peak_bytes')::int<=1024 AND (m->>'oversize_bypasses')::int>0,m::text;
    SET LOCAL sensor_compress.archive_cache_kb=4096;
    PERFORM detail FROM resource_readings_all;
    ASSERT (sensor_compress.archive_metrics()->>'cache_bytes')::int>0;
    SET LOCAL sensor_compress.enable_archive_cache=off;
    ASSERT (sensor_compress.archive_metrics()->>'cache_bytes')::int=0;
END $$;
ROLLBACK;
\echo archive worker, memory and migration checks passed
