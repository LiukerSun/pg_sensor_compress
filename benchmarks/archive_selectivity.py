#!/usr/bin/env python3
"""Cross-check late materialization over two layouts of the pinned 100k ClickBench sample."""
import argparse
from contextlib import ExitStack
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
from statistics import median

from archive_paths import counters, explain, nodes, scalar
from clickbench import sample as bench

SWITCH = "sensor_compress.enable_archive_late_materialization"


def process(pid):
    """CPU ms and lifetime peak working set/RSS, only for local test backends."""
    if os.name == "nt":
        import ctypes as c
        from ctypes import wintypes as w

        class Memory(c.Structure):
            _fields_ = [("cb", w.DWORD), ("faults", w.DWORD), ("peak", c.c_size_t),
                        ("other", c.c_size_t * 7)]
        kernel = c.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.restype = w.HANDLE
        handle = w.HANDLE(kernel.OpenProcess(0x1000, False, pid))
        if not handle:
            raise c.WinError(c.get_last_error())
        try:
            memory = Memory(cb=c.sizeof(Memory))
            times = [c.c_uint64() for _ in range(4)]
            if not kernel.K32GetProcessMemoryInfo(handle, c.byref(memory), memory.cb):
                raise c.WinError(c.get_last_error())
            if not kernel.GetProcessTimes(handle, *(c.byref(t) for t in times)):
                raise c.WinError(c.get_last_error())
            return sum(t.value for t in times[2:])/10000, memory.peak
        finally:
            kernel.CloseHandle(handle)
    folder = Path("/proc") / str(pid)
    fields = (folder / "stat").read_text().rsplit(")", 1)[1].split()
    peak = next(int(row.split()[1])*1024 for row in (folder / "status").read_text().splitlines()
                if row.startswith("VmHWM:"))
    return (int(fields[11])+int(fields[12]))*1000/os.sysconf("SC_CLK_TCK"), peak


def digest(conn, source, condition, limit=False, fields="t.*"):
    # Explicit fields prevent a whole-row reference from disabling projection.
    suffix = " ORDER BY EventTime,UserID,WatchID,1 LIMIT 25" if limit else ""
    rows = conn.execute(f"SELECT md5(record_send(ROW({fields}))) FROM {source} t "
                        f"WHERE {condition}{suffix};").splitlines()
    return [len(rows), hashlib.sha256(b"\n".join(sorted(rows))).hexdigest()]


def trial(conns, where, index, args, width=105):
    fields = {1: "eventtime", 3: "eventtime,userid,watchid", 105: "t.*"}[width]
    table = {k: "hits" if k == "plain" else k+"_all" for k in conns}
    table["off"] = table["daily"] if "daily" in conns else table["hourly"]
    results = {}
    for key, conn in conns.items():
        results[key] = dict(multiset=digest(conn, table[key], where, fields=fields),
                            top25=digest(conn, table[key], where, True, fields),
                            ms=[])
        if results[key]["multiset"] != results["plain"]["multiset"] or (
                results[key]["top25"] != results["plain"]["top25"]):
            raise ValueError(f"Result mismatch {key}/{where}")
    for rnd in range(args.rounds+1):
        for key in bench.rotated(conns, rnd+index):
            conn, r = conns[key], results[key]
            sql = f"SELECT {fields} FROM {table[key]} t WHERE {where};"
            if rnd == 1 and args.local_process:
                r["before"] = process(conn.pid)
            plan = explain(conn, sql)
            if plan["Plan"]["Actual Rows"] != r["multiset"][0]:
                raise ValueError("Unexpected row count during timed plan")
            if rnd == 0:
                r["first_execution_ms"] = plan["Execution Time"]
            else:
                r["ms"].append(plan["Execution Time"])
            if rnd == args.rounds:
                if args.local_process:
                    r["after"] = process(conn.pid)
                    r["cpu_ms_per_round"] = (r["after"][0]-r["before"][0])/args.rounds
                r["p50_ms"] = median(r["ms"])
                r["p95_ms"] = sorted(r["ms"])[math.ceil(.95*args.rounds)-1]
                r["plan"] = plan
    for key, conn in conns.items():
        if key == "plain":
            continue
        r = results[key]
        conn.execute("SET sensor_compress.enable_archive_timing=on;")
        counters(conn)
        explain(conn, f"SELECT {fields} FROM {table[key]} t WHERE {where};")
        data = counters(conn)
        conn.execute("SET sensor_compress.enable_archive_timing=off;")
        r["metrics"] = data
        r["totals"] = {k: sum(c[k] for c in data["columns"].values())
                       for k in ("restored", "packed", "raw", "decoded")}
        if key != "off":
            if data["filter_output_rows"] != r["multiset"][0] or data["filter_blocks"] != data["blocks"]:
                raise ValueError(f"Filter bypass {key}/{where}")
            if r["totals"]["restored"] != data["filter_input_rows"]+(width-1)*data["filter_output_rows"]:
                raise ValueError("Unexpected field restoration count")
            if not data["filter_output_rows"] and set(data["columns"]) - {"5"}:
                raise ValueError("Output column requested on empty block")
            # Counters are exact. EXPLAIN averages per-loop rows and rounds them.
            if results["off"]["metrics"]["blocks"] != data["blocks"]:
                raise ValueError("Late materialization changed block pruning")
            for mode, rows in (("off", data["filter_input_rows"]), (key, data["filter_output_rows"])):
                results[mode]["sent_to_executor"] = rows
                results[mode]["removed_by_executor"] = rows-r["multiset"][0]
    return results


def resilience(conn, where, expected):
    conn.execute("SET sensor_compress.enable_archive_cache=on;")
    for _ in range(2):
        if digest(conn, "daily_all", where) != expected:
            raise ValueError("Repeated cache result differs")
    conn.execute("""SET statement_timeout='20ms';
        DO $$ BEGIN
            PERFORM * FROM daily_all WHERE eventtime>='2000-01-01';
            RAISE EXCEPTION 'query finished before cancellation';
        EXCEPTION WHEN query_canceled THEN NULL;
        END $$;
        SET statement_timeout=0;""")
    if digest(conn, "daily_all", where) != expected:
        raise ValueError("Result changed after query cancellation")
    conn.execute("""SET max_parallel_workers_per_gather=4; SET parallel_setup_cost=0;
        SET parallel_tuple_cost=0; SET min_parallel_table_scan_size=0;
        SET sensor_compress.archive_parallel_min_blocks=1;""")
    plan = explain(conn, f"SELECT * FROM daily_all WHERE {where};")
    if digest(conn, "daily_all", where) != expected:
        raise ValueError("Parallel digest differs")
    workers = sum(node.get("Workers Launched", 0) for node in nodes(plan["Plan"]))
    return dict(cache=True, recovered_after_cancel=True, workers=workers, plan=plan)


def run(args, plain, archive):
    bench.prepare()
    bench.load(plain, False)
    bench.load(archive, False)
    info = bench.install(archive, args.candidate_dir, "1.6")
    report = dict(utc_start=datetime.now(timezone.utc).isoformat(), rounds=args.rounds, warmup=1,
                  source=bench.HASHES, version=info["version"], module_sha256=info.get("module_sha256"))
    with ExitStack() as setup:
        conn = bench.connect(setup, archive, info)
        for key in ("daily", "hourly"):
            field, seconds = ("eventdate", 86400) if key == "daily" else ("eventtime", 3600)
            conn.execute(f"""CREATE TABLE {key} AS TABLE hits;
                CALL sensor_compress.configure_archive('{key}','{field}',0,{seconds});""")
            if int(scalar(conn, f"SELECT sensor_compress.compress_expired('{key}',100000);")) != bench.ROWS:
                raise ValueError("Archive incomplete")
            conn.execute(f"VACUUM (FULL, ANALYZE) {key}; VACUUM ANALYZE {key}_sc_blocks;")
            report[key+"_blocks"] = int(scalar(conn, f"SELECT count(*) FROM {key}_sc_blocks;"))
    # Do not include compression in the lifetime peak of a query backend.
    with ExitStack() as stack:
        conns = {"plain": bench.connect(stack, plain)}
        for key in ("off", "daily", "hourly"):
            conns[key] = bench.connect(stack, archive, info, SWITCH, key != "off")
        for c in conns.values():
            c.execute("SET max_parallel_workers_per_gather=0; SET jit=off;")
        report["postgres"] = scalar(conns["plain"], "SELECT version();")
        report["pids"] = {k: c.pid for k, c in conns.items()}
        # Both arms of each comparison scan exactly the same physical data.
        cases = {"zero": "eventtime='2013-07-15 00:00:00.5'",
                 "rare": None,
                 "hour": "eventtime>='2013-07-15 00:00:00' AND eventtime<'2013-07-15 01:00:00'",
                 "half": None, "all": "eventtime>='2000-01-01'"}
        for name, pct in (("rare", .001), ("half", .5)):
            cutoff = scalar(conns["plain"], f"SELECT percentile_disc({pct}) WITHIN GROUP "
                            "(ORDER BY EventTime) FROM hits;")
            cases[name] = f"eventtime<='{cutoff}'"
        report["where"] = cases
        report["narrow"] = {}
        for layout in ("daily", "hourly"):
            report[layout] = {}
            report["narrow"][layout] = {}
            group = {key: conns[key] for key in ("plain", "off", layout)}
            for index, (key, condition) in enumerate(cases.items()):
                r = trial(group, condition, index, args)
                report[layout][key] = r
                report["narrow"][layout][key] = {
                    str(w): trial(group, condition, index, args, w) for w in (1, 3)}
                print(layout, key, r["plain"]["multiset"][0], [x["p50_ms"] for x in r.values()], flush=True)
        report["resilience"] = resilience(conns["daily"], cases["hour"],
                                          report["daily"]["hour"]["plain"]["multiset"])
    report["utc_end"] = datetime.now(timezone.utc).isoformat()
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidate-dir", type=Path)
    parser.add_argument("--rounds", type=int, default=9)
    parser.add_argument("--output", type=Path, default=Path("selectivity.json"))
    parser.add_argument("--local-process", action="store_true",
                        help="Record CPU and peak RSS only on a local Windows/Linux server")
    args = parser.parse_args()
    if args.rounds < 9:
        parser.error("At least nine rounds required")
    with bench.databases(2) as dbs:
        result = run(args, *dbs)
    args.output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf8")
