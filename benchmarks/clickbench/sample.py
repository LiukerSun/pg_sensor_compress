#!/usr/bin/env python3
"""Local PostgreSQL comparisons on pinned ClickBench data. No leaderboard submission."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
import csv
import gzip
import hashlib
import io
from itertools import islice
import json
import os
from pathlib import Path
import platform
import re
import secrets
import subprocess
import sys
from statistics import median
from datetime import datetime, timezone

REV = "c61045f5e18de818d61dc8a867ac223132a6083e"
DATA = "https://datasets.clickhouse.com/hits_compatible/hits.tsv.gz"
PREFIX_BYTES = 40 * 1024 * 1024
ROWS = 100000
HASHES = {
    "queries.sql": "a7d6673357348ee9680443216b6f26f30d1dce9f313b419d38502417b2c2a219",
    "create.sql": "42d28575fd59fb4ae5d556683323c17937daaae8ff800e9089ddaaf91d1b2be7",
    "hits.tsv": "c9ab927242fa79e6599ed86aa884c0ae8b71b7edc91b338b942b77f46e05ad74",
}
# psql's timer spans submitting the statement through receiving the result.
TIMER = re.compile(rb"^Time: ([\d.]+) ms[^\n]*\n", re.M)
ENV = dict(os.environ, LC_ALL="C", LANG="C", PGCLIENTENCODING="UTF8")


def version_tuple(version):
    """Compare numeric extension versions, including pre-1.6 two-part versions."""
    return tuple(map(int, version.split(".")))


def fetch_hits():
    # Some proxies ignore Range and advertise the entire 16 GB object.
    # Close the pipe after 40 MiB even when the server returns HTTP 200.
    cmd = ["curl", "-fsL", "--retry", "3", "--range", f"0-{PREFIX_BYTES - 1}", DATA]
    with subprocess.Popen(cmd, stdout=subprocess.PIPE) as curl:
        with curl.stdout:
            prefix = curl.stdout.read(PREFIX_BYTES)
    if curl.returncode and len(prefix) < PREFIX_BYTES:
        raise subprocess.CalledProcessError(curl.returncode, cmd)
    with gzip.GzipFile(fileobj=io.BytesIO(prefix)) as source:
        return b"".join(islice(source, ROWS))


def prepare():
    for name, wanted in HASHES.items():
        path = Path(name)
        existing = path.exists()
        if existing:
            data = path.read_bytes()
        elif name == "hits.tsv":
            data = fetch_hits()
        else:
            url = f"https://raw.githubusercontent.com/ClickHouse/ClickBench/{REV}/postgresql/{name}"
            data = subprocess.check_output(["curl", "-fsSL", "--retry", "3", url]).rstrip() + b"\n"
        if hashlib.sha256(data).hexdigest() != wanted:
            raise ValueError(f"Unexpected SHA-256 for {path}, check pinned inputs")
        if not existing:
            with path.open("xb") as dest:
                dest.write(data)


PSQL = ["psql", "-Xwqt", "--csv", "-v", "ON_ERROR_STOP=1", "-d"]
STATS = "sensor_compress.enable_archive_stats"
WIDTHS = (1, 3, 10, 105)
SCAN_QUERIES = (5, 6, 11, 13, 17, 18, 19, 21, 22, 23, 24, 25, 31, 33, 34, 35)
INTEGER_FILTER_QUERIES = (2, 8, 39, 41)
TEXT_EXPRESSION_QUERIES = (28, 29)
# Leading group columns for an ordered replay without HAVING or LIMIT.
GROUP_KEYS = {9: 1, 10: 1, 11: 1, 12: 2, 13: 1, 14: 1, 15: 2, 16: 1,
              17: 2, 18: 2, 19: 3, 28: 1, 29: 1, 34: 1, 35: 2}


def psql(db, sql):
    return subprocess.check_output(PSQL + [db], input=(sql + "\n").encode(),
                                   env=ENV).replace(b"\r\n", b"\n")


def timed(db, sql):
    out = psql(db, "\\timing on\n" + sql)
    times = [float(t) for t in TIMER.findall(out)]
    if not times:
        raise ValueError("Missing psql timing")
    return times, TIMER.sub(b"", out).strip()


@contextmanager
def databases(count):
    with ExitStack() as stack:
        created = []
        for _ in range(count):
            name = "sc_clickbench_" + secrets.token_hex(6)
            subprocess.run(["createdb", "-w", "-T", "template0", "-E", "UTF8", name],
                           check=True, env=ENV)
            stack.callback(subprocess.run, ["dropdb", "-w", name], check=True, env=ENV)
            created.append(name)
        yield created


class Session:
    """One psql process per arm. Check the backend after every request outside the timer."""

    def __init__(self, db):
        self.proc = subprocess.Popen(PSQL + [db], stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=ENV)
        self.pid = None
        self.marker = ("sc_" + secrets.token_hex(16) + "_").encode()

    def execute(self, sql):
        check = b"SELECT '" + self.marker + b"' || pg_backend_pid();\n"
        self.proc.stdin.write(sql.encode() + b"\n" + check)
        self.proc.stdin.flush()
        chunks = []
        while True:
            line = self.proc.stdout.readline().replace(b"\r\n", b"\n")
            if not line:
                raise RuntimeError("psql ended before backend confirmation")
            if line.startswith(self.marker):
                pid = int(line[len(self.marker):])
                if self.pid is not None and self.pid != pid:
                    raise RuntimeError("PostgreSQL backend changed during measurement")
                self.pid = pid
                return b"".join(chunks)
            chunks.append(line)

    def measure(self, sql):
        output = self.execute("\\timing on\n" + sql + "\n\\timing off")
        times = TIMER.findall(output)
        if len(times) != 1:
            raise ValueError("Expected a single timed statement")
        return float(times[0]), TIMER.sub(b"", output)

    def close(self):
        with self.proc:
            self.proc.communicate()


def literal(value):
    return "'" + value.replace("'", "''") + "'"


def install(db, directory, expected):
    setup = ""
    if directory:
        root = Path(directory).resolve(strict=True)
        if not (root / "extension" / "sensor_compress.control").is_file():
            raise ValueError("Expected BASE/extension/sensor_compress.control")
        setup = f"SET extension_control_path = {literal(root.as_posix())};\n"
    version = " VERSION " + literal(expected) if expected else ""
    psql(db, setup + f"CREATE EXTENSION sensor_compress{version};")
    actual = psql(db, "SELECT extversion FROM pg_extension WHERE extname='sensor_compress';").decode().strip()
    if not actual or (expected and actual != expected):
        raise ValueError(f"Unexpected extension version: {actual}")
    output = psql(db, """SELECT DISTINCT probin FROM pg_proc
        WHERE pronamespace='sensor_compress'::regnamespace AND probin IS NOT NULL;""")
    libraries = list(csv.reader(io.StringIO(output.decode())))
    if len(libraries) != 1 or len(libraries[0]) != 1:
        raise ValueError("Expected exactly one sensor_compress module")
    module = libraries[0][0]
    info = {"version": actual, "module": module}
    if directory:
        target = root / "extension" / "sensor_compress"
        if module != target.as_posix():
            raise ValueError("Isolated builds must use their own absolute module_pathname")
        files = [target.with_suffix(s) for s in (".so", ".dll", ".dylib")]
        binaries = [path for path in files if path.is_file()]
        if len(binaries) != 1:
            raise ValueError("Expected one module file in the isolated build directory")
        info["module_sha256"] = hashlib.sha256(binaries[0].read_bytes()).hexdigest()
    return info


def connect(stack, db, info=None, switch=None, enabled=True):
    session = Session(db)
    stack.callback(session.close)
    session.execute("SET TIME ZONE 'UTC';")
    if info is None:
        if session.execute("SELECT 1 FROM pg_extension WHERE extname='sensor_compress';"):
            raise ValueError("Plain PG must not have sensor_compress installed")
    else:
        session.execute(f"LOAD {literal(info['module'])};")
        if switch:
            if not re.fullmatch(r"sensor_compress\.[a-z][a-z0-9_]*", switch):
                raise ValueError("Expected an extension boolean setting")
            kind = session.execute(f"SELECT vartype FROM pg_settings WHERE name={literal(switch)};")
            if kind.strip() != b"bool":
                raise ValueError(f"Missing registered boolean setting: {switch}")
            state = "on" if enabled else "off"
            if session.execute(f"SET {switch}={state}; SHOW {switch};").strip().decode() != state:
                raise ValueError(f"Cannot set {switch}")
    return session


def load(db, archive, directory=None, version=None, *, on_demand=False):
    psql(db, r"\i create.sql")
    times, _ = timed(db, r"""BEGIN;
TRUNCATE hits;
\copy hits FROM 'hits.tsv' WITH FREEZE
COMMIT;
VACUUM ANALYZE hits;""")
    info = {"load_ms": round(sum(times), 3)}
    if archive:
        info.update(install(db, directory, version))
        policy = ",NULL,on_demand_stats=>true" if on_demand else ""
        times, count = timed(db, f"""CALL sensor_compress.configure_archive('hits','eventdate',0,86400{policy});
SELECT sensor_compress.compress_expired('hits',100000);
VACUUM (FULL, ANALYZE) hits;
VACUUM ANALYZE hits_sc_blocks;""")
        if int(count) != ROWS:
            raise ValueError("Archive incomplete")
        info.update(archive_ms=times[1], archive_with_setup_and_vacuum_ms=round(sum(times), 3))
        stats = psql(db, """SELECT 1 FROM pg_attribute WHERE attrelid='hits_sc_blocks'::regclass
                            AND attname='column_stats' AND NOT attisdropped;""")
        size = "coalesce(sum(pg_column_size(column_stats)),0)" if stats else "0"
        fields = psql(db, f"""SELECT count(*), {size},
            pg_total_relation_size('hits_sc_blocks') FROM hits_sc_blocks;""")
        info["blocks"], info["metadata_bytes"], info["block_table_bytes"] = map(int, fields.split(b","))
    info["heap_table_bytes"] = int(psql(db, "SELECT pg_total_relation_size('hits');"))
    info["total_bytes"] = info["heap_table_bytes"] + info.get("block_table_bytes", 0)
    return info


def block_digest(db):
    # Ignore block IDs and JSON statistics. Require identical time ranges,
    # row counts and compressed bytes, including the ordering inside blocks.
    layout = psql(db, """SELECT slot,first_time,last_time,row_count,md5(payload)
                         FROM hits_sc_blocks ORDER BY 1,2,3,4,5;""")
    return hashlib.sha256(layout).hexdigest()


def aggregate_memory(report, db, mode, info, lines):
    """Replay ClickBench Q3/Q4 outside the timing loop on a dedicated Linux cluster."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from process_memory import Monitor, snapshot

    with ExitStack() as stack:
        clients = [connect(stack, db, info, STATS) for _ in range(4)]
        for client in clients:
            client.execute("SET max_parallel_workers_per_gather=0;")
        pids = [c.pid for c in clients]
        status = Path(f"/proc/{pids[0]}/status").read_text()
        parent = int(next(line.split()[1] for line in status.splitlines() if line.startswith("PPid:")))
        processes = clients[0].execute("SELECT pid,backend_type FROM pg_stat_activity ORDER BY pid;")
        roles = {int(pid): role for pid, role in csv.reader(io.StringIO(processes.decode()))}
        if {pid for pid, role in roles.items() if role == "client backend"} != set(pids):
            raise ValueError("Memory sampling requires an isolated local PostgreSQL instance")
        pids.extend(pid for pid in roles if pid not in pids)
        pids.append(parent)
        baseline = snapshot(pids)

        def replay(client):
            for _ in range(report["rounds"]):
                for index in (2, 3):
                    sql = lines[index].replace(" FROM hits", " FROM hits_all")
                    digest = hashlib.sha256(client.execute(sql)).hexdigest()
                    if digest != report["queries"][index]["result_sha256"]["plain"]:
                        raise ValueError(f"Concurrent {mode} Q{index + 1} mismatch")

        with ThreadPoolExecutor(max_workers=len(clients)) as pool, Monitor(pids, 2) as monitor:
            list(pool.map(replay, clients))
        return {"clients": len(clients), "queries": [3, 4], "rounds": report["rounds"],
                "pids": pids, "baseline": baseline, "samples": monitor.samples}


def fingerprint(db, table):
    rows = psql(db, f"SELECT md5(record_send(h)) FROM {table} h ORDER BY 1;")
    if len(rows.splitlines()) != ROWS:
        raise ValueError("Row count mismatch")
    return hashlib.sha256(rows).hexdigest()


def profile_decoder(session, rounds):
    # Only for builds with the legacy row-array payload. These are cumulative probes.
    probes = {
        "unpack": "SELECT sum(octet_length(sensor_compress.decompress_bytes(payload))) FROM hits_sc_blocks;",
        "restore": """SELECT sum(cardinality(sensor_compress._archive_decode(
            payload, ARRAY[]::hits_sc_row[]))) FROM hits_sc_blocks;""",
        "scan": "SELECT count(*) FROM hits_all;",
    }
    results = {k: [] for k in probes}
    for i in range(rounds + 1):
        for key in rotated(probes, i):
            elapsed, output = session.measure(probes[key])
            if key != "unpack" and int(output) != ROWS:
                raise ValueError("Decoder probe count mismatch")
            if i:
                results[key].append(elapsed)
    return results


def rotated(configs, offset):
    keys = list(configs)
    first = offset % len(keys)
    return keys[first:] + keys[:first]


def query_trial(index, sessions, statements, rounds):
    result = {"id": index, "first_ms": {}, "median_ms": {}, "result_rows": {}, "result_bytes": {}}
    hashes = {k: [] for k in sessions}
    for mode in sessions:
        result[mode] = []
    for trial in range(rounds + 1):
        for mode in rotated(sessions, index - 1 + trial):
            elapsed, output = sessions[mode].measure(statements[mode])
            hashes[mode].append(hashlib.sha256(output).hexdigest())
            if trial == 0:
                if index in (33, 36):
                    result.setdefault("limited_output", {})[mode] = output.decode()
                result["first_ms"][mode] = elapsed
                result["result_rows"][mode] = sum(1 for _ in csv.reader(io.StringIO(output.decode())))
                result["result_bytes"][mode] = len(output)
            else:
                result[mode].append(elapsed)
    result["stable"] = all(len(set(seq)) == 1 for seq in hashes.values())
    result["result_sha256"] = {k: seq[0] for k, seq in hashes.items()}
    for mode in sessions:
        result["median_ms"][mode] = median(result[mode])
        if mode != "on":
            result[mode + "_on_equal"] = hashes[mode] == hashes["on"]
    plain = result["median_ms"]["plain"]
    result["on_over_plain"] = result["median_ms"]["on"] / plain if plain else None
    return result


def projections():
    # Include filter and order keys in each projection. No LIMIT or aggregate shortcut.
    names = ["EventTime", "UserID", "WatchID", "RegionID", "CounterID",
             "IsRefresh", "ClientIP", "OS", "UserAgent", "ResolutionWidth"]
    for width in WIDTHS:
        cols = ", ".join(names[:width]) if width < 105 else "*"
        order = "EventTime" if width == 1 else "EventTime, UserID, WatchID"
        yield (f"SELECT {cols} FROM hits WHERE EventTime >= '2013-07-15 00:00:00' "
               f"AND EventTime < '2013-07-15 01:00:00' ORDER BY {order};")


def verify_group_limit(q, sessions, original):
    """Q33 has one count per key on this sample. Check both LIMIT and every group."""
    suffix = " ORDER BY c DESC LIMIT 10;"
    if not original.endswith(suffix) or not q["stable"]:
        raise ValueError("Unexpected or unstable Q33")
    # Retain a LIMIT so the same grouped final projection remains eligible.
    sql = original[:-len(suffix)] + f" ORDER BY c DESC, WatchID, ClientIP LIMIT {ROWS};"
    full = sessions["plain"].execute(sql)
    rows = full.decode().splitlines()
    ranks = {row: i for i, row in enumerate(rows)}
    keys = [row.split(",")[:3] for row in rows]
    if (len(rows) != ROWS or len({tuple(k[:2]) for k in keys}) != ROWS
            or any(k[2] != "1" for k in keys)):
        raise ValueError("Q33 no longer has the expected all-tied groups")
    q.update(all_groups=ROWS, all_groups_sha256={}, limited_ranks={})
    for mode, session in sessions.items():
        result = full if mode == "plain" else session.execute(sql.replace(" FROM hits", " FROM hits_all"))
        if result != full:
            raise ValueError(f"Q33 {mode} grouped values differ")
        q["all_groups_sha256"][mode] = hashlib.sha256(result).hexdigest()
        limited = q["limited_output"][mode].splitlines()
        if len(limited) != 10 or len(set(limited)) != 10 or any(row not in ranks for row in limited):
            raise ValueError(f"Invalid Q33 {mode} LIMIT members")
        q["limited_ranks"][mode] = [ranks[row] for row in limited]


def verify_integer_limit(q, sessions, original):
    """Q36 has an internal tie. Check the actual order by count, every
    returned key and the full ordered output, including the LIMIT boundary."""
    suffix = " ORDER BY c DESC LIMIT 10;"
    if not original.endswith(suffix) or not q["stable"]:
        raise ValueError("Unexpected or unstable Q36")
    sql = original[:-len(suffix)] + " ORDER BY c DESC, ClientIP;"
    full = sessions["plain"].execute(sql)
    rows = full.decode().splitlines()
    if len(rows) != 7071 or len(set(rows)) != len(rows):
        raise ValueError("Unexpected Q36 groups")
    counts = [int(row.rsplit(",", 1)[1]) for row in rows[:11]]
    if counts[9] <= counts[10]:
        raise ValueError("Unexpected tie on the Q36 LIMIT boundary")
    q.update(all_groups=len(rows), all_groups_sha256={}, limited_counts=counts)
    for mode, session in sessions.items():
        result = full if mode == "plain" else session.execute(sql.replace(" FROM hits", " FROM hits_all"))
        if result != full:
            raise ValueError(f"Q36 {mode} grouped values differ")
        q["all_groups_sha256"][mode] = hashlib.sha256(result).hexdigest()
        limited = q["limited_output"][mode].splitlines()
        if (sorted(limited) != sorted(rows[:10]) or
                [int(row.rsplit(",", 1)[1]) for row in limited] != counts[:10]):
            raise ValueError(f"Invalid Q36 {mode} LIMIT members or ordering")


def benchmark(report, sessions, lines, rounds, reference):
    report["backend_pids"] = {k: session.pid for k, session in sessions.items()}
    if len(set(report["backend_pids"].values())) != len(sessions):
        raise ValueError("The comparison arms must have independent sessions")
    metrics = sessions["on"].execute(
        "SELECT to_regprocedure('sensor_compress.archive_metrics(boolean)') IS NOT NULL;"
    ).strip() == b"t"
    check_integer_limit = report["suite"] == "clickbench" and version_tuple(report["archive"]["version"]) >= (1, 8, 10)
    tied = (31, 33, 36) if check_integer_limit else (31, 33)
    for i, original in enumerate(lines, 1):
        archived = original.replace(" FROM hits", " FROM hits_all")
        if archived == original:
            raise ValueError(f"Check relation in query {i}")
        statements = {k: original if k == "plain" else archived for k in sessions}
        q = query_trial(i, sessions, statements, rounds)
        if report["suite"] == "clickbench" and i == 31:
            # The upstream query limits by count only. Preserve the original
            # timing and digest, then compare every group in a total order.
            hashes = {}
            for mode, session in sessions.items():
                sql = statements[mode].split(" ORDER BY c DESC LIMIT ")[0]
                if sql == statements[mode]:
                    raise ValueError("Unexpected Q31 shape")
                result = session.execute(sql + " ORDER BY c DESC, SearchEngineID, ClientIP;")
                hashes[mode] = hashlib.sha256(result).hexdigest()
            if len(set(hashes.values())) != 1:
                raise ValueError("Q31 groups differ")
            q.update(all_groups_sha256=hashes, all_groups=len(result.splitlines()))
        if report["suite"] == "projections":
            q.update(width=WIDTHS[i - 1], sql=original)
            if (not q["stable"] or not q["plain_on_equal"] or not q[reference + "_on_equal"]
                    or not q["result_rows"]["plain"]):
                raise ValueError(f"Expected matching nonempty projections at width {q['width']}")
            # Run after the timed trials. Buffer counters alone cannot prove which
            # compressed column ranges were read, decompressed or converted to Datum.
            q["buffer_plans"] = {}
            for mode, session in sessions.items():
                if metrics and mode == "on":
                    session.execute("SELECT sensor_compress.archive_metrics(true);")
                output = session.execute("EXPLAIN (ANALYZE, BUFFERS, TIMING OFF, FORMAT JSON) "
                                         + statements[mode])
                field, = next(csv.reader(io.StringIO(output.decode())))
                q["buffer_plans"][mode] = json.loads(field)[0]
                if metrics and mode == "on":
                    output = session.execute("SELECT sensor_compress.archive_metrics(true);")
                    field, = next(csv.reader(io.StringIO(output.decode())))
                    q["archive_metrics"] = json.loads(field)
        plan = sessions["on"].execute("EXPLAIN (VERBOSE,COSTS OFF) " + archived)
        q["plan"] = plan.decode().splitlines()
        q["stats_plan"] = b"__sc_partial_" in plan
        q["block_filter"] = any(
            (b"Filter:" in line or b"Index Cond:" in line) and
            any(name in line for name in (b"b.first_time", b"b.last_time", b"b.column_stats"))
            for line in plan.splitlines()
        )
        same = q[reference + "_on_equal"]
        report["queries"].append(q)
        print(i, q["stats_plan"], same, q["median_ms"], flush=True)
        if q["block_filter"] and not same:
            raise ValueError(f"Pruning changed query output at Q{i}")
        if q["stats_plan"] and not (q["stable"] and same and q["plain_on_equal"]):
            raise ValueError(f"Aggregate result mismatch at Q{i}")
        if "demand" in sessions and (not q["stable"] or
                (i not in tied and not (q["plain_on_equal"] and same and q["demand_on_equal"]))):
            raise ValueError(f"Archive policy comparison failed at Q{i}")
    if report["suite"] == "clickbench":
        verify_group_limit(report["queries"][32], sessions, lines[32])
        if check_integer_limit:
            verify_integer_limit(report["queries"][35], sessions, lines[35])
    fast = {q["id"] for q in report["queries"] if q["stats_plan"]}
    if report["suite"] == "clickbench" and report["toggle"] == STATS and not {1, 3, 4, 7}.issubset(fast):
        raise ValueError("Expected aggregate fast paths missing")
    report["final_backend_pids"] = {k: session.pid for k, session in sessions.items()}
    report["total_median_ms"] = {
        mode: sum(q["median_ms"][mode] for q in report["queries"]) for mode in sessions
    }


def json_field(conn, sql):
    field, = next(csv.reader(io.StringIO(conn.execute(sql).decode())))
    return json.loads(field)


def profile_aggregates(report, sessions, lines, timing):
    """Capture counters and the corresponding plan outside the timed rounds."""
    reset = "SELECT sensor_compress.archive_metrics(true);"
    for mode in ("on", "previous", "demand"):
        if mode not in sessions:
            continue
        conn = sessions[mode]
        if timing:
            conn.execute("SET sensor_compress.enable_archive_timing=on;")
        for number in ((1, 3, 4, 7, 30) if timing else (1, 3, 4, 7)):
            q = report["queries"][number - 1]
            sql = lines[number - 1].replace(" FROM hits", " FROM hits_all")
            conn.execute(reset)
            if hashlib.sha256(conn.execute(sql)).hexdigest() != q["result_sha256"]["plain"]:
                raise ValueError(f"Q{number} {mode} aggregate changed on replay")
            if timing and number in (3, 4, 30):
                conn.execute(reset)
                plan = json_field(conn, "EXPLAIN (ANALYZE, BUFFERS, TIMING ON, FORMAT JSON) " + sql)
                q.setdefault("aggregate_plans", {})[mode] = plan[0]
            q.setdefault("aggregate_metrics", {})[mode] = json_field(conn, reset)


def verify_block_groups(report, sessions, lines):
    """Check every key and aggregate, independent of top-N ties and empty HAVING."""
    for number, width in GROUP_KEYS.items():
        sql = re.split(r" HAVING | ORDER BY | LIMIT ", lines[number - 1], maxsplit=1)[0]
        if " GROUP BY " not in sql:
            raise ValueError(f"Unexpected Q{number} shape")
        sql += " ORDER BY " + ",".join(map(str, range(1, width + 1))) + ";"
        native = sessions["plain"].execute(sql)
        rows = sum(1 for _ in csv.reader(io.StringIO(native.decode())))
        hashes = {"plain": hashlib.sha256(native).hexdigest()}
        for mode, conn in sessions.items():
            if mode != "plain":
                result = conn.execute(sql.replace(" FROM hits", " FROM hits_all"))
                if result != native:
                    raise ValueError(f"Q{number} {mode} full groups differ")
                hashes[mode] = hashlib.sha256(result).hexdigest()
        report["queries"][number-1].update(complete_rows=rows, complete_sha256=hashes)

    # Replay the same keys with COUNT and no LIMIT outside timing to
    # exercise block-local high-cardinality fallback independently of Top-N.
    sql = "SELECT WatchID, ClientIP, count(*) FROM hits GROUP BY 1,2 ORDER BY 1,2;"
    native = sessions["plain"].execute(sql)
    check = {"rows": len(native.splitlines()), "plain": hashlib.sha256(native).hexdigest()}
    for mode in ("on", "demand"):
        if mode not in sessions:
            continue
        conn = sessions[mode]
        conn.execute("SELECT sensor_compress.archive_metrics(true);")
        result = conn.execute(sql.replace(" FROM hits", " FROM hits_all"))
        if result != native:
            raise ValueError(f"Q33 {mode} count-only groups differ")
        check[mode] = {"sha256": hashlib.sha256(result).hexdigest(),
                       "metrics": json_field(conn, "SELECT sensor_compress.archive_metrics(true);")}
    report["high_cardinality"] = check


def profile_scans(report, sessions, lines):
    """Replay the same pinned statements after timing, without changing the measured GUCs."""
    grouped_reader = version_tuple(report["archive"]["version"]) >= (1, 8, 9)
    if grouped_reader:
        verify_block_groups(report, sessions, lines)
    # The pinned Q29 HAVING rejects every group. Check the keys and all
    # aggregates without HAVING as well, outside the timed workload.
    grouped = lines[28].split(" HAVING ", 1)[0] + " ORDER BY 1;"
    native = sessions["plain"].execute(grouped)
    keys = report["queries"][28]
    keys["group_rows"] = sum(1 for _ in csv.reader(io.StringIO(native.decode())))
    keys["group_sha256"] = {"plain": hashlib.sha256(native).hexdigest()}
    for mode in ("on", "previous", "demand"):
        if mode not in sessions:
            continue
        conn = sessions[mode]
        result = conn.execute(grouped.replace(" FROM hits", " FROM hits_all"))
        if result != native:
            raise ValueError(f"Q29 {mode} grouped result mismatch")
        keys["group_sha256"][mode] = hashlib.sha256(result).hexdigest()
        conn.execute("SET sensor_compress.enable_archive_timing=on;")
        replay = SCAN_QUERIES + INTEGER_FILTER_QUERIES + TEXT_EXPRESSION_QUERIES + (16, 36)
        for number in replay + ((9, 10, 12, 14, 15) if grouped_reader else ()):
            query = report["queries"][number - 1]
            sql = lines[number - 1].replace(" FROM hits", " FROM hits_all")
            conn.execute("SELECT sensor_compress.archive_metrics(true);")
            digest = hashlib.sha256(conn.execute(sql)).hexdigest()
            if digest != query["result_sha256"][mode]:
                raise ValueError(f"Q{number} {mode} result changed during scan replay")
            query.setdefault("scan_metrics", {})[mode] = json_field(
                conn, "SELECT sensor_compress.archive_metrics(true);")
            if (number in (19, 33) or (grouped_reader and number in (5, 6, *GROUP_KEYS))
                    or (number == 36 and version_tuple(report["archive"]["version"]) >= (1, 8, 10))):
                query.setdefault("group_plans", {})[mode] = json_field(
                    conn, "EXPLAIN (ANALYZE, VERBOSE, BUFFERS, SERIALIZE TEXT, FORMAT JSON) " + sql)[0]
            if number in TEXT_EXPRESSION_QUERIES:
                query.setdefault("text_plans", {})[mode] = json_field(
                    conn, "EXPLAIN (ANALYZE, VERBOSE, BUFFERS, SERIALIZE TEXT, FORMAT JSON) " + sql)[0]


def run(report, args, plain, archive, extra=None):
    previous = extra if args.compare else None
    demand = extra if args.include_on_demand else None
    report["postgres"] = psql(plain, "SELECT version();").decode().strip()
    report["settings"] = dict(csv.reader(io.StringIO(psql(plain, """SELECT name,setting
        FROM pg_settings WHERE name IN ('shared_buffers','work_mem','max_parallel_workers_per_gather',
        'jit','block_size','server_encoding','session_preload_libraries','shared_preload_libraries')
        ORDER BY name;""").decode())))
    report["plain"] = load(plain, False)
    report["dates"] = psql(plain, "SELECT min(eventdate),max(eventdate) FROM hits;").decode().strip()
    report["archive"] = load(archive, True, args.candidate_dir, args.candidate_version,
                             on_demand=args.compare_on_demand)
    report["space_saved"] = 1 - report["archive"]["total_bytes"] / report["plain"]["total_bytes"]
    report["row_digest"] = fingerprint(plain, "hits")
    if fingerprint(archive, "hits_all") != report["row_digest"]:
        raise ValueError("Full row multiset mismatch")
    if demand:
        info = report["demand"] = load(demand, True, args.candidate_dir, args.candidate_version,
                                        on_demand=True)
        if fingerprint(demand, "hits_all") != report["row_digest"]:
            raise ValueError("On-demand row multiset mismatch")
        report["archive"]["block_digest"] = block_digest(archive)
        info["block_digest"] = block_digest(demand)
        if (info["block_digest"] != report["archive"]["block_digest"] or
                info["metadata_bytes"] != 0 or not report["archive"]["metadata_bytes"]):
            raise ValueError("Expected identical blocks with and without statistics")
    if previous:
        report["previous"] = load(previous, True, args.compare, args.baseline_version,
                                  on_demand=args.compare_on_demand)
        if args.compare_on_demand:
            report["compare_on_demand"] = True
            if report["archive"]["metadata_bytes"] or report["previous"]["metadata_bytes"]:
                raise ValueError("On-demand comparison unexpectedly stored column statistics")
        if fingerprint(previous, "hits_all") != report["row_digest"]:
            raise ValueError("Baseline row multiset mismatch")
        if report["previous"]["module"] == report["archive"]["module"]:
            raise ValueError("The two builds must load separate modules")
        if args.profile_scans:
            report["previous"]["block_digest"] = block_digest(previous)
            report["archive"]["block_digest"] = block_digest(archive)
            if report["previous"]["block_digest"] != report["archive"]["block_digest"]:
                raise ValueError("Version comparison requires identical compressed blocks")
        report["previous_space_saved"] = 1 - report["previous"]["total_bytes"] / report["plain"]["total_bytes"]
    lines = Path("queries.sql").read_text(encoding="utf-8").splitlines()
    if len(lines) != 43:
        raise ValueError("Expected all 43 queries")
    if args.suite == "projections":
        lines = list(projections())
    with ExitStack() as stack:
        sessions = {"plain": connect(stack, plain)}
        if previous:
            sessions["previous"] = connect(stack, previous, report["previous"])
        else:
            sessions["off"] = connect(stack, archive, report["archive"], report["toggle"], False)
        sessions["on"] = connect(stack, archive, report["archive"], report["toggle"])
        if demand:
            sessions["demand"] = connect(stack, demand, report["demand"], STATS)
        report["serial"] = args.serial
        if args.serial:
            for conn in sessions.values():
                conn.execute("SET max_parallel_workers_per_gather=0;")
        if args.profile_scans:
            for mode, conn in sessions.items():
                if mode != "plain":
                    conn.execute("SET sensor_compress.enable_archive_cache=off; "
                                 "SET sensor_compress.enable_archive_timing=off;")
        benchmark(report, sessions, lines, args.rounds, "previous" if previous else "off")
        if demand or (previous and args.profile_scans):
            profile_aggregates(report, sessions, lines, args.profile_scans)
        if args.profile_scans:
            profile_scans(report, sessions, lines)
    if args.sample_memory:
        report["aggregate_memory"] = {
            "on": aggregate_memory(report, archive, "on", report["archive"], lines),
            "demand": aggregate_memory(report, demand, "demand", report["demand"], lines),
        }
    if args.profile_decoder:
        with ExitStack() as stack:
            probe = connect(stack, archive, report["archive"], STATS, False)
            report["decoder_ms"] = profile_decoder(probe, args.rounds)


def arguments(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--prepare", action="store_true")
    mode.add_argument("--compare", metavar="BASELINE_DIR", type=Path)
    mode.add_argument("--toggle", metavar="GUC", help="compare off/on for a registered boolean setting")
    mode.add_argument("--include-on-demand", action="store_true",
                      help="also archive without precomputed statistics in a separate database")
    parser.add_argument("--candidate-dir", type=Path, help="isolated build root, default: installed module")
    parser.add_argument("--candidate-version", help="SQL extension version, default: control file")
    parser.add_argument("--baseline-version", help="SQL extension version under --compare")
    parser.add_argument("--compare-on-demand", action="store_true",
                        help="use on-demand statistics for both versions under --compare")
    parser.add_argument("--rounds", type=int, default=9, help="measured rounds per query, minimum 9")
    parser.add_argument("--suite", choices=("clickbench", "projections"), default="clickbench")
    parser.add_argument("--serial", action="store_true", help="disable parallel queries in every timed arm")
    parser.add_argument("--sample-memory", action="store_true",
                        help="replay Q3/Q4 concurrently on an isolated local Linux PostgreSQL instance")
    parser.add_argument("--profile-decoder", action="store_true", help="probe legacy row-array payloads")
    parser.add_argument("--profile-scans", action="store_true",
                        help="replay selected ClickBench scans with column counters and phase timing")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    if args.rounds < 9:
        parser.error("--rounds must be at least 9")
    if args.baseline_version and not args.compare:
        parser.error("--baseline-version requires --compare")
    if args.compare_on_demand and not (args.compare and args.profile_scans):
        parser.error("--compare-on-demand requires --compare and --profile-scans")
    if args.include_on_demand and args.suite != "clickbench":
        parser.error("--include-on-demand requires --suite clickbench")
    if args.profile_scans and (args.suite != "clickbench" or not args.serial or args.toggle):
        parser.error("--profile-scans requires serial ClickBench without a custom toggle")
    if args.sample_memory and (not args.include_on_demand or not sys.platform.startswith("linux")):
        parser.error("--sample-memory requires --include-on-demand on Linux")
    return args


def main():
    args = arguments()
    prepare()
    if args.prepare:
        return
    default = "comparison.json" if args.compare else "sample.json"
    output = args.output or Path("projections.json" if args.suite == "projections" else default)
    report = {"utc_start": datetime.now(timezone.utc).isoformat(), "revision": REV,
              "os": platform.platform(), "rows": ROWS, "input_sha256": HASHES["hits.tsv"],
              "unit": "ms", "queries": [], "rounds": args.rounds, "warmup": 1, "suite": args.suite,
              "toggle": None if args.compare else (args.toggle or STATS)}
    with databases(3 if args.compare or args.include_on_demand else 2) as created:
        run(report, args, *created)
        report["utc_end"] = datetime.now(timezone.utc).isoformat()
        output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
