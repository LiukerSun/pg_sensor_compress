\echo Use "ALTER EXTENSION sensor_compress UPDATE TO '1.8.9'" to load this file. \quit

-- Private reader for the planner's transient UNION ALL arms. The original
-- view, permissions, stored statistics and column frames remain unchanged.
CREATE FUNCTION sensor_compress._archive_group(
    payload bytea, row_type anyarray, n integer, operations integer[],
    nonempty integer, pattern text, replacement text
) RETURNS SETOF record AS 'MODULE_PATHNAME', 'sc_archive_group'
LANGUAGE C STABLE PARALLEL SAFE COST 100 ROWS 1000
SET DateStyle = 'ISO, YMD' SET TimeZone = 'UTC';
