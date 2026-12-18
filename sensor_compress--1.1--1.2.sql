\echo Use "ALTER EXTENSION sensor_compress UPDATE TO '1.2'" to load this file. \quit

-- User data is registered explicitly for pg_dump, including the three sequences.
CREATE SEQUENCE sensor_compress.mqtt_device_seq AS integer;
CREATE SEQUENCE sensor_compress.mqtt_schema_seq AS integer;
CREATE SEQUENCE sensor_compress.mqtt_batch_seq AS bigint MAXVALUE 140737488355327;
CREATE TABLE sensor_compress.mqtt_devices (
    device_id integer PRIMARY KEY DEFAULT nextval('sensor_compress.mqtt_device_seq'),
    topic text NOT NULL, labels jsonb NOT NULL, fingerprint bytea UNIQUE NOT NULL
);
CREATE TABLE sensor_compress.mqtt_schemas (
    schema_id integer PRIMARY KEY DEFAULT nextval('sensor_compress.mqtt_schema_seq'),
    fields text[] NOT NULL, fingerprint bytea UNIQUE NOT NULL
);
CREATE TABLE sensor_compress.mqtt_batches (
    batch_id bigint PRIMARY KEY DEFAULT nextval('sensor_compress.mqtt_batch_seq'),
    message_count integer NOT NULL CHECK (message_count BETWEEN 1 AND 65535),
    raw_bytes integer NOT NULL CHECK (raw_bytes BETWEEN 0 AND 8388608),
    archive bytea STORAGE EXTERNAL NOT NULL
);
-- Low 16 bits identify the original message in the batch, starting at 1.
CREATE TABLE sensor_compress.mqtt_messages (
    message_id bigint PRIMARY KEY,
    received_ns bigint NOT NULL CHECK (received_ns >= 0 AND received_ns < 9223372036854775807),
    device_id integer NOT NULL REFERENCES sensor_compress.mqtt_devices,
    byte_offset integer NOT NULL, payload_size integer NOT NULL, is_json boolean NOT NULL
);
CREATE INDEX mqtt_device_time ON sensor_compress.mqtt_messages(device_id,received_ns);
CREATE TABLE sensor_compress.mqtt_blocks (
    batch_id bigint NOT NULL REFERENCES sensor_compress.mqtt_batches,
    block_no integer NOT NULL,
    device_id integer NOT NULL REFERENCES sensor_compress.mqtt_devices,
    schema_id integer NOT NULL REFERENCES sensor_compress.mqtt_schemas,
    lo_ns bigint NOT NULL, hi_ns bigint NOT NULL,
    slot bigint GENERATED ALWAYS AS (lo_ns / 10000000000) STORED,
    point_count smallint NOT NULL CHECK (point_count BETWEEN 1 AND 256),
    limited boolean NOT NULL,
    signal bytea STORAGE EXTERNAL NOT NULL, details bytea STORAGE EXTERNAL NOT NULL,
    PRIMARY KEY (batch_id,block_no),
    CHECK (lo_ns <= hi_ns AND lo_ns / 10000000000 = hi_ns / 10000000000)
);
CREATE INDEX mqtt_device_slot ON sensor_compress.mqtt_blocks(device_id,slot,lo_ns);
SELECT pg_catalog.pg_extension_config_dump('sensor_compress.mqtt_device_seq','');
SELECT pg_catalog.pg_extension_config_dump('sensor_compress.mqtt_schema_seq','');
SELECT pg_catalog.pg_extension_config_dump('sensor_compress.mqtt_batch_seq','');
SELECT pg_catalog.pg_extension_config_dump('sensor_compress.mqtt_devices','');
SELECT pg_catalog.pg_extension_config_dump('sensor_compress.mqtt_schemas','');
SELECT pg_catalog.pg_extension_config_dump('sensor_compress.mqtt_batches','');
SELECT pg_catalog.pg_extension_config_dump('sensor_compress.mqtt_messages','');
SELECT pg_catalog.pg_extension_config_dump('sensor_compress.mqtt_blocks','');

CREATE FUNCTION sensor_compress._mqtt_encode(
    times bigint[], samples jsonb[], positions bigint[],
    OUT fields text[], OUT signal bytea, OUT details bytea, OUT limited boolean
) RETURNS record AS 'MODULE_PATHNAME','sc_mqtt_encode'
LANGUAGE C IMMUTABLE STRICT PARALLEL SAFE;
CREATE FUNCTION sensor_compress._mqtt_scan(bytea, bytea, integer, bigint, bigint)
RETURNS TABLE(time_ns bigint, value float8, msg_no int, sample_no int)
AS 'MODULE_PATHNAME','sc_mqtt_scan'
LANGUAGE C IMMUTABLE STRICT PARALLEL SAFE ROWS 64;

-- JSON syntax, encoding or JSONB range failures must not discard an MQTT frame.
CREATE FUNCTION sensor_compress._mqtt_parse(payload bytea) RETURNS jsonb
LANGUAGE plpgsql STABLE STRICT PARALLEL RESTRICTED SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    RETURN convert_from(payload,'UTF8')::jsonb;
EXCEPTION WHEN data_exception THEN
    RETURN NULL;
END
$$;

-- Prefer an explicit integer clock. Parse decimal seconds with NUMERIC arithmetic.
CREATE FUNCTION sensor_compress._mqtt_ns(sample jsonb) RETURNS bigint
LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE
BEGIN ATOMIC
    SELECT CASE WHEN v >= 0 AND v < 9223372036854775807 AND v = trunc(v)
                THEN v::bigint END
    FROM (SELECT CASE
        WHEN jsonb_typeof(sample->'time_ns')='number' THEN (sample->>'time_ns')::numeric
        WHEN jsonb_typeof(sample->'m_ts')='number'
             AND (sample->>'m_ts')::numeric BETWEEN 0 AND 9223372037
            THEN (sample->>'m_ts')::numeric * 1000000000
    END AS v) parsed;
END;

CREATE FUNCTION sensor_compress._mqtt_archive(bytea,float8[],bigint[]) RETURNS bytea
AS 'MODULE_PATHNAME','sc_mqtt_archive' LANGUAGE C IMMUTABLE STRICT PARALLEL SAFE;
CREATE FUNCTION sensor_compress._mqtt_restore(bytea,float8[],bigint[]) RETURNS bytea
AS 'MODULE_PATHNAME','sc_mqtt_restore' LANGUAGE C IMMUTABLE STRICT PARALLEL SAFE;
CREATE FUNCTION sensor_compress._mqtt_dictionary(id bigint, OUT vals float8[], OUT clocks bigint[])
RETURNS record
LANGUAGE sql STABLE STRICT PARALLEL SAFE
BEGIN ATOMIC
    SELECT coalesce(array_agg(p.value ORDER BY b.block_no,p.ord), ARRAY[]::float8[]),
           coalesce(array_agg(p.ts ORDER BY b.block_no,p.ord), ARRAY[]::bigint[])
    FROM sensor_compress.mqtt_blocks b
    CROSS JOIN LATERAL sensor_compress.unpack(b.signal) WITH ORDINALITY p(ts,value,ord)
    WHERE b.batch_id=id;
END;

-- Pass the original payload bytes. Optional prefixes/suffixes preserve the exact
-- log envelope, BOM and line endings without exposing those bytes to the parser.
CREATE FUNCTION sensor_compress.ingest_batch(
    topics text[], payloads bytea[], received_ns bigint[],
    prefixes bytea[] DEFAULT NULL, suffixes bytea[] DEFAULT NULL
) RETURNS bigint
LANGUAGE plpgsql VOLATILE SET search_path = pg_catalog,pg_temp
AS $$
DECLARE
    n int := cardinality(topics);
    batch bigint;
    total bigint;
    rec_valid boolean;
    raw bytea;
    docs jsonb[];
    ids int[] := ARRAY[]::int[];
    labels_doc jsonb;
    fingerprint_key bytea;
    dev int;
    layout int;
    offset_bytes int := 0;
    rec record;
    block record;
    seq int := 0;
    dict record;
BEGIN
    IF n IS NULL OR n NOT BETWEEN 1 AND 65535
       OR cardinality(payloads) IS DISTINCT FROM n OR cardinality(received_ns) IS DISTINCT FROM n
       OR (prefixes IS NOT NULL AND cardinality(prefixes) <> n)
       OR (suffixes IS NOT NULL AND cardinality(suffixes) <> n)
       OR array_ndims(topics)<>1 OR array_ndims(payloads)<>1 OR array_ndims(received_ns)<>1
       OR array_ndims(prefixes)>1 OR array_ndims(suffixes)>1 THEN
        RAISE EXCEPTION 'expected matching vectors of 1..65535 messages' USING ERRCODE='22023';
    END IF;
    SELECT sum(length(data)::bigint + coalesce(length(pre),0) + coalesce(length(post),0)),
           bool_and(topic IS NOT NULL AND topic <> '' AND data IS NOT NULL AND
                    ts IS NOT NULL AND ts >= 0 AND ts < 9223372036854775807)
    INTO total, rec_valid
    FROM unnest(topics,payloads,received_ns,prefixes,suffixes) t(topic,data,ts,pre,post);
    IF NOT rec_valid THEN
        RAISE EXCEPTION 'expected topic, payload and nonnegative nanosecond reception time'
            USING ERRCODE='22023';
    END IF;
    IF total > 8388608 THEN
        RAISE EXCEPTION 'MQTT batch exceeds 8 MiB' USING ERRCODE='54000';
    END IF;
    SELECT array_agg(sensor_compress._mqtt_parse(data) ORDER BY ord),
           string_agg(coalesce(pre,''::bytea)||data||coalesce(post,''::bytea),''::bytea ORDER BY ord)
        INTO docs,raw FROM unnest(payloads,prefixes,suffixes) WITH ORDINALITY t(data,pre,post,ord);
    INSERT INTO sensor_compress.mqtt_batches(message_count,raw_bytes,archive)
        VALUES(n,total,''::bytea) RETURNING batch_id INTO batch;

    FOR rec IN
        SELECT * FROM unnest(topics,payloads,received_ns,prefixes,suffixes,docs)
            WITH ORDINALITY t(topic,data,ts,pre,post,doc,ord) ORDER BY ord
    LOOP
        labels_doc := jsonb_strip_nulls(jsonb_build_object(
            'project_name',rec.doc->'project_name','packet_name',rec.doc->'packet_name',
            'module_name',rec.doc->'module_name','gateway_id',rec.doc->'gateway_id',
            'node_id',rec.doc->'node_id','sensor_id',rec.doc->'sensor_id',
            'channel',rec.doc->'channel','device_id',rec.doc->'device_id'));
        fingerprint_key := sha256(convert_to(jsonb_build_array(rec.topic,labels_doc)::text,'UTF8'));
        SELECT device_id INTO dev FROM sensor_compress.mqtt_devices WHERE fingerprint=fingerprint_key;
        IF NOT FOUND THEN
            INSERT INTO sensor_compress.mqtt_devices(topic,labels,fingerprint)
                VALUES(rec.topic,labels_doc,fingerprint_key)
                ON CONFLICT(fingerprint) DO UPDATE SET topic=excluded.topic
                RETURNING device_id INTO dev;
        END IF;
        ids := array_append(ids,dev);
        offset_bytes := offset_bytes + coalesce(length(rec.pre),0);
        INSERT INTO sensor_compress.mqtt_messages VALUES (
            (batch << 16) + rec.ord,rec.ts,dev,offset_bytes,length(rec.data),rec.doc IS NOT NULL);
        offset_bytes := offset_bytes + length(rec.data) + coalesce(length(rec.post),0);
    END LOOP;

    FOR block IN
        WITH inputs AS (
            SELECT t.dev_id,t.ord,a.pos,a.sample,
                   coalesce(sensor_compress._mqtt_ns(a.sample),
                            CASE WHEN t.doc ? 'data' THEN sensor_compress._mqtt_ns(t.doc) END,t.ts) AS ns
            FROM unnest(docs,ids,received_ns) WITH ORDINALITY t(doc,dev_id,ts,ord)
            CROSS JOIN LATERAL jsonb_array_elements(CASE
                WHEN jsonb_typeof(t.doc->'data')='array' THEN t.doc->'data'
                WHEN jsonb_typeof(t.doc)='array' THEN t.doc
                ELSE jsonb_build_array(t.doc) END) WITH ORDINALITY a(sample,pos)
            WHERE t.doc IS NOT NULL
        ), numbered AS (
            SELECT *,row_number() OVER (PARTITION BY dev_id,ns / 10000000000 ORDER BY ns,ord,pos) AS rn
            FROM inputs
        ), grouped AS (
            SELECT dev_id,min(ns) AS lo,max(ns) AS hi,count(*) AS points,
                   array_agg(ns ORDER BY rn) AS times,array_agg(sample ORDER BY rn) AS vals,
                   array_agg((ord << 32)+pos ORDER BY rn) AS refs
            FROM numbered GROUP BY dev_id,ns / 10000000000,(rn-1)/256
        )
        SELECT g.dev_id,g.lo,g.hi,g.points,e.*
        FROM grouped g CROSS JOIN LATERAL sensor_compress._mqtt_encode(g.times,g.vals,g.refs) e
    LOOP
        fingerprint_key := sha256(convert_to(to_jsonb(block.fields)::text,'UTF8'));
        SELECT schema_id INTO layout FROM sensor_compress.mqtt_schemas WHERE fingerprint=fingerprint_key;
        IF NOT FOUND THEN
            INSERT INTO sensor_compress.mqtt_schemas(fields,fingerprint)
                VALUES(block.fields,fingerprint_key)
                ON CONFLICT(fingerprint) DO UPDATE SET fields=excluded.fields
                RETURNING schema_id INTO layout;
        END IF;
        seq := seq+1;
        INSERT INTO sensor_compress.mqtt_blocks(batch_id,block_no,device_id,schema_id,lo_ns,hi_ns,
                                                point_count,limited,signal,details)
            VALUES(batch,seq,block.dev_id,layout,block.lo,block.hi,block.points,block.limited,
                   block.signal,block.details);
    END LOOP;
    SELECT * INTO dict FROM sensor_compress._mqtt_dictionary(batch);
    UPDATE sensor_compress.mqtt_batches SET archive = CASE
        WHEN cardinality(dict.vals)>1048576 THEN sensor_compress.compress_bytes(raw)
        ELSE sensor_compress._mqtt_archive(raw,dict.vals,dict.clocks) END WHERE batch_id=batch;
    RETURN batch;
END
$$;

CREATE FUNCTION sensor_compress.ingest_raw(topic text, payload bytea,
    received_ns bigint DEFAULT (extract(epoch FROM clock_timestamp()) * 1000000000)::bigint)
RETURNS bigint LANGUAGE sql VOLATILE
RETURN (sensor_compress.ingest_batch(ARRAY[topic],ARRAY[payload],ARRAY[received_ns]) << 16) + 1;

CREATE FUNCTION sensor_compress.ingest(topic text, payload jsonb,
    received_ns bigint DEFAULT (extract(epoch FROM clock_timestamp()) * 1000000000)::bigint)
RETURNS bigint LANGUAGE sql VOLATILE
RETURN sensor_compress.ingest_raw(topic,convert_to(payload::text,'UTF8'),received_ns);

CREATE FUNCTION sensor_compress.mqtt_export(id bigint) RETURNS bytea
LANGUAGE sql STABLE STRICT PARALLEL SAFE
BEGIN ATOMIC
    SELECT CASE WHEN substring(b.archive FOR 4)='SCB1'::bytea
                THEN sensor_compress.decompress_bytes(b.archive)
                ELSE (SELECT sensor_compress._mqtt_restore(b.archive,d.vals,d.clocks)
                      FROM sensor_compress._mqtt_dictionary(id) AS d) END
    FROM sensor_compress.mqtt_batches b WHERE b.batch_id=id;
END;

CREATE FUNCTION sensor_compress.mqtt_payload(id bigint) RETURNS bytea
LANGUAGE sql STABLE STRICT PARALLEL SAFE
BEGIN ATOMIC
    SELECT substring(sensor_compress.mqtt_export(id >> 16) FROM m.byte_offset+1 FOR m.payload_size)
    FROM sensor_compress.mqtt_messages m WHERE m.message_id=id;
END;

CREATE FUNCTION sensor_compress.mqtt_json(id bigint) RETURNS jsonb
LANGUAGE sql STABLE STRICT PARALLEL RESTRICTED
RETURN sensor_compress._mqtt_parse(sensor_compress.mqtt_payload(id));

CREATE VIEW sensor_compress.mqtt_metrics AS
SELECT DISTINCT b.device_id, f.metric
FROM sensor_compress.mqtt_blocks b JOIN sensor_compress.mqtt_schemas s USING(schema_id)
CROSS JOIN LATERAL unnest(s.fields) f(metric);

CREATE FUNCTION sensor_compress.mqtt_read(
    device integer, metric text, start_ns bigint, stop_ns bigint
) RETURNS TABLE(time_ns bigint,value float8,message_id bigint,sample_no int)
LANGUAGE sql STABLE STRICT PARALLEL SAFE ROWS 128
BEGIN ATOMIC
    SELECT p.time_ns,p.value,(b.batch_id << 16)+p.msg_no,p.sample_no
    FROM sensor_compress.mqtt_blocks b JOIN sensor_compress.mqtt_schemas s USING(schema_id)
    CROSS JOIN LATERAL sensor_compress._mqtt_scan(
        b.signal,b.details,array_position(s.fields,metric),start_ns,stop_ns) p
    WHERE b.device_id=device AND b.slot BETWEEN start_ns/10000000000
          AND (greatest(stop_ns,1)-1)/10000000000
          AND b.lo_ns < stop_ns AND b.hi_ns >= start_ns
    ORDER BY p.time_ns,b.batch_id,p.msg_no,p.sample_no;
END;
CREATE FUNCTION sensor_compress.mqtt_read(device integer,metric text,at_ns bigint)
RETURNS TABLE(time_ns bigint,value float8,message_id bigint,sample_no int)
LANGUAGE sql STABLE STRICT PARALLEL SAFE ROWS 2
BEGIN ATOMIC
    SELECT * FROM sensor_compress.mqtt_read(device,metric,at_ns,at_ns+1);
END;
