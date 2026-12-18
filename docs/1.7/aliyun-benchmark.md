# 用阿里云系统盘快照复测 5 亿行

[手动工作流](../../.github/workflows/aliyun-benchmark.yml)只为一次测试创建一台按量付费 ECS。它从已批准的自定义镜像启动，先测原生 PostgreSQL，再编译当前 `main` 的扩展，归档并核对查询。原实例和原系统盘不参与测试。MySQL 使用快照内保存的九轮成绩。

## 1. 从快照准备一份私有镜像

1. 在阿里云 ECS 控制台找到已正常停库的系统盘快照，选择[创建自定义镜像](https://help.aliyun.com/zh/ecs/user-guide/create-a-custom-image-from-a-snapshot-1)。等状态变成可用，记录镜像和原快照 ID。只支持同地域、单系统盘的自有 Linux 镜像。工作流会校验镜像和快照的映射。
2. 在同一地域准备专用交换机和安全组。使用支持该镜像架构和 ESSD 的按量规格。保持机型、CPU 数、内存和云盘档位一致。原样本有 8 个逻辑 CPU 和约 30 GiB 内存。原系统盘是 1 TiB，创建云盘时按镜像容量配置。按量实例和磁盘会产生费用，快照及镜像相关存储另计。
3. 安全组关闭公网入站，隔离生产内网和不必要的出站流量。镜像中需要运行中的[云助手 Agent](https://help.aliyun.com/zh/ecs/user-guide/overview-10)及其服务网络。工作流不申请公网带宽、不登录 SSH。代码由云助手分块传入，校验 SHA-256 后本地编译。
4. 快照包含真实业务数据和系统配置。保持镜像私有，检查并轮换快照中可能仍有效的密码、SSH 登录凭据和其他外部凭证。测试角色不需要读取生产系统的权限。

该镜像有明确的前置条件。保留原生 PG 18、PGXS、C 编译器、make、zstd 开发文件、Python 3、systemd，以及原基准目录内的 `native.sh`、`bench.py`、`device.literal`、`SHA256SUMS` 和四份压缩 JSON。基准目录的上级目录还要有 `pg/`、`data_pg/`、`run/` 和 `pgpair/results/relations.csv`。只有一个非模板业务数据库。脚本针对这份 183 个物理分区的专用快照，不会初始化其他数据库。

## 2. 限制 GitHub 的运行权限

打开仓库 **Settings → Environments**，创建 `aliyun-benchmark`。部署分支仅允许 **main**，不要添加标签或通配符。建议启用必要审核人并禁止自行审核。检查默认分支保护，特别是工作流、云助手脚本、Makefile、C 和 SQL 的变更。临时实例会在有业务数据的环境中编译并运行这些文件。

工作流只接受 `workflow_dispatch`。普通提交、PR、定时任务和发版都不会触发云端测试。付费任务还检查仓库数字 ID 和分支。离线任务不授予 OIDC 权限。云端任务使用 `contents: read` 和 `id-token: write`。

## 3. 配置 RAM 角色和 GitHub OIDC

在阿里云 RAM 中[创建 OIDC 身份提供商](https://help.aliyun.com/zh/ram/manage-an-oidc-idp)。签发者填 `https://token.actions.githubusercontent.com`，客户端 ID 填 `sts.aliyuncs.com`。按控制台提示获取并核对证书指纹。创建[信任该提供商的角色](https://help.aliyun.com/zh/ram/user-guide/create-a-ram-role-for-a-trusted-idp)，会话时长需允许 3,600 秒。

下面给出本仓库的信任策略示例。替换账号和提供商名称。按 [GitHub OIDC 声明规则](https://docs.github.com/en/actions/reference/security/oidc)，此仓库使用包含所有者和仓库数字 ID 的默认主体格式。若组织更改声明模板，应核对实际 `sub` 后精确匹配。不要放宽成组织或仓库通配符。

```json
{
  "Version": "1",
  "Statement": [{
    "Effect": "Allow",
    "Action": "sts:AssumeRoleWithOIDC",
    "Principal": {
      "Federated": ["acs:ram::<ACCOUNT_ID>:oidc-provider/<PROVIDER_NAME>"]
    },
    "Condition": {
      "StringEquals": {
        "oidc:iss": "https://token.actions.githubusercontent.com",
        "oidc:aud": "sts.aliyuncs.com",
        "oidc:sub": "repo:LiukerSun@32071915/pg_sensor_compress@1501837937:environment:aliyun-benchmark"
      }
    }
  }]
}
```

将权限策略与角色信任策略分开配置。建议在独立测试账号中授权。工作流使用以下 ECS 接口。

| 用途 | 直接调用的 RAM 操作 |
| --- | --- |
| 核对镜像、查询实例 | `ecs:DescribeImages`、`ecs:DescribeInstances` |
| 创建按量实例 | `ecs:RunInstances` |
| 执行测试 | `ecs:DescribeCloudAssistantStatus`、`ecs:RunCommand`、`ecs:DescribeInvocationResults` |
| 回收临时实例 | `ecs:DeleteInstance` |

按 [ECS 资源和条件限制](https://help.aliyun.com/zh/ecs/user-guide/use-ram-policy-to-constrain-cloud-operations)及[云助手授权](https://help.aliyun.com/zh/ecs/user-guide/use-ram-to-implement-permission-control)限制地域、镜像、安全组、交换机、实例规格与实例标签。核对创建带标签实例的关联权限。将远程执行与删除权限限定到本次测试资源，禁止操作原机。创建请求携带 `Purpose=pg-sensor-benchmark` 和随机 `BenchmarkRun`。不要给角色管理员权限、回滚系统盘或删除快照权限。

## 4. 填写九个环境密文

在 **Settings → Environments → aliyun-benchmark → Environment secrets** 填写下表。只用环境级配置，避免基础设施标识出现在公开日志。无需主账号 AccessKey、长期 AccessKey Secret、服务器密码或 SSH 私钥。[阿里云官方 Action](https://github.com/aliyun/configure-aliyun-credentials-action)在运行时用 OIDC 换取 STS 临时凭据。

| 名称 | 内容 |
| --- | --- |
| `ALICLOUD_OIDC_PROVIDER_ARN` | RAM 身份提供商 ARN |
| `ALICLOUD_ROLE_ARN` | 专用 RAM 角色 ARN |
| `ALICLOUD_REGION` | 镜像和交换机所在地域 ID，形如 `cn-...` |
| `ALICLOUD_IMAGE_ID` | 自定义镜像 ID，前缀 `m-` |
| `ALICLOUD_SNAPSHOT_ID` | 镜像绑定的系统盘快照 ID，前缀 `s-` |
| `ALICLOUD_VSWITCH_ID` | 专用交换机 ID，前缀 `vsw-` |
| `ALICLOUD_SECURITY_GROUP_ID` | 专用安全组 ID，前缀 `sg-` |
| `ALICLOUD_INSTANCE_TYPE` | 可用区支持的 ECS 规格，前缀 `ecs.` |
| `ALICLOUD_BASELINE_DIR` | 快照里 `native.sh` 所在的绝对目录，形如 `/srv/<目录名>/baseline-500m` |

## 5. 触发和检查

工作流文件进入默认分支后，在 **Actions → Manual ECS snapshot benchmark → Run workflow** 选择 `main`。

- 默认不勾选创建实例，只运行离线测试，不申请阿里云凭证。
- 勾选后，审批通过才会使用 [RunInstances](https://help.aliyun.com/zh/ecs/developer-reference/api-ecs-2014-05-26-runinstances) 创建一台按量临时机。工作流不接受外部实例 ID，也不会修改原机。并发组限制同一时间最多一轮。
- 原生基准先运行，在两个窗口各预热一次并测九轮。随后安装当前提交声明的扩展版本，保留原表。四个连接按物理页读取 5 亿行，构建单独的 5 列归档与设备索引。该路径沿用[规模实测](benchmarks/README.md#5-亿行实测)的压缩块装载方式，衡量归档读取，不代表生产 INSERT 吞吐。
- 校验归档行数、块元数据和两个设备窗口的查询结果。查看任务摘要与保留 14 天的 `snapshot-report-*`。报告仅含提交、版本、规模、归档时间、空间和分轮耗时。MySQL 为历史参考，原生 PG 每次重测。原生查询直接读取索力表，插件查询经过多来源合并视图。
- 命令失败、返回值不一致或校验失败时，本次测试失败。回收步骤会核对实例 ID、运行标签、镜像、规格、交换机和计费类型，再删除并检查实例是否消失。若创建响应丢失，只能按本次随机标签和实例名找回唯一匹配实例。
- 工作流限时 55 分钟，来宾端测试限时 2,370 秒。创建实例时另设 65 分钟后的阿里云自动释放时间，防止 Runner 丢失后长期计费。实际释放可能延迟。任务中断或回收失败时，在控制台按实例名 `pgbench-<run_id>-<run_attempt>` 核对实例和磁盘状态。长期保留的原实例、私有镜像、快照和已有磁盘不在回收范围内。

## 离线验证

```sh
python3 -B -m unittest discover -s ci -p 'test_aliyun*.py'
actionlint .github/workflows/aliyun-benchmark.yml
```

模拟接口覆盖镜像校验、命令传输、超时、创建响应丢失、失败回收、跨任务误删保护及报告字段过滤。离线检查无法证明 RAM 授权、云助手连通性、规格库存和实际释放结果。首次付费运行需单独核对这几项。
