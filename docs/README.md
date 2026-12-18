# sensor_compress 版本文档

[项目首页](../README.md) · [正式版下载](https://github.com/LiukerSun/pg_sensor_compress/releases)

先连接目标数据库，按已启用的 SQL 扩展版本选择手册。发布标签最后一段是构建序号，例如 `v1.3.3` 对应 SQL 版本 `1.3`。

```sql
SELECT extversion FROM pg_extension WHERE extname = 'sensor_compress';
```

| 版本 | 主要内容 | 安装与使用 | 性能测试 |
| --- | --- | --- | --- |
| [1.4](1.4/README.md) | 历史查询预筛选、压缩块统计、旧块回填 | [AI 手册](1.4/AI_GUIDE.md) · [升级和启用](1.4/archive-stats.md) | [聚合、历史明细和 ClickBench 样本](1.4/benchmarks/README.md) |
| [1.3](1.3/README.md) | 普通表按时间归档，近期保留明细 | [AI 手册](1.3/AI_GUIDE.md) · [使用指南](1.3/guide.md) | [三库写入对照](1.3/benchmarks/README.md) |
| [1.2](1.2/README.md) | 专用导入与时序读数 | [历史测试条件](1.2/README.md#测试条件) | [存储、无损性和查询延迟](1.2/README.md) |

不同版本的报告使用不同负载和存储方式。比较升级收益时，请选同一报告里的对照组。
