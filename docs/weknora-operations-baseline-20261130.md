# WeKnora 运维基线与 SSD 回退

这份记录汇总 2026-11-27 至 2026-11-30 已收到的运行回执。执行维护前，先查当前副本、存储和任务状态。

| 范围 | 最近核实的生产状态 |
| --- | --- |
| PostgreSQL 存储 | 11 月 28 日切换到独立 XFS SSD，沿用原 PV 路径，通过绑定挂载接入。切换后启动检查通过，数据库系统标识、schema 134 和扩展版本匹配。 |
| App 服务 | 11 月 30 日，3 个 Deployment 的 8 个 App 副本统一到 WeKnora R3，8 个服务端点就绪。 |
| PgBouncer | 两个池副本。已核实全局等待上限为 2 秒，元数据别名的覆盖值为 10 秒。 |
| Worker 池 | 六个池为 `core`、`postprocess`、`enrichment`、`maintenance`、`shared`、`wiki`。11 月 30 日核实这六个池的单实例并发均为 64。 |
| R3 第二阶段 | 11 月 30 日最新回执核实了全局 30 份在途上限，扫描批次为 200，继续使用原计划和回执。已受理和结果未确认的文档都计入在途名额。 |

查询执行超时 `SQLSTATE 57014` 与 PgBouncer 等待连接超时 `query_wait_timeout` 需要分开测量。镜像和存储切换已经完成，11 月 30 日仍观察到前台检索 SQL 超时。任何单个采样窗口的连接断开计数都只代表当时窗口中的连接事件。

## SSD 切换核验

在存储节点，用现场确认的路径检查实际绑定和持久挂载。`PG_VOLUME_PATH` 指向 PostgreSQL 使用的宿主机卷目录，`SSD_MOUNT` 指向 SSD 本身的挂载点。

```bash
findmnt -T "$PG_VOLUME_PATH" -o SOURCE,TARGET,FSTYPE
findmnt --fstab --mountpoint "$SSD_MOUNT" -o SOURCE,TARGET,FSTYPE
df -hT "$PG_VOLUME_PATH" "$SSD_MOUNT"
```

在 Kubernetes 管理节点，用当前命名空间、工作负载标签和 App Service 名称核对副本及端点。标签需从现场清单确认。

```bash
kubectl -n "$NAMESPACE" get statefulset,deploy -l "$WEKNORA_SELECTOR"
kubectl -n "$NAMESPACE" get endpointslices \
  -l "kubernetes.io/service-name=$APP_SERVICE" \
  -o 'custom-columns=SLICE:.metadata.name,READY:.endpoints[*].conditions.ready'
```

维护窗口中先确认备份、回退空间、已有副本数和所有写入入口。在线预拷贝仅用于减少停机期间的传输量。如果预拷贝以 `rsync` 退出码 24 结束，表示有文件在拷贝期间消失，必须在停库后做最终同步。

1. 暂停新上传、新恢复投递和队列领取，等待既有任务达到维护边界。按依赖关系停止数据库写入组件、连接池与 PostgreSQL，保留 Redis 中的队列和恢复回执。
2. 用同版本 PostgreSQL 工具只读核对原数据目录的正常停库状态和系统标识。停库后校验同步到确认过的 SSD 暂存目录。最终同步需退出码为 0，源和 SSD 数据都需通过冷校验。
3. 将 SSD 数据绑定到原 PV 路径并保留旧数据目录。启用启动检查，只有正确磁盘和已有 PGDATA 可用时才允许 PostgreSQL 启动。启动前记录开放写入边界，覆盖可能绕过连接池的直连。
4. 启动 PostgreSQL，核对系统标识、schema 和扩展，再恢复池、DocReader 和 App。逐一检查实际 Service 端点，再确认小批量入库和带引用问答。对 `imagePullPolicy: Never` 的工作负载，按运行时镜像身份确认所在节点的 CRI 能看到准确的新旧镜像。

## 回退

**开放写入前。** 确认数据库和写入组件仍停止，并核实 SSD 从未开放写入。恢复原 PV 路径和旧数据目录，完成旧盘冷校验，然后解除 SSD 专用启动检查并按依赖顺序恢复服务。

**开放写入后，或边界状态未知。** 将 SSD 当作最新数据源。再次停写、停库并验证 SSD 的当前数据。把 SSD 上的最新数据离线同步到经核实的旧盘目标，保留原预切换目录。校验旧盘上的新副本后再切回原路径并恢复服务。如果 SSD 已不可读取，按已验证备份和 WAL 恢复流程执行，并记录可恢复到的时间点。直接启动预切换旧副本会丢失切换后的写入。

## 读取恢复进度

把同一操作的计划 JSON 和回执 JSONL 交给只读工具。状态以每份文档最后一个完整回执为准。末尾未完整写入的记录会被标记，适合在 runner 运行时重新读取。

```bash
python3 -I -B release/weknora-operations-baseline-20261130/read-phase2-journal.py \
  "$RECOVERY_PLAN" --journal "$RECOVERY_JOURNAL"
```

- `completed` 统计回执中的已完成文档。`without_receipt` 是计划中暂无回执的文档数，其中可能仍有受保护或待核实的文档。
- `in_flight_receipts` 合计 `accepted` 和 `unknown`。判断实际卡点时，需要用当前数据库状态和完整队列只读回查确认它们是否仍在跑。
- 续跑使用同一计划、同一回执和现有投递锁。先对 `unknown` 做状态回查，加强对已完成文档、当前队列和持久工作记录的保护，再继续投递。
- 比较恢复完成速度时，在间隔已知的两个时间点分别记下已完成数、池等待超时和对应日志覆盖范围。查询阶段、入库阶段和连接池样本分别记录，测试窗口应有可比负载。
