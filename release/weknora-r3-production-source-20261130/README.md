# WeKnora v0.9 R3 生产源码

2026-11-30 的滚动回执连续两次确认 8 个 App 副本使用同一 R3 镜像，8 个服务端点就绪。R3 的生产镜像摘要为 `sha256:665b9e7bcc43de36bddfac5393daa8413781140ae216bf0243b56a43c1e66396`。镜像统一后仍有前台知识库检索语句超时，真实问答验收需要独立记录。

## 源码与镜像关系

- `excel/` 保存离线 Excel 的八个源码和合成测试文件、两个 Python 运行文件及 `excel/SOURCE.json`，后者锁定完整 Excel 父版的 4,129 个文件。`.xls` 和多工作表 `.xlsx` 解析使用固定版本的本地解析器。三份依赖 wheel 通过 `source-lock.json` 中的摘要核对。
- `r3/overlay/` 保存实际打包的 Go 覆盖文件和 Go overlay 映射。原生 V4.1 adapter 和测试与 `excel-v41` 父镜像逐字节相同。其余文件包含后台池等待的有界、带抖动延迟重试，以及失败或滞留文档的受保护重解析。接口拒绝已完成文档、已变化的版本和有已有工作证据的请求。
- `source-lock.json` 记录 Excel、`excel-v41` 和 R3 的源码摘要。OCI 层校验以 `excel-v41` 为父镜像并核对 R3 新增的末层。分批发布时的回退镜像属于另一个记录维度。
- `acceptance.json` 记录封存的 ARM64 源码测试、合成数据上的验收和脱敏生产就绪回执。归档由运行报告和发布记录投影生成。

## 离线校验

在仓库根目录运行以下命令核对 Git 中的覆盖字节、源码摘要和继承关系。

```bash
python release/weknora-r3-production-source-20261130/verify.py
```

用完整封存的 Excel 源码和两份离线 OCI 包进一步核对所有父版文件及镜像层。三个输入由发布存档提供。

```bash
python release/weknora-r3-production-source-20261130/verify.py \
  --excel-source /path/to/sealed-excel-source \
  --archives /path/to/excel-v41.oci.tar /path/to/r3.oci.tar
```

复跑原构建测试需要摘要中记录的 Linux ARM64 Go 工具链、封存源码、固定依赖缓存、CGO 和 AnyDoc 构建输入。将封存源码只读挂载到 `/src`，将 `r3/overlay/` 挂载到 `/adaptation`，在 `/src` 运行原测试过滤条件。

```bash
GOPROXY=off GOTOOLCHAIN=local GOEXPERIMENT=nodwarf5 \
  GOFLAGS='-mod=readonly -p=2 -overlay=/adaptation/overlay.json' \
  go test -count=1 -timeout 180s -tags anydoc \
  -run 'TestStalledUpload|TestReparseKnowledge|TestCancelKnowledgeParse|TestPoolWait' \
  ./internal/application/repository ./internal/application/service \
  ./internal/handler ./internal/router
```

这份归档提供源码字节和现有 OCI 包的校验。生产切换、SSD 运维、Worker 配置和知识库搜索调优保留各自的验收记录。
