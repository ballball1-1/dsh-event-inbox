# DSH Event Inbox

一个面向 DeepSeek Harness 的本地源码原型。它把 GitHub PR 事件和时间线评论送入持久 Inbox，由 Schedule 唤醒固定 DSH Session。Session 领取工作并提交评审，独立发布器根据出箱将评审写回 PR 时间线。本项目是独立原型。

## 运行形态

- [Cordis overlay 示例](bundle/cordis/cordis.example.yml) 将唤醒适配器和领取、提交工具装入 DSH。上游固定为 `deepseek-ai/deepseek-harness@841f76d3c51966375ebed9b25512ebce4ac02079`。
- [Inbox 服务](bundle/inbox.py) 独立运行在本地回环地址。Webhook 验签并提交 SQLite 事务后返回成功。评审结果与评论意图同事务提交。
- 同一个 Python 入口的 `publish` 子命令扫描一次出箱。首个 POST 的结果不明时，重启后按标记、作者和完整正文对账。缺少唯一匹配则保留 `unknown`。
- [接口文档](bundle/README.md) 说明凭证、状态、启动参数和恢复行为。安装形态为源码与配置联调，尚未验证一键安装。

## 复跑与验收边界

用 Python 3.9+ 和 Node 22 或更新版本运行假 GitHub 故障验收。

```sh
python3 -B bundle/acceptance.py
```

固定提交的 DSH SDK 实机复跑需要上游检出、Node 24.22.3、pnpm 11.28.5 和 C 编译器。运行命令及依赖准备见 [实机联调说明](bundle/host-test/README.md)。

```sh
python3 -B bundle/host-test/run.py .local-dsh/upstream
```

已验证真实 DSH SDK 进程加载 Cordis 插件、阶段工具面、固定 Session 权限和正常重启后恢复 Session 历史与 Schedule 回执。GitHub 和模型使用回环替身。发布器在假 GitHub 落盘、响应返回前被杀，重启后仅一条 POST，评论 ID 由对账补回。Session 刷盘后尚未写入 Schedule 回执的崩溃窗口只在替身验收中覆盖。

## 权利与来源

项目源码未声明新的许可证。[DeepSeek Harness 的 MIT 许可原文](third-party/DeepSeek-Harness-MIT.txt) 随仓库保留，用于标明 `bundle/host-test/driver.mjs` 中参考其 SDK 测试的模型响应帧和进程启动示例的上游授权范围。DeepSeek Harness 源自其官方仓库，本项目未包含上游检出。

- [DeepSeek Harness 固定版本与许可来源](https://github.com/deepseek-ai/deepseek-harness/tree/841f76d3c51966375ebed9b25512ebce4ac02079)
