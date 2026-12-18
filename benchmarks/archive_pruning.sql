\set ON_ERROR_STOP on
\if :{?n}
\else
\set n 100000
\endif
\if :{?rounds}
\else
\set rounds 9
\endif
-- Time the executor only. Function Scan's Actual Loops is the number of
-- array decodes for these detail SELECTs (one distinct payload per block).
BEGIN;
LOAD 'sensor_compress';
SET LOCAL TimeZone='UTC';
SET LOCAL client_min_messages=warning;
CREATE TEMP TABLE history (ts timestamptz, id bigint, reading numeric, label text);
INSERT INTO history
SELECT to_timestamp(i),i,i::numeric,'event-'||i FROM generate_series(0,:n-1) i;
CALL sensor_compress.configure_archive('history','ts',7,500);
SELECT sensor_compress.compress_expired('history',:n) AS archived \gset
ANALYZE history;
ANALYZE history_sc_blocks;
CREATE TEMP TABLE config AS SELECT :archived AS archived,:n AS n,:rounds AS rounds;
CREATE TEMP TABLE samples (scenario text, trial int, stats boolean, decoded int, ms numeric);
DO $$
DECLARE
    cfg record;
    test record;
    statement text;
    trial int;
    enabled boolean;
    plan jsonb;
    loops int;
    blocks int;
    mid int;
    expected bigint[];
    got bigint[];
BEGIN
    SELECT * INTO STRICT cfg FROM config;
    SELECT count(*) INTO blocks FROM history_sc_blocks;
    IF cfg.n NOT BETWEEN 5000 AND 100000 OR cfg.archived<>cfg.n OR cfg.n%1000<>0
       OR blocks<>cfg.n/500 OR cfg.rounds<=0 THEN RAISE EXCEPTION 'invalid benchmark input'; END IF;
    mid := cfg.n/2;
    FOR test IN SELECT * FROM (VALUES
        ('time', format('ts>=%L AND ts<%L',to_timestamp(mid-5),to_timestamp(mid+5)),2),
        ('point', format('reading=%s',mid),1),
        ('or', format('id=2 OR id=%s',mid),2),
        ('absent', 'ts>=now()-interval ''1 day''',0),
        ('text', 'label=''event-42''',blocks)) AS t(scenario,predicate,kept)
    LOOP
        statement := 'SELECT id,label FROM history_all WHERE '||test.predicate||' ORDER BY id';
        FOR trial IN 0..cfg.rounds LOOP
            FOREACH enabled IN ARRAY ARRAY[trial%2<>0,trial%2=0] LOOP
                PERFORM set_config('sensor_compress.enable_archive_stats',enabled::text,true);
                IF trial=0 THEN
                    EXECUTE 'SELECT array_agg(id ORDER BY id) FROM history_all WHERE '||test.predicate INTO got;
                    IF NOT enabled THEN expected := got;
                    ELSIF got IS DISTINCT FROM expected THEN
                        RAISE EXCEPTION 'result mismatch for %',test.scenario;
                    END IF;
                END IF;
                EXECUTE 'EXPLAIN (ANALYZE, TIMING OFF, FORMAT JSON) '||statement INTO plan;
                loops := jsonb_path_query_first(plan, '$.** ? (@."Node Type" == "Function Scan")."Actual Loops"')::int;
                IF loops IS DISTINCT FROM (CASE WHEN enabled THEN test.kept ELSE blocks END) THEN
                    RAISE EXCEPTION 'unexpected decode count for % (enabled=%): %',test.scenario,enabled,loops;
                END IF;
                IF trial>0 THEN
                    INSERT INTO samples VALUES(test.scenario,trial,enabled,loops,(plan->0->>'Execution Time')::numeric);
                END IF;
            END LOOP;
        END LOOP;
    END LOOP;
END
$$;
SELECT scenario,stats,decoded,percentile_disc(0.5) WITHIN GROUP(ORDER BY ms) AS median_ms,
       array_agg(ms ORDER BY trial) AS samples_ms
FROM samples GROUP BY scenario,stats,decoded ORDER BY scenario,stats;
ROLLBACK;
