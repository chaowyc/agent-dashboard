# Security Policy

## Security Model & Network Boundaries

`agy-dashboard` inspects local AI coding agent transcripts, CLI logs, git working trees, and live terminal sessions (`iTerm2` / `tmux`). Because Mobile Gateway endpoints can also inject prompts and tool-confirmation keystrokes into live terminal sessions, network boundaries are enforced at the socket/request layer before any route handler runs:

1. **Loopback Default (`127.0.0.1:8795`)**
   - Both foreground `python3 dashboard.py` / `agy-dashboard` and `./scripts/service.sh install` bind strictly to loopback (`127.0.0.1`) by default unless `--mobile`, `--host 0.0.0.0`, or `AGY_DASHBOARD_HOST=0.0.0.0` is explicitly specified.
2. **Mobile Gateway (`--mobile` / `AGY_DASHBOARD_HOST=0.0.0.0`)**
   - Every HTTP request (including static assets and `/api/events` SSE) and `/ws/mobile` WebSocket upgrade passes `MobileAuthManager.authorize_request` before route dispatch:
     - **Loopback (`127.0.0.0/8`, `::1`)**: Allowed locally without a Bearer header so local browser tabs, CLI hooks (`POST /api/review/hook`), and local bridges work seamlessly.
     - **Tailscale CGNAT (`100.64.0.0/10`, `fd7a:115c:a1e0::/48`)**: Requires a valid **256-bit URL-safe Bearer Token** (constant-time `hmac.compare_digest`), protected in transit by Tailscale's WireGuard encryption.
     - **Private RFC1918 LAN (`10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`, `169.254.0.0/16`, `fc00::/7`, `fe80::/10`)**: **Disabled by default** (`"allow_lan_private": false` in `.data/mobile_gateway.json`). Precedence is strictly `--allow-lan` / `--no-allow-lan` > explicit `AGY_MOBILE_ALLOW_LAN=0|1` > saved `mobile_gateway.json` > `false`. Standard REST endpoints strictly require the `Authorization: Bearer <token>` header and reject URL `?token=` parameters (`?token=` is accepted solely on `/ws/mobile` and `/api/events` for browser stream APIs).
     - **Public / External IPs**: Unconditionally rejected with `403 ip_not_allowed`, even if a valid Bearer Token is supplied.
3. **Never Expose via Public Reverse Proxies**
   - Do **not** place `agy-dashboard` behind a localhost reverse proxy (`nginx`, Cloudflare Tunnel, `ngrok`, etc.) without authenticating upstream—requests arriving from a local proxy appear as `127.0.0.1` and would inherit loopback trust!

## Local Data Permissions & Credential Redaction

- **Zero Cloud Telemetry**: All parsing, incremental SQLite archiving, cost/quota estimation, and Mode A turn summarization execute **100% locally** using the Python standard library. Opt-in Mode B LLM summarization is disabled by default.
- **Directory (`0o700`) & File Permissions (`0o600`)**: Runtime data directories (`.data/`, `~/.gemini/feishu_bridge`) are enforced at `0o700`, and sensitive local databases/configs (`mobile_gateway.json`, `conversation_reviews.db` + `-wal`/`-shm`, `review_config.json`, `model_fingerprints.db`, `quota_cache.json`, `cli_auth_spans.json`, `codex_cache.json`, `deepseek_cache.json`, `away_mode_config.json`, `remote_control_config.json`, and Feishu `config.json`) are enforced at `0o600` owner-only permissions on POSIX filesystems (macOS, Linux, WSL2). Native Windows (`win32`) is intentionally unsupported because POSIX `flock` and `0o600` mode bits do not provide equivalent ACL isolation.
- **Active API Probe Safeguards (`/#fingerprint`)**:
  - Custom endpoint active probes (`POST /api/fingerprint/probe`) and CLI runs (`POST /api/fingerprint/cli/run`) are restricted to loopback callers (`127.0.0.1` / `::1`); remote authenticated clients cannot use the server to probe arbitrary URLs.
  - Outbound targets are classified with `ipaddress` + `socket.getaddrinfo` DNS validation: link-local, cloud metadata (`169.254.0.0/16`, `100.100.100.200`, `fe80::/10`, `metadata.google.internal`), unspecified, and multicast addresses are unconditionally blocked; private LAN IPs and non-standard localhost ports require explicit opt-in (`allow_local_target` / `AGY_FP_ALLOW_LOCAL_TARGETS=1` or a configured preset).
  - HTTP 30x redirects are blocked (`_NoRedirectHandler`) to prevent redirect-based SSRF and cross-origin `Authorization` header leakage.
  - Preset environment variable keys are strictly bound to the preset's configured `(scheme, host, port)` origin and cannot be redirected to a user-overridden host.
  - Ephemeral API keys supplied for an on-demand probe are never written to a config table, and both the exact literal key string (raw + URL-encoded) and standard credential regex patterns are scrubbed from persisted probe reports and error messages before SQLite storage.
- **Feishu Bridge Pairing & Output Redaction**:
  - The 6-digit Feishu pairing code is masked in `bridge.log` and `agy-feishu status` (retrievable locally only via `~/.gemini/feishu_bridge/agy-feishu pair-code`), automatically rotates immediately upon successful `/pair`, and rate-limits repeated failed `/pair` attempts.
  - Both core Dashboard endpoints and Feishu terminal/hook outputs apply a unified 9-category credential redaction set. Regex scrubbing is a defense-in-depth safeguard and cannot guarantee detection of arbitrary custom secrets—treat paired mobile accounts with the same trust level as your workstation.
- **Token Rotation**: Rotate the Mobile Gateway token at any time:
  ```bash
  agy-dashboard --rotate-mobile-token --pair
  ```

## Reporting a Vulnerability

Please **do not** open a public GitHub issue for security vulnerabilities (such as authentication bypass, path traversal, command/AppleScript injection, or credential leakage).

Instead, please report vulnerabilities privately via **GitHub Security Advisories** ("Report a vulnerability" under the repository's **Security** tab), including:
- Affected file/endpoint and reproduction steps
- Impact assessment (loopback vs LAN/Tailscale reachability)
- Suggested remediation if available

We aim to acknowledge reports within 72 hours and coordinate a fix before public disclosure.
