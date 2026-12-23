# sensor_compress

PostgreSQL 无损压缩扩展，适合持续写入、很少修改历史记录的日志和事件表。应用照常用 `INSERT` 写入，近期明细和压缩后的历史数据都留在同一个数据库。

[快速开始](#快速开始) · [性能实测](#性能实测) · [下载安装包](https://github.com/LiukerSun/pg_sensor_compress/releases/latest) · [1.8.10 配置与升级](docs/1.8.10/README.md) · [历史文档](#历史文档)

## 工作原理

每张表绑定一个时间列。以事件表 `events` 为例，按 `recorded_at` 保留最近 7 天的明细，更早的行按小时分组。

**写入时不触发归档。** 调用 `compress_expired` 后，扩展在同一事务中将支持的列分别编码和压缩，逐块解压并逐值校验。校验失败时，整批回滚。

| 对象 | 用途 |
| --- | --- |
| `events` | 原表，继续写入并查询尚未归档的行 |
| `events_sc_blocks` | 存放压缩块、时间范围、行数和可选的数值列统计 |
| `events_all` | 只读视图，查询原表和全部历史行 |

加载模块后，查询可先筛选压缩块，读取过滤列，再还原命中行的其他字段。支持在读取时筛选[文本 `LIKE`、`NOT LIKE` 和 `<>`](docs/1.8.0/README.md#适用范围)。1.8.1 会先做开销较低的判断，后续过滤列只还原剩余候选行。1.8.3 还支持整数 `<>`、`IN` 和[部分 AND 条件下推](docs/1.8.3/README.md#行过滤)。设备分布稀疏时，可选用[整数或文本设备索引](docs/1.6.1/README.md#文本设备索引)跳过无关块。支持并行读取和可选的[会话缓存](docs/1.6.1/README.md#会话缓存)。

默认归档时预计算数值列统计，加快简单的 `COUNT`、`SUM`、`MIN`、`MAX` 和 `AVG`。1.7.0 可[按表改为查询时计算](docs/1.7.0/README.md#配置示例)。已有统计继续使用。1.8.2 可在读取器内[按块汇总整数](docs/1.8.2/README.md#执行路径)，带时间条件的简单聚合只传递所需列。1.8.3 对符合条件的 [`SUM(x + 常量)`](docs/1.8.3/README.md#同列求和) 共享同一列的总和与非空计数。

1.8.4 可在分组时[复用重复文本的正则替换结果](docs/1.8.4/README.md#分组文本)。可以分别限制归档扫描申请的工作进程数和单连接缓存，并查看向量、元组及峰值占用。1.8.5 支持[在缓存接近预算时减少低复用列的写入](docs/1.8.5/README.md#缓存准入)，也加快了无空值的定宽列读取。

1.8.6 支持[按秒设置普通表热窗口](docs/1.8.6/README.md#普通表的热窗口)，可查看最老过期数据。独立的[波形示例](examples/bridge_archive/README.md)支持按秒暂存、整包转存、跨冷热回放、外部调度和按项目预览到期历史。删除默认关闭。

1.8.7 增加[三种列压缩策略](docs/1.8.7/README.md#普通表压缩策略)，支持在分组时按前缀复用正则结果、批量还原文本和加快有序波形的单块写入。已有归档无需重新编码。

1.8.8 加快[单列整数投影、文本过滤、归档校验和分组均值](docs/1.8.8/README.md#执行路径)。默认归档仍逐列解压，按原始行顺序比较每个值。已有块和统计信息可继续使用。

1.8.9 支持[块内分组、精确去重和文本聚合](docs/1.8.9/README.md#执行路径)。先在每个压缩块内合并重复键，再由 PostgreSQL 跨块和热表完成最终聚合。遇到高基数或内存不足时自动转为逐行输出。

1.8.10 加快[按计数取前几名的整数分组](docs/1.8.10/README.md#适用范围)。对于符合条件的复合键，先统计完整冷热输入，再把入选分组的原始行交给 PostgreSQL 聚合。每个扫描节点的缓冲区默认最多 4 MiB，受 `work_mem` 限制。

## 快速开始

以下命令在仓库根目录执行，适用于已安装 PostgreSQL 18 的 Debian 系系统。也可以[用 Docker 试用](docs/1.4/guide.md#docker-试用)。

```sh
sudo apt-get install build-essential postgresql-server-dev-18 libzstd-dev
PG_CONFIG=/usr/lib/postgresql/18/bin/pg_config
make PG_CONFIG="$PG_CONFIG" with_llvm=no
sudo make PG_CONFIG="$PG_CONFIG" with_llvm=no install
```

连接目标数据库并启用扩展。示例使用临时表，最后回滚。已有旧版请先[查看升级步骤](docs/1.8.10/README.md#安装和升级)。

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

**1.8.10 本地实测** · PostgreSQL 18.7，Linux arm64，固定 ClickBench 单日样本 10 万行、105 列，`shared_buffers=128MB`，`work_mem=4MB`。关闭并行和解码缓存，每条查询预热一次后交错计时九轮。下表为 43 条查询各自中位数之和，同一行来自同一次测试。

| 统计策略 | 1.8.9 | 1.8.10 | 合计耗时降低 |
| --- | ---: | ---: | ---: |
| 默认预计算 | 298.011 ms | **259.111 ms** | 13.05% |
| 按需计算 | 336.284 ms | **299.792 ms** | 10.85% |

[独立四组对照](docs/1.8.10/benchmarks/README.md)中，原生 PG 为 1,386.956 ms，默认和按需分别为 **257.600 ms** 和 **261.866 ms**。含索引空间分别节省 **91.44%** 和 **91.52%**。Q33 读取全部 10 万行后只向原生聚合器传递 10 行，聚合写入临时页从 326 降至 0。报告包含 Q31、Q33、Q36 的并列核对和额外缓冲区占用。结果受数据分布及机器负载影响。

1.8.7 的[独立波形与生命周期实测](docs/1.8.7/benchmarks/lifecycle.md)覆盖 399 路 100 Hz 写入、区间回放、暂停补传和滚动清理。交替写入的每批中位数从 15.998 降至 8.446 ms，尾延迟在两次测试间波动。基准仅手动运行，PR 和发版流程验证安装包及数据正确性。

1.8.5 的会话缓存另在独立 Linux 环境完成连续两小时验证。四个连接共核对 72,020 次查询，保留量均在各自预算内。缓存仍默认关闭，启用前建议按实际并发和查询组合复测尾延迟。

[1.8.9 逐条耗时与块内分组](docs/1.8.9/benchmarks/README.md) · [1.8.8 逐条耗时与归档写入](docs/1.8.8/benchmarks/README.md) · [1.8.7 逐条耗时与压缩策略](docs/1.8.7/benchmarks/README.md) · [1.8.6 逐条耗时与两小时验证](docs/1.8.6/benchmarks/README.md) · [1.8.5 逐条耗时、缓存和并发写入](docs/1.8.5/benchmarks/README.md) · [1.8.4 逐条耗时、分组文本和资源占用](docs/1.8.4/benchmarks/README.md) · [1.8.3 逐条耗时、同列求和与整数过滤](docs/1.8.3/benchmarks/README.md) · [1.8.2 逐条耗时、聚合计数与内存](docs/1.8.2/benchmarks/README.md) · [1.8.1 逐条耗时、读取计数与统计策略](docs/1.8.1/benchmarks/README.md) · [1.8.0 逐条耗时、解码计数与统计策略](docs/1.8.0/benchmarks/README.md) · [1.7.0 查询、归档与内存实测](docs/1.7.0/benchmarks/README.md) · [1.6.1 实测](docs/1.6.1/benchmarks/README.md) · [历史业务测试](docs/1.6.1/history/business.md) · [历史服务器报告](docs/1.6.1/history/README.md)

## 使用限制

- 投影列越多、命中行越多，解码和还原开销越大。会话缓存默认关闭。
- 归档成功后，历史行从原表移出。原表的唯一约束、更新和删除仅覆盖剩余行。
- 仅支持独立普通表。分区表、继承表、启用行级安全的表、被外键引用的表，以及有活动删除触发器或删除规则的表均不支持。

## 历史文档

- [1.8.9 文档](docs/1.8.9/README.md)
- [1.8.8 文档](docs/1.8.8/README.md)
- [1.8.7 文档](docs/1.8.7/README.md)
- [1.8.6 文档](docs/1.8.6/README.md)
- [1.8.5 文档](docs/1.8.5/README.md)
- [1.8.4 文档](docs/1.8.4/README.md)
- [1.8.3 文档](docs/1.8.3/README.md)
- [1.8.2 文档](docs/1.8.2/README.md)
- [1.8.1 文档](docs/1.8.1/README.md)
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
