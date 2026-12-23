# 1.8.8 · 历史查询和归档写入

[首页](../../README.md) · [ClickBench 逐条结果](benchmarks/README.md) · [1.8.7 压缩策略](../1.8.7/README.md) · [#41](https://github.com/LiukerSun/pg_sensor_compress/issues/41)

本版沿用 SCC1 列块、SCV1 列帧和原有统计格式，兼容读取 SCB1。旧表、已有数据及按需统计配置无需改动。应用继续通过原表写入，通过 `_all` 视图查询。归档仍在同一事务中执行删除、编码、逐值验证和写入。

## 安装和升级

适用于 PostgreSQL 18。在独立实例验证备份可恢复，按[安装说明](../../README.md#快速开始)安装新文件。重新建立已加载旧模块的连接。新库可直接执行 `CREATE EXTENSION sensor_compress;`，已有数据库逐库执行以下命令。

```sql
ALTER EXTENSION sensor_compress UPDATE TO '1.8.8';
SELECT extversion FROM pg_extension WHERE extname='sensor_compress';
LOAD 'sensor_compress';
SHOW sensor_compress.archive_compression;
```

若需回退，先停止写入和归档，在独立实例安装旧文件并恢复升级前备份。对账并补齐升级后的新增数据再切换。未提供原地降级脚本。

## 执行路径

| 场景 | 优化与适用范围 | 观察或回退方法 |
| --- | --- | --- |
| 投影输出 | 单列 `smallint`、`integer`、`bigint` 使用列中的值和空值标记直接构建结果。无空值的多列投影继续复用字段偏移，最多 16 列，末列可为内联文本 | `single_output_rows` 和 `fast_output_rows` 分别计数。设置 `enable_archive_fast_output=off` 关闭 |
| 文本过滤与分组 | 确定性排序规则、UTF8 下的 `LIKE` 和 `NOT LIKE` 支持完整、前缀、后缀和包含匹配。包含搜索使用向量筛选并逐字节确认，连续相同值复用匹配结果。分组内部分直接作用于文本列的字符长度聚合可批量统计 UTF8 字符 | `literal_like_rows` 和 `literal_like_reuses` 记录匹配与复用。分别用 `enable_archive_literal_like=off` 和 `enable_archive_text_reuse=off` 关闭 |
| 归档写入 | 可按列编码且数值列全为整数时，一次遍历计算计数、最小值、最大值和精确和。遇到浮点或 numeric 列沿用 SQL 统计。SCC1 从最终载荷验证目录、校验和、类型及每列内容，按行核对空值与二进制值，跳过二次组装数组 | `integer_stats_rows` 和 `verified_rows` 分别计数。校验不使用会话缓存，失败回滚整批。按需统计仍可用 |
| 分组均值 | 含 `GROUP BY`、`ORDER BY`、`LIMIT` 的查询，若直接输出整数列的 `AVG` 且不按该均值排序，可用原生 `SUM` 和非空 `COUNT` 保存状态，让 PostgreSQL 在排序后按需做 numeric 除法。适用 `smallint` 和 `integer` | `EXPLAIN (VERBOSE)` 可见 `_group_mean`。用 `enable_archive_stats=off` 关闭该优化及既有统计读取 |

表中开关都带 `sensor_compress.` 前缀。字面量最多 64 字节，允许两端连续的 `%`。含 `_`、转义、内部通配符或超出长度上限时，使用 PostgreSQL 匹配。原查询的过滤条件继续由执行器复核。分组均值遇到 DISTINCT、FILTER、复杂参数、HAVING、分组集合、窗口函数或缺少辅助函数执行权限时保留原聚合。全空组返回 NULL。分组与排序仍由数据库管理，不调整 `work_mem`。

对并列数据要求稳定返回成员时，可在排序条件末尾追加唯一键，例如 `ORDER BY count(*) DESC, device_id`。只按计数排序时，聚合状态的大小会影响哈希表分批和并列成员的选取。

## 诊断

在同一连接中按需开启计时。可把以下语句放在[快速开始](../../README.md#快速开始)的 `ROLLBACK` 之前。

```sql
SET LOCAL sensor_compress.enable_archive_timing=on;
SELECT sensor_compress.archive_metrics(true);
SELECT recorded_at FROM events_all ORDER BY recorded_at LIMIT 10;
SELECT sensor_compress.archive_metrics(true);
```

`archive_metrics(true)` 返回当前连接的累计值并清零。写入时 `timing_ns.verify` 包含解压、类型还原和逐值比对，与 `decompress`、`restore` 相互重叠。`timing_ns.stats` 只记录整数统计路径。诊断计时默认关闭。
