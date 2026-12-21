"""Recompute 1.8.4 resource evidence without imposing machine-specific timings."""
import gzip
import json
from pathlib import Path
from statistics import median
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "benchmarks"))
from clickbench import resources as bench
from clickbench import sample


def load(name):
    path = ROOT / "docs/1.8.4/benchmarks" / (name + ".json.gz")
    return json.loads(gzip.decompress(path.read_bytes()))


class ResourceEvidence(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.main = load("click")
        cls.cache = load("cache-memory")

    def test_inputs(self):
        for key in ("parallel", "parallel-1000", "cache-memory", "recovery"):
            report = load(key)
            self.assertEqual(report["hashes"], sample.HASHES)
            self.assertEqual(report["revision"], sample.REV)
            self.assertEqual(report["row_digest"], self.main["row_digest"])
            self.assertEqual(report["rows"], sample.ROWS)
            module = report.get("module", report.get("archive"))
            self.assertEqual(module["module_sha256"], self.main["archive"]["module_sha256"])

    def test_workers(self):
        for name, blocks in (("parallel", 250), ("parallel-1000", 1000)):
            data = load(name)
            self.assertEqual(data["blocks"], blocks)
            self.assertEqual(data["cancel"], dict(sqlstate="57014", workers_exited=True, retry=True))
            self.assertGreater(data["spill"]["temp_blocks"], 0)
            self.assertEqual(set(map(int, data["scans"])), {1, 6, 20, 21, 23, 24, 28, 29})
            for number, scan in data["scans"].items():
                q = scan["trial"]
                expected = self.main["queries"][int(number)-1]["result_sha256"]["plain"]
                self.assertTrue(q["stable"])
                self.assertEqual(scan["native_sha256"], expected)
                for k, cap in zip(("plain", "one", "two", "on", "limited"), (0, 1, 2, 4, 4)):
                    self.assertEqual(q["result_sha256"][k], expected)
                    self.assertEqual(len(q[k]), 9)
                    self.assertEqual(median(q[k]), q["median_ms"][k])
                    p = scan["probes"][k]
                    plan = list(bench.nodes(p["plan"]["Plan"]))
                    for label in ("planned", "launched"):
                        self.assertEqual(p[label], max(n.get("Workers " + label.title(), 0) for n in plan))
                    self.assertLessEqual(p["planned"], cap)
                    if k == "limited":
                        self.assertEqual(p["launched"], 0)
                    for label, pos in (("private_peak", 2), ("pss_peak", 3)):
                        self.assertEqual(p[label], max(sum(s[pos]) for s in p["samples"]))
                    if number == "21":
                        self.assertEqual(p["planned"], cap)
                        self.assertEqual(p["launched"], 0 if k == "limited" else cap)
                        reader, = (n for n in plan if n.get("Function Name") == "_archive_project")
                        self.assertEqual(reader["Actual Loops"], blocks)
                        work = [w["Actual Loops"] for w in reader.get("Workers", [])]
                        self.assertLessEqual(sum(work), blocks)
                        self.assertLessEqual(len(work), p["launched"])

    def test_ingest(self):
        for name in ("parallel", "parallel-1000"):
            data = load(name)
            for mode in ("idle", "serial", "parallel"):
                v = data["ingest"][mode]
                self.assertEqual(v["sha256"], data["row_digest"])
                writes = v["inserts"]
                self.assertEqual(len(writes), 80)
                self.assertEqual(len({x["pid"] for x in writes}), 2)
                self.assertEqual(bench.latency([x["ms"] for x in writes]), v["write_latency"])
                seconds = max(w["end"] for w in writes) - min(w["start"] for w in writes)
                self.assertAlmostEqual(v["rows_per_second"], 4000 / seconds)
                self.assertEqual(len(v["reads"]), 0 if mode == "idle" else 9)
                overlap = sum(any(r["start"] < w["end"] and w["start"] < r["end"]
                                  for r in v["reads"]) for w in writes)
                self.assertEqual(v["concurrent_commits"], overlap)
                self.assertEqual(overlap > 0, mode != "idle")
                self.assertEqual(mode == "parallel", any(w["start"] <= s["at"] <= w["end"]
                                 for w in writes for s in v["workers"] if s["pids"]))

    def test_cache(self):
        self.assertEqual(self.cache["v15"]["version"], "1.5")
        self.assertEqual(set(map(int, self.cache["cache"])), set(bench.CACHE_QUERIES))
        for number, arms in self.cache["cache"].items():
            expected = self.main["queries"][int(number)-1]["result_sha256"]["plain"]
            self.assertEqual(set(arms), set(bench.CACHE_MB))
            self.assertEqual(len({a["first"]["pid"] for a in arms.values()}), len(arms))
            for k, arm in arms.items():
                trials = arm["trials"]
                self.assertEqual(len(trials), 9)
                self.assertEqual(arm["latency"], bench.latency([row["ms"] for row in trials]))
                for row in [arm["first"], *trials]:
                    self.assertEqual(row["sha256"], expected)
                    self.assertEqual(row["pid"], arm["first"]["pid"])
                    self.assertLessEqual(row.get("cache_bytes", 0), bench.CACHE_MB[k] * 2**20)
                self.assertEqual(len(arm["replays"]), 9)
                for replay in arm["replays"]:
                    self.assertEqual(replay["output"]["Format"], "text")
                    if k != "plain":
                        m = replay["metrics"]
                        bench.check_metrics(m, bench.CACHE_MB[k] * 1024)
                        if k in ("off", "tiny", "on"):
                            for phase in ("slice", "lookup", "compare", "decompress", "restore", "emit", "filter"):
                                self.assertGreaterEqual(m["timing_ns"][phase], 0)
            self.assertTrue(all(t["hits"] == 22 and not t["misses"] for t in arms["on"]["trials"]))
        for arm in self.cache["executor"].values():
            self.assertEqual(len(arm["pairs"]), 9)
            for pair in arm["pairs"]:
                for a in pair.values():
                    self.assertEqual(a["metrics"]["emitted_rows"], sample.ROWS)
                    self.assertEqual(a["metrics"]["filter_input_rows"], 0)
            for k, a in arm["pairs"][-1].items():
                reader, = (n for n in bench.nodes(a["plan"]["Plan"]) if n["Node Type"] == "Function Scan")
                self.assertEqual(k == "filter", "Filter" in reader)

    def test_budgets(self):
        self.assertGreater(self.cache["oversize"]["oversize_bypasses"], 0)
        self.assertEqual(self.cache["oversize"]["cache_bytes"], 0)
        self.assertEqual(set(self.cache["memory"]), {"1", "4", "8", "16"})
        for number, data in self.cache["memory"].items():
            self.assertTrue(data["disconnected"])
            self.assertEqual(len(set(data["pids"])), int(number))
            self.assertEqual(len(data["after_clear"]), int(number))
            self.assertGreaterEqual(len(data["waves"]), 12)
            for w in data["waves"]:
                self.assertEqual([c["pid"] for c in w["clients"]], data["pids"])
                self.assertGreater(min(c["end"] for c in w["clients"]) - max(c["start"] for c in w["clients"]), 0)
                for c, mb in zip(w["clients"], data["budgets_mib"]):
                    bench.check_metrics(dict(c, cache_limit_bytes=mb*2**20), mb*1024)
                    self.assertEqual(c["cache_bytes"], c["context_bytes"])
                self.assertEqual(w["private_peak"], bench.simultaneous_peak(w["samples"], 0))
                self.assertEqual(w["pss_peak"], bench.simultaneous_peak(w["samples"], 3))

    def test_recovery(self):
        r = load("recovery")
        self.assertTrue(r["disconnected"])
        self.assertEqual(len(r["cycles"]), 24)
        for n, digest in r["reference"].items():
            self.assertEqual(digest, self.main["queries"][int(n)-1]["result_sha256"]["plain"])
        for cycle in r["cycles"]:
            self.assertEqual(cycle["remaining"], [0]*4)
            self.assertEqual(len(cycle["after"]), 4)
            self.assertGreater(cycle["clients"][1]["evictions"], 0)
            for c, mb in zip(cycle["clients"], r["budgets_mib"]):
                self.assertLessEqual(c["cache_bytes"], c["cache_peak_bytes"])
                self.assertLessEqual(c["cache_peak_bytes"], mb*2**20)
                self.assertGreater(c["regexp_hits"], 0)
