#!/usr/bin/env python3
"""Recompute candidate checks directly from saved JSON or JSON.gz artifacts."""
import argparse
import gzip
import hashlib
import json
from pathlib import Path
from statistics import median

from candidate_common import latency
from candidate_mixed import MODES, expected_read, summarize
from candidate_scale import EPOCH
from candidate_memory import overlap
from process_memory import simultaneous_peak


def require(value, message):
    if not value:
        raise ValueError(message)


def scale(data):
    require([r["rows"] for r in data["levels"]] == data["targets"], "Missing scale data")
    start = 0
    for level in data["levels"]:
        n = level["rows"]
        for end, *durations in level["chunks"]:
            require(0 < end-start <= data["batch"] and min(durations) >= 0, "Invalid batch")
            start = end
        require(start == n, "Incomplete load")
        require(level["pids"] == level["final_pids"], "Disconnected")
        blocks, rows, lo, hi, *_ = level["blocks_rows_min_max_smallest_largest"]
        require(rows == n and blocks > 0 and [lo, hi] == [EPOCH, EPOCH+(n-1)//10], "Block count")
        checks = level["digests"]
        for arm in ("plain", "on"):
            text = checks[arm]["values"]
            digest = hashlib.sha256((text + "\n").encode()).hexdigest()
            require(digest == checks[arm]["sha256"] and text == checks["plain"]["values"], "Digest")
            require(list(map(int, text.split(",")[:4])) == [n,lo,hi,n-(n+96)//97], "Full scan")
        queries = level["queries"]
        require(set(queries) == {"window","aggregate","empty"}, "Query suite")
        for name, q in queries.items():
            require(q["stable"] and q["plain_on_equal"] and
                    q["result_sha256"]["on"] == q["result_sha256"]["plain"], "Results differ")
            for mode in ("plain","on"):
                require(len(q[mode]) == data["rounds"] and median(q[mode]) == q["median_ms"][mode],
                        "Incorrect median")
            expected = {"window": min(n,100000)//10, "aggregate": 1, "empty": 0}
            require(q["result_rows"]["on"] == expected[name], "Unexpected row count")
        print(n,"rows", blocks, "blocks", "saved", round(1-level["bytes"]["on"]/level["bytes"]["plain"],5),
              {k: q["median_ms"] for k,q in queries.items()})


def memory(data):
    require(bool(data["phases"]), "Missing memory phases")
    for phase in data["phases"]:
        count, budget = phase["clients"], phase["budget_mb"]
        require(len(set(phase["pids"])) == count and phase["disconnected"], "Backend lifecycle")
        trials = phase["trials"]
        require(len(trials) == data["rounds"]+1, "Rounds")
        require(all(len(t)==count for t in trials), "Missing session")
        require(max(overlap([(v["start_ms"],v["end_ms"]) for v in t]) for t in trials)==count,
                "No simultaneous requests")
        require(phase["context_bytes"] == [c["cache_bytes"] for c in trials[-1]], "Accounting")
        require(phase["cache_bytes"] == sum(phase["context_bytes"]), "Retained bytes")
        require(phase["private_peak_bytes"] == simultaneous_peak(phase["samples"],0), "Private peak")
        require(all(0 <= v["cache_bytes"] <= budget*1024**2 for t in trials for v in t), "Cache limit")
        warm = [v for t in trials[1:] for v in t]
        hits, misses = sum(v["hits"] for v in warm), sum(v["misses"] for v in warm)
        ratio = hits/(hits+misses) if hits+misses else None
        require(phase["hit_ratio"] == ratio, "Hit ratio")
        require(phase["latency"] == latency([v["sql_ms"] for v in warm]), "Latency")
        print(data["rows"],count,"clients",budget,"MiB",phase["private_peak_bytes"],"peak bytes",
              phase["cache_bytes"],"retained",ratio,"warm hit ratio")


def mixed(data):
    args = argparse.Namespace(**data["settings"])
    require(args.rounds >= 9 and set(data["arms"]) == set(MODES), "Incomplete mixed test")
    for mode,arm in data["arms"].items():
        active = mode == "archive"
        raw = arm["raw"]
        stats = summarize(raw,args,active)
        require(stats == arm["summary"], "Summary mismatch")
        require(arm["deadlocks"] == 0 and arm["snapshot_checked"], "Snapshot or deadlock")
        seed_end = args.seed+args.backlog
        n = seed_end+len(raw["write"])*args.batch
        require(arm["final_rows_verified"] == n == arm["expected_rows"], "Final count")
        writers = getattr(args, "writers", 1)
        if writers > 1:
            require({s[4] for s in raw["write"]} == set(range(writers)), "Missing writer")
            require(len({arm["pids"][f"write{i}"] for i in range(writers)}) == writers, "Shared writer connection")
        ends = [s[3] for s in raw["write"]]
        require((sorted(ends) if writers > 1 else ends) ==
                list(range(seed_end+args.batch,n+1,args.batch)), "Writer IDs")
        require(all(seed_end <= x[3] <= n for x in raw["read"]), "Reader IDs")
        moved = sum(v[3] for k,t in raw.items() if k.startswith("move") for v in t)
        require(moved == arm["moved_including_first"], "Actual moves")
        prior = 0 if mode=="plain" else args.seed
        require(arm["pending_at_stop"] + prior + moved == expected_read(n,seed_end)[3], "Backlog")
        if active:
            require(arm["rolled_back_rows"]>0 and arm["pending_at_stop"] == arm["drained"], "Recovery")
        if mode != "plain":
            require(arm["blocks_archived_rows"][1] == prior+moved+arm["drained"], "Archived rows")
        print(mode,n,"rows",moved,"moved",arm["pending_at_stop"],"pending",
              round(stats["observed_rows_s"],2),"rows/s",round(stats["overlap_ms"],3),"overlap ms")


def verify(data):
    require(data["status"] == "complete" and data.get("rounds",9) >= 9, "Incomplete run")
    if "levels" in data:
        scale(data)
    elif "phases" in data:
        memory(data)
    else:
        mixed(data)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("files", type=Path, nargs="+")
    for path in parser.parse_args().files:
        payload = path.read_bytes()
        verify(json.loads(gzip.decompress(payload) if path.suffix==".gz" else payload))
