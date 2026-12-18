# PostgreSQL 18 with sensor_compress 1.4

Private candidate for review. Requires an authorized source checkout and a fresh dedicated Ubuntu VM. Set SC_SOURCE_DIR to the absolute path of the checked-out revision and run ./benchmark.sh inside this directory in the pinned ClickBench tree. Record both commits and the VM, disk, region and OS.

The PostgreSQL reference configuration is reused with PGVERSION=18. The load stage archives every historical row by EventDate in one-day windows with 100,000-row transactions. A temporary index helps selection during loading. Its creation and removal are timed. PostgreSQL reclaims the empty source heap before measuring the database directory including WAL.

The only SQL substitution is the relation name hits_all for hits. The view combines ordinary and archived rows. The extension automatically stores row counts, time bounds and statistics for every supported numeric column. Eligible scalar aggregates can skip decoding full blocks. There are no query-specific summary tables or result caches.

This entry is marked tuned. Its implicit block summaries need review under the ClickBench preaggregation rules before any ranking claim. No sample times belong under results/. The scripts use the shared driver for restarts, page-cache eviction, startup time, the three executions per query and concurrent tests. Do not run this on a shared host.
