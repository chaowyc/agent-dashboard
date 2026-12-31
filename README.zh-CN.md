# Agent 资源看板 ⚡

[English](README.md) | **简体中文**

专为并行开启多个 **Antigravity CLI (`agy`)**、**OpenAI Codex (`codex`)**、**DeepSeek Harness (`dsh`)** 与 **Google Colab GPU** 任务设计的**零依赖本地可观测性看板、终端监控器与 Tailscale 移动网关**。

![合成数据演示 · Codex 会话与子代理、DeepSeek 用量、项目总账](docs/agent-dashboard.gif)

*合成数据演示 · Codex 会话与子代理、DeepSeek 用量、项目总账*

[**用手机连接飞书 / Lark**](docs/FEISHU_SETUP.zh-CN.md) · 无需公网 IP，即可向本机的 Antigravity、Codex 和 DeepSeek 发送消息、查看进度。Antigravity 支持手机审批，Codex 和 DeepSeek 的工具审批在本机完成。

后端完全基于 **Python 3.9+ 标准库**，前端采用原生 **ES Modules / HTML / CSS / SVG**，无需安装任何第三方 `pip` 运行时依赖或前端打包工具，100% 本地运行、零云端遥测上报。

---

## 核心特性

1. **五渠道精细剥离与多级子代理穿透归因**：
   - 在 Step 级别精准隔离 **AGY 订阅通道** (`consumer`)、**GCP Vertex AI** (`adc`)、**Google AI Studio** (`gemini_api_key` / `gemini-api:*`)，并原生增量采集 **OpenAI Codex** (`~/.codex`) 与 **DeepSeek Harness** (`~/.dsh`，支持北京时间工作日高峰 / 错峰半价 CNY & USD 核算)。
   - 自动检测 `presence/*.lock` 与 writer `flock` 活跃文件锁，递归穿透 `parent_conversation_id`（支持 L1–L5 多层嵌套），将数百个 Subagent / `/swarm` / `/teamwork` / `/boost` 的消耗准确汇总至发起它的根终端会话。
2. **官方双配额池对齐 (`agy usage`) 与 100% 容量反推**：
   - 实时展示 **Gemini 模型池** 与 **Claude / GPT 模型池** 的 **5 小时滚动限额** 与 **周限额 (Weekly)** 剩余比例及重置倒计时（支持 `1h` / `5h` / `24h` / `7d` / `all` 窗口）。
   - 严格剔除 Vertex AI 与 AI Studio 调用后，基于真实订阅消耗反推 **100% 配额池等效 Token 总量与 API 等值金额**，并自动诊断单步上下文膨胀（`≥160K` 提示 `/compact`）与并行唤醒导致的 Prompt Cache 失效重传。
3. **实时工具审批监测与顶栏守护控制面**：
   - 秒级捕捉悬停在工具确认（`Surfacing tool confirmation`）的会话，通过顶栏横幅、右上角浮窗、标签页计数与可选 macOS 系统通知提醒，并在终端确认或取消后自动消除。
   - 顶栏内置实时任务状态条、**`agy remote-control` 守护进程监控与断线自动重连熔断器**、**飞书桥接 + `caffeinate` 防休眠开关**，以及 **离开模式 (Away Mode)** 值守体检与超时强提醒。
4. **Colab GPU 算力车队与 6 阶段全生命周期流水线**：
   - 非侵入并发采集在线 Colab VM 的 **CCU 余额、每小时燃烧速率 (`CCU/h`)、预计续航、自动学习的卡型单价 (`sku_rates.json`)**，以及 GPU 利用率、显存 (`VRAM`)、`gpu_procs` 进程与 Google Drive 同步滞后状态。
   - 按 `1 申请 GPU → 2 获取 & 启动 → 3 中途同步 → 4 实验结束 → 5 最终同步 → 6 释放 GPU` 追踪 `colab-run` 任务（含每阶段起止时间戳、中途快照与终态精准区分、以及 AGY / Codex / DeepSeek 跨渠道发起会话归属与跳转）。
5. **对话历史回顾 (`#review`) 与零 Token 交接摘要**：
   - 采用「`transcript.jsonl` 增量解析 + 可选 Antigravity `Stop` Hook 非阻塞上报」双通道，持久化至本地 SQLite FTS5 全文检索库。
   - 默认开启 **模式 A（零外部 Token 消耗）** 自动提取每轮 `intent`、`actions` 与 `outcome`（另提供可选后台异步模式 B），支持按工作区/Agent 筛选、右侧分节进度条 Minimap 预览定位与一键复制 Handoff Markdown。
6. **Tailscale / 可选局域网移动网关 (`--mobile` / `--pair`)**：
   - 纯 Python 生成终端/SVG 配对二维码（`agyremote://pair?...`），内置源 IP 白名单（回环 `127.0.0.0/8`、Tailscale `100.64.0.0/10`、默认关闭但可通过 `--allow-lan` 显式开启的私有局域网）+ 强制 256-bit Bearer Token 鉴权。
   - 支持毫秒级 `select.kqueue` WebSocket 增量对话推送（Linux 下自动无感回退至高频 `stat` 轮询）(`WS /ws/mobile`)、`transcript_full.jsonl` 按行按需补全、Git Diff 查看、车队全景控制 (`/api/mobile/overview` & `fleet.*`) 以及 Raw-Mode 安全的两步式终端指令/审批注入。完整协议见 [`API_CONTRACT.md`](API_CONTRACT.md)。
7. **MCP 桥接只读投影 (`#mcp-bridge`)**：
   - 从本机 SQLite 事件库只读投影 `gemini-desktop`、`agy-cli`、`codex`、`deepseek` 四类端点在线状态、12 方向能力矩阵、目标端真实回执时间线与超时待核队列（架构说明见 [`docs/design/MCP_BRIDGE.md`](docs/design/MCP_BRIDGE.md)）。
8. **双层模型指纹与行为一致性验真 (`#fingerprint`)**：
   - **第一层（被动零 Token 会话审计）**：直接扫描本地五渠道会话日志，自动发现「声明推理模型但 `reasoning_tokens == 0`（思考链异常缺失）」、「多轮长对话 0% 缓存命中」以及尚未核验的第三方中转提供方。
   - **第二层（免 Key 后台直调官方 CLI & 原生对话内验真）**：默认由看板在后台临时隔离目录**通过用户已安装的本机官方 CLI**（`agy --print --sandbox`、`codex exec --ephemeral --sandbox read-only`、`dsh --profile headless`）执行无痕单次验证，不提取任何 OAuth 内部令牌、不伪造第三方 HTTP 客户端、不污染现有工作会话（亦支持投递至已打开终端或手动粘贴 `[FP-Nonce]` 口令）。从官方客户端输出流与本地落盘 JSONL 提取行为一致性证据：**① 落盘 `model` 与思考链信号**、**② `tool_calls == 0` 防 Agent 调用工具代算核验**、**③ 动态随机种子三项确定性推理题纯本地 Python 判分**、**④ Prompt Cache 命中信号**。（底部另附默认折叠的高级选配抽屉，供自建免密 `Ollama/vLLM` 或独立第三方中转 API 做差分分词器测试，特征库见 [`agy_dashboard/fingerprints/baselines.json`](agy_dashboard/fingerprints/baselines.json)。）

---

## Web 看板 10 大分页一览

| 路由 | 标签页 | 核心功能 |
|---|---|---|
| `/#token` | **Antigravity** | 订阅主终端与 L1–L5 子代理树、双配额池进度条、100% 容量反推、待审批实时告警 |
| `/#vertex` | **Vertex AI** | Step 级剥离 `authMethod=adc` 调用并按公开单价核算 GCP USD 费用 |
| `/#aistudio` | **AI Studio** | 隔离 `gemini_api_key` / `gemini-api:*` 流量，支持 Paid / Free Tier 切换与非敏感配置就绪检测 |
| `/#codex` | **Codex** | 官方 ChatGPT Pro/Plus `rate_limits` 订阅配额进度条与 100% 总容量反推（严格隔离第三方中转流量）、增量解析 `~/.codex` 与 `state_5.sqlite`、防 Fork 历史重放虚高与子代理树 |
| `/#deepseek` | **DeepSeek** | 解析 `~/.dsh` `.jsonl` / `.jsonl.zstd`，按北京时间工作日峰谷电价式费率核算 CNY & USD |
| `/#colab` | **Colab GPU** | 在线 GPU 实时遥测、CCU 账本与单价校准、`colab-run` 6 阶段生命周期卡片 |
| `/#projects` | **项目总账** | 按工作区目录跨 5 大模型渠道 + Colab CCU 合并统计，支持一键跳回对应会话详情 |
| `/#review` | **对话回顾** | SQLite FTS5 全文检索、零 Token 轮次摘要、分节进度条 Minimap 与 Handoff 导出 |
| `/#mcp-bridge` | **MCP 桥接** | 四类端点状态条、有向能力矩阵、交接回执证据时间线与待处理告警分页 |
| `/#fingerprint` | **模型验真** | 被动零 Token 会话审计 + 本机直连四维确定性探针（防套壳替换 / 防暗中降智 / 缓存核验） |

---

## 环境要求与平台支持矩阵

- **Python**：`3.9+`（仅依赖标准库；实测兼容 macOS Python 3.9–3.12 与 Linux Python 3.9–3.13）。

| 操作系统平台 | Web 看板与 CLI | WebSocket 实时增量推送 | 飞书 / Lark 驾驶舱 | 终端投递与审批控制 | 后台常驻服务 |
|---|---|---|---|---|---|
| **macOS** | ✅ 完整支持 | ✅ `select.kqueue` | ✅ 完整支持 | ✅ `iTerm2` + `tmux` + Codex/DeepSeek 原生 | ✅ `launchd` + `caffeinate` |
| **Linux** | ✅ 完整支持 | ✅ `stat` 轮询回退 | ✅ 完整支持 | ✅ `tmux` + Codex/DeepSeek 原生 | ✅ `systemd --user` / 守护进程 |
| **Windows (WSL2)** | ✅ 支持 | ✅ `stat` 轮询回退 | ✅ 支持 | ✅ WSL2 内 `tmux` + Codex CLI | ✅ `systemd --user` / 前台运行 |
| **原生 Windows (`win32`)** | 核心功能待验证，当前版本启动时会退出 | 未测试 | 安装器限制平台 | 未测试 | 未测试 |

- **可选本机工具**（存在时自动识别，未安装时自动优雅降级）：
  - `agy` (`~/.gemini/antigravity-cli`)、`codex` (`~/.codex`)、`dsh` (`~/.dsh` 及解压 `.jsonl.zstd` 所需的 `zstd`)
  - `google-colab-cli` (`colab` / `colab-run`)、`tailscale`、`tmux` 或 `iTerm2`

---

## 安装与快速启动

### 方式一：克隆仓库直接运行（零安装）

```bash
# 将 <your-org> 替换为实际发布的 GitHub 用户名/组织名或你的 Fork 地址：
git clone https://github.com/<your-org>/agy-dashboard.git
cd agy-dashboard

# 启动 Web 可视化看板（默认绑定 http://127.0.0.1:8795）
python3 dashboard.py --port 8795 --open
```

### 方式二：通过 `uv`、`pipx` 或独立 `venv` 安装全局命令

```bash
uv tool install .
# 或：pipx install .
# 或使用独立 venv（构建 wheel 时建议更新 pip，避免 macOS 旧版系统 pip 21.2 兼容性限制）：
# python3 -m venv .venv && .venv/bin/pip install --upgrade pip && .venv/bin/pip install .

agy-dashboard --port 8795 --open
```

### 终端命令行速览与 `htop` 实时监控模式

```bash
# 秒级打印最近 5 小时各线程排行（跳过远程配额 RPC）
python3 dashboard.py --cli -w 5h --no-quota

# 附带实时配额百分比 + 展开各主线程下的子代理明细
python3 dashboard.py --cli -w 5h --children

# 仅显示当前在线的并行活跃终端
python3 dashboard.py --cli --active-only --no-quota

# 终端内每 5 秒自动刷新的实时监控面板
python3 dashboard.py --watch -w 5h

# 导出完整聚合 JSON 快照
python3 dashboard.py --json -w 24h --no-quota
```

### 常驻后台服务管理（推荐 · macOS `launchd`）

安装为登录自启 + 崩溃自动拉起的独立后台服务：

```bash
./scripts/service.sh install    # 注册 ~/Library/LaunchAgents/com.agy-dashboard.server.plist 并启动 8795
./scripts/service.sh status     # 查看 launchd 状态、端口监听与 /api/health
./scripts/service.sh restart    # 更新代码后重启服务
./scripts/service.sh logs       # 查看 .data/ 下的运行日志
./scripts/service.sh uninstall  # 卸载自启服务
```

> **安全提示**：`scripts/service.sh` 默认仅绑定本机回环 `127.0.0.1:8795` 以保证最小暴露面。若需要开启 **Tailscale 移动网关** 供已配对手机直连，请显式指定 `0.0.0.0` 安装：
> ```bash
> AGY_DASHBOARD_HOST=0.0.0.0 ./scripts/service.sh install
> ```

---

## 移动网关配对（Tailscale / 可选局域网）

```bash
# 打印 Tailscale/局域网配对 URI、Bearer Token 与终端二维码
python3 dashboard.py --pair

# 前台以移动网关模式启动（绑定 0.0.0.0:8795，默认仅放行回环 + Tailscale 加密网段）
python3 dashboard.py --mobile --port 8795

# 可选：在受信私有网络下同时允许携带 Bearer Token 的 RFC1918 局域网设备访问
python3 dashboard.py --mobile --allow-lan --port 8795

# 轮换持久化 Bearer Token
python3 dashboard.py --rotate-mobile-token --pair
```

> 若本机或手机开启了代理工具（Clash / Surge / Stash 等 Fake-IP 模式），请放行 Tailscale 网段直连：`IP-CIDR,100.64.0.0/10,DIRECT`。

完整 REST 与 WebSocket 契约见 [`API_CONTRACT.md`](API_CONTRACT.md)。

---

## 可选扩展集成

### 1. Antigravity `Stop` Hook（对话回顾即时同步）

将非阻塞 `Stop` 钩子安全合并至 `~/.gemini/config/hooks.json`（保留已有钩子，且保证永远输出 `{}` 并以退出码 `0` 返回）：

```bash
# 同时兼容源码克隆运行与 pip / uv / pipx 包安装模式：
python3 -m agy_dashboard.hooks --dry-run   # 预览合并结果
python3 -m agy_dashboard.hooks --apply     # 写入生效
python3 -m agy_dashboard.hooks --uninstall # 卸载钩子
```

### 2. 飞书 / Lark 手机实时对话驾驶舱（零公网 IP 实时聊天 & 远程控制）

![在飞书中选择 Codex 会话、发送测试任务并查看卡片实时更新](docs/feishu-remote.gif)

*模拟演示，使用合成数据。在手机上选中 Codex 会话，发消息让它运行测试，在同一张卡片里查看进度和结果。*

内置完整的飞书 / Lark WebSocket 长连接桥接器，支持在手机飞书上直接与本机 **Antigravity (`agy`)**、**OpenAI Codex (`codex`)**、**DeepSeek Harness (`dsh`)** 实时对话、单卡原地秒级看执行输出、对 **Antigravity (`agy`)** 终端会话一键批准工具审批（Codex 与 DeepSeek 原生适配器支持实时发消息、看进展与 `/stop` 中断当前轮次，工具审批保持在本机完成），以及远程开关离开模式防休眠：

```bash
# 一键部署飞书桥接守护进程与多 Agent 扩展
python3 integrations/feishu/bootstrap.py \
  --brand feishu \
  --app-id "cli_你的AppID" \
  --app-secret "你的AppSecret" \
  --install-stop-hook

~/.gemini/feishu_bridge/agy-feishu start
~/.gemini/feishu_bridge/agy-feishu pair-code
```

- 📱 **从零创建飞书机器人、权限导入、自定义菜单与手机配对完整图文步骤**：详见 **[`docs/FEISHU_SETUP.zh-CN.md`](docs/FEISHU_SETUP.zh-CN.md)**
- 🔧 **Codex / DeepSeek 原生接入架构与边界说明**：详见 [`integrations/feishu/README.md`](integrations/feishu/README.md)

---

## 环境变量说明

所有入口（`dashboard.py`、`agy-dashboard`、`scripts/service.sh`）统一遵循配置优先级：**`命令行参数 > 环境变量 > 默认值`**。

| 变量名 | 默认值 | 作用域与说明 |
|---|---|---|
| `AGY_DASHBOARD_HOST` | `127.0.0.1`（传 `--mobile` 时为 `0.0.0.0`） | 前台 CLI 与 `service.sh`：HTTP 与 WebSocket 监听地址 |
| `AGY_DASHBOARD_PORT` | `8795` | 前台 CLI、`service.sh`、本地 `Stop` Hook 与飞书桥接：监听/目标端口 |
| `AGY_DASHBOARD_URL` | `http://127.0.0.1:<AGY_DASHBOARD_PORT>` | `Stop` Hook 与飞书桥接进程：自定义地址/端口完整 URL 覆盖 |
| `AGY_MOBILE_ALLOW_LAN` | `0` (`false`) | 移动网关（优先级 `--allow-lan` / `--no-allow-lan` > `AGY_MOBILE_ALLOW_LAN=0\|1` > 已存配置 > `false`）：允许携带 Bearer Token 的私有局域网访问 |
| `AGY_DASHBOARD_LABEL` | `com.agy-dashboard.server` | `service.sh`：macOS `launchd` 服务标识 |
| `AGY_DASHBOARD_DATA_DIR` | `<repo>/.data`（包安装模式下为 `~/.local/share/agy-dashboard`） | 全进程通用（强制 `0o700`）：SQLite 归档库（`0o600`）、增量缓存与本地配置目录 |
| `MCP_BRIDGE_DB` / `MCP_BRIDGE_DATA_DIR` | `<data_dir>/mcp_bridge/bridge.db` | `#mcp-bridge`：只读 SQLite 桥接事件库路径覆盖 |

---

## 安全与隐私

- **纯本地解析**：所有日志解析、配额反推与默认对话摘要均在本机标准库内完成，零外发请求。
- **严格目录 (`0o700`) 与文件权限 (`0o600`)**：`.data/` 与 `~/.gemini/feishu_bridge` 运行目录强制 `0o700`，SQLite 归档库（含 `-wal`/`-shm`）、配对令牌、配额缓存与配置文件均强制 `0o600` 并由 `.gitignore` 排除。
- **多层统一凭据脱敏**：核心看板与飞书终端输出统一对 `sk-*`、`AIza*`、`ghp_*`、`github_pat_*`、`xox*-`、`AKIA*`、`Bearer *`、URL 密钥参数及环境变量赋值进行脱敏。开启 `--mobile` 或 `0.0.0.0` 监听前请阅读 [`SECURITY.md`](SECURITY.md)。

---

## 测试与开发贡献

```bash
# 全仓 Python 与逐文件 JS/MJS 语法检查
python3 -c 'import py_compile, subprocess; [py_compile.compile(f, doraise=True) for f in subprocess.check_output(["git", "ls-files", "*.py"], text=True).splitlines()]'
for f in $(git ls-files '*.js' '*.mjs'); do node --check "$f"; done

# 运行核心 Python、飞书桥接（需安装 lark-oapi）与 Node 测试套件
python3 -m unittest discover -s tests -v
python3 -m unittest discover -s integrations/feishu -p 'test_*.py' -v
node --test tests/test_stats_refresh.mjs tests/test_mcp_bridge.mjs tests/test_fingerprint.mjs integrations/feishu/deepseek/plugin.test.js
```

贡献规范详见 [`CONTRIBUTING.md`](CONTRIBUTING.md)。

---

## 开源许可

本项目基于 [MIT License](LICENSE) 开源。
