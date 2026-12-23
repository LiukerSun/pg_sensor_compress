\echo Use "CREATE EXTENSION sensor_compress" to load this file. \quit

-- Time series blocks and log compression

CREATE FUNCTION sensor_compress.pack(times bigint[], readings double precision[])
RETURNS bytea AS 'MODULE_PATHNAME', 'sc_pack_v2'
LANGUAGE C IMMUTABLE STRICT PARALLEL SAFE;

CREATE FUNCTION sensor_compress.pack(times bigint[], readings double precision[], policy text)
RETURNS bytea AS 'MODULE_PATHNAME', 'sc_pack_v2'
LANGUAGE C IMMUTABLE STRICT PARALLEL SAFE;

CREATE FUNCTION sensor_compress.unpack(
    payload bytea, start_ns bigint DEFAULT 0, stop_ns bigint DEFAULT 9223372036854775807
) RETURNS TABLE(time_ns bigint, value double precision)
AS 'MODULE_PATHNAME', 'sc_unpack'
LANGUAGE C IMMUTABLE STRICT PARALLEL SAFE ROWS 128;

CREATE FUNCTION sensor_compress.compress_bytes(data bytea)
RETURNS bytea AS 'MODULE_PATHNAME', 'sc_compress_bytes'
LANGUAGE C IMMUTABLE STRICT PARALLEL SAFE;

CREATE FUNCTION sensor_compress.decompress_bytes(data bytea)
RETURNS bytea AS 'MODULE_PATHNAME', 'sc_decompress_bytes'
LANGUAGE C IMMUTABLE STRICT PARALLEL SAFE;

-- Create ordinary user-owned tables outside the extension's installation script.
CREATE PROCEDURE sensor_compress.create_store(schema_name text, table_name text)
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    EXECUTE format($ddl$
        CREATE TABLE %I.%I (
            block_id bigint GENERATED ALWAYS AS IDENTITY,
            stream_id bigint NOT NULL,
            lo_ns bigint NOT NULL CHECK (lo_ns >= 0),
            hi_ns bigint NOT NULL CHECK (hi_ns >= lo_ns AND hi_ns < 9223372036854775807),
            slot bigint GENERATED ALWAYS AS (lo_ns / 10000000000) STORED,
            point_count smallint NOT NULL CHECK (point_count BETWEEN 1 AND 256),
            payload bytea STORAGE EXTERNAL NOT NULL,
            CHECK (lo_ns / 10000000000 = hi_ns / 10000000000),
            PRIMARY KEY (stream_id, slot, lo_ns, block_id)
        )
    $ddl$, schema_name, table_name);
END
$$;

CREATE FUNCTION sensor_compress.block_info(
    payload bytea, start_ns bigint DEFAULT 0, stop_ns bigint DEFAULT 9223372036854775807
) RETURNS jsonb AS 'MODULE_PATHNAME', 'sc_block_info'
LANGUAGE C IMMUTABLE STRICT PARALLEL SAFE;

CREATE FUNCTION sensor_compress.repack(payload bytea, policy text DEFAULT 'auto')
RETURNS bytea LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE
BEGIN ATOMIC
    SELECT sensor_compress.pack(array_agg(p.time_ns ORDER BY p.ord),
                                array_agg(p.value ORDER BY p.ord), policy)
    FROM sensor_compress.unpack(payload) WITH ORDINALITY p(time_ns,value,ord);
END;

CREATE FUNCTION sensor_compress._write(
    dest regclass, src regclass, channel bigint, times bigint[], readings double precision[], policy text DEFAULT 'auto'
) RETURNS bigint
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    input_sql text;
    written bigint;
BEGIN
    IF policy IS NULL OR policy NOT IN ('auto','seek','legacy') THEN
        RAISE EXCEPTION 'expected auto, seek or legacy' USING ERRCODE = '22023';
    END IF;
    IF src IS NULL THEN
        IF channel IS NULL OR times IS NULL OR readings IS NULL
            OR cardinality(times) = 0 OR cardinality(times) <> cardinality(readings)
            OR array_ndims(times) <> 1 OR array_ndims(readings) <> 1 THEN
            RAISE EXCEPTION 'expected a channel and two matching nonempty vectors'
                USING ERRCODE = '22023';
        END IF;
        -- A complete, ordered single block needs neither row numbering
        -- nor array reconstruction. Compare at most 256 timestamps. Keep
        -- the public pack validation and the target's RETURNING semantics.
        IF cardinality(times) <= 256 AND array_lower(times,1) = 1
           AND times[1] / 10000000000 = times[cardinality(times)] / 10000000000 THEN
            IF pg_catalog.array_sort(times) = times THEN
                EXECUTE format($one$
                    WITH inserted AS (
                        INSERT INTO %s (stream_id, lo_ns, hi_ns, point_count, payload)
                        VALUES ($1, $2[1], $2[cardinality($2)], cardinality($2)::smallint,
                                sensor_compress.pack($2, $3, $4))
                        RETURNING point_count
                    )
                    SELECT coalesce(sum(point_count),0) FROM inserted
                $one$, dest) INTO written USING channel, times, readings, policy;
                RETURN written;
            END IF;
        END IF;
        input_sql := 'SELECT $1 AS stream_id, t AS time_ns, v AS value, 0 AS origin, pos
                      FROM unnest($2, $3) WITH ORDINALITY AS p(t, v, pos)';
    ELSE
        IF (SELECT count(*) FROM pg_attribute
            WHERE attrelid = src AND attnum > 0 AND NOT attisdropped AND
                  ((attname IN ('stream_id', 'time_ns') AND atttypid = 'bigint'::regtype)
                   OR (attname = 'value' AND atttypid = 'double precision'::regtype))) <> 3 THEN
            RAISE EXCEPTION 'source requires stream_id bigint, time_ns bigint, value double precision'
                USING ERRCODE = '42804';
        END IF;
        input_sql := format(
            'SELECT stream_id, time_ns, value, tableoid AS origin, ctid AS pos FROM %s', src);
    END IF;

    EXECUTE format($insert$
        WITH input AS (%s), numbered AS (
            SELECT stream_id, time_ns, value, time_ns / 10000000000 AS slot,
                   row_number() OVER (
                       PARTITION BY stream_id, time_ns / 10000000000
                       ORDER BY time_ns, origin, pos
                   ) AS rn
            FROM input
        ), inserted AS (
            INSERT INTO %s (stream_id, lo_ns, hi_ns, point_count, payload)
            SELECT stream_id, min(time_ns), max(time_ns), count(*)::smallint,
                   sensor_compress.pack(array_agg(time_ns ORDER BY rn),
                                        array_agg(value ORDER BY rn), $4)
            FROM numbered
            GROUP BY stream_id, slot, (rn - 1) / 256
            ORDER BY stream_id, slot, (rn - 1) / 256
            RETURNING point_count
        )
        SELECT coalesce(sum(point_count), 0) FROM inserted
    $insert$, input_sql, dest) INTO written USING channel, times, readings, policy;
    RETURN written;
END
$$;

CREATE FUNCTION sensor_compress.append(
    dest regclass, stream_id bigint, times bigint[], readings double precision[]
) RETURNS bigint LANGUAGE sql VOLATILE STRICT
RETURN sensor_compress._write(dest, NULL, stream_id, times, readings);

CREATE FUNCTION sensor_compress.compress_into(src regclass, dest regclass)
RETURNS bigint LANGUAGE sql VOLATILE STRICT
RETURN sensor_compress._write(dest, src, NULL, NULL, NULL);

CREATE FUNCTION sensor_compress.append(
    dest regclass, stream_id bigint, times bigint[], readings double precision[], policy text
) RETURNS bigint LANGUAGE sql VOLATILE STRICT
RETURN sensor_compress._write(dest, NULL, stream_id, times, readings, policy);

CREATE FUNCTION sensor_compress.compress_into(src regclass, dest regclass, policy text)
RETURNS bigint LANGUAGE sql VOLATILE STRICT
RETURN sensor_compress._write(dest, src, NULL, NULL, NULL, policy);

CREATE FUNCTION sensor_compress.read(
    store regclass, channel bigint, start_ns bigint, stop_ns bigint
) RETURNS TABLE(time_ns bigint, value double precision)
LANGUAGE plpgsql STABLE STRICT SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    IF start_ns < 0 OR start_ns > stop_ns THEN
        RAISE EXCEPTION 'invalid time range' USING ERRCODE = '22023';
    END IF;
    IF start_ns = stop_ns THEN
        RETURN;
    END IF;
    RETURN QUERY EXECUTE format($query$
        SELECT p.time_ns, p.value
        FROM %s AS b
        CROSS JOIN LATERAL sensor_compress.unpack(b.payload, $2, $3)
            WITH ORDINALITY AS p(time_ns, value, pos)
        WHERE b.stream_id = $1
          AND b.slot BETWEEN $2 / 10000000000 AND ($3 - 1) / 10000000000
          AND b.lo_ns < $3 AND b.hi_ns >= $2
        ORDER BY p.time_ns, b.block_id, p.pos
    $query$, store) USING channel, start_ns, stop_ns;
END
$$;

CREATE FUNCTION sensor_compress.read(store regclass, channel bigint, at_ns bigint)
RETURNS TABLE(time_ns bigint, value double precision) LANGUAGE sql STABLE STRICT
BEGIN ATOMIC
    SELECT * FROM sensor_compress.read(store, channel, at_ns, at_ns + 1);
END;

-- Only the caller's visible rows are considered. Keep existing bytes on ties
-- in auto mode and use physical row identity within this statement only.
CREATE FUNCTION sensor_compress.recompress(store regclass, policy text DEFAULT 'auto')
RETURNS bigint LANGUAGE plpgsql STRICT SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    changed bigint;
BEGIN
    IF policy NOT IN ('auto','seek','legacy') THEN
        RAISE EXCEPTION 'expected auto, seek or legacy' USING ERRCODE = '22023';
    END IF;
    EXECUTE format($query$
        WITH candidates AS MATERIALIZED (
            SELECT tableoid, ctid, sensor_compress.repack(payload, $1) AS packed
            FROM %1$s
        )
        UPDATE %1$s AS b SET payload = c.packed
        FROM candidates AS c
        WHERE b.tableoid = c.tableoid AND b.ctid = c.ctid
          AND CASE WHEN $1 = 'auto' THEN octet_length(c.packed) < octet_length(b.payload)
                   ELSE c.packed <> b.payload END
    $query$, store) USING policy;
    GET DIAGNOSTICS changed = ROW_COUNT;
    RETURN changed;
END
$$;

-- The order of readings is part of the log's persistent decoding contract.
CREATE FUNCTION sensor_compress.compress_log(data bytea, readings double precision[])
RETURNS bytea AS 'MODULE_PATHNAME', 'sc_compress_log'
LANGUAGE C IMMUTABLE STRICT PARALLEL SAFE;

CREATE FUNCTION sensor_compress.decompress_log(data bytea, readings double precision[])
RETURNS bytea AS 'MODULE_PATHNAME', 'sc_decompress_log'
LANGUAGE C IMMUTABLE STRICT PARALLEL SAFE;

-- MQTT ingestion and retrieval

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

-- Archive codecs and planner support

CREATE FUNCTION sensor_compress._columnar_supported(regtype)
RETURNS boolean AS 'MODULE_PATHNAME', 'sc_columnar_supported'
LANGUAGE C STABLE STRICT PARALLEL SAFE;

CREATE FUNCTION sensor_compress._binary_size(anyelement)
RETURNS integer AS 'MODULE_PATHNAME', 'sc_binary_size'
LANGUAGE C STABLE STRICT;

CREATE FUNCTION sensor_compress._column_encode(anyarray)
RETURNS bytea AS 'MODULE_PATHNAME', 'sc_column_encode'
LANGUAGE C STABLE STRICT;

-- stats, block bounds and time_att are planner inputs. A NULL mask means
-- every column. Only the statistics rewrite may request a placeholder.
CREATE FUNCTION sensor_compress._archive_rows(
    payload bytea, row_type anyarray, stats jsonb, n integer,
    lo anycompatible, hi anycompatible, time_att integer, mask bytea, stub boolean
) RETURNS SETOF anyelement AS 'MODULE_PATHNAME', 'sc_archive_rows'
LANGUAGE C STABLE PARALLEL SAFE COST 100 ROWS 1000
SET DateStyle = 'ISO, YMD' SET TimeZone = 'UTC';

CREATE FUNCTION sensor_compress.archive_metrics(reset boolean DEFAULT false)
RETURNS jsonb AS 'MODULE_PATHNAME', 'sc_archive_metrics'
LANGUAGE C VOLATILE STRICT PARALLEL UNSAFE;

CREATE FUNCTION sensor_compress.archive_cache_clear()
RETURNS integer AS 'MODULE_PATHNAME', 'sc_archive_cache_clear'
LANGUAGE C VOLATILE PARALLEL UNSAFE;

CREATE FUNCTION sensor_compress._archive_decode(payload bytea, row_type anyarray)
RETURNS anyarray
LANGUAGE plpgsql STABLE STRICT SET search_path = pg_catalog, pg_temp
SET DateStyle = 'ISO, YMD' SET IntervalStyle = 'postgres' SET TimeZone = 'UTC'
SET extra_float_digits = 3 SET bytea_output = 'hex' SET lc_monetary = 'C'
AS $$
BEGIN
    IF substring(payload FROM 1 FOR 4) = 'SCC1'::bytea THEN
        SELECT array_agg(r.*) INTO row_type FROM sensor_compress._archive_rows(
            payload, row_type, NULL, NULL, 0, 0, 1, NULL, false) r;
        RETURN row_type;
    END IF;
    row_type := convert_from(sensor_compress.decompress_bytes(payload), 'UTF8');
    RETURN row_type;
END
$$;

CREATE FUNCTION sensor_compress._archive_encode(items anyarray)
RETURNS bytea
LANGUAGE plpgsql STABLE STRICT SET search_path = pg_catalog, pg_temp
SET DateStyle = 'ISO, YMD' SET IntervalStyle = 'postgres' SET TimeZone = 'UTC'
SET extra_float_digits = 3 SET bytea_output = 'hex' SET lc_monetary = 'C'
AS $$
DECLARE
    packed bytea;
BEGIN
    packed := sensor_compress.compress_bytes(convert_to(items::text, 'UTF8'));
    -- Refuse to move data when a type cannot survive a text round trip.
    IF array_send(items) IS DISTINCT FROM
       array_send(sensor_compress._archive_decode(packed, items)) THEN
        RAISE EXCEPTION 'archive round-trip check failed' USING ERRCODE = '22000';
    END IF;
    RETURN packed;
END
$$;

-- Keep the unoptimized view usable in sessions without the planner hook.
-- Exposing the metadata here also records the view's column dependencies
-- and normal privilege checks. The planner recognizes this exact marker.
CREATE FUNCTION sensor_compress._archive_read(
    payload bytea, row_type anyarray, stats jsonb, n integer,
    lo anycompatible, hi anycompatible, time_att integer
) RETURNS anyarray LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp
AS $$ SELECT sensor_compress._archive_decode($1, $2) $$;

-- Use the nine-argument reader for whole-array verification.
-- Only newly bound views carry planner slots for filters and device metadata.
CREATE FUNCTION sensor_compress._archive_rows(
    payload bytea, row_type anyarray, stats jsonb, n integer,
    lo anycompatible, hi anycompatible, time_att integer, mask bytea, stub boolean,
    predicates bigint[], device_att integer, device_ids bigint[]
) RETURNS SETOF anyelement AS 'MODULE_PATHNAME', 'sc_archive_rows'
LANGUAGE C STABLE PARALLEL SAFE COST 100 ROWS 1000
SET DateStyle = 'ISO, YMD' SET TimeZone = 'UTC';

CREATE FUNCTION sensor_compress._archive_key(anyelement)
RETURNS bigint AS 'MODULE_PATHNAME', 'sc_archive_key'
LANGUAGE C IMMUTABLE STRICT PARALLEL SAFE;

-- The planner supplies the record definition and text bounds in a private
-- query tree. Stored views keep their original reader and dependencies.
CREATE FUNCTION sensor_compress._archive_project(
    payload bytea, row_type anyarray, n integer, mask bytea,
    predicates bigint[], bounds text[]
) RETURNS SETOF record AS 'MODULE_PATHNAME', 'sc_archive_project'
LANGUAGE C STABLE PARALLEL SAFE COST 100 ROWS 1000
SET DateStyle = 'ISO, YMD' SET TimeZone = 'UTC';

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

-- Planner-only substitution. Neither cached data nor the function OID
-- are stored in archive blocks or view definitions.
CREATE FUNCTION sensor_compress._archive_regexp_replace(text, text, text)
RETURNS text AS 'MODULE_PATHNAME', 'sc_archive_regexp_replace'
LANGUAGE C IMMUTABLE STRICT PARALLEL SAFE;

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

CREATE FUNCTION sensor_compress._verified_columns(items anyarray)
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
CREATE FUNCTION sensor_compress._archive_stats(items anyarray)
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

-- Private reader for the planner's transient UNION ALL arms. The original
-- view, permissions, stored statistics and column frames remain unchanged.
CREATE FUNCTION sensor_compress._archive_group(
    payload bytea, row_type anyarray, n integer, operations integer[],
    nonempty integer, pattern text, replacement text
) RETURNS SETOF record AS 'MODULE_PATHNAME', 'sc_archive_group'
LANGUAGE C STABLE PARALLEL SAFE COST 100 ROWS 1000
SET DateStyle = 'ISO, YMD' SET TimeZone = 'UTC';

-- Archive validation and read views

-- Plain archives do not acquire triggers, columns, policies or side tables.
-- The marker prevents accidental changes to append-only input. It is not
-- authorization: only the trusted archive worker should have DELETE privileges.
CREATE FUNCTION sensor_compress._append_only() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    IF TG_OP = 'DELETE' AND current_setting('sensor_compress.archive_move',true) = 'on' THEN
        RETURN NULL;
    END IF;
    RAISE EXCEPTION 'archive keys and latest rows require append-only input'
        USING ERRCODE = '0A000';
END
$$;

-- The only supported RLS configuration is the project policy installed by
-- configure_archive_features. Never copy arbitrary source policies to blocks.
CREATE FUNCTION sensor_compress._archive_target(
    src regclass, OUT blocks text, OUT settings text, OUT combined text,
    OUT row_type text, OUT layout jsonb
) RETURNS record
LANGUAGE plpgsql STABLE STRICT SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    ns name;
    rel name;
BEGIN
    SELECT n.nspname, c.relname INTO ns, rel
    FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE c.oid = src AND c.relkind = 'r'
      AND (NOT c.relrowsecurity OR (NOT c.relforcerowsecurity AND
          EXISTS (SELECT FROM pg_policy WHERE polrelid=src AND polname='sc_project_read')
          AND EXISTS (SELECT FROM pg_policy WHERE polrelid=src AND polname='sc_project_insert')
          AND NOT EXISTS (SELECT FROM pg_policy WHERE polrelid=src
                          AND polname NOT IN ('sc_project_read','sc_project_insert'))
          AND EXISTS (SELECT FROM pg_class v WHERE v.relnamespace=c.relnamespace
                      AND v.relname=c.relname||'_all' AND v.relkind='v'
                      AND 'security_barrier=true'=ANY(v.reloptions))
          AND EXISTS (SELECT FROM pg_class b WHERE b.relnamespace=c.relnamespace
                      AND b.relname=c.relname||'_sc_blocks' AND b.relrowsecurity)
          AND EXISTS (SELECT FROM pg_class o WHERE o.relnamespace=c.relnamespace
                      AND o.relname=c.relname||'_sc_opts' AND o.relkind='v'
                      AND o.relowner=c.relowner)))
      AND NOT EXISTS (SELECT FROM pg_inherits WHERE inhrelid = src OR inhparent = src);
    IF NOT FOUND THEN
        RAISE EXCEPTION 'expected a standalone ordinary table without row-level security'
            USING ERRCODE = '0A000';
    END IF;
    IF octet_length(rel::text || '_sc_blocks') > current_setting('max_identifier_length')::int THEN
        RAISE EXCEPTION 'table name too long for archive suffixes' USING ERRCODE = '42622';
    END IF;
    -- DELETE must not cascade into other tables or be rewritten by a rule.
    IF EXISTS (SELECT FROM pg_constraint WHERE confrelid = src AND contype = 'f')
       OR EXISTS (SELECT FROM pg_trigger WHERE tgrelid = src AND NOT tgisinternal
                  AND (tgtype & 8) <> 0 AND tgenabled <> 'D'
                  AND NOT (tgfoid='sensor_compress._append_only()'::regprocedure
                           AND tgname='sc_append_only' AND (tgtype & 1)=0))
       OR EXISTS (SELECT FROM pg_rewrite WHERE ev_class = src AND ev_type = '4') THEN
        RAISE EXCEPTION 'cannot archive a table with incoming foreign keys, DELETE triggers or DELETE rules'
            USING ERRCODE = '0A000';
    END IF;
    blocks := format('%I.%I', ns, rel || '_sc_blocks');
    settings := format('%I.%I', ns, rel || '_sc_config');
    combined := format('%I.%I', ns, rel || '_all');
    row_type := format('%I.%I', ns, rel || '_sc_row');
    SELECT jsonb_agg(jsonb_build_array(attname, format_type(atttypid, atttypmod)) ORDER BY attnum)
    INTO layout FROM pg_attribute
    WHERE attrelid = src AND attnum > 0 AND NOT attisdropped;
END
$$;

-- Both branches, including already mixed blocks, must be filtered before
-- caller-supplied expressions. Preserve the view OID, grants and dependants.
CREATE FUNCTION sensor_compress._archive_view(
    src regclass, blocks text, combined text, row_type text, time_column text,
    columnar boolean, device_column text, project_column text
) RETURNS text
LANGUAGE plpgsql STABLE SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    time_att integer;
    device_att integer;
    body text;
    acl text;
BEGIN
    SELECT attnum INTO STRICT time_att FROM pg_attribute
    WHERE attrelid=(SELECT typrelid FROM pg_type WHERE oid=to_regtype(row_type))
      AND attname::text=time_column AND NOT attisdropped;
    body := format('SELECT * FROM ONLY %s UNION ALL SELECT r.* FROM %s b CROSS JOIN LATERAL ',
                   src, blocks);
    IF columnar THEN
        IF device_column IS NOT NULL THEN
            SELECT attnum INTO STRICT device_att FROM pg_attribute
            WHERE attrelid=(SELECT typrelid FROM pg_type WHERE oid=to_regtype(row_type))
              AND attname::text=device_column AND NOT attisdropped;
        END IF;
        body := body || format($ddl$
            sensor_compress._archive_rows(
                b.payload, ARRAY[]::%s[], b.column_stats, b.row_count,
                b.first_time, b.last_time, %s, NULL::bytea, false,
                NULL::bigint[], %s, %s) AS r
        $ddl$, row_type, time_att, coalesce(device_att,0),
               CASE WHEN device_column IS NULL THEN 'NULL::bigint[]' ELSE 'b.device_ids' END);
    ELSE
        body := body || format($ddl$
            unnest(sensor_compress._archive_read(
                b.payload, ARRAY[]::%s[], b.column_stats, b.row_count,
                b.first_time, b.last_time, %s)) AS r
        $ddl$, row_type, time_att);
    END IF;
    IF project_column IS NULL THEN
        RETURN format('CREATE OR REPLACE VIEW %s AS %s', combined, body);
    END IF;
    SELECT format('%I.%I',n.nspname,c.relname||'_sc_acl') INTO STRICT acl
        FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE c.oid=src;
    RETURN format($ddl$
        CREATE OR REPLACE VIEW %s WITH (security_barrier=true) AS
        SELECT data.* FROM (%s) data
        WHERE pg_has_role((SELECT relowner FROM pg_class WHERE oid=%L::regclass),'USAGE')
           OR data.%I IN (SELECT project_id FROM %s WHERE grantee=to_regrole(quote_ident(current_user)))
    $ddl$, combined, body, src, project_column, acl);
END
$$;

-- Archive tables and configuration

-- Rebinding a window or a device index must preserve project isolation.
CREATE PROCEDURE sensor_compress._bind_archive(
    source_table regclass, time_column text, hot_days integer,
    block_seconds integer, time_unit text, requested_device text, requested_group boolean,
    requested_on_demand boolean DEFAULT NULL, hot_seconds bigint DEFAULT NULL
)
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    target record;
    previous record;
    coltype regtype;
    attributes text;
    project_column text;
    opts text;
    need_view boolean;
    columnar boolean;
    old_device text;
    device_att integer := 0;
    zone text := current_setting('TimeZone');
BEGIN
    IF source_table IS NULL OR time_column IS NULL OR time_column = '' THEN
        RAISE EXCEPTION 'a source table and an explicit time column are required'
            USING ERRCODE = '22023';
    END IF;
    IF num_nonnulls(hot_days, hot_seconds) <> 1
       OR hot_days NOT BETWEEN 0 AND 100000
       OR hot_seconds NOT BETWEEN 0 AND 8640000000
       OR block_seconds IS NULL OR block_seconds <= 0 THEN
        RAISE EXCEPTION 'expected one valid retention window and positive block_seconds'
            USING ERRCODE = '22023';
    END IF;
    IF NOT EXISTS (SELECT FROM pg_class WHERE oid = source_table
                   AND pg_has_role(relowner, 'USAGE')) THEN
        RAISE EXCEPTION 'only the table owner can configure this archive'
            USING ERRCODE = '42501';
    END IF;
    EXECUTE format('LOCK TABLE ONLY %s IN SHARE UPDATE EXCLUSIVE MODE', source_table);
    SELECT * INTO target FROM sensor_compress._archive_target(source_table);
    SELECT atttypid INTO coltype FROM pg_attribute
    WHERE attrelid = source_table AND attname::text = time_column
      AND attnum > 0 AND NOT attisdropped;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'unknown time column % on %', time_column, source_table
            USING ERRCODE = '42703';
    END IF;
    IF coltype IN ('integer'::regtype, 'bigint'::regtype) THEN
        IF time_unit IS NULL OR time_unit NOT IN ('s', 'ms', 'us', 'ns') THEN
            RAISE EXCEPTION 'integer time columns require time_unit s, ms, us or ns'
                USING ERRCODE = '22023';
        END IF;
    ELSIF coltype NOT IN ('date'::regtype, 'timestamp'::regtype, 'timestamptz'::regtype)
          OR time_unit IS NOT NULL THEN
        RAISE EXCEPTION 'use date, timestamp, timestamptz or an integer with an explicit unit'
            USING ERRCODE = '22023';
    END IF;

    IF coltype = 'date'::regtype AND hot_seconds IS NOT NULL THEN
        IF hot_seconds % 86400 <> 0 THEN
            RAISE EXCEPTION 'date requires whole days' USING ERRCODE = '22023';
        END IF;
        hot_days := (hot_seconds / 86400)::integer;
        hot_seconds := NULL;
    END IF;

    need_view := to_regclass(target.settings) IS NULL;
    IF need_view THEN
        -- Freeze the decoder's column list. Adding a column to the live table
        -- must not make previously verified arrays impossible to read.
        SELECT string_agg(format('%I %s%s', attname, format_type(atttypid, atttypmod),
                   CASE WHEN attcollation = 0 THEN ''
                        ELSE format(' COLLATE %s', attcollation::regcollation) END),
                   ', ' ORDER BY attnum)
        INTO attributes FROM pg_attribute
        WHERE attrelid = source_table AND attnum > 0 AND NOT attisdropped;
        EXECUTE format('CREATE TYPE %s AS (%s)', target.row_type, attributes);
        EXECUTE format($ddl$
            CREATE TABLE %s (
                block_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                block_seconds integer NOT NULL CHECK (block_seconds > 0),
                slot bigint NOT NULL,
                first_time %s NOT NULL,
                last_time %s NOT NULL CHECK (last_time >= first_time),
                row_count integer NOT NULL CHECK (row_count > 0),
                payload bytea STORAGE EXTERNAL NOT NULL,
                column_stats jsonb
            )
        $ddl$, target.blocks, coltype, coltype);
        EXECUTE format('CREATE INDEX ON %s (first_time, last_time)', target.blocks);
        EXECUTE format('CREATE INDEX ON %s (last_time)', target.blocks);
    ELSE
        EXECUTE format('SELECT * FROM %s', target.settings) INTO STRICT previous;
        IF previous.source_table IS DISTINCT FROM source_table
           OR previous.blocks_table IS DISTINCT FROM to_regclass(target.blocks)
           OR previous.all_rows IS DISTINCT FROM to_regclass(target.combined)
           OR previous.layout IS DISTINCT FROM target.layout
           OR previous.time_column IS DISTINCT FROM time_column
           OR previous.time_unit IS DISTINCT FROM time_unit THEN
            RAISE EXCEPTION 'archive binding or source schema changed' USING ERRCODE = '55000';
        END IF;
        zone := previous.time_zone;
        IF requested_on_demand IS NULL THEN
            requested_on_demand := previous.on_demand_stats;
        END IF;
        old_device := previous.device_column;
        IF requested_device IS NULL THEN
            requested_device := old_device;
            requested_group := previous.group_by_device;
        ELSIF old_device IS NOT NULL AND requested_device <> old_device THEN
            -- An old exact set must never be used with a different column.
            RAISE EXCEPTION 'device column is already bound to %', old_device
                USING ERRCODE='55000';
        END IF;
    END IF;

    columnar := sensor_compress._columnar_supported(to_regtype(target.row_type));
    IF requested_device IS NOT NULL THEN
        SELECT a.attnum INTO device_att
        FROM pg_attribute a JOIN pg_type t ON t.typrelid=a.attrelid
        WHERE t.oid=to_regtype(target.row_type) AND a.attnum>0 AND NOT a.attisdropped
          AND a.attname::text=requested_device
          AND a.atttypid IN ('int2'::regtype,'int4'::regtype,'int8'::regtype,
                             'text'::regtype,'varchar'::regtype);
        IF NOT columnar OR device_att IS NULL OR requested_device=time_column THEN
            RAISE EXCEPTION 'device index requires a separate integer, text or varchar column on a columnar archive'
                USING ERRCODE='22023';
        END IF;
        IF old_device IS NULL THEN
            -- NULL means unknown, including blocks which predate the binding.
            EXECUTE format('ALTER TABLE %s ADD COLUMN device_ids bigint[]',target.blocks);
            EXECUTE format('CREATE INDEX ON %s USING gin(device_ids)',target.blocks);
            EXECUTE format('CREATE INDEX ON %s(block_id) WHERE device_ids IS NULL',target.blocks);
        END IF;
    END IF;
    SELECT format('%I.%I',n.nspname,c.relname||'_sc_opts') INTO opts
    FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
    WHERE c.oid=source_table AND c.relrowsecurity;
    IF FOUND THEN
        EXECUTE format('SELECT project_column FROM %s WHERE project_column IS NOT NULL',opts)
            INTO STRICT project_column;
    END IF;
    IF need_view OR columnar THEN
        EXECUTE sensor_compress._archive_view(source_table,target.blocks,target.combined,
            target.row_type,time_column,columnar,requested_device,project_column);
    END IF;

    -- Regclass constants in the view maintain dependencies through pg_dump.
    EXECUTE format($ddl$
        CREATE OR REPLACE VIEW %s AS
        SELECT %L::regclass AS source_table, %L::regclass AS blocks_table,
               %L::regclass AS all_rows, %L::text AS time_column,
               %L::integer AS hot_days, %L::integer AS block_seconds,
               %L::text AS time_unit, %L::text AS time_zone, %L::jsonb AS layout,
               %L::boolean AS columnar, %L::text AS device_column,
               %L::boolean AS group_by_device, %L::boolean AS on_demand_stats,
               %L::bigint AS hot_seconds
    $ddl$, target.settings, source_table, target.blocks, target.combined,
           time_column, hot_days, block_seconds, time_unit, zone, target.layout, columnar,
           requested_device, requested_device IS NOT NULL AND coalesce(requested_group,false),
           coalesce(requested_on_demand,false),
           hot_seconds);
END
$$;

-- Public archive settings

CREATE PROCEDURE sensor_compress.configure_archive(
    source_table regclass, time_column text, hot_days integer,
    block_seconds integer DEFAULT 3600, time_unit text DEFAULT NULL
)
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    CALL sensor_compress._bind_archive(source_table,time_column,hot_days,
        block_seconds,time_unit,NULL,NULL);
END
$$;

-- Require all six arguments here so even untyped literals in legacy calls
-- still resolve to the original procedure. Pass NULL for non-integer time.
CREATE PROCEDURE sensor_compress.configure_archive(
    source_table regclass, time_column text, hot_days integer,
    block_seconds integer, time_unit text, on_demand_stats boolean
)
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    IF on_demand_stats IS NULL THEN
        RAISE EXCEPTION 'on_demand_stats must be true or false' USING ERRCODE='22023';
    END IF;
    CALL sensor_compress._bind_archive(source_table,time_column,hot_days,
        block_seconds,time_unit,NULL,NULL,on_demand_stats);
END
$$;

CREATE PROCEDURE sensor_compress.configure_archive_seconds(
    source_table regclass, time_column text, hot_seconds bigint,
    block_seconds integer DEFAULT 3600, time_unit text DEFAULT NULL,
    on_demand_stats boolean DEFAULT NULL
)
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    CALL sensor_compress._bind_archive(source_table,time_column,NULL,
        block_seconds,time_unit,NULL,NULL,on_demand_stats,hot_seconds);
END
$$;

CREATE PROCEDURE sensor_compress.configure_device_index(
    source_table regclass, device_column text, group_by_device boolean DEFAULT false
)
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    target record;
    cfg record;
BEGIN
    IF source_table IS NULL OR device_column IS NULL OR device_column='' OR group_by_device IS NULL THEN
        RAISE EXCEPTION 'a bound archive and a device column are required' USING ERRCODE='22023';
    END IF;
    EXECUTE format('LOCK TABLE ONLY %s IN SHARE UPDATE EXCLUSIVE MODE',source_table);
    SELECT * INTO target FROM sensor_compress._archive_target(source_table);
    EXECUTE format('SELECT * FROM %s',target.settings) INTO STRICT cfg;
    CALL sensor_compress._bind_archive(source_table,cfg.time_column,cfg.hot_days,
        cfg.block_seconds,cfg.time_unit,device_column,group_by_device,NULL,
        cfg.hot_seconds);
END
$$;

-- Retention and transactional archiving

-- Keep the indexable predicate, time scale and cutoff identical for the
-- read-only backlog query and the writer. Neither path counts the full table.
CREATE FUNCTION sensor_compress._archive_window(source_table regclass)
RETURNS TABLE (
    blocks text, row_type text, blocks_table regclass, time_column text,
    block_seconds integer, columnar boolean, on_demand_stats boolean,
    device_column text, group_by_device boolean,
    bound_type regtype, cutoff text, units bigint, finite_sql text
)
LANGUAGE plpgsql STABLE STRICT SET search_path = pg_catalog, pg_temp
SET DateStyle = 'ISO, YMD' SET TimeZone = 'UTC'
AS $$
DECLARE
    target record;
    cfg record;
    seconds bigint;
    boundary timestamptz;
BEGIN
    SELECT * INTO target FROM sensor_compress._archive_target(source_table);
    IF to_regclass(target.settings) IS NULL THEN
        RAISE EXCEPTION 'configure_archive must first bind a time column for %', source_table
            USING ERRCODE = '55000';
    END IF;
    EXECUTE format('SELECT * FROM %s', target.settings) INTO STRICT cfg;
    IF cfg.source_table IS DISTINCT FROM source_table
       OR cfg.blocks_table IS DISTINCT FROM to_regclass(target.blocks)
       OR cfg.all_rows IS DISTINCT FROM to_regclass(target.combined)
       OR cfg.layout IS DISTINCT FROM target.layout THEN
        RAISE EXCEPTION 'archive binding or source schema changed' USING ERRCODE = '55000';
    END IF;
    SELECT atttypid INTO STRICT bound_type FROM pg_attribute WHERE attrelid = source_table
        AND attname::text = cfg.time_column AND attnum > 0 AND NOT attisdropped;

    seconds := cfg.hot_seconds;
    IF num_nonnulls(cfg.hot_days, seconds) <> 1 OR cfg.hot_days NOT BETWEEN 0 AND 100000
       OR seconds NOT BETWEEN 0 AND 8640000000
       OR (seconds IS NOT NULL AND bound_type = 'date'::regtype) THEN
        RAISE EXCEPTION 'invalid retention setting' USING ERRCODE = '22023';
    END IF;

    blocks := target.blocks;
    row_type := target.row_type;
    blocks_table := cfg.blocks_table;
    time_column := cfg.time_column;
    block_seconds := cfg.block_seconds;
    columnar := cfg.columnar;
    on_demand_stats := cfg.on_demand_stats;
    device_column := cfg.device_column;
    group_by_device := cfg.group_by_device;
    units := 1;
    finite_sql := '';
    boundary := statement_timestamp() -
        coalesce(seconds, cfg.hot_days::bigint * 86400) * interval '1 second';
    IF cfg.time_unit IS NOT NULL THEN
        units := CASE cfg.time_unit WHEN 's' THEN 1 WHEN 'ms' THEN 1000
                  WHEN 'us' THEN 1000000 WHEN 'ns' THEN 1000000000 END;
        IF units IS NULL OR bound_type NOT IN ('int4'::regtype,'int8'::regtype) THEN
            RAISE EXCEPTION 'invalid integer time unit' USING ERRCODE = '22023';
        END IF;
        -- Integer t < fractional cutoff iff t < ceil(cutoff), even before 1970.
        cutoff := ceil(extract(epoch FROM boundary) * units)::bigint::text;
        bound_type := 'bigint'::regtype;
    ELSE
        IF bound_type = 'date'::regtype THEN
            cutoff := ((statement_timestamp() AT TIME ZONE cfg.time_zone)::date - cfg.hot_days)::text;
        ELSIF bound_type = 'timestamp'::regtype THEN
            cutoff := (boundary AT TIME ZONE cfg.time_zone)::text;
        ELSIF bound_type = 'timestamptz'::regtype THEN
            cutoff := boundary::text;
        ELSE
            RAISE EXCEPTION 'missing time unit' USING ERRCODE = '22023';
        END IF;
        finite_sql := format('AND isfinite(s.%I)', cfg.time_column);
    END IF;
    RETURN NEXT;
END
$$;

CREATE FUNCTION sensor_compress.archive_backlog(source_table regclass)
RETURNS TABLE (cutoff text, oldest text, overdue_seconds numeric)
LANGUAGE plpgsql STABLE STRICT SET search_path = pg_catalog, pg_temp
SET DateStyle = 'ISO, YMD' SET TimeZone = 'UTC'
AS $$
DECLARE
    cfg record;
BEGIN
    SELECT * INTO STRICT cfg FROM sensor_compress._archive_window(source_table);
    cutoff := cfg.cutoff;
    EXECUTE format('SELECT s.%1$I::text FROM ONLY %2$s AS s
                    WHERE s.%1$I < $1::%3$s %4$s ORDER BY s.%1$I LIMIT 1',
                   cfg.time_column,source_table,cfg.bound_type,cfg.finite_sql)
        INTO oldest USING cutoff;
    IF oldest IS NOT NULL THEN
        overdue_seconds := CASE cfg.bound_type
            WHEN 'bigint'::regtype THEN (cutoff::numeric - oldest::numeric) / cfg.units
            WHEN 'date'::regtype THEN (cutoff::date - oldest::date)::numeric * 86400
            WHEN 'timestamp'::regtype THEN extract(epoch FROM cutoff::timestamp)
                                            - extract(epoch FROM oldest::timestamp)
            ELSE extract(epoch FROM cutoff::timestamptz) - extract(epoch FROM oldest::timestamptz)
        END;
    END IF;
    RETURN NEXT;
END
$$;

-- One call moves at most batch_size rows. Selection, verification, insertion
-- and removal are part of the caller's transaction. Archiving never runs on INSERT.
CREATE FUNCTION sensor_compress.compress_expired(
    source_table regclass, batch_size integer DEFAULT 10000
) RETURNS bigint
LANGUAGE plpgsql VOLATILE SET search_path = pg_catalog, pg_temp
SET DateStyle = 'ISO, YMD' SET IntervalStyle = 'postgres' SET TimeZone = 'UTC'
SET extra_float_digits = 3 SET bytea_output = 'hex' SET lc_monetary = 'C'
SET sensor_compress.archive_move = 'on'
AS $$
DECLARE
    cfg record;
    tick_sql text;
    stats boolean;
    columnar boolean;
    device text;
    grouping text := '';
    device_expr text := '';
    removed bigint;
    archived bigint;
BEGIN
    IF source_table IS NULL OR batch_size IS NULL OR batch_size NOT BETWEEN 1 AND 100000 THEN
        RAISE EXCEPTION 'expected a table and batch_size in 1..100000' USING ERRCODE = '22023';
    END IF;
    EXECUTE format('LOCK TABLE ONLY %s IN ROW EXCLUSIVE MODE', source_table);
    SELECT * INTO STRICT cfg FROM sensor_compress._archive_window(source_table);
    tick_sql := CASE WHEN cfg.bound_type = 'bigint'::regtype
                     THEN format('s.%I::bigint', cfg.time_column)
                     ELSE format('floor(extract(epoch FROM s.%I))::bigint', cfg.time_column) END;

    stats := NOT cfg.on_demand_stats;
    columnar := cfg.columnar
                AND current_setting('sensor_compress.enable_columnar_writes',true)::boolean IS NOT FALSE;

    device := cfg.device_column;
    IF device IS NOT NULL THEN
        device_expr := ', array_remove(array_agg(DISTINCT device_id ORDER BY device_id),NULL::bigint)';
        IF cfg.group_by_device THEN
            grouping := ', device_id';
        END IF;
    END IF;

    -- Use floor division for pre-epoch data without negating INT64_MIN.
    -- In a 4 MiB cumulative-size bucket only the first row can straddle its
    -- lower boundary. Isolate larger rows to respect the codec's 8 MiB limit.
    EXECUTE format($move$
        WITH ready AS (
            SELECT s.ctid FROM ONLY %1$s AS s
            WHERE s.%2$I < $2::%3$s %4$s
            ORDER BY s.%2$I, s.ctid
            LIMIT $1 FOR UPDATE OF s SKIP LOCKED
        ), moved AS (
            DELETE FROM ONLY %1$s AS s USING ready
            WHERE s.ctid = ready.ctid
            RETURNING ROW(s.*)::%9$s AS item, s.ctid AS pos, s.%2$I AS ts, %5$s AS tick%12$s
        ), measured AS (
            SELECT item, pos, ts%13$s,
                   CASE WHEN tick >= 0 THEN tick / $3
                        ELSE -1 - ((-1 - tick) / $3) END AS slot,
                   %10$s AS bytes
            FROM moved
        ), grouped AS (
            SELECT *, sum(bytes) OVER (PARTITION BY slot%14$s ORDER BY ts, pos) / 4194303 AS chunk
            FROM measured
        ), saved AS (
            INSERT INTO %6$s (block_seconds, slot, first_time, last_time, row_count, payload%7$s)
            SELECT $4, slot, min(ts), max(ts), count(*)::integer,
                   sensor_compress.%11$I(array_agg(item ORDER BY ts, pos))%8$s
            FROM grouped
            GROUP BY slot%14$s, chunk, (bytes > 4194303)
            RETURNING row_count
        )
        SELECT (SELECT count(*) FROM moved), coalesce(sum(row_count), 0) FROM saved
    $move$, source_table, cfg.time_column, cfg.bound_type, cfg.finite_sql, tick_sql, cfg.blocks,
           CASE WHEN stats THEN ', column_stats' ELSE '' END ||
               CASE WHEN device IS NULL THEN '' ELSE ', device_ids' END,
           CASE WHEN stats THEN ', sensor_compress._archive_stats(array_agg(item ORDER BY ts, pos))' ELSE '' END || device_expr,
           cfg.row_type,
           CASE WHEN columnar THEN 'sensor_compress._binary_size(item)'
                ELSE 'octet_length(convert_to(ARRAY[item]::text, ''UTF8'')) - 1' END,
           CASE WHEN columnar THEN '_verified_columns' ELSE '_archive_encode' END,
           CASE WHEN device IS NULL THEN '' ELSE format(', sensor_compress._archive_key(s.%I) AS device_id',device) END,
           CASE WHEN device IS NULL THEN '' ELSE ', device_id' END, grouping)
        INTO removed, archived USING batch_size, cfg.cutoff, cfg.block_seconds * cfg.units, cfg.block_seconds;
    IF archived <> removed THEN
        RAISE EXCEPTION 'archive count mismatch: % removed, % archived', removed, archived;
    END IF;
    RETURN archived;
END
$$;

-- Repacking and index maintenance

-- Limited, resumable migration. Keep the compressed bytes and all block IDs.
CREATE FUNCTION sensor_compress.backfill_archive_stats(
    source_table regclass, batch_size integer DEFAULT 100
) RETURNS bigint LANGUAGE plpgsql VOLATILE
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    target record;
    cfg record;
    updated bigint;
BEGIN
    IF source_table IS NULL OR batch_size IS NULL OR batch_size NOT BETWEEN 1 AND 10000 THEN
        RAISE EXCEPTION 'expected a table and batch_size in 1..10000' USING ERRCODE='22023';
    END IF;
    EXECUTE format('LOCK TABLE ONLY %s IN ACCESS SHARE MODE', source_table);
    SELECT * INTO target FROM sensor_compress._archive_target(source_table);
    EXECUTE format('SELECT * FROM %s',target.settings) INTO STRICT cfg;
    IF cfg.source_table IS DISTINCT FROM source_table
       OR cfg.blocks_table IS DISTINCT FROM to_regclass(target.blocks)
       OR cfg.all_rows IS DISTINCT FROM to_regclass(target.combined)
       OR cfg.layout IS DISTINCT FROM target.layout THEN
        RAISE EXCEPTION 'archive binding or source schema changed' USING ERRCODE='55000';
    END IF;
    EXECUTE format($sql$
        WITH todo AS (
            SELECT block_id FROM %1$s WHERE column_stats IS NULL
            ORDER BY block_id LIMIT $1 FOR UPDATE SKIP LOCKED
        )
        UPDATE %1$s b SET column_stats=sensor_compress._archive_stats(
            sensor_compress._archive_decode(b.payload, ARRAY[]::%2$s[]))
        FROM todo WHERE b.block_id=todo.block_id
    $sql$,target.blocks,target.row_type) USING batch_size;
    GET DIAGNOSTICS updated=ROW_COUNT;
    RETURN updated;
END
$$;

-- Row locks and the round-trip check cover the entire batch in either direction.
CREATE FUNCTION sensor_compress.repack_archive(
    source_table regclass, batch_size integer DEFAULT 100, columnar boolean DEFAULT true
) RETURNS bigint LANGUAGE plpgsql VOLATILE
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    target record;
    cfg record;
    updated bigint;
BEGIN
    IF columnar IS NULL OR source_table IS NULL OR batch_size IS NULL OR batch_size NOT BETWEEN 1 AND 10000 THEN
        RAISE EXCEPTION 'expected a table and batch_size in 1..10000' USING ERRCODE='22023';
    END IF;
    EXECUTE format('LOCK TABLE ONLY %s IN ACCESS SHARE MODE', source_table);
    SELECT * INTO target FROM sensor_compress._archive_target(source_table);
    EXECUTE format('SELECT * FROM %s',target.settings) INTO STRICT cfg;
    IF cfg.source_table IS DISTINCT FROM source_table
       OR cfg.blocks_table IS DISTINCT FROM to_regclass(target.blocks)
       OR cfg.all_rows IS DISTINCT FROM to_regclass(target.combined)
       OR cfg.layout IS DISTINCT FROM target.layout THEN
        RAISE EXCEPTION 'archive binding or source schema changed' USING ERRCODE='55000';
    END IF;
    IF NOT cfg.columnar THEN
        RAISE EXCEPTION 'configure a columnar archive before repacking'
            USING ERRCODE='55000';
    END IF;
    EXECUTE format($sql$
        WITH todo AS (
            SELECT block_id FROM %1$s WHERE substring(payload FROM 1 FOR 4) = $2
            ORDER BY block_id LIMIT $1 FOR UPDATE SKIP LOCKED
        )
        UPDATE %1$s b SET payload=sensor_compress.%3$I(
            sensor_compress._archive_decode(b.payload, ARRAY[]::%2$s[]))
        FROM todo WHERE b.block_id=todo.block_id
    $sql$, target.blocks, target.row_type,
           CASE WHEN columnar THEN '_verified_columns' ELSE '_archive_encode' END)
    USING batch_size, CASE WHEN columnar THEN 'SCB1'::bytea ELSE 'SCC1'::bytea END;
    GET DIAGNOSTICS updated=ROW_COUNT;
    RETURN updated;
END
$$;

CREATE FUNCTION sensor_compress.backfill_device_index(
    source_table regclass, batch_size integer DEFAULT 100
) RETURNS bigint LANGUAGE plpgsql VOLATILE
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    target record;
    cfg record;
    updated bigint;
BEGIN
    IF source_table IS NULL OR batch_size IS NULL OR batch_size NOT BETWEEN 1 AND 10000 THEN
        RAISE EXCEPTION 'expected a table and batch_size in 1..10000' USING ERRCODE='22023';
    END IF;
    EXECUTE format('LOCK TABLE ONLY %s IN ACCESS SHARE MODE', source_table);
    SELECT * INTO target FROM sensor_compress._archive_target(source_table);
    EXECUTE format('SELECT * FROM %s',target.settings) INTO STRICT cfg;
    IF cfg.source_table IS DISTINCT FROM source_table
       OR cfg.blocks_table IS DISTINCT FROM to_regclass(target.blocks)
       OR cfg.all_rows IS DISTINCT FROM to_regclass(target.combined)
       OR cfg.layout IS DISTINCT FROM target.layout THEN
        RAISE EXCEPTION 'archive binding or source schema changed' USING ERRCODE='55000';
    END IF;
    IF cfg.device_column IS NULL THEN
        RAISE EXCEPTION 'call configure_device_index before backfill' USING ERRCODE='55000';
    END IF;
    EXECUTE format($sql$
        WITH todo AS (
            SELECT block_id FROM %1$s WHERE device_ids IS NULL
            ORDER BY block_id LIMIT $1 FOR UPDATE SKIP LOCKED
        )
        UPDATE %1$s b SET device_ids=ARRAY(
            SELECT DISTINCT sensor_compress._archive_key(r.%3$I) FROM unnest(
                sensor_compress._archive_decode(b.payload, ARRAY[]::%2$s[])) AS r
            WHERE r.%3$I IS NOT NULL ORDER BY 1)
        FROM todo WHERE b.block_id=todo.block_id
    $sql$, target.blocks, target.row_type, cfg.device_column) USING batch_size;
    GET DIAGNOSTICS updated=ROW_COUNT;
    RETURN updated;
END
$$;

-- Deduplication keys and latest values

-- Resolve identifiers as text before quoting (no silent name truncation).
CREATE FUNCTION sensor_compress._archive_key_list(src regclass, cols text[])
RETURNS text LANGUAGE plpgsql STABLE STRICT SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    names text;
BEGIN
    IF array_ndims(cols) IS DISTINCT FROM 1 OR array_lower(cols,1) <> 1
       OR cardinality(cols) <> (SELECT count(DISTINCT k) FROM unnest(cols) k) THEN
        RAISE EXCEPTION 'expected a nonempty list of distinct column names' USING ERRCODE='22023';
    END IF;
    SELECT string_agg(quote_ident(a.attname),', ' ORDER BY u.pos) INTO names
        FROM unnest(cols) WITH ORDINALITY u(k,pos)
        JOIN pg_attribute a ON a.attrelid=src AND a.attnum>0 AND NOT a.attisdropped
          AND a.attname::text=u.k
        HAVING count(*)=cardinality(cols);
    IF names IS NULL THEN
        RAISE EXCEPTION 'unknown archive key column in %',cols USING ERRCODE='42703';
    END IF;
    RETURN names;
END
$$;

-- Reuse the same SELECT for the initial backfill and for each transition
-- table. Reduce a batch to one winner per key before ON CONFLICT takes locks.
CREATE FUNCTION sensor_compress._latest_sql(
    src regclass, dest text, input_rows text, keys text[], ts text, tie text
) RETURNS text
LANGUAGE plpgsql STABLE SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    key_list text := sensor_compress._archive_key_list(src,keys);
    ordering text := format('%I DESC',ts);
    newer text := format('excluded.%1$I > prev.%1$I',ts);
    assignments text;
BEGIN
    IF ts = ANY(keys) OR tie = ANY(keys) OR tie = ts THEN
        RAISE EXCEPTION 'latest group, time and tie columns must be distinct' USING ERRCODE='22023';
    END IF;
    IF tie IS NOT NULL THEN
        PERFORM sensor_compress._archive_key_list(src,ARRAY[tie]);
        ordering := ordering || format(', %I DESC NULLS LAST',tie);
        newer := newer || format(' OR (excluded.%1$I = prev.%1$I AND excluded.%2$I IS NOT NULL
                                      AND (prev.%2$I IS NULL OR excluded.%2$I > prev.%2$I))',ts,tie);
    END IF;
    SELECT string_agg(format('%1$I = excluded.%1$I',attname),', ' ORDER BY attnum)
        INTO assignments FROM pg_attribute
        WHERE attrelid=src AND attnum>0 AND NOT attisdropped AND NOT (attname::text=ANY(keys));
    RETURN format($sql$
        INSERT INTO %s AS prev
        SELECT DISTINCT ON (%s) * FROM %s WHERE %I IS NOT NULL ORDER BY %s, %s
        ON CONFLICT (%s) DO UPDATE SET %s WHERE %s;
    $sql$,dest,key_list,input_rows,ts,key_list,ordering,key_list,assignments,newer);
END
$$;

-- Split signed message numbers into a high part and a 12-bit offset.
-- Each bucket is independently locked. A multirange keeps holes exact
-- without one heap/index entry per monotonically increasing message.
CREATE FUNCTION sensor_compress._receipt_union(
    saved int4multirange, incoming int4multirange, unique_batch boolean DEFAULT true
) RETURNS int4multirange
LANGUAGE plpgsql IMMUTABLE STRICT SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    IF NOT unique_batch OR saved && incoming THEN
        RAISE EXCEPTION 'duplicate archive message key' USING ERRCODE='23505',
            CONSTRAINT='sc_archive_dedup';
    END IF;
    RETURN saved + incoming;
END
$$;

CREATE FUNCTION sensor_compress._receipt_sql(
    src regclass, dest text, keys text[], use_ranges boolean,
    OUT create_sql text, OUT insert_sql text
) RETURNS record
LANGUAGE plpgsql STABLE STRICT SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    key_list text := sensor_compress._archive_key_list(src,keys);
    last_key text := keys[cardinality(keys)];
    prefix text := '';
    bucket text;
BEGIN
    IF NOT use_ranges THEN
        create_sql := format('CREATE TABLE %s AS SELECT %s FROM %s WITH NO DATA;
                              ALTER TABLE %s ADD PRIMARY KEY (%s)',dest,key_list,src,dest,key_list);
        insert_sql := format('INSERT INTO %s SELECT %s FROM sc_inserted ORDER BY %s;',
                             dest,key_list,key_list);
        RETURN;
    END IF;
    IF cardinality(keys)>1 THEN
        prefix := sensor_compress._archive_key_list(src,keys[1:cardinality(keys)-1]) || ', ';
    END IF;
    bucket := format('(%I::bigint >> 12)',last_key);
    create_sql := format($sql$
        CREATE TABLE %s AS SELECT %s %s AS sc_bucket, '{}'::int4multirange AS sc_ranges
            FROM %s WITH NO DATA;
        ALTER TABLE %s ADD PRIMARY KEY (%s sc_bucket), ALTER COLUMN sc_ranges SET NOT NULL
    $sql$,dest,prefix,bucket,src,dest,prefix);
    insert_sql := format($sql$
        INSERT INTO %1$s AS saved
        SELECT %2$s %3$s, sensor_compress._receipt_union('{}',
            range_agg(int4range((%4$I::bigint & 4095)::integer,
                                (%4$I::bigint & 4095)::integer,'[]')),
            count(%4$I) = count(DISTINCT %4$I))
        FROM sc_inserted GROUP BY %2$s %3$s ORDER BY %2$s %3$s
        ON CONFLICT (%2$s sc_bucket) DO UPDATE SET sc_ranges =
            sensor_compress._receipt_union(saved.sc_ranges,excluded.sc_ranges);
    $sql$,dest,prefix,bucket,last_key);
END
$$;

-- Optional project isolation, deduplication and latest values

-- NULL leaves a setting alone. Empty arrays explicitly remove an auxiliary
-- table. Disabling isolation requires a separate, explicit request.
CREATE PROCEDURE sensor_compress.configure_archive_features(
    source_table regclass,
    project_column text DEFAULT NULL,
    dedup_columns text[] DEFAULT NULL,
    latest_columns text[] DEFAULT NULL,
    latest_tiebreaker text DEFAULT NULL,
    disable_project boolean DEFAULT false,
    dedup_ranges boolean DEFAULT NULL
)
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    src alias for $1;
    ns name;
    rel name;
    owner_id oid;
    target record;
    cfg record;
    opts text;
    acl text;
    ledger text;
    latest text;
    sync_fn text;
    has_opts boolean;
    old_project text;
    old_keys text[];
    old_ranges boolean;
    use_ranges boolean;
    can_pack boolean;
    receipts record;
    old_groups text[];
    old_tie text;
    project text;
    keys text[];
    groups text[];
    tie text;
    group_list text;
    access_test text;
    body text := '';
    has_null boolean;
    had_sync boolean;
    needs_sync boolean;
    scope_keys boolean := false;
    scope_groups boolean := false;
    latest_pk name;
BEGIN
    SELECT n.nspname,c.relname,c.relowner INTO ns,rel,owner_id
        FROM pg_class c JOIN pg_namespace n ON c.relnamespace=n.oid
        WHERE c.oid=src AND c.relowner=to_regrole(quote_ident(current_user));
    IF NOT FOUND THEN
        RAISE EXCEPTION 'configure features as the table owner' USING ERRCODE='42501';
    END IF;
    EXECUTE format('LOCK TABLE ONLY %s IN ACCESS EXCLUSIVE MODE',src);
    SELECT * INTO STRICT target FROM sensor_compress._archive_target(src);
    SELECT * INTO STRICT cfg FROM sensor_compress._archive_window(src);
    IF EXISTS (SELECT FROM pg_class WHERE oid IN (cfg.blocks_table,to_regclass(target.combined),
                 to_regclass(target.settings)) AND relowner<>owner_id)
       OR NOT EXISTS (SELECT FROM pg_attribute WHERE attrelid=cfg.blocks_table AND attnum>0
                      AND attname='column_stats' AND NOT attisdropped) THEN
        RAISE EXCEPTION 'rebind archive with its owner before configuring features' USING ERRCODE='55000';
    END IF;
    opts := format('%I.%I',ns,rel||'_sc_opts');
    acl := format('%I.%I',ns,rel||'_sc_acl');
    ledger := format('%I.%I',ns,rel||'_sc_keys');
    latest := format('%I.%I',ns,rel||'_latest');
    sync_fn := format('%I.%I',ns,rel||'_sc_sync');
    has_opts := to_regclass(opts) IS NOT NULL;
    IF has_opts THEN
        IF NOT EXISTS (SELECT FROM pg_class WHERE oid=to_regclass(opts) AND relkind='v'
                       AND relowner=owner_id) THEN
            RAISE EXCEPTION 'unexpected archive settings object %',opts USING ERRCODE='55000';
        END IF;
        EXECUTE format('SELECT project_column,dedup_columns,latest_columns,latest_tiebreaker,dedup_ranges
                        FROM %s WHERE source_table=$1',opts)
            INTO STRICT old_project,old_keys,old_groups,old_tie,old_ranges USING src;
    END IF;
    IF disable_project AND project_column IS NOT NULL THEN
        RAISE EXCEPTION 'choose a project column or disable isolation' USING ERRCODE='22023';
    END IF;
    project := CASE WHEN disable_project IS NOT TRUE THEN coalesce(project_column,old_project) END;
    keys := nullif(coalesce(dedup_columns,old_keys),'{}'::text[]);
    groups := nullif(coalesce(latest_columns,old_groups),'{}'::text[]);
    IF latest_tiebreaker IS NOT NULL AND groups IS NULL THEN
        RAISE EXCEPTION 'latest_tiebreaker requires latest_columns' USING ERRCODE='22023';
    END IF;
    tie := CASE WHEN groups IS NOT NULL THEN coalesce(latest_tiebreaker,old_tie) END;
    IF project IS NOT NULL THEN
        PERFORM sensor_compress._archive_key_list(src,ARRAY[project]);
        IF keys IS NOT NULL AND NOT (project=ANY(keys)) THEN
            scope_keys := old_project IS NULL AND old_keys IS NOT NULL AND keys=old_keys;
            keys := array_prepend(project,keys);
        END IF;
        IF groups IS NOT NULL AND NOT (project=ANY(groups)) THEN
            scope_groups := old_project IS NULL AND old_groups IS NOT NULL AND groups=old_groups;
            groups := array_prepend(project,groups);
        END IF;
    END IF;
    IF keys IS NOT NULL THEN
        can_pack := NOT (keys && ARRAY['sc_bucket','sc_ranges']) AND EXISTS (
            SELECT FROM pg_attribute WHERE attrelid=src AND attnum>0 AND NOT attisdropped
              AND attname::text=keys[cardinality(keys)]
              AND atttypid IN ('int2'::regtype,'int4'::regtype,'int8'::regtype));
        use_ranges := coalesce(dedup_ranges,old_ranges,can_pack);
        IF use_ranges AND NOT can_pack THEN
            RAISE EXCEPTION 'range keys require a final integer and no sc_bucket or sc_ranges'
                USING ERRCODE='22023';
        END IF;
        SELECT * INTO STRICT receipts FROM sensor_compress._receipt_sql(src,ledger,keys,use_ranges);
    ELSIF dedup_ranges IS NOT NULL THEN
        RAISE EXCEPTION 'dedup_ranges requires dedup_columns' USING ERRCODE='22023';
    END IF;
    group_list := sensor_compress._archive_key_list(src,groups);
    IF (old_project IS NOT NULL AND project IS NOT NULL AND project<>old_project)
       OR (keys IS NOT NULL AND old_keys IS NOT NULL AND
           ((keys<>old_keys AND NOT scope_keys) OR use_ranges<>old_ranges))
       OR (groups IS NOT NULL AND old_groups IS NOT NULL
           AND ((groups<>old_groups AND NOT scope_groups) OR tie IS DISTINCT FROM old_tie)) THEN
        RAISE EXCEPTION 'disable the affected feature before changing its key' USING ERRCODE='55000';
    END IF;
    IF (project,keys,groups,tie) IS NOT DISTINCT FROM (old_project,old_keys,old_groups,old_tie) THEN
        RETURN;
    END IF;
    -- A transaction-wide snapshot can predate writers that committed while
    -- waiting for the exclusive lock. Seeding from it would miss their rows.
    IF current_setting('transaction_isolation') IN ('repeatable read','serializable') THEN
        RAISE EXCEPTION 'configure archive features at READ COMMITTED isolation' USING ERRCODE='25001';
    END IF;

    had_sync := old_groups IS NOT NULL OR old_keys IS NOT NULL;
    needs_sync := groups IS NOT NULL OR keys IS NOT NULL;
    IF had_sync THEN
        EXECUTE format('DROP TRIGGER sc_after_insert ON %s',src);
        EXECUTE format('DROP FUNCTION %s()',sync_fn);
        EXECUTE format('DROP TRIGGER sc_append_only ON %s',src);
    END IF;
    IF old_groups IS NOT NULL AND groups IS NULL THEN
        EXECUTE format('DROP TABLE %s',latest);
    END IF;
    IF old_keys IS NOT NULL AND (keys IS NULL OR scope_keys) THEN
        EXECUTE format('DROP TABLE %s',ledger);
    END IF;

    -- Never implicitly remove a project's access boundary or adopt a
    -- pre-existing third-party policy. Application access is deny-by-default.
    IF old_project IS NOT NULL AND project IS NULL THEN
        IF EXISTS (SELECT FROM pg_class c, LATERAL aclexplode(c.relacl) a
                   WHERE c.oid IN (src,to_regclass(target.combined),cfg.blocks_table,to_regclass(latest))
                     AND a.grantee<>owner_id)
           OR EXISTS (SELECT FROM pg_attribute d, LATERAL aclexplode(d.attacl) a
                      WHERE d.attrelid IN (src,to_regclass(target.combined),cfg.blocks_table,to_regclass(latest))
                        AND a.grantee<>owner_id) THEN
            RAISE EXCEPTION 'revoke application grants before disabling project isolation'
                USING ERRCODE='42501';
        END IF;
        EXECUTE format('ALTER TABLE %s DISABLE ROW LEVEL SECURITY',src);
        EXECUTE format('ALTER TABLE %s DISABLE ROW LEVEL SECURITY',target.blocks);
        EXECUTE format('DROP POLICY sc_project_read ON %s',src);
        EXECUTE format('DROP POLICY sc_project_insert ON %s',src);
        EXECUTE format('ALTER TABLE %s DROP CONSTRAINT sc_project_required',src);
        IF old_groups IS NOT NULL AND groups IS NOT NULL THEN
            EXECUTE format('DROP POLICY sc_project_read ON %s',latest);
            EXECUTE format('ALTER TABLE %s DISABLE ROW LEVEL SECURITY',latest);
        END IF;
        EXECUTE sensor_compress._archive_view(src,target.blocks,target.combined,target.row_type,
            cfg.time_column,cfg.columnar,cfg.device_column,NULL);
        EXECUTE format('ALTER VIEW %s RESET (security_barrier)',target.combined);
        EXECUTE format('DROP TABLE %s',acl);
    END IF;

    IF project IS NOT NULL THEN
        access_test := format('%I IN (SELECT project_id FROM %s WHERE grantee=to_regrole(quote_ident(current_user)))',
                              project,acl);
        IF old_project IS NULL THEN
            IF EXISTS (SELECT FROM pg_policy WHERE polrelid IN (src,cfg.blocks_table))
               OR EXISTS (SELECT FROM pg_class WHERE oid IN (src,cfg.blocks_table)
                          AND (relrowsecurity OR relforcerowsecurity)) THEN
                RAISE EXCEPTION 'cannot adopt existing security policies' USING ERRCODE='0A000';
            END IF;
            EXECUTE format('SELECT EXISTS (SELECT FROM %s WHERE %I IS NULL)',target.combined,project)
                INTO has_null;
            IF has_null THEN
                RAISE EXCEPTION 'project column contains NULL' USING ERRCODE='23502';
            END IF;
            EXECUTE format('CREATE TABLE %s AS SELECT %I AS project_id FROM %s WITH NO DATA',
                           acl,project,src);
            EXECUTE format('ALTER TABLE %s ADD COLUMN grantee regrole,
                ADD COLUMN can_write boolean NOT NULL DEFAULT false, ADD PRIMARY KEY(grantee,project_id)',acl);
            EXECUTE format('ALTER TABLE %s ENABLE ROW LEVEL SECURITY',acl);
            EXECUTE format('CREATE POLICY sc_own_projects ON %s FOR SELECT
                            USING (grantee=to_regrole(quote_ident(current_user)))',acl);
            EXECUTE format('GRANT SELECT ON %s TO PUBLIC',acl);
            EXECUTE format('ALTER TABLE %s ADD CONSTRAINT sc_project_required CHECK (%I IS NOT NULL)',src,project);
            EXECUTE format('CREATE POLICY sc_project_read ON %s FOR SELECT USING (%s)',src,access_test);
            EXECUTE format('CREATE POLICY sc_project_insert ON %s FOR INSERT WITH CHECK
                (%I IN (SELECT project_id FROM %s WHERE grantee=to_regrole(quote_ident(current_user)) AND can_write))',
                src,project,acl);
            EXECUTE format('ALTER TABLE %s ENABLE ROW LEVEL SECURITY',src);
            EXECUTE format('ALTER TABLE %s ENABLE ROW LEVEL SECURITY',target.blocks);
            EXECUTE sensor_compress._archive_view(src,target.blocks,target.combined,target.row_type,
                cfg.time_column,cfg.columnar,cfg.device_column,project);
        END IF;
    END IF;

    IF keys IS NOT NULL THEN
        IF old_keys IS NULL OR scope_keys THEN
            EXECUTE receipts.create_sql;
            EXECUTE format('ALTER TABLE %s ENABLE ROW LEVEL SECURITY',ledger);
            -- Existing duplicates or NULL keys abort the entire configuration.
            EXECUTE format('WITH sc_inserted AS (TABLE %s) ',target.combined) || receipts.insert_sql;
        END IF;
        body := receipts.insert_sql;
    END IF;
    IF groups IS NOT NULL THEN
        IF old_groups IS NULL OR scope_groups THEN
            IF scope_groups THEN
                -- A previous winner may represent several projects. Reseed
                -- from history and retain existing latest-view dependencies.
                SELECT conname INTO STRICT latest_pk FROM pg_constraint
                    WHERE conrelid=to_regclass(latest) AND contype='p';
                EXECUTE format('TRUNCATE TABLE ONLY %s',latest);
                EXECUTE format('ALTER TABLE %s DROP CONSTRAINT %I',latest,latest_pk);
            ELSE
                EXECUTE format('CREATE TABLE %s AS SELECT * FROM %s WITH NO DATA',latest,src);
            END IF;
            EXECUTE format('ALTER TABLE %s ADD PRIMARY KEY (%s)',latest,group_list);
            EXECUTE sensor_compress._latest_sql(src,latest,target.combined,groups,cfg.time_column,tie);
        END IF;
        IF project IS NOT NULL AND (old_groups IS NULL OR old_project IS NULL) THEN
            EXECUTE format('ALTER TABLE %s ENABLE ROW LEVEL SECURITY',latest);
            EXECUTE format('CREATE POLICY sc_project_read ON %s FOR SELECT USING (%s)',latest,access_test);
        END IF;
        body := body || sensor_compress._latest_sql(src,latest,'sc_inserted',groups,cfg.time_column,tie);
    END IF;
    IF needs_sync THEN
        -- A table-local, owner-executed trigger needs no INSERT grants on
        -- private storage. Static SQL is planned once, including for COPY.
        body := format($fn$
            BEGIN
                IF TG_RELID <> %L::regclass THEN
                    RAISE EXCEPTION 'unexpected archive source' USING ERRCODE='42501';
                END IF;
                %s
                RETURN NULL;
            END
        $fn$,src,body);
        EXECUTE format('CREATE FUNCTION %s() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
                        SET search_path=pg_catalog, pg_temp AS %L',sync_fn,body);
        EXECUTE format('REVOKE ALL ON FUNCTION %s() FROM PUBLIC',sync_fn);
        EXECUTE format('CREATE TRIGGER sc_after_insert AFTER INSERT ON %s
                        REFERENCING NEW TABLE AS sc_inserted FOR EACH STATEMENT
                        EXECUTE FUNCTION %s()',src,sync_fn);
        EXECUTE format('CREATE TRIGGER sc_append_only BEFORE UPDATE OR DELETE OR TRUNCATE ON %s
                        FOR EACH STATEMENT EXECUTE FUNCTION sensor_compress._append_only()',src);
    END IF;

    IF needs_sync OR project IS NOT NULL THEN
        EXECUTE format('CREATE %s VIEW %s AS SELECT %L::regclass AS source_table,
                        %L::text AS project_column, %L::text[] AS dedup_columns,
                        %L::text[] AS latest_columns, %L::text AS latest_tiebreaker,
                        %L::boolean AS dedup_ranges',
                      CASE WHEN has_opts THEN 'OR REPLACE' ELSE '' END,opts,src,project,keys,groups,tie,use_ranges);
    ELSE
        EXECUTE format('DROP VIEW %s',opts);
    END IF;
END
$$;
