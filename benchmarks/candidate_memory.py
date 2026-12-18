#!/usr/bin/env python3
"""Private memory and cache retention across independent PG18 backends."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
import sys
import threading
import time

from candidate_common import client, describe, latency, metrics, save, scalar, utc
from candidate_scale import SCHEMA, insert
from clickbench import sample
from process_memory import Monitor, simultaneous_peak, snapshot

QUERY = "SELECT sum(ts::bigint+device+coalesce(reading,0)) FROM {};"


def overlap(intervals):
    events = sorted((t, delta) for lo, hi in intervals for t, delta in ((lo, 1), (hi, -1)))
    current = high = 0
    for _, delta in events:
        current += delta
        high = max(high, current)
    return high


def phase(db, info, admin, count, budget, expected, args):
    with ExitStack() as stack:
        sessions = [client(stack, db, info, budget) for _ in range(count)]
        pids = [c.pid for c in sessions]
        if len(set(pids)) != count:
            raise ValueError("Expected distinct direct connections")
        if any(metrics(c)["entries"] for c in sessions):
            raise ValueError("New backend shared a cache")
        before = snapshot(pids)
        barrier = threading.Barrier(count)

        def trial(c):
            barrier.wait(timeout=30)
            begin = time.monotonic()
            ms, value = c.measure(QUERY.format("readings_all"))
            end = time.monotonic()
            if value != expected:
                raise ValueError("Cached query returned a different sum")
            m = metrics(c)
            if m["cache_bytes"] > budget * 1024**2:
                raise ValueError("Session exceeded its configured cache limit")
            return {"start_ms": (begin-monitor.start)*1000, "end_ms": (end-monitor.start)*1000,
                    "sql_ms": ms, "entries": m["entries"], "cache_bytes": m["cache_bytes"],
                    "hits": m["hits"], "misses": m["misses"], "bypasses": m["bypasses"],
                    "evictions": m["evictions"], "reused_bytes": m["reused_bytes"]}

        with ThreadPoolExecutor(max_workers=count) as pool, Monitor(pids, args.interval_ms) as monitor:
            trials = [list(pool.map(trial, sessions)) for _ in range(args.rounds+1)]
        concurrency = [overlap([(v["start_ms"], v["end_ms"]) for v in t]) for t in trials]
        if max(concurrency) != count:
            raise ValueError("Did not reach requested concurrency, increase --rows")
        retained = snapshot(pids)
        context_sql = """SELECT coalesce(sum(total_bytes),0) FROM pg_backend_memory_contexts
                         WHERE name='archive vector';"""
        context_bytes = [int(scalar(c, context_sql)) for c in sessions]
        if context_bytes != [row["cache_bytes"] for row in trials[-1]]:
            raise ValueError("Cache accounting differs from PostgreSQL memory contexts")
        cleared = [int(scalar(c, "SELECT sensor_compress.archive_cache_clear();")) for c in sessions]
        if any(metrics(c)["cache_bytes"] or int(scalar(c, context_sql)) for c in sessions):
            raise ValueError("Explicit clear did not release cache")
        after = snapshot(pids)
        if [c.pid for c in sessions] != pids:
            raise ValueError("A measured session reconnected")
    until = time.monotonic() + 10
    where = ",".join(map(str, pids))
    while int(scalar(admin, f"SELECT count(*) FROM pg_stat_activity WHERE pid IN ({where});")):
        if time.monotonic() > until:
            raise ValueError("Measured backend still active after disconnect")
        time.sleep(.1)
    limit = count * budget * 1024**2
    steady = [v for t in trials[1:] for v in t]
    hits = sum(v["hits"] for v in steady)
    requests = hits + sum(v["misses"] for v in steady)
    return {"clients": count, "pids": pids, "budget_mb": budget, "total_limit_bytes": limit,
            "idle": before, "retained": retained, "cleared": after, "cleared_entries": cleared,
            "disconnected": True, "context_bytes": context_bytes,
            "overlapping_requests": concurrency, "trials": trials,
            "latency": latency([v["sql_ms"] for v in steady]),
            "hit_ratio": hits/requests if requests else None,
            "cache_bytes": sum(v["cache_bytes"] for v in trials[-1]),
            "private_idle_bytes": sum(v[0] for v in before),
            "private_peak_bytes": simultaneous_peak(monitor.samples, 0),
            "private_after_clear_bytes": sum(v[0] for v in after),
            "samples": monitor.samples}


def run(args):
    with sample.databases(1) as (db,), ExitStack() as stack:
        info = sample.install(db, args.candidate_dir, args.candidate_version)
        admin = client(stack, db, info)
        if scalar(admin, """SELECT coalesce(inet_client_addr()=inet_server_addr(),true)
                             AND pg_backend_pid() IS NOT NULL;""") != "t":
            raise ValueError("Process measurement requires the server's own PID namespace")
        report = describe(admin, info)
        report.update(rows=args.rows, rounds=args.rounds, requested_interval_ms=args.interval_ms,
                      fields=["private_commit" if sys.platform == "win32" else "private_resident",
                              "rss", "peak_rss", "pss"], phases=[], status="running")
        admin.execute(SCHEMA + insert(0, args.rows))
        expected = admin.execute(QUERY.format("readings"))
        admin.execute("CALL sensor_compress.configure_archive('readings','ts',0,500,'s');")
        moved = 0
        while moved < args.rows:
            n = int(scalar(admin, "SELECT sensor_compress.compress_expired('readings',100000);"))
            if n <= 0:
                raise ValueError("Archive incomplete")
            moved += n
        admin.execute("VACUUM ANALYZE readings; VACUUM ANALYZE readings_sc_blocks;")
        report["expected_sum"] = expected.decode().strip()
        for count in args.clients:
            for budget in args.budgets:
                result = phase(db, info, admin, count, budget, expected, args)
                report["phases"].append(result)
                print("clients", count, "budget", budget, "private peak", result["private_peak_bytes"],
                      "retained", result["cache_bytes"], "warm hits", result["hit_ratio"], flush=True)
                save(args.output, report)
        report.update(ended=utc(), status="complete")
        save(args.output, report)


def arguments(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidate-dir", type=Path)
    parser.add_argument("--candidate-version", help="SQL extension version (default: control file)")
    parser.add_argument("--clients", nargs="+", type=int, default=[1,4,8,16])
    parser.add_argument("--budgets", nargs="+", type=int, default=[0,1,16],
                        help="MiB per session, zero disables the cache")
    parser.add_argument("--interval-ms", type=int, default=10)
    parser.add_argument("--rows", type=int, default=100000)
    parser.add_argument("--rounds", type=int, default=9)
    parser.add_argument("--output", type=Path, default=Path("memory.json"))
    args = parser.parse_args(argv)
    if (min(args.clients) <= 0 or min(args.budgets) < 0 or args.rounds < 9 or
            args.interval_ms < 1 or not 10 <= args.rows <= 100000000):
        parser.error("Invalid session, memory, sampling or data size")
    return args


if __name__ == "__main__":
    run(arguments())
