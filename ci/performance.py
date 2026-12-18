"""Measure the tested package in CI. Keep raw inputs to the report for replay."""
import itertools
import json
import math
import os
from pathlib import Path
import platform
from statistics import median
import subprocess
import sys

from parity import ENGINES, check, sql


SCENARIOS = {
    "cost": {"archive": "生成统计的归档成本"},
    "stats": {"all": "全表聚合", "range": "时间范围聚合", "fallback": "聚合回退"},
    "pruning": {"time": "时间范围", "point": "数值等值", "or": "数值 OR",
                "absent": "无匹配时间段", "text": "文本过滤"},
}
LABELS = {"mysql": "MySQL", "baseline": "普通 PG", "realtime": "PG 同步压缩"}


def parse_sql(suite, output):
    """Read unaligned, tuples-only psql output. Reject missing or partial pairs."""
    rows = [line.split("|") for line in output.splitlines()]
    if suite == "stats":
        blocks, archived, size = map(int, rows.pop(0))
        if archived != 100000 or min(blocks, size) <= 0:
            raise ValueError("invalid archive statistics")
    result = {key: {} for key in SCENARIOS[suite]}
    for row in rows:
        name = "archive" if suite == "cost" else row.pop(0)
        side = {"f": "off", "t": "on"}[row.pop(0)]
        decoded = int(row.pop(0)) if suite == "pruning" else None
        reported, array = row
        times = [float(x) for x in array.removeprefix("{").removesuffix("}").split(",")]
        if (len(times) != 9 or any(not math.isfinite(x) or x < 0 for x in times)
                or median(times) != float(reported) or median(times) == 0 or side in result[name]):
            raise ValueError(f"invalid samples for {suite}/{name}/{side}")
        result[name][side] = dict(samples_ms=times, decoded=decoded)
    if any(set(pair) != {"on", "off"} for pair in result.values()):
        raise ValueError(f"incomplete benchmark: {suite}")
    return result


def measure(containers, version, sha):
    pg, _ = containers
    data = dict(version=version, commit=sha, writes=[], queries={},
                system=platform.system(), arch=platform.machine(), cpus=os.cpu_count())
    data["postgres"] = sql(containers, "baseline", "SHOW server_version;").strip()
    data["mysql"] = sql(containers, "mysql", "SELECT VERSION();").strip()
    data["pg_durability"] = sql(
        containers, "baseline", "SELECT current_setting('fsync'), current_setting('synchronous_commit'), "
        "current_setting('full_page_writes');").strip().split("\t")
    data["mysql_durability"] = sql(
        containers, "mysql", "SELECT @@innodb_flush_log_at_trx_commit, @@sync_binlog, @@log_bin;"
    ).strip().split("\t")
    for batch in (1, 100):
        # Warm each engine once, then balance every position and predecessor.
        for trial, order in enumerate([ENGINES, *itertools.permutations(ENGINES)]):
            for engine in order:
                row = check(containers, engine, batch, trial)
                if trial:
                    data["writes"].append(row)
    for suite in SCENARIOS:
        db = "postgres" if suite == "cost" else "realtime"
        cmd = ["docker", "exec", "-u", "postgres", pg, "psql", "-XwqAt", "-d", db,
               "-v", "ON_ERROR_STOP=1", "-f", f"/tmp/build/benchmarks/archive_{suite}.sql"]
        data["queries"][suite] = subprocess.check_output(cmd, text=True, timeout=240)
    return data


def report(data):
    if data["pg_durability"] != ["on"] * 3 or data["mysql_durability"] != ["1"] * 3:
        raise ValueError("unexpected durability settings")
    lines = [
        f"## sensor_compress {data['version']} 性能分析",
        "",
        f"提交 `{data['commit']}` · PostgreSQL {data['postgres']} · MySQL {data['mysql']}",
        "",
        f"{data['system']} {data['arch']} · {data['cpus']} 逻辑 CPU · 同步提交 · MySQL binlog 开启",
        "",
        "### 事务写入",
        "",
        "单连接，每组预热后串行轮换 6 轮，每轮 100 次事务。表内为各轮中位数。",
        "时间取自相邻的数据库时钟采样，包含提交和采样开销。同步组每次提交前归档本批数据。",
        "",
        "| 每批行数 | 模式 | 行/秒 | 相对普通 PG 吞吐 | P50 ms | P95 ms | P99 ms |",
        "| ---: | --- | ---: | ---: | ---: | ---: | ---: |",
    ]
    if len(data["writes"]) != 36:
        raise ValueError("unexpected number of write trials")
    for batch in (1, 100):
        rows = [r for r in data["writes"] if r["batch"] == batch]
        if len({r["sha256"] for r in rows}) != 1:
            raise ValueError("inconsistent write digests")
        rates, latencies = {}, {}
        for engine in ENGINES:
            runs = [r for r in rows if r["engine"] == engine]
            samples = [sorted(r["transaction_us"]) for r in runs]
            if (sorted(r["trial"] for r in runs) != list(range(1, 7))
                    or any(len(s) != 100 or min(s) <= 0 for s in samples)):
                raise ValueError(f"invalid transaction samples: {engine}/{batch}")
            rates[engine] = median(batch * 100 * 1e6 / sum(s) for s in samples)
            latencies[engine] = [median(s[p-1] for s in samples)/1000 for p in (50, 95, 99)]
        for engine, rate in rates.items():
            delta = rate / rates["baseline"] - 1
            times = " | ".join(f"{v:.3f}" for v in latencies[engine])
            lines.append(f"| {batch} | {LABELS[engine]} | {rate:,.0f} | {delta:+.1%} | {times} |")
    lines += [
        "", "### 归档、聚合与历史查询", "",
        "每项 10 万行历史数据，预热后交替测 9 轮。耗时取中位数，负值表示耗时下降。",
        "首行对比同一构建中不生成和生成列统计的归档绑定。其他行对比关闭与开启查询优化。",
        "",
        "| 场景 | 关闭 ms | 开启 ms | 耗时变化 | 解码块数（关闭 / 开启） |",
        "| --- | ---: | ---: | ---: | ---: |",
    ]
    for suite, names in SCENARIOS.items():
        records = parse_sql(suite, data["queries"][suite])
        for key, title in names.items():
            off, on = (records[key][k] for k in ("off", "on"))
            x, y = median(off["samples_ms"]), median(on["samples_ms"])
            blocks = f"{off['decoded']} / {on['decoded']}" if suite == "pruning" else "—"
            lines.append(f"| {title} | {x:.3f} | {y:.3f} | {y/x-1:+.1%} | {blocks} |")
    lines += ["", "同次构建内的短测试仅用于排查性能变化。跨版本结论需要在固定硬件上复测。", ""]
    return "\n".join(lines)


if __name__ == "__main__":
    if len(sys.argv) == 2:
        print(report(json.loads(Path(sys.argv[1]).read_bytes())), end="")
    else:
        pg, mysql, output, package, commit = sys.argv[1:]
        data = measure((pg, mysql), package, commit)
        summary = report(data)
        Path(output, "performance.json").write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        Path(output, "performance.md").write_text(summary, encoding="utf-8")
        print(summary)
