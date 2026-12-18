# sensor_compress 1.4 安装、配置与启用手册

本分支为 1.4 开发版。正式部署请核对发布包中的版本和对应手册。已有 1.3 归档需按[统计启用与回填](archive-stats.md)更新绑定。应用使用 `*_all` 查询时，预加载模块才能保证第一条聚合就有机会优化。

本手册供 AI 助手和数据库管理员使用，适用于 PostgreSQL 普通关系表。已验证的环境为 PostgreSQL 18.7。业务照常向原表执行 `INSERT`，按指定时间列把过期的完整行压缩到同库同模式的归档表。读取完整历史时改查只读视图。

**只想验证功能时，做到第 4 步即可。** 第 5 步起涉及业务表。配置本身不搬数据，调用 `compress_expired` 并提交事务才会把过期行移出原表。扩展没有自动归档开关，也不需要在 `shared_preload_libraries` 中添加模块。

| 需要完成的目标 | 操作 | 验收证据 |
| --- | --- | --- |
| 安装服务器文件 | [第 2 步](#2-安装服务器文件) | `pg_available_extension_versions` 包含 1.4 |
| 在一个数据库启用 | [第 3 步](#3-启用或升级扩展) | `pg_extension.extversion` 为 1.4，两个入口都存在 |
| 验证能压缩和还原 | [第 4 步](#4-用临时表验收) | 归档 2 行，原表剩 2 行，统一视图仍有 4 行 |
| 为一张表配置策略 | [第 5 步](#5-检查目标表)和[第 6 步](#6-绑定时间列) | `*_sc_config` 中的列名、单位、时区、天数和跨度符合要求 |
| 执行一次归档 | [第 7 步](#7-执行一批归档) | 记录本批返回值、提交结果与归档块信息 |
| 开启定时归档 | [第 8 步](#8-启用和暂停定时任务) | 调度器中只有一个对应任务，运行日志可查 |

## 1. 先确认目标

把本手册和填好的任务单一起交给 AI。下列值仅为示例，按实际目标替换。操作范围可多选，没有授权执行的部分只输出方案。不要把密码、令牌或连接串中的密钥放进任务单、命令历史或报告。

```text
请按 sensor_compress 1.4 手册操作，先只读检查，再按授权范围执行。
目标环境 = 测试 / 生产
操作范围 = 只检查 / 安装并启用 / 绑定策略 / 归档一批 / 开启定时任务
连接 = 已配置的服务名，或主机、端口、数据库名和角色名
安装方式 = 已有服务器 / Docker 临时试用 / 已配好的 Windows 开发环境
目标表 = public.events
过期判断列 = recorded_at
列类型和整数单位 = timestamptz，单位留空
业务时区 = Asia/Shanghai
保留天数 = 7
区块跨度秒数 = 3600
单批上限 = 10000
调度 = 不启用，或每 5 分钟执行一批
备份 = 已有备份的位置、时间和恢复验证结果
验收 = 分别报告已安装、已启用、已配置、已归档、已调度的实际状态
```

只做安装和临时验收时，业务表和调度参数可留空。配置业务表时，从已有部署配置中确认连接，缺少目标库、绑定列、整数单位或保留天数时不要猜测。执行真实归档前，确认应用能从 `*_all` 读取历史，且不再依赖原表约束检查历史行。历史记录仍需经常更新或必须保持跨冷热数据唯一性的表不适合此方案。

### 连接和只读检查

以下示例使用 `psql`。以反斜杠开头的命令由 `psql` 解释。在数据库 GUI 或驱动中使用纯 SQL 时，直接传入对应参数。可参考 [psql 命令说明](https://www.postgresql.org/docs/18/app-psql.html)。示例连接值仅作演示。

```sh
psql -X -w -v ON_ERROR_STOP=1 -h db.example.org -p 5432 -U db_admin -d app_db
```

`-w` 禁止交互式询问密码。使用已配置的身份验证或 [PostgreSQL 密码文件](https://www.postgresql.org/docs/18/libpq-pgpass.html)。Unix 文件权限设为 `0600`。需要在终端手动输入密码时去掉 `-w`。

```sql
SELECT current_database() AS db, current_user AS role_name,
       inet_server_addr() AS server_ip, inet_server_port() AS port,
       current_setting('server_version') AS pg_version,
       current_setting('TimeZone') AS session_zone,
       pg_is_in_recovery() AS standby,
       current_setting('transaction_read_only') AS read_only;

SELECT name, version, installed
FROM pg_available_extension_versions
WHERE name = 'sensor_compress' ORDER BY version;

SELECT extversion FROM pg_extension WHERE extname = 'sensor_compress';
```

- 核对库名和实例。通过本地 Unix 套接字连接时 IP 和端口可以为空。备库或只读会话仅做检查。
- 服务器能看到 1.4 且当前库已启用 1.4 时，跳到第 3 步的接口检查。服务器能看到 1.4 但当前库尚未启用时，跳到第 3 步选择安装或升级。
- 需要升级或首次移动业务数据时，先确认可恢复的备份。[备份命令](https://www.postgresql.org/docs/18/app-pgdump.html)使用已有的 [libpq 服务配置](https://www.postgresql.org/docs/18/libpq-pgservice.html)，将 `app_admin` 替换为目标服务名，在有权限且空间足够的安全目录执行。

```sh
umask 077
backup="sensor-before-$(date +%Y%m%d-%H%M%S).dump"
PGSERVICE=app_admin pg_dump -w -Fc -f "$backup" && pg_restore --list "$backup"
```

[列出备份目录](https://www.postgresql.org/docs/18/app-pgrestore.html)只能确认目录可读。恢复演练应在隔离环境安装匹配的扩展文件，并验证原表、归档表、配置视图、行类型和统一视图。不要把归档表单独留在备份之外。

## 2. 安装服务器文件

选择符合环境的一条路径。若只能连接托管数据库，先确认服务商允许安装自定义 C 扩展。在客户端安装文件不会改变远程服务器。

### 获取 1.4 源码

准备好 Git 后，用下列命令在新目录中检出含有 1.4 的分支。已有仓库可直接核对版本和提交，保留未提交的工作。用于正式部署时，记录经过审核的提交号。

```sh
git clone --branch feat/archive-stats-1.4 --single-branch \
  https://github.com/LiukerSun/pg_sensor_compress.git
cd pg_sensor_compress
git rev-parse HEAD
grep '^default_version' sensor_compress.control
ls sensor_compress--1.3--1.4.sql
```

确认 `default_version = '1.4'` 并且升级脚本存在。仓库名是 `pg_sensor_compress`，扩展名、安装文件前缀和 SQL 模式名都是 `sensor_compress`。

### A. Debian 系服务器编译安装

在实际运行 PostgreSQL 的主机上操作。以下示例假设已安装 PostgreSQL 18，软件源能提供匹配的开发包。需要 C 编译器、GNU Make、PGXS 和 Zstandard 开发库。多版本共存时使用目标实例对应的 [pg_config](https://www.postgresql.org/docs/18/extend-pgxs.html)。

```sh
sudo apt-get update
sudo apt-get install build-essential postgresql-server-dev-18 libzstd-dev
PG_CONFIG=/usr/lib/postgresql/18/bin/pg_config
"$PG_CONFIG" --version
"$PG_CONFIG" --pgxs
"$PG_CONFIG" --pkglibdir
"$PG_CONFIG" --sharedir
```

比较 `pg_config --version` 和第 1 步查到的服务器主版本。确认 PGXS 文件可读，再在仓库根目录执行。

```sh
test -r "$("$PG_CONFIG" --pgxs)" &&
make PG_CONFIG="$PG_CONFIG" with_llvm=no &&
sudo make PG_CONFIG="$PG_CONFIG" with_llvm=no install
```

命令成功后重新连接目标库，复查版本清单。部署有多台数据库服务器时，在可能承担读写或恢复任务的节点上准备匹配的扩展文件。

### B. Docker 临时试用

需要 Docker 和 OpenSSL。在含有 `Dockerfile` 的完整仓库根目录执行。容器使用独立数据目录，不对外开放端口。以下命令仅适合临时试用。

```sh
docker build -t sensor-compress:1.4 .
POSTGRES_PASSWORD="$(openssl rand -hex 24)" docker run -d --rm \
  --name sc-demo --network none -e POSTGRES_PASSWORD sensor-compress:1.4
docker exec sc-demo pg_isready -h 127.0.0.1 -U postgres -d postgres
```

等 `pg_isready` 返回 `accepting connections` 后执行下面的连接命令，然后完成第 3、4 步。如果容器仍在初始化，检查 `docker logs sc-demo`。

```sh
docker exec -it sc-demo psql -X -v ON_ERROR_STOP=1 -U postgres -d postgres
```

完成试用后用 `\q` 退出。确认无需保留演示数据后再运行 `docker stop sc-demo`。由于使用了 `--rm`，停止后容器及其临时数据会被清除。

### C. 已配置的 Windows 开发环境

仅在已有配套 `dev.cmd` 的开发目录使用。该启动器随本地开发环境提供，普通 Git 克隆不包含它。先用 `status` 核对本地实例。服务停止时，用 `start` 启动它。如果已是 1.4，直接进入 `psql` 即可。

```powershell
.\dev.cmd status
.\dev.cmd start
.\dev.cmd psql
```

仅需重建时运行 `.\dev.cmd install`。`.\dev.cmd test` 在独立测试库运行六组回归测试。两者都会安装扩展文件。若 Windows 锁住 DLL，关闭已加载它的开发会话后重试。`dev.cmd` 指向配套开发库，请勿用它代替正式实例的连接配置。

## 3. 启用或升级扩展

[CREATE EXTENSION](https://www.postgresql.org/docs/18/sql-createextension.html) 只作用于当前数据库。使用有安装权限的数据库管理员账号，通常需要超级用户。先根据第 1 步的结果选择分支，不要逐个执行仓库中的版本 SQL 文件。

**当前库没有扩展**，且版本清单有 1.4 时，执行一次。

```sql
CREATE EXTENSION IF NOT EXISTS sensor_compress VERSION '1.4';
```

**当前库已有 1.0 至 1.3**，先确认备份和升级路径。跨版本更新时，重新连接已加载旧库文件的会话。

```sql
SELECT source, target, path
FROM pg_extension_update_paths('sensor_compress')
WHERE source = (SELECT extversion FROM pg_extension WHERE extname = 'sensor_compress')
  AND target = '1.4';
```

返回非空路径且本次包含升级时，执行 [ALTER EXTENSION](https://www.postgresql.org/docs/18/sql-alterextension.html)。已是 1.4 时跳过。发现更高版本时不要降级。

```sql
ALTER EXTENSION sensor_compress UPDATE TO '1.4';
```

**最后检查两个接口是否存在。** 预期返回一行，版本为 `1.4`，两项检查均为 `true`。只执行 `CREATE EXTENSION IF NOT EXISTS` 不会升级旧版本。

```sql
SELECT extversion,
       to_regprocedure('sensor_compress.configure_archive(regclass,text,integer,integer,text)')
           IS NOT NULL AS can_configure,
       to_regprocedure('sensor_compress.compress_expired(regclass,integer)')
           IS NOT NULL AS can_archive
FROM pg_extension WHERE extname = 'sensor_compress';
```

如需透明加速聚合，按[新连接启用](archive-stats.md#新连接启用)配置会话预加载并验证执行计划。升级 SQL 扩展不会自动改写已有业务视图。

## 4. 用临时表验收

在已启用 1.4 的测试库中一次运行整段。只访问新建的临时表，结束时回滚。四条记录的写入时间相同，是否过期完全由 `recorded_at` 决定。

```sql
BEGIN;
CREATE TEMP TABLE sc_demo (
    id integer PRIMARY KEY,
    recorded_at timestamptz,
    received_at timestamptz DEFAULT now(),
    detail jsonb
);
CALL sensor_compress.configure_archive(
    'pg_temp.sc_demo', 'recorded_at', hot_days => 7, block_seconds => 3600
);
INSERT INTO pg_temp.sc_demo (id, recorded_at, detail) VALUES
    (1, '2000-01-01 00:10:00+00', '{"value":1}'),
    (2, '2000-01-01 00:20:00+00', '{"value":2}'),
    (3, now(), '{"value":3}'),
    (4, NULL, '{"value":4}');

SELECT sensor_compress.compress_expired('pg_temp.sc_demo', 100) AS first_batch;
SELECT sensor_compress.compress_expired('pg_temp.sc_demo', 100) AS retry;
SELECT count(*) AS hot_rows FROM pg_temp.sc_demo;
SELECT count(*) AS blocks, sum(row_count) AS archived_rows
FROM pg_temp.sc_demo_sc_blocks;
SELECT id, detail FROM pg_temp.sc_demo_all ORDER BY id;
ROLLBACK;
```

预期 `first_batch = 2`、`retry = 0`、`hot_rows = 2`、`blocks = 1`、`archived_rows = 2`。视图返回 ID 1、2、3、4 及各自的原值。失败时记录第一条错误和 SQLSTATE，仍在事务中的会话先执行 `ROLLBACK`。

## 5. 检查目标表

以下示例假设目标是 `public.events`，时间列是 `recorded_at`。在同一 `psql` 会话中先设置变量。换库、换角色重新连接或改参数后，重新执行本节变量块。这里只设置客户端变量，不会修改业务表。

```sql
\set ON_ERROR_STOP on
\set sc_schema public
\set sc_table events
\set sc_column recorded_at
\set sc_zone Asia/Shanghai
\set sc_unit ''
\set sc_days 7
\set sc_seconds 3600
\set sc_batch 10000

SELECT format('%I.%I', :'sc_schema', :'sc_table') AS sc_src,
       :'sc_table' || '_sc_config' AS sc_config,
       :'sc_table' || '_sc_blocks' AS sc_blocks,
       :'sc_table' || '_sc_row' AS sc_row,
       :'sc_table' || '_all' AS sc_all
\gset
```

对大小写敏感的名称保留原始拼写，例如 `\set sc_table 'Event Log'`。变量值不带 SQL 双引号。下面用 `:'变量名'` 传值、`:"变量名"` 引用标识符。不要把外部字符串直接拼进 SQL。

### 5.1 检查列、表类型和权限

```sql
SELECT c.oid::regclass AS source_table,
       pg_get_userbyid(c.relowner) AS owner_name,
       pg_has_role(c.relowner, 'USAGE') AS acts_as_owner,
       has_schema_privilege(c.relnamespace, 'CREATE') AS can_create,
       has_schema_privilege('sensor_compress', 'USAGE') AS can_use_extension,
       format_type(a.atttypid, a.atttypmod) AS time_type,
       c.relkind = 'r' AS ordinary_table,
       c.relrowsecurity AS rls_enabled,
       octet_length(c.relname::text || '_sc_blocks') >
           current_setting('max_identifier_length')::int AS name_too_long,
       EXISTS (SELECT FROM pg_inherits WHERE inhrelid=c.oid OR inhparent=c.oid)
           AS partition_or_inheritance,
       EXISTS (SELECT FROM pg_constraint WHERE contype='f' AND confrelid=c.oid)
           AS referenced_by_fk,
       EXISTS (SELECT FROM pg_trigger WHERE tgrelid=c.oid AND NOT tgisinternal
               AND (tgtype & 8) <> 0 AND tgenabled <> 'D') AS delete_trigger,
       EXISTS (SELECT FROM pg_rewrite WHERE ev_class=c.oid AND ev_type='4')
           AS delete_rule
FROM pg_class AS c
LEFT JOIN pg_attribute AS a
  ON a.attrelid=c.oid AND a.attnum>0 AND NOT a.attisdropped
 AND a.attname::text=:'sc_column'
WHERE c.oid=to_regclass(:'sc_src');
```

判断结果时按下面的顺序处理。

1. 无结果表示找不到表。`time_type` 为空表示指定列不存在。核对库、模式和大小写，禁止自动换成另一列。
2. 首次配置由表所有者执行。确认 `acts_as_owner`、`can_create`、`can_use_extension`、`ordinary_table` 为真。若还缺模式访问权限，由管理员按需授予。
3. `rls_enabled`、`name_too_long`、`partition_or_inheritance`、`referenced_by_fk`、`delete_trigger`、`delete_rule` 任一为真，停止配置并报告具体原因。不要为绕过检查而移除外键、禁用触发器或关闭行级安全。
4. 确认该表适合归档。归档后原表的唯一约束、`UPDATE` 和 `DELETE` 只覆盖原表剩余行。设计上需要全历史唯一性时，应由业务另行保证。

### 5.2 检查同名对象和已有配置

```sql
SELECT to_regclass(format('%I.%I', :'sc_schema', :'sc_config')) AS config_view,
       to_regclass(format('%I.%I', :'sc_schema', :'sc_blocks')) AS blocks_table,
       to_regtype(format('%I.%I', :'sc_schema', :'sc_row')) AS archived_type,
       to_regclass(format('%I.%I', :'sc_schema', :'sc_all')) AS all_rows_view;
```

| 返回值 | 下一步 |
| --- | --- |
| 四项全空 | 可以首次配置 |
| 四项齐全 | 先读第 6 步的配置视图，核对原表、时间列和单位。配置一致且已启用块统计时可跳过绑定 |
| 部分存在，或对象用途不明 | 先查同名冲突、重命名或恢复不完整的问题，保留现有对象 |

### 5.3 选择参数

| 参数 | 取值和含义 |
| --- | --- |
| `time_column` | 必填。每张表绑定一个已有列。写入时间、接收时间或业务发生时间由用户选择 |
| `hot_days` | 必填，0 到 100000 的整数。7 表示保留最近 7 天。**0 会使已经过去的时间都符合归档条件，不能用来暂停任务** |
| `block_seconds` | 正整数，默认 3600。300 为 5 分钟，3600 为 1 小时，86400 为 1 天 |
| `time_unit` | 仅整数时间列使用。必填 `s`、`ms`、`us` 或 `ns`，分别表示 Unix 秒、毫秒、微秒或纳秒 |
| `batch_size` | 每次执行归档的行数上限，1 到 100000，默认 10000。这个值由每次调用给出，不保存在表配置里 |

- `timestamptz` 按绝对时间比较。`timestamp` 用首次绑定时的会话时区解释截止时刻。两者的截止时刻均从语句开始时间向前推 `N × 24` 小时。
- `date` 使用首次配置时区的当地日期减 N 天。日期列只有天级精度，小时窗口不能补出缺失的时分秒。
- `integer` 和 `bigint` 先核实数据生产端的单位。例如毫秒列使用 `\set sc_unit ms`。日期和时间类型保持 `\set sc_unit ''`。不要只按位数猜测单位。
- 只有严格早于截止点的行才会移动。边界本身、未来时间、`NULL` 和正负无穷时间保留在原表。迟到数据在下一批检查。
- 窗口以 Unix 纪元对齐，左闭右开。无时区日期和时间按本地钟面分窗。相同窗口可能因批次或大小限制产生多个块。定时任务的执行频率与区块跨度独立。
- 建议检查时间列是否有可用的 B 树索引。大表建索引是单独的变更，估算磁盘空间和执行时间后再决定。

## 6. 绑定时间列

调用者必须拥有表或具备表所有者的权限。以下操作创建或更新配置，不归档数据。首次绑定前核实 `sc_zone`。重复配置可调整天数和跨度，不能直接换列、换整数单位或修改原绑定时区。

```sql
BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL TIME ZONE :'sc_zone';
CALL sensor_compress.configure_archive(
    :'sc_src'::regclass, :'sc_column',
    hot_days => :'sc_days'::integer,
    block_seconds => :'sc_seconds'::integer,
    time_unit => NULLIF(:'sc_unit', '')
);
COMMIT;
```

读取实际配置，记录结果。

```sql
SELECT source_table, time_column, time_unit, time_zone, hot_days,
       block_seconds, blocks_table, all_rows
FROM :"sc_schema".:"sc_config";
```

对于示例中的 `public.events`，应当看到 `recorded_at`、7、3600。输出的对象名可能因 `search_path` 省略模式前缀。用 `source_table = :'sc_src'::regclass` 可以按对象标识核对。

| 同模式对象 | 用途 |
| --- | --- |
| `events` | 按原方式写入和查询尚未归档的数据 |
| `events_sc_config` | 查看绑定的列、时区、保留天数和跨度 |
| `events_sc_blocks` | 存储压缩块、时间范围和行数 |
| `events_sc_row` | 固定归档时的列名与类型，供解码使用 |
| `events_all` | 只读视图，用 `UNION ALL` 合并原表和解压后的历史行，保留重复记录 |

**应用继续向原表写入。** 原表可能还有等待归档的旧行，查询最近 N 天时仍要加时间条件。需要完整历史的读取路径改查 `events_all`。视图可能解码多个块，不要假定大范围查询一定更快。`append`、`compress_into` 和 `ingest` 是其他接口，普通表按时间归档不需要它们。

归档视图依赖绑定时的列名和类型。计划增加、删除、重命名列或修改类型前，先暂停任务，在副本上验证结构迁移和历史解码。

### 不使用 psql 时的等价配置

在数据库客户端或驱动中，完成第 5 步检查后可用下面的纯 SQL 代替本节的变量版。两种写法选一种。例中 `recorded_at` 是 `timestamptz` 列。

```sql
BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL TIME ZONE 'Asia/Shanghai';
CALL sensor_compress.configure_archive(
    'public.events', 'recorded_at', hot_days => 7, block_seconds => 3600
);
COMMIT;
SELECT time_column, time_unit, time_zone, hot_days, block_seconds
FROM public.events_sc_config;
```

如果目标表使用 `bigint` 列 `created_ms` 记录 Unix 毫秒，将上述调用的列名改为 `'created_ms'`，并在最后一个参数后追加 `, time_unit => 'ms'`。仅在首次绑定该列或检查已有绑定一致后执行。

### 可选的独立调度角色

若已有调度角色，由具备授权权限的管理员按需执行。以下示例假设角色 `archive_job` 已存在，且函数仍使用默认执行权限。若已收紧函数执行权限，核对调用入口以及内部函数的 `EXECUTE`。应用写入角色不需要获得归档权限。

```sql
\set sc_job archive_job
GRANT USAGE ON SCHEMA :"sc_schema", sensor_compress TO :"sc_job";
GRANT SELECT, DELETE, UPDATE (:"sc_column")
    ON :"sc_schema".:"sc_table" TO :"sc_job";
GRANT SELECT ON :"sc_schema".:"sc_config" TO :"sc_job";
GRANT INSERT, SELECT (row_count)
    ON :"sc_schema".:"sc_blocks" TO :"sc_job";
```

[行锁](https://www.postgresql.org/docs/18/sql-select.html)要求至少一列具有 `UPDATE` 权限。上面的角色还能删除原表数据，应专用于受控任务。只读业务角色按需获得业务模式及扩展模式的 `USAGE` 和统一视图的 `SELECT`。

## 7. 执行一批归档

用实际调度角色连接目标库，先核对数据库身份和配置。以下示例使用 `psql` 变量，换会话后须重新加载第 5 步变量。若业务表已有其他归档任务，先检查是否重复执行。

### 7.1 小批试跑并回滚

仅在允许试跑业务表时执行。试跑会锁定和处理真实行，可能产生 WAL 并消耗序列号。若只获准只读检查，停在配置查询即可。

```sql
BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';
SELECT sensor_compress.compress_expired(:'sc_src'::regclass, 100) AS would_move;
ROLLBACK;
```

预期返回 0 到 100。0 可能表示没有过期行，或其他事务已锁定候选行。不能据此认定调度已经开启。

### 7.2 提交一批

**执行并提交后，过期行会从原表移到压缩表。** 每批在事务内选取最早的候选行，跳过其他事务锁定的行，压缩完整行并解压校验，失败则整批回滚。只有本次授权包含实际归档时才执行。

```sql
BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '5min';
SELECT sensor_compress.compress_expired(
    :'sc_src'::regclass, batch_size => :'sc_batch'::integer
) AS moved_rows;
COMMIT;
```

确认客户端退出成功、事务提交成功，再记录本批行数。大批积压分多次处理，每批单独提交。连接中断导致提交结果未知时先查实际状态，避免手工补删数据。

### 7.3 核对结果

以下查询由有归档表读取权限的账户执行。监控时先看块元数据，避免把完整历史都解压一遍。

```sql
SELECT block_id, block_seconds, first_time, last_time, row_count,
       octet_length(payload) AS compressed_bytes
FROM :"sc_schema".:"sc_blocks"
ORDER BY block_id DESC LIMIT 5;
```

在小型验收表上用同一条语句核对数量。预期 `hot_rows + archived_rows = all_rows`。全量查询成本可能很高，生产大表优先抽查已知记录和关键字段。

```sql
SELECT (SELECT count(*) FROM :"sc_schema".:"sc_table") AS hot_rows,
       (SELECT coalesce(sum(row_count), 0) FROM :"sc_schema".:"sc_blocks") AS archived_rows,
       (SELECT count(*) FROM :"sc_schema".:"sc_all") AS all_rows;
```

## 8. 启用和暂停定时任务

**定时归档由外部调度器开启。** 只需要手动归档时停在第 7 步。先核对现有任务，避免在多个节点重复创建。下面的 SQL 使用固定示例名，不依赖 `psql` 变量，适合应用调度器或数据库客户端。替换为实际表名和单批上限。

```sql
SELECT sensor_compress.compress_expired('public.events', 10000) AS moved_rows;
```

一次调用处理一批。每 5 分钟执行一次、单批 10000 行，理论上限为每小时 120000 行，实际吞吐还取决于数据大小、锁和耗时。若持续产生的过期行超过处理能力，先测量耗时和积压，再调整频率或批量。

### Linux 用户级 cron 示例

1. 在运行任务的系统账户下配置 libpq 服务。下面是 `~/.pg_service.conf` 中的一个示例，密码通过相应账户的密码文件或其他已配置的身份验证方式提供。
2. 用同一账户验证连接、目标库和角色。核对脚本中使用的 `psql` 绝对路径及日志目录的写权限。
3. 已授权开启定时任务时，用 `crontab -e` 添加一行。保留其他任务，不要整表覆盖。

```ini
[sc_archive]
host=db.example.org
port=5432
dbname=app_db
user=archive_job
connect_timeout=5
options=-c lock_timeout=5s -c statement_timeout=4min
```

```sh
PGSERVICE=sc_archive /usr/lib/postgresql/18/bin/psql -X -w -v ON_ERROR_STOP=1 \
  -c "SELECT current_database(), current_user, current_setting('statement_timeout');"
```

[用户 crontab](https://manpages.debian.org/bookworm/cron/crontab.5.en.html) 的每 5 分钟执行示例。写入日志的两列分别是本次语句的时间和移动行数。调用使用自动提交。

```cron
*/5 * * * * PGSERVICE=sc_archive /usr/lib/postgresql/18/bin/psql -X -w -At -v ON_ERROR_STOP=1 -c "SELECT statement_timestamp(), sensor_compress.compress_expired('public.events', 10000);" >> "$HOME/sensor-archive.log" 2>&1
```

用 `crontab -l` 核对本任务，检查首次执行日志和下一次触发时间。任务已登记但尚未触发时，报告“已登记，待首次运行”。对日志设置轮转和错误告警，避免只看返回行数。

### Windows 任务计划程序示例

使用执行任务的 Windows 账户配置上面的 [libpq 服务](https://www.postgresql.org/docs/18/libpq-pgservice.html) `sc_archive` 和[密码文件](https://www.postgresql.org/docs/18/libpq-pgpass.html)。默认服务文件是 `%APPDATA%\postgresql\.pg_service.conf`，默认密码文件是 `%APPDATA%\postgresql\pgpass.conf`。用同一账户测试非交互连接。

```powershell
psql.exe -X -w -v ON_ERROR_STOP=1 -d "service=sc_archive" -c "SELECT current_database(), current_user, current_setting('statement_timeout');"
```

- **程序** 填写目标环境 `psql.exe` 的完整路径。
- **参数** 填写下面的一整行，按需修改表名和批量。
- **触发器** 按授权频率设置，例如每 5 分钟重复，持续时间为无限期。
- **并发** 如果上次运行仍未结束，选择不启动新实例。检查任务历史和最近一次运行结果。需要留存返回行数时，通过已有日志采集程序保存标准输出和错误输出。

```text
-X -w -At -v ON_ERROR_STOP=1 -d "service=sc_archive" -c "SELECT statement_timestamp(), sensor_compress.compress_expired('public.events', 10000);"
```

### 修改、暂停和恢复

- **修改天数或跨度时**，保持原绑定列、单位和时区，调整第 5 步的 `sc_days` 或 `sc_seconds` 后重新执行第 6 步。只影响以后的归档。缩短天数会增加下次可移动的数据，延长天数不会自动解压旧块。
- **暂停时**，禁用对应的调度项并停止其他主动调用。检查是否仍有正在执行的批次。原表写入和历史视图读取仍可继续。
- **恢复时**，核对配置和积压量，再启用原来的调度项。长期暂停后先用较小的批次观察耗时。
- **需要取回已归档的行时**，注意暂停调度不会撤销已提交的归档。先用统一视图核对需要的历史行，再在隔离环境演练恢复并处理主键、身份列及重复记录。不要直接把整个统一视图插回原表。
- **不要用 `DROP EXTENSION` 或 `CASCADE` 暂停归档。**视图依赖扩展函数，扩展自带的 MQTT 表也可能随卸载丢失。

## 9. 故障处理与交付

| 现象 | 先检查什么 |
| --- | --- |
| `extension ... is not available` | 对比实际服务器与 `pg_config` 的版本、共享目录和库目录。确认安装发生在正确的主机或镜像 |
| 找不到 `$libdir/sensor_compress` 或依赖库 | 检查目标实例的动态库、CPU 架构、PostgreSQL 主版本和 Zstandard 运行库 |
| 找不到 `configure_archive` 或 `compress_expired` | 核对当前数据库的扩展版本、`sensor_compress` 前缀、过程用 `CALL`、函数用 `SELECT` |
| `unknown time column` 或整数单位错误 | 复查第 5 步的真实列名、大小写、类型及源系统单位 |
| `permission denied` | 用实际执行角色检查模式、源表、配置视图及归档表权限，特别是行锁需要的列级 `UPDATE` |
| `archive binding or source schema changed` | 暂停任务。核对列结构、对象名及绑定关系，先制定迁移方案。不要删除原归档对象 |
| 返回 0 或行数少于批量 | 检查截止时间、时区、整数单位、空值、无穷时间和并发锁。检查调度日志确认是否执行 |
| `sensor_compress input exceeds 8388608 bytes` | 检查单行序列化后是否超过 8 MiB。减小批量无法解决单行超限 |
| `archive round-trip check failed` 或类型转换错误 | 保留原始错误，检查自定义类型的文本输入输出与二进制发送支持。不要跳过校验 |
| 归档后磁盘文件没有立即缩小 | PostgreSQL 删除行后通常先由 VACUUM 回收空间供复用。检查表、索引、TOAST 和归档表的总占用，避免自动执行锁表重写 |

### AI 最终报告模板

只报告实际执行且可验证的结果。以下状态分别填写，未执行的步骤注明原因。

```text
目标实例与数据库 = 脱敏标识 / 服务器主版本 / 当前角色
服务器安装 = 可用版本 / 安装来源与提交号
数据库启用 = 实际扩展版本 / 两个接口检查结果
临时验收 = 首批行数 / 重试行数 / 热行数 / 历史行数 / 视图行数
表策略 = 模式.表 / 时间列 / 类型与单位 / 时区 / 天数 / 区块秒数
实际归档 = 未执行、已回滚或已提交 / 本批行数 / 核验方式
调度 = 未配置、已登记待运行、已验证或已暂停 / 频率 / 最近一次结果
恢复与风险 = 备份验证状态 / 暂停方法 / 需要处理的限制
```

扩展的源代码和其他接口见 [项目仓库](https://github.com/LiukerSun/pg_sensor_compress)。核对版本时优先查看目标提交中的 `sensor_compress.control`、`sensor_compress--1.3--1.4.sql` 和 `sql/archive_stats.sql`。
