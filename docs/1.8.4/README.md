# 1.8.4 · 分组文本、并行和缓存

[首页](../../README.md) · [ClickBench 报告和原始数据](benchmarks/README.md) · [1.8.3 升级说明](../1.8.3/README.md) · [归档限制](../../README.md#使用限制)

## 安装和升级

使用 PostgreSQL 18。升级前备份并演练恢复。按[快速开始](../../README.md#快速开始)安装匹配的共享库及 SQL 文件，重建所有使用旧库的连接。启动时预加载的实例需重启。

- 新库执行 `CREATE EXTENSION sensor_compress VERSION '1.8.4';`。已有 1.8.3 的库逐库执行 `ALTER EXTENSION sensor_compress UPDATE TO '1.8.4';`。
- 在查询连接执行 `LOAD 'sensor_compress';` 或[预加载](../1.4/archive-stats.md#新连接启用)。已有 1.8.3 视图、块和应用 SQL 均无需改动。新函数只用于规划时替换。
- 保留默认预计算和[按表启用按需统计](../1.7.0/README.md)两种策略。解码缓存默认关闭。下面的开关按连接生效，改变规划开关后应让已准备的语句重新规划，例如执行 `DISCARD PLANS;`。

## 分组文本

当一个归档视图的分组键直接使用内置三参数 `regexp_replace(文本列, 常量模式, 常量替换)`，规划器可在表达式求值期间复用相同输入的结果。首次计算和未命中仍调用 PostgreSQL 的原函数。原始排序规则、NULL、错误、聚合、排序和 HAVING 语义保留。权限不足、非确定性排序规则、动态参数、窗口、分组集、超过四个分组键等情形保留原计划。内部函数不供应用直接使用。

每个执行进程的每个表达式实例有 128 个槽。哈希只选槽，命中要求输入逐字节一致。输入和结果合计超过 1,024 字节就跳过。前 255 次探测命中少于 16 次时，从第 257 次起直接求值。每实例最多 128 KiB 数据加槽表和分配开销，随表达式上下文释放。长连接解码缓存关闭时也可使用。`length` 仍由 PostgreSQL 原生计算。

```sql
LOAD 'sensor_compress';
BEGIN;
SET LOCAL max_parallel_workers_per_gather = 0;
CREATE TEMP TABLE visits(ts int, url text);
INSERT INTO visits SELECT i, 'https://site' || (i%3) || '/a' FROM generate_series(1,90) AS i;
CALL sensor_compress.configure_archive('visits','ts',0,100,'s');
SELECT sensor_compress.compress_expired('visits');
SELECT sensor_compress.archive_metrics(true);
SELECT regexp_replace(url,'/a$','') AS site, count(*) FROM visits_all GROUP BY 1 ORDER BY 1;
SELECT sensor_compress.archive_metrics(true);
ROLLBACK;
```

输出三个站点，各 30 行。查看 `regexp_calls`、`regexp_hits`、`regexp_bypasses` 及累计申请的 `text_allocated_bytes`。最后一项不代表当前保留量。用 `EXPLAIN (VERBOSE, COSTS OFF)` 查看分组键。可设 `sensor_compress.enable_archive_text_reuse=off` 关闭复用。

## 并行和内存边界

下表参数共用 `sensor_compress.` 前缀。关闭布尔项用 `SET … = off`。

| 参数 | 默认值 | 作用 |
| --- | --- | --- |
| `archive_parallel_min_blocks` | 64 | 按规划器估计的块行数决定是否补充并行顺扫路径。0 停止补充 |
| `archive_parallel_max_workers` | 4 | 补充路径请求的工作进程数上限，范围 0～4。0 停止补充 |
| `enable_archive_cache` | off | 开启进程内解码向量 LRU。关闭时清空该连接 |
| `archive_cache_kb` | 16384 | 每个后端可保留 0～1048576 KiB。缩小时先释放完整元组，再淘汰向量 |
| `enable_archive_tuple_cache` | on | 会话缓存开启时允许保存完整元组。关闭时立即释放副本并保留向量 |
| `enable_archive_timing` | off | 开启分阶段计时，会增加测量开销 |
| `enable_archive_projection`、`enable_archive_late_materialization` | on | 分别控制按列投影和先过滤后还原 |
| `enable_archive_stats`、`enable_archive_device_index` | on | 分别控制统计改写和设备索引裁剪 |
| `enable_columnar_writes` | on | 支持列式的绑定写入 SCC1。关闭后写 SCB1 |

PostgreSQL 可独立生成并行路径，`Parallel Append` 也可为冷热两条分支另外申请进程。需要硬性限制单个 Gather 时，同时设置 `max_parallel_workers_per_gather`，设为 0 可强制串行。总量受 `max_parallel_workers`、`max_worker_processes` 和实时空闲进程约束。更新块表统计后检查 `EXPLAIN (ANALYZE, VERBOSE, BUFFERS, TIMING OFF)` 的 Workers Planned、Workers Launched 和每个工作进程在读取函数上的 Actual Loops。启动的进程可能只读热表或分不到块。小查询和高频写入场景先保留默认成本参数。

- 单连接保留量为 `vector_cache_bytes + tuple_cache_bytes = cache_bytes`。`cache_limit_bytes` 是当前预算。`cache_peak_bytes` 记录上次重置以来的峰值，降低预算后历史峰值可能高于新预算。精确匹配当前角色、行类型、列号、类型、长度及可见压缩字节后才能复用。完整投影已命中时，按本次过滤得到的源行号取子集。稀疏向量不会进入缓存。
- 所有启用连接的预算之和约束常驻缓存。16 个连接各 16 MiB 对应 256 MiB。查询临时向量、去 TOAST、正则、元组存储、排序和哈希另计。并行时绕过解码缓存，每个工作进程及主进程仍各有查询内存。`work_mem` 按操作分配，哈希还受 `hash_mem_multiplier` 影响。进程总量还包括后端基础开销、分配器保留、共享缓冲区和其他后台进程。
- `SELECT sensor_compress.archive_metrics(true);` 先返回当前连接的计数，再清零并把缓存峰值重置到当前保留量。不传参数只读。主进程的计数不含工作进程。`SELECT sensor_compress.archive_cache_clear();` 清空当前连接，连接断开也会释放。`pg_backend_memory_contexts` 中名为 `archive vector` 的上下文总量可在语句间交叉核对。
- `columns` 记录各列请求、压缩字节和还原量。`filter_input_rows`、`filter_output_rows`、`emitted_fields`、`summarized_rows` 反映实际处理范围。`hits`、`misses`、`evictions`、`reused_bytes`、`tuple_subset_rows`、`oversize_bypasses` 和 `parallel_bypasses` 用于排查缓存效果。`timing_ns` 分解取片、查找、比较、解压、类型还原、输出、读取器过滤及正则替换。执行器过滤和输出测量见[缓存成本](benchmarks/README.md#缓存成本)。

## 块格式和可中断迁移

沿用[原有格式](../1.5/README.md#scc1-格式)。SCB1 保存整批行的文本表示，读取时整块还原。SCC1 使用网络字节序。前 16 字节是标识、目录 CRC32C、行数和列数。随后每列 16 字节，依次保存稳定类型编号、typmod、原始长度和压缩长度。目录后各列依序存放 SCV1、原始数据 CRC32C 和一个 Zstandard 9 级帧。解压后先读非空位图，再读非空值。变长值前有四字节长度。目录和访问到的列均检查边界和校验码，全面校验须读取全部列。

SCC1 需要 UTF8。支持 boolean、smallint、integer、bigint、real、double precision、date、time、timestamp、timestamptz、numeric、text、varchar、char(n)、bytea、uuid。含域、枚举、数组等不支持类型的表沿用兼容路径。单块最多 100,000 行，列流原始数据合计最多 8 MiB。归档执行往返检查，无法无损还原则终止。

1. 1.8.3 升级无需转换块。若另有 1.4 或更早的旧绑定，表所有者先保留原参数和权限，在维护窗口按[旧表重绑说明](../1.5/README.md#安装和配置)更新配置，确认 `columnar` 为真。先备份，记录原始行数、字段摘要和剩余块数。
2. 下面以 `public.events` 为例。每次调用处理一个块，用独立短事务提交。可设置 `statement_timeout`，取消或报错后回滚当前事务。已提交的块仍可与旧块一起读，继续执行同一批处理语句即可。批量参数范围为 1～10,000 块。
3. 选块使用 `FOR UPDATE SKIP LOCKED`。返回 0 也可能是有块被锁定。等其他迁移事务结束后再查剩余块数，确认原表和历史行的完整多重集一致。旧写入任务仍在产生 SCB1 时先统一写入策略。

```sql
SELECT columnar FROM public.events_sc_config;
SELECT count(*) AS pending FROM public.events_sc_blocks
WHERE substring(payload FROM 1 FOR 4) = 'SCB1'::bytea;
BEGIN;
SET LOCAL statement_timeout='30s';
SELECT sensor_compress.repack_archive('public.events',1,true);
COMMIT;
```

反向转换时，在所有归档连接禁用 `enable_columnar_writes`，将第三个参数改为 `false`，逐批核对剩余 SCC1。反向转换只改变块格式。完整降级需恢复升级前的备份和匹配的库文件，并重放后续变更。不要让旧库读取它不支持的块或视图。

## 任务与证据

每项原始数据沿用其采集版本。历史规模与业务测试本次未重跑。当前版的 [ClickBench 运行方法](../../benchmarks/clickbench/README.md#clickbench-资源检查)与[离线校验](../../ci/test_clickbench_resources.py)可独立使用。

| 任务 | 回归和验证 | 计划、计数与原始样本 |
| --- | --- | --- |
| #5 按列、#6 二进制 | [列回归](../../sql/archive_columns.sql)、[跨库恢复](../../ci/archive_roundtrip.py) | [投影](../1.6.1/history/projections.json.gz)、[编解码](../1.6.1/history/codec.json.gz)、[历史报告](../1.6.1/history/README.md) |
| #7 并行、#13 并发归档 | [设备查询与混读](../../sql/archive_resources.sql)、[快照](../../ci/archive_roundtrip.py) | [250 块](benchmarks/parallel.json.gz)、[1,000 块](benchmarks/parallel-1000.json.gz)、[历史异常恢复](../1.6.1/history/limits.json.gz)、[多写入者](../1.6.1/history/mixed-shared.json.gz) |
| #8、#15、#16 缓存与内存 | [预算及失效](../../sql/archive_performance.sql)、[资源检查](../../benchmarks/clickbench/resources.py) | [固定会话和阶段计时](benchmarks/cache-memory.json.gz)、[反复释放](benchmarks/recovery.json.gz)、[历史内存](../1.6.1/history/memory.json.gz) |
| #11 延迟物化、#14 设备索引 | [过滤回归](../../sql/archive_filters.sql)、[文本回归](../../sql/archive_text.sql) | [选择性](../1.6/benchmarks/selectivity.json.gz)、[设备](../1.6/benchmarks/devices.json.gz) |
| #12 历史规模对照 | [离线复算](../../ci/test_archive17.py) | [历史构建](../1.6.1/history/build-scale.json.gz)、[查询回放](../1.6.1/history/replay-scale.json.gz) |
| #4 后续版本的统计、文本、整数及分组 | [按需统计](../../sql/archive_on_demand.sql)、[文本](../../sql/archive_text.sql)、[计划复核](../../ci/test_clickbench_report.py) | [四组](benchmarks/click.json.gz)、[默认版本对照](benchmarks/compare.json.gz)、[按需版本对照](benchmarks/demand.json.gz) |
