\set ON_ERROR_STOP on
\if :{?n}
\else
\set n 100000
\endif
\if :{?rounds}
\else
\set rounds 9
\endif
-- Execute against an isolated test database. Only temporary tables survive
-- long enough for the measurements. The extension must already be installed.
BEGIN;
LOAD 'sensor_compress';
SET LOCAL TimeZone='UTC';
SET LOCAL plpgsql.check_asserts=on;
CREATE TEMP TABLE bench_events (ts timestamptz, reading numeric(16,3), counter bigint);
INSERT INTO bench_events
SELECT timestamptz '2000-01-01' + i * interval '4 seconds',
       CASE WHEN i%13<>0 THEN (i%12345-6200)/1000.0 END, i
FROM generate_series(0,:n-1) i;
INSERT INTO bench_events
SELECT now() + i * interval '1 second', i/10.0, -i FROM generate_series(1,:n/20) i;
CALL sensor_compress.configure_archive('bench_events','ts',7,3600);
SELECT sensor_compress.compress_expired('bench_events',:n) AS archived \gset
ANALYZE bench_events;
ANALYZE bench_events_sc_blocks;
SELECT count(*) AS blocks, sum(row_count) AS rows, sum(pg_column_size(column_stats)) AS stats_bytes
FROM bench_events_sc_blocks;
CREATE TEMP TABLE settings AS SELECT :n AS n, :rounds AS rounds, :archived AS archived;
CREATE TEMP TABLE timings (scenario text, trial int, stats boolean, ms numeric);
DO $$
DECLARE
    cfg record;
    test record;
    statement text;
    plan json;
    trial int;
    enabled boolean;
    started timestamptz;
    elapsed numeric;
    actual record;
    expected record;
BEGIN
    SELECT * INTO STRICT cfg FROM settings;
    ASSERT cfg.n BETWEEN 5000 AND 100000 AND cfg.n=cfg.archived AND cfg.rounds>0;
    FOR test IN SELECT * FROM (VALUES
        ('all', '', true),
        ('range', ' WHERE ts >= ''2000-01-01 00:14:11+00'' AND ts < ''2000-01-01 05:32:19+00''', true),
        ('fallback', ' WHERE counter%17=2', false)) AS t(scenario, predicate, fast)
    LOOP
        statement := 'SELECT count(*),count(reading),min(reading),max(reading),avg(reading),avg(counter) FROM bench_events_all'
                     || test.predicate;
        PERFORM set_config('sensor_compress.enable_archive_stats','off',true);
        EXECUTE statement INTO expected;
        FOR trial IN 0..cfg.rounds LOOP
            FOREACH enabled IN ARRAY ARRAY[trial%2=0,trial%2<>0] LOOP
                PERFORM set_config('sensor_compress.enable_archive_stats',enabled::text,true);
                IF trial=0 THEN
                    EXECUTE 'EXPLAIN (VERBOSE, COSTS OFF, FORMAT JSON) ' || statement INTO plan;
                    IF (position('__sc_partial_' IN plan::text)>0)<>(enabled AND test.fast) THEN
                        RAISE EXCEPTION 'unexpected plan for %, enabled=%',test.scenario,enabled;
                    END IF;
                END IF;
                started := clock_timestamp();
                EXECUTE statement INTO actual;
                elapsed := 1000*extract(epoch FROM clock_timestamp()-started);
                IF actual IS DISTINCT FROM expected THEN
                    RAISE EXCEPTION 'result mismatch for %, enabled=%',test.scenario,enabled;
                END IF;
                IF trial>0 THEN
                    INSERT INTO timings VALUES(test.scenario,trial,enabled,elapsed);
                END IF;
            END LOOP;
        END LOOP;
    END LOOP;
END
$$;
SELECT scenario,stats,percentile_disc(0.5) WITHIN GROUP(ORDER BY ms) AS median_ms,
       array_agg(ms ORDER BY trial) AS samples_ms
FROM timings GROUP BY scenario,stats ORDER BY scenario,stats;
ROLLBACK;
