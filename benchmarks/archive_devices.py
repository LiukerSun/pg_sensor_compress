#!/usr/bin/env python3
"""Measure exact device membership, grouping and time-only controls on PostgreSQL 18."""
import argparse
from contextlib import ExitStack
from datetime import datetime, timezone
import json
import math
from pathlib import Path

from archive_paths import counters, explain, nodes, scalar
from clickbench import sample as bench


# Each device identifier is even. Seven is an in-range missing device.
# The sparse case pins the endpoints so min/max cannot identify the holes.
DEVICES = {
    "dense": "2*(i%8)",
    "sparse": "CASE i%8 WHEN 0 THEN 0 WHEN 7 THEN 998 ELSE 2+2*((i/192)%62) END",
    "hotspot": "CASE WHEN i%10<>0 THEN 6 ELSE 2*(i/10%64) END",
}
LAYOUTS = {
    # name: (span in days, maintain device_ids, group within time slot)
    "time_only": (1, False, False),
    "minmax": (1, False, False),
    "on": (1, True, False),
    "grouped": (1, True, True),
    "grouped30": (30, True, True),
}
QUERIES = {
    "last_hour": "SELECT ts,reading FROM {} WHERE device=6 AND ts>=31532400 ORDER BY ts,reading",
    "annual": """SELECT ts/86400,avg(reading) FROM {} WHERE device=6 AND ts>=0
                 AND ts<31536000 GROUP BY 1 ORDER BY 1""",
    "compare": """SELECT device,avg(reading) FROM {} WHERE device IN (2,6,10)
                  AND ts>=28944000 GROUP BY 1 ORDER BY 1""",
    "groups": """SELECT device,ts/2592000,avg(reading) FROM {}
                 GROUP BY 1,2 ORDER BY 1,2""",
    "absent": "SELECT ts FROM {} WHERE device=7 ORDER BY ts",
    "late": "SELECT ts,reading FROM {} WHERE device=6 AND ts<86400 ORDER BY ts,reading",
}


def fixture(conn, name, expr):
    conn.execute(f"""CREATE TABLE {name} AS
        SELECT i/192*86400+(i%192)/8*3600+i%8 AS ts, {expr} AS device,
               (i*13)%4093 AS reading,md5(i::text) AS note
        FROM generate_series(0,70079) i;
        CREATE INDEX ON {name}(device,ts);
        CREATE INDEX ON {name}(ts);""")


def delayed(conn, name):
    conn.execute(f"""INSERT INTO {name} SELECT i,6,-i,'late' FROM generate_series(0,31) i;""")


def build(conn, layout, expr):
    name = "fixture_" + layout
    fixture(conn, name, expr)
    if layout == "plain":
        delayed(conn, name)
        conn.execute(f"VACUUM ANALYZE {name};")
        return {"total_bytes": int(scalar(conn, f"SELECT pg_total_relation_size('{name}');"))}

    span, indexed, grouped = LAYOUTS[layout]
    blocks = name + "_sc_blocks"
    conn.execute(f"CALL sensor_compress.configure_archive('{name}','ts',0,{span*86400},'s');")
    if indexed:
        conn.execute(f"CALL sensor_compress.configure_device_index('{name}','device',{grouped});")
    batches = []
    for count in (70080, 32):
        if batches:
            delayed(conn, name)
        lsn = scalar(conn, "SELECT pg_current_wal_insert_lsn();")
        ms, out = conn.measure(f"SELECT sensor_compress.compress_expired('{name}',100000);")
        wal = int(scalar(conn, f"SELECT pg_wal_lsn_diff(pg_current_wal_insert_lsn(),'{lsn}');"))
        if int(out) != count:
            raise ValueError("Incomplete archive")
        batches.append(dict(rows=count, ms=ms, rows_per_second=1000*count/ms, wal_bytes=wal))
    if layout == "time_only":
        # Disable non-time block summaries without changing the row predicate or the SQL.
        conn.execute(f"UPDATE {blocks} SET column_stats=NULL;")
    conn.execute(f"VACUUM (FULL, ANALYZE) {name}; VACUUM ANALYZE {blocks};")
    result = json.loads(scalar(conn, f"""SELECT json_build_object(
        'total_bytes',pg_total_relation_size('{blocks}')+pg_total_relation_size('{name}'),
        'index_bytes',pg_indexes_size('{blocks}'),
        'device_index_bytes',(SELECT coalesce(sum(pg_relation_size(indexrelid)),0)
            FROM pg_index WHERE indrelid='{blocks}'::regclass
            AND (indpred IS NOT NULL OR 9=ANY(indkey))),
        'blocks',count(*),'rows',sum(row_count),'payload_bytes',sum(pg_column_size(payload)),
        'mean_rows',avg(row_count)) FROM {blocks};"""))
    # Compute true membership independently, including duplicates from the late batch.
    truth = json.loads(scalar(conn, f"""WITH checked AS MATERIALIZED (
        SELECT block_id,ARRAY(SELECT DISTINCT r.device::bigint FROM unnest(
          sensor_compress._archive_decode(payload,ARRAY[]::{name}_sc_row[])) r
          WHERE r.device IS NOT NULL ORDER BY 1) AS actual,
          {'device_ids' if indexed else 'NULL::bigint[]'} AS stored FROM {blocks})
        SELECT json_build_object('target_blocks',count(*) FILTER(WHERE 6=ANY(actual)),
          'wrong_sets',count(*) FILTER(WHERE actual IS DISTINCT FROM stored),
          'cardinalities',json_agg(cardinality(actual) ORDER BY block_id),
          'set_bytes',sum(pg_column_size(stored))) FROM checked;"""))
    if not indexed:
        del truth["wrong_sets"]
    elif truth["wrong_sets"]:
        raise ValueError("Stored device set differs from decoded membership")
    result.update(truth, batches=batches)
    return result


def verify(conn, sql, layout, truth):
    if layout != "plain":
        counters(conn)
    plan = explain(conn, sql)["Plan"]
    result = {k: plan[k] for k in ("Shared Hit Blocks", "Shared Read Blocks", "Actual Rows")}
    result["indexes"] = [p["Index Name"] for p in nodes(plan) if "Index Name" in p]
    if layout != "plain":
        m = counters(conn)
        result.update({key: sum(c[key] for c in m["columns"].values())
                       for key in ("packed", "raw", "restored")})
        visited = m["blocks"]
        result.update(visited=visited, skipped_fraction=1-visited/truth["blocks"],
                      candidates=m["filter_output_rows"], input_rows=m["filter_input_rows"])
    return result


def run(args, plain, archive, expr):
    info = bench.install(archive, args.candidate_dir, "1.6")
    with ExitStack() as stack:
        conns = {"plain": bench.connect(stack, plain)}
        conns.update({k: bench.connect(stack, archive, info) for k in LAYOUTS})
        for conn in conns.values():
            conn.execute("SET max_parallel_workers_per_gather=0; SET jit=off;")
        tables = {k: build(conn, k, expr) for k, conn in conns.items()}
        queries = {}
        for index, (key, query) in enumerate(QUERIES.items(), 1):
            sql = {k: query.format("fixture_" + k + ("" if k == "plain" else "_all")) + ";"
                   for k in conns}
            q = bench.query_trial(index, conns, sql, args.rounds)
            if not q["stable"] or len(set(q["result_sha256"].values())) != 1:
                raise ValueError(f"Result mismatch at {key}")
            q["sql"] = query
            q["p95_ms"] = {k: sorted(q[k])[math.ceil(.95*args.rounds)-1] for k in conns}
            q["plans"] = {k: verify(conn, sql[k], k, tables[k]) for k, conn in conns.items()}
            if key in ("annual", "absent"):
                for k, layout in LAYOUTS.items():
                    plan = q["plans"][k]
                    hits = tables[k]["target_blocks"] if key == "annual" else 0
                    visited = plan["visited"]
                    if visited < hits or (layout[1] and visited != hits):
                        raise ValueError(f"Unexpected device pruning {key}/{k}: {visited} vs {hits}")
                    plan["false_positives"] = visited - hits
                    plan["false_fraction_visited"] = (visited-hits)/visited if visited else None
            queries[key] = q
            print(key, q["median_ms"], flush=True)
        return dict(tables=tables, queries=queries, pids={k: c.pid for k, c in conns.items()},
                    version=info["version"], module_sha256=info.get("module_sha256"),
                    postgres=scalar(conns["plain"], "SELECT version();"))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidate-dir", type=Path)
    parser.add_argument("--rounds", type=int, default=9)
    parser.add_argument("--output", type=Path, default=Path("devices.json"))
    args = parser.parse_args()
    if args.rounds < 9:
        parser.error("At least nine rounds required")
    report = dict(utc_start=datetime.now(timezone.utc).isoformat(), rounds=args.rounds, warmup=1)
    for distribution, expr in DEVICES.items():
        with bench.databases(2) as dbs:
            report[distribution] = run(args, *dbs, expr)
    report["utc_end"] = datetime.now(timezone.utc).isoformat()
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf8")
