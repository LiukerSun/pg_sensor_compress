# sensor_compress

PostgreSQL 无损压缩扩展，适合持续写入、很少修改历史记录的日志和事件表。应用照常用 `INSERT` 写入，近期明细和压缩后的历史数据都留在同一个数据库。

[快速开始](#快速开始) · [AI 安装与配置手册](docs/AI_GUIDE.md) · [使用指南](docs/guide.md) · [正式版下载与安装](docs/release.md) · [测试流程](docs/testing.md) · [1.4 聚合实测](docs/benchmarks-1.4/README.md) · [三库测试报告](docs/benchmarks-1.3/README.md)

## 工作原理

每张表绑定一个时间列。以事件表 `events` 为例，按 `recorded_at` 保留最近 7 天的明细，更早的行按小时分组。

**写入时不触发归档。** 调用 `compress_expired` 后，扩展在同一事务中用 Zstandard 压缩完整行，逐块解压校验。校验失败时，整批回滚。

| 对象 | 用途 |
| --- | --- |
| `events` | 原表，继续写入并查询尚未归档的行 |
| `events_sc_blocks` | 存放压缩块、时间范围、行数和数值列统计 |
| `events_all` | 只读视图，查询原表和全部历史行 |

1.4 为数值列自动生成块统计。加载模块后，已有 `events_all` 上的简单 `COUNT`、`MIN`、`MAX`、`AVG` 查询可跳过整块解压。旧归档需重新绑定并按批回填。见[启用与验证](docs/archive-stats.md)。

## 快速开始

以下命令在仓库根目录执行，适用于已安装 PostgreSQL 18 的 Debian 系系统。也可以[用 Docker 试用](docs/guide.md#docker-试用)。

```sh
sudo apt-get install build-essential postgresql-server-dev-18 libzstd-dev
PG_CONFIG=/usr/lib/postgresql/18/bin/pg_config
make PG_CONFIG="$PG_CONFIG" with_llvm=no
sudo make PG_CONFIG="$PG_CONFIG" with_llvm=no install
```

连接目标数据库并启用扩展。示例使用临时表，最后回滚。已有旧版请先[升级到 1.4](docs/guide.md#在目标数据库启用)。

```sql
CREATE EXTENSION IF NOT EXISTS sensor_compress;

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

对已有表，由表所有者调用一次 `configure_archive`，传入实际表名和时间列。用现有调度器定时调用 `compress_expired`，默认每次最多处理 10,000 行。详见[配置与调度](docs/guide.md#配置)。

## 使用限制

- 归档成功后，历史行从原表移出。原表的唯一约束、更新和删除仅覆盖剩余行。
- 仅支持独立普通表。分区表、继承表、启用行级安全的表、被外键引用的表，以及有活动删除触发器或删除规则的表均不支持。

## 参考

- [时序读数](docs/guide.md#时序读数) · [MQTT 与原始字节](docs/guide.md#mqtt-与原始字节) · [回归测试](sql/)
- [1.2 性能测试](docs/benchmarks.md)使用专用导入程序处理 9.78 亿行，相比普通 PostgreSQL 节省 85.17% 的存储空间。该测试未覆盖 1.3 的普通表归档。
