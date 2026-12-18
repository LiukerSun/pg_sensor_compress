# sensor_compress 1.3

[版本目录](../README.md) · [1.3.3 构建](https://github.com/LiukerSun/pg_sensor_compress/releases/tag/v1.3.3) · [升级到 1.4](../1.4/archive-stats.md)

本版支持将普通表绑定到一个时间列。新行照常写入原表，调度器按批把过期数据压缩到同库块表，通过 `*_all` 视图读取完整历史。

- [AI 安装、配置与启用手册](AI_GUIDE.md)
- [使用指南](guide.md)
- [测试流程](testing.md)和[三库实测报告](benchmarks/README.md)
- [构建包、校验与发布](release.md)

历史文档配套 [1.3 源码](https://github.com/LiukerSun/pg_sensor_compress/tree/v1.3.3)。复现本版测试时请检出该标签。
