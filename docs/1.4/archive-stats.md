# 1.4 历史查询预筛选与压缩块统计

[首页](../../README.md) · [安装](AI_GUIDE.md) · [性能报告](benchmarks/README.md) · [实现](../../archive_stats.c)

## 适用范围

本功能服务于普通表的 `*_all` 归档视图。应用已经查该视图时，可以保留原来的聚合 SQL。原表仍然只包含热数据。直接查原表不会自动读出历史行。时序接口、MQTT 和任意自定义视图不在本次优化范围内。

1.4 新建绑定时，`configure_archive` 为块表创建 `column_stats jsonb`。调用 `compress_expired` 时，扩展对每块所有的 smallint、integer、bigint、numeric、real、double precision 列自动计算非空行数、最小值、最大值和总和。裸 INSERT 没有新增工作。更多数值列会增加归档时间和存储。时间列继续使用块首尾时间。

## 新连接启用

安装匹配的 1.4 文件并在目标库启用 SQL 扩展。管理员可先在当前连接测试。

```sql
LOAD 'sensor_compress';
SHOW sensor_compress.enable_archive_stats;
```

需要在应用查询规划前加载模块。建议管理员先用 `SHOW session_preload_libraries` 检查现有值。下例仅适用于原值为空、目标数据库名为 `appdb` 的场景。原值非空时保留已有列表并追加 `sensor_compress`，检查角色级覆盖，重连应用连接池后再次验证。无需重启 PostgreSQL。

```sql
ALTER DATABASE appdb SET session_preload_libraries = 'sensor_compress';
```

仅执行 CREATE EXTENSION 不能保证每个新连接在首条查询前加载模块。未加载时，视图仍可逐块解码。未设置预加载的连接若先调用了扩展的 C 函数，后续查询也可能启用优化。

## 已有 1.3 归档

先备份并在独立实例演练。安装服务器文件，重连使用旧库的会话，再以有相应权限的角色执行。示例使用 `public.events`。已经升级的数据库跳过 ALTER。

```sql
ALTER EXTENSION sensor_compress UPDATE TO '1.4';
SELECT time_column,hot_days,block_seconds,time_unit,time_zone
FROM public.events_sc_config;
```

升级不会自动重写业务表。逐表用原配置重调一次绑定过程，更新视图并添加可空列。这一步涉及 DDL 锁，还会创建 last_time 索引，安排在业务低峰。下例自动使用保存的配置。

```sql
DO $$
DECLARE c record;
BEGIN
    SELECT * INTO STRICT c FROM public.events_sc_config;
    CALL sensor_compress.configure_archive(c.source_table,c.time_column,
                                         c.hot_days,c.block_seconds,c.time_unit);
END $$;
```

新块自动带统计。旧块未填充前仍可读。由所有者分批回填，每次独立提交。默认 100 块，范围 1–10,000。更新统计字段会产生 WAL 和旧行版本，按磁盘与锁压力调整批量。回填只更新元数据，保留原始压缩内容和块号。

```sql
SELECT sensor_compress.backfill_archive_stats('public.events', 100);
SELECT count(*) FILTER (WHERE column_stats IS NULL) AS pending_blocks,
       count(*) FILTER (WHERE column_stats = '{}'::jsonb) AS without_numeric_stats
FROM public.events_sc_blocks;
```

回填跳过其他事务锁住的块。返回 0 仍需核对 pending_blocks。若待回填数仍大于 0，等锁释放再试。无支持列或部分和超出可表示范围时，空对象让相应查询回退。不要手工修改块内容、列统计或时间边界。统计属于受信任的归档元数据。应限制块表写权限。聚合跳过解码时不能充当压缩内容的完整性校验。

## 历史明细预筛选

同一张视图的明细查询、分组和排序也能在解压前排除不相交的块。原表上的过滤条件照常生效。压缩块只提供候选范围，剩余的块解压后还要逐行检查原始 WHERE 条件。

```sql
EXPLAIN (ANALYZE, VERBOSE, BUFFERS, TIMING OFF)
SELECT recorded_at, amount
FROM public.events_all
WHERE recorded_at >= '2025-01-01' AND recorded_at < '2025-01-02'
  AND amount >= 100
ORDER BY recorded_at DESC;
```

上例中，若块的最后时间早于 1 月 1 日、最早时间已到 1 月 2 日，或者非空金额的最大值小于 100，则整个块可以跳过。实际计划可查看块表的 Filter 或 Index Cond，以及明细查询中 unnest 的实际循环次数。只有执行过的候选块才需要解码。块表有 (first_time, last_time) 和 (last_time) 两个时间索引。是否使用索引由 PostgreSQL 决定。

- 支持绑定时间列和上述六种数值列的等于、不等于、范围比较、BETWEEN、IS NULL 及 IS NOT NULL。可以交换比较两侧，使用常量、外部参数和部分内置时间表达式，例如 `now() - interval '7 days'`。
- AND 可以使用其中能识别的条件。OR 要求每一个分支都能提取安全的块条件。统计未知时保留该块。不能安全推断的条件交给原有查询执行。
- 适用于直接查询单个归档视图的 WHERE。仅按文本筛选、对列做运算、多表连接或嵌套查询不保证跳块。未提供可用的筛选条件时仍可能解码全部块。数据分布越分散，数值列的最小值与最大值越可能覆盖整个查询范围。
- 数值筛选可能遍历所有块的元数据。若大多数块都命中，预筛选未必节约时间。评估时同时比较实际解码块数和查询时间。

## 验证与回退

在已归档的 `events_all` 上测试，替换实际的列名。对应用角色检查视图 SELECT 和所需模式的 USAGE 权限。计划中可查找 `__sc_partial_`。确认实际性能可用 `EXPLAIN (ANALYZE, VERBOSE, BUFFERS)`，它会执行查询。

```sql
EXPLAIN (VERBOSE, COSTS OFF)
SELECT count(*), count(amount), min(amount), max(amount), avg(amount)
FROM public.events_all
WHERE recorded_at >= '2025-01-01' AND recorded_at < '2025-02-01';

SET sensor_compress.enable_archive_stats = off;
DISCARD PLANS;
-- 同一连接重新执行相同查询，检查逐行解码的结果和耗时。
SET sensor_compress.enable_archive_stats = on;
DISCARD PLANS;
```

开关同时控制块预筛选和聚合加速，只影响后续规划。对长连接或预编译语句需丢弃旧计划或重连。关掉开关仍会为新块生成统计。要取消数据库级预加载，恢复此前记录的设置并重连。保留 1.4 扩展文件，避免旧动态库无法解析新对象。

| 查询形式 | 处理方式 |
| --- | --- |
| 直接对一个归档视图执行标量聚合 | 支持 COUNT(*)、数值列的 COUNT、MIN、MAX、AVG，以及绑定时间列的 COUNT、MIN、MAX。整数和 numeric 还支持 SUM |
| 无筛选，或绑定时间列在左的 <、<=、>、>= 条件 | 支持常量和外部参数，多条件用 AND 连接。完整块只读统计，部分相交块解码，范围外块跳过，热行按原条件计算 |
| 尚未回填或缺少所需列的统计 | 只有依赖缺失统计的块需要解码。COUNT(*) 和时间边界仍可使用原有块头 |
| GROUP BY、DISTINCT、FILTER、表达式、普通列过滤、连接、排序、嵌套等 | 不会用统计直接替代聚合。单视图 WHERE 中可识别的条件仍可先筛块 |

平均值按总和与非空计数合并。空结果 COUNT 返回 0，其他聚合返回 NULL。浮点加法的分组顺序会变，结果可能存在舍入差异。需要按原行顺序进行浮点累加时，关闭此优化并重新规划。
