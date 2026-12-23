"""Validate a saved serial ClickBench sample and render its GitHub job summary."""

import hashlib
import json
import math
from pathlib import Path
import re
from statistics import median
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "benchmarks"))
from clickbench.sample import (GROUP_KEYS, HASHES, INTEGER_FILTER_QUERIES, REV, ROWS,
                              SCAN_QUERIES, STATS, TEXT_EXPRESSION_QUERIES)
from process_memory import simultaneous_peak


ARMS = ("plain", "off", "on")
AGGREGATE_COLUMNS = {1: set(), 3: {"21", "41"}, 4: {"10"}, 7: set(), 30: {"21"}}
SCAN_QUERIES_180 = (5, 11, 13, 21, 22, 23, 24, 25, 31, 34)
GROUP_TEXT_COLUMNS = {6: "40", 17: "40", 18: "40", 19: "40", 34: "14", 35: "14"}


def check(ok, message):
    if not ok:
        raise ValueError(message)


def plan_nodes(node):
    yield node
    for child in node.get("Plans", []):
        yield from plan_nodes(child)


def verify_paths(data, query, profiled):
    number = query["id"]
    blocks = data["archive"]["blocks"]
    modes = {"on"} | ({"previous", "demand"} & data.keys())
    check(query["stats_plan"], f"Q{number} missing aggregate plan")
    check(set(query.get("aggregate_metrics", {})) == modes, f"Q{number} missing aggregate metrics")
    for arm in modes:
        metrics = query["aggregate_metrics"][arm]
        demand = arm == "demand" or data.get("compare_on_demand")
        version = data["archive" if arm == "on" else arm]["version"]
        # 1.8.2 passes every ResolutionWidth to the native aggregate, even
        # with precomputed statistics. 1.8.3 shares one sum/count pair.
        projected = number == 30 and version == "1.8.2"
        columns = AGGREGATE_COLUMNS[number] if demand or projected else set()
        check(metrics["blocks"] == blocks and metrics["placeholders"] == (0 if columns else blocks)
              and set(metrics["columns"]) == columns
              and all(c["requests"] == blocks and c["decoded"] == blocks
                      for c in metrics["columns"].values()),
              f"Q{number} unexpected {arm} block reads")
        if not profiled or number not in (3, 4, 30):
            continue
        compact = not projected and version not in ("1.7.0", "1.8.0", "1.8.1")
        if compact:
            reader, rows, width = "_archive_integer_totals", blocks, 2 * len(columns)
        elif projected:
            reader, rows, width = "_archive_project", ROWS, 1
        else:
            reader, rows, width = "_archive_rows", ROWS, 105
        if not columns:
            rows = 0
        check(metrics["hits"] == 0 and metrics["emitted_rows"] == rows and
              metrics["emitted_fields"] == rows * width and
              metrics.get("summarized_rows", 0) == (ROWS if compact and columns else 0) and
              all(c["restored"] == ROWS for c in metrics["columns"].values()),
              f"Q{number} unexpected {arm} aggregate row layout")
        timing = metrics["timing_ns"]
        phases = ("slice", "decompress", "restore", "emit") + (("aggregate",) if compact else ())
        check(all(timing.get(phase, -1) >= 0 for phase in phases),
              f"Q{number} invalid {arm} reader timing")
        plan = query.get("aggregate_plans", {}).get(arm, {}).get("Plan", {})
        scans = [node for node in plan_nodes(plan) if node.get("Node Type") == "Function Scan"]
        check(plan.get("Node Type") == "Aggregate" and plan.get("Temp Written Blocks", -1) >= 0
              and len(scans) == 1 and scans[0]["Actual Loops"] == blocks and
              scans[0]["Function Name"] == reader,
              f"Q{number} unexpected {arm} aggregate plan")


def verify_integer_filters(data):
    """Q2/Q8 have matches. Q39/Q41 reject all rows on the pinned day."""
    blocks = data["archive"]["blocks"]
    modes = {"on"} | ({"demand", "previous"} & data.keys())
    for number in INTEGER_FILTER_QUERIES:
        samples = data["queries"][number - 1].get("scan_metrics", {})
        check(set(samples) == modes, f"Q{number} missing integer filter metrics")
        for mode, m in samples.items():
            demand = mode == "demand" or data.get("compare_on_demand")
            empty = number in (39, 41)
            check(m["hits"] == 0, f"Q{number} unexpected cache hit")
            if empty and not demand:
                check(m["blocks"] == 0 and not m["columns"] and m["emitted_rows"] == 0,
                      f"Q{number} unexpected reads after block pruning")
                continue
            check(m["blocks"] == m["projected_blocks"] == blocks and
                  all(c["decoded"] == c["requests"] == blocks and c["restored"] == ROWS
                      for c in m["columns"].values()), f"Q{number} incomplete {mode} scan")
            if data["archive" if mode == "on" else mode]["version"] == "1.8.2":
                width = 6 if empty else 1
                check(m["filter_blocks"] == 0 and m["emitted_rows"] == ROWS and
                      m["emitted_fields"] == ROWS * width and len(m["columns"]) == width,
                      f"Q{number} unexpected 1.8.2 layout")
                continue
            rows = 0 if empty else 2885
            check(set(m["columns"]) == ({"7"} if empty else {"41"}) and
                  m["filter_columns"] == m["filter_blocks"] == blocks and
                  m["filter_input_rows"] == ROWS and m["filter_output_rows"] == rows and
                  m["emitted_rows"] == m["emitted_fields"] == rows and
                  m["empty_blocks"] == (blocks if empty else 0) and
                  m["skipped_columns"] == (blocks * 5 if empty else 0),
                  f"Q{number} unexpected {mode} integer filtering")


# Pinned PostgreSQL sample. (qualifying rows, local states, fields per
# state, source attributes, folded repetitions, complete global groups).
BLOCK_GROUPS = {
    5:  (ROWS, 7268, 1, {10}, 0, None),
    6:  (ROWS, 4258, 1, {40}, 88858, None),
    9:  (ROWS, 7275, 2, {9, 10}, 0, 403),
    10: (ROWS, 7275, 6, {9, 10, 21, 41}, 0, 403),
    11: (2193, 176, 2, {10, 35}, 0, 6),
    12: (2193, 176, 3, {10, 34, 35}, 0, 16),
    13: (13005, 4236, 2, {40}, 6625, 3643),
    14: (13005, 4932, 2, {10, 40}, 0, 3643),
    15: (13005, 4398, 3, {39, 40}, 0, 3798),
    16: (ROWS, 7268, 2, {10}, 0, 7248),
    17: (ROWS, 10442, 3, {10, 40}, 0, 10421),
    18: (ROWS, 10442, 3, {10, 40}, 0, 10421),
    19: (ROWS, 32183, 4, {5, 10, 40}, 0, 32144),
    28: (99823, 24, 4, {7, 14}, 0, 3),
    29: (96947, 2226, 5, {15}, 51871, 1358),
    34: (ROWS, 28539, 2, {14}, 52569, 18180),
    35: (ROWS, 28539, 2, {14}, 52569, 18180),
}


def verify_block_groups(data, arms):
    modes = {"on"} | ({"demand", "previous"} & data.keys())
    blocks = data["archive"]["blocks"]
    check(blocks == 22 and set(BLOCK_GROUPS) == {5, 6, *GROUP_KEYS}, "Unexpected block workload")
    for number, (rows, states, width, columns, repeats, groups) in BLOCK_GROUPS.items():
        q = data["queries"][number-1]
        if groups is not None:
            hashes = q.get("complete_sha256", {})
            check(q.get("complete_rows") == groups and set(hashes) == set(arms)
                  and len(set(hashes.values())) == 1 and re.fullmatch("[0-9a-f]{64}", hashes["plain"]),
                  f"Q{number} incomplete group comparison")
        plans, scans = q.get("group_plans", {}), q.get("scan_metrics", {})
        check(set(plans) == set(scans) == modes, f"Q{number} missing group replay")
        for mode in modes - {"previous"}:
            plan, m = plans[mode]["Plan"], scans[mode]
            check(any(n.get("Function Name") == "_archive_group" for n in plan_nodes(plan))
                  and any(n.get("Node Type") == "Aggregate" for n in plan_nodes(plan)),
                  f"Q{number} missing {mode} local or final grouping")
            check(m["blocks"] == m["projected_blocks"] == m.get("group_blocks") == blocks
                  and m.get("group_input_rows") == rows
                  and m.get("group_output_rows") == m["emitted_rows"] == states
                  and m["emitted_fields"] == states * width and m["timing_ns"]["aggregate"] > 0
                  and set(m["columns"]) == set(map(str, columns))
                  and all(c["requests"] == c["decoded"] == blocks and c["restored"] == ROWS
                          for c in m["columns"].values()), f"Q{number} invalid {mode} partial states")
            distinct = number in (5, 6, 9, 10, 11, 12, 14)
            check(m.get("group_distinct_blocks") == (blocks if distinct else 0)
                  and m.get("group_repeated_rows") == repeats
                  and 0 < m.get("group_peak_bytes", 0) <= 512 * 1024
                  and not any(m.get(k, -1) for k in ("hits", "cache_copy_bytes", "cache_admissions",
                      "group_legacy_rows", "group_budget_stops", "group_high_cardinality",
                      "group_passthrough_rows")), f"Q{number} unexpected {mode} group path")
            if number in (6, 34, 35):
                check(m.get("dense_text_reuses") == repeats, f"Q{number} missing text reuse")
            if number == 29:
                check(m.get("group_regex_rows") == m["regexp_calls"] == rows - repeats
                      and 0 < m["regexp_prefix_hits"] <= m["regexp_hits"] < m["regexp_calls"]
                      and m["regexp_prefix_hits"] <= m["regexp_prefix_keys"] <= m["regexp_calls"]
                      and 0 < m["text_allocated_bytes"] <= 132 * 1024 and m["timing_ns"]["regexp"] > 0
                      and q["group_sha256"][mode] == q["complete_sha256"][mode],
                      "Invalid fused Q29 expression counters")

    probe = data.get("high_cardinality", {})
    check(probe.get("rows") == ROWS and set(probe) == {"rows", "plain"} | (modes - {"previous"}),
          "Missing high-cardinality replay")
    for mode in modes - {"previous"}:
        m = probe[mode]["metrics"]
        check(probe[mode]["sha256"] == probe["plain"] and
              m.get("group_high_cardinality") == m.get("group_blocks") == blocks
              and m.get("group_input_rows") == m.get("group_output_rows") == ROWS
              and m.get("group_passthrough_rows") == ROWS - 128 * blocks
              and m.get("group_budget_stops") == m["hits"] == 0
              and 0 < m.get("group_peak_bytes", 0) <= 512 * 1024,
              f"Invalid {mode} high-cardinality fallback")


def verify_text_expressions(data):
    modes = {"on"} | ({"demand", "previous"} & data.keys())
    for number in TEXT_EXPRESSION_QUERIES:
        q = data["queries"][number-1]
        plans, scans = q.get("text_plans", {}), q.get("scan_metrics", {})
        check(set(plans) == set(scans) == modes, f"Q{number} missing text replay")
        if number == 29 and data["archive"]["version"] in ("1.8.7", "1.8.8", "1.8.9", "1.8.10"):
            hashes = q.get("group_sha256", {})
            check(q.get("group_rows") == 1358 and set(hashes) == modes | {"plain"}
                  and len(set(hashes.values())) == 1, "Q29 grouped output differs")
        for mode, m in scans.items():
            version = data["archive" if mode == "on" else mode]["version"]
            if version in ("1.8.9", "1.8.10"):
                plan = plans[mode].get("Plan", {})
                check(plan.get("Actual Rows") == 0 and any(
                    node.get("Node Type") == "Aggregate" and "sum(" in node.get("Filter", "")
                    and node.get("Rows Removed by Filter") == q.get("complete_rows")
                    for node in plan_nodes(plan)), f"Q{number} missing final HAVING")
                continue
            rows = 96947 if number == 29 else 99823
            check(m["blocks"] == m["filter_blocks"] == data["archive"]["blocks"]
                  and m["hits"] == 0 and m["filter_input_rows"] == ROWS
                  and m["filter_output_rows"] == m["emitted_rows"] == rows
                  and set(m["columns"]) == ({"15"} if number == 29 else {"7", "14"}),
                  f"Q{number} invalid {mode} input")
            if version in ("1.8.7", "1.8.8"):
                check(m["fast_output_rows"] == rows and m["dense_text_rows"] == ROWS,
                      f"Q{number} incomplete dense text scan")
                if number == 29:
                    check(0 < m["regexp_prefix_hits"] <= m["regexp_prefix_keys"] <= rows
                          and m["regexp_prefix_hits"] <= m["regexp_hits"], "Q29 invalid prefix hits")
            active = number == 29 and version in ("1.8.4", "1.8.5", "1.8.6", "1.8.7", "1.8.8")
            plan = plans[mode].get("Plan", {})
            check(plan.get("Actual Rows") == 0 and any(
                node.get("Node Type") == "Aggregate" and "count(*)" in node.get("Filter", "")
                for node in plan_nodes(plan)), f"Q{number} missing grouped HAVING")
            check(("_archive_regexp_replace" in json.dumps(plan)) == active,
                  f"Q{number} wrong {mode} expression plan")
            if version == "1.8.8":
                check("_archive_length" in json.dumps(plan), f"Q{number} missing character count")
            if active:
                check(m["regexp_calls"] == rows and 0 < m["regexp_hits"] < rows
                      and 0 <= m["regexp_bypasses"] <= rows - m["regexp_hits"]
                      and 0 < m["text_allocated_bytes"] <= 132*1024
                      and m["timing_ns"]["regexp"] > 0, "Invalid Q29 reuse counters")
            else:
                check(m.get("regexp_calls", 0) == 0, f"Unexpected Q{number} text reuse")


def verify_integer_topn(query, arms):
    """A tie within the result can permute two rows. Do not accept any
    other change in membership, frequencies, ranking or original digest."""
    counts = [457, 387, 352, 301, 285, 274, 274, 266, 254, 242, 230]
    check(query.get("all_groups") == 7071 and query.get("limited_counts") == counts,
          "Invalid Q36 groups or boundary")
    reference = sorted(query.get("limited_output", {}).get("plain", "").splitlines())
    for arm in arms:
        output = query.get("limited_output", {}).get(arm, "")
        rows = output.splitlines()
        check(hashlib.sha256(output.encode()).hexdigest() == query["result_sha256"][arm]
              and len(rows) == len(set(rows)) == query["result_rows"][arm] == 10
              and sorted(rows) == reference
              and [int(row.rsplit(",", 1)[-1]) for row in rows] == counts[:10],
              f"Q36 invalid {arm} LIMIT results")


def verify_topn_scan(query, mode, metrics):
    number = query["id"]
    groups, output = (ROWS, 10) if number == 33 else (7071, 3092)
    plans = query.get("group_plans", {})
    check(set(plans) == set(query["scan_metrics"]), f"Missing Q{number} Top-N plan")
    nodes = list(plan_nodes(plans[mode]["Plan"]))
    scans = [n for n in nodes if n.get("Custom Plan Provider") == "Archive Top-N"]
    check(len(scans) == 1 and any(n.get("Node Type") == "Aggregate"
          and n.get("Actual Rows") == 10 and n.get("Temp Written Blocks") == 0
          and n.get("HashAgg Batches") == 1 for n in nodes),
          f"Q{number} missing bounded native aggregation")
    scan = scans[0]
    check(scan.get("Group Limit") == scan.get("Selected Groups") == 10
          and scan.get("Input Rows") == ROWS and scan.get("Input Groups") == groups
          and scan.get("Actual Rows") == output and scan.get("Full Replay") is False
          and scan.get("Buffer Bytes") == metrics.get("topn_peak_bytes")
          and 0 < metrics.get("topn_peak_bytes", 0) <= 4096 * 1024
          and metrics.get("topn_scans") == 1 and metrics.get("topn_fallbacks") == 0
          and metrics.get("topn_input_rows") == ROWS and metrics.get("topn_groups") == groups
          and metrics.get("topn_selected_groups") == 10 and metrics.get("topn_output_rows") == output,
          f"Q{number} invalid {mode} Top-N selection")


def verify_scans(data):
    blocks = data["archive"]["blocks"]
    modes = {"on"} | ({"demand", "previous"} & data.keys())
    legacy = data["archive"]["version"] == "1.8.0"
    widths = {5: 1, 6: 1, 11: 2, 13: 1, 17: 2, 18: 2, 19: 3,
              21: 1, 22: 2, 23: 4, 24: 105, 25: 2, 31: 5, 33: 4, 34: 1, 35: 1}
    # Non-null columns used only after the predicate, in source column order.
    late = {11: ("10",), 23: ("10",), 25: ("5",), 31: ("8", "16", "21", "39")}
    adaptive = data["archive"]["version"] in ("1.8.8", "1.8.9", "1.8.10")
    numbers = SCAN_QUERIES_180 if legacy else SCAN_QUERIES
    if adaptive:
        numbers += (16, 36)
        widths.update({16: 1, 36: 1})
    for number in numbers:
        if number == 33 and data["archive"]["version"] not in ("1.8.7", "1.8.8", "1.8.9", "1.8.10"):
            continue
        samples = data["queries"][number - 1].get("scan_metrics", {})
        check(set(samples) == modes, f"Q{number} missing scan metrics")
        for mode, m in samples.items():
            columns = m["columns"]
            check(m["blocks"] == blocks and m["hits"] == 0 and
                  all(v["decoded"] == v["requests"] > 0 for v in columns.values()) and
                  all(m["timing_ns"][phase] >= 0 for phase in
                      ("slice", "decompress", "restore", "filter", "emit")),
                  f"Q{number} invalid {mode} scan counters")
            if mode == "previous" or (data["archive"]["version"] in ("1.8.9", "1.8.10") and number in BLOCK_GROUPS):
                continue
            if data["archive"]["version"] in ("1.8.5", "1.8.6", "1.8.7", "1.8.8", "1.8.9", "1.8.10"):
                check(not any(m.get(k, -1) for k in ("cache_copy_bytes", "cache_admissions",
                      "admission_skips", "admission_probes", "admission_reuses", "skipped_copy_bytes")),
                      f"Q{number} cache used during uncached replay")
                if number in (19, 33):
                    plans = data["queries"][number-1].get("group_plans", {})
                    check(set(plans) == modes and all(p["Plan"]["Actual Rows"] == 10
                          and any(n.get("Node Type") == "Aggregate" for n in plan_nodes(p["Plan"]))
                          for p in plans.values()), f"Q{number} missing grouping plan")
                if number == 19:
                    check({k: col.get("dense") for k, col in columns.items()} ==
                          {"5": ROWS, "10": ROWS, "40": 0}, f"Q19 invalid {mode} dense decode")
            rows = m["emitted_rows"]
            check(m["projected_blocks"] == blocks and
                  m["emitted_fields"] == rows * widths[number],
                  f"Q{number} unexpected {mode} projection")
            if data["archive"]["version"] in ("1.8.7", "1.8.8", "1.8.9", "1.8.10") and number in (19, 33):
                check(m["fast_output_rows"] == rows == ROWS and
                      m["dense_text_rows"] == (ROWS if number == 19 else 0)
                      and set(columns) == ({"5", "10", "40"} if number == 19 else {"1", "8", "16", "21"}),
                      f"Q{number} incorrect dense projection")
            if adaptive and number in (5, 16, 36):
                check(m.get("single_output_rows") == rows == ROWS and m["fast_output_rows"] == 0,
                      f"Q{number} missing single integer projection")
            if adaptive and number in (21, 22, 23, 24):
                expected = {21: ROWS, 22: 13005, 23: 13057, 24: ROWS}
                check(m.get("literal_like_rows") == expected[number] and
                      0 <= m.get("literal_like_reuses", -1) <= expected[number],
                      f"Q{number} missing literal LIKE scan")
            topn = data["archive"]["version"] == "1.8.10" and number in (33, 36)
            if topn:
                verify_topn_scan(data["queries"][number-1], mode, m)
            if adaptive and number == 33:
                plan = plans[mode]["Plan"]
                expected_rows = 10 if topn else ROWS
                check("_group_mean" in json.dumps(plan) and
                      any(node.get("Node Type") == "Aggregate" and node.get("Actual Rows") == expected_rows
                          for node in plan_nodes(plan)), "Q33 missing grouped mean")
            if number in (5, 16, 33, 36) or number in GROUP_TEXT_COLUMNS:
                check(rows == ROWS, f"Q{number} incomplete scan")
            else:
                check(m["filter_input_rows"] == ROWS and m["filter_output_rows"] == rows,
                      f"Q{number} incomplete text filter")
            if not legacy and number in GROUP_TEXT_COLUMNS:
                text = columns.get(GROUP_TEXT_COLUMNS[number], {})
                check(len(columns) == widths[number] and text.get("restored") == ROWS and
                      0 < text.get("in_place", 0) <= ROWS,
                      f"Q{number} invalid {mode} text reuse")
            if not legacy and number in (22, 23):
                # Pinned input. Non-empty phrases leave 13,005 candidates.
                expected = ({"40": ROWS, "14": 13005} if number == 22 else
                            {"40": ROWS, "3": 13005, "14": 52, "10": 52})
                check(rows == (0 if number == 22 else 52) and
                      {k: v["restored"] for k, v in columns.items()} == expected,
                      f"Q{number} unexpected {mode} predicate decoding")
            if number == 24:
                check(rows == 0 and m["empty_blocks"] == blocks and
                      set(columns) == {"14"} and columns["14"]["decoded"] == blocks and
                      m["skipped_columns"] == 104 * blocks, f"Q24 {mode} read unnecessary fields")
            if number in late:
                check(0 < rows < ROWS and all(c in columns and columns[c]["restored"] == rows
                                              for c in late[number]),
                      f"Q{number} {mode} restored rejected rows")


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


def aggregate_summary(data):
    lines = ["| Replay | SQL | Blocks skipped via statistics | Rows summarized | Rows emitted | "
             "Fields emitted | Temp pages written |", "| --- | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for q in data["queries"]:
        if q["id"] not in (3, 4, 30) or "aggregate_plans" not in q:
            continue
        for mode, metrics in q["aggregate_metrics"].items():
            name = (data["archive" if mode == "on" else mode]["version"] if "previous" in data
                    else ("On demand" if mode == "demand" else "Precomputed"))
            plan = q["aggregate_plans"][mode]["Plan"]
            lines.append(f"| {name} | {q['id']} | {metrics['placeholders']} | "
                         f"{metrics.get('summarized_rows', 0):,} | {metrics['emitted_rows']:,} | "
                         f"{metrics['emitted_fields']:,} | {plan['Temp Written Blocks']} |")
    return [*lines, "", "Counters from diagnostic replays after all timed rounds.", ""]


def verify_limited_members(query, arms):
    check(query.get("all_groups") == ROWS, "Incomplete Q33 groups")
    for arm in arms:
        output = query.get("limited_output", {}).get(arm, "")
        ranks = query.get("limited_ranks", {}).get(arm, [])
        rows = output.splitlines()
        check(hashlib.sha256(output.encode()).hexdigest() == query["result_sha256"][arm]
              and len(rows) == len(set(rows)) == query["result_rows"][arm] == 10
              and all(len(row.split(",")) == 5 and row.split(",")[2] == "1" for row in rows)
              and len(ranks) == len(set(ranks)) == 10 and all(0 <= i < ROWS for i in ranks),
              f"Q33 invalid {arm} LIMIT results")


def render(data, commit):
    check(re.fullmatch(r"[0-9a-f]{40}", commit), "Invalid commit")
    check(data["suite"] == "clickbench" and data["revision"] == REV
          and data["input_sha256"] == HASHES["hits.tsv"] and data["rows"] == ROWS,
          "Unexpected ClickBench dataset")
    previous = data.get("previous")
    check(data["serial"] and data["toggle"] == (None if previous else STATS) and data["rounds"] == 9
          and data["warmup"] == 1, "Unexpected measurement settings")
    demand = "demand" in data
    compare_demand = data.get("compare_on_demand", False)
    check(not compare_demand or previous, "On-demand comparison requires a baseline")
    arms = ARMS + ("demand",) if demand else ARMS
    if previous:
        check(not demand and previous["block_digest"] == data["archive"]["block_digest"] and
              previous["blocks"] == data["archive"]["blocks"] > 0 and
              previous["module"] != data["archive"]["module"], "Invalid version comparison")
        arms = ("plain", "previous", "on")
        if compare_demand:
            check(previous["metadata_bytes"] == data["archive"]["metadata_bytes"] == 0,
                  "On-demand comparison contains statistics")
    pids = data["backend_pids"]
    check(pids == data["final_backend_pids"] and set(pids) == set(arms)
          and len(set(pids.values())) == len(arms), "Session mismatch")
    check([q["id"] for q in data["queries"]] == list(range(1, 44)), "Incomplete query set")
    scans = any("scan_metrics" in q for q in data["queries"])
    plans = any("aggregate_plans" in q for q in data["queries"])
    check(not plans or scans, "Missing scan counters for profiled aggregates")
    check(not compare_demand or scans, "Missing on-demand diagnostic replay")
    if scans:
        verify_scans(data)
        if data["archive"]["version"] in ("1.8.9", "1.8.10"):
            verify_block_groups(data, arms)
    profiled = scans and (data["archive"]["version"] in ("1.8.2", "1.8.3", "1.8.4", "1.8.5", "1.8.6", "1.8.7", "1.8.8", "1.8.9", "1.8.10") or plans)
    shifted = profiled and data["archive"]["version"] in ("1.8.3", "1.8.4", "1.8.5", "1.8.6", "1.8.7", "1.8.8", "1.8.9", "1.8.10")
    if shifted:
        verify_integer_filters(data)
        if data["archive"]["version"] in ("1.8.4", "1.8.5", "1.8.6", "1.8.7", "1.8.8", "1.8.9", "1.8.10"):
            verify_text_expressions(data)
    totals = {arm: 0.0 for arm in arms}
    lines = []
    for query in data["queries"]:
        number = query["id"]
        check(query["stable"], f"Q{number} changed between rounds")
        # With the smaller transition state, Q33 can return other tied keys.
        # Require both the actual LIMIT output and every ordered group.
        tied = number == 33 and data["archive"]["version"] in ("1.8.8", "1.8.9", "1.8.10")
        if tied:
            verify_limited_members(query, arms)
        integer_limit = number == 36 and data["archive"]["version"] == "1.8.10"
        if integer_limit:
            verify_integer_topn(query, arms)
        hashes = query.get("all_groups_sha256" if number == 31 or tied or integer_limit else "result_sha256", {})
        check(set(hashes) == set(arms) and len(set(hashes.values())) == 1,
              f"Q{number} result mismatch")
        if number == 31:
            check(query["all_groups"] == 4141, "Incomplete Q31 groups")
        if (demand or (previous and profiled)) and number in AGGREGATE_COLUMNS and (number != 30 or shifted):
            verify_paths(data, query, profiled)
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
    details = "Stats off and on share a precomputed archive."
    if demand:
        labels += " On demand |"
    if previous:
        labels = f"| Median (ms) | Native PG | {previous['version']} | {version} |"
        details = "The two versions use identical compressed data and separate libraries."
        if compare_demand:
            details += " Both versions compute statistics on demand."
    return "\n".join([
        "# ClickBench · PostgreSQL 18",
        "",
        f"Commit `{commit}` · sensor_compress {version} · {ROWS:,} rows · 43 queries",
        "",
        "Each configuration used a persistent session, one warm-up and nine timed rounds. "
        f"All timed queries ran serially. {details}",
        "",
        f"Storage savings {data['space_saved']:.2%} "
        f"({plain / 2**20:.2f} MiB native, {archive / 2**20:.2f} MiB archived).",
        "",
        *(archive_summary(data) if demand else []),
        *(aggregate_summary(data) if profiled and (demand or previous) else []),
        *(memory_summary(data) if "aggregate_memory" in data else []),
        labels,
        "| --- |" + " ---: |" * len(arms),
        "| **Sum of medians** | " + " | ".join(f"{v:.3f}" for v in totals.values()) + " |",
        *lines, "",
        "Q31 retains the original timed LIMIT. Verification compares all groups to handle ties.",
        *(["Q33 also checks all 100,000 groups and the ten returned members per arm."]
          if version in ("1.8.8", "1.8.9", "1.8.10") else []),
        *(["Q36 checks all 7,071 groups and the same ten members in descending count order."]
          if version == "1.8.10" else []),
        "This development sample is separate from the official full-dataset leaderboard.",
        "",
    ])


if __name__ == "__main__":
    print(render(json.loads(Path(sys.argv[1]).read_text(encoding="utf-8")), sys.argv[2]), end="")
