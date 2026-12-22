\set ECHO none
\set ON_ERROR_STOP 1
BEGIN;
SET LOCAL client_min_messages = warning;
SET LOCAL plpgsql.check_asserts = on;
SET LOCAL TimeZone = 'UTC';
CREATE EXTENSION sensor_compress VERSION '1.8.5';
CREATE TEMP TABLE readings (ts timestamptz, device int);
CREATE INDEX readings_ts ON readings(ts);
CALL sensor_compress.configure_archive('readings','ts',1,3600,NULL,true);
CALL sensor_compress.configure_device_index('readings','device',true);
INSERT INTO readings VALUES ('2001-02-03',7);
DO $$ BEGIN ASSERT sensor_compress.compress_expired('readings')=1; END $$;
CREATE TEMP TABLE original AS TABLE readings_sc_blocks;
CREATE TEMP VIEW old_config AS SELECT * FROM readings_sc_config;
ALTER EXTENSION sensor_compress UPDATE TO '1.8.6';

CREATE TEMP TABLE daily(ts timestamptz);
CALL sensor_compress.configure_archive('daily','ts',1);
DO $$ BEGIN
    ASSERT (SELECT hot_days=1 FROM old_config);
    ASSERT (SELECT NOT (to_jsonb(c) ? 'hot_seconds') FROM readings_sc_config c);
    ASSERT sensor_compress.compress_expired('readings')=0;
END $$;
CALL sensor_compress.configure_archive_seconds('readings','ts',hot_seconds=>900);
CALL sensor_compress.configure_device_index('readings','device',true);
DO $$
DECLARE
    cut timestamptz := statement_timestamp() - interval '15 min';
    state record;
    plan json;
BEGIN
    ASSERT (SELECT hot_seconds=900 AND hot_days IS NULL AND on_demand_stats
                   AND group_by_device AND device_column='device' FROM readings_sc_config);
    INSERT INTO readings VALUES (cut,1),(cut - '1 us'::interval,2),(cut - '1 s'::interval,3),
        (NULL,4),('infinity',5),('-infinity',6),(cut + '1 day'::interval,7);
    INSERT INTO daily VALUES (cut - interval '1 second');
    SELECT * INTO state FROM sensor_compress.archive_backlog('readings');
    ASSERT state.cutoff::timestamptz=cut AND state.overdue_seconds=1;
    SET LOCAL enable_seqscan=off;
    EXECUTE 'EXPLAIN (FORMAT JSON) SELECT s.ctid FROM readings s
        WHERE s.ts < $1 AND isfinite(s.ts) ORDER BY s.ts,s.ctid
        LIMIT 1 FOR UPDATE OF s SKIP LOCKED' INTO plan USING cut;
    ASSERT plan::text LIKE '%readings_ts%' AND plan::text LIKE '%Index Cond%', plan::text;
    RESET enable_seqscan;
    ASSERT sensor_compress.compress_expired('daily')=0;
    ASSERT sensor_compress.compress_expired('readings',1)=1;
    ASSERT NOT EXISTS (SELECT FROM readings WHERE device=3);
    BEGIN
        ASSERT sensor_compress.compress_expired('readings')=1;
        RAISE EXCEPTION SQLSTATE 'P9001';
    EXCEPTION WHEN SQLSTATE 'P9001' THEN NULL;
    END;
    ASSERT sensor_compress.compress_expired('readings')=1;
    ASSERT (SELECT oldest IS NULL AND overdue_seconds IS NULL FROM sensor_compress.archive_backlog('readings'));
    ASSERT (SELECT count(*)=5 FROM readings);
    INSERT INTO readings VALUES(cut-interval '1 hour',2);
    ASSERT sensor_compress.compress_expired('readings')=1;
    ASSERT (SELECT count(*)=9 FROM readings_all);
    ASSERT NOT EXISTS (TABLE original EXCEPT TABLE readings_sc_blocks);
END $$;
CALL sensor_compress.configure_archive('readings','ts',2);
DO $$ BEGIN
    ASSERT (SELECT hot_days=2 AND hot_seconds IS NULL AND on_demand_stats FROM readings_sc_config);
    ASSERT (SELECT hot_days=2 FROM old_config);
    ASSERT NOT EXISTS (TABLE original EXCEPT TABLE readings_sc_blocks);
END $$;

SET LOCAL TimeZone = 'Asia/Shanghai';
CREATE TEMP TABLE local_reading(ts timestamp);
CALL sensor_compress.configure_archive_seconds('local_reading','ts',0);
CREATE TEMP TABLE dates(ts date);
CALL sensor_compress.configure_archive_seconds('dates','ts',86400);
SET LOCAL TimeZone = 'America/Los_Angeles';
DO $$
DECLARE
    edge timestamp := statement_timestamp() AT TIME ZONE 'Asia/Shanghai';
    bad bigint;
BEGIN
    INSERT INTO local_reading VALUES(edge),(edge - interval '1 us'),('infinity'),('-infinity');
    ASSERT sensor_compress.compress_expired('local_reading')=1;
    INSERT INTO dates VALUES(edge::date - 1),(edge::date - 2);
    ASSERT (SELECT overdue_seconds=86400 FROM sensor_compress.archive_backlog('dates'));
    ASSERT sensor_compress.compress_expired('dates')=1;
    FOREACH bad IN ARRAY ARRAY[-1, NULL, 8640000001, 9223372036854775807]::bigint[] LOOP
        BEGIN
            CALL sensor_compress.configure_archive_seconds('local_reading','ts',bad);
            RAISE EXCEPTION 'invalid hot_seconds accepted';
        EXCEPTION WHEN invalid_parameter_value THEN NULL;
        END;
    END LOOP;
    BEGIN
        CALL sensor_compress.configure_archive_seconds('dates','ts',900);
        RAISE EXCEPTION 'sub-day date retention accepted';
    EXCEPTION WHEN invalid_parameter_value THEN NULL;
    END;
    BEGIN
        CALL sensor_compress.configure_archive_seconds('local_reading','ts',900,hot_days=>1);
        RAISE EXCEPTION 'ambiguous retention accepted';
    EXCEPTION WHEN undefined_function THEN NULL;
    END;
END $$;

DO $$
DECLARE
    unit text;
    scale bigint;
    edge bigint;
    tab regclass;
    state record;
BEGIN
    FOREACH unit IN ARRAY ARRAY['s','ms','us','ns'] LOOP
        scale := CASE unit WHEN 's' THEN 1 WHEN 'ms' THEN 1000
                 WHEN 'us' THEN 1000000 ELSE 1000000000 END;
        edge := ceil((extract(epoch FROM statement_timestamp()) - 900) * scale)::bigint;
        EXECUTE format('CREATE TEMP TABLE unix_%s(ts bigint)',unit);
        tab := ('unix_'||unit)::regclass;
        CALL sensor_compress.configure_archive_seconds(tab,'ts',900,60,unit);
        EXECUTE format('INSERT INTO %s VALUES ($1-1),($1),($1+1),(NULL)',tab) USING edge;
        SELECT * INTO state FROM sensor_compress.archive_backlog(tab);
        ASSERT state.oldest::bigint=edge-1 AND state.cutoff::bigint=edge;
        ASSERT sensor_compress.compress_expired(tab)=1;
        ASSERT (SELECT oldest IS NULL FROM sensor_compress.archive_backlog(tab));
        CALL sensor_compress.configure_archive_seconds(tab,'ts',8640000000,60,unit);
        ASSERT (SELECT cutoff::bigint<0 FROM sensor_compress.archive_backlog(tab));
    END LOOP;
END $$;
ROLLBACK;
\echo archive window checks passed
