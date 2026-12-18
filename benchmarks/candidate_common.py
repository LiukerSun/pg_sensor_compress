"""Shared helpers for PostgreSQL 18 candidate benchmarks."""
import csv
import hashlib
import io
import json
import math
import platform
import time
from datetime import datetime, timezone
from pathlib import Path
from statistics import median

from clickbench import sample


def utc():
    return datetime.now(timezone.utc).isoformat()


def field(output):
    row, = csv.reader(io.StringIO(output.decode()))
    value, = row
    return value


def scalar(conn, sql):
    return field(conn.execute(sql))


def metrics(conn):
    return json.loads(scalar(conn, "SELECT sensor_compress.archive_metrics(true);"))


def client(stack, db, info=None, cache_mb=0):
    c = sample.connect(stack, db, info)
    c.execute("SET jit=off; SET max_parallel_workers_per_gather=0; SET work_mem='32MB';")
    if info:
        c.execute(f"SET sensor_compress.enable_archive_cache={'on' if cache_mb else 'off'};"
                  f" SET sensor_compress.archive_cache_kb={cache_mb * 1024};")
    return c


def describe(c, info):
    settings = c.execute("""SELECT name,setting FROM pg_settings WHERE name IN
        ('fsync','synchronous_commit','full_page_writes','shared_buffers','work_mem',
         'max_parallel_workers_per_gather','jit','track_io_timing','max_connections',
         'wal_level','autovacuum','checkpoint_timeout','max_wal_size','block_size',
         'server_version','server_encoding','statement_timeout','sensor_compress.enable_archive_cache')
        ORDER BY name;""")
    return {"started": utc(), "os": platform.platform(), "version": info["version"],
            "module_sha256": info.get("module_sha256"),
            "settings": dict(csv.reader(io.StringIO(settings.decode())))}


def save(path, report):
    path = Path(path)
    temp = path.with_name(path.name + ".part")
    temp.write_text(json.dumps(report, indent=2) + "\n", encoding="utf8")
    temp.replace(path)


def latency(samples):
    if not samples:
        raise ValueError("No samples")
    ordered = sorted(samples)
    return {"n": len(ordered), "median_ms": median(ordered),
            "p95_ms": ordered[math.ceil(len(ordered) * .95) - 1],
            "p99_ms": ordered[math.ceil(len(ordered) * .99) - 1], "max_ms": max(ordered)}


def digest(conn, table):
    # Order-independent diagnostics over every tuple. No COUNT-only shortcut.
    sql = f"""SELECT count(*),min(ts),max(ts),count(reading),
        sum(hash_record_extended(ROW(ts,device,reading),0)),
        sum(hash_record_extended(ROW(ts,device,reading),1729)) FROM {table};"""
    started = time.monotonic()
    data = conn.execute(sql)
    return {"values": data.decode().strip(), "sha256": hashlib.sha256(data).hexdigest(),
            "wall_s": round(time.monotonic() - started, 3)}
