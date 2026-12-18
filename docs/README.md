# sensor_compress 1.4 文档

[使用与配置](1.4/README.md) · [安装和启用](1.4/AI_GUIDE.md) · [历史查询与升级](1.4/archive-stats.md) · [测试报告](1.4/benchmarks/README.md)

先在目标数据库确认扩展版本。服务器已安装文件时，仍需在目标库执行启用或升级操作。

```sql
SELECT installed_version, default_version
FROM pg_available_extensions
WHERE name = 'sensor_compress';
```
