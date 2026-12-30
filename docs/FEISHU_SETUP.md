# Feishu / Lark Mobile Cockpit Setup Guide 📱

[简体中文](FEISHU_SETUP.zh-CN.md) | **English**

This step-by-step guide walks you through creating a self-built **Feishu (CN)** or **Lark (International)** bot and connecting it to your local **Agent Resource Dashboard (`agy-dashboard`)**. Once paired, you can **chat in real time from your phone with live Antigravity CLI (`agy`), OpenAI Codex (`codex`), and DeepSeek Harness (`dsh`) sessions, watch live execution output in a single self-updating card, approve tool confirmations with one tap, and toggle Away Mode unattended safeguards**.

---

## 1. Highlights & Architecture

- **Zero Public IP · Zero Cloud Server · Zero Webhook Tunnels**: Uses the official Feishu/Lark SDK (`lark-oapi`) **outbound WebSocket Long Connection**. Works out of the box behind home NAT, campus Wi-Fi, or corporate firewalls without `ngrok`, `frp`, or open inbound ports.
- **Real-Time Mobile Chat in a Single Living Cockpit Card**: Select any local agent session as your **Focus**, then type plain text in Feishu just like a normal chat. The **same interactive card** patches itself in place (`Prompt → Plan → Live Progress → Tool Path → Live Terminal Output → Final Result`) with **zero extra cloud LLM tokens**.
- **Instant Tool-Approval Push & Multi-Agent Capability Matrix**:
  - **Antigravity CLI (`agy`)**: Full 1-tap remote tool approvals (`✅ Approve` / `❌ Reject`, `/ok`, `/no`), live terminal screen sampling, plain-text prompt delivery, and `Esc` interrupt (`/stop`).
  - **OpenAI Codex (`codex`)** & **DeepSeek Harness Desktop (`dsh`)**: Native queue/socket prompt delivery, live public progress & output streaming, and safe turn cancellation (`/stop`)—without terminal keystroke spoofing. Tool-approval confirmations for Codex and DeepSeek remain handled locally on your workstation.
- **Tight Integration with `Agent Resource Dashboard` (`127.0.0.1:8795`)**:
  - Toggle **Away Mode (`/away on`)** from your phone to activate `caffeinate` sleep prevention, repeated pending-approval escalations, and batch completion summaries.
  - Start, stop, or force-reconnect **`agy remote-control`** tunnels on demand.
  - Monitor and control the Feishu WebSocket daemon & `StayAwake` state directly from the Web Dashboard header bar.

---

## 2. Prerequisites

1. **OS & Python**:
   - **macOS** (`launchd` auto-start, `iTerm2` / `tmux`, `caffeinate` StayAwake) or **Linux / WSL2** (`systemd --user` or foreground `agy-feishu run`, `tmux` + Codex CLI). Native Windows (`win32`) is not supported—use WSL2.
   - **Python `3.9+`** (the bootstrapper creates an isolated `~/.gemini/feishu_bridge/.venv` for `lark-oapi>=1.4.0` while keeping the core dashboard 100% stdlib-only).
2. **`Agent Resource Dashboard` Running Locally**:
   ```bash
   # macOS LaunchAgent:
   ./scripts/service.sh install
   # Linux / WSL2 (foreground or inside tmux/systemd):
   python3 dashboard.py --port 8795
   ```
   *(If you run Dashboard on a non-default port, set `AGY_DASHBOARD_URL=http://127.0.0.1:<port>` for the Feishu bridge daemon.)*
3. **Terminal Environment for Local Agents**:
   - **Antigravity CLI (`agy`)**: Run inside **`tmux`** or **`iTerm2`** (on macOS with `iTerm2`, allow Automation permission under `System Settings → Privacy & Security → Automation` when prompted).
   - **OpenAI Codex (`codex`)** & **DeepSeek Harness Desktop**: Controlled via native queue / private Unix socket without terminal keystroke injection.

---

## 3. Five-Step Setup (~5 Minutes)

> **💡 Ordering Tip**: Follow the exact sequence below: **Create App & Permissions → Start Local Bridge Daemon FIRST → Enable Long Connection in Feishu/Lark Console & Publish Version**. Feishu/Lark verifies that at least one active WebSocket client is already connected before allowing you to save Long Connection settings!

### Step 1: Create a Custom Bot App in Feishu / Lark Developer Console

1. Open the Developer Console and sign in:
   - **Feishu (Mainland China)**: <https://open.feishu.cn/app>
   - **Lark (International)**: <https://open.larksuite.com/app>
2. Click **Create Custom App**, enter a name (e.g., `Agent Resource Cockpit`), and open the app settings.
3. Navigate to **Add App Capability** on the left sidebar → select **Bot** → click **Add**.
4. Open **Credentials & Basic Info** and copy your **`App ID`** (`cli_...`) and **`App Secret`**.

---

### Step 2: Batch-Import Required Bot Permissions

1. In the left sidebar, open **Development Configuration → Permissions & Scopes**.
2. Click **Batch Import/Export Permissions** → **Import Permissions**, paste the JSON below, and confirm/approve the scopes:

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

---

### Step 3: Bootstrap & Start the Local Feishu Bridge Daemon

From the root of your `agy-dashboard` clone, run the one-command bootstrapper:

```bash
# For Feishu CN (open.feishu.cn):
python3 integrations/feishu/bootstrap.py \
  --brand feishu \
  --app-id "cli_YOUR_APP_ID" \
  --app-secret "YOUR_APP_SECRET" \
  --install-stop-hook

# For Lark International (open.larksuite.com), use --brand lark:
# python3 integrations/feishu/bootstrap.py --brand lark --app-id "cli_YOUR_APP_ID" --app-secret "YOUR_APP_SECRET" --install-stop-hook
```

Now start the bridge daemon so it establishes the outbound WebSocket connection:

```bash
# Start background service (macOS launchd, or Linux systemd --user / background daemon):
~/.gemini/feishu_bridge/agy-feishu start

# Or run in foreground on Linux / WSL2 / tmux:
# ~/.gemini/feishu_bridge/agy-feishu run

# Verify WebSocket connection status:
~/.gemini/feishu_bridge/agy-feishu status
~/.gemini/feishu_bridge/agy-feishu logs
```

Once `agy-feishu logs` shows `connected to wss://...`, proceed to Step 4.

---

### Step 4: Enable Long Connection Events, Card Callbacks, Custom Menu & Publish

Return to the Feishu / Lark Developer Console:

1. **Events Configuration (Long Connection)**:
   - Go to **Events & Callbacks → Event Configuration**.
   - Edit **Subscription Mode** → choose **Receive events through persistent connection (Long Connection)** → click **Save**.
   - Click **Add Event** and subscribe to:
     - **`Message received v2.0`** (`im.message.receive_v1`) — **Required**
     - **`Bot custom menu event`** (`application.bot.menu_v6`) — **Recommended**
2. **Callbacks Configuration (⚠️ Required for Interactive Card Buttons)**:
   - Switch to the **Callback Configuration** tab right next to Event Configuration.
   - Edit **Subscription Mode** → choose **Receive callbacks through persistent connection** → click **Save**.
   - Click **Add Callback** and add:
     - **`Card action trigger`** (`card.action.trigger`) — **Required**
3. **Optional Bot Custom Menu (Quick Mobile Toolbar)**:
   - Go to **App Capabilities → Bot → Custom Menu**, enable the menu, choose **Push Event**, and configure 3–5 quick buttons with these built-in `event_key` values:

   | Button Label | Event Key (`event_key`) | Action |
   |---|---|---|
   | `📡 Live` | `live` | Open the Global Live card tracking all running/pending agents |
   | `📊 Report` | `report` | Zero-token progress summary across all active CLI sessions |
   | `🎯 Focus` | `focus` | Open the 6-section real-time conversation & output card for current focus |
   | `🛡️ Away Mode` | `away_toggle` | Toggle Away Mode (`caffeinate` StayAwake + approval escalations) |
   | `❓ Help` | `help` | Show interactive command & operations menu |

4. **Publish a New App Version (⚠️ Crucial!)**:
   - Go to **App Release → Version Management & Release** → **Create Version** → fill version `1.0.0` → **Save & Publish**. (In Feishu/Lark, permission, event, callback, and menu changes do **not** take effect until a version is published!)

---

### Step 5: Pair Your Phone via `/pair` & Start Chatting

1. Print your local 6-digit security pairing code:
   ```bash
   ~/.gemini/feishu_bridge/agy-feishu pair-code
   ```
2. Open **Feishu / Lark on your phone**, search for your bot's name, open a direct chat, and send:
   ```text
   /pair 123456
   ```
   *(Replace `123456` with your printed pairing code.)*
3. Once paired:
   - Your `open_id` is locked into the local allowlist (`~/.gemini/feishu_bridge/config.json`, `0600`), and the one-time 6-digit pairing code **automatically rotates immediately** (pairing codes are never printed in `bridge.log` or `status`, and repeated failed attempts are rate-limited).
   - On `http://127.0.0.1:8795`, the top-bar **Feishu Bridge** indicator automatically turns **🟢 Online**.

---

## 4. Daily Mobile Workflow & Slash Commands

1. **Pick an Agent & Chat Naturally**:
   - Tap **`📊 Report`** (or send `/list`) to see active sessions (`#1`, `#2`, `#3` across AGY, Codex, DeepSeek).
   - Select a session in the card's **`🔀 Switch CLI`** dropdown (or send `/use #1`).
   - **Send plain text directly**—no command prefix needed! Your message goes straight to that agent, and the **Focus Card** updates live in place with its plan, tool execution path, terminal tail, and final answer.
2. **Approve or Interrupt Remotely**:
   - **Antigravity (`agy`) sessions**: Tap **`✅ Approve`** / **`❌ Reject`** on incoming approval cards (or send `/ok`, `/no`, `/ok #2`). *(For **Codex** and **DeepSeek** native sessions, tool approvals are handled locally on your machine rather than via mobile buttons.)*
   - **All agents (`agy` / `codex` / `dsh`)**: Tap **`🛑 Interrupt`** or send `/stop` (`/stop #2`) to safely cancel an in-flight turn.
3. **Slash Command Cheat Sheet**:
   - `/list` or `/report` — Zero-token fleet status & latest turn summary across all active CLIs
   - `/live` — Real-time multi-agent watch card
   - `/use #id` — Bind focus to session `#id` for direct plain-text chat
   - `/send #id <prompt>` — Send a one-off message to `#id` without changing focus
   - `/ctx #id` / `/raw #id` — View structured turn history + minimap or clean terminal screen tail
   - `/term #id` / `/term off` — Subscribe/unsubscribe a dedicated read-only rolling output card
   - `/new <dir> <prompt>` — Launch a new `agy` session in `iTerm2` at `<dir>`
   - `/away on|off|check` — Control Away Mode & `caffeinate` StayAwake via local Dashboard API
   - `/remote connect|stop|restart` — Control `agy remote-control` tunnel on demand
   - `/help` — Open the full interactive help & ops card

*(For advanced native Codex / DeepSeek adapter boundaries, lossless `iTerm2` file logging, and read-only SSH `agy-focus` viewing, see [`integrations/feishu/README.md`](../integrations/feishu/README.md).)*

---

## 5. Troubleshooting

- **"No active connection detected" when saving Long Connection in Feishu/Lark Console**:
  Make sure `~/.gemini/feishu_bridge/agy-feishu start` is running locally first, and verify `App ID`, `App Secret`, and `--brand feishu` vs `--brand lark` in `~/.gemini/feishu_bridge/agy-feishu logs`.
- **Custom menu buttons do nothing when tapped on mobile**:
  Verify that `application.bot.menu_v6` is added under **Event Configuration** AND that you **created & published a new app version** afterward, then re-enter the chat on mobile to refresh client menu cache.
- **Card buttons spin or show an interaction error**:
  Verify that **Callback Configuration** (separate tab next to Event Configuration!) is also set to **Long Connection**, includes `card.action.trigger`, and has been published in a new app version.
