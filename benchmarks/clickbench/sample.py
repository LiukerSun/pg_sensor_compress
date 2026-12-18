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


def load(db, archive, previous=False):
    psql(db, r"\i create.sql")
    times, _ = timed(db, r"""BEGIN;
TRUNCATE hits;
\copy hits FROM 'hits.tsv' WITH FREEZE
COMMIT;
VACUUM ANALYZE hits;""")
    info = {"load_ms": round(sum(times), 3)}
    if archive:
        if previous:
            psql(db, r"""\getenv baseline SC_BASELINE_DIR
SET extension_control_path = :'baseline';
CREATE EXTENSION sensor_compress VERSION '1.3';""")
        else:
            psql(db, "CREATE EXTENSION sensor_compress;")
        version = psql(db, "SELECT extversion FROM pg_extension WHERE extname='sensor_compress';")
        if version.strip() != (b"1.3" if previous else b"1.4"):
            raise ValueError("Unexpected extension version")
        info["version"] = version.decode().strip()
        times, count = timed(db, """CALL sensor_compress.configure_archive('hits','eventdate',0,86400);
SELECT sensor_compress.compress_expired('hits',100000);
VACUUM (FULL, ANALYZE) hits;
VACUUM ANALYZE hits_sc_blocks;""")
        if int(count) != ROWS:
            raise ValueError("Archive incomplete")
        info.update(archive_ms=times[1], archive_with_setup_and_vacuum_ms=round(sum(times), 3))
        stats_size = "0" if previous else "sum(pg_column_size(column_stats))"
        fields = psql(db, f"""SELECT count(*), {stats_size},
            pg_total_relation_size('hits_sc_blocks') FROM hits_sc_blocks;""")
        info["blocks"], info["metadata_bytes"], info["block_table_bytes"] = map(int, fields.split(b","))
    info["heap_table_bytes"] = int(psql(db, "SELECT pg_total_relation_size('hits');"))
    return info


def fingerprint(db, table):
    rows = psql(db, f"SELECT md5(record_send(h)) FROM {table} h ORDER BY 1;")
    if len(rows.splitlines()) != ROWS:
        raise ValueError("Row count mismatch")
    return hashlib.sha256(rows).hexdigest()


def profile_decoder(db):
    # Timings are cumulative stages. All probes use the same 1.4 payloads.
    probes = {
        "unpack": "SELECT sum(octet_length(sensor_compress.decompress_bytes(payload))) FROM hits_sc_blocks;",
        "restore": """SELECT sum(cardinality(sensor_compress._archive_decode(
            payload, ARRAY[]::hits_sc_row[]))) FROM hits_sc_blocks;""",
        "scan": "SELECT count(*) FROM hits_all;",
    }
    setup = "LOAD 'sensor_compress'; SET sensor_compress.enable_archive_stats=off;"
    results = {k: [] for k in probes}
    for i in range(10):
        keys = list(probes)
        first = i % len(keys)
        for k in keys[first:] + keys[:first]:
            elapsed, output = timed(db, probes[k], setup)
            if k != "unpack" and int(output) != ROWS:
                raise ValueError("Decoder probe count mismatch")
            if i:
                results[k].append(elapsed[0])
    return results


def run(report, plain, archive, previous=None):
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
    reference = "off"
    if previous:
        reference = "previous"
        report[reference] = load(previous, True, previous=True)
        if fingerprint(previous, "hits_all") != report["row_digest"]:
            raise ValueError("Baseline row multiset mismatch")
        # Preload the actual baseline module before starting each timer.
        module = psql(previous, """SELECT DISTINCT probin FROM pg_proc
            WHERE pronamespace='sensor_compress'::regnamespace AND probin IS NOT NULL;""")
        libraries = list(csv.reader(io.StringIO(module.decode())))
        expected = (Path(ENV["SC_BASELINE_DIR"]) / "extension" / "sensor_compress").as_posix()
        if libraries != [[expected]]:
            raise ValueError("Baseline must use its own absolute module_pathname")
        ENV["SC_BASELINE_MODULE"] = expected
    lines = Path("queries.sql").read_text(encoding="utf-8").splitlines()
    if len(lines) != 43:
        raise ValueError("Expected all 43 queries")
    for i, original in enumerate(lines, 1):
        archived = original.replace(" FROM hits", " FROM hits_all")
        if archived == original:
            raise ValueError(f"Check relation in query {i}")
        configs = {
            "plain": (plain, "", original),
            reference: ((previous, "\\getenv lib SC_BASELINE_MODULE\nLOAD :'lib';", archived)
                        if previous else
                        (archive, "LOAD 'sensor_compress'; SET sensor_compress.enable_archive_stats=off;", archived)),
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
        same = hashes[reference] == hashes["on"]
        q[reference + "_on_equal"] = same
        q["plain_on_equal"] = hashes["plain"] == hashes["on"]
        report["queries"].append(q)
        print(i, q["stats_plan"], same, q["on"], flush=True)
        if q["block_filter"] and not same:
            raise ValueError(f"Pruning changed query output at Q{i}")
        if q["stats_plan"] and not (q["stable"] and same and q["plain_on_equal"]):
            raise ValueError(f"Aggregate result mismatch at Q{i}")
    if [q["id"] for q in report["queries"] if q["stats_plan"]] != [1, 3, 4, 7]:
        raise ValueError("Unexpected fast path coverage")
    if previous:
        report["decoder_ms"] = profile_decoder(archive)


def main():
    prepare()
    if sys.argv[1:] == ["--prepare"]:
        return
    compare = len(sys.argv) == 3 and sys.argv[1] == "--compare"
    if compare:
        ENV["SC_BASELINE_DIR"] = Path(sys.argv[2]).resolve(strict=True).as_posix()
    elif sys.argv[1:]:
        raise SystemExit("Usage: sample.py [--prepare | --compare BASELINE_DIR]")
    report = {"utc_start": datetime.now(timezone.utc).isoformat(), "revision": REV,
              "os": platform.platform(), "rows": ROWS, "input_sha256": HASHES["hits.tsv"],
              "unit": "ms", "queries": []}
    created = []
    try:
        for _ in range(3 if compare else 2):
            db = "sc_clickbench_" + secrets.token_hex(6)
            subprocess.run(["createdb", "-w", "-T", "template0", "-E", "UTF8", db], check=True, env=ENV)
            created.append(db)
        run(report, *created)
        report["utc_end"] = datetime.now(timezone.utc).isoformat()
        Path("comparison.json" if compare else "sample.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    finally:
        for db in created:
            subprocess.run(["dropdb", "-w", db], check=True, env=ENV)


if __name__ == "__main__":
    main()
