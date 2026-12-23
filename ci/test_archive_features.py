"""Check the published PG18 measurements without timing anything in CI."""
import gzip
import hashlib
import json
from pathlib import Path
from statistics import median
import unittest

from clickbench_report import render


FOLDER = Path(__file__).resolve().parents[1] / "docs/2.0.0/benchmarks"


def report_file(name):
    with gzip.open(FOLDER / (name + ".json.gz"), "rt", encoding="utf8") as f:
        return json.load(f)


class FeatureMeasurements(unittest.TestCase):
    def test_clickbench(self):
        sample = report_file("click")
        self.assertEqual(sample["archive"]["version"], "2.0.0")
        self.assertEqual(render(sample, "f" * 40).count("| Q"), 43)

    def test_paired_writes(self):
        expected = {name: digest for digest, name in
                    (line.split() for line in (FOLDER / "SHA256SUMS").read_text().splitlines())}
        self.assertEqual(expected, {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                                    for p in FOLDER.glob("*.json.gz")})
        paired = report_file("paired")
        self.assertEqual(len(paired["results"]), 32)
        for pair in paired["results"]:
            self.assertEqual(set(pair), {"1.8.9", "2.0.0"})
            for measurements in pair.values():
                for key in ("single", "batch"):
                    self.assertEqual(len(measurements[key]), 60)
                    self.assertGreater(min(measurements[key]), 0)
        mixed = report_file("sensors")
        self.assertEqual(mixed["archive"]["version"], "2.0.0")
        self.assertEqual(mixed["after"]["rows"] - mixed["before"]["rows"], 100000)

    def test_storage_and_table_footprint(self):
        report = report_file("features")
        results = report["results"]
        self.assertEqual(report["rows"], 100000)
        self.assertEqual(report["rounds"], 14)
        base = {"readings", "readings_sc_blocks"}
        keys = {"readings_sc_keys"}
        acl = {"readings_sc_acl"}
        latest = {"readings_latest"}
        extras = {"previous": set(), "default": set(), "project": acl,
                  "plain_keys": keys, "dedup": keys, "latest": latest,
                  "all": keys | acl | latest}
        self.assertEqual(set(results), set(extras))
        baseline = results["previous"][0]
        for arm, trials in results.items():
            self.assertEqual(len(trials), report["rounds"])
            for trial in trials:
                self.assertEqual(set(trial["tables_bytes"]), base | extras[arm])
                for key in ("payload_md5", "payload_bytes", "raw_bytes"):
                    self.assertEqual(trial[key], baseline[key])
                queries = {"latest", "history"} if latest <= extras[arm] else {"history"}
                self.assertEqual(set(trial["reads"]), queries)
                for timing in (trial["single"], trial["batch"], *trial["reads"].values()):
                    self.assertGreater(timing["median_ms"], 0)
                    self.assertGreaterEqual(timing["p95_ms"], timing["median_ms"])
        for old, default in zip(results["previous"], results["default"]):
            self.assertEqual(old["tables_bytes"], default["tables_bytes"])

        def key_bytes(arm):
            return median(t["tables_bytes"]["readings_sc_keys"] for t in results[arm])

        self.assertLess(key_bytes("dedup"), key_bytes("plain_keys"))
