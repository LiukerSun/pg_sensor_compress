\set ECHO none
\set ON_ERROR_STOP 1
BEGIN;
SET LOCAL client_min_messages=warning;
SET LOCAL plpgsql.check_asserts=on;
SET LOCAL max_parallel_workers_per_gather=0;
SET LOCAL plan_cache_mode=force_generic_plan;
CREATE EXTENSION sensor_compress VERSION '1.8.9';
LOAD 'sensor_compress';

-- Frequencies 4..94. The most frequent keys include all combinations of
-- zero and NULL. Each appears across multiple blocks and the hot suffix.
CREATE TEMP TABLE readings(ts bigint, a bigint, b smallint, x integer, y smallint);
INSERT INTO readings
SELECT row_number() OVER (ORDER BY j,g),
       CASE WHEN g>=90 THEN NULL WHEN g>=88 THEN 0 ELSE (g%9-4)*1099511627776 END,
       CASE WHEN g IN (89,91) THEN NULL WHEN g>=88 THEN 0 ELSE 1+g/9 END,
       CASE WHEN g<>91 AND j%7<>0 THEN 2147483647-j END,
       CASE WHEN g<>90 AND j%3<>0 THEN j-g END
FROM generate_series(1,91) g, LATERAL generate_series(1,g+3) j;
CREATE TEMP TABLE original AS TABLE readings;
CALL sensor_compress.configure_archive('readings','ts',0,10000,'s');
SET LOCAL sensor_compress.enable_columnar_writes=off;
DO $$ BEGIN ASSERT sensor_compress.compress_expired('readings',150)=150; END $$;
SET LOCAL sensor_compress.enable_columnar_writes=on;
DO $$ BEGIN ASSERT sensor_compress.compress_expired('readings',1450)=1450; END $$;
ALTER EXTENSION sensor_compress UPDATE TO '1.8.10';
DO $$ BEGIN ASSERT sensor_compress.compress_expired('readings',2100)=2100; END $$;

ANALYZE readings;
ANALYZE readings_sc_blocks;

-- Rank on the combined relation, not independently per block. Check exact
-- AVG and SUM, count-only queries, reordered columns, and LIMIT > groups.
-- A small planning budget must skip the buffer when the estimated input cannot fit.
DO $$
DECLARE
    q text;
    r record;
    got bytea[];
    want bytea[];
    m jsonb;
    budget int;
BEGIN
    FOREACH budget IN ARRAY ARRAY[512,8] LOOP
        PERFORM set_config('sensor_compress.archive_topn_kb',budget::text,true);
        FOREACH q IN ARRAY ARRAY[
            'SELECT a,b,count(*) AS c,sum(x),avg(y) FROM %s GROUP BY a,b ORDER BY c DESC LIMIT 10',
            'SELECT sum(y),b,avg(x),a,count(*) FROM %s GROUP BY b,a ORDER BY 5 DESC LIMIT 23',
            'SELECT count(*),b,a FROM %s GROUP BY a,b ORDER BY 1 DESC LIMIT 1',
            'SELECT b,a FROM %s GROUP BY 2,1 ORDER BY count(*) DESC LIMIT 105::bigint',
            'SELECT b,a,a-''1''::bigint,count(*) FROM %s GROUP BY 1,2,3 ORDER BY 4 DESC LIMIT 7'
        ] LOOP
            got:=NULL;
            want:=NULL;
            FOR r IN EXECUTE format(q,'original') LOOP want:=array_append(want,record_send(r)); END LOOP;
            PERFORM sensor_compress.archive_metrics(true);
            FOR r IN EXECUTE format(q,'readings_all') LOOP got:=array_append(got,record_send(r)); END LOOP;
            m:=sensor_compress.archive_metrics(true);
            ASSERT got=want,q;
            IF budget=512 THEN
                ASSERT (m->>'topn_scans')::int=1 AND (m->>'topn_input_rows')::int=4459,q||m;
                ASSERT (m->>'topn_peak_bytes')::int BETWEEN 1 AND budget*1024;
                ASSERT (m->>'topn_groups')::int=91 AND (m->>'topn_fallbacks')::int=0;
                ASSERT (m->>'topn_selected_groups')::int=cardinality(want);
                ASSERT (m->>'topn_output_rows')::int=cardinality(want)*(189-cardinality(want))/2,m::text;
            ELSE
                ASSERT (m->>'topn_scans')::int=0 AND (m->>'topn_peak_bytes')::int=0,m::text;
            END IF;
        END LOOP;
    END LOOP;
END $$;

-- The limit and the query shape are checked when planning. A cached plan
-- must still honor work_mem and disabled buffering at execution time.
SET LOCAL sensor_compress.archive_topn_kb=4096;
PREPARE winners AS SELECT a,b,count(*) AS c,sum(x),avg(y) FROM readings_all
    GROUP BY 1,2 ORDER BY c DESC LIMIT 10;
DO $$
DECLARE
    r record;
    got bytea[];
    want bytea[];
    m jsonb;
BEGIN
    FOR r IN SELECT a,b,count(*) AS c,sum(x),avg(y) FROM original
             GROUP BY 1,2 ORDER BY c DESC LIMIT 10
    LOOP want:=array_append(want,record_send(r)); END LOOP;
    FOR i IN 1..4 LOOP
        IF i=2 THEN SET LOCAL work_mem='64kB'; END IF;
        IF i=3 THEN SET LOCAL sensor_compress.archive_topn_kb=0; END IF;
        IF i=4 THEN
            SET LOCAL work_mem='4MB';
            SET LOCAL sensor_compress.archive_topn_kb=4096;
        END IF;
        PERFORM sensor_compress.archive_metrics(true);
        got:=NULL;
        FOR r IN EXECUTE 'EXECUTE winners' LOOP got:=array_append(got,record_send(r)); END LOOP;
        m:=sensor_compress.archive_metrics(true);
        ASSERT got=want AND (m->>'topn_scans')::int=1,m::text;
        ASSERT (m->>'topn_fallbacks')::int=(CASE WHEN i IN (2,3) THEN 1 ELSE 0 END);
        IF i IN (2,3) THEN
            ASSERT (m->>'topn_output_rows')::int=(m->>'topn_input_rows')::int
                AND (m->>'topn_input_rows')::int=4459;
        END IF;
        IF i=2 THEN ASSERT (m->>'topn_peak_bytes')::int BETWEEN 1 AND 65536; END IF;
        IF i=3 THEN ASSERT (m->>'topn_peak_bytes')::int=0; END IF;
    END LOOP;
END $$;
DEALLOCATE winners;

-- Secondary ordering, explicit tie preservation and non-count rankings
-- must always remain native. Include user functions and a generic bound.
PREPARE variable_limit(bigint) AS SELECT a,b,count(*) FROM readings_all
    GROUP BY 1,2 ORDER BY 3 DESC LIMIT $1;
DO $$
DECLARE
    q text;
    plan json;
    prefix text:='SELECT a,b,count(*) FROM readings_all GROUP BY 1,2 ';
BEGIN
    FOREACH q IN ARRAY ARRAY[
        prefix||'ORDER BY 3 DESC,1 LIMIT 10',
        prefix||'ORDER BY 3 DESC OFFSET 2 LIMIT 10',
        prefix||'ORDER BY 3 DESC FETCH FIRST 10 ROWS WITH TIES',
        prefix||'ORDER BY 3 ASC LIMIT 10',
        prefix||'ORDER BY 3 DESC LIMIT 1025',
        prefix||'HAVING sum(x)>0 ORDER BY 3 DESC LIMIT 10',
        'EXECUTE variable_limit(10)',
        'SELECT a,b,count(*),avg(x+1) FROM readings_all GROUP BY 1,2 ORDER BY 3 DESC LIMIT 10',
        'SELECT a,b,count(*),count(DISTINCT y) FROM readings_all GROUP BY 1,2 ORDER BY 3 DESC LIMIT 10',
        'SELECT a,b,count(*) FROM readings_all WHERE y>1 GROUP BY 1,2 ORDER BY 3 DESC LIMIT 10',
        'SELECT a,abs(b),count(*) FROM readings_all GROUP BY 1,2 ORDER BY 3 DESC LIMIT 10',
        'SELECT a,b,count(*) FROM original GROUP BY 1,2 ORDER BY 3 DESC LIMIT 10'
    ] LOOP
        EXECUTE 'EXPLAIN (VERBOSE, FORMAT JSON) '||q INTO plan;
        ASSERT plan::text NOT LIKE '%Archive Top-N%',q;
    END LOOP;
    SET LOCAL sensor_compress.enable_archive_preaggregation=off;
    EXECUTE 'EXPLAIN (VERBOSE, FORMAT JSON) '||prefix||'ORDER BY 3 DESC LIMIT 10' INTO plan;
    ASSERT plan::text NOT LIKE '%Archive Top-N%';
    SET LOCAL sensor_compress.enable_archive_preaggregation=on;
    SET LOCAL enable_hashagg=off;
    EXECUTE 'EXPLAIN (VERBOSE, FORMAT JSON) '||prefix||'ORDER BY 3 DESC LIMIT 10' INTO plan;
    ASSERT plan::text NOT LIKE '%Archive Top-N%';
    SET LOCAL enable_hashagg=on;
    EXECUTE 'EXPLAIN (ANALYZE, VERBOSE, FORMAT JSON) '||prefix||'ORDER BY 3 DESC LIMIT 10' INTO plan;
    ASSERT plan::text LIKE '%Archive Top-N%';
END $$;
DEALLOCATE variable_limit;

CREATE ROLE sc_topn_reader;
GRANT USAGE ON SCHEMA sensor_compress TO sc_topn_reader;
GRANT SELECT(a,b) ON readings_all TO sc_topn_reader;
SET LOCAL ROLE sc_topn_reader;
DO $$ BEGIN
    PERFORM a,b,count(*) FROM readings_all GROUP BY 1,2 ORDER BY 3 DESC LIMIT 10;
    BEGIN
        PERFORM a,b,count(*),sum(x) FROM readings_all GROUP BY 1,2 ORDER BY 3 DESC LIMIT 10;
        RAISE EXCEPTION 'ungranted column read';
    EXCEPTION WHEN insufficient_privilege THEN NULL;
    END;
END $$;
RESET ROLE;
ROLLBACK;
\echo integer top-n checks passed
