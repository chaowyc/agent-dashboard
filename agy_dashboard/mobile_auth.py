"""Tailscale & LAN source-IP guard, Bearer token persistence, and pure-Python QR pairing for AGY Mobile Gateway."""

from __future__ import annotations

import hmac
import ipaddress
import json
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
from typing import Any

from .external_collectors import redact_secret_text
from .utils import resolve_default_data_dir
from .utils.procutil import run_cmd_pg

_TAILSCALE_IPV4_NET = ipaddress.ip_network("100.64.0.0/10")
_TAILSCALE_IPV6_NET = ipaddress.ip_network("fd7a:115c:a1e0::/48")

_LAN_IPV4_NETS = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("169.254.0.0/16"),
)
_LAN_IPV6_NETS = (
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
)

_IFCONFIG_INET_RE = re.compile(r"\binet\s+(100\.\d{1,3}\.\d{1,3}\.\d{1,3})\b")
_IFCONFIG_LAN_RE = re.compile(r"\binet\s+((?:192\.168\.|10\.|172\.(?:1[6-9]|2\d|3[01])\.)\d{1,3}\.\d{1,3})\b")


def parse_ip_safe(raw_ip: str) -> Any:
    """Parse IPv4/IPv6 string (stripping zone ID and IPv4-mapped IPv6 prefix)."""
    s = (raw_ip or "").strip()
    if not s:
        return None
    if s.startswith("[") and "]" in s:
        s = s[1 : s.index("]")]
    if "%" in s:
        s = s.split("%", 1)[0]
    try:
        addr = ipaddress.ip_address(s)
        if getattr(addr, "ipv4_mapped", None) is not None:
            return addr.ipv4_mapped
        return addr
    except ValueError:
        return None


def classify_client_ip(raw_ip: str) -> str:
    """Return 'loopback', 'tailscale', 'lan_private', or 'external'."""
    addr = parse_ip_safe(raw_ip)
    if addr is None:
        return "external"
    if addr.is_loopback:
        return "loopback"
    if addr.version == 4 and addr in _TAILSCALE_IPV4_NET:
        return "tailscale"
    if addr.version == 6 and addr in _TAILSCALE_IPV6_NET:
        return "tailscale"
    if addr.version == 4 and any(addr in net for net in _LAN_IPV4_NETS):
        return "lan_private"
    if addr.version == 6 and any(addr in net for net in _LAN_IPV6_NETS):
        return "lan_private"
    return "external"


def is_allowed_client_ip(raw_ip: str, *, allow_lan_private: bool = True) -> bool:
    kind = classify_client_ip(raw_ip)
    if kind in ("loopback", "tailscale"):
        return True
    if kind == "lan_private" and allow_lan_private:
        return True
    return False


def _resolve_tailscale_bin() -> str:
    for cand in (
        shutil.which("tailscale") or "",
        "/usr/local/bin/tailscale",
        "/opt/homebrew/bin/tailscale",
        "/Applications/Tailscale.app/Contents/MacOS/Tailscale",
    ):
        if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return ""


_TS_PROBE_LOCK = threading.Lock()
_TS_PROBE_CACHE: tuple[float, dict[str, Any]] | None = None


def probe_tailscale_network(
    *,
    use_cache: bool = True,
    cache_ttl_sec: float = 5.0,
) -> dict[str, Any]:
    """Detect Tailscale daemon state, 100.64.0.0/10 IPv4, MagicDNS name & fallback LAN IP."""
    global _TS_PROBE_CACHE
    now_mono = time.monotonic()
    if use_cache and cache_ttl_sec > 0:
        with _TS_PROBE_LOCK:
            cached = _TS_PROBE_CACHE
            if cached is not None and (now_mono - cached[0]) < cache_ttl_sec:
                snap = dict(cached[1])
                snap["ips"] = list(snap.get("ips") or [])
                snap["lan_ips"] = list(snap.get("lan_ips") or [])
                return snap

    ts_bin = _resolve_tailscale_bin()
    tailscale_ips: list[str] = []
    tailscale_ipv4 = ""
    backend_state = "NotInstalled" if not ts_bin else "Unknown"
    dns_name = ""
    tailnet_name = ""
    error = ""

    if ts_bin:
        try:
            rc, out, err = run_cmd_pg([ts_bin, "status", "--json"], timeout=2.5)
            if rc == 0 and out.strip():
                obj = json.loads(out)
                if isinstance(obj, dict):
                    backend_state = str(obj.get("BackendState") or "Unknown")
                    self_node = obj.get("Self") if isinstance(obj.get("Self"), dict) else {}
                    raw_ips = self_node.get("TailscaleIPs") or []
                    if isinstance(raw_ips, list):
                        for item in raw_ips:
                            ip_s = str(item).strip()
                            addr = parse_ip_safe(ip_s)
                            if addr is None:
                                continue
                            if (addr.version == 4 and addr in _TAILSCALE_IPV4_NET) or (
                                addr.version == 6 and addr in _TAILSCALE_IPV6_NET
                            ):
                                tailscale_ips.append(str(addr))
                                if addr.version == 4 and not tailscale_ipv4:
                                    tailscale_ipv4 = str(addr)
                    dns_name = str(self_node.get("DNSName") or "").rstrip(".")
                    tailnet_name = str((obj.get("CurrentTailnet") or {}).get("Name") or "")
            else:
                msg = (err or out or "").strip()
                if "Stopped" in msg or "NeedsLogin" in msg:
                    backend_state = "Stopped"
                elif msg:
                    error = redact_secret_text(msg)[:180]
        except Exception as exc:
            error = redact_secret_text(str(exc))[:180]

    # Inspect ifconfig as fallback for Tailscale utun 100.64.x.y and LAN Wi-Fi IP
    lan_ips: list[str] = []
    try:
        if_rc, if_out, _ = run_cmd_pg(["/sbin/ifconfig"], timeout=2.0)
        if if_rc == 0:
            for m in _IFCONFIG_INET_RE.finditer(if_out):
                cand = m.group(1)
                addr = parse_ip_safe(cand)
                if addr and addr.version == 4 and addr in _TAILSCALE_IPV4_NET:
                    if not tailscale_ipv4:
                        tailscale_ipv4 = str(addr)
                    if str(addr) not in tailscale_ips:
                        tailscale_ips.append(str(addr))
            for m in _IFCONFIG_LAN_RE.finditer(if_out):
                cand = m.group(1)
                if cand not in lan_ips:
                    lan_ips.append(cand)
    except Exception:
        pass

    running = backend_state.lower() == "running" and bool(tailscale_ipv4 or tailscale_ips)
    result = {
        "installed": bool(ts_bin),
        "tailscale_bin": ts_bin,
        "running": running,
        "backend_state": backend_state,
        "ipv4": tailscale_ipv4,
        "ips": tailscale_ips,
        "dns_name": dns_name,
        "tailnet_name": tailnet_name,
        "lan_ips": lan_ips[:4],
        "recommended_host": tailscale_ipv4 or (lan_ips[0] if lan_ips else "127.0.0.1"),
        "proxy_bypass_cidr": "100.64.0.0/10",
        "no_proxy_hint": "IP-CIDR,100.64.0.0/10,DIRECT",
        "error": error,
    }
    if use_cache and cache_ttl_sec > 0:
        with _TS_PROBE_LOCK:
            snap = dict(result)
            snap["ips"] = list(tailscale_ips)
            snap["lan_ips"] = list(result["lan_ips"])
            _TS_PROBE_CACHE = (time.monotonic(), snap)
    return result


# ---------------------------------------------------------------------------
# Pure-Python ISO/IEC 18004 Byte-Mode QR Code Generator (Versions 1..12, EC L/M)
# ---------------------------------------------------------------------------

_GF_EXP = [0] * 512
_GF_LOG = [0] * 256
_x = 1
for _i in range(255):
    _GF_EXP[_i] = _x
    _GF_LOG[_x] = _i
    _x <<= 1
    if _x & 0x100:
        _x ^= 0x11D
for _i in range(255, 512):
    _GF_EXP[_i] = _GF_EXP[_i - 255]


def _gf_mul(a: int, b: int) -> int:
    if a == 0 or b == 0:
        return 0
    return _GF_EXP[_GF_LOG[a] + _GF_LOG[b]]


def _rs_gen_poly(deg: int) -> list[int]:
    poly = [1]
    for i in range(deg):
        nxt = [0] * (len(poly) + 1)
        g = _GF_EXP[i]
        for j, coef in enumerate(poly):
            nxt[j] ^= coef
            nxt[j + 1] ^= _gf_mul(coef, g)
        poly = nxt
    return poly


def _rs_remainder(data: list[int], gen: list[int]) -> list[int]:
    deg = len(gen) - 1
    res = list(data) + [0] * deg
    for i in range(len(data)):
        lead = res[i]
        if lead != 0:
            for j in range(1, len(gen)):
                res[i + j] ^= _gf_mul(gen[j], lead)
    return res[len(data) :]


# Version specs using Error Correction Level M (version, total_data_cw, ec_cw_per_block, blocks_list[(count, data_cw)])
_QR_VER_M_SPECS: list[tuple[int, int, int, list[tuple[int, int]]]] = [
    (1, 16, 10, [(1, 16)]),
    (2, 28, 16, [(1, 28)]),
    (3, 44, 26, [(1, 44)]),
    (4, 64, 18, [(2, 32)]),
    (5, 86, 24, [(2, 43)]),
    (6, 108, 16, [(4, 27)]),
    (7, 124, 18, [(4, 31)]),
    (8, 154, 22, [(2, 38), (2, 39)]),
    (9, 182, 22, [(3, 36), (2, 37)]),
    (10, 216, 26, [(4, 43), (1, 44)]),
    (11, 254, 30, [(1, 50), (4, 51)]),
    (12, 290, 22, [(6, 36), (2, 37)]),
]

def _compute_format_bits(ec_bits: int, mask: int) -> int:
    data = (ec_bits << 3) | mask
    rem = data << 10
    gen = 0x537
    for i in range(14, 9, -1):
        if rem & (1 << i):
            rem ^= gen << (i - 10)
    return ((data << 10) | rem) ^ 0x5412


def _compute_version_bits(ver: int) -> int:
    rem = ver << 12
    gen = 0x1F25
    for i in range(17, 11, -1):
        if rem & (1 << i):
            rem ^= gen << (i - 12)
    return (ver << 12) | rem


def _alignment_centers(ver: int) -> list[int]:
    if ver <= 1:
        return []
    count = ver // 7 + 2
    size = 17 + 4 * ver
    if count == 2:
        return [6, size - 7]
    step = (size - 13) // (count - 1)
    # Round step up to nearest even number per ISO 18004
    if (size - 13) > step * (count - 1):
        step += 1
    if step % 2 == 1:
        step += 1
    pos = [6]
    cur = size - 7
    for _ in range(count - 1):
        pos.insert(1, cur)
        cur -= step
    return pos


def encode_qr_matrix(payload: str) -> list[list[bool]]:
    """Encode UTF-8 payload string into an ISO 18004 Byte-mode QR module matrix (Level M)."""
    raw = payload.encode("utf-8")
    spec = None
    for cand in _QR_VER_M_SPECS:
        ver, tot_cw, ec_per_blk, blocks = cand
        cc_bits = 8 if ver < 10 else 16
        avail_bytes = tot_cw - (4 + cc_bits + 7) // 8
        # Compute exact bit capacity
        cap_bits = tot_cw * 8
        need_bits = 4 + cc_bits + len(raw) * 8
        if need_bits <= cap_bits:
            spec = cand
            break
    if spec is None:
        raise ValueError(f"Payload too long ({len(raw)} bytes) for QR Version 1..12")

    ver, tot_cw, ec_per_blk, blocks = spec
    cc_bits = 8 if ver < 10 else 16

    # Bit stream: mode=0100 (Byte), char count, data bytes, terminator 0000, pad to byte, 0xEC/0x11
    bits: list[int] = []

    def _push_bits(val: int, width: int) -> None:
        for b in range(width - 1, -1, -1):
            bits.append((val >> b) & 1)

    _push_bits(0b0100, 4)
    _push_bits(len(raw), cc_bits)
    for byte_val in raw:
        _push_bits(byte_val, 8)

    cap_bits = tot_cw * 8
    term_len = min(4, cap_bits - len(bits))
    _push_bits(0, term_len)
    while len(bits) % 8 != 0:
        bits.append(0)

    codewords: list[int] = []
    for i in range(0, len(bits), 8):
        v = 0
        for b in bits[i : i + 8]:
            v = (v << 1) | b
        codewords.append(v)

    pad_cycle = (0xEC, 0x11)
    p_idx = 0
    while len(codewords) < tot_cw:
        codewords.append(pad_cycle[p_idx % 2])
        p_idx += 1

    # Split blocks & compute RS ECC
    gen = _rs_gen_poly(ec_per_blk)
    data_blocks: list[list[int]] = []
    ec_blocks: list[list[int]] = []
    pos = 0
    for b_cnt, b_len in blocks:
        for _ in range(b_cnt):
            blk = codewords[pos : pos + b_len]
            pos += b_len
            data_blocks.append(blk)
            ec_blocks.append(_rs_remainder(blk, gen))

    interleaved: list[int] = []
    max_d = max(len(b) for b in data_blocks)
    for i in range(max_d):
        for b in data_blocks:
            if i < len(b):
                interleaved.append(b[i])
    for i in range(ec_per_blk):
        for e in ec_blocks:
            if i < len(e):
                interleaved.append(e[i])

    # Convert interleaved codewords to bit sequence
    stream_bits: list[int] = []
    for cw in interleaved:
        for b in range(7, -1, -1):
            stream_bits.append((cw >> b) & 1)

    size = 17 + 4 * ver
    modules: list[list[bool]] = [[False] * size for _ in range(size)]
    is_func: list[list[bool]] = [[False] * size for _ in range(size)]

    def _set_func(r: int, c: int, val: bool) -> None:
        modules[r][c] = val
        is_func[r][c] = True

    def _draw_finder(r0: int, c0: int) -> None:
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = r0 + dr, c0 + dc
                if not (0 <= r < size and 0 <= c < size):
                    continue
                if 0 <= dr <= 6 and 0 <= dc <= 6:
                    on = (
                        dr in (0, 6)
                        or dc in (0, 6)
                        or (2 <= dr <= 4 and 2 <= dc <= 4)
                    )
                    _set_func(r, c, on)
                else:
                    _set_func(r, c, False)

    _draw_finder(0, 0)
    _draw_finder(0, size - 7)
    _draw_finder(size - 7, 0)

    # Alignment patterns
    centers = _alignment_centers(ver)
    for cr in centers:
        for cc in centers:
            if is_func[cr][cc]:
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    on = max(abs(dr), abs(dc)) in (0, 2)
                    _set_func(cr + dr, cc + dc, on)

    # Timing patterns
    for i in range(8, size - 8):
        val = (i % 2) == 0
        if not is_func[6][i]:
            _set_func(6, i, val)
        if not is_func[i][6]:
            _set_func(i, 6, val)

    # Dark module & reserved format areas
    _set_func(size - 8, 8, True)
    for i in range(9):
        if not is_func[8][i]:
            _set_func(8, i, False)
        if not is_func[i][8]:
            _set_func(i, 8, False)
    for i in range(8):
        _set_func(8, size - 1 - i, False)
        _set_func(size - 1 - i, 8, False)

    if ver >= 7:
        vbits = _compute_version_bits(ver)
        for i in range(18):
            bit = bool((vbits >> i) & 1)
            r = i // 3
            c = size - 11 + (i % 3)
            _set_func(r, c, bit)
            _set_func(c, r, bit)

    # Place data bits in standard zig-zag
    b_idx = 0
    col = size - 1
    up = True
    while col > 0:
        if col == 6:
            col -= 1
        rows = range(size - 1, -1, -1) if up else range(size)
        for row in rows:
            for c_off in (0, -1):
                cc = col + c_off
                if not is_func[row][cc]:
                    bit = bool(stream_bits[b_idx]) if b_idx < len(stream_bits) else False
                    modules[row][cc] = bit
                    b_idx += 1
        col -= 2
        up = not up

    def _mask_cond(mask: int, r: int, c: int) -> bool:
        if mask == 0:
            return (r + c) % 2 == 0
        if mask == 1:
            return r % 2 == 0
        if mask == 2:
            return c % 3 == 0
        if mask == 3:
            return (r + c) % 3 == 0
        if mask == 4:
            return (r // 2 + c // 3) % 2 == 0
        if mask == 5:
            return ((r * c) % 2 + (r * c) % 3) == 0
        if mask == 6:
            return (((r * c) % 2 + (r * c) % 3) % 2) == 0
        return (((r + c) % 2 + (r * c) % 3) % 2) == 0

    def _apply_mask_and_format(mask: int) -> tuple[int, list[list[bool]]]:
        grid = [row[:] for row in modules]
        for r in range(size):
            for c in range(size):
                if not is_func[r][c] and _mask_cond(mask, r, c):
                    grid[r][c] = not grid[r][c]

        fmt = _compute_format_bits(0b00, mask)  # EC Level M = 00
        # Place format bits
        coords1 = [(8, 0), (8, 1), (8, 2), (8, 3), (8, 4), (8, 5), (8, 7), (8, 8), (7, 8), (5, 8), (4, 8), (3, 8), (2, 8), (1, 8), (0, 8)]
        for idx, (rr, cc) in enumerate(coords1):
            grid[rr][cc] = bool((fmt >> idx) & 1)
        for idx in range(7):
            grid[size - 1 - idx][8] = bool((fmt >> idx) & 1)
        for idx in range(8):
            grid[8][size - 8 + idx] = bool((fmt >> (idx + 7)) & 1)

        # Compute penalty score (N1 + N2 + N3) to pick optimal mask
        pen = 0
        for r in range(size):
            run = 1
            for c in range(1, size):
                if grid[r][c] == grid[r][c - 1]:
                    run += 1
                    if run == 5:
                        pen += 3
                    elif run > 5:
                        pen += 1
                else:
                    run = 1
        for c in range(size):
            run = 1
            for r in range(1, size):
                if grid[r][c] == grid[r - 1][c]:
                    run += 1
                    if run == 5:
                        pen += 3
                    elif run > 5:
                        pen += 1
                else:
                    run = 1
        for r in range(size - 1):
            for c in range(size - 1):
                v = grid[r][c]
                if v == grid[r][c + 1] == grid[r + 1][c] == grid[r + 1][c + 1]:
                    pen += 3
        return pen, grid

    best_grid = modules
    best_pen = 10**9
    for mask_id in range(8):
        p_score, cand_grid = _apply_mask_and_format(mask_id)
        if p_score < best_pen:
            best_pen = p_score
            best_grid = cand_grid
    return best_grid


def render_qr_ascii(payload: str, *, quiet_zone: int = 2) -> str:
    """Render compact UTF-8 half-block QR code for terminal scanning."""
    mat = encode_qr_matrix(payload)
    n = len(mat)
    full = n + 2 * quiet_zone

    def _is_dark(r: int, c: int) -> bool:
        rr = r - quiet_zone
        cc = c - quiet_zone
        if 0 <= rr < n and 0 <= cc < n:
            return mat[rr][cc]
        return False

    # Print black modules as space on white paper or standard inverted terminal contrast (dark background -> light quiet zone)
    lines: list[str] = []
    for r in range(0, full, 2):
        row_chars: list[str] = []
        for c in range(full):
            top = not _is_dark(r, c)
            bot = not _is_dark(r + 1, c) if (r + 1) < full else True
            if top and bot:
                row_chars.append("█")
            elif top and not bot:
                row_chars.append("▀")
            elif not top and bot:
                row_chars.append("▄")
            else:
                row_chars.append(" ")
        lines.append("".join(row_chars))
    return "\n".join(lines)


def render_qr_svg(payload: str, *, cell_px: int = 4, quiet_zone: int = 2) -> str:
    """Render crisp standalone SVG string for Dashboard Web UI QR display."""
    mat = encode_qr_matrix(payload)
    n = len(mat)
    dim = (n + 2 * quiet_zone) * cell_px
    rects: list[str] = []
    for r, row in enumerate(mat):
        for c, dark in enumerate(row):
            if dark:
                x = (c + quiet_zone) * cell_px
                y = (r + quiet_zone) * cell_px
                rects.append(f'<rect x="{x}" y="{y}" width="{cell_px}" height="{cell_px}"/>')
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {dim} {dim}" width="{dim}" height="{dim}">'
        f'<rect width="100%" height="100%" fill="#ffffff"/>'
        f'<g fill="#111827">{"".join(rects)}</g>'
        f"</svg>"
    )


def resolve_mobile_auth_config_path(cli_dir: str | None = None) -> str:
    """Resolve `mobile_gateway.json` path consistently across CLI flags, custom `--cli-dir`, and HTTP server."""
    env_data = (os.environ.get("AGY_DASHBOARD_DATA_DIR") or "").strip()
    if env_data:
        return os.path.join(os.path.abspath(os.path.expanduser(env_data)), "mobile_gateway.json")
    default_cli = os.path.abspath(os.path.expanduser("~/.gemini/antigravity-cli"))
    if cli_dir and os.path.abspath(os.path.expanduser(cli_dir)) != default_cli:
        return os.path.join(os.path.abspath(os.path.expanduser(cli_dir)), ".review_data", "mobile_gateway.json")
    return os.path.join(resolve_default_data_dir(), "mobile_gateway.json")


class MobileAuthManager:
    """Manages persistent Bearer Token, Tailscale pairing URI/QR, and request authorization."""

    DEFAULT_CONFIG_PATH = os.path.join(
        resolve_default_data_dir(),
        "mobile_gateway.json",
    )

    @staticmethod
    def _env_allow_lan_override() -> bool | None:
        raw = (os.environ.get("AGY_MOBILE_ALLOW_LAN") or "").strip().lower()
        if not raw:
            return None
        if raw in ("1", "true", "yes", "on"):
            return True
        if raw in ("0", "false", "no", "off"):
            return False
        return None

    def __init__(self, config_path: str | None = None) -> None:
        self.config_path = config_path or resolve_mobile_auth_config_path()
        self._lock = threading.Lock()
        self._runtime_lan_override: bool | None = None
        self._state: dict[str, Any] = self._load_or_init()

    def _load_or_init(self) -> dict[str, Any]:
        # Never persist transient AGY_MOBILE_ALLOW_LAN env into initial disk state so unsetting env restores False
        default_state: dict[str, Any] = {
            "token": secrets.token_urlsafe(32),
            "created_at": int(time.time()),
            "rotated_at": 0,
            "allow_lan_private": False,
        }
        if os.path.isfile(self.config_path):
            try:
                with open(self.config_path, "r", encoding="utf-8") as f:
                    obj = json.load(f)
                if isinstance(obj, dict) and str(obj.get("token") or "").strip():
                    default_state["token"] = str(obj["token"]).strip()
                    default_state["created_at"] = int(obj.get("created_at") or default_state["created_at"])
                    default_state["rotated_at"] = int(obj.get("rotated_at") or 0)
                    if "allow_lan_private" in obj:
                        default_state["allow_lan_private"] = bool(obj["allow_lan_private"])
                    return default_state
            except Exception:
                pass
        self._save_state_obj(default_state)
        return default_state

    def _save_state_obj(self, obj: dict[str, Any]) -> None:
        parent = os.path.dirname(self.config_path)
        if parent:
            os.makedirs(parent, mode=0o700, exist_ok=True)
            try:
                os.chmod(parent, 0o700)
            except OSError:
                pass
        tmp = f"{self.config_path}.tmp.{os.getpid()}"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(obj, f, ensure_ascii=False, indent=2)
                f.write("\n")
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.config_path)
            os.chmod(self.config_path, 0o600)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def allow_lan_private(self) -> bool:
        """Resolve effective LAN policy: CLI runtime override > explicit AGY_MOBILE_ALLOW_LAN env > saved config > False."""
        with self._lock:
            if self._runtime_lan_override is not None:
                return self._runtime_lan_override
            env_override = self._env_allow_lan_override()
            if env_override is not None:
                return env_override
            return bool(self._state.get("allow_lan_private", False))

    def set_allow_lan_private(self, enabled: bool) -> dict[str, Any]:
        with self._lock:
            val = bool(enabled)
            self._runtime_lan_override = val
            self._state["allow_lan_private"] = val
            self._save_state_obj(self._state)
            return dict(self._state)

    def get_token(self) -> str:
        with self._lock:
            return str(self._state.get("token") or "")

    def rotate_token(self) -> dict[str, Any]:
        now = int(time.time())
        with self._lock:
            self._state["token"] = secrets.token_urlsafe(32)
            self._state["rotated_at"] = now
            self._save_state_obj(self._state)
            return dict(self._state)

    def verify_bearer(self, candidate: str) -> bool:
        tok = (candidate or "").strip()
        expected = self.get_token()
        if not tok or not expected:
            return False
        return hmac.compare_digest(tok, expected)

    def authorize_request(
        self,
        *,
        client_ip: str,
        auth_header: str = "",
        query_token: str = "",
    ) -> tuple[bool, int, str, str]:
        """Return (allowed, http_status, error_code, client_kind).

        Rules:
        1. Only allow loopback (`127.0.0.0/8`, `::1`), Tailscale (`100.64.0.0/10`, `fd7a:115c:a1e0::/48`),
           or optional LAN RFC1918 private subnets. Everything else is 403.
        2. Loopback requests are trusted directly (preserving Mac Web UI, Feishu bridge & local hooks).
        3. Any non-loopback request MUST carry a valid Bearer token (via header or `token` query arg).
        """
        kind = classify_client_ip(client_ip)
        if not is_allowed_client_ip(client_ip, allow_lan_private=self.allow_lan_private()):
            return False, 403, "ip_not_allowed", kind

        if kind == "loopback":
            return True, 200, "", kind

        bearer = ""
        raw_hdr = (auth_header or "").strip()
        if raw_hdr.lower().startswith("bearer "):
            bearer = raw_hdr[7:].strip()
        if not bearer and query_token:
            bearer = query_token.strip()

        if not bearer:
            return False, 401, "missing_bearer_token", kind
        if not self.verify_bearer(bearer):
            return False, 401, "invalid_bearer_token", kind
        return True, 200, "", kind

    def build_pairing_info(
        self,
        *,
        port: int = 8795,
        bind_host: str = "127.0.0.1",
        include_secret: bool = True,
        include_qr_ascii: bool = True,
    ) -> dict[str, Any]:
        ts = probe_tailscale_network()
        host = str(ts.get("recommended_host") or "127.0.0.1")
        allow_lan = self.allow_lan_private()
        with self._lock:
            token = str(self._state.get("token") or "")
            created_at = int(self._state.get("created_at") or 0)
            rotated_at = int(self._state.get("rotated_at") or 0)
        masked_tok = f"{token[:6]}...{token[-4:]}" if len(token) >= 12 else "***"
        pair_uri = f"agyremote://pair?host={host}&port={int(port)}&token={token}" if include_secret else ""
        http_base = f"http://{host}:{int(port)}"
        ws_url = f"ws://{host}:{int(port)}/ws/mobile"

        info: dict[str, Any] = {
            "ok": True,
            "scheme": "agyremote",
            "bind_host": bind_host,
            "port": int(port),
            "host": host,
            "http_base_url": http_base,
            "ws_url": ws_url,
            "tailscale": ts,
            "token_masked": masked_tok,
            "allow_lan_private": allow_lan,
            "reachable_from_phone": bind_host in ("0.0.0.0", "::", host) or bind_host.startswith("100."),
            "created_at": created_at,
            "rotated_at": rotated_at,
        }
        if include_secret:
            info["token"] = token
            info["pair_uri"] = pair_uri
            info["qr_json"] = json.dumps(
                {
                    "host": host,
                    "port": int(port),
                    "token": token,
                    "dns_name": ts.get("dns_name") or "",
                    "ws_path": "/ws/mobile",
                },
                ensure_ascii=False,
            )
            if include_qr_ascii:
                try:
                    info["qr_ascii"] = render_qr_ascii(pair_uri)
                except Exception as exc:
                    info["qr_ascii"] = ""
                    info["qr_error"] = str(exc)
        return info
