\echo Use "ALTER EXTENSION sensor_compress UPDATE TO '1.8.8'" to load this file. \quit

CREATE FUNCTION sensor_compress._archive_length(text)
RETURNS integer AS 'MODULE_PATHNAME', 'sc_archive_length'
LANGUAGE C IMMUTABLE STRICT PARALLEL SAFE;

-- Two bigint-to-numeric conversions and numeric division. Keep the
-- nontrivial final projection eligible for deferral across a sort.
CREATE FUNCTION sensor_compress._group_mean(bigint,bigint)
RETURNS numeric AS 'MODULE_PATHNAME', 'sc_group_mean'
LANGUAGE C IMMUTABLE STRICT PARALLEL SAFE COST 20;

CREATE FUNCTION sensor_compress._verify_columns(bytea,anyarray)
RETURNS void AS 'MODULE_PATHNAME', 'sc_verify_columns'
LANGUAGE C STABLE STRICT;

CREATE OR REPLACE FUNCTION sensor_compress._verified_columns(items anyarray)
RETURNS bytea
LANGUAGE plpgsql STABLE STRICT SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    packed bytea;
BEGIN
    packed := sensor_compress._column_encode(items);
    PERFORM sensor_compress._verify_columns(packed, items);
    RETURN packed;
END
$$;

CREATE FUNCTION sensor_compress._integer_stats(anyarray)
RETURNS jsonb AS 'MODULE_PATHNAME', 'sc_integer_stats'
LANGUAGE C STABLE STRICT;

-- Keep the native SQL transitions for numeric and floating-point columns.
CREATE OR REPLACE FUNCTION sensor_compress._archive_stats(items anyarray)
RETURNS jsonb LANGUAGE plpgsql STABLE STRICT
SET search_path = pg_catalog, pg_temp SET extra_float_digits = 3
AS $$
DECLARE
    fields text;
    result jsonb;
BEGIN
    result := sensor_compress._integer_stats(items);
    IF result IS NOT NULL THEN
        RETURN result;
    END IF;
    SELECT string_agg(format(
        'jsonb_build_array(count(r.%1$I),min(r.%1$I)::text,max(r.%1$I)::text,sum(r.%1$I::%2$s)::text) AS %1$I',
        a.attname, CASE WHEN a.atttypid IN ('float4'::regtype,'float8'::regtype)
                        THEN 'float8' ELSE 'numeric' END), ', ' ORDER BY a.attnum)
    INTO fields
    FROM pg_type arr JOIN pg_type elem ON elem.oid=arr.typelem
    JOIN pg_attribute a ON a.attrelid=elem.typrelid
    WHERE arr.oid=pg_typeof(items) AND a.attnum>0 AND NOT a.attisdropped
      AND a.atttypid IN ('int2'::regtype,'int4'::regtype,'int8'::regtype,
                         'numeric'::regtype,'float4'::regtype,'float8'::regtype);
    IF fields IS NULL THEN
        RETURN '{}'::jsonb;
    END IF;
    EXECUTE format('SELECT to_jsonb(s.*) FROM (SELECT %s FROM unnest($1) r) s',fields)
       INTO result USING items;
    RETURN result;
EXCEPTION WHEN numeric_value_out_of_range THEN
    -- A nonrepresentable partial sum must not prevent archiving valid rows.
    -- An empty object forces exact row evaluation for numeric queries.
    RETURN '{}'::jsonb;
END
$$;
