# sensor_compress

PostgreSQL 无损压缩扩展，适合持续写入、很少修改历史记录的日志和事件表。应用照常用 `INSERT` 写入，近期明细和压缩后的历史数据都留在同一个数据库。

[快速开始](#快速开始) · [性能实测](#性能实测) · [1.6 开发版安装与升级](docs/1.6/README.md) · [1.5 文档](docs/1.5/README.md) · [1.4 文档](docs/1.4/README.md)

## 工作原理

每张表绑定一个时间列。以事件表 `events` 为例，按 `recorded_at` 保留最近 7 天的明细，更早的行按小时分组。

**写入时不触发归档。** 调用 `compress_expired` 后，扩展在同一事务中将支持的列分别编码和压缩，逐块解压并逐值校验。校验失败时，整批回滚。

| 对象 | 用途 |
| --- | --- |
| `events` | 原表，继续写入并查询尚未归档的行 |
| `events_sc_blocks` | 存放压缩块、时间范围、行数和数值列统计 |
| `events_all` | 只读视图，查询原表和全部历史行 |

加载模块后，查询可先筛选压缩块，读取过滤列，再还原命中行的其他字段。设备分布稀疏时，可选用[设备索引](docs/1.6/README.md#可选设备索引)跳过无关块。简单的 `COUNT`、`MIN`、`MAX` 和 `AVG` 可使用整块统计。支持并行读取和可选的[会话缓存](docs/1.5/README.md#缓存边界和回退)。

## 快速开始

以下命令在仓库根目录执行，适用于已安装 PostgreSQL 18 的 Debian 系系统。也可以[用 Docker 试用](docs/1.4/guide.md#docker-试用)。

```sh
sudo apt-get install build-essential postgresql-server-dev-18 libzstd-dev
PG_CONFIG=/usr/lib/postgresql/18/bin/pg_config
make PG_CONFIG="$PG_CONFIG" with_llvm=no
sudo make PG_CONFIG="$PG_CONFIG" with_llvm=no install
```

连接目标数据库并启用扩展。示例使用临时表，最后回滚。已有旧版请先[升级并重新绑定](docs/1.6/README.md#安装与升级)。

```sql
CREATE EXTENSION IF NOT EXISTS sensor_compress;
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

## 性能实测

在同一台服务器上测试 1,401 万行索力数据和 100 万行振动数据。全部归档后，1.6 比原生 PostgreSQL **节省 93.19% 空间**，比 MySQL **节省 92.69%**。

| 指标 | MySQL 8.0 | 原生 PG 18 | PG + 1.5 | PG + 1.6 |
| --- | ---: | ---: | ---: | ---: |
| 两张表及索引合计（MiB） | 2,360.00 | 2,530.16 | 171.80 | 172.40 |
| 索力全表计数和极值（ms） | 2,215.20 | 783.82 | 2.87 | 2.78 |
| 索力一小时明细，14 列（ms） | 1.52 | 0.74 | 8.67 | 2.98 |
| 索力单设备全年趋势（ms） | 238.44 | 237.08 | 551.58 | 558.95 |
| 振动五分钟明细，35 列（ms） | 5.59 | 3.21 | 18.11 | 10.89 |
| 每批写入 100 行，前台吞吐（行/秒） | 21,037 | 69,330 | 69,429 | 69,447 |

以上耗时和吞吐取单连接预热后 9 轮中位数。扩展组先写入、再分批归档。1.6 计入后续归档后为 **40,679 行/秒**，改为每个事务提交前同步压缩时为 **28,724 行/秒**。

整块统计可加速聚合。两张表的设备编号都是文本，未使用仅支持整数列的设备索引。单设备历史查询仍慢于原生 PG 和 MySQL。

[完整报告、16 项查询和分轮数据](docs/1.6/benchmarks/server/README.md) · [ClickBench 宽表与设备索引实验](docs/1.6/benchmarks/README.md)

## 使用限制

- [10 万行、105 列样本](docs/1.6/benchmarks/README.md)中，时间条件命中 4.715% 时，3 列和全列查询耗时分别为原生 PG 的 0.46 和 2.43 倍。全匹配时仍需还原所有请求值。
- 归档成功后，历史行从原表移出。原表的唯一约束、更新和删除仅覆盖剩余行。
- 仅支持独立普通表。分区表、继承表、启用行级安全的表、被外键引用的表，以及有活动删除触发器或删除规则的表均不支持。

## 参考

- [时序读数](docs/1.4/guide.md#时序读数) · [MQTT 与原始字节](docs/1.4/guide.md#mqtt-与原始字节) · [回归测试](sql/)
- [历史查询性能与适用范围](docs/1.4/benchmarks/README.md) · [可复现的测试流程](docs/1.4/testing.md)
- [开发、测试、性能分析、发版与分支清理](docs/1.4/release.md)
