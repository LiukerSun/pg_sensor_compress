"""Compare an isolated MySQL instance and two fresh PostgreSQL databases.

This is a correctness test. GitHub-hosted runners do not define a throughput SLA.
"""
import concurrent.futures
import hashlib
import subprocess
import sys
import time

PG, MYSQL = sys.argv[1:]
ENGINES = ("mysql", "baseline", "realtime")


def sql(engine, script):
    if engine == "mysql":
        cmd = ["docker", "exec", "-i", MYSQL, "sh", "-ec",
               'MYSQL_PWD="$MYSQL_ROOT_PASSWORD" exec mysql --protocol=socket -uroot -NBr checks']
    else:
        cmd = ["docker", "exec", "-i", "-u", "postgres", PG,
               "psql", "-XwqAt", "-F", "\t", "-v", "ON_ERROR_STOP=1", "-d", engine]
    return subprocess.run(cmd, text=True, input=script, check=True,
                          stdout=subprocess.PIPE, timeout=90).stdout


def row(i):
    return (i, "2024-01-01 00:00:00.%06d" % i, 1 + i * 137 % 10000,
            i * 181 % 1000001, "gateway=%04d sensor reading ok zone=%02d seq=%08x temperature sample"
            % (i % 1000, i % 20, i * 2654435761 % 2**32))


def check(engine, batch):
    table = f"events_{batch}"
    rt = engine == "realtime"
    dtype = "datetime(6)" if engine == "mysql" else "timestamp(6)"
    out = table + "_all" if rt else table
    lines = [
        f"CREATE TABLE {table}(id bigint PRIMARY KEY, recorded_at {dtype} NOT NULL,"
        "device_id integer NOT NULL, reading integer NOT NULL, message varchar(128) NOT NULL);",
        f"CREATE INDEX {table}_ts ON {table}(recorded_at);",
    ]
    if rt:
        lines.append(f"CALL sensor_compress.configure_archive('public.{table}','recorded_at',0,3600);")
    elif engine == "baseline":
        lines.append("DO $$ BEGIN IF EXISTS (SELECT FROM pg_extension WHERE extname='sensor_compress') "
                     "THEN RAISE EXCEPTION 'baseline is not clean'; END IF; END $$;")
    rows = [row(i) for i in range(1, 201)]
    for start in range(0, len(rows), batch):
        # The values are deterministic literals, with no external strings.
        values = ",".join("(%d,'%s',%d,%d,'%s')" % r for r in rows[start:start + batch])
        lines += ["BEGIN;", f"INSERT INTO {table} VALUES {values};"]
        if rt:
            lines.append(f"DO $$ BEGIN IF sensor_compress.compress_expired('public.{table}',"
                         f"{batch}) IS DISTINCT FROM {batch} THEN "
                         "RAISE EXCEPTION 'archive count mismatch'; END IF; END $$;")
        lines.append("COMMIT;")
    if rt:
        lines.append(f"""DO $$ BEGIN
        IF EXISTS (SELECT FROM {table}) OR
           (SELECT count(*) FROM {table}_sc_blocks) <> {len(rows)//batch} OR
           EXISTS (SELECT FROM {table}_sc_blocks WHERE row_count <> {batch}) OR
           sensor_compress.compress_expired('public.{table}') <> 0 THEN
            RAISE EXCEPTION 'invalid archive or retry';
        END IF; END $$;""")
    timestamp = ("date_format(recorded_at,'%Y-%m-%d %H:%i:%s.%f')" if engine == "mysql"
                 else "to_char(recorded_at,'YYYY-MM-DD HH24:MI:SS.US')")
    lines.append(f"SELECT id,{timestamp},device_id,reading,message FROM {out} ORDER BY id;")
    actual = sql(engine, "\n".join(lines))
    expected = "".join("\t".join(map(str, r)) + "\n" for r in rows)
    if actual != expected:
        raise RuntimeError(f"{engine}, batch {batch}: unexpected rows or field values")
    print(engine, batch, len(rows), hashlib.sha256(actual.encode()).hexdigest())


# Wait for the final mysqld, not the temporary server used for initialization.
for _ in range(90):
    if subprocess.run(["docker", "exec", MYSQL, "sh", "-ec",
                       'test "$(cat /proc/1/comm)" = mysqld && '
                       'MYSQL_PWD="$MYSQL_ROOT_PASSWORD" mysql -uroot -NBe "SELECT 1" checks'],
                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0:
        break
    time.sleep(1)
else:
    raise RuntimeError("MySQL did not finish initialization")

with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
    for size in (1, 100):
        futures = [pool.submit(check, engine, size) for engine in ENGINES]
        for future in futures:
            future.result()
