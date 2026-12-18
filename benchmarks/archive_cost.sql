\set ON_ERROR_STOP on
-- Run in an empty database. Compare the two paths of the same 1.4 binary.
-- A binding created before the update has no column_stats until reconfigured.
BEGIN;
SET LOCAL TimeZone='UTC';
SET LOCAL client_min_messages=warning;
CREATE EXTENSION sensor_compress VERSION '1.3';
CREATE TEMP TABLE fixture AS
SELECT timestamptz '2000-01-01' + i * interval '4 seconds' AS ts,
       (CASE WHEN i%13<>0 THEN (i%12345-6200)/1000.0 END)::numeric(16,3) AS reading,
       i::bigint AS counter
FROM generate_series(0,99999) i;
CREATE TEMP TABLE legacy (LIKE fixture);
CALL sensor_compress.configure_archive('legacy','ts',7,3600);
ALTER EXTENSION sensor_compress UPDATE TO '1.4';
CREATE TEMP TABLE current_binding (LIKE fixture);
CALL sensor_compress.configure_archive('current_binding','ts',7,3600);
CREATE TEMP TABLE timings (trial int, stats boolean, ms numeric);
DO $$
DECLARE
    enabled boolean;
    target regclass;
    started timestamptz;
    n bigint;
    elapsed numeric;
BEGIN
    FOR trial IN 0..9 LOOP
        TRUNCATE legacy,current_binding,legacy_sc_blocks,current_binding_sc_blocks RESTART IDENTITY;
        FOREACH enabled IN ARRAY ARRAY[trial%2=0,trial%2<>0] LOOP
            target := CASE WHEN enabled THEN 'current_binding' ELSE 'legacy' END;
            EXECUTE format('INSERT INTO %s TABLE fixture',target);
            started := clock_timestamp();
            n := sensor_compress.compress_expired(target,100000);
            elapsed := 1000*extract(epoch FROM clock_timestamp()-started);
            IF n<>100000 THEN
                RAISE EXCEPTION 'unexpected archived row count %',n;
            END IF;
            IF trial>0 THEN
                INSERT INTO timings VALUES(trial,enabled,elapsed);
            END IF;
        END LOOP;
        IF EXISTS (SELECT FROM legacy_sc_blocks l FULL JOIN current_binding_sc_blocks c USING(slot)
                   WHERE l.payload IS DISTINCT FROM c.payload OR c.column_stats IS NULL) THEN
            RAISE EXCEPTION 'compressed blocks differ';
        END IF;
    END LOOP;
END
$$;
SELECT stats,percentile_disc(0.5) WITHIN GROUP(ORDER BY ms) AS median_ms,
       array_agg(ms ORDER BY trial) AS samples_ms
FROM timings GROUP BY stats ORDER BY stats;
ROLLBACK;
