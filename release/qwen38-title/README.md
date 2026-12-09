# 普通对话标题使用 Qwen3.8-27B

在 datax-01 上以原发布账号执行。安装时从终端输入 Qwen 接口 Token，发布器通过 Kubernetes Secret 将它提供给 Gateway。普通对话的标题使用独立模型配置 `qwen3.8-27b-title`。

```bash
set -e
sha256sum -c SHA256SUMS
py=/opt/deerflow-tools/bin/python3.12
pkg=gateway-qwen38-title-r3.pyz
"$py" "$pkg" install
kubectl -n deer-flow rollout status deployment/gateway --timeout=12h
"$py" "$pkg" verify
```

R3 核对实际配置文件和当前生效的标题模型，用 Gateway 加载器读取候选配置，再通过标题中间件试调用 Qwen。试调用成功后才提交 Gateway 模板。滚动沿用现有 Deployment 策略。本次现场设置为 `maxSurge=3`、`maxUnavailable=0`。

验收输出为 `QWEN_TITLE_VERIFIED`。回退使用 `"$py" "$pkg" rollback`，随后等待 Gateway 滚动完成。
