"""Compare 1.8.9 and 2.0.0 on isolated PG18 databases using separate builds."""
import argparse
from contextlib import ExitStack
import csv
import json
from math import ceil
from pathlib import Path
import platform
import secrets
from statistics import median
import subprocess
import sys

from clickbench import sample

ARMS = {
    "previous": "",
    "default": "",
    "project": "project_column=>'project'",
    "plain_keys": "dedup_columns=>'{project,device,seq}',dedup_ranges=>false",
    "dedup": "dedup_columns=>'{project,device,seq}'",
    "latest": "latest_columns=>'{project,device}',latest_tiebreaker=>'seq'",
    "all": "project_column=>'project',dedup_columns=>'{device,seq}',"
           "latest_columns=>'{device}',latest_tiebreaker=>'seq'",
}
ROWS = 100_000
BATCH = 1_000
SINGLES = 100
QUERY = """SELECT DISTINCT ON (project,device) * FROM readings_all
           ORDER BY project,device,ts DESC,seq DESC;"""
FAST = "SELECT * FROM readings_latest ORDER BY project,device;"


def data(first, last):
    return f"""SELECT i%10 AS project, i/10%10 AS device, i/100 AS seq,
        1700000000+i/100 AS ts, (i%7919)::float8/100 AS reading, i%7 AS quality
        FROM generate_series({first},{last}) i"""


def parse_json(row):
    return json.loads(next(csv.reader([row.decode()]))[0])


def timings(values):
    return {"total_ms": round(sum(values), 3), "median_ms": median(values),
            "p95_ms": sorted(values)[ceil(.95*len(values))-1]}


def setup(session, role):
    session.execute(f"""
        DROP SCHEMA IF EXISTS trial CASCADE;
        CREATE SCHEMA trial;
        SET search_path = trial,pg_catalog;
        GRANT USAGE ON SCHEMA trial,sensor_compress TO {role};
        CREATE TABLE readings (project int, device int, seq int, ts int NOT NULL,
            reading float8, quality int, PRIMARY KEY(project,device,seq))
            WITH (autovacuum_enabled=false);
        CREATE INDEX ON readings(ts);
        CALL sensor_compress.configure_archive('readings','ts',0,3600,'s');
        GRANT SELECT,INSERT ON readings TO {role};
        GRANT SELECT ON readings_all TO {role};
    """)


def measure(session, arm, role):
    project = arm in ("project", "all")
    latest = arm in ("latest", "all")
    setup(session, role)
    if ARMS[arm]:
        session.execute(f"CALL sensor_compress.configure_archive_features('readings',{ARMS[arm]});")
    if project:
        session.execute(f"INSERT INTO readings_sc_acl SELECT i,'{role}'::regrole,true FROM generate_series(0,9) i;")
    if latest:
        session.execute(f"GRANT SELECT ON readings_latest TO {role};")
    session.execute(f"SET ROLE {role};")
    # Exclude the first 900 rows from timing to warm each connection.
    session.execute("INSERT INTO readings " + data(0, BATCH-SINGLES-1) + ";")
    single = [session.measure("INSERT INTO readings " + data(i, i) + ";")[0]
              for i in range(BATCH-SINGLES, BATCH)]
    batches = [session.measure("INSERT INTO readings " + data(i, i+BATCH-1) + ";")[0]
               for i in range(BATCH, ROWS, BATCH)]
    session.execute("RESET ROLE;")
    raw = int(session.execute("SELECT pg_total_relation_size('readings');"))
    elapsed, moved = session.measure(f"SELECT sensor_compress.compress_expired('readings',{ROWS});")
    if int(moved) != ROWS:
        raise ValueError("incomplete archive")
    session.execute("VACUUM (FULL, ANALYZE) readings; VACUUM ANALYZE readings_sc_blocks;")
    differences = session.execute(f"""WITH expected AS ({data(0, ROWS-1)})
        SELECT count(*) FROM ((TABLE readings_all EXCEPT ALL TABLE expected)
                   UNION ALL (TABLE expected EXCEPT ALL TABLE readings_all)) delta;""")
    if int(differences):
        raise ValueError("round-trip mismatch")
    storage = parse_json(session.execute("""SELECT json_object_agg(relname,pg_total_relation_size(oid))
        FROM pg_class WHERE relnamespace='trial'::regnamespace AND relkind='r';"""))
    blocks = session.execute("""SELECT md5(string_agg(md5(payload),'' ORDER BY slot,block_id)),
                              sum(octet_length(payload)) FROM readings_sc_blocks;""").decode().strip().split(",")
    if arm == "plain_keys" and int(session.execute("SELECT count(*) FROM readings_sc_keys;")) != ROWS:
        raise ValueError("missing deduplication keys")
    if arm in ("dedup", "all") and session.execute("""
            SELECT count(*)=100 AND bool_and(sc_bucket=0
                AND sc_ranges='{[0,1000)}'::int4multirange) FROM readings_sc_keys;""").strip() != b"t":
        raise ValueError("inexact receipt ranges")
    session.execute(f"SET ROLE {role};")
    expected = session.execute(QUERY)
    oracle = session.execute(f"SELECT * FROM ({data(ROWS-100, ROWS-1)}) e ORDER BY project,device;")
    if expected != oracle or (latest and session.execute(FAST) != expected):
        raise ValueError("latest row mismatch")
    reads = {}
    for label, query in [("history", QUERY)] + ([("latest", FAST)] if latest else []):
        reads[label] = timings([session.measure(query)[0] for _ in range(5)])
    session.execute("RESET ROLE;")
    return dict(single=timings(single), batch=timings(batches), archive_ms=elapsed,
                reads=reads, payload_md5=blocks[0], payload_bytes=int(blocks[1]),
                raw_bytes=raw, tables_bytes=storage)


def paired(rounds, role, baseline_dir):
    """Alternate the two defaults at every statement to control for drift."""
    results = []
    with sample.databases(2) as dbs, ExitStack() as stack:
        sessions = {}
        for db, version in zip(dbs, ("1.8.9", "2.0.0")):
            info = sample.install(db, baseline_dir if version == "1.8.9" else None, version)
            session = sessions[version] = sample.connect(stack, db, info)
            session.execute("SET jit=off; SET max_parallel_workers_per_gather=0; SET client_min_messages=warning;")
            setup(session, role)
            if session.execute("""SELECT relrowsecurity OR relhastriggers
                               FROM pg_class WHERE oid='readings'::regclass;""").strip() != b"f":
                raise ValueError("unexpected changes on the default path")
        for trial in range(rounds):
            measured = {v: {"single": [], "batch": []} for v in sessions}
            for session in sessions.values():
                session.execute(f"RESET ROLE; TRUNCATE readings; SET ROLE {role};")
                session.execute("INSERT INTO readings " + data(0, BATCH-1) + ";")
            first = BATCH
            for kind, size in (("single", 1), ("batch", BATCH)):
                for i in range(60):
                    sql = "INSERT INTO readings " + data(first, first + size - 1) + ";"
                    order = list(sessions)
                    if (trial + i) % 2:
                        order.reverse()
                    for version in order:
                        measured[version][kind].append(sessions[version].measure(sql)[0])
                    first += size
            for session in sessions.values():
                if int(session.execute("SELECT count(*) FROM readings;")) != first:
                    raise ValueError("missing writes")
            results.append(measured)
    return dict(rounds=rounds, batch=BATCH, results=results)


def run(rounds, role, baseline_dir):
    with sample.databases(len(ARMS)) as dbs, ExitStack() as stack:
        sessions = {}
        for arm, db in zip(ARMS, dbs):
            version = "1.8.9" if arm == "previous" else "2.0.0"
            info = sample.install(db, baseline_dir if arm == "previous" else None, version)
            session = sessions[arm] = sample.connect(stack, db, info)
            session.execute("SET jit=off; SET max_parallel_workers_per_gather=0; SET client_min_messages=warning;")
        settings = parse_json(session.execute("""SELECT json_object_agg(name,setting) FROM pg_settings
            WHERE name IN ('server_version','work_mem','shared_buffers','fsync','synchronous_commit');"""))
        results = {arm: [] for arm in ARMS}
        digest = None
        for trial in range(rounds):
            order = list(ARMS)
            start = trial % len(order)
            order = order[start:] + order[:start]
            if trial % 2:
                order.reverse()
            for arm in order:
                row = measure(sessions[arm], arm, role)
                if digest is None:
                    digest = row["payload_md5"]
                if row["payload_md5"] != digest:
                    raise ValueError(f"compressed blocks changed for {arm}")
                results[arm].append(row)
            if results["previous"][-1]["tables_bytes"] != results["default"][-1]["tables_bytes"]:
                raise ValueError("default archive storage changed")
            print(f"verified round {trial+1}/{rounds}", file=sys.stderr)
    return dict(settings=settings, machine=platform.machine(), rows=ROWS, batch=BATCH,
                single_count=SINGLES, rounds=rounds, results=results)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline-dir", type=Path, required=True, help="isolated v1.8.9 build root")
    parser.add_argument("--rounds", type=int, default=14)
    parser.add_argument("--paired", action="store_true", help="alternate old and new defaults for each input")
    args = parser.parse_args()
    if args.rounds < 1:
        parser.error("need at least one round")
    user = "sc_bench_" + secrets.token_hex(6)
    sample.psql("postgres", f"CREATE ROLE {user};")
    try:
        measure_run = paired if args.paired else run
        print(json.dumps(measure_run(args.rounds, user, args.baseline_dir), indent=2))
    finally:
        subprocess.run(["dropuser", "-w", user], check=True)
