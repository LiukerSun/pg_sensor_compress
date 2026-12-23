\set ECHO none
\set ON_ERROR_STOP 1
BEGIN;
SET LOCAL client_min_messages=warning;
SET LOCAL plpgsql.check_asserts=on;
SET LOCAL max_parallel_workers_per_gather=0;
SET LOCAL plan_cache_mode=force_generic_plan;
CREATE EXTENSION sensor_compress VERSION '1.8.7';
LOAD 'sensor_compress';

CREATE TEMP TABLE samples(ts bigint, k int, i smallint, j int, s text, "x""y" bigint);
INSERT INTO samples
SELECT r,r%9,CASE WHEN r%9<>0 THEN (r-40)::smallint END,
       CASE WHEN r%5<>0 THEN 2000000000-r END,
       CASE WHEN r%11=0 THEN NULL WHEN r%9<3 THEN '风β🦆' WHEN r%9=3 THEN ''
            WHEN r%9=4 THEN E'xx\\%_雪' WHEN r%9=5 THEN repeat('a',160)||'β'
            ELSE repeat('a', r%32)||'雪'||repeat('b',r%23) END,
       CASE WHEN r%2=0 THEN 9223372036854775807 ELSE 10 END
FROM generate_series(1,120) r;
CREATE TEMP TABLE reference_rows AS TABLE samples;
CALL sensor_compress.configure_archive('samples','ts',0,30,'s');
DO $$ BEGIN ASSERT sensor_compress.compress_expired('samples',20)=20; END $$;
CREATE TEMP TABLE prior AS
    SELECT sensor_compress._archive_stats(array_agg(r ORDER BY ts)) AS facts,
           sensor_compress._verified_columns(array_agg(r ORDER BY ts)) AS packed FROM samples r;
ALTER EXTENSION sensor_compress UPDATE TO '1.8.8';

-- The same integer facts, escaped identifiers, bigint overflow carry,
-- and identical frames. A verification must neither use nor seed the cache.
DO $$
DECLARE
    batch samples[];
    m jsonb;
BEGIN
    SELECT array_agg(r ORDER BY ts) INTO batch FROM samples r;
    SET LOCAL sensor_compress.enable_archive_cache=on;
    PERFORM sensor_compress.archive_cache_clear();
    PERFORM sensor_compress.archive_metrics(true);
    ASSERT sensor_compress._archive_stats(batch)=(SELECT facts FROM prior);
    ASSERT sensor_compress._verified_columns(batch)=(SELECT packed FROM prior);
    m:=sensor_compress.archive_metrics(true);
    ASSERT (m->>'verified_rows')::int=100 AND (m->>'integer_stats_rows')::int=100
        AND (m->>'entries')::int=0 AND (m->>'hits')::int=0,m::text;
    ASSERT sensor_compress._archive_stats(ARRAY[ROW(1,NULL,NULL,NULL,NULL,NULL)::samples])
        ->'i'='[0,null,null,null]'::jsonb;
    SET LOCAL sensor_compress.enable_archive_cache=off;
END $$;

-- Inject a valid but incorrectly ordered block and force a failed move.
SAVEPOINT inject;
ALTER FUNCTION sensor_compress._column_encode(anyarray) RENAME TO _intact_encode;
CREATE FUNCTION sensor_compress._column_encode(anyarray)
RETURNS bytea LANGUAGE sql AS 'SELECT sensor_compress._intact_encode(array_reverse($1))';
DO $$ BEGIN
    BEGIN
        PERFORM sensor_compress.compress_expired('samples',20);
        RAISE EXCEPTION 'misordered archive committed';
    EXCEPTION WHEN SQLSTATE '22000' THEN
        ASSERT SQLERRM='archive round-trip check failed';
    END;
    ASSERT (SELECT count(*) FROM samples)=100 AND (SELECT sum(row_count) FROM samples_sc_blocks)=20;
END $$;
ROLLBACK TO inject;
DO $$ BEGIN ASSERT sensor_compress.compress_expired('samples',90)=90; END $$;

CREATE TEMP TABLE typed(t timestamptz, d date, tm time(3), b boolean, f real, g float8,
    a numeric, v varchar(8), pad char(4), raw bytea, id uuid, note text);
INSERT INTO typed VALUES
    ('infinity','-infinity','03:04:05.456',true,'-0','NaN',1.00,'雪','x','\x00ff',
     '12345678-1234-5678-9000-123456789abc',repeat('风',8000)),
    (NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL);
DO $$
DECLARE
    batch typed[];
    packed bytea;
    stmt text;
    different typed[];
BEGIN
    SELECT array_agg(src ORDER BY b) INTO batch FROM typed src;
    packed:=sensor_compress._verified_columns(batch);
    ASSERT array_send(batch)=array_send(sensor_compress._archive_decode(packed,batch));
    ASSERT sensor_compress._integer_stats(batch) IS NULL;
    ASSERT sensor_compress._archive_stats(batch)->'a'='[1,"1.00","1.00","1.00"]'::jsonb;
    FOREACH stmt IN ARRAY ARRAY['f=0','a=1.0','pad=NULL','raw=''abc''','note=note||''a'''] LOOP
        BEGIN
            EXECUTE 'UPDATE typed SET '||stmt||' WHERE b';
            SELECT array_agg(src ORDER BY b) INTO different FROM typed src;
            PERFORM sensor_compress._verify_columns(packed,different);
            RAISE EXCEPTION 'undetected change %',stmt;
        EXCEPTION WHEN SQLSTATE '22000' THEN
            ASSERT SQLERRM='archive round-trip check failed';
        END;
    END LOOP;
    BEGIN
        PERFORM sensor_compress._verify_columns(set_byte(packed,length(packed)-1,
            get_byte(packed,length(packed)-1)#1),batch);
        RAISE EXCEPTION 'damaged last stream accepted';
    EXCEPTION WHEN invalid_binary_representation THEN NULL;
    END;
END $$;

-- Check multibyte boundaries, short varlena, repeated identical matches,
-- escaping, negation, empty and NULL patterns, and generic prepared plans.
PREPARE sc_bound(text) AS SELECT array_agg(ts ORDER BY ts) FROM samples_all WHERE s LIKE $1;
DO $$
DECLARE
    pat text;
    got bigint[];
BEGIN
    FOREACH pat IN ARRAY ARRAY['%雪%', '%_β', 'a%', '%', NULL] LOOP
        EXECUTE format('EXECUTE sc_bound(%L)', pat) INTO got;
        ASSERT got IS NOT DISTINCT FROM
            (SELECT array_agg(ts ORDER BY ts) FROM reference_rows WHERE s LIKE pat);
    END LOOP;
END $$;
DEALLOCATE sc_bound;
DO $$
DECLARE
    pat text;
    op text;
    q text;
    want bigint[];
    got bigint[];
    m jsonb;
BEGIN
    FOR r IN 0..70 LOOP
        pat:=repeat('a',r)||'雪'||repeat('🦆β',r);
        ASSERT sensor_compress._archive_length(pat)=length(pat);
    END LOOP;
    FOREACH op IN ARRAY ARRAY['LIKE','NOT LIKE'] LOOP
        FOREACH pat IN ARRAY ARRAY[NULL,'','%','%%','a%','%β','%雪%','%%风%%','风β🦆','%🦆%',
            '%a雪b%','%a_b%','a%β',E'%\\%%',E'%\\_%',E'%\\\\%',repeat('a',65)||'%'] LOOP
            q:='SELECT array_agg(ts ORDER BY ts) FROM %s WHERE s '||op||' $1';
            EXECUTE format(q,'reference_rows') INTO want USING pat;
            EXECUTE format(q,'samples_all') INTO got USING pat;
            ASSERT want IS NOT DISTINCT FROM got,op||coalesce(pat,'NULL');
        END LOOP;
    END LOOP;
    PERFORM sensor_compress.archive_metrics(true);
    PERFORM ts FROM samples_all WHERE s LIKE '%风%';
    m:=sensor_compress.archive_metrics(true);
    ASSERT (m->>'literal_like_rows')::int>0 AND (m->>'literal_like_reuses')::int>0,m::text;
    SET LOCAL sensor_compress.enable_archive_literal_like=off;
    PERFORM ts FROM samples_all WHERE s LIKE '%风%';
    ASSERT (sensor_compress.archive_metrics(true)->>'literal_like_rows')::int=0;
    SET LOCAL sensor_compress.enable_archive_literal_like=on;
END $$;

DO $$
DECLARE
    q text;
    got bytea[];
    want bytea[];
    rec record;
    plan json;
    m jsonb;
BEGIN
    FOREACH q IN ARRAY ARRAY[
        'SELECT i FROM %s ORDER BY i',
        'SELECT j FROM %s WHERE j>1999999900 ORDER BY j',
        'SELECT ts FROM %s WHERE ts>50 ORDER BY ts',
        'SELECT k,count(*),avg(i),avg(j),sum(length(s)) FROM %s GROUP BY k ORDER BY k LIMIT 12',
        'SELECT k,avg(DISTINCT i),avg(j) FILTER (WHERE i<0) FROM %s GROUP BY k ORDER BY k LIMIT 5',
        'SELECT k,avg(i) FROM %s GROUP BY k ORDER BY avg(i),k LIMIT 7'] LOOP
        EXECUTE 'SELECT array_agg(record_send(r)) FROM ('||format(q,'reference_rows')||') r' INTO want;
        PERFORM sensor_compress.archive_metrics(true);
        got:=ARRAY[]::bytea[];
        FOR rec IN EXECUTE format(q,'samples_all') LOOP
            got:=array_append(got,record_send(rec));
        END LOOP;
        ASSERT want=got,q;
        EXECUTE 'EXPLAIN (VERBOSE, COSTS OFF, FORMAT JSON) '||format(q,'samples_all') INTO plan;
        ASSERT (plan::text LIKE '%_group_mean%')=(q LIKE '%sum(length%'),q;
    END LOOP;
    PERFORM sensor_compress.archive_metrics(true);
    PERFORM i FROM samples_all;
    m:=sensor_compress.archive_metrics(true);
    ASSERT (m->>'single_output_rows')::int=110 AND (m->>'fast_output_rows')::int=0;
    SET LOCAL sensor_compress.enable_archive_fast_output=off;
    PERFORM j FROM samples_all;
    ASSERT (sensor_compress.archive_metrics(true)->>'single_output_rows')::int=0;
    SET LOCAL sensor_compress.enable_archive_stats=off;
    EXECUTE 'EXPLAIN (VERBOSE, FORMAT JSON) SELECT k,avg(i) FROM samples_all GROUP BY k ORDER BY k LIMIT 5' INTO plan;
    ASSERT plan::text NOT LIKE '%_group_mean%';
END $$;

-- A role which cannot execute a replacement still gets its original query.
CREATE ROLE sc_adaptive_reader;
GRANT USAGE ON SCHEMA sensor_compress TO sc_adaptive_reader;
GRANT SELECT ON samples_all TO sc_adaptive_reader;
REVOKE EXECUTE ON FUNCTION sensor_compress._group_mean(bigint,bigint),
    sensor_compress._archive_length(text) FROM PUBLIC;
SET LOCAL sensor_compress.enable_archive_stats=on;
SET LOCAL ROLE sc_adaptive_reader;
DO $$
DECLARE
    plan json;
    stmt text:='SELECT k,avg(i),avg(length(s)) FROM samples_all GROUP BY k ORDER BY k LIMIT 9';
BEGIN
    EXECUTE 'EXPLAIN (VERBOSE, FORMAT JSON) '||stmt INTO plan;
    ASSERT plan::text NOT LIKE '%_group_mean%' AND plan::text NOT LIKE '%_archive_length%';
    EXECUTE stmt;
END $$;
RESET ROLE;
ROLLBACK;
\echo adaptive archive checks passed
