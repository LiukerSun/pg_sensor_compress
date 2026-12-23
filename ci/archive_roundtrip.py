"""Exercise mixed archive formats, independent snapshots, role changes and pg_dump on PG18."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "benchmarks"))
from clickbench import sample


def feature_writers(reader, writer):
    """Wait for a real row conflict, then commit or abort the first writer."""
    if reader.execute("SELECT count(*) FROM meter_sc_acl;").strip() != b"1":
        raise ValueError("Missing project after restore")
    reader.execute("""CALL sensor_compress.configure_archive_seconds('meter','ts',0,60,'s');
        DO $$ BEGIN
            BEGIN
                INSERT INTO meter VALUES (101,1,1,1);
                RAISE EXCEPTION 'restored receipt lost';
            EXCEPTION WHEN unique_violation THEN NULL;
            END;
        END $$;""")
    writer.execute("SET lock_timeout='20s';")

    def race(first, second, finish):
        reader.execute(f"BEGIN; INSERT INTO meter VALUES {first};")
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(writer.execute, second)
            try:
                until = time.monotonic() + 10
                while reader.execute(f"SELECT pg_backend_pid()=ANY(pg_blocking_pids({writer.pid}));").strip() != b"t":
                    if pending.done():
                        pending.result()
                        raise ValueError("Expected a concurrent write conflict")
                    if time.monotonic() > until:
                        raise TimeoutError("Writer did not block")
                    time.sleep(.01)
                reader.execute(finish)
            except BaseException:
                reader.execute("ROLLBACK;")
                raise
            pending.result()

    race("(90,1,1,3)", """DO $$ BEGIN
        INSERT INTO meter VALUES (999,1,1,3);
        RAISE EXCEPTION 'two writers accepted the same key';
        EXCEPTION WHEN unique_violation THEN NULL; END $$;""", "COMMIT;")
    race("(99,1,1,4)", "INSERT INTO meter VALUES (70,1,1,4);", "ROLLBACK;")
    # Different receipt buckets still contend for a single latest row.
    race("(100,1,1,5)", "INSERT INTO meter VALUES (95,1,1,5000);", "COMMIT;")
    if reader.execute("SELECT sensor_compress.compress_expired('meter');").strip() != b"5":
        raise ValueError("Wrong number of concurrent rows")
    if reader.execute("SELECT ts,seq FROM meter_latest;").strip() != b"100,5":
        raise ValueError("Late or aborted write displaced latest row")
    if reader.execute("SELECT seq FROM meter_all ORDER BY seq;").splitlines() != [b"1", b"2", b"3", b"4", b"5", b"5000"]:
        raise ValueError("Wrong keys after concurrent replay")


def check(source, restored, directory):
    info = sample.install(source, directory, None)
    setup = ""
    env = dict(sample.ENV)
    if directory:
        root = directory.resolve(strict=True).as_posix()
        setup = f"SET extension_control_path={sample.literal(root)};"
        env["PGOPTIONS"] = env.get("PGOPTIONS", "") + " -c extension_control_path=" + root
    sample.psql(source, setup + """
        CREATE TABLE events(ts int, device int, r text, amount numeric(15,4));
        INSERT INTO events SELECT i,i%13,md5(i::text),i/3.0 FROM generate_series(0,199) i;
        CREATE TABLE expected AS TABLE events;
        CALL sensor_compress.configure_archive('events','ts',0,10,'s');
        SET sensor_compress.enable_columnar_writes=off;
        SELECT sensor_compress.compress_expired('events',100);
        SET sensor_compress.enable_columnar_writes=on;
        SELECT sensor_compress.compress_expired('events',90);
        CALL sensor_compress.configure_archive('events','ts',0,10,'s',on_demand_stats=>true);
        CALL sensor_compress.configure_device_index('events','device',true);
        SELECT sensor_compress.backfill_device_index('events',2);
        CALL sensor_compress.configure_archive_seconds('events','ts',900,10,'s');
        CREATE TABLE meter(ts int,project int,device int,seq bigint);
        CALL sensor_compress.configure_archive('meter','ts',0,60,'s');
        INSERT INTO meter VALUES (10,1,1,1);
        SELECT sensor_compress.compress_expired('meter');
        CALL sensor_compress.configure_archive_features('meter','project','{device,seq}','{device}','seq');
        INSERT INTO meter_sc_acl VALUES (1,to_regrole(quote_ident(current_user)),false);
        INSERT INTO meter VALUES (20,1,1,2);
        """)
    digest = "SELECT md5(record_send(t)) FROM events_all AS t ORDER BY 1;"
    expected = sample.psql(source, digest.replace("events_all", "expected"))
    if len(expected.splitlines()) != 200 or sample.psql(source, digest) != expected:
        raise ValueError("Mixed-format read failed before dump")
    with tempfile.TemporaryDirectory() as tmp:
        backup = str(Path(tmp) / "mixed.dump")
        subprocess.run(["pg_dump", "-w", "-Fc", "-d", source, "-f", backup], check=True, env=env)
        subprocess.run(["pg_restore", "-w", "-1", "-e", "-d", restored, backup], check=True, env=env)
    if sample.psql(restored, digest) != expected:
        raise ValueError("Mixed-format archive changed after pg_restore")
    if sample.psql(restored, """SELECT on_demand_stats AND hot_seconds=900 AND hot_days IS NULL
                              AND group_by_device AND device_column='device'
                              FROM events_sc_config;""").strip() != b"t":
        raise ValueError("Archive policy changed after pg_restore")
    filtered = "SELECT ts,amount,r FROM events_all WHERE device=1 AND ts>=0 ORDER BY ts;"
    first = sample.psql(source, filtered.replace("events_all", "expected"))

    with ExitStack() as stack:
        reader = sample.connect(stack, restored, info, "sensor_compress.enable_archive_cache")
        writer = sample.connect(stack, restored, info)
        feature_writers(reader, writer)
        reader.execute("""BEGIN;
            SELECT block_id FROM events_sc_blocks WHERE device_ids IS NULL
            ORDER BY block_id LIMIT 1 FOR UPDATE;""")
        skipped = writer.execute("""BEGIN; SET LOCAL lock_timeout='2s';
            SELECT sensor_compress.backfill_device_index('events'); ROLLBACK;""")
        reader.execute("ROLLBACK;")
        if skipped.strip() != b"16":
            raise ValueError("Backfill failed to skip exactly one locked block")
        reader.execute("BEGIN ISOLATION LEVEL REPEATABLE READ;")
        if reader.execute(digest) != expected:
            raise ValueError("Bad initial snapshot")
        if reader.execute(filtered) != first:
            raise ValueError("Partially indexed archive lost device rows after restore")
        writer.execute("BEGIN; SELECT sensor_compress.compress_expired('events'); ROLLBACK;")
        if writer.execute("SELECT count(*) FROM events;").strip() != b"10":
            raise ValueError("Aborted archive lost rows")
        if writer.execute("SELECT sensor_compress.backfill_device_index('events');").strip() != b"17":
            raise ValueError("Expected 17 blocks with unknown devices")
        writer.execute("SELECT sensor_compress.compress_expired('events');")
        if writer.execute("""SELECT count(*) FROM events_sc_blocks
                WHERE column_stats IS NULL;""").strip() != b"10":
            raise ValueError("Restored on-demand policy did not skip statistics")
        aggregate = "SELECT count(*),min(ts),sum(device),avg(amount) FROM events_all WHERE ts>=2;"
        if writer.execute(aggregate) != writer.execute(aggregate.replace("events_all", "expected")):
            raise ValueError("Mixed statistics changed aggregate results")
        writer.execute("""SELECT sensor_compress.repack_archive('events');
            UPDATE events_sc_blocks SET column_stats=NULL;
            SELECT sensor_compress.backfill_archive_stats('events');
            INSERT INTO events VALUES (300,1,'new',NULL);""")
        if reader.execute(digest) != expected or reader.execute(filtered) != first:
            raise ValueError("Concurrent archive changed an old snapshot")
        reader.execute("COMMIT;")
        if len(reader.execute(digest).splitlines()) != 201 or reader.execute(filtered) != first + b"300,,new\n":
            raise ValueError("Fresh snapshot missed newly committed rows")
        if reader.execute("""SELECT count(*) FROM events_sc_blocks
                WHERE device_ids IS NULL OR (block_id>19 AND cardinality(device_ids)<>1);""").strip() != b"0":
            raise ValueError("Backfill or restored device grouping failed")

        # The role exists only inside this transaction and owns no objects.
        role = "sc_reader_" + secrets.token_hex(6)
        reader.execute(f"""BEGIN;
            CREATE ROLE {role} NOLOGIN;
            GRANT USAGE ON SCHEMA sensor_compress TO {role};
            GRANT SELECT ON events_all TO {role};
            SELECT sensor_compress.archive_metrics(true);
            SET LOCAL ROLE {role};""")
        shifted = "SELECT sum(device),sum(device+3000000000) FROM events_all;"
        grouped = "SELECT regexp_replace(r,'a','b'),avg(length(r)),count(*) FROM events_all GROUP BY 1 ORDER BY 1;"
        explain = "EXPLAIN (VERBOSE, COSTS OFF) " + grouped
        writer.execute("SET sensor_compress.enable_archive_text_reuse=off;")
        native_groups = writer.execute(grouped)
        writer.execute("RESET sensor_compress.enable_archive_text_reuse;")
        if b"_archive_regexp_replace" not in reader.execute(explain) or reader.execute(grouped) != native_groups:
            raise ValueError("View-only regexp_replace failed after restore")
        reader.execute(f"""SAVEPOINT helper_acl;
            RESET ROLE;
            REVOKE EXECUTE ON FUNCTION sensor_compress._archive_regexp_replace(text,text,text) FROM PUBLIC;
            SET LOCAL ROLE {role};""")
        if b"_archive_regexp_replace" in reader.execute(explain) or reader.execute(grouped) != native_groups:
            raise ValueError("Privilege fallback failed for regexp_replace")
        reader.execute("ROLLBACK TO helper_acl; RELEASE helper_acl;")
        reader.execute(f"""SAVEPOINT builtin_acl;
            RESET ROLE;
            REVOKE EXECUTE ON FUNCTION pg_catalog.regexp_replace(text,text,text) FROM PUBLIC;
            SET LOCAL ROLE {role};
            DO $$ BEGIN
                EXECUTE $sql${grouped}$sql$;
                RAISE EXCEPTION 'Missing privilege check for regexp_replace';
            EXCEPTION WHEN insufficient_privilege THEN NULL;
            END $$;
            DO $$ BEGIN
                PERFORM sensor_compress._archive_regexp_replace('abc','a','b');
                RAISE EXCEPTION 'Direct call bypassed original function permissions';
            EXCEPTION WHEN insufficient_privilege THEN NULL;
            END $$;
            ROLLBACK TO builtin_acl;
            RELEASE builtin_acl;""")
        if (b"_archive_integer_totals" not in reader.execute("EXPLAIN (VERBOSE) " + shifted)
                or reader.execute(shifted) != writer.execute(shifted)):
            raise ValueError("View-only shared sum failed after restore")
        # Replacing the addition and aggregate must preserve their EXECUTE checks.
        for signature in ("int48pl(integer,bigint)", "sum(bigint)"):
            reader.execute(f"""SAVEPOINT original_acl;
                RESET ROLE;
                REVOKE EXECUTE ON FUNCTION pg_catalog.{signature} FROM PUBLIC;
                SET LOCAL ROLE {role};
                DO $$ BEGIN
                    EXECUTE '{shifted}';
                    RAISE EXCEPTION 'Missing privilege check for {signature}';
                EXCEPTION WHEN insufficient_privilege THEN NULL;
                END $$;
                ROLLBACK TO original_acl;
                RELEASE original_acl;""")
        for function, query in (
            ("_archive_aggregate_rows", aggregate),
            ("_archive_integer_totals", "SELECT count(*),sum(device),avg(device) FROM events_all;"),
        ):
            plan = "EXPLAIN (VERBOSE, COSTS OFF) " + query
            if function.encode() not in reader.execute(plan):
                raise ValueError(f"Expected {function} after restore")
            if reader.execute(query) != writer.execute(query):
                raise ValueError(f"View-only {function} returned different data")
            reader.execute(f"""RESET ROLE;
                REVOKE EXECUTE ON FUNCTION sensor_compress.{function}(
                    bytea,anyarray,integer,bytea,boolean) FROM PUBLIC;
                SET LOCAL ROLE {role};""")
            if (function.encode() in reader.execute(plan)
                    or reader.execute(query) != writer.execute(query)):
                raise ValueError(f"Privilege fallback failed for {function}")
        text_query = "SELECT ts,amount FROM events_all WHERE r LIKE '%a%' AND r <> '' ORDER BY ts;"
        if reader.execute(text_query) != sample.psql(source, text_query.replace("events_all", "expected")):
            raise ValueError("View-only filtered projection changed after restore")
        if reader.execute(digest) != writer.execute(digest) or reader.execute(filtered) != first + b"300,,new\n":
            raise ValueError("View-only reader returned different data")
        if reader.execute("""SELECT has_table_privilege('events_sc_blocks','select'),
            (sensor_compress.archive_metrics()->>'misses')::int>0;""").strip() != b"f,t":
            raise ValueError("Unexpected permissions or shared cache after role change")
        integers = "SELECT ts FROM events_all WHERE device IN (1,2) AND ts<>3 ORDER BY ts;"
        matches = writer.execute(integers)
        if not matches or reader.execute(integers) != matches:
            raise ValueError("View-only integer filters failed after restore")
        reader.execute(f"""RESET ROLE;
            REVOKE EXECUTE ON FUNCTION sensor_compress._archive_key(anyelement) FROM PUBLIC;
            SET LOCAL ROLE {role};
            SELECT sensor_compress.archive_metrics(true);""")
        if (reader.execute(integers) != matches or reader.execute(
                "SELECT sensor_compress.archive_metrics()->>'filter_blocks';").strip() != b"0"):
            raise ValueError("Privilege fallback failed for integer filters")
        reader.execute("ROLLBACK;")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidate-dir", type=Path)
    args = parser.parse_args()
    with sample.databases(2) as (source, restored):
        check(source, restored, args.candidate_dir)
    print("Mixed-format backup, snapshot and role checks passed")
