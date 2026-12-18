\set ECHO none
\set ON_ERROR_STOP 1
BEGIN;
SET LOCAL client_min_messages = warning;
SET LOCAL plpgsql.check_asserts = on;
SET LOCAL TimeZone = 'Asia/Shanghai';
CREATE EXTENSION sensor_compress VERSION '1.2';
ALTER EXTENSION sensor_compress UPDATE TO '1.3';

CREATE TEMP TABLE "Event Log" (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    "Event time" timestamptz, created_at timestamptz DEFAULT now(),
    reading float8, raw bytea, doc json, notes text[], total numeric(18,4)
);
CALL sensor_compress.configure_archive('pg_temp."Event Log"', 'Event time', 7, 60);

-- Rows have the same ingestion time. Only the bound column controls retention.
DO $$
DECLARE
    cutoff timestamptz := statement_timestamp() - interval '168 hours';
    original bytea[];
BEGIN
    INSERT INTO "Event Log" ("Event time", reading, raw, doc, notes, total)
    SELECT ts, v, decode('00ff0d','hex'), '{"x":1, "x":2.50}',
           ARRAY[NULL,'a,b',E'"quoted"\n\\test']::text[], 123.4500
    FROM (VALUES
        ('2000-01-01 00:00:00+00'::timestamptz, '-0'::float8),
        ('2000-01-01 00:00:00+00', '5e-324'::float8),
        ('2000-01-01 00:00:59.999999+00', 'Infinity'::float8),
        ('2000-01-01 00:01:00+00', 'NaN'::float8),
        (cutoff - interval '1 microsecond', 42),
        (cutoff, 54), (cutoff + interval '1 microsecond', NULL),
        (NULL, 12), ('infinity', 11), ('-infinity', 10)
    ) AS samples(ts,v);
    SELECT array_agg(record_send(t) ORDER BY id) INTO original FROM "Event Log" t;
    ASSERT NOT EXISTS (SELECT FROM "Event Log_sc_blocks");
    ASSERT sensor_compress.compress_expired('pg_temp."Event Log"',4) = 4;
    ASSERT (SELECT array_agg(row_count ORDER BY first_time) = ARRAY[3,1]
            FROM "Event Log_sc_blocks");
    ASSERT sensor_compress.compress_expired('pg_temp."Event Log"',4) = 1;
    ASSERT sensor_compress.compress_expired('pg_temp."Event Log"',4) = 0;
    ASSERT (SELECT array_agg(id ORDER BY id) = ARRAY[6,7,8,9,10]::bigint[] FROM "Event Log");
    ASSERT (SELECT array_agg(record_send(t) ORDER BY id) = original FROM "Event Log_all" t);
END
$$;

-- A different window applies only to new blocks, including late arrivals.
CALL sensor_compress.configure_archive('pg_temp."Event Log"', 'Event time', 10, 3600);
INSERT INTO "Event Log" ("Event time") VALUES
    ('2000-01-01 00:00:00+00'), ('2000-01-01 00:15:00+00'),
    (now() - interval '8 days');
DO $$
BEGIN
    ASSERT sensor_compress.compress_expired('pg_temp."Event Log"') = 2;
    ASSERT (SELECT row_count = 2 FROM "Event Log_sc_blocks" WHERE block_seconds=3600);
    ASSERT (SELECT count(*) = 3 FROM "Event Log_sc_blocks" WHERE block_seconds=60);
    ASSERT (SELECT count(*) = 13 FROM "Event Log_all");
    ASSERT (SELECT hot_days=10 AND block_seconds=3600 AND time_column='Event time'
            FROM "Event Log_sc_config");
    BEGIN
        CALL sensor_compress.configure_archive('pg_temp."Event Log"', 'created_at', 7, 60);
        RAISE EXCEPTION 'time column changed';
    EXCEPTION WHEN object_not_in_prerequisite_state THEN NULL;
    END;
END
$$;
ALTER TABLE "Event Log" ADD COLUMN added_later integer;
DO $$
BEGIN
    ASSERT (SELECT count(*)=13 FROM "Event Log_all");
    BEGIN
        PERFORM sensor_compress.compress_expired('pg_temp."Event Log"');
        RAISE EXCEPTION 'changed layout accepted';
    EXCEPTION WHEN object_not_in_prerequisite_state THEN NULL;
    END;
END
$$;

CREATE TEMP TABLE local_time (ts timestamp, day date);
CREATE TEMP TABLE daily (day date);
CALL sensor_compress.configure_archive('local_time','ts',2,300);
CALL sensor_compress.configure_archive('daily','day',2,86400);
INSERT INTO daily VALUES (current_date-3), (current_date-2), (NULL);
SET LOCAL TimeZone = 'UTC';
DO $$
DECLARE
    boundary timestamp := (statement_timestamp() - interval '48 hours') AT TIME ZONE 'Asia/Shanghai';
BEGIN
    INSERT INTO local_time(ts) VALUES (boundary - interval '1 microsecond'), (boundary), (NULL);
    ASSERT sensor_compress.compress_expired('local_time')=1;
    ASSERT sensor_compress.compress_expired('daily')=1;
    ASSERT (SELECT count(*)=3 FROM daily_all);
END
$$;

CREATE TEMP TABLE ticks (observed bigint, note text);
DO $$
DECLARE
    cmd text;
BEGIN
    FOREACH cmd IN ARRAY ARRAY[
        'SELECT sensor_compress.compress_expired(''ticks'')',
        'CALL sensor_compress.configure_archive(''ticks'',NULL,1,60)',
        'CALL sensor_compress.configure_archive(''ticks'',''missing'',1,60)',
        'CALL sensor_compress.configure_archive(''ticks'',''note'',1,60)',
        'CALL sensor_compress.configure_archive(''ticks'',''observed'',1,60)',
        'CALL sensor_compress.configure_archive(''ticks'',''observed'',1,60,''x'')',
        'CALL sensor_compress.configure_archive(''ticks'',''observed'',-1,60,''ns'')',
        'CALL sensor_compress.configure_archive(''ticks'',''observed'',1,0,''ns'')',
        'SELECT sensor_compress.compress_expired(''ticks'',0)'
    ] LOOP
        BEGIN
            EXECUTE cmd;
            RAISE EXCEPTION 'invalid settings accepted: %',cmd;
        EXCEPTION WHEN invalid_parameter_value OR undefined_column
            OR object_not_in_prerequisite_state THEN NULL;
        END;
    END LOOP;
END
$$;
CALL sensor_compress.configure_archive('ticks','observed',0,60,'ns');
INSERT INTO ticks VALUES (-9223372036854775808,'min'),(-1,'negative'),(0,'zero'),
    (59999999999,'last'),(60000000000,'first'),(9223372036854775807,'future');
SAVEPOINT trial;
SELECT sensor_compress.compress_expired('ticks') AS moved \gset
ROLLBACK TO trial;
DO $$
BEGIN
    ASSERT (SELECT count(*)=6 FROM ticks);
    ASSERT NOT EXISTS (SELECT FROM ticks_sc_blocks);
    ASSERT sensor_compress.compress_expired('ticks')=5;
    ASSERT (SELECT array_agg(slot ORDER BY slot)=ARRAY[-153722868,-1,0,1]::bigint[]
            FROM ticks_sc_blocks);
    ASSERT (SELECT row_count=2 FROM ticks_sc_blocks WHERE slot=0);
    ASSERT (SELECT count(*)=6 FROM ticks_all);
END
$$;

-- Split large windows. An oversized single row aborts the whole batch.
CREATE TEMP TABLE wide (ts date, body text);
CALL sensor_compress.configure_archive('wide','ts',1,86400);
INSERT INTO wide SELECT '2000-01-01', repeat('x',3000000) FROM generate_series(1,3);
DO $$
BEGIN
    ASSERT sensor_compress.compress_expired('wide')=3;
    ASSERT (SELECT count(*)>1 FROM wide_sc_blocks);
    ASSERT (SELECT sum(length(body))=9000000 FROM wide_all);
    INSERT INTO wide VALUES ('2000-01-02','keep'),('2000-01-03',repeat('y',8388608));
    BEGIN
        PERFORM sensor_compress.compress_expired('wide');
        RAISE EXCEPTION 'oversized row accepted';
    EXCEPTION WHEN program_limit_exceeded THEN NULL;
    END;
    ASSERT (SELECT count(*)=2 FROM wide);
    ASSERT (SELECT sum(row_count)=3 FROM wide_sc_blocks);
END
$$;
ROLLBACK;
\echo relational archive tests passed
