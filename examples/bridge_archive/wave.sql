-- Optional application schema. Install as a dedicated non-superuser owner.
-- No scheduler, grants to application accounts, or deletion on installation.
BEGIN;
CREATE SCHEMA bridge_wave;
REVOKE ALL ON SCHEMA bridge_wave FROM PUBLIC;

CREATE TABLE bridge_wave.projects (
    project_id bigint PRIMARY KEY,
    hot_seconds integer NOT NULL DEFAULT 900 CHECK (hot_seconds >= 0),
    retention_seconds bigint CHECK (retention_seconds BETWEEN 1 AND 8640000000
                                    AND retention_seconds > hot_seconds),
    cleanup_enabled boolean NOT NULL DEFAULT false,
    revision uuid NOT NULL DEFAULT gen_random_uuid(),
    CHECK (NOT cleanup_enabled OR retention_seconds IS NOT NULL)
);
CREATE FUNCTION bridge_wave.revise_policy() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    NEW.revision := gen_random_uuid();
    RETURN NEW;
END
$$;
CREATE TRIGGER revise_policy BEFORE INSERT OR UPDATE ON bridge_wave.projects
    FOR EACH ROW EXECUTE FUNCTION bridge_wave.revise_policy();

-- Grant USAGE and EXECUTE separately. Never grant direct access to the tables.
CREATE TABLE bridge_wave.permissions (
    project_id bigint REFERENCES bridge_wave.projects,
    login_role regrole NOT NULL,
    capability text CHECK (capability IN ('write','read','archive','preview','cleanup')),
    PRIMARY KEY (project_id, login_role, capability)
);
CREATE FUNCTION bridge_wave.authorize(project bigint, action text) RETURNS void
LANGUAGE plpgsql STABLE SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    -- Definer entry points bind access to the original login. Fail closed on
    -- role switching instead of silently using the wider login's permissions.
    IF current_setting('role') NOT IN ('none', session_user::text)
       OR (session_user <> current_user AND NOT EXISTS (
            SELECT FROM bridge_wave.permissions p WHERE p.project_id = project
              AND p.login_role = session_user::regrole AND p.capability = action)) THEN
        RAISE EXCEPTION 'project access denied' USING ERRCODE='42501';
    END IF;
    IF NOT EXISTS (SELECT FROM bridge_wave.projects p WHERE p.project_id = project) THEN
        RAISE EXCEPTION 'unknown project' USING ERRCODE='22023';
    END IF;
END
$$;

-- Keep one key through the transition. A separate unbounded receipt log
-- would need a second row per packet and another retention policy.
CREATE SEQUENCE bridge_wave.block_id;
CREATE TABLE bridge_wave.packets (
    project_id bigint REFERENCES bridge_wave.projects,
    stream_id bigint NOT NULL,
    epoch_s bigint NOT NULL CHECK (epoch_s BETWEEN 0 AND 9223372036),
    part integer NOT NULL CHECK (part >= 0),
    lo_ns bigint NOT NULL CHECK (lo_ns >= 0 AND lo_ns / 1000000000 = epoch_s),
    hi_ns bigint NOT NULL CHECK (hi_ns >= lo_ns AND hi_ns < 9223372036854775807
                                AND hi_ns / 1000000000 = epoch_s),
    point_count smallint NOT NULL CHECK (point_count BETWEEN 1 AND 256),
    times_ns bigint[] STORAGE EXTERNAL,
    readings double precision[] STORAGE EXTERNAL,
    block_id bigint,
    payload bytea STORAGE EXTERNAL,
    PRIMARY KEY (project_id, stream_id, epoch_s, part),
    CHECK (CASE WHEN block_id IS NULL THEN
               payload IS NULL AND times_ns IS NOT NULL AND readings IS NOT NULL
               AND cardinality(times_ns) = point_count AND cardinality(readings) = point_count
           ELSE payload IS NOT NULL AND times_ns IS NULL AND readings IS NULL END)
);
CREATE INDEX recent_due ON bridge_wave.packets (project_id, epoch_s, stream_id, part)
    WHERE block_id IS NULL;
CREATE UNIQUE INDEX history_id ON bridge_wave.packets (block_id) WHERE block_id IS NOT NULL;
CREATE INDEX history_due ON bridge_wave.packets (project_id, hi_ns, block_id)
    WHERE block_id IS NOT NULL;

CREATE VIEW bridge_wave.recent AS
    SELECT project_id, stream_id, epoch_s, part, times_ns, readings
    FROM bridge_wave.packets WHERE block_id IS NULL;
CREATE VIEW bridge_wave.history AS
    SELECT project_id, stream_id, epoch_s, part, block_id, lo_ns, hi_ns, point_count, payload
    FROM bridge_wave.packets WHERE block_id IS NOT NULL;

-- Canonical time order, preserving input order within equal timestamps.
-- True = accepted, false = identical replay. Compare binary floats, including -0.
CREATE FUNCTION bridge_wave.put_packet(
    project bigint, channel bigint, second_s bigint, part_no integer,
    times bigint[], vals double precision[]
) RETURNS boolean
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    cfg bridge_wave.projects;
    prev bridge_wave.packets;
    ts bigint[];
    vs double precision[];
    n integer := cardinality(times);
BEGIN
    PERFORM bridge_wave.authorize(project,'write');
    IF channel IS NULL OR second_s IS NULL OR second_s NOT BETWEEN 0 AND 9223372036
       OR part_no IS NULL OR part_no < 0 OR n IS NULL OR n NOT BETWEEN 1 AND 256
       OR array_ndims(times) IS DISTINCT FROM 1 OR array_ndims(vals) IS DISTINCT FROM 1
       OR cardinality(vals) IS DISTINCT FROM n THEN
        RAISE EXCEPTION 'invalid packet key or vector length' USING ERRCODE='22023';
    END IF;
    IF array_position(times,NULL) IS NOT NULL OR array_position(vals,NULL) IS NOT NULL THEN
        RAISE EXCEPTION 'null sample in packet' USING ERRCODE='22023';
    END IF;
    SELECT array_agg(t ORDER BY t,pos), array_agg(v ORDER BY t,pos)
        INTO ts,vs FROM unnest(times,vals) WITH ORDINALITY u(t,v,pos);
    IF ts[1] < 0 OR ts[n] = 9223372036854775807 OR ts[1] / 1000000000 <> second_s
       OR ts[n] / 1000000000 <> second_s THEN
        RAISE EXCEPTION 'samples outside the declared UTC second' USING ERRCODE='22023';
    END IF;

    SELECT * INTO STRICT cfg FROM bridge_wave.projects WHERE project_id=project FOR SHARE;
    IF cfg.cleanup_enabled AND ts[n] < (extract(epoch FROM statement_timestamp())
                                      - cfg.retention_seconds) * 1000000000 THEN
        RAISE EXCEPTION 'whole packet outside retention period' USING ERRCODE='22023';
    END IF;
    INSERT INTO bridge_wave.packets
        (project_id, stream_id, epoch_s, part, lo_ns, hi_ns, point_count, times_ns, readings)
        VALUES (project,channel,second_s,part_no,ts[1],ts[n],n,ts,vs)
        ON CONFLICT (project_id,stream_id,epoch_s,part) DO NOTHING;
    IF FOUND THEN
        RETURN true;
    END IF;
    SELECT * INTO prev FROM bridge_wave.packets
        WHERE project_id=project AND stream_id=channel AND epoch_s=second_s AND part=part_no
        FOR SHARE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'packet changed during replay, retry' USING ERRCODE='40001';
    END IF;
    IF prev.block_id IS NOT NULL THEN
        SELECT array_agg(t ORDER BY pos), array_agg(v ORDER BY pos)
            INTO prev.times_ns,prev.readings
            FROM sensor_compress.unpack(prev.payload) WITH ORDINALITY u(t,v,pos);
    END IF;
    IF prev.times_ns IS DISTINCT FROM ts OR array_send(prev.readings) IS DISTINCT FROM array_send(vs) THEN
        RAISE EXCEPTION 'packet key reused with different samples' USING ERRCODE='23505';
    END IF;
    RETURN false;
END
$$;

CREATE FUNCTION bridge_wave.archive_due(project bigint, max_packets integer DEFAULT 800)
RETURNS TABLE (packets bigint, samples bigint)
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    cutoff_s bigint;
    expected bigint;
    moved bigint;
    verified boolean;
BEGIN
    PERFORM bridge_wave.authorize(project,'archive');
    IF max_packets IS NULL OR max_packets NOT BETWEEN 1 AND 10000 THEN
        RAISE EXCEPTION 'expected 1..10000 packets' USING ERRCODE='22023';
    END IF;
    SELECT floor(extract(epoch FROM statement_timestamp()))::bigint - hot_seconds
        INTO STRICT cutoff_s FROM bridge_wave.projects WHERE project_id=project FOR SHARE;
    WITH ready AS MATERIALIZED (
        SELECT p.ctid AS tid, p.times_ns, p.readings, p.point_count
        FROM bridge_wave.packets p
        WHERE p.project_id=project AND p.block_id IS NULL AND p.epoch_s < cutoff_s
        ORDER BY p.epoch_s,p.stream_id,p.part
        LIMIT max_packets FOR UPDATE SKIP LOCKED
    ), saved AS (
        UPDATE bridge_wave.packets p
        SET block_id=nextval('bridge_wave.block_id'),
            payload=sensor_compress.pack(r.times_ns,r.readings,'auto'),
            times_ns=NULL, readings=NULL
        FROM ready r WHERE p.ctid=r.tid
        RETURNING p.payload,p.point_count,r.times_ns,r.readings
    )
    SELECT (SELECT count(*) FROM ready), (SELECT coalesce(sum(point_count),0) FROM ready),
           count(*), coalesce(sum(s.point_count),0),
           bool_and(checks.ts IS NOT DISTINCT FROM s.times_ns
                    AND array_send(checks.vs) IS NOT DISTINCT FROM array_send(s.readings))
    INTO packets,expected,moved,samples,verified
    FROM saved s CROSS JOIN LATERAL (
        SELECT array_agg(t ORDER BY pos) AS ts, array_agg(v ORDER BY pos) AS vs
        FROM sensor_compress.unpack(s.payload) WITH ORDINALITY u(t,v,pos)
    ) checks;
    IF packets <> moved OR samples <> expected OR (moved > 0 AND verified IS NOT TRUE) THEN
        RAISE EXCEPTION 'packet count or binary round-trip mismatch' USING ERRCODE='22000';
    END IF;
    RETURN NEXT;
END
$$;

CREATE FUNCTION bridge_wave.archive_backlog(project bigint)
RETURNS TABLE (cutoff bigint, oldest bigint, overdue_seconds bigint)
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    PERFORM bridge_wave.authorize(project,'archive');
    SELECT floor(extract(epoch FROM statement_timestamp()))::bigint - hot_seconds
        INTO STRICT cutoff FROM bridge_wave.projects WHERE project_id=project;
    SELECT epoch_s INTO oldest FROM bridge_wave.recent
        WHERE project_id=project AND epoch_s < cutoff ORDER BY epoch_s LIMIT 1;
    overdue_seconds := cutoff - oldest;
    RETURN NEXT;
END
$$;

-- Always read both sources in one snapshot. An old packet may still be hot.
CREATE FUNCTION bridge_wave.read_range(project bigint, channel bigint, start_ns bigint, stop_ns bigint)
RETURNS TABLE (time_ns bigint, value double precision)
LANGUAGE plpgsql STABLE STRICT SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    PERFORM bridge_wave.authorize(project,'read');
    IF start_ns < 0 OR start_ns > stop_ns THEN
        RAISE EXCEPTION 'invalid time range' USING ERRCODE='22023';
    END IF;
    IF start_ns = stop_ns THEN RETURN; END IF;
    RETURN QUERY
        SELECT q.t,q.v FROM (
            SELECT p.t,p.v,r.part,p.pos
            FROM bridge_wave.recent r
            CROSS JOIN LATERAL unnest(r.times_ns,r.readings) WITH ORDINALITY p(t,v,pos)
            WHERE r.project_id=project AND r.stream_id=channel
              AND r.epoch_s BETWEEN start_ns / 1000000000 AND (stop_ns-1) / 1000000000
              AND p.t >= start_ns AND p.t < stop_ns
            UNION ALL
            SELECT p.t,p.v,h.part,p.pos
            FROM bridge_wave.history h
            CROSS JOIN LATERAL sensor_compress.unpack(h.payload,start_ns,stop_ns)
                 WITH ORDINALITY p(t,v,pos)
            WHERE h.project_id=project AND h.stream_id=channel
              AND h.epoch_s BETWEEN start_ns / 1000000000 AND (stop_ns-1) / 1000000000
              AND h.hi_ns >= start_ns AND h.lo_ns < stop_ns
        ) q ORDER BY q.t,q.part,q.pos;
END
$$;

REVOKE ALL ON ALL FUNCTIONS IN SCHEMA bridge_wave FROM PUBLIC;
COMMIT;
