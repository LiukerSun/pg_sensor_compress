#!/usr/bin/env python3
"""Long-lived Linux/backend sampling, low-hit churn and concurrent archive on a private PG18 instance."""

import argparse
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path

from candidate_common import client, describe, metrics, save, scalar, utc
from clickbench import sample
from process_memory import snapshot


def run(args):
    with sample.databases(1) as (db,), ExitStack() as stack:
        info = sample.install(db, None, "1.6.1")
        control = client(stack, db, info)
        control.execute("""CREATE TABLE sensor(id int primary key, ts int, device varchar(32), msg text);
            CREATE INDEX ON sensor(ts);
            INSERT INTO sensor SELECT i,i,'s'||(i%11),repeat(md5(i::text),4)
            FROM generate_series(1,50000) i;
            CALL sensor_compress.configure_archive('sensor','ts',7,5000,'s');
            CALL sensor_compress.configure_device_index('sensor','device');""")
        if scalar(control, "SELECT sensor_compress.compress_expired('sensor',100000);") != "50000":
            raise RuntimeError("Initial archive failed")
        clients = stack.enter_context(ExitStack())
        readers = [client(clients, db, info, budget) for budget in (0, 1, 16, 32)]
        writers = [client(clients, db, info) for _ in range(2)]
        movers = [client(clients, db, info) for _ in range(2)]
        all_sessions = readers + writers + movers
        pids = [c.pid for c in all_sessions]
        if len(set(pids)) != len(pids):
            raise RuntimeError("Expected direct connections")
        with ThreadPoolExecutor(len(pids)) as pool:
            report = describe(control, info)
            report.update(
                status="running",
                budgets_mib=[0, 1, 16, 32],
                pids=pids,
                target_seconds=args.seconds,
                interval_s=args.interval,
                sample_fields=[
                    "elapsed_s",
                    "private_bytes",
                    "pss_bytes",
                    "reader_metrics",
                    "request_ms",
                    "moved",
                    "backlog",
                    "locks",
                    "overlap_ms",
                ],
                samples=[],
            )
            base = 50000
            moved = 0
            turn = 0
            start = time.monotonic()
            while True:
                if shutil.disk_usage(args.data_volume).free < args.reserve_gib * 2**30:
                    raise RuntimeError("Disk reserve reached")
                if (
                    int(Path("/proc/meminfo").read_text().split("MemAvailable:")[1].split()[0])
                    < 5 * 1024**2
                ):
                    raise RuntimeError("Memory reserve reached")
                barrier = threading.Barrier(len(pids))

                def request(pair):
                    i, c = pair
                    if i < 4:
                        hi = 50000 - (turn % 4) * 5000
                        query = f"SELECT count(*),sum(id),sum(length(msg)) FROM sensor_all WHERE ts<=50000 AND ts>{hi - 30000} AND ts<={hi};"
                    elif i < 6:
                        lo = base + 1 + (i - 4) * 50
                        query = f"""INSERT INTO sensor SELECT i,CASE WHEN i%5=0 THEN i
                            ELSE 2100000000 END,'s'||(i%11),repeat(md5(i::text),4)
                            FROM generate_series({lo},{lo + 49}) i;"""
                    else:
                        query = "SELECT sensor_compress.compress_expired('sensor',5000);"
                    barrier.wait(timeout=20)
                    t = time.monotonic()
                    ms, out = c.measure(query)
                    end = time.monotonic()
                    if i < 4:
                        expected = (30000, (2 * hi - 29999) * 15000, 30000 * 128)
                        if tuple(map(int, out.strip().split(b","))) != expected:
                            raise ValueError("Stale or missing result")
                    return (ms, int(out) if i >= 6 else 0, t, end)

                result = list(pool.map(request, enumerate(all_sessions)))
                base += 100
                moved += sum(x[1] for x in result)
                elapsed = time.monotonic() - start
                process = snapshot(pids)
                counters = []
                for c, b in zip(readers, report["budgets_mib"]):
                    m = metrics(c)
                    if m["cache_bytes"] > b * 2**20:
                        raise ValueError("Exceeded cache cap")
                    counters.append(
                        [
                            m[k]
                            for k in (
                                "cache_bytes",
                                "hits",
                                "misses",
                                "evictions",
                                "tuple_hit_rows",
                            )
                        ]
                    )
                backlog = int(scalar(control, "SELECT count(*) FROM sensor WHERE ts<2000000000;"))
                if backlog + moved != (base - 50000) // 5:
                    raise ValueError("Unexpected backlog")
                locks = int(
                    scalar(
                        control,
                        "SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() AND wait_event_type='Lock';",
                    )
                )
                overlap = max(0, min(r[3] for r in result) - max(r[2] for r in result)) * 1000
                report["samples"].append(
                    [
                        round(elapsed, 3),
                        [r[0] for r in process],
                        [r[3] for r in process],
                        counters,
                        [r[0] for r in result],
                        sum(r[1] for r in result),
                        backlog,
                        locks,
                        overlap,
                    ]
                )
                if turn % 30 == 0 or elapsed >= args.seconds:
                    print(utc(), round(elapsed, 1), base, moved, backlog, flush=True)
                    save(args.output, report)
                if elapsed >= args.seconds:
                    break
                turn += 1
                time.sleep(
                    max(0, min(args.seconds, turn * args.interval) - (time.monotonic() - start))
                )
        residual = int(scalar(control, "SELECT sensor_compress.compress_expired('sensor',5000);"))
        if (
            residual != backlog
            or scalar(
                control,
                f"""SELECT count(*)={base} AND count(DISTINCT id)={base}
            AND min(id)=1 AND max(id)={base} AND bool_and(device='s'||(id%11)
            AND msg=repeat(md5(id::text),4)
            AND ts=CASE WHEN id<=50000 OR id%5=0 THEN id ELSE 2100000000 END) FROM sensor_all;""",
            )
            != "t"
        ):
            raise ValueError("Final content mismatch")
        for c in readers:
            c.execute("SELECT sensor_compress.archive_cache_clear();")
            if metrics(c)["cache_bytes"]:
                raise ValueError("Failed to clear")
        report.update(cleared=snapshot(pids), rows=base, moved=moved, drained=residual)
        clients.close()
        until = time.monotonic() + 10
        while int(
            scalar(
                control,
                "SELECT count(*) FROM pg_stat_activity WHERE pid IN ("
                + ",".join(map(str, pids))
                + ");",
            )
        ):
            if time.monotonic() > until:
                raise ValueError("Backend did not exit")
            time.sleep(0.1)
        report.update(disconnected=True, ended=utc(), status="complete")
        save(args.output, report)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--seconds", type=int, default=120)
    p.add_argument("--interval", type=int, default=2)
    p.add_argument("--data-volume", type=Path, required=True)
    p.add_argument("--reserve-gib", type=int, default=6)
    p.add_argument("--output", type=Path, required=True)
    args = p.parse_args()
    if min(args.seconds, args.interval, args.reserve_gib) < 1 or args.seconds > 86400:
        p.error("Use positive limits and at most 24 hours")
    run(args)
