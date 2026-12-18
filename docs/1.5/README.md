# 1.5 普通表归档

[候选验证与原始数据](benchmarks/candidate/README.md) · [宽表与传感器实测](benchmarks/README.md) · [设计和验收](https://github.com/LiukerSun/pg_sensor_compress/issues/4) · [1.4 使用指南](../1.4/AI_GUIDE.md)

普通表照常 `INSERT`。只有调度器调用 `compress_expired` 时才删除到期明细、写入压缩块并做无损校验。热行和压缩历史通过原来的 `events_all` 视图一起查询。表仍需满足[普通表归档限制](../../README.md#使用限制)。

## 安装和配置

使用 PostgreSQL 18、UTF8 数据库及与服务器匹配的开发包。下列命令从此分支源码安装，适用于 Debian 系统。先在测试实例验证备份和恢复。已有服务替换共享库前停止使用旧库的进程，完成安装后重启实例或重建全部相关连接，避免同一数据库混用不同版本。

```sh
sudo apt-get install build-essential postgresql-server-dev-18 libzstd-dev
PG_CONFIG=/usr/lib/postgresql/18/bin/pg_config
make PG_CONFIG="$PG_CONFIG" with_llvm=no
sudo make PG_CONFIG="$PG_CONFIG" with_llvm=no install
```

新数据库执行 `CREATE EXTENSION sensor_compress VERSION '1.5';`。已有 1.4 的数据库执行 `ALTER EXTENSION sensor_compress UPDATE TO '1.5';`。升级不会自动改动用户的表或旧块。

```sql
-- 示例新表。现有表跳过建表语句，保留自己的绑定时间列、单位和参数。
CREATE TABLE public.events (
    recorded_at timestamptz, device bigint, reading double precision, note text
);
CALL sensor_compress.configure_archive('public.events','recorded_at',7,3600);
SELECT time_column,hot_days,block_seconds,columnar FROM public.events_sc_config;

-- 调度器定期调用。单次最多移动 10,000 行。
SELECT sensor_compress.compress_expired('public.events',10000);
```

**旧绑定需要由表所有者重新执行一次原来的 configure_archive 调用。** 先查 `events_sc_config` 获取原参数。重绑会替换视图，安排在能取得 DDL 锁的时段。确认 `columnar` 为真后，新归档会写入 SCC1。1.3 或 1.4 的旧块可直接混读。缺少统计时另用 `backfill_archive_stats` 分批回填。

```sql
-- 可选迁移。每次独立提交，返回更新块数。并发有锁时可能暂时返回 0。
SELECT sensor_compress.repack_archive('public.events',100,true);
SELECT convert_from(substring(payload FROM 1 FOR 4),'UTF8') AS format,
       count(*),sum(row_count) FROM public.events_sc_blocks GROUP BY 1;
```

转换保留块号、时间范围、行数和统计。它通过 `FOR UPDATE SKIP LOCKED` 领取可用块，使用当前用户权限。跨格式转换后重新比较 PostgreSQL 二进制数组，校验或大小检查失败则整批回滚。极宽的旧块可能超出目标格式的限制。此时保留原块，安排单独拆分，避免无限重试。更新会产生 WAL 和旧元组，按磁盘预算调小批次并安排 VACUUM。

## 查询和观测

每个查询连接要在第一次计划前加载模块，才能使用列裁剪、统计和块预筛选。管理员可在会话执行 `LOAD 'sensor_compress';`，或在保留原预加载列表的前提下配置 `session_preload_libraries`，然后新建连接。未预加载时仍能读取所有列。更改规划选项后用新会话或重新生成预编译计划验证。

```sql
LOAD 'sensor_compress';
SET max_parallel_workers_per_gather=0;
SET sensor_compress.enable_archive_cache=off;
SELECT sensor_compress.archive_metrics(true);
EXPLAIN (ANALYZE,VERBOSE,BUFFERS,TIMING OFF)
SELECT device FROM public.events_all WHERE reading>0 ORDER BY recorded_at;
SELECT jsonb_pretty(sensor_compress.archive_metrics(true));
```

直接查询单个归档视图时，规划器收集输出、过滤、聚合、分组、窗口和排序表达式依赖的列。仍由 PostgreSQL 复核行条件。整行变量、连接、嵌套查询、无法识别的视图或无规划钩子时可退回全列。SCB1 必须整行还原。完全可由统计回答的块只发送占位行。不要直接调用以下划线开头的内部函数。

| 参数 | 默认 | 作用 |
| --- | --- | --- |
| `sensor_compress.enable_columnar_writes` | on | 已重绑且类型受支持的表使用 SCC1。关闭后写 SCB1 |
| `sensor_compress.enable_archive_projection` | on | 规划时选择需要的列 |
| `sensor_compress.enable_archive_stats` | on | 原有的块预筛选和标量聚合优化 |
| `sensor_compress.archive_parallel_min_blocks` | 64 | 超过估算块数阈值且原表扫描没有并行路径时，为归档块表补充一个并行候选。0 关闭这项补充 |
| `sensor_compress.enable_archive_cache` | off | 在当前后端复用解码列。关闭立即清空 |
| `sensor_compress.archive_cache_kb` | 16384 | 每连接缓存保留上限，单位 KiB。0 清空并绕过 |
| `sensor_compress.enable_archive_timing` | off | 记录二进制估长、编码、压缩、解压、类型还原和行输出纳秒数，开启会影响计时 |

并行通过 PostgreSQL 的并行顺序扫描分配块表页，工作进程在本地对命中的块执行解码。表页大小及块分布会影响负载均衡。补充路径最多请求 4 个工作进程，尊重显式表级设置、并行安全判断及系统上限。代价估算仍可选择串行或索引。小查询、临时表和不安全的表达式不强制并行。彻底关闭查询并行使用 `SET max_parallel_workers_per_gather=0;`。检查执行计划中的 Workers Launched、Parallel Seq Scan 和 Function Scan 循环数。

`archive_metrics(true)` 返回本后端累计值并清零计数，缓存保留。省略参数只读。计数包含归档往返校验，不随事务回滚。并行工作进程的计数不汇总，验收列裁剪和缓存应关闭并行。列键是冻结类型中从 1 开始的序号。

- `blocks / placeholders / legacy / full / external` 分别记录读函数调用、统计占位、旧块、无投影掩码和外置的新块。无掩码时的原因需结合计划检查。
- `directory_bytes` 单计目录。`columns` 中 `requests / packed` 是列取片次数和压缩字节，`last_offset / last_length` 是最后一次请求的字节范围，`decoded / raw` 是解压次数与解压字节，`restored` 是还原的非 NULL 值数。页读取还需结合 BUFFERS 和 TOAST 统计。
- `hits / misses / bypasses / evictions / invalidations / reused_bytes` 跟踪列缓存。容量淘汰含清空，失效数记录主动清空的条目。超预算列可能既查找未命中又绕过保留。`cache_bytes / entries` 是当前保留量。

## 缓存边界和回退

缓存以当前数据库连接、有效角色、冻结行类型、列序号、类型及修饰符、行数和流内容区分向量。先执行权限和快照检查，读取当前可见的压缩片并逐字节比较。CRC 只帮助定位。更新、回滚、TRUNCATE 后块号复用或重新建表不会仅凭块号命中。完全相同的列数据可以跨块复用。统计回填不改变解码值。

缓存不跨连接共享。LRU 按内存上下文实际分配量淘汰。并行模式绕过缓存。查询错误时临时向量随查询上下文释放。用 `SELECT sensor_compress.archive_cache_clear();` 清空本连接。100 个连接各保留 16 MiB 时，总上限约 1.56 GiB，另需预留当前解码向量、元组存储、排序及其他查询内存。每个工作进程也有自己的工作内存。8 MiB 的编码限制不等于进程的峰值内存。

临时回退时，在所有归档任务连接关闭 `enable_columnar_writes`。按批调用 `SELECT sensor_compress.repack_archive('public.events',100,false);` 将可转换的 SCC1 改回 SCB1。需要时关闭投影和缓存。反向转换不撤销 1.5 视图、函数和扩展定义。完整降级需从升级前备份恢复并按业务恢复方案重放新增数据，不能直接换回旧共享库。

## SCC1 格式

限 UTF8 数据库，支持 boolean、smallint、integer、bigint、real、double precision、numeric、date、time、timestamp、timestamptz、text、varchar、char(n)、bytea 和 uuid。数组、枚举、域和其他类型让整张表走 1.4 的 SCB1 兼容路径。兼容路径同样做往返检查，无法保持原值时拒绝归档。

- 网络字节序。前 16 字节为 SCC1、CRC32C、行数、列数。CRC 覆盖行列数和全部目录项。每列 16 字节记录稳定类型编号、typmod、未压缩长度、压缩长度。列序号与冻结类型一致。偏移从目录末尾累加，解码前检查类型、边界和总长度。
- 每列独立封装为 SCV1、原始数据 CRC32C、单个 Zstandard 9 级帧。列首是存在位图，低位在前，1 表示非 NULL。随后仅写存在的值。定长类型按 PostgreSQL 二进制协议宽度保存，文本为 UTF8、bytea 为原始内容、numeric 用 PostgreSQL 二进制收发函数，变长值前有四字节长度。没有数据库本地类型 OID 或内存指针。
- 单块最多 100,000 行，列流原始数据总量最多 8 MiB。按二进制大小和每列一个存在字节的保守上界分组，超过 4 MiB 分组阈值的行单独处理。损坏目录、错误长度、未知版本或被访问列校验失败会终止查询。仅访问部分列不会校验其他列，完整核验需读取全部内容。
