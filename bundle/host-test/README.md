# 固定版本 DSH 实机联调

2026-12-03 在 macOS arm64 用 Node 24.22.3 验证。上游源码为 `deepseek-ai/deepseek-harness@841f76d3c51966375ebed9b25512ebce4ac02079`，运行前检查了完整 SHA 和上游跟踪文件无差异。

## 复跑

准备 Node 24.22.3（含对应的 Node-API 开发头文件）、pnpm 11.28.5、C 编译器和 Python 3.9+。在当前项目内创建独立上游检出。下面的命令用于新的检出，已有同版本检出可直接执行后半段。

```sh
mkdir -p .local-dsh
git init .local-dsh/upstream
git -C .local-dsh/upstream fetch --depth 1 https://github.com/deepseek-ai/deepseek-harness.git 841f76d3c51966375ebed9b25512ebce4ac02079
git -C .local-dsh/upstream checkout --detach 841f76d3c51966375ebed9b25512ebce4ac02079
(
  cd .local-dsh/upstream
  pnpm install --frozen-lockfile
  node native/system/scripts/build.ts --host-addon-only
)
python3 -B bundle/host-test/run.py .local-dsh/upstream
python3 -B bundle/acceptance.py
```

若要直接验收通过 `install.sh` 从 GitHub 安装出来的 `event-inbox` profile（由 DSH 原生 bundle 层加载 `wake.mjs` 与 `tools.mjs`，不通过 `--patch` 注入），在干净测试安装目录上运行：

```sh
python3 -B <Bundle>/bundle/host-test/run.py .local-dsh/upstream --installed <测试安装目录>
```

验收通过时输出各阶段的 `DSH_HOST_PASS`。如 Node 不在 PATH，可用 `NODE_BINARY` 指定本机可执行文件。

已验证的 SDK 源码方式使用本机编译的 `system.node`，无需构建 Web UI。

## 实跑断言

| 阶段 | 结果 |
|---|---|
| 创建 | 真 DSH 进程通过 `schedule_create` 建立既有固定 Session 的活跃任务。准备阶段模型请求只提供 `schedule_create`。 |
| 领取与提交 | 新 DSH 进程从同一目录读取 Schedule 和 Session。真实 `Schedule.submit` 唤醒 `event-inbox-fixed`，模型替身看到原始唤醒，领取假 GitHub 时间线后提交代次 1。评审和恢复阶段只提供领取、提交两个工具。另一 Session 调用两个工具均收到固定 Session 权限错误。 |
| 恢复 | 第三个真实 DSH 进程恢复原 Session。模型请求携带此前唤醒与提交记录。恢复前后的任务 ID 和 `lastDelivery` 完全相同，目标仍是固定 Session，任务仍为活跃。 |
| 发布 | 假 GitHub 将评论刷盘后，发布器在无 HTTP 回执时被 SIGKILL。重启后重放 delivery，只有 1 条运输记录、1 个已接受结果、1 次 POST。出箱最终为 `sent`，补回评论 ID `1001`。 |
| 故障回归 | 上轮四组验收同时通过，覆盖查无匹配保持 `unknown`、同 delivery 重放、旧代次和新旧 SHA 乱序，以及刷盘缺 Schedule 回执的替身场景。 |

每轮生成独立的 `.local-dsh/run-*`，保留 logs、SQLite、假 GitHub 刷盘记录和真实 DSH 存储。测试只给宿主传入必要环境变量，模型与假 GitHub 端口由操作系统随机分配在回环地址上。模型替身回传确定性工具调用，权限由真实 DSH 注册表和工具入口执行。测试阶段的工具 allowlist 来自 `policy.mjs`，普通业务 Session 需在其实际宿主配置中另行启用相应的受限工具面。

Schedule 记录在该目录的 `review-schedule.json` 和 `restore-schedule.json`，恢复断言直接比较两份回执。真实客户端采用 SDK profile；进程切换使用正常关闭、重新启动，SIGKILL 注入针对发布器。真实 Schedule 在 Session flush 后尚未来得及写回执的崩溃窗口仍以第一轮替身验收为证。真实模型对同一 PR 的历史上下文对照留待下一阶段。

- [固定提交的上游 SDK 重启验收](https://github.com/deepseek-ai/deepseek-harness/blob/841f76d3c51966375ebed9b25512ebce4ac02079/apps/cli/tests/profiles/sdk/schedule-resume.e2e.ts)
