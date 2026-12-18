\set ECHO none
\set ON_ERROR_STOP 1
BEGIN;
SET LOCAL client_min_messages = warning;
SET LOCAL plpgsql.check_asserts = on;
CREATE EXTENSION IF NOT EXISTS sensor_compress;
CREATE TEMP TABLE source_points (stream_id bigint, time_ns bigint, value float8);
CALL sensor_compress.create_store('pg_temp', 'Test Blocks');

DO $$
DECLARE
    t bigint[];
    v float8[];
    data bytea;
    original bytea;
    n int;
BEGIN
    -- Irregular intervals, large gaps, negative zero, subnormals and values off-grid.
    t := ARRAY[0,0,1,1,2,3,4,5,6,7,9223372036854775806]::bigint[];
    v := ARRAY['-0','0','1.12345678912345','5e-324','-4.25','1e300','-1e300',
               'Infinity','-Infinity','NaN','9']::float8[];
    data := sensor_compress.pack(t, v);
    ASSERT (SELECT bool_and(p.time_ns = t[i] AND float8send(p.value) = float8send(v[i]))
                   AND count(*) = cardinality(t)
            FROM sensor_compress.unpack(data) WITH ORDINALITY AS p(time_ns,value,i));
    ASSERT (SELECT count(*) = 2 FROM sensor_compress.unpack(data,1,2));
    ASSERT (SELECT count(*) = 0 FROM sensor_compress.unpack(data,3,3));
    ASSERT (SELECT count(*) = 1 FROM sensor_compress.unpack(data,9223372036854775806));
    ASSERT sensor_compress.pack(NULL, v) IS NULL;

    -- Exercise both integer predictors and their bit corrections.
    FOR k IN 1..3 LOOP
        SELECT array_agg(1700000000000000000 + (i / 2)::bigint * 20000000 ORDER BY i),
               array_agg(CASE WHEN i = 0 THEN '-0'::float8
                              WHEN k = 1 THEN i / 1000000.0::float8
                              WHEN k = 2 THEN ((i * 17) % 101 - 50) / 1000000000.0::float8
                              ELSE sin(i) END ORDER BY i)
        INTO t, v FROM generate_series(0,2047) i;
        data := sensor_compress.pack(t, v);
        ASSERT (SELECT count(*) = 2048 AND
                       bool_and(p.time_ns = t[i] AND float8send(p.value) = float8send(v[i]))
                FROM sensor_compress.unpack(data) WITH ORDINALITY AS p(time_ns,value,i));
    END LOOP;

    original := decode(repeat('00ff01', 50000), 'hex');
    ASSERT sensor_compress.decompress_bytes(sensor_compress.compress_bytes(original)) = original;
    ASSERT sensor_compress.decompress_bytes(sensor_compress.compress_bytes(''::bytea)) = ''::bytea;

    n := sensor_compress.append('"Test Blocks"', 99, ARRAY[10000000000,42,42,9999999999],
                                 ARRAY[0.5,-1.0,-1.0,7.0]);
    ASSERT n = 4;
    PERFORM sensor_compress.append('"Test Blocks"', 99, ARRAY[42,41], ARRAY[3.0,0.0]);
    ASSERT (SELECT array_agg(value) = ARRAY[-1,-1,3]::float8[]
            FROM sensor_compress.read('"Test Blocks"',99,42));
    ASSERT (SELECT array_agg(time_ns) = ARRAY[41,42,42,42,9999999999]::bigint[]
            FROM sensor_compress.read('"Test Blocks"',99,40,10000000000));
    ASSERT (SELECT count(*) = 0 FROM sensor_compress.read('"Test Blocks"',99,42,42));
    ASSERT (SELECT count(*) = 0 FROM sensor_compress.read('"Test Blocks"',100,42));

    INSERT INTO source_points SELECT 10, 123, i::float8 FROM generate_series(1,513) i;
    ASSERT sensor_compress.compress_into('source_points','"Test Blocks"') = 513;
    ASSERT (SELECT count(*) = 513 FROM source_points);
    ASSERT (SELECT count(*) = 3 AND max(point_count) = 256 FROM "Test Blocks" WHERE stream_id=10);
    ASSERT (SELECT count(*) = 513 AND bool_and(value = ord)
            FROM sensor_compress.read('"Test Blocks"',10,123) WITH ORDINALITY p(t,value,ord));
    BEGIN
        PERFORM sensor_compress.append('"Test Blocks"', 55, ARRAY[1,10000000001],
                                       ARRAY[7,NULL]::float8[]);
        RAISE EXCEPTION 'null reading accepted';
    EXCEPTION WHEN invalid_parameter_value THEN NULL;
    END;
    ASSERT NOT EXISTS (SELECT FROM "Test Blocks" WHERE stream_id=55);

    FOREACH original IN ARRAY ARRAY[
        ''::bytea, substring(data FOR 7), substring(data FOR length(data)-1),
        set_byte(data, 4, get_byte(data,4) # 255), data || data,
        sensor_compress.compress_bytes('test'::bytea)
    ] LOOP
        BEGIN
            PERFORM * FROM sensor_compress.unpack(original);
            RAISE EXCEPTION 'invalid block accepted';
        EXCEPTION WHEN invalid_binary_representation THEN NULL;
        END;
    END LOOP;
    BEGIN
        PERFORM sensor_compress.decompress_bytes(data);
        RAISE EXCEPTION 'wrong type accepted';
    EXCEPTION WHEN invalid_binary_representation THEN NULL;
    END;
    BEGIN
        PERFORM sensor_compress.compress_bytes(repeat('a', 8388609)::bytea);
        RAISE EXCEPTION 'oversized raw chunk accepted';
    EXCEPTION WHEN program_limit_exceeded THEN NULL;
    END;
END
$$;

DO $$
DECLARE
    stmt text;
BEGIN
    FOREACH stmt IN ARRAY ARRAY[
        'SELECT sensor_compress.pack(ARRAY[2,1],ARRAY[1,2])',
        'SELECT sensor_compress.pack(ARRAY[-1,1],ARRAY[1,2])',
        'SELECT sensor_compress.pack(ARRAY[0,9223372036854775807],ARRAY[1,2])',
        'SELECT sensor_compress.pack(ARRAY[1,NULL],ARRAY[1,2])',
        'SELECT sensor_compress.pack(ARRAY[1],ARRAY[1,2])',
        'SELECT sensor_compress.pack(ARRAY[[1,2]],ARRAY[1,2])',
        'SELECT sensor_compress.pack(ARRAY[]::bigint[],ARRAY[]::float8[])',
        'SELECT sensor_compress.pack(array_fill(1,ARRAY[2049]),array_fill(1,ARRAY[2049]))',
        'SELECT * FROM sensor_compress.read(''"Test Blocks"'',1,2,1)'
    ] LOOP
        BEGIN
            EXECUTE stmt;
            RAISE EXCEPTION 'invalid input accepted: %', stmt;
        EXCEPTION WHEN invalid_parameter_value THEN NULL;
        END;
    END LOOP;
END
$$;
ROLLBACK;
\echo sensor_compress tests passed
