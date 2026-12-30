#!/usr/bin/env python3
"""One-command bootstrapper for the local Feishu / Lark Mobile Cockpit Bridge.

Installs the bundled clean runtime into `~/.gemini/feishu_bridge`, creates the
isolated Python `.venv` (`lark-oapi`), applies the multi-agent (Antigravity +
Codex + DeepSeek) extension, writes `config.json` (`0600`), and optionally
registers the non-blocking Antigravity `Stop` hook.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path


HERE = Path(__file__).resolve().parent
RUNTIME_DIR = HERE / "runtime"
REPO_ROOT = HERE.parent.parent


def _ensure_private_dir(p: Path) -> None:
    if p.exists() and not p.is_dir():
        raise ValueError(f"Target path exists and is not a directory: {p}")
    p.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(p, 0o700)


def _copy_runtime_tree(bridge_dir: Path) -> None:
    if not (RUNTIME_DIR / "bridge_lib").is_dir():
        raise RuntimeError(f"Bundled runtime directory missing: {RUNTIME_DIR}")

    _ensure_private_dir(bridge_dir)
    for sub in ("sessions", "queue", "run", "logs", "bridge_lib"):
        _ensure_private_dir(bridge_dir / sub)

    for top_name in ("agy-feishu", "bridge_daemon.py", "hook_stop.py"):
        src = RUNTIME_DIR / top_name
        dst = bridge_dir / top_name
        shutil.copy2(src, dst)
        os.chmod(dst, 0o755)

    backup_dir = bridge_dir / ".native-bridge-backup-v1"
    for py_src in sorted((RUNTIME_DIR / "bridge_lib").glob("*.py")):
        dst = bridge_dir / "bridge_lib" / py_src.name
        bak = backup_dir / py_src.name
        # If native extension was already installed on the exact current upstream, keep backup intact so install.py stays idempotent
        if dst.exists() and bak.is_file() and bak.read_bytes() == py_src.read_bytes():
            os.chmod(dst, 0o600)
            continue
        if bak.is_file():
            bak.unlink()
        shutil.copy2(py_src, dst)
        os.chmod(dst, 0o600)


def _ensure_venv(bridge_dir: Path, python_bin: str) -> Path:
    venv_dir = bridge_dir / ".venv"
    venv_py = venv_dir / "bin" / "python"
    if not venv_py.is_file():
        print(f"[1/4] Creating isolated virtual environment at {venv_dir} ...")
        subprocess.run([python_bin, "-m", "venv", str(venv_dir)], check=True)
    chk = subprocess.run(
        [str(venv_py), "-c", "import lark_oapi"],
        capture_output=True,
        text=True,
    )
    if chk.returncode != 0:
        print("[2/4] Installing official Feishu SDK (`lark-oapi>=1.4.0`) into .venv ...")
        subprocess.run(
            [str(venv_py), "-m", "pip", "install", "--upgrade", "pip", "lark-oapi>=1.4.0"],
            check=True,
        )
    else:
        print("[2/4] Official Feishu SDK (`lark-oapi`) is already installed in .venv.")
    return venv_py


def _install_stop_hooks(bridge_dir: Path, hooks_path: Path) -> None:
    existing: dict = {}
    if hooks_path.exists():
        if not hooks_path.is_file():
            raise ValueError(f"Hooks path is not a regular file: {hooks_path}")
        try:
            with open(hooks_path, "r", encoding="utf-8") as f:
                loaded = json.load(f)
        except Exception as exc:
            raise ValueError(f"Invalid JSON in {hooks_path} ({exc}); refusing to overwrite.") from exc
        if not isinstance(loaded, dict):
            raise ValueError(f"Expected JSON object in {hooks_path}; refusing to overwrite.")
        existing = loaded

    py_bin = "/usr/bin/python3" if os.path.exists("/usr/bin/python3") else sys.executable
    existing["agy-feishu-bridge"] = {
        "enabled": True,
        "Stop": [
            {
                "type": "command",
                "command": f"{py_bin} {bridge_dir / 'hook_stop.py'}",
                "timeout": 3,
            }
        ],
    }
    review_hook = REPO_ROOT / "scripts" / "agy_stop_review_hook.py"
    if review_hook.is_file() and "agy-dashboard-review" not in existing:
        existing["agy-dashboard-review"] = {
            "enabled": True,
            "Stop": [
                {
                    "type": "command",
                    "command": f"{py_bin} {review_hook}",
                    "timeout": 5,
                }
            ],
        }

    hooks_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_p = hooks_path.with_suffix(".json.tmp")
    tmp_p.write_text(json.dumps(existing, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp_p, hooks_path)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Bootstrap and configure the Feishu / Lark Mobile Cockpit Bridge for Agent Resource Dashboard."
    )
    parser.add_argument(
        "--bridge-dir",
        type=Path,
        default=Path.home() / ".gemini" / "feishu_bridge",
        help="Target installation directory (default: ~/.gemini/feishu_bridge)",
    )
    parser.add_argument(
        "--profile-dir",
        type=Path,
        default=Path.home() / ".dsh" / "profiles" / "desktop",
        help="DeepSeek Harness Desktop profile path (auto-skipped if not installed)",
    )
    parser.add_argument("--bridge-only", action="store_true", help="Skip DeepSeek Desktop plugin link")
    parser.add_argument("--skip-venv", action="store_true", help="Skip .venv creation and pip install")
    parser.add_argument("--app-id", default=os.environ.get("FEISHU_APP_ID", ""), help="Feishu/Lark App ID (cli_...)")
    parser.add_argument(
        "--app-secret",
        default=os.environ.get("FEISHU_APP_SECRET", ""),
        help="Feishu/Lark App Secret (stored locally with 0600 permissions)",
    )
    parser.add_argument(
        "--brand",
        choices=("feishu", "lark"),
        default="",
        help="Platform domain: 'feishu' (open.feishu.cn) or 'lark' (open.larksuite.com)",
    )
    parser.add_argument(
        "--install-stop-hook",
        action="store_true",
        help="Register non-blocking Antigravity Stop hook in ~/.gemini/config/hooks.json",
    )
    parser.add_argument(
        "--hooks-file",
        type=Path,
        default=Path.home() / ".gemini" / "config" / "hooks.json",
        help="Path to Antigravity hooks.json",
    )
    args = parser.parse_args()
    if sys.platform == "win32":
        raise RuntimeError(
            "Native Windows (win32) is not supported by Feishu bridge. Please run inside WSL2 (Ubuntu/Debian), Linux, or macOS."
        )

    bridge_dir = args.bridge_dir.expanduser().resolve()
    cfg_path = bridge_dir / "config.json"
    if bridge_dir.exists() and not bridge_dir.is_dir():
        raise ValueError(f"Target bridge path exists and is not a directory: {bridge_dir}")
    # Pre-validate existing config.json & hooks.json BEFORE copying any files so corrupted configs fail fast untouched
    if cfg_path.exists():
        if not cfg_path.is_file():
            raise ValueError(f"Config path is not a regular file: {cfg_path}")
        try:
            loaded_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise ValueError(
                f"Corrupted JSON in existing {cfg_path} ({exc}); refusing to overwrite. Fix or back up the file first."
            ) from exc
        if not isinstance(loaded_cfg, dict):
            raise ValueError(f"Expected JSON object in existing {cfg_path}; refusing to overwrite.")
    if args.install_stop_hook and args.hooks_file.expanduser().exists():
        hp = args.hooks_file.expanduser()
        if not hp.is_file():
            raise ValueError(f"Hooks path is not a regular file: {hp}")
        try:
            loaded_hk = json.loads(hp.read_text(encoding="utf-8"))
        except Exception as exc:
            raise ValueError(f"Invalid JSON in existing {hp} ({exc}); refusing to overwrite.") from exc
        if not isinstance(loaded_hk, dict):
            raise ValueError(f"Expected JSON object in existing {hp}; refusing to overwrite.")

    print(f"[1/4] Installing Feishu bridge runtime into {bridge_dir} ...")
    _copy_runtime_tree(bridge_dir)

    run_py = sys.executable
    if not args.skip_venv:
        run_py = str(_ensure_venv(bridge_dir, sys.executable))

    print("[3/4] Activating multi-agent bridge extensions (Antigravity + Codex + DeepSeek) ...")
    install_cmd = [run_py, str(HERE / "install.py"), "--bridge-dir", str(bridge_dir)]
    dsh_pkg = args.profile_dir.expanduser() / "package.json"
    if args.bridge_only or not dsh_pkg.is_file():
        install_cmd.append("--bridge-only")
    else:
        install_cmd.extend(["--profile-dir", str(args.profile_dir.expanduser())])
    subprocess.run(install_cmd, check=True)

    sys.path.insert(0, str(bridge_dir))
    from bridge_lib.env_config import BridgeConfig, domain_for_brand  # type: ignore

    cfg_path = bridge_dir / "config.json"
    cfg = BridgeConfig.load(str(cfg_path))
    if args.brand:
        cfg.brand = args.brand
        cfg.domain = domain_for_brand(args.brand)
    if args.app_id.strip():
        cfg.app_id = args.app_id.strip()
    if args.app_secret.strip():
        cfg.app_secret = args.app_secret.strip()
    tmp_cfg = bridge_dir / f"config.json.tmp.{os.getpid()}"
    fd = os.open(str(tmp_cfg), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(cfg.to_dict(), f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.chmod(tmp_cfg, 0o600)
        os.replace(tmp_cfg, cfg_path)
        os.chmod(cfg_path, 0o600)
    except Exception:
        tmp_cfg.unlink(missing_ok=True)
        raise

    if args.install_stop_hook:
        _install_stop_hooks(bridge_dir, args.hooks_file.expanduser())
        print(f"      Registered Stop hook in {args.hooks_file.expanduser()}")

    cli_cmd = bridge_dir / "agy-feishu"
    print("[4/4] Feishu bridge bootstrap complete!")
    print(f"      Config file (0600): {cfg_path}")
    print(f"      Platform domain   : {cfg.brand} ({cfg.domain})")
    if cfg.app_id and cfg.app_secret:
        print(f"      Start service     : {cli_cmd} start")
        print(f"      Retrieve pair code: {cli_cmd} pair-code")
    else:
        print(f"      Next step         : Fill `app_id` and `app_secret` in {cfg_path} (or re-run with --app-id/--app-secret),")
        print(f"                          then run `{cli_cmd} start` and `{cli_cmd} pair-code`.")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (ValueError, RuntimeError, OSError) as exc:
        sys.stderr.write(f"Error: {exc}\n")
        raise SystemExit(1)
