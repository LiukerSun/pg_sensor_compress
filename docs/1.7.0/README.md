# 1.7.0 · 按表选择块统计的计算时机

[首页](../../README.md) · [ClickBench 实测](benchmarks/README.md) · [1.6.1 的设备索引与缓存](../1.6.1/README.md) · [块格式和类型](../1.5/README.md) · [聚合与预筛选](../1.4/archive-stats.md)

**默认仍在归档时预计算。** 经常对历史数据做求和、均值、极值或数值范围筛选的表适合保留默认设置。若主要读取明细，想减少归档工作和统计占用，可以按表启用 `on_demand_stats`。普通 `INSERT`、归档调度和查询 `*_all` 的 SQL 都不变。

## 安装和升级

需要 PostgreSQL 18。按[源码构建步骤](../../README.md#快速开始)安装匹配的库文件。升级前先备份并演练恢复，替换库文件后重建数据库连接。在每个目标库执行对应操作。

- 新库执行 `CREATE EXTENSION sensor_compress VERSION '1.7.0';`。
- 1.6.1 执行 `ALTER EXTENSION sensor_compress UPDATE TO '1.7.0';`。原配置视图没有 `on_demand_stats` 列时延续原策略。首次重新配置会在视图末尾追加该列。升级本身不改写已有块。
- 每个查询连接在首次查询前执行 `LOAD 'sensor_compress';`，也可按[连接配置](../1.4/archive-stats.md#新连接启用)预加载。未加载时按原视图逐行读取。

## 配置示例

以下示例在已安装扩展的测试库执行。表所有者调用六参数版本，最后一项为布尔值。时间类型传入 `NULL` 作为第五项。整数时间戳仍须指定 `'s'`、`'ms'`、`'us'` 或 `'ns'`。

```sql
LOAD 'sensor_compress';
BEGIN;
CREATE TEMP TABLE events(ts timestamptz, v numeric, note text);
CALL sensor_compress.configure_archive('events','ts',7,3600);
INSERT INTO events VALUES ('2020-01-01 00:01+00',5,'first');
SELECT sensor_compress.compress_expired('events');

CALL sensor_compress.configure_archive('events','ts',7,3600,NULL,on_demand_stats => true);
INSERT INTO events VALUES
  ('2020-01-01 01:01+00',10,'second'),
  ('2020-01-01 01:02+00',15,'third'),
  ('2020-01-01 01:03+00',NULL,'missing'),
  (now(),30,'hot');
SELECT sensor_compress.compress_expired('events');
SELECT on_demand_stats FROM events_sc_config;
SELECT block_id, row_count, column_stats IS NOT NULL AS precomputed
FROM events_sc_blocks ORDER BY block_id;
SELECT count(*),count(v),sum(v),min(v),max(v),avg(v) FROM events_all;
ROLLBACK;
```

第一块保留统计，第二块的 `column_stats` 为 SQL NULL。还有一条热行。查询返回 5 行计数、4 个非空值、总和 60、最小值 5、最大值 30、均值 15。合并均值使用各块与热行的总和除以非空值总数。空输入的计数为 0，其余四种聚合返回 NULL。

### 调整已有表

先查看 `SELECT * FROM public.events_sc_config;`。下例复用已保存的时间列、保留天数、跨度和时间单位。改为 `false` 即可恢复预计算。重新配置涉及视图 DDL，安排在能取得锁的时段。

```sql
DO $$
DECLARE cfg record;
BEGIN
    SELECT * INTO STRICT cfg FROM public.events_sc_config;
    CALL sensor_compress.configure_archive(cfg.source_table, cfg.time_column,
        cfg.hot_days, cfg.block_seconds, cfg.time_unit, on_demand_stats => true);
END
$$;
```

- 三至五参数调用仍按原签名解析。新表默认预计算，旧表省略开关时保留已选策略。配置设备索引也会保留它。
- 切换只影响后续的 `compress_expired`。旧块不重写。时间上下界、行数及已启用的设备索引照常写入。缺数值统计时，数值谓词不能通过该统计排除块。
- 可显式执行 `SELECT sensor_compress.backfill_archive_stats('public.events',100);` 分批补齐统计。该操作会处理所有统计为 NULL 的块，包括主动跳过预计算的块。若希望继续节省空间，检查是否已有定时回填任务。
- `SET sensor_compress.enable_archive_stats=off;` 关闭当前连接的统计读取、筛块和简单聚合改写，不改变归档写入策略。重新规划后生效。

## 查询路径与资源

整块命中且所需统计齐全时，直接读取统计。整块的 `COUNT(*)`、时间列的计数和时间极值只需块头。其余块由 PostgreSQL 在每个块的 `LATERAL` 子查询中执行原时间条件与局部聚合，外层再合并结果。可通过 `EXPLAIN (ANALYZE, VERBOSE, BUFFERS)` 查看内层 Aggregate 与外层汇总。函数 `sensor_compress.archive_metrics(true)` 返回并重置当前连接的计数，`placeholders` 表示跳过解码的块数，`columns` 列出实际请求的列。

- 沿用[简单聚合的适用范围](../1.4/archive-stats.md)。支持时间范围内的计数、数值极值、整数和 numeric 的求和、数值平均等。浮点运算随合并顺序可能有舍入差异。复杂表达式、分组、去重及带 FILTER 的聚合保留原始 SQL 路径。
- 启用列投影的 SCC1 只读取查询和过滤所需的列。SCB1 旧格式需要解码整块，非列式视图沿用兼容路径。无统计和部分列缺统计的块都可读。损坏的必要载荷仍会报错。
- 解码临时内存在处理完当前块后释放。每个块最多 100,000 行，SCC1 各列原始流合计上限 8 MiB。单块行暂存受 `work_mem` 管理，必要时写临时文件。解码向量、类型转换、聚合状态和可选会话缓存另占内存。上述限制不能用作整个实例的内存上限。
- PostgreSQL 决定是否并行，工作进程不足时由可用进程完成。各进程分别承担解码与执行内存，并行读取绕过会话缓存。可用 `SET max_parallel_workers_per_gather=0` 禁用查询并行。

## 回退

如仅需恢复原策略，将开关设为 `false`，按需分批回填。完整降级需在隔离环境用升级前备份和匹配的旧库文件恢复，核对并重放新增数据。不要在升级后的数据库上直接替换为旧动态库。
