"""Validate a saved serial ClickBench sample and render its GitHub job summary."""

import json
import math
from pathlib import Path
import re
from statistics import median
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "benchmarks"))
from clickbench.sample import HASHES, REV, ROWS, STATS


ARMS = ("plain", "off", "on")


def check(ok, message):
    if not ok:
        raise ValueError(message)


def render(data, commit):
    check(re.fullmatch(r"[0-9a-f]{40}", commit), "Invalid commit")
    check(data["suite"] == "clickbench" and data["revision"] == REV
          and data["input_sha256"] == HASHES["hits.tsv"] and data["rows"] == ROWS,
          "Unexpected ClickBench dataset")
    check(data["serial"] and data["toggle"] == STATS and data["rounds"] == 9
          and data["warmup"] == 1, "Unexpected measurement settings")
    pids = data["backend_pids"]
    check(pids == data["final_backend_pids"] and set(pids) == set(ARMS)
          and len(set(pids.values())) == 3, "Session mismatch")
    check([q["id"] for q in data["queries"]] == list(range(1, 44)), "Incomplete query set")
    totals = {arm: 0.0 for arm in ARMS}
    lines = []
    for query in data["queries"]:
        number = query["id"]
        check(query["stable"], f"Q{number} changed between rounds")
        # Q31 has an unstable tie boundary under LIMIT. Compare all ordered groups.
        hashes = query["all_groups_sha256" if number == 31 else "result_sha256"]
        check(set(hashes) == set(ARMS) and len(set(hashes.values())) == 1,
              f"Q{number} result mismatch")
        if number == 31:
            check(query["all_groups"] == 4141, "Incomplete Q31 groups")
        values = []
        for arm in ARMS:
            times = query[arm]
            check(len(times) == 9 and all(math.isfinite(t) and t >= 0 for t in times),
                  f"Q{number} invalid {arm} samples")
            value = median(times)
            check(value == query["median_ms"][arm], f"Q{number} incorrect median")
            totals[arm] += value
            values.append(f"{value:.3f}")
        lines.append(f"| Q{number} | " + " | ".join(values) + " |")
    # Python versions differ in how sum() accumulates binary floating-point values.
    check(set(data["total_median_ms"]) == set(ARMS) and all(
        math.isclose(total, data["total_median_ms"][arm], rel_tol=1e-12, abs_tol=1e-9)
        for arm, total in totals.items()
    ), "Incorrect totals")
    plain = data["plain"]["total_bytes"]
    archive = data["archive"]["total_bytes"]
    check(plain > 0 and archive > 0 and math.isclose(data["space_saved"], 1 - archive / plain),
          "Storage mismatch")
    version = data["archive"]["version"]
    return "\n".join([
        "# ClickBench · PostgreSQL 18",
        "",
        f"Commit `{commit}` · sensor_compress {version} · {ROWS:,} rows · 43 queries",
        "",
        "Each configuration used a persistent session, one warm-up and nine timed rounds. "
        "All queries ran serially. The archive columns show block statistics disabled and enabled.",
        "",
        f"Storage savings {data['space_saved']:.2%} "
        f"({plain / 2**20:.2f} MiB native, {archive / 2**20:.2f} MiB archived).",
        "",
        "| Median (ms) | Native PG | Archive, stats off | Archive, stats on |",
        "| --- | ---: | ---: | ---: |",
        "| **Sum of medians** | " + " | ".join(f"{v:.3f}" for v in totals.values()) + " |",
        *lines, "",
        "Q31 retains the original timed LIMIT. Verification compares all groups to handle ties.",
        "This development sample is separate from the official full-dataset leaderboard.",
        "",
    ])


if __name__ == "__main__":
    print(render(json.loads(Path(sys.argv[1]).read_text(encoding="utf-8")), sys.argv[2]), end="")
