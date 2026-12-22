# 1.8.7 · 历史查询与波形写入

[首页](../../README.md) · [ClickBench 和独立波形实测](benchmarks/README.md) · [归档窗口](../1.8.6/README.md) · [波形生命周期示例](../../examples/bridge_archive/README.md)

本版保留现有块格式和表结构。普通表增加三种压缩策略，分组查询减少正则匹配次数，波形写入可以直接处理有序单块。历史数据无需重写。

## 安装和升级

适用于 PostgreSQL 18。先备份并在独立库演练还原。按[安装说明](../../README.md#快速开始)安装本版文件，重建已加载旧模块的连接。新库使用 `CREATE EXTENSION sensor_compress;`。已安装的数据库分别执行以下操作。

```sql
ALTER EXTENSION sensor_compress UPDATE TO '1.8.7';
SELECT extversion FROM pg_extension WHERE extname = 'sensor_compress';
LOAD 'sensor_compress';
SHOW sensor_compress.archive_compression;
```

升级替换专用块写入函数的实现，保留 `append`、`read`、`compress_into` 的参数和现有权限。升级不会创建业务表、启动外部调度器或开启清理。建议先对照同一批输入核对数据和耗时。应用可将新开关调回默认或关闭优化。需要回退版本时先停写并停止任务，在独立实例用升级前的扩展文件和备份恢复，核对升级后的新增数据再切换。本版没有原地降级脚本。

## 普通表压缩策略

`sensor_compress.archive_compression` 只影响新写的 SCC1 列块。各列仍使用独立带校验的 SCV1 帧。压缩上下文在同一块的各列之间复用，结束或报错后释放。读取和恢复不依赖写入时的设置。

| 取值 | 写入方式 | 建议场景 |
| --- | --- | --- |
| `balanced` | 默认使用 Zstandard 9 级 | 延续原有空间与写入成本 |
| `fast` | 使用 1 级 | 补传积压、压缩 CPU 紧张且有空间余量 |
| `compact` | 每列试 9、1、16 级，仅在更短时替换 | 离线冷归档，优先减小载荷 |

`compact` 相对默认策略不会增加同一列的帧长度，会增加 CPU 和工作内存。表、索引及 TOAST 分页也会影响实际占用。每次调用 `compress_expired` 仍会逐块反解验证。可在归档任务内按事务选择策略。

```sql
LOAD 'sensor_compress';
BEGIN;
SET LOCAL sensor_compress.archive_compression = 'compact';
SET LOCAL sensor_compress.enable_archive_timing = on;
SELECT sensor_compress.archive_metrics(true);
SELECT sensor_compress.compress_expired('public.events',10000);
SELECT sensor_compress.archive_metrics(true);
COMMIT;
```

`compression_trials` 统计额外编码次数，`compression_saved_bytes` 统计逐列比 9 级减少的字节。`timing_ns.compress` 含列压缩与块组装，单位纳秒。`archive_metrics(true)` 返回当前连接累计值并清零。

## 读取与回退

- 无空值的 `text` 和不设长度的 `varchar` 按向量读取。每个长度、UTF8 内容、列校验和与末尾位置仍需验证。`dense_text_rows` 计入此路径处理的文本值。
- 至多 16 列的无空值投影可以复用固定字段偏移，末列允许内联文本。`fast_output_rows` 计入这种输出行数。有空值、布局不符或谓词列未完整还原时走通用输出。可用 `SET sensor_compress.enable_archive_fast_output=off` 关闭。
- 分组中的三参数 `regexp_replace` 只在模式与替换串均为常量时复用。每个表达式最多 116 组，每组至多 8 条，按最近使用顺序淘汰。键和结果合计最多 1,024 字节。按实际申请量计每个表达式上限 132 KiB，不含 PostgreSQL 分配器开销。低复用输入仍在抽样后停止查找。
- UTF8 下部分从开头匹配、以必选分隔符和 `.*$` 结尾的表达式可按前缀共享结果。例如 `regexp_replace(tag, '^([^:]+):.*$', '\1')`。只有分隔符个数确定、所有捕获在分隔符前结束且输出不依赖整串时才缩短键。首次匹配始终使用 PostgreSQL 的完整输入。未匹配的原文不会作为可共用前缀结果。其他模式继续使用完整键或原函数。可用 `SET sensor_compress.enable_archive_text_reuse=off` 关闭分组复用。
- `regexp_prefix_keys` 和 `regexp_prefix_hits` 是 `regexp_calls` 和 `regexp_hits` 的子集。原查询的排序、分组、聚合、HAVING、权限及事务快照仍由 PostgreSQL 处理。会话解码缓存默认关闭。

## 波形

已按时间排序、首下标为 1、同一 10 秒槽且至多 256 点的时间数组，可以直接编码成单块。重复时间戳按输入顺序保留。跨槽、乱序和大数组仍由原来的排序分块路径处理。索引编码器复用归一化后的整数值，按残差所需字节提前放弃无法获胜的预测，另比较端点直线与最小二乘拟合。小位宽解码只在剩余字节充足时读取 32 位，末尾保留逐字节读取。现有 `auto`、`seek`、`legacy` 均可用。编码器可能为同一输入选择不同的无损表示。如有直接索引 `pack` 返回字节的表达式索引，升级时应重新构建，应用去重请使用采样键或原始读数。

[按秒暂存、调度、暂停、清理预览和备份演练](../../examples/bridge_archive/README.md)使用独立示例模式。清理默认关闭。调度和清理的实测口径见[本版报告](benchmarks/lifecycle.md#暂停补传和恢复)。
