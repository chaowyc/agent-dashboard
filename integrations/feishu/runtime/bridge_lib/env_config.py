"""Environment detection, proxy bypass, and secure config persistence."""

from __future__ import annotations

import json
import os
import secrets
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

BASE_DIR = os.path.expanduser("~/.gemini/feishu_bridge")
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
SESSIONS_DIR = os.path.join(BASE_DIR, "sessions")
REGISTRY_PATH = os.path.join(SESSIONS_DIR, "registry.json")
QUEUE_DIR = os.path.join(BASE_DIR, "queue")
RUN_DIR = os.path.join(BASE_DIR, "run")
LOGS_DIR = os.path.join(BASE_DIR, "logs")
WAKE_SOCK_PATH = os.path.join(RUN_DIR, "wake.sock")

FEISHU_DOMAIN = "https://open.feishu.cn"
LARK_DOMAIN = "https://open.larksuite.com"

NO_PROXY_HOSTS = (
    "open.feishu.cn,feishu.cn,.feishu.cn,.feishucdn.com,"
    "open.larksuite.com,larksuite.com,.larksuite.com,"
    "127.0.0.1,localhost"
)

SCOPE_IMPORT_JSON = """{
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
}"""


def apply_proxy_bypass() -> None:
    """Explicitly configure NO_PROXY / no_proxy before importing HTTP/WS clients."""
    existing_upper = os.environ.get("NO_PROXY", "")
    existing_lower = os.environ.get("no_proxy", "")
    merged = _merge_csv(existing_upper, existing_lower, NO_PROXY_HOSTS)
    os.environ["NO_PROXY"] = merged
    os.environ["no_proxy"] = merged


def _merge_csv(*parts: str) -> str:
    seen: set[str] = set()
    ordered: List[str] = []
    for part in parts:
        for item in (part or "").split(","):
            tok = item.strip()
            if tok and tok not in seen:
                seen.add(tok)
                ordered.append(tok)
    return ",".join(ordered)


def ensure_directories(base_dir: str = BASE_DIR) -> None:
    dirs = (
        (base_dir, os.path.join(base_dir, "sessions"), os.path.join(base_dir, "queue"), os.path.join(base_dir, "run"), os.path.join(base_dir, "logs"))
        if base_dir != BASE_DIR
        else (BASE_DIR, SESSIONS_DIR, QUEUE_DIR, RUN_DIR, LOGS_DIR)
    )
    for d in dirs:
        os.makedirs(d, mode=0o700, exist_ok=True)
        try:
            os.chmod(d, 0o700)
        except OSError:
            pass


def detect_client_platform() -> Dict[str, str]:
    """Detect whether local macOS has Feishu.app or Lark.app installed."""
    feishu_paths = (
        "/Applications/Feishu.app",
        os.path.expanduser("~/Applications/Feishu.app"),
    )
    lark_paths = (
        "/Applications/Lark.app",
        os.path.expanduser("~/Applications/Lark.app"),
    )
    feishu_app = next((p for p in feishu_paths if os.path.isdir(p)), "")
    lark_app = next((p for p in lark_paths if os.path.isdir(p)), "")

    if feishu_app and not lark_app:
        return {
            "brand": "feishu",
            "display_name": "飞书 (Feishu CN)",
            "domain": FEISHU_DOMAIN,
            "console_url": "https://open.feishu.cn/app",
            "app_path": feishu_app,
        }
    if lark_app:
        return {
            "brand": "lark",
            "display_name": "Lark (国际版)",
            "domain": LARK_DOMAIN,
            "console_url": "https://open.larksuite.com/app",
            "app_path": lark_app,
        }
    # Default fallback to Feishu if neither app is detected locally
    return {
        "brand": "feishu",
        "display_name": "飞书 / Lark (未检测到本地客户端，默认飞书开放平台)",
        "domain": FEISHU_DOMAIN,
        "console_url": "https://open.feishu.cn/app",
        "app_path": "",
    }


def generate_pairing_code() -> str:
    return f"{secrets.randbelow(900000) + 100000}"


def domain_for_brand(brand: str) -> str:
    b = (brand or "").strip().lower()
    if b in ("lark", "larksuite", "intl"):
        return LARK_DOMAIN
    return FEISHU_DOMAIN


def console_url_for_domain(domain: str) -> str:
    d = (domain or "").strip().rstrip("/")
    if "larksuite.com" in d:
        return "https://open.larksuite.com/app"
    return "https://open.feishu.cn/app"


@dataclass
class BridgeConfig:
    brand: str = "lark"
    domain: str = LARK_DOMAIN
    app_id: str = ""
    app_secret: str = ""
    pairing_code: str = ""
    allowed_open_ids: List[str] = field(default_factory=list)
    owner_chat_id: str = ""
    focus_session_id: Optional[int] = None
    focus_by_user: Dict[str, int] = field(default_factory=dict)
    watchdog_interval_sec: int = 10
    watchdog_stable_sec: int = 15

    @classmethod
    def load(cls, path: str = CONFIG_PATH) -> "BridgeConfig":
        platform = detect_client_platform()
        raw: Dict[str, Any] = {}
        if os.path.exists(path):
            if not os.path.isfile(path):
                raise ValueError(f"Config path is not a regular file: {path}")
            try:
                with open(path, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
            except Exception as exc:
                raise ValueError(
                    f"Corrupted or invalid JSON in Feishu config {path} ({exc}); refusing to overwrite existing file."
                ) from exc
            if not isinstance(loaded, dict):
                raise ValueError(
                    f"Expected JSON object in Feishu config {path}; refusing to overwrite existing file."
                )
            raw = loaded

        brand = str(raw.get("brand") or platform["brand"]).strip().lower()
        if brand not in ("feishu", "lark"):
            brand = platform["brand"]
        domain = str(raw.get("domain") or "").strip().rstrip("/")
        if not domain:
            domain = domain_for_brand(brand)
        elif "larksuite.com" in domain:
            brand = "lark"
        elif "feishu.cn" in domain:
            brand = "feishu"

        pairing_code = str(raw.get("pairing_code") or "").strip()
        if not pairing_code:
            pairing_code = generate_pairing_code()

        allowed_raw = raw.get("allowed_open_ids") or []
        allowed: List[str] = []
        if isinstance(allowed_raw, list):
            for oid in allowed_raw:
                s = str(oid or "").strip()
                if s and s not in allowed:
                    allowed.append(s)

        focus_sid = raw.get("focus_session_id")
        try:
            focus_session_id = int(focus_sid) if focus_sid is not None else None
        except (TypeError, ValueError):
            focus_session_id = None

        focus_map: Dict[str, int] = {}
        raw_focus_map = raw.get("focus_by_user") or {}
        if isinstance(raw_focus_map, dict):
            for k, v in raw_focus_map.items():
                try:
                    focus_map[str(k)] = int(v)
                except (TypeError, ValueError):
                    continue

        return cls(
            brand=brand,
            domain=domain,
            app_id=str(raw.get("app_id") or "").strip(),
            app_secret=str(raw.get("app_secret") or "").strip(),
            pairing_code=pairing_code,
            allowed_open_ids=allowed,
            owner_chat_id=str(raw.get("owner_chat_id") or "").strip(),
            focus_session_id=focus_session_id,
            focus_by_user=focus_map,
            watchdog_interval_sec=max(5, int(raw.get("watchdog_interval_sec") or 10)),
            watchdog_stable_sec=max(8, int(raw.get("watchdog_stable_sec") or 15)),
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "brand": self.brand,
            "domain": self.domain,
            "app_id": self.app_id,
            "app_secret": self.app_secret,
            "pairing_code": self.pairing_code,
            "allowed_open_ids": list(self.allowed_open_ids),
            "owner_chat_id": self.owner_chat_id,
            "focus_session_id": self.focus_session_id,
            "focus_by_user": dict(self.focus_by_user),
            "watchdog_interval_sec": self.watchdog_interval_sec,
            "watchdog_stable_sec": self.watchdog_stable_sec,
        }

    def save(self, path: str = CONFIG_PATH) -> None:
        parent = os.path.dirname(os.path.abspath(path))
        if os.path.abspath(parent) == os.path.abspath(BASE_DIR):
            ensure_directories()
        elif parent:
            os.makedirs(parent, mode=0o700, exist_ok=True)
            try:
                os.chmod(parent, 0o700)
            except OSError:
                pass
        tmp = f"{path}.tmp.{os.getpid()}"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(self.to_dict(), f, ensure_ascii=False, indent=2)
                f.write("\n")
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
            os.chmod(path, 0o600)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def masked_dict(self) -> Dict[str, Any]:
        def _mask_id(val: str) -> str:
            s = (val or "").strip()
            if not s:
                return ""
            return f"{s[:6]}…{s[-4:]}" if len(s) > 10 else "***"

        d = self.to_dict()
        d["app_id_configured"] = bool(self.app_id)
        d["app_secret_configured"] = bool(self.app_secret)
        d["pairing_code_configured"] = bool(self.pairing_code)
        d["owner_paired"] = bool(self.allowed_open_ids)
        if self.app_id:
            d["app_id"] = _mask_id(self.app_id)
        if self.app_secret:
            d["app_secret"] = "***"
        if self.pairing_code:
            d["pairing_code"] = "***"
        d["allowed_open_ids"] = [_mask_id(oid) for oid in self.allowed_open_ids]
        if self.owner_chat_id:
            d["owner_chat_id"] = _mask_id(self.owner_chat_id)
        d["focus_by_user"] = {_mask_id(k): v for k, v in self.focus_by_user.items()}
        return d
