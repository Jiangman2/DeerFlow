# 油气日报 2.2.9 生产源码归档

2026-11-27 的生产回执确认已安装 `2.2.9-portable`，发布后从普通沙箱挂载读回相同的源码摘要并通过运行资格校验。实际定时报告生成和业务消息送达仍需单独验收。

`payload/` 收录相对 GitHub 正式分支 2.1.8 的 17 份增量。其余 98 份相同文件由现有 2.1.8 Git 对象提供。`SOURCE.json` 锁定安装包和全部 116 份文件，包括原包的公众号封面。封面无需参与运行，在此仅保留文件摘要。历史版继续从 `skills/public/energy-market-daily` 验证，2.2.9 脱离生产安装器独立校验。

## 本地校验与还原

```bash
python release/energy-portable-2.2.9-source-20261130/verify.py
```

追加 `--output /path/to/new-directory` 生成含 115 份文件的可运行源码副本。需要恢复完整安装目录时，追加 `--cover /path/to/original-cover.jpg` 提供封面原件。校验器只在源文件摘要全部匹配后写入新目录。

已安装版增加新闻历史处理，保留旧版发布回执校验，更新油气日报呈现及运费缺数时的参考日期说明。`acceptance.json` 记录安装回执和本地合成测试结果。
