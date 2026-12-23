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
    def test_published_tables(self):
        for version in ("1.6.1", "1.7.0", "1.8.0", "1.8.1", "1.8.2", "1.8.3", "1.8.4", "1.8.5", "1.8.6", "1.8.7", "1.8.8", "1.8.9", "1.8.10"):
            with self.subTest(version=version):
                folder = ROOT / "docs" / version / "benchmarks"
                raw = (folder / "click.json.gz").read_bytes()
                expected = {name: digest for digest, name in
                            (line.split() for line in (folder / "SHA256SUMS").read_text().splitlines())}
                self.assertEqual(expected, {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                                            for p in folder.glob("*.json.gz")})
                data = json.loads(gzip.decompress(raw))
                self.assertEqual(data["archive"]["version"], version)
                summary = render(data, "f" * 40)
                report = (folder / "README.md").read_text(encoding="utf8")
                self.assertEqual(summary.count("| Q"), 43)
                for row in summary.splitlines():
                    if row.startswith("| Q") or row.startswith("| **Sum"):
                        self.assertIn(row.replace("Sum of medians", "合计"), report)

    def check_version_comparison(self, previous, version, *, on_demand=False):
        folder = ROOT / "docs" / version / "benchmarks"
        name = "demand.json.gz" if on_demand else "compare.json.gz"
        raw = gzip.decompress((folder / name).read_bytes())
        versions = json.loads(raw)
        current = json.loads(gzip.decompress((folder / "click.json.gz").read_bytes()))
        self.assertEqual(versions.get("compare_on_demand", False), on_demand)
        self.assertEqual(versions["previous"]["version"], previous)
        self.assertEqual(versions["archive"]["version"], version)
        for key in ("module_sha256", "block_digest", "total_bytes", "metadata_bytes"):
            self.assertEqual(versions["archive"][key], current["demand" if on_demand else "archive"][key])
        self.assertEqual(versions["row_digest"], current["row_digest"])
        self.assertEqual(versions["previous"]["total_bytes"], versions["archive"]["total_bytes"])
        summary = render(versions, "f" * 40)
        report = (folder / "README.md").read_text(encoding="utf8")
        for row in summary.splitlines():
            if row.startswith("| Q") or row.startswith("| **Sum"):
                self.assertIn(row.replace("Sum of medians", "合计"), report)
        return raw, versions

    def test_integer_topn_buffers(self):
        folder = ROOT / "docs/1.8.10/benchmarks"
        for name in ("click", "compare", "demand"):
            def read(suffix):
                with gzip.open(folder / (name + suffix + ".json.gz")) as f:
                    return json.load(f)

            primary, small = read(""), read("-16mb")
            for result, buffers in ((primary, "16384"), (small, "2048")):
                self.assertEqual(result["settings"]["shared_buffers"], buffers)
                self.assertEqual(result["settings"]["work_mem"], "4096")
                self.assertEqual(result["settings"]["block_size"], "8192")
                render(result, "f" * 40)
            self.assertEqual(primary["row_digest"], small["row_digest"])
            for arm in ("archive", "previous", "demand"):
                if arm in primary:
                    for key in ("version", "module_sha256", "block_digest", "total_bytes", "metadata_bytes"):
                        self.assertEqual(primary[arm][key], small[arm][key])

    def test_repeat_integer_topn(self):
        folder = ROOT / "docs/1.8.10/benchmarks"
        runs = []
        for name in ("demand", "demand-repeat"):
            with gzip.open(folder / (name + ".json.gz")) as f:
                data = json.load(f)
            self.assertTrue(data["compare_on_demand"])
            render(data, "f" * 40)
            runs.append(data)
        for key in ("row_digest", "settings", "input_sha256"):
            self.assertEqual(runs[0][key], runs[1][key])
        for arm in ("previous", "archive"):
            for key in ("version", "module_sha256", "block_digest", "total_bytes", "metadata_bytes"):
                self.assertEqual(runs[0][arm][key], runs[1][arm][key])

    def test_integer_topn(self):
        for demand in (False, True):
            raw, run = self.check_version_comparison("1.8.9", "1.8.10", on_demand=demand)
            self.assertEqual(run["settings"]["work_mem"], "4096")
            for corrupt in [
                lambda q: q[32]["scan_metrics"]["on"].update(topn_groups=99999),
                lambda q: q[32]["scan_metrics"]["on"].update(topn_peak_bytes=4194305),
                lambda q: q[32]["scan_metrics"]["on"].update(topn_fallbacks=1),
                lambda q: q[32]["group_plans"]["on"]["Plan"].update(Plans=[]),
                lambda q: q[32]["limited_ranks"].update(on=[0]*10),
                lambda q: q[35]["scan_metrics"]["on"].update(topn_output_rows=10),
                lambda q: q[35]["group_plans"].pop("previous"),
                lambda q: q[35].update(all_groups=7070),
                lambda q: q[35]["all_groups_sha256"].update(on="wrong"),
                lambda q: q[35]["limited_output"].update(on="wrong"),
                lambda q: q[35]["limited_counts"].pop(),
                lambda q: q[28]["complete_sha256"].update(previous="wrong"),
            ]:
                data = json.loads(raw)
                corrupt(data["queries"])
                with self.assertRaises(ValueError):
                    render(data, "f" * 40)

    def test_block_preaggregation(self):
        for demand in (False, True):
            raw, run = self.check_version_comparison("1.8.8", "1.8.9", on_demand=demand)
            self.assertEqual(run["settings"]["work_mem"], "4096")
            for corrupt in [
                lambda d: d["queries"][4]["scan_metrics"]["on"].update(group_distinct_blocks=0),
                lambda d: d["queries"][8]["scan_metrics"]["on"].update(group_output_rows=7255),
                lambda d: d["queries"][9]["complete_sha256"].update(previous="wrong"),
                lambda d: d["queries"][11]["group_plans"]["on"]["Plan"].update(Plans=[]),
                lambda d: d["queries"][14]["scan_metrics"]["on"].update(group_peak_bytes=524289),
                lambda d: d["queries"][18]["scan_metrics"]["on"].update(group_budget_stops=1),
                lambda d: d["queries"][27].update(complete_rows=0),
                lambda d: d["queries"][28]["scan_metrics"]["on"].update(regexp_calls=96947),
                lambda d: d["queries"][32]["group_plans"].pop("previous"),
                lambda d: d["queries"][33]["scan_metrics"]["on"].update(dense_text_reuses=0),
                lambda d: d["queries"][34]["scan_metrics"]["on"].update(group_repeated_rows=0),
                lambda d: d["high_cardinality"]["on"]["metrics"].update(group_passthrough_rows=100000),
                lambda d: d["high_cardinality"]["on"].update(sha256="wrong"),
            ]:
                data = json.loads(raw)
                corrupt(data)
                with self.assertRaises(ValueError):
                    render(data, "f" * 40)

    def test_adaptive_archive(self):
        for demand in (False, True):
            raw, run = self.check_version_comparison("1.8.7", "1.8.8", on_demand=demand)
            self.assertEqual(run["settings"]["work_mem"], "4096")
            for corrupt in [
                lambda q: q[15]["scan_metrics"]["on"].update(single_output_rows=0),
                lambda q: q[20]["scan_metrics"]["on"].update(literal_like_rows=1),
                lambda q: q[23]["scan_metrics"]["on"].update(literal_like_reuses=100001),
                lambda q: q[32].update(all_groups=99999),
                lambda q: q[32]["all_groups_sha256"].update(on="wrong"),
                lambda q: q[32]["limited_output"].update(on="wrong"),
                lambda q: q[32]["limited_ranks"].update(on=[0] * 10),
                lambda q: q[32]["group_plans"].pop("previous"),
            ]:
                data = json.loads(raw)
                corrupt(data["queries"])
                with self.assertRaises(ValueError):
                    render(data, "f" * 40)

    def test_alternating_writes(self):
        folder = ROOT / "docs/1.8.8/benchmarks"
        pairs = json.loads(gzip.decompress((folder / "archive.json.gz").read_bytes()))
        compare = json.loads(gzip.decompress((folder / "compare.json.gz").read_bytes()))
        self.assertEqual(pairs["row_digest"], compare["row_digest"])
        self.assertEqual(pairs["input_sha256"], compare["input_sha256"])
        self.assertEqual(pairs["block_digest"], compare["archive"]["block_digest"])
        for arm in ("previous", "archive"):
            build = compare[arm]
            self.assertEqual(pairs[build["version"]]["module_sha256"], build["module_sha256"])
        self.assertEqual([(r["iteration"], r["version"]) for r in pairs["runs"]],
                         [(i, v) for i in range(1, 5) for v in
                          (("1.8.7", "1.8.8") if i % 2 else ("1.8.8", "1.8.7"))])
        for run in pairs["runs"]:
            self.assertEqual(run["rows"], 100000)
            for key in ("block_digest", "metadata_digest"):
                self.assertEqual(run[key], pairs[key])
            self.assertGreater(run["archive_ms"], 0)
            if run["version"] == "1.8.8":
                self.assertEqual(run["integer_stats_rows"], run["rows"])
                self.assertEqual(run["verified_rows"], run["rows"])
                self.assertGreater(run["timing_ns"]["verify"], 0)
                self.assertGreater(run["timing_ns"]["stats"], 0)

    def test_prefix_and_projection(self):
        for demand in (False, True):
            raw, run = self.check_version_comparison("1.8.6", "1.8.7", on_demand=demand)
            self.assertEqual(run["previous"]["block_digest"], run["archive"]["block_digest"])
            for corrupt in [
                lambda q: q[28].update(group_rows=0),
                lambda q: q[28]["group_sha256"].update(on="wrong"),
                lambda q: q[28]["scan_metrics"]["on"].update(regexp_prefix_hits=100001),
                lambda q: q[27]["scan_metrics"]["on"].update(dense_text_rows=0),
                lambda q: q[18]["scan_metrics"]["on"].update(fast_output_rows=0),
                lambda q: q[32]["group_plans"].pop("previous"),
                lambda q: q[32]["scan_metrics"]["on"]["columns"].pop("8"),
            ]:
                data = json.loads(raw)
                corrupt(data["queries"])
                with self.assertRaises(ValueError):
                    render(data, "f" * 40)

    def test_repeat_default(self):
        folder = ROOT / "docs/1.8.7/benchmarks"
        repeat = json.loads(gzip.decompress((folder / "confirm.json.gz").read_bytes()))
        first = json.loads(gzip.decompress((folder / "compare.json.gz").read_bytes()))
        for arm in ("previous", "archive"):
            for key in ("version", "module_sha256", "block_digest", "total_bytes", "metadata_bytes"):
                self.assertEqual(first[arm][key], repeat[arm][key])
        self.assertEqual(first["row_digest"], repeat["row_digest"])
        report = (folder / "README.md").read_text(encoding="utf8")
        for row in render(repeat, "f" * 40).splitlines():
            if row.startswith(("| Q", "| **Sum")):
                self.assertIn(row.replace("Sum of medians", "合计"), report)

    def test_archive_windows(self):
        for demand in (False, True):
            _, run = self.check_version_comparison("1.8.5", "1.8.6", on_demand=demand)
            self.assertEqual(run["previous"]["block_digest"], run["archive"]["block_digest"])

    def test_dense_decoding(self):
        raw, default = self.check_version_comparison("1.8.4", "1.8.5")
        _, demand = self.check_version_comparison("1.8.4", "1.8.5", on_demand=True)
        self.assertEqual(default["previous"]["module_sha256"], demand["previous"]["module_sha256"])
        for corrupt in [
            lambda q: q["scan_metrics"]["on"]["columns"]["5"].update(dense=0),
            lambda q: q["scan_metrics"]["on"]["columns"]["40"].update(dense=1),
            lambda q: q["scan_metrics"]["on"].update(cache_copy_bytes=100),
            lambda q: q["group_plans"].pop("previous"),
            lambda q: q["group_plans"]["on"]["Plan"].update(Plans=[]),
        ]:
            d = json.loads(raw)
            corrupt(d["queries"][18])
            with self.subTest(corrupt=corrupt), self.assertRaises(ValueError):
                render(d, "f" * 40)

    def test_text_reuse(self):
        default_raw, default = self.check_version_comparison("1.8.3", "1.8.4")
        raw, demand = self.check_version_comparison("1.8.3", "1.8.4", on_demand=True)
        self.assertEqual(default["previous"]["module_sha256"], demand["previous"]["module_sha256"])
        for report, corrupt in [
            (raw, lambda d: d["queries"][28]["scan_metrics"]["on"].update(regexp_hits=0)),
            (raw, lambda d: d["queries"][28]["scan_metrics"]["on"].update(regexp_calls=100000)),
            (raw, lambda d: d["queries"][28]["scan_metrics"]["on"].update(text_allocated_bytes=999999)),
            (default_raw, lambda d: d["queries"][27]["scan_metrics"]["on"].update(regexp_calls=1)),
            (default_raw, lambda d: d["queries"][28].pop("text_plans")),
            (default_raw, lambda d: d["queries"][28]["text_plans"]["on"]["Plan"].update(Plans=[])),
        ]:
            data = json.loads(report)
            corrupt(data)
            with self.subTest(corrupt=corrupt), self.assertRaises(ValueError):
                render(data, "f" * 40)

    def test_shifted_sum_and_integer_filters(self):
        default_raw, default = self.check_version_comparison("1.8.2", "1.8.3")
        raw, demand = self.check_version_comparison("1.8.2", "1.8.3", on_demand=True)
        self.assertEqual(default["previous"]["module_sha256"], demand["previous"]["module_sha256"])
        self.assertEqual(default["queries"][29]["aggregate_metrics"]["on"]["placeholders"], 22)
        self.assertEqual(demand["queries"][29]["aggregate_metrics"]["on"]["emitted_fields"], 44)
        for query in default["queries"]:
            query.pop("scan_metrics", None)
        with self.assertRaisesRegex(ValueError, "Missing scan counters"):
            render(default, "f" * 40)
        for report, corrupt in [
            (raw, lambda d: d["queries"][1]["scan_metrics"]["on"].update(emitted_rows=0)),
            (raw, lambda d: d["queries"][7]["scan_metrics"]["on"].update(filter_output_rows=100000)),
            (raw, lambda d: d["queries"][38]["scan_metrics"]["on"]["columns"].pop("7")),
            (raw, lambda d: d["queries"][40]["scan_metrics"]["on"].update(skipped_columns=0)),
            (raw, lambda d: d["queries"][29]["aggregate_metrics"]["on"].update(emitted_fields=100000)),
            (raw, lambda d: d["queries"][29].pop("aggregate_plans")),
            (default_raw, lambda d: d["queries"][29]["aggregate_metrics"]["on"].update(placeholders=0)),
            (default_raw, lambda d: d["queries"][29]["aggregate_metrics"]["previous"].update(emitted_rows=22)),
            (default_raw, lambda d: d["queries"][38]["scan_metrics"]["on"].update(blocks=22)),
            (default_raw, lambda d: d["queries"][40].pop("scan_metrics")),
        ]:
            data = json.loads(report)
            corrupt(data)
            with self.subTest(corrupt=corrupt), self.assertRaises(ValueError):
                render(data, "f" * 40)

    def test_integer_aggregate_evidence(self):
        _, default = self.check_version_comparison("1.8.1", "1.8.2")
        raw, demand = self.check_version_comparison("1.8.1", "1.8.2", on_demand=True)
        self.assertEqual(default["previous"]["module_sha256"], demand["previous"]["module_sha256"])
        for i, fields in [(2, 88), (3, 44)]:
            metrics = demand["queries"][i]["aggregate_metrics"]
            self.assertEqual(metrics["previous"]["emitted_fields"], 10500000)
            self.assertEqual(metrics["on"]["emitted_fields"], fields)
            self.assertEqual(default["queries"][i]["aggregate_metrics"]["on"]["placeholders"], 22)
        cases = [
            lambda d: d["archive"].update(metadata_bytes=1),
            lambda d: d.update(compare_on_demand=False),
            lambda d: d["queries"][2]["aggregate_metrics"]["on"].update(emitted_fields=10500000),
            lambda d: d["queries"][3]["aggregate_metrics"]["on"].update(summarized_rows=1),
            lambda d: d["queries"][2]["aggregate_metrics"]["on"]["timing_ns"].pop("aggregate"),
            lambda d: d["queries"][3]["aggregate_plans"].pop("previous"),
            lambda d: d["queries"][3]["aggregate_metrics"]["previous"].update(emitted_rows=22),
        ]
        for corrupt in cases:
            data = json.loads(raw)
            corrupt(data)
            with self.subTest(corrupt=corrupt), self.assertRaises(ValueError):
                render(data, "f" * 40)

    def test_predicate_and_group_scans(self):
        raw, versions = self.check_version_comparison("1.8.0", "1.8.1")
        metrics = versions["queries"][22]["scan_metrics"]
        self.assertEqual(metrics["previous"]["columns"]["3"]["restored"], 100000)
        self.assertEqual(metrics["on"]["columns"]["3"]["restored"], 13005)
        cases = [
            lambda d: d["queries"][5].pop("scan_metrics"),
            lambda d: d["queries"][16]["scan_metrics"]["on"].update(emitted_fields=10500000),
            lambda d: d["queries"][18]["scan_metrics"]["on"]["columns"]["40"].update(in_place=0),
            lambda d: d["queries"][21]["scan_metrics"]["on"]["columns"]["14"].update(restored=100000),
            lambda d: d["queries"][22]["scan_metrics"]["on"]["columns"]["14"].update(restored=13005),
            lambda d: d["queries"][34]["scan_metrics"]["on"]["columns"]["14"].update(in_place=100001),
        ]
        for corrupt in cases:
            data = json.loads(raw)
            corrupt(data)
            with self.subTest(corrupt=corrupt), self.assertRaises(ValueError):
                render(data, "f" * 40)

    def test_text_scan_evidence(self):
        raw, versions = self.check_version_comparison("1.7.0", "1.8.0")
        metrics = versions["queries"][23]["scan_metrics"]
        self.assertEqual(len(metrics["previous"]["columns"]), 105)
        self.assertEqual(sum(c["decoded"] for c in metrics["previous"]["columns"].values()), 2310)
        self.assertEqual(metrics["on"]["skipped_columns"], 2288)
        cases = [
            lambda d: d["previous"].update(block_digest="different"),
            lambda d: d["queries"][4]["scan_metrics"]["on"].update(emitted_fields=10500000),
            lambda d: d["queries"][22]["scan_metrics"]["on"]["columns"]["10"].update(restored=100000),
            lambda d: d["queries"][23]["scan_metrics"]["on"].update(skipped_columns=0),
            lambda d: d["queries"][30].pop("scan_metrics"),
        ]
        for corrupt in cases:
            data = json.loads(raw)
            corrupt(data)
            with self.subTest(corrupt=corrupt), self.assertRaises(ValueError):
                render(data, "f" * 40)

    def test_on_demand_evidence(self):
        raw = gzip.decompress((ROOT / "docs/1.7.0/benchmarks/click.json.gz").read_bytes())
        data = json.loads(raw)
        self.assertIn("175.55", render(data, "f" * 40))
        del data["aggregate_memory"]
        self.assertIn("On demand", render(data, "f" * 40))
        cases = [
            lambda d: d["demand"].update(block_digest="different"),
            lambda d: d["demand"].update(metadata_bytes=42),
            lambda d: d["queries"][2]["aggregate_metrics"]["demand"]["columns"].pop("21"),
            lambda d: d["queries"][3]["aggregate_metrics"]["on"].update(placeholders=0),
            lambda d: d["queries"][30]["all_groups_sha256"].update(demand="wrong"),
            lambda d: d["aggregate_memory"]["demand"].update(samples=[]),
        ]
        for corrupt in cases:
            data = json.loads(raw)
            corrupt(data)
            with self.subTest(corrupt=corrupt), self.assertRaises(ValueError):
                render(data, "f" * 40)

    def test_clickbench_block_memory(self):
        folder = ROOT / "docs/1.7.0/benchmarks"
        sample = json.loads(gzip.decompress((folder / "click.json.gz").read_bytes()))
        memory = json.loads(gzip.decompress((folder / "blocks.json.gz").read_bytes()))
        report = (folder / "README.md").read_text(encoding="utf8")
        self.assertEqual(memory["input_sha256"], sample["input_sha256"])
        self.assertEqual(memory["archive"]["version"], sample["archive"]["version"])
        self.assertEqual([t["blocks"] for t in memory["trials"]], [22, 100, 500, 1000])
        for trial in memory["trials"]:
            row = f"| {trial['rows']:,} | {trial['blocks']:,} |"
            for q in ("3", "4"):
                data = trial["queries"][q]
                if trial["rows"] == sample["rows"]:
                    self.assertEqual(data["digest"], sample["queries"][int(q)-1]["result_sha256"]["plain"])
                self.assertEqual(data["temp_written"] > 0, trial["blocks"] == 22)
                row += f" {data['baseline']/2**20:.2f} / {max(data['private'])/2**20:.2f} |"
            self.assertIn(row, report)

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
        triggers = click.split("\non:\n", 1)[1].split("\n\n", 1)[0].splitlines()
        self.assertEqual([line for line in triggers if not line.startswith("    ")],
                         ["  workflow_dispatch:"])
        self.assertIn("      soak:", triggers)
        self.assertIn("        default: false", triggers)
        self.assertIn("--seconds 7200 --interval 2", click)
        self.assertIn("--require-continuous", click)
        self.assertIn("--suite clickbench --rounds 9 --serial", click)
        self.assertIn("--include-on-demand", click)
        self.assertIn("--profile-scans", click)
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
