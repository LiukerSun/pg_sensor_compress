-- Owner diagnostics on an existing installation. Read before and after a batch.
-- pg_current_wal_lsn() includes concurrent activity across the whole cluster.
BEGIN READ ONLY;
SELECT statement_timestamp() AS sampled_at, pg_current_wal_lsn() AS cluster_lsn,
       pg_table_size(relid) AS table_and_toast_bytes,
       pg_indexes_size(relid) AS index_bytes, pg_total_relation_size(relid) AS total_bytes,
       n_live_tup, n_dead_tup, last_autovacuum, last_vacuum
FROM pg_stat_user_tables WHERE relid='bridge_wave.packets'::regclass;
SELECT indexrelname,pg_relation_size(indexrelid) AS index_bytes,idx_scan
FROM pg_stat_user_indexes WHERE relid='bridge_wave.packets'::regclass ORDER BY 1;
SELECT project_id,hot_seconds,retention_seconds,cleanup_enabled,
       (bridge_wave.archive_backlog(project_id)).*
FROM bridge_wave.projects ORDER BY project_id;
COMMIT;
