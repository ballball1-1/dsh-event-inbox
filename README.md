# DSH Event Inbox

面向 DeepSeek Harness 的本地源码原型与原生 GitHub bundle。它把 GitHub PR 事件和时间线评论送入持久 SQLite Inbox，由 Schedule 唤醒固定 DSH Session；Session 通过原生 Cordis 工具领取工作并提交评审，独立发布器根据出箱将评论写回 PR 时间线。本项目为独立原型，非官方仓库，当前仅限本地回环（`127.0.0.1`）验收。

## 架构与安装形态

- **原生 DSH Bundle**（[package.json](package.json)、[cordis.patch.yml](cordis.patch.yml)）：声明 `"dsh": { "bundle": { "patch": "./cordis.patch.yml" } }` 与 `"engines": { "dsh": "0.2.3-alpha.3" }`，固定适配 `deepseek-ai/deepseek-harness@841f76d3c51966375ebed9b25512ebce4ac02079`。插件为纯 ESM（`bundle/cordis/wake.mjs`、`bundle/cordis/tools.mjs`），无 npm 运行时依赖、无 `prepare` 构建脚本，可通过 `dsh plugin add --ignore-scripts` 直接从 GitHub 安装，无需 pnpm `allowBuilds`。
- **独立本地 Inbox 与发布器**（[bundle/inbox.py](bundle/inbox.py)）：随同一 GitHub bundle 一起安装到 `<Bundle>/bundle/inbox.py`，仅依赖 Python 3.9+ 标准库（含 `sqlite3`），监听 `127.0.0.1`。Webhook 验签并提交 SQLite 事务后返回 200；评审结果与评论意图同事务提交；`publish` 子命令扫描一次出箱，首次 POST 结果不明时按作者 ID、唯一标记与完整正文对账，无唯一匹配则保持 `unknown`。
- **接口、状态与恢复细节**：见 [bundle/README.md](bundle/README.md) 与 [bundle/host-test/README.md](bundle/host-test/README.md)。

## 受支持环境与前提

- **已验证环境**：macOS arm64，Node `24.22.3`，pnpm `11.28.5`，Python `3.9.6`（含 `sqlite3`），Git `2.54.0`，POSIX `sh`，`curl`。
- **前提工具**：
  - `dsh` CLI 版本 `0.2.3-alpha.3`（对应上游提交 `841f76d3c51966375ebed9b25512ebce4ac02079`）。若本机未全局安装 `dsh`，而是从固定上游源码检出运行，可用 `DSH_BIN` 指向一个可执行包装脚本（见下方说明）。
  - Node `24.22.3` 及以上（Node 24 系列）、pnpm（`dsh plugin` 调用）、Python `3.9+`（带 `sqlite3`）、`git`、`curl`（访问公开 GitHub）。
- **尚未验证**：Linux、Windows（`install.sh` 依赖 POSIX `sh`）以及打包版全局 `dsh` 二进制安装形态。

### 使用固定上游源码检出作为 `DSH_BIN`

若按 [bundle/host-test/README.md](bundle/host-test/README.md) 准备了上游源码检出，可创建一个局部可执行包装脚本并导出 `DSH_BIN`（不改动全局 `PATH` 或用户现有 `~/.dsh`）：

```sh
cat > /tmp/dsh-841f76d3 <<'EOF'
#!/bin/sh
UPSTREAM=/path/to/deepseek-harness
export TSX_TSCONFIG_PATH="$UPSTREAM/apps/cli/tsconfig.json"
exec node --import "$UPSTREAM/node_modules/tsx/dist/esm/index.mjs" "$UPSTREAM/apps/cli/src/bin.ts" "$@"
EOF
chmod +x /tmp/dsh-841f76d3
export DSH_BIN=/tmp/dsh-841f76d3
```

## 从 GitHub 安装（隔离环境）

安装默认无提权（`umask 077`），始终写入独立的 `<安装目录>/dsh-home` 与 `<安装目录>/agents`，**不会修改用户现有 `DSH_HOME`（如 `~/.dsh`）或其他 profile**，也不会覆盖已有非托管目录或符号链接。请始终固定完整的 40 位小写 GitHub commit SHA（从本仓库 `main` 分支获取）。

### 方式一：单命令一键安装脚本（推荐）

先下载审阅再执行：

```sh
COMMIT=<40位小写GitHub提交SHA>
curl -fsSL "https://raw.githubusercontent.com/ballball1-1/dsh-event-inbox/$COMMIT/install.sh" -o install.sh
sh install.sh "$COMMIT" ./dsh-event-inbox-env
```

或直接单命令执行：

```sh
COMMIT=<40位小写GitHub提交SHA>
curl -fsSL "https://raw.githubusercontent.com/ballball1-1/dsh-event-inbox/$COMMIT/install.sh" | sh -s -- "$COMMIT" ./dsh-event-inbox-env
```

安装完成后会输出 `DSH_HOME`、`Profile=event-inbox`、`Bundle` 路径和持久数据目录 `Data`（`<安装目录>/data`）。

### 方式二：直接调用 DSH 原生 GitHub Bundle 契约

`install.sh` 内部即调用固定 DSH 的原生命令；如需手工执行，在隔离目录中运行：

```sh
COMMIT=<40位小写GitHub提交SHA>
ROOT="$PWD/dsh-event-inbox-env"
mkdir -p "$ROOT/data"
DSH_HOME="$ROOT/dsh-home" DSH_TELEMETRY_DISABLED=1 dsh --profile event-inbox --from-default-profile sdk --dump-config >/dev/null
DSH_HOME="$ROOT/dsh-home" DSH_TELEMETRY_DISABLED=1 dsh plugin --profile event-inbox add \
  "github:ballball1-1/dsh-event-inbox#$COMMIT" --ignore-scripts --store-dir "$ROOT/pnpm-store"
DSH_HOME="$ROOT/dsh-home" DSH_TELEMETRY_DISABLED=1 dsh --profile event-inbox --dump-config
```

### 重复运行、升级与失败恢复

- **重复运行（同一 SHA）**：幂等退出（返回 0），保留 `<安装目录>/data`、`<安装目录>/agents` 及 `<DSH_HOME>/profiles/event-inbox/cordis.patch.yml`。
- **原地升级（同一托管目录 + 新 SHA）**：不重置 profile，先备份 `package.json` 与 `pnpm-lock.yaml`，再执行 `dsh plugin --profile event-inbox add github:...#<新SHA> --ignore-scripts`。用户自定义 `cordis.patch.yml`、`data/` 及既有 Session/Schedule 全部保留；若升级失败，自动恢复原清单并保留上一可用版本。
- **失败恢复（首次安装中断）**：首次安装中途失败会在 `<安装目录>` 保留 `.installing` 标记与 `<DSH_HOME>/profiles/event-inbox/.plugin-manager/logs/` 诊断日志；使用同一目录重跑 `install.sh` 即可恢复。非 `install.sh` 创建的既有目录或符号链接会被拒绝且不做任何修改。

## 安装后的必填本地配置

安装后，bundle 的两个 Cordis 行在未提供环境变量时默认处于 `disabled: true`，可安全启动并先创建固定根 Session 与活跃 Schedule 任务。运行前需配置以下本地项（所有通信仅限 `127.0.0.1`）：

1. **三组互异的本地凭证（通过环境变量注入，勿写入仓库或模型上下文）**：
   - `WEBHOOK_SECRET`：本地 Inbox 验证 `X-Hub-Signature-256`。
   - `WAKE_TOKEN`：Cordis 唤醒插件访问 `/wake/pending`。
   - `AGENT_TOKEN`：Cordis 工具访问 `/agent/claim` 与 `/agent/complete`。
2. **启动独立本地 Inbox 与单次发布器**（`<Bundle>` 为安装输出的 `Bundle=` 路径）：
   ```sh
   WEBHOOK_SECRET='replace-webhook-secret' \
   WAKE_TOKEN='replace-wake-token' \
   AGENT_TOKEN='replace-agent-token' \
   python3 -B "<Bundle>/bundle/inbox.py" serve \
     --db "<安装目录>/data/inbox.sqlite" \
     --github-port <本地假GitHub端口> \
     --author <发布账号数字ID> \
     --port 8091

   # 独立运维进程单次扫描出箱并发布/对账（同样数据库与假 GitHub 参数）
   python3 -B "<Bundle>/bundle/inbox.py" publish \
     --db "<安装目录>/data/inbox.sqlite" \
     --github-port <本地假GitHub端口> \
     --author <发布账号数字ID>
   ```
3. **激活已安装的 DSH `event-inbox` profile**：
   - 必填环境变量：`DSH_INBOX_PORT`（默认 `8091`）、`DSH_INBOX_SESSION_ID`（固定根 Session ID，启用工具行）、`DSH_INBOX_SCHEDULE_ID`（目标指向该固定 Session 的活跃 Schedule ID，与 `DSH_INBOX_SESSION_ID` 同时设置时启用唤醒行），以及 `AGENT_TOKEN`、`WAKE_TOKEN`。
   - 如需持久化端口/ID 覆盖，可在 `<DSH_HOME>/profiles/event-inbox/cordis.patch.yml` 按行 `id`（`dsh-event-inbox-wake`、`dsh-event-inbox-tools`）覆盖，升级时会被保留；凭证仍应保持由环境变量注入。
   - 评审阶段应在宿主/Agent 配置中限制工具面仅开放 `event_inbox_claim` 与 `event_inbox_complete`，避免 shell/文件/通用网络/Schedule 管理工具绕过边界。

## 快速验收

安装完成后，可在独立测试安装目录中按需执行以下三层本地验收（全回环，不写真实 GitHub）：

1. **检查 DSH 配置层加载**：
   ```sh
   DSH_HOME="<安装目录>/dsh-home" DSH_TELEMETRY_DISABLED=1 dsh --profile event-inbox --dump-config
   ```
   确认输出包含 `# == dsh-event-inbox` 及 `dsh-event-inbox-wake`、`dsh-event-inbox-tools`。
2. **运行已安装 bundle 的假 GitHub 故障验收**（Python 3.9+ 与 Node 22+；若 `node` 不在 `PATH` 可设 `NODE_BINARY`）：
   ```sh
   python3 -B "<Bundle>/bundle/acceptance.py"
   ```
3. **运行已安装 `event-inbox` profile 的真实 DSH SDK 端到端联调**（仅对干净测试安装目录执行，需固定上游检出 `<upstream>` 与已编译 `system.node`）：
   ```sh
   python3 -B "<Bundle>/bundle/host-test/run.py" <upstream> --installed "<测试安装目录>"
   ```

源码检出目录的直接复跑命令见 [bundle/host-test/README.md](bundle/host-test/README.md)。

## 验收边界与剩余限制

- 已实机验证：从公开 GitHub 通过 `install.sh` 与原生 `dsh plugin add` 安装、重复运行、原地升级与失败恢复；真实 DSH `0.2.3-alpha.3` SDK 进程直接加载已安装的 `event-inbox` profile（无需手工 `--patch` 注入 `wake.mjs`/`tools.mjs`）、阶段工具面、固定 Session 权限、正常重启后恢复 Session 历史与 Schedule 回执，以及发布器 SIGKILL 后重启对账补回评论 ID `1001`。
- 替身与未覆盖边界：GitHub REST 与模型端均使用本地回环替身；真实 Schedule 在 Session 刷盘后尚未写回执的崩溃窗口仍仅在 `acceptance.py` 替身验收中覆盖；真实模型连续 PR 更新对照、真实 GitHub 写入、Linux/Windows 平台验证及生产部署均不在当前范围内。

## 权利与来源

项目源码未声明新的许可证。[DeepSeek Harness 的 MIT 许可原文](third-party/DeepSeek-Harness-MIT.txt) 随仓库保留，用于标明 `bundle/host-test/driver.mjs` 中参考其 SDK 测试的模型响应帧和进程启动示例的上游授权范围。DeepSeek Harness 源自其官方仓库，本项目未包含上游检出。

- [DeepSeek Harness 固定版本与许可来源](https://github.com/deepseek-ai/deepseek-harness/tree/841f76d3c51966375ebed9b25512ebce4ac02079)
