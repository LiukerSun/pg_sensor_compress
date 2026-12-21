# 从开发到发版和分支清理

[返回首页](../../README.md) · [工作流](../../.github/workflows/release.yml) · [运行记录](https://github.com/LiukerSun/pg_sensor_compress/actions/workflows/release.yml) · [正式版下载](https://github.com/LiukerSun/pg_sensor_compress/releases/latest)

| 触发条件 | 构建与正确性检查 | 发布与清理 |
| --- | --- | --- |
| 指向 `main` 的 PR 新建、更新或重开 | 执行 | 跳过 |
| 向 `main` 推送，扩展版本未变 | 执行 | 跳过 |
| 向 `main` 推送，显式提高扩展版本 | 执行 | 成功后发正式版，重新下载并校验通过后清理对应 PR 分支 |
| 手动运行 PostgreSQL 18 CI and release | 执行 | 跳过 |
| 手动运行 [ClickBench](../../benchmarks/clickbench/README.md#github-actions-手动运行) | 构建安装包并单独执行基准 | 跳过 |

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

新增文件要按路径显式 `git add`。改动 SQL 接口或存储格式时，更新控制文件、升级脚本、Makefile 数据清单和升级回归。普通提交保留原版本。准备发布时，在一次提交中提高 `default_version`，提供从上一版升级到该版本的 SQL 脚本、安装清单和对应版本文档。

## 2. 测试与性能分析

在 Linux x86-64 的 Docker 环境按[测试流程](testing.md#2-每次提交的自动检查)运行。脚本仅打包已提交的 HEAD。没有本地 Docker 时，推送分支并创建 PR，Actions 会在临时环境运行相同检查。

```bash
out=$(mktemp -d)
bash ci/check.sh "$out"
(cd "$out" && sha256sum -c SHA256SUMS)
git push -u origin HEAD
gh pr create --base main --web
gh pr checks --watch
```

PR 中说明变更、预期收益和风险。自动检查包括编译、安装、流程单测、十二组 SQL 回归、归档读回及三库小样本字段一致性。发布使用通过检查的同一份安装包。

性能测量独立于发布。需要数据时，手动运行 [ClickBench](../../benchmarks/clickbench/README.md#github-actions-手动运行)，核对原生与压缩查询的结果、耗时和空间。报告随该次基准运行单独保存。

## 3. 合并和发布

核对 PR 最新提交和检查结果。只有推送到 `main` 时控制文件中的版本号高于推送前，才会在检查成功后发布。使用 GitHub 的合并提交方式。保留开发分支，直到正式包校验成功。仓库设置中的合并即删分支应保持关闭。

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

- 从 `1.6.1` 起，SQL 扩展、源码包名和安装包名使用 `sensor_compress.control` 中明确设置的三段版本号。Git 标签为 `v1.6.1`。构建次数、PR 和手动测试都不会改变版本号。
- 旧发布 `v1.6.20` 对应 SQL 扩展 `1.6`，末尾的 20 是旧构建序号。旧标签保留。下载时以 GitHub 的 Latest 发布为准，按标签数字排序会把旧标签排在前面。
- Debian 的 Version 字段从 `1:1.6.1` 起保留 epoch `1:`，让包管理器将它视为 `1.6.20` 的升级。SQL 版本、Git 标签与文件名不含 epoch。
- 每次发布都提供 Debian 13 amd64 的 PostgreSQL 18 安装包、对应提交的 PGXS 源码压缩包和 `SHA256SUMS`。`build.json` 记录完整提交号和包版本，与安装包及源码一起计入校验清单。校验任务使用实际生成的安装包跑测试。发布任务下载同一份产物，校验通过后上传，再从 GitHub 下载核对。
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

[清理脚本](../../ci/cleanup.py)仅在 `main` 的发布任务成功后自动执行。先核对正式标签、发布提交、安装包和构建记录，再查这个提交唯一对应的已合并 PR。

- 只清理同仓库、目标为 `main` 的分支。建议使用 `codex/`、`feat/`、`fix/`、`perf/`、`ci/`、`test/` 或 `docs/` 前缀。另支持 `feature/`、`hotfix/`、`refactor/`、`build/`、`chore/`、`dev/`。后缀使用英文字母、数字、点、下划线、连字符和斜杠。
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
3. 如果上传中断留下草稿，先核对草稿与提交，再从同一次构建的产物补齐文件并核验。遇到同名标签指向另一个提交时停止发布，核对已有发布后显式提高扩展版本。
4. 需要回退部署时先检查 SQL 扩展版本和备份。1.4 已有统计归档视图的数据库不能仅替换为 1.3 的动态库。先在隔离环境验证恢复。
5. 只有清理失败时，已发布的标签和包照常保留。检查分支是否继续开发、权限和保护规则，确认安全后重跑失败的清理任务。手动触发整个工作流只做验证。用 `python3 -B ci/cleanup.py LiukerSun/pg_sensor_compress <正式标签> <完整提交SHA>` 可只读预览候选分支。
