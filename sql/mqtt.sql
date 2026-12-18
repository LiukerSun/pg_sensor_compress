\set ECHO none
\set ON_ERROR_STOP 1
BEGIN;
SET LOCAL client_min_messages = warning;
SET LOCAL plpgsql.check_asserts = on;
CREATE EXTENSION sensor_compress VERSION '1.1';
ALTER EXTENSION sensor_compress UPDATE TO '1.2';
DO $$
DECLARE
    mid bigint;
    d integer;
BEGIN
    mid := sensor_compress.ingest('example','{"temperature":25.6,"humidity":71.88}'::jsonb,25);
    SELECT device_id INTO STRICT d FROM sensor_compress.mqtt_messages WHERE message_id=mid;
    ASSERT (SELECT value=71.88 AND message_id=mid FROM sensor_compress.mqtt_read(d,'humidity',25));
    ASSERT sensor_compress.mqtt_json(mid)='{"temperature":25.6,"humidity":71.88}'::jsonb;
END
$$;
DO $$
DECLARE
    d integer;
    id bigint;
    first_message bigint;
    raw bytea;
    pre bytea := decode('efbbbf','hex');
    tail bytea := decode('0d0a','hex');
    frame bytea;
    counted int;
    v float8[];
    clocks bigint[];
    a bytea;
BEGIN
    -- Sorting must not change archive order or the relationship to a sample.
    raw := convert_to(' {"node_id":"07", "gateway_id":"A", "status":"OK", "data":[
        {"m_ts":2.000000001,"main_monitor_data":7,"data":7,"a":[1,2],"ready":true},
        {"m_ts":1,"main_monitor_data":4,"data":4,"a":[3],"n":{"a/b~":5}},
        {"m_ts":1,"main_monitor_data":6,"data":6,"a":[7,4],"ready":false},
        {"m_ts":3,"main_monitor_data":null,"unknown":"off"}]} ','UTF8');
    id := sensor_compress.ingest_batch(ARRAY['mixed','mixed','mixed'],
        ARRAY[raw,convert_to('{"node_id":"07","gateway_id":"B","data":[{"flag":true}]}','UTF8'),
              decode('00ff11','hex')],ARRAY[100,200,300]::bigint[],
        ARRAY[pre,NULL,NULL],ARRAY[tail,NULL,NULL]);
    first_message := (id << 16) + 1;
    ASSERT sensor_compress.mqtt_payload(first_message)=raw;
    ASSERT substring(sensor_compress.mqtt_export(id) FOR length(pre||raw||tail))=pre||raw||tail;
    ASSERT sensor_compress.mqtt_json(first_message)->>'status'='OK';
    ASSERT sensor_compress.mqtt_payload(first_message+2)=decode('00ff11','hex');
    ASSERT sensor_compress.mqtt_json(first_message+2) IS NULL;
    SELECT device_id INTO STRICT d FROM sensor_compress.mqtt_messages WHERE message_id=first_message;
    ASSERT (SELECT device_id<>d FROM sensor_compress.mqtt_messages WHERE message_id=first_message+1);
    ASSERT (SELECT array_agg(value)=ARRAY[4,6]::float8[] AND array_agg(sample_no)=ARRAY[2,3]
            FROM sensor_compress.mqtt_read(d,'main_monitor_data',1000000000));
    ASSERT (SELECT array_agg(value)=ARRAY[4,6,7]::float8[]
            FROM sensor_compress.mqtt_read(d,'data',0,3000000000));
    ASSERT (SELECT array_agg(value)=ARRAY[4,2]::float8[]
            FROM sensor_compress.mqtt_read(d,'a/1',0,3000000000));
    ASSERT (SELECT array_agg(value)=ARRAY[0,1]::float8[]
            FROM sensor_compress.mqtt_read(d,'ready',0,3000000000));
    ASSERT (SELECT count(*)=1 AND min(value)=5
            FROM sensor_compress.mqtt_read(d,'n/a~1b~0',0,3000000000));
    ASSERT (SELECT count(*)=0 FROM sensor_compress.mqtt_read(d,'missing',0,3000000000));
    ASSERT (SELECT count(*)=0 FROM sensor_compress.mqtt_read(d,'data',1,1));

    id := sensor_compress.ingest('ordered','[1,2,null,4]'::jsonb,90);
    SELECT device_id INTO STRICT d FROM sensor_compress.mqtt_messages WHERE message_id=id;
    ASSERT (SELECT array_agg(value)=ARRAY[1,2,4]::float8[] AND array_agg(sample_no)=ARRAY[1,2,4]
            FROM sensor_compress.mqtt_read(d,'value',90));
    id := sensor_compress.ingest('nested','{"time_ns":9223372036854775806,"inside":{"a":[true,5]}}',1);
    SELECT device_id INTO STRICT d FROM sensor_compress.mqtt_messages WHERE message_id=id;
    ASSERT (SELECT value=5 FROM sensor_compress.mqtt_read(d,'inside/a/1',9223372036854775806));
    id := sensor_compress.ingest('state','{"status":"offline","empty":[]}',123);
    ASSERT sensor_compress.mqtt_json(id)->>'status'='offline';
    id := sensor_compress.ingest_raw('text',convert_to('not a json object','UTF8'),0);
    ASSERT sensor_compress.mqtt_payload(id)=convert_to('not a json object','UTF8');
    ASSERT (SELECT NOT is_json FROM sensor_compress.mqtt_messages WHERE message_id=id);
    id := sensor_compress.ingest_raw('empty',''::bytea,0);
    ASSERT sensor_compress.mqtt_payload(id)=''::bytea;

    -- Multiple slots, more than one block, sparse columns and partial reads.
    SELECT sensor_compress.ingest('many',jsonb_build_object('data',jsonb_agg(
        jsonb_build_object('time_ns',10000000000+i/2,'main_monitor_data',i,
            'square',i*i,'sparse',CASE WHEN i%3=0 THEN i END,'constant',0) ORDER BY i)),0)
        INTO id FROM generate_series(0,600) i;
    SELECT device_id INTO STRICT d FROM sensor_compress.mqtt_messages WHERE message_id=id;
    ASSERT (SELECT count(*)=601 AND bool_and(value=(sample_no-1)^2)
            FROM sensor_compress.mqtt_read(d,'square',10000000000,10000000301));
    ASSERT (SELECT count(*)=2 AND bool_and(value=(sample_no-1)^2)
            FROM sensor_compress.mqtt_read(d,'square',10000000128));
    ASSERT (SELECT count(*)=201 AND bool_and(value=sample_no-1)
            FROM sensor_compress.mqtt_read(d,'sparse',0,9223372036854775807));
    ASSERT (SELECT count(*)=601 AND max(value)=0
            FROM sensor_compress.mqtt_read(d,'constant',0,9223372036854775807));

    -- Standalone archive codec including clocks, counters, aliases and CRC.
    SELECT array_agg(i/1000000.0::float8 ORDER BY i),
           array_agg(1774859870000000000+i::bigint*100 ORDER BY i),
           convert_to(string_agg('{"v":'||(i/1000000.0::float8)::text||
               ',"m_ts":'||(1774859870+i/10000000.0)::numeric(20,7)::text||
               ',"count":'||i::text||'}',',' ORDER BY i),'UTF8')
        INTO v,clocks,frame FROM generate_series(1001,1999) i;
    a := sensor_compress._mqtt_archive(frame,v,clocks);
    ASSERT substring(a FOR 4)='SCJ1'::bytea;
    ASSERT sensor_compress._mqtt_restore(a,v,clocks)=frame;
    BEGIN
        PERFORM sensor_compress._mqtt_restore(a,array_fill(0.0::float8,ARRAY[999]),clocks);
        RAISE EXCEPTION 'wrong reading dictionary accepted';
    EXCEPTION WHEN invalid_binary_representation THEN NULL;
    END;
    BEGIN
        PERFORM sensor_compress._mqtt_restore(set_byte(a,4,get_byte(a,4)#1),v,clocks);
        RAISE EXCEPTION 'damaged archive accepted';
    EXCEPTION WHEN invalid_binary_representation THEN NULL;
    END;
    SELECT count(*) INTO counted FROM sensor_compress.mqtt_messages;
    BEGIN
        PERFORM sensor_compress.ingest_batch(ARRAY['A','B'],ARRAY[raw],ARRAY[42]);
        RAISE EXCEPTION 'uneven arrays accepted';
    EXCEPTION WHEN invalid_parameter_value THEN NULL;
    END;
    BEGIN
        PERFORM sensor_compress.ingest_raw('bad',raw,-1);
        RAISE EXCEPTION 'negative receive time accepted';
    EXCEPTION WHEN invalid_parameter_value THEN NULL;
    END;
    BEGIN
        PERFORM sensor_compress.ingest_raw('bad',repeat('X',8388609)::bytea,2);
        RAISE EXCEPTION 'oversize batch accepted';
    EXCEPTION WHEN program_limit_exceeded THEN NULL;
    END;
    ASSERT (SELECT count(*)=counted FROM sensor_compress.mqtt_messages);
END
$$;
ROLLBACK;
\echo mqtt tests passed
