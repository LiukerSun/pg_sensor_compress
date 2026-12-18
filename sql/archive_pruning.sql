\set ECHO none
\set ON_ERROR_STOP 1
BEGIN;
SET LOCAL client_min_messages=warning;
SET LOCAL plpgsql.check_asserts=on;
SET LOCAL plan_cache_mode=force_generic_plan;
SET LOCAL TimeZone='UTC';
CREATE EXTENSION sensor_compress;
LOAD 'sensor_compress';
CREATE TEMP TABLE history (ts timestamptz, id bigint, v numeric, f real, label text);
INSERT INTO history
SELECT timestamptz '2000-01-01' + i * interval '1 second', i,
       CASE WHEN i<20 THEN i-3 END, i::real, 'r'||i
FROM generate_series(0,29) i;
INSERT INTO history VALUES (NULL,100,500,100,'hot');
CALL sensor_compress.configure_archive('history','ts',7,10);
CREATE TEMP TABLE baseline AS TABLE history;
DO $$
DECLARE
    predicate text;
    actual text[];
    expected text[];
BEGIN
    ASSERT sensor_compress.compress_expired('history')=30;
    ASSERT (SELECT count(*) FROM history_sc_blocks)=3;
    FOREACH predicate IN ARRAY ARRAY[
        'id=12','12=id','id>12','id>=19','100>=id','id<>28','id<=5 AND id>1',
        'v=0','v<0','v>9','v<>9','v IS NULL','v IS NOT NULL','f>=29::real',
        'ts IS NULL','ts IS NOT NULL','ts=current_timestamp','ts>=now()-interval ''30 days''',
        'ts BETWEEN ''2000-01-01 00:00:09+00'' AND ''2000-01-01 00:00:10+00''',
        'id=6 OR id>=28','id=1 OR label=''r25''','id>20 AND label LIKE ''r%''',
        'id=3 OR (v>10 AND label LIKE ''r%'')','id=counterfeit.id+1',
        'id IS DISTINCT FROM 3','NOT (id<7 OR id>10)','random()>-1','v=1000 OR v IS NULL']
    LOOP
        EXECUTE 'SELECT array_agg(label ORDER BY id) FROM history_all counterfeit WHERE '||predicate INTO actual;
        EXECUTE 'SELECT array_agg(label ORDER BY id) FROM baseline counterfeit WHERE '||predicate INTO expected;
        ASSERT actual IS NOT DISTINCT FROM expected, predicate;
    END LOOP;
END
$$;

-- Poison blocks outside the selected range. Reading even one would fail.
SAVEPOINT before_poison;
UPDATE history_sc_blocks SET payload=''::bytea WHERE first_time<>'2000-01-01 00:00:10+00';
DO $$
DECLARE
    labels text[];
    picked text;
    n bigint;
    cutoff timestamptz := '2000-01-01 00:00:10+00';
    key_id bigint := 16;
BEGIN
    SELECT label INTO picked FROM history_all WHERE ts>=cutoff AND ts<cutoff+interval '10 seconds'
      ORDER BY ts DESC LIMIT 1;
    ASSERT picked='r19';
    SELECT label INTO picked FROM history_all WHERE key_id=id;
    ASSERT picked='r16';
    SELECT label INTO picked FROM history_all WHERE ts=cutoff;
    ASSERT picked='r10';
    SELECT label INTO picked FROM history_all WHERE v BETWEEN 9 AND 10 ORDER BY v LIMIT 1;
    ASSERT picked='r12';
    SELECT array_agg(label ORDER BY id) INTO labels FROM history_all
      WHERE id=11 OR (id>=18 AND id<20 AND label LIKE 'r%');
    ASSERT labels=ARRAY['r11','r18','r19'];
    SELECT count(*) INTO n FROM history_all WHERE id>=10 AND id<20 GROUP BY (id/10);
    ASSERT n=10;
    SELECT label INTO picked FROM history_all WHERE ts IS NULL;
    ASSERT picked='hot';
    SELECT label INTO picked FROM history_all WHERE ts>=now()-interval '1 day';
    ASSERT picked IS NULL;
    SELECT label INTO picked FROM history_all WHERE id>1000;
    ASSERT picked IS NULL;
END
$$;
ROLLBACK TO before_poison;

-- Unknown metadata must keep rows. A partially understood OR cannot prune.
UPDATE history_sc_blocks SET column_stats=NULL WHERE first_time='2000-01-01';
UPDATE history_sc_blocks SET column_stats=column_stats-'id' WHERE first_time='2000-01-01 00:00:10+00';
DO $$ DECLARE actual text[];
BEGIN
    SELECT array_agg(label ORDER BY id) INTO actual FROM history_all WHERE id=2 OR id=12;
    ASSERT actual=ARRAY['r2','r12'];
    SELECT array_agg(label ORDER BY id) INTO actual FROM history_all WHERE id=23 OR label='r1';
    ASSERT actual=ARRAY['r1','r23'];
END $$;
ROLLBACK;
\echo archive block pruning tests passed
