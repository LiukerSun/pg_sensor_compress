# sensor_compress

PostgreSQL 无损压缩扩展，适合持续写入、很少修改历史记录的日志和事件表。应用照常用 `INSERT` 写入，近期明细和压缩后的历史数据都留在同一个数据库。

[快速开始](#快速开始) · [性能实测](#性能实测) · [下载安装包](https://github.com/LiukerSun/pg_sensor_compress/releases/latest) · [2.0.0 安装与配置](docs/2.0.0/README.md) · [历史文档](#历史文档)

## 工作原理

每张表绑定一个时间列。以事件表 `events` 为例，按 `recorded_at` 保留最近 7 天的明细，更早的行按小时分组。

**写入时不触发归档。** 调用 `compress_expired` 后，扩展在同一事务中将支持的列分别编码和压缩，逐块解压并逐值校验。校验失败时，整批回滚。

| 对象 | 用途 |
| --- | --- |
| `events` | 原表，继续写入并查询尚未归档的行 |
| `events_sc_blocks` | 存放压缩块、时间范围、行数和可选的数值列统计 |
| `events_all` | 只读视图，查询原表和全部历史行 |

查询可按时间、设备和列统计跳过无关块，只解码需要的列。支持按块聚合、整数分组 Top-N、并行读取及可选的会话缓存。普通表以外，还支持[时序读数](docs/1.4/guide.md#时序读数)、[MQTT 消息](docs/1.4/guide.md#mqtt-与原始字节)和[波形归档](examples/bridge_archive/README.md)。

## 快速开始

**2.0.0 从空库安装。** 发布包只有[一份安装 SQL](src/sensor_compress--2.0.0.sql)，由 PostgreSQL 在 `CREATE EXTENSION` 时自动执行。1.x 脚本保留在[旧版标签](https://github.com/LiukerSun/pg_sensor_compress/tree/v1.8.9)中。已有测试库请先看[数据迁移说明](docs/2.0.0/README.md#安装与数据迁移)。

可下载 [Debian 13 amd64 安装包](https://github.com/LiukerSun/pg_sensor_compress/releases/tag/v2.0.0)，也可在 PostgreSQL 18 服务器上从源码构建。

```sh
sudo apt-get install build-essential postgresql-server-dev-18 libzstd-dev
PG_CONFIG=/usr/lib/postgresql/18/bin/pg_config
make PG_CONFIG="$PG_CONFIG" with_llvm=no
sudo make PG_CONFIG="$PG_CONFIG" with_llvm=no install
```

连接新库并启用扩展。示例使用临时表，最后回滚。

```sql
CREATE EXTENSION sensor_compress;
LOAD 'sensor_compress';

BEGIN;
CREATE TEMP TABLE events (recorded_at timestamptz, message text);
INSERT INTO events VALUES
    (now() - interval '8 days', 'started'),
    (now(), 'finished');

CALL sensor_compress.configure_archive(
    'pg_temp.events', 'recorded_at', hot_days => 7, block_seconds => 3600
);

SELECT sensor_compress.compress_expired('pg_temp.events');  -- 归档 1 行
SELECT count(*) FROM events;                               -- 原表剩 1 行
SELECT * FROM events_all ORDER BY recorded_at;              -- 仍可查到 2 行
ROLLBACK;
```

对已有表，由表所有者调用一次 `configure_archive`，传入实际表名和时间列。用现有调度器定时调用 `compress_expired`，默认每次最多处理 10,000 行。详见[配置与调度](docs/1.4/guide.md#配置)。

### 可选的项目隔离、去重和最新值

假设已绑定普通表 `readings`。只传需要的选项即可。第一次开启时会锁表，读取已有冷热数据并补建辅助表，旧块无需重写。

```sql
CALL sensor_compress.configure_archive_features(
    'readings',
    project_column => 'project_id',
    dedup_columns => ARRAY['device_id','seq'],
    latest_columns => ARRAY['device_id'],
    latest_tiebreaker => 'seq'
);
SELECT * FROM readings_sc_opts;
SELECT * FROM readings_latest;
```

启用项目隔离后，普通角色需要[按项目授权](docs/2.0.0/README.md#项目授权)。项目列会自动加入消息键和最新值分组。重复消息会报唯一冲突并回滚该条写入语句。最新值按采集时间和可选的次序列更新，离线补传不会覆盖更新的读数。详见[配置与关闭](docs/2.0.0/README.md#配置规则)。

## 性能实测

[普通表实测与原始数据](docs/2.0.0/benchmarks/README.md)使用两个独立构建。32 轮交替写入中，每千行中位耗时从 1.8.9 的 3.319 ms 变为 2.0.0 默认配置的 3.300 ms。10 万行连续序号样本下，两版压缩载荷相同，归档后含索引均节省 98.33% 空间。

另做 14 轮七组对照。三项全开后，千行写入比同组默认配置多耗时 48.61%，含辅助表节省 96.82% 空间。读取 100 台设备最新记录从历史视图的 73.605 ms 降到最新值表的 0.0915 ms。

## 使用限制

- 投影列越多、命中行越多，解码和还原开销越大。会话缓存默认关闭。
- 原表的唯一约束、更新和删除仅覆盖剩余行。跨冷热唯一性需显式配置消息键。启用去重或最新值后只支持追加写入，插件用语句级触发器维护辅助表。历史键冲突会报 `23505`，原表 `ON CONFLICT DO NOTHING` 无法静默跳过该冲突。
- 项目模式在原表和最新值表使用插件管理的 RLS，在冷热视图按项目过滤。已有任意 RLS 策略和强制 RLS 不支持自动接管。
- 仅支持独立普通表。分区表、继承表、被外键引用的表，以及有业务删除触发器或删除规则的表均不支持。

## 历史文档

[按主题和版本查看文档](docs/README.md) · [ClickBench 复测](benchmarks/clickbench/README.md) · [SQL 回归用例](sql/) · [构建和发版流程](.github/workflows/release.yml)
