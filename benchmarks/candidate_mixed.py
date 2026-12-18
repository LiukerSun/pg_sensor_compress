#!/usr/bin/env python3
"""Open-loop writes, history queries and background archive on the same ordinary table."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import itertools
import json
from pathlib import Path
import shutil
import subprocess
import threading
import time

from candidate_common import client, describe, latency, save, scalar, utc
from clickbench import sample

SCHEMA = """
CREATE TABLE events(id integer PRIMARY KEY, ts integer NOT NULL,
                    device smallint NOT NULL, reading integer NOT NULL);
CREATE INDEX ON events(ts);
CREATE INDEX ON events(device,ts);
"""
START = 1_000_000_000
MODES = ("plain", "bound", "archive")


def timestamp_sql(seed_end, hot, key):
    # The seed and initial backlog are old. One in five ongoing arrivals
    # is late, rotating through all 16 devices. The rest stay uncompressed.
    return (f"CASE WHEN {key}<={seed_end} OR {key}%5=0 THEN {START}+{key}/10 "
            f"ELSE {hot} END")


def insert(lo, hi, seed_end, hot):
    return f"""INSERT INTO events SELECT i,{timestamp_sql(seed_end, hot, "i")},i%16,-i
               FROM generate_series({lo},{hi}) i;"""


def progress(n, first, stride):
    count = max(0, (n-first)//stride+1)
    return count*(2*first+(count-1)*stride)//2


def expected_read(n, seed_end):
    # Device 1 occurs at id=1 mod 16. Its late arrivals are id=65 mod 80.
    historical = seed_end + n//5 - seed_end//5
    value = progress(seed_end, 1, 16) + progress(n, 65, 80) - progress(seed_end, 65, 80)
    return [n, n, n*(n+1)//2, historical, -value]


def check_read(output, seed_end):
    values = [int(v) for v in output.strip().split(b",")]
    if values[0] < seed_end or values != expected_read(values[0], seed_end):
        raise ValueError(f"Non-contiguous committed prefix or inconsistent device history {values}")
    return values[0]


def verify(c, table, n, seed_end, hot):
    sql = f"""SELECT count(*)={n} AND count(DISTINCT id)={n} AND min(id)=1 AND max(id)={n}
        AND bool_and(device=id%16 AND reading=-id AND ts={timestamp_sql(seed_end,hot,"id")})
        FROM {table};"""
    if scalar(c, sql) != "t":
        raise ValueError("Missing, duplicated or changed rows in " + table)


def backlog(c, cutoff):
    return int(scalar(c, f"SELECT count(*) FROM events WHERE ts<{cutoff};"))


def cancellation(db, admin, cutoff, batch):
    before = backlog(admin, cutoff)
    # Inject a statement timeout after the mover, before COMMIT. psql exits
    # on error, so PostgreSQL must roll back the entire test transaction.
    sql = f"""\\set VERBOSITY verbose
BEGIN;
SELECT sensor_compress.compress_expired('events',{batch});
SET LOCAL statement_timeout='50ms';
SELECT pg_sleep(2);
COMMIT;
"""
    result = subprocess.run(sample.PSQL + [db], input=sql.encode(), capture_output=True, env=sample.ENV)
    if (result.returncode == 0 or b"57014" not in result.stderr or not result.stdout.strip()
            or int(result.stdout.strip()) <= 0 or backlog(admin, cutoff) != before):
        raise ValueError("Timeout did not roll back the archive transaction")
    return int(result.stdout.strip())


def timeline(samples):
    return {"first_start_ms": samples[0][0], "last_end_ms": max(s[1] for s in samples),
            **latency([s[2] for s in samples])}


def concurrent_ms(lanes):
    # Union each group of request intervals, then intersect the groups.
    events = []
    for i, lane in enumerate(lanes):
        for start, end, *_ in lane:
            events.extend(((start, i, 1), (end, i, -1)))
    active = [0]*len(lanes)
    prev = total = 0.
    for t, i, delta in sorted(events):
        if all(active):
            total += t-prev
        active[i] += delta
        prev = t
    return total


def summarize(raw, args, active):
    warm_ms = args.seconds*1000
    last_ms = warm_ms*(args.rounds+1)
    measured = {k: [s for s in v if warm_ms <= s[0] < last_ms] for k, v in raw.items()}
    stats = {k: timeline(v) for k,v in measured.items() if k != "monitor"}
    windows = []
    for i in range(args.rounds):
        lo, hi = warm_ms*(i+1), warm_ms*(i+2)
        window = {k: [s for s in v if lo <= s[0] < hi] for k, v in measured.items()}
        writes, reads = window["write"], window["read"]
        moved = sum(v[3] for k, rows in window.items() if k.startswith("move") for v in rows)
        if not writes or not reads or (active and not moved):
            raise ValueError("Empty steady-state window, increase duration or batch size")
        windows.append({"writes": latency([s[2] for s in writes]),
                        "reads": latency([s[2] for s in reads]), "moved": moved,
                        "inserted": len(writes)*args.batch})
    lanes = [measured["write"], measured["read"]]
    if active:
        lanes.append([row for key, rows in measured.items() if key.startswith("move")
                      for row in rows if row[3] > 0])
    overlap = concurrent_ms(lanes)
    if active and overlap <= 0:
        raise ValueError("No non-empty move overlapped both reads and writes")
    monitor = measured["monitor"]
    elapsed = max(last_ms, max(s[1] for s in measured["write"])) - warm_ms
    return {"lanes": stats, "windows": windows, "overlap_ms": overlap,
            "observed_rows_s": 1000*len(measured["write"])*args.batch/elapsed,
            "peak_pending": max(row[2] for row in monitor),
            "lock_wait_samples": sum(row[3] for row in monitor),
            "moved": sum(w["moved"] for w in windows)}


def workload(args, mode, stack, db, admin, info, hot, seed_end):
    table = "events" if mode == "plain" else "events_all"
    cutoff = hot - 7*86400
    read = f"""SELECT max(id),count(*),sum(id),count(*) FILTER (WHERE ts<{cutoff}),
        sum(reading) FILTER (WHERE ts<{cutoff} AND device=1) FROM {table};"""
    move = f"SELECT sensor_compress.compress_expired('events',{args.move_batch});"
    snapshot = client(stack, db, info)
    snapshot.execute("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;")
    first = snapshot.execute(read)
    if check_read(first, seed_end) != seed_end:
        raise ValueError("Unexpected initial rows")
    # In-flight writers can finish out of ID order. Check visible values
    # on every read, then require an exact contiguous prefix after joining.
    multi = args.writers > 1
    sequence = itertools.count(seed_end + 1, args.batch)
    live = (f"""SELECT count(*),bool_and(device=id%16 AND reading=-id AND
               ts={timestamp_sql(seed_end,hot,"id")}),sum(reading) FILTER
               (WHERE ts<{cutoff} AND device=1) FROM {table};""" if multi else read)
    rates = {"read": args.read_hz, "monitor": 2}
    rates.update({f"write{i}": args.write_hz for i in range(args.writers)})
    if mode == "archive":
        rates.update({f"move{i}": args.move_hz for i in range(args.archivers)})
    sessions = {k: client(stack, db, info) for k in rates}
    pids = {k: c.pid for k,c in sessions.items()}
    if len(set(pids.values())) != len(pids):
        raise ValueError("Need separate connections")
    watch = f"""SELECT (SELECT count(*) FROM events WHERE ts<{cutoff}),
                count(*) FILTER (WHERE wait_event_type='Lock')
                FROM pg_stat_activity WHERE pid IN ({','.join(map(str,pids.values()))});"""
    start_lsn = scalar(admin, "SELECT pg_current_wal_insert_lsn();")
    start = 0
    cancel = threading.Event()

    def launch():
        nonlocal start
        start = time.monotonic()

    ready = threading.Barrier(len(sessions), action=launch)

    def lane(key):
        c = sessions[key]
        period = 1/rates[key]
        samples = []
        ready.wait(timeout=30)
        deadline = start + args.seconds*(args.rounds+1)
        next_at = start
        last_id = seed_end
        try:
            while not cancel.is_set():
                if cancel.wait(max(0, next_at-time.monotonic())):
                    break
                before = time.monotonic()
                if before >= deadline:
                    break
                at = (before-start)*1000
                if key == "monitor":
                    if args.reserve_gib and shutil.disk_usage(args.data_volume).free < args.reserve_gib*2**30:
                        raise RuntimeError("Database volume reserve reached")
                    size, locks = map(int, c.execute(watch).strip().split(b","))
                    samples.append([at,(time.monotonic()-start)*1000,size,locks])
                else:
                    if key.startswith("write"):
                        begin_id = next(sequence)
                        sql = insert(begin_id,begin_id+args.batch-1,seed_end,hot)
                    elif key == "read":
                        sql = live
                    else:
                        sql = move
                    elapsed, output = c.measure(sql)
                    end = (time.monotonic()-start)*1000
                    if key.startswith("write"):
                        value = begin_id+args.batch-1
                    elif key == "read":
                        if multi:
                            fields = output.strip().split(b",")
                            if len(fields) != 3 or fields[1] != b"t":
                                raise ValueError("Inconsistent visible row in concurrent snapshot")
                            value = int(fields[0])
                        else:
                            value = check_read(output, seed_end)
                        if value < last_id:
                            raise ValueError("Read snapshot went backwards")
                        last_id = value
                    else:
                        value = int(output)
                        if value < 0 or value > args.move_batch:
                            raise ValueError("Unexpected archive batch size")
                    samples.append([at,end,elapsed,value])
                # Do not accumulate catch-up bursts after a slow transaction.
                next_at = max(next_at+period, time.monotonic())
        except Exception:
            cancel.set()
            raise
        return samples

    with ThreadPoolExecutor(max_workers=len(sessions)) as pool:
        raw = dict(zip(sessions, pool.map(lane, sessions)))
    writes = []
    for i in range(args.writers):
        writer = raw.pop(f"write{i}")
        if not writer:
            raise ValueError("Idle writer")
        writes.extend(row + ([i] if multi else []) for row in writer)
    raw["write"] = sorted(writes)
    if not multi:
        pids["write"] = pids.pop("write0")
        sessions["write"] = sessions.pop("write0")
    elapsed = time.monotonic() - start
    wal = int(scalar(admin, "SELECT pg_wal_lsn_diff(pg_current_wal_insert_lsn(),"
                            f"'{start_lsn}');"))
    if snapshot.execute(read) != first:
        raise ValueError("Long transaction observed changes across snapshots")
    snapshot.execute("COMMIT;")
    total = seed_end+len(raw["write"])*args.batch
    if check_read(snapshot.execute(read), seed_end) != total:
        raise ValueError("New snapshot did not see all committed inserts")
    verify(admin, table, total, seed_end, hot)
    pending = backlog(admin, cutoff)
    moved = sum(v[3] for k, rows in raw.items() if k.startswith("move") for v in rows)
    expected_old = expected_read(total, seed_end)[3]
    archived_before = 0 if mode == "plain" else args.seed
    if pending + moved + archived_before != expected_old:
        raise ValueError("Unaccounted historical rows")
    drained = 0
    drain_start = time.monotonic()
    if mode == "archive":
        while drained < pending:
            n = int(scalar(admin, move))
            if not n:
                raise ValueError("Backlog did not drain after writers stopped")
            drained += n
        if backlog(admin, cutoff) or drained != pending:
            raise ValueError("Unexpected residual backlog")
        verify(admin, table, total, seed_end, hot)
    drain_seconds = time.monotonic()-drain_start
    blocks = None
    if info:
        blocks = json.loads(scalar(admin, """SELECT json_build_array(count(*),sum(row_count))
                        FROM events_sc_blocks;"""))
        if blocks[1] != archived_before + moved + drained:
            raise ValueError("Wrong final archived row count")
    if pids != {k: c.pid for k,c in sessions.items()}:
        raise ValueError("Backend changed")
    return {"pids": pids, "snapshot_pid": snapshot.pid, "snapshot_checked": True,
            "wall_s": elapsed, "expected_rows": total, "final_rows_verified": total,
            "moved_including_first": moved, "pending_at_stop": pending,
            "drained": drained, "drain_s_including_verify": drain_seconds,
            "blocks_archived_rows": blocks, "cluster_wal_bytes": wal,
            "deadlocks": int(scalar(admin, "SELECT deadlocks FROM pg_stat_database "
                                           "WHERE datname=current_database();")),
            "summary": summarize(raw,args,mode=="archive"), "raw": raw}


def exercise(args, mode):
    with sample.databases(1) as (db,), ExitStack() as stack:
        info = None if mode == "plain" else sample.install(db, args.candidate_dir, args.candidate_version)
        admin = client(stack,db,info)
        result = describe(admin,info or {"version": "native"})
        hot = int(scalar(admin, "SELECT floor(extract(epoch FROM clock_timestamp()))::integer;"))
        seed_end = args.seed + args.backlog
        admin.execute(SCHEMA + insert(1,args.seed,seed_end,hot))
        if info:
            admin.execute("CALL sensor_compress.configure_archive('events','ts',7,60,'s');")
            if int(scalar(admin,"SELECT sensor_compress.compress_expired('events',100000);")) != args.seed:
                raise ValueError("Initial archive incomplete")
        admin.execute(insert(args.seed+1,seed_end,seed_end,hot) + " ANALYZE events;")
        if mode == "archive":
            result["rolled_back_rows"] = cancellation(db,admin,hot-7*86400,args.move_batch)
            verify(admin,"events_all",seed_end,seed_end,hot)
        result["hot_anchor"] = hot
        result.update(workload(args,mode,stack,db,admin,info,hot,seed_end))
        if result["deadlocks"]:
            raise ValueError("Deadlock in candidate database")
        result["finished"] = utc()
        return result


def run(args):
    report = {"settings": {k:v for k,v in vars(args).items() if k not in ("candidate_dir","output","data_volume")},
              "started": utc(), "status": "running", "arms": {},
              "fields": ["start_ms","end_ms","sql_ms","max_id_or_rows_moved"],
              "monitor_fields": ["start_ms","end_ms","backlog","lock_waiters"]}
    if args.writers > 1:
        report["writer_fields"] = ["start_ms","end_ms","sql_ms","last_id","writer"]
        report["fields"][3] = "visible_count_or_rows_moved"
    for mode in MODES:
        result = exercise(args,mode)
        report["arms"][mode] = result
        print(mode, "committed rows", result["expected_rows"], "moved", result["moved_including_first"],
              "pending", result["pending_at_stop"], "overlap_ms", result["summary"]["overlap_ms"],
              flush=True)
        save(args.output,report)
    report.update(status="complete", ended=utc())
    save(args.output,report)


def arguments(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidate-dir", type=Path)
    parser.add_argument("--candidate-version", help="SQL extension version (default: control file)")
    parser.add_argument("--output", type=Path, default=Path("mixed.json"))
    parser.add_argument("--seed", type=int, default=20000)
    parser.add_argument("--backlog", type=int, default=4000)
    parser.add_argument("--seconds", type=int, default=10, help="duration of each consecutive window")
    parser.add_argument("--rounds", type=int, default=9, help="windows after the first warm-up window")
    parser.add_argument("--archivers", type=int, default=1)
    parser.add_argument("--write-hz", type=int, default=20, help="transactions per writer per second")
    parser.add_argument("--writers", type=int, default=1)
    parser.add_argument("--data-volume", type=Path)
    parser.add_argument("--reserve-gib", type=int, default=0)
    parser.add_argument("--read-hz", type=int, default=5)
    parser.add_argument("--move-hz", type=int, default=5)
    parser.add_argument("--move-batch", type=int, default=500)
    parser.add_argument("--batch", type=int, default=100)
    args = parser.parse_args(argv)
    if (args.reserve_gib < 0 or (args.reserve_gib and not args.data_volume) or not 1 <= args.writers <= 16
            or args.rounds < 9 or not 1 <= args.seed <= 100000 or not 1 <= args.move_batch <= 100000 or
            min(args.seconds,args.backlog,args.batch,args.write_hz,args.read_hz,
                args.move_hz,args.archivers) < 1 or
            args.seed+args.backlog+args.seconds*(args.rounds+1)*args.write_hz*args.batch*args.writers > 2**31-1):
        parser.error("Invalid duration, round count, rate or batch size")
    return args


if __name__ == "__main__":
    run(arguments())
