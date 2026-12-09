# 沙箱节点扩容与预热池

适用于 R4 全局预热池。将 `site.example.json` 复制为 `site.json`，填入本环境的节点、地址、Kubernetes context、运维账号、镜像引用和已核验的归档大小及摘要。示例中的地址和零值摘要仅用于展示格式。配置文件不需要口令或 Token。

1. 在镜像源节点运行 `bash preload.sh`。它向两台新节点复制归档，在导入前检查空间，导入后核对 CRI 镜像身份。源节点和管理节点使用同一份站点配置。
2. 在管理节点运行 `python3 accept_nodes.py`。两台新节点保持禁止调度，临时 Pod 验证 DNS、共享卷、沙箱命令和 PPT Host 健康状态。输出目录中的 `RESULT.json` 用于下一步。
3. 确认启用时执行 `python3 expand_nodes.py --apply /path/to/RESULT.json`。用 `python3 expand_nodes.py --observe` 查看节点上的沙箱分布。
4. 用 `python3 sandbox-pool-target-230.py apply` 把共享容量目标从 170 提到 230，使用 `status` 核对。普通沙箱也计入容量。将脚本与 `release_site.py` 放在同一目录。
5. 用 `python3 sandbox-pool-preparing-4.py apply` 将同时处于 preparing 的上限从 2 提到 4。`status` 核对实际控制器，`restore-two` 恢复原并发限制。

`python3 run-sandbox-usage.py --out /path/to/private-report` 从北京时间 2026-12-07 起分批读取 run 和工具事件，可使用同一目录续跑。此只读工具使用当前 kubectl context，执行前核对目标集群。输出按记录到的工具证据统计，缺失或无法解析的事件会影响覆盖率。
