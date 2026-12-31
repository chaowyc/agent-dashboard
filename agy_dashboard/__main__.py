#!/usr/bin/env python3
"""Package CLI & Web Server entrypoint (`python3 -m agy_dashboard` / `agy-dashboard`)."""

from __future__ import annotations

import argparse
import json
import os
import sys
import webbrowser

from . import __version__
from .cli import run_cli
from .collector import AgyTokenCollector
from .mobile_auth import MobileAuthManager, resolve_mobile_auth_config_path
from .server import run_server


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Monitor token consumption, quota capacity, Colab GPUs, and sessions across parallel Antigravity (agy), Codex, and DeepSeek threads."
    )
    parser.add_argument(
        "-V",
        "--version",
        action="version",
        version=f"agy-dashboard {__version__}",
    )
    parser.add_argument(
        "--cli",
        action="store_true",
        help="Print a rich terminal snapshot table and exit instead of starting the web server.",
    )
    parser.add_argument(
        "--watch",
        action="store_true",
        help="Run a live-updating htop-style terminal dashboard.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Dump aggregated JSON metrics to stdout and exit.",
    )
    parser.add_argument(
        "-w",
        "--window",
        default="5h",
        choices=["1h", "5h", "24h", "7d", "all"],
        help="Time window for CLI/JSON mode (default: 5h, matching AGY 5-hour quota window).",
    )
    parser.add_argument(
        "--active-only",
        action="store_true",
        help="Only show currently open terminal threads in CLI mode.",
    )
    parser.add_argument(
        "--children",
        action="store_true",
        help="Expand top child subagents/swarm workers under each thread in CLI mode.",
    )
    parser.add_argument(
        "--no-quota",
        action="store_true",
        help="Skip synchronous `agy usage --json` call in one-shot CLI/JSON mode for instant (<1s) output.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=25,
        help="Max threads to display in CLI mode (0 for all, default: 25).",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=5.0,
        help="Refresh interval in seconds for --watch mode (default: 5.0).",
    )
    env_host = (os.environ.get("AGY_DASHBOARD_HOST") or "").strip() or "127.0.0.1"
    raw_env_port = (os.environ.get("AGY_DASHBOARD_PORT") or "").strip()
    try:
        env_port = int(raw_env_port) if raw_env_port else 8795
    except ValueError:
        env_port = 8795
    parser.add_argument(
        "--host",
        default=env_host,
        help="Bind host for web server (default: AGY_DASHBOARD_HOST or 127.0.0.1).",
    )
    parser.add_argument(
        "-p",
        "--port",
        type=int,
        default=env_port,
        help="Bind port for web server (default: AGY_DASHBOARD_PORT or 8795).",
    )
    parser.add_argument(
        "--open",
        action="store_true",
        help="Automatically open the web dashboard in your default browser.",
    )
    parser.add_argument(
        "--cli-dir",
        default=None,
        help="Override path to ~/.gemini/antigravity-cli directory.",
    )
    parser.add_argument(
        "--no-desktop",
        action="store_true",
        help="Exclude ~/.gemini/antigravity Desktop app conversations.",
    )
    parser.add_argument(
        "--mobile",
        action="store_true",
        help="Shortcut to bind web/mobile gateway on 0.0.0.0 for Tailscale access.",
    )
    lan_group = parser.add_mutually_exclusive_group()
    lan_group.add_argument(
        "--allow-lan",
        dest="allow_lan",
        action="store_const",
        const=True,
        default=None,
        help="Explicitly allow authenticated RFC1918 private LAN IPs in Mobile Gateway (.data/mobile_gateway.json).",
    )
    lan_group.add_argument(
        "--no-allow-lan",
        dest="allow_lan",
        action="store_const",
        const=False,
        help="Disable RFC1918 private LAN IPs in Mobile Gateway (.data/mobile_gateway.json), restricting non-loopback access to Tailscale.",
    )
    parser.add_argument(
        "--pair",
        action="store_true",
        help="Print Tailscale mobile pairing URI, QR code & Bearer token, then exit.",
    )
    parser.add_argument(
        "--rotate-mobile-token",
        action="store_true",
        help="Rotate persistent mobile gateway Bearer token before serving or printing pairing QR.",
    )
    return parser.parse_args()


def _print_pairing_info(info: dict) -> None:
    ts = info.get("tailscale") or {}
    state = ts.get("backend_state") or "Unknown"
    ts_ip = ts.get("ipv4") or "(未检测到 active Tailscale 100.64.x.y)"
    dns_name = ts.get("dns_name") or "-"
    lan_ips = ", ".join(ts.get("lan_ips") or []) or "-"

    print("=== AGY Mobile Gateway 配对信息 ===")
    print(f"Tailscale 状态 : {state} | IPv4: {ts_ip} | MagicDNS: {dns_name}")
    print(f"局域网 IP      : {lan_ips}")
    print(f"目标访问地址   : {info.get('http_base_url')}")
    print(f"WebSocket URL  : {info.get('ws_url')}")
    print(f"Bearer Token   : {info.get('token')}")
    print(f"Pair URI       : {info.get('pair_uri')}")
    print(f"Pair JSON      : {info.get('qr_json')}")
    if not ts.get("running"):
        print("\n⚠️  检测到 Tailscale 当前未处于 Running 状态；请先打开 Tailscale 或执行 `tailscale up` 后手机端即可通过 100.64.x.y 直连。")
    print("💡 若本机/手机开启了代理 (Clash / Surge / Stash 等)，请确保规则放行: IP-CIDR,100.64.0.0/10,DIRECT")
    qr_ascii = info.get("qr_ascii") or ""
    if qr_ascii:
        print("\n请使用移动端客户端或相机扫码配对：\n")
        print(qr_ascii)
    print("")


def main() -> None:
    args = parse_args()
    if sys.platform == "win32":
        sys.stderr.write(
            "Error: Native Windows (win32) is not supported because AGY Dashboard relies on "
            "POSIX file locks, process groups, and owner-only 0600 permissions.\n"
            "Please run inside Windows Subsystem for Linux (WSL2), Linux, or macOS.\n"
        )
        raise SystemExit(2)
    if args.mobile and args.host == "127.0.0.1":
        args.host = "0.0.0.0"

    auth_mgr: MobileAuthManager | None = None
    if args.allow_lan is not None or args.rotate_mobile_token or args.pair:
        auth_mgr = MobileAuthManager(config_path=resolve_mobile_auth_config_path(args.cli_dir))
        if args.allow_lan is not None:
            auth_mgr.set_allow_lan_private(bool(args.allow_lan))
        if args.rotate_mobile_token:
            auth_mgr.rotate_token()
            print(f"✅ 已生成新的 Mobile Gateway Bearer Token ({auth_mgr.config_path})")
        if args.pair:
            info = auth_mgr.build_pairing_info(
                port=args.port,
                bind_host=args.host,
                include_secret=True,
                include_qr_ascii=True,
            )
            _print_pairing_info(info)
            return

    collector = AgyTokenCollector(
        cli_dir=args.cli_dir,
        include_desktop=not args.no_desktop,
        enable_quota_probe=not args.no_quota,
    )

    if args.json:
        data = collector.collect(
            window=args.window,
            refresh_quota=False,
            blocking_quota=not args.no_quota,
        )
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return

    if args.cli or args.watch:
        run_cli(
            collector=collector,
            window=args.window,
            watch=args.watch,
            interval=args.interval,
            limit=args.limit,
            active_only=args.active_only,
            show_children=args.children,
            with_quota=not args.no_quota,
        )
        return

    if args.open:
        open_host = "127.0.0.1" if args.host in ("0.0.0.0", "::") else args.host
        webbrowser.open(f"http://{open_host}:{args.port}")

    run_server(collector=collector, host=args.host, port=args.port, auth_manager=auth_mgr)


if __name__ == "__main__":
    main()
