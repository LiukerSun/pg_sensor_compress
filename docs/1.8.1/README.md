# 1.8.1 · 多条件筛选和少列分组

[首页](../../README.md) · [ClickBench 实测](benchmarks/README.md) · [支持的过滤条件](../1.8.0/README.md#适用范围) · [统计策略](../1.7.0/README.md) · [会话缓存](../1.6.1/README.md#会话缓存)

本补丁减少历史查询中的文本还原和字段传递。SQL 函数签名、视图、归档格式和默认配置保持不变。会话解码缓存默认关闭。

## 安装和升级

按[源码安装步骤](../../README.md#快速开始)安装 PostgreSQL 18 对应的库和 SQL 文件。事先备份并演练恢复。替换动态库后重新建立连接。如果在服务器启动时预加载了该库，重启服务以加载新库。

- 新库执行 `CREATE EXTENSION sensor_compress VERSION '1.8.1';`。
- 每个已启用 1.8.0 的数据库执行 `ALTER EXTENSION sensor_compress UPDATE TO '1.8.1';`。升级脚本只更新扩展版本，无需改写压缩块或重新配置归档。
- 每个查询连接执行 `LOAD 'sensor_compress';`，也可[预加载](../1.4/archive-stats.md#新连接启用)。规划器未加载时沿用原视图。

## 查询行为

对支持的 AND 条件，读取器先检查 NULL，再做简单比较，之后依次尝试 `LIKE` 和 `NOT LIKE`。同一列只取一次，取出后一起判断该列的条件。每次筛选保留原始行号，后续列只为候选行还原值。候选行清空后跳过剩余列。只要块内还有候选行，仍要解压所需的完整列流。PostgreSQL 保留原始条件并复核结果。

完整解码的 `text` 和 `varchar` 向量可复用解压缓冲区。短文本使用 PostgreSQL 短头，长文本在地址对齐时复用。其余值按原方式复制。缓存只保留完整向量，复用的缓冲区计入缓存预算。旧式 SCB1 块仍完整还原。

在可识别的归档视图上，规划器让 `UNION ALL` 两侧只传递查询用到的列，包括过滤、分组、窗口和排序键。外层保留视图的列号和类型。整行引用或不匹配的结构沿用兼容路径。

## 核对读取量

在启用扩展的数据库中执行。先关闭并行以便在当前连接观察计数。

```sql
LOAD 'sensor_compress';
BEGIN;
SET LOCAL max_parallel_workers_per_gather = 0;
SET LOCAL sensor_compress.enable_archive_cache = off;
CREATE TEMP TABLE events(ts int, title text, url text, phrase text);
INSERT INTO events VALUES
    (1,'温度告警','/sensor','温度'), (2,'温度正常','/sensor',''),
    (3,'风速正常','/wind','风速'), (4,'温度告警','/test','温度');
CALL sensor_compress.configure_archive('events','ts',0,60,'s');
SELECT sensor_compress.compress_expired('events');
SELECT sensor_compress.archive_metrics(true);
SELECT ts FROM events_all
WHERE title LIKE '温度%' AND url NOT LIKE '/test%' AND phrase <> '';
SELECT sensor_compress.archive_metrics(true) -> 'columns';
EXPLAIN (VERBOSE, COSTS OFF)
SELECT phrase,count(*) FROM events_all GROUP BY phrase;
ROLLBACK;
```

查询返回 `ts=1`。按原表列号查看 `restored`，第 4 列还原 4 个搜索词，第 2 列还原 3 个标题，第 3 列还原 2 个 URL，第 1 列只还原 1 个时间值。列级 `in_place` 是本次还原时复用解压缓冲区的文本值数。缓存命中不重复计数。分组计划中归档分支的连接只输出 `phrase`。

其他计数和回退开关见 [1.8.0 说明](../1.8.0/README.md#查看实际读取的列)。
