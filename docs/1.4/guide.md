# sensor_compress 使用指南

[返回首页](../../README.md) · [安装与升级](#安装) · [普通表归档](#普通表按时间归档) · [时序读数](#时序读数) · [MQTT 与原始字节](#mqtt-与原始字节) · [压缩原理](#压缩原理)

## 安装

本分支版本 **1.4**，已在 PostgreSQL **18.7** 上验证。下面两种安装方式任选一种，在仓库根目录执行。

### Docker 试用

需要 Docker 和 OpenSSL。下列命令创建一个临时数据库，使用随机密码，不开放网络端口。

```sh
docker build -t sensor-compress:1.4 .
docker run -d --rm --name sc-demo --network none \
  -e POSTGRES_PASSWORD="$(openssl rand -hex 24)" sensor-compress:1.4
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
-- 新安装应返回 1.4
```

已有 1.0 至 1.3 的库先备份，安装新版文件并重新连接使用旧版扩展的会话，再运行 `ALTER EXTENSION sensor_compress UPDATE TO '1.4';`。旧时序块仍可读取。已有普通表绑定按[1.4 统计指南](archive-stats.md)更新。业务角色需有该模式的 `USAGE` 和所用表、序列的相应权限。

> MQTT 表属于扩展。删除扩展会一并删除这些表。迁移前请备份，并在目标服务器安装兼容版本的解码器。

## 普通表按时间归档

从 1.3 起可在同一数据库、同一模式内归档普通关系表。业务仍用 `INSERT` 写入原表，**只有显式调用 `compress_expired` 才会移动过期行**。此功能适合以追加为主的日志、事件和读数。它不改变原有时序块或 MQTT 的写入方式。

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

- `events` 继续接收常规写入。迟到数据在下一次符合条件时处理。`events_all` 是只读查询视图，使用 `UNION ALL` 保留重复记录，合并原表和已归档行。1.4 可按[时间和数值预筛选](archive-stats.md#历史明细预筛选)跳过不相关的块。只查近期数据时可直接查原表。
- `events_sc_blocks` 存放压缩块和时间边界。`events_sc_config` 为配置视图。`events_sc_row` 固定归档行的列类型。上述对象属于业务模式，应与原表一并备份和恢复。只给需要历史数据的角色授予相应读取权限。
- 每批在同一事务内移动完整行，用 PostgreSQL 复合类型序列化和 Zstandard 压缩，逐块解压并比较二进制表示。类型缺少必要的输入输出或二进制发送函数、校验失败、单行编码超过 8 MiB 等错误会回滚该批。表结构变更后会拒绝继续归档，迁移前先处理历史结构。

**使用限制。** 仅支持独立普通表，拒绝分区、继承、行级安全、被外键引用以及有活动 DELETE 触发器或删除规则的表。归档后，原表的唯一约束和更新、删除操作只覆盖原表剩余行。不要将此功能用于需要跨历史行保持唯一性或频繁更新旧记录的表。清理旧版本由 PostgreSQL 的 VACUUM 处理，磁盘文件不会随归档立即缩小。

## 时序读数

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

## MQTT 与原始字节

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

相关实现见 [时序与字节编解码](../../sensor_compress.c)、[分段预测与局部解码](../../indexed.c)、[MQTT 字段提取](../../mqtt.c)、[普通表归档](../../sensor_compress--1.2--1.3.sql)和[块统计](../../sensor_compress--1.3--1.4.sql)。在独立的测试集群安装扩展文件后，可用 `make with_llvm=no installcheck` 运行[六组回归测试](../../sql/)。
