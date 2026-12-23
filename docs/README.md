# sensor_compress 文档

[1.8.10 配置与升级](1.8.10/README.md) · [ClickBench 实测](1.8.10/benchmarks/README.md) · [1.8.9 文档](1.8.9/README.md) · [1.8.8 文档](1.8.8/README.md) · [1.8.7 文档](1.8.7/README.md) · [波形与生命周期](1.8.7/benchmarks/lifecycle.md) · [1.8.6 文档](1.8.6/README.md) · [1.8.5 文档](1.8.5/README.md) · [1.8.4 文档](1.8.4/README.md) · [1.8.3 文档](1.8.3/README.md) · [1.8.2 文档](1.8.2/README.md) · [1.8.1 文档](1.8.1/README.md) · [1.8.0 文档](1.8.0/README.md) · [1.7.0 文档](1.7.0/README.md) · [1.6.1 文档](1.6.1/README.md) · [历史版本](../README.md#历史文档)

先在目标数据库确认扩展版本。服务器已安装文件时，仍需在目标库执行启用或升级操作。

```sql
SELECT installed_version, default_version
FROM pg_available_extensions
WHERE name = 'sensor_compress';
```
