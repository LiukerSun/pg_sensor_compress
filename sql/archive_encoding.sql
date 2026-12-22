\set ECHO none
\set ON_ERROR_STOP 1
BEGIN;
SET LOCAL client_min_messages = warning;
SET LOCAL plpgsql.check_asserts = on;
SET LOCAL max_parallel_workers_per_gather = 0;
CREATE EXTENSION sensor_compress VERSION '1.8.6';
LOAD 'sensor_compress';
CREATE TEMP TABLE vectors(ts bigint, flag boolean, v smallint, n int, f float8, c varchar, note text);
INSERT INTO vectors
    SELECT i,i%2=0,i%123,i-200,CASE WHEN i=7 THEN '-0'::float8 ELSE i/13.0 END,
        CASE i%6 WHEN 0 THEN '' WHEN 1 THEN repeat('x',126) WHEN 2 THEN repeat('y',127)
             WHEN 3 THEN repeat('风',3000) ELSE 's'||i END,
        CASE WHEN i%7<>0 THEN 'n'||i END
    FROM generate_series(1,300) i;
CREATE TEMP TABLE original AS TABLE vectors;
CALL sensor_compress.configure_archive('vectors','ts',0,1000,'s');
DO $$ BEGIN ASSERT sensor_compress.compress_expired('vectors',100)=100; END $$;
ALTER EXTENSION sensor_compress UPDATE TO '1.8.7';

-- Old, fast and compact blocks share a view. No codec-specific read setting.
DO $$
DECLARE
    items vectors[];
    regular bytea;
    compact bytea;
    m jsonb;
BEGIN
    SELECT array_agg(src ORDER BY ts) INTO items FROM vectors src;
    ASSERT current_setting('sensor_compress.archive_compression')='balanced';
    regular:=sensor_compress._verified_columns(items);
    SET LOCAL sensor_compress.archive_compression=fast;
    ASSERT sensor_compress.compress_expired('vectors',100)=100;
    SET LOCAL sensor_compress.archive_compression=compact;
    PERFORM sensor_compress.archive_metrics(true);
    compact:=sensor_compress._verified_columns(items);
    m:=sensor_compress.archive_metrics(true);
    ASSERT length(compact)<=length(regular)
        AND (m->>'compression_trials')::int=14
        AND (m->>'compression_saved_bytes')::int=length(regular)-length(compact),m::text;
    ASSERT sensor_compress.compress_expired('vectors')=100;
    SET LOCAL sensor_compress.archive_compression=balanced;
    ASSERT (SELECT array_agg(record_send(t) ORDER BY ts) FROM vectors_all t) =
           (SELECT array_agg(record_send(t) ORDER BY ts) FROM original t);
    BEGIN
        SET LOCAL sensor_compress.archive_compression=unknown;
        RAISE EXCEPTION 'unknown policy accepted';
    EXCEPTION WHEN invalid_parameter_value THEN NULL;
    END;
END $$;

-- Vary alignment of the last field, mix compact vectors and source row
-- indices, switch off the path and verify the bytes of every output field.
DO $$
DECLARE
    stmt text;
    got bytea[];
    want bytea[];
    m jsonb;
    enabled boolean;
BEGIN
    FOREACH enabled IN ARRAY ARRAY[true,false] LOOP
        PERFORM set_config('sensor_compress.enable_archive_fast_output',enabled::text,true);
        FOREACH stmt IN ARRAY ARRAY[
            'SELECT ts,flag,v,n,f,c FROM %s ORDER BY ts',
            'SELECT ts,v,c FROM %s WHERE c <> '''' ORDER BY ts',
            'SELECT ts,flag,c FROM %s ORDER BY ts',
            'SELECT ts,flag,v,n,f FROM %s ORDER BY ts',
            'SELECT ts,c FROM %s WHERE ts >= 55 AND ts < 244 ORDER BY ts',
            'SELECT c FROM %s ORDER BY c'] LOOP
            stmt:=regexp_replace(stmt,'^SELECT (.*) FROM (.*) ORDER BY (.*)$',
                'SELECT array_agg(record_send(ROW(\1)) ORDER BY \3) FROM \2');
            EXECUTE format(stmt,'original') INTO want;
            PERFORM sensor_compress.archive_metrics(true);
            EXECUTE format(stmt,'vectors_all') INTO got;
            m:=sensor_compress.archive_metrics(true);
            ASSERT got=want,stmt;
            ASSERT ((m->>'fast_output_rows')::int>0)=enabled,stmt||m;
        END LOOP;
    END LOOP;
    SET LOCAL sensor_compress.enable_archive_fast_output=on;
    PERFORM sensor_compress.archive_metrics(true);
    PERFORM ts,note FROM vectors_all;
    ASSERT (sensor_compress.archive_metrics(true)->>'fast_output_rows')::int=0;
END $$;

-- Deterministically fill a set, promote its oldest member, insert a ninth
-- key and check that only the least recently used key was evicted.
DO $$
DECLARE
    keys text[];
    m jsonb;
    values_out text[];
    want text[];
BEGIN
    SELECT array_agg(s) INTO keys FROM (
        SELECT i::text AS s FROM generate_series(1,10000) i
        WHERE (hashtext(i::text)::bigint & 4294967295)%116=0 ORDER BY i LIMIT 9
    ) x;
    ASSERT cardinality(keys)=9;
    PERFORM sensor_compress.archive_metrics(true);
    SELECT array_agg(sensor_compress._archive_regexp_replace(keys[i],'^','x') ORDER BY pos),
           array_agg('x'||keys[i] ORDER BY pos)
        INTO values_out,want FROM unnest(ARRAY[1,2,3,4,5,6,7,8,1,9,1,2])
             WITH ORDINALITY x(i,pos);
    m:=sensor_compress.archive_metrics(true);
    ASSERT values_out=want AND (m->>'regexp_hits')::int=2,m::text;
    ASSERT (SELECT bool_and(sensor_compress._archive_regexp_replace(s,'a','b')=regexp_replace(s,'a','b'))
            FROM (SELECT repeat('a',i%513) AS s FROM generate_series(0,2048) i) v);
    m:=sensor_compress.archive_metrics(true);
    ASSERT (m->>'text_allocated_bytes')::int<=132*1024,m::text;
END $$;

-- Successful anchored captures may share a prefix. Unmatched inputs,
-- a whole-match replacement, optional delimiters and unrestricted captures
-- must preserve suffixes exactly. Force the same inputs through both paths.
DO $$
DECLARE
    pattern text;
    replacement text;
    got text[];
    want text[];
    m jsonb;
BEGIN
    FOREACH pattern IN ARRAY ARRAY[
        '^https?://(?:www\.)?([^/]+)/.*$', '^([^:]+):.*$', '^([^,]*),.*$',
        '^([^:]+):?foo:.*$', '^([^:]+)(:foo)?:.*$', '^(.*):.*$',
        '^(.+?)/.*$', '^([^/]+)/(.+)$', '^(([^:]+):.*)$',
        '^([^:]+):.*$|x', '^(?:[^:]+:)?([^:]+):.*$'] LOOP
        FOREACH replacement IN ARRAY ARRAY['\1','k=\1','\&','\1\2','\\',''] LOOP
            PERFORM sensor_compress.archive_metrics(true);
            EXECUTE format($sql$
                SELECT array_agg(sensor_compress._archive_regexp_replace(input,%1$L,%2$L) ORDER BY pos),
                       array_agg(regexp_replace(input,%1$L,%2$L) ORDER BY pos)
                FROM unnest(ARRAY['a:b','a:c','a:foo:z','a:foo:b','a:','a::b','a:b:c',
                     'a/foo','a/bar/baz','x,y','x,z','x,','',NULL,',z',',q','a',E'a:\n',
                     'http://www.example/a','http://www.example/b','http://www.example/',
                     'https://云/甲','https://云/乙','xyz://bad/first','xyz://bad/second',
                     'https://no-slash','https:///a','https:///b']) WITH ORDINALITY v(input,pos)
                $sql$,pattern,replacement) INTO got,want;
            ASSERT got IS NOT DISTINCT FROM want,pattern||replacement;
            m:=sensor_compress.archive_metrics(true);
            IF replacement='\1' AND pattern IN ('^https?://(?:www\.)?([^/]+)/.*$',
                                                    '^([^:]+):.*$', '^([^,]*),.*$') THEN
                ASSERT (m->>'regexp_prefix_hits')::int>0,m::text;
            ELSIF replacement='\&' OR pattern IN ('^(.*):.*$','^([^:]+)(:foo)?:.*$',
                                                   '^([^:]+):?foo:.*$','^([^:]+):.*$|x') THEN
                ASSERT (m->>'regexp_prefix_keys')::int=0,m::text;
            END IF;
        END LOOP;
    END LOOP;
END $$;

-- The append shortcut must keep the old ordering, splitting, policy,
-- strict validation and INSERT RETURNING behavior (including triggers).
CALL sensor_compress.create_store('pg_temp','packets');
DO $$
DECLARE
    t bigint[];
    v float8[];
    policy text;
BEGIN
    FOREACH policy IN ARRAY ARRAY['auto','seek','legacy'] LOOP
        TRUNCATE packets;
        t:=ARRAY[0,1,1,2];
        v:=ARRAY['-0'::float8,1,-1,'NaN'::float8];
        ASSERT sensor_compress.append('packets',1,t,v,policy)=4;
        ASSERT (SELECT point_count=4 AND lo_ns=0 AND hi_ns=2
                     AND payload=sensor_compress.pack(t,v,policy) FROM packets);
        ASSERT sensor_compress.append('packets',2,ARRAY[3,1,1,2],v,policy)=4;
        ASSERT (SELECT array_agg(value)=ARRAY[1,-1]::float8[]
                FROM sensor_compress.read('packets',2,1));
        ASSERT sensor_compress.append('packets',3,ARRAY[9999999999,10000000000],
                                       ARRAY[1,2]::float8[],policy)=2;
        ASSERT (SELECT count(*)=2 FROM packets WHERE stream_id=3);
        ASSERT sensor_compress.append('packets',4,'[0:1]={2,3}'::bigint[],
                                       ARRAY[1,2]::float8[],policy)=2;
        ASSERT sensor_compress.append('packets',5,array_fill(1::bigint,ARRAY[257]),
                                       array_fill(2::float8,ARRAY[257]),policy)=257;
        ASSERT (SELECT count(*)=2 FROM packets WHERE stream_id=5);
    END LOOP;
    BEGIN
        PERFORM sensor_compress.append('packets',6,ARRAY[1,2],ARRAY[1,NULL]::float8[]);
        RAISE EXCEPTION 'NULL accepted';
    EXCEPTION WHEN invalid_parameter_value THEN NULL;
    END;
    ASSERT NOT EXISTS (SELECT FROM packets WHERE stream_id=6);
END $$;
CREATE FUNCTION pg_temp.suppress() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN RETURN NULL; END $$;
CREATE TRIGGER suppress BEFORE INSERT ON packets FOR EACH ROW EXECUTE FUNCTION pg_temp.suppress();
DO $$ BEGIN ASSERT sensor_compress.append('packets',8,ARRAY[3],ARRAY[1.5]::float8[])=0; END $$;

-- Exercise packed byte tails, regular and irregular gaps, noisy ramps,
-- signed zero and a partial segment at the end of the longest block.
DO $$
DECLARE
    n int;
    ts bigint[];
    vals float8[];
    b bytea;
BEGIN
    FOREACH n IN ARRAY ARRAY[1,2,3,15,16,17,63,64,65,127,255,256,257,2047,2048] LOOP
        SELECT array_agg(i::bigint*10000+(i%7) ORDER BY i),
               array_agg(CASE WHEN i%67=0 THEN '-0'::float8
                         ELSE (i*27 + (i%13)*(i%29))/1000000.0 END ORDER BY i)
            INTO ts,vals FROM generate_series(1,n) i;
        b:=sensor_compress.pack(ts,vals,'seek');
        ASSERT (SELECT count(*)=n AND bool_and(t=ts[j] AND float8send(v)=float8send(vals[j]))
                FROM sensor_compress.unpack(b) WITH ORDINALITY u(t,v,j));
    END LOOP;
END $$;
ROLLBACK;
\echo archive encoding checks passed
