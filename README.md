# sensor_compress

PostgreSQL 无损压缩扩展，适合持续写入、很少修改历史记录的日志和事件表。应用照常用 `INSERT` 写入，近期明细和压缩后的历史数据都留在同一个数据库。

[快速开始](#快速开始) · [性能实测](#性能实测) · [下载安装包](https://github.com/LiukerSun/pg_sensor_compress/releases/latest) · [1.8.1 配置与升级](docs/1.8.1/README.md) · [历史文档](#历史文档)

## 工作原理

每张表绑定一个时间列。以事件表 `events` 为例，按 `recorded_at` 保留最近 7 天的明细，更早的行按小时分组。

**写入时不触发归档。** 调用 `compress_expired` 后，扩展在同一事务中将支持的列分别编码和压缩，逐块解压并逐值校验。校验失败时，整批回滚。

| 对象 | 用途 |
| --- | --- |
| `events` | 原表，继续写入并查询尚未归档的行 |
| `events_sc_blocks` | 存放压缩块、时间范围、行数和可选的数值列统计 |
| `events_all` | 只读视图，查询原表和全部历史行 |

加载模块后，查询可先筛选压缩块，读取过滤列，再还原命中行的其他字段。支持在读取时筛选[文本 `LIKE`、`NOT LIKE` 和 `<>`](docs/1.8.0/README.md#适用范围)。1.8.1 会先做开销较低的判断，后续过滤列只还原剩余候选行。设备分布稀疏时，可选用[整数或文本设备索引](docs/1.6.1/README.md#文本设备索引)跳过无关块。支持并行读取和可选的[会话缓存](docs/1.6.1/README.md#会话缓存)。

默认归档时预计算数值列统计，加快简单的 `COUNT`、`SUM`、`MIN`、`MAX` 和 `AVG`。1.7.0 可[按表改为查询时计算](docs/1.7.0/README.md#配置示例)。已有统计继续使用，缺统计的列式块和时间窗口边界块按块聚合。

## 快速开始

以下命令在仓库根目录执行，适用于已安装 PostgreSQL 18 的 Debian 系系统。也可以[用 Docker 试用](docs/1.4/guide.md#docker-试用)。

```sh
sudo apt-get install build-essential postgresql-server-dev-18 libzstd-dev
PG_CONFIG=/usr/lib/postgresql/18/bin/pg_config
make PG_CONFIG="$PG_CONFIG" with_llvm=no
sudo make PG_CONFIG="$PG_CONFIG" with_llvm=no install
```

连接目标数据库并启用扩展。示例使用临时表，最后回滚。已有旧版请先[查看升级步骤](docs/1.8.1/README.md#安装和升级)。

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

当前只运行 [ClickBench](benchmarks/clickbench/README.md#github-actions-手动运行) 性能基准。PR 和发版流程会构建安装包并验证数据正确性。基准可在本机或 GitHub 托管运行器上手动执行，无需业务服务器。

**1.8.1 本地实测** · PostgreSQL 18.7，Linux arm64，ClickBench 单日样本 10 万行、105 列。关闭并行和解码缓存，每条查询预热一次后交错计时九轮。默认预计算的 43 条查询中位耗时之和比同轮 1.8.0 降低 **29.82%**，相对原生表节省 **91.44%** 空间。

| 同轮对照 | 占用空间 | 43 条合计 | Q23 多条件过滤 | 六条分组及去重合计 |
| --- | ---: | ---: | ---: | ---: |
| 原生 PostgreSQL | 78.92 MiB | 1432.157 ms | 43.064 ms | 175.802 ms |
| 1.8.0 | 6.76 MiB | 1304.388 ms | 74.148 ms | 280.056 ms |
| 1.8.1 | 6.76 MiB | 915.426 ms | 22.018 ms | 168.295 ms |

Q23 有 52 行通过读取器筛选。1.8.1 将标题还原量从 10 万个降至 13,005 个，URL 从 95,267 个降至 52 个。Q6、Q17～Q19、Q34～Q35 六条查询合计比 1.8.0 降低 39.91%。本轮仍有 4 条查询慢于原生 PG。

[1.8.1 逐条耗时、读取计数与统计策略](docs/1.8.1/benchmarks/README.md) · [1.8.0 逐条耗时、解码计数与统计策略](docs/1.8.0/benchmarks/README.md) · [1.7.0 查询、归档与内存实测](docs/1.7.0/benchmarks/README.md) · [1.6.1 实测](docs/1.6.1/benchmarks/README.md) · [历史业务测试](docs/1.6.1/history/business.md) · [历史服务器报告](docs/1.6.1/history/README.md)

## 使用限制

- 投影列越多、命中行越多，解码和还原开销越大。会话缓存默认关闭。
- 归档成功后，历史行从原表移出。原表的唯一约束、更新和删除仅覆盖剩余行。
- 仅支持独立普通表。分区表、继承表、启用行级安全的表、被外键引用的表，以及有活动删除触发器或删除规则的表均不支持。

## 历史文档

- [1.8.0 文档](docs/1.8.0/README.md)
- [1.7.0 文档](docs/1.7.0/README.md)
- [1.6.1 文档](docs/1.6.1/README.md)
- [1.6 文档](docs/1.6/README.md)
- [1.5 文档](docs/1.5/README.md)
- [1.4 文档](docs/1.4/README.md)

## 参考

- [时序读数](docs/1.4/guide.md#时序读数) · [MQTT 与原始字节](docs/1.4/guide.md#mqtt-与原始字节) · [回归测试](sql/)
- [历史查询性能与适用范围](docs/1.4/benchmarks/README.md) · [可复现的测试流程](docs/1.4/testing.md)
- [开发、测试、性能分析、发版与分支清理](docs/1.4/release.md)
