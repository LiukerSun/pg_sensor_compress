# 1.8.2 · 按需聚合

[首页](../../README.md) · [ClickBench 实测](benchmarks/README.md) · [统计策略](../1.7.0/README.md) · [文本过滤和少列分组](../1.8.1/README.md) · [缓存和设备索引](../1.6.1/README.md)

本补丁减少历史聚合在读取器和 PostgreSQL 执行器之间传递的数据。主要受益的是启用了 `on_demand_stats` 的表、缺少所需统计的旧块和时间范围只覆盖部分行的块。默认仍在归档时预计算统计，会话解码缓存默认关闭。

## 安装和升级

按[快速开始](../../README.md#快速开始)安装与 PostgreSQL 18 匹配的库和 SQL 脚本。升级前备份并演练恢复。替换动态库后重建连接。如果在服务器启动时预加载了该库，重启服务以加载新库。

- 新库执行 `CREATE EXTENSION sensor_compress VERSION '1.8.2';`。
- 每个已有 1.8.1 的数据库执行 `ALTER EXTENSION sensor_compress UPDATE TO '1.8.2';`。脚本新增两个内部读取函数。已有视图、配置和压缩块原样保留，应用 SQL 无需修改。
- 在每个查询连接先执行 `LOAD 'sensor_compress';`，也可[预加载](../1.4/archive-stats.md#新连接启用)。

## 执行路径

1. 整块满足时间条件且所需统计齐全时，直接使用统计，无需解压。整块行数和时间极值仍可从块头读取。
2. 查询没有过滤条件，且只包含受支持的整数 `COUNT`、`SUM`、`AVG` 和可选的 `COUNT(*)` 时，缺统计的块由 `_archive_integer_totals` 汇总。每个涉及的整数列产生一对非空计数与精确总和，同一列上的多个聚合复用它们。整块只交付一行。累计可能超出 64 位范围时用 PostgreSQL 的 `numeric` 保留精度，外层再合并各块和热行。平均值由合并后的总和与非空计数计算。全空列的计数为零，和及均值为 NULL。
3. 有时间条件、极值或其他支持的数值类型时，`_archive_aggregate_rows` 只交付 PostgreSQL 块内聚合需要的列，包括时间条件涉及的列。旧式 SCB1 块仍先完整还原。分组、去重、复杂表达式及带 `FILTER` 的聚合继续使用原有查询路径。

## 观察输入与输出

下面的例子在同一连接执行，最后回滚。

```sql
LOAD 'sensor_compress';
BEGIN;
SET LOCAL max_parallel_workers_per_gather = 0;
SET LOCAL sensor_compress.enable_archive_timing = on;
CREATE TEMP TABLE events(label text, reading bigint, ts int, note text);
INSERT INTO events VALUES
    ('a',10,1,'ok'), ('b',NULL,2,'missing'), ('c',30,11,'ok'), ('d',50,12,'ok');
CALL sensor_compress.configure_archive('events','ts',0,10,'s',true);
SELECT sensor_compress.compress_expired('events');
SELECT sensor_compress.archive_metrics(true);
SELECT count(*),count(reading),sum(reading),avg(reading) FROM events_all;
SELECT sensor_compress.archive_metrics(true);
SELECT avg(reading) FROM events_all WHERE ts >= 2;
SELECT sensor_compress.archive_metrics(true);
ROLLBACK;
```

第一条聚合返回 4 行总数、3 个非空值、总和 90、平均值 30。两个块合计 `summarized_rows=4`、`emitted_rows=2`、`emitted_fields=4`。第二条聚合返回 40，块内执行器收到时间和读数两列。用 `EXPLAIN (VERBOSE, COSTS OFF)` 可查看所选读取函数。

- `archive_metrics(true)` 返回并重置当前后端计数。统计占位行单列在 `placeholders`，不计入读取器交付的行数。启用内部计时后，`timing_ns.aggregate` 记录列式整数向量汇总和总和转换，`emit` 记录写入元组存储。上层 PostgreSQL 合并、旧块解析和客户端传输另计。
- 关闭缓存时，整数列汇总完即可释放对应解码向量。启用缓存时仍遵守原预算、可见内容和角色检查。普通按行聚合的元组存储仍受 `work_mem` 管理。
- 使用新计划时，`SET sensor_compress.enable_archive_projection=off;` 恢复原宽度的读取器，`SET sensor_compress.enable_archive_stats=off;` 关闭统计读取和块聚合改写。内部函数不可用或缺少执行权限时保留原读取路径。
