# 1.8.10 · 按出现次数选取整数分组

[项目首页](../../README.md) · [ClickBench 实测](benchmarks/README.md) · [1.8.9 块内分组](../1.8.9/README.md) · [长期目标 #4](https://github.com/LiukerSun/pg_sensor_compress/issues/4)

查询“出现最频繁的十组设备和事件”时，如果不同的组合很多，PostgreSQL 可能先为每个组合维护聚合状态，分批写到临时文件，最后只返回十行。1.8.10 在符合条件的执行计划里加入 `Archive Top-N`，先对完整输入计数，仅将入选分组的全部原始行交给 PostgreSQL 做最终聚合。应用仍向原表写入、查询 `*_all` 视图。

## 安装和升级

适用于 PostgreSQL 18。先在独立实例验证备份可恢复，按[安装说明](../../README.md#快速开始)安装新文件，重新建立已加载旧模块的连接。空库执行 `CREATE EXTENSION sensor_compress;`，已有数据库逐库升级。

```sql
ALTER EXTENSION sensor_compress UPDATE TO '1.8.10';
SELECT extversion FROM pg_extension WHERE extname='sensor_compress';
LOAD 'sensor_compress';
SHOW sensor_compress.archive_topn_kb;
```

已有归档、列帧、视图、索引和统计无需重写。可将 `sensor_compress.archive_topn_kb` 设为 0 并重新规划，以停用新路径。若需回退整个扩展，请停止写入和归档，在独立实例安装旧版文件，恢复升级前备份，补齐并核对升级后增量再切换。未提供原地降级脚本。

## 适用范围

- 对归档视图做无 WHERE 条件的哈希聚合，按 `count(*) DESC` 单独排序，LIMIT 为 1 到 1,024 的整数常量。支持 2 到 4 个整数分组键，包括直接整数列和部分内置整数加减常量。投影最多 8 个整数列。单键查询继续使用原有方案。
- 可同时计算 `smallint`、`integer` 列上的 SUM 和 AVG。保留 PostgreSQL 的 NULL 处理、聚合、最终排序和 LIMIT。支持冷热混合以及旧行块和列块混合读取。
- 多重排序条件、OFFSET、WITH TIES、HAVING、聚合 FILTER、DISTINCT、分组集合、窗口函数、通用计划中的参数化 LIMIT 等不进入此路径。需要确定并列成员及顺序时，可显式追加唯一排序键，如 `ORDER BY count(*) DESC, station, sensor`。
- 输入是完整的冷热数据。每个哈希命中都核对整数键和 NULL 位图，连续出现与跨块重复的键按同一组计数。读完后用最小堆保留前 K 组，按输入顺序重放这些组的所有行。只按计数排序时，处在边界上的并列成员可以不同。

## 内存与回退

`sensor_compress.archive_topn_kb` 默认 4,096 KiB，范围 0 到 16,384 KiB。每个扫描节点的预算取该值和当前 `work_mem` 中的较小值，包含哈希目录、压缩排列的整数行、分组索引、计数和选择堆。它与 1.8.9 的单块 `archive_group_kb` 分开计算。解码向量、其他计划节点和并发会话另占内存。扩展不会提高数据库的 `work_mem`。

若规划时估计输入装不下，直接保留原路径。实际行数达到缓冲区容量、探测链过长，或缓存计划执行时预算降低，读取器会按原顺序输出已缓冲的每一行，再继续传递剩余输入，只读一次子计划。回退后原生哈希聚合仍可能使用临时文件。关闭 `sensor_compress.enable_archive_preaggregation` 也会停用此优化及块内预聚合。

## 观察执行计划

以下临时表只用于展示计划和指标。执行前需要已启用扩展。

```sql
LOAD 'sensor_compress';
BEGIN;
CREATE TEMP TABLE readings(ts bigint, station int, sensor int, value smallint);
INSERT INTO readings
SELECT i, i % 7, i % 31, i % 100 FROM generate_series(1, 2000) i;
CALL sensor_compress.configure_archive('readings','ts',0,10000,'s');
SELECT sensor_compress.compress_expired('readings',1800);
ANALYZE readings;
ANALYZE readings_sc_blocks;

SELECT sensor_compress.archive_metrics(true);
EXPLAIN (ANALYZE, BUFFERS, VERBOSE)
SELECT station, sensor, count(*) AS c, sum(value), avg(value)
FROM readings_all GROUP BY station, sensor ORDER BY c DESC LIMIT 10;
SELECT sensor_compress.archive_metrics(true);
ROLLBACK;
```

计划形状取决于 PostgreSQL 的估计和设置。命中时 `HashAggregate` 下面可见 `Custom Scan (Archive Top-N)`。对比 `Input Rows`、`Input Groups`、`Selected Groups` 与节点实际输出行数。若 `Full Replay` 为 true，则所有输入均送给原生聚合。观察原生节点的批次数和临时页可以判断是否还在落盘。

`archive_metrics(true)` 返回当前连接的累计计数并清零。`topn_scans`、`topn_input_rows`、`topn_output_rows` 分别记录扫描次数与输入、输出行数。`topn_groups` 和 `topn_selected_groups` 只累计成功完成选择的扫描。`topn_fallbacks` 记录运行中转为完整重放的次数，`topn_peak_bytes` 记录单个缓冲区的分配峰值。
