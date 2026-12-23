# 2.0.0 · 普通表的项目隔离、消息去重和最新值

[项目首页](../../README.md) · [写入、查询与空间对比](benchmarks/README.md) · [SQL 回归](../../sql/archive_features.sql) · [并发与恢复](../../ci/archive_roundtrip.py)

三个开关按表独立设置，默认全部关闭。普通归档默认不增加触发器、项目策略或这三项功能的辅助表。原有的秒级窗口、天级窗口、设备索引和统计选项可以继续使用。

## 安装与数据迁移

2.0.0 适用于 PostgreSQL 18，采用新的安装起点。按[编译说明](../../README.md#快速开始)安装，或在 Debian 13 amd64 上安装[发布包](https://github.com/LiukerSun/pg_sensor_compress/releases/tag/v2.0.0)。在新数据库执行以下命令。

```sql
CREATE EXTENSION sensor_compress;
SELECT extversion FROM pg_extension WHERE extname='sensor_compress';
LOAD 'sensor_compress';
```

PostgreSQL 会读取 [sensor_compress--2.0.0.sql](../../src/sensor_compress--2.0.0.sql) 创建函数、过程、表和视图。无需手工执行脚本。`LOAD` 为当前会话加载查询优化模块。仓库的 [sql/](../../sql/) 存放回归测试，安装时不会复制这些文件。

**不提供从 1.x 原地升级的脚本。** 如果没有需要保留的数据，直接在新实例或空库安装即可。有数据的测试库建议保留旧实例及匹配版本的扩展文件，先备份并验证恢复，再在独立实例安装 2.0.0。迁移普通归档表时，暂停写入与归档，用有权查看全部项目的角色从 `*_all` 导出冷热明细，在新库按原字段导入普通表，核对行数和内容，再配置归档与可选功能。仅导出原表会漏掉历史行。请勿直接删除旧扩展或依赖对象。

## 快速验证

下面的示例在事务里创建临时表。两项目使用相同设备号和序号。项目 1 在归档后又补传了一条更早的读数，最新值仍为 25。

```sql
BEGIN;
CREATE TEMP TABLE readings (
    project_id bigint NOT NULL, device_id bigint NOT NULL,
    seq bigint NOT NULL, ts timestamptz NOT NULL, value double precision,
    PRIMARY KEY (project_id, device_id, seq)
);
CALL sensor_compress.configure_archive('pg_temp.readings', 'ts', 7);
INSERT INTO readings VALUES
    (1,42,9,'2020-01-03 UTC',25), (2,42,9,'2020-01-03 UTC',30);
SELECT sensor_compress.compress_expired('pg_temp.readings');

CALL sensor_compress.configure_archive_features(
    'pg_temp.readings',
    project_column => 'project_id',
    dedup_columns => ARRAY['device_id','seq'],
    latest_columns => ARRAY['device_id'],
    latest_tiebreaker => 'seq'
);
INSERT INTO readings VALUES (1,42,8,'2020-01-02 UTC',17);
TABLE readings_sc_opts;
SELECT * FROM readings_latest ORDER BY project_id;
SELECT * FROM readings_all ORDER BY project_id, ts;
ROLLBACK;
```

## 配置规则

先调用 `configure_archive` 或 `configure_archive_seconds` 绑定普通表，再由原表所有者在默认的 `READ COMMITTED` 隔离级别调用 `configure_archive_features`。所有者还需有业务模式的创建权限和扩展模式的使用权限。推荐使用专用的非超级用户持有业务对象，业务模式只允许受信任的维护角色创建对象。原表、块表和归档视图应归同一角色所有。

| 参数 | 行为 |
| --- | --- |
| `project_column` | 指定项目列，启用原表行级安全和历史视图过滤。已有数据和新数据的项目值都不能为 NULL |
| `dedup_columns` | 完整消息键的列名数组。所有字段必须非空。空数组关闭去重 |
| `latest_columns` | 每个分组保留一行，例如设备或设备加通道。分组字段必须非空。空数组关闭最新值 |
| `latest_tiebreaker` | 时间相同再取这一列的最大值，NULL 排在最后。建议传入单调递增的序号 |
| `disable_project` | 只有显式传入 `true` 才会关闭项目隔离 |
| `dedup_ranges` | 最后一列为 smallint、integer 或 bigint 时默认采用精确区间，传 `false` 使用逐键主键表。键名含 `sc_bucket` 或 `sc_ranges` 时自动使用逐键表 |

未传或传入 NULL 的选项保持原值。项目列会自动补入另外两组键，避免两个项目共用同一个消息键或最新记录。先启用去重、最新值再启用隔离时，如果旧键缺少项目列，插件会补齐并从全部冷热行重建。重复传入相同配置不会重复回填。可从 `<表>_sc_opts` 查看实际列和存储方式。全部关闭时该视图不存在。

首次启用需要持有原表的 `ACCESS EXCLUSIVE` 锁，直到事务结束。插件读取 `*_all` 补建本次新增功能所需的数据。大表宜在维护窗口操作，提前留出索引、临时排序和 WAL 空间。旧数据重复、缺少必填列、权限不足等错误会回滚整次配置。成功后，归档仍只移动原表的过期行。建议继续按原方式定时运行 `compress_expired`。

## 项目授权

以下片段假设业务表为 `monitor.readings`，已经启用三个选项，且存在登录角色 `collector` 和 `viewer`。分别由有权授权的模式、表所有者执行。建表后默认没有项目授权。

```sql
GRANT USAGE ON SCHEMA monitor, sensor_compress TO collector, viewer;
GRANT INSERT ON monitor.readings TO collector;
GRANT SELECT ON monitor.readings_all, monitor.readings_latest TO viewer;
INSERT INTO monitor.readings_sc_acl (project_id,grantee,can_write)
VALUES (1,'collector',true), (1,'viewer',false);

-- 移除项目 1 的读取授权
DELETE FROM monitor.readings_sc_acl WHERE project_id=1 AND grantee='viewer'::regrole;
```

- PostgreSQL 对象权限决定可调用的操作。项目授权再按当前有效角色 `current_user` 限制行，`can_write` 默认为 `false`。切换角色后使用新角色的记录。连接池若共用一个角色，该角色只有一套项目权限。按租户选择受信任的数据库角色，不能靠客户端传入的项目号鉴权。授权表开启了 RLS，普通角色只能读取自己的授权。
- 原表使用原生 RLS 的 SELECT 和 INSERT 策略，`*_latest` 使用 SELECT 策略。`*_all` 是带 `security_barrier` 的视图，对混合项目的旧块解压后按行过滤，冷热两部分都检查项目。查询时可能需要读取较多历史块。项目隔离不改变分块方式。参见 [PostgreSQL 行级安全](https://www.postgresql.org/docs/18/ddl-rowsecurity.html)和[视图权限](https://www.postgresql.org/docs/18/sql-createview.html)。
- 只支持插件管理的项目策略。已有任意 RLS 策略、强制 RLS 的表需要单独评估，插件不会删除或自动转换既有策略。不要手工修改插件策略和触发器。项目模式下建议使用业务所有者执行归档，专用调度连接应与应用连接分离。块表和去重表启用 RLS 且不向普通角色开放行。
- 应用角色不能拥有业务对象、继承所有者权限或具有超级用户、`BYPASSRLS` 等特权。只授予所需的列或对象权限。避免直接授予块表、去重表、配置对象、维护函数和依赖视图的访问权。不要给采集端 UPDATE、DELETE、TRUNCATE、TRIGGER 或业务模式 CREATE 权限。涉及跨项目的原表唯一键也应包含项目列。
- 备份时连同授权表、辅助表、触发器、函数和视图一起保存。授权表使用 `regrole`，恢复前先恢复角色。删除角色前先移除授权记录。

## 消息去重和最新值

普通 INSERT 或批量写入成功后，插件通过一个语句级触发器处理这次实际写入的所有行，去重键和最新值与原表同事务提交或回滚。只启用项目隔离时无需写入触发器。未启用项目隔离时也支持 COPY。[PostgreSQL 对受 RLS 限制的角色不支持 COPY FROM](https://www.postgresql.org/docs/18/sql-copy.html)，请使用批量 INSERT。

**去重。** `*_sc_keys` 保存跨冷热的完整键。整数区间模式把序号的低 12 位作为偏移，每 4,096 个可能的序号分一组，用 `int4multirange` 合并连续值，保留断点和负数。更新同组时由唯一索引和行锁串行检查重叠。随机分散的序号、UUID 和文本可采用逐键模式。去重表占用随键数量和分布变化，暂不自动过期。

同批重复、历史重发和并发重复会触发唯一冲突 `23505`，整条写入语句回滚。原表 `ON CONFLICT DO NOTHING` 只处理原表索引冲突。冷数据的冲突发生在语句末尾，仍会报错，不能假设重复行已被静默跳过。需要逐条确认的业务应分开提交或使用保存点区分消息键冲突和其他约束错误。键相同而内容不同也拒绝，不比较载荷。不要单独用时间戳标识允许同一时刻多次采样的消息。

**最新值。** `*_latest` 保留完整原始字段，主键是实际分组列。按绑定的采集时间比较，同一批中每组只更新一次。NULL 时间不参与，迟到样本仍可进入历史。时间和可选次序列都相同的情况下保留已有最新值，同一批初次出现的并列行没有固定顺序。需要确定结果时请提供能打破并列的列。设备列表直接查询 `*_latest`，曲线和明细继续查询 `*_all`。

**写入限制。** 开启去重或最新值后，原表按追加写入维护。插件阻止直接 UPDATE、DELETE 和 TRUNCATE，包括带 UPDATE 分支的 UPSERT。内部归档删除不移除去重键和最新值。删除保护用于防误操作，权限隔离由数据库授权和项目策略负责。保持表结构和名称稳定，禁止直接修改辅助表、禁用触发器或绕过写入检查。

## 关闭与改键

以下命令会删除对应的辅助数据。先备份。关闭或重新开启任一选项都不会重写归档块。改键时先关闭相关选项，再在同一事务内用新键启用，插件会重新核对全部历史。

```sql
CALL sensor_compress.configure_archive_features('monitor.readings', dedup_columns=>'{}');
CALL sensor_compress.configure_archive_features('monitor.readings', latest_columns=>'{}');
```

关闭隔离会删除项目授权并取消过滤。先撤销原表、`*_all`、块表和仍保留的最新值表上的非所有者授权，同时审核下游视图和角色继承。检测到残留的直接表或列授权时，插件拒绝关闭。

```sql
CALL sensor_compress.configure_archive_features('monitor.readings', disable_project=>true);
```
