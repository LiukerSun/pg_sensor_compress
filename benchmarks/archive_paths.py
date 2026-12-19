#!/usr/bin/env python3
"""Projection, cache and parallel evidence for relational archives on PG18."""
import argparse
from contextlib import ExitStack
import csv
import hashlib
import io
import json
import os
from pathlib import Path
from statistics import median

from clickbench import sample as bench


def scalar(conn, sql):
    row, = csv.reader(io.StringIO(conn.execute(sql).decode()))
    value, = row
    return value


def counters(conn):
    return json.loads(scalar(conn, "SELECT sensor_compress.archive_metrics(true);"))


def explain(conn, sql):
    return json.loads(scalar(conn, "EXPLAIN (ANALYZE, VERBOSE, BUFFERS, TIMING OFF, FORMAT JSON) " + sql))[0]


def nodes(plan):
    yield plan
    for child in plan.get("Plans", []):
        yield from nodes(child)


def io_pages(conn, name):
    conn.execute("SELECT pg_stat_force_next_flush(); SELECT pg_stat_clear_snapshot();")
    return json.loads(scalar(conn, f"""SELECT json_build_array(toast_blks_read,toast_blks_hit,
        tidx_blks_read,tidx_blks_hit) FROM pg_statio_user_tables WHERE relname='{name}_sc_blocks';"""))


def archive(conn, name, rows, span):
    conn.execute(f"CALL sensor_compress.configure_archive('{name}','ts',0,{span},'s');")
    moved = 0
    while moved < rows:
        batch = int(scalar(conn, f"SELECT sensor_compress.compress_expired('{name}', 100000);"))
        if not batch:
            raise ValueError("Incomplete archive")
        moved += batch
    conn.execute(f"VACUUM (FULL, ANALYZE) {name}; VACUUM ANALYZE {name}_sc_blocks;")
    return int(scalar(conn, f"SELECT count(*) FROM {name}_sc_blocks;"))


def backend_io(c):
    """Linux storage reads charged to this backend, including filesystem readahead."""
    raw = Path(f"/proc/{c.pid}/io").read_text()
    return {k: int(v) for line in raw.splitlines() for k, v in [line.split(": ")]
            if k in ("read_bytes", "rchar", "syscr")}


def evict_files(conn, oid):
    # Only the freshly created test relation, on the same Linux host.
    # Never drop host caches. PostgreSQL already evicted the corresponding buffers.
    if scalar(conn, "SHOW io_method;") != "sync":
        raise ValueError("Use a disposable local PG18 instance with io_method=sync")
    data = Path(scalar(conn, "SHOW data_directory;")).resolve(strict=True)
    if Path(f"/proc/{conn.pid}/cwd").resolve(strict=True) != data:
        raise ValueError("Storage tracing requires a local backend")
    rel = scalar(conn, f"SELECT pg_relation_filepath({int(oid)}::regclass);")
    path = (data / rel).resolve(strict=True)
    if (not path.is_relative_to(data / 'base') or not path.name.isdigit() or
            path.stat().st_uid != os.geteuid() or Path(str(path)+".1").exists()):
        raise ValueError("Expected a single local test TOAST fork in pg_default")
    with path.open("rb") as f:
        os.fsync(f.fileno())
        os.posix_fadvise(f.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
    return path.stat().st_size


def traced_plan(c, sql, physical):
    if not physical:
        return explain(c, sql), None
    before = backend_io(c)
    plan = explain(c, sql)
    after = backend_io(c)
    return plan, {k: after[k]-before[k] for k in before}


def projection(conn, large, evict, physical=False):
    name = "wide" if large else "small"
    # Only columns 4..105 change. Force out-of-line payloads in both cases.
    fields = ",".join(f"md5((i*103+{k})::text)" +
                      ("||md5((i*107+%d)::text)" % k if large else "") +
                      f" AS x{k}" for k in range(102))
    conn.execute(f"""CREATE TABLE {name} AS SELECT i AS ts,i%13 AS device,i-1 AS reading,
        {fields} FROM generate_series(0,2047) i;""")
    # Measure column pruning alone. Row filtering would change the
    # expected per-column restore count even with identical I/O.
    conn.execute("SET sensor_compress.enable_archive_late_materialization=off;")
    query = f"SELECT device FROM {name} WHERE reading>0 ORDER BY ts;"
    expected = conn.execute(query)
    blocks = archive(conn, name, 2048, 256)
    result = {"blocks": blocks, "payload_bytes": int(scalar(conn,
              f"SELECT sum(octet_length(payload)) FROM {name}_sc_blocks;"))}
    for mode, sql in (("three", query.replace(name, name + "_all")),
                      ("all", f"SELECT * FROM {name}_all WHERE reading>0 ORDER BY ts;")):
        if evict:
            # Only the disposable fixture's TOAST heap. Never evict the whole instance.
            relation = scalar(conn, f"SELECT reltoastrelid FROM pg_class "
                                   f"WHERE oid='{name}_sc_blocks'::regclass;")
            result[mode + "_evicted"] = json.loads(scalar(conn,
                f"SELECT row_to_json(t) FROM pg_buffercache_evict_relation({int(relation)}::regclass) t;"))
            if physical:
                result[mode + "_toast_fork_bytes"] = evict_files(conn, relation)
        counters(conn)
        before = io_pages(conn, name)
        plan, first_io = traced_plan(conn, sql, physical)
        after = io_pages(conn, name)
        data = counters(conn)
        columns = data["columns"]
        width = 3 if mode == "three" else 105
        if (data["external"] != blocks or len(columns) != width or
                set(columns) != {str(i + 1) for i in range(width)} or
                any(c["requests"] != blocks or c["decoded"] != blocks or c["restored"] != 2048
                    for c in columns.values())):
            raise ValueError(f"Unexpected physical access or decode counters for {name}/{mode}")
        if mode == "three" and (not expected or conn.execute(sql) != expected):
            raise ValueError("Projected output differs")
        before_repeat = io_pages(conn, name)
        counters(conn)
        repeat, repeat_io = traced_plan(conn, sql, physical)
        after_repeat = io_pages(conn, name)
        repeated = counters(conn)
        if repeated["columns"] != columns:
            raise ValueError("Unexpected projection counters on repeated access")
        result[mode] = {"first_io": first_io, "repeat_io": repeat_io, "plan": plan, "metrics": data, "repeat": repeat,
                        "repeat_metrics": repeated,
                        "repeat_toast_read_hit_index_read_hit": [
                            b - a for a, b in zip(before_repeat, after_repeat)],
                        "toast_read_hit_index_read_hit": [b - a for a, b in zip(before, after)],
                        "requested_bytes": sum(c["packed"] for c in columns.values())}
    if physical and not (0 < result["three"]["first_io"]["read_bytes"] <
                         result["all"]["first_io"]["read_bytes"]):
        raise ValueError("Physical reads unverified on this host")
    result["per_block"] = []
    for start in range(0, 2048, 256):
        counters(conn)
        conn.execute(f"SELECT device FROM {name}_all WHERE reading>0 AND ts>={start} "
                     f"AND ts<{start+256} ORDER BY ts;")
        data = counters(conn)
        if data["blocks"] != 1 or set(data["columns"]) != {"1", "2", "3"}:
            raise ValueError("Range did not select exactly one block")
        result["per_block"].append(data)
    conn.execute("RESET sensor_compress.enable_archive_late_materialization;")
    return result


def measured(conn, sql):
    ms, rows = conn.measure(sql)
    return ms, hashlib.sha256(rows).hexdigest()


def compare(sessions, sql, expected, rounds):
    result = {k: {"pid": c.pid, "ms": []} for k, c in sessions.items()}
    for i in range(rounds + 1):
        for k in bench.rotated(sessions, i):
            c = sessions[k]
            counters(c)
            ms, digest = measured(c, sql)
            if digest != expected:
                raise ValueError(f"Result changed on {k}")
            metrics = counters(c)
            if i == 0:
                result[k].update(first_ms=ms, first=metrics)
            else:
                result[k]["ms"].append(ms)
                if i == rounds:
                    result[k]["last"] = metrics
    for key, c in sessions.items():
        result[key].update(final_pid=c.pid, median_ms=median(result[key]["ms"]), plan=explain(c, sql))
    return result


def run(args):
    with bench.databases(1) as (db,), ExitStack() as stack:
        info = bench.install(db, args.candidate_dir, args.candidate_version)

        def connect(workers=0, cache=False):
            c = bench.connect(stack, db, info, "sensor_compress.enable_archive_cache", cache)
            c.execute(f"SET max_parallel_workers_per_gather={workers}; SET jit=off; "
                      "SET sensor_compress.archive_cache_kb='64MB';")
            return c

        base = connect()
        if args.evict_toast:
            base.execute("CREATE EXTENSION pg_buffercache;")
        base.execute("SET sensor_compress.enable_archive_timing=on;")
        report = {"module": info, "postgres": scalar(base, "SELECT version();"),
                  "rounds": args.rounds, "small": projection(base, False, args.evict_toast, args.physical_io),
                  "wide": projection(base, True, args.evict_toast, args.physical_io)}
        if report["small"]["three"]["requested_bytes"] != report["wide"]["three"]["requested_bytes"]:
            raise ValueError("Payload requests grew with unreferenced columns")
        base.execute("""CREATE TABLE readings AS SELECT i AS ts, i%113 AS device,
                     (i%57)::bigint AS reading,md5(i::text) AS label
                     FROM generate_series(0,399999) i;""")
        queries = [
            "SELECT device,sum(reading) FROM readings WHERE length(label)>8 GROUP BY device ORDER BY device;",
            "SELECT ts,label FROM readings WHERE reading>10 ORDER BY ts DESC LIMIT 11;",
            "SELECT DISTINCT device FROM readings ORDER BY device;",
            "SELECT device,reading FROM readings WHERE ts>=151000 AND ts<152000 ORDER BY ts;",
            "SELECT device FROM readings WHERE ts<0 ORDER BY ts;",
            "SELECT count(*),max(ts),avg(reading) FROM readings;",
        ]
        digests = [measured(base, q)[1] for q in queries]
        queries = [q.replace("FROM readings", "FROM readings_all") for q in queries]
        counters(base)
        report.update(sql=queries, hashes=digests, blocks=archive(base, "readings", 400000, 1000))
        report["archive_with_verification"] = counters(base)
        base.execute("SET sensor_compress.enable_archive_timing=off;")
        by_worker = {str(n): connect(n) for n in (0, 1, 2, 4)}
        for c in by_worker.values():
            if [measured(c, q)[1] for q in queries] != digests:
                raise ValueError("Parallel validation failed")
        parallel = compare(by_worker, queries[0], digests[0], args.rounds)
        for arm in parallel.values():
            plan = list(nodes(arm["plan"]["Plan"]))
            workers = next((n for n in plan if "Workers Planned" in n), {})
            func, = [n for n in plan if n.get("Function Name") == "_archive_rows"]
            if func["Actual Loops"] != report["blocks"]:
                raise ValueError("Incomplete block scan")
            distribution = {str(w["Worker Number"]): w["Actual Loops"] for w in func.get("Workers", [])}
            distribution["leader"] = func["Actual Loops"] - sum(distribution.values())
            arm.update(planned=workers.get("Workers Planned", 0),
                       launched=workers.get("Workers Launched", 0), distribution=distribution)
        report["parallel"] = parallel
        by_cache = {"off": connect(), "on": connect(cache=True)}
        # The cache working set is smaller than 64 MiB for this two-column window.
        window = "SELECT sum(reading+device) FROM readings_all WHERE ts<100000;"
        digest = measured(base, window)[1]
        report["cache_sql"] = window
        report["cache"] = compare(by_cache, window, digest, args.rounds)
        if not report["cache"]["on"]["last"]["hits"] or counters(connect(cache=True))["entries"]:
            raise ValueError("Expected reuse only inside the measured session")
        for c in by_cache.values():
            c.execute("SELECT sensor_compress.archive_cache_clear();")
        text_window = "SELECT sum(length(label)+device) FROM readings_all WHERE ts<100000;"
        report["cache_text_sql"] = text_window
        report["cache_text"] = compare(by_cache, text_window, measured(base, text_window)[1], args.rounds)
        return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidate-dir", type=Path)
    parser.add_argument("--candidate-version", help="SQL version, default from installed control")
    parser.add_argument("--physical-io", action="store_true",
                        help="On an isolated local Linux instance with io_method=sync only")
    parser.add_argument("--rounds", type=int, default=9)
    parser.add_argument("--evict-toast", action="store_true",
                        help="PG18 superuser on an isolated instance only, evict fixture TOAST buffers")
    parser.add_argument("--output", type=Path, default=Path("paths.json"))
    args = parser.parse_args()
    if args.physical_io:
        args.evict_toast = True
    if args.rounds < 9:
        parser.error("At least nine rounds required")
    args.output.write_text(json.dumps(run(args), indent=2) + "\n", encoding="utf8")
