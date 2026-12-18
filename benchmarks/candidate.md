# 1.5 候选版验证方法

适用于 [1.5 候选提交 0bccd96](https://github.com/LiukerSun/pg_sensor_compress/commit/0bccd9627c07ad77703c65134610d47fad0ae280)。覆盖 [规模验证 #12](https://github.com/LiukerSun/pg_sensor_compress/issues/12)、[同表持续归档 #13](https://github.com/LiukerSun/pg_sensor_compress/issues/13) 和 [多连接内存 #15](https://github.com/LiukerSun/pg_sensor_compress/issues/15)。三个脚本使用相同的原生 SQL 调用方式和已编译扩展，不修改引擎。

## 执行准备

脚本默认使用扩展控制文件指定的版本。复测本文的 1.5 基线时使用对应构建，并在三个测量脚本中指定 `--candidate-version 1.5`。发布检查通过 `--candidate-version` 指定当前安装包的扩展版本。

使用独立 PostgreSQL 18 实例、同主机的 Python 3.9+、psql、createdb 和 dropdb，以及可创建临时数据库、安装扩展的测试角色。内存测试需能读取自有后端进程，支持 Windows 和 Linux。配置 PGHOST、PGPORT、PGUSER 和 PGPASSFILE。保持直连，关闭连接池。大规模数据会产生大量 WAL 和 I/O，运行前检查磁盘余量、复制槽和归档设置。请勿在业务实例执行。

安装方式见 [1.5 指南](../docs/1.5/README.md)。命令从仓库根目录执行。每个脚本也可追加 `--candidate-dir /path/to/stage`，指向包含 extension 子目录的隔离安装，控制文件的 module_pathname 指向该构建的共享库。客户端会记录隔离模块的 SHA-256。每次使用新的输出文件名，避免覆盖旧结果。

```sh
out=$(mktemp -d)
python3 -B benchmarks/candidate_scale.py --rows 1000000 10000000 100000000 --output "$out/scale.json"
python3 -B benchmarks/candidate_mixed.py --seconds 10 --output "$out/mixed.json"
python3 -B benchmarks/candidate_mixed.py --seconds 3 --archivers 2 --move-batch 25 --output "$out/mixed-pressure.json"
python3 -B benchmarks/candidate_memory.py --rows 100000 --clients 1 4 8 16 --budgets 0 1 16 --output "$out/memory.json"
python3 -B benchmarks/candidate_memory.py --rows 1000000 --clients 1 8 16 --budgets 0 16 32 --output "$out/memory-pressure.json"
python3 -B benchmarks/candidate_memory.py --rows 1000000 --clients 16 --budgets 0 16 32 --rounds 90 --output "$out/memory-loop.json"
python3 -B benchmarks/check_candidate.py "$out"/*.json
```

脚本通过 [sample.py](clickbench/sample.py) 创建独立空库，在正常退出和 Python 异常时删除本轮创建的库。强制终止后需核对残留的 sc_clickbench_ 测试库。计时使用 psql，客户端记录每次调用前后时间。每次命令额外核对后端 PID。查询串行，关闭 JIT，每个连接 work_mem 为 32 MiB。除内存测试明确开启外，解码缓存保持关闭。

## 规模

[candidate_scale.py](candidate_scale.py) 对原生 PG 和扩展分别建普通表。每秒 10 台设备各一行，整数秒从 1000000000 开始。时间有序，每 97 个值中一个 NULL。两边均使用时间列 BRIN 索引。每 1,000 秒形成一个归档块，满块 10,000 行。默认只测 100 万行。多档参数会递增追加，每档均保留真实数据。

每批最多插入 10 万行，候选组用公开的 compress_expired 归档本批所有行。检查实际移动行数和空热表后，在测试事务内截断空热表，以隔离历史规模的影响。脚本不接入已有业务表。这个夹具专测历史容量，不能用于推断持续归档的写放大、在线膨胀或生产装载吞吐。

每档两组分别做一次完整扫描，校验行数、非空数、边界和两种种子的行哈希和。哈希校验存在碰撞可能。测固定末尾窗口的单设备明细、全历史 COUNT/MIN/MAX/AVG 和空范围。首次访问在全表校验后，不能视为磁盘冷读。保持长连接，轮换两组执行顺序，一轮预热后至少九轮计时。记录输入输出摘要、分档总空间、执行计划和实际列解码计数。块表大小含索引和 TOAST，WAL 单独看待。

## 同表持续归档

[candidate_mixed.py](candidate_mixed.py) 依次创建三个独立测试库。普通 PG 全部保留明细。绑定组预先归档种子数据后暂停移动。后台组预先归档同样的种子数据并持续调用 compress_expired。两组都查询原来的 events_all。三组各用同一张 events 表承接本组的全部写入、读取和移动。

- 初始 2 万行历史，另有 4,000 行到期积压。保留 7 天热数据。每批 100 行，每秒目标 20 个自动提交事务，五分之一为迟到的历史行。实际速率受提交和 I/O 影响。单写入者产生连续的确定性 ID。
- 每秒目标 5 次查询。查询同时核对已提交前缀的行数、最大 ID、ID 和、历史行数及设备 1 的历史读数总和。单独的 REPEATABLE READ 事务贯穿运行时段，验证旧快照及提交后的新快照。
- 正常组每秒目标 5 次归档，每次最多 500 行。压力组两个归档连接，每个每秒目标 5 次，每次最多 25 行，理论最大 250 行/秒，低于目标 400 行/秒的迟到输入。
- 每组持续运行，首个窗口预热，其后默认九个连续窗口。窗口不是独立重启的重复实验。每个计时窗口必须有成功读写，后台组还须有实际归档行。计算客户端发出非空归档、写入和读取请求的时间区间交集。该计量包含往返和 PID 确认，不等同于数据库同时使用三个 CPU。
- 每半秒观察到期积压和锁等待。抽样可能漏掉短锁。记录 P50/P95/P99、累计移动行数、停写时积压、清理时间及实例 WAL 差值。每个 SQL 延迟以毫秒计，分位数用最近秩法，偶数样本的中位数取两中值均值。
- 正式计时前在已执行归档但未提交的事务里触发语句超时，验证整批回滚。停写后验证 ID 去重、记录数、每列生成规则及归档行数，另计清积压和复验时间。计时期间的移动与停写后的补处理分列。

这是限速下的混合负载正确性和延迟验证。不能用其吞吐判断无限速普通 INSERT 的 5% 损失目标。压力组反映积压处置能力，不用于证明长期稳定性。

## 多连接内存

[candidate_memory.py](candidate_memory.py) 对同一份已归档数据建立独立连接。每轮由屏障同步开始，核对真实 PID、请求重叠和聚合结果。预算 0 表示关闭缓存。每档记录首次和九轮预热后计数。脚本独立核对 pg_backend_memory_contexts 中 archive vector 的实际分配量，检查显式清空后保留量为零、断开后后端退出。

[process_memory.py](process_memory.py) 默认每 10 ms 采集一次。每次扫描先读各连接，再将同次数据求和取峰值。记录每次采样的开始和扫描耗时。Windows 使用 PrivateUsage 和工作集，Linux 使用私有驻留页、RSS 和 PSS。私有提交量与物理驻留量口径不同。不要将不同后端各自历史高点相加，也不要把含共享页的 RSS 相加当作独占内存。采样可能错过瞬时峰值。报告不包含数据库共享缓冲、并行工作进程、操作系统或压测客户端。清空扩展向量后，进程分配器仍可能保留内存。

## 自动验证

[check_candidate.py](check_candidate.py) 可离线读取 JSON 或 JSON.gz，拒绝未完成数据，复算分档中位数、缓存留存与峰值、混合窗口统计和积压平衡。它能检查已记录的摘要和计数，无法凭摘要重建原始数据库。CI 在一次性 Linux PG18 容器中执行小规模三项测试与复算，性能目标留给固定机器独立评审。
