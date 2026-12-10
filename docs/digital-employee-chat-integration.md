# 数字员工服务账号接口

`POST /api/v1/integrations/digital-employees/chat` 接收业务系统的问题，同步返回员工本轮回复。一个接入系统使用一个专用 DeerFlow 服务账号。调用方只发送 Bearer API Key，不传平台 Token、用户 ID 或授权开关。

| Gateway 环境变量 | 含义 |
|---|---|
| DIGITAL_EMPLOYEE_CHAT_ENABLED | 默认关闭，显式设为 true 后启用 |
| DIGITAL_EMPLOYEE_CHAT_API_KEY | 业务系统专用 Bearer 密钥，至少 32 字符，使用 Secret |
| DIGITAL_EMPLOYEE_CHAT_SERVICE_USER_ID | 专用 DeerFlow 账号的 UUID |
| DIGITAL_EMPLOYEE_DATALAKE_PLATFORM_TOKEN | 已通过正式数据湖授权流程绑定到此账号的 Token，使用 Secret |
| DIGITAL_EMPLOYEE_DATALAKE_VERIFIED_BINDING | 可选，完成数据湖身份核验后设置为服务账号 UUID、冒号和当前 Token 的 SHA-256 摘要 |
| DIGITAL_EMPLOYEE_CHAT_ALLOWED_AGENT_IDS | 允许调用的已发布员工 name，以逗号分隔 |
| DIGITAL_EMPLOYEE_CHAT_RUN_TIMEOUT_SECONDS | 同步等待时间，默认 600 秒，可设 30 至 600 秒 |

Gateway 每次请求检查服务账号状态。配置固定绑定后，接口使用服务端的 Token 并校验账号和摘要，浏览器重新授权不会改变该接口的绑定。数据湖换发 Token 时，管理员须先核验新 Token 对应的账号，再同时更新服务端 Token 和绑定值并滚动 Gateway。省略固定绑定配置时沿用账号当前的浏览器授权摘要。此机器接口使用员工配置的模型，每轮请求关闭思考、规划和子智能体，启用数据湖工具。模型配置若强制开启思考，仍服从该模型限制。两项工具沿用各自的正式上游凭证。平台依据工具回执作答。服务账号应专用于此接入，勿与浏览器个人工作区共用。

请求示例（将 employee_id 替换为实际员工 name）：

```json
{"employee_id":"team-qa","conversation_id":"oa-session-001","request_id":"oa-001","message":"查询指定油田上月的产量。"}
```

成功响应含 `employee_id`、`conversation_id`、`request_id`、`status: succeeded` 和 `reply`。多轮对话复用会话号，每次调用使用新的请求编号。业务系统负责其终端用户的会话归属；request_id 用于关联记录，超时后请勿自动重发。

错误状态包括 401（无效 API Key）、403（账号被禁用或绑定不匹配）、404（员工不在授权发布范围）、409（同会话正在执行）、502（运行或工具失败）、503（功能未启用或配置缺失）和 504（等待超时）。联调时分别发送结构化问数、文档检索问题，通过 run 元数据的 external_request_id 核对各自的工具回执。正式入口的各层代理需要支持同步等待时间。
