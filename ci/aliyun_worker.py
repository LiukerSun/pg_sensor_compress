"""Guest-side benchmark for a throwaway clone of the native 500M snapshot."""

from concurrent.futures import ThreadPoolExecutor
import csv
import gzip
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time


ROWS = 500_000_000
PAGES = 32768


def require(value, message):
    if not value:
        raise RuntimeError(message)


def sql_for_chunk(part, name, start, stop):
    require(1 <= part <= 32767 and re.fullmatch("[A-Za-z0-9_]+", name), "Invalid relation")
    require(0 <= start < stop <= start + PAGES, "Invalid page range")
    ts, value = ("date", "freq") if part == 1 else ("insert_time", "main_monitor_data")
    # Read the frozen source in page ranges. No updates or deletes on source tables.
    return f"""
    WITH input AS (
        SELECT {part}::smallint AS part, id, "{ts}"::timestamp(0) AS ts,
               sensor_id::text AS device, "{value}"::text AS reading,
               (row_number() OVER () - 1) / 16000 AS batch
        FROM ONLY ordinary."{name}"
        WHERE ctid >= '({start},0)'::tid AND ctid < '({stop},0)'::tid
    ), bundles AS (
        SELECT ts::date - date '1970-01-01' AS slot, min(ts) AS lo, max(ts) AS hi,
               count(*)::integer AS n,
               array_agg(ROW(part,id,ts,device,reading)::public.events_sc_row
                         ORDER BY ts,id) AS items,
               array_remove(array_agg(DISTINCT sensor_compress._archive_key(device)),
                            NULL::bigint) AS keys
        FROM input GROUP BY slot,batch
    ), saved AS (
        INSERT INTO public.events_sc_blocks
            (block_seconds,slot,first_time,last_time,row_count,payload,column_stats,device_ids)
        SELECT 86400,slot,lo,hi,n,sensor_compress._verified_columns(items),
               sensor_compress._archive_stats(items),keys FROM bundles
        RETURNING row_count
    ) SELECT coalesce(sum(row_count),0) FROM saved;
    """


def setup_sql(version):
    require(re.fullmatch(r"[0-9]+\.[0-9]+", version), "Invalid version")
    return f"""
    BEGIN;
    CREATE EXTENSION sensor_compress VERSION '{version}';
    CREATE TABLE public.events(part smallint NOT NULL, id int NOT NULL,
        ts timestamp(0) NOT NULL, device text, reading text);
    CALL sensor_compress.configure_archive('public.events','ts',0,86400);
    CALL sensor_compress.configure_device_index('public.events','device',false);
    COMMIT;
    """


def run(baseline, version):
    import pwd

    require(os.geteuid() == 0 and baseline.resolve() == baseline
            and baseline.stat().st_uid == 0 and baseline.name == "baseline-500m",
            "Missing snapshot baseline")
    base = baseline.parent
    pg = base / "pg/bin"
    env = dict(PATH=f"{pg}:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
               LD_LIBRARY_PATH=f"{base}/pg/lib:{base}/lib", LC_ALL="C", HOME="/root")

    def command(*args, cwd=None):
        return subprocess.check_output(args, env=env, cwd=cwd, stderr=subprocess.DEVNULL).decode()

    def measure(group, *args):
        before = set(baseline.glob(group + "-*.json"))
        command(*args)
        results = set(baseline.glob(group + "-*.json")) - before - {baseline / "native-ref.json"}
        require(len(results) == 1, "Missing benchmark result")
        result = json.loads(results.pop().read_text())
        require(result["group"] == group and result["rounds"] == 9, "Wrong benchmark output")
        return result

    command("sha256sum", "--check", "--quiet", "SHA256SUMS", cwd=baseline)
    verified = json.loads(gzip.decompress((baseline / "verified500.json.gz").read_bytes()))
    require(verified["rows"] == ROWS and not verified["extension_installed"], "Wrong snapshot")
    mysql = json.loads(gzip.decompress((baseline / "mysql500.json.gz").read_bytes()))
    native = measure("native", baseline / "native.sh")
    require(not native["version"], "Native database already has an extension")
    owner = pwd.getpwuid((base / "data_pg").stat().st_uid).pw_name
    require(owner != "root" and re.fullmatch("[a-z0-9_]+", owner), "Invalid cluster owner")

    def sql(query, db=None):
        return command("runuser", "-u", owner, "--", "env", "LD_LIBRARY_PATH=" + env["LD_LIBRARY_PATH"],
                       "PGOPTIONS=-c jit=off -c max_parallel_workers_per_gather=0 -c work_mem=96MB "
                       "-c lock_timeout=3s -c statement_timeout=180000 -c timezone=UTC",
                       pg / "psql", "-XqAtw", "-h", base / "run" / owner, "-p", "5432",
                       "-U", "postgres", "-v", "ON_ERROR_STOP=1", "-d", db or "postgres",
                       "-c", query).strip()

    db = sql("SELECT datname FROM pg_database WHERE NOT datistemplate AND datname<>'postgres'")
    require(re.fullmatch("[a-z0-9_]+", db) and sql("SHOW data_directory", db) == str(base / "data_pg"),
            "Unexpected database")
    require(sql("SELECT count(*) FROM pg_extension WHERE extname='sensor_compress'", db) == "0",
            "Extension already active")
    with (base / "pgpair/results/relations.csv").open() as source:
        names = {int(row["part"]): row["name"] for row in csv.DictReader(source)
                 if row["side"] == "plain"}
    pages = {line.split("|")[0]: int(line.split("|")[1]) for line in sql(
        "SELECT relname,pg_relation_size(oid)/current_setting('block_size')::bigint "
        "FROM pg_class WHERE relnamespace='ordinary'::regnamespace AND relkind='r'", db
    ).splitlines()}
    require(len(names) == len(pages) == 183 and set(names.values()) == set(pages), "Source mismatch")
    require(shutil.disk_usage(base).free > 24 * 2**30, "Insufficient disk space")
    # Only the trusted, checked-out main commit is built on this disposable guest.
    options = ["PG_CONFIG=" + str(pg / "pg_config"), "with_llvm=no"]
    command("make", "-j2", *options)
    command("make", "install", *options)
    sql(setup_sql(version), db)
    chunks = [(part, name, begin, min(pages[name], begin + PAGES))
              for part, name in sorted(names.items()) for begin in range(0, pages[name], PAGES)]

    def pack(chunk):
        require(shutil.disk_usage(base).free > 12 * 2**30, "Disk reserve reached")
        return int(sql(sql_for_chunk(*chunk), db))

    start = time.monotonic()
    with ThreadPoolExecutor(max_workers=4) as pool:
        loaded = sum(pool.map(pack, chunks))
    require(loaded == ROWS, "Source row mismatch")
    sql("VACUUM (ANALYZE) public.events_sc_blocks", db)
    duration = time.monotonic() - start
    rows, blocks, size, bad = map(int, sql(
        "SELECT sum(row_count),count(*),pg_total_relation_size('public.events_sc_blocks')+"
        "pg_total_relation_size('public.events'),count(*) FILTER(WHERE device_ids IS NULL "
        "OR column_stats IS NULL) FROM public.events_sc_blocks", db).split("|"))
    require(rows == ROWS and bad == 0 and int(sql(
        "LOAD 'sensor_compress';SELECT count(*) FROM public.events_all", db)) == ROWS,
        "Invalid archive")
    plugin = measure("plugin", baseline / "bench.py", "plugin", db, "public.events_all")
    require(plugin["version"] == version, "Wrong installed extension")
    output = dict(version=version, rows=rows, archive_seconds=duration,
                  blocks=blocks, archive_bytes=size, matched=True)
    for name, count in (("device_hour", 23), ("device_year", 345)):
        require(native["cases"][name]["rows"] == plugin["cases"][name]["rows"] == count,
                "Unexpected result size")
        output[name] = dict(native=native["cases"][name]["ms"],
                            plugin=plugin["cases"][name]["ms"],
                            mysql_reference=mysql["cases"][name]["arms"]["mysql"]["ms"])
    return output


if __name__ == "__main__":
    print(json.dumps(run(Path(sys.argv[1]), sys.argv[2])))
