\echo Use "ALTER EXTENSION sensor_compress UPDATE TO '1.8.0'" to load this file. \quit

-- The planner supplies the record definition and text bounds in a private
-- query tree. Stored views keep their original reader and dependencies.
CREATE FUNCTION sensor_compress._archive_project(
    payload bytea, row_type anyarray, n integer, mask bytea,
    predicates bigint[], bounds text[]
) RETURNS SETOF record AS 'MODULE_PATHNAME', 'sc_archive_project'
LANGUAGE C STABLE PARALLEL SAFE COST 100 ROWS 1000
SET DateStyle = 'ISO, YMD' SET TimeZone = 'UTC';
