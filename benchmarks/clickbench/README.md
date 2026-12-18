# ClickBench 复现手册

[实测报告](../../docs/1.4/benchmarks/README.md) · [官方规则](https://github.com/ClickHouse/ClickBench/blob/c61045f5e18de818d61dc8a867ac223132a6083e/README.md#rules-and-contribution)

## 本地样本

需要 Python 3.9+、curl、PostgreSQL 18 客户端和装好 1.4 文件的独立测试实例。使用 PGHOST、PGPORT、PGUSER 和受保护的 PGPASSFILE 连接。角色需能创建数据库、安装扩展并 LOAD 模块。用空目录保存输入，避免将原始数据放进仓库。

```bash
src=$(git rev-parse --show-toplevel)
work=$(mktemp -d)
cd "$work"
python3 "$src/benchmarks/clickbench/sample.py"
```

脚本校验上游 PostgreSQL 建表语句、查询和样本的 SHA-256。它只抓取 gzip 的前 40 MiB 并取前 100,000 行。也可预先把 `create.sql`、`queries.sql` 和 `hits.tsv` 放在工作目录。加 `--prepare` 只准备和校验输入。

脚本创建两个随机命名的库，用普通 PG 和同一份归档的两种设置各跑 43 × 3 次。结果保存在工作目录的 `sample.json`。退出时仅删除此次成功创建的库。中断进程可能留下测试库。检查 `stable`、`off_on_equal`、`plain_on_equal` 、`stats_plan` 和 `block_filter`。有差异时核对完整分组、并列项和行内容。脚本只在摘要不符、执行失败、优化命中范围异常或优化查询结果不同等情况下中止，命中预筛选时也会核对开关前后的输出。普通回退查询的排序差异需要单独核查。

## 专项测试

用两个新建的测试库分别执行下列脚本。第一个库需要启用 1.4，第二个库应尚未启用扩展。各脚本在结束时回滚。完整操作的计时边界和数据分布见实测报告。

```bash
psql -Xw -v ON_ERROR_STOP=1 -d sc_stats_bench -c 'CREATE EXTENSION sensor_compress;'
psql -Xwq --csv -d sc_stats_bench -f "$src/benchmarks/archive_stats.sql"
psql -Xwq --csv -d sc_stats_bench -f "$src/benchmarks/archive_pruning.sql"
psql -Xwq --csv -d sc_cost_bench -f "$src/benchmarks/archive_cost.sql"
```

## 生成全量参赛目录

下列步骤只生成目录。要求已检出本仓库的完整 1.4 提交。使用 Linux 和单独的 ClickBench 工作区。

```bash
git clone --filter=blob:none https://github.com/ClickHouse/ClickBench.git "$work/ClickBench"
git -C "$work/ClickBench" checkout --detach c61045f5e18de818d61dc8a867ac223132a6083e
python3 -B "$src/benchmarks/clickbench/stage.py" "$work/ClickBench"
cd "$work/ClickBench/postgresql-sensor-compress"
```

[生成器](stage.py)核对上游版本，读取原始 DDL、查询和服务脚本，加入[候选配置](submission/)。已有同名目录时停止。复用上游共享驱动、下载和 PostgreSQL 安装配置。未设置外部发布步骤。请勿将本地样本放进官方 `results` 目录。

**只在专用、全新的 Ubuntu 24.04 测试机上执行下一步。** 需要 sudo、Git、完整私有源码和足够容纳原始 TSV、数据库、索引、WAL 及临时文件的空间。上游参考机器使用 500 GB 磁盘。驱动会安装软件、调整配置、重启服务和清理操作系统缓存，影响整台主机。

```bash
export SC_SOURCE_DIR="$src"
set -o pipefail
./benchmark.sh 2>&1 | tee "$work/full.log"
```

全量脚本在新库 `sc_clickbench` 中导入 99,997,497 行。已有同名库会报错退出。按天归档，每批 100,000 行，临时导入索引、归档、校验、清理空原表均计入加载时间。使用官方驱动记录整目录大小、启动时间、每条查询的冷运行和两次热运行以及并发吞吐。保留硬件、版本、配置和全部失败记录，按上游规则将无法完成的计时记为 null。

正式投稿尚需独立全量实测，并解决私有源码的可复现安装方式。自动生成数值列统计可能影响参赛类别，候选配置已标记 tuned 并说明机制。全量成绩需要按上游日期目录整理，并经确认后才能公开。
