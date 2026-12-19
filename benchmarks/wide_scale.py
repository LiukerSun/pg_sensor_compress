#!/usr/bin/env python3
"""Build and replay a skewed, out-of-order sensor fixture in dedicated PG18 databases."""

import argparse
import hashlib
import json
import shutil
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from pathlib import Path

from archive_paths import backend_io
from candidate_common import metrics, save, scalar, utc
from clickbench import sample

BATCH = 100000
EPOCH = 1609000000
CORE = "ts int, device smallint, reading int, seq int, "


def columns(width):
    return CORE + ", ".join(f"m{j} smallint" for j in range(width - 4))


def extras(width):
    if width == 16:
        return ", ".join(f"(i/{10 + j * 7})%{13 + j}" for j in range(12))
    # Sparse multi-channel telemetry. Three or four active channels per row.
    return ", ".join(
        f"CASE WHEN i%32={j % 32} THEN (i/{10 + j * 7})%{13 + j} END" for j in range(101)
    )


BLOCKS = "block_seconds,slot,first_time,last_time,row_count,payload,column_stats"


def guard(args):
    if shutil.disk_usage(args.data_volume).free < args.reserve_gib * (1 << 30):
        raise RuntimeError("Insufficient free space on the database volume")
    mem = Path("/proc/meminfo")
    if mem.exists() and int(mem.read_text().split("MemAvailable:")[1].split()[0]) < 5 * 1024**2:
        raise RuntimeError("Less than 5 GiB available")


@contextmanager
def connect(db, version=None):
    c = sample.Session(db)
    try:
        c.execute("SET jit=off; SET work_mem='48MB'; SET max_parallel_workers_per_gather=0;")
        current = c.execute("SELECT extversion FROM pg_extension WHERE extname='sensor_compress';")
        if current.strip().decode() != (version or ""):
            raise ValueError("Unexpected extension in " + db)
        if version:
            c.execute("LOAD 'sensor_compress'; SET sensor_compress.enable_archive_cache=off;")
        yield c
    finally:
        c.close()


def create(c, name, archive, width):
    c.execute(
        f"CREATE TABLE {name}({columns(width)}); "
        f"CREATE INDEX ON {name} USING brin(ts) WITH(pages_per_range=32);"
    )
    if archive:
        c.execute(f"CALL sensor_compress.configure_archive('{name}','ts',0,20000,'s');")


def insert(name, base, width):
    # Reverse timestamp order locally with a fixed permutation. The first
    # device owns 60% of samples. Every 97th reading is NULL.
    return f"""INSERT INTO {name} SELECT {EPOCH}+i,
      CASE WHEN i%10<6 THEN 0 ELSE 1+i%63 END,
      CASE WHEN i%97<>0 THEN i%10007 END,i,{extras(width)}
      FROM (SELECT {base}+(k*7919)%100000 AS i FROM generate_series(0,99999) k) s;"""


def build(args, n):
    table = f"wide_{n}"
    started = time.monotonic()
    with connect(args.plain) as plain, connect(args.previous, "1.6") as prev:
        create(plain, table, False, args.columns)
        create(prev, table, True, args.columns)

    def lane(worker):
        name = table + "_stage" + str(worker)
        times = []
        with connect(args.previous, "1.6") as prev, connect(args.plain) as plain:
            create(prev, name, True, args.columns)
            for start in range(worker * BATCH, n, args.jobs * BATCH):
                guard(args)
                p, _ = plain.measure(insert(table, start, args.columns))
                prev.execute("BEGIN;")
                i, _ = prev.measure(insert(name, start, args.columns))
                a, count = prev.measure(
                    f"SELECT sensor_compress.compress_expired('{name}',100000);"
                )
                if int(count) != BATCH or scalar(prev, f"SELECT EXISTS(TABLE {name});") != "f":
                    raise ValueError("Partial archive")
                # Copy only the public mover's verified blocks into a common
                # table with an identical descriptor and fresh block IDs.
                prev.execute(
                    f"INSERT INTO {table}_sc_blocks ({BLOCKS}) "
                    f"SELECT {BLOCKS} FROM {name}_sc_blocks ORDER BY block_id;"
                    f"TRUNCATE {name},{name}_sc_blocks; COMMIT;"
                )
                times.append([start, p, i, a])
                if len(times) % 10 == 1:
                    print(utc(), n, worker, start, round(a, 1), flush=True)
        return times

    with ThreadPoolExecutor(args.jobs) as pool:
        timings = list(pool.map(lane, range(args.jobs)))
    with connect(args.plain) as plain, connect(args.previous, "1.6") as prev:
        plain.execute(f"VACUUM ANALYZE {table};")
        prev.execute(f"VACUUM ANALYZE {table}_sc_blocks;")
        for c, rel in [(plain, table), (prev, table + "_sc_blocks")]:
            print(utc(), rel, scalar(c, f"SELECT pg_total_relation_size('{rel}');"), flush=True)
        if int(scalar(prev, f"SELECT sum(row_count) FROM {table}_sc_blocks;")) != n:
            raise RuntimeError("Lost rows")
    return dict(
        rows=n,
        seconds=time.monotonic() - started,
        chunks=timings,
        free_bytes=shutil.disk_usage(args.data_volume).free,
    )


def transfer(args, table):
    # The baseline and candidate read identical compressed blocks. Both
    # databases must be disposable. No raw records are written to files.
    origin = [
        "psql",
        "-Xwq",
        "-v",
        "ON_ERROR_STOP=1",
        "-d",
        args.previous,
        "-c",
        f"COPY (SELECT {BLOCKS} FROM {table}_sc_blocks ORDER BY block_id) TO STDOUT (FORMAT binary)",
    ]
    target = [
        "psql",
        "-Xwq",
        "-v",
        "ON_ERROR_STOP=1",
        "-d",
        args.candidate,
        "-c",
        f"COPY {table}_sc_blocks ({BLOCKS}) FROM STDIN (FORMAT binary)",
    ]
    with subprocess.Popen(origin, stdout=subprocess.PIPE) as src:
        try:
            subprocess.run(target, stdin=src.stdout, check=True)
        finally:
            src.stdout.close()
        if src.wait():
            raise RuntimeError("Baseline COPY failed")


def full_output(args, c, table, n):
    """Receive every field, in timestamp order. Never write the CSV to disk."""
    h = hashlib.sha256()
    rows = size = 0
    before = backend_io(c) if args.linux_io else {}
    started = time.monotonic()
    for low in range(EPOCH, EPOCH + n, BATCH):
        guard(args)
        # All columns are integers or NULL. No embedded line breaks.
        csv = c.execute(
            f"COPY (SELECT * FROM {table} WHERE ts>={low} AND ts<{low + BATCH} "
            "ORDER BY ts) TO STDOUT (FORMAT csv);"
        )
        if csv.count(b"\n") != BATCH:
            raise ValueError("Incomplete full-width COPY")
        h.update(csv)
        size += len(csv)
        rows += BATCH
    seconds = time.monotonic() - started
    after = backend_io(c) if args.linux_io else {}
    return dict(
        rows=rows,
        bytes=size,
        seconds=seconds,
        sha256=h.hexdigest(),
        io={k: after[k] - before[k] for k in before},
    )


def replay(args, n):
    name = f"wide_{n}"
    if not args.candidate or args.candidate in (args.plain, args.previous):
        raise ValueError("Use a new database with sensor_compress 1.6.1")
    with ExitStack() as stack:
        arms = {
            "plain": stack.enter_context(connect(args.plain)),
            "previous": stack.enter_context(connect(args.previous, "1.6")),
            "on": stack.enter_context(connect(args.candidate, "1.6.1")),
        }
        on = arms["on"]
        candidate_shape = scalar(on, f"SELECT to_regclass('{name}') IS NOT NULL;")
        if candidate_shape == "f":
            create(on, name, True, args.columns)
        if scalar(on, f"SELECT count(*) FROM {name}_sc_blocks;") == "0":
            transfer(args, name)
        on.execute(f"VACUUM ANALYZE {name}_sc_blocks;")
        out = {
            "rows": n,
            "bytes": {},
            "digests": {},
            "blocks": {},
            "queries": {},
            "started": utc(),
            "pids": {k: c.pid for k, c in arms.items()},
        }
        tables = {k: name if k == "plain" else name + "_all" for k in arms}
        fields = ",".join(x.strip().split()[0] for x in columns(args.columns).split(","))
        for k, c in arms.items():
            guard(args)
            extra = ""
            if k != "plain":
                extra = f"+pg_total_relation_size('{name}_sc_blocks')"
                blocks = (
                    c.execute(f"""SELECT count(*),sum(row_count),min(first_time),max(last_time),
                    count(*) FILTER(WHERE first_time/20000<>slot OR last_time/20000<>slot
                    OR row_count<>20000),md5(string_agg(md5(payload),'' ORDER BY block_id))
                    FROM {name}_sc_blocks;""")
                    .decode()
                    .strip()
                )
                if list(map(int, blocks.split(",")[:5])) != [
                    n // 20000,
                    n,
                    EPOCH,
                    EPOCH + n - 1,
                    0,
                ]:
                    raise ValueError("Block bounds or totals differ")
                out["blocks"][k] = blocks
            out["bytes"][k] = int(scalar(c, f"SELECT pg_total_relation_size('{name}'){extra};"))
            query = f"""SELECT count(*),min(ts),max(ts),count(reading),
                sum(hash_record_extended(ROW({fields}),0)),
                sum(hash_record_extended(ROW({fields}),1729)) FROM {tables[k]};"""
            if args.linux_io and scalar(c, "SHOW io_method;") != "sync":
                raise ValueError("Use local sync I/O for /proc counters")
            before = backend_io(c) if args.linux_io else {}
            ms, buf = c.measure(query)
            after = backend_io(c) if args.linux_io else {}
            out["digests"][k] = {
                "ms": ms,
                "io": {key: after[key] - before[key] for key in before},
                "values": buf.decode().strip(),
                "sha256": hashlib.sha256(buf).hexdigest(),
            }
            print(utc(), n, "full scan", k, ms, flush=True)
        if (
            len(set(out["blocks"].values())) != 1
            or len({v["sha256"] for v in out["digests"].values()}) != 1
        ):
            raise ValueError("Mismatched full-row digests")
        upper = EPOCH + n
        queries = {
            "window": f"SELECT ts,reading FROM {{}} WHERE ts>={upper - BATCH} AND device=0 ORDER BY ts;",
            "full_width": f"SELECT * FROM {{}} WHERE ts>={upper - 10000} ORDER BY ts;",
            "aggregate": "SELECT count(*),min(ts),max(ts),avg(reading) FROM {};",
            "empty": f"SELECT * FROM {{}} WHERE ts>={upper} ORDER BY ts;",
            "trend": f"""SELECT ts/86400,count(*),min(reading),max(reading),avg(reading)
                         FROM {{}} WHERE ts>={upper - 31536000} AND device=7 GROUP BY 1 ORDER BY 1;""",
        }
        for i, (q, tpl) in enumerate(queries.items(), 1):
            guard(args)
            statements = {k: tpl.format(tables[k]) for k in arms}
            trial = sample.query_trial(i, arms, statements, 9)
            if not trial["stable"] or len(set(trial["result_sha256"].values())) != 1:
                raise ValueError(q + " result mismatch")
            trial["sql"] = statements
            trial["plans"] = {}
            trial["metrics"] = {}
            for k, c in arms.items():
                if k != "plain":
                    metrics(c)
                trial["plans"][k] = json.loads(
                    scalar(
                        c,
                        "EXPLAIN (ANALYZE,VERBOSE,BUFFERS,TIMING OFF,FORMAT JSON) " + statements[k],
                    )
                )[0]
                if k != "plain":
                    trial["metrics"][k] = metrics(c)
            out["queries"][q] = trial
            print(utc(), n, q, trial["median_ms"], flush=True)
        if args.stream_all:
            out["stream"] = {}
            for k, c in arms.items():
                item = full_output(args, c, tables[k], n)
                out["stream"][k] = item
                print(utc(), n, "COPY csv", k, item["seconds"], item["bytes"], flush=True)
            if len({v["sha256"] for v in out["stream"].values()}) != 1:
                raise ValueError("Ordered full-width exports differ")
        out["final_pids"] = {k: c.pid for k, c in arms.items()}
        out["ended"] = utc()
        return out


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("stage", choices=["build", "replay"])
    p.add_argument("--plain", required=True)
    p.add_argument("--previous", required=True)
    p.add_argument("--candidate")
    p.add_argument("--data-volume", type=Path, required=True)
    p.add_argument("--reserve-gib", type=int, default=8)
    p.add_argument("--columns", type=int, choices=(16, 105), default=16)
    p.add_argument(
        "--linux-io", action="store_true", help="Local, isolated PostgreSQL with io_method=sync"
    )
    p.add_argument(
        "--stream-all", action="store_true", help="Also receive every row via ordered CSV batches"
    )
    p.add_argument("--jobs", type=int, default=3, choices=range(1, 5))
    p.add_argument("--rows", type=int, nargs="+", default=[1000000])
    p.add_argument("--output", type=Path, required=True)
    args = p.parse_args()
    if (
        args.rows != sorted(set(args.rows))
        or min(args.rows) < BATCH
        or max(args.rows) > 100000000
        or any(n % BATCH for n in args.rows)
        or args.reserve_gib < 1
        or args.plain == args.previous
    ):
        p.error("Use distinct databases and increasing multiples of 100000")
    result = dict(
        started=utc(),
        jobs=args.jobs,
        columns=args.columns,
        phase=args.stage,
        levels=[],
        status="running",
    )
    for n in args.rows:
        guard(args)
        result["levels"].append(build(args, n) if args.stage == "build" else replay(args, n))
        save(args.output, result)
    result.update(ended=utc(), status="complete")
    save(args.output, result)


if __name__ == "__main__":
    main()
