"""Local unit checks for the benchmark protocol. No Docker or network required."""
from contextlib import ExitStack, redirect_stderr
import gzip
import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "benchmarks"))
from clickbench import sample
import sensor_workload


class SampleTest(unittest.TestCase):
    def test_numeric_versions(self):
        versions = ["1.6", "1.6.1", "1.8.9", "1.8.10", "2.0.0", "2.0.1"]
        self.assertEqual(sorted(reversed(versions), key=sample.version_tuple), versions)

    def test_hits_download_limits_ignored_range(self):
        prefix = gzip.compress(b"one\ntwo\nthree\n")
        with patch.object(sample.subprocess, "Popen") as start, \
                patch.object(sample, "ROWS", 2), patch.object(sample, "PREFIX_BYTES", len(prefix)):
            process = start.return_value.__enter__.return_value
            process.stdout.read.side_effect = io.BytesIO(prefix + b"extra").read
            process.returncode = 23  # curl reports a write error when the pipe closes
            self.assertEqual(sample.fetch_hits(), b"one\ntwo\n")
            process.stdout.read.assert_called_once_with(len(prefix))

    def test_bad_download_not_saved(self):
        with tempfile.TemporaryDirectory() as temp, \
                patch.object(sample, "HASHES", {str(Path(temp) / "queries.sql"): "wrong"}), \
                patch.object(sample.subprocess, "check_output", return_value=b"unexpected"):
            with self.assertRaisesRegex(ValueError, "Unexpected SHA-256"):
                sample.prepare()
            self.assertEqual(list(Path(temp).iterdir()), [])

    def test_group_limit_members(self):
        sessions = {"plain": Mock(), "on": Mock()}
        lines = [f"{k},2,1,0,12.0\n" for k in range(12)]
        for c in sessions.values():
            c.execute.return_value = "".join(lines).encode()
        query = {"stable": True, "limited_output": {"plain": "".join(lines[:10]),
                                                     "on": "".join(lines[2:])}}
        sql = "SELECT a FROM hits ORDER BY c DESC LIMIT 10;"
        with patch.object(sample, "ROWS", 12):
            sample.verify_group_limit(query, sessions, sql)
            self.assertEqual(query["limited_ranks"]["on"], list(range(2, 12)))
            for invalid in (lines[:9], lines[:9] + lines[:1], lines[:9] + ["99,2,1,0,12.0\n"]):
                query["limited_output"]["on"] = "".join(invalid)
                with self.assertRaisesRegex(ValueError, "LIMIT members"):
                    sample.verify_group_limit(query, sessions, sql)
            sessions["on"].execute.return_value = "".join(lines[:-1]).encode()
            with self.assertRaisesRegex(ValueError, "grouped values"):
                sample.verify_group_limit(query, sessions, sql)

    def test_integer_topn_members(self):
        sessions = {"plain": Mock(), "on": Mock()}
        counts = [457, 387, 352, 301, 285, 274, 274, 266, 254, 242, 230]
        rows = [f"{i},1,2,3,{c}\n" for i, c in enumerate(counts + [1] * (7071-len(counts)))]
        full = "".join(rows).encode()
        for conn in sessions.values():
            conn.execute.return_value = full
        members = rows[:10]
        members[5], members[6] = members[6], members[5]
        q = {"stable": True, "limited_output": {"plain": "".join(rows[:10]), "on": "".join(members)}}
        sql = "SELECT ClientIP FROM hits ORDER BY c DESC LIMIT 10;"
        sample.verify_integer_limit(q, sessions, sql)
        self.assertEqual(q["all_groups"], 7071)
        self.assertEqual(q["limited_counts"], counts)
        for bad in (rows[:9], rows[:9] + rows[10:11], rows[:9] + rows[8:9], rows[:10][::-1]):
            q["limited_output"]["on"] = "".join(bad)
            with self.assertRaisesRegex(ValueError, "LIMIT members"):
                sample.verify_integer_limit(q, sessions, sql)
        sessions["plain"].execute.return_value = full.replace(b",230\n", b",242\n")
        with self.assertRaisesRegex(ValueError, "boundary"):
            sample.verify_integer_limit(q, sessions, sql)

    def test_arguments(self):
        self.assertEqual(sample.arguments([]).rounds, 9)
        self.assertTrue(sample.arguments(["--include-on-demand"]).include_on_demand)
        self.assertTrue(sample.arguments(["--profile-scans", "--serial"]).profile_scans)
        self.assertTrue(sample.arguments(["--compare", "old", "--compare-on-demand",
                                          "--serial", "--profile-scans"]).compare_on_demand)
        args = sample.arguments(["--rounds", "11", "--candidate-version", "2.2",
                                 "--compare", "old", "--baseline-version", "2.0"])
        self.assertEqual((args.rounds, args.baseline_version, args.candidate_version), (11, "2.0", "2.2"))
        for options in (["--rounds", "8"], ["--baseline-version", "2.0"],
                        ["--compare-on-demand", "--serial", "--profile-scans"],
                        ["--compare", "old", "--compare-on-demand"],
                        ["--include-on-demand", "--compare", "old"],
                        ["--include-on-demand", "--toggle", sample.STATS],
                        ["--include-on-demand", "--suite", "projections"], ["--sample-memory"],
                        ["--compare", "old", "--toggle", sample.STATS], ["--profile-scans"],
                        ["--profile-scans", "--serial", "--suite", "projections"],
                        ["--profile-scans", "--serial", "--toggle", sample.STATS]):
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                sample.arguments(options)

    def test_dynamic_module(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            folder = root / "extension"
            folder.mkdir()
            (folder / "sensor_compress.control").touch()
            (folder / "sensor_compress.so").write_bytes(b"fixture")
            module = (folder / "sensor_compress").as_posix()
            with patch.object(sample, "psql", side_effect=[b"", b"2.0\n", module.encode()]) as psql:
                info = sample.install("db", root, None)
                self.assertEqual(info["version"], "2.0")
                self.assertEqual(info["module"], module)
                self.assertNotIn("VERSION", psql.call_args_list[0].args[1])
            with patch.object(sample, "psql", side_effect=[b"", b"2.1\n"]), self.assertRaises(ValueError):
                sample.install("db", root, "2.0")
            with patch.object(sample, "psql", side_effect=[b"", b"2.0\n", b"$libdir/sensor_compress"]):
                with self.assertRaises(ValueError):
                    sample.install("db", root, None)

    def test_same_session(self):
        with patch.object(sample.subprocess, "Popen") as start:
            session = sample.Session("db")
            tag = session.marker
            session.proc.stdout = io.BytesIO(
                b"first\r\nTime: 1.250 ms\r\n" + tag + b"42\r\n" +
                b"again\nTime: 0.050 ms\n" + tag + b"42\n" + tag + b"99\n")
            self.assertEqual(session.measure("SELECT 1;"), (1.25, b"first\n"))
            self.assertEqual(session.measure("SELECT 2;"), (0.05, b"again\n"))
            with self.assertRaisesRegex(RuntimeError, "backend changed"):
                session.execute("SELECT 3;")
            start.assert_called_once()

    def test_unknown_setting_rejected(self):
        with patch.object(sample, "Session") as session, ExitStack() as stack:
            session.return_value.execute.return_value = b""
            with self.assertRaisesRegex(ValueError, "registered boolean"):
                sample.connect(stack, "db", {"module": "fixture"}, "sensor_compress.unknown")

    def test_rotation_and_first_access(self):
        modes = ("plain", "off", "on")
        calls = []

        def arm(mode):
            def measure(query):
                calls.append(mode)
                value = 5 if mode == "plain" else 10
                return (1000 if calls.count(mode) == 1 else value), b'"a\nb",1\n'
            return Mock(measure=measure)

        result = sample.query_trial(1, {k: arm(k) for k in modes}, dict.fromkeys(modes, "q"), 9)
        self.assertEqual(calls[:9], ["plain", "off", "on", "off", "on", "plain", "on", "plain", "off"])
        self.assertEqual(result["first_ms"]["on"], 1000)
        self.assertEqual(result["on"], [10] * 9)
        self.assertEqual(result["result_rows"]["on"], 1)
        self.assertEqual(result["on_over_plain"], 2)
        self.assertTrue(result["off_on_equal"] and result["plain_on_equal"] and result["stable"])

    def test_physical_projection_workload(self):
        queries = list(sample.projections())
        self.assertEqual(len(queries), 4)
        for q, width in zip(queries, [1, 3, 10, 105]):
            cols = q.split(" FROM ")[0][7:]
            self.assertEqual(105 if cols == "*" else len(cols.split(",")), width)
            self.assertNotIn("LIMIT", q)
            self.assertEqual(q.split(" WHERE ")[1].split(" ORDER BY ")[0],
                             queries[0].split(" WHERE ")[1].split(" ORDER BY ")[0])

    def test_sensor_workload(self):
        end = "2026-01-01 00:00:00"
        queries = sensor_workload.scenarios("events_all", end)
        self.assertEqual(set(queries), {"last_hour", "history_hour", "one_year",
                                        "compare_devices", "group_by_device"})
        for sql in queries.values():
            self.assertIn("FROM events_all", sql)
            self.assertIn("ORDER BY", sql)
        statements = sensor_workload.inserts("ingest", end, 100, 1, 2)
        self.assertEqual(len(statements), 2)
        self.assertIn("VALUES (101,", statements[1])
        self.assertEqual(sensor_workload.latency(list(range(1, 101)))["p99_ms"], 99)
