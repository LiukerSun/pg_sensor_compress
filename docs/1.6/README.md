# 1.6 · 延迟物化和设备索引

[服务器实测](benchmarks/server/README.md) · [宽表和设备索引实验](benchmarks/README.md) · [1.5 列式格式和缓存](../1.5/README.md) · [归档限制](../../README.md#使用限制)

普通表继续用 `INSERT`。归档仍由调度器分批调用。查询 `events_all` 同时读取原表和历史块。1.6 沿用 SCC1 列式格式，在读取历史块时先判断哪些行满足条件。设备索引按表选择开启。

## 安装与升级

目标环境为 PostgreSQL 18 和 UTF8 数据库。先备份并在测试实例演练恢复。Debian 13 amd64 可从 [GitHub Releases](https://github.com/LiukerSun/pg_sensor_compress/releases) 下载 1.6 系列的 `.deb` 安装包和 `SHA256SUMS`。包版本末位为构建序号，数据库内的扩展版本为 `1.6`。

如需从源码构建，在解压后的源码目录执行以下命令。

```sh
sudo apt-get install build-essential postgresql-server-dev-18 libzstd-dev
PG_CONFIG=/usr/lib/postgresql/18/bin/pg_config
make PG_CONFIG="$PG_CONFIG" with_llvm=no
sudo make PG_CONFIG="$PG_CONFIG" with_llvm=no install
```

替换共享库时先停止使用旧库的进程，安装后重建连接或重启实例。用新会话在每个目标数据库执行适用的一条命令。

```sql
-- 新数据库
CREATE EXTENSION sensor_compress VERSION '1.6';

-- 已有 1.4 或 1.5 的数据库只执行这一条
ALTER EXTENSION sensor_compress UPDATE TO '1.6';
```

给**每个查询连接**加载规划器钩子。连接池可在连接初始化时由管理员配置加载，并回收旧连接。未提前加载时，首次查询可能走完整解码路径。

```sql
LOAD 'sensor_compress';
SELECT extversion FROM pg_extension WHERE extname='sensor_compress';
```

以表所有者身份操作。新表可以直接使用下例。已有表跳过建表，先查 `events_sc_config`，用原有时间列、保留天数、跨度和单位重新调用 `configure_archive`。升级扩展本身会保留旧视图。整数时间列仍需第五个参数 `'s'`、`'ms'`、`'us'` 或 `'ns'`。

```sql
CREATE TABLE public.events (
    recorded_at timestamptz, device bigint, reading double precision, note text
);
CALL sensor_compress.configure_archive('public.events','recorded_at',7,86400);
SELECT time_column,hot_days,block_seconds,time_unit,columnar,device_column,group_by_device
FROM public.events_sc_config;
```

重新绑定只改变后续查询和归档设置。已有 SCC1 块可直接按行过滤。旧 SCB1 块仍完整解码，支持列式的表可按 [1.5 说明](../1.5/README.md)分批重打包。仅在 `columnar=true` 的表上绑定设备。

## 查询时延迟还原

```sql
INSERT INTO public.events VALUES
    ('2020-01-01 00:10+00',6,20.5,'a'),
    ('2020-01-01 01:10+00',8,19.5,'b'),
    (now(),6,21.5,'live');
SELECT sensor_compress.compress_expired('public.events',10000);

SET max_parallel_workers_per_gather=0;  -- 本会话核对计数器时使用
SELECT sensor_compress.archive_metrics(true);
SELECT * FROM public.events_all
WHERE recorded_at >= TIMESTAMPTZ '2020-01-01 00:00+00'
  AND recorded_at <  TIMESTAMPTZ '2020-01-01 01:00+00';
SELECT sensor_compress.archive_metrics(true);
RESET max_parallel_workers_per_gather;
```

上述例子在空表中归档两行，过滤时间列后只为一行还原另外三列。原始条件仍由 PostgreSQL 复核。

- 首版处理单个归档视图的直接列比较，支持 `< <= = >= >`、`IS NULL`、`IS NOT NULL` 和最多 16 个条件的 `AND`。比较值可用常量或外部参数。整数支持 int2、int4、int8 互比，date、timestamp、timestamptz 分别要求同类型。可空性测试适用于支持的标量列。
- 遇到 OR、NOT、函数、易变条件、跨时间类型转换、整行引用或无法确定列依赖时，行级过滤回退。原有安全的块预筛选和列裁剪仍可单独生效。聚合捷径优先。带行级安全策略的查询不会进入新路径。
- `filter_input_rows`、`filter_output_rows` 统计进入过滤和通过过滤的历史行。热行、旧格式及聚合占位行另计。`empty_blocks` 为行级过滤后完全无匹配的块。`skipped_columns` 统计因此跳过的列流。`columns` 区分请求、解压和非空值还原。计数器只覆盖当前后端。
- 部分命中仍要读取并解压所需列的完整压缩流。仅还原命中位置的值。缓存默认关闭，已缓存的完整列可按行号取值，部分向量不会进入缓存。

## 可选设备索引

```sql
CALL sensor_compress.configure_device_index('public.events','device',false);
SELECT sensor_compress.backfill_device_index('public.events',100);
SELECT count(*) AS unknown_blocks FROM public.events_sc_blocks WHERE device_ids IS NULL;
ANALYZE public.events_sc_blocks;
EXPLAIN (ANALYZE, BUFFERS) SELECT recorded_at,reading FROM public.events_all
WHERE device=6 ORDER BY recorded_at;
```

1. 只能绑定一个独立于时间列的 smallint、integer 或 bigint 列。首次调用修改块表、创建 GIN 索引和未知块的部分索引，并更新视图。DDL 会取得表锁，建议在维护窗口执行。禁止切换到另一列，以免误用旧设备集合。
2. 新块保存去重、升序的非 NULL 设备号。空数组表示整块设备号均为 NULL。`device_ids IS NULL` 表示信息未知，查询保留该块。设备等值及最多 256 项的简单 `IN` 列表可先筛块。`IN` 的行级判断仍由 PostgreSQL 完成。是否走 GIN 由规划器决定。
3. 调度器重复调用 `backfill_device_index`，每次处理 1 到 10,000 块，默认 100 块。该操作完整解码旧块，写入元数据和索引。每次独立提交。并发时会跳过已锁定的块，返回 0 后仍需核对未知块数量。不要手改块表或索引元数据。
4. 设备密集混排时，目标设备可能出现在所有块中。可在测试库试用下例。分组仅影响以后归档的批次。同一设备、同一时间段仍可因迟到数据、批次或大小限制产生多个块。大量小块会增加空间、归档和跨设备查询开销。

```sql
-- 只在业务测试表演练。下例将新块时间跨度调为 30 天，并按设备分组。
CALL sensor_compress.configure_archive('public.events','recorded_at',7,2592000);
CALL sensor_compress.configure_device_index('public.events','device',true);
-- 恢复按时间混排，保留设备集合及索引。
CALL sensor_compress.configure_device_index('public.events','device',false);
```

## 停用和回退

```sql
SET sensor_compress.enable_archive_late_materialization=off;
SET sensor_compress.enable_archive_device_index=off;
DISCARD PLANS;
```

两个开关默认开启，分别影响新计划的行过滤和设备筛块。用 `RESET` 并重新规划可恢复。关闭设备筛块仍会维护已绑定表的集合与索引。以上分组示例若要恢复一天跨度，还需再次调用 `configure_archive`。本版未提供删除设备绑定或原地降级脚本。退回 1.5 需恢复升级前备份，并核对升级后新增数据。
