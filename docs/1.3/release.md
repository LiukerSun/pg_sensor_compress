# 构建、校验和发布

[返回首页](../../README.md) · [工作流](../../.github/workflows/release.yml) · [运行记录](https://github.com/LiukerSun/pg_sensor_compress/actions/workflows/release.yml) · [正式版下载](https://github.com/LiukerSun/pg_sensor_compress/releases/latest)

| 触发条件 | 构建、安装与测试 | 发布 |
| --- | --- | --- |
| 指向 `main` 的 PR 新建、更新或重开 | 执行 | 跳过 |
| 向 `main` 推送，包括合并 PR | 执行 | 成功后自动创建正式版 |
| 在 Actions 页面手动运行 | 执行 | 跳过 |

每次 push 构建该次推送的最终提交。一次推送包含多个提交时只产生一个构建。发布目标为触发时记录的提交 SHA。校验任务只读仓库，发布任务单独获得写入 Release 的权限。使用 GitHub 自动提供的令牌，无需生产数据库、服务器地址或 SSH 密钥。

## 版本与文件

- 安装版本来自 `sensor_compress.control`。发布标签为 `v<扩展版本>.<工作流运行序号>`，例如 `v1.3.42`。PR 和手动检查也会消耗序号，失败会留空号。重新执行同一次运行沿用原序号。
- 包版本示例为 `1.3.42`。SQL 扩展版本仍是 `1.3`，不需要每次构建都执行 SQL 升级。
- 每次发布都提供 Debian 13 amd64 的 PostgreSQL 18 安装包、对应提交的 PGXS 源码压缩包和 `SHA256SUMS`。校验任务使用实际生成的安装包跑测试。发布任务下载同一份产物，校验通过后上传，再从 GitHub 下载核对。
- 单次构建的 Actions 产物保留 14 天。正式版通过 [GitHub Releases](https://github.com/LiukerSun/pg_sensor_compress/releases) 保存。历史性能试验附件只随首个 1.3 正式版提供，不随每次自动发布更新。

## 下载和安装

以下命令在有仓库读取权限的环境中执行。先用 `gh auth status` 确认 GitHub CLI 已登录。用一个新的下载目录，避免与其他版本混用。

```bash
repo=LiukerSun/pg_sensor_compress
tag=$(gh release view -R "$repo" --json tagName --jq .tagName)
out=$(mktemp -d)
gh release download "$tag" -R "$repo" -D "$out" \
  -p '*.deb' -p '*.tar.gz' -p SHA256SUMS
cd "$out"
sha256sum -c SHA256SUMS
dpkg-deb -I ./*.deb
```

校验全部通过后再使用。Debian 安装包要求发行版标准目录的 PostgreSQL 18。先确认 `pg_config --version`、`pg_config --pkglibdir` 和 `pg_config --sharedir` 属于目标实例。自定义安装前缀、其他系统或架构使用源码包，按[编译说明](AI_GUIDE.md#2-安装服务器文件)指定对应的 PG_CONFIG。

```bash
sudo apt-get install ./postgresql-18-sensor-compress_*.deb
```

安装只准备数据库服务器文件。连接目标数据库确认版本和路径，首次启用或升级按[启用手册](AI_GUIDE.md#3-启用或升级扩展)执行。发布过程不连接业务服务器，也不替用户升级已部署的数据库。

## 失败和恢复

1. 编译、安装、回归或三库校验失败时，查看失败步骤和回归差异，对照[测试流程](testing.md)定位问题。修复后提交到 PR 或主分支重新验证。
2. 只有发布失败时，优先在 Actions 中单独重跑失败任务，复用原始产物。检查目标标签、提交、草稿状态和校验文件。已发布版本不覆盖，不移动标签。
3. 如果上传中断留下草稿，先核对草稿与提交，再从同一次构建的产物补齐文件并核验。遇到同名标签指向另一个提交时停止发布，修复后通过新的提交生成新编号。
4. 需要回退部署时先检查 SQL 扩展版本和备份。1.3 已有普通表归档对象的数据库不能仅替换为 1.2 的动态库。先在隔离环境验证恢复。
