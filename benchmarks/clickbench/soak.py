"""Long-lived ClickBench readers on an isolated, local Linux PG18 instance."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import datetime
import hashlib
import math
from pathlib import Path
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from candidate_common import client, describe, metrics, save, scalar, utc
from clickbench import sample
from clickbench.resources import (CACHE_QUERIES, check_metrics, retained, signature,
                                  statement, verify_exit)
from process_memory import snapshot

QUERIES = (*CACHE_QUERIES, 29)
BUDGETS = (0, 1, 8, 32)
COUNTERS = ("hits", "misses", "evictions", "admission_skips", "admission_probes",
            "admission_reuses", "cache_admissions", "cache_copy_bytes", "skipped_copy_bytes")


def continuous(report):
    """Check the requested duration against both clocks and the reader cadence."""
    if not report.get("disconnected") or report.get("elapsed_s", 0) < report["duration_s"]:
        return False
    start = datetime.fromisoformat(report["started"])

    def offset(utc_time, elapsed):
        return abs((datetime.fromisoformat(utc_time) - start).total_seconds() - elapsed)

    points = report["checkpoints"]
    return bool(points and points[-1]["elapsed_s"] == report["elapsed_s"]
                and offset(report["ended"], report["elapsed_s"]) <= 2
                and all(offset(p["at"], p["elapsed_s"]) <= 2
                        and p["max_start_gap_s"] < max(2, 2 * report["interval_s"])
                        for p in points))


def contexts(c):
    return int(scalar(c, "SELECT sum(total_bytes) FROM pg_backend_memory_contexts;"))


def clear(readers):
    results = []
    for c in readers:
        c.execute("SELECT sensor_compress.archive_cache_clear();")
        m = metrics(c)
        if retained(c) or m["cache_bytes"] or m["entries"] or m["vector_cache_bytes"] or m["tuple_cache_bytes"]:
            raise ValueError("Archive vectors survived clear")
        results.append(dict(cache_bytes=m["cache_bytes"], total_contexts=contexts(c)))
    return results


def run(args):
    sample.prepare()
    lines = Path("queries.sql").read_text().splitlines()
    with sample.databases(2) as (plain, db), ExitStack() as stack:
        sample.load(plain, False)
        info = sample.load(db, True, args.candidate_dir, args.candidate_version)
        if not args.candidate_dir:
            if info["module"] != "$libdir/sensor_compress":
                raise ValueError("Expected the installed sensor_compress module")
            libdir = subprocess.check_output(["pg_config", "--pkglibdir"], text=True).strip()
            module = Path(libdir) / "sensor_compress.so"
            info["module_sha256"] = hashlib.sha256(module.read_bytes()).hexdigest()
        info["block_digest"] = sample.block_digest(db)
        digest = sample.fingerprint(plain, "hits")
        if digest != sample.fingerprint(db, "hits_all"):
            raise ValueError("Archived input mismatch")
        native = client(stack, plain)
        reference = {n: signature(native.execute(statement(lines, n, True))) for n in QUERIES}
        owner = client(stack, db, info)
        report = dict(archive=info, revision=sample.REV, hashes=sample.HASHES, rows=sample.ROWS,
                      row_digest=digest, query_sha256=reference, budgets_mib=BUDGETS,
                      duration_s=args.seconds, interval_s=args.interval, checkpoints=[],
                      environment=describe(owner, info))
        with ExitStack() as group, ThreadPoolExecutor(len(BUDGETS)) as pool:
            readers = [client(group, db, info, mb) for mb in BUDGETS]
            pids = [c.pid for c in readers]
            if len(set(pids)) != len(readers):
                raise ValueError("Duplicate PID")
            for c in readers:
                if scalar(c, "SHOW sensor_compress.enable_archive_cache_admission;") != "on":
                    raise ValueError("Admission disabled")
                metrics(c)
            report.update(pids=pids, initial_contexts=[contexts(c) for c in readers],
                          initial_memory=snapshot(pids), started=utc())
            totals = [dict.fromkeys(COUNTERS, 0) for c in readers]
            peaks = [0] * len(readers)

            def rotate(i):
                c = readers[i]
                for q in sample.rotated(QUERIES, i):
                    if signature(c.execute(statement(lines, q))) != reference[q]:
                        raise ValueError(f"Output mismatch at Q{q} on backend {c.pid}")
                m = metrics(c)
                check_metrics(m, BUDGETS[i] * 1024)
                if retained(c) != m["cache_bytes"]:
                    raise ValueError("Unaccounted vector context")
                for k in COUNTERS:
                    totals[i][k] += m[k]
                peaks[i] = max(peaks[i], m["cache_peak_bytes"])
                return {k: m[k] for k in ("entries", "cache_bytes", "vector_cache_bytes",
                                          "tuple_cache_bytes")}

            # Never reset the caches during the timed interval. The checksum
            # and PID are checked on every query. Bound the report to minute
            # checkpoints, writing atomically so interruptions remain visible.
            checkpoint = args.output.with_suffix(".checkpoint.json")
            start = time.monotonic()
            previous = start
            next_save = start
            longest_gap = 0
            cycles = 0
            while True:
                before = time.monotonic()
                longest_gap = max(longest_gap, before - previous)
                previous = before
                states = list(pool.map(rotate, range(len(readers))))
                cycles += 1
                end = time.monotonic()
                elapsed = end - start
                if end >= next_save or elapsed >= args.seconds:
                    report["checkpoints"].append(dict(
                        elapsed_s=elapsed, at=utc(), cycles=cycles, max_start_gap_s=longest_gap,
                        memory=snapshot(pids), contexts=[contexts(c) for c in readers],
                        clients=[dict(state, **counts, peak_bytes=peak)
                                 for state, counts, peak in zip(states, totals, peaks)]))
                    save(checkpoint, report)
                    print(f"{elapsed:.1f}s {cycles} cycles {longest_gap:.2f}s max gap", flush=True)
                    next_save = start + 60 * (int(elapsed / 60) + 1)
                if elapsed >= args.seconds:
                    break
                time.sleep(max(0, min(before + args.interval, start + args.seconds) - time.monotonic()))
            report.update(ended=utc(), elapsed_s=elapsed, cycles=cycles,
                          verified_queries=cycles * len(QUERIES) * len(readers))
            report["after_clear"] = clear(readers)
            report["cleared_memory"] = snapshot(pids)
            # Exercise a clean restart on the very same PIDs.
            report["refill"] = list(pool.map(rotate, range(len(readers))))
            report["second_clear"] = clear(readers)
        verify_exit(owner, pids)
        report["disconnected"] = True
        save(args.output, report)
        checkpoint.unlink()
        if not continuous(report):
            if args.require_continuous:
                raise ValueError("Timing gap in saved results")
            print("Saved results with a timing gap. Do not count this as a continuous run.",
                  file=sys.stderr)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--candidate-dir", type=Path, help="Default: local installed PG18 package")
    p.add_argument("--candidate-version", default="1.8.5")
    p.add_argument("--require-continuous", action="store_true")
    p.add_argument("--seconds", type=int, default=7200)
    p.add_argument("--interval", type=float, default=2, help="Minimum seconds between rotation starts")
    p.add_argument("--output", type=Path, required=True)
    args = p.parse_args()
    if args.seconds < 1 or not math.isfinite(args.interval) or not 0 <= args.interval <= 5:
        p.error("Use positive seconds and an interval of 0 to 5 seconds")
    run(args)


if __name__ == "__main__":
    main()
