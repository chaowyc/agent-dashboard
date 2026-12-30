# 飞书桥的原生 Agent 接入

> 📱 **首次配置飞书 / Lark 机器人？** 请先阅读手把手完整指南：**[`docs/FEISHU_SETUP.zh-CN.md`](../../docs/FEISHU_SETUP.zh-CN.md)**（[English Guide](../../docs/FEISHU_SETUP.md)），使用 `python3 integrations/feishu/bootstrap.py` 一键部署 `~/.gemini/feishu_bridge` 并完成手机配对。

这不是新的机器人。扩展安装到 `~/.gemini/feishu_bridge/bridge_lib`（可由 `bootstrap.py` 从内置 `integrations/feishu/runtime/` 一键初始化），使用统一配对、白名单、会话编号、焦点、驾驶舱和汇报。Codex 和 DeepSeek 不经过 iTerm2、tmux 或模拟键盘。

| 能力 | Codex | DeepSeek Harness Desktop |
| --- | --- | --- |
| 会话来源 | 活跃 writer flock、只读线程索引、已校验 UUID 的根会话 rollout | 当前 Host 暴露的已加载根 Agent；插件未加载时不显示 |
| 消息 | `codex queue --thread UUID`，不恢复离线线程 | 原生 `sessionController.prompt` 队列，不按工作区猜测 |
| `/report`、焦点卡、历史、`/raw` | 展示近期公开对话、工具类别；状态从公开事件推断 | 状态来自 Host，展示公开文本和工具名 |
| `/stop` | 本地 app-server 按 thread ID + 正在运行的 turn ID 中断；不可确认则报错 | 原生 `sessionController.cancel` 只作用于选中的会话 |
| `/ok`、`/no` 和审批按钮 | 本机处理 | 本机处理 |

“入队”不等于已经执行。超时表示没有收到确认，不会自动重发、改发其他 Agent 或回退到按键。如果外部 Agent 需要审批，请在该 Agent 界面核对具体请求；飞书不将一个不带请求身份的旧按钮解释为批准新请求。`/new`、AGY Stop hook 和 AGY Remote 隧道不用于新建或控制外部 Agent。

所有新发或原地更新的交互卡片（包括离开汇总、审批、帮助）都有 CLI 切换入口。从通知卡选择编号，原卡会切到该 CLI 的聚焦页，后续消息也发给它；在历史或终端页切换时保留原标签。`/term` 订阅卡是例外：选择后另开聚焦卡，不覆盖原卡、不改订阅目标。菜单只读缓存中的活跃会话编号、项目和状态，不订阅终端；没有活跃会话时显示「刷新列表」。未选择不会改变焦点，选到已下线的会话也不会跳错目标。

## 聚焦时直接看执行输出

在机器人私聊中点「聚焦」或发 `/use #编号`，开启实时刷新（默认开启）时，**同一张焦点卡**自动显示这个 Agent 的执行输出，不需要再配 `/term` 或 tty。切号、切到其他标签或 `/watch off` 会断开旧的观察。窗口只保留最近约 2200 个字符，飞书端不是逐字符刷新。

聚焦卡正文顺序固定：下发指令 → 思考过程（Agent 公开说明的计划）→ 动态思考过程（最新公开进展）→ 执行路径 → 实时终端输出 → 最终执行结果。没有公开计划或结果时保留对应位置并说明，不显示模型内部推理，也不会用上一轮结果填空。运行中和完成后都在同一张卡刷新。

实时正文只发到本人当前的聚焦卡或本人用 `/term` 明确订阅的私聊输出流。无焦点不自动选第一个会话，也不继承别人的焦点。全局实时页自动刷新只比较会话状态，不因其他终端滚屏而更新；其他 Agent 的审批、完成、离开模式通知只带状态和定位信息，不附终端片段。手动查看某个编号的详情是一次性读取，不会自动订阅。本机 Dashboard 的采集不受影响。

- Codex：桥接器核对本地 daemon 已加载的根线程、writer 和 rollout 路径后加入该会话事件流，读取 `item/commandExecution/outputDelta`、文件操作输出及公开回复；不发送 prompt、按键或审批决定，不展示模型内部推理。命令本身不 flush 时没有新字节可推。断线期间不保证回补。
- AGY：按登记的会话句柄读取前台 Agent 的真实终端画面，空闲状态不取消跟踪。DeepSeek 没有提供 stdout 通道，目前展示该会话的公开进展采样。不能验证为飞书私聊时不启用新的执行输出栏。

## 额外的私聊输出流

`/term #24` 从现在开始订阅该会话；`/term` 使用当前焦点；`/term status` 查询，`/term off` 停止。每位已配对用户最多一个订阅。输出只发给订阅者的 Open ID，不发群里；仅切换焦点不会把已有订阅改到另一个终端。桥重启后须重新订阅。订阅只读，不向 CLI 输入任何按键。

- 每次订阅只创建一张卡，约每 1.5 秒把新增内容合并到同一条消息。保留最近 2400 字，旧字滚出，不再续发新页。飞书失败会退避重试，不新建卡接替；卡片不是无损日志。
- 有终端句柄的 AGY 默认发送**屏幕变化采样**；也可明确指定 iTerm2 的 `/term ttys003`（先用 `tty` 确认设备名），只允许前台为 Codex 或 AGY。会话/PID 不再符合条件就停止。屏幕采样不是 stdout 日志，快速滚屏可能漏行，重绘可能再次显示某行。
- 需要按顺序读取新日志行时，在目标 iTerm2 窗口用 **Session → Log → Log to File** 选择纯文本日志，保存在当前用户的 `~/.gemini/feishu_bridge/terminal-logs/` 下（可先 `mkdir -p -m 700 ~/.gemini/feishu_bridge/terminal-logs`），再 `/term` 订阅终端。只跟踪该窗口报告的日志，从订阅时的文件末尾开始，不接受飞书指定的文件路径；启用/关闭本地录制由用户控制。没有换行的半行会暂存，单条超过 512 KiB 会标记略过。
- 按 Codex **会话编号**订阅时，读取该线程之后追加的公开事件（回复与工具类别，不是屏幕或原始工具输出）；DeepSeek 按会话订阅其公开进展采样。要看 Codex 的真实窗口，显式选择终端设备。仅订阅愿意发到飞书的内容；尽管复用了凭据掩码，任意终端输出中的敏感信息不保证都能识别。

## 用远端终端查看焦点

从已配置 SSH 的设备运行 `ssh -t YOUR_MAC '~/.gemini/feishu_bridge/agy-focus'`，将 `YOUR_MAC` 换成这台 Mac 的 SSH 别名或 `用户@地址`。已在 Mac 的 shell 里时只需 `~/.gemini/feishu_bridge/agy-focus`。默认绑定启动时的飞书焦点，切焦会退出，重连才看新焦点；传编号如 `agy-focus 24` 可固定查看该会话。多用户配对时必须明确编号。`Ctrl-C` 只退出查看，不中断 Agent。

这是只读实时视图，不是远程 shell 控制或日志归档。Codex 订阅连接之后的公开执行输出，AGY 采样已核对的终端画面，DeepSeek 只展示公开进展。在支持终端的 SSH 客户端内原地重绘，不依赖飞书刷新（可 `/watch off`），也不要求开放 Dashboard 或任何新端口。需要已有的可达 SSH 登录；安装器不更改网络、SSH 或远程登录权限。

## 安装、验证和卸载

在本仓库根目录运行；保留该仓库的位置（Desktop 使用本地插件链接）：

```bash
python3 integrations/feishu/install.py --check
python3 integrations/feishu/install.py && ~/.gemini/feishu_bridge/agy-feishu restart
```

在合适的时机重开 DeepSeek Harness Desktop。打开一个普通 Codex 或 DeepSeek 会话，飞书 `/list` 选中对应编号，再发送 `/send #编号 回复 PONG`；在**同一个**本机会话确认收到了该消息，并在 `/report` 检查回执。建议在临时会话试，不要往正在运行的实验里发测试指令。只需要 Codex 时，安装及卸载命令都加 `--bridge-only`。

```bash
python3 integrations/feishu/install.py --uninstall && ~/.gemini/feishu_bridge/agy-feishu restart
```

卸载后也要重开 Desktop。安装器校验被改动的桥源码版本，备份原始模块到桥目录 `.native-bridge-backup-v1`，遇到上游或用户改动先报错，不覆盖。重复安装无操作。Desktop 仅在现有 profile 的 `package.json` 注册本地依赖与 bundle，并建立模块链接；不读取飞书 `config.json`、不改配对、权限策略或模型凭据，也不自动终止桌面任务。

## 边界与自测

- Codex 首次读取或日志增长超过 2 MiB 时只处理最近 2 MiB；常规刷新只读追加部分。过长轮次缺少原提问时标记缺失。DeepSeek 读取最近 1000 条原生事件。两者最多展示最近 64 轮，并非完整归档。只抽取公开文本及工具名称/类别，复用桥的凭据掩码；应用脱敏不能保证识别任意私人文本。
- Desktop 插件只在当前用户的 `~/.gemini/feishu_bridge/native-private`（0700）打开 `dsh.sock`（0600），不监听 TCP，不执行任意命令。只接受列举、公开进展、发消息和中断；端点被占用则拒绝启动，不抢占。如异常退出留下失效 socket，先退出所有 DeepSeek Host 并确认没有监听者，再移除失效 socket 后重开。
- 代码已针对本机 Codex CLI 0.173.0 及 DeepSeek Harness 0.2.2-rc.5 的接口适配。Python 集成测试使用临时 HOME、已知版本的桥源码及虚构会话；不需要飞书凭据，不付费调用模型。Node 验证原生路由和公开字段；限制 Unix socket 的沙盒会跳过监听测试。真实飞书回执需要安装后验证。

```bash
~/.gemini/feishu_bridge/.venv/bin/python integrations/feishu/test_native.py -v
node --test integrations/feishu/deepseek/plugin.test.js
```
