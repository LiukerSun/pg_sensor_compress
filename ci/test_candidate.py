"""Fast checks of the reproducible parts of the candidate benchmarks."""
from contextlib import redirect_stderr, redirect_stdout
import gzip
import io
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "benchmarks"))
import candidate_memory as memory
import candidate_mixed as mixed
import candidate_scale as scale
from candidate_common import latency
from check_candidate import verify
from process_memory import simultaneous_peak


class CandidateChecks(unittest.TestCase):
    def test_sql_version(self):
        for module in (scale, memory, mixed):
            self.assertIsNone(module.arguments([]).candidate_version)
            for version in ("1.5", "1.6", "1.6.1"):
                self.assertEqual(module.arguments(["--candidate-version", version]).candidate_version,
                                 version)

    def test_query_shape(self):
        for size in (10, 1000000, 10000000, 100000000):
            statements = scale.scenarios(size)
            self.assertIn(str(scale.EPOCH+size//10), statements["empty"])
            self.assertIn("device=1", statements["window"])
            self.assertIn("avg(reading)", statements["aggregate"])

    def test_bounds(self):
        cases = [(scale, ["--rows", "100", "50"]), (scale, ["--rounds","8"]),
                 (memory, ["--clients","0"]), (memory, ["--budgets","-1"]),
                 (mixed, ["--move-batch","100001"]), (mixed, ["--write-hz","0"]),
                 (mixed, ["--writers","0"]), (mixed, ["--writers","17"]),
                 (mixed, ["--reserve-gib","1"]), (mixed, ["--reserve-gib","-1"])]
        for module, argv in cases:
            with self.subTest(argv=argv), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                module.arguments(argv)

    def test_closed_form_prefix(self):
        for seed in (101, 160, 199):
            for n in (seed, seed+1, seed+99, 1374):
                ids = list(range(1,n+1))
                old = [i for i in ids if i <= seed or i%5 == 0]
                correct = [n, len(ids), sum(ids), len(old), -sum(i for i in old if i%16 == 1)]
                self.assertEqual(mixed.expected_read(n,seed), correct)
                result = ",".join(map(str, correct)).encode()
                self.assertEqual(mixed.check_read(result,seed), n)
                with self.assertRaises(ValueError):
                    mixed.check_read(result+b"0",seed)

    def test_intersection_counts_each_millisecond_once(self):
        write = [(0,5),(9,10)]
        read = [(2,12)]
        movers = [(0,3),(2,4),(8,12)]
        self.assertEqual(mixed.concurrent_ms([write,read,movers]),3)
        self.assertEqual(mixed.concurrent_ms([write,read,[(5,9)]]),0)

    def test_peaks_use_simultaneous_samples(self):
        samples = [{"processes": [(1,), (9,)]}, {"processes": [(10,), (2,)]}]
        self.assertEqual(simultaneous_peak(samples,0),12)
        self.assertEqual(memory.overlap([(0,1),(1,3),(1,2)]),2)

    def test_quantiles(self):
        samples = list(range(1,101))
        result = latency(samples)
        self.assertEqual((result["median_ms"],result["p95_ms"],result["p99_ms"]), (50.5,95,99))
        with self.assertRaises(ValueError):
            latency([])

    def test_unfinished_results_fail(self):
        with self.assertRaises(ValueError):
            verify({"status":"running"})
        with self.assertRaises(ValueError):
            verify({"status":"complete","rounds":9,"levels":[],"targets":[1000000]})
        with self.assertRaises(ValueError):
            verify({"status":"complete","rounds":9,"phases":[]})

    def test_recorded_candidate_runs(self):
        root = Path(__file__).resolve().parents[1] / "docs/1.5/benchmarks/candidate"
        for name in ("scale", "mixed", "mixed-pressure", "memory", "memory-pressure", "memory-loop"):
            with self.subTest(name=name), redirect_stdout(io.StringIO()):
                with gzip.open(root / (name + ".json.gz"), "rt", encoding="utf8") as data:
                    verify(json.load(data))


if __name__ == "__main__":
    unittest.main()
