#!/usr/bin/env python3
"""Private, warm ClickBench sample. Never creates a leaderboard result."""
import csv
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import platform
import re
import secrets
import subprocess
import sys
from datetime import datetime, timezone

REV = "c61045f5e18de818d61dc8a867ac223132a6083e"
DATA = "https://datasets.clickhouse.com/hits_compatible/hits.tsv.gz"
ROWS = 100000
HASHES = {
    "queries.sql": "a7d6673357348ee9680443216b6f26f30d1dce9f313b419d38502417b2c2a219",
    "create.sql": "42d28575fd59fb4ae5d556683323c17937daaae8ff800e9089ddaaf91d1b2be7",
    "hits.tsv": "c9ab927242fa79e6599ed86aa884c0ae8b71b7edc91b338b942b77f46e05ad74",
}
# psql's timer spans submitting the statement through receiving the result.
TIMER = re.compile(rb"^Time: ([\d.]+) ms[^\n]*\n", re.M)
ENV = dict(os.environ, LC_ALL="C", LANG="C", PGCLIENTENCODING="UTF8")


def prepare():
    for name, wanted in HASHES.items():
        path = Path(name)
        if not path.exists():
            if name == "hits.tsv":
                subprocess.run(["curl", "-fsSL", "--retry", "3", "--range", "0-41943039",
                                "--max-filesize", "41943040", "-o", "prefix.gz", DATA], check=True)
                with gzip.open("prefix.gz") as source, path.open("xb") as dest:
                    for _ in range(ROWS):
                        dest.write(source.readline())
            else:
                url = f"https://raw.githubusercontent.com/ClickHouse/ClickBench/{REV}/postgresql/{name}"
                sql = subprocess.check_output(["curl", "-fsSL", "--retry", "3", url])
                path.write_bytes(sql.rstrip() + b"\n")
        if hashlib.sha256(path.read_bytes()).hexdigest() != wanted:
            raise ValueError(f"Unexpected SHA-256 for {path}, check pinned inputs")


def psql(db, sql):
    proc = subprocess.run(["psql", "-Xwqt", "--csv", "-v", "ON_ERROR_STOP=1", "-d", db],
                          input=(sql + "\n").encode(), stdout=subprocess.PIPE, env=ENV)
    proc.check_returncode()
    return proc.stdout.replace(b"\r\n", b"\n")


def timed(db, sql, setup=""):
    out = psql(db, setup + "\n\\timing on\n" + sql)
    times = [float(t) for t in TIMER.findall(out)]
    if not times:
        raise ValueError("Missing psql timing")
    return times, TIMER.sub(b"", out).strip()


def load(db, archive):
    psql(db, r"\i create.sql")
    times, _ = timed(db, r"""BEGIN;
TRUNCATE hits;
\copy hits FROM 'hits.tsv' WITH FREEZE
COMMIT;
VACUUM ANALYZE hits;""")
    info = {"load_ms": round(sum(times), 3)}
    if archive:
        psql(db, "CREATE EXTENSION sensor_compress;")
        version = psql(db, "SELECT extversion FROM pg_extension WHERE extname='sensor_compress';")
        if version.strip() != b"1.4":
            raise ValueError("Install sensor_compress 1.4 first")
        times, count = timed(db, """CALL sensor_compress.configure_archive('hits','eventdate',0,86400);
SELECT sensor_compress.compress_expired('hits',100000);
VACUUM (FULL, ANALYZE) hits;
VACUUM ANALYZE hits_sc_blocks;""")
        if int(count) != ROWS:
            raise ValueError("Archive incomplete")
        info.update(archive_ms=times[1], archive_with_setup_and_vacuum_ms=round(sum(times), 3))
        fields = psql(db, """SELECT count(*), sum(pg_column_size(column_stats)),
            pg_total_relation_size('hits_sc_blocks') FROM hits_sc_blocks;""")
        info["blocks"], info["metadata_bytes"], info["block_table_bytes"] = map(int, fields.split(b","))
    info["heap_table_bytes"] = int(psql(db, "SELECT pg_total_relation_size('hits');"))
    return info


def fingerprint(db, table):
    rows = psql(db, f"SELECT md5(record_send(h)) FROM {table} h ORDER BY 1;")
    if len(rows.splitlines()) != ROWS:
        raise ValueError("Row count mismatch")
    return hashlib.sha256(rows).hexdigest()


def run(report, plain, archive):
    report["postgres"] = psql(plain, "SELECT version();").decode().strip()
    report["settings"] = dict(csv.reader(io.StringIO(psql(plain, """SELECT name,setting
        FROM pg_settings WHERE name IN ('shared_buffers','work_mem','max_parallel_workers_per_gather',
        'jit','block_size','server_encoding','session_preload_libraries','shared_preload_libraries')
        ORDER BY name;""").decode())))
    report["plain"] = load(plain, False)
    report["dates"] = psql(plain, "SELECT min(eventdate),max(eventdate) FROM hits;").decode().strip()
    report["archive"] = load(archive, True)
    report["row_digest"] = fingerprint(plain, "hits")
    if fingerprint(archive, "hits_all") != report["row_digest"]:
        raise ValueError("Full row multiset mismatch")
    lines = Path("queries.sql").read_text(encoding="utf-8").splitlines()
    if len(lines) != 43:
        raise ValueError("Expected all 43 queries")
    for i, original in enumerate(lines, 1):
        archived = original.replace(" FROM hits", " FROM hits_all")
        if archived == original:
            raise ValueError(f"Check relation in query {i}")
        configs = {
            "plain": (plain, "", original),
            "off": (archive, "LOAD 'sensor_compress'; SET sensor_compress.enable_archive_stats=off;", archived),
            "on": (archive, "LOAD 'sensor_compress'; SET sensor_compress.enable_archive_stats=on;", archived),
        }
        # Rotate treatment order per query. No server restart or cache eviction.
        modes = list(configs)
        begin = (i - 1) % len(modes)
        q = {"id": i}
        hashes = {}
        for mode in modes[begin:] + modes[:begin]:
            db, setup, sql = configs[mode]
            times, hashes[mode] = [], []
            for _ in range(3):
                elapsed, result = timed(db, sql, setup)
                if len(elapsed) != 1:
                    raise ValueError(f"Bad query timing at Q{i}")
                times.append(elapsed[0])
                hashes[mode].append(hashlib.sha256(result).digest())
            q[mode] = times
        plan = psql(archive, configs["on"][1] + "\nEXPLAIN (VERBOSE,COSTS OFF) " + archived)
        q["stats_plan"] = b"__sc_partial_" in plan
        q["block_filter"] = any(
            (b"Filter:" in line or b"Index Cond:" in line) and
            any(name in line for name in (b"b.first_time", b"b.last_time", b"b.column_stats"))
            for line in plan.splitlines()
        )
        q["stable"] = all(len(set(seq)) == 1 for seq in hashes.values())
        q["off_on_equal"] = hashes["off"] == hashes["on"]
        q["plain_on_equal"] = hashes["plain"] == hashes["on"]
        report["queries"].append(q)
        print(i, q["stats_plan"], q["off_on_equal"], q["on"], flush=True)
        if q["block_filter"] and not q["off_on_equal"]:
            raise ValueError(f"Pruning changed query output at Q{i}")
        if q["stats_plan"] and not (q["stable"] and q["off_on_equal"] and q["plain_on_equal"]):
            raise ValueError(f"Aggregate result mismatch at Q{i}")
    if [q["id"] for q in report["queries"] if q["stats_plan"]] != [1, 3, 4, 7]:
        raise ValueError("Unexpected fast path coverage")


def main():
    prepare()
    if sys.argv[1:] == ["--prepare"]:
        return
    if sys.argv[1:]:
        raise SystemExit("Usage: sample.py [--prepare]")
    report = {"utc_start": datetime.now(timezone.utc).isoformat(), "revision": REV,
              "os": platform.platform(), "rows": ROWS, "input_sha256": HASHES["hits.tsv"],
              "unit": "ms", "queries": []}
    created = []
    try:
        for _ in range(2):
            db = "sc_clickbench_" + secrets.token_hex(6)
            subprocess.run(["createdb", "-w", "-T", "template0", "-E", "UTF8", db], check=True, env=ENV)
            created.append(db)
        run(report, *created)
        report["utc_end"] = datetime.now(timezone.utc).isoformat()
        Path("sample.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    finally:
        for db in created:
            subprocess.run(["dropdb", "-w", db], check=True, env=ENV)


if __name__ == "__main__":
    main()
