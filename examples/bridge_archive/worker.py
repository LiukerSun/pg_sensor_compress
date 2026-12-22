#!/usr/bin/env python3
"""Optional bounded archive worker. Uses libpq environment variables and psql."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import time

# Targets pass through psql's literal quoting, never Python interpolation.
BATCH = {
    "rows": """SELECT json_build_object('rows',
                    sensor_compress.compress_expired(:'target'::regclass, :size));""",
    "packets": """SELECT row_to_json(b) FROM bridge_wave.archive_due(:'target'::bigint, :size) b;""",
}
BACKLOG = {
    "rows": "SELECT row_to_json(s) FROM sensor_compress.archive_backlog(:'target'::regclass) s;",
    "packets": "SELECT row_to_json(s) FROM bridge_wave.archive_backlog(:'target'::bigint) s;",
}


def utc():
    return datetime.now(timezone.utc).isoformat()


def query(args, sql, end):
    remaining = end - time.monotonic()
    if remaining < .001:
        raise TimeoutError("round budget exhausted")
    cmd = ["psql", "-XwqAt", "-v", "ON_ERROR_STOP=1", "-v", f"target={args.target}",
           "-v", f"size={args.batch_size}"]
    # One statement in autocommit. Budget for both PostgreSQL and the client.
    ms = max(1, int(remaining * 900))
    output = subprocess.run(cmd, input=f"SET statement_timeout={ms};\n{sql}\n",
                            text=True, capture_output=True, timeout=remaining)
    if output.returncode:
        raise RuntimeError(output.stderr.strip()[:600] or "psql terminated")
    return json.loads(output.stdout)


def batch(args, end):
    start = time.monotonic()
    try:
        result = query(args, BATCH[args.unit], end)
    except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired) as err:
        # A lost reply may follow a committed transaction. The next call always
        # selects eligible rows afresh. Never replay a saved list of inputs.
        result = {"error": str(err)}
    return dict(result, finished=utc(), elapsed_ms=round(1000*(time.monotonic()-start), 3))


def tick(args, state, pool):
    end = time.monotonic() + args.round_ms / 1000
    state.update(at=utc(), batches=[], backlog=None, alert=False, phase="limited")
    while len(state["batches"]) < args.max_batches:
        if args.pause.exists():
            state["phase"] = "paused"
            break
        if time.monotonic() >= end:
            state["phase"] = "budget"
            break
        count = min(args.workers, args.max_batches - len(state["batches"]))
        jobs = [pool.submit(batch, args, end) for _ in range(count)]
        results = [job.result() for job in jobs]
        state["batches"].extend(results)
        for result in results:
            if "error" in result:
                state.update(last_error=result, phase="retry", alert=True)
            else:
                state["last_success"] = max(state.get("last_success") or "", result["finished"])
        if state["phase"] == "retry":
            break
        try:
            backlog = query(args, BACKLOG[args.unit], end)
        except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired) as err:
            state.update(last_error=dict(error=str(err), finished=utc()), phase="retry", alert=True)
            break
        state["backlog"] = backlog
        state["alert"] = (backlog["overdue_seconds"] or 0) >= args.alert_seconds
        if backlog["oldest"] is None:
            state["phase"] = "drained" if any(b[args.unit] for b in state["batches"]) else "idle"
            break
        if not any(b[args.unit] for b in results):
            # SKIP LOCKED can hide every candidate. An unlocked SELECT still
            # sees a pending row. Avoid spinning on a lock or a concurrent writer.
            state["phase"] = "pending"
            break


def run(args):
    path = args.state
    args.pause = path.with_name(path.name + ".pause")
    identity = {"target": args.target, "unit": args.unit}
    state = dict(identity, last_success=None, last_error=None)
    if path.exists():
        previous = json.loads(path.read_text())
        if any(previous[k] != v for k, v in identity.items()):
            raise SystemExit("Use a distinct state file per job")
        for field in ("last_success", "last_error"):
            state[field] = previous[field]
    backoff = 0
    with ThreadPoolExecutor(args.workers) as pool:
        while True:
            started = time.monotonic()
            tick(args, state, pool)
            slow = state["phase"] in ("idle", "pending", "retry")
            backoff = min(backoff+1, 8) if slow else 0
            delay = min(args.max_interval_ms, args.interval_ms * 2**backoff)
            report = json.dumps(dict(state, delay_ms=delay))
            temp = path.with_name(path.name + ".tmp")
            temp.write_text(report + "\n")
            temp.replace(path)
            print(report, flush=True)
            if args.once:
                return int(state["phase"] == "retry")
            time.sleep(max(0, started + delay / 1000 - time.monotonic()))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    dest = parser.add_mutually_exclusive_group(required=True)
    dest.add_argument("--source", help="schema-qualified ordinary table")
    dest.add_argument("--project", type=int, help="wave project ID")
    parser.add_argument("--state", type=Path, required=True, help="unique local JSON file per job")
    parser.add_argument("--batch-size", type=int)
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument("--max-batches", type=int, default=1, help="total across all workers per round")
    parser.add_argument("--round-ms", type=int, default=5000)
    parser.add_argument("--interval-ms", type=int, default=1000)
    parser.add_argument("--max-interval-ms", type=int, default=30000)
    parser.add_argument("--alert-seconds", type=int, default=60)
    parser.add_argument("--once", action="store_true", help="run one round, suitable for cron")
    args = parser.parse_args()
    args.unit = "rows" if args.source is not None else "packets"
    args.target = args.source if args.source is not None else str(args.project)
    if args.batch_size is None:
        args.batch_size = 10000 if args.unit == "rows" else 800
    if not (1 <= args.batch_size <= (100000 if args.unit == "rows" else 10000)
            and 1 <= args.workers <= 16 and 1 <= args.max_batches <= 1000
            and 1 <= args.interval_ms <= args.max_interval_ms <= 86400000
            and 1 <= args.round_ms <= 3600000 and args.alert_seconds > 0):
        parser.error("invalid batch, concurrency, time or alert limit")
    if args.source is not None and ("." not in args.source or "\n" in args.source):
        parser.error("pass a schema-qualified table name")
    os.umask(0o077)
    with args.state.with_name(args.state.name + ".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("job is already running")
        return run(args)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
