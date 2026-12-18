import json
import unittest
from unittest.mock import patch

import parity
from performance import parse_sql, report, SCENARIOS


def samples():
    writes = [dict(engine=engine, batch=batch, trial=trial, sha256="digest",
                   transaction_us=list(range(1, 101)))
              for batch in (1, 100) for trial in range(1, 7) for engine in parity.ENGINES]
    queries = {}
    for suite, names in SCENARIOS.items():
        text = "112|100000|15083\n" if suite == "stats" else ""
        for name in names:
            for enabled in ("f", "t"):
                text += "" if suite == "cost" else name + "|"
                text += enabled + ("|200" if suite == "pruning" else "")
                text += "|5|{8,1,2,4,5,9,3,6,7}\n"
        queries[suite] = text
    return dict(version="1.4.1", commit="a"*40, postgres="18", mysql="8", writes=writes, queries=queries,
                system="Linux", arch="x86_64", cpus=2, pg_durability=["on"]*3, mysql_durability=["1"]*3)


class ReportTest(unittest.TestCase):
    def test_replay(self):
        data = samples()
        text = report(data)
        self.assertIn("| 0.050 | 0.095 | 0.099 |", text)
        self.assertIn("200 / 200", text)
        self.assertEqual(text, report(json.loads(json.dumps(data))))

    def test_incomplete(self):
        data = samples()
        data["writes"][0]["transaction_us"].pop()
        with self.assertRaises(ValueError):
            report(data)
        with self.assertRaises(ValueError):
            parse_sql("pruning", "")
        with self.assertRaises(ValueError):
            parse_sql("cost", samples()["queries"]["cost"].replace("|5|", "|4|"))

    def test_timed_write(self):
        times = "1000\n" + "".join(f"1\n{i*1000}\n" for i in range(2, 102))
        rows = "".join("\t".join(map(str, parity.row(i))) + "\n" for i in range(1, 101))
        with patch("parity.sql", return_value=times + rows):
            result = parity.check(None, "realtime", 1, 1)
            self.assertEqual(result["transaction_us"], [1000]*100)
        with patch("parity.sql", return_value=times + rows[:-10]), self.assertRaises(RuntimeError):
            parity.check(None, "realtime", 1, 1)
        with patch("parity.sql", return_value="1000\n0\n"), self.assertRaises(RuntimeError):
            parity.check(None, "realtime", 1, 1)
