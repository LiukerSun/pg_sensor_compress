\set ECHO none
\set ON_ERROR_STOP 1
BEGIN;
SET LOCAL client_min_messages = warning;
SET LOCAL plpgsql.check_asserts = on;
CREATE EXTENSION sensor_compress VERSION '1.0';
CALL sensor_compress.create_store('pg_temp', 'old_store');
CREATE TEMP TABLE inputs AS
SELECT 31::bigint AS stream_id, i::bigint AS time_ns, (2*i*i-7*i+100)::float8 AS value
FROM generate_series(0,255) i;
DO $$
BEGIN
    ASSERT sensor_compress.compress_into('inputs', 'old_store') = 256;
    ASSERT (SELECT substring(payload FOR 4) = 'SCT1'::bytea FROM old_store);
END
$$;
ALTER EXTENSION sensor_compress UPDATE TO '1.1';

DO $$
DECLARE
    before_data bytea;
    data bytea;
    info jsonb;
    t bigint[];
    v float8[];
    saved bytea;
    dict float8[];
    invalid_dict float8[];
BEGIN
    SELECT payload INTO STRICT before_data FROM old_store;
    ASSERT (SELECT count(*) = 256 FROM sensor_compress.read('old_store',31,0,256));
    ASSERT sensor_compress.repack(before_data,'legacy') = before_data;
    data := sensor_compress.repack(before_data,'seek');
    info := sensor_compress.block_info(data,111,112);
    ASSERT info @> '{"format":"SCT2","points":256,"segments":4,"quadratic":1,
                     "segments_read":1,"values_decoded":1}';
    ASSERT (SELECT value = 2*111*111-7*111+100 FROM sensor_compress.unpack(data,111,112));
    ASSERT sensor_compress.block_info(data,256,257) @> '{"segments_read":0,"values_decoded":0}';
    ASSERT sensor_compress.append('old_store',31,ARRAY[256,257],ARRAY[4,5],'seek') = 2;
    ASSERT (SELECT count(*)=258 FROM sensor_compress.read('old_store',31,0,258));
    ASSERT sensor_compress.recompress('old_store') >= 1;
    ASSERT sensor_compress.recompress('old_store') = 0;
    ASSERT (SELECT length(payload)<length(before_data) FROM old_store WHERE lo_ns=0);
    PERFORM sensor_compress.recompress('old_store','legacy');
    ASSERT (SELECT payload=before_data FROM old_store WHERE lo_ns=0);
    ASSERT sensor_compress.recompress('old_store','seek') = 2;
    ASSERT sensor_compress.recompress('old_store','seek') = 0;
    ASSERT (SELECT count(*)=256 AND bool_and(value=2*time_ns*time_ns-7*time_ns+100)
            FROM sensor_compress.read('old_store',31,0,256));

    SELECT array_agg(i::bigint ORDER BY i),array_agg((i*7)::float8 ORDER BY i)
        INTO t,v FROM generate_series(0,63) i;
    ASSERT sensor_compress.block_info(sensor_compress.pack(t,v,'seek')) @> '{"linear":1}';
    SELECT array_agg((1000000*(2.0::float8^(-4.0*i/63)))::int::float8 ORDER BY i)
        INTO v FROM generate_series(0,63) i;
    data := sensor_compress.pack(t,v,'seek');
    ASSERT sensor_compress.block_info(data) @> '{"decay":1}';
    ASSERT (SELECT bool_and(float8send(p.value)=float8send(v[i]))
            FROM sensor_compress.unpack(data) WITH ORDINALITY p(ts,value,i));

    -- Ties across segment boundaries, nonuniform gaps and IEEE exceptions.
    SELECT array_agg(CASE WHEN i=256 THEN 9223372036854775806
                          WHEN i>=100 THEN i+1000000000000 ELSE least(i,63) END ORDER BY i),
           array_agg(CASE i WHEN 0 THEN '-0'::float8 WHEN 23 THEN '5e-324'::float8
                         WHEN 129 THEN 'Infinity'::float8 WHEN 161 THEN '-Infinity'::float8
                         WHEN 190 THEN 'NaN'::float8 WHEN 201 THEN '1e300'::float8
                         ELSE ((i*13)%97)/1e9::float8 END ORDER BY i)
        INTO t,v FROM generate_series(0,256) i;
    data := sensor_compress.pack(t,v,'seek');
    ASSERT (SELECT count(*)=257 AND bool_and(ts=t[i] AND float8send(p.value)=float8send(v[i]))
            FROM sensor_compress.unpack(data) WITH ORDINALITY p(ts,value,i));
    ASSERT (SELECT count(*)=37 FROM sensor_compress.unpack(data,63,64));
    ASSERT (SELECT count(*)=1 FROM sensor_compress.unpack(data,9223372036854775806));
    ASSERT length(sensor_compress.pack(t,v)) <= length(sensor_compress.pack(t,v,'legacy'));
    BEGIN
        PERFORM * FROM sensor_compress.unpack(
            set_byte(data, length(data)-1, get_byte(data,length(data)-1) # 1),0,1);
        RAISE EXCEPTION 'damage in skipped segment accepted';
    EXCEPTION WHEN invalid_binary_representation THEN NULL;
    END;
    BEGIN
        PERFORM sensor_compress.pack(t,v,'other');
        RAISE EXCEPTION 'invalid policy accepted';
    EXCEPTION WHEN invalid_parameter_value THEN NULL;
    END;
    DELETE FROM inputs;
    BEGIN
        PERFORM sensor_compress.compress_into('inputs','old_store','other');
        RAISE EXCEPTION 'invalid policy accepted on empty input';
    EXCEPTION WHEN invalid_parameter_value THEN NULL;
    END;

    SELECT convert_to(string_agg('value='||x::text,',' ORDER BY i),'UTF8'),array_agg(x ORDER BY i)
        INTO data,dict FROM (SELECT i,(1.12345678901234+i*0.00001)::float8 AS x
                             FROM generate_series(1,1000) i) s;
    saved := sensor_compress.compress_log(data,dict);
    ASSERT substring(saved FOR 4)='SCL1'::bytea;
    ASSERT sensor_compress.decompress_log(saved,dict)=data;
    FOR k IN 1..2 LOOP
        invalid_dict := CASE k WHEN 1 THEN ARRAY[]::float8[]
                               ELSE array_fill(1.0::float8, ARRAY[1000]) END;
        BEGIN
            PERFORM sensor_compress.decompress_log(saved,invalid_dict);
            RAISE EXCEPTION 'missing or incorrect dictionary accepted';
        EXCEPTION WHEN invalid_binary_representation THEN NULL;
        END;
    END LOOP;
    data := data || decode('00ff','hex');
    saved := sensor_compress.compress_log(data,dict);
    ASSERT substring(saved FOR 4)='SCB1'::bytea;
    ASSERT sensor_compress.decompress_log(saved,ARRAY[]::float8[])=data;
END
$$;
ROLLBACK;
\echo sensor_compress upgrade tests passed
