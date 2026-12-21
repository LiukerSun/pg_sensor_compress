\echo Use "ALTER EXTENSION sensor_compress UPDATE TO '1.8.2'" to load this file. \quit

-- Used only in the planner's private copy of the per-block aggregate.
-- The original view keeps its reader and all its dependencies.
CREATE FUNCTION sensor_compress._archive_aggregate_rows(
    payload bytea, row_type anyarray, n integer, mask bytea, covered boolean
) RETURNS SETOF record AS 'MODULE_PATHNAME', 'sc_archive_aggregate_rows'
LANGUAGE C STABLE PARALLEL SAFE COST 100 ROWS 1000
SET DateStyle = 'ISO, YMD' SET TimeZone = 'UTC';

-- One (non-null count, exact sum) pair per selected integer column.
CREATE FUNCTION sensor_compress._archive_integer_totals(
    payload bytea, row_type anyarray, n integer, mask bytea, covered boolean
) RETURNS SETOF record AS 'MODULE_PATHNAME', 'sc_archive_integer_totals'
LANGUAGE C STABLE PARALLEL SAFE COST 100 ROWS 1
SET DateStyle = 'ISO, YMD' SET TimeZone = 'UTC';
