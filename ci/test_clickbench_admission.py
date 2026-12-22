"""Replay published 1.8.5 ClickBench data without starting PostgreSQL."""
from datetime import datetime
import gzip
import hashlib
import json
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "benchmarks"))
from clickbench import resources, sample, soak
from process_memory import simultaneous_peak


def load(stem):
    path = ROOT / "docs/1.8.5/benchmarks" / (stem + ".json.gz")
    return json.loads(gzip.decompress(path.read_bytes()))


class AdmissionEvidence(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.main = load("click")
        cls.admission = load("admission")

    def verify_identity(self, data, *, installed=False):
        self.assertEqual(data["revision"], sample.REV)
        self.assertEqual(data["hashes"], sample.HASHES)
        self.assertEqual(data["rows"], sample.ROWS)
        self.assertEqual(data["row_digest"], self.main["row_digest"])
        candidate = data.get("archive", data.get("module"))
        if installed:
            self.assertEqual(candidate["version"], "1.8.5")
            self.assertEqual(candidate["module_sha256"], data["environment"]["module_sha256"])
        else:
            self.assertEqual(candidate["module_sha256"], self.main["archive"]["module_sha256"])
        if "archive" in data:
            self.assertEqual(candidate["block_digest"], self.main["archive"]["block_digest"])
            for q, value in data["query_sha256"].items():
                self.assertEqual(value, self.main["queries"][int(q)-1]["result_sha256"]["plain"])

    def test_rotation(self):
        d = self.admission
        self.verify_identity(d)
        self.assertEqual(set(map(int, d["query_sha256"])), set(resources.CACHE_QUERIES))
        self.assertEqual(set(d["hot"]), {"on", "off", "previous"})
        self.assertEqual(d["previous"]["module_sha256"], load("compare")["previous"]["module_sha256"])
        self.assertEqual(d["previous"]["block_digest"], d["archive"]["block_digest"])
        self.assertEqual(set(d["rotation"]), {"1", "4", "8", "16"})
        for count, arms in d["rotation"].items():
            self.assertEqual(set(arms), {"previous", "off", "on"})
            for key, run in arms.items():
                self.assertEqual(len(set(run["pids"])), int(count))
                self.assertEqual(len(run["waves"]), 12)
                self.assertEqual(len(run["baseline"]), int(count))
                self.assertEqual(len(run["after_clear"]), int(count))
                self.assertTrue(run["disconnected"])
                for t, wave in enumerate(run["waves"]):
                    rows = wave["clients"]
                    self.assertEqual([r["pid"] for r in rows], run["pids"])
                    overlap = min(r["end"] for r in rows) - max(r["start"] for r in rows)
                    self.assertGreater(overlap, 0)
                    self.assertAlmostEqual(wave["overlap_ms"], overlap*1000)
                    self.assertEqual(wave["private_peak"], simultaneous_peak(wave["samples"], 0))
                    self.assertEqual(wave["pss_peak"], simultaneous_peak(wave["samples"], 3))
                    for i, row in enumerate(rows):
                        mb = (32, 0, 1, 8)[i % 4]
                        self.assertEqual(run["budgets_mib"][i], mb)
                        self.assertEqual(row["query"], resources.CACHE_QUERIES[(t+i) % 4])
                        self.assertEqual(row["sha256"], d["query_sha256"][str(row["query"])])
                        self.assertEqual(row["context_bytes"], row["cache_bytes"])
                        resources.check_metrics(dict(row, cache_limit_bytes=mb*2**20), mb*1024)
                        self.assertEqual(row["hits"] + row["misses"], 22 if mb else 0)
                        if key in ("on", "off"):
                            self.assertEqual(row["misses"], row["cache_admissions"] + row["admission_skips"])
                            self.assertEqual(row["admission_skips"] == 0, row["skipped_copy_bytes"] == 0)
                            if key == "off" or not mb:
                                self.assertEqual(row["admission_skips"], 0)
                        if mb == 32 and t >= 3:
                            self.assertEqual(row["hits"], 22)

    def test_displacements_and_hot_data(self):
        arms = self.admission["rotation"]["16"]

        def total(arm, field):
            r = arms[arm]
            return sum(c[field] for w in r["waves"] for c, mb in zip(w["clients"], r["budgets_mib"])
                       if mb in (1, 8))

        self.assertEqual(total("previous", "evictions"), 2004)
        self.assertEqual(total("off", "evictions"), total("previous", "evictions"))
        self.assertEqual(total("off", "hits"), total("previous", "hits"))
        self.assertEqual(total("off", "hits"), 0)
        self.assertGreater(total("on", "hits"), total("off", "hits"))
        self.assertLess(total("on", "evictions"), total("previous", "evictions") / 5)
        self.assertGreater(total("on", "admission_probes"), 0)
        self.assertLess(total("on", "cache_copy_bytes"), total("off", "cache_copy_bytes"))
        for arm, scans in self.admission["hot"].items():
            self.assertEqual([s["query"] for s in scans], [5, 5, 6, 21, 34, 5, 5, 5, 5])
            self.assertEqual(len({s["pid"] for s in scans}), 1)
            for scan in scans:
                self.assertEqual(scan["sha256"], self.admission["query_sha256"][str(scan["query"])])
                resources.check_metrics(scan["metrics"], 1024)
            self.assertEqual(scans[1]["metrics"]["hits"], 22)
            self.assertEqual(scans[5]["metrics"]["hits"], 22 if arm == "on" else 0)

    def test_mixed(self):
        d = load("mixed")
        self.verify_identity(d)
        self.assertEqual(d["blocks"], 960)
        self.assertEqual(list(d["ingest"]), ["0", "1", "2"])
        for i, groups in enumerate(d["ingest"].values()):
            self.assertEqual(list(groups), sample.rotated(("idle", "serial", "parallel"), i))
            for k, g in groups.items():
                self.assertEqual(g["sha256"], d["row_digest"])
                self.assertEqual(len(g["inserts"]), 80)
                self.assertEqual(len({w["pid"] for w in g["inserts"]}), 2)
                span = max(w["end"] for w in g["inserts"]) - min(w["start"] for w in g["inserts"])
                self.assertAlmostEqual(g["rows_per_second"], 4000/span)
                self.assertEqual(len(g["reads"]), 0 if k == "idle" else 9)
                self.assertEqual(resources.latency([w["ms"] for w in g["inserts"]]), g["write_latency"])
                overlap = sum(any(r["start"] < w["end"] and w["start"] < r["end"]
                                  for r in g["reads"]) for w in g["inserts"])
                self.assertEqual(g["concurrent_commits"], overlap)
                self.assertEqual(overlap > 0, k != "idle")
                self.assertEqual(k == "parallel", any(w["start"] <= s["at"] <= w["end"]
                                 for w in g["inserts"] for s in g["workers"] if s["pids"]))

    def verify_checkpoints(self, d, *, installed=False):
        self.verify_identity(d, installed=installed)
        self.assertEqual(d["budgets_mib"], list(soak.BUDGETS))
        self.assertEqual(len(set(d["pids"])), len(soak.BUDGETS))
        self.assertEqual(d["duration_s"], 7200)
        self.assertEqual(d["interval_s"], 2)
        self.assertEqual(set(map(int, d["query_sha256"])), set(soak.QUERIES))
        self.assertEqual(d["checkpoints"][0]["cycles"], 1)
        prev = None
        for point in d["checkpoints"]:
            self.assertEqual(len(point["memory"]), len(soak.BUDGETS))
            self.assertEqual(len(point["clients"]), len(soak.BUDGETS))
            self.assertEqual(len(point["contexts"]), len(soak.BUDGETS))
            self.assertTrue(all(len(row) == 4 and min(row) > 0 for row in point["memory"]))
            if prev:
                self.assertGreater(point["elapsed_s"], prev["elapsed_s"])
                self.assertGreater(point["cycles"], prev["cycles"])
                self.assertGreaterEqual(point["max_start_gap_s"], prev["max_start_gap_s"])
            for i, c in enumerate(point["clients"]):
                mb = d["budgets_mib"][i]
                self.assertEqual(c["hits"] + c["misses"], point["cycles"] * 110 if mb else 0)
                self.assertEqual(c["misses"], c["admission_skips"] + c["cache_admissions"])
                self.assertEqual(c["entries"], c["cache_admissions"]-c["evictions"])
                self.assertEqual(c["cache_bytes"], c["vector_cache_bytes"]+c["tuple_cache_bytes"])
                self.assertLessEqual(c["cache_bytes"], c["peak_bytes"])
                self.assertLessEqual(c["peak_bytes"], mb*2**20)
                self.assertLessEqual(c["cache_bytes"], point["contexts"][i])
                if prev:
                    for field in soak.COUNTERS:
                        self.assertGreaterEqual(c[field], prev["clients"][i][field])
            prev = point
        self.assertGreater(prev["clients"][1]["misses"], prev["clients"][1]["hits"])
        self.assertEqual(prev["clients"][3]["misses"], d["checkpoints"][0]["clients"][3]["misses"])
        return prev

    def test_continuous_clickbench_rotation(self):
        # The same v1.8.5 source on an independent x86-64 package runner.
        raw = gzip.decompress((ROOT / "docs/1.8.6/benchmarks/soak.json.gz").read_bytes())
        self.assertEqual(hashlib.sha256(raw).hexdigest(),
                         "7f619ac7a209cfa9994c8b650a7420999a9650647ad851cb0f892b8d63c3426e")
        d = json.loads(raw)
        last = self.verify_checkpoints(d, installed=True)
        self.assertTrue(soak.continuous(d))
        self.assertEqual(last["cycles"], d["cycles"])
        self.assertEqual(d["verified_queries"], d["cycles"] * len(soak.QUERIES) * len(soak.BUDGETS))
        self.assertEqual(len(d["checkpoints"]), 121)
        for key in ("after_clear", "second_clear"):
            self.assertEqual([r["cache_bytes"] for r in d[key]], [0]*4)
        self.assertEqual([r["cache_bytes"] > 0 for r in d["refill"]], [False, True, True, True])

    def test_soak_with_gaps(self):
        for name in ("soak-with-gap", "soak-with-gap-2"):
            with self.subTest(name=name):
                d = load(name)
                last = self.verify_checkpoints(d)
                self.assertEqual(last["elapsed_s"], d["elapsed_s"])
                self.assertEqual(last["cycles"], d["cycles"])
                self.assertGreaterEqual(d["elapsed_s"], d["duration_s"])
                self.assertEqual(d["verified_queries"], d["cycles"] * len(soak.QUERIES) * len(soak.BUDGETS))
                self.assertTrue(d["disconnected"])
                for k in ("after_clear", "second_clear"):
                    self.assertEqual([s["cache_bytes"] for s in d[k]], [0]*4)
                self.assertEqual(d["refill"][0]["cache_bytes"], 0)
                self.assertTrue(all(r["cache_bytes"] > 0 for r in d["refill"][1:]))
                wall = datetime.fromisoformat(d["ended"]) - datetime.fromisoformat(d["started"])
                self.assertGreater(wall.total_seconds() - d["elapsed_s"], 3600)
                self.assertGreater(last["max_start_gap_s"], 60)
                self.assertFalse(soak.continuous(d))

    def test_interrupted_checkpoint(self):
        d = load("soak-partial")
        last = self.verify_checkpoints(d)
        self.assertLess(last["elapsed_s"], d["duration_s"])
        self.assertGreater(last["max_start_gap_s"], 60)
        self.assertNotIn("after_clear", d)
        self.assertFalse(soak.continuous(d))

    def test_timing_classifier(self):
        # Unit fixture for the two clocks, separate from measured evidence.
        point = dict(at="2026-01-01T00:01:00+00:00", elapsed_s=60, max_start_gap_s=2.1)
        report = dict(started="2026-01-01T00:00:00+00:00", ended=point["at"], elapsed_s=60,
                      duration_s=60, interval_s=2, checkpoints=[point], disconnected=True)
        self.assertTrue(soak.continuous(report))
        self.assertFalse(soak.continuous(dict(report, ended="2026-01-01T00:10:00+00:00")))
        self.assertFalse(soak.continuous(dict(report, duration_s=120)))
        self.assertFalse(soak.continuous(dict(report, checkpoints=[dict(point, max_start_gap_s=5)])))
        self.assertFalse(soak.continuous(dict(report, checkpoints=[
            dict(point, at="2026-01-01T00:01:30+00:00")])))
