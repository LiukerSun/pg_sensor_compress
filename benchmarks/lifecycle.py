"""Manual PG18 lifecycle measurements. Only creates and changes disposable databases."""
import argparse
import csv
import io
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import re
import time

from candidate_common import latency, metrics, scalar, utc
from clickbench import sample

EXAMPLE = Path(__file__).resolve().parents[1] / "examples/bridge_archive"
VERSION = "1.8.7"
CHANNELS = 399
RATE = 100
SPAN = 24
BASE = 1700000000
NS = 10**9
PACKETS = "bridge_wave.packets"


def require(ok, message):
    if not ok:
        raise ValueError(message)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def wal(c):
    return int(scalar(c, "SELECT pg_wal_lsn_diff(pg_current_wal_insert_lsn(),'0/0');"))


def storage(c, table):
    # Include heap, TOAST, indexes and forks. statvfs is device-wide and
    # can also move because of WAL or other writers. Require local access.
    fields = sample.json_field(c, f"""
        SELECT json_build_object('relation',pg_total_relation_size('{table}'),
            'heap',pg_relation_size('{table}'), 'indexes',pg_indexes_size('{table}'),
            'free_heap',free_space,'dead_heap',dead_tuple_len)
        FROM pgstattuple('{table}');""")
    root = Path(scalar(c, "SHOW data_directory;"))
    paths = c.execute(f"""
        WITH heaps AS (SELECT '{table}'::regclass::oid id
          UNION SELECT reltoastrelid FROM pg_class WHERE oid='{table}'::regclass AND reltoastrelid<>0)
        SELECT pg_relation_filepath(id) FROM heaps
        UNION SELECT pg_relation_filepath(indexrelid) FROM pg_index JOIN heaps ON indrelid=id;""")
    allocated = 0
    for name in paths.decode().splitlines():
        main = root / name
        require(main.is_file(), "Run on the local PostgreSQL host as the cluster owner")
        for path in main.parent.glob(main.name + "*"):
            if re.fullmatch(r"(_fsm|_vm|_init)?(\.[0-9]+)?", path.name[len(main.name):]):
                allocated += path.stat().st_blocks * 512
    fs = os.statvfs(root)
    return dict(fields, allocated=allocated, device_free=fs.f_bavail * fs.f_frsize)


def connect(stack, db, info):
    c = sample.connect(stack, db, info)
    c.execute("SET jit=off; SET max_parallel_workers_per_gather=0; SET statement_timeout='60s';")
    return c


def compression(args):
    report = {}
    for policy in ("balanced", "fast", "compact"):
        with sample.databases(1) as (db,), ExitStack() as stack:
            sample.load(db, False)
            digest = sample.fingerprint(db, "hits")
            info = sample.install(db, args.candidate_dir, VERSION)
            c = connect(stack, db, info)
            c.execute(f"""CALL sensor_compress.configure_archive('hits','eventdate',0,86400);
                         SET sensor_compress.archive_compression={policy};
                         SET sensor_compress.enable_archive_timing=on;""")
            metrics(c)
            before = wal(c)
            elapsed, count = c.measure("SELECT sensor_compress.compress_expired('hits',100000);")
            written = wal(c) - before
            m = metrics(c)
            require(int(count) == sample.ROWS and sample.fingerprint(db, "hits_all") == digest,
                    "Column compression changed rows")
            c.execute("VACUUM (FULL, ANALYZE) hits;\nVACUUM ANALYZE hits_sc_blocks;")
            sizes = sample.json_field(c, """SELECT json_build_object('blocks',count(*),
                'payload',sum(octet_length(payload)), 'bytes',pg_total_relation_size('hits')+
                pg_total_relation_size('hits_sc_blocks')) FROM hits_sc_blocks;""")
            report[policy] = dict(sizes, info=info, digest=digest, block_digest=sample.block_digest(db),
                                  archive_ms=elapsed, wal=written, compression_ns=m["timing_ns"]["compress"],
                                  trials=m["compression_trials"], saved=m["compression_saved_bytes"])
    require(report["balanced"]["payload"] - report["compact"]["payload"] == report["compact"]["saved"],
            "Actual payload savings differ from counters")
    return report


def setup_wave(c):
    for name in ("wave.sql", "retention.sql"):
        c.execute((EXAMPLE / name).read_text())
    c.execute(f"""INSERT INTO bridge_wave.projects(project_id,hot_seconds,retention_seconds)
                 VALUES(1,900,2592000);
        CREATE UNLOGGED TABLE source AS SELECT s*{CHANNELS}+ch AS id, ch, s,
            ARRAY(SELECT ({BASE}::bigint+s)*{NS}+i*10000000 FROM generate_series(0,99) i) AS ts,
            ARRAY(SELECT round((sin((s*100+i)*0.13+ch)*3 + cos(i*0.03)*0.1+
                   ((ch*17+i*31+s*7)%97)*0.0001)::numeric,6)::float8
                FROM generate_series(0,99) i) AS v
            FROM generate_series(0,{SPAN-1}) s CROSS JOIN generate_series(1,{CHANNELS}) ch;
        ALTER TABLE source ADD PRIMARY KEY(id);
        ANALYZE source;""")


def wave_write(kind, low, high):
    source = f"FROM source WHERE id>{low} AND id<={high}"
    if kind == "point":
        return f"""WITH batch AS (INSERT INTO points
            SELECT ch,t,x FROM (SELECT * {source}) b CROSS JOIN LATERAL unnest(ts,v) u(t,x)
            RETURNING 1) SELECT count(*) FROM batch;"""
    if kind == "direct":
        return f"SELECT sum(sensor_compress.append('blocks',ch,ts,v)) {source};"
    return f"SELECT count(*) FILTER(WHERE bridge_wave.put_packet(1,ch,{BASE}+s,0,ts,v)) {source};"


def wave_read(kind, ch, start, stop):
    if kind == "source":
        return f"""SELECT t AS time_ns,x AS value FROM source
                   CROSS JOIN LATERAL unnest(ts,v) u(t,x)
                   WHERE ch={ch} AND t>={start} AND t<{stop}"""
    if kind == "point":
        return f"""SELECT time_ns,value FROM points
                   WHERE stream_id={ch} AND time_ns>={start} AND time_ns<{stop}"""
    fn = "sensor_compress.read('blocks'" if kind == "direct" else "bridge_wave.read_range(1"
    return f"SELECT time_ns,value FROM {fn},{ch},{start},{stop})"


def wave_digest(c, kind):
    # Per channel, compare every timestamp and IEEE bit pattern in order.
    query = wave_read(kind, "streams.channel", BASE*NS, (BASE+SPAN)*NS)
    data = c.execute(f"""SELECT channel,count(*),
          md5(string_agg(int8send(time_ns)||float8send(value),''::bytea ORDER BY time_ns))
        FROM generate_series(1,{CHANNELS}) streams(channel)
        CROSS JOIN LATERAL ({query}) samples GROUP BY channel ORDER BY channel;""")
    require(len(data.splitlines()) == CHANNELS and all(
        int(row.split(b",")[1]) == SPAN*RATE for row in data.splitlines()), "Incomplete waveform")
    return sha(data)


def replay(c, kind):
    results = {}
    for duration in (1, 10):
        samples = []
        for i in range(21):
            ch = 1 + (i * 37) % CHANNELS
            start = (BASE + i % 12)*NS + 3333333
            stop = start + duration*NS
            sql = "SELECT time_ns,encode(float8send(value),'hex') FROM ({}) t ORDER BY time_ns;"
            expected = c.execute(sql.format(wave_read("source", ch, start, stop)))
            ms, actual = c.measure(sql.format(wave_read(kind, ch, start, stop)))
            require(actual == expected and len(actual.splitlines()) == duration*RATE, "Range mismatch")
            samples.append(ms)
        results[str(duration)] = samples
    return results


def move(c, wave):
    sql = ("SELECT * FROM bridge_wave.archive_due(1,800);" if wave
           else "SELECT sensor_compress.compress_expired('hits',8000);")
    ms, data = c.measure(sql)
    parts = list(map(int, data.split(b",")))
    count = parts[0]
    require(0 <= count <= (800 if wave else 8000) and (not wave or parts[1] == count*RATE),
            "Invalid archive batch")
    return dict(moved=count, archive_ms=ms)


def archive_all(c, n):
    batches = []
    while n:
        batch = move(c, True)
        require(0 < batch["moved"] <= n, "Archive not making progress")
        n -= batch["moved"]
        batches.append(batch)
    return batches


def wave_comparison(args):
    report = {}
    for arm in ("point", "previous", "direct", "staged"):
        with sample.databases(1) as (db,), ExitStack() as stack:
            info = (sample.install(db, args.baseline_dir, "1.8.6") if arm == "previous"
                    else sample.install(db, args.candidate_dir, VERSION))
            c = connect(stack, db, info)
            c.execute("""CREATE EXTENSION pgstattuple;
                CREATE TABLE points(stream_id bigint, time_ns bigint, value float8,
                                    PRIMARY KEY(stream_id,time_ns));
                CALL sensor_compress.create_store('public','blocks');""")
            setup_wave(c)
            kind = "direct" if arm == "previous" else arm
            table = {"point": "points", "direct": "blocks", "staged": PACKETS}[kind]
            timings = []
            before = wal(c)
            for low in range(0, CHANNELS*SPAN, 57):
                ms, count = c.measure(wave_write(kind, low, low+57))
                require(int(count) == 57*(1 if kind == "staged" else RATE), "Missing writes")
                timings.append(ms)
            written = wal(c) - before
            ingest = storage(c, table)
            stats = dict(info=info, ingest=ingest, wal=written, write_ms=timings,
                         write=latency(timings), replay=replay(c, kind))
            if arm == "staged":
                before = wal(c)
                stats["batches"] = archive_all(c, CHANNELS*SPAN)
                stats["archive_wal"] = wal(c) - before
                stats["cold_replay"] = replay(c, kind)
            stats["final"] = storage(c, table)
            if kind == "direct":
                stats["payload"] = int(scalar(c, "SELECT sum(octet_length(payload)) FROM blocks;"))
            stats["digest"] = wave_digest(c, kind)
            require(stats["digest"] == wave_digest(c, "source"), "Waveform differs from original")
            report[arm] = stats
            print(arm, sum(timings), stats["final"]["relation"], flush=True)
    return report


def paired_writes(args):
    # Keep the two versions in separate backends and rotate the first
    # writer every batch. Only submit ordered, same-slot appends here.
    with sample.databases(2) as dbs, ExitStack() as stack:
        clients = {}
        results = {}
        for arm, db, directory, version in (
            ("previous", dbs[0], args.baseline_dir, "1.8.6"),
            ("direct", dbs[1], args.candidate_dir, VERSION),
        ):
            info = sample.install(db, directory, version)
            c = clients[arm] = connect(stack, db, info)
            setup_wave(c)
            c.execute("CALL sensor_compress.create_store('public','blocks');")
            results[arm] = dict(info=info, pid=c.pid, rounds=[])
        for run in range(3):
            for arm, c in clients.items():
                c.execute("TRUNCATE blocks RESTART IDENTITY;")
                results[arm]["rounds"].append([])
            for i, low in enumerate(range(0, CHANNELS*SPAN, 57)):
                sql = wave_write("direct", low, low+57)
                for arm in (reversed(clients) if (i+run)%2 else clients):
                    ms, count = clients[arm].measure(sql)
                    require(int(count) == 57*RATE, "Incomplete paired batch")
                    results[arm]["rounds"][-1].append(ms)
            for arm, c in clients.items():
                digest = wave_digest(c, "direct")
                require(digest == results[arm].setdefault("digest", digest), "Repeat changed data")
        reference = wave_digest(clients["direct"], "source")
        for data in results.values():
            require(data["digest"] == reference, "Paired waveform differs from input")
            data["write"] = latency([ms for batch in data["rounds"] for ms in batch])
        return results


def mixed_case(args, wave, pause):
    # Reuse the real batch functions, with a one-second schedule and one
    # transaction per batch. No artificial delays inside timed SQL.
    with sample.databases(1) as (db,), ExitStack() as stack:
        info = sample.install(db, args.candidate_dir, VERSION)
        writer, reader, archiver = (connect(stack, db, info) for _ in range(3))
        writer.execute("CREATE EXTENSION pgstattuple;")
        if wave:
            setup_wave(writer)
            unit, step, cap = CHANNELS, 57, 800
            table = PACKETS
            backlog = "bridge_wave.archive_backlog(1)"
            read = wave_read("staged", 1, BASE*NS, (BASE+1)*NS) + " ORDER BY time_ns;"
            expected = reader.execute(wave_read("source", 1, BASE*NS, (BASE+1)*NS) + " ORDER BY time_ns;")
            expected_digest = wave_digest(writer, "source")
        else:
            unit, step, cap = 4000, 500, 8000
            table = "hits"
            backlog = "sensor_compress.archive_backlog('hits')"
            sample.load(db, False)
            expected_digest = sample.fingerprint(db, table)
            query = Path("queries.sql").read_text().splitlines()[20]
            expected = reader.execute(query)
            read = query.replace(" FROM hits", " FROM hits_all")
            require(expected.strip() == b"0", "Q21 should be empty for every prefix")
            writer.execute("""CREATE UNLOGGED TABLE source AS SELECT row_number() OVER(ORDER BY ctid) id,
                            h AS item FROM hits h;
                CREATE UNIQUE INDEX ON source(id);
                ANALYZE source;
                TRUNCATE hits;
                CREATE INDEX ON hits(eventtime);
                CALL sensor_compress.configure_archive_seconds('hits','eventtime',900,86400,
                    on_demand_stats=>true);""")

        def write(low, high):
            times = []
            for offset in range(low, high, step):
                sql = (wave_write("staged", offset, offset+step) if wave else
                       f"""WITH b AS (INSERT INTO hits SELECT (item).* FROM source WHERE
                           id>{offset} AND id<={offset+step} ORDER BY id RETURNING 1)
                           SELECT count(*) FROM b;""")
                ms, result = writer.measure(sql)
                require(int(result) == step, "Missing input batch")
                times.append(ms)
            return times

        def reads():
            times = []
            for _ in range(6):
                ms, result = reader.measure(read)
                require(result == expected, "Concurrent replay changed")
                times.append(ms)
            return times

        records = []
        committed = archived = 0
        pool = stack.enter_context(ThreadPoolExecutor(max_workers=3))
        started = time.monotonic()
        last_wal = wal(writer)
        catchup = resume = None
        for tick in range(40):
            phase = ("steady" if tick < 5 else "pause" if tick < 8 else
                     "burst" if tick == 8 else "recovery" if tick < 20 else "drain")
            time.sleep(max(0, started + tick - time.monotonic()))
            now = time.monotonic()
            if tick == 9:
                resume = now
            count = (unit * (5 if wave else 6) if tick == 8 else unit if tick < 20 else 0)
            first = write(0, step) if tick == 0 else []
            writing = pool.submit(write, committed + (step if first else 0), committed+count)
            reading = pool.submit(reads)
            enabled = not (pause and 5 <= tick <= 8)
            batch = move(archiver, wave) if enabled else dict(moved=0, archive_ms=None)
            writes, queries = first + writing.result(), reading.result()
            committed += count
            archived += batch["moved"]
            pending = committed - archived
            state = sample.json_field(archiver, f"SELECT row_to_json(b) FROM {backlog} b;")
            require(pending >= 0 and (state["oldest"] is None) == (pending == 0),
                    "Backlog inconsistent with committed batches")
            stamp = time.monotonic()
            marker = wal(writer)
            records.append(dict(tick=tick, phase=phase, input=count, pending=pending,
                                write_ms=writes, read_ms=queries, **batch, **state, wal=marker-last_wal,
                                start_s=now-started, end_s=stamp-started, alert=pending>cap))
            last_wal = marker
            if resume and catchup is None and pending <= unit:
                catchup = stamp-resume
            if tick >= 19 and not pending:
                break
        duration = time.monotonic()-started
        require(committed == archived == (CHANNELS*SPAN if wave else sample.ROWS) and catchup is not None,
                "Failed to drain backlog")
        digest = wave_digest(writer, "staged") if wave else sample.fingerprint(db, "hits_all")
        require(digest == expected_digest, "Final data verification failed")
        sizes = storage(writer, table)
        writer.execute(f"VACUUM (INDEX_CLEANUP ON, TRUNCATE FALSE) {table};")
        reusable = storage(writer, table)
        relation = "bridge_wave.history" if wave else "hits_sc_blocks"
        points = "point_count" if wave else "row_count"
        layout = sample.json_field(writer, f"""SELECT json_build_object('blocks',count(*),
            'samples',sum({points}),'min',min({points}), 'max',max({points}),
            'avg',avg({points}), 'payload',sum(octet_length(payload)),
            'bytes',pg_total_relation_size('{table if wave else relation}')) FROM {relation};""")
        return dict(info=info, records=records, duration_s=duration, catchup_s=catchup,
                    before_vacuum=sizes, after_vacuum=reusable, layout=layout,
                    write=latency([t for row in records for t in row["write_ms"]]),
                    read=latency([t for row in records if row["tick"] < 20 for t in row["read_ms"]]),
                    unit=unit, cap=cap, digest=digest, expected_digest=expected_digest, wal=sum(
                        row["wal"] for row in records), pids=[c.pid for c in (writer, reader, archiver)])


def mixed(args, wave):
    report = {}
    for name in ("continuous", "paused"):
        report[name] = mixed_case(args, wave, name == "paused")
        print(name, report[name]["duration_s"], report[name]["catchup_s"], flush=True)
    return report


def retention(args):
    with sample.databases(1) as (db,), ExitStack() as stack:
        info = sample.install(db, args.candidate_dir, VERSION)
        c = connect(stack, db, info)
        c.execute("CREATE EXTENSION pgstattuple;")
        setup_wave(c)
        # Model one-hour increments by changing retention. Each cohort is
        # four seconds of data. No test clock or deletion bypass in SQL.
        anchor = int(scalar(c, "SELECT floor(extract(epoch FROM now()))::bigint;")) - 2592000 - 10800
        size = 4*CHANNELS

        def fill(slot):
            offset = anchor + slot*3600
            count = scalar(c, f"""SELECT count(*) FILTER(WHERE bridge_wave.put_packet(1,ch,{offset}+s,0,
                ARRAY(SELECT t+({offset}::bigint-{BASE})*{NS} FROM unnest(ts) t),v))
                FROM source WHERE s<4;""")
            require(int(count) == size, "Refill failed")
            archive_all(c, size)

        fill(0)
        fill(1)
        rounds = []
        for slot in range(3):
            # An hour separates cohorts. The cutoff lands in the middle.
            seconds = 2592000 + 10800 - slot*3600 - 1800
            c.execute(f"""UPDATE bridge_wave.projects SET cleanup_enabled=true,
                          retention_seconds={seconds} WHERE project_id=1;""")
            before = storage(c, PACKETS)
            marker = wal(c)
            batches = []
            removed = 0
            while removed < size:
                plan_ms, output = c.measure("SELECT bridge_wave.preview_cleanup(1,400);")
                plan = next(csv.reader(io.StringIO(output.decode())))[0]
                ms, result = c.measure("SELECT * FROM bridge_wave.cleanup_batch(" +
                                       sample.literal(plan) + "::bridge_wave.cleanup_plan);")
                blocks, samples = map(int, result.split(b","))
                require(0 < blocks <= 400 and samples == blocks*RATE, "Invalid deletion batch")
                batches.append(dict(blocks=blocks, samples=samples, preview_ms=plan_ms, cleanup_ms=ms))
                removed += blocks
            deletion = wal(c)
            require(removed == size and int(scalar(c, f"""SELECT count(*) FROM bridge_wave.history
                WHERE epoch_s BETWEEN {anchor+(slot+1)*3600} AND {anchor+(slot+1)*3600+3};""")) == size
                and int(scalar(c, "SELECT count(*) FROM bridge_wave.history;")) == size, "Wrong cohort")
            after = storage(c, PACKETS)
            vacuum_ms, _ = c.measure("VACUUM (INDEX_CLEANUP ON, TRUNCATE FALSE) bridge_wave.packets;")
            vacuum = storage(c, PACKETS)
            end = wal(c)
            fill(slot+2)
            require(int(scalar(c, "SELECT count(*) FROM bridge_wave.history;")) == 2*size, "Wrong refill")
            rounds.append(dict(before=before, batches=batches, cleanup_wal=deletion-marker,
                               after=after, vacuum_ms=vacuum_ms, vacuum=vacuum, vacuum_wal=end-deletion,
                               refill=storage(c, PACKETS), refill_wal=wal(c)-end))
        c.execute("UPDATE bridge_wave.projects SET cleanup_enabled=false WHERE project_id=1;")
        return dict(info=info, anchor=anchor, rounds=rounds)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("suite", choices=("compression", "wave", "paired", "mixed-wave", "mixed-click", "retention"))
    parser.add_argument("--candidate-dir", type=Path)
    parser.add_argument("--baseline-dir", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.suite in ("wave", "paired") and not args.baseline_dir:
        parser.error("wave and paired require --baseline-dir pointing to an isolated 1.8.6 build")
    started = utc()
    data = dict(suite=args.suite, start=started,
                postgres=sample.psql("postgres", "SELECT version();").decode().strip())
    if args.suite in ("compression", "mixed-click"):
        sample.prepare()
        data.update(revision=sample.REV, input_sha256=sample.HASHES["hits.tsv"])
    else:
        data.update(channels=CHANNELS, hz=RATE, span=SPAN)
    if args.suite.startswith("mixed"):
        data["results"] = mixed(args, args.suite == "mixed-wave")
    else:
        data["results"] = {"compression": compression, "wave": wave_comparison, "paired": paired_writes,
                           "retention": retention}[args.suite](args)
    data["end"] = utc()
    args.output.write_text(json.dumps(data, indent=2) + "\n")


if __name__ == "__main__":
    main()
