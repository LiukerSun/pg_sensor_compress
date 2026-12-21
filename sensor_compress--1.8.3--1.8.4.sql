\echo Use "ALTER EXTENSION sensor_compress UPDATE TO '1.8.4'" to load this file. \quit

-- Planner-only substitution. Neither cached data nor the function OID
-- are stored in archive blocks or view definitions.
CREATE FUNCTION sensor_compress._archive_regexp_replace(text, text, text)
RETURNS text AS 'MODULE_PATHNAME', 'sc_archive_regexp_replace'
LANGUAGE C IMMUTABLE STRICT PARALLEL SAFE;
