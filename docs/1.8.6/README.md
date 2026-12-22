# 1.8.6 · 秒级归档与波形生命周期

[首页](../../README.md) · [ClickBench 及两小时验证](benchmarks/README.md) · [波形示例](../../examples/bridge_archive/README.md) · [上一版缓存配置](../1.8.5/README.md)

普通表新增 `configure_archive_seconds` 和 `archive_backlog`。可选波形示例提供按秒暂存、过期转存、冷热回放、外部调度和分批清理。安装或升级扩展不会创建波形业务表、启动调度器或删除历史数据。

## 安装和升级

使用 PostgreSQL 18。先备份并在独立库演练恢复。按[安装说明](../../README.md#快速开始)安装 1.8.6 文件。新库执行 `CREATE EXTENSION sensor_compress;`。旧库逐库执行以下命令，重建已加载旧动态库的连接。

```sql
ALTER EXTENSION sensor_compress UPDATE TO '1.8.6';
SELECT extversion FROM pg_extension WHERE extname='sensor_compress';
LOAD 'sensor_compress';
```

升级不改写现有块、配置视图或 `*_all`，继续支持 `hot_days` 和既有设备索引、统计策略。需要回退版本时，停止任务并用升级前的扩展文件和备份在独立库恢复，确认差异后再切换。没有原地降级脚本。

## 普通表的热窗口

以下示例以表所有者执行。每次最多移动最老的 10,000 行。日常调度只需调用 `compress_expired`。时间索引有助于定位过期行。原表限制和调度账号授权见[普通表归档](../1.4/guide.md#普通表按时间归档)。

```sql
CREATE TABLE public.readings(ts timestamptz, device integer, reading double precision);
CREATE INDEX readings_ts ON public.readings(ts);
CALL sensor_compress.configure_archive_seconds(
    'public.readings','ts',hot_seconds=>900,block_seconds=>60
);
INSERT INTO public.readings VALUES
    (statement_timestamp()-interval '16 minutes',1,4.5),
    (statement_timestamp()-interval '10 minutes',1,4.9);
SELECT * FROM sensor_compress.archive_backlog('public.readings');
SELECT sensor_compress.compress_expired('public.readings',batch_size=>10000);
SELECT * FROM public.readings_all ORDER BY ts;
SELECT hot_days,hot_seconds,block_seconds FROM public.readings_sc_config;
```

`hot_seconds` 是从语句开始时刻回推的固定秒数，`block_seconds` 控制分块跨度。热窗口变更只影响以后的批次，不自动解压或改写存量块。两个配置入口分别接收秒数和天数，混传会被拒绝。秒数为 bigint，允许 0 到 8,640,000,000，NULL、负数和越界值均报错。0 也只处理严格早于语句开始时刻的值。NULL、无穷时间和未来数据原样保留。

| 时间列 | 边界 |
| --- | --- |
| `timestamptz` | 按绝对时刻减固定秒数 |
| `timestamp` | 将同一截止时刻转为首次绑定的时区。切换任务会话时区不改变绑定 |
| `integer`、`bigint` | 必须指定 `time_unit=>'s'`、`'ms'`、`'us'` 或 `'ns'`。向上取整截止刻度，用裸列严格小于常量比较 |
| `date` | 仅允许整天，换算成 `hot_days`，沿用绑定时区的日期边界。900 秒会被拒绝 |

首次按秒配置会在 `*_sc_config` 末尾增加 `hot_seconds` 列。非日期列使用秒数时 `hot_days` 为空。改回按天只需调用 `CALL sensor_compress.configure_archive('public.readings','ts',hot_days=>1,block_seconds=>60);`，此后 `hot_seconds` 为空。按秒入口的可选 `on_demand_stats` 省略或为 NULL 时继承原设置，新表默认预计算。

`archive_backlog` 返回当前语句的截止值、最老过期值和超出窗口的秒数。无积压时后两项为空。时间值以文本返回，整数沿用原刻度，带时区值显示 UTC。监控查询不锁候选，使用与归档相同的时间谓词并只取最早一行。归档会跳锁，移动零行也可能仍有积压。两个独立语句的截止点和快照会随时间推进。

```sql
EXPLAIN (COSTS OFF)
SELECT s.ctid FROM public.readings s
WHERE s.ts < statement_timestamp() - interval '900 seconds' AND isfinite(s.ts)
ORDER BY s.ts,s.ctid LIMIT 10000 FOR UPDATE OF s SKIP LOCKED;
```

小表可能直接顺序扫描。[SQL 回归](../../sql/archive_window.sql)关闭顺序扫描偏好，核对计划包含 `readings_ts` 和 `Index Cond`，另检查秒级与按天配置并存、旧配置升级、回滚和各种时间单位。

在 PostgreSQL 18.7 的空表上设置 `SET LOCAL enable_seqscan=off` 后，上述查询的计划如下。时间常量作为索引条件，有限值检查在取行后完成。

```text
Limit
  ->  LockRows
        ->  Sort
              Sort Key: ts, ctid
              ->  Bitmap Heap Scan on readings s
                    Recheck Cond: (ts < (statement_timestamp() - '00:15:00'::interval))
                    Filter: isfinite(ts)
                    ->  Bitmap Index Scan on readings_ts
                          Index Cond: (ts < (statement_timestamp() - '00:15:00'::interval))
```

## 可选的波形和调度

[安装与授权](../../examples/bridge_archive/README.md#安装和权限)采用独立业务模式和项目权限。已有普通表可直接使用[外部任务](../../examples/bridge_archive/README.md#外部调度)，无需安装波形模式。波形历史的保留期从采集时间起算。清理默认关闭，只有启用后再预览并明确执行才能删除。清理范围限于该示例管理的专用块。

[恢复测试](../../ci/archive_roundtrip.py)验证混合旧块、统计和设备索引。[生命周期测试](../../ci/lifecycle.py)在两个临时库使用真实连接验证调度、重试、项目隔离、清理和恢复。性能仅测 ClickBench。
