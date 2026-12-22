# 桥梁监测的波形归档和到期清理

这是 [#34](https://github.com/LiukerSun/pg_sensor_compress/issues/34) 的独立应用示例，适用 PostgreSQL 18 和 sensor_compress 1.8.6、1.8.7。低频业务表可直接使用[普通表秒级归档](../../docs/1.8.6/README.md#普通表的热窗口)。本例用于高频波形。扩展升级不会创建这里的对象、启动任务或删除数据。

## 安装和权限

先在独立试验库中安装扩展。用无超级用户权限的专用业务所有者登录，需要目标库的 `CREATE` 权限、`sensor_compress` 模式的 `USAGE`，以及 `pack(bigint[],double precision[],text)`、`unpack(bytea,bigint,bigint)` 的执行权限。以下命令从源码根目录执行。若已存在 `bridge_wave` 模式，安装会停止，另建试验库。旧试验原型请先备份并导出读数，不要直接覆盖。

```bash
psql -X -v ON_ERROR_STOP=1 -f examples/bridge_archive/wave.sql
psql -X -v ON_ERROR_STOP=1 -f examples/bridge_archive/retention.sql
psql -X -v ON_ERROR_STOP=1 -f examples/bridge_archive/check.sql
```

[波形脚本](wave.sql)可独立安装。[清理脚本](retention.sql)只创建接口。[验证脚本](check.sql)要求同时安装两者并使用空示例库，测试事务自动回滚。先由业务所有者配置一个项目，热窗口 900 秒、总在线保留期 30 天，清理默认关闭。

```sql
INSERT INTO bridge_wave.projects(project_id,hot_seconds,retention_seconds)
VALUES (1,900,2592000);
```

应用账号使用独立登录角色。以下示例假设已创建对应角色。授予模式和函数权限，再按项目授权。公开执行权已撤销，应用账号无需直接访问表、序列和内部函数。不要给应用账号模式创建权限或所有者身份。授权使用实际登录名，切换到不同角色后拒绝执行。删除角色前先删掉相应的 `permissions` 行。

```sql
GRANT USAGE ON SCHEMA bridge_wave TO collector, viewer, archiver, reviewer, cleaner;
GRANT EXECUTE ON FUNCTION bridge_wave.put_packet(bigint,bigint,bigint,integer,bigint[],double precision[]) TO collector;
GRANT EXECUTE ON FUNCTION bridge_wave.read_range(bigint,bigint,bigint,bigint) TO viewer;
GRANT EXECUTE ON FUNCTION bridge_wave.archive_due(bigint,integer),
  bridge_wave.archive_backlog(bigint) TO archiver;
GRANT EXECUTE ON FUNCTION bridge_wave.preview_cleanup(bigint,integer) TO reviewer;
GRANT EXECUTE ON FUNCTION bridge_wave.cleanup_batch(bridge_wave.cleanup_plan) TO cleaner;

INSERT INTO bridge_wave.permissions VALUES
  (1,'collector','write'),(1,'viewer','read'),(1,'archiver','archive'),
  (1,'reviewer','preview'),(1,'cleaner','cleanup');
```

## 采集、归档和回放

项目、通道、Unix 整秒、分包号共同标识一个包。每包 1 到 256 个样本。超过上限或同秒追加样本时使用不同分包号，重发须使用原分包号。时间是非负 Unix 纳秒，最大值为 `9223372036854775806`。输入数组一维、等长、无空值，所有样本属于同一个 UTC 秒。采集端用 `秒::bigint * 1000000000 + 微秒::bigint * 1000` 合成时间戳。

```sql
SELECT bridge_wave.put_packet(1,42,1735689600,0,
    ARRAY[1735689600010000000,1735689600000000000,1735689600000000000],
    ARRAY[-0.000137,0.000283,0.000393]);
SELECT * FROM bridge_wave.archive_due(1,800);
SELECT * FROM bridge_wave.read_range(1,42,1735689600000000000,1735689601000000000);
SELECT * FROM bridge_wave.archive_backlog(1);
```

- 首次写入返回 `true`。重复提交相同样本返回 `false`，归档后也一样。同键不同内容报 `23505`。时间排序稳定，保留同一时刻的多条读数，比较浮点值时保留符号零的区别。旧时间的新分包可以补传。
- 一个物理表共用一个包主键。`recent` 和 `history` 分别展示未压缩数组和专用压缩块。每批从最老的完整过期秒开始，最多 10,000 包，锁冲突跳过。截止秒向下取整，边界上的包继续保留。任务会在一个事务中写入压缩块、移除数组并逐点核对。失败或取消后重新调用即可。既有 `sensor_compress.append` 和 `read` 用法不变。这里的多项目数据统一通过 `bridge_wave` 接口访问。
- 查询区间为左闭右开。一个快照同时访问冷热数据，乱序、补传、归档竞争和重复时间戳都不会让查询仅因切换来源而漏掉数据。调大热窗口不会解压已有块。

## 外部调度

[worker.py](worker.py) 使用 Python 3.9+、Unix 文件锁和 `psql`，连接沿用 libpq 环境或服务配置。请用专用私有状态目录，数据库凭据交给 `.pgpass` 或服务文件。一个数据库的一个任务使用独立且固定的状态路径。以下两个示例分别处理波形和普通表。

```bash
install -d -m 700 "$HOME/.local/state/sc"
job="$HOME/.local/state/sc/project-1.json"
python3 -B examples/bridge_archive/worker.py --project 1 --state "$job" \
  --batch-size 800 --interval-ms 1000 --round-ms 900 --max-batches 2 --workers 1
```

```bash
python3 -B examples/bridge_archive/worker.py --source public.readings \
  --state "$HOME/.local/state/sc/readings.json" --batch-size 10000 --once
```

默认每秒一轮，每轮一批，单进程一个工作连接。`--max-batches` 是所有并发连接合计上限。`--workers` 限制并发数，`--round-ms` 限制一轮内的归档和积压查询，含连接时间。批次单独提交。每批超时后重新选取仍未归档的包。只有已收到提交回执的批次计入本地确认量，断线后以数据库为准。相同状态路径的并发启动会报错。跨主机运行时另行控制总并发，数据库按行跳锁，不保证不同主机共享限速。

在另一个终端执行 `touch "$job.pause"` 可暂停下一批，`rm "$job.pause"` 恢复，`cat "$job"` 查看状态。Ctrl+C 或停止外部服务即可停用，再用同一命令启动。`--once` 适合外部调度，单轮执行错误返回非零。常驻模式在失败、空闲或候选被锁时指数退避，默认最长 30 秒。`--alert-seconds` 默认 60 秒，超过阈值或遇到错误时 `alert` 为真。外部监控可收集每轮标准输出的 JSON 行。

| 字段 | 解读 |
| --- | --- |
| `batches` | 各批次完成时间、客户端耗时、普通表行数或波形包数及样本数，失败时记录错误 |
| `backlog` | 不锁行的最老过期时间、截止点和超过窗口的秒数。波形用整秒，普通表保留原字段的单位 |
| `last_success`、`last_error` | 最近成功批次及最近一次错误，重启时保留 |
| `phase` | `pending` 表示有过期数据但本轮未取到，`limited` 表示到达批数上限，`budget` 表示时间用尽，`retry` 表示有错误，`idle` 或 `drained` 表示查询时没有积压 |

积压持续增加时先查锁、慢事务和磁盘，再调批数及并发。写入尾延迟上升时先减少单批量或延长间隔。上限不代表实测吞吐量。调度器不会调用历史清理。

## 只读预览与受控清理

保留期从采集时间起算，单位固定为秒，必须大于热窗口且不超过 8,640,000,000 秒。仅支持本模式的专用块。普通表及其他存储不参与。以下示例在试验库由业务所有者执行。首次只预览，正式启用前先完成备份和恢复演练。

```sql
BEGIN READ ONLY;
SELECT * FROM bridge_wave.preview_cleanup(1,100);
COMMIT;
```

每次最多预览 1,000 块。结果含项目、对象、策略版本、截止纳秒、确切的块编号、块数、样本数和压缩载荷估算字节数。`more` 表示还有候选。最大采集时间等于或晚于截止点的块始终保留。`spanning_blocks` 和 `retained_expired_samples` 显示跨界块数及其保留的超期样本数。

明确启用后重新预览。下面用 psql 的变量保存本次预览，先核对输出。需要分离审批权限时，预览账号把同一份计划交给有清理权的账号。配置改变后旧计划失效。只有在确认范围正确并且已备份后，才执行第二段。

```sql
UPDATE bridge_wave.projects SET cleanup_enabled=true WHERE project_id=1;
SELECT bridge_wave.preview_cleanup(1,100) AS reviewed \gset
SELECT (:'reviewed'::bridge_wave.cleanup_plan).*;
```

```sql
BEGIN;
SELECT * FROM bridge_wave.cleanup_batch(:'reviewed'::bridge_wave.cleanup_plan);
ROLLBACK;
```

示例默认回滚。确认后每批单独提交。执行时再次检查登录账号、项目、策略版本、启用状态和允许的截止时间。遇锁跳过，重试原计划会忽略已经删除的块，预览后才归档的块留给新计划。启用期间，整个包都超过总保留期的投递会被拒绝，应由采集端隔离处理。跨界包完整接收。关闭时仍允许旧包补传，包括已经清理的包。需要长期防重放的应用应保留上游消息记录。

## 停用、备份与恢复

1. 停止清理任务并执行 `UPDATE bridge_wave.projects SET cleanup_enabled=false WHERE project_id=1;`。暂停归档任务，确认在途批次已结束。调整策略会使历史预览失效。
2. 用拥有数据库备份权限的账号执行 `pg_dump -Fc -d monitoring -f monitoring.dump`。还原到已安装相同扩展文件、已创建所需角色的独立试验库，执行 `pg_restore -1 -e -d monitoring_restore monitoring.dump`。
3. 核对项目、角色、启用状态、冷热样本和关键区间。重放原包检查返回 `false`。恢复历史后重新预览。恢复库默认不要接入外部任务。删除已提交时，应从独立恢复库找回缺失数据，避免覆盖新写入。

`UPDATE` 和 `DELETE` 会产生旧行版本。普通 VACUUM 允许复用空间，文件未必立即缩小。可用[观察脚本](observe.sql)检查索引、关系大小、死元组估计和 WAL 位置。数据库关系大小和文件系统可用空间需分别记录。

[原型记录](https://github.com/LiukerSun/pg_sensor_compress/issues/35)使用另一种两表设计，本版本未复用原型的性能数字。[多连接功能测试](../../ci/lifecycle.py)覆盖暂停、补传、追赶、超时、断线、权限和备份恢复。[1.8.7 独立实测](../../docs/1.8.7/benchmarks/lifecycle.md)列出逐点、直接压缩和暂存的写入与回放成本，以及暂停补传、追平时间和三轮滚动清理的磁盘数据。
