# 企业版 WeKnora 知识库文件上传

普通用户每批最多提交 10 个文件。文件选择、文件夹（含子目录）、拖拽和确认框里追加的文件共用这个额度。一次选 11 个会拦截整批；先选 6 个再追加 5 个，会保留原来的 6 个。系统管理员豁免数量限制，个人空间所有者仍适用。此规则作用于知识库网页上传。

## 从源码构建

企业版 v0.9 的构建输入是准备好 SSO 等企业定制的 WeKnora `frontend/` 源码树。上一代 `vendor/weknora-ui-20260913-r5` 有自己的上传组件。v0.9 的 Vue 源码差异保存在同目录的 `upload-limit.patch`。

从 DeerFlow 仓库根目录运行以下命令，参数指向专用于构建、已经安装锁定依赖的前端源码副本。需要 Git、Python、Node，以及带 Chromium 的 Playwright（可复用 DeerFlow 前端的 `@playwright/test`）。`WK_TEST_BROWSER` 可指定已安装的 Chromium 可执行文件。

```sh
python deploy/enterprise/weknora-ui/build.py /path/to/WeKnora/frontend
```

构建会应用源码补丁，运行原生 Vite 构建，再对生成的 `dist/` 运行浏览器验收。重复构建可复用已打补丁的源码。上游改动导致源码差异无法应用时，构建会在打包前退出；将差异移植到新的上传入口后再运行同一套验收。

企业 v0.9 镜像构建脚本 `release/weknora-v090-upgrade-20261118-r1/build_enterprise_ui_candidate.py` 在打包静态资源前调用这个入口。后续版本若更换构建脚本或再叠加静态资源补丁，应对**最终随镜像交付的网页根目录**再运行一次：

```sh
node deploy/enterprise/weknora-ui/check-upload.cjs /path/to/final-web-root
```

验收从实际 HTML 入口加载知识库页面，通过隔离的 API 响应提供普通用户和系统管理员两种会话，检查提示及实际发出的上传请求数。8 个用例覆盖选文件、含子目录的文件夹、拖拽的 10/11 边界、追加超限和管理员 11 个。测试使用临时文本文件，本地截获全部网络请求。
