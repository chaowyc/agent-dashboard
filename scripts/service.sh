#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"

LABEL="${AGY_DASHBOARD_LABEL:-com.agy-dashboard.server}"
HOST="${AGY_DASHBOARD_HOST:-127.0.0.1}"
PORT="${AGY_DASHBOARD_PORT:-8795}"
CHECK_HOST="${HOST}"
if [[ "${CHECK_HOST}" == "0.0.0.0" || "${CHECK_HOST}" == "::" ]]; then
  CHECK_HOST="127.0.0.1"
fi
PLIST_DIR="${HOME}/Library/LaunchAgents"
PLIST_PATH="${PLIST_DIR}/${LABEL}.plist"
DATA_DIR="${AGY_DASHBOARD_DATA_DIR:-${ROOT_DIR}/.data}"
OUT_LOG="${DATA_DIR}/dashboard.out.log"
ERR_LOG="${DATA_DIR}/dashboard.err.log"
PYTHON_BIN="${AGY_DASHBOARD_PYTHON:-/usr/bin/python3}"
if [[ ! -x "${PYTHON_BIN}" ]]; then
  PYTHON_BIN="$(command -v python3)"
fi
UID_NUM="$(id -u)"

render_plist() {
  local path_val="${HOME}/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
  local allow_lan_xml=""
  if [[ -n "${AGY_MOBILE_ALLOW_LAN:-}" ]]; then
    allow_lan_xml="    <key>AGY_MOBILE_ALLOW_LAN</key>
    <string>${AGY_MOBILE_ALLOW_LAN}</string>
"
  fi
  cat <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>${LABEL}</string>
  <key>ProgramArguments</key>
  <array>
    <string>${PYTHON_BIN}</string>
    <string>-u</string>
    <string>${ROOT_DIR}/dashboard.py</string>
    <string>--host</string>
    <string>${HOST}</string>
    <string>--port</string>
    <string>${PORT}</string>
  </array>
  <key>WorkingDirectory</key>
  <string>${ROOT_DIR}</string>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>ThrottleInterval</key>
  <integer>5</integer>
  <key>EnvironmentVariables</key>
  <dict>
    <key>HOME</key>
    <string>${HOME}</string>
    <key>PATH</key>
    <string>${path_val}</string>
    <key>PYTHONUNBUFFERED</key>
    <string>1</string>
    <key>AGY_DASHBOARD_DATA_DIR</key>
    <string>${DATA_DIR}</string>
${allow_lan_xml}    <key>NO_PROXY</key>
    <string>127.0.0.1,localhost,100.64.0.0/10,.ts.net,open.feishu.cn,.feishu.cn,open.larksuite.com,.larksuite.com</string>
    <key>no_proxy</key>
    <string>127.0.0.1,localhost,100.64.0.0/10,.ts.net,open.feishu.cn,.feishu.cn,open.larksuite.com,.larksuite.com</string>
  </dict>
  <key>StandardOutPath</key>
  <string>${OUT_LOG}</string>
  <key>StandardErrorPath</key>
  <string>${ERR_LOG}</string>
</dict>
</plist>
EOF
}

stop_manual_port_holder() {
  local pids
  pids="$(lsof -tiTCP:"${PORT}" -sTCP:LISTEN 2>/dev/null || true)"
  if [[ -z "${pids}" ]]; then
    return 0
  fi
  for pid in ${pids}; do
    local cmd
    cmd="$(ps -p "${pid}" -o command= 2>/dev/null || true)"
    if [[ "${cmd}" == *"dashboard.py"* ]]; then
      echo "Stopping existing manual dashboard process PID ${pid} on port ${PORT}..."
      kill "${pid}" 2>/dev/null || true
      for _ in $(seq 1 20); do
        if ! kill -0 "${pid}" 2>/dev/null; then
          break
        fi
        sleep 0.1
      done
    fi
  done
}

wait_healthy() {
  for _ in $(seq 1 25); do
    local health
    health="$(curl -s --max-time 2 "http://${CHECK_HOST}:${PORT}/api/health" 2>/dev/null || true)"
    if [[ "${health}" == *'"ok":true'* || "${health}" == *'"ok": true'* ]]; then
      echo "Service healthy at http://${CHECK_HOST}:${PORT} (bind ${HOST}:${PORT}) -> ${health}"
      return 0
    fi
    sleep 0.25
  done
  echo "Warning: service started but /api/health did not respond in time. Check logs:" >&2
  echo "  ${ERR_LOG}" >&2
  return 1
}

bootout_service() {
  launchctl bootout "gui/${UID_NUM}/${LABEL}" 2>/dev/null || \
    launchctl bootout "gui/${UID_NUM}" "${PLIST_PATH}" 2>/dev/null || \
    launchctl unload -w "${PLIST_PATH}" 2>/dev/null || true
}

bootstrap_service() {
  if ! launchctl bootstrap "gui/${UID_NUM}" "${PLIST_PATH}" 2>/dev/null; then
    launchctl load -w "${PLIST_PATH}"
  fi
}

rotate_log_if_large() {
  local log_file="$1"
  local max_bytes="${2:-5242880}"
  if [[ -f "${log_file}" ]]; then
    local sz
    sz="$(wc -c < "${log_file}" 2>/dev/null || echo 0)"
    if [[ "${sz}" -gt "${max_bytes}" ]]; then
      mv -f "${log_file}" "${log_file}.1" 2>/dev/null || : > "${log_file}"
      echo "Rotated large log $(basename "${log_file}") (${sz} bytes)"
    fi
  fi
}

rotate_logs() {
  mkdir -p "${DATA_DIR}"
  rotate_log_if_large "${OUT_LOG}" 5242880
  rotate_log_if_large "${ERR_LOG}" 5242880
}

cmd="${1:-status}"
case "${cmd}" in
  plist)
    render_plist
    ;;
  install)
    mkdir -p "${PLIST_DIR}" "${DATA_DIR}"
    bootout_service
    stop_manual_port_holder
    rotate_logs
    render_plist > "${PLIST_PATH}"
    bootstrap_service
    launchctl enable "gui/${UID_NUM}/${LABEL}" 2>/dev/null || true
    echo "Installed LaunchAgent: ${PLIST_PATH}"
    wait_healthy
    ;;
  uninstall)
    bootout_service
    rm -f "${PLIST_PATH}"
    echo "Uninstalled LaunchAgent: ${PLIST_PATH}"
    ;;
  start)
    if [[ ! -f "${PLIST_PATH}" ]]; then
      echo "Plist not installed yet; run: $0 install" >&2
      exit 1
    fi
    stop_manual_port_holder
    rotate_logs
    bootstrap_service 2>/dev/null || launchctl kickstart -k "gui/${UID_NUM}/${LABEL}"
    wait_healthy
    ;;
  stop)
    bootout_service
    stop_manual_port_holder
    echo "Stopped ${LABEL}"
    ;;
  restart)
    if [[ ! -f "${PLIST_PATH}" ]]; then
      echo "Plist not installed yet; run: $0 install" >&2
      exit 1
    fi
    rotate_logs
    if launchctl print "gui/${UID_NUM}/${LABEL}" >/dev/null 2>&1; then
      launchctl kickstart -k "gui/${UID_NUM}/${LABEL}"
    else
      stop_manual_port_holder
      bootstrap_service
    fi
    wait_healthy
    ;;
  status)
    echo "Label: ${LABEL}"
    echo "Plist: ${PLIST_PATH} ($([[ -f "${PLIST_PATH}" ]] && echo exists || echo missing))"
    if launchctl print "gui/${UID_NUM}/${LABEL}" >/dev/null 2>&1; then
      launchctl print "gui/${UID_NUM}/${LABEL}" | grep -E "state =|pid =|last exit code =" | sed 's/^/  /' || true
    else
      echo "  launchd job: not loaded"
    fi
    echo "Listening on ${PORT}:"
    lsof -nP -iTCP:"${PORT}" -sTCP:LISTEN 2>/dev/null || echo "  (none)"
    echo "Health:"
    curl -s --max-time 2 "http://${CHECK_HOST}:${PORT}/api/health" 2>/dev/null || echo "  (unreachable)"
    echo ""
    ;;
  pair)
    "${PYTHON_BIN}" "${ROOT_DIR}/dashboard.py" --pair --host "${HOST}" --port "${PORT}"
    ;;
  logs)
    echo "=== ${OUT_LOG} (last 30 lines) ==="
    tail -n 30 "${OUT_LOG}" 2>/dev/null || echo "(empty)"
    echo "=== ${ERR_LOG} (last 30 lines) ==="
    tail -n 30 "${ERR_LOG}" 2>/dev/null || echo "(empty)"
    ;;
  *)
    cat <<USAGE
Usage: $0 {install|uninstall|start|stop|restart|status|pair|logs|plist}

Environment overrides:
  AGY_DASHBOARD_HOST      Bind host (default: 127.0.0.1 loopback; set 0.0.0.0 for Tailscale Mobile Gateway)
  AGY_DASHBOARD_PORT      Bind port (default: 8795)
  AGY_DASHBOARD_DATA_DIR  Runtime data directory (default: <repo>/.data, 0700 permissions)
  AGY_MOBILE_ALLOW_LAN    Set 1 to allow authenticated RFC1918 private LAN IPs (default: 0 / Tailscale-only)
  AGY_DASHBOARD_LABEL     launchd label (default: com.agy-dashboard.server)
USAGE
    exit 1
    ;;
esac
