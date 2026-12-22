# 1.8.5 · 归档缓存准入和定宽列读取

[首页](../../README.md) · [ClickBench 实测及原始样本](benchmarks/README.md) · [并行和内存设置](../1.8.4/README.md#并行和内存边界) · [归档限制](../../README.md#使用限制)

## 安装和升级

使用 PostgreSQL 18。先备份并演练恢复，按[快速开始](../../README.md#快速开始)安装同版共享库和 SQL 文件。更换库后重建所有加载旧模块的连接，启动时预加载的实例需重启。新库执行 `CREATE EXTENSION sensor_compress VERSION '1.8.5';`。已有 1.8.4 的库逐库执行以下语句。

```sql
ALTER EXTENSION sensor_compress UPDATE TO '1.8.5';
LOAD 'sensor_compress';
SHOW sensor_compress.enable_archive_cache;
SHOW sensor_compress.enable_archive_cache_admission;
```

1.8.4 现有绑定、视图、统计和压缩块可继续使用。无需重写数据或修改应用 SQL。新连接执行 `LOAD 'sensor_compress';` 或[预加载](../1.4/archive-stats.md#新连接启用)。[块格式、旧绑定迁移和回滚](../1.8.4/README.md#块格式和可中断迁移)沿用原有步骤。

## 缓存准入

会话解码缓存仍默认关闭。只有打开 `sensor_compress.enable_archive_cache` 并给出非零预算后，准入策略才会生效。对反复读取相同列的长连接，可以先在单个会话比较预热后的命中、复制和尾延迟。只扫一次或连接寿命很短时建议保留默认配置。

| 会话参数，省略 `sensor_compress.` 前缀 | 默认值 | 生效范围 |
| --- | --- | --- |
| `enable_archive_cache` | off | 保存完整解码向量。关闭时清空本连接 |
| `archive_cache_kb` | 16384 | 每个后端可保留的向量和完整元组合计上限，单位 KiB。缩小时先释放元组副本，再淘汰向量 |
| `enable_archive_tuple_cache` | on | 允许复用完整元组。关闭时释放元组副本 |
| `enable_archive_cache_admission` | on | 在空间不足时限制低复用向量写入。关闭后继续使用普通 LRU |

读取器首先查找与当前角色、行类型、列、类型、精度、行数及长度相符的缓存条目。只有与本次快照可见的压缩列逐字节一致才能命中。稀疏读取可以命中已有完整向量，未命中时不会把选中的部分行加入缓存。并行读取绕过会话缓存。

未命中时照常校验、解压和还原。完整向量在复制压缩列前估算占用。可用空间足够时允许写入，空间不足时优先保留近期复用的内容。每个后端用 256 个槽记录简短标记和累计访问字节位置，包含跳过的请求。两次同标记之间的估计访问量在预算内时允许重新写入。标记冲突只影响是否尝试写入，不能据此返回缓存值。

- 空间不足且近期未见的请求，每 32 次取 1 次尝试写入。如果 LRU 尾部的向量也已被实际命中过，则每 4 次这样的机会只放行第 4 次。最终按上下文的实际分配量执行预算上限。
- 变更预算或准入开关、清空缓存、关闭缓存时清除准入历史。后续访问发现角色变化时也重置历史。`SELECT sensor_compress.archive_metrics(true);` 返回计数后清零并重设保留峰值，保留向量和准入历史。需要从空缓存对照时先执行 `SELECT sensor_compress.archive_cache_clear();`。
- 预算只约束本后端保留的解码向量和完整元组。64 位构建中每后端另有约 4 KiB 的固定准入状态。临时向量、排序、正则、去 TOAST、并行工作进程及分配器保留另计。进程内存可高于缓存预算。多连接时先合计所有连接的预算，再为这些开销留出空间。

### 查看效果

下面的示例在当前连接建临时表，先用小预算反复读取同一列，最后回滚。运行前确保已启用扩展。

```sql
LOAD 'sensor_compress';
BEGIN;
SET LOCAL max_parallel_workers_per_gather = 0;
SET LOCAL sensor_compress.enable_archive_cache = on;
SET LOCAL sensor_compress.enable_archive_tuple_cache = off;
SET LOCAL sensor_compress.archive_cache_kb = 12;
CREATE TEMP TABLE readings(ts int, x bigint);
INSERT INTO readings SELECT i, -1234567890123::bigint+i FROM generate_series(0,831) i;
CALL sensor_compress.configure_archive('readings','ts',0,13,'s',true);
SELECT sensor_compress.compress_expired('readings');
SELECT sensor_compress.archive_cache_clear();
SELECT sensor_compress.archive_metrics(true);
SELECT count(DISTINCT x) FROM readings_all;
SELECT count(DISTINCT x) FROM readings_all;
SELECT sensor_compress.archive_metrics(true);
SELECT sensor_compress.archive_cache_clear();
ROLLBACK;
```

两次查询均返回 832。比较时在同一脚本的 `BEGIN` 之后加入 `SET LOCAL sensor_compress.enable_archive_cache_admission = off;`，观察相同请求下的实际复制量和逐出次数。

| 新指标 | 含义 |
| --- | --- |
| `cache_admissions` | 实际新加入的向量数。已有条目命中后的重新挂回不计 |
| `admission_skips` | 因准入策略跳过的完整向量数，也计入 `misses` 和 `bypasses` |
| `admission_probes` | 空间不足时周期性放行的尝试次数 |
| `admission_reuses` | 空间不足时因近期出现过而放行的尝试次数。真实命中看 `hits` |
| `cache_copy_bytes` | 为缓存查找校验复制的压缩列字节，含长度头 |
| `skipped_copy_bytes` | 因准入策略直接省去的复制字节。真实命中节省的复制另计 |
| `columns.*.dense` | 通过定宽整列路径还原的非空值数，包含在 `restored` 中 |

## 定宽列读取

读取 SCC1 全列且无 NULL 时，先检查位图和总长度，再按网络字节序连续还原 `smallint`、`integer`、`bigint`、`real`、`double precision` 以及未显式指定精度的 `timestamp` 和 `timestamptz`。时间戳仍校验有效范围并支持正负无穷。含 NULL、带精度的时间戳和部分行读取沿用逐值处理。此优化在会话缓存关闭时也生效。

## 检查和复现

[准入及定宽列回归](../../sql/archive_admission.sql)覆盖预算、开关、稀疏与完整读取的相关计数、无穷值和非法时间戳。[投影与缓存回归](../../sql/archive_performance.sql)和[跨库恢复](../../ci/archive_roundtrip.py)覆盖可见内容、角色、快照及恢复。性能只使用[固定 ClickBench 样本](../../benchmarks/clickbench/README.md#clickbench-资源检查)，可用[离线校验](../../ci/test_clickbench_admission.py)复算原始数据。
