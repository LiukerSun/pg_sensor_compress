-- Install separately, after wave.sql, as the same schema owner.
BEGIN;
CREATE TYPE bridge_wave.cleanup_plan AS (
    target regclass,
    project_id bigint,
    policy_revision uuid,
    retention_seconds bigint,
    enabled boolean,
    cutoff_ns bigint,
    block_ids bigint[],
    blocks integer,
    samples bigint,
    payload_bytes bigint,
    more boolean,
    spanning_blocks bigint,
    retained_expired_samples bigint
);

-- A read-only preview pins an exact batch of identities, not a range of IDs.
-- An earlier transaction may still be holding an uncommitted lower ID.
CREATE FUNCTION bridge_wave.preview_cleanup(project bigint, max_blocks integer DEFAULT 100)
RETURNS bridge_wave.cleanup_plan
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    plan bridge_wave.cleanup_plan;
BEGIN
    PERFORM bridge_wave.authorize(project,'preview');
    IF max_blocks IS NULL OR max_blocks NOT BETWEEN 1 AND 1000 THEN
        RAISE EXCEPTION 'expected 1..1000 blocks' USING ERRCODE='22023';
    END IF;
    SELECT 'bridge_wave.history'::regclass,p.project_id,p.revision,p.retention_seconds,
           p.cleanup_enabled,((extract(epoch FROM statement_timestamp())-p.retention_seconds)*1000000000)::bigint
        INTO plan.target,plan.project_id,plan.policy_revision,plan.retention_seconds,
             plan.enabled,plan.cutoff_ns
        FROM bridge_wave.projects p WHERE p.project_id=project;
    IF plan.cutoff_ns IS NULL THEN
        RAISE EXCEPTION 'configure retention_seconds first' USING ERRCODE='55000';
    END IF;

    WITH due AS MATERIALIZED (
        SELECT block_id,hi_ns,point_count,pg_column_size(payload) AS bytes
        FROM bridge_wave.history WHERE project_id=project AND hi_ns < plan.cutoff_ns
        ORDER BY hi_ns,block_id LIMIT max_blocks+1
    ), batch AS (
        SELECT * FROM due ORDER BY hi_ns,block_id LIMIT max_blocks
    )
    SELECT coalesce(array_agg(block_id ORDER BY hi_ns,block_id),'{}'::bigint[]),
           count(*),coalesce(sum(point_count),0),coalesce(sum(bytes),0),
           (SELECT count(*) > max_blocks FROM due)
        INTO plan.block_ids,plan.blocks,plan.samples,plan.payload_bytes,plan.more
        FROM batch;

    -- Every packet is confined to a single UTC second. Inspect only that
    -- second to count expired samples protected by a spanning block.
    SELECT count(*),coalesce(sum(expired.n),0)
        INTO plan.spanning_blocks,plan.retained_expired_samples
        FROM bridge_wave.history h
        CROSS JOIN LATERAL (
            SELECT count(*) AS n FROM sensor_compress.unpack(h.payload,0,plan.cutoff_ns)
        ) expired
        WHERE h.project_id=project AND h.epoch_s=plan.cutoff_ns / 1000000000
          AND h.lo_ns < plan.cutoff_ns AND h.hi_ns >= plan.cutoff_ns;
    RETURN plan;
END
$$;

-- Never trust parameters returned by a client. Recheck scope, live policy,
-- time boundary and each block under lock. Do not fill holes with new blocks.
CREATE FUNCTION bridge_wave.cleanup_batch(plan bridge_wave.cleanup_plan)
RETURNS TABLE (blocks bigint, samples bigint)
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    cfg bridge_wave.projects;
    allowed_ns bigint;
BEGIN
    PERFORM bridge_wave.authorize(plan.project_id,'cleanup');
    SELECT * INTO STRICT cfg FROM bridge_wave.projects
        WHERE project_id=plan.project_id FOR SHARE;
    allowed_ns := ((extract(epoch FROM statement_timestamp())-cfg.retention_seconds)*1000000000)::bigint;
    IF NOT cfg.cleanup_enabled OR plan.enabled IS NOT TRUE
       OR plan.target IS DISTINCT FROM 'bridge_wave.history'::regclass
       OR plan.policy_revision IS DISTINCT FROM cfg.revision
       OR plan.retention_seconds IS DISTINCT FROM cfg.retention_seconds
       OR plan.cutoff_ns IS NULL OR plan.cutoff_ns > allowed_ns
       OR plan.block_ids IS NULL OR cardinality(plan.block_ids) > 1000
       OR plan.blocks IS DISTINCT FROM cardinality(plan.block_ids) THEN
        RAISE EXCEPTION 'disabled, stale or invalid cleanup plan' USING ERRCODE='55000';
    END IF;
    WITH ready AS (
        SELECT p.block_id FROM bridge_wave.packets p
        WHERE p.project_id=cfg.project_id AND p.block_id = ANY(plan.block_ids)
          AND p.hi_ns < plan.cutoff_ns
        ORDER BY p.block_id FOR UPDATE SKIP LOCKED
    ), removed AS (
        DELETE FROM bridge_wave.packets p USING ready r
        WHERE p.project_id=cfg.project_id AND p.block_id=r.block_id AND p.hi_ns < plan.cutoff_ns
        RETURNING p.point_count
    )
    SELECT count(*),coalesce(sum(point_count),0) INTO blocks,samples FROM removed;
    RETURN NEXT;
END
$$;

REVOKE ALL ON FUNCTION bridge_wave.preview_cleanup(bigint,integer),
    bridge_wave.cleanup_batch(bridge_wave.cleanup_plan) FROM PUBLIC;
COMMIT;
