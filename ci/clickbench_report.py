"""Validate a saved serial ClickBench sample and render its GitHub job summary."""

import json
import math
from pathlib import Path
import re
from statistics import median
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "benchmarks"))
from clickbench.sample import HASHES, REV, ROWS, STATS
from process_memory import simultaneous_peak


ARMS = ("plain", "off", "on")
AGGREGATE_COLUMNS = {1: set(), 3: {"21", "41"}, 4: {"10"}, 7: set()}


def check(ok, message):
    if not ok:
        raise ValueError(message)


def verify_paths(query, blocks):
    number = query["id"]
    check(query["stats_plan"], f"Q{number} missing aggregate plan")
    for arm in ("on", "demand"):
        metrics = query["aggregate_metrics"][arm]
        columns = AGGREGATE_COLUMNS[number] if arm == "demand" else set()
        check(metrics["blocks"] == blocks and metrics["placeholders"] == (0 if columns else blocks)
              and set(metrics["columns"]) == columns
              and all(c["requests"] == blocks and c["decoded"] == blocks
                      for c in metrics["columns"].values()),
              f"Q{number} unexpected {arm} block reads")


def archive_summary(data):
    archive, demand = data["archive"], data["demand"]
    check(archive["blocks"] == demand["blocks"] > 0 and
          archive["block_digest"] == demand["block_digest"] and
          archive["version"] == demand["version"] and archive["module"] == demand["module"] and
          archive["metadata_bytes"] > 0 and demand["metadata_bytes"] == 0,
          "Mismatched archive inputs or statistics")
    lines = ["| Archive policy | Time (ms) | Rows/s | Total bytes | Statistics bytes |",
             "| --- | ---: | ---: | ---: | ---: |"]
    for name, info in (("Precomputed", archive), ("On demand", demand)):
        ms = info["archive_ms"]
        check(math.isfinite(ms) and ms > 0 and
              info["total_bytes"] == info["heap_table_bytes"] + info["block_table_bytes"] > 0,
              "Invalid archive size or time")
        lines.append(f"| {name} | {ms:.3f} | {ROWS * 1000 / ms:,.0f} | {info['total_bytes']:,} "
                     f"| {info['metadata_bytes']:,} |")
    return [*lines, "", "Each archive time is a single call to compress_expired. "
            "Block boundaries and compressed payloads match.", ""]


def memory_summary(data):
    lines = ["| Replay of Q3/Q4 | Samples | Server PSS baseline / peak (MiB) | Client backends private peak (MiB) |",
             "| --- | ---: | ---: | ---: |"]
    for arm, name in (("on", "Precomputed"), ("demand", "On demand")):
        trial = data["aggregate_memory"][arm]
        samples, clients = trial["samples"], trial["clients"]
        size = len(trial["pids"])
        check(trial["rounds"] == 9 and trial["queries"] == [3, 4] and clients == 4
              and size > clients and len(set(trial["pids"])) == size and samples
              and len(trial["baseline"]) == size and all(len(s["processes"]) == size for s in samples),
              "Incomplete memory sample")
        base = sum(row[3] for row in trial["baseline"])
        peak = simultaneous_peak(samples, 3)
        private = max(sum(row[0] for row in s["processes"][:clients]) for s in samples)
        lines.append(f"| {name} | {len(samples)} | {base/2**20:.2f} / {peak/2**20:.2f} "
                     f"| {private/2**20:.2f} |")
    return [*lines, "", "Four concurrent sessions after the timed run. Sampled peaks are not limits.", ""]


def render(data, commit):
    check(re.fullmatch(r"[0-9a-f]{40}", commit), "Invalid commit")
    check(data["suite"] == "clickbench" and data["revision"] == REV
          and data["input_sha256"] == HASHES["hits.tsv"] and data["rows"] == ROWS,
          "Unexpected ClickBench dataset")
    check(data["serial"] and data["toggle"] == STATS and data["rounds"] == 9
          and data["warmup"] == 1, "Unexpected measurement settings")
    demand = "demand" in data
    arms = ARMS + ("demand",) if demand else ARMS
    pids = data["backend_pids"]
    check(pids == data["final_backend_pids"] and set(pids) == set(arms)
          and len(set(pids.values())) == len(arms), "Session mismatch")
    check([q["id"] for q in data["queries"]] == list(range(1, 44)), "Incomplete query set")
    totals = {arm: 0.0 for arm in arms}
    lines = []
    for query in data["queries"]:
        number = query["id"]
        check(query["stable"], f"Q{number} changed between rounds")
        # Q31 has an unstable tie boundary under LIMIT. Compare all ordered groups.
        hashes = query["all_groups_sha256" if number == 31 else "result_sha256"]
        check(set(hashes) == set(arms) and len(set(hashes.values())) == 1,
              f"Q{number} result mismatch")
        if number == 31:
            check(query["all_groups"] == 4141, "Incomplete Q31 groups")
        if demand and number in AGGREGATE_COLUMNS:
            verify_paths(query, data["archive"]["blocks"])
        values = []
        for arm in arms:
            times = query[arm]
            check(len(times) == 9 and all(math.isfinite(t) and t >= 0 for t in times),
                  f"Q{number} invalid {arm} samples")
            value = median(times)
            check(value == query["median_ms"][arm], f"Q{number} incorrect median")
            totals[arm] += value
            values.append(f"{value:.3f}")
        lines.append(f"| Q{number} | " + " | ".join(values) + " |")
    # Python versions differ in how sum() accumulates binary floating-point values.
    check(set(data["total_median_ms"]) == set(arms) and all(
        math.isclose(total, data["total_median_ms"][arm], rel_tol=1e-12, abs_tol=1e-9)
        for arm, total in totals.items()
    ), "Incorrect totals")
    plain = data["plain"]["total_bytes"]
    archive = data["archive"]["total_bytes"]
    check(plain > 0 and archive > 0 and math.isclose(data["space_saved"], 1 - archive / plain),
          "Storage mismatch")
    version = data["archive"]["version"]
    labels = "| Median (ms) | Native PG | Archive, stats off | Archive, stats on |"
    if demand:
        labels += " On demand |"
    return "\n".join([
        "# ClickBench · PostgreSQL 18",
        "",
        f"Commit `{commit}` · sensor_compress {version} · {ROWS:,} rows · 43 queries",
        "",
        "Each configuration used a persistent session, one warm-up and nine timed rounds. "
        "All timed queries ran serially. Stats off and on share a precomputed archive.",
        "",
        f"Storage savings {data['space_saved']:.2%} "
        f"({plain / 2**20:.2f} MiB native, {archive / 2**20:.2f} MiB archived).",
        "",
        *(archive_summary(data) if demand else []),
        *(memory_summary(data) if "aggregate_memory" in data else []),
        labels,
        "| --- |" + " ---: |" * len(arms),
        "| **Sum of medians** | " + " | ".join(f"{v:.3f}" for v in totals.values()) + " |",
        *lines, "",
        "Q31 retains the original timed LIMIT. Verification compares all groups to handle ties.",
        "This development sample is separate from the official full-dataset leaderboard.",
        "",
    ])


if __name__ == "__main__":
    print(render(json.loads(Path(sys.argv[1]).read_text(encoding="utf-8")), sys.argv[2]), end="")
