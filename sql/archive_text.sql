\set ECHO none
\set ON_ERROR_STOP 1
BEGIN;
SET LOCAL client_min_messages=warning;
SET LOCAL plpgsql.check_asserts=on;
SET LOCAL max_parallel_workers_per_gather=0;
SET LOCAL plan_cache_mode=force_generic_plan;
CREATE EXTENSION sensor_compress;
LOAD 'sensor_compress';
CREATE TEMP TABLE docs(ts int, a text, b varchar(20), v int, note text);
INSERT INTO docs VALUES
    (0,'','中文',0,'zero'),(1,'ab%','中文',1,'one'),
    (2,'ab_','中文',2,'two'),(3,'风车','甲',3,'three'),
    (4,NULL,'甲',4,NULL),(5,'ab','中文',5,'five'),
    (10,'A','',6,'six'),(11,'a',NULL,7,'seven'),(12,'雪','雪',8,'eight');
CREATE TEMP TABLE ref AS TABLE docs;
CALL sensor_compress.configure_archive('docs','ts',0,10,'s');
DO $$ BEGIN
    ASSERT sensor_compress.compress_expired('docs')=9;
    SET LOCAL sensor_compress.enable_archive_late_materialization=off;
    PERFORM sensor_compress.archive_metrics(true);
    PERFORM v FROM docs_all WHERE a LIKE '%b%';
    ASSERT (sensor_compress.archive_metrics(true)->>'filter_blocks')::int=0;
END $$;
SET LOCAL sensor_compress.enable_archive_late_materialization=on;
CREATE TEMP TABLE stories(ts int, title text, url varchar(32), phrase text, body text);
INSERT INTO stories VALUES
    (0,'读数0','ok0','','discard'),
    (1,'读数1','ok1','red',repeat('a',126)),
    (2,'other','ok2','green','discard'),
    (3,'读数3','skip','red','discard'),
    (4,'读数4','ok4','blue',repeat('b',127)),
    (5,NULL,'ok5','blue',''),
    (6,'读数6',NULL,'red',repeat('水',600)),
    (7,'读数7','ok7',NULL,NULL);
CREATE TEMP TABLE stories_ref AS TABLE stories;
CALL sensor_compress.configure_archive('stories','ts',0,60,'s');
DO $$ BEGIN ASSERT sensor_compress.compress_expired('stories')=8; END $$;

-- Visit phrase, title and url in a different order from the SQL and disk.
-- Keep source row numbers when a later filter drops more rows.
DO $$ DECLARE m jsonb; got text[]; expected text[]; BEGIN
    PERFORM sensor_compress.archive_metrics(true);
    SELECT array_agg(title||url||phrase||body ORDER BY ts) INTO got FROM stories_all
        WHERE url NOT LIKE 'sk%' AND title LIKE '读数_' AND phrase <> '';
    ASSERT got=ARRAY['读数1ok1red'||repeat('a',126),'读数4ok4blue'||repeat('b',127)];
    m:=sensor_compress.archive_metrics(true);
    ASSERT (m#>>'{columns,4,restored}')::int=7 AND (m#>>'{columns,2,restored}')::int=5
       AND (m#>>'{columns,3,restored}')::int=3 AND (m#>>'{columns,5,restored}')::int=2
       AND (m->>'filter_output_rows')::int=2 AND (m->>'filter_columns')::int=3,m::text;
    SELECT array_agg(title ORDER BY ts) INTO got FROM stories_all
        WHERE title LIKE '读数_' AND ts BETWEEN 2 AND 6 AND url IS NOT NULL;
    ASSERT got=ARRAY['读数3','读数4'];
    m:=sensor_compress.archive_metrics(true);
    ASSERT (m#>>'{columns,1,restored}')::int=7 AND (m#>>'{columns,2,restored}')::int=3
       AND (m->>'filter_columns')::int=3,m::text;
    SET LOCAL sensor_compress.enable_archive_cache=on;
    SELECT array_agg(body ORDER BY ts) INTO expected FROM stories_ref;
    FOR i IN 1..3 LOOP
        SELECT array_agg(body ORDER BY ts) INTO got FROM stories_all;
        ASSERT got IS NOT DISTINCT FROM expected;
    END LOOP;
    m:=sensor_compress.archive_metrics(true);
    ASSERT (m#>>'{columns,5,in_place}')::int>=4 AND (m->>'hits')::int>0,m::text;
    -- Full-vector hits may be mixed with sparsely decoded predicate columns.
    FOR i IN 1..3 LOOP
        SELECT array_agg(title||url||phrase||body ORDER BY ts) INTO got FROM stories_all
            WHERE url NOT LIKE 'sk%' AND title LIKE '读数_' AND phrase <> '';
        ASSERT got=ARRAY['读数1ok1red'||repeat('a',126),'读数4ok4blue'||repeat('b',127)];
        SELECT array_agg(url::text ORDER BY ts) INTO got FROM stories_all;
        ASSERT got IS NOT DISTINCT FROM (SELECT array_agg(url::text ORDER BY ts) FROM stories_ref);
    END LOOP;
    SET LOCAL sensor_compress.enable_archive_cache=off;
END $$;

-- A dropped source column, SQL aliases, hot rows, GROUP BY, DISTINCT,
-- window partitions and a sort key outside the SELECT list.
-- Exercise narrow projection separately from block preaggregation.
SET LOCAL sensor_compress.enable_archive_preaggregation=off;
CREATE TEMP TABLE groups_src(ts int, removed int, firstcol text, n int, lastcol varchar(30));
ALTER TABLE groups_src DROP COLUMN removed;
INSERT INTO groups_src SELECT i,'k'||(i%4),i%5,'v'||(i%3) FROM generate_series(1,30) i;
CREATE TEMP TABLE groups_ref AS TABLE groups_src;
CALL sensor_compress.configure_archive('groups_src','ts',0,10,'s');
DO $$ BEGIN ASSERT sensor_compress.compress_expired('groups_src')=30; END $$;
INSERT INTO groups_src VALUES(NULL,'k1',1,'v1');
INSERT INTO groups_ref TABLE groups_src;
DO $$ DECLARE stmt text; got text[]; want text[]; r record; plan jsonb; BEGIN
    EXECUTE 'EXPLAIN (VERBOSE, COSTS OFF, FORMAT JSON)
             SELECT lastcol,count(*) FROM groups_src_all GROUP BY lastcol' INTO plan;
    ASSERT jsonb_array_length(jsonb_path_query_first(plan,
        '$.** ? (@."Node Type" == "Nested Loop")."Output"'))=1,plan::text;
    FOREACH stmt IN ARRAY ARRAY[
        'SELECT b,count(DISTINCT d) FROM %s AS g(a,b,c,d) GROUP BY b ORDER BY b',
        'SELECT lastcol,count(*) FROM %s GROUP BY lastcol ORDER BY lastcol',
        'SELECT DISTINCT n,lastcol FROM %s ORDER BY n,lastcol',
        'SELECT lastcol FROM %s WHERE firstcol <> ''k2'' ORDER BY ts LIMIT 12',
        'SELECT lastcol,row_number() OVER (PARTITION BY n ORDER BY ts) FROM %s ORDER BY ts',
        'SELECT count(*) FILTER (WHERE lastcol LIKE ''v1'') FROM %s'] LOOP
        got:=NULL; want:=NULL;
        FOR r IN EXECUTE format(stmt,'groups_src_all') LOOP got:=array_append(got,r::text); END LOOP;
        FOR r IN EXECUTE format(stmt,'groups_ref') LOOP want:=array_append(want,r::text); END LOOP;
        ASSERT got IS NOT DISTINCT FROM want,stmt;
    END LOOP;
END $$;

-- The stored view stays bound to the old reader. Only the planned scan
-- receives a compact descriptor. Validate both matched and empty blocks.
DO $$ DECLARE m jsonb; x text[]; BEGIN
    PERFORM sensor_compress.archive_metrics(true);
    SELECT array_agg(note ORDER BY ts) INTO x FROM docs_all
        WHERE a LIKE 'a%' AND a NOT LIKE '%\_' AND b <> '' AND ts>=0;
    ASSERT x=ARRAY['one','five'];
    m:=sensor_compress.archive_metrics(true);
    ASSERT (m->>'projected_blocks')::int=2 AND (m->>'filter_blocks')::int=2
       AND (m->>'filter_output_rows')::int=2 AND (m->>'emitted_rows')::int=2
       AND (m->>'emitted_fields')::int=8 AND (m#>>'{columns,5,restored}')::int=2
       AND NOT m->'columns' ? '4',m::text;
    PERFORM * FROM docs_all WHERE a LIKE '%nobody%';
    m:=sensor_compress.archive_metrics(true);
    ASSERT (m->>'empty_blocks')::int=2 AND (m->>'skipped_columns')::int=8
       AND (m->>'emitted_rows')::int=0 AND (m->>'filter_columns')::int=2
       AND (m#>>'{columns,2,decoded}')::int=2,m::text;
    SELECT array_agg(note ORDER BY ts) INTO x FROM docs_all WHERE '' <> b AND a LIKE '风_';
    ASSERT x=ARRAY['three'];
    ASSERT (sensor_compress.archive_metrics(true)->>'filter_output_rows')::int=1;
END $$;

-- An invalid user-supplied record layout or text program must not reach
-- the tuple builder. This entry point can be used outside of a view.
DO $$ DECLARE bad bigint[]; BEGIN
    FOREACH bad SLICE 1 IN ARRAY ARRAY[[2,9,-1],[2,9,1],[2,8,NULL],[2,11,0],[4,9,0]]::bigint[] LOOP
        BEGIN
            PERFORM * FROM docs_sc_blocks, LATERAL sensor_compress._archive_project(
                payload,ARRAY[]::docs_sc_row[],row_count,decode('0001000100','hex'),
                bad,ARRAY['%']) r(a text,v int);
            RAISE EXCEPTION 'invalid text predicate accepted';
        EXCEPTION WHEN invalid_binary_representation THEN NULL;
        END;
    END LOOP;
    BEGIN
        PERFORM * FROM docs_sc_blocks, LATERAL sensor_compress._archive_project(
            payload,ARRAY[]::docs_sc_row[],row_count,decode('0001000000','hex'),
            NULL,NULL) r(a int);
        RAISE EXCEPTION 'invalid record accepted';
    EXCEPTION WHEN invalid_binary_representation THEN NULL;
    END;
END $$;

SET LOCAL sensor_compress.enable_archive_cache=on;
PREPARE pick(varchar,text) AS SELECT array_agg(note ORDER BY ts)
    FROM docs_all WHERE b LIKE $1 AND a <> $2;
DO $$ DECLARE pattern text; got text[]; m jsonb; BEGIN
    PERFORM sensor_compress.archive_metrics(true);
    FOREACH pattern IN ARRAY ARRAY['中_',NULL,'_','%','','甲','中%'] LOOP
        EXECUTE format('EXECUTE pick(%L,%L)',pattern,'ab') INTO got;
        ASSERT got IS NOT DISTINCT FROM
            (SELECT array_agg(note ORDER BY ts) FROM ref WHERE b LIKE pattern AND a <> 'ab');
    END LOOP;
    EXECUTE 'EXECUTE pick(''%'',NULL)' INTO got;
    ASSERT got IS NULL;
    m:=sensor_compress.archive_metrics(true);
    ASSERT (m->>'filter_blocks')::int=16 AND (m->>'hits')::int>0,m::text;
    FOR i IN 1..4 LOOP
        SELECT array_agg(note ORDER BY ts) INTO got FROM docs_all;
        ASSERT got IS NOT DISTINCT FROM (SELECT array_agg(note ORDER BY ts) FROM ref);
    END LOOP;
    ASSERT (sensor_compress.archive_metrics(true)->>'tuple_hit_rows')::int>0;
    SELECT array_agg(note ORDER BY ts) INTO got FROM docs_all WHERE b <> '甲';
    ASSERT got IS NOT DISTINCT FROM (SELECT array_agg(note ORDER BY ts) FROM ref WHERE b <> '甲');
END $$;
DEALLOCATE pick;
SET LOCAL sensor_compress.enable_archive_cache=off;

-- A nondeterministic collation can equate different bytes. PostgreSQL 18
-- supplies those semantics for both LIKE and inequality.
DO $$ DECLARE x int[]; BEGIN
    IF EXISTS (SELECT FROM pg_collation WHERE collprovider='i') THEN
        CREATE COLLATION pg_temp.sc_casefold
            (provider=icu,locale='und-u-ks-level2',deterministic=false);
        CREATE TEMP TABLE words(ts int, label text COLLATE pg_temp.sc_casefold);
        INSERT INTO words VALUES(1,'Ab'),(2,'ab'),(3,'B');
        CALL sensor_compress.configure_archive('words','ts',0,100,'s');
        ASSERT sensor_compress.compress_expired('words')=3;
        PERFORM sensor_compress.archive_metrics(true);
        SELECT array_agg(ts ORDER BY ts) INTO x FROM words_all WHERE label LIKE 'ab';
        ASSERT x=ARRAY[1,2];
        SELECT array_agg(ts) INTO x FROM words_all WHERE label <> 'ab';
        ASSERT x=ARRAY[3];
        ASSERT (sensor_compress.archive_metrics(true)->>'filter_blocks')::int=0;
    END IF;
END $$;

-- Mixed legacy, columnar and live rows. Include custom escapes and unsupported
-- expressions, grouping, a sort key outside the projection and a LIMIT.
SET LOCAL sensor_compress.enable_columnar_writes=off;
INSERT INTO docs VALUES(15,'ab%','中文',10,'legacy'),(NULL,'ab_','甲',11,'live');
INSERT INTO ref TABLE docs;
DO $$ DECLARE cond text; got text[]; want text[]; BEGIN
    ASSERT sensor_compress.compress_expired('docs')=1;
    FOREACH cond IN ARRAY ARRAY[
        'a LIKE ''ab\%''','a LIKE ''ab!_'' ESCAPE ''!''','b LIKE ''_''',
        'a NOT LIKE ''%b%''','b <> ''中文''','a LIKE ''%'' AND b IS NULL',
        'a LIKE ''ab%'' AND b NOT LIKE ''甲'' AND v>=1',
        'a ILIKE ''A%''','a LIKE ''a%'' OR b IS NULL','upper(a) LIKE ''A%''',
        'a LIKE b','a <> b','a NOT LIKE ''%_''','a LIKE ''_%'' AND random()>=0'] LOOP
        EXECUTE 'SELECT array_agg(note ORDER BY ts) FROM docs_all WHERE '||cond INTO got;
        EXECUTE 'SELECT array_agg(note ORDER BY ts) FROM ref WHERE '||cond INTO want;
        ASSERT got IS NOT DISTINCT FROM want,cond;
    END LOOP;
    SELECT array_agg(note ORDER BY ts) INTO got FROM docs_all WHERE a LIKE '%b%';
    ASSERT got=ARRAY['one','two','five','legacy','live'];
    ASSERT (sensor_compress.archive_metrics(true)->>'legacy')::int>0;
    SELECT array_agg(b ORDER BY b COLLATE "C") INTO got FROM (SELECT b FROM docs_all
        WHERE a <> '' GROUP BY b HAVING count(*)>1) s;
    ASSERT got=ARRAY['中文','甲'];
    SELECT note INTO cond FROM docs_all WHERE a LIKE '%b%' ORDER BY ts LIMIT 1;
    ASSERT cond='one';
    SET LOCAL sensor_compress.enable_archive_late_materialization=off;
    PERFORM sensor_compress.archive_metrics(true);
    SELECT note INTO cond FROM docs_all WHERE a LIKE '%b%' ORDER BY ts LIMIT 1;
    ASSERT cond='one';
    ASSERT (sensor_compress.archive_metrics(true)->>'filter_blocks')::int=0;
    SET LOCAL sensor_compress.enable_archive_late_materialization=on;
    SET LOCAL sensor_compress.enable_archive_projection=off;
    SELECT array_agg(note ORDER BY ts) INTO got FROM docs_all WHERE a LIKE '%b%';
    ASSERT got=ARRAY['one','two','five','legacy','live'];
    ASSERT (sensor_compress.archive_metrics(true)->>'projected_blocks')::int=0;
END $$;

-- On a non-temporary table allow a parallel FunctionScan. The same
-- ordered result must be available with or without workers.
SET LOCAL sensor_compress.enable_archive_projection=on;
SET LOCAL sensor_compress.enable_columnar_writes=on;
SET LOCAL min_parallel_table_scan_size=0;
SET LOCAL parallel_setup_cost=0;
SET LOCAL parallel_tuple_cost=0;
SET LOCAL max_parallel_workers_per_gather=2;
CREATE TABLE sc_text_events(ts int, category text, unused text, message text);
INSERT INTO sc_text_events
    SELECT i,CASE WHEN i%3=0 THEN '' ELSE 'event' END,md5(i::text),'事件'||i
    FROM generate_series(1,256) i;
CREATE TEMP TABLE text_reference AS TABLE sc_text_events;
CALL sensor_compress.configure_archive('sc_text_events','ts',0,4,'s',true);
DO $$ BEGIN ASSERT sensor_compress.compress_expired('sc_text_events')=256; END $$;
ALTER TABLE sc_text_events_sc_blocks SET (parallel_workers=2);
ANALYZE sc_text_events_sc_blocks;
DO $$ DECLARE want int[]; got int[]; BEGIN
    SELECT array_agg(ts ORDER BY ts) INTO want FROM text_reference
        WHERE message LIKE '事件1%' AND category <> '';
    SELECT array_agg(ts ORDER BY ts) INTO got FROM sc_text_events_all
        WHERE message LIKE '事件1%' AND category <> '';
    ASSERT got=want;
    SET LOCAL max_parallel_workers_per_gather=0;
    SELECT array_agg(ts ORDER BY ts) INTO got FROM sc_text_events_all
        WHERE message LIKE '事件1%' AND category <> '';
    ASSERT got=want;
END $$;
-- Disabling text reuse leaves the original PostgreSQL expression in the plan.
SET LOCAL sensor_compress.enable_archive_text_reuse=off;
DO $$ DECLARE plan jsonb; BEGIN
    EXECUTE $q$EXPLAIN (VERBOSE, FORMAT JSON) SELECT regexp_replace(firstcol,'k','t'),
        avg(length(lastcol)) FROM groups_src_all GROUP BY 1$q$ INTO plan;
    ASSERT plan::text NOT LIKE '%_archive_regexp_replace%';
END $$;
SET LOCAL sensor_compress.enable_archive_text_reuse=on;
SET LOCAL sensor_compress.enable_archive_cache=off;
SET LOCAL sensor_compress.enable_archive_timing=on;
CREATE TEMP TABLE urls(ts int, link text);
INSERT INTO urls SELECT i,'https://中文'||(i%3)||'/abc' FROM generate_series(1,60)i;
INSERT INTO urls VALUES (61,NULL),(62,''),(63,'same'),(64,repeat('x',2048));
CREATE TEMP TABLE urls_ref AS TABLE urls;
CALL sensor_compress.configure_archive('urls','ts',0,15,'s',true);
DO $$ BEGIN ASSERT sensor_compress.compress_expired('urls')=64; END $$;
INSERT INTO urls VALUES (NULL,'https://中文2/abc');
INSERT INTO urls_ref TABLE urls;
DO $$ DECLARE stmt text; got text[]; want text[]; row record; m jsonb; BEGIN
    stmt:=$q$SELECT regexp_replace(link,'^https?://([^/]+)/.*$','\1') AS domain,
        avg(length(link)),count(*),min(link) FROM %s WHERE link <> ''
        GROUP BY 1 HAVING count(*)>0 ORDER BY 1$q$;
    FOR row IN EXECUTE format(stmt,'urls_ref') LOOP want:=array_append(want,row::text); END LOOP;
    PERFORM sensor_compress.archive_metrics(true);
    FOR i IN 1..2 LOOP
        got:=NULL;
        FOR row IN EXECUTE format(stmt,'urls_all') LOOP got:=array_append(got,row::text); END LOOP;
        ASSERT got=want AND cardinality(got)=5;
        m:=sensor_compress.archive_metrics(true);
        ASSERT (m->>'regexp_calls')::int=63
           AND (m->>'regexp_hits')::int>0
           AND (m->>'regexp_bypasses')::int=1
           AND (m->>'cache_bytes')::int=0 AND (m->>'text_allocated_bytes')::int>0,m::text;
    END LOOP;
    SET LOCAL sensor_compress.enable_archive_text_reuse=off;
    got:=NULL;
    FOR row IN EXECUTE format(stmt,'urls_all') LOOP got:=array_append(got,row::text); END LOOP;
    ASSERT got=want AND (sensor_compress.archive_metrics(true)->>'regexp_calls')::int=0;
    SET LOCAL sensor_compress.enable_archive_text_reuse=on;
    -- Direct SQL can vary the regex and replacement between calls.
    ASSERT (SELECT bool_and(sensor_compress._archive_regexp_replace('abc',a,b)
           =regexp_replace('abc',a,b)) FROM (VALUES ('a','b'),('b','c'),('a','d')) v(a,b));
    ASSERT sensor_compress._archive_regexp_replace(NULL,'a','b') IS NULL;
    BEGIN
        PERFORM regexp_replace(link,'[','x') FROM urls_all GROUP BY 1;
        RAISE EXCEPTION 'invalid pattern accepted';
    EXCEPTION WHEN invalid_regular_expression THEN NULL;
    END;
    PERFORM sensor_compress.archive_metrics(true);
    -- More distinct inputs than slots. Collisions must never reuse the wrong result.
    ASSERT (SELECT bool_and(sensor_compress._archive_regexp_replace(i::text,'^','x') = 'x'||i)
            FROM generate_series(1,600) i);
    m:=sensor_compress.archive_metrics(true);
    ASSERT (m->>'regexp_bypasses')::int=344 AND (m->>'regexp_hits')::int=0,m::text;
END $$;
ROLLBACK;
\echo archive text filters and projected rows passed
