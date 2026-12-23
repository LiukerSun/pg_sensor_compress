# ClickBench 复现手册

[1.8.10 实测](../../docs/1.8.10/benchmarks/README.md) · [1.8.9 实测](../../docs/1.8.9/benchmarks/README.md) · [1.8.8 实测](../../docs/1.8.8/benchmarks/README.md) · [1.8.7 实测](../../docs/1.8.7/benchmarks/README.md) · [1.8.6 实测](../../docs/1.8.6/benchmarks/README.md) · [1.8.5 实测](../../docs/1.8.5/benchmarks/README.md) · [1.8.4 实测](../../docs/1.8.4/benchmarks/README.md) · [1.8.3 实测](../../docs/1.8.3/benchmarks/README.md) · [1.8.2 实测](../../docs/1.8.2/benchmarks/README.md) · [1.8.1 实测](../../docs/1.8.1/benchmarks/README.md) · [1.8.0 实测](../../docs/1.8.0/benchmarks/README.md) · [1.7.0 实测](../../docs/1.7.0/benchmarks/README.md) · [1.6.1 实测](../../docs/1.6.1/benchmarks/README.md) · [官方规则](https://github.com/ClickHouse/ClickBench/blob/c61045f5e18de818d61dc8a867ac223132a6083e/README.md#rules-and-contribution)

## GitHub Actions 手动运行

[ClickBench 工作流](../../.github/workflows/clickbench.yml)进入默认分支后，打开 **Actions → ClickBench → Run workflow**，选择待测分支。普通 PR、推送和发版不会启动基准。工作流只需要仓库读取权限，在 GitHub 托管的 Linux 运行器上创建临时 PostgreSQL 18 容器。无需云服务器、数据库密码或业务快照。

每次用待测提交生成并安装 Debian 包，核对固定输入的 SHA-256。默认不勾选 soak。取 10 万行、105 列样本，执行全部 43 条查询。每组保持独立会话，关闭并行，先预热一次，再交错计时九轮。工作流比较原生 PG、关闭统计读取、默认预计算和按需计算。关闭和开启统计读取的两组共用一份预计算归档。按需组使用独立数据库，归档时不生成列统计，查询优化保持开启。Q31 和 Q33 的 LIMIT 边界存在并列，额外核对全部有序分组。

勾选 **soak** 只执行四连接连续两小时验证。它要求每轮起点间隔小于 4 秒，检查点累计时钟偏差不超过 2 秒，成功后在产物中保存 rotation/soak.json 和 SHA256SUMS。退出码非零或只有中断检查点时不计为通过。该项独立于普通 43 条查询，运行上限为 160 分钟。

默认运行摘要列出各查询耗时中位数、各组中位数之和及存储节省比例。下载 `clickbench-*` 产物获取 `sample.json`、`report.md` 和 `SHA256SUMS`，保留 14 天。样本用于开发对比，不提交官方排行榜。共享运行器速度有波动，结果不作为发版门槛。

下载并解压后，可在同一提交的仓库根目录只复算报告。将 `sample.json` 路径替换为下载位置。

```bash
python3 -B ci/clickbench_report.py sample.json "$(git rev-parse HEAD)"
```

## 本地样本

需要 Python 3.9+、curl、PostgreSQL 18 客户端及独立测试实例。用 `PGHOST`、`PGPORT`、`PGUSER` 和受保护的 `PGPASSFILE` 连接。角色需能创建数据库、安装扩展并 LOAD 模块。使用直连或会话级连接池。脚本会新建随机命名的临时库，退出时只删除本次成功创建的库。强制杀进程后要检查残留库。

```bash
src=$(git rev-parse --show-toplevel)
work=$(mktemp -d)
cd "$work"
sample="$src/benchmarks/clickbench/sample.py"
python3 "$sample" --prepare
python3 "$sample" --suite clickbench --rounds 9 --serial --include-on-demand --profile-scans \
    --candidate-version 1.8.10 --output sample.json
```

脚本对上游 PostgreSQL 建表语句、43 条查询及 TSV 前 100,000 行校验 SHA-256。从 gzip 前 40 MiB 截取样本，也可在工作目录预置 `create.sql`、`queries.sql` 和 `hits.tsv`。以上命令不清系统缓存、不连接业务表、不投稿。运行数据保存在仓库外。

`--include-on-demand` 要求两份归档的块范围、行数和压缩内容摘要相同。计时后复查 Q1、Q3、Q4、Q7 的列读取。四组共 1,548 次计时和 172 次首次访问。复算报告会检查每组结果、统计字节和解码计数。验证旧版时去掉 `--include-on-demand` 和 `--profile-scans` 并传入对应版本。

`--profile-scans` 在所有正式计时结束后，回放 ClickBench Q2、Q5、Q6、Q8、Q11、Q13、Q16～Q19、Q21～Q25、Q28、Q29、Q31、Q33～Q36、Q39、Q41 各一次。计时阶段关闭解码缓存和内部计时，回放阶段开启内部计时并复核结果摘要。默认组和按需组的列计数及分阶段耗时保存在各查询的 `scan_metrics` 中。用 `--compare` 比较 1.8.4 与 1.8.5 时还会检查两版压缩块的摘要并记录旧版计数。1.8.1 新增的 `columns.*.in_place` 统计复用解压缓冲区的文本值数。

在版本对照和四组对照中，`--profile-scans` 还会复核 Q1、Q3、Q4、Q7、Q30，并对 Q3、Q4、Q30 单独执行 `EXPLAIN (ANALYZE, BUFFERS, TIMING ON, FORMAT JSON)`。该次执行的读取计数和节点计划分别保存在 `aggregate_metrics` 和 `aggregate_plans`。1.8.2 的 `summarized_rows` 记录在读取器内汇总的输入行数，`timing_ns.aggregate` 记录块内整数汇总用时。Q19、Q33、Q28、Q29 的独立执行计划包含 SERIALIZE TEXT，前两条保存在 `group_plans`，后两条保存在 `text_plans`。1.8.5 的 `columns.*.dense` 记录整列定宽还原的值数。节点时间包含子节点，不与读取阶段重复相加。1.8.7 另对 Q29 去掉 HAVING 后的全部分组按键排序，逐字节比对原生结果，保存行数和摘要。

在独占的本地 Linux 实例上追加 `--sample-memory` 可复现 [1.7.0 的内存采样](../../docs/1.7.0/benchmarks/README.md#短时并发内存)。脚本与服务器需共享 PID 命名空间，执行账户需能够读取服务器进程的 `/proc/<pid>/smaps_rollup`。先结束串行计时，再分别用四个连接并发执行 Q3、Q4 各九轮。该选项不在 GitHub 工作流中自动开启。

在同一输入目录执行 `python3 "$src/benchmarks/clickbench/block_memory.py" > blocks.json` 可复现[分块与临时文件检查](../../docs/1.7.0/benchmarks/README.md#分块与临时文件)。脚本在新建的临时测试库中使用 1.7.0 和同一份 10 万行输入，只回放 Q3、Q4。输出记录各组查询后端的私有内存样本（字节）和写出的临时页数。

### 长连接与结果口径

- 默认对照为未安装扩展的 `plain` 和同一份归档上关闭、开启统计的 `off`、`on`。每组独占一个持久的 psql 进程，先 LOAD、SET，再开始计时。每次请求后在计时区间外核实后端 PID。切换后端或进程异常会中止测试。
- 每条查询每组先记录一次 `first_ms`，再轮换各组执行次序，至少计时 9 轮。一次完整运行计时 43 × 3 × 9 = 1,161 次，另有 129 次首次访问。首访可能命中先前查询或导入留下的缓存。磁盘冷读需要独立实验。
- 计时从 psql 提交 SQL 到接收结果，排除连接、设置、结果摘要、PID 检查及执行计划。每条查询看 `median_ms` 与 `on_over_plain`，合计看 `total_median_ms`。输出的 `result_bytes` 是客户端 CSV 大小。空间节省按回收空间后原表与块表的关系总大小计算，含各自索引及 TOAST。扩展今后新增存储关系时须纳入计算。
- 逐行核对各数据库的完整行多重集摘要。检查 `stable`、`plain_on_equal`、`off_on_equal`、`demand_on_equal` 或 `previous_on_equal`。命中优化时核对结果。普通查询的并列排序与 LIMIT 可能改变返回次序或成员，需复核完整分组。保留历史报告原有的三轮、新连接口径，不能与这批数字直接拼接。
- `--suite projections` 固定同一小时，读取 1、3、10、105 列，过滤和排序所需的列计入宽度。三组必须返回非空且一致的完整结果。输出 `buffer_plans` 供复查。BUFFERS、耗时、CSV 字节均不能单独证明按列物理读取。[验收要求](https://github.com/LiukerSun/pg_sensor_compress/issues/5)还需目标数据段请求、TOAST、实际 I/O、解压和类型还原的独立证据。

### 缓存开关对照

`--toggle` 可指定模块实际注册的布尔 GUC。先在加载被测模块的会话查看 `pg_settings`。每个开关值使用独立连接，按相同 SQL 在各自会话中预热和重复测量。`--toggle` 和 `--compare` 互斥。1.4 只有归档统计开关，下面示例用于验证会话和分组逻辑。

```bash
python3 "$sample" --toggle sensor_compress.enable_archive_stats --output stats-switch.json
```

插件解码缓存实现后，用实际开关替换示例参数，另采集该连接的命中、缺失、淘汰和复用字节增量。未知开关会报错。重复访问变快不能直接换算为缓存命中率。

## 核对升级影响

`--compare BASELINE_DIR` 使用第三个库并加载独立编译的基线模块，输出 `comparison.json`。三组为普通 PG、基线 `previous` 和候选 `on`。两份构建各自使用模块默认配置。候选默认使用服务器已安装的模块，也可指定 `--candidate-dir`。两个版本的 SQL 文件与动态库应当匹配，编译选项应相同。

不传版本号时，按各构建控制文件选择 SQL 版本。可用 `--baseline-version` 和 `--candidate-version` 指定对应的 SQL 版本。Git 发布标签和 SQL 版本分开记录，例如 `v1.4.9` 的 SQL 扩展版本是 `1.4`。只指定 SQL 版本不能切换动态库。

以下示例在本机为两个 Git 提交构建独立模块，使用完整检出和 PostgreSQL 18 开发包。使用受信任、服务账户可读取的路径，避免覆盖已安装的文件。

```bash
set -euo pipefail
build_archive_module() {
    local ref=$1 dir=$2
    mkdir -p "$dir/extension"
    git -C "$src" archive "$ref" Makefile '*.c' '*.h' sensor_compress.control 'sensor_compress--*.sql' |
        tar -xf - -C "$dir/extension"
    make -C "$dir/extension" PG_CONFIG=pg_config with_llvm=no -j3
    python3 - "$dir" <<'PY'
from pathlib import Path
import sys
directory = Path(sys.argv[1]).resolve() / "extension"
control = directory / "sensor_compress.control"
control.write_text(control.read_text().replace("$libdir/sensor_compress",
                   (directory / "sensor_compress").as_posix()))
PY
}
build_archive_module v1.8.4 "$work/baseline"
build_archive_module HEAD "$work/candidate"  # 已提交的 1.8.5 版本
python3 "$sample" --compare "$work/baseline" --candidate-dir "$work/candidate" \
    --baseline-version 1.8.4 --candidate-version 1.8.5 \
    --suite clickbench --rounds 9 --serial --profile-scans --output compare.json
python3 "$sample" --compare "$work/baseline" --candidate-dir "$work/candidate" \
    --baseline-version 1.8.4 --candidate-version 1.8.5 --compare-on-demand \
    --suite clickbench --rounds 9 --serial --profile-scans --output demand.json
```

第一轮保留默认预计算。第二轮的 `--compare-on-demand` 要求 `--compare` 和 `--profile-scans`，两版均按需计算，确认两侧未存储列统计且压缩块摘要相同。两轮都记录各自的原生 PG 基线。四组统计策略对照另用上面的 `--include-on-demand` 命令，复现 1.8.5 本地报告时加 `--candidate-dir "$work/candidate"`。每轮都用独立输出文件。

脚本只在创建扩展的连接设置 `extension_control_path`。记录实际 `extversion` 和 C 函数的 `probin`，并校验独立目录中的模块绝对路径和 SHA-256。可对同一 SQL 版本的不同模块做比较。仅在候选构建使用旧式行数组载荷时加 `--profile-decoder`，单独预热并测量解压字节、还原数组、逐行计数三条累计耗时，结果在 `decoder_ms`。

### 复现 1.8.10 对照

使用上面的 `build_archive_module` 函数和固定样本目录。以下命令假设 `HEAD` 为已提交的 1.8.10 源码，PostgreSQL 服务账户能读取两个独立模块目录。主对照与 1.8.9 的发布样本均用 `shared_buffers=128MB`、`work_mem=4MB`。1.8.10 保持默认 `sensor_compress.archive_topn_kb=4096`。可在独立实例先用 `SHOW shared_buffers;` 核查，原始文件内 `settings.shared_buffers` 的单位为数据库页。

```bash
build_archive_module v1.8.9 "$work/base189"
build_archive_module HEAD "$work/build1810"
args=(--candidate-dir "$work/build1810" --candidate-version 1.8.10 --suite clickbench --rounds 9 --serial --profile-scans)
base=(--compare "$work/base189" --baseline-version 1.8.9)
python3 -B "$sample" "${args[@]}" --include-on-demand --output click.json
python3 -B "$sample" "${args[@]}" "${base[@]}" --output compare.json
python3 -B "$sample" "${args[@]}" "${base[@]}" --compare-on-demand --output demand.json
python3 -B "$sample" "${args[@]}" "${base[@]}" --compare-on-demand --output demand-repeat.json
for f in click compare demand demand-repeat; do
    python3 -B "$src/ci/clickbench_report.py" "$f.json" "$(git -C "$src" rev-parse HEAD)" > "$f.md"
done
```

Q33 和 Q36 保留原始 SQL 计时及首次输出，逐轮检查稳定性。在计时之外核对 Q33 的全部 100,000 组和十个互异成员。Q36 按计数降序、ClientIP 升序核对全部 7,071 组，检查第十名和第十一名的计数边界、实际前十名集合与顺序。只允许相同计数的成员交换位置。诊断回放记录两个查询的 `group_plans`、`topn_*` 和临时页，保留上一版全部分组检查。另有一组使用 `shared_buffers=16MB` 的记录，详情见[报告](../../docs/1.8.10/benchmarks/README.md)。

### 复现 1.8.9 对照

在固定输入所在目录中，使用上面的 `build_archive_module` 函数。以下命令假设 `HEAD` 为已提交的 1.8.9 源码。请让 PostgreSQL 服务账户能够访问两个模块目录。保持 `work_mem=4MB` 和默认 512 KiB 的块内分组预算。

```bash
build_archive_module v1.8.8 "$work/base188"
build_archive_module HEAD "$work/build189"
args=(--candidate-dir "$work/build189" --candidate-version 1.8.9 --suite clickbench --rounds 9 --serial --profile-scans)
base=(--compare "$work/base188" --baseline-version 1.8.8)
python3 -B "$sample" "${args[@]}" --include-on-demand --output click.json
python3 -B "$sample" "${args[@]}" "${base[@]}" --output compare.json
python3 -B "$sample" "${args[@]}" "${base[@]}" --compare-on-demand --output demand.json
python3 -B "$sample" "${args[@]}" "${base[@]}" --compare-on-demand --output demand-repeat.json
for f in click compare demand demand-repeat; do
    python3 -B "$src/ci/clickbench_report.py" "$f.json" "$(git -C "$src" rev-parse HEAD)" > "$f.md"
done
```

1.8.9 的诊断回放增加 Q9、Q10、Q12、Q14、Q15。对 Q9–19、Q28、Q29、Q34 和 Q35，去掉 HAVING、排序和 LIMIT，再按分组键排序，逐字节比较所有模式下的完整结果，记录 `complete_rows` 和 `complete_sha256`。Q5、Q6 直接核对精确去重值。另用 Q33 的两个键和 COUNT 回放高基数回退，保存在 `high_cardinality`。这些检查在计时结束后执行。原始 Q33 仍单独核对完整分组和前十名成员。详见[结果与原始文件](../../docs/1.8.9/benchmarks/README.md)。

### 复现 1.8.8 对照

使用前面的 `build_archive_module` 函数和已准备好固定样本的工作目录，`HEAD` 为提交后的 1.8.8 源码。确保 PostgreSQL 服务账户可读取两个模块。在独立实例上按顺序运行。

```bash
build_archive_module v1.8.7 "$work/base187"
build_archive_module HEAD "$work/build188"
args=(--candidate-dir "$work/build188" --candidate-version 1.8.8 --suite clickbench --rounds 9 --serial --profile-scans)
base=(--compare "$work/base187" --baseline-version 1.8.7)
python3 -B "$sample" "${args[@]}" --include-on-demand --output click.json
python3 -B "$sample" "${args[@]}" "${base[@]}" --output compare.json
python3 -B "$sample" "${args[@]}" "${base[@]}" --compare-on-demand --output demand.json
python3 -B "$src/benchmarks/clickbench/archive_pair.py" --previous "$work/base187" --candidate "$work/build188" --output archive.json
```

Q33 保留原始 `ORDER BY c DESC LIMIT 10` 和输出摘要。固定样本有 100,000 个分组，每组计数为 1。计时后增加分组键作为次序，取上限 100,000，逐字节核对每一组。同时检查每个计时组的十个成员互异且都能在原表完整结果中找到。首轮输出和对应位置分别保存在 `limited_output` 和 `limited_ranks`，正式九轮摘要必须稳定。若数据分布改变则中止核对。

`archive_pair.py` 使用相同 ClickBench 输入和默认策略，两个独立数据库每轮交换写入顺序。每次重新导入 10 万行，开启内部计时，记录单次 `compress_expired` 调用和 WAL 变化。四轮逐次核对压缩块、统计和完整行摘要。详情见[报告](../../docs/1.8.8/benchmarks/README.md)。

### 复现 1.8.7 对照

使用前面的 `build_archive_module` 函数，在已准备好固定样本的工作目录中执行。`HEAD` 应为本版源码。两次默认策略分别发起独立运行，保留全部结果。

```bash
build_archive_module v1.8.6 "$work/base186"
build_archive_module HEAD "$work/build187"
args=(--candidate-dir "$work/build187" --candidate-version 1.8.7 --suite clickbench --rounds 9 --serial --profile-scans)
base=(--compare "$work/base186" --baseline-version 1.8.6)
python3 -B "$sample" "${args[@]}" --include-on-demand --output click.json
python3 -B "$sample" "${args[@]}" "${base[@]}" --output compare.json
python3 -B "$sample" "${args[@]}" "${base[@]}" --compare-on-demand --output demand.json
python3 -B "$sample" "${args[@]}" "${base[@]}" --output confirm.json
```

以下是追加的手动测试。`compression` 对照同一 ClickBench 样本的三种压缩策略，`mixed-click` 进行普通表混合回放。`wave`、`paired`、`mixed-wave` 和 `retention` 独立使用合成波形。需要本机独占的 Linux PostgreSQL 18 试验实例、`pgstattuple` 和本地数据目录读取权限。以集群所有者在试验环境中串行运行。脚本只操作本次新建的随机数据库，退出时删除这些数据库。请勿在业务实例上运行。`paired` 的两侧各用独立库、独立模块。同一时刻不跑其他任务，避免干扰 WAL 与文件系统读数。

```bash
for suite in compression mixed-click wave paired mixed-wave retention; do
    python3 -B "$src/benchmarks/lifecycle.py" "$suite" \
        --candidate-dir "$work/build187" --baseline-dir "$work/base186" \
        --output "$suite.json"
done
```

[归档策略与查询报告](../../docs/1.8.7/benchmarks/README.md)和[生命周期报告](../../docs/1.8.7/benchmarks/lifecycle.md)列出计量口径。保留每次查询和写入时间、分批计数、时间曲线及原始摘要。历史文件可执行 `sha256sum -c SHA256SUMS` 离线校验。

### 复现 1.8.6 对照

使用上面的构建函数，在固定输入目录执行。候选使用 1.8.6 源码，旧版和候选必须分开构建。两小时证据来自 1.8.5 的独立 Linux 运行器。以下最后一条使用相同的 1.8.5 版本和严格的连续性条件。

```bash
build_archive_module v1.8.5 "$work/base185"
build_archive_module HEAD "$work/build186"
python3 -B "$sample" --candidate-dir "$work/build186" --candidate-version 1.8.6 --suite clickbench --rounds 9 --serial --profile-scans --include-on-demand --output click.json
python3 -B "$sample" --candidate-dir "$work/build186" --candidate-version 1.8.6 --suite clickbench --rounds 9 --serial --profile-scans --compare "$work/base185" --baseline-version 1.8.5 --output compare.json
python3 -B "$sample" --candidate-dir "$work/build186" --candidate-version 1.8.6 --suite clickbench --rounds 9 --serial --profile-scans --compare "$work/base185" --baseline-version 1.8.5 --compare-on-demand --output demand.json
python3 -B "$src/benchmarks/clickbench/soak.py" --candidate-dir "$work/base185" --candidate-version 1.8.5 --seconds 7200 --interval 2 --require-continuous --output soak.json
```

### ClickBench 资源检查

在同一独占的本地 Linux PostgreSQL 18 实例上，继续使用上述构建函数、工作目录与固定输入。执行账户需能读取测试后端的 `/proc/<pid>/smaps_rollup`，服务器要有 4 个可用并行工作进程。按顺序运行。每次新建临时库，结果单独保存。脚本检测工作进程不足、计数超限、摘要不符或压测没有重叠时会报错。

```bash
resource="$src/benchmarks/clickbench/resources.py"
python3 -B "$resource" --candidate-dir "$work/candidate" --suite admission --v184 "$work/baseline" --output admission.json
python3 -B "$resource" --candidate-dir "$work/candidate" --suite mixed --block-rows 100 --output mixed.json
python3 -B "$src/benchmarks/clickbench/soak.py" --candidate-dir "$work/candidate" --seconds 7200 --interval 2 --output soak.json
```

- `admission` 用同一行集和查询顺序，在 1、4、8、16 连接下对照 1.8.4、1.8.5 关闭准入策略、1.8.5 开启准入策略。按连接循环分配 32、0、1、8 MiB，0 关闭缓存。默认 12 轮，轮换 Q5、Q6、Q21、Q34。另在 1 MiB 下先预热 Q5，插入三条其他查询，再检查 Q5 的命中。
- `mixed` 每次保留 960 个冷块和相同的 4,000 行待写数据。交替运行无读、串行读、并行读三组各三轮。查看 `ingest` 内的独立读写时间区间、进程、写入吞吐和分位数。
- `soak.py` 保持同一批四个连接两小时，按 0、1、8、32 MiB 分配，轮换上面四条和 Q29。每轮起点目标间隔 2 秒，每分钟更新 `soak.checkpoint.json`。正常结束后保存完整 `soak.json` 并删除临时检查点。若中断，检查点只能证明已记录的时长。试验中途不清空缓存，结束时检查清空、再填充、再次清空和断开。
- 主机挂起或虚拟机暂停时，单调时钟和 UTC 可能相差很大。脚本核对各检查点的 `elapsed_s`、`at` 和最长起点间隔 `max_start_gap_s`。以上述 2 秒间隔运行时，任一检查点的两种累计时长相差超过 2 秒，或者轮间隔达到 4 秒，都会提示运行有间断。原始结果仍会保存。每次复测用独立文件名，分别报告实际时长、间隔与查询数。
- 从仓库根目录运行 `python3 -B -m unittest ci.test_clickbench_report ci.test_clickbench_admission ci.test_clickbench_resources`，可离线复核[本版样本](../../docs/1.8.5/benchmarks/README.md)及历史报告。脚本检查数据、计数、计划与预算，CI 不重复运行性能测试。

以下仅用于复现 [1.8.4 资源检查](../../docs/1.8.4/benchmarks/README.md)，这里的 `$work/baseline` 指上面构建的 v1.8.4。

```bash
build_archive_module 0bccd9627c07ad77703c65134610d47fad0ae280 "$work/v15"
resource="$src/benchmarks/clickbench/resources.py"
python3 -B "$resource" --candidate-dir "$work/baseline" --suite parallel --output parallel.json
python3 -B "$resource" --candidate-dir "$work/baseline" --suite parallel --block-rows 100 --output parallel-1000.json
python3 -B "$resource" --candidate-dir "$work/baseline" --suite cache-memory --v15 "$work/v15" --output cache-memory.json
python3 -B "$resource" --candidate-dir "$work/baseline" --suite recovery --output recovery.json
```

- `parallel` 在同样的输入上按 400 或 100 行分块。固定前 96,000 行，读写交叉时追加其余 4,000 行，再归档全部热行进行九轮比较。主动取消 Q29 会让服务器输出一条预期错误，脚本核对 SQLSTATE、工作进程退出和重试结果。
- `cache-memory` 比较原生、1.5 及候选版本的缓存成本，再跑 1、4、8、16 个连接。默认 `--waves 12`，每轮记录各后端的私有内存、RSS、高水位和 PSS 样本。增大轮数会增大报告文件。
- `recovery` 保持 4 个连接。默认 `--cycles 24`，每轮轮换五条查询、检查上下文、清空后取样。可以增加循环次数。每轮只保存清空前后的两个进程快照。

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
