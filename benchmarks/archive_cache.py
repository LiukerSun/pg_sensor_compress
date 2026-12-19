#!/usr/bin/env python3
"""Separate cache admission, complete projection reuse, and low hit costs."""

import argparse
import hashlib
import json
from contextlib import ExitStack
from pathlib import Path

from archive_paths import archive, explain
from candidate_common import client, latency, metrics, save, scalar, utc
from clickbench import sample

SCHEMA = """CREATE TABLE readings AS SELECT i AS ts,i%113 AS device,
    (i%57)::bigint AS reading,md5(i::text) AS label
    FROM generate_series(0,199999) i;"""
ARMS = {
    "plain": ("plain", 0, False),
    "v15_off": ("1.5", 0, False),
    "v15_on": ("1.5", 64, False),
    "v16_off": ("1.6", 0, False),
    "v16_on": ("1.6", 64, False),
    "off": ("1.6.1", 0, False),
    "vectors": ("1.6.1", 64, False),
    "on": ("1.6.1", 64, True),
    "partial": ("1.6.1", 4, True),
    "tiny": ("1.6.1", 1, True),
}


def statement(key, name, index):
    table = "readings" if key == "plain" else "readings_all"
    if name == "numeric":
        return f"SELECT sum(reading+device) FROM {table} WHERE ts<100000;"
    if name == "text":
        return f"SELECT sum(length(label)+device) FROM {table} WHERE ts<100000;"
    lo = 100000 * (index % 2)
    return f"SELECT sum(length(label)+device) FROM {table} WHERE ts>={lo} AND ts<{lo + 100000};"


def diagnostic(c, key, sql):
    if key != "plain":
        c.execute("SET sensor_compress.enable_archive_timing=on;")
        metrics(c)
    data = explain(c, sql)
    m = {} if key == "plain" else metrics(c)
    if key != "plain":
        c.execute("SET sensor_compress.enable_archive_timing=off;")
    plan = data["Plan"]
    ns = m.get("timing_ns", {})
    return dict(
        execution_ms=data["Execution Time"],
        buffers={
            name: plan.get(name, 0)
            for name in (
                "Shared Hit Blocks",
                "Shared Read Blocks",
                "Temp Read Blocks",
                "Temp Written Blocks",
            )
        },
        phases=ns,
        outside_timers_ms=data["Execution Time"] - sum(ns.values()) / 1e6,
        comparisons=m.get("comparisons"),
        tuple_hit_rows=m.get("tuple_hit_rows"),
    )


def exercise(sessions, name, rounds):
    samples = {k: [] for k in sessions}
    result = {}
    for key, c in sessions.items():
        if key != "plain":
            c.execute("SELECT sensor_compress.archive_cache_clear();")
    for i in range(rounds + 1):
        answers = set()
        for k in sample.rotated(sessions, i):
            c = sessions[k]
            if k != "plain":
                metrics(c)
            ms, out = c.measure(statement(k, name, i))
            signature = hashlib.sha256(out).hexdigest()
            answers.add(signature)
            m = metrics(c) if k != "plain" else {}
            if m.get("cache_bytes", 0) > ARMS[k][1] * 2**20:
                raise ValueError("Budget exceeded")
            samples[k].append(
                dict(
                    ms=ms,
                    pid=c.pid,
                    sha256=signature,
                    **{
                        v: m.get(v)
                        for v in (
                            "hits",
                            "misses",
                            "evictions",
                            "bypasses",
                            "reused_bytes",
                            "cache_bytes",
                            "tuple_hit_rows",
                            "tuple_build_rows",
                            "entries",
                        )
                    },
                )
            )
        if len(answers) != 1:
            raise ValueError("Cache result mismatch")
    for k, rows in samples.items():
        warm = rows[1:]
        hits = sum(x["hits"] or 0 for x in warm)
        misses = sum(x["misses"] or 0 for x in warm)
        diag = [
            diagnostic(sessions[k], k, statement(k, name, rounds + i + 1)) for i in range(rounds)
        ]
        result[k] = dict(
            first=rows[0],
            trials=warm,
            latency=latency([r["ms"] for r in warm]),
            hit_ratio=hits / (hits + misses) if hits + misses else None,
            diagnostics=diag,
        )
    return result


def executor_probe(c, rounds):
    """A paired, always-true executor predicate keeps input and output identical."""
    base = "SELECT ts,device,label FROM readings_all WHERE ts<100000"
    queries = {"base": base, "filter": base + " AND (device+0)%2<2"}
    c.execute("SELECT sensor_compress.archive_cache_clear();")
    c.execute("SET sensor_compress.enable_archive_timing=on;")
    out = []
    for i in range(rounds + 3):
        row = {}
        for k in sample.rotated(queries, i):
            metrics(c)
            info = json.loads(
                scalar(
                    c, "EXPLAIN (ANALYZE, BUFFERS, SERIALIZE TEXT, FORMAT JSON) " + queries[k] + ";"
                )
            )[0]
            m = metrics(c)
            plan = info["Plan"]
            serial = info["Serialization"]
            if (
                plan["Actual Rows"] != 100000
                or serial["Output Volume"] <= 0
                or (k == "filter" and "%" not in json.dumps(plan))
            ):
                raise ValueError("Missing executor filter or serialization")
            row[k] = dict(
                ms=info["Execution Time"],
                serialize_ms=serial["Time"],
                output_kb=serial["Output Volume"],
                rows=plan["Actual Rows"],
                inside_ns=m["timing_ns"],
                tuple_hits=m["tuple_hit_rows"],
                remainder_ms=info["Execution Time"]
                - serial["Time"]
                - sum(m["timing_ns"].values()) / 1e6,
            )
            if i == rounds + 2:
                row[k]["plan"] = plan
        if row["base"]["output_kb"] != row["filter"]["output_kb"]:
            raise ValueError("Output sizes differ")
        if i >= 3:
            out.append(row)
    c.execute("SET sensor_compress.enable_archive_timing=off;")
    return dict(sql=queries, trials=out)


def run(args):
    data = dict(started=utc(), rounds=args.rounds, arms=ARMS, modules={}, suites={})
    with sample.databases(4) as dbs, ExitStack() as stack:
        sessions = {}
        for version, db, directory in zip(
            ("plain", "1.5", "1.6", "1.6.1"), dbs, (None, args.v15, args.v16, args.candidate_dir)
        ):
            info = None if version == "plain" else sample.install(db, directory, version)
            setup = client(stack, db, info)
            setup.execute(SCHEMA)
            if info:
                data["modules"][version] = info.get("module_sha256")
                if archive(setup, "readings", 200000, 1000) != 200:
                    raise ValueError("Expected 200 equal blocks")
            else:
                setup.execute("VACUUM ANALYZE readings;")
            for k, (v, mb, tuples) in ARMS.items():
                if v == version:
                    c = client(stack, db, info, mb)
                    if v == "1.6.1":
                        c.execute(
                            f"SET sensor_compress.enable_archive_tuple_cache={'on' if tuples else 'off'};"
                        )
                    sessions[k] = c
        for name in ("numeric", "text", "rotating"):
            suite = exercise(sessions, name, args.rounds)
            data["suites"][name] = suite
            print(
                name, {k: round(v["latency"]["median_ms"], 3) for k, v in suite.items()}, flush=True
            )
        data["executor"] = {k: executor_probe(sessions[k], args.rounds) for k in ("off", "on")}
    data["ended"] = utc()
    save(args.output, data)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--v15", type=Path, required=True)
    p.add_argument("--v16", type=Path, required=True)
    p.add_argument("--candidate-dir", type=Path)
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--rounds", type=int, default=9)
    options = p.parse_args()
    if options.rounds < 9:
        p.error("At least nine rounds")
    run(options)
