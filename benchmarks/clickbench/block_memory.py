"""Replay pinned ClickBench Q3/Q4 on a local Linux server with different block counts."""
from contextlib import ExitStack
import csv
import hashlib
import io
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from clickbench import sample
from process_memory import Monitor, snapshot


def measure(db, info, queries, rows):
    result = {}
    # New backend per query. Keep plan collection and native checks outside
    # the memory sample so their allocations cannot inflate the observed peak.
    for number in (3, 4):
        sql = queries[number - 1]
        native = sql.replace(" FROM hits", f" FROM (SELECT (item).* FROM feed WHERE n<={rows}) hits")
        expected = sample.psql(db, native)
        archived = sql.replace(" FROM hits", " FROM hits_all")
        with ExitStack() as stack:
            client = sample.connect(stack, db, info, sample.STATS)
            client.execute("SET max_parallel_workers_per_gather=0; SET work_mem='64kB';")
            baseline = snapshot([client.pid])[0][0]
            with Monitor([client.pid], 1) as monitor:
                for _ in range(9):
                    if client.execute(archived) != expected:
                        raise ValueError(f"Q{number} differs from native PostgreSQL")
            output = client.execute("EXPLAIN (ANALYZE, BUFFERS, TIMING OFF, FORMAT JSON) " + archived)
            field, = next(csv.reader(io.StringIO(output.decode())))
            plan = json.loads(field)[0]["Plan"]
            result[number] = {"baseline": baseline, "digest": hashlib.sha256(expected).hexdigest(),
                              "private": [s["processes"][0][0] for s in monitor.samples],
                              "temp_written": plan["Temp Written Blocks"]}
    return result


def main():
    sample.prepare()
    queries = Path("queries.sql").read_text().splitlines()
    with sample.databases(1) as (db,):
        sample.load(db, False)
        info = sample.install(db, None, "1.7.0")
        sample.psql(db, """
            CREATE TABLE feed AS SELECT row_number() OVER (ORDER BY ctid) AS n, h AS item FROM hits h;
            CREATE UNIQUE INDEX ON feed(n);
            ANALYZE feed;
            TRUNCATE hits;
            CALL sensor_compress.configure_archive('hits','eventdate',0,86400,NULL,true);
        """)
        trials = []
        for batch, sizes in [(sample.ROWS, [sample.ROWS]), (100, [10000, 50000, sample.ROWS])]:
            sample.psql(db, "TRUNCATE hits_sc_blocks;")
            start = 0
            for rows in sizes:
                sample.psql(db, f"""
                    DO $$ BEGIN
                        FOR i IN {start}..{rows-1} BY {batch} LOOP
                            INSERT INTO hits SELECT (item).* FROM feed WHERE n>i AND n<=i+{batch} ORDER BY n;
                            IF sensor_compress.compress_expired('hits',{batch}) <> {batch} THEN
                                RAISE EXCEPTION 'Incomplete ClickBench batch';
                            END IF;
                        END LOOP;
                    END $$;
                    ANALYZE hits;
                    ANALYZE hits_sc_blocks;
                """)
                blocks = int(sample.psql(db, "SELECT count(*) FROM hits_sc_blocks;"))
                result = measure(db, info, queries, rows)
                trials.append({"rows": rows, "batch": batch, "blocks": blocks, "queries": result})
                start = rows
        print(json.dumps({"input_sha256": sample.HASHES["hits.tsv"], "archive": info, "trials": trials}))


if __name__ == "__main__":
    main()
