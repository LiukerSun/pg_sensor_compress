# 1.8.3 · 同列求和与整数过滤

[首页](../../README.md) · [ClickBench 实测](benchmarks/README.md) · [按需聚合](../1.8.2/README.md) · [归档策略](../1.7.0/README.md) · [文本过滤](../1.8.0/README.md)

本版优化两类归档查询。对同一整数列的多次求和共享计算结果。对包含多个 AND 条件的查询，读取器先用能识别的条件缩小候选行，PostgreSQL 复核原始 WHERE。

## 安装和升级

按[快速开始](../../README.md#快速开始)安装适用于 PostgreSQL 18 的动态库和 SQL 文件。升级前备份并演练恢复。替换文件后重建连接，在启动时预加载该库的实例需要重启。

- 首次安装执行 `CREATE EXTENSION sensor_compress VERSION '1.8.3';`。
- 在每个已有 1.8.2 的数据库执行 `ALTER EXTENSION sensor_compress UPDATE TO '1.8.3';`。无需重建视图、重新归档或修改应用 SQL。归档时仍默认预计算，会话解码缓存默认关闭。
- 每个查询连接执行 `LOAD 'sensor_compress';`，也可[预加载](../1.4/archive-stats.md#新连接启用)。

## 同列求和

当简单查询只包含同一列上的内置 `SUM(x)`、`SUM(x + k)`、`SUM(k + x)` 且至少有一个加法时，规划器可以把它们合并为总和与非空计数，最后按 `SUM(x) + k * COUNT(x)` 求值。

- 支持 `smallint` 列加 `integer` 或 `bigint` 常量，以及 `integer` 列加 `bigint` 常量。按列类型的完整范围检查逐行加法，只有确定不会溢出时才改写。常量类型以 PostgreSQL 解析结果为准。
- 统计完整的压缩块直接使用已有总和和非空计数。缺统计的列式块复用 [1.8.2 整数汇总](../1.8.2/README.md#执行路径)，每块传递一行。旧式 SCB1 块先还原，热行按同一规则参与合并。使用精确数值计算并转回各表达式原有的返回类型，空集和全 NULL 的和仍为 NULL。
- 同宽整数加法、浮点加法、聚合内的 DISTINCT 或 FILTER、带 WHERE 或 GROUP BY 的查询均不启用这项改写。任何一项不满足条件时，保留原求和表达式及其溢出行为。
- 当前角色缺少原始加法或求和函数的执行权限时，保留原表达式，由 PostgreSQL 执行权限检查。

## 行过滤

读取器支持整数列与整数常量或外部参数的 `<>` 和 `!=`，以及最多 32 项的整数 `IN` 列表和一维 `= ANY` 常量数组。列表允许常量、单个绑定参数和安全的整数隐式扩宽。NULL 不产生匹配，重复项不重复输出行。动态数组参数、NOT IN 和过长列表整体交给 PostgreSQL。

最多提前执行 16 个条件。只拆分 AND，保留整个 OR 和无法识别的表达式给执行器。遇到易变函数、子查询或当前角色无权执行 `_archive_key` 时跳过行过滤下推。某块候选行清空后，不再取该块剩余列。执行器始终保留完整 WHERE，仍可处理热行、旧块和未提前检查的条件。

## 观察执行情况

以下语句在一个连接内运行，最后回滚。

```sql
LOAD 'sensor_compress';
BEGIN;
SET LOCAL max_parallel_workers_per_gather = 0;
CREATE TEMP TABLE readings(ts int, value smallint, device int, note text);
INSERT INTO readings VALUES (0,10,7,'a'), (1,NULL,7,'b'), (2,0,9,'c'), (10,20,8,'d');
CALL sensor_compress.configure_archive('readings','ts',0,10,'s',true);
SELECT sensor_compress.compress_expired('readings');
SELECT sensor_compress.archive_metrics(true);
SELECT sum(value), sum(value+1), sum(2+value) FROM readings_all;
SELECT sensor_compress.archive_metrics(true);
SELECT note FROM readings_all
WHERE device IN (7,9) AND value <> 0 AND upper(note) = 'A';
SELECT sensor_compress.archive_metrics(true);
ROLLBACK;
```

第一条查询返回 30、33、36。两个块共汇总 4 行，`summarized_rows=4`、`emitted_rows=2`、`emitted_fields=4`。第二条返回 `a`。读取器用设备和读数筛选，`filter_input_rows=4`、`filter_output_rows=1`，仅还原一个 note。执行器再判断 `upper(note)`。

用 `EXPLAIN (VERBOSE, COSTS OFF)` 看实际计划。对新计划，`SET sensor_compress.enable_archive_stats=off;` 关闭统计改写，`SET sensor_compress.enable_archive_late_materialization=off;` 关闭读取器行过滤。回退到 1.8.2 时恢复升级前备份及匹配的服务器文件。
