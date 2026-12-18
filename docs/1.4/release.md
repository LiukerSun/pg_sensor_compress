# 从开发到发版和分支清理

[返回首页](../../README.md) · [工作流](../../.github/workflows/release.yml) · [运行记录](https://github.com/LiukerSun/pg_sensor_compress/actions/workflows/release.yml) · [正式版下载](https://github.com/LiukerSun/pg_sensor_compress/releases/latest)

| 触发条件 | 构建、测试和性能分析 | 发布与清理 |
| --- | --- | --- |
| 指向 `main` 的 PR 新建、更新或重开 | 执行 | 跳过 |
| 向 `main` 推送，包括合并 PR | 执行 | 成功后发正式版，重新下载并校验通过后清理对应 PR 分支 |
| 在 Actions 页面手动运行 | 执行 | 跳过 |

每次 push 构建该次推送的最终提交。一次推送包含多个提交时只产生一个构建。发布目标为触发时记录的提交 SHA。校验任务只读仓库，发布和清理分为两个独立任务，只有它们有写权限。使用 GitHub 自动提供的令牌，无需生产数据库、服务器地址或 SSH 密钥。

## 1. 开发与提交

从最新的 `main` 创建短期分支。一个分支对应一个 PR。以下示例使用完整检出，保留生产环境的服务、密钥和数据在仓库之外。

```bash
git switch main
git pull --ff-only origin main
git switch -c perf/archive-read
# 实现改动，补齐 SQL 回归输入、预期结果及版本文档
git add -p
git diff --cached --check
git commit -m "perf: reduce archive reads"
```

新增文件要按路径显式 `git add`。改动 SQL 接口或存储格式时，更新控制文件、升级脚本、Makefile 数据清单和升级回归。单纯发包沿用扩展版本。

## 2. 测试与性能分析

在 Linux x86-64 的 Docker 环境按[测试流程](testing.md#2-每次提交的自动检查)运行。脚本仅打包已提交的 HEAD。没有本地 Docker 时，推送分支并创建 PR，Actions 会在临时环境运行相同检查。

```bash
out=$(mktemp -d)
bash ci/check.sh 0 "$out"
(cd "$out" && sha256sum -c SHA256SUMS)
python3 -B ci/performance.py "$out/performance.json" > "$out/replayed.md"
cmp "$out/replayed.md" "$out/performance.md"
git push -u origin HEAD
gh pr create --base main --web
gh pr checks --watch
```

PR 中说明变更、预期收益和风险。查看 Actions 摘要中的吞吐量、P95、归档耗时、聚合与明细查询耗时、实际解码块数。下载产物可检查原始样本。重点检查回退路径和变慢的场景，记录结论后再合并。

编译、安装、流程单测、六组 SQL 回归、三库数据一致性、归档块与执行计划检查、报告复算都要通过。共享运行器的计时仅作诊断。涉及查询、写入或压缩性能的决策，按[固定硬件试验](testing.md#3-性能试验准备)对照上一正式包和候选包，记录提交、参数、结果和已知退化。宽表再参考 [ClickBench 复现说明](../../benchmarks/clickbench/README.md)。

## 3. 合并和发布

核对 PR 最新提交和检查结果，使用 GitHub 的合并提交方式。保留开发分支，直到正式包校验成功。仓库设置中的合并即删分支应保持关闭。

```bash
pr=$(gh pr view --json number --jq .number)
gh pr merge "$pr" --merge --match-head-commit "$(git rev-parse HEAD)"
gh run list --branch main --workflow release.yml --event push
# 用合并后的提交 SHA 定位，等待对应运行出现在列表后再执行
merge_sha=$(gh pr view "$pr" --json mergeCommit --jq .mergeCommit.oid)
run_id=$(gh run list --workflow release.yml --event push --commit "$merge_sha" --json databaseId --jq '.[0].databaseId')
gh run watch "$run_id" --exit-status
```

### 版本与文件

- 安装版本来自 `sensor_compress.control`。发布标签为 `v<扩展版本>.<工作流运行序号>`，例如 `v1.4.42`。PR 和手动检查也会消耗序号，失败会留空号。重新执行同一次运行沿用原序号。
- 包版本示例为 `1.4.42`。SQL 扩展版本仍是 `1.4`，不需要每次构建都执行 SQL 升级。
- 每次发布都提供 Debian 13 amd64 的 PostgreSQL 18 安装包、对应提交的 PGXS 源码压缩包和 `SHA256SUMS`。从本流程启用起，还附带 `performance.md` 和 `performance.json`，两者均计入校验清单。校验任务使用实际生成的安装包跑测试。发布任务下载同一份产物，校验通过后上传，再从 GitHub 下载核对。
- 单次构建的 Actions 产物保留 14 天。正式版通过 [GitHub Releases](https://github.com/LiukerSun/pg_sensor_compress/releases) 保存。

### 下载和安装

以下命令在有仓库读取权限的环境中执行。先用 `gh auth status` 确认 GitHub CLI 已登录。用一个新的下载目录，避免与其他版本混用。

```bash
repo=LiukerSun/pg_sensor_compress
tag=$(gh release view -R "$repo" --json tagName --jq .tagName)
out=$(mktemp -d)
gh release download "$tag" -R "$repo" -D "$out"
cd "$out"
sha256sum -c SHA256SUMS
dpkg-deb -I ./*.deb
```

校验全部通过后再使用。Debian 安装包要求发行版标准目录的 PostgreSQL 18。先确认 `pg_config --version`、`pg_config --pkglibdir` 和 `pg_config --sharedir` 属于目标实例。自定义安装前缀、其他系统或架构使用源码包，按[编译说明](AI_GUIDE.md#2-安装服务器文件)指定对应的 PG_CONFIG。

```bash
sudo apt-get install ./postgresql-18-sensor-compress_*.deb
```

安装只准备数据库服务器文件。连接目标数据库确认版本和路径，首次启用或升级按[启用手册](AI_GUIDE.md#3-启用或升级扩展)执行。发布过程不连接业务服务器，也不替用户升级已部署的数据库。

## 4. 发版后清理

[清理脚本](../../ci/cleanup.py)仅在 `main` 的发布任务成功后自动执行。先核对正式标签、发布提交、安装包和报告，再查这个提交唯一对应的已合并 PR。

- 只清理同仓库、目标为 `main` 的分支。建议使用 `feat/`、`fix/`、`perf/`、`ci/`、`test/` 或 `docs/` 前缀。另支持 `feature/`、`hotfix/`、`refactor/`、`build/`、`chore/`、`dev/`。后缀使用英文字母、数字、点、下划线、连字符和斜杠。
- 默认分支、受保护分支、外部仓库和仍被其他开放 PR 使用的分支保留。直接提交、PR 归属不唯一、已删除或合并后新增提交时跳过。执行删除时 Git 再比对远端提交，遇到并发推送则拒绝删除。
- 检查 Actions 的清理记录。本地工作区需要单独同步。确认工作已完整合入且没有未提交修改，再按实际分支名执行以下命令。

```bash
git switch main
git pull --ff-only origin main
git fetch --prune origin
git branch -d perf/archive-read
```

若本地安全删除被拒绝，先检查 `git log main..perf/archive-read`。保留未合入的工作。需要恢复分支时，从对应 PR 的头提交重新建分支。

## 5. 失败和恢复

1. 编译、安装、回归或三库校验失败时，查看失败步骤和回归差异，对照[测试流程](testing.md)定位问题。修复后提交到 PR 或主分支重新验证。
2. 只有发布失败时，优先在 Actions 中单独重跑失败任务，复用原始产物。检查目标标签、提交、草稿状态和校验文件。已发布版本不覆盖，不移动标签。
3. 如果上传中断留下草稿，先核对草稿与提交，再从同一次构建的产物补齐文件并核验。遇到同名标签指向另一个提交时停止发布，修复后通过新的提交生成新编号。
4. 需要回退部署时先检查 SQL 扩展版本和备份。1.4 已有统计归档视图的数据库不能仅替换为 1.3 的动态库。先在隔离环境验证恢复。
5. 只有清理失败时，已发布的标签和包照常保留。检查分支是否继续开发、权限和保护规则，确认安全后重跑失败的清理任务。手动触发整个工作流只做验证。用 `python3 -B ci/cleanup.py LiukerSun/pg_sensor_compress <正式标签> <完整提交SHA>` 可只读预览候选分支。
