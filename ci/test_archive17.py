"""Replay invariants from the 1.7 Linux runs. No host-dependent latency gates."""

import gzip
import hashlib
import io
import json
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from statistics import median

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "benchmarks"))
from check_candidate import verify
from wide_scale import BATCH, columns, extras

EVIDENCE = ROOT / "docs/1.7/benchmarks"


def sample(name):
    with gzip.open(EVIDENCE / f"{name}.json.gz", "rt", encoding="utf8") as source:
        return json.load(source)


class Archive17Evidence(unittest.TestCase):
    def test_checksums(self):
        expected = {}
        for line in (EVIDENCE / "SHA256SUMS").read_text().splitlines():
            digest, filename = line.split()
            expected[filename] = digest
        self.assertTrue(expected)
        self.assertEqual(
            expected,
            {
                p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                for p in EVIDENCE.glob("*.json.gz")
            },
        )

    def check_trial(self, trial):
        self.assertTrue(trial["stable"])
        for arm, ms in trial["median_ms"].items():
            self.assertGreaterEqual(len(trial[arm]), 9)
            self.assertEqual(ms, median(trial[arm]))
        if "all_groups_sha256" in trial:
            self.assertEqual((trial["id"], trial["all_groups"]), (31, 4141))
            self.assertEqual(len(set(trial["all_groups_sha256"].values())), 1)
        else:
            self.assertEqual(len(set(trial["result_sha256"].values())), 1)

    def test_clickbench(self):
        for name, version in (("projections", "1.6"), ("baseline14", "1.4"), ("click", "1.6")):
            d = sample(name)
            self.assertEqual(d["archive"]["version"], "1.7")
            self.assertEqual(d["previous"]["version"], version)
            self.assertEqual(d["backend_pids"], d["final_backend_pids"])
            self.assertTrue(d["serial"])
            self.assertEqual(len(d["queries"]), 43 if name == "click" else 4)
            if name != "click":
                self.assertEqual([q["width"] for q in d["queries"]], [1, 3, 10, 105])
            for q in d["queries"]:
                self.check_trial(q)
                if "width" in q:
                    self.assertEqual(q["result_rows"]["on"], 4715)
                    counts = q["archive_metrics"]["columns"]
                    self.assertEqual(
                        sum(c["restored"] for c in counts.values()),
                        100000 + 4715 * (q["width"] - 1),
                    )

    def test_storage_and_parallel(self):
        d = sample("paths")
        for label in ("small", "wide"):
            probe = d[label]
            self.assertEqual(len(probe["per_block"]), 8)
            for m in probe["per_block"]:
                self.assertEqual(m["blocks"], 1)
                self.assertEqual(set(m["columns"]), {"1", "2", "3"})
                offset = m["directory_bytes"]
                for index in ("1", "2", "3"):
                    col = m["columns"][index]
                    self.assertEqual(
                        (col["requests"], col["decoded"], col["restored"]), (1, 1, 256)
                    )
                    self.assertEqual(
                        (col["last_offset"], col["last_length"]), (offset, col["packed"])
                    )
                    offset += col["packed"]
            for k in ("three", "all"):
                self.assertEqual(probe[k + "_evicted"]["buffers_skipped"], 0)
                self.assertGreater(probe[k]["first_io"]["read_bytes"], 0)
                self.assertEqual(
                    probe[k]["metrics"]["columns"], probe[k]["repeat_metrics"]["columns"]
                )
            self.assertLess(
                probe["three"]["first_io"]["read_bytes"], probe["all"]["first_io"]["read_bytes"]
            )
        self.assertEqual(
            d["small"]["three"]["requested_bytes"], d["wide"]["three"]["requested_bytes"]
        )
        self.assertGreaterEqual(d["blocks"], 200)
        for workers, p in d["parallel"].items():
            self.assertEqual(p["launched"], int(workers))
            self.assertEqual(p["pid"], p["final_pid"])
            self.assertEqual(p["median_ms"], median(p["ms"]))

    def test_codec_and_cache(self):
        d = sample("codec")
        self.assertEqual(len(d["phase_ns"]), d["rounds"])
        for v in d["arms"].values():
            self.assertEqual(v["pid"], v["final_pid"])
            self.assertEqual(v["sizes"]["blocks"], 100)
            self.assertEqual(len(v["trials"]), d["rounds"] + 1)
            for k, num in v["medians_ms"].items():
                self.assertEqual(num, median(x[k] for x in v["trials"][1:]))
        d = sample("cache")
        self.assertGreaterEqual(d["rounds"], 9)
        for arms in d["suites"].values():
            for key, v in arms.items():
                rows = v["trials"]
                self.assertEqual(len(rows), d["rounds"])
                self.assertEqual(median(r["ms"] for r in rows), v["latency"]["median_ms"])
                for r in rows:
                    self.assertEqual(r["pid"], v["first"]["pid"])
                    self.assertLessEqual(r["cache_bytes"] or 0, d["arms"][key][1] * 2**20)
            for i in range(d["rounds"]):
                self.assertEqual(len({v["trials"][i]["sha256"] for v in arms.values()}), 1)
            self.assertGreater(arms["on"]["trials"][-1]["tuple_hit_rows"], 0)
            self.assertFalse(arms["vectors"]["trials"][-1]["tuple_hit_rows"])
        for v in d["executor"].values():
            for row in v["trials"]:
                self.assertEqual(row["filter"]["output_kb"], row["base"]["output_kb"])
                self.assertEqual(row["filter"]["rows"], 100000)

    def test_restore(self):
        d = sample("restore")
        self.assertEqual([d[k] for k in ("old", "upgrade", "rollback")], ["1.6", "1.7", "1.6"])
        self.assertTrue(d["recovered"])
        self.assertEqual((d["rows"], d["replayed"]), (13000, 1000))
        self.assertNotEqual(d["original_sha256"], d["sha256"])

    def test_limits(self):
        d = sample("limits")
        self.assertEqual(d["status"], "complete")
        self.assertEqual(d["blocks"], [300, 600, 4600, 300000, 30])
        self.assertEqual(d["errors"], {"timeout": "57014", "cancel": "57014", "corrupt": "22P03"})
        self.assertEqual(d["concurrent_moved"], 10000)
        self.assertEqual(d["cache_recovery"]["cleared"]["cache_bytes"], 0)
        self.assertTrue(d["cache_recovery"]["result_matches"])
        self.assertGreater(d["memory"]["on_sort"]["temp_blocks"], 0)
        limited = d["memory"]["limited_group"]
        self.assertLess(limited["launched"], limited["planned"])
        for trial in d["latency"].values():
            self.check_trial(trial)

    def test_mixed_and_memory(self):
        for name in ("mixed", "mixed-shared", "memory"):
            with self.subTest(name=name), redirect_stdout(io.StringIO()):
                verify(sample(name))

    def test_interrupted_soak_checkpoint(self):
        # This checkpoint covers only the first 38 minutes. Do not treat it as
        # a completed endurance run or infer post-disconnect memory use.
        d = sample("soak-partial")
        self.assertEqual(d["target_seconds"], 7200)
        self.assertEqual(d["status"], "running")
        self.assertNotIn("ended", d)
        self.assertNotIn("disconnected", d)
        self.assertLess(d["samples"][-1][0], d["target_seconds"])
        self.assertEqual(len(d["samples"]), 571)
        moved = 0
        for i, r in enumerate(d["samples"], 1):
            for counters, budget in zip(r[3], d["budgets_mib"]):
                self.assertLessEqual(counters[0], budget * 2**20)
            moved += r[5]
            self.assertEqual(moved + r[6], i * 20)
        self.assertEqual((moved, d["samples"][-1][6]), (11400, 20))

    def test_500m_sensor_snapshot(self):
        run, native, mysql, paired = map(
            sample, ("full500", "verified500", "mycount500", "mysql500")
        )
        for result in (native, mysql, run):
            self.assertEqual(result["rows"], 500_000_000)
        self.assertEqual(run["columns"], 5)
        self.assertEqual(run["input_rows"] - run["removed_rows"], run["rows"])
        self.assertEqual(run["input_native_rows"] + run["input_legacy_rows"], run["input_rows"])
        self.assertEqual(run["invalid_metadata"], 0)
        self.assertTrue(run["complete"] and run["persistent_sessions"])
        self.assertEqual((native["parts"], native["nonempty"]), (183, 59))
        self.assertTrue(native["expected_match"] and native["selected_id_match"])
        self.assertTrue(native["restored_sha256_match"])
        self.assertFalse(native["extension_installed"] or native["invalid_indexes"])
        self.assertTrue(mysql["matched"])
        self.assertEqual(len(mysql["batches"]), native["nonempty"])
        self.assertEqual(sum(n for n, _ in mysql["batches"]), run["rows"])
        self.assertEqual(paired["source_rows"], 14_012_105)
        self.assertTrue(paired["persistent"])
        self.assertEqual(set(paired["cases"]), {"device_hour", "device_year"})
        expected = dict(count=1, stats=1, device_hour=23, device_year=345, window=921, empty=0)
        self.assertEqual(set(run["cases"]), set(expected))
        for trial in (run, paired):
            self.assertEqual(trial["rounds"], 9)
            for name, case in trial["cases"].items():
                self.assertTrue(case["stable"])
                self.assertEqual(case["rows"], expected[name])
                arms = {"archive"}
                if name in paired["cases"]:
                    arms.add("plain")
                if trial is paired:
                    arms.add("mysql")
                    self.assertTrue(case["all_matched"])
                self.assertEqual(set(case["arms"]), arms)
                for arm in case["arms"].values():
                    self.assertEqual(len(arm["ms"]), trial["rounds"])
                    self.assertEqual(median(arm["ms"]), arm["median_ms"])
        for name in ("count", "stats", "window", "empty"):
            metrics = run["cases"][name]["arms"]["archive"]["profile"]
            if name in ("count", "stats"):
                self.assertTrue(metrics["stats"])
                self.assertEqual(metrics["placeholders"], run["blocks"])
                self.assertEqual(metrics["restored"], 0)
            else:
                self.assertEqual(metrics["blocks"], 10 if name == "window" else 0)

    def test_scale(self):
        for width in (16, 105):
            self.assertEqual(len(columns(width).split(",")), width)
            self.assertEqual(len(extras(width).split(",")), width - 4)
            for n in (10**6, 10**7, 10**8) if width == 16 else (100000,):
                suffix = "scale" if width == 16 else f"105-{n}"
                for stage in ("build", "replay"):
                    d = sample(f"{stage}-{suffix}")
                    self.assertEqual(d["status"], "complete")
                    self.assertEqual(d.get("columns", 16), width)
                    level_data = next(level for level in d["levels"] if level["rows"] == n)
                    if stage == "build":
                        offsets = sorted(
                            chunk[0] for lane in level_data["chunks"] for chunk in lane
                        )
                        self.assertEqual(offsets, list(range(0, n, BATCH)))
                self.assertEqual(level_data["pids"], level_data["final_pids"])
                self.assertEqual(len(set(level_data["blocks"].values())), 1)
                self.assertEqual(len({v["sha256"] for v in level_data["digests"].values()}), 1)
                for q in level_data["queries"].values():
                    self.check_trial(q)
                self.assertEqual(level_data["queries"]["window"]["result_rows"]["on"], 60000)
                if width == 105:
                    self.assertEqual({x["rows"] for x in level_data["stream"].values()}, {n})
                    self.assertEqual(len({x["sha256"] for x in level_data["stream"].values()}), 1)

    def test_business_read_and_write_samples(self):
        data = sample("server")
        tables = data["tables"]
        self.assertEqual(sum(len(t["reads"]) for t in tables.values()), 16)
        for key, rows in (("cable", 14012105), ("vibration", 1000000)):
            t = tables[key]
            self.assertTrue(t["stable_sessions"] and t["all_row_checks"])
            self.assertEqual(t["rows"], rows)
            for q in t["reads"].values():
                self.assertTrue(q["matches"])
                self.assertEqual(set(data["arms"]), set(q["ms"]))
                for v in q["ms"].values():
                    self.assertEqual(len(v), 9)
                    self.assertGreater(min(v), 0)
        w = data["writes"]
        self.assertTrue(w["matches"])
        self.assertEqual(len(w["records"]), 108)
        self.assertEqual(len({(r["round"], r["mode"], r["batch"]) for r in w["records"]}), 108)
        for r in w["records"]:
            self.assertEqual(len(r["txn_ms"]), 100)
            self.assertEqual(r["rows"], 100 * r["batch"])
            self.assertEqual(r["after_ms"] > 0, r["mode"].endswith("later"))


if __name__ == "__main__":
    unittest.main()
