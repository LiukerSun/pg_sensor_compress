# 普通表写入与压缩测试流程

[返回首页](../../README.md) · [1.4 聚合与 ClickBench](benchmarks/README.md) · [安装与归档手册](AI_GUIDE.md) · [自动发布](release.md)

本流程分两层。主分支推送、指向主分支的 PR 和手动运行都会检查正确性并生成性能报告。需要决定归档策略或评估跨版本性能变化时，另在固定硬件上做三库压测。GitHub 托管运行器的速度不作为发布门槛。

## 1. 定义通过条件

| 检查 | 通过条件 | 失败时的处理 |
| --- | --- | --- |
| 构建与安装 | 用目标 PostgreSQL 的 PGXS 编译，安装打出的包，实际扩展版本符合控制文件 | 核对主版本、架构、Zstandard 和安装目录 |
| 功能回归 | 六个 SQL 套件均通过，无非预期错误 | 保存 `regression.diffs` 和数据库日志，阻止发布 |
| 三库一致性 | 两档提交全部成功，按主键排序后所有字段与独立生成的期望值一致 | 记录失败组、批量、首个不同的 ID 和 SQLSTATE |
| 同步压缩 | 本次归档行数等于本次插入行数，原表为空，块数与行数符合预期，再次调用返回 0 | 先查时间列、截止点、未提交事务及积压，不能漏算剩余数据 |
| 性能结论 | 公布输入、各轮样本数、吞吐与延迟范围、并发方式、是否含提交与后台工作 | 环境不同或样本不足时单独列出，不直接横向推断 |

任何丢行、重复、字段变化、错误提交或漏压缩都会使该档试验无效。保留失败日志，修复后重跑整组对照。不得只留下表现最好的一轮。

## 2. 每次提交的自动检查

本地需要 Linux x86-64、Docker、Git、Bash、Python 3、OpenSSL、GNU tar 和 sha256sum。在干净的完整检出中运行。脚本从 Git 的 HEAD 生成源码包，未提交的改动不会包含在包内。

```bash
git status --short
out=$(mktemp -d)
bash ci/check.sh 0 "$out"
(cd "$out" && sha256sum -c SHA256SUMS)
```

本地构建号 0 只用于验证。脚本启动临时容器，不接入外部业务库，不映射数据库端口。退出时清除容器。保留指定输出目录中的安装包、源码包和校验清单。

1. [构建脚本](../../ci/pg18.sh) 在 Debian 13、PostgreSQL 18 环境安装开发依赖，运行 `make`，将安装树写入暂存目录。用 `dpkg-deb` 生成包并在临时容器内安装。
2. 用临时数据库集群执行 `make installcheck`，测试输入和预期输出一一对应。

| 套件 | 关注点 | 预期输出 |
| --- | --- | --- |
| [sensor_compress](../../sql/sensor_compress.sql) | 编解码、特殊浮点和无损读回 | [sensor_compress.out](../../expected/sensor_compress.out) |
| [upgrade](../../sql/upgrade.sql) | 旧格式数据升级后可读、重打包与校验 | [upgrade.out](../../expected/upgrade.out) |
| [mqtt](../../sql/mqtt.sql) | 消息原文、JSON 字段与二进制内容 | [mqtt.out](../../expected/mqtt.out) |
| [archive](../../sql/archive.sql) | 从 1.2 升级、时间边界、空值、迟到行、结构变化和错误输入 | [archive.out](../../expected/archive.out) |
| [archive_stats](../../sql/archive_stats.sql) | 1.3 升级、旧块回填、空值、权限、完整块跳过解码和边界回退 | [archive_stats.out](../../expected/archive_stats.out) |
| [archive_pruning](../../sql/archive_pruning.sql) | 明细查询、时间和数值边界、类型转换、OR、NULL 与未知元数据 | [archive_pruning.out](../../expected/archive_pruning.out) |

3. [对照脚本](../../ci/parity.py) 在 MySQL 8.0 和同一 PostgreSQL 集群的两个独立数据库中执行。一个 PG 库验证未启用插件，另一个启用当前扩展。每组各建两张新表，每张插入 200 行。逐行提交和每次 100 行分别产生 200 块和 2 块。
4. 对三组结果统一时间格式、按主键排序、逐字段比较。每档输出行数和 SHA-256。任何一个进程非零退出都阻止发布。小样本只验证写入协议与无损性。

### 2.1 CI 性能分析

[测量脚本](../../ci/performance.py)复用测试过的安装包。下列内容与产物保存在一起，PR 的 Actions 摘要展示 Markdown 报告。发布版也会附带报告和样本。

| 指标 | 数据和方法 | 核验条件 |
| --- | --- | --- |
| 三库写入 | 1 行和 100 行两档，各预热一轮，按三组的 6 种顺序轮换。每组每轮单连接执行 100 笔事务 | 同步提交设置、逐行内容、每笔归档行数、无积压、各轮样本完整 |
| [归档成本](../../benchmarks/archive_cost.sql) | 同一插件分别使用升级前创建和升级后新建的绑定，各归档 10 万行 | 载荷一致，新绑定带有统计 |
| [聚合](../../benchmarks/archive_stats.sql) | 10 万行历史数据和 5,000 行热数据，测试全表、时间范围和回退 | 结果相同，执行计划按预期改写或回退 |
| [预筛选](../../benchmarks/archive_pruning.sql) | 10 万行、200 块，测试时间、数值、OR、无匹配和文本过滤 | 两侧结果一致，开启后分别解码 2、1、2、0、200 块 |

写入用相邻两次数据库时间戳之差近似一次事务耗时。包含事务、提交、SQL 客户端交互及采样开销，排除建连、建表和结果核对。每轮取最近秩 P50、P95、P99，表中报告各轮中位数。同步组在提交前显式执行压缩。写入对照仅反映这一轮的同机串行样本。

三个 SQL 专项均预热后交替计时 9 轮。聚合记录动态 SQL 的执行耗时，预筛选记录 EXPLAIN ANALYZE 执行时间。比较同一场景的两种路径。原始 JSON 保留数据库版本、持久化设置、每笔写入耗时、行摘要和 SQL 计时输出。

使用本次提交的脚本复算报告。CI 会逐字比对，缺轮、错误结果或复算不符均阻止发布。

```bash
python3 -B ci/performance.py "$out/performance.json" > "$out/replayed.md"
cmp "$out/performance.md" "$out/replayed.md"
```

## 3. 性能试验准备

保留下面的三库对照，另外执行[全年传感器业务负载](../../benchmarks/sensors.md)和[长连接宽表基准](../../benchmarks/clickbench/README.md)。两项专项均先预热再测至少 9 轮。区分单设备、分组、并发、少列与全列读取。按[产品目标](https://github.com/LiukerSun/pg_sensor_compress/issues/4)分别报告相对原生 PG 和旧版插件的结果，不修改已发布历史样本的计量口径。

### 3.1 记录环境并隔离

- 记录 Git 完整提交号、操作系统、内核、CPU 和线程拓扑、内存、磁盘与文件系统、可用空间、测试前后的主机负载。关闭无关测试客户端，不在业务库执行初始化或清表。
- 在独立临时根目录准备一个 MySQL 和两个 PostgreSQL 实例。各使用自己的数据目录和私有本地套接字。用非特权账户运行，禁用外部访问。只允许在校验过路径、版本、库名和连接目标的临时库中重建测试表。
- 预留原表、压缩表、索引、WAL、redo、binlog、临时排序和日志空间。试验前约定资源下限，一旦触及就停止。历史试验每组前检查可用磁盘大于 17 GiB、可用内存大于 5 GiB。这些是该机器的防护值，不是生产容量建议。
- 使用独立数据目录，确保同一物理磁盘、相同并发、相同提交粒度和等价索引。保留正常提交刷盘，记录实际设置。不要只看配置文件。

```sql
-- MySQL
SELECT @@version, @@transaction_isolation, @@innodb_buffer_pool_size,
       @@innodb_flush_log_at_trx_commit, @@innodb_doublewrite,
       @@log_bin, @@binlog_format, @@sync_binlog;

-- PostgreSQL，两个库分别执行
SELECT version(), current_setting('transaction_isolation'),
       current_setting('shared_buffers'), current_setting('synchronous_commit'),
       current_setting('fsync'), current_setting('full_page_writes'),
       current_setting('wal_level'), current_setting('autovacuum');
SELECT extversion FROM pg_extension WHERE extname='sensor_compress';
```

### 3.2 构造相同的普通关系表

```sql
-- PostgreSQL。MySQL 将 timestamp(6) 改为 datetime(6)，使用 InnoDB。
CREATE TABLE events (
    id bigint PRIMARY KEY,
    recorded_at timestamp(6) NOT NULL,
    device_id integer NOT NULL,
    reading integer NOT NULL,
    message varchar(128) NOT NULL
);
CREATE INDEX event_ts ON events(recorded_at);

-- 只在实时压缩组执行，时间列保存 UTC 的钟面时间
SET TIME ZONE 'UTC';
CALL sensor_compress.configure_archive(
    'public.events', 'recorded_at', hot_days => 0, block_seconds => 3600
);
```

生成相同的显式主键和字段。4 个连接从 0 编号。第 `j` 笔事务从 0 开始，连接 `c` 每笔写入 `B` 行，第一个 ID 是 `(4*j+c)*B+1`。每行按下式生成，其余 3 个连接使用不重叠的 ID。

```python
device_id = 1 + (id * 137) % 10000
reading = (id * 181) % 1000001
seq = (id * 2654435761) & 0xffffffff
message = f"gateway={id % 1000:04d} sensor reading ok zone={id % 20:02d} seq={seq:08x} temperature sample"
```

记录时间为同一 UTC 基准加 ID 对应的微秒数。选择一个已经过去、所有样本均符合归档条件的时间范围。每次测试从空表开始，确保没有积压。业务有延迟到达、未来时间或历史积压时，必须另测。

## 4. 执行试验

### 4.1 固定事务边界

三组都用相同的 `BEGIN`、一条多值 `INSERT` 和 `COMMIT`。实时组在 INSERT 后、COMMIT 前增加一次 `SELECT sensor_compress.compress_expired('public.events', B)`，用实际行数替代 B。调用结果不等于 B 时立即终止该试验。不要把数据留在原表，等计时结束再压缩。

基准客户端预先构造 SQL，通过 libmysqlclient 或 libpq 的持久连接串行提交。线程在同一单调时钟屏障后同时启动。记录每笔事务的连接号、序号、相对起点和结束纳秒。时间从发出 BEGIN 开始，到客户端收到 COMMIT 成功为止。建表、生成输入、连接、客户端测量日志落盘和结果校验在窗口外完成。

### 4.2 矩阵与顺序

| 试验 | 连接与轮数 | 负载 | 应报告的结果 |
| --- | --- | --- | --- |
| 持续并发 | 三库各 4 连接，3 轮 | 每档 12 秒，排除前 2 秒，单行和 100 行两档 | 统一 10 秒窗口内的吞吐、延迟、成功行数 |
| 等量独立 | 每次一库 4 连接，6 轮 | 单行每连接 3,000 笔，批量每连接 400 笔，每笔 100 行 | 每库完成全部任务的吞吐和延迟 |
| 等量并发 | 三库各 4 连接，6 轮 | 同等量独立组，统一起点 | 同时活跃窗口和各自完整任务，分别统计 |
| 空间 | 三库相同的 40,000 行 | PG 实时组额外做一次逐行提交 | 原表、压缩块、索引以及普通 VACUUM 前后实际字节数 |
| MySQL 日志敏感性 | 独立补测，6 轮 | 临时测试连接关闭 binlog，redo 保持同步 | 单列结果，不混入主对照 |

1. 先做小样本连通和数据校验，再预热两档。每轮使用全新或已清空的临时表，清理数据不计时。不要清空主机共享缓存。
2. 等量独立组按 M、P、R 的 6 种排列轮换。奇数轮先单行后批量，并发组先跑。偶数轮先批量后单行，独立组先跑。保留启动顺序和开始时间。
3. 持续并发组分别记录预热、有效窗口和结束后仍在提交的事务。按完成时间落入 `[2s, 12s)` 统计。提交成功的其他事务也须纳入正确性核对。
4. 等量并发组的共同窗口从 12 个连接中最后一个启动到第一个完成全部任务。若重叠过短，优先使用持续并发结果。不要把较慢数据库独占磁盘的尾段当作三库同时运行。
5. 生产决策另做长时测试，至少覆盖所关心的检查点、清理周期、后台归档与读请求。记录 CPU、I/O 等待、日志增长、锁等待、错误率和积压量。短时试验不能提供这些长期指标。

### 4.3 归档策略边界

| 用例 | 输入或操作 | 预期 |
| --- | --- | --- |
| 绑定与写入 | 绑定后同时写入近期行和旧行，不调用压缩 | 两行均在原表，块表为空 |
| 时间边界 | 使用同一语句起点构造截止前 1 微秒、恰好截止、截止后 1 微秒 | 只归档第一行 |
| 空值、无穷、迟到 | 在允许空值的表上补写以上三类记录 | 仅符合过期条件的有限值会被移动 |
| 分块 | 同一批里写入窗口边界前后两行 | 在边界分块，不同调用产生的块不会自动合并 |
| 抢锁 | 连接 A 锁住一条旧行，B 执行归档，A 释放后 B 再执行 | 第一次跳过锁行，第二次处理，后续返回 0 |
| 回滚 | 同一事务插入并压缩，再 ROLLBACK | 原表和归档表都无新增记录 |
| 升级 | 建立旧版本库及样本，再执行扩展升级 | 旧块可读，1.4 的统计回填和历史查询接口可用 |
| 不支持的表 | 被外键引用、存在 DELETE 触发器或启用行级安全 | 明确报错，不删数据，不移除约束 |

边界表含有人工多连接用例。每次 CI 实际执行范围见第 2 节和仓库 SQL 脚本。首次上业务前，在与生产同结构的副本演练备份、恢复、唯一性和 `*_all` 历史查询。

## 5. 校验与统计

1. 比较插入成功行数、热行数、压缩表 `sum(row_count)` 和统一视图行数。实时组额外要求每块恰有 B 行。每条旧行只出现一次。
2. 将时间输出规范为 UTC 六位小数，按主键排序。五列以制表符连接，每行以 LF 结尾。对字节流计算 SHA-256，和按 ID 从输入规则重建的值比较。固定时长组按每个连接的实际成功笔数重建，不能要求不同速率的库有相同总行数。
3. 吞吐量使用成功行数除以秒数。事务速率使用成功提交数除以秒数。P95 和 P99 分别取排序后第 `ceil(0.95×N)`、`ceil(0.99×N)` 项，从 1 计数。
4. 各轮分别求值后报告中位数、最小值、最大值和样本数。配对变化先按同轮计算 `100 × (实时组 / 普通 PG − 1)`，再取中位数。小样本范围不能解释为统计置信区间。
5. PG 使用 `pg_total_relation_size`，实时组将原表和块表相加，另记录载荷长度。MySQL 使用独立表空间的 FILE_SIZE 和 ALLOCATED_SIZE。区分预分配、空闲页和压缩载荷。普通 VACUUM 前后分别记录，禁止仅报告压缩载荷的字节数。
6. 记录环境、命令、提交 SHA、异常、失败率、完整性校验与原始文件摘要。验证结果包可解压复算后停止并清理本次专用实例，复查原服务与磁盘余量。

1.4 归档查询的结果和局限见[实测报告](benchmarks/README.md)。测试中所有时间列、模拟数据和提交策略都应在报告中显式说明。
