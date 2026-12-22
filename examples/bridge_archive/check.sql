-- Functional checks only. Requires wave.sql and retention.sql. Roll back all rows.
\set ON_ERROR_STOP on
BEGIN;
SET LOCAL plpgsql.check_asserts = on;
DO $test$
DECLARE
    edge bigint := floor(extract(epoch FROM statement_timestamp()))::bigint - 900;
    a bigint := (edge - 2) * 1000000000;
    b bigint := (edge - 1) * 1000000000;
    c bigint := edge * 1000000000;
    batch record;
    plan bridge_wave.cleanup_plan;
    bad record;
    ts bigint[] := ARRAY[a+2,a+1,a+1];
    vs double precision[] := ARRAY[2.5,1.5,'-0'::float8];
BEGIN
    INSERT INTO bridge_wave.projects(project_id) VALUES (10),(20);
    BEGIN
        PERFORM bridge_wave.preview_cleanup(10);
        RAISE EXCEPTION 'expected absent policy failure';
    EXCEPTION WHEN object_not_in_prerequisite_state THEN NULL;
    END;
    BEGIN
        UPDATE bridge_wave.projects SET retention_seconds=900 WHERE project_id=10;
        RAISE EXCEPTION 'retention shorter than hot window accepted';
    EXCEPTION WHEN check_violation THEN NULL;
    END;
    FOR bad IN SELECT * FROM (VALUES
        ('{}'::bigint[],'{}'::float8[]),
        (NULL,vs),(ts,NULL),(ts,ARRAY[1]::float8[]),
        (ARRAY[a,NULL],ARRAY[1,2]::float8[]),(ARRAY[a],ARRAY[NULL]::float8[]),
        (ARRAY[[a]],ARRAY[1]::float8[]),(ARRAY[a],ARRAY[[1]]::float8[]),
        (ARRAY[a,b],ARRAY[1,2]::float8[]),
        (array_fill(a,ARRAY[257]),array_fill(1::float8,ARRAY[257]))
    ) input(t,v) LOOP
        BEGIN
            PERFORM bridge_wave.put_packet(10,42,edge-2,0,bad.t,bad.v);
            RAISE EXCEPTION 'invalid packet accepted';
        EXCEPTION WHEN invalid_parameter_value THEN NULL;
        END;
    END LOOP;
    ASSERT bridge_wave.put_packet(10,42,edge-2,0,ts,vs);
    ASSERT NOT bridge_wave.put_packet(10,42,edge-2,0,ts,vs);
    ASSERT bridge_wave.put_packet(10,42,edge-1,0,ARRAY[b],ARRAY[3.5]);
    ASSERT bridge_wave.put_packet(10,42,edge,0,ARRAY[c],ARRAY[4.5]);
    ASSERT bridge_wave.put_packet(10,43,edge,0,ARRAY[c],ARRAY[6.5]);
    ASSERT bridge_wave.put_packet(20,42,edge-2,0,ARRAY[a],ARRAY[9]);
    BEGIN
        PERFORM bridge_wave.archive_due(10,0);
        RAISE EXCEPTION 'empty batch accepted';
    EXCEPTION WHEN invalid_parameter_value THEN NULL;
    END;
    BEGIN
        PERFORM bridge_wave.archive_due(10,1);
        RAISE EXCEPTION SQLSTATE 'P9090';
    EXCEPTION WHEN SQLSTATE 'P9090' THEN NULL;
    END;
    ASSERT NOT EXISTS (SELECT FROM bridge_wave.history WHERE project_id=10);
    SELECT * INTO batch FROM bridge_wave.archive_due(10,1);
    ASSERT batch.packets=1 AND batch.samples=3;
    ASSERT (SELECT oldest=edge-1 FROM bridge_wave.archive_backlog(10));
    ASSERT NOT bridge_wave.put_packet(10,42,edge-2,0,ts,vs);
    BEGIN
        PERFORM bridge_wave.put_packet(10,42,edge-2,0,ts,ARRAY[2.5,1.5,0.0]);
        RAISE EXCEPTION 'changed packet accepted';
    EXCEPTION WHEN unique_violation THEN NULL;
    END;
    ASSERT (SELECT array_send(array_agg(value ORDER BY pos)) FROM
        bridge_wave.read_range(10,42,a,c+1) WITH ORDINALITY r(t,value,pos))
        = array_send(ARRAY[1.5,'-0'::float8,2.5,3.5,4.5]);
    ASSERT (SELECT packets=1 AND samples=1 FROM bridge_wave.archive_due(10));
    ASSERT (SELECT packets=0 FROM bridge_wave.archive_due(10));
    ASSERT (SELECT oldest IS NULL FROM bridge_wave.archive_backlog(10));
    ASSERT (SELECT count(*)=2 FROM bridge_wave.recent WHERE project_id=10 AND epoch_s=edge);
    ASSERT bridge_wave.put_packet(10,42,edge-2,1,ARRAY[a+3],ARRAY[7.5]);
    ASSERT (SELECT count(*)=3 FROM bridge_wave.read_range(10,42,a+2,c));
    ASSERT (SELECT count(*)=0 FROM bridge_wave.read_range(10,42,c,c));
    ASSERT (SELECT count(*)=0 FROM bridge_wave.read_range(10,99,a,c+1));
    ASSERT (SELECT samples=1 FROM bridge_wave.archive_due(10));
    ASSERT (SELECT count(*)=6 FROM bridge_wave.read_range(10,42,a,c+1));
    ASSERT (SELECT count(*)=1 FROM bridge_wave.recent WHERE project_id=20);
    ASSERT bridge_wave.put_packet(10,44,edge-4,0,ARRAY[a-2000000000,a-1999999999],
                                 ARRAY['NaN'::float8,'Infinity'::float8]);
    ASSERT (SELECT samples=2 FROM bridge_wave.archive_due(10));
END
$test$;

DO $test$
DECLARE
    cutoff bigint := ((extract(epoch FROM statement_timestamp())-2592000)*1000000000)::bigint;
    sec bigint := cutoff / 1000000000;
    first_ns bigint := (sec-2)*1000000000;
    plan bridge_wave.cleanup_plan;
    changed bridge_wave.cleanup_plan;
    old_id bigint;
    has_span boolean := cutoff > sec*1000000000;
BEGIN
    INSERT INTO bridge_wave.projects(project_id,retention_seconds) VALUES (30,2592000),(40,2592000);
    PERFORM bridge_wave.put_packet(30,7,sec-2,0,ARRAY[first_ns],ARRAY[1]);
    PERFORM bridge_wave.put_packet(30,7,sec-1,0,ARRAY[first_ns+1000000000],ARRAY[2]);
    PERFORM bridge_wave.put_packet(30,7,sec,0,ARRAY[cutoff],ARRAY[3]);
    PERFORM bridge_wave.put_packet(30,7,sec+1,0,ARRAY[(sec+1)*1000000000],ARRAY[4]);
    IF has_span THEN
        PERFORM bridge_wave.put_packet(30,7,sec,1,ARRAY[cutoff-1,cutoff],ARRAY[5,6]);
    END IF;
    PERFORM bridge_wave.put_packet(40,7,sec-2,0,ARRAY[first_ns],ARRAY[7]);
    PERFORM bridge_wave.archive_due(40);
    PERFORM bridge_wave.archive_due(30);
    plan := bridge_wave.preview_cleanup(30,1);
    ASSERT NOT plan.enabled AND plan.more AND plan.blocks=1 AND plan.samples=1 AND plan.payload_bytes>0;
    ASSERT plan.cutoff_ns=cutoff AND plan.spanning_blocks=has_span::int
           AND plan.retained_expired_samples=has_span::int;
    BEGIN
        PERFORM bridge_wave.cleanup_batch(plan);
        RAISE EXCEPTION 'disabled cleanup ran';
    EXCEPTION WHEN object_not_in_prerequisite_state THEN NULL;
    END;
    -- A queued late arrival becomes a block only after the preview.
    PERFORM bridge_wave.put_packet(30,7,sec-2,1,ARRAY[first_ns],ARRAY[8]);
    UPDATE bridge_wave.projects SET cleanup_enabled=true WHERE project_id=30;
    plan := bridge_wave.preview_cleanup(30);
    ASSERT plan.blocks=2 AND plan.enabled;
    UPDATE bridge_wave.projects SET hot_seconds=600 WHERE project_id=30;
    BEGIN
        PERFORM bridge_wave.cleanup_batch(plan);
        RAISE EXCEPTION 'stale plan accepted';
    EXCEPTION WHEN object_not_in_prerequisite_state THEN NULL;
    END;
    plan := bridge_wave.preview_cleanup(30);
    changed := plan;
    changed.cutoff_ns := cutoff+1;
    BEGIN
        PERFORM bridge_wave.cleanup_batch(changed);
        RAISE EXCEPTION 'future cutoff accepted';
    EXCEPTION WHEN object_not_in_prerequisite_state THEN NULL;
    END;
    BEGIN
        PERFORM bridge_wave.put_packet(30,7,sec-2,2,ARRAY[first_ns],ARRAY[9]);
        RAISE EXCEPTION 'fully expired delivery accepted';
    EXCEPTION WHEN invalid_parameter_value THEN NULL;
    END;
    ASSERT (SELECT packets=1 FROM bridge_wave.archive_due(30));
    SELECT block_id INTO old_id FROM bridge_wave.history WHERE project_id=40;
    changed := plan;
    changed.block_ids := ARRAY[old_id,(SELECT block_id FROM bridge_wave.history
                                    WHERE project_id=30 AND lo_ns=cutoff)];
    ASSERT (SELECT blocks=0 FROM bridge_wave.cleanup_batch(changed));
    BEGIN
        ASSERT (SELECT blocks=2 FROM bridge_wave.cleanup_batch(plan));
        RAISE EXCEPTION SQLSTATE 'P9090';
    EXCEPTION WHEN SQLSTATE 'P9090' THEN NULL;
    END;
    ASSERT (SELECT blocks=2 AND samples=2 FROM bridge_wave.cleanup_batch(plan));
    ASSERT (SELECT blocks=0 FROM bridge_wave.cleanup_batch(plan));
    ASSERT (SELECT blocks=1 FROM bridge_wave.preview_cleanup(30));
    ASSERT (SELECT array_agg(value ORDER BY value) FROM bridge_wave.read_range(30,7,0,9223372036854775807))
        = CASE WHEN has_span THEN ARRAY[3,4,5,6,8]::float8[] ELSE ARRAY[3,4,8]::float8[] END;
    ASSERT (SELECT value=7 FROM bridge_wave.read_range(40,7,0,9223372036854775807));
END
$test$;
ROLLBACK;
