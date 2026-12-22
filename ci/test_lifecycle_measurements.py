"""Validate published 1.8.7 evidence offline. Never run performance tests in CI."""
import gzip
import json
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "benchmarks"))
from candidate_common import latency
from clickbench import sample


def load(name):
    with gzip.open(ROOT / "docs/1.8.7/benchmarks" / (name + ".json.gz")) as f:
        return json.load(f)


class LifecycleMeasurements(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.reference = load("click")
        cls.candidate = cls.reference["archive"]["module_sha256"]

    def measurements(self, name):
        raw = load(name)
        self.assertEqual(raw["suite"], name)
        self.assertLess(raw["start"], raw["end"])
        if name in ("compression", "mixed-click"):
            self.assertEqual(raw["input_sha256"], sample.HASHES["hits.tsv"])
            self.assertEqual(raw["revision"], sample.REV)
        else:
            self.assertEqual((raw["channels"], raw["hz"], raw["span"]), (399, 100, 24))
        return raw["results"]

    def test_column_trials(self):
        data = self.measurements("compression")
        self.assertEqual(set(data), {"balanced", "fast", "compact"})
        for mode, result in data.items():
            self.assertEqual(result["info"]["module_sha256"], self.candidate)
            self.assertEqual(result["digest"], self.reference["row_digest"])
            self.assertEqual(result["blocks"], 22)
            self.assertEqual(result["trials"], 22*105*2 if mode == "compact" else 0)
            for k in ("archive_ms", "wal", "payload", "compression_ns"):
                self.assertGreater(result[k], 0)
        self.assertEqual(data["balanced"]["block_digest"], self.reference["archive"]["block_digest"])
        self.assertGreaterEqual(data["compact"]["saved"], 0)
        self.assertEqual(data["balanced"]["payload"] - data["compact"]["payload"], data["compact"]["saved"])

    def test_waveforms(self):
        data = self.measurements("wave")
        self.assertEqual(set(data), {"direct", "previous", "staged", "point"})
        self.assertEqual(len(set(d["digest"] for d in data.values())), 1)
        for arm, result in data.items():
            expected = load("compare")["previous"]["module_sha256"] if arm == "previous" else self.candidate
            self.assertEqual(result["info"]["module_sha256"], expected)
            self.assertEqual(result["write"], latency(result["write_ms"]))
            self.assertEqual(len(result["write_ms"]), 168)
            self.assertGreater(result["wal"], 0)
            self.assertGreater(result["ingest"]["relation"], result["ingest"]["heap"])
            for name in (("replay", "cold_replay") if arm == "staged" else ("replay",)):
                self.assertEqual(set(result[name]), {"1", "10"})
                for times in result[name].values():
                    self.assertEqual(len(times), 21)
                    self.assertGreater(min(times), 0)
        self.assertEqual(sum(b["moved"] for b in data["staged"]["batches"]), 9576)
        self.assertGreater(data["staged"]["archive_wal"], 0)

    def test_paired_writes(self):
        paired = self.measurements("paired")
        waves = self.measurements("wave")
        self.assertEqual(set(paired), {"previous", "direct"})
        self.assertNotEqual(paired["direct"]["pid"], paired["previous"]["pid"])
        for arm, result in paired.items():
            self.assertEqual(result["digest"], waves[arm]["digest"])
            self.assertEqual(result["info"], waves[arm]["info"])
            self.assertEqual([len(times) for times in result["rounds"]], [168]*3)
            self.assertEqual(result["write"], latency([x for times in result["rounds"] for x in times]))

    def test_backlog(self):
        for wave in (True, False):
            data = self.measurements("mixed-wave" if wave else "mixed-click")
            self.assertEqual(set(data), {"paused", "continuous"})
            for arm, result in data.items():
                self.assertEqual(result["info"]["module_sha256"], self.candidate)
                self.assertEqual(len(set(result["pids"])), 3)
                self.assertEqual(result["digest"], result["expected_digest"])
                self.assertEqual(result["digest"], self.measurements("wave")["point"]["digest"]
                                 if wave else self.reference["row_digest"])
                rows = result["records"]
                pending = 0
                for i, r in enumerate(rows):
                    self.assertEqual(r["tick"], i)
                    self.assertLessEqual(r["start_s"], r["end_s"])
                    self.assertGreaterEqual(r["moved"], 0)
                    self.assertLessEqual(r["moved"], result["cap"])
                    self.assertEqual(r["archive_ms"] is None, arm == "paused" and 5 <= i <= 8)
                    if r["archive_ms"] is None:
                        self.assertEqual(r["moved"], 0)
                    pending += r["input"] - r["moved"]
                    self.assertEqual(r["pending"], pending)
                    self.assertEqual(r["alert"], pending > result["cap"])
                    self.assertEqual(r["oldest"] is None, pending == 0)
                    self.assertEqual(r["overdue_seconds"] is None, pending == 0)
                self.assertEqual(pending, 0)
                self.assertEqual(sum(r["moved"] for r in rows), 9576 if wave else 100000)
                self.assertEqual(result["layout"]["samples"], 957600 if wave else 100000)
                self.assertEqual(result["wal"], sum(r["wal"] for r in rows))
                self.assertGreater(result["wal"], 0)
                self.assertGreaterEqual(result["duration_s"], rows[-1]["end_s"])
                self.assertEqual(result["write"], latency([x for r in rows for x in r["write_ms"]]))
                self.assertEqual(result["read"], latency([x for r in rows[:20] for x in r["read_ms"]]))
                recovered = next(r for r in rows[9:] if r["pending"] <= result["unit"])
                self.assertAlmostEqual(result["catchup_s"], recovered["end_s"] - rows[9]["start_s"])
            self.assertGreater(data["paused"]["records"][8]["pending"], data["continuous"]["records"][8]["pending"])

    def test_rolling_cleanup(self):
        data = self.measurements("retention")
        self.assertEqual(data["info"]["module_sha256"], self.candidate)
        self.assertEqual(len(data["rounds"]), 3)
        for run in data["rounds"]:
            self.assertEqual(sum(b["blocks"] for b in run["batches"]), 1596)
            for batch in run["batches"]:
                self.assertTrue(0 < batch["blocks"] <= 400)
                self.assertEqual(batch["samples"], batch["blocks"] * 100)
                self.assertGreater(batch["cleanup_ms"], 0)
            self.assertGreater(run["cleanup_wal"], 0)
            for phase in ("before", "after", "vacuum", "refill"):
                sizes = run[phase]
                for key in ("indexes", "allocated", "device_free", "relation", "heap"):
                    self.assertGreater(sizes[key], 0)
                self.assertGreaterEqual(sizes["free_heap"], 0)
                self.assertLessEqual(sizes["free_heap"], sizes["heap"])
