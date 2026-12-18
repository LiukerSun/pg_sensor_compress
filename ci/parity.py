"""Compare an isolated MySQL instance and two fresh PostgreSQL databases.

The correctness and timing runs use the same input, transactions and verification.
"""
import concurrent.futures
import hashlib
import subprocess
import sys
import time

ENGINES = ("mysql", "baseline", "realtime")


def sql(containers, engine, script):
    pg, mysql = containers
    if engine == "mysql":
        cmd = ["docker", "exec", "-i", mysql, "sh", "-ec",
               'MYSQL_PWD="$MYSQL_ROOT_PASSWORD" exec mysql --protocol=socket -uroot -NBr checks']
    else:
        cmd = ["docker", "exec", "-i", "-u", "postgres", pg,
               "psql", "-XwqAt", "-F", "\t", "-v", "ON_ERROR_STOP=1", "-d", engine]
    return subprocess.run(cmd, text=True, input=script, check=True,
                          stdout=subprocess.PIPE, timeout=90).stdout


def row(i):
    return (i, "2024-01-01 00:00:00.%06d" % i, 1 + i * 137 % 10000,
            i * 181 % 1000001, "gateway=%04d sensor reading ok zone=%02d seq=%08x temperature sample"
            % (i % 1000, i % 20, i * 2654435761 % 2**32))


def check(containers, engine, batch, trial=None):
    timed = trial is not None
    table = f"events_{batch}" + (f"_trial_{trial}" if timed else "")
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
    count = 100 * batch if timed else 200
    rows = [row(i) for i in range(1, count + 1)]
    # One client process and one session per trial. SQL timestamps keep Docker
    # startup, connection, table setup and final verification outside the sample.
    clock = ("SELECT FLOOR(UNIX_TIMESTAMP(NOW(6))*1000000);" if engine == "mysql"
             else "SELECT (extract(epoch FROM clock_timestamp())*1000000)::bigint;")
    if timed:
        lines.append(clock)
    for start in range(0, len(rows), batch):
        # The values are deterministic literals, with no external strings.
        values = ",".join("(%d,'%s',%d,%d,'%s')" % r for r in rows[start:start + batch])
        lines += ["BEGIN;", f"INSERT INTO {table} VALUES {values};"]
        if rt:
            lines.append(f"SELECT sensor_compress.compress_expired('public.{table}',{batch});")
        lines.append("COMMIT;")
        if timed:
            lines.append(clock)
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
    result = iter(sql(containers, engine, "\n".join(lines)).splitlines(keepends=True))
    stamps = [int(next(result))] if timed else []
    for _ in range(count // batch):
        if rt and int(next(result)) != batch:
            raise RuntimeError("archive count mismatch")
        if timed:
            stamps.append(int(next(result)))
    actual = "".join(result)
    expected = "".join("\t".join(map(str, r)) + "\n" for r in rows)
    if actual != expected:
        raise RuntimeError(f"{engine}, batch {batch}: unexpected rows or field values")
    digest = hashlib.sha256(actual.encode()).hexdigest()
    if timed:
        return dict(engine=engine, batch=batch, trial=trial, sha256=digest,
                    transaction_us=[b - a for a, b in zip(stamps, stamps[1:])])
    print(engine, batch, count, digest)


if __name__ == "__main__":
    containers = sys.argv[1:]
    # Wait for the final mysqld, not the temporary server used for initialization.
    for _ in range(90):
        if subprocess.run(["docker", "exec", containers[1], "sh", "-ec",
                           'test "$(cat /proc/1/comm)" = mysqld && '
                           'MYSQL_PWD="$MYSQL_ROOT_PASSWORD" mysql -uroot -NBe "SELECT 1" checks'],
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0:
            break
        time.sleep(1)
    else:
        raise RuntimeError("MySQL did not finish initialization")

    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        for size in (1, 100):
            futures = [pool.submit(check, containers, engine, size) for engine in ENGINES]
            for future in futures:
                future.result()
