\set ECHO none
\set ON_ERROR_STOP 1
BEGIN;
SET LOCAL client_min_messages=warning;
SET LOCAL plpgsql.check_asserts=on;
CREATE EXTENSION sensor_compress;
LOAD 'sensor_compress';
CREATE ROLE sc_feature_owner NOLOGIN;
CREATE ROLE "sc View" NOLOGIN;
CREATE ROLE sc_other NOLOGIN;
CREATE SCHEMA feature AUTHORIZATION sc_feature_owner;
GRANT USAGE ON SCHEMA sensor_compress,feature TO sc_feature_owner,"sc View",sc_other;
SET LOCAL ROLE sc_feature_owner;
SET LOCAL search_path=feature,pg_catalog;
CREATE TABLE samples ("when" bigint, project text, device int, seq bigint, val text,
    PRIMARY KEY(project,device,seq));
CALL sensor_compress.configure_archive_seconds('samples','when',5,60,'s');
INSERT INTO samples VALUES (2,'a',7,1,'a1'),(3,'b',7,1,'b1'),(4,'a',7,2,'a2');
DO $$ BEGIN ASSERT sensor_compress.compress_expired('samples')=3; END $$;
INSERT INTO samples VALUES (4,'a',7,3,'a3'),(NULL,'a',8,4,'no time');
CALL sensor_compress.configure_archive_features('samples');
DO $$
BEGIN
    ASSERT NOT EXISTS (SELECT FROM pg_trigger WHERE tgrelid='samples'::regclass AND NOT tgisinternal);
    ASSERT NOT (SELECT relrowsecurity FROM pg_class WHERE oid='samples'::regclass);
    ASSERT to_regclass('samples_sc_opts') IS NULL AND to_regclass('samples_latest') IS NULL
       AND to_regclass('samples_sc_keys') IS NULL AND to_regclass('samples_sc_acl') IS NULL;
    ASSERT (SELECT count(*)=5 FROM samples_all);
    BEGIN
        CALL sensor_compress.configure_archive_features('samples','project','{device,seq}','{device}','bad');
        RAISE EXCEPTION 'bad tie accepted';
    EXCEPTION WHEN undefined_column THEN NULL;
    END;
    ASSERT to_regclass('samples_sc_acl') IS NULL;
    ASSERT NOT (SELECT relrowsecurity FROM pg_class WHERE oid='samples'::regclass);
END
$$;

-- Existing cold and live rows are seeded under one lock, with no payload rewrite.
CREATE TEMP TABLE before_blocks AS SELECT block_id,payload FROM samples_sc_blocks;
CALL sensor_compress.configure_archive_features('samples','project','{device,seq}','{device}','seq');
CALL sensor_compress.configure_archive_features('samples','project','{device,seq}','{device}','seq');
CALL sensor_compress.configure_device_index('samples','device',true);
CALL sensor_compress.configure_archive('samples','when',0,120,'s');
CALL sensor_compress.configure_archive_seconds('samples','when',1,60,'s',true);
DO $$
BEGIN
    ASSERT (SELECT project_column='project' AND dedup_columns='{project,device,seq}'::text[]
        AND latest_columns='{project,device}'::text[] AND dedup_ranges FROM samples_sc_opts);
    ASSERT (SELECT array_agg(val ORDER BY project)=ARRAY['a3','b1'] FROM samples_latest);
    ASSERT NOT EXISTS ((SELECT block_id,payload FROM samples_sc_blocks) EXCEPT TABLE before_blocks);
    ASSERT (SELECT count(*)=5 FROM samples_all);
    BEGIN
        INSERT INTO samples VALUES (100,'a',7,1,'retry') ON CONFLICT DO NOTHING;
        RAISE EXCEPTION 'cold replay accepted';
    EXCEPTION WHEN unique_violation THEN NULL;
    END;
    ASSERT (SELECT val='a3' FROM samples_latest WHERE project='a');
    ASSERT sensor_compress.compress_expired('samples')=1;
    ASSERT (SELECT count(*)=2 FROM samples_latest);
    BEGIN
        UPDATE samples SET val='new';
        RAISE EXCEPTION 'update accepted';
    EXCEPTION WHEN feature_not_supported THEN NULL;
    END;
    BEGIN
        DELETE FROM samples;
        RAISE EXCEPTION 'delete accepted';
    EXCEPTION WHEN feature_not_supported THEN NULL;
    END;
    BEGIN
        TRUNCATE samples;
        RAISE EXCEPTION 'truncate accepted';
    EXCEPTION WHEN feature_not_supported THEN NULL;
    END;
END
$$;
INSERT INTO samples_sc_acl VALUES ('a','"sc View"',true),('b','sc_other',false);
GRANT SELECT, INSERT ON samples TO "sc View",sc_other;
GRANT SELECT ON samples_all,samples_latest,samples_sc_blocks,samples_sc_keys TO "sc View",sc_other;
SET LOCAL ROLE "sc View";
INSERT INTO samples VALUES (1,'a',7,8,'old'),(7,'a',7,9,'new'),(7,'a',7,10,'tie');
PREPARE visible AS SELECT count(*) FROM samples_all;
DO $$
BEGIN
    ASSERT (SELECT count(*)=4 AND bool_and(project='a') FROM samples);
    ASSERT (SELECT count(*)=7 AND bool_and(project='a') FROM samples_all);
    ASSERT (SELECT count(*)=1 AND min(val)='tie' FROM samples_latest);
    ASSERT NOT EXISTS (SELECT FROM samples_sc_blocks);
    ASSERT NOT EXISTS (SELECT FROM samples_sc_keys);
    ASSERT (SELECT count(*)=1 FROM samples_sc_acl);
    BEGIN
        INSERT INTO samples VALUES (77,'b',7,11,'unauthorized');
        RAISE EXCEPTION 'cross-project insert accepted';
    EXCEPTION WHEN insufficient_privilege THEN NULL;
    END;
    BEGIN
        CALL sensor_compress.configure_archive_features('samples',disable_project=>true);
        RAISE EXCEPTION 'nonowner configuration accepted';
    EXCEPTION WHEN insufficient_privilege THEN NULL;
    END;
END
$$;
DO $$ DECLARE n int; BEGIN EXECUTE 'EXECUTE visible' INTO n; ASSERT n=7; END $$;
SET LOCAL ROLE sc_other;
DO $$
DECLARE n int;
BEGIN
    EXECUTE 'EXECUTE visible' INTO n; ASSERT n=1;
    ASSERT NOT EXISTS (SELECT FROM samples);
    ASSERT (SELECT val='b1' FROM samples_latest);
    ASSERT (SELECT count(*)=1 AND min(project)='b' FROM samples_all);
    BEGIN
        INSERT INTO samples VALUES (99,'b',7,12,'blocked');
        RAISE EXCEPTION 'read-only access accepted write';
    EXCEPTION WHEN insufficient_privilege THEN NULL;
    END;
END
$$;
DEALLOCATE visible;
SET LOCAL ROLE sc_feature_owner;
DELETE FROM samples_sc_acl WHERE project_id='a';
SET LOCAL ROLE "sc View";
DO $$ BEGIN
    ASSERT NOT EXISTS (SELECT FROM samples);
    ASSERT NOT EXISTS (SELECT FROM samples_all);
    ASSERT NOT EXISTS (SELECT FROM samples_latest);
END $$;
SET LOCAL ROLE sc_feature_owner;
DO $$ BEGIN
    BEGIN
        CALL sensor_compress.configure_archive_features('samples',disable_project=>true);
        RAISE EXCEPTION 'downgraded security with outstanding grants';
    EXCEPTION WHEN insufficient_privilege THEN NULL;
    END;
END $$;
REVOKE ALL ON samples,samples_all,samples_latest,samples_sc_blocks,samples_sc_keys FROM "sc View",sc_other;
CALL sensor_compress.configure_archive_features('samples',disable_project=>true);
CALL sensor_compress.configure_archive_features('samples',dedup_columns=>'{}');
INSERT INTO samples VALUES (1,'a',7,1,'old resend');
DO $$ BEGIN
    ASSERT (SELECT val='tie' FROM samples_latest WHERE project='a');
    ASSERT to_regclass('samples_sc_acl') IS NULL AND to_regclass('samples_sc_keys') IS NULL;
END $$;
CALL sensor_compress.configure_archive_features('samples',latest_columns=>'{}');
DO $$ BEGIN
    ASSERT to_regclass('samples_sc_opts') IS NULL AND to_regclass('samples_latest') IS NULL;
    ASSERT NOT EXISTS (SELECT FROM pg_trigger WHERE tgrelid='samples'::regclass AND NOT tgisinternal);
    ASSERT (SELECT count(*)=9 FROM samples_all);
    BEGIN
        CALL sensor_compress.configure_archive_features('samples',dedup_columns=>'{project,device,seq}');
        RAISE EXCEPTION 'preexisting duplicates accepted';
    EXCEPTION WHEN unique_violation THEN NULL;
    END;
    ASSERT to_regclass('samples_sc_keys') IS NULL;
END $$;

-- No source index. A duplicate aborts the entire batch even in an empty bucket.
CREATE TEMP TABLE receipts(ts int, msg bigint, body text);
CALL sensor_compress.configure_archive('receipts','ts',0,60,'s');
CALL sensor_compress.configure_archive_features('receipts',dedup_columns=>'{msg}');
INSERT INTO receipts VALUES (1,-9223372036854775808,'min'),(2,9223372036854775807,'max'),
    (3,-1,'negative'),(4,0,'zero'),(5,4095,'end'),(6,4096,'start'),(7,2,'gap');
DO $$
DECLARE k bigint;
BEGIN
    ASSERT sensor_compress.compress_expired('receipts')=7;
    FOREACH k IN ARRAY ARRAY['-9223372036854775808'::bigint,9223372036854775807,-1,0,4095,4096,2] LOOP
        BEGIN
            INSERT INTO receipts VALUES (9,k,'repeat');
            RAISE EXCEPTION 'repeated %',k;
        EXCEPTION WHEN unique_violation THEN NULL;
        END;
    END LOOP;
    BEGIN
        INSERT INTO receipts VALUES (11,1,'would fit'),(12,9000,'new'),(13,9000,'duplicate');
        RAISE EXCEPTION 'same batch duplicate accepted';
    EXCEPTION WHEN unique_violation THEN NULL;
    END;
    BEGIN
        INSERT INTO receipts VALUES (11,NULL,'missing');
        RAISE EXCEPTION 'null message accepted';
    EXCEPTION WHEN not_null_violation THEN NULL;
    END;
    ASSERT NOT EXISTS (TABLE receipts);
    INSERT INTO receipts VALUES (14,1,'fill gap'),(15,9000,'retry after rollback');
    ASSERT (SELECT sc_ranges @> int4range(0,3) FROM receipts_sc_keys WHERE sc_bucket=0);
END
$$;

-- Noninteger composite keys, quoted names, NULL times and transition tables for COPY.
CREATE TEMP TABLE "Event log"(ts timestamptz, "event id" text, "group" text, n int, value int);
CALL sensor_compress.configure_archive('"Event log"','ts',0);
CALL sensor_compress.configure_archive_features('"Event log"',latest_columns=>'{group}',latest_tiebreaker=>'n');
COPY "Event log" FROM STDIN;
2001-01-01 UTC	a	x	1	111
2001-01-01 UTC	b	x	2	222
2001-01-01 UTC	c	x	\N	333
\N	d	y	3	444
\.
CALL sensor_compress.configure_archive_features('"Event log"',dedup_columns=>'{"event id"}');
DO $$ BEGIN
    ASSERT (SELECT NOT dedup_ranges FROM "Event log_sc_opts");
    ASSERT sensor_compress.compress_expired('"Event log"')=3;
    ASSERT (SELECT count(*)=1 AND min(value)=222 FROM "Event log_latest");
    BEGIN
        INSERT INTO "Event log" VALUES (now(),'a','x',10,555);
        RAISE EXCEPTION 'text replay accepted';
    EXCEPTION WHEN unique_violation THEN NULL;
    END;
    INSERT INTO "Event log" VALUES ('2001-01-01 UTC','e','x',3,666);
    ASSERT (SELECT value=666 FROM "Event log_latest");
END $$;

-- Project-only mode, including legacy row encoding and a separate policy.
CREATE TABLE scoped(ts int,project int,device int,seq int);
CALL sensor_compress.configure_archive('scoped','ts',0,10,'s');
CALL sensor_compress.configure_archive_features('scoped',dedup_columns=>'{device,seq}',
    dedup_ranges=>false,latest_columns=>'{device}');
INSERT INTO scoped VALUES (9,1,7,1),(10,2,7,2);
CREATE VIEW display AS TABLE scoped_latest;
DO $$ BEGIN
    ASSERT sensor_compress.compress_expired('scoped')=2;
    ASSERT (SELECT count(*)=1 FROM display);
END $$;
CALL sensor_compress.configure_archive_features('scoped',project_column=>'project');
INSERT INTO scoped VALUES (12,1,7,2);
DO $$ BEGIN
    ASSERT (SELECT count(*)=2 AND min(ts)=10 FROM display);
    ASSERT (SELECT count(*)=3 FROM scoped_sc_keys);
    BEGIN
        INSERT INTO scoped VALUES (13,2,7,2);
        RAISE EXCEPTION 'lost cold receipt when adding projects';
    EXCEPTION WHEN unique_violation THEN NULL;
    END;
    ASSERT (SELECT NOT dedup_ranges FROM scoped_sc_opts);
    BEGIN
        CALL sensor_compress.configure_archive_features('scoped',dedup_columns=>'{seq}');
        RAISE EXCEPTION 'changed keys without reseeding';
    EXCEPTION WHEN object_not_in_prerequisite_state THEN NULL;
    END;
END $$;

CREATE TABLE docs(ts int, p uuid, detail json);
CALL sensor_compress.configure_archive('docs','ts',0,10,'s');
CALL sensor_compress.configure_archive_features('docs',project_column=>'p');
INSERT INTO docs VALUES (1,'00000000-0000-0000-0000-000000000001','{}');
DO $$ BEGIN
    ASSERT sensor_compress.compress_expired('docs')=1;
    ASSERT NOT EXISTS (SELECT FROM pg_trigger WHERE tgrelid='docs'::regclass);
    ASSERT (SELECT count(*)=1 FROM docs_all);
END $$;
CREATE TABLE foreign_rls(ts int, p int);
ALTER TABLE foreign_rls ENABLE ROW LEVEL SECURITY;
DO $$ BEGIN
    BEGIN
        CALL sensor_compress.configure_archive('foreign_rls','ts',1,10,'s');
        RAISE EXCEPTION 'unmanaged RLS accepted';
    EXCEPTION WHEN feature_not_supported THEN NULL;
    END;
END $$;
ROLLBACK;
\echo archive feature checks passed
