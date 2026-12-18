\set ECHO none
\set ON_ERROR_STOP 1
BEGIN;
SET LOCAL client_min_messages = warning;
SET LOCAL plpgsql.check_asserts = on;
SET LOCAL TimeZone = 'UTC';
CREATE EXTENSION sensor_compress VERSION '1.3';
CREATE TEMP TABLE measures (
    removed int, "at" bigint, small smallint, s int, big bigint, "Total $" numeric(24,3),
    x real, y double precision, missing numeric, label text
);
ALTER TABLE measures DROP COLUMN removed;
CALL sensor_compress.configure_archive('measures','at',7,10,'s');
INSERT INTO measures VALUES
    (0,1,10,9007199254740993,1.001,1.5,9,NULL,'a'),
    (2,2,NULL,9007199254740995,2.002,NULL,12,NULL,'a'),
    (10,3,20,NULL,NULL,2.5,18,NULL,'b');
DO $$ BEGIN ASSERT sensor_compress.compress_expired('measures')=3; END $$;
ALTER EXTENSION sensor_compress UPDATE TO '1.4';
LOAD 'sensor_compress';
SET LOCAL sensor_compress.enable_archive_stats = on;
INSERT INTO measures VALUES (11,NULL,30,0,3.003,3.5,NULL,NULL,'c');
DO $$
BEGIN
    ASSERT sensor_compress.compress_expired('measures')=1;
    ASSERT (SELECT count(*) FROM measures_all)=4;
    BEGIN
        PERFORM sensor_compress.backfill_archive_stats('measures');
        RAISE EXCEPTION 'unconfigured archive accepted';
    EXCEPTION WHEN object_not_in_prerequisite_state THEN NULL;
    END;
END
$$;
CALL sensor_compress.configure_archive('measures','at',7,10,'s');
CALL sensor_compress.configure_archive('measures','at',7,10,'s');
CREATE TEMP TABLE before_fill AS SELECT block_id,payload FROM measures_sc_blocks;
INSERT INTO measures VALUES
    (20,4,40,2,4.004,4.5,21,NULL,'d'),
    (22,5,NULL,4,5.005,5.5,NULL,NULL,'d'),
    (NULL,NULL,100,NULL,NULL,NULL,NULL,NULL,'hot');
DO $$
DECLARE r record;
BEGIN
    ASSERT sensor_compress.compress_expired('measures')=2;
    ASSERT (SELECT count(*) FROM measures_sc_blocks WHERE column_stats IS NULL)=3;
    ASSERT sensor_compress.backfill_archive_stats('measures',1)=1;
    SELECT count(*) AS n,count("at") AS nt,avg(s) AS a,min("at") AS lo,max("at") AS hi
    INTO r FROM measures_all;
    ASSERT r.n=7 AND r.nt=6 AND r.a=40 AND r.lo=0 AND r.hi=22;
    ASSERT sensor_compress.backfill_archive_stats('measures',10)=2;
    ASSERT sensor_compress.backfill_archive_stats('measures')=0;
    ASSERT NOT EXISTS (SELECT * FROM before_fill EXCEPT SELECT block_id,payload FROM measures_sc_blocks);
    ASSERT (SELECT bool_and(column_stats ?& ARRAY['at','small','s','big','Total $','x','y','missing']
                          AND NOT column_stats ? 'label') FROM measures_sc_blocks);
    BEGIN
        PERFORM sensor_compress.backfill_archive_stats('measures',0);
        RAISE EXCEPTION 'invalid batch accepted';
    EXCEPTION WHEN invalid_parameter_value THEN NULL;
    END;
END
$$;

-- Every bound is exercised against an independent row-level reference.
-- Include NULL, gaps, single rows, duplicate time windows and partial blocks.
CREATE TEMP TABLE reference AS SELECT * FROM measures_all;
SET LOCAL plan_cache_mode = force_generic_plan;
DO $$
DECLARE
    l bigint;
    h bigint;
    got record;
    want record;
BEGIN
    FOREACH l IN ARRAY ARRAY[-1,0,1,2,10,11,20,25,NULL] LOOP
        FOREACH h IN ARRAY ARRAY[0,1,5,10,12,21,22,23,NULL] LOOP
            SELECT count(*),count(s),min("at"),max("at"),min(s),max(big),avg("Total $"),sum(s),avg(y)
              INTO got FROM measures_all WHERE "at">=l AND "at"<h;
            SELECT count(*),count(s),min("at"),max("at"),min(s),max(big),avg("Total $"),sum(s),avg(y)
              INTO want FROM reference WHERE "at">=l AND "at"<h;
            ASSERT got IS NOT DISTINCT FROM want;
        END LOOP;
    END LOOP;
    SELECT count(*) AS n, avg(s) AS a, max("at") AS hi INTO got FROM measures_all
      WHERE "at">0 AND "at"<=20;
    ASSERT got.n=4 AND got.a=30 AND got.hi=20;
    SELECT count(DISTINCT label) AS n, avg(s+1) FILTER (WHERE s<>10) AS a
      INTO got FROM measures_all WHERE s>=10;
    ASSERT got.n=5 AND got.a=48.5;
    ASSERT (SELECT count(*) FROM (SELECT label FROM measures_all GROUP BY label) g)=5;
END
$$;

-- Readers need SELECT on the view only. Poison payloads inside a savepoint:
-- any accidental decode of a covered (or excluded) block fails this test.
CREATE ROLE sc_stats_test_reader;
GRANT USAGE ON SCHEMA sensor_compress TO sc_stats_test_reader;
GRANT SELECT ON measures_all TO sc_stats_test_reader;
SAVEPOINT poison;
UPDATE measures_sc_blocks SET payload=''::bytea;
SET LOCAL ROLE sc_stats_test_reader;
DO $$
DECLARE r record;
BEGIN
    ASSERT NOT has_table_privilege(current_user,'measures_sc_blocks','SELECT');
    SELECT count(*) AS n,count(s) AS ns,count("at") AS nt,min("at") AS lo,max("at") AS hi,
           min(small) AS low,max(big) AS high,avg(big) AS a,avg(small) AS b,
           sum(s) AS total,avg("Total $") AS amount,avg(x) AS f,avg(y) AS d,
           count(missing) AS z,min(missing) AS m,max(missing) AS mx,avg(missing) AS ma
      INTO r FROM measures_all;
    ASSERT r.n=7 AND r.ns=5 AND r.nt=6 AND r.lo=0 AND r.hi=22;
    ASSERT r.low=1 AND r.high=9007199254740995 AND r.a=18014398509481994::numeric/5 AND r.b=3;
    ASSERT r.total=200 AND pg_typeof(r.total)='bigint'::regtype AND r.amount=3.003;
    ASSERT r.f=3.5 AND r.d=15 AND r.z=0 AND r.m IS NULL AND r.mx IS NULL AND r.ma IS NULL;
    SELECT count(*) AS n,avg(s) AS a INTO r FROM measures_all WHERE "at">=10 AND "at"<20;
    ASSERT r.n=2 AND r.a=25;
    SELECT count(*) AS n,avg(s) AS a,sum(s) AS total INTO r FROM measures_all WHERE "at">22;
    ASSERT r.n=0 AND r.a IS NULL AND r.total IS NULL;
    SET LOCAL sensor_compress.enable_archive_stats=off;
    BEGIN
        EXECUTE 'SELECT avg(s) FROM measures_all' INTO r;
        RAISE EXCEPTION 'disabled optimization read a corrupt payload';
    EXCEPTION WHEN data_exception OR data_corrupted OR invalid_parameter_value THEN NULL;
    END;
END
$$;
ROLLBACK TO poison;

-- Missing fields force a decode only for that block.
UPDATE measures_sc_blocks SET column_stats=column_stats-'s' WHERE first_time=20;
DO $$ DECLARE a numeric;
BEGIN
    SELECT avg(s) INTO a FROM measures_all;
    ASSERT a=40;
END $$;

CREATE TEMP TABLE daily_stats(ts timestamptz, v double precision);
INSERT INTO daily_stats VALUES ('2000-01-01 00:00:01+00','Infinity'),
    ('2000-01-01 00:00:02+00','NaN'), ('2000-01-02',-3.5);
CALL sensor_compress.configure_archive('daily_stats','ts',7,86400);
DO $$ DECLARE r record;
BEGIN
    ASSERT sensor_compress.compress_expired('daily_stats')=3;
    SELECT min(v) AS lo, max(v) AS hi, avg(v) AS a INTO r FROM daily_stats_all;
    ASSERT r.lo=-3.5 AND r.hi='NaN'::float8 AND r.a='NaN'::float8;
    SELECT min(ts) AS ts, count(*) AS n INTO r FROM daily_stats_all
      WHERE ts>'2000-01-01 00:00:01+00' AND ts<='2000-01-02';
    ASSERT r.ts='2000-01-01 00:00:02+00'::timestamptz AND r.n=2;
END $$;
ROLLBACK;
\echo archive statistics tests passed
