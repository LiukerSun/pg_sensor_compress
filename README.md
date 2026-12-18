# sensor_compress

适用于 PostgreSQL 的传感器时序无损压缩扩展。用 SQL 批量写入读数，按通道和纳秒时间查单点或区间。需要保留报文原样时，还能按字节压缩和还原 MQTT 消息或任意二进制数据。

[安装](#安装) · [普通表按时间归档](#普通表按时间归档) · [快速上手](#快速上手) · [压缩原理](#压缩原理) · [全量测试](#全量测试) · [无损校验](#无损校验)

**9.78 亿行数据，使用插件后比普通 PostgreSQL 少占 298.73 GiB，节省 85.17%。** 随机读取一段 10 分钟的曲线，中位耗时从 18.720 ms 降到 1.777 ms。随机单点查询的中位耗时减少 21.2%，但较慢请求的耗时（P95）增加了 18.9%。

![三组全量存储占用。MySQL 原表 444.39 GiB，普通 PostgreSQL 350.75 GiB，压缩 PostgreSQL 52.02 GiB。](docs/storage.svg)

插件只压缩显式写入的数据，安装后已有表保持原样。全量测试还使用了专门的导入程序、归档表和索引，详见[测试条件](#测试条件)。

## 安装

当前版本 **1.3**，已在 PostgreSQL **18.7** 上验证。下面两种安装方式任选一种，在仓库根目录执行。

### Docker 试用

需要 Docker 和 OpenSSL。下列命令创建一个临时数据库，使用随机密码，不开放网络端口。

```sh
docker build -t sensor-compress:1.3 .
docker run -d --rm --name sc-demo --network none \
  -e POSTGRES_PASSWORD="$(openssl rand -hex 24)" sensor-compress:1.3
```

等容器初始化完成后连接。可用 `docker logs sc-demo` 查看启动进度。

```sh
docker exec -it sc-demo psql -X -U postgres -d postgres
```

试用结束后用 `\q` 退出，再运行 `docker stop sc-demo`。此容器停止后会自动删除，里面的示例数据也会丢失。

### 安装到已有 PostgreSQL

在数据库服务器上准备 C 编译器、GNU Make、匹配目标 PostgreSQL 主版本的开发包（含 PGXS）和 Zstandard 开发包。以下以 Debian 系的 PostgreSQL 18 为例，其他环境请调整 `pg_config` 路径。

```sh
sudo apt-get install build-essential postgresql-server-dev-18 libzstd-dev
PG_CONFIG=/usr/lib/postgresql/18/bin/pg_config
"$PG_CONFIG" --version
make PG_CONFIG="$PG_CONFIG" with_llvm=no
sudo make PG_CONFIG="$PG_CONFIG" with_llvm=no install
```

### 在目标数据库启用

使用管理员账号连接目标库，执行一次。扩展安装在同名的 `sensor_compress` 模式下。

```sql
CREATE EXTENSION IF NOT EXISTS sensor_compress;
SELECT extversion FROM pg_extension WHERE extname = 'sensor_compress';
-- 新安装应返回 1.3
```

已有 1.0、1.1 或 1.2 的库先备份，安装新版文件并重新连接使用旧版扩展的会话，再运行 `ALTER EXTENSION sensor_compress UPDATE TO '1.3';`。旧时序块仍可读取。业务角色需有该模式的 `USAGE` 和所用表、序列的相应权限。

> MQTT 表属于扩展。删除扩展会一并删除这些表。迁移前请备份，并在目标服务器安装兼容版本的解码器。

## 普通表按时间归档

1.3 支持在同一数据库、同一模式内归档普通关系表。业务仍用 `INSERT` 写入原表，**只有显式调用 `compress_expired` 才会移动过期行**。此功能适合以追加为主的日志、事件和读数。它不改变原有时序块或 MQTT 的写入方式。

下面的示例在事务中创建临时表。两条历史记录在同一个小时内，归档后原表保留两行，查询视图仍返回四行。

```sql
BEGIN;
CREATE TEMP TABLE events (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    recorded_at timestamptz,
    received_at timestamptz DEFAULT now(),
    detail jsonb
);
CREATE INDEX ON events (recorded_at);

CALL sensor_compress.configure_archive(
    'pg_temp.events', 'recorded_at', hot_days => 7, block_seconds => 3600
);

INSERT INTO events (recorded_at, detail) VALUES
    ('2000-01-01 00:10:00+00', '{"value": 1}'),
    ('2000-01-01 00:20:00+00', '{"value": 2}'),
    (now(), '{"value": 3}'),
    (NULL, '{"value": 4}');

SELECT sensor_compress.compress_expired('pg_temp.events', batch_size => 10000);
SELECT count(*) FROM events;
SELECT first_time, last_time, row_count FROM events_sc_blocks;
SELECT * FROM events_all ORDER BY id;
SELECT time_column, hot_days, block_seconds, time_unit, time_zone FROM events_sc_config;
ROLLBACK;
```

### 配置

- 由表所有者在有建表权限的模式中执行 `configure_archive`。第一个参数是原表，第二个参数必须是实际列名。每张表绑定一列，不从列名或写入时间推断。重复调用可修改保留天数和跨度，不能替换时间列或整数单位。
- `hot_days` 必填，范围 0 到 100000。时间戳以每次语句开始时刻往前推 N 个 24 小时。只有严格早于该边界的行才会归档。0 表示已过去的时间都符合条件。等于边界、未来、NULL 和无穷时间留在原表。
- `timestamptz` 按绝对时间处理。`timestamp` 和 `date` 使用首次绑定时保存的会话时区。`date` 按当地日期判断，严格早于今天减 N 天的日期才归档。建议给绑定列创建 B 树索引。
- `integer` 和 `bigint` 必须显式指定 Unix 时间戳单位 `s`、`ms`、`us` 或 `ns`，例如 `CALL sensor_compress.configure_archive('public.events', 'ts_ms', 7, 300, 'ms');`。
- `block_seconds` 为正整数，默认 3600。窗口从 Unix 纪元对齐，左闭右开。无时区类型按本地钟面时间分窗。不同批次可能在同一窗口内产生多个块。大窗口会按大小拆分。修改配置只影响以后的归档，已有块不重写，增加天数不会自动解压旧数据。

### 定时执行与查询

如果使用单独的调度角色，需授予业务模式和 `sensor_compress` 模式的 `USAGE`，原表的 `SELECT`、`DELETE` 以及至少一列的 `UPDATE`（供 `FOR UPDATE SKIP LOCKED` 加行锁使用），配置视图的 `SELECT`，归档表的 `INSERT` 和 `SELECT(row_count)`。业务写入角色无需归档权限。

将 `SELECT sensor_compress.compress_expired('public.events', 10000);` 交给现有调度器。每次调用处理一批，按绑定列从早到晚选取。默认上限 10000 行，可设 1 到 100000 行。每批单独提交。函数返回本批实际归档的行数。并发任务跳过已锁定的行，返回 0 也可能是其他任务仍在处理。未安装调度器或写入触发器。

- `events` 继续接收常规写入。迟到数据在下一次符合条件时处理。`events_all` 是只读查询视图，使用 `UNION ALL` 保留重复记录，合并原表和已归档行。查询历史时可能解码多个块，仅读取近期数据可直接查原表。
- `events_sc_blocks` 存放压缩块和时间边界。`events_sc_config` 为配置视图。`events_sc_row` 固定归档行的列类型。上述对象属于业务模式，应与原表一并备份和恢复。只给需要历史数据的角色授予相应读取权限。
- 每批在同一事务内移动完整行，用 PostgreSQL 复合类型序列化和 Zstandard 压缩，逐块解压并比较二进制表示。类型缺少必要的输入输出或二进制发送函数、校验失败、单行编码超过 8 MiB 等错误会回滚该批。表结构变更后会拒绝继续归档，迁移前先处理历史结构。

**使用限制。** 仅支持独立普通表，拒绝分区、继承、行级安全、被外键引用以及有活动 DELETE 触发器或删除规则的表。归档后，原表的唯一约束和更新、删除操作只覆盖原表剩余行。不要将此功能用于需要跨历史行保持唯一性或频繁更新旧记录的表。清理旧版本由 PostgreSQL 的 VACUUM 处理，磁盘文件不会随归档立即缩小。

## 快速上手

### 写入、点查和范围查询

以下示例使用虚构读数。每段都可以在已启用扩展的测试库中独立运行，最后回滚。

```sql
BEGIN;
CALL sensor_compress.create_store('pg_temp', 'demo_blocks');

-- 通道 7 写入 4 个点，时间乱序，且第 2 秒有两个读数。
SELECT sensor_compress.append(
    'pg_temp.demo_blocks', 7,
    ARRAY[3000000000, 1000000000, 2000000000, 2000000000]::bigint[],
    ARRAY[3.0, 1.0, 2.0, 2.5]::float8[],
    'auto'
);

-- 点查返回 2.0 和 2.5，重复时间戳都会保留。
SELECT * FROM sensor_compress.read('pg_temp.demo_blocks', 7, 2000000000);

-- 区间 [1 秒, 3 秒) 返回 1.0、2.0、2.5。
SELECT * FROM sensor_compress.read(
    'pg_temp.demo_blocks', 7, 1000000000, 3000000000
);

-- 查看块格式、命中的段数和实际解码的读数个数。
SELECT sensor_compress.block_info(payload, 2000000000, 2000000001)
FROM pg_temp.demo_blocks;
ROLLBACK;
```

- 时间用 Unix 纳秒，类型为 `bigint`，有效范围为 `[0, 9223372036854775807)`。范围查询包含起点，排除终点。
- 两个数组必须等长、非空且不含 NULL。`append` 会排序，返回写入点数。建议同一通道积累一批后写入，减少小块开销。
- 持久化时用自己的模式和表名，例如 `CALL sensor_compress.create_store('public', 'sensor_blocks');`，写入后提交事务。块表保存压缩数据及时间边界。

### 压缩已有读数并校验

`compress_into` 读取普通表中的 `stream_id bigint`、`time_ns bigint`、`value double precision` 三列，其他列需另行保存。它会追加源表当前可见的全部读数，重复导入同一批会产生重复点。

```sql
BEGIN;
CREATE TEMP TABLE demo_raw (
    stream_id bigint NOT NULL,
    time_ns bigint NOT NULL,
    value double precision NOT NULL
);
INSERT INTO demo_raw VALUES (7, 100, 1.25), (7, 100, 1.25), (7, 200, '-0'::float8);
CALL sensor_compress.create_store('pg_temp', 'demo_packed');
SELECT sensor_compress.compress_into('pg_temp.demo_raw', 'pg_temp.demo_packed', 'auto');

-- 双向比较。EXCEPT ALL 保留重复次数，float8send 比较浮点数的每一位。
WITH src AS (
    SELECT stream_id, time_ns, float8send(value) FROM demo_raw
), restored AS (
    SELECT b.stream_id, p.time_ns, float8send(p.value)
    FROM demo_packed AS b
    CROSS JOIN LATERAL sensor_compress.unpack(b.payload) AS p
)
SELECT count(*) AS differences FROM (
    (TABLE src EXCEPT ALL TABLE restored)
    UNION ALL
    (TABLE restored EXCEPT ALL TABLE src)
) AS diff;
-- 预期 differences = 0
ROLLBACK;
```

大表迁移前要预留源表、目标表、索引和 WAL 的空间。按批次固定写入边界并校验，避免漏掉迁移期间的新记录。

### MQTT 与原始字节

应用收到消息后可调用 `ingest` 写入 JSONB。若要保留 JSON 的空格、键顺序、数字写法或二进制内容，直接把收到的字节交给 `ingest_raw`。下面同时验证原文和提取的温度读数。

```sql
BEGIN;
CREATE TEMP TABLE demo_message AS
SELECT sensor_compress.ingest_raw(
    'demo/room', convert_to('{"time_ns":100, "temperature":23.5}', 'UTF8'), 100
) AS mid;

SELECT sensor_compress.mqtt_payload(mid) =
       convert_to('{"time_ns":100, "temperature":23.5}', 'UTF8') AS identical
FROM demo_message;  -- true

SELECT p.time_ns, p.value
FROM demo_message AS d
JOIN sensor_compress.mqtt_messages AS m ON m.message_id = d.mid
CROSS JOIN LATERAL sensor_compress.mqtt_read(m.device_id, 'temperature', 100) AS p;
-- 100, 23.5
ROLLBACK;
```

`ingest_batch` 批量接收主题、原始报文和接收时间数组，返回批次 ID。用 `mqtt_export` 取回整批原文。只需独立归档时，直接使用 `compress_bytes(bytea)` 和 `decompress_bytes(bytea)`，单块原文上限为 8 MiB。

## 压缩原理

1. **按通道分块。** `append` 和 `compress_into` 按 10 秒窗口分组，每块最多 256 点。查询先用通道、时间窗口和块边界缩小范围。底层 `pack` 也可直接接收 1 至 2,048 个已按时间排序的点，`unpack` 负责还原。
2. **压缩时间轴。** 保存起始时间和采样间隔的公共步长。等间隔采样可以省略逐点间隔，遇到抖动或重复时间则记录实际差值。
3. **用预测减少位数。** 分段编码会比较常量、直线、二次曲线、指数衰减和原始位模式。动态规划选择分段位置，把预测值与实际值的差按所需位宽打包。
4. **精确还原。** 预测只用于缩小差值。编码器还保存恢复 `float8` 原始位模式所需的修正信息，必要时直接保存原始位。解码会检查长度和 CRC32C。即使两个值显示相同，也可以用 `float8send` 验证位模式。

| 写入模式 | 编码方式 | 读取代价 |
| --- | --- | --- |
| `auto`（默认） | 每块比较 SCT1、SCT2 和 SCZ2 的实际字节数，选最短的 | 随最终块格式而变 |
| `seek` | 强制 SCT2，每段最多 64 点 | 读取并校验块后，可跳过不相交的段，只解码命中值 |
| `legacy` | 使用 1.0 的 SCT1 差分编码和 Zstd | 先解开整块，再筛选时间 |

SCZ2 在 SCT2 外再加一层 Zstd，读取时先解开外层。局部解码能减少数值计算，仍需取得并校验整个块。可用 `block_info` 的 `segments_read` 和 `values_decoded` 检查实际工作量。

相关实现见 [时序与字节编解码](sensor_compress.c)、[分段预测与局部解码](indexed.c)、[MQTT 字段提取](mqtt.c) 和 [普通表归档](sensor_compress--1.2--1.3.sql)。在独立的测试集群安装扩展文件后，可用 `make with_llvm=no installcheck` 运行[四组回归测试](sql/)。

## 全量测试

**同一批数据有三种存储方式，查询分两次配对测试。** A 与 C 用来观察从 MySQL 迁移后的变化，B 与 C 用来比较同一 PostgreSQL 实例中的两种存储方案。两次抽样范围、索引和缓存状态不同。A 与 B 没有直接配对计时，因此只在各次测试内部比较延迟。

| 组别 | 引擎与存储 | 全量占用 | 统计范围 |
| --- | --- | ---: | --- |
| A | MySQL 8.0.33，未压缩 InnoDB 原表 | 444.39 GiB | 183 个业务表空间的文件长度，含索引和空闲页 |
| B | PostgreSQL 18.7，普通行表，未安装插件 | 350.75 GiB | 原字段、默认 TOAST 和索引 |
| C | PostgreSQL 18.7，sensor_compress 1.2 | 52.02 GiB | 全字段归档、数值时序、元数据和索引 |

### 空间与压缩率

以普通 PostgreSQL 为基准，C 保留了原占用的 **14.83%**，节省 **298.73 GiB（85.17%）**，压缩比 **6.74∶1**。压缩比用压缩前占用除以压缩后占用，节省比例用减少的字节数除以原占用。

相对 MySQL 原表文件，C 少占 392.37 GiB（88.29%）。跨引擎差值还受页布局、索引和预留空间影响。衡量插件方案的收益，优先看 B 与 C。

| PostgreSQL 业务对象 | B 普通库（MiB） | C 压缩库（MiB） |
| --- | ---: | ---: |
| 表及辅助文件 | 332,514.87 | 7,765.06 |
| TOAST 数据及辅助文件 | 0.00 | 44,723.42 |
| 普通索引 | 26,646.86 | 281.91 |
| TOAST 索引 | 1.43 | 497.39 |
| **合计** | 359,163.16 | 53,267.78 |

PostgreSQL 用 TOAST 存放较大的字段。本次压缩后，大部分空间用于存放这些表外数据。表和 TOAST 分别包含主文件及辅助文件，两类索引各计一次。四项之和已逐表核对 `pg_total_relation_size`。不计系统目录、WAL、临时文件、备份及补测专用索引。1 GiB = 1,024 MiB。

按用途拆分，C 的全字段归档占 40.958 GiB，数值时序占 11.059 GiB，元数据及 ID 范围表占 1.93 MiB，均已含相应索引。它们与上表是同一批对象的两种分类。

### 普通 PostgreSQL 与压缩 PostgreSQL

三轮随机抽取目标，覆盖全部 13 张表的 104 个非空来源。两库查询同一目标。时序查询按表、传感器、字段和时间范围检索，事先不指定分区或流编号。下表统计首次查询各目标的耗时。缓存未清空，首次查询也可能命中缓存。

![同引擎随机时序查询。单点和 1 秒的中位耗时下降，P95 上升。10 分钟查询的 P50 降低 90.5%，P95 降低 93.3%。](docs/pg-latency.svg)

耗时单位为 **毫秒（ms）**，越小越快。P50 是中位数，P95 表示约 95% 的请求能在该时间内返回。变化按 `(C 耗时 / B 耗时 − 1) × 100%` 计算，负值表示耗时下降。先计算百分比，再对表中数字四舍五入。

| 查询 | 每库次数 | B 普通 P50 / P95 | C 压缩 P50 / P95 | P50 变化 | P95 变化 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 单点 | 6,000 | 1.545 / 2.368 | 1.218 / 2.814 | -21.2% | +18.9% |
| 1 秒 | 3,000 | 1.336 / 2.265 | 1.199 / 2.474 | -10.2% | +9.2% |
| 10 秒 | 1,950 | 1.836 / 3.366 | 1.219 / 2.584 | -33.6% | -23.2% |
| 10 分钟 | 1,050 | 18.720 / 56.584 | 1.777 / 3.772 | -90.5% | -93.3% |
| ID 整行 | 468 | 515.830 / 530.171 | 6.126 / 17.604 | -98.8% | -96.7% |

**索引会改变结论。** 普通库按传感器和采样时间建 B 树。受磁盘余量限制，ID 使用更小的 BRIN 范围索引。压缩库按时间或 ID 范围定位块，取整行需解开最多 2,048 行的归档块。全库 ID 查询的差距包含跨分区检索成本。

- **已知分区时**，重放相同的 12,000 个时间目标。查单点的 P50 为普通库 0.031 ms，压缩库为 0.082 ms。改查 10 分钟时，普通库为 0.439 ms，压缩库为 0.156 ms。重放可能受之前的缓存影响。
- **给单个分区增加 ID B 树后**，3,000 次随机整行查询的 P50 为普通库 0.049 ms、压缩库 1.764 ms。补测仅覆盖该分区的 11,970,717 行。新增索引占 256.45 MiB，未计入主测试。

<details>
<summary>立即重查相同目标的耗时（ms）</summary>

首次查询后，两库交换先后顺序再查一次。

| 查询 | 每库次数 | B 普通 P50 / P95 | C 压缩 P50 / P95 | P50 变化 | P95 变化 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 单点 | 6,000 | 0.524 / 0.608 | 0.092 / 0.157 | -82.5% | -74.2% |
| 1 秒 | 3,000 | 0.521 / 0.610 | 0.094 / 0.161 | -81.9% | -73.5% |
| 10 秒 | 1,950 | 0.553 / 0.635 | 0.103 / 0.168 | -81.4% | -73.6% |
| 10 分钟 | 1,050 | 0.921 / 1.154 | 0.186 / 0.283 | -79.8% | -75.5% |
| ID 整行 | 468 | 511.470 / 526.265 | 2.354 / 2.806 | -99.5% | -99.5% |

</details>

### MySQL 与压缩 PostgreSQL

这一轮从全量库中选取一张约 6.53 亿行的表做查询。按 ID 取整行会返回全部 35 列。无论是否给出分区，MySQL 原表的主键查询都更快。

![按 ID 查整行的中位耗时。指定分区时 MySQL 0.079 ms，压缩 PostgreSQL 1.686 ms。不指定分区时分别为 1.470 和 3.910 ms。](docs/mysql-id.svg)

| 查询范围 | 每库次数 | A 原表 P50 / P95（ms） | C 压缩 P50 / P95（ms） |
| --- | ---: | ---: | ---: |
| 指定一个分区 | 4,500 | 0.079 / 0.149 | 1.686 / 3.481 |
| 整张表，只给 ID | 4,500 | 1.470 / 1.857 | 3.910 / 5.508 |

**按采样时间查，原表没有匹配的索引。** MySQL 需要扫描整个目标分区。单点 P50 为 4,134.14 ms，压缩库为 0.168 ms。查 10 秒分别为 3,921.27 ms 和 0.302 ms。每项仅 3 对请求，样本太少，无法估算日常加速比。另建带时间索引的专用表后，15,000 次单点查询的中位耗时为 MySQL 0.038 ms、压缩库按传感器查 0.061 ms。

<details>
<summary>补测 MySQL 专用时序表与压缩库的查询耗时（ms）</summary>

从同一分区另建未压缩的 MySQL 时序表，主键为传感器、纳秒时间和 ID。该表只包含这个分区的时间、标识和主读数，未计入 A 的全库占用。压缩库分别按传感器查询和直接用已知的流编号查询。每格为 P50 / P95。

| 查询 | 配对次数 | MySQL 专用表 | C 按传感器 | C 已知流编号 |
| --- | ---: | ---: | ---: | ---: |
| 单点 | 15,000 | 0.038 / 0.059 | 0.061 / 0.080 | 0.035 / 0.051 |
| 1 秒 | 4,500 | 0.028 / 0.038 | 0.057 / 0.070 | 0.034 / 0.046 |
| 10 秒 | 4,500 | 0.029 / 0.039 | 0.057 / 0.070 | 0.034 / 0.046 |
| 10 分钟 | 1,500 | 0.063 / 0.073 | 0.108 / 0.128 | 0.057 / 0.074 |

已知流编号可以省去传感器查找。这个补测只代表单个分区，不能与上面的 PostgreSQL 全库随机查询直接比较。

</details>

### 测试条件

- 同一台 8 核、32 GiB 服务器，同一块磁盘。MySQL 缓冲池为 6 GiB，两个 PostgreSQL 库共用同一实例的 6 GiB `shared_buffers`。普通库保留原字段和分区边界，读数按需转成双精度。
- C 用独立导入程序将完整字段按列排列，每块最多 2,048 行，存为 SCB1 归档，使用 Zstd 级别 1。另按流将最多 160 个采样点组成一块，多列共享时间轴，调用插件的 `auto` 编码。默认 `compress_bytes` 使用 Zstd 级别 9。直接运行上面的 `compress_into` 仅把三列读数写入块表。
- 单客户端通过本机 Unix 套接字轮流执行预编译查询，计时到完整结果抵达客户端，排序和核对耗时不计入。三轮均未清空系统缓存。除 MySQL 原表的时间扫描外，先预热再计时。未测并发、写入吞吐、未命中或公网延迟。
- 同引擎测试关闭查询并行和 JIT，合并三轮请求计算分位数。跨引擎测试分别算每轮分位数，再取三轮中位数。全量指存储和数据校验覆盖整套数据，查询耗时来自随机目标。
- 本仓库提供扩展和回归测试。业务导入程序、原始数据、真实查询键、环境配置和逐条日志均未发布。图表仅使用汇总统计。

## 无损校验

**这批数据的全字段归档和解析后的数值均通过校验。** 文本 `1.23` 和 `1.2300` 转成双精度后数值相同。要保留两种写法的区别，应同时保存原文字节。

| 校验对象 | 核对方法 | 结果 |
| --- | --- | --- |
| MySQL 读出的原始字段 | 978,101,665 行，提交后通过独立连接解压 477,642 个归档块，逐块核对行数、字节数和 SHA-256 | 0 个不一致块 |
| 两个 PostgreSQL 库 | 普通库从已校验的归档恢复。逐个来源核对全部字段的二进制 COPY 流，共 183 份，含空分区 | 行数、字节数和摘要全部一致 |
| 数值时序 | 写入时逐块解码，核对时间和双精度位模式，覆盖 10,965,205,050 个读数 | 0 处差异 |
| 配对查询 | 同引擎主测 49,872 次请求，含补测共 121,872 次。跨引擎另有 94,512 次请求 | 各组返回内容一致 |

原始数据中有 **11,083 行**的采样时间无法解析。它们完整保存在归档里，仍可按 ID 取回。可按时间查询的有 **978,090,582 行**。空值和无法解析的数值保留在归档中，未用零替代。校验范围是读取到的字段和数值，不含原数据库物理文件、触发器或写入规则。
