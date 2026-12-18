#!/usr/bin/env python3
"""Scale a real ordinary-table archive incrementally on an isolated PG18 server."""
import argparse
from contextlib import ExitStack
import json
from pathlib import Path
import time

from clickbench import sample
from candidate_common import client, describe, digest, metrics, save, scalar, utc

EPOCH = 1_000_000_000
BATCH = 100_000
SCHEMA = """
CREATE TABLE readings(ts integer NOT NULL, device smallint NOT NULL, reading integer);
CREATE INDEX ON readings USING brin(ts) WITH (pages_per_range=32);
"""


def insert(start, stop):
    return f"""INSERT INTO readings
        SELECT {EPOCH}+i/10, (i%10)::smallint,
               CASE WHEN i%97<>0 THEN (i::bigint*181%1000001)::integer END
        FROM generate_series({start},{stop-1}) i;"""


def load_chunk(clients, start, stop):
    # Start each candidate batch with an empty heap. Compression itself uses
    # the public, transactional mover on all rows. Do not time TRUNCATE as
    # part of production archiving or use this pattern with a live writer.
    plain, candidate = clients["plain"], clients["on"]
    sql = insert(start, stop)
    p_ms, _ = plain.measure(sql)
    candidate.execute("BEGIN;")
    c_ms, _ = candidate.measure(sql)
    archive_ms, count = candidate.measure(
        f"SELECT sensor_compress.compress_expired('readings',{stop-start});")
    if int(count) != stop-start or scalar(candidate, "SELECT EXISTS(TABLE readings);") != "f":
        raise ValueError("Partial archive")
    candidate.execute("TRUNCATE readings; COMMIT;")
    return [stop, p_ms, c_ms, archive_ms]


def scenarios(n):
    upper = EPOCH + n // 10
    lower = max(EPOCH, upper - 10000)
    return {
        "window": f"SELECT ts,reading FROM {{}} WHERE ts>={lower} AND ts<{upper} "
                  "AND device=1 ORDER BY ts;",
        "aggregate": "SELECT count(*),min(ts),max(ts),avg(reading) FROM {};",
        "empty": f"SELECT device,reading FROM {{}} WHERE ts>={upper} ORDER BY 1,2;",
    }


def checkpoint(clients, n, rounds):
    plain, candidate = clients["plain"], clients["on"]
    for c in clients.values():
        c.execute("VACUUM ANALYZE readings;")
    candidate.execute("VACUUM ANALYZE readings_sc_blocks;")
    result = {"rows": n, "queries": {}, "digests": {}, "pids": {k: c.pid for k, c in clients.items()}}
    blocks = json.loads(scalar(candidate, """SELECT json_build_array(count(*),sum(row_count),
        min(first_time),max(last_time),min(row_count),max(row_count)) FROM readings_sc_blocks;"""))
    if blocks[1] != n or blocks[2:4] != [EPOCH, EPOCH + (n-1)//10]:
        raise ValueError("Block row count or range mismatch")
    result["blocks_rows_min_max_smallest_largest"] = blocks
    for mode, c in clients.items():
        table = "readings" if mode == "plain" else "readings_all"
        result["digests"][mode] = digest(c, table)
    if result["digests"]["on"]["values"] != result["digests"]["plain"]["values"]:
        raise ValueError("Full scan differs from PostgreSQL")
    result["bytes"] = {
        "plain": int(scalar(plain, "SELECT pg_total_relation_size('readings');")),
        "on": int(scalar(candidate, "SELECT pg_total_relation_size('readings')+"
                         "pg_total_relation_size('readings_sc_blocks');"))}
    for index, (key, sql) in enumerate(scenarios(n).items(), 1):
        statements = {"plain": sql.format("readings"), "on": sql.format("readings_all")}
        trial = sample.query_trial(index, clients, statements, rounds)
        if not trial["stable"] or not trial["plain_on_equal"]:
            raise ValueError("Output mismatch in " + key)
        trial["sql"] = statements
        trial["plans"] = {}
        for mode, c in clients.items():
            if mode == "on":
                metrics(c)
            trial["plans"][mode] = json.loads(scalar(c,
                "EXPLAIN (ANALYZE,VERBOSE,BUFFERS,TIMING OFF,FORMAT JSON) " + statements[mode]))[0]
        trial["metrics"] = metrics(candidate)
        result["queries"][key] = trial
    result["final_pids"] = {k: c.pid for k, c in clients.items()}
    return result


def run(args):
    with sample.databases(2) as (plain, archive), ExitStack() as stack:
        info = sample.install(archive, args.candidate_dir, args.candidate_version)
        clients = {"plain": client(stack, plain), "on": client(stack, archive, info)}
        report = describe(clients["on"], info)
        report.update(rounds=args.rounds, targets=args.rows, levels=[], status="running",
                      batch=BATCH, chunk_fields=["through_row","insert_plain_ms","insert_on_ms","move_ms"])
        for c in clients.values():
            c.execute(SCHEMA)
        clients["on"].execute("CALL sensor_compress.configure_archive('readings','ts',0,1000,'s');")
        start = 0
        save(args.output, report)
        for level in args.rows:
            before = time.monotonic()
            chunks = []
            while start < level:
                end = min(level, start + BATCH)
                chunks.append(load_chunk(clients, start, end))
                start = end
                if len(chunks) == 1 or len(chunks) % 10 == 0 or start == level:
                    print(utc(), "loaded", start, "wall_s", round(time.monotonic()-before, 2), flush=True)
            seconds = time.monotonic() - before
            result = checkpoint(clients, level, args.rounds)
            result.update(load_wall_s=round(seconds, 3), chunks=chunks, finished=utc())
            report["levels"].append(result)
            save(args.output, report)
            print(level, "verified", {k: v["median_ms"] for k, v in result["queries"].items()}, flush=True)
        report.update(status="complete", ended=utc())
        save(args.output, report)


def arguments(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidate-dir", type=Path)
    parser.add_argument("--candidate-version", help="SQL extension version (default: control file)")
    parser.add_argument("--rows", nargs="+", type=int, default=[1000000])
    parser.add_argument("--rounds", type=int, default=9)
    parser.add_argument("--output", type=Path, default=Path("scale.json"))
    args = parser.parse_args(argv)
    if (args.rows != sorted(set(args.rows)) or args.rows[0] < 10 or args.rows[-1] > 100000000
            or any(n % 10 for n in args.rows) or args.rounds < 9):
        parser.error("Increasing multiples of ten through 100000000 and at least nine rounds required")
    return args


if __name__ == "__main__":
    run(arguments())
