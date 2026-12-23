#!/usr/bin/env python3
"""Repeat default ClickBench archiving, alternating two isolated builds."""
import argparse
from contextlib import ExitStack
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path

import sample


def archive(db, conn, expected):
    sample.psql(db, r"""BEGIN;
        TRUNCATE hits, hits_sc_blocks RESTART IDENTITY;
        \copy hits FROM 'hits.tsv' WITH FREEZE
        COMMIT;
        VACUUM ANALYZE hits;""")
    conn.execute("SELECT sensor_compress.archive_metrics(true);")
    start = conn.execute("SELECT pg_current_wal_insert_lsn();").decode().strip()
    elapsed, rows = conn.measure(f"SELECT sensor_compress.compress_expired('hits',{sample.ROWS});")
    if int(rows) != sample.ROWS:
        raise ValueError("Incomplete archive")
    wal = int(conn.execute(f"SELECT pg_wal_lsn_diff(pg_current_wal_insert_lsn(),'{start}');"))
    metrics = sample.json_field(conn, "SELECT sensor_compress.archive_metrics(true);")
    layout = sample.block_digest(db)
    stats = sample.psql(db, """SELECT md5(payload), md5(column_stats::text)
        FROM hits_sc_blocks ORDER BY 1,2;""")
    if len(stats.splitlines()) != 22:
        raise ValueError("Unexpected block count")
    digest = hashlib.sha256(stats).hexdigest()
    if (layout != expected.setdefault("block_digest", layout)
            or digest != expected.setdefault("metadata_digest", digest)
            or sample.fingerprint(db, "hits_all") != expected["row_digest"]):
        raise ValueError("Archived blocks, metadata or restored rows differ")
    return {"archive_ms": elapsed, "rows": int(rows), "wal_bytes": wal,
            "block_digest": layout, "metadata_digest": digest,
            "timing_ns": metrics["timing_ns"],
            "verified_rows": metrics.get("verified_rows"),
            "integer_stats_rows": metrics.get("integer_stats_rows")}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--previous", required=True, type=Path)
    parser.add_argument("--candidate", required=True, type=Path)
    parser.add_argument("--output", type=Path, default=Path("archive.json"))
    args = parser.parse_args()
    sample.prepare()
    results = {"revision": sample.REV, "input_sha256": sample.HASHES["hits.tsv"],
               "utc_start": datetime.now(timezone.utc).isoformat(), "runs": []}
    with sample.databases(2) as dbs, ExitStack() as stack:
        sessions = {}
        for db, (version, base) in zip(dbs, [("1.8.7", args.previous), ("1.8.8", args.candidate)]):
            sample.psql(db, r"\i create.sql")
            info = results[version] = sample.install(db, base, version)
            conn = sample.connect(stack, db, info)
            conn.execute("CALL sensor_compress.configure_archive('hits','eventdate',0,86400);")
            conn.execute("SET sensor_compress.enable_archive_timing=on; "
                         "SET sensor_compress.enable_archive_cache=off; "
                         "SET max_parallel_workers_per_gather=0;")
            sessions[version] = db, conn
        sample.psql(dbs[0], r"\copy hits FROM 'hits.tsv'")
        results["row_digest"] = sample.fingerprint(dbs[0], "hits")
        for iteration in range(4):
            for version in sample.rotated(sessions, iteration):
                run = archive(*sessions[version], results)
                results["runs"].append(dict(run, version=version, iteration=iteration + 1))
                print(iteration + 1, version, run["archive_ms"], flush=True)
    results["utc_end"] = datetime.now(timezone.utc).isoformat()
    args.output.write_text(json.dumps(results, indent=2) + "\n", encoding="utf8")


if __name__ == "__main__":
    main()
