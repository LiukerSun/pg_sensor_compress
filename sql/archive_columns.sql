\set ECHO none
\set ON_ERROR_STOP 1
BEGIN;
SET LOCAL client_min_messages=warning;
SET LOCAL plpgsql.check_asserts=on;
SET LOCAL max_parallel_workers_per_gather=0;
SET LOCAL plan_cache_mode=force_generic_plan;
CREATE EXTENSION sensor_compress VERSION '1.4';
LOAD 'sensor_compress';
CREATE TEMP TABLE events(drop_me int, ts int, device bigint, v numeric(12,4), note text);
ALTER TABLE events DROP COLUMN drop_me;
INSERT INTO events SELECT i,i%7,i/3.0,'中文, "x" '||i FROM generate_series(0,19) i;
CALL sensor_compress.configure_archive('events','ts',0,10,'s');
DO $$ BEGIN ASSERT sensor_compress.compress_expired('events',10)=10; END $$;
ALTER EXTENSION sensor_compress UPDATE TO '1.5';
DO $$ BEGIN
    ASSERT sensor_compress.compress_expired('events')=10;
    ASSERT (SELECT bool_and(substring(payload FROM 1 FOR 4)='SCB1'::bytea) FROM events_sc_blocks);
END $$;
CALL sensor_compress.configure_archive('events','ts',0,10,'s');
INSERT INTO events SELECT i,i%7,i/3.0,'n'||i FROM generate_series(20,39) i;
INSERT INTO events VALUES (NULL,42,NULL,'hot');
CREATE TEMP TABLE reference AS TABLE events_all;
DO $$ DECLARE n bigint; BEGIN
    ASSERT sensor_compress.compress_expired('events')=20;
    ASSERT (SELECT count(*) FROM events_sc_blocks WHERE substring(payload FROM 1 FOR 4)='SCC1'::bytea)=2;
    ASSERT NOT EXISTS (TABLE reference EXCEPT ALL TABLE events_all);
    ASSERT NOT EXISTS (TABLE events_all EXCEPT ALL TABLE reference);
    PERFORM sensor_compress.archive_metrics(true);
    SELECT count(*) INTO n FROM events_all;
    ASSERT n=41;
    ASSERT (sensor_compress.archive_metrics(true)->>'placeholders')::int=4;
    ASSERT sensor_compress.repack_archive('events',1)=1;
    ASSERT sensor_compress.repack_archive('events')=1;
    ASSERT sensor_compress.repack_archive('events')=0;
    ASSERT sensor_compress.repack_archive('events',2,false)=2;
    ASSERT sensor_compress.repack_archive('events')=2;
    ASSERT NOT EXISTS (TABLE reference EXCEPT ALL TABLE events_all);
END $$;

-- Projection covers sort keys, filter-only fields and PG18 group expressions.
PREPARE projected(numeric) AS SELECT device FROM events_all WHERE v>$1 ORDER BY ts;
DO $$
DECLARE m jsonb; q text; a text[]; b text[];
BEGIN
    PERFORM sensor_compress.archive_metrics(true);
    EXECUTE 'EXECUTE projected(0)';
    m := sensor_compress.archive_metrics(true);
    ASSERT m->'columns' ?& ARRAY['1','2','3'] AND NOT m->'columns' ? '4',m::text;
    ASSERT (m#>>'{columns,2,restored}')::int=40;
    FOREACH q IN ARRAY ARRAY[
        'SELECT device FROM %s WHERE v>0 ORDER BY ts',
        'SELECT v, row_number() OVER (ORDER BY ts) FROM %s ORDER BY ts',
        'SELECT DISTINCT device FROM %s ORDER BY 1',
        'SELECT count(*) FROM %s WHERE note LIKE ''n%%''',
        'SELECT max(note) FROM %s GROUP BY device+1 HAVING sum(v)>10 ORDER BY 1',
        'SELECT to_jsonb(t) FROM %s t ORDER BY ts LIMIT 21',
        'SELECT ts FROM %s t WHERE EXISTS (SELECT 1 WHERE t.note LIKE ''n%%'') ORDER BY ts'
    ] LOOP
        EXECUTE format('SELECT array_agg(t::text) FROM ('||q||') t','reference') INTO a;
        EXECUTE format('SELECT array_agg(t::text) FROM ('||q||') t','events_all') INTO b;
        ASSERT a IS NOT DISTINCT FROM b,q;
    END LOOP;
END $$;
DEALLOCATE projected;

-- A bad unrequested stream cannot affect a narrow query. The full path
-- still rejects it. Directory and shape errors must fail even on projection.
SAVEPOINT poisoned;
UPDATE events_sc_blocks SET payload=set_byte(payload,length(payload)-1,
    get_byte(payload,length(payload)-1)#1);
DO $$ DECLARE n bigint; BEGIN
    SELECT sum(ts+1) INTO n FROM events_all;
    ASSERT n=820;
    BEGIN
        PERFORM note FROM events_all;
        RAISE EXCEPTION 'corrupt stream accepted';
    EXCEPTION WHEN invalid_binary_representation THEN NULL;
    END;
    SET LOCAL sensor_compress.enable_archive_projection=off;
    BEGIN
        PERFORM ts FROM events_all;
        RAISE EXCEPTION 'full path accepted a corrupt stream';
    EXCEPTION WHEN invalid_binary_representation THEN NULL;
    END;
END $$;
ROLLBACK TO poisoned;
DO $$
DECLARE data bytea; damaged bytea;
BEGIN
    SELECT payload INTO data FROM events_sc_blocks LIMIT 1;
    FOREACH damaged IN ARRAY ARRAY[substring(data FROM 1 FOR 3),
        substring(data FROM 1 FOR length(data)-1), set_byte(data,3,50),
        set_byte(data,16,255), data||'x'::bytea]
    LOOP
        BEGIN
            PERFORM sensor_compress._archive_decode(damaged,ARRAY[]::events_sc_row[]);
            RAISE EXCEPTION 'corrupt directory accepted';
        EXCEPTION WHEN invalid_binary_representation THEN NULL;
        END;
    END LOOP;
END $$;

SET LOCAL sensor_compress.enable_archive_cache=on;
DO $$
DECLARE m jsonb;
BEGIN
    PERFORM sensor_compress.archive_metrics(true);
    PERFORM ts FROM events_all;
    m := sensor_compress.archive_metrics(true);
    ASSERT (m->>'misses')::int=4 AND (m->>'entries')::int=4,m::text;
    PERFORM ts,device FROM events_all;
    m := sensor_compress.archive_metrics(true);
    ASSERT (m->>'hits')::int=4 AND (m->>'misses')::int=4,m::text;
    ASSERT (m#>>'{columns,1,decoded}')::int=0;
    ASSERT (m#>>'{columns,2,decoded}')::int=4;
    SET LOCAL sensor_compress.archive_cache_kb=0;
    PERFORM ts FROM events_all;
    m := sensor_compress.archive_metrics(true);
    ASSERT (m->>'entries')::int=0 AND (m->>'bypasses')::int=4;
    SET LOCAL sensor_compress.archive_cache_kb=64;
    PERFORM ts FROM events_all;
END $$;
SAVEPOINT reuse;
TRUNCATE events_sc_blocks RESTART IDENTITY;
INSERT INTO events VALUES (-100,-1,NULL,'changed');
DO $$ BEGIN
    ASSERT sensor_compress.compress_expired('events')=1;
    ASSERT (SELECT sum(ts+0) FROM events_all)=-100;
END $$;
ROLLBACK TO reuse;
DO $$ BEGIN
    ASSERT (SELECT sum(ts+0) FROM events_all)=780;
    ASSERT sensor_compress.archive_cache_clear()>0;
END $$;
SET LOCAL sensor_compress.enable_archive_cache=off;

CREATE TEMP TABLE types_15(ts bigint,b boolean,i int2,x float4,y float8,
    d date,tm time,stamp timestamp,z timestamptz,n numeric,txt text,c char(4),
    v varchar(12),bin bytea,id uuid);
INSERT INTO types_15 VALUES
    ('-9223372036854775808',false,-32768,'-0','NaN','infinity','24:00','-infinity',
     '2010-01-01 02:00+02',1.2300,'中文','c','',decode('0000ff','hex'),gen_random_uuid()),
    (0,true,32767,'Infinity','-Infinity','-infinity',NULL,'epoch','infinity','NaN',
     E'a\\b','x','abc','',NULL),(0,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL);
INSERT INTO types_15 SELECT * FROM types_15;
CREATE TEMP TABLE exact AS SELECT record_send(t) AS value FROM types_15 t;
CALL sensor_compress.configure_archive('types_15','ts',0,60,'s');
DO $$ BEGIN
    ASSERT sensor_compress.compress_expired('types_15')=6;
    ASSERT NOT EXISTS (TABLE exact EXCEPT ALL SELECT record_send(t) FROM types_15_all t);
    ASSERT NOT EXISTS (SELECT record_send(t) FROM types_15_all t EXCEPT ALL TABLE exact);
END $$;

CREATE TYPE pg_temp.status_15 AS ENUM ('ready','done');
CREATE TEMP TABLE fallback_15(ts int, a int[], b status_15);
INSERT INTO fallback_15 VALUES (0,'[0:1]={1,2}','ready');
CALL sensor_compress.configure_archive('fallback_15','ts',0,10,'s');
DO $$ BEGIN
    ASSERT sensor_compress.compress_expired('fallback_15')=1;
    ASSERT (SELECT substring(payload FROM 1 FOR 4)='SCB1'::bytea FROM fallback_15_sc_blocks);
    ASSERT (SELECT a='[0:1]={1,2}'::int[] AND b='ready' FROM fallback_15_all);
END $$;
-- A session can stop columnar writes without changing a binding. An
-- oversized row must survive a failed batch with no partial block insert.
CREATE TEMP TABLE guard_15(ts int, payload bytea);
CALL sensor_compress.configure_archive('guard_15','ts',0,3600,'s');
SET LOCAL sensor_compress.enable_columnar_writes=off;
INSERT INTO guard_15 VALUES (1,'a');
DO $$ BEGIN
    ASSERT sensor_compress.compress_expired('guard_15')=1;
    ASSERT (SELECT substring(payload FROM 1 FOR 4)='SCB1'::bytea FROM guard_15_sc_blocks);
END $$;
SET LOCAL sensor_compress.enable_columnar_writes=on;
INSERT INTO guard_15 VALUES (2,'b'),(3,convert_to(repeat('x',8388608),'UTF8'));
DO $$ BEGIN
    BEGIN
        PERFORM sensor_compress.compress_expired('guard_15');
        RAISE EXCEPTION 'oversized row accepted';
    EXCEPTION WHEN program_limit_exceeded THEN NULL;
    END;
    ASSERT (SELECT count(*) FROM guard_15)=2;
    ASSERT (SELECT count(*) FROM guard_15_sc_blocks)=1;
    BEGIN
        PERFORM sensor_compress._binary_size(42);
        RAISE EXCEPTION 'scalar used as a composite';
    EXCEPTION WHEN wrong_object_type THEN NULL;
    END;
END $$;

-- Force LRU eviction under a small, nonzero budget and then disable it.
SET LOCAL sensor_compress.enable_archive_cache=on;
SET LOCAL sensor_compress.archive_cache_kb=6;
DO $$ DECLARE m jsonb;
BEGIN
    PERFORM sensor_compress.archive_metrics(true);
    PERFORM ts,device,note FROM events_all;
    m := sensor_compress.archive_metrics(true);
    ASSERT (m->>'cache_bytes')::int<=6144 AND (m->>'evictions')::int>0, m::text;
    SET LOCAL sensor_compress.enable_archive_cache=off;
    ASSERT (sensor_compress.archive_metrics()->>'cache_bytes')::int=0;
END $$;
ROLLBACK;
\echo archive columns tests passed
