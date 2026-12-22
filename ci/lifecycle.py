"""Exercise the optional SQL application in disposable PG18 databases only."""
from contextlib import ExitStack
import fcntl
import json
from pathlib import Path
import secrets
import subprocess
import sys
from tempfile import TemporaryDirectory
import time

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "examples/bridge_archive"
sys.path.insert(0, str(ROOT / "benchmarks"))
from clickbench import sample

READ = "SELECT time_ns,encode(float8send(value),'hex') FROM bridge_wave.read_range(1,7,0,9223372036854775807);"
DUE = "SELECT * FROM bridge_wave.archive_due(1,2);"


def connect(stack, db):
    return sample.connect(stack, db, {"module": "$libdir/sensor_compress"})


def expect(got, wanted):
    if got != wanted:
        raise ValueError(f"Expected {wanted!r}, got {got!r}")


def fail(db, command, message):
    result = subprocess.run(sample.PSQL + [db], input=command.encode(), capture_output=True,
                            timeout=10, env=sample.ENV)
    if not result.returncode or message not in result.stderr:
        raise ValueError(f"Expected {message!r}, got {result.stderr!r}")


def install(db, owner):
    sample.psql(db, f"""CREATE EXTENSION sensor_compress;
        GRANT CREATE ON DATABASE {db} TO {owner};
        GRANT USAGE ON SCHEMA sensor_compress TO {owner};
        SET SESSION AUTHORIZATION {owner};
        \\i {EXAMPLE}/wave.sql
        \\i {EXAMPLE}/retention.sql
        \\i {EXAMPLE}/check.sql
        INSERT INTO bridge_wave.projects(project_id) VALUES(1),(2);
        INSERT INTO bridge_wave.permissions
            SELECT p,'postgres'::regrole,c FROM generate_series(1,2) p,
            unnest(ARRAY['write','read','archive','preview','cleanup']) c;
        RESET SESSION AUTHORIZATION;
        CREATE TABLE events(ts bigint, val int);
        CREATE INDEX ON events(ts);
        CALL sensor_compress.configure_archive_seconds('events','ts',900,60,'s');""")


def seed(db, start, end):
    sample.psql(db, f"""SELECT bridge_wave.put_packet(1,7,n,0,
        ARRAY[n::bigint*1000000000,n::bigint*1000000000],
        ARRAY[n::float8,'-0'::float8]) FROM generate_series({start},{end}) n;""")


def check_readers(db):
    seed(db, 1, 5)
    original = sample.psql(db, READ)
    expect(len(original.splitlines()), 10)
    sample.psql(db, """CREATE FUNCTION public.reject_packet() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN IF NEW.epoch_s=2 THEN RAISE EXCEPTION 'injected failure'; END IF; RETURN NEW; END $$;
        CREATE TRIGGER reject_packet BEFORE UPDATE ON bridge_wave.packets
            FOR EACH ROW EXECUTE FUNCTION public.reject_packet();""")
    fail(db, DUE, b"injected failure")
    expect(sample.psql(db, "SELECT count(*) FROM bridge_wave.history;"), b"0\n")
    sample.psql(db, "DROP TRIGGER reject_packet ON bridge_wave.packets; DROP FUNCTION reject_packet();")
    with ExitStack() as stack:
        reader, one, two = (connect(stack, db) for _ in range(3))
        reader.execute("BEGIN ISOLATION LEVEL REPEATABLE READ;")
        expect(reader.execute(READ), original)
        one.execute("BEGIN; SELECT 1 FROM bridge_wave.projects WHERE project_id=1 FOR UPDATE;")
        fail(db, "SET statement_timeout=100; " + DUE, b"statement timeout")
        one.execute("ROLLBACK;")
        expect(one.execute("BEGIN; " + DUE), b"2,4\n")
        expect(two.execute("BEGIN; " + DUE), b"2,4\n")
        expect(one.execute("SELECT epoch_s FROM bridge_wave.history ORDER BY 1;"), b"1\n2\n")
        expect(two.execute("SELECT epoch_s FROM bridge_wave.history ORDER BY 1;"), b"3\n4\n")
        two.execute("COMMIT;")
        one.execute("COMMIT;")
        # A disconnected client must not publish its uncommitted changes.
        with ExitStack() as interrupted:
            lost = connect(interrupted, db)
            expect(lost.execute("BEGIN; " + DUE), b"1,2\n")
        expect(two.execute(DUE), b"1,2\n")
        expect(reader.execute(READ), original)
        expect(reader.execute("SELECT count(*) FROM bridge_wave.recent;"), b"5\n")
        reader.execute("COMMIT;")
        expect(reader.execute("SELECT count(*) FROM bridge_wave.recent;"), b"0\n")
        expect(reader.execute(READ), original)
        expect(two.execute(DUE), b"0,0\n")
    seed(db, 1, 5)  # producer replay after archival
    expect(sample.psql(db, READ), original)


def worker(db, state, *options, code=0):
    cmd = [sys.executable, "-B", str(EXAMPLE / "worker.py"), "--state", str(state), *options]
    result = subprocess.run(cmd + ["--once"], capture_output=True, timeout=15,
                            env=dict(sample.ENV, PGDATABASE=db))
    if result.returncode != code:
        raise ValueError((result.returncode, result.stderr, result.stdout))
    return json.loads(result.stdout) if result.stdout else None


def check_daemon(db, tmp):
    # A blocked batch must back off and recover without restarting the process.
    state = tmp / "daemon.json"
    sample.psql(db, "INSERT INTO events VALUES(4,4);")
    with ExitStack() as stack:
        lock = connect(stack, db)
        lock.execute("BEGIN; LOCK TABLE events IN ACCESS EXCLUSIVE MODE;")
        cmd = [sys.executable, "-B", str(EXAMPLE / "worker.py"), "--state", str(state),
               "--source", "public.events", "--round-ms", "600", "--interval-ms", "100"]
        with subprocess.Popen(cmd, stdout=subprocess.DEVNULL, env=dict(sample.ENV, PGDATABASE=db)) as task:
            try:
                released = False
                timeout = time.monotonic() + 15
                while time.monotonic() < timeout and task.poll() is None:
                    time.sleep(.05)
                    if not state.exists():
                        continue
                    status = json.loads(state.read_text())
                    if status["phase"] == "retry" and not released:
                        if status["delay_ms"] < 200 or not status["last_error"]:
                            raise ValueError("failed batch did not back off")
                        lock.execute("ROLLBACK;")
                        released = True
                    elif released and status["phase"] in ("drained", "idle"):
                        expect(sample.psql(db, "SELECT count(*) FROM events;"), b"0\n")
                        expect(sample.psql(db, "SELECT count(*) FROM events_all WHERE ts=4;"), b"1\n")
                        return
                raise ValueError("worker did not recover after lock release")
            finally:
                task.terminate()


def check_scheduler(db, tmp):
    state = tmp / "waves.json"
    pause = tmp / "waves.json.pause"
    args = ["--project", "1", "--batch-size", "1", "--alert-seconds", "1"]
    seed(db, 6, 6)
    with ExitStack() as stack:
        locked = connect(stack, db)
        locked.execute("BEGIN; SELECT 1 FROM bridge_wave.packets WHERE epoch_s=6 FOR UPDATE;")
        report = worker(db, state, *args)
        expect(report["phase"], "pending")
        expect(report["alert"], True)
        expect(report["backlog"]["oldest"], 6)
        locked.execute("ROLLBACK;")
        expect(worker(db, state, *args)["phase"], "drained")
        pause.touch()
        seed(db, 7, 10)
        expect(worker(db, state, *args)["phase"], "paused")
        expect(sample.psql(db, "SELECT count(*) FROM bridge_wave.recent;"), b"4\n")
        pause.unlink()
        with (tmp / "waves.json.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            expect(worker(db, state, *args, code=1), None)
        report = worker(db, state, *args, "--workers", "2", "--max-batches", "2")
        expect(report["phase"], "limited")
        expect(sum(b["samples"] for b in report["batches"]), 4)
        expect(report["backlog"]["oldest"], 9)
        locked.execute("BEGIN; SELECT 1 FROM bridge_wave.projects WHERE project_id=1 FOR UPDATE;")
        report = worker(db, state, *args, "--round-ms", "300", code=1)
        expect(report["phase"], "retry")
        expect(report["alert"], True)
        locked.execute("ROLLBACK;")
        report = worker(db, state, *args, "--max-batches", "3")
        expect(report["phase"], "drained")
        if not report["last_error"] or not report["last_success"]:
            raise ValueError("missing recovery history")
        expect(worker(db, state, *args)["phase"], "idle")
        expect(len(sample.psql(db, READ).splitlines()), 20)

        rows = tmp / "table.json"
        table = ["--source", "public.events", "--batch-size", "1"]
        sample.psql(db, "INSERT INTO events VALUES (1,1),(2,2),(3,3);")
        locked.execute("BEGIN; SELECT 1 FROM events WHERE ts=1 FOR UPDATE;")
        report = worker(db, rows, *table, "--max-batches", "3")
        expect(report["phase"], "pending")
        expect(report["backlog"]["oldest"], "1")
        expect(sum(b["rows"] for b in report["batches"]), 2)
        locked.execute("ROLLBACK;")
        expect(worker(db, rows, *table)["phase"], "drained")
        expect(sample.psql(db, "SELECT ts,val FROM events_all ORDER BY ts;"), b"1,1\n2,2\n3,3\n")


def check_grants(db, login):
    sample.psql(db, f"""GRANT USAGE ON SCHEMA bridge_wave TO {login};
        GRANT EXECUTE ON FUNCTION bridge_wave.read_range(bigint,bigint,bigint,bigint),
            bridge_wave.preview_cleanup(bigint,integer),
            bridge_wave.cleanup_batch(bridge_wave.cleanup_plan) TO {login};
        INSERT INTO bridge_wave.permissions VALUES(1,'{login}','read'),(1,'{login}','preview');
        UPDATE bridge_wave.projects SET retention_seconds=2592000 WHERE project_id=1;""")
    as_login = f"SET SESSION AUTHORIZATION {login}; "
    expect(sample.psql(db, as_login + READ), sample.psql(db, READ))
    expect(sample.psql(db, as_login + "BEGIN READ ONLY; SELECT blocks FROM bridge_wave.preview_cleanup(1);"
                       "COMMIT;"), b"10\n")
    fail(db, as_login + READ.replace("(1,7", "(2,7"), b"project access denied")
    fail(db, as_login + "SELECT * FROM bridge_wave.preview_cleanup(2);", b"project access denied")
    fail(db, as_login + "TABLE bridge_wave.packets;", b"permission denied")
    fail(db, as_login + DUE, b"permission denied")
    fail(db, as_login + "SELECT * FROM bridge_wave.cleanup_batch(bridge_wave.preview_cleanup(1));",
         b"project access denied")


def cleanup_and_restore(db, restored, tmp):
    backup = tmp / "waves.dump"
    before = sample.psql(db, READ)
    subprocess.run(["pg_dump", "-w", "-Fc", "-d", db, "-f", backup], check=True)
    sample.psql(db, "UPDATE bridge_wave.projects SET cleanup_enabled=true WHERE project_id=1;")
    with ExitStack() as stack:
        reader, one, two = (connect(stack, db) for _ in range(3))
        reader.execute("BEGIN ISOLATION LEVEL REPEATABLE READ;")
        expect(reader.execute(READ), before)
        for worker_session in (one, two):
            worker_session.execute("CREATE TEMP TABLE approved AS SELECT bridge_wave.preview_cleanup(1) plan;")
        purge = "SELECT blocks,samples FROM approved, LATERAL bridge_wave.cleanup_batch(plan);"
        one.execute("BEGIN; SELECT 1 FROM bridge_wave.packets WHERE epoch_s=1 FOR UPDATE;")
        expect(two.execute("BEGIN; " + purge), b"9,18\n")
        expect(one.execute(purge), b"1,2\n")
        one.execute("COMMIT;")
        two.execute("COMMIT;")
        expect(two.execute(purge), b"0,0\n")
        expect(reader.execute(READ), before)
        reader.execute("COMMIT;")
        expect(reader.execute(READ), b"")
    subprocess.run(["pg_restore", "-w", "-1", "-e", "-d", restored, backup], check=True)
    expect(sample.psql(restored, READ), before)
    expect(sample.psql(restored, "SELECT enabled FROM bridge_wave.preview_cleanup(1);"), b"f\n")
    seed(restored, 1, 10)
    expect(sample.psql(restored, READ), before)
    seed(restored, 11, 11)
    expect(sample.psql(restored, DUE), b"1,2\n")


def main():
    owner = "wave_owner_" + secrets.token_hex(6)
    login = "wave_reader_" + secrets.token_hex(6)
    sample.psql("postgres", f"BEGIN; CREATE ROLE {owner}; CREATE ROLE {login}; COMMIT;")
    try:
        with sample.databases(2) as (db, restored), TemporaryDirectory() as directory:
            tmp = Path(directory)
            install(db, owner)
            check_readers(db)
            check_scheduler(db, tmp)
            check_daemon(db, tmp)
            check_grants(db, login)
            cleanup_and_restore(db, restored, tmp)
    finally:
        sample.psql("postgres", f"DROP ROLE {owner},{login};")
    print("Lifecycle: packets, worker, retries, isolation, cleanup and pg_restore passed")


if __name__ == "__main__":
    main()
