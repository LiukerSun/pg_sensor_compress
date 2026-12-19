#!/usr/bin/env python3
"""Parallel scans, spill, worker shortage and backend recovery on a local Linux PG18."""

import argparse
import hashlib
import json
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path

from archive_paths import explain, nodes
from candidate_common import client, metrics, save, scalar, utc
from clickbench import sample
from process_memory import snapshot

INSERT = """INSERT INTO events SELECT b*10000+j,b%17,md5((j*503+b)::text)
    FROM generate_series({lo},{hi}) b CROSS JOIN LATERAL
    generate_series(1,CASE WHEN b%10=0 THEN 4600 ELSE 600 END) j;"""
HEAVY = """SELECT device,sum(ts::bigint),count(DISTINCT msg)
    FROM {} WHERE length(msg)>0 GROUP BY device ORDER BY device;"""
SIMPLE = """SELECT device,sum(ts::bigint),sum(length(msg)) FROM {}
    WHERE length(msg)>4 GROUP BY device ORDER BY device;"""


def settings(c, workers):
    c.execute(
        f"SET max_parallel_workers_per_gather={workers}; SET parallel_setup_cost=0;"
        " SET min_parallel_table_scan_size=0; SET parallel_tuple_cost=0; SET work_mem='128kB';"
    )


def worker_ids(observer, leader):
    return [
        int(x)
        for x in observer.execute(
            f"SELECT pid FROM pg_stat_activity WHERE leader_pid={int(leader)} "
            "AND backend_type='parallel worker' ORDER BY pid;"
        ).splitlines()
    ]


def exhausted(observer, pid):
    end = time.monotonic() + 5
    while worker_ids(observer, pid):
        if time.monotonic() > end:
            raise ValueError("Workers survived a finished query")
        time.sleep(0.02)


def monitored(observer, c, statement):
    samples = []
    start = time.monotonic()
    with ThreadPoolExecutor(1) as pool:
        job = pool.submit(explain, c, statement)
        while not job.done():
            ids = [c.pid] + worker_ids(observer, c.pid)
            try:
                proc = snapshot(ids)
            except (FileNotFoundError, ProcessLookupError, StopIteration):
                continue
            samples.append(
                [
                    round((time.monotonic() - start) * 1000, 3),
                    ids,
                    [r[0] for r in proc],
                    [r[3] for r in proc],
                ]
            )
            time.sleep(0.01)
        plan = job.result()
    exhausted(observer, c.pid)
    flat = list(nodes(plan["Plan"]))
    launched = max(n.get("Workers Launched", 0) for n in flat)
    return dict(
        samples=samples,
        plan=plan,
        planned=max(n.get("Workers Planned", 0) for n in flat),
        launched=launched,
        private_peak=max(sum(row[2]) for row in samples),
        pss_peak=max(sum(row[3]) for row in samples),
        max_observed_workers=max(len(row[1]) - 1 for row in samples),
        temp_blocks=plan["Plan"].get("Temp Written Blocks", 0),
    )


def expect_error(c, sql, state, rollback=False):
    # Session.execute appends a PID check. End the aborted transaction
    # before that check, but capture SQLSTATE before issuing ROLLBACK.
    text = c.execute(
        "\\set ON_ERROR_STOP off\n"
        + sql
        + "\n\\echo :SQLSTATE\n\\set ON_ERROR_STOP on\n"
        + ("ROLLBACK;" if rollback else "")
    )
    if text.strip() != state.encode():
        raise ValueError(f"Expected {state}, got {text[:90]}")


def run(args):
    report = {"started": utc(), "cases": {}, "memory": {}, "latency": {}, "errors": {}}
    with sample.databases(1) as (db,), ExitStack() as stack:
        info = sample.install(db, args.candidate_dir, "1.6.1")
        owner = client(stack, db, info)
        owner.execute(
            "CREATE TABLE events(ts int,device int,msg text);"
            "CALL sensor_compress.configure_archive('events','ts',0,10000,'s');"
        )
        for lo, hi, fmt in [(0, 29, "off"), (30, 129, "on"), (130, 229, "on"), (230, 299, "on")]:
            owner.execute(
                INSERT.format(lo=lo, hi=hi) + f" SET sensor_compress.enable_columnar_writes={fmt};"
            )
            if (
                int(scalar(owner, "SELECT sensor_compress.compress_expired('events',100000);"))
                != (hi - lo + 1) * 1000
            ):
                raise ValueError("Lost archive rows")
        owner.execute("VACUUM ANALYZE events; VACUUM ANALYZE events_sc_blocks;")
        report["blocks"] = json.loads(
            scalar(
                owner,
                """SELECT json_build_array(count(*),
            min(row_count),max(row_count),sum(row_count),count(*) FILTER
            (WHERE substring(payload from 1 for 4)='SCB1'::bytea)) FROM events_sc_blocks;""",
            )
        )
        if report["blocks"] != [300, 600, 4600, 300000, 30]:
            raise ValueError(report["blocks"])
        owner.execute("CREATE TEMP TABLE expected AS TABLE events_all;")
        serial = client(stack, db, info)
        parallel = client(stack, db, info, 16)
        limited = client(stack, db, info)
        settings(serial, 0)
        settings(parallel, 4)
        settings(limited, 4)
        limited.execute("SET max_parallel_workers=0;")
        sessions = {"plain": serial, "on": parallel, "limited": limited}
        for key, sql in [
            ("none", "SELECT msg FROM {} WHERE ts<0;"),
            ("one", "SELECT ts,msg FROM {} WHERE ts>=1210000 AND ts<1220000 ORDER BY ts;"),
            ("stats", "SELECT count(*),min(ts),max(ts) FROM {};"),
            ("group", SIMPLE),
            ("sort", HEAVY),
        ]:
            q = sql.format("events_all")
            reference = hashlib.sha256(owner.execute(sql.format("expected"))).hexdigest()
            trial = sample.query_trial(1, sessions, dict.fromkeys(sessions, q), 9)
            if not trial["stable"] or any(s != reference for s in trial["result_sha256"].values()):
                raise ValueError("Different result: " + key)
            report["latency"][key] = trial
            for name, c in sessions.items():
                if key in ("sort", "group"):
                    item = monitored(owner, c, q)
                    report["memory"][name + "_" + key] = item
                    print(
                        key,
                        name,
                        item["planned"],
                        item["launched"],
                        item["temp_blocks"],
                        flush=True,
                    )
                else:
                    metrics(c)
                    plan = explain(c, q)
                    report["cases"][name + "_" + key] = dict(plan=plan, metrics=metrics(c))
        m = report["memory"]
        if m["on_sort"]["launched"] < 1 or m["on_sort"]["temp_blocks"] <= 0:
            raise ValueError("Expected workers and an actual disk spill")
        if (
            not m["limited_group"]["planned"]
            or m["limited_group"]["launched"] >= m["limited_group"]["planned"]
        ):
            raise ValueError("Worker shortage not exercised")
        parallel.execute("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;")
        before = parallel.execute(SIMPLE.format("events_all"))
        owner.execute(INSERT.format(lo=300, hi=309))
        with ThreadPoolExecutor(1) as pool:
            scan = pool.submit(parallel.execute, HEAVY.format("events_all"))
            end = time.monotonic() + 5
            while not worker_ids(owner, parallel.pid):
                if scan.done() or time.monotonic() > end:
                    raise ValueError("No concurrent parallel scan")
                time.sleep(0.002)
            count = scalar(owner, "SELECT sensor_compress.compress_expired('events',10000);")
            if int(count) != 10000:
                raise ValueError("Concurrent archive failed")
            old_scan = scan.result()
        if (
            old_scan != owner.execute(HEAVY.format("expected"))
            or parallel.execute(SIMPLE.format("events_all")) != before
        ):
            raise ValueError("Snapshot changed")
        parallel.execute("COMMIT;")
        after = parallel.execute(SIMPLE.format("events_all"))
        if after == before or after != serial.execute(SIMPLE.format("events_all")):
            raise ValueError("Missed committed rows")
        report["concurrent_moved"] = int(count)
        parallel.execute("SET statement_timeout='5ms';")
        expect_error(parallel, HEAVY.format("events_all"), "57014")
        parallel.execute("SET statement_timeout=0;")
        exhausted(owner, parallel.pid)
        report["errors"]["timeout"] = "57014"
        with ThreadPoolExecutor(1) as pool:
            task = pool.submit(expect_error, parallel, HEAVY.format("events_all"), "57014")
            until = time.monotonic() + 3
            while not worker_ids(owner, parallel.pid):
                if task.done() or time.monotonic() > until:
                    raise ValueError("Cancel needs an active worker")
                time.sleep(0.003)
            if scalar(owner, f"SELECT pg_cancel_backend({int(parallel.pid)});") != "t":
                raise ValueError("Cancellation failed")
            task.result()
        exhausted(owner, parallel.pid)
        report["errors"]["cancel"] = "57014"
        parallel.execute("""BEGIN; UPDATE events_sc_blocks SET payload=substring(payload FROM 1 FOR 3)
                       WHERE block_id=150;""")
        expect_error(parallel, SIMPLE.format("events_all"), "22P03", rollback=True)
        if parallel.execute(SIMPLE.format("events_all")) != after:
            raise ValueError("Failed to recover after error")
        report["errors"]["corrupt"] = "22P03"
        exhausted(owner, parallel.pid)
        cached = client(stack, db, info, 128)
        serial_sql = SIMPLE.format("events_all")
        for _ in range(4):
            if cached.execute(serial_sql) != after:
                raise ValueError("Wrong result before cancellation")
        warmed = metrics(cached)
        if warmed["tuple_hit_rows"] == 0:
            raise ValueError("Row cache did not warm")
        cached.execute("SET statement_timeout='5ms';")
        expect_error(cached, HEAVY.format("events_all"), "57014")
        cached.execute("SET statement_timeout=0;")
        cached.execute("""BEGIN; UPDATE events_sc_blocks SET payload=substring(payload FROM 1 FOR 3)
                       WHERE block_id=150;""")
        expect_error(cached, serial_sql, "22P03", rollback=True)
        if cached.execute(serial_sql) != after:
            raise ValueError("Cache recovery after timeout or decode error failed")
        restored = metrics(cached)
        cached.execute("SELECT sensor_compress.archive_cache_clear();")
        cleared = metrics(cached)
        if restored["cache_bytes"] > 128 * 2**20 or cleared["cache_bytes"] or cleared["entries"]:
            raise ValueError("Cache budget or reset failure")
        report["cache_recovery"] = dict(
            before=warmed,
            after=restored,
            cleared=cleared,
            errors=["57014", "22P03"],
            result_matches=True,
        )
        owner.execute("""CREATE TABLE large_fields(ts int, msg text);
            INSERT INTO large_fields SELECT i,repeat(md5(i::text),32768) FROM generate_series(1,6)i;
            CALL sensor_compress.configure_archive('large_fields','ts',0,2,'s');
            SELECT sensor_compress.compress_expired('large_fields');""")
        small = client(stack, db, info, 1)
        small.execute("SET sensor_compress.archive_cache_kb=32;")
        for _ in range(10):
            if scalar(small, "SELECT sum(length(msg)) FROM large_fields_all;") != "6291456":
                raise ValueError("Oversized value mismatch")
        report["large"] = metrics(small)
        if not report["large"]["bypasses"] or report["large"]["cache_bytes"] > 32768:
            raise ValueError("Oversized vector retained")
        report.update(status="complete", ended=utc())
        save(args.output, report)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--candidate-dir", type=Path)
    p.add_argument("--output", type=Path, required=True)
    run(p.parse_args())
