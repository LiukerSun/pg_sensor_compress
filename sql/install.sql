\set ECHO none
\set ON_ERROR_STOP 1
BEGIN;
SET LOCAL client_min_messages = warning;
SET LOCAL plpgsql.check_asserts = on;
CREATE EXTENSION sensor_compress;
DO $$
DECLARE
    ext pg_extension;
BEGIN
    SELECT * INTO STRICT ext FROM pg_extension WHERE extname='sensor_compress';
    ASSERT ext.extnamespace='sensor_compress'::regnamespace;
    ASSERT ext.extversion=(SELECT default_version FROM pg_available_extensions
                           WHERE name='sensor_compress');
    -- pg_dump must include all MQTT data and the three ID sequences.
    ASSERT cardinality(ext.extconfig)=8;
    ASSERT NOT EXISTS (
        SELECT FROM pg_class
        WHERE relnamespace=ext.extnamespace AND relkind IN ('r','S')
          AND NOT (oid=ANY(ext.extconfig))
    );
END
$$;
DROP EXTENSION sensor_compress;
CREATE EXTENSION sensor_compress;
ROLLBACK;
\echo sensor_compress fresh install tests passed
