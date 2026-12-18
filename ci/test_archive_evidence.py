"""Recalculate invariants from the committed development sample, without timing gates."""
import gzip
import json
from pathlib import Path
from statistics import median
import unittest

ROOT = Path(__file__).resolve().parents[1] / "docs/1.6/benchmarks"


def evidence(name):
    with gzip.open(ROOT / f"{name}.json.gz", "rt", encoding="utf8") as stream:
        return json.load(stream)


class ArchiveEvidence(unittest.TestCase):
    def check_trial(self, trial, rounds):
        self.assertTrue(trial["stable"])
        for name, ms in trial["median_ms"].items():
            self.assertEqual(len(trial[name]), rounds)
            self.assertEqual(ms, median(trial[name]))
        if "all_groups_sha256" in trial:
            self.assertEqual(trial["id"], 31)
            self.assertEqual(len(set(trial["all_groups_sha256"].values())), 1)
        else:
            self.assertEqual(len(set(trial["result_sha256"].values())), 1)

    def test_wide(self):
        data = evidence("projections")
        self.assertEqual(data["toggle"], "sensor_compress.enable_archive_late_materialization")
        self.assertEqual([q["width"] for q in data["queries"]], [1, 3, 10, 105])
        for q in data["queries"]:
            m = q["archive_metrics"]
            self.assertEqual(m["filter_input_rows"], 100000)
            self.assertEqual(m["filter_output_rows"], 4715)
            self.assertEqual(sum(c["restored"] for c in m["columns"].values()),
                             100000+4715*(q["width"]-1))
        click = evidence("click")
        self.assertEqual(len(click["queries"]), 43)
        self.assertEqual(click["archive"]["module_sha256"], data["archive"]["module_sha256"])
        for sample in (click, data):
            self.assertGreaterEqual(sample["rounds"], 9)
            self.assertEqual(sample["backend_pids"], sample["final_backend_pids"])
            for q in sample["queries"]:
                self.check_trial(q, sample["rounds"])

    def test_selectivity(self):
        sample = evidence("selectivity")
        self.assertGreaterEqual(sample["rounds"], 9)
        self.assertTrue(sample["resilience"]["recovered_after_cancel"])
        self.assertGreater(sample["resilience"]["workers"], 0)
        self.assertEqual(sample["module_sha256"], evidence("projections")["archive"]["module_sha256"])
        for layout in ("daily", "hourly"):
            for case in ("zero", "rare", "hour", "half", "all"):
                arms = sample["narrow"][layout][case]
                for width, group in [(1, arms["1"]), (3, arms["3"]), (105, sample[layout][case])]:
                    for metric in ("multiset", "top25"):
                        self.assertEqual(group["plain"][metric], group[layout][metric])
                        self.assertEqual(group["plain"][metric], group["off"][metric])
                    for row in group.values():
                        self.assertEqual(len(row["ms"]), sample["rounds"])
                        self.assertEqual(row["p50_ms"], median(row["ms"]))
                    on = group[layout]
                    m = on["metrics"]
                    self.assertEqual(on["removed_by_executor"], 0)
                    self.assertEqual(m["filter_output_rows"], on["multiset"][0])
                    self.assertEqual(on["totals"]["restored"],
                                     m["filter_input_rows"]+(width-1)*m["filter_output_rows"])
                    if case == "zero":
                        self.assertFalse(set(m["columns"])-{"5"})

    def test_devices(self):
        data = evidence("devices")
        self.assertGreaterEqual(data["rounds"], 9)
        for dist in ("dense", "sparse", "hotspot"):
            s = data[dist]
            self.assertEqual(s["module_sha256"], evidence("projections")["archive"]["module_sha256"])
            for case in ("last_hour", "annual", "compare", "groups", "absent", "late"):
                self.check_trial(s["queries"][case], data["rounds"])
            for layout in ("on", "grouped", "grouped30"):
                table = s["tables"][layout]
                self.assertEqual(table["wrong_sets"], 0)
                self.assertEqual(table["rows"], 70112)
                self.assertEqual(s["queries"]["annual"]["plans"][layout]["visited"],
                                 table["target_blocks"])
                self.assertEqual(s["queries"]["absent"]["plans"][layout]["visited"], 0)
