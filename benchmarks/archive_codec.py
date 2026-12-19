#!/usr/bin/env python3
"""Isolate full array recovery from SQL projection, filtering, cache and parallelism."""

import argparse
from contextlib import ExitStack
from pathlib import Path
from statistics import median

from candidate_common import client, metrics, save, scalar, utc
from clickbench import sample
from process_memory import Monitor, snapshot

SETUP = """
CREATE TABLE input AS
SELECT i AS ts,(i%31)::smallint AS device,CASE WHEN i%37<>0 THEN i%1000 END AS reading,
       timestamp '2024-01-01'+i*interval '1 second' AS sample,
       (i%1000/100.0)::numeric(10,2) AS amount,
       (i%53)::real AS speed, (i%257)::float8 AS level,
       i%2=0 AS valid, '读数-'||md5(i::text) AS note,
       int4send(i) AS bytes
FROM generate_series(0,99999) i;
CREATE TABLE readings (LIKE input);
CREATE INDEX ON readings(ts);
CALL sensor_compress.configure_archive('readings','ts',0,1000,'s');
CREATE TABLE batches AS SELECT ts/1000 AS slot,
    array_agg(ROW(t.*)::readings_sc_row ORDER BY ts) AS items FROM input t GROUP BY 1;
CREATE TABLE raw_text AS SELECT convert_to(items::text,'UTF8') AS data FROM batches;
"""
RESTORE = """SELECT sum(cardinality(sensor_compress._archive_decode(
    payload,ARRAY[]::readings_sc_row[]))) FROM readings_sc_blocks;"""
TEXT = {
    "estimate": "SELECT sum(octet_length(convert_to(ARRAY[ROW(t.*)::readings_sc_row]::text,'UTF8'))-1) FROM input t;",
    "encode": "SELECT sum(octet_length(convert_to(items::text,'UTF8'))) FROM batches;",
    "compress": "SELECT sum(octet_length(sensor_compress.compress_bytes(data))) FROM raw_text;",
    "decompress": "SELECT sum(octet_length(sensor_compress.decompress_bytes(payload))) FROM readings_sc_blocks;",
    "restore_array": RESTORE,
}
BINARY = {
    "estimate": "SELECT sum(sensor_compress._binary_size(ROW(t.*)::readings_sc_row)) FROM input t;",
    "encode_and_compress": "SELECT sum(octet_length(sensor_compress._column_encode(items))) FROM batches;",
    "restore_array": RESTORE,
}


def setup(stack, db, version, directory):
    info = sample.install(db, directory, version)
    c = client(stack, db, info)
    c.execute("SET TIME ZONE 'UTC'; SET datestyle='ISO,YMD'; SET extra_float_digits=3;")
    c.execute(SETUP)
    info.pop("module", None)
    return c, {
        "module": info,
        "pid": c.pid,
        "settings": c.execute(
            "SHOW jit; SHOW max_parallel_workers_per_gather; SHOW work_mem; SHOW fsync;"
        )
        .decode()
        .splitlines(),
        "trials": [],
    }


def check(c):
    # Byte-for-byte, one ordered 1000-row array per block.
    invalid = scalar(
        c,
        """SELECT count(*) FROM batches t FULL JOIN readings_sc_blocks b USING(slot)
        WHERE t.items IS NULL OR b.payload IS NULL OR b.row_count<>1000 OR
        array_send(t.items) IS DISTINCT FROM array_send(sensor_compress._archive_decode(
            b.payload,ARRAY[]::readings_sc_row[]));""",
    )
    if invalid != "0":
        raise ValueError("Incorrect block or full array")
    return dict(
        blocks=int(scalar(c, "SELECT count(*) FROM readings_sc_blocks;")),
        source_bytes=int(scalar(c, "SELECT pg_total_relation_size('readings');")),
        stored_bytes=int(scalar(c, "SELECT pg_total_relation_size('readings_sc_blocks');")),
        payload_bytes=int(
            scalar(c, "SELECT sum(pg_column_size(payload)) FROM readings_sc_blocks;")
        ),
    )


def run(args):
    result = dict(started=utc(), rows=100000, width=10, level=9, rounds=args.rounds, arms={})
    with sample.databases(2) as dbs, ExitStack() as stack:
        clients = {}
        for k, db, version, directory in zip(
            ["text", "binary"], dbs, ["1.4", "1.6.1"], [args.legacy_dir, args.candidate_dir]
        ):
            clients[k], result["arms"][k] = setup(stack, db, version, directory)
        for trial in range(args.rounds + 1):
            for k in sample.rotated(clients, trial):
                c = clients[k]
                c.execute(
                    "TRUNCATE readings,readings_sc_blocks; INSERT INTO readings SELECT * FROM input;"
                )
                elapsed, count = c.measure(
                    "SELECT sensor_compress.compress_expired('readings',100000);"
                )
                if int(count) != 100000:
                    raise ValueError("Archive incomplete")
                if trial == 0:
                    result["arms"][k]["sizes"] = check(c)
                values = {"archive_ms": elapsed}
                for name, sql in (TEXT if k == "text" else BINARY).items():
                    ms, out = c.measure(sql)
                    if name == "restore_array" and int(out) != 100000:
                        raise ValueError("Incomplete decode")
                    values[name + "_ms"] = ms
                result["arms"][k]["trials"].append(values)
        for k, c in clients.items():
            arm = result["arms"][k]
            if check(c)["blocks"] != 100:
                raise ValueError("Block count")
            arm["medians_ms"] = {
                key: median(row[key] for row in arm["trials"][1:]) for key in arm["trials"][0]
            }
            arm["idle"] = snapshot([c.pid])[0]
            with Monitor([c.pid], 5) as sampler:
                c.execute(RESTORE)
            arm["private_peak_bytes"] = max(t["processes"][0][0] for t in sampler.samples)
            arm["samples"] = sampler.samples
            arm["final_pid"] = c.pid
        c = clients["binary"]
        c.execute("SET sensor_compress.enable_archive_timing=on;")
        result["phase_ns"] = []
        for _ in range(args.rounds):
            metrics(c)
            for q in BINARY.values():
                c.execute(q)
            result["phase_ns"].append(metrics(c)["timing_ns"])
    result["ended"] = utc()
    save(args.output, result)
    print({k: v["medians_ms"] for k, v in result["arms"].items()})


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--legacy-dir", type=Path, required=True)
    p.add_argument("--candidate-dir", type=Path)
    p.add_argument("--rounds", type=int, default=9)
    p.add_argument("--output", type=Path, required=True)
    args = p.parse_args()
    if args.rounds < 9:
        p.error("At least nine rounds")
    run(args)
