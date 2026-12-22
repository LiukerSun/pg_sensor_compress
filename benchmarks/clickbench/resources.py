"""Optional Linux PG18 diagnostics. Only the pinned ClickBench rows and queries.

Separate from the 43-query sample. Never combine these times with its medians.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import hashlib
from pathlib import Path
import sys
import threading
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from archive_limits import expect_error, exhausted, monitored, worker_ids
from archive_paths import nodes
from candidate_common import client, describe, latency, metrics, save, scalar, utc
from clickbench import sample
from process_memory import Monitor, snapshot, simultaneous_peak

CACHE_QUERIES = (5, 6, 21, 34)
CACHE_MB = {"plain": 0, "v15_off": 0, "v15_on": 64, "off": 0, "tiny": 1, "on": 64}
ADMISSION = "sensor_compress.enable_archive_cache_admission"
ADMISSION_COUNTERS = ("admission_skips", "admission_probes", "admission_reuses",
                      "cache_admissions", "cache_copy_bytes", "skipped_copy_bytes")


def statement(lines, number, native=False):
    sql = lines[number - 1]
    return sql if native else sql.replace(" FROM hits", " FROM hits_all")


def signature(data):
    return hashlib.sha256(data).hexdigest()


def check_metrics(m, kb):
    if m["cache_bytes"] > kb * 1024:
        raise ValueError("Cache budget exceeded")
    if "cache_peak_bytes" in m and not (
        m["cache_bytes"] == m["vector_cache_bytes"] + m["tuple_cache_bytes"]
        and m["cache_bytes"] <= m["cache_peak_bytes"] <= kb * 1024
        and m["cache_limit_bytes"] == kb * 1024
    ):
        raise ValueError("Inconsistent cache accounting")


def cache_trials(lines, sessions):
    results = {}
    for number in CACHE_QUERIES:
        samples = {key: [] for key in sessions}
        queries = {k: statement(lines, number, k == "plain") for k in sessions}
        for k, c in sessions.items():
            if k != "plain":
                c.execute("SELECT sensor_compress.archive_cache_clear();")
                metrics(c)
        for turn in range(10):
            answers = set()
            for k in sample.rotated(sessions, turn):
                c = sessions[k]
                ms, data = c.measure(queries[k])
                answers.add(signature(data))
                row = dict(ms=ms, sha256=signature(data), pid=c.pid)
                if k != "plain":
                    m = metrics(c)
                    check_metrics(m, CACHE_MB[k] * 1024)
                    row.update({f: m[f] for f in (
                        "hits", "misses", "evictions", "cache_bytes", "bypasses", "reused_bytes")})
                samples[k].append(row)
            if len(answers) != 1:
                raise ValueError(f"Cache Q{number} differs from native PostgreSQL")
        # Use independent replays. Actual Total Time on a Function Scan includes
        # the reader. Do not label its residual as pure predicate CPU time.
        result = {}
        for k, c in sessions.items():
            if k != "plain":
                c.execute("SET sensor_compress.enable_archive_timing=on;")
            trials = samples[k]
            diagnostics = []
            for _ in range(9):
                if k != "plain":
                    metrics(c)
                plan = sample.json_field(c,
                    "EXPLAIN (ANALYZE, VERBOSE, BUFFERS, SERIALIZE TEXT, FORMAT JSON) " + queries[k])[0]
                m = metrics(c) if k != "plain" else {}
                root = plan["Plan"]
                readers = [n for n in nodes(root) if n["Node Type"] == "Function Scan"]
                diagnostics.append(dict(execution_ms=plan["Execution Time"],
                    output=plan["Serialization"], metrics=m,
                    reader_node_ms=sum(n["Actual Total Time"] * n["Actual Loops"] for n in readers),
                    removed=sum(n.get("Rows Removed by Filter", 0) * n["Actual Loops"] for n in readers),
                    shared_hits=root["Shared Hit Blocks"], shared_reads=root["Shared Read Blocks"],
                    temp_written=root["Temp Written Blocks"]))
            if k != "plain":
                c.execute("SET sensor_compress.enable_archive_timing=off;")
            result[k] = dict(sql=queries[k], first=trials[0], trials=trials[1:],
                             latency=latency([t["ms"] for t in trials[1:]]),
                             replays=diagnostics, last_plan=plan)
        results[number] = result
        print("cache Q", number, {k: v["latency"]["median_ms"] for k, v in result.items()}, flush=True)
    return results


def retained(c):
    return int(scalar(c, """SELECT coalesce(sum(total_bytes),0)
        FROM pg_backend_memory_contexts WHERE name='archive vector';"""))


def verify_exit(observer, pids):
    until = time.monotonic() + 10
    ids = ",".join(map(str, pids))
    while scalar(observer, f"SELECT count(*) FROM pg_stat_activity WHERE pid IN ({ids});") != "0":
        if time.monotonic() > until:
            raise ValueError("Reader did not disconnect")
        time.sleep(0.05)


def executor_probe(c, lines):
    """Bound the executor cost with paired replays of Q21's LIKE condition.

    This fixed sample has no matches and URL is NOT NULL. Both arms read
    every URL and pass the exact same rows to count(URL). Disable pushdown
    and aggregate substitution so that only the executor applies NOT LIKE.
    """
    base = "SELECT count(URL) FROM hits_all"
    queries = {"base": base + ";",
               "filter": base + " WHERE " + lines[20].split(" WHERE ")[1].replace(" LIKE ", " NOT LIKE ")}
    c.execute("""SET sensor_compress.enable_archive_late_materialization=off;
        SET sensor_compress.enable_archive_stats=off;
        SET sensor_compress.enable_archive_timing=on;
        SELECT sensor_compress.archive_cache_clear();""")
    for sql in queries.values():
        if int(scalar(c, sql)) != sample.ROWS:
            raise ValueError("Unexpected Q21 distribution")
    pairs = []
    for i in range(9):
        pair = {}
        for key in sample.rotated(queries, i):
            metrics(c)
            plan = sample.json_field(c,
                "EXPLAIN (ANALYZE, VERBOSE, BUFFERS, SERIALIZE TEXT, FORMAT JSON) " + queries[key])[0]
            m = metrics(c)
            readers = [n for n in nodes(plan["Plan"]) if n["Node Type"] == "Function Scan"]
            if (len(readers) != 1 or ("Filter" in readers[0]) != (key == "filter")
                    or m["filter_input_rows"] or m["emitted_rows"] != sample.ROWS):
                raise ValueError("Missing executor-only Q21 comparison")
            pair[key] = dict(ms=plan["Execution Time"], metrics=m, output=plan["Serialization"])
            if i == 8:
                pair[key]["plan"] = plan
        pairs.append(pair)
    return dict(queries=queries, pairs=pairs)


def memory_trials(db, info, observer, lines, reference, count, waves, admission=None):
    budgets = [32, 0, 1, 8]
    with ExitStack() as stack:
        readers = [client(stack, db, info, budgets[i % 4]) for i in range(count)]
        if admission is not None:
            for c in readers:
                c.execute(f"SET {ADMISSION}={admission};")
                if scalar(c, f"SHOW {ADMISSION};") != admission:
                    raise ValueError("Incorrect admission setting")
        pids = [c.pid for c in readers]
        if len(set(pids)) != count:
            raise ValueError("Expected independent sessions")
        result = dict(pids=pids, budgets_mib=[budgets[i % 4] for i in range(count)],
                      baseline=snapshot(pids), waves=[], interval_ms=5)
        with ThreadPoolExecutor(count) as pool:
            for turn in range(waves):
                gate = threading.Barrier(count)

                def replay(i):
                    c = readers[i]
                    n = CACHE_QUERIES[(turn + i) % len(CACHE_QUERIES)]
                    gate.wait(timeout=30)
                    start = time.monotonic()
                    ms, data = c.measure(statement(lines, n))
                    end = time.monotonic()
                    digest = signature(data)
                    if digest != reference[n]:
                        raise ValueError("Concurrent result mismatch")
                    m = metrics(c)
                    check_metrics(m, result["budgets_mib"][i] * 1024)
                    contexts = retained(c)
                    if m["cache_bytes"] != contexts:
                        raise ValueError("Retained context accounting mismatch")
                    extra = {} if admission is None else {k: m[k] for k in ADMISSION_COUNTERS}
                    return dict(query=n, pid=c.pid, ms=ms, start=start, end=end, sha256=digest, **extra,
                                context_bytes=contexts, **{k: m[k] for k in (
                                    "cache_bytes", "cache_peak_bytes", "tuple_cache_bytes",
                                    "vector_cache_bytes", "hits", "misses", "evictions", "bypasses")})

                with Monitor(pids, result["interval_ms"]) as monitor:
                    clients = list(pool.map(replay, range(count)))
                overlap = min(x["end"] for x in clients) - max(x["start"] for x in clients)
                if overlap <= 0:
                    raise ValueError("No simultaneous reader activity")
                result["waves"].append(dict(clients=clients, samples=monitor.samples,
                    overlap_ms=overlap*1000, private_peak=simultaneous_peak(monitor.samples, 0),
                    pss_peak=simultaneous_peak(monitor.samples, 3)))
        for c in readers:
            c.execute("SELECT sensor_compress.archive_cache_clear();")
            if metrics(c)["cache_bytes"] or retained(c):
                raise ValueError("Vector memory retained after clear")
        result["after_clear"] = snapshot(pids)
    verify_exit(observer, pids)
    result["disconnected"] = True
    print("memory", count, max(w["private_peak"] for w in result["waves"]), flush=True)
    return result


def cache_and_memory(args, lines):
    with sample.databases(3) as (plain, v15, current), ExitStack() as stack:
        plain_info = sample.load(plain, False)
        old = sample.load(v15, True, args.v15, "1.5")
        info = sample.load(current, True, args.candidate_dir, "1.8.4")
        digest = sample.fingerprint(plain, "hits")
        if any(sample.fingerprint(db, "hits_all") != digest for db in (v15, current)):
            raise ValueError("Cache fixture row digest mismatch")
        observer = client(stack, current, info)
        data = describe(observer, info)
        data.update(row_digest=digest, native=plain_info, v15=old, archive=info, budgets=CACHE_MB)
        with ExitStack() as sessions:
            arms = {}
            for k, mb in CACHE_MB.items():
                db, module = ((plain, None) if k == "plain" else
                              (v15, old) if k.startswith("v15_") else (current, info))
                arms[k] = client(sessions, db, module, mb)
            data["cache"] = cache_trials(lines, arms)
            data["executor"] = {k: executor_probe(arms[k], lines) for k in ("off", "on")}
        observer.execute("SET sensor_compress.enable_archive_cache=on; SET sensor_compress.archive_cache_kb=1;")
        metrics(observer)
        if signature(observer.execute(statement(lines, 34))) != data["cache"][34]["plain"]["first"]["sha256"]:
            raise ValueError("Wrong result on oversize bypass")
        data["oversize"] = metrics(observer)
        if not data["oversize"]["oversize_bypasses"] or data["oversize"]["cache_bytes"]:
            raise ValueError("No oversize bypass")
        reference = {n: v["plain"]["first"]["sha256"] for n, v in data["cache"].items()}
        data["memory"] = {n: memory_trials(current, info, observer, lines, reference, n, args.waves)
                          for n in (1, 4, 8, 16)}
        return data


def admission_trials(args, lines):
    """Identical budgets and query phases to the published 1.8.4 waves."""
    with sample.databases(3) as (plain, old, db), ExitStack() as stack:
        sample.load(plain, False)
        previous = sample.load(old, True, args.v184, "1.8.4")
        info = sample.load(db, True, args.candidate_dir, "1.8.5")
        digest = sample.fingerprint(plain, "hits")
        if any(sample.fingerprint(d, "hits_all") != digest for d in (db, old)):
            raise ValueError("Admission fixture mismatch")
        info["block_digest"] = sample.block_digest(db)
        previous["block_digest"] = sample.block_digest(old)
        if info["block_digest"] != previous["block_digest"]:
            raise ValueError("Different archive layouts")
        native = client(stack, plain)
        observer = client(stack, db, info)
        ref = {n: signature(native.execute(statement(lines, n, True))) for n in CACHE_QUERIES}
        report = dict(archive=info, previous=previous, environment=describe(observer, info),
                      row_digest=digest, query_sha256=ref, rotation={}, hot={})
        modes = {"previous": (old, previous, None), "off": (db, info, "off"), "on": (db, info, "on")}
        for i, count in enumerate((1, 4, 8, 16)):
            result = {}
            for mode in sample.rotated(modes, i):
                target, module, policy = modes[mode]
                result[mode] = memory_trials(target, module, observer, lines, ref, count, args.waves, policy)
            report["rotation"][count] = result

        # A 1 MiB budget can hold all of Q5. Check how quickly its working
        # set recovers after a scan of the much wider string columns.
        for mode, (target, module, policy) in modes.items():
            c = client(stack, target, module, 1)
            if policy is not None:
                c.execute(f"SET {ADMISSION}={policy};")
            metrics(c)
            trial = []
            for n in (5, 5, 6, 21, 34, 5, 5, 5, 5):
                ms, answer = c.measure(statement(lines, n))
                m = metrics(c)
                check_metrics(m, 1024)
                if signature(answer) != ref[n]:
                    raise ValueError("Hot scan mismatch")
                trial.append(dict(query=n, pid=c.pid, sha256=signature(answer), ms=ms, metrics=m))
            report["hot"][mode] = trial
        return report


def recovery_trials(args, lines):
    """Reuse the same backends over multiple populate/clear cycles.

    Keep only two memory snapshots per cycle. A busy allocator may keep
    pages even when all archive contexts have actually been destroyed.
    """
    with sample.databases(2) as (plain, db), ExitStack() as stack:
        sample.load(plain, False)
        info = sample.load(db, True, args.candidate_dir, "1.8.4")
        digest = sample.fingerprint(plain, "hits")
        if sample.fingerprint(db, "hits_all") != digest:
            raise ValueError("Recovery fixture mismatch")
        observer = client(stack, db, info)
        native = client(stack, plain)
        queries = (*CACHE_QUERIES, 29)
        expected = {n: signature(native.execute(statement(lines, n, True))) for n in queries}
        budgets = [0, 1, 8, 32]
        data = dict(row_digest=digest, module=info, environment=describe(observer, info),
                    reference=expected, budgets_mib=budgets, cycles=[])
        with ExitStack() as group, ThreadPoolExecutor(len(budgets)) as pool:
            readers = [client(group, db, info, mb) for mb in budgets]
            pids = [c.pid for c in readers]
            data.update(pids=pids, baseline=snapshot(pids))

            def rotate(i):
                c = readers[i]
                metrics(c)
                for n in sample.rotated(queries, i):
                    if signature(c.execute(statement(lines, n))) != expected[n]:
                        raise ValueError("Recovery result mismatch")
                m = metrics(c)
                check_metrics(m, budgets[i] * 1024)
                if m["cache_bytes"] != retained(c):
                    raise ValueError("Retained context accounting mismatch")
                return {k: m[k] for k in ("cache_peak_bytes", "cache_bytes", "entries",
                        "hits", "misses", "evictions", "regexp_hits", "text_allocated_bytes")}

            for turn in range(args.cycles):
                clients = list(pool.map(rotate, range(len(readers))))
                before = snapshot(pids)
                remaining = []
                for c in readers:
                    c.execute("SELECT sensor_compress.archive_cache_clear();")
                    m = metrics(c)
                    remaining.append(retained(c))
                    if remaining[-1] or m["cache_bytes"] or m["entries"]:
                        raise ValueError("Cache survived explicit clear")
                data["cycles"].append(dict(clients=clients, before=before, remaining=remaining,
                                           after=snapshot(pids), at=utc()))
                if (turn + 1) % 12 == 0:
                    print("cleared", turn + 1, flush=True)
        verify_exit(observer, pids)
        data["disconnected"] = True
        return data


def parallel_client(stack, db, info, cap):
    c = client(stack, db, info)
    # Suppress the ordinary small-table partial path, so the cap test
    # specifically exercises the archive planner. No forced table workers.
    c.execute(f"""SET max_parallel_workers_per_gather={cap};
        SET sensor_compress.archive_parallel_max_workers={cap};
        SET min_parallel_table_scan_size='1GB';
        SET parallel_setup_cost=0; SET parallel_tuple_cost=0;
        SET work_mem='32MB';""")
    return c


def ingest(stack, db, info, lines, observer, mode, expected):
    # First 96k rows stay archived. Pin the pre-ingest snapshot for every
    # reader, then publish the final 4k genuine ClickBench rows in 80 commits.
    # The fresh snapshot must see the same multiset as the original file.
    writers = [client(stack, db, info) for _ in range(2)]
    reader = None
    if mode != "idle":
        reader = parallel_client(stack, db, info, 4 if mode == "parallel" else 0)
        reader.execute("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;")
        if reader.execute(statement(lines, 21)) != expected:
            raise ValueError("Reader snapshot differs from the pre-ingest reference")
    gate = threading.Barrier(2 + int(reader is not None))

    def insert(i):
        data = []
        c = writers[i]
        gate.wait(timeout=20)
        for start in range(96000 + i*2000, 98000 + i*2000, 50):
            t = time.monotonic()
            ms, _ = c.measure(f"""INSERT INTO hits SELECT (item).* FROM feed
                WHERE n>{start} AND n<={start+50} ORDER BY n;""")
            data.append(dict(ms=ms, start=t, end=time.monotonic(), pid=c.pid))
        return data

    def read():
        gate.wait(timeout=20)
        data = []
        for _ in range(9):
            t = time.monotonic()
            ms, out = reader.measure(statement(lines, 21))
            if out != expected:
                raise ValueError("Repeatable-read snapshot changed during ingestion")
            data.append(dict(ms=ms, start=t, end=time.monotonic(), pid=reader.pid))
        return data

    with ThreadPoolExecutor(3) as pool:
        writing = [pool.submit(insert, i) for i in range(2)]
        reading = pool.submit(read) if reader else None
        workers = []
        while reading and not reading.done():
            active = worker_ids(observer, reader.pid)
            if active:
                workers.append(dict(at=time.monotonic(), pids=active))
            time.sleep(.002)
        inserts = [x for task in writing for x in task.result()]
        reads = reading.result() if reading else []
    if reader:
        reader.execute("COMMIT;")
    duration = max(x["end"] for x in inserts) - min(x["start"] for x in inserts)
    overlap = sum(any(r["start"] < w["end"] and w["start"] < r["end"] for r in reads)
                  for w in inserts)
    if reader and not overlap:
        raise ValueError("No ingest/read overlap")
    if (mode == "parallel") != any(
            w["start"] <= s["at"] <= w["end"] for s in workers for w in inserts):
        raise ValueError("Unexpected worker activity during ingest")
    digest = sample.fingerprint(db, "hits_all")
    return dict(inserts=inserts, reads=reads, workers=workers, concurrent_commits=overlap,
                rows_per_second=4000/duration, write_latency=latency([x["ms"] for x in inserts]),
                sha256=digest)


def parallel_trials(args, lines):
    batch = args.block_rows
    with sample.databases(1) as (db,), ExitStack() as stack:
        sample.load(db, False)
        digest = sample.fingerprint(db, "hits")
        mixed = args.suite == "mixed"
        info = sample.install(db, args.candidate_dir, "1.8.5" if mixed else "1.8.4")
        owner = client(stack, db, info)
        reference = {q: signature(owner.execute(statement(lines, q, True)))
                     for q in (1, 6, 20, 21, 23, 24, 28, 29)}
        owner.execute(f"""CREATE TABLE feed AS SELECT row_number() OVER (ORDER BY ctid) n, h AS item
            FROM hits h;
            CREATE UNIQUE INDEX ON feed(n); ANALYZE feed;
            TRUNCATE hits;
            CALL sensor_compress.configure_archive('hits','eventdate',0,86400,NULL,true);
            DO $$ BEGIN
                FOR i IN 0..95999 BY {batch} LOOP
                    INSERT INTO hits SELECT (item).* FROM feed WHERE n>i AND n<=i+{batch} ORDER BY n;
                    IF sensor_compress.compress_expired('hits',{batch}) <> {batch} THEN
                        RAISE EXCEPTION 'Incomplete batch';
                    END IF;
                END LOOP;
            END $$;""")
        owner.execute("VACUUM (FULL, ANALYZE) hits; VACUUM ANALYZE hits_sc_blocks;")
        if int(scalar(owner, "SELECT count(*) FROM hits_sc_blocks;")) != 96000 // batch:
            raise ValueError("Unexpected pre-ingest block count")
        expected = owner.execute(statement(lines, 21, True).replace("FROM hits",
                                 "FROM (SELECT (item).* FROM feed WHERE n<=96000) hits"))
        data = dict(row_digest=digest, module=info, ingest={}, scans={}, environment=describe(owner, info))
        modes = ("idle", "serial", "parallel")
        for turn in range(3 if mixed else 1):
            trials = data["ingest"].setdefault(turn, {}) if mixed else data["ingest"]
            for mode in sample.rotated(modes, turn):
                owner.execute("TRUNCATE hits;")
                with ExitStack() as group:
                    trial = ingest(group, db, info, lines, owner, mode, expected)
                if trial["sha256"] != digest:
                    raise ValueError("Ingest digest mismatch")
                trials[mode] = trial
                print("ingest", turn, mode, trial["concurrent_commits"], trial["write_latency"], flush=True)
        if mixed:
            data["blocks"] = 96000 // batch
            return data

        owner.execute(f"""DO $$ BEGIN FOR i IN 1..{4000 // batch} LOOP
            IF sensor_compress.compress_expired('hits',{batch}) <> {batch} THEN
                RAISE EXCEPTION 'Incorrect tail batch';
            END IF;
            END LOOP; END $$;""")
        owner.execute("VACUUM (FULL, ANALYZE) hits; VACUUM ANALYZE hits_sc_blocks;")
        if sample.fingerprint(db, "hits_all") != digest:
            raise ValueError("Repartitioned archive differs from native rows")
        data["blocks"] = int(scalar(owner, "SELECT count(*) FROM hits_sc_blocks;"))
        data["block_digest"] = sample.block_digest(db)
        if data["blocks"] != sample.ROWS // batch:
            raise ValueError("Unexpected block count")
        sessions = {key: parallel_client(stack, db, info, cap)
                    for key, cap in (("plain", 0), ("one", 1), ("two", 2), ("on", 4), ("limited", 4))}
        sessions["limited"].execute("SET max_parallel_workers=0;")
        # PostgreSQL's Parallel Append may request workers of its own for
        # the hot and cold branches. Record the difference separately.
        sessions["one"].execute("SET max_parallel_workers_per_gather=4;")
        data["append"] = monitored(owner, sessions["one"], statement(lines, 21))
        sessions["one"].execute("SET max_parallel_workers_per_gather=1;")
        # query_trial uses 'plain' for the serial archive reference. Check
        # *every* arm against the native result from before compression.
        for number in reference:
            sql = statement(lines, number)
            trial = sample.query_trial(number, sessions, dict.fromkeys(sessions, sql), 9)
            if not trial["stable"] or set(trial["result_sha256"].values()) != {reference[number]}:
                raise ValueError(f"Parallel Q{number} result mismatch")
            plans = {k: monitored(owner, c, sql) for k, c in sessions.items()}
            if plans["plain"]["planned"] or plans["limited"]["launched"]:
                raise ValueError("Invalid serial or worker-starved control")
            if number == 21:
                for k, cap in zip(sessions, (0, 1, 2, 4, 4)):
                    probe = plans[k]
                    if probe["planned"] != cap or probe["launched"] != (0 if k == "limited" else cap):
                        raise ValueError(f"Q21 {k} got {probe['planned']}/{probe['launched']} workers")
                    readers = [n for n in nodes(probe["plan"]["Plan"])
                               if n.get("Function Name") == "_archive_project"]
                    if sum(r["Actual Loops"] for r in readers) != data["blocks"]:
                        raise ValueError("Q21 did not scan every block exactly once")
            data["scans"][number] = dict(trial=trial, native_sha256=reference[number], probes=plans)
            print("parallel Q", number, trial["median_ms"], plans["on"]["launched"], flush=True)

        c = sessions["on"]
        sql = statement(lines, 6)
        c.execute("SET work_mem='64kB';")
        data["spill"] = monitored(owner, c, sql)
        if not data["spill"]["temp_blocks"] or signature(c.execute(sql)) != reference[6]:
            raise ValueError("Expected a verified disk spill")
        sql = statement(lines, 29)
        with ThreadPoolExecutor(1) as pool:
            task = pool.submit(expect_error, c, sql, "57014")
            deadline = time.monotonic() + 10
            while not worker_ids(owner, c.pid):
                if time.monotonic() >= deadline or task.done():
                    raise ValueError("Cancellation needs a live worker")
                time.sleep(.001)
            if scalar(owner, f"SELECT pg_cancel_backend({c.pid});") != "t":
                raise ValueError("Cancellation failed")
            task.result()
        exhausted(owner, c.pid)
        if signature(c.execute(sql)) != reference[29]:
            raise ValueError("Incorrect result after cancellation")
        data["cancel"] = dict(sqlstate="57014", workers_exited=True, retry=True)
        return data


def main():
    p = argparse.ArgumentParser(description=__doc__)
    suites = {"cache-memory": cache_and_memory, "recovery": recovery_trials, "parallel": parallel_trials,
              "admission": admission_trials, "mixed": parallel_trials}
    p.add_argument("--suite", choices=suites, required=True)
    p.add_argument("--candidate-dir", type=Path, required=True)
    p.add_argument("--v15", type=Path)
    p.add_argument("--v184", type=Path)
    p.add_argument("--waves", type=int, default=12)
    p.add_argument("--cycles", type=int, default=24)
    p.add_argument("--block-rows", type=int, choices=(100, 400), default=400)
    p.add_argument("--output", type=Path, required=True)
    args = p.parse_args()
    if args.suite == "admission" and not args.v184:
        p.error("Provide --v184 for the admission baseline")
    if min(args.waves, args.cycles) < 12 or (args.suite == "cache-memory" and not args.v15):
        p.error("Use at least 12 waves/cycles and provide --v15 for cache-memory")
    sample.prepare()
    lines = Path("queries.sql").read_text().splitlines()
    report = dict(started=utc(), suite=args.suite, revision=sample.REV,
                  hashes=sample.HASHES, rows=sample.ROWS)
    report.update(suites[args.suite](args, lines))
    report["ended"] = utc()
    save(args.output, report)


if __name__ == "__main__":
    main()
