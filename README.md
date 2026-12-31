# Agent Resource Dashboard ⚡

**English** | [简体中文](README.zh-CN.md)

A **zero-dependency** local observability dashboard, terminal monitor, and Tailscale mobile gateway for parallel **Antigravity CLI (`agy`)**, **OpenAI Codex (`codex`)**, **DeepSeek Harness (`dsh`)**, and **Google Colab GPU** workflows.

![Demo with synthetic data · Codex sessions, DeepSeek usage and project totals](docs/agent-dashboard.gif)

*Demo with synthetic data · Codex sessions, DeepSeek usage and project totals*

[**Connect your phone via Feishu / Lark**](docs/FEISHU_SETUP.md) · Message local Antigravity, Codex and DeepSeek sessions and follow progress without a public IP. Approve Antigravity tool requests on your phone. Codex and DeepSeek approvals stay on your computer.

Built entirely on the **Python 3.9+ standard library** and **vanilla ES Modules / HTML / CSS / SVG**—no `pip` runtime packages, no Node bundler, and zero cloud telemetry.

---

## Highlights

- **Multi-Agent & Multi-Channel Token Attribution**:
  - Tracks **Antigravity Subscription** (`consumer`), **GCP Vertex AI** (`adc`), **Google AI Studio** (`gemini_api_key` / `gemini-api:*`), **OpenAI Codex** (`~/.codex`), and **DeepSeek Harness** (`~/.dsh`, including UTC+8 peak vs. 50%-off off-peak pricing).
  - Recursively attributes **L1–L5 Subagent / `/swarm` / `/teamwork` / `/boost`** token trees back to their root interactive terminal session and detects live processes via `flock` presence locks.
- **Quota Pool Diagnostics & Token-Capacity Calibration**:
  - Aligns with `agy usage` **5-Hour Rolling** and **Weekly** quota pools (Gemini pool & Claude/GPT pool).
  - Back-calculates **100% pool token capacity** and API-equivalent USD value solely from verified subscription steps (strictly isolating Vertex AI and AI Studio traffic), flagging context bloat (`≥160K`, suggesting `/compact`) and prompt-cache thrashing.
- **Real-Time Tool-Approval Alerts & Header Control Plane**:
  - Detects sessions paused at tool confirmations (`Surfacing tool confirmation` + terminal screen inspection) within seconds via global banners, toast notifications, tab badges, and optional macOS notifications.
  - Built-in monitors and toggles for **`agy remote-control`** (with auto-reconnect & circuit breaker), **Feishu Bridge + `caffeinate` StayAwake**, and **Away Mode** unattended safeguards.
- **Colab GPU Fleet & 6-Stage Lifecycle Telemetry**:
  - Non-intrusively tracks Colab **CCU balance, hourly burn rate, runway, and auto-learned SKU rates**, alongside per-VM GPU utilization, VRAM, `gpu_procs`, and Drive sync state.
  - Visualizes `colab-run` jobs across a 6-stage pipeline (*Request → Grab & Bootstrap → Mid-Run Sync → Experiment Done → Final Sync → Release GPU*) with per-stage timestamps and root-session attribution across AGY, Codex, and DeepSeek.
- **Conversation Review Archive (`#review`) & Zero-Token Handoff**:
  - Dual-channel ingestion (incremental `transcript.jsonl` tailing + optional non-blocking Antigravity `Stop` hook) backed by local SQLite FTS5 full-text search.
  - Deterministic **Mode A** summaries extract per-turn `intent`, `actions`, and `outcome` with **0 LLM tokens** (optional async side-channel Mode B available), complete with a segmented turn minimap and one-click Handoff Markdown copy.
- **Tailscale / Optional LAN Mobile Gateway (`--mobile` / `--pair`)**:
  - Pure-Python QR pairing (`agyremote://pair?...`), source-IP allowlist (`127.0.0.0/8`, Tailscale `100.64.0.0/10`, opt-in RFC1918 LAN via `--allow-lan`) + mandatory 256-bit Bearer authentication.
  - Sub-second `select.kqueue` WebSocket transcript delta streaming on macOS (with automatic stat-polling fallback on Linux) at `WS /ws/mobile`, structured selective hydration from `transcript_full.jsonl`, git diff viewer, fleet overview/controls, and raw-mode safe two-step terminal prompt & approval injection. See [`API_CONTRACT.md`](API_CONTRACT.md).
- **MCP Bridge Read-Only Projection (`#mcp-bridge`)**:
  - Displays endpoint availability, a 4-provider directional capability matrix (`gemini-desktop`, `agy-cli`, `codex`, `deepseek`), and target-verified handoff receipt timelines from a local SQLite bridge database.
- **Dual-Layer Model Fingerprinting & Behavioral Consistency Verification (`#fingerprint`)**:
  - **Layer 1 (Passive 0-Token Telemetry Audit)**: Continuously audits local sessions across all 5 channels for reasoning-chain stripping (`reasoning_tokens == 0` on declared thinking models), 0% multi-turn prompt-cache anomalies, and unverified custom relays.
  - **Layer 2 (Zero-Key Official CLI & In-Conversation Verification)**: Proactively spawns your installed official CLIs (**`agy --print --sandbox`**, **`codex exec --ephemeral --sandbox read-only`**, **`dsh --profile headless`**) in an isolated disposable `/tmp` sandbox with one click—or delivers `[FP-Nonce]` challenges into open terminal sessions / manual chat windows—without extracting OAuth tokens, requiring API keys, or spoofing unofficial HTTP clients. Inspects the local JSONL transcript / structured CLI stream for **`tool_calls == 0` (anti-tool-cheating check)**, thinking blocks, deterministic seeded math/logic grading, and Prompt Cache hit signals as behavioral consistency evidence. (An optional collapsed advanced drawer also supports differential BPE/SentencePiece probing for self-hosted `Ollama`/`vLLM` or standalone third-party relay endpoints via [`agy_dashboard/fingerprints/baselines.json`](agy_dashboard/fingerprints/baselines.json).)

---

## Web UI Pages (10 Tabs)

| Route | Tab | Purpose |
|---|---|---|
| `/#token` | **Antigravity** | Consumer subscription threads, L1–L5 subagent trees, 5h/weekly quota bars, 100% capacity estimation, pending tool approvals |
| `/#vertex` | **Vertex AI** | Step-level `authMethod=adc` separation and GCP Vertex AI USD cost breakdown |
| `/#aistudio` | **AI Studio** | `gemini_api_key` / `gemini-api:*` isolation, Paid vs. Free Tier toggle, redacted `settings.json` readiness check |
| `/#codex` | **Codex** | Official ChatGPT Pro/Plus `rate_limits` quota bars & 100% pool capacity calibration (strictly isolated from third-party relays), incremental `~/.codex` rollout & `state_5.sqlite` analytics, fork-replay deduplication, subagent trees |
| `/#deepseek` | **DeepSeek** | `~/.dsh` `.jsonl` / `.jsonl.zstd` analytics with Beijing-time peak/off-peak CNY & USD pricing |
| `/#colab` | **Colab GPU** | Live VM hardware telemetry, CCU burn/runway ledger, 6-stage `colab-run` lifecycle pipeline |
| `/#projects` | **Projects** | 5-channel workspace rollup (Subscription + Vertex + AI Studio + Codex + DeepSeek + Colab CCU) with cross-tab jump |
| `/#review` | **Review** | SQLite FTS5 conversation archive, zero-token turn summaries, turn minimap, Handoff Markdown export |
| `/#mcp-bridge` | **MCP Bridge** | Read-only directional capability matrix, receipt verification timeline, and attention queue ([design](docs/design/MCP_BRIDGE.md)) |
| `/#fingerprint` | **Model Verify** | Passive 0-token session anomaly audit + on-demand 4D active model/relay fingerprinting (`openai` / `anthropic` / `gemini`) |

---

## Requirements & Platform Support Matrix

- **Python**: `3.9+` (standard library only; tested on macOS Python 3.9–3.12 and Linux Python 3.9–3.13).

| Platform | Web UI & CLI | WebSocket Live Delta | Feishu / Lark Cockpit | Terminal Injection & Approvals | Background Service |
|---|---|---|---|---|---|
| **macOS** | ✅ Full | ✅ `select.kqueue` | ✅ Full | ✅ `iTerm2` + `tmux` + Codex/DeepSeek native | ✅ `launchd` + `caffeinate` |
| **Linux** | ✅ Full | ✅ Stat-polling fallback | ✅ Full | ✅ `tmux` + Codex/DeepSeek native | ✅ `systemd --user` / daemon |
| **Windows (WSL2)** | ✅ Supported | ✅ Stat-polling fallback | ✅ Supported | ✅ `tmux` + Codex CLI inside WSL2 | ✅ `systemd --user` / foreground |
| **Native Windows (`win32`)** | Core under test. Current release exits at startup | Not tested | Installer blocks native Windows | Not tested | Not tested |

- **Optional Local Tools** (auto-detected when present; gracefully degraded when absent):
  - `agy` (`~/.gemini/antigravity-cli`)
  - `codex` (`~/.codex`)
  - `dsh` (`~/.dsh` + `zstd` binary for compressed `.jsonl.zstd` sessions)
  - `google-colab-cli` (`colab` / `colab-run`)
  - `tailscale` (for Mobile Gateway Tailscale auto-discovery)
  - `tmux` or `iTerm2` (for live terminal tailing & Mobile Gateway prompt/approval injection)

---

## Installation & Quick Start

### Option A: Run Directly from Git Clone (Zero Install)

```bash
# Replace <your-org> with your GitHub username/org or fork URL:
git clone https://github.com/<your-org>/agy-dashboard.git
cd agy-dashboard

# Start the Web UI on http://127.0.0.1:8795
python3 dashboard.py --port 8795 --open
```

### Option B: Install CLI Globally via `uv`, `pipx`, or Isolated `venv`

```bash
uv tool install .
# or: pipx install .
# or inside an isolated venv (recommended over macOS legacy system pip 21.2):
# python3 -m venv .venv && .venv/bin/pip install --upgrade pip && .venv/bin/pip install .

agy-dashboard --port 8795 --open
```

### Terminal Snapshot & `htop`-Style Watch Mode

```bash
# Instant 5-hour terminal table (skips remote `agy usage` RPC for <1s output)
python3 dashboard.py --cli -w 5h --no-quota

# Include live quota bars + expand child subagents under each root thread
python3 dashboard.py --cli -w 5h --children

# Show only currently open interactive terminals
python3 dashboard.py --cli --active-only --no-quota

# Live-refreshing terminal monitor (every 5s)
python3 dashboard.py --watch -w 5h

# Export full aggregated JSON snapshot
python3 dashboard.py --json -w 24h --no-quota
```

### Persistent Background Service (macOS `launchd`)

Run as a login auto-start, crash-resilient background service:

```bash
./scripts/service.sh install    # Install & start LaunchAgent on port 8795
./scripts/service.sh status     # Inspect launchd state, listening socket & /api/health
./scripts/service.sh restart    # Restart after pulling updates
./scripts/service.sh logs       # Tail stdout / stderr logs in .data/
./scripts/service.sh uninstall  # Unload and remove LaunchAgent plist
```

> **Security Note**: `scripts/service.sh` binds strictly to loopback (`127.0.0.1:8795`) by default for minimum attack surface. When enabling remote **Tailscale Mobile Gateway** access on your background service, install with:
> ```bash
> AGY_DASHBOARD_HOST=0.0.0.0 ./scripts/service.sh install
> ```

---

## Mobile Gateway (Tailscale / Opt-In Private LAN)

Pair an iOS or mobile client over encrypted Tailscale (`100.64.0.0/10`) or opt-in private LAN:

```bash
# Print pairing URI, Bearer token, and terminal ASCII QR code
python3 dashboard.py --pair

# Start server bound to 0.0.0.0:8795 for Tailscale access (LAN private IPs disabled by default)
python3 dashboard.py --mobile --port 8795

# Optional: also allow authenticated RFC1918 private LAN IPs on trusted networks
python3 dashboard.py --mobile --allow-lan --port 8795

# Rotate the persistent 256-bit Bearer token
python3 dashboard.py --rotate-mobile-token --pair
```

> If a proxy client (Clash / Surge / Stash) with Fake-IP is active on macOS or iOS, add a direct rule for Tailscale CGNAT: `IP-CIDR,100.64.0.0/10,DIRECT`.

Full REST & WebSocket protocol documentation: [`API_CONTRACT.md`](API_CONTRACT.md).

---

## Optional Integrations

### 1. Antigravity `Stop` Hook for Instant Conversation Review Sync

Register the non-blocking `Stop` hook in `~/.gemini/config/hooks.json` (safely merges alongside any existing hooks and always exits `0`):

```bash
# Works identically from a git clone OR an installed wheel/package:
python3 -m agy_dashboard.hooks --dry-run   # Preview merged hooks.json
python3 -m agy_dashboard.hooks --apply     # Enable hook
python3 -m agy_dashboard.hooks --uninstall # Remove hook
```

### 2. Feishu / Lark Mobile Cockpit (Zero-Public-IP Live Chat & Remote Control)

![Selecting a Codex session in Feishu, sending a test request and watching the card update](docs/feishu-remote.gif)

*Simulated demo with synthetic data. Select a Codex session, ask it to run tests and follow the results in the same card.*

Includes a full outbound WebSocket Long-Connection Feishu/Lark bridge so you can chat in real time from your phone with local **Antigravity (`agy`)**, **OpenAI Codex (`codex`)**, and **DeepSeek Harness (`dsh`)** sessions, watch live output in a single self-updating card, approve **Antigravity (`agy`)** tool confirmations with one tap (Codex & DeepSeek native adapters support real-time messaging, progress viewing, and `/stop` turn cancellation while keeping tool approvals local), and control Away Mode:

```bash
# One-command bootstrap for Feishu (use --brand lark for Lark International)
python3 integrations/feishu/bootstrap.py \
  --brand feishu \
  --app-id "cli_YOUR_APP_ID" \
  --app-secret "YOUR_APP_SECRET" \
  --install-stop-hook

~/.gemini/feishu_bridge/agy-feishu start
~/.gemini/feishu_bridge/agy-feishu pair-code
```

- 📱 **Complete Step-by-Step Bot Creation, Scopes JSON, Custom Menu & Pairing Guide**: **[`docs/FEISHU_SETUP.md`](docs/FEISHU_SETUP.md)** ([简体中文指南](docs/FEISHU_SETUP.zh-CN.md))
- 🔧 **Native Codex & DeepSeek Adapter Architecture & Boundaries**: [`integrations/feishu/README.md`](integrations/feishu/README.md)

---

## Configuration & Environment Variables

Configuration precedence is unified across `dashboard.py`, `agy-dashboard`, and `scripts/service.sh`: **`CLI flags > Environment variables > Defaults`**.

| Variable | Default | Scope & Description |
|---|---|---|
| `AGY_DASHBOARD_HOST` | `127.0.0.1` (`0.0.0.0` with `--mobile`) | Foreground CLI & `service.sh`: bind address for HTTP & WebSocket server |
| `AGY_DASHBOARD_PORT` | `8795` | Foreground CLI, `service.sh`, local `Stop` hook, and Feishu bridge: listen/target port |
| `AGY_DASHBOARD_URL` | `http://127.0.0.1:<AGY_DASHBOARD_PORT>` | Stop hook & Feishu bridge: full URL override when Dashboard runs on another host/port |
| `AGY_MOBILE_ALLOW_LAN` | `0` (`false`) | Mobile Gateway (`--allow-lan` / `--no-allow-lan` > `AGY_MOBILE_ALLOW_LAN=0\|1` > saved config > `false`): permit authenticated RFC1918 LAN IPs |
| `AGY_DASHBOARD_LABEL` | `com.agy-dashboard.server` | `service.sh`: macOS `launchd` LaunchAgent label |
| `AGY_DASHBOARD_DATA_DIR` | `<repo>/.data` (or `~/.local/share/agy-dashboard` when installed as a package) | All processes (`0o700` dir): SQLite archive (`0o600`), caches, and service configs |
| `MCP_BRIDGE_DB` / `MCP_BRIDGE_DATA_DIR` | `<data_dir>/mcp_bridge/bridge.db` | `#mcp-bridge`: path override for the read-only SQLite event database |

---

## Security & Privacy

- **100% Local Execution**: No telemetry or analytics leave your machine.
- **Owner-Only Storage (`0o700` / `0o600`)**: Runtime directories (`.data/`, `~/.gemini/feishu_bridge`) are enforced at `0o700`, and SQLite databases (including `-wal`/`-shm`), tokens, and caches are enforced at `0o600` and excluded via `.gitignore`.
- **Automatic Secret Scrubbing**: Common API keys, GitHub/Slack/AWS tokens, Bearer headers, and URL query tokens are redacted across caches, API payloads, git diffs, Feishu terminal streams, and logs.

Please review [`SECURITY.md`](SECURITY.md) before enabling `--mobile` or `0.0.0.0` binding.

---

## Testing & Development

```bash
# Full-repository Python & per-file JS/MJS syntax verification
python3 -c 'import py_compile, subprocess; [py_compile.compile(f, doraise=True) for f in subprocess.check_output(["git", "ls-files", "*.py"], text=True).splitlines()]'
for f in $(git ls-files '*.js' '*.mjs'); do node --check "$f"; done

# Core Python, Feishu (requires lark-oapi), & Node test suites
python3 -m unittest discover -s tests -v
python3 -m unittest discover -s integrations/feishu -p 'test_*.py' -v
node --test tests/test_stats_refresh.mjs tests/test_mcp_bridge.mjs tests/test_fingerprint.mjs integrations/feishu/deepseek/plugin.test.js
```

See [`CONTRIBUTING.md`](CONTRIBUTING.md) for architecture and contribution guidelines.

---

## License

Released under the [MIT License](LICENSE).
