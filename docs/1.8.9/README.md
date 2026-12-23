# 1.8.9 · 压缩块内分组与精确去重

[首页](../../README.md) · [ClickBench 逐条结果](benchmarks/README.md) · [上一版执行路径](../1.8.8/README.md#执行路径) · [#43](https://github.com/LiukerSun/pg_sensor_compress/issues/43) · [#4](https://github.com/LiukerSun/pg_sensor_compress/issues/4)

应用继续写原表、查询 `*_all` 视图。对于重复键较多的历史数据，读取器现在能直接从解码后的列计算块内分组，减少传给 PostgreSQL 的行数。最终去重、合并、HAVING、排序和 LIMIT 仍由 PostgreSQL 执行。已有数据、索引、归档策略及统计无需改写。

## 安装和升级

适用于 PostgreSQL 18。升级前在独立实例确认备份可恢复，按[安装说明](../../README.md#快速开始)安装新文件，重新建立已加载旧模块的连接。空库执行 `CREATE EXTENSION sensor_compress;`，旧库逐库执行以下语句。

```sql
ALTER EXTENSION sensor_compress UPDATE TO '1.8.9';
SELECT extversion FROM pg_extension WHERE extname='sensor_compress';
LOAD 'sensor_compress';
SHOW sensor_compress.enable_archive_preaggregation;
SHOW sensor_compress.archive_group_kb;
```

升级脚本新增内部读取函数 `_archive_group`。本版沿用 SCC1、SCV1 和原统计格式，SCB1 行块仍可读取。需要回退查询优化时可直接关闭开关并重新规划。若要回退整个扩展，请停止写入与归档，在独立实例安装旧文件、恢复升级前备份，补齐升级后增量并核对再切换。没有原地降级脚本。

## 执行路径

| 查询 | 归档读取器的工作 | 合并方式 |
| --- | --- | --- |
| 重复的整数、文本和复合键 | 仅读取所需列，验证哈希相同的键是否相等。NULL 归入同一组。支持从无时区时间戳提取分钟 | 每个块传递局部状态，热表和旧行块逐行传递相同类型的状态 |
| 单个 `COUNT(DISTINCT 列)` | 将该列纳入局部键，跨块重复项仍会传给上层 | 保留原生 DISTINCT，排除 NULL，跨冷热数据全局去重 |
| `count(*)` 和部分整数 `SUM`、`AVG` | 以行数、和、非空计数保存状态。支持 smallint 和 integer 输入，平均值按行数加权 | 全局合并后再用 numeric 除法求均值，全空组的 SUM 和 AVG 返回 NULL |
| 部分文本表达式 | 支持非空字符串过滤、常量正则替换分组、平均字符长度和文本最小值。无 NULL 且无长度限制的文本向量可复用相邻相同值的 UTF8 校验和存储 | 所有键、过滤和聚合只依赖同一个文本列时，可按连续重复次数更新状态。正则结果相同而原文不同的值仍分别处理 |

最多四个局部键（含去重列）和十二个输出字段。文本要求确定性排序规则，正则替换和文本最小值还要求默认排序规则。此路径只接受匹配的归档视图和受支持的简单查询。多个不同的去重列、分组集合、窗口、聚合 FILTER、不支持的条件、缺少辅助函数权限等沿用原查询路径。无 DISTINCT 同时含多个普通整数求和或求均值时保留原方案，避免扩大高基数分组状态。只按计数排序的 LIMIT 遇到并列可能返回不同成员，需要确定顺序时在末尾追加唯一键。

## 配置和诊断

- `sensor_compress.enable_archive_preaggregation` 默认开启。关闭后重新规划可恢复原有查询路径，也可用 `enable_archive_stats` 或 `enable_archive_projection` 关闭相关优化。开关都带 `sensor_compress.` 前缀。
- `sensor_compress.archive_group_kb` 默认 512 KiB，范围 0 至 8192 KiB，实际预算取该值与 `work_mem` 的较小值。它限制每个块的哈希目录、状态、空值标记和计算出的正则键存储。解码向量、正则缓存、临时计算、输出及 PostgreSQL 最终聚合另计。并行进程和并发连接各有独立占用。
- 每累计至少 128 个有效输入检查一次重复率。不同键占比达到 15/16、哈希探测过长或预算不足时，仅输出一次已有状态，余下输入逐行传递。预算为零或块少于 16 行时直接逐行处理。这个机制同样适用于已生成的分组计划。

以下示例可接在[快速开始](../../README.md#快速开始)的 `ROLLBACK` 前。在同一连接执行，`archive_metrics(true)` 返回累计计数并清零。

```sql
SET LOCAL sensor_compress.enable_archive_timing=on;
SELECT sensor_compress.archive_metrics(true);
EXPLAIN (ANALYZE, VERBOSE, BUFFERS)
SELECT message, count(*) FROM events_all GROUP BY message;
SELECT sensor_compress.archive_metrics(true);
SET LOCAL sensor_compress.enable_archive_preaggregation=off;
EXPLAIN (VERBOSE) SELECT message, count(*) FROM events_all GROUP BY message;
```

计划中的 `_archive_group` 表示使用新读取器。比较 `group_input_rows`（过滤后）和 `group_output_rows` 判断块内归并幅度。两者均不含热表。`group_distinct_blocks`、`group_regex_rows`、`group_repeated_rows` 和 `dense_text_reuses` 分别记录去重块、正则调用行、分组阶段折叠的行和解码时复用的文本值。`group_high_cardinality`、`group_budget_stops`、`group_passthrough_rows` 和 `group_legacy_rows` 用于定位回退。`group_peak_bytes` 只计上述受限分配。`timing_ns.aggregate` 包括块内正则处理和状态输出，勿与正则阶段重复相加。
