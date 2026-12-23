\set ECHO none
\set ON_ERROR_STOP 1
BEGIN;
SET LOCAL client_min_messages=warning;
SET LOCAL plpgsql.check_asserts=on;
SET LOCAL max_parallel_workers_per_gather=0;
CREATE EXTENSION sensor_compress VERSION '1.8.8';
LOAD 'sensor_compress';
CREATE TEMP TABLE g(ts bigint, gone int, area int, who bigint, qty smallint, reading int,
                    moment timestamp, label text, name varchar(12));
ALTER TABLE g DROP COLUMN gone;
INSERT INTO g
SELECT i, CASE WHEN i%13<>0 THEN i%7 END, CASE WHEN i%11<>0 THEN i%23 END,
    CASE WHEN i%4<>0 THEN i%123-70 END, CASE WHEN i%3<>0 THEN 2147483600-i END,
    CASE WHEN i%27=0 THEN 'infinity'::timestamp WHEN i%17=0 THEN '-infinity'::timestamp
         WHEN i%19<>0 THEN timestamp '1999-12-31 23:59:59.999999' + (i-500) * interval '13 seconds' END,
    CASE WHEN i%17=0 THEN NULL WHEN i%11=0 THEN '' WHEN i%31=0 THEN repeat('汉',500)
         ELSE 'https://风'||((i/5)%5)||'/x/'||((i/5)%19) END,
    CASE WHEN i%23<>0 THEN '雪'||(i%11) END
FROM generate_series(1,1500) i;
INSERT INTO g VALUES (1501,99,NULL,NULL,NULL,NULL,NULL,NULL);
CREATE TEMP TABLE original AS TABLE g;
CALL sensor_compress.configure_archive('g','ts',0,10000,'s');
SET LOCAL sensor_compress.enable_columnar_writes=off;
DO $$ BEGIN ASSERT sensor_compress.compress_expired('g',40)=40; END $$;
SET LOCAL sensor_compress.enable_columnar_writes=on;
DO $$ BEGIN ASSERT sensor_compress.compress_expired('g',500)=500; END $$;
ALTER EXTENSION sensor_compress UPDATE TO '1.8.9';
DO $$ BEGIN ASSERT sensor_compress.compress_expired('g',900)=900; END $$;

-- Use top-level queries so the planner hook sees the aggregate itself.
-- Include duplicate keys across two SCC1 blocks, a legacy block and hot rows.
DO $$
DECLARE
    q text;
    r record;
    got bytea[];
    want bytea[];
    m jsonb;
    budget int;
BEGIN
    FOREACH budget IN ARRAY ARRAY[512,1,0] LOOP
        PERFORM set_config('sensor_compress.archive_group_kb',budget::text,true);
        PERFORM set_config('sensor_compress.enable_archive_cache',(budget=1)::text,true);
        FOREACH q IN ARRAY ARRAY[
            'SELECT count(DISTINCT who) FROM %s',
            'SELECT count(DISTINCT label) FROM %s',
            'SELECT count(DISTINCT name) FROM %s',
            'SELECT area,count(DISTINCT who),sum(qty),count(*),avg(reading) FROM %s GROUP BY area ORDER BY 1',
            'SELECT who,area,count(*) FROM %s GROUP BY who,area ORDER BY 1,2',
            'SELECT area,avg(reading) FROM %s GROUP BY area ORDER BY 1',
            'SELECT name,count(*) FROM %s GROUP BY name ORDER BY 1',
            'SELECT area,extract(minute FROM moment),name,count(*) FROM %s GROUP BY 1,2,3 ORDER BY 1,2,3',
            'SELECT 1,label,count(*) FROM %s GROUP BY 1,2 ORDER BY 2',
            'SELECT name,count(DISTINCT who) FROM %s WHERE label<>'''' GROUP BY name ORDER BY 1',
            'SELECT area,avg(length(label)),count(*) FROM %s WHERE label<>'''' GROUP BY area HAVING count(*)>1 ORDER BY 1',
            $q$SELECT regexp_replace(label,'^https?://([^/]+)/.*$','\1'),avg(length(label)),count(*),min(label)
               FROM %s WHERE label<>'' GROUP BY 1 HAVING count(*)>0 ORDER BY 1$q$,
            'SELECT label,avg(length(label)),count(*),min(label) FROM %s GROUP BY label ORDER BY 1'
        ] LOOP
            want:=NULL;
            got:=NULL;
            FOR r IN EXECUTE format(q,'original') LOOP want:=array_append(want,record_send(r)); END LOOP;
            PERFORM sensor_compress.archive_metrics(true);
            FOR r IN EXECUTE format(q,'g_all') LOOP got:=array_append(got,record_send(r)); END LOOP;
            m:=sensor_compress.archive_metrics(true);
            ASSERT got=want,q||' budget '||budget;
            ASSERT (m->>'group_blocks')::int=3 AND (m->>'legacy')::int=1,q||m;
            ASSERT (m->>'group_peak_bytes')::bigint<=budget*1024;
            ASSERT (m->>'group_output_rows')::int=(m->>'emitted_rows')::int;
            IF budget=0 THEN
                ASSERT (m->>'group_input_rows')::int=(m->>'group_passthrough_rows')::int;
            END IF;
        END LOOP;
    END LOOP;
END $$;

-- On an all-distinct input the first sample must be flushed exactly once.
-- A small hash budget exercises the mid-block stop before sampling.
SET LOCAL sensor_compress.enable_archive_cache=off;
SET LOCAL work_mem='64kB';
DO $$
DECLARE
    budget int;
    m jsonb;
    r record;
    n int;
BEGIN
    FOREACH budget IN ARRAY ARRAY[512,1] LOOP
        PERFORM set_config('sensor_compress.archive_group_kb',budget::text,true);
        PERFORM sensor_compress.archive_metrics(true);
        n:=0;
        FOR r IN EXECUTE 'SELECT ts,count(*) AS c FROM g_all GROUP BY ts ORDER BY ts' LOOP
            n:=n+1;
            ASSERT r.ts=n AND r.c=1;
        END LOOP;
        m:=sensor_compress.archive_metrics(true);
        ASSERT n=1501 AND (m->>'group_input_rows')::int=1440 AND
            (m->>'group_output_rows')::int=1440 AND (m->>'group_passthrough_rows')::int>1100;
        ASSERT (m->>'group_peak_bytes')::int<=least(budget,64)*1024;
        IF budget=512 THEN
            ASSERT (m->>'group_high_cardinality')::int=2,m::text;
        ELSE
            ASSERT (m->>'group_budget_stops')::int=2,m::text;
        END IF;
    END LOOP;
END $$;

SET LOCAL sensor_compress.archive_group_kb=512;
DO $$
DECLARE
    q text;
    plan json;
BEGIN
    FOREACH q IN ARRAY ARRAY[
        'SELECT area, count(*) FROM g_all WHERE qty>0 GROUP BY area',
        'SELECT area, sum(qty), avg(reading) FROM g_all GROUP BY area',
        'SELECT area, count(*) FILTER (WHERE qty>2) FROM g_all GROUP BY area',
        'SELECT area, count(DISTINCT who), count(DISTINCT qty) FROM g_all GROUP BY area',
        'SELECT area, count(*) FROM g_all GROUP BY ROLLUP(area)',
        'SELECT extract(month FROM moment), count(*) FROM g_all GROUP BY 1',
        'SELECT lower(label), count(*) FROM g_all GROUP BY 1',
        'SELECT area, count(*) FROM g_all GROUP BY area HAVING sum(qty+1)>0'
    ] LOOP
        EXECUTE 'EXPLAIN (VERBOSE,FORMAT JSON) '||q INTO plan;
        ASSERT plan::text NOT LIKE '%_archive_group(%',q;
    END LOOP;
    SET LOCAL sensor_compress.enable_archive_preaggregation=off;
    EXECUTE 'EXPLAIN (VERBOSE,FORMAT JSON) SELECT area,count(*) FROM g_all GROUP BY area' INTO plan;
    ASSERT plan::text NOT LIKE '%_archive_group(%';
    SET LOCAL sensor_compress.enable_archive_preaggregation=on;
    EXECUTE 'EXPLAIN (VERBOSE,FORMAT JSON) SELECT area,count(*) FROM g_all GROUP BY area' INTO plan;
    ASSERT plan::text LIKE '%_archive_group(%';
END $$;

-- A dense vector may keep a short header, an unaligned long copy or an
-- aligned slice. Reuse only byte-identical values, even on cache hits.
CREATE TEMP TABLE runs(ts int, s text);
INSERT INTO runs SELECT i, (ARRAY['',repeat('汉',42),repeat('a',127),
    repeat('a',126)||'b',repeat('水',500)])[1+i/32] FROM generate_series(0,159) i;
CREATE TEMP TABLE runs_original AS TABLE runs;
CALL sensor_compress.configure_archive('runs','ts',0,10000,'s');
SET LOCAL sensor_compress.enable_archive_cache=on;
DO $$
DECLARE
    m jsonb;
    got text[];
    ref text[];
    r record;
    groups int;
BEGIN
    ASSERT sensor_compress.compress_expired('runs')=160;
    SELECT array_agg(s ORDER BY ts) INTO ref FROM runs_original;
    PERFORM sensor_compress.archive_metrics(true);
    FOR i IN 1..3 LOOP
        groups:=0;
        FOR r IN EXECUTE 'SELECT s,count(*) AS c FROM runs_all GROUP BY s' LOOP
            ASSERT r.c=32 AND r.s=ANY(ref);
            groups:=groups+1;
        END LOOP;
        ASSERT groups=5;
        SELECT array_agg(s ORDER BY ts) INTO got FROM runs_all;
        ASSERT got=ref;
    END LOOP;
    m:=sensor_compress.archive_metrics(true);
    ASSERT (m->>'hits')::int>0 AND (m->>'dense_text_reuses')::int>=155 AND
           (m->>'group_repeated_rows')::int=465,m::text;
END $$;

-- Validate the public call boundary before touching the first vector.
DO $$
DECLARE
    ops int[];
BEGIN
    FOREACH ops SLICE 1 IN ARRAY ARRAY[[1,0],[1,99],[1,NULL],[99,1],[5,0],[2,1]] LOOP
        BEGIN
            PERFORM r.* FROM g_sc_blocks b, LATERAL sensor_compress._archive_group(
                b.payload,ARRAY[]::g_sc_row[],b.row_count,ops,0,NULL,NULL) AS r(k bigint);
            RAISE EXCEPTION 'bad operation accepted %',ops;
        EXCEPTION WHEN invalid_binary_representation THEN NULL;
        END;
    END LOOP;
    BEGIN
        PERFORM regexp_replace(label,'[','x'),count(*) FROM g_all GROUP BY 1;
        RAISE EXCEPTION 'invalid expression accepted';
    EXCEPTION WHEN invalid_regular_expression THEN NULL;
    END;
END $$;

CREATE ROLE sc_group_reader;
GRANT USAGE ON SCHEMA sensor_compress TO sc_group_reader;
GRANT SELECT(area,who) ON g_all TO sc_group_reader;
SET LOCAL ROLE sc_group_reader;
DO $$ DECLARE n int; BEGIN
    SELECT count(DISTINCT who) INTO n FROM g_all;
    ASSERT n=23;
    BEGIN
        PERFORM label,count(*) FROM g_all GROUP BY label;
        RAISE EXCEPTION 'ungranted column read';
    EXCEPTION WHEN insufficient_privilege THEN NULL;
    END;
END $$;
RESET ROLE;
REVOKE EXECUTE ON FUNCTION sensor_compress._archive_group(bytea,anyarray,int,int[],int,text,text) FROM PUBLIC;
SET LOCAL ROLE sc_group_reader;
DO $$ DECLARE plan json; BEGIN
    EXECUTE 'EXPLAIN (VERBOSE,FORMAT JSON) SELECT area,count(*) FROM g_all GROUP BY area' INTO plan;
    ASSERT plan::text NOT LIKE '%_archive_group(%';
    PERFORM area,count(*) FROM g_all GROUP BY area;
END $$;
RESET ROLE;
ROLLBACK;
\echo block group checks passed
