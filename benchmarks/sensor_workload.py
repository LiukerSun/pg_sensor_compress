#!/usr/bin/env python3
"""Deterministic sensor workload in disposable PostgreSQL databases."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
from pathlib import Path
from statistics import median
from time import perf_counter_ns

from clickbench.sample import connect, databases, install, psql, query_trial, rotated


def schema(name):
    return f"""CREATE TABLE {name} (
        id bigint PRIMARY KEY, recorded_at timestamp(6) NOT NULL, device_id int NOT NULL,
        reading int NOT NULL, message varchar(128) NOT NULL);
    CREATE INDEX ON {name} (device_id, recorded_at);
    CREATE INDEX ON {name} (recorded_at);"""


def populate(db, end, archive, args):
    # An hourly year with missing readings and late arrivals, plus a dense last hour.
    psql(db, f"""SET TIME ZONE 'UTC';
    {schema('events')}
    {schema('ingest')}
    WITH data AS (
      SELECT ts, device FROM generate_series(
        timestamp '{end}' - interval '1 year', timestamp '{end}' - interval '1 hour',
        interval '1 hour') ts CROSS JOIN generate_series(1,8) device
      WHERE device <> 8 OR extract(hour FROM ts) <> 1
      UNION ALL
      SELECT timestamp '{end}' - i * interval '10 seconds', device
      FROM generate_series(1,360) i CROSS JOIN generate_series(1,8) device
    ), indexed AS (
      SELECT row_number() OVER (ORDER BY ts,device) AS id, ts, device FROM data
    )
    INSERT INTO events SELECT id,ts,device,(id*181)%1000001,
           'gateway='||device||' sample='||id FROM indexed ORDER BY id;
    INSERT INTO events SELECT -id,recorded_at,device_id,reading,'late duplicate'
        FROM events WHERE id%997=0;
    VACUUM ANALYZE events;""")
    info = {"archived": 0}
    if archive:
        info.update(install(db, args.candidate_dir, args.candidate_version))
        # Bind both ordinary tables. Only the fixture is archived, never the INSERT probes.
        psql(db, """SET TIME ZONE 'UTC';
            CALL sensor_compress.configure_archive('events','recorded_at',7,86400);
            CALL sensor_compress.configure_archive('ingest','recorded_at',7,86400);""")
        info["archived"] = int(psql(db, "SELECT sensor_compress.compress_expired('events',100000);"))
        if info["archived"] <= 0:
            raise ValueError("Fixture has no history")
        psql(db, "VACUUM (FULL, ANALYZE) events;\nVACUUM ANALYZE events_sc_blocks;")
    size = "pg_total_relation_size('events')"
    if archive:
        size += " + pg_total_relation_size('events_sc_blocks')"
    info["bytes"] = int(psql(db, "SELECT " + size + ";"))
    return info


def scenarios(table, end):
    t = f"timestamp '{end}'"
    stats = "count(*),min(reading),max(reading),avg(reading)"
    return {
        "last_hour": f"""SELECT id,recorded_at,reading FROM {table}
            WHERE device_id=1 AND recorded_at >= {t}-interval '1 hour' AND recorded_at < {t}
            ORDER BY recorded_at,id;""",
        "history_hour": f"""SELECT id,recorded_at,reading FROM {table}
            WHERE device_id=1 AND recorded_at >= {t}-interval '30 days 1 hour'
            AND recorded_at < {t}-interval '30 days' ORDER BY recorded_at,id;""",
        "one_year": f"""SELECT date_trunc('day',recorded_at),{stats} FROM {table}
            WHERE device_id=1 AND recorded_at >= {t}-interval '1 year' AND recorded_at < {t}
            GROUP BY 1 ORDER BY 1;""",
        "compare_devices": f"""SELECT device_id,date_trunc('hour',recorded_at),{stats} FROM {table}
            WHERE device_id IN (1,3,8) AND recorded_at >= {t}-interval '31 days'
              AND recorded_at < {t}-interval '30 days' GROUP BY 1,2 ORDER BY 1,2;""",
        "group_by_device": f"""SELECT device_id,date_trunc('day',recorded_at),{stats} FROM {table}
            WHERE recorded_at >= {t}-interval '1 year' AND recorded_at < {t}
            GROUP BY 1,2 ORDER BY 1,2;""",
    }


def inserts(table, end, batch, offset, transactions):
    start = datetime.fromisoformat(end)
    statements = []
    for tx in range(transactions):
        fields = []
        for i in range(offset + tx * batch, offset + (tx + 1) * batch):
            ts = start + timedelta(microseconds=i)
            fields.append(f"({i},'{ts}',{i % 8 + 1},{i * 181 % 1000001},'sensor reading {i}')")
        statements.append(f"INSERT INTO {table} VALUES " + ",".join(fields) + ";")
    return statements


def measure_inserts(writer, statements):
    started = perf_counter_ns()
    times = [writer.measure(sql)[0] for sql in statements]
    return started, perf_counter_ns(), times


def mixed(reader, writer, statements, query, expected):
    # The reader stays on a fixed historical interval. Each insert is autocommitted.
    read_ms = []
    with ThreadPoolExecutor(max_workers=1) as pool:
        task = pool.submit(measure_inserts, writer, statements)
        start = perf_counter_ns()
        while not task.done():
            elapsed, rows = reader.measure(query)
            if hashlib.sha256(rows).hexdigest() != expected:
                raise ValueError("Historical query changed under concurrent INSERT")
            read_ms.append(elapsed)
        stop = perf_counter_ns()
        a, b, write_ms = task.result()
    overlap = min(stop, b) - max(start, a)
    if not read_ms or overlap <= 0:
        raise ValueError("No concurrent window, increase --transactions")
    return dict(overlap_ms=overlap / 1e6, read_ms=read_ms, write_ms=write_ms, wall_ms=(b - a) / 1e6)


def snapshot(session, table):
    row = session.execute(f"""SELECT count(*),count(DISTINCT id),
        md5(string_agg(md5(record_send(r)),'' ORDER BY id)) FROM {table} r;""")
    count, distinct, digest = row.decode().strip().split(",")
    if count != distinct:
        raise ValueError("Duplicate primary keys")
    return {"rows": int(count), "digest": digest}


def latency(ms):
    ordered = sorted(ms)
    return {f"p{p}_ms": ordered[math.ceil(p * len(ms) / 100) - 1] for p in (50, 95, 99)}


def test_writes(readers, writers, end, args, report):
    rows = report["writes"] = []
    for case, batch in [("single", 1), ("batch", 100), ("mixed", 100)]:
        table = "events" if case == "mixed" else "ingest"
        for trial in range(args.rounds + 1):
            offset = 1000000 + trial * args.transactions * batch
            statements = inserts(table, end, batch, offset, args.transactions)
            snapshots = {}
            for mode in rotated(writers, trial):
                reader, writer = readers[mode], writers[mode]
                if case == "mixed":
                    source = "events" if mode == "plain" else "events_all"
                    query = scenarios(source, end)["compare_devices"]
                    expected = report["queries"]["compare_devices"]["result_sha256"][mode]
                    run = mixed(reader, writer, statements, query, expected)
                    run["read"] = latency(run["read_ms"])
                else:
                    writer.execute("TRUNCATE ingest;")
                    a, b, write_ms = measure_inserts(writer, statements)
                    run = dict(write_ms=write_ms, wall_ms=(b - a) / 1e6)
                    snapshots[mode] = snapshot(reader, "ingest")
                if trial:
                    run.update(mode=mode, case=case, trial=trial, batch=batch,
                               write=latency(run["write_ms"]),
                               rows_s=batch * args.transactions * 1000 / sum(run["write_ms"]),
                               wall_rows_s=batch * args.transactions * 1000 / run["wall_ms"])
                    rows.append(run)
            if case != "mixed" and (snapshots["plain"] != snapshots["on"]
                                    or snapshots["on"]["rows"] != batch * args.transactions):
                raise ValueError("INSERT digest or count mismatch")
    report["write_summary"] = {}
    for case in ("single", "batch", "mixed"):
        rates = {mode: median(r["rows_s"] for r in rows if r["mode"] == mode and r["case"] == case)
                 for mode in writers}
        report["write_summary"][case] = dict(rows_s=rates, loss=1 - rates["on"] / rates["plain"])


def run(args, plain, archive):
    end = datetime.now(timezone.utc).date().isoformat() + " 00:00:00"
    report = dict(source="synthetic", devices=8, end_utc=end, rounds=args.rounds, warmup=1,
                  transactions=args.transactions, queries={}, postgres=psql(plain, "SELECT version();").decode().strip())
    report["plain"] = populate(plain, end, False, args)
    info = report["archive"] = populate(archive, end, True, args)
    report["space_saved"] = 1 - info["bytes"] / report["plain"]["bytes"]
    with ExitStack() as stack:
        def clients():
            return {"plain": connect(stack, plain), "on": connect(stack, archive, info)}

        readers, writers = clients(), clients()
        report["pids"] = {role: {m: s.pid for m, s in group.items()}
                          for role, group in (("reader", readers), ("writer", writers))}
        if len({s.pid for s in [*readers.values(), *writers.values()]}) != 4:
            raise ValueError("Expected independent read and write connections")
        snapshot_before = report["before"] = snapshot(readers["plain"], "events")
        if snapshot_before != snapshot(readers["on"], "events_all"):
            raise ValueError("Archive digest mismatch")
        baseline = scenarios("events", end)
        candidate = scenarios("events_all", end)
        for i, name in enumerate(baseline):
            statements = {"plain": baseline[name], "on": candidate[name]}
            result = query_trial(i, readers, statements, args.rounds)
            if not (result["stable"] and result["plain_on_equal"] and result["result_rows"]["plain"]):
                raise ValueError(f"Missing or different results: {name}")
            result["sql"] = statements["on"]
            report["queries"][name] = result
            print(name, result["result_rows"]["on"], result["median_ms"], flush=True)
        test_writes(readers, writers, end, args, report)
        after = report["after"] = snapshot(readers["plain"], "events")
        expected = snapshot_before["rows"] + (args.rounds + 1) * args.transactions * 100
        if after != snapshot(readers["on"], "events_all") or after["rows"] != expected:
            raise ValueError("Data changed or missing after concurrent writes")
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rounds", type=int, default=9)
    parser.add_argument("--transactions", type=int, default=100)
    parser.add_argument("--candidate-dir", type=Path)
    parser.add_argument("--candidate-version")
    parser.add_argument("--output", type=Path, default=Path("sensors.json"))
    args = parser.parse_args()
    if args.rounds < 9 or args.transactions < 1:
        parser.error("need at least 9 measured rounds and positive --transactions")
    with databases(2) as created:
        report = run(args, *created)
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
