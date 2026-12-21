# 1.8.0 · 文本过滤与按需读取列

[首页](../../README.md) · [ClickBench 实测](benchmarks/README.md) · [统计策略](../1.7.0/README.md) · [设备索引和缓存](../1.6.1/README.md) · [块格式](../1.5/README.md)

在 `*_all` 上按文本筛选历史明细时，读取器先解码过滤列。整块没有命中就跳过剩余列。块内有命中时，仍须解压所需列流，但只为保留的行还原其他列的值。查询只用几列时，归档分支也只向 PostgreSQL 交付这几列，包括过滤、分组和排序所需的列。

## 安装和升级

用 PostgreSQL 18 按[源码安装步骤](../../README.md#快速开始)安装匹配的库文件和 SQL 脚本。升级前备份数据库并演练恢复。替换库文件后重建数据库连接，避免旧进程继续使用先前加载的库。

- 新库执行 `CREATE EXTENSION sensor_compress VERSION '1.8.0';`。
- 在每个 1.7.0 数据库执行 `ALTER EXTENSION sensor_compress UPDATE TO '1.8.0';`。升级增加一个内部读取函数。1.7.0 创建的列式视图无需重新配置，旧块无需改写。
- 每个查询连接在首次查询前执行 `LOAD 'sensor_compress';`，也可[预加载](../1.4/archive-stats.md#新连接启用)。未加载规划器时继续使用原视图定义。

## 查看实际读取的列

下例在同一个会话中执行。计数器按后端累计，传入 `true` 返回并清零本次读数，保留缓存内容。关闭并行后可以看到所有块的后端计数。

```sql
LOAD 'sensor_compress';
BEGIN;
SET LOCAL max_parallel_workers_per_gather = 0;
CREATE TEMP TABLE events(ts int, message text, v int, detail text);
INSERT INTO events VALUES
    (1,'温度过高',96,'east'),(2,'正常',19,'west'),(3,NULL,0,'unknown');
CALL sensor_compress.configure_archive('events','ts',0,60,'s');
SELECT sensor_compress.compress_expired('events');
SELECT sensor_compress.archive_metrics(true);

EXPLAIN (ANALYZE, VERBOSE, COSTS OFF, TIMING OFF)
SELECT v FROM events_all WHERE message LIKE '温度%';
SELECT sensor_compress.archive_metrics(true);

SELECT * FROM events_all WHERE message LIKE '%离线%';
SELECT sensor_compress.archive_metrics(true);
ROLLBACK;
```

第一条查询用到第 2、3 列，输出一个包含这两列的候选行。第二条查询只解码第 2 列，其余三列跳过。执行计划中可见 `_archive_project` 和 PostgreSQL 保留的原始过滤条件。

| 指标 | 含义 |
| --- | --- |
| `projected_blocks` | 调用新读取器的块数，包括需要完整返回的文本过滤查询 |
| `filter_input_rows`、`filter_output_rows` | 列式块进入和通过读取器筛选的行数，后续 SQL 仍会复核 |
| `empty_blocks`、`skipped_columns` | 筛选后清空的块数，以及因此未取出的列流数 |
| `columns` 下的 `decoded`、`restored` | 每列实际解压次数和还原的非空值数 |
| `emitted_rows`、`emitted_fields` | 交给执行器的 SCC1 明细行数和字段槽位总数，含 NULL，排除统计占位和 SCB1 |
| `timing_ns` | 开启 `sensor_compress.enable_archive_timing` 后，记录取片、解压、类型还原、筛选及组装写入元组存储等阶段，不含客户端传输 |

## 适用范围

- 支持确定性排序规则下的 `text`、`varchar` 列与常量或外部绑定参数之间的内置 `LIKE`、`NOT LIKE` 和 `<>`。匹配采用 PostgreSQL 的多字节 LIKE 实现，`<>` 比较实际字节。NULL 不通过严格比较。原 SQL 始终保留。
- 最多合并 16 个受支持的 AND 条件。遇到 OR、列与列比较、ILIKE、自定义转义表达式、非确定性排序规则或无法识别的表达式时，交给原执行器筛选。列投影仍可独立生效。聚合统计命中时保留原有快捷路径。
- 旧 SCB1 块仍完整恢复，再交给 PostgreSQL 复核。旧视图、整行变量和不匹配的视图结构沿用兼容路径。热表、归档配置、写入方式及 SCC1 存储格式保持不变。
- `SET sensor_compress.enable_archive_late_materialization = off;` 关闭行筛选，`SET sensor_compress.enable_archive_projection = off;` 同时关闭按列读取和新读取器。更改后使用新计划，预编译语句可重新准备。缓存默认关闭。
