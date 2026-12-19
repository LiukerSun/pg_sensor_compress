"""Replay saved samples and check trigger boundaries without running a benchmark."""

import gzip
import hashlib
import json
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "ci"))
from clickbench_report import render


def archived():
    with gzip.open(ROOT / "docs/1.6/benchmarks/click.json.gz", "rt", encoding="utf8") as handle:
        return json.load(handle)


class ClickBenchReportTest(unittest.TestCase):
    def test_patch_release_sample(self):
        folder = ROOT / "docs/1.6.1/benchmarks"
        raw = (folder / "click.json.gz").read_bytes()
        self.assertEqual((folder / "SHA256SUMS").read_text().split(),
                         [hashlib.sha256(raw).hexdigest(), "click.json.gz"])
        data = json.loads(gzip.decompress(raw))
        self.assertEqual(data["archive"]["version"], "1.6.1")
        summary = render(data, "f" * 40)
        report = (folder / "README.md").read_text(encoding="utf8")
        for row in summary.splitlines():
            if row.startswith("| Q") or row.startswith("| **Sum"):
                self.assertIn(row.replace("Sum of medians", "合计"), report)

    def test_replay(self):
        data = archived()
        summary = render(data, "f" * 40)
        self.assertIn("sensor_compress 1.6", summary)
        self.assertIn("1518.428 | 2115.403 | 1815.387", summary)
        self.assertEqual(summary.count("| Q"), 43)

    def test_bad_input(self):
        cases = [
            lambda d: d["queries"].pop(),
            lambda d: d["queries"][5]["plain"].pop(),
            lambda d: d["queries"][3]["result_sha256"].update(on="wrong"),
            lambda d: d["queries"][30]["all_groups_sha256"].update(off="wrong"),
            lambda d: d["queries"][20]["median_ms"].update(plain=99999),
            lambda d: d["total_median_ms"].update(on=1.0),
            lambda d: d["final_backend_pids"].update(plain=-1),
            lambda d: d.update(serial=False),
        ]
        for corrupt in cases:
            data = archived()
            corrupt(data)
            with self.subTest(corrupt=corrupt), self.assertRaises(ValueError):
                render(data, "f" * 40)

    def test_only_manual_performance(self):
        workflows = ROOT / ".github/workflows"
        click = (workflows / "clickbench.yml").read_text(encoding="utf8")
        self.assertEqual(click.split("\non:\n", 1)[1].split("\n\n", 1)[0].strip(),
                         "workflow_dispatch:")
        self.assertIn("--suite clickbench --rounds 9 --serial", click)
        self.assertNotIn("secrets.", click)
        self.assertNotIn("id-token:", click)
        self.assertFalse((workflows / "aliyun-benchmark.yml").exists())
        release = (workflows / "release.yml").read_text(encoding="utf8")
        checks = (ROOT / "ci/check.sh").read_text(encoding="utf8")
        pg = (ROOT / "ci/pg18.sh").read_text(encoding="utf8")
        for disabled in ("performance.py", "performance.json", "performance.md",
                         "benchmarks/", "--suite clickbench"):
            self.assertNotIn(disabled, release + checks + pg)
        self.assertIn("build.json", release)
        self.assertIn("build.json", checks)
        self.assertIn("/ci/parity.py", checks)
        self.assertIn("installcheck", pg)
        self.assertIn("archive_roundtrip.py", pg)
        self.assertNotIn("GITHUB_RUN_NUMBER", release + checks + pg + click)
        self.assertIn("needs.verify.outputs.publish == 'true'", release)
