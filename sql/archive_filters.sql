\set ECHO none
\set ON_ERROR_STOP 1
BEGIN;
SET LOCAL client_min_messages=warning;
SET LOCAL plpgsql.check_asserts=on;
SET LOCAL max_parallel_workers_per_gather=0;
SET LOCAL plan_cache_mode=force_generic_plan;
SET LOCAL TIME ZONE 'Asia/Shanghai';
CREATE EXTENSION sensor_compress VERSION '1.5';
LOAD 'sensor_compress';
CREATE TEMP TABLE readings(
    old int, ts int, device bigint, amount numeric(12,4), sample timestamptz,
    day date, seq smallint, data bytea, note text
);
ALTER TABLE readings DROP COLUMN old;
INSERT INTO readings
SELECT i, CASE i%4 WHEN 0 THEN NULL WHEN 1 THEN -9 WHEN 2 THEN 9 ELSE -9 END,
       CASE WHEN i%3<>0 THEN i/7.0 END, '2010-01-01 00:00+08'::timestamptz+i*interval '1h',
       date '2009-12-31'+i, i-10, int4send(i), CASE WHEN i%7<>0 THEN repeat('读数',i)||i END
FROM generate_series(0,19) i;
CREATE TEMP TABLE reference AS TABLE readings;
CALL sensor_compress.configure_archive('readings','ts',0,10,'s');
DO $$ BEGIN ASSERT sensor_compress.compress_expired('readings')=20; END $$;
ALTER EXTENSION sensor_compress UPDATE TO '1.6';
DO $$ DECLARE x text; BEGIN
    PERFORM sensor_compress.archive_metrics(true);
    SELECT note INTO x FROM readings_all WHERE ts=2;
    ASSERT x=(SELECT note FROM reference WHERE ts=2);
    ASSERT (sensor_compress.archive_metrics(true)->>'filter_blocks')::int=0;
END $$;
CALL sensor_compress.configure_archive('readings','ts',0,10,'s');

-- One filter stream per visited block, even with two bounds on that column.
DO $$ DECLARE m jsonb; vals text[]; BEGIN
    PERFORM sensor_compress.archive_metrics(true);
    SELECT array_agg(note ORDER BY ts) INTO vals FROM readings_all WHERE ts>=8 AND 12>ts;
    ASSERT vals=(SELECT array_agg(note ORDER BY ts) FROM reference WHERE ts>=8 AND ts<12);
    m:=sensor_compress.archive_metrics(true);
    ASSERT (m->>'filter_columns')::int=2 AND (m->>'filter_input_rows')::int=20
       AND (m->>'filter_output_rows')::int=4 AND (m#>>'{columns,8,restored}')::int=4,m::text;
    SELECT array_agg(note) INTO vals FROM readings_all WHERE device=0;
    m:=sensor_compress.archive_metrics(true);
    ASSERT vals IS NULL AND (m->>'empty_blocks')::int=2 AND
       (m->>'skipped_columns')::int=2 AND NOT m->'columns' ? '8',m::text;
END $$;

-- A filter that rejects the block must not touch the last stream.
SAVEPOINT damaged;
UPDATE readings_sc_blocks SET payload=set_byte(payload,length(payload)-1,
    get_byte(payload,length(payload)-1)#1);
DO $$ BEGIN
    PERFORM note FROM readings_all WHERE device=0;
    BEGIN
        PERFORM note FROM readings_all WHERE ts=1;
        RAISE EXCEPTION 'damaged requested stream accepted';
    EXCEPTION WHEN invalid_binary_representation THEN NULL;
    END;
END $$;
ROLLBACK TO damaged;
DO $$ DECLARE bad bigint[]; BEGIN
    FOREACH bad SLICE 1 IN ARRAY ARRAY[[0,3,0],[9,3,0],[3,3,1],[1,0,0],[1,8,0],[NULL,3,0]]::bigint[] LOOP
        BEGIN
            PERFORM sensor_compress._archive_rows(payload,ARRAY[]::readings_sc_row[],
                column_stats,row_count,first_time,last_time,1,decode('0101010101010101','hex'),
                false,bad,0,NULL) FROM readings_sc_blocks;
            RAISE EXCEPTION 'invalid filter accepted';
        EXCEPTION WHEN invalid_binary_representation THEN NULL;
        END;
    END LOOP;
END $$;

-- Generic plans must use the current parameter, including NULL.
SET LOCAL sensor_compress.enable_archive_cache=on;
PREPARE pick(int) AS SELECT array_agg(note ORDER BY ts) FROM readings_all WHERE ts=$1;
DO $$ DECLARE v int; vals text[]; m jsonb; BEGIN
    PERFORM sensor_compress.archive_metrics(true);
    FOREACH v IN ARRAY ARRAY[1,6,7,11,19,NULL,2] LOOP
        EXECUTE format('EXECUTE pick(%L)',v) INTO vals;
        ASSERT vals IS NOT DISTINCT FROM (SELECT array_agg(note) FROM reference WHERE ts=v);
    END LOOP;
    m:=sensor_compress.archive_metrics(true);
    ASSERT (m->>'filter_output_rows')::int=6 AND (m->>'hits')::int>0,m::text;
    SELECT array_agg(note ORDER BY ts) INTO vals FROM readings_all;
    ASSERT vals=(SELECT array_agg(note ORDER BY ts) FROM reference);
    PERFORM sensor_compress.archive_metrics(true);
    EXECUTE 'EXECUTE pick(14)' INTO vals;
    ASSERT vals=ARRAY[NULL::text] AND (sensor_compress.archive_metrics(true)->>'hits')::int>=2;
END $$;
DEALLOCATE pick;
SET LOCAL sensor_compress.enable_archive_cache=off;
DO $$ DECLARE cond text; m jsonb; BEGIN
    FOREACH cond IN ARRAY ARRAY['ts=1 OR ts=2','NOT (ts<2)','ts::numeric=1',
        'ts>1 AND random()>0','device IS DISTINCT FROM 1','upper(note)=''A'''] LOOP
        PERFORM sensor_compress.archive_metrics(true);
        EXECUTE 'SELECT amount FROM readings_all WHERE '||cond;
        m:=sensor_compress.archive_metrics(true);
        ASSERT (m->>'filter_blocks')::int=0,cond;
    END LOOP;
    BEGIN
        CALL sensor_compress.configure_device_index('readings','ts');
        RAISE EXCEPTION 'accepted time as device';
    EXCEPTION WHEN invalid_parameter_value THEN NULL;
    END;
    BEGIN
        CALL sensor_compress.configure_device_index('readings','note');
        RAISE EXCEPTION 'accepted text device';
    EXCEPTION WHEN invalid_parameter_value THEN NULL;
    END;
END $$;

CALL sensor_compress.configure_device_index('readings','device');
PREPARE devices(bigint) AS SELECT array_agg(ts ORDER BY ts) FROM readings_all WHERE $1=device;
DO $$ DECLARE m jsonb; vals int[]; BEGIN
    BEGIN
        CALL sensor_compress.configure_device_index('readings','seq');
        RAISE EXCEPTION 'rebound device';
    EXCEPTION WHEN object_not_in_prerequisite_state THEN NULL;
    END;
    ASSERT (SELECT bool_and(device_ids IS NULL) FROM readings_sc_blocks);
    ASSERT sensor_compress.backfill_device_index('readings',1)=1;
    PERFORM sensor_compress.archive_metrics(true);
    EXECUTE 'EXECUTE devices(0)' INTO vals;
    m:=sensor_compress.archive_metrics(true);
    ASSERT vals IS NULL AND (m->>'blocks')::int=1,m::text;
    EXECUTE 'EXECUTE devices(-9)' INTO vals;
    ASSERT vals=(SELECT array_agg(ts ORDER BY ts) FROM reference WHERE device=-9);
    ASSERT sensor_compress.backfill_device_index('readings',1)=1;
    ASSERT sensor_compress.backfill_device_index('readings')=0;
    ASSERT (SELECT bool_and(device_ids=ARRAY[-9,9]::bigint[]) FROM readings_sc_blocks);
    PERFORM sensor_compress.archive_metrics(true);
    EXECUTE 'EXECUTE devices(0)' INTO vals;
    PERFORM note FROM readings_all WHERE device IN (-2,0,1);
    m:=sensor_compress.archive_metrics(true);
    ASSERT vals IS NULL AND (m->>'blocks')::int=0,m::text;
    EXECUTE 'EXECUTE devices(NULL)' INTO vals;
    ASSERT vals IS NULL;
END $$;
DEALLOCATE devices;
SET LOCAL sensor_compress.enable_archive_device_index=off;
SET LOCAL sensor_compress.enable_archive_late_materialization=off;
DO $$ DECLARE m jsonb; BEGIN
    PERFORM sensor_compress.archive_metrics(true);
    PERFORM ts FROM readings_all WHERE device=0;
    m:=sensor_compress.archive_metrics(true);
    ASSERT (m->>'blocks')::int=2 AND (m->>'filter_blocks')::int=0,m::text;
END $$;
SET LOCAL sensor_compress.enable_archive_device_index=on;
SET LOCAL sensor_compress.enable_archive_late_materialization=on;

-- New device groups, a late batch in the same bucket, legacy bytes and live rows.
CALL sensor_compress.configure_device_index('readings','device',true);
CALL sensor_compress.configure_archive('readings','ts',0,10,'s');
INSERT INTO readings SELECT * FROM reference WHERE ts<10;
DO $$ BEGIN
    ASSERT sensor_compress.compress_expired('readings')=10;
    ASSERT (SELECT count(*) FROM readings_sc_blocks)=5;
    ASSERT (SELECT count(*) FROM readings_sc_blocks WHERE device_ids='{}')=1;
END $$;
SET LOCAL sensor_compress.enable_columnar_writes=off;
INSERT INTO readings(ts,device,note) VALUES
    (2,'-9223372036854775808','min'),(3,'9223372036854775807','max'),(NULL,9,'live');
DO $$ BEGIN ASSERT sensor_compress.compress_expired('readings')=2; END $$;
INSERT INTO reference SELECT * FROM reference WHERE ts<10;
INSERT INTO reference(ts,device,note) VALUES
    (2,'-9223372036854775808','min'),(3,'9223372036854775807','max'),(NULL,9,'live');
DO $$ DECLARE cond text; row record; a text[]; b text[]; n bigint; BEGIN
    FOREACH cond IN ARRAY ARRAY['device IS NULL','device=-9','device IN (9,-9,NULL)',
        'device>=-9 AND device<9','device BETWEEN -9 AND 9 AND ts>=1 AND ts<13',
        'device=''-9223372036854775808''::bigint','device=''9223372036854775807''::bigint',
        'sample>=''2009-12-31 18:00+00''::timestamptz AND sample<''2010-01-01 17:00+08''',
        'day<=date ''2010-01-08'' AND seq>-4','amount IS NOT NULL AND data IS NOT NULL',
        'note IS NULL AND ts>=1','ts>=2 OR device IS NULL','ts IS NULL','device=9 AND ts<50'] LOOP
        a:=NULL; b:=NULL;
        FOR row IN EXECUTE 'SELECT * FROM readings_all WHERE '||cond||' ORDER BY ts,device,note LIMIT 17'
            LOOP a:=array_append(a,row::text); END LOOP;
        FOR row IN EXECUTE 'SELECT * FROM reference WHERE '||cond||' ORDER BY ts,device,note LIMIT 17'
            LOOP b:=array_append(b,row::text); END LOOP;
        ASSERT a IS NOT DISTINCT FROM b,cond;
    END LOOP;
    PERFORM sensor_compress.archive_metrics(true);
    SELECT count(*) INTO n FROM readings_all;
    ASSERT n=33 AND (sensor_compress.archive_metrics(true)->>'placeholders')::int=7;
END $$;
ROLLBACK;
\echo archive row filters and device index tests passed
