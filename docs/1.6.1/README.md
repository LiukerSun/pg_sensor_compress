# 1.6.1 · 文本设备索引与会话缓存

[ClickBench 实测](benchmarks/README.md) · [手动 ClickBench](../../benchmarks/clickbench/README.md#github-actions-手动运行) · [历史报告](history/README.md) · [1.6 延迟物化](../1.6/README.md) · [1.5 块格式和类型](../1.5/README.md) · [普通表归档限制](../../README.md#使用限制)

已有应用继续向原表写入，用 `events_all` 查询冷热数据。1.6.1 沿用 SCC1 和 SCB1 格式。新功能按需开启，升级不会自动回填索引、重写历史块或在 `INSERT` 时执行压缩。

## 安装与升级

以下命令适用于 PostgreSQL 18、UTF8 数据库和 Debian 系系统。源码构建方法如下。使用预编译包时，按[发布说明](../1.4/release.md#版本与文件)核对版本。

```sh
sudo apt-get install build-essential postgresql-server-dev-18 libzstd-dev
PG_CONFIG=/usr/lib/postgresql/18/bin/pg_config
make PG_CONFIG="$PG_CONFIG" with_llvm=no
sudo make PG_CONFIG="$PG_CONFIG" with_llvm=no install
```

旧包 `v1.6.20` 的 SQL 扩展版本是 `1.6`，可以直接升级到 `1.6.1`。Debian 包管理器使用 `1:1.6.1` 来保证版本顺序，SQL 命令只写 `1.6.1`。

升级前备份并演练恢复。替换库文件时先停止使用旧库的进程，安装后重建连接或重启测试实例。检查目标数据库是否已安装扩展。

```sql
SELECT installed_version, default_version
FROM pg_available_extensions WHERE name='sensor_compress';
```

- 新数据库执行 `CREATE EXTENSION sensor_compress VERSION '1.6.1';`。
- 已安装旧版的数据库执行 `ALTER EXTENSION sensor_compress UPDATE TO '1.6.1';`。每个数据库单独执行。旧视图保留。如从 1.4 或 1.5 升级，按 [1.6 说明](../1.6/README.md#安装与升级)核对每张表的原配置并重新绑定。
- 每个查询连接加载规划器钩子。连接池应在物理连接初始化时加载。没有预加载时，首次查询可能走完整解码路径。

```sql
LOAD 'sensor_compress';
SELECT extversion FROM pg_extension WHERE extname='sensor_compress';
```

## 文本设备索引

在空测试库中，以表所有者执行下例。已有表跳过建表和示例数据，沿用现有时间列和保留策略。

```sql
CREATE TABLE public.events (
    recorded_at timestamptz, sensor_id varchar(64), reading double precision
);
CALL sensor_compress.configure_archive('public.events','recorded_at',7,86400);
INSERT INTO public.events VALUES
    (now() - interval '9 days', 'A01', 20.5),
    (now() - interval '8 days', 'B02', 11.0),
    (now(), 'A01', 21.0);
SELECT sensor_compress.compress_expired('public.events',10000);
CALL sensor_compress.configure_device_index('public.events','sensor_id',false);
SELECT sensor_compress.backfill_device_index('public.events',100);
SELECT count(*) AS unknown_blocks FROM public.events_sc_blocks WHERE device_ids IS NULL;
ANALYZE public.events_sc_blocks;

EXPLAIN (ANALYZE, BUFFERS)
SELECT recorded_at,reading FROM public.events_all
WHERE sensor_id='A01' ORDER BY recorded_at;
```

归档移动两行，原表保留一行。最后一条查询应返回设备 A01 的两行。调度器定期调用 `compress_expired`，不需要额外写入触发器。

1. 绑定独立于时间列的一列，支持 `smallint`、`integer`、`bigint`、`text` 和 `varchar`，要求 `columnar=true`。首次绑定会修改块表、创建 GIN 索引与未知块的部分索引、更新视图。安排维护窗口。不能直接更换绑定列。
2. 整数设备号保持原值。文本按 UTF8 字节计算 64 位 FNV-1a 指纹。每块保存去重的非空键。碰撞可能增加候选行，原始 SQL 始终复核。不要把指纹用于身份校验、唯一性判断或对外匿名化。
3. 只有确定性排序规则下的内置文本等值比较才使用指纹。简单等值可过滤行，最多 256 项的简单 `IN` 可筛块。排序、范围比较、非确定性排序规则和无法识别的表达式由 PostgreSQL 处理。是否使用 GIN 取决于执行计划。
4. 之前的块若 `device_ids IS NULL`，查询仍会检查它们。将回填放在独立事务里，每次 1 到 10,000 块，默认 100。每批完整解码并更新元数据。中断后可重试。被锁定的块会跳过，返回 0 后仍需确认未知块数归零。空数组表示该块设备号全为空。
5. 若主要查单设备长时间趋势，可在副本测试按设备分块。先保留时间跨度，只改变分组，再单独改变跨度。两项都仅影响后续归档。迟到行、批次和大小上限可让同一时间段产生多个块。

```sql
CALL sensor_compress.configure_device_index('public.events','sensor_id',true);
-- 单独试验 30 天跨度
CALL sensor_compress.configure_archive('public.events','recorded_at',7,2592000);
SELECT hot_days,block_seconds,device_column,group_by_device FROM public.events_sc_config;
-- 恢复 1 天跨度和设备混排，保留设备索引
CALL sensor_compress.configure_archive('public.events','recorded_at',7,86400);
CALL sensor_compress.configure_device_index('public.events','sensor_id',false);
```

## 会话缓存

缓存默认关闭。适合重复读取相同历史列的长连接。先在单个会话内测试。以下 64 MiB 仅为测试值。

```sql
SET max_parallel_workers_per_gather=0;
SET sensor_compress.archive_cache_kb=65536;
SET sensor_compress.enable_archive_cache=on;
SET sensor_compress.enable_archive_timing=on;
SELECT sensor_compress.archive_metrics(true);
SELECT sum(reading+0) FROM public.events_all;
SELECT sum(reading+0) FROM public.events_all;
SELECT sum(reading+0) FROM public.events_all;
SELECT sensor_compress.archive_metrics(true);
SELECT sensor_compress.archive_cache_clear();
RESET sensor_compress.enable_archive_timing;
RESET sensor_compress.enable_archive_cache;
RESET sensor_compress.archive_cache_kb;
RESET max_parallel_workers_per_gather;
```

- 每次先从当前快照取片，比较有效角色、行类型、列号、列类型与修饰符、行数、长度和压缩内容。只缓存完整列。并行模式跳过缓存。结果仍经过 PostgreSQL 的权限和条件检查。
- `enable_archive_tuple_cache` 在缓存开启时默认允许复用完整行。第一次读取填充列，下一次完整列命中时可按预算构建投影，之后相同投影才可能复用。只要有列失效、行号不完整或布局不符，就走常规组装。每个锚定列只保留一种投影。缓存不存储完整 SQL 查询结果。
- `archive_cache_kb` 默认 16,384 KiB，限制单后端保留的列和元组。组装结果、解压临时空间、分配器保留、`work_mem`、并行进程、共享缓冲区需另计。16 个会话每个 128 MiB，单是缓存预算就有 2 GiB。低命中时先减小或关闭缓存。
- `hits`、`misses`、`evictions` 按列请求计。`tuple_build_rows`、`tuple_hit_rows` 按行计。`timing_ns` 包括 `slice`、`lookup`、`compare`、`decompress`、`restore`、`filter`、`emit`。计时有开销，性能测量与诊断分开。指标属于当前后端，`archive_metrics(true)` 读取并重置累计计数。

## 关闭与恢复

```sql
SET sensor_compress.enable_archive_tuple_cache=off;
SELECT sensor_compress.archive_cache_clear();
SET sensor_compress.enable_archive_cache=off;
SET sensor_compress.enable_archive_device_index=off;
SET sensor_compress.enable_archive_late_materialization=off;
DISCARD PLANS;
```

这些开关只影响当前会话。仅关行复用时，仍可保留列缓存。停用设备筛块不会移除已有索引，也不会停止后续归档维护元数据。需要暂停归档时停掉调度任务。不要手工修改块表。回退扩展版本应恢复升级前的数据库和匹配的库文件，另行处理备份后写入。保留旧版实例或备份，直至完成查询和写入核对。
