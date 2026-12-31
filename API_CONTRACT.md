# AGY Mobile Gateway — Phase 1 & Phase 2 API & WebSocket Contract

> Version: `v1` (`protocol_version: 1`, `capabilities: ["sessions", "transcripts", "terminal", "fleet", "controls"]`)
> Backend root: `/path/to/agy-dashboard`
> Default listen address: `127.0.0.1:8795` (`0.0.0.0:8795` when started with `--mobile` or `AGY_DASHBOARD_HOST=0.0.0.0`; configurable via CLI flags or `AGY_DASHBOARD_HOST` / `AGY_DASHBOARD_PORT`)
> Zero-token guarantee: All transcript parsing, diff generation, approval detection, fleet aggregation, and `kqueue` delta streaming execute **100% locally** with **0 extra cloud LLM tokens**.

---

## 1. Network, Security & Pairing Model

### 1.1 Source IP Allowlist + Bearer Authentication
Every HTTP request and WebSocket upgrade passes `MobileAuthManager.authorize_request` before routing:

| Source IP Classification | Behavior |
|---|---|
| Loopback (`127.0.0.0/8`, `::1`) | Allowed directly without Bearer header (preserves Mac Chrome Web UI, local hooks, and `agy-feishu`). |
| Tailscale CGNAT (`100.64.0.0/10`) & IPv6 (`fd7a:115c:a1e0::/48`) | **Mandatory valid Bearer Token**. Missing/invalid token returns `401`. |
| Private LAN RFC1918 (`10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`, `169.254.0.0/16`, `fc00::/7`, `fe80::/10`) | **Disabled by default (`403 ip_not_allowed`)**. When explicitly opted in (`--allow-lan`, `AGY_MOBILE_ALLOW_LAN=1`, or `.data/mobile_gateway.json` -> `"allow_lan_private": true`), requires a **mandatory valid Bearer Token**. |
| Any external/public IP | **Rejected unconditionally with `403 ip_not_allowed`**, even with a valid token. |

Token supply methods:
- **HTTP REST**: **`Authorization: Bearer <token>` header is required** (per RFC 6750 §2.3, standard REST endpoints reject `?token=` query parameters so long-lived tokens never appear in URL history or access logs).
- **WebSocket (`/ws/mobile`) & SSE (`/api/events`)**: `Authorization: Bearer <token>` header during handshake (**recommended** for native iOS/CLI clients); `?token=<token>` query fallback is accepted strictly on `/ws/mobile` and `/api/events` for browser `WebSocket` / `EventSource` APIs that cannot attach custom headers.

### 1.2 Pairing Formats (`dashboard.py --pair` & Web UI)
Token storage: `.data/mobile_gateway.json` (`0o600` file permissions, atomic write).

1. **URL Scheme QR (`pair_uri`)**:
   ```
   agyremote://pair?host=100.x.y.z&port=8795&token=<url_safe_token>
   ```
2. **JSON QR Payload (`qr_json`)**:
   ```json
   {
     "host": "100.x.y.z",
     "port": 8795,
     "token": "<url_safe_token>",
     "dns_name": "macbook.tailnet.ts.net",
     "ws_path": "/ws/mobile"
   }
   ```
3. **Proxy Bypass Rule Reminder**: If Fake-IP / Surge / Clash / Stash is active on iOS or macOS, ensure `IP-CIDR,100.64.0.0/10,DIRECT` and `NO_PROXY=127.0.0.1,localhost,100.64.0.0/10,.ts.net`.

---

## 2. Pairing & Health Endpoints

### `GET /api/health`
Returns `200 {"ok": true}`.

### `GET /api/mobile/pairing`
Accessible from loopback (or already-authenticated Tailscale client).
- Query params:
  - `format=json|svg` (default `json`; `svg` returns `image/svg+xml` QR code)
  - `ascii=0|1` (include UTF-8 half-block ASCII QR string when `1`)
- `200 OK` JSON:
  ```json
  {
    "ok": true,
    "scheme": "agyremote",
    "bind_host": "0.0.0.0",
    "port": 8795,
    "host": "100.x.y.z",
    "http_base_url": "http://100.x.y.z:8795",
    "ws_url": "ws://100.x.y.z:8795/ws/mobile",
    "tailscale": {
      "installed": true,
      "running": true,
      "backend_state": "Running",
      "ipv4": "100.x.y.z",
      "ips": ["100.x.y.z"],
      "dns_name": "mac.tailnet.ts.net",
      "lan_ips": ["192.168.1.10"],
      "recommended_host": "100.x.y.z",
      "proxy_bypass_cidr": "100.64.0.0/10",
      "no_proxy_hint": "IP-CIDR,100.64.0.0/10,DIRECT"
    },
    "token": "<token>",
    "token_masked": "abc123...wxyz",
    "pair_uri": "agyremote://pair?host=100.x.y.z&port=8795&token=<token>",
    "qr_json": "...",
    "reachable_from_phone": true
  }
  ```

### `POST /api/mobile/pairing/rotate`
Generates a new 256-bit URL-safe Bearer token, atomically replaces `.data/mobile_gateway.json`, and returns the updated pairing JSON.

### `POST /api/mobile/pair/verify`
Used by the iOS app right after scanning a QR code to verify connectivity + Bearer validity and negotiate backend capabilities.
- Response `200 OK`:
  ```json
  {
    "ok": true,
    "protocol_version": 1,
    "capabilities": ["sessions", "transcripts", "terminal", "fleet", "controls"],
    "server_time": 1796420000,
    "ws_url": "ws://100.x.y.z:8795/ws/mobile",
    "tailscale": { ... }
  }
  ```

---

## 3. Session Discovery, Transcripts, Terminal & Git Diff REST API

All `:session_id` path parameters accept any of:
- Full conversation UUID (`e.g. 7e3e0e06-c216-47ca-a589-50ff0a6c5fa8`)
- Terminal `session_key` (`iterm:<unique_id>` or `tmux:%1`)
- Feishu numeric short ID (`3` or `#3`)
- Unique hex UUID prefix (`>= 6` chars)

### `GET /api/mobile/sessions`
Returns live interactive `agy` CLI instances merged with Conversation Review SQLite archive.
- Query params:
  - `active_only=0|1` (default `0`)
  - `include_subagents=0|1` (default `0`)
  - `q=<search>` (optional substring filter on title/cwd/id/intent/outcome)
  - `limit=<int>` (default `80`, range `1..300`)
- Response `200 OK`:
  ```json
  {
    "ok": true,
    "generated_at": 1796420000,
    "counts": {
      "total": 12,
      "live": 3,
      "waiting_approval": 1,
      "running": 1,
      "idle": 1,
      "error": 0
    },
    "sessions": [
      {
        "id": "7e3e0e06-c216-47ca-a589-50ff0a6c5fa8",
        "session_id": "7e3e0e06-c216-47ca-a589-50ff0a6c5fa8",
        "conversation_id": "7e3e0e06-c216-47ca-a589-50ff0a6c5fa8",
        "short_id": "7e3e0e06",
        "terminal_short_id": 2,
        "session_key": "iterm:E78A...",
        "title": "AGY Mobile Gateway",
        "cwd": "/path/to/agy-dashboard",
        "cwd_short": "agy-dashboard",
        "status": "running",
        "archive_status": "Running",
        "is_live": true,
        "can_interact": true,
        "can_approve": false,
        "has_transcript": true,
        "is_subagent": false,
        "agent_name": "",
        "provider": "subscription",
        "primary_model": "claude-opus-4-6-thinking",
        "models": ["claude-opus-4-6-thinking"],
        "turn_count": 6,
        "started_at": 1796415000,
        "last_active_at": 1796420000,
        "tokens": {"in": 12000, "cache": 900000, "out": 8500, "gross": 920500},
        "latest_intent": "...",
        "latest_outcome": "[进行中] ...",
        "tags": ["Python", "Git"],
        "pending_approval": null,
        "terminal": {
          "pid": 41234,
          "tty": "/dev/ttys004",
          "etime": "01:23:45",
          "iterm_session_id": "E78A...",
          "tmux_pane": "",
          "tmux_target": "",
          "is_focused_iterm": true,
          "screen_status": "running",
          "screen_snippet": "Editing server.py",
          "tail_hash": "a1b2c3d4e5f67890"
        },
        "git": {
          "is_git": true,
          "branch": "main",
          "dirty_files": 4,
          "staged_files": 0,
          "untracked_files": 2,
          "total_changes": 6
        }
      }
    ]
  }
  ```

### `GET /api/mobile/sessions/{session_id}`
Returns `{"ok": true, "session": {...}}` with unified metadata plus:
- `latest_turn`: full structured latest turn (with `thinking` and `steps` included)
- `terminal_tail`: cleaned recent terminal output (up to 45 lines) when `can_interact == true`.

### `GET /api/mobile/sessions/{session_id}/turns`
Paginated structured conversation turns, **selectively hydrating** truncated fields (`content`, `thinking`, `tool_calls`) from `transcript_full.jsonl` by matching line index!
- Query params:
  - `from_turn=<int>` (default `0`; cursor turn index)
  - `limit=<int>` (default `30`, range `1..200`)
  - `order=asc|desc` (default `asc`)
  - `include_thinking=0|1` (default `0`)
  - `include_steps=0|1` (default `1`)
- Response `200 OK`:
  ```json
  {
    "ok": true,
    "session_id": "...",
    "conversation_id": "...",
    "status": "idle",
    "total_turns": 14,
    "from_turn": 0,
    "limit": 30,
    "order": "asc",
    "has_more": false,
    "turns": [
      {
        "turn_index": 1,
        "start_step_index": 0,
        "end_step_index": 5,
        "started_at": 1796415000,
        "ended_at": 1796415120,
        "model": "claude-opus-4-6-thinking",
        "status": "Completed",
        "termination_reason": "NO_TOOL_CALL",
        "tokens": {"in": 500, "cache": 18000, "out": 600, "total": 19100},
        "user_prompt": "Full clean user message...",
        "user_intent": "Concise <=150 char summary...",
        "steps": [
          {
            "line_index": 1,
            "step_index": 1,
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "created_at": 1796415010,
            "model": "...",
            "text": "Let me inspect...",
            "tool_calls": [
              {
                "name": "read_file",
                "summary": "读取 agy_dashboard/server.py",
                "path": "agy_dashboard/server.py",
                "command": "",
                "query": ""
              }
            ],
            "error": ""
          }
        ],
        "actions": {
          "total_tool_calls": 5,
          "files_edited": ["agy_dashboard/server.py"],
          "files_written": [],
          "commands": [{"cmd": "python3 -m unittest", "summary": "Run tests"}],
          "summary_text": "修改 1 文件 (server.py) · 共 5 次工具调用"
        },
        "assistant_reply": "Full Markdown response (secrets redacted)...",
        "conclusion": "Concise conclusion...",
        "outcome": "[正常完成] ...",
        "error_text": "",
        "truncated": false,
        "pending_approval": null,
        "line_range": [0, 6]
      }
    ]
  }
  ```

### `GET /api/mobile/sessions/{session_id}/terminal`
- Query params: `max_lines=<int>` (default `80`, range `10..300`)
- Response `200 OK`:
  ```json
  {
    "ok": true,
    "session_id": "...",
    "session_key": "iterm:...",
    "screen_status": "waiting_approval",
    "screen_snippet": "Allow once | Always allow | Deny",
    "approval_hint": "Allow once",
    "approval_kind": "selector",
    "has_allow_always_option": true,
    "tail": "cleaned ANSI/secret-free terminal output...",
    "tail_hash": "0123456789abcdef",
    "updated_at": 1796420000
  }
  ```
- Returns `409 terminal_not_live` if the session is exited or unbound.

### `GET /api/mobile/sessions/{session_id}/git-diff`
- Query params:
  - `file=<relative_path>` (optional single-file filter; traversal `..` and leading `-` are rejected safely)
  - `staged=0|1` (default `0`; runs `git diff --cached` when `1`)
- Response `200 OK`:
  ```json
  {
    "ok": true,
    "session_id": "...",
    "cwd": "/path/to/agy-dashboard",
    "staged": false,
    "truncated": false,
    "files": [{"status": "M", "path": "agy_dashboard/server.py"}],
    "diff": "diff --git ..."
  }
  ```

---

## 4. Interactive Control Actions (REST & WebSocket)

### `POST /api/mobile/sessions/{session_id}/send`
Two-step Raw-Mode safe terminal injection (`write text newline no` -> sleep `0.12s` -> `ASCII 13` / `tmux Enter`).
- Request body:
  ```json
  {
    "text": "请继续修复单元测试并运行全量测试",
    "plan_first": false
  }
  ```
- Response `200 OK`:
  ```json
  {
    "ok": true,
    "session_id": "...",
    "session_key": "iterm:...",
    "transport": "ok (iTerm2)",
    "sent_text": "...",
    "sent_at": 1796420001
  }
  ```

### `POST /api/mobile/sessions/{session_id}/approve`
Responds to AGY selector confirmation (`Enter` / `2+Enter` / `Down+Enter` / `Esc`) or `[y/n]` prompt safely by inspecting live terminal prompt kind first.
- Request body:
  ```json
  {
    "decision": "allow",
    "force_y": false,
    "force_n": false
  }
  ```
  `decision`: `"allow"` | `"allow_always"` | `"deny"`.

### `POST /api/mobile/sessions/{session_id}/interrupt`
- Request body: `{"signal": "esc"}` (`"esc"` sends ASCII `27` / tmux `Escape`; `"ctrl_c"` sends ASCII `3` / tmux `C-c`).

---

## 4A. Phase 2 — Fleet Overview, 5-Channel Telemetry & Control Plane

### `GET /api/mobile/overview`
Returns a compact, secret-redacted fleet overview covering Pending Approvals, Away Mode, Remote Control daemon, Feishu Bridge + StayAwake, Colab GPU Fleet & CCU, AGY Quota Capacity, 5-Channel Token/Cost Summaries + External Codex/DeepSeek sessions, and Top Workspace Projects. Shares the server's short-TTL `/api/stats` cache automatically when `refresh=0`.

- Query params:
  - `window=1h|5h|24h|7d|all` (default `5h`)
  - `jobs_limit=<int>` (default `20`, range `1..100`) — max Colab `agent_jobs` returned
  - `external_limit=<int>` (default `20`, range `1..100`) — max Codex / DeepSeek root sessions returned per channel
  - `refresh=0|1` (default `0`; bypasses TTL cache & refreshes daemon probes + triggers non-blocking cloud quota/Colab refresh)
- Response `200 OK`:
  ```json
  {
    "ok": true,
    "protocol_version": 1,
    "capabilities": ["sessions", "transcripts", "terminal", "fleet", "controls"],
    "generated_at": 1796420000,
    "window": "5h",
    "summary": { ... },
    "pending_approvals": [
      {
        "key": "<cid>:<step>:<ts>",
        "conv_id": "...",
        "root_id": "...",
        "short_id": "...",
        "title": "...",
        "cwd": "...",
        "workspace_short": "...",
        "provider": "subscription",
        "surface": "cli",
        "tool_name": "run_command",
        "step_idx": 12,
        "surfaced_at": 1796420000,
        "wait_sec": 15,
        "is_terminal_open": true
      }
    ],
    "away_mode": { "enabled": false, "config": { ... }, "checklist": { ... }, "stats": { ... } },
    "remote_control": { "installed": true, "status": "stopped", "running": false, "auto_reconnect": { ... } },
    "feishu_bridge": { "installed": true, "status": "running", "ws_connected": true, "stay_awake": false, "sessions": { ... } },
    "colab": {
      "installed": true,
      "cloud_available": true,
      "ccu": { "balance": 95.2, "burn_rate_hourly": 13.0, "runway_hours": 7.3, ... },
      "fleet": { "active_count": 1, "slots_used": 1, "slots_limit": 5, ... },
      "active_vms": [
        {
          "name": "exp-gpu",
          "accelerator": "A100",
          "tasks": [
            { "role": "owner", "run_id": "...", "phase": "running", "name": "baseline", "step": 37, "sync": "drive", "updated_epoch": 1796420000 },
            { "role": "parallel", "run_id": "...", "phase": "running", "name": "ablation", "step": 12, "sync": "drive", "updated_epoch": 1796420000 }
          ],
          "tasks_total_count": 2,
          "tasks_truncated": false,
          "tasks_warn_count": 0,
          "stages": [ ... ]
        }
      ],
      "agent_jobs": [ ... ],
      "agent_jobs_total_count": 1,
      "history_total_count": 12
    },
    "quota": { "available": true, "groups": [ ... ], "capacity_summary": { ... } },
    "channels": {
      "subscription": { "root_thread_count": 4, "active_terminal_count": 1, "est_cost_usd": 12.3, ... },
      "vertex": { "summary": { ... } },
      "aistudio": { "summary": { ... }, "config": { "status": "standby" } },
      "codex": {
        "available": true,
        "model_provider": "openai",
        "default_model": "gpt-6.3-astra",
        "ps_running_processes": 1,
        "quota": {
          "available": true,
          "source": "rollout_jsonl",
          "observed_at": 1798684782,
          "plan_type": "pro",
          "plan_label": "ChatGPT Pro",
          "is_official_provider": true,
          "rate_limit_reached": false,
          "rate_limit_reached_type": "",
          "credits": { "has_credits": false, "unlimited": false, "balance": "0" },
          "buckets": [
            {
              "limit_id": "codex",
              "is_main_pool": true,
              "slot": "primary",
              "window": "weekly",
              "window_minutes": 10080,
              "label": "周限额 (Weekly 7d)",
              "used_percent": 22.0,
              "remaining_percent": 78.0,
              "used_fraction": 0.22,
              "remaining_fraction": 0.78,
              "recorded_used_percent": 22.0,
              "recorded_remaining_percent": 78.0,
              "bucket_limit_reached": false,
              "resets_at": 1799245048,
              "reset_time": "2027-01-06T14:17:28Z",
              "reset_in_sec": 559747,
              "is_stale_reset": false,
              "observed_at": 1798684782,
              "estimate": { "status": "calibrated", "used": { ... }, "total": { ... }, "remaining": { ... }, "per_1pct": { ... } }
            }
          ],
          "primary_estimate": { ... },
          "secondary_estimate": null
        },
        "summary": { ... },
        "sessions": [ ... ],
        "sessions_total_count": 3
      },
      "deepseek": { "available": true, "is_peak_now": false, "summary": { ... }, "sessions": [ ... ], "sessions_total_count": 2 }
    },
    "projects": [ ... ]
  }
  ```

  **Codex Quota (`codex.quota` / `channels.codex.quota`) Semantics & Provenance Rules**:
  - **Source precedence**: `app_server_rpc` (non-blocking 30s TTL cached `account/rateLimits/read` when `is_official_provider` is `true` and `--no-quota` is not set) > confirmed `official` rollout JSONL (`model_provider == "openai"`) > `unknown` provider rollout fallback. Explicit third-party relay rollouts (`model_provider` not `"openai"`) are strictly excluded from both `rate_limits` merging and 100% pool capacity calibration.
  - **Nullable & Credits-only states**:
    - When `is_stale_reset` is `true` (`now_epoch >= resets_at` and no post-reset `token_count` has been observed yet), `used_percent`, `remaining_percent`, `used_fraction`, and `remaining_fraction` are `null` (`estimate.status == "quota_stale"`) so clients display `"awaiting sync"` rather than claiming a confirmed 100% balance; prior-cycle figures remain in `recorded_used_percent` / `recorded_remaining_percent`.
    - Credits-only accounts (`buckets: []`, `credits.unlimited: true` or `credits.has_credits: true`) return `available: true` with `primary_estimate: null` and `secondary_estimate: null`.
  - **100% Pool Capacity Calibration**:
    - Applied solely to the main subscription pool (`limit_id == "codex"`, `is_main_pool: true`) when unrounded `used_fraction >= 0.01` (`>= 1%`) and at least `3` confirmed `openai`-provider steps fall within `[window_start_ms, observed_at_ms]` (with same-millisecond file line-order tie-breaking; fork-replayed ancestor prefixes are deduplicated by exact `(ep_ms, model, tot_sig, deltas)` identity, and steps after `observed_at_ms` are tracked separately in `used.post_snapshot_*` until a fresh `rate_limits` percentage arrives).
    - `est_cost_usd` represents **public API list-price equivalent value** (reference valuation of tokens processed, with GPT-6 `>272K` long-context `2x/1.5x` tiering), distinct from fixed ChatGPT monthly subscription billing.

### `POST /api/mobile/fleet/action`
Executes fleet-level daemon or Away Mode control actions remotely over Tailscale/LAN, invalidates server stats cache, emits SSE `control.changed`, and immediately broadcasts `fleet.update` to subscribed mobile WebSocket clients.

- Request body:
  ```json
  {
    "target": "away_mode",
    "action": "enter",
    "params": {
      "suppress_feishu_notify": false
    }
  }
  ```
  Supported `target` & `action` matrix:
  - `target: "away_mode"`: `enter`, `exit`, `toggle`, `check`, `config` (`strong_approval_notify`, `approval_repeat_sec`, `approval_max_repeats`, `auto_heal_remote`, `auto_heal_feishu`)
  - `target: "remote_control"`: `connect`, `disconnect`, `start`, `stop`, `restart`, `reconnect`, `set_auto_reconnect`, `config`, `reset_breaker` (optional `session`, `name`, `auto_reconnect_enabled`, `feishu_notify_enabled`, `reset_breaker`, `reconnect`)
  - `target: "feishu_bridge"`: `start`, `stop`, `restart`, `stayawake_on`, `stayawake_off`
- Response `200 OK`:
  ```json
  {
    "ok": true,
    "target": "away_mode",
    "action": "enter",
    "acted_at": 1796420005,
    "message": "...",
    "away_mode": { ... }
  }
  ```

---

## 5. Real-Time WebSocket Protocol (`WS /ws/mobile`)

URL: `ws://<tailscale_or_lan_ip>:8795/ws/mobile?token=<bearer>&session_id=*&terminal_stream=0&fleet=0` (or `Authorization: Bearer <token>` header; set `fleet=1` to receive `fleet.snapshot` immediately upon connect).

### 5.1 Client -> Server Frames (JSON Text)

| `type` | Payload | Description |
|---|---|---|
| `subscribe` | `{"type":"subscribe","session_id":"<id\|*>","terminal_stream":false,"include_thinking":false}` | Subscribe to a specific session (`transcript.delta`, `turn.snapshot`, optional `terminal.tail`) or `"*"` global updates. |
| `unsubscribe` | `{"type":"unsubscribe"}` | Reset subscription to `"*"` and disable `terminal_stream`. |
| `fleet.subscribe` | `{"type":"fleet.subscribe","request_id":"f1","window":"5h"}` | Enable live `fleet.update` deltas and immediately receive `fleet.subscribed` + `fleet.snapshot`. |
| `fleet.unsubscribe` | `{"type":"fleet.unsubscribe","request_id":"f2"}` | Disable live `fleet.update` stream for this connection. |
| `fleet.action` | `{"type":"fleet.action","request_id":"f3","target":"away_mode","action":"toggle","params":{}}` | Execute a Phase 2 fleet control action over WS; replies with `action.result` (`action: "fleet.action"`, `target`, `fleet_action`, `ok`, ...). |
| `ping` | `{"type":"ping","ts":1796420000.1}` | Application-level heartbeat (in addition to RFC 6455 Ping/Pong frames every 25s). |
| `send` | `{"type":"send","request_id":"r1","session_id":"...","text":"...","plan_first":false}` | Send prompt over WS; server replies with `action.result`. |
| `approve` | `{"type":"approve","request_id":"r2","session_id":"...","decision":"allow"}` | Approve/deny over WS; server replies with `action.result`. |
| `interrupt` | `{"type":"interrupt","request_id":"r3","session_id":"...","signal":"esc"}` | Interrupt over WS; server replies with `action.result`. |

### 5.2 Server -> Client Events (JSON Text)

| `type` | When Emitted | Payload Key Summary |
|---|---|---|
| `hello` | On WebSocket connect | `protocol_version`, `capabilities`, `server_time`, `subscribed_session_id`, `terminal_stream`, `fleet_stream` |
| `sessions.snapshot` | Immediately on connect | `ts`, `sessions: [...]` |
| `fleet.subscribed` | Reply to `fleet.subscribe` / `fleet.unsubscribe` | `request_id`, `fleet_stream`, `window`, `ts` |
| `fleet.snapshot` | On connect (if `?fleet=1`) & reply to `fleet.subscribe` | `request_id?`, `generated_at`, `away_mode`, `remote_control`, `feishu_bridge`, `pending_approvals`, `colab`, `ts` |
| `fleet.update` | Immediately on fleet/control/approval change & every ~3s when non-volatile fleet state changes (sent only when `fleet_stream=true`) | `generated_at`, `away_mode`, `remote_control`, `feishu_bridge`, `pending_approvals`, `colab`, `ts` |
| `subscribed` | Reply to `subscribe`/`unsubscribe` | `request_id`, `session_id`, `terminal_stream`, `ts` |
| `transcript.delta` | **Millisecond `select.kqueue()` `KQ_FILTER_VNODE` push** when `transcript.jsonl` receives new complete JSONL lines (selectively hydrated from `transcript_full.jsonl`) | `session_id`, `rewritten`, `events: [{line_index, type, status, step_index, model, text, user_prompt, tool_calls, thinking_preview, error}]`, `ts` |
| `turn.snapshot` | Paired right after `transcript.delta` & on initial `subscribe` to a specific session | `session_id`, `total_turns`, `turn: {...}`, `rewritten`, `ts` |
| `terminal.tail` | Every ~0.65s while client has `terminal_stream: true` and `tail_hash` changes | `session_id`, `screen_status`, `screen_snippet`, `approval_hint`, `approval_kind`, `tail`, `tail_hash`, `ts` |
| `approval.required` | When pending tool confirmation surfaces (`cli-*.log` or terminal screen) | `session_id`, `approval: {key, conv_id, tool_name, step_idx, ...}`, `ts` |
| `approval.resolved` | When previously pending approval clears | `session_id`, `approval_key`, `ts` |
| `session.upsert` | When session status/turn_count/is_live changes | `session: {...}`, `ts` |
| `action.result` | Response to WS `send`/`approve`/`interrupt`/`fleet.action` | `action`, `request_id`, `ok`, ... |
| `pong` | Reply to client `ping` | `ts`, `server_ts` |
| `error` | Protocol / target lookup errors | `request_id`, `error`, `message` |

---

## 6. Error Codes

| HTTP Status | `error` | Meaning |
|---|---|---|
| `400` | `invalid_json`, `invalid_target`, `invalid_action`, `missing_session_id`, `send_failed`, `approval_failed`, `not_git_repo`, `missing_workspace_cwd`, `expected_websocket_upgrade` | Malformed request or invalid target/action/repo/cwd. |
| `401` | `missing_bearer_token`, `invalid_bearer_token` | Non-loopback request missing or mismatching Bearer token. |
| `403` | `ip_not_allowed` | Source IP outside loopback / Tailscale (`100.64.0.0/10`) / RFC1918 LAN. |
| `404` | `session_not_found`, `not_found` | Unknown session identifier or endpoint. |
| `409` | `terminal_not_live` | Attempted live terminal action on an offline/historical session. |
| `502` | `terminal_capture_failed`, `send_failed`, `approval_failed` | iTerm2 AppleScript or tmux execution returned non-zero. |
