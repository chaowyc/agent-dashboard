# 飞书 / Lark 手机实时对话驾驶舱配置指南 📱

**简体中文** | [English](FEISHU_SETUP.md)

本指南手把手教你从零配置一个专属**飞书（或 Lark 国际版）机器人**，将其与本机的 **Agent 资源看板 (`agy-dashboard`)** 打通。配置完成后，你可以**直接用手机飞书随时随地和电脑上正在运行的 Antigravity CLI (`agy`)、OpenAI Codex (`codex`)、DeepSeek Harness (`dsh`) 实时聊天对话、看实时终端输出、远程点按钮批准工具执行，以及一键开启离开模式防休眠值守**。

---

## 一、核心亮点与架构原理

- **零公网 IP · 零云服务器 · 零内网穿透**：采用飞书官方 SDK (`lark-oapi`) 的 **WebSocket 长连接模式**，由你电脑本机主动向飞书云端建立加密长连接，家庭宽带、校园网、公司内网开箱即用，无需配置 `ngrok` / `frp` 或任何公网 Webhook。
- **像平时聊天一样实时对话（单卡驾驶舱原地刷新）**：选中任一会话设为焦点后，在飞书输入框**直接打字发纯文本**即可把指令投递给本机 Agent；**同一张飞书交互卡片**会按固定结构秒级原地更新：`下发指令 → 思考计划 → 最新动态进展 → 工具执行路径 → 实时终端输出 → 最终执行结果`，不刷屏、零额外云端 LLM Token 消耗。
- **多 Agent 远程能力矩阵（清晰边界，不误触）**：
  - **Antigravity CLI (`agy`)**：支持实时纯文本对话、终端画面采样、**手机端一键 `✅ 批准` / `❌ 拒绝` 工具审批（`/ok`、`/no`）** 以及 `/stop` 安全中断。
  - **OpenAI Codex (`codex`)** 与 **DeepSeek Harness Desktop (`dsh`)**：走官方 `codex queue` 队列与本地 `0600` 私有 `dsh.sock`，支持实时发消息对话、执行进度/输出查看与 `/stop` 原生中断当前轮次（**不模拟键盘，工具审批保持在电脑本机完成**）。
- **与 `Agent 资源看板` 深度联动**：
  - 在手机飞书一键开关 **离开模式 (`/away on`)**：联动看板开启 `caffeinate` 防止 Mac 锁屏休眠、待审批超时重复强提醒、所有后台任务跑完后自动合并推送完工总汇报。
  - 在手机飞书一键启停或强力重连 **`agy remote-control`** 网页隧道。
  - 在电脑 Web 看板（`http://127.0.0.1:8795`）顶栏实时查看飞书长连接状态、一键重启桥接服务或切换 `StayAwake` 防休眠。

```text
┌──────────────────────┐      官方 WebSocket 长连接       ┌─────────────────────────────────┐
│  手机 / 电脑 飞书客户端 │ ◄────────────────────────────► │  本机 agy-feishu-bridge 守护进程  │
│  • 纯文本实时聊天对话   │   (无需公网 IP / 自动绕过系统代理)  │  (~/.gemini/feishu_bridge)      │
│  • 单卡驾驶舱秒级刷新   │                                └───────┬─────────────────┬───────┘
│  • 审批卡片一键批准/拒绝│                                        │                 │
│  • 底部自定义快捷菜单   │                        本地 HTTP 控制面  │                 │ 本地原生会话控制
└──────────────────────┘                                        ▼                 ▼
                                                 ┌────────────────────┐   ┌───────────────────────────┐
                                                 │  Agent 资源看板     │   │ • Antigravity (tmux/iTerm2)│
                                                 │  127.0.0.1:8795    │   │ • Codex (codex queue)     │
                                                 │  离开模式 / 远程控制 │   │ • DeepSeek (私有 dsh.sock) │
                                                 └────────────────────┘   └───────────────────────────┘
```

---

## 二、前置环境要求

1. **操作系统与 Python**：
   - **macOS**（完整支持 `launchd` 开机后台自启、`iTerm2` / `tmux` 终端控制与 `caffeinate` 防锁屏休眠）或 **Linux / Windows WSL2**（支持 `systemd --user` 用户服务或 `agy-feishu run` 前台运行、`tmux` 与 Codex CLI；原生 Windows `win32` 暂不支持，请使用 WSL2）。
   - 本机已安装 **Python `3.9+`**（一键安装脚本会自动在 `~/.gemini/feishu_bridge/.venv` 创建独立虚拟环境并安装官方 `lark-oapi>=1.4.0`，不污染看板主工程的零依赖环境）。
2. **`Agent 资源看板` 已启动**：
   ```bash
   # macOS 安装为常驻服务：
   ./scripts/service.sh install
   # Linux / WSL2（前台或放入 tmux / systemd）：
   python3 dashboard.py --port 8795
   ```
   *(若看板运行在非 8795 自定义端口，请为飞书桥接进程设置环境变量 `AGY_DASHBOARD_URL=http://127.0.0.1:<端口>`。)*
3. **Agent 运行终端建议**：
   - **Antigravity CLI (`agy`)**：请运行在 **`tmux`** 或 **`iTerm2`** 窗口中。
     - 若使用 **`iTerm2`**：首次触发时 macOS 会弹窗询问「是否允许控制 iTerm2」，请点击**允许**（也可在 `系统设置 → 隐私与安全性 → 自动化` 中确认勾选 `iTerm2`）。
   - **OpenAI Codex (`codex`)** 与 **DeepSeek Harness Desktop**：走原生进程队列 / 私有 Unix Socket，不依赖特定终端模拟器。

---

## 三、五步完成配置（约 5 分钟）

> **💡 顺序提示**：请按下方 **「先建应用配权限 → 先在本机启动桥接器 → 再回飞书后台切长连接并发布版本」** 的顺序操作。因为飞书后台在保存「长连接」模式时，会实时检测你的本机桥接器是否已经连上飞书服务器！

### 第一步：在飞书开放平台创建自建机器人

1. 使用浏览器打开开放平台开发者后台并登录（普通个人注册的飞书团队同样免费支持创建企业自建应用）：
   - **飞书国内版**：<https://open.feishu.cn/app>
   - **Lark 国际版**：<https://open.larksuite.com/app>
2. 点击 **「创建企业自建应用」**：
   - 应用名称：例如 `Agent 资源驾驶舱`（可随意命名）
   - 应用描述：例如 `本机多 Agent 实时对话与资源值守面板`
3. 进入应用详情页后，点击左侧菜单 **「添加应用能力」** → 选择 **「机器人 (Bot)」** → 点击 **「添加」**。
4. 点击左侧菜单 **「凭证与基础信息」**，复制保存好以下两项（下一步本机初始化要用）：
   - **`App ID`**（形如 `cli_a1b2c3d4e5f6g7h8`）
   - **`App Secret`**

---

### 第二步：一键批量导入机器人 API 权限

为了让机器人能收发私聊消息并**原地秒级刷新同一张交互卡片**（而不是每句话刷屏发新消息），需要开通对应消息与卡片权限：

1. 在飞书应用后台左侧点击 **「开发配置 → 权限管理」**。
2. 点击页面上的 **「批量导入/导出权限」** 按钮，切换到 **「导入权限」**，直接整段复制粘贴以下 JSON 并点击 **「下一步，确认新增权限」 → 「申请开通」**：

```json
{
  "scopes": {
    "tenant": [
      "im:message",
      "im:message.p2p_msg:readonly",
      "im:message.group_at_msg:readonly",
      "im:message:readonly",
      "im:message:send_as_bot",
      "im:message:update",
      "im:chat:read",
      "cardkit:card:write"
    ],
    "user": []
  }
}
```

> 若你是该飞书团队的管理员（个人创建的团队默认自己就是管理员），权限会直接免审生效，或点击顶部提示一键审批通过。

---

### 第三步：在本机一键部署并启动飞书桥接服务

回到你的 Mac 终端，在 `agy-dashboard` 仓库根目录下运行内置的一键初始化脚本（将参数替换为你刚复制的 `App ID` 与 `App Secret`）：

```bash
# 国内版飞书（open.feishu.cn）：
python3 integrations/feishu/bootstrap.py \
  --brand feishu \
  --app-id "cli_你的AppID" \
  --app-secret "你的AppSecret" \
  --install-stop-hook

# 若使用 Lark 国际版（open.larksuite.com），将 --brand 改为 lark：
# python3 integrations/feishu/bootstrap.py --brand lark --app-id "cli_xxx" --app-secret "xxx" --install-stop-hook
```

该脚本会自动完成 4 件事：
1. 将飞书桥接运行时安装到 `~/.gemini/feishu_bridge`（凭证文件严格限制为 `0600` 仅当前用户可读）；
2. 创建独立 `.venv` 并安装飞书官方 `lark-oapi` SDK；
3. 激活 **Antigravity + Codex + DeepSeek** 多 Agent 扩展与单卡切换器；
4. 在 `~/.gemini/config/hooks.json` 注册非阻塞 `Stop` Hook（Agent 每轮回答结束 <20ms 秒推飞书通知）。

接着**启动本机飞书桥接守护进程**：

```bash
# 启动后台常驻服务（macOS 自动注册 launchd，Linux 自动注册 systemd --user 或后台守护进程）：
~/.gemini/feishu_bridge/agy-feishu start

# Linux / WSL2 亦可直接在前台或 tmux 窗格内运行：
# ~/.gemini/feishu_bridge/agy-feishu run

# 查看运行状态与 WebSocket 连接日志：
~/.gemini/feishu_bridge/agy-feishu status
~/.gemini/feishu_bridge/agy-feishu logs
```

当 `logs` 中出现 `connected to wss://msg-frontier.feishu.cn/...`（或 `larksuite.com`），说明本机已成功连上飞书云端（出于安全保护，6 位配对码不会写入日志文件，第五步通过 `agy-feishu pair-code` 本地读取）！**现在不要关闭它，继续下一步配置飞书后台事件。**

---

### 第四步：在飞书后台开启「长连接事件 & 卡片回调」与「自定义菜单」并发布

回到浏览器中的飞书开放平台应用后台：

#### 4.1 配置长连接事件（必配）
1. 左侧点击 **「开发配置 → 事件与回调」** → 顶部切到 **「事件配置」** 标签页。
2. 在「订阅方式」点击编辑，选择 **「使用长连接接收事件」** 并点击 **保存**（由于第三步本机已启动连接，此处会直接校验通过！）。
3. 点击下方 **「添加事件」**，搜索并添加以下 **2 个事件**：
   - **`接收消息 v2.0`**（事件类型：`im.message.receive_v1`）—— **必选**，用于接收你在飞书发给机器人的聊天指令与配对码。
   - **`机器人自定义菜单事件`**（事件类型：`application.bot.menu_v6`）—— **强烈推荐**，用于点击手机输入框上方的快捷按钮。

#### 4.2 配置长连接卡片交互回调（⚠️ 必配，漏配会导致点按钮转圈报错）
1. 在同一个「事件与回调」页面，顶部切到 **「回调配置」** 标签页。
2. 「订阅方式」同样选择 **「使用长连接接收回调」** 并点击 **保存**。
3. 点击下方 **「添加回调」**，勾选并添加：
   - **`卡片回传交互`**（回调类型：`card.action.trigger`）—— **必选**！所有卡片上的「批准审批 / 切换 CLI / 设为焦点 / 开关离开模式」按钮都通过此回调实时传回本机。

#### 4.3（强烈推荐）配置手机输入框快捷「自定义菜单」
无需每次手敲斜杠命令，建议在左侧点击 **「应用能力 → 机器人」** → 找到 **「自定义菜单」** 开启并配置 3~5 个一级菜单按钮，选择 **「推送事件」** 并填入以下支持的**事件响应标识 (`event_key`)**：

| 推荐按钮显示名称 | 事件响应标识 (`event_key`) | 手机点击效果 |
|---|---|---|
| `📡 全局实时` | `live` | 打开全局实时驾驶舱，同屏秒级刷新所有运行中/待审批 Agent |
| `📊 汇报进展` | `report` | 零 Token 汇总全部在线 CLI 的当前任务意图与最新结论 |
| `🎯 当前焦点` | `focus` | 打开当前聚焦 Agent 的 6 段式实时对话与终端输出卡 |
| `🛡️ 离开模式` | `away_toggle` | 一键开启/关闭离开模式（自动防 Mac 休眠 + 待审批超时强提醒） |
| `❓ 帮助菜单` | `help` | 弹出完整快捷按钮与指令说明卡 |

*(注：桥接器同时内置支持 `next` 切换下一个 CLI、`ops` 打开离开/远程运维面板、`remote_toggle` 一键开关 `agy remote-control`、`remote_restart` 强力重连等菜单标识。)*

#### 4.4 创建版本并发布（⚠️ 最容易遗漏的一步！）
飞书后台的**任何权限、事件、回调或自定义菜单改动，都必须发布新版本才会真正生效**：
1. 点击左侧 **「应用发布 → 版本管理与发布」** → 点击 **「创建版本」**；
2. 填写版本号（如 `1.0.0`）与更新说明，可用范围包含你自己，点击 **「保存」 → 「确认发布」**（企业管理员免审或去管理后台一键通过）。

---

### 第五步：手机飞书安全配对，开始实时对话！

1. 在电脑终端查看本机随机生成的 **6 位一次性安全配对码**：
   ```bash
   ~/.gemini/feishu_bridge/agy-feishu pair-code
   ```
2. 打开**手机飞书（或电脑飞书）**，顶部搜索你刚创建的机器人名称（如 `Agent 资源驾驶舱`）进入单聊窗口。
3. 发送配对命令（将 `123456` 替换为上一条命令输出的 6 位数字）：
   ```text
   /pair 123456
   ```
4. 机器人回复绑定成功并弹出驾驶舱卡片后：
   - 你的飞书 `open_id` 已锁定写入本机白名单（`~/.gemini/feishu_bridge/config.json`，`0600`），且**刚才使用的一次性配对码已立即自动轮换作废**（连续输错 5 次还会自动触发防爆破锁定）。**除你本人外任何其他账号向该机器人发消息或点按钮都会被直接拦截拒绝**。
   - 此时打开电脑上的 Web 看板 `http://127.0.0.1:8795`，顶栏的 **「飞书桥接」** 状态灯会自动变为 **🟢 在线**，并支持直接在网页顶栏控制飞书服务与 `StayAwake` 防休眠！

---

## 四、日常手机实时对话与远程操控指南

### 1. 怎么在手机上像聊天一样跟指定 Agent 实时对话？
1. **选定要聊的 Agent（设为焦点）**：
   - 点底部菜单 **`📊 汇报进展`**（或发 `/list`），你会看到电脑上所有在线的会话列表（例如 `#1 [agy-dashboard]`、`#2 [codex:my-app]`、`#3 [deepseek:paper]`）。
   - 在任意卡片底部的 **`🔀 切换查看 / 关注其它 CLI`** 下拉框中点选目标编号（或发送 `/use #1`），卡片会立即切换到 **`🎯 聚焦 #1`** 视图。
2. **直接打字发消息**：
   - 一旦设为焦点，**不需要加任何 `/send` 前缀**，直接在飞书聊天框像跟同事发消息一样输入你的需求（例如：`帮我跑一下单元测试并汇报失败原因`）并发送！
   - 消息会立刻安全投递进电脑上对应的 Agent 会话；同时**当前这张聚焦卡**会自动原地实时滚动展示它的思考计划、正在调用的工具、实时终端画面以及最终完整回复。
3. **随时无缝切到另一个 Agent**：
   - 想看另一个并行任务的进度？直接在当前卡片底部的下拉菜单选 `#2`（或点 **`⏭️ 下一个 CLI`**），焦点立即切过去，接下来打字就会发给 `#2`！

### 2. 怎么在手机上远程批准工具执行或紧急喊停？
- **工具审批放行（适用于 `agy` 终端会话）**：当本机 `agy` 需要权限确认时，飞书会主动推送高优审批提示卡。直接点击卡上的 **`✅ 批准`** / **`❌ 拒绝`** 按钮（或发送 `/ok`、`/no`；若要跨焦点批准 `#2` 可发 `/ok #2`）。*(注：**Codex** 与 **DeepSeek** 原生会话不模拟终端按键，工具审批需在电脑本机处理。)*
- **紧急中断当前执行（三类 Agent 均支持）**：点击聚焦卡上的 **`🛑 发送中断`** 按钮，或发送 `/stop`（支持 `/stop #2`；AGY 发送安全 `Esc` 中断，Codex 与 DeepSeek 调用各自原生 Turn Cancel 接口精准中断当前轮次）。

### 3. 出门 / 锁屏前怎么开启「离开电脑自动值守」？
- 点击飞书底部自定义菜单 **`🛡️ 离开模式`**（或发 `/away on`，或点电脑 Web 看板顶栏的 **「离开模式」** 按钮）：
  1. 本机自动拉起 `caffeinate -dimsu`，即使合上屏幕锁屏（连接电源时）Mac 也不会休眠断网；
  2. 自检飞书长连接与后台守护状态，异常自动自愈；
  3. 一旦有 Agent 卡在待审批超时，自动向飞书发送强提醒防止任务干等一整晚；
  4. 当后台运行的所有 Agent 批次执行完毕后，自动向飞书推送一份清爽的完工汇总卡。

### 4. 完整斜杠指令与本机 CLI 速查表

#### 飞书聊天框指令速查
| 指令 | 作用说明 |
|---|---|
| `/list` 或 `/report` | 拉取本机全部在线 AGY / Codex / DeepSeek 会话列表与最新零 Token 进展摘要 |
| `/live` | 打开 **📡 全局实时** 卡片，同屏监控所有正在运行或待审批的会话 |
| `/use #编号` | 将 `#编号` 设为当前焦点会话（之后直接发纯文本即与它实时对话） |
| `/send #编号 <内容>` | 不改变当前焦点，单次定向给 `#编号` 会话发送一条消息 |
| `/ctx #编号`（或 `/t3`） | 查看会话历史轮次总结、对话地图 Mini-Map 或跳转到第 3 轮详情 |
| `/raw #编号` | 查看去除 UI 边框杂讯后的干净实时终端屏幕尾部 |
| `/term #编号` / `/term off` | 单独开启一张只读实时终端滚动输出流卡片（每 ~1.5 秒合并刷新，保留最近 2400 字） |
| `/ok [#编号]` / `/no [#编号]` | 批准 / 拒绝当前焦点（或指定编号）的工具确认请求 |
| `/stop [#编号]` | 中断当前焦点（或指定编号）正在执行的轮次 |
| `/new <目录路径> <初始指令>` | 在本机 `iTerm2` 新建标签页并在指定目录启动一个新的 `agy` 会话 |
| `/away on` / `off` / `check` | 开启 / 关闭 / 体检「离开模式」（联动 `Agent 资源看板` 与防休眠） |
| `/remote connect` / `stop` / `restart` | 按需启动 / 停止 / 强力重连 `agy remote-control` 官方网页隧道 |
| `/help` | 弹出交互式指令菜单与快捷运维卡片 |

#### 本机终端管理命令（`~/.gemini/feishu_bridge/agy-feishu`）
```bash
~/.gemini/feishu_bridge/agy-feishu status            # 查看守护进程（launchd / systemd / PID）、脱敏配置与防休眠状态
~/.gemini/feishu_bridge/agy-feishu start             # 启动后台守护服务（macOS launchd / Linux systemd --user）
~/.gemini/feishu_bridge/agy-feishu run               # 在前台直接运行桥接进程（适合 Linux tmux / 容器调试）
~/.gemini/feishu_bridge/agy-feishu restart           # 重启飞书桥接守护进程
~/.gemini/feishu_bridge/agy-feishu stop              # 停止飞书桥接守护进程
~/.gemini/feishu_bridge/agy-feishu logs              # 查看最近 50 行桥接日志与错误日志
~/.gemini/feishu_bridge/agy-feishu pair-code         # 查看当前 6 位飞书配对码
~/.gemini/feishu_bridge/agy-feishu scan              # 本地扫描打印当前可接管的全部会话 JSON
~/.gemini/feishu_bridge/agy-feishu stayawake on|off  # 手动开启或关闭 caffeinate 防休眠
~/.gemini/feishu_bridge/agy-feishu domain feishu|lark # 切换飞书国内版 / Lark 国际版域名
```

*(进阶细节如 Codex / DeepSeek 原生接入边界、iTerm2 无损日志文件订阅与 SSH 远端只读终端 `agy-focus`，详见 [`integrations/feishu/README.md`](../integrations/feishu/README.md)。)*

---

## 五、常见问题与排障 (FAQ)

1. **飞书后台保存「使用长连接接收事件/回调」时报错「未检测到应用连接」？**
   - 请确认已先在本机执行 `~/.gemini/feishu_bridge/agy-feishu start`。
   - 执行 `~/.gemini/feishu_bridge/agy-feishu logs` 检查是否填写错了 `App ID` / `App Secret`，或国内飞书误配成了 `lark` 国际版域名（可用 `agy-feishu domain feishu && agy-feishu restart` 修正）。脚本已自动将飞书域名加入 `NO_PROXY` 绕过本地代理软件。

2. **自定义菜单已经在飞书后台配置并发布了，但手机点击菜单没反应？**
   - **99% 的原因**：在配置自定义菜单前/后，忘记在 **「事件与回调 → 事件配置」** 中添加 **`机器人自定义菜单事件` (`application.bot.menu_v6`)**，或者添加了该事件后**忘记去「版本管理与发布」重新创建版本并发布**！
   - 补加 `application.bot.menu_v6` 并发布新版本后，在手机飞书退回消息列表再重新点进机器人会话刷新菜单缓存即可秒响应。

3. **能正常发消息对话，但点击卡片上的按钮转圈提示失败？**
   - 请检查飞书后台 **「事件与回调 → 回调配置」**（注意不是「事件配置」标签页！）是否也切换为了 **「使用长连接接收回调」**，是否添加了 **`卡片回传交互` (`card.action.trigger`)**，并**发布新版本**。

4. **能看到 `iTerm2` 里的 Antigravity 会话，但飞书发消息过去没有自动执行？**
   - 检查 macOS `系统设置 → 隐私与安全性 → 自动化`，确认已允许终端 / Python 控制 `iTerm2`；或直接在 `tmux` 会话中启动 `agy`（`tmux send-keys` 无需任何 macOS GUI 自动化授权，最为稳定）。
