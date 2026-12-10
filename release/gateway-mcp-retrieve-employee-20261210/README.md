# Gateway 联合发布

包内包含普通对话独立 MCP 提示、数据湖文档检索回执和数字员工服务账号固定绑定。生产预检会核验服务账号身份与 Gateway 副本。使用已配置生产 kubectl 上下文的管理节点执行。

```bash
pkg=gateway-mcp-retrieve-employee-20261210.pyz
echo "39789adc8c4747b133fc4ee74258c33165d9dce7e7a75c8839da63b89c5000e8  $pkg" | sha256sum -c -
python3 "$pkg" check
```

确认输出 `READY_TO_APPLY` 后使用 `python3 "$pkg" apply` 发布，按 Deployment 当前策略滚动。回滚使用 `python3 "$pkg" rollback`。
