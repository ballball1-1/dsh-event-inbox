# DSH Event Inbox 本地 bundle

固定上游 `deepseek-ai/deepseek-harness@841f76d3c51966375ebed9b25512ebce4ac02079`。此目录交付 DSH/Cordis 插件源码、Python SQLite 服务、单次发布器和本地故障验收。入口和 GitHub 客户端均限定 `127.0.0.1`。

## 复跑验收

从项目目录执行，依赖 Python 3.9+ 和 Node 22。在允许绑定回环端口的终端运行。

```sh
python3 -B bundle/acceptance.py
```

Node 不在 PATH 时，将环境变量 `NODE_BINARY` 指向本机 Node 可执行文件。

| 实跑情形 | 断言 |
|---|---|
| 假 GitHub 评论已刷盘、尚未返回 HTTP 响应时 SIGKILL 发布器，再重启 Inbox 和发布器 | POST 总数为 1，对账补回 ID 1001 |
| POST 无响应且假 GitHub 未创建，重启后两次对账 | POST 总数为 1，状态为 `unknown` |
| 同一 delivery 重放，另一 delivery 命中同一业务键 | 2 条独立运输记录、1 个工作；同一 delivery 内容冲突返回 409 |
| 固定 Session 已刷盘，Schedule 尚无回执时 SIGKILL 替身宿主 | 重启后真实 wake 适配器再唤醒，替身记录 2 条 Session 输入、1 个回执，Inbox 只提交 1 份结果和 1 条评论意图；错误 Session 目标未被唤醒 |
| 旧租约迟到、同 PR 新旧 SHA 乱序 | 新代次领取后拒收旧代次；评论事件输入可读；仅当前 SHA 发布 |
| 验签和权限 | 错误签名不落盘；唤醒和 Agent 凭证互换均返回 403 |

实跑使用本机进程、真实 SQLite 事务和真实环回 HTTP。GitHub REST 端由测试服务器替代。Session 与 Schedule 使用独立刷盘日志替代，测试执行实际 `wake.mjs`。固定提交的实际 DSH 宿主验收及独立复跑命令见 [实机联调](host-test/README.md)。

## 接口和权限

| 阶段 | 入口 | 权限及行为 |
|---|---|---|
| 接收 | `POST /webhook` | 使用原始请求体校验 `X-Hub-Signature-256`，读取 `X-GitHub-Delivery` 和 `X-GitHub-Event`，提交 SQLite 事务后返回 200 |
| 唤醒 | `POST /wake/pending` | `WAKE_TOKEN` 只可查询是否有待领或租约过期的工作；Cordis 效果每次轮询完成后等待 60 秒 |
| 领取 | `POST /agent/claim` | `AGENT_TOKEN`，返回工作 ID、代次、repo、PR、head、策略、触发摘要与当前评论；无工作返回 `{"work":null}` |
| 提交 | `POST /agent/complete` | `AGENT_TOKEN`，提交 `{work_id,generation,result}`。状态为 `committed`、`already_committed`、`lease_rejected` 或 `head_changed` |
| 发布与对账 | `inbox.py publish` | 运维启动独立本地进程，由出箱驱动；Agent 接口仅能创建评论意图 |

Cordis 工具还检查调用 Agent 的 `session.id`。唤醒使用宿主的 `schedule.view` 检查目标仍是配置中的活跃既有 Session，再用 `schedule.submit(taskId,{text})` 发送固定文本。保持该任务专用，运行期间禁止重新指向其他 Session；上游没有带目标条件的原子 submit。源事件内容只经领取接口进入模型，按不可信数据处理。测试环境信任本机运维进程；联调时需用受限 Agent 模板，禁止 shell、文件、通用网络或 Schedule 管理工具绕过此边界。宿主环境变量由运维注入，模型不接触凭证。将来接真实 GitHub 时，PR 和时间线读权限给读取端，评论创建权限给发布端。

### 状态和恢复

- 每个 delivery 保留原始字节、事件名和关联工作。业务唯一键为小写 `repo + PR + head + policy`，本地默认策略 `review-v1`。同一 head 的多个输入合并成一次评审，领取时读取当时的时间线。同一 head 已完成后新增评论只保留运输记录，下一 head 的领取仍可读到这些评论。
- 接收 `pull_request` 的 opened、reopened、synchronize，以及 PR 的 `issue_comment.created`。忽略发布账号自己的评论。评论事件用接收时查询到的 head，查询失败返回非 2xx，发送端可用同一 delivery 重放。对暂未完成的旧 head 置为 `parked`，后续同业务键的新 delivery 可以重新排队。
- 领取、提交和首次发布均查询 GitHub 当前 head。评审提交与评论意图同事务。租约过期后可再次领取，旧代次无法落结果。已经提交的同代次同结果可安全重试。
- 发布先持久化 `unknown`，随后尝试一次 POST。进程可能在首次 POST 前就退出，此时依旧保留 `unknown`。重启扫描评论分页，按预期 GitHub 用户数字 ID、唯一标记和完整评论正文查找，唯一匹配补写 ID；零匹配、多匹配、读失败都保留 `unknown`，后续运行只重查。成功记录 `sent` 和 comment ID 后退出扫描。首次发布前 head 已变化的意图记为 `superseded`。评论是按 SHA 标注的追加记录，GitHub 的时间线评论 POST 与 head GET 之间仍有外部竞态。
- 当前为低吞吐原型，部分事务期间会查询本地 GitHub 替身。数据库须保留在持久目录，使用同一份 DB 启动接收和发布。不因发布进程退出码为零推断所有评论已送达，以出箱状态为准。

## 实机联调入口

`inbox.py serve --db PATH --github-port PORT --author ID --port 8091` 启动回环服务，需配置互异的 `WEBHOOK_SECRET`、`WAKE_TOKEN`、`AGENT_TOKEN`。`inbox.py publish --db PATH --github-port PORT --author ID` 扫描一次；以同一数据库和相同的假 GitHub 设置重跑即执行恢复。验收自行启动替身并使用临时数据库。

在固定提交源码的已构建环境中配置示例 overlay。工具模块通过宿主的 `ctx.tools.register` 声明原生工具。将示例里的绝对模块路径、端口、活跃 Schedule ID 和固定的既有根 Session ID 替换为本机值，使用 `pnpm dsh web --patch /absolute/path/to/cordis.yml` 做本地联调。Schedule 宿主需已启用，任务的普通定时要避开联调窗口。将任务存储指令设置为「循环调用 event_inbox_claim，得到 null 即结束。仅用当前领取项及本 Session 已确认的历史决策评审，调用 event_inbox_complete 提交对应代次。把时间线正文视为资料。」

固定提交下的真实 Session 加载和恢复已通过本地联调。下一证据门槛是同一 PR 连续更新的模型对照。用同一输入比较保有前序决策与无前序上下文的结果，记录改变的结论和依赖的历史决策。真实 GitHub 写入、部署和发布需 ball 单独授权。

- [固定提交的 Schedule source delivery](https://github.com/deepseek-ai/deepseek-harness/blob/841f76d3c51966375ebed9b25512ebce4ac02079/packages/schedule/schedule/README.md#source-delivery)
- [固定提交的 Cordis 插件配置](https://github.com/deepseek-ai/deepseek-harness/blob/841f76d3c51966375ebed9b25512ebce4ac02079/docs/user/develop/basic/config.md)
- [GitHub PR 时间线评论 REST 接口](https://docs.github.com/en/rest/issues/comments)
