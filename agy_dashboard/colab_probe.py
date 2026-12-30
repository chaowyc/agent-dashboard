"""Cloud probe script, CCU ledger compaction, SKU rate calibration, and ColabCloudFetcher."""

from __future__ import annotations

import json
import os
import shutil
import threading
import time
from typing import Any

from .utils import redact_secrets, resolve_default_data_dir, run_cmd_pg


# Empirical Google Colab hourly CCU rates (verified via real ccu-info transitions:
# 2*13.10 [A100 HM] + 2*9.59 [A100 Std] + 1*1.32 [T4 Std] = 46.70 CCU/hr;
# G4 Std = 12.35, L4 Std = 2.73, CPU Std = 0.08)
EST_CCU_HOURLY: dict[tuple[str, str], float] = {
    ("H100", "STANDARD"): 15.00,
    ("H100", "HIGH_RAM"): 15.00,
    ("A100", "HIGH_RAM"): 13.10,
    ("A100", "STANDARD"): 9.59,
    ("G4", "HIGH_RAM"): 12.35,
    ("G4", "STANDARD"): 12.35,
    ("L4", "HIGH_RAM"): 2.73,
    ("L4", "STANDARD"): 2.73,
    ("T4", "HIGH_RAM"): 1.45,
    ("T4", "STANDARD"): 1.32,
    ("V6E1", "STANDARD"): 3.95,
    ("V6E1", "HIGH_RAM"): 3.95,
    ("V5E1", "STANDARD"): 3.95,
    ("V5E1", "HIGH_RAM"): 3.95,
    ("NONE", "HIGH_RAM"): 0.11,
    ("NONE", "STANDARD"): 0.08,
    ("CPU", "HIGH_RAM"): 0.11,
    ("CPU", "STANDARD"): 0.08,
}


def normalize_shape(raw_shape: Any) -> str:
    if raw_shape in (1, "1", "HIGH_RAM", "High-RAM", "hm"):
        return "HIGH_RAM"
    return "STANDARD"


# Self-contained read-only helper executed by google-colab-cli's Python interpreter.
# Security note: runtime proxy tokens are passed via environment variables, NEVER in CLI argv.
_CLOUD_PROBE_SCRIPT = r'''
import concurrent.futures
import json
import os
import re
import shlex
import subprocess
import sys
import threading
import time
from urllib.parse import urlparse

if len(sys.argv) >= 2 and sys.argv[1] == "--ws-bridge":
    import websocket
    ws_url = os.environ.get("COLAB_PROBE_WS_URL", "")
    pubkey = os.environ.get("COLAB_PROBE_PUBKEY", "")
    if not ws_url or not pubkey:
        sys.exit(2)
    ws = websocket.WebSocket()
    ws.connect(
        ws_url,
        header=[
            f"X-Colab-Ssh-Pubkey: {pubkey}",
            "X-Colab-Client-Agent: colab-cli",
        ],
        timeout=7,
    )
    stdin_fd = sys.stdin.buffer.fileno()

    def _stdin_pump():
        try:
            while True:
                chunk = os.read(stdin_fd, 8192)
                if not chunk:
                    break
                ws.send_binary(chunk)
        except Exception:
            pass
        finally:
            try:
                ws.close()
            except Exception:
                pass

    threading.Thread(target=_stdin_pump, daemon=True).start()
    try:
        while True:
            opcode, frame = ws.recv_data(control_frame=True)
            if opcode == websocket.ABNF.OPCODE_CLOSE:
                break
            if opcode in (websocket.ABNF.OPCODE_BINARY, websocket.ABNF.OPCODE_TEXT):
                if isinstance(frame, str):
                    frame = frame.encode("utf-8")
                sys.stdout.buffer.write(frame)
                sys.stdout.buffer.flush()
    except Exception:
        pass
    finally:
        try:
            ws.close()
        except Exception:
            pass
    sys.exit(0)

import requests
from colab_cli.common import state

_probe_dir = os.environ.get("AGY_COLAB_PROBE_DIR") or "/tmp"
os.makedirs(_probe_dir, exist_ok=True)
key_path = os.path.join(_probe_dir, "agy_dashboard_probe_ed25519")
pub_path = key_path + ".pub"
if not (os.path.exists(key_path) and os.path.exists(pub_path)):
    subprocess.run(
        ["ssh-keygen", "-t", "ed25519", "-N", "", "-f", key_path, "-q"],
        check=True,
    )
with open(pub_path, "r", encoding="utf-8") as _pf:
    pubkey = _pf.read().strip()

client = state.client
base_headers = {"Accept": "application/json", "X-Colab-Client-Agent": "colab-cli"}

r_ccu = client.session.get(
    "https://colab.research.google.com/tun/m/ccu-info?authuser=0",
    headers=base_headers,
    timeout=8,
)
r_ccu.raise_for_status()
ccu_data = json.loads(client._strip_xssi_prefix(r_ccu.text))

r_asg = client.session.get(
    "https://colab.research.google.com/tun/m/assignments?authuser=0",
    headers=base_headers,
    timeout=8,
)
r_asg.raise_for_status()
asg_list = json.loads(client._strip_xssi_prefix(r_asg.text)).get("assignments", [])

remote_cmd = (
    "printf 'UPTIME:'; awk '{print int($1)}' /proc/uptime 2>/dev/null || echo 0; "
    "printf 'MEM:'; free -m 2>/dev/null | awk '/^Mem:/ {print $2,$3}' || echo '0 0'; "
    "printf 'DISK:'; df -BM /content 2>/dev/null | awk 'NR==2 {gsub(/M/,\"\",$2); gsub(/M/,\"\",$3); print $2,$3}' || echo '0 0'; "
    "printf 'DRIVE:'; ([ -d /content/drive/MyDrive ] && echo 1 || echo 0); "
    "printf 'GPU:'; nvidia-smi --query-gpu=name,utilization.gpu,utilization.memory,memory.used,memory.total,temperature.gpu,power.draw --format=csv,noheader,nounits 2>/dev/null | head -n 1 || echo ''; "
    "printf 'PROCS:'; nvidia-smi --query-compute-apps=pid,used_gpu_memory,process_name --format=csv,noheader,nounits 2>/dev/null | paste -sd ';' - || echo ''"
)

script_self = os.path.abspath(__file__)
proxy_cmd = f"{shlex.quote(sys.executable)} {shlex.quote(script_self)} --ws-bridge"
_ANSI_RE = re.compile(r"\x1b(?:\][^\x07\x1b]*(?:\x07|\x1b\\)|\[[0-9;?]*[A-Za-z])")


def _parse_hw_output(text, source):
    hw = {}
    for line in (text or "").splitlines():
        line = line.strip()
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        k = k.strip()
        v = v.strip()
        if k == "UPTIME":
            try:
                hw["uptime_sec"] = int(v or 0)
            except ValueError:
                pass
        elif k == "MEM":
            pts = v.split()
            if len(pts) >= 2:
                try:
                    hw["ram_total_mib"] = int(pts[0])
                    hw["ram_used_mib"] = int(pts[1])
                except ValueError:
                    pass
        elif k == "DISK":
            pts = v.split()
            if len(pts) >= 2:
                try:
                    hw["disk_total_mib"] = int(pts[0])
                    hw["disk_used_mib"] = int(pts[1])
                except ValueError:
                    pass
        elif k == "DRIVE":
            hw["drive_mounted"] = (v == "1")
        elif k == "GPU" and v:
            gpts = [x.strip() for x in v.split(",")]
            if len(gpts) >= 7:
                try:
                    hw["gpu_name"] = gpts[0]
                    hw["gpu_util_pct"] = float(gpts[1]) if gpts[1] not in ("", "[N/A]") else 0.0
                    hw["mem_util_pct"] = float(gpts[2]) if gpts[2] not in ("", "[N/A]") else 0.0
                    hw["vram_used_mib"] = float(gpts[3]) if gpts[3] not in ("", "[N/A]") else 0.0
                    hw["vram_total_mib"] = float(gpts[4]) if gpts[4] not in ("", "[N/A]") else 0.0
                    hw["temp_c"] = float(gpts[5]) if gpts[5] not in ("", "[N/A]") else None
                    hw["power_w"] = float(gpts[6]) if gpts[6] not in ("", "[N/A]") else None
                except ValueError:
                    pass
        elif k == "PROCS" and v:
            hw["gpu_procs"] = v
    if hw:
        hw["hw_source"] = source
    return hw


def _probe_via_terminal(url, tok):
    """Non-intrusive Jupyter /api/terminals PTY bypass (never touches /api/kernels)."""
    import websocket
    h = {
        "X-Colab-Runtime-Proxy-Token": tok,
        "X-Colab-Client-Agent": "colab-cli",
        "Accept": "application/json",
    }
    tname = ""
    created = False
    try:
        rp = requests.post(
            url + "/api/terminals",
            headers=h,
            params={"authuser": "0"},
            json={"name": "agyprobe"},
            timeout=6.0,
        )
        if not rp.ok:
            rp = requests.post(
                url + "/api/terminals",
                headers=h,
                params={"authuser": "0"},
                json={},
                timeout=6.0,
            )
        if not rp.ok:
            return {}
        tname = (rp.json() or {}).get("name") or ""
        if not tname:
            return {}
        created = True

        parsed = urlparse(url)
        scheme = "wss" if parsed.scheme == "https" else "ws"
        ws_url = f"{scheme}://{parsed.netloc}/terminals/websocket/{tname}?colab-runtime-proxy-token={tok}"
        ws = websocket.create_connection(
            ws_url,
            header=[
                f"X-Colab-Runtime-Proxy-Token: {tok}",
                "X-Colab-Client-Agent: colab-cli",
            ],
            timeout=6.0,
        )
        try:
            begin_marker = "__AGY_PROBE_BEGIN__"
            end_marker = "__AGY_PROBE_END__"
            # Concatenate marker literals in shell so PTY echo never matches end_marker prematurely
            term_cmd = (
                "stty -echo 2>/dev/null; "
                "printf '__AGY_PROBE_''BEGIN__\\n'; "
                + remote_cmd
                + "; printf '\\n__AGY_PROBE_''END__\\n'\n"
            )
            ws.send(json.dumps(["stdin", term_cmd]))
            buf = []
            joined = ""
            deadline = time.monotonic() + 7.5
            while time.monotonic() < deadline:
                ws.settimeout(min(4.0, max(0.5, deadline - time.monotonic())))
                try:
                    raw = ws.recv()
                except websocket.WebSocketTimeoutException:
                    continue
                except Exception:
                    break
                if not raw:
                    continue
                try:
                    msg = json.loads(raw)
                except Exception:
                    continue
                if isinstance(msg, list) and len(msg) >= 2 and msg[0] == "stdout":
                    buf.append(str(msg[1]))
                    joined = "".join(buf)
                    if end_marker in joined:
                        break
        finally:
            try:
                ws.close()
            except Exception:
                pass

        if begin_marker in joined:
            seg = joined.split(begin_marker, 1)[1]
            if end_marker in seg:
                seg = seg.split(end_marker, 1)[0]
            clean_seg = _ANSI_RE.sub("", seg).replace("\r", "")
            return _parse_hw_output(clean_seg, "terminal")
    except Exception:
        return {}
    finally:
        if created and tname:
            try:
                requests.delete(
                    url + f"/api/terminals/{tname}",
                    headers=h,
                    params={"authuser": "0"},
                    timeout=3.0,
                )
            except Exception:
                pass
    return {}


def _probe_vm(item):
    ep = item.get("endpoint", "")
    rpi = item.get("runtimeProxyInfo") or {}
    url = (rpi.get("url") or "").rstrip("/")
    tok = rpi.get("token") or ""
    vm = {
        "endpoint": ep,
        "accelerator": item.get("accelerator", "NONE"),
        "variant": item.get("variant", 0),
        "machine_shape": item.get("machineShape", 0),
        "url": url,
        "token_ttl_sec": rpi.get("tokenExpiresInSeconds"),
        "kernels": [],
        "hw": {},
    }
    if not url or not tok:
        return vm

    try:
        rk = requests.get(
            url + "/api/kernels",
            headers={
                "X-Colab-Runtime-Proxy-Token": tok,
                "X-Colab-Client-Agent": "colab-cli",
                "Accept": "application/json",
            },
            params={"authuser": "0"},
            timeout=8.0,
        )
        if rk.ok:
            vm["kernels"] = rk.json()
    except Exception:
        pass

    hw = {}
    try:
        parsed = urlparse(url)
        scheme = "wss" if parsed.scheme == "https" else "ws"
        ws_url = (
            f"{scheme}://{parsed.netloc}/colab/ssh"
            f"?colab-runtime-proxy-token={tok}"
            "&colab-client-agent=colab-cli&colab-client-agent=ssh-mode-cmd"
        )
        env = dict(os.environ)
        env["COLAB_PROBE_WS_URL"] = ws_url
        env["COLAB_PROBE_PUBKEY"] = pubkey
        sr = subprocess.run(
            [
                "ssh",
                "-T",
                "-o",
                f"ProxyCommand={proxy_cmd}",
                "-o",
                "StrictHostKeyChecking=no",
                "-o",
                "UserKnownHostsFile=/dev/null",
                "-o",
                "LogLevel=ERROR",
                "-o",
                "ConnectTimeout=5",
                "-i",
                key_path,
                "root@colab-runtime",
                remote_cmd,
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            env=env,
            timeout=9.0,
        )
        if sr.returncode == 0 and sr.stdout:
            hw = _parse_hw_output(sr.stdout, "ssh")
    except Exception:
        hw = {}

    if not hw:
        hw = _probe_via_terminal(url, tok)

    vm["hw"] = hw
    return vm


with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
    vms = list(pool.map(_probe_vm, asg_list))

print(json.dumps({"ccu": ccu_data, "vms": vms}))
'''

_COLAB_PY_CACHE_LOCK = threading.Lock()
_COLAB_PY_CACHE: tuple[float, str, str] | None = None  # (expires_at, path_env, colab_py)


def resolve_colab_python() -> str | None:
    """Find the Python interpreter powering `colab` CLI (`google-colab-cli`)."""
    now = time.monotonic()
    path_env = os.environ.get("PATH") or ""
    with _COLAB_PY_CACHE_LOCK:
        cached = _COLAB_PY_CACHE
        if cached and now < cached[0] and cached[1] == path_env:
            c_path = cached[2]
            if os.path.isfile(c_path) and os.access(c_path, os.X_OK):
                return c_path

    candidates = [
        os.path.expanduser("~/.local/share/uv/tools/google-colab-cli/bin/python"),
    ]
    colab_bin = shutil.which("colab") or os.path.expanduser("~/.local/bin/colab")
    if colab_bin and os.path.isfile(colab_bin):
        try:
            with open(colab_bin, "r", encoding="utf-8", errors="replace") as f:
                first = f.readline().strip()
            if first.startswith("#!"):
                shebang = first[2:].strip().split()[0]
                if os.path.isfile(shebang):
                    candidates.insert(0, shebang)
        except OSError:
            pass
    for c in candidates:
        if os.path.isfile(c) and os.access(c, os.X_OK):
            with _COLAB_PY_CACHE_LOCK:
                globals()["_COLAB_PY_CACHE"] = (now + 30.0, path_env, c)
            return c
    return None


class ColabCloudFetcher:
    """Non-blocking background fetcher & cache for Colab cloud CCU, assignments & VM hardware."""

    LEDGER_COMPACT_MAX_BYTES = 10 * 1024 * 1024
    LEDGER_RETENTION_SEC = 90 * 86400
    LEDGER_MAX_POINTS = 50_000

    def __init__(
        self,
        colab_dir: str,
        cache_file: str | None = None,
        ledger_file: str | None = None,
        sku_rates_file: str | None = None,
        probe_dir: str | None = None,
        ttl_seconds: int = 35,
    ) -> None:
        self.colab_dir = colab_dir
        self.cache_file = cache_file
        self.ledger_file = ledger_file
        if sku_rates_file is not None:
            self.sku_rates_file = sku_rates_file
        elif ledger_file:
            self.sku_rates_file = os.path.join(os.path.dirname(ledger_file), "sku_rates.json")
        else:
            self.sku_rates_file = None
        if probe_dir is not None:
            self.probe_dir = probe_dir
        elif cache_file:
            self.probe_dir = os.path.join(os.path.dirname(os.path.abspath(cache_file)), ".colab_probe")
        elif ledger_file:
            self.probe_dir = os.path.join(os.path.dirname(os.path.abspath(ledger_file)), ".colab_probe")
        else:
            self.probe_dir = os.path.join(
                resolve_default_data_dir(),
                "colab_probe",
            )
        self.ttl_seconds = ttl_seconds
        self._lock = threading.Lock()
        self._data: dict[str, Any] | None = None
        self._hw_sticky: dict[str, tuple[float, dict[str, Any]]] = {}
        self._fetched_at: float = 0.0
        self._fetching: bool = False
        self._last_error: str = ""
        self._sku_rates: dict[str, dict[str, Any]] = {}
        self._prev_obs_vms: list[dict[str, Any]] | None = None
        self._prev_obs_rate: float | None = None
        self._prev_obs_at: float = 0.0
        self._ledger_cache: list[dict[str, Any]] = []
        self._ledger_meta: tuple[int, int, int, int] | None = None  # (mtime_ns, size, ino, offset)
        self._last_ledger_point: dict[str, Any] | None = None
        self._last_ledger_stat: tuple[int, int, int] | None = None

        self._load_sku_rates()

        if cache_file and os.path.exists(cache_file):
            try:
                with open(cache_file, "r", encoding="utf-8") as f:
                    saved = json.load(f)
                self._data = saved.get("data")
                self._fetched_at = float(saved.get("fetched_at", 0))
                for vm in (self._data or {}).get("vms", []):
                    if vm.get("endpoint") and vm.get("hw"):
                        self._hw_sticky[vm["endpoint"]] = (self._fetched_at, vm["hw"])
                if self._data:
                    c0 = self._data.get("ccu") or {}
                    r0 = c0.get("consumptionRateHourly")
                    self._prev_obs_vms = self._data.get("vms") or []
                    self._prev_obs_rate = float(r0) if r0 is not None else None
                    self._prev_obs_at = self._fetched_at
            except Exception:
                pass

    @staticmethod
    def _norm_acc_for_rate(acc_raw: str) -> str:
        acc = (acc_raw or "NONE").upper()
        return "NONE" if acc == "CPU" else acc

    def _load_sku_rates(self) -> None:
        if not self.sku_rates_file or not os.path.isfile(self.sku_rates_file):
            return
        try:
            with open(self.sku_rates_file, "r", encoding="utf-8") as f:
                raw = json.load(f)
            rates = raw.get("rates") if isinstance(raw, dict) else None
            if isinstance(rates, dict):
                cleaned: dict[str, dict[str, Any]] = {}
                for k, v in rates.items():
                    if isinstance(v, dict) and float(v.get("rate") or 0) > 0:
                        cleaned[str(k)] = {
                            "rate": round(float(v["rate"]), 2),
                            "source": str(v.get("source") or "observed"),
                            "samples": int(v.get("samples") or 1),
                            "updated_at": int(v.get("updated_at") or 0),
                        }
                self._sku_rates = cleaned
        except Exception:
            pass

    def _save_sku_rates_locked(self) -> None:
        if not self.sku_rates_file:
            return
        try:
            parent = os.path.dirname(self.sku_rates_file)
            if parent:
                os.makedirs(parent, exist_ok=True)
            tmp_p = f"{self.sku_rates_file}.tmp.{threading.get_ident()}"
            with open(tmp_p, "w", encoding="utf-8") as f:
                json.dump({"rates": self._sku_rates}, f, ensure_ascii=False, indent=2)
            os.replace(tmp_p, self.sku_rates_file)
        except OSError:
            pass

    def get_sku_rate(self, acc_raw: str, shape_norm: str) -> tuple[float, str]:
        acc = self._norm_acc_for_rate(acc_raw)
        shp = normalize_shape(shape_norm)
        key = f"{acc}|{shp}"
        with self._lock:
            rec = self._sku_rates.get(key)
        if rec and float(rec.get("rate") or 0.0) > 0:
            return round(float(rec["rate"]), 2), "observed"
        return EST_CCU_HOURLY.get((acc, shp), 2.0), "catalog"

    def get_learned_sku_rates(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            return {k: dict(v) for k, v in self._sku_rates.items()}

    def update_sku_calibration(self, parsed: dict[str, Any], now: float) -> bool:
        """Auto-learn real per-SKU CCU/h from single-VM polls, 1-VM transition deltas, or single-unknown residuals."""
        ccu = parsed.get("ccu") or {}
        raw_rate = ccu.get("consumptionRateHourly")
        vms = parsed.get("vms") or []
        if raw_rate is None:
            return False
        try:
            rate_f = float(raw_rate)
        except (TypeError, ValueError):
            return False

        def vm_sku(v: dict[str, Any]) -> tuple[str, str]:
            acc = self._norm_acc_for_rate(str(v.get("accelerator") or "NONE"))
            shp = normalize_shape(v.get("machine_shape"))
            return acc, shp

        changed = False
        with self._lock:
            def record_rate(acc: str, shp: str, val: float, src: str) -> None:
                nonlocal changed
                val_r = round(float(val), 2)
                if not (0.02 <= val_r <= 100.0):
                    return
                k = f"{acc}|{shp}"
                prev = self._sku_rates.get(k)
                rank = {"observed_residual": 1, "observed_delta": 2, "observed_single": 3}
                if prev is not None:
                    prev_rank = rank.get(str(prev.get("source") or ""), 2)
                    cur_rank = rank.get(src, 2)
                    if cur_rank < prev_rank:
                        return
                    samples = int(prev.get("samples") or 1) + 1
                    new_rate = (
                        val_r
                        if cur_rank > prev_rank or abs(val_r - float(prev["rate"])) <= 0.15
                        else round((float(prev["rate"]) + val_r) / 2.0, 2)
                    )
                else:
                    samples = 1
                    new_rate = val_r
                self._sku_rates[k] = {
                    "rate": new_rate,
                    "source": src,
                    "samples": samples,
                    "updated_at": int(now),
                }
                changed = True

            if rate_f > 0 and len(vms) == 1:
                acc, shp = vm_sku(vms[0])
                record_rate(acc, shp, rate_f, "observed_single")
            elif (
                rate_f > 0
                and len(vms) >= 1
                and self._prev_obs_vms is not None
                and self._prev_obs_rate is not None
                and 0 <= (now - self._prev_obs_at) <= 600
            ):
                prev_eps = {str(v.get("endpoint")): vm_sku(v) for v in self._prev_obs_vms if v.get("endpoint")}
                curr_eps = {str(v.get("endpoint")): vm_sku(v) for v in vms if v.get("endpoint")}
                added = set(curr_eps.keys()) - set(prev_eps.keys())
                removed = set(prev_eps.keys()) - set(curr_eps.keys())
                if len(added) == 1 and len(removed) == 0:
                    acc, shp = curr_eps[next(iter(added))]
                    delta = rate_f - self._prev_obs_rate
                    if delta >= 0.02:
                        record_rate(acc, shp, delta, "observed_delta")
                elif len(removed) == 1 and len(added) == 0 and self._prev_obs_rate > 0:
                    acc, shp = prev_eps[next(iter(removed))]
                    delta = self._prev_obs_rate - rate_f
                    if delta >= 0.02:
                        record_rate(acc, shp, delta, "observed_delta")

            # Residual deduction when only 1 distinct SKU in current fleet has no observed rate
            if rate_f > 0 and len(vms) >= 2:
                unknown_counts: dict[tuple[str, str], int] = {}
                known_sum = 0.0
                for v in vms:
                    acc, shp = vm_sku(v)
                    k = f"{acc}|{shp}"
                    rec = self._sku_rates.get(k)
                    if rec and float(rec.get("rate") or 0) > 0:
                        known_sum += float(rec["rate"])
                    else:
                        unknown_counts[(acc, shp)] = unknown_counts.get((acc, shp), 0) + 1
                if len(unknown_counts) == 1:
                    (u_acc, u_shp), cnt = next(iter(unknown_counts.items()))
                    rem = (rate_f - known_sum) / cnt
                    if 0.02 <= rem <= 100.0:
                        record_rate(u_acc, u_shp, rem, "observed_residual")

            self._prev_obs_vms = list(vms)
            self._prev_obs_rate = rate_f
            self._prev_obs_at = now
            if changed:
                self._save_sku_rates_locked()
        return changed

    def _compact_ledger_locked(self, now_sec: int) -> None:
        """Retain recent ledger history and cap point count when ledger grows past threshold."""
        if not self.ledger_file:
            return
        pts: list[dict[str, Any]] = []
        try:
            with open(self.ledger_file, "r", encoding="utf-8", errors="replace") as rf:
                for raw_ln in rf:
                    s = raw_ln.strip()
                    if not s:
                        continue
                    try:
                        obj = json.loads(s)
                        if isinstance(obj, dict):
                            pts.append(obj)
                    except Exception:
                        continue
        except OSError:
            return
        cutoff = max(0, int(now_sec) - int(self.LEDGER_RETENTION_SEC))
        kept = [pt for pt in pts if int(pt.get("ts") or 0) >= cutoff]
        max_pts = max(1, int(self.LEDGER_MAX_POINTS))
        if len(kept) > max_pts:
            kept = kept[-max_pts:]
        tmp_p = f"{self.ledger_file}.compact.{threading.get_ident()}"
        try:
            with open(tmp_p, "w", encoding="utf-8") as wf:
                for pt in kept:
                    wf.write(json.dumps(pt) + "\n")
            os.replace(tmp_p, self.ledger_file)
            st_new = os.stat(self.ledger_file)
            self._ledger_cache = []
            self._ledger_meta = None
            self._last_ledger_point = kept[-1] if kept else None
            self._last_ledger_stat = (st_new.st_mtime_ns, st_new.st_size, st_new.st_ino)
        except OSError:
            try:
                if os.path.exists(tmp_p):
                    os.unlink(tmp_p)
            except OSError:
                pass

    def record_ledger_point(self, ts: int, balance: float, rate: float, vms_count: int) -> None:
        if not self.ledger_file:
            return
        with self._lock:
            try:
                parent = os.path.dirname(self.ledger_file)
                if parent:
                    os.makedirs(parent, exist_ok=True)
                last_pt: dict[str, Any] | None = None
                try:
                    st = os.stat(self.ledger_file)
                except OSError:
                    st = None
                if st is not None:
                    sig = (st.st_mtime_ns, st.st_size, st.st_ino)
                    if self._last_ledger_point is not None and self._last_ledger_stat == sig:
                        last_pt = self._last_ledger_point
                    else:
                        with open(self.ledger_file, "rb") as rf:
                            sz = st.st_size
                            if sz > 512:
                                rf.seek(sz - 512)
                            lines = [ln for ln in rf.read().decode("utf-8", errors="replace").splitlines() if ln.strip()]
                            if lines:
                                try:
                                    last_pt = json.loads(lines[-1])
                                except Exception:
                                    last_pt = None
                        self._last_ledger_point = last_pt
                        self._last_ledger_stat = sig
                if last_pt is not None:
                    dt = ts - int(last_pt.get("ts") or 0)
                    dbal = abs(balance - float(last_pt.get("balance") or 0.0))
                    drate = abs(rate - float(last_pt.get("rate") or 0.0))
                    same_vms = int(last_pt.get("vms") or 0) == vms_count
                    if dbal < 0.005 and drate < 0.005 and same_vms and 0 <= dt < 600:
                        return
                entry = {
                    "ts": ts,
                    "balance": round(balance, 4),
                    "rate": round(rate, 3),
                    "vms": vms_count,
                }
                with open(self.ledger_file, "a", encoding="utf-8") as wf:
                    wf.write(json.dumps(entry) + "\n")
                self._last_ledger_point = entry
                try:
                    st2 = os.stat(self.ledger_file)
                    self._last_ledger_stat = (st2.st_mtime_ns, st2.st_size, st2.st_ino)
                    if st2.st_size > int(self.LEDGER_COMPACT_MAX_BYTES):
                        self._compact_ledger_locked(ts)
                except OSError:
                    self._last_ledger_stat = None
            except OSError:
                pass

    def read_ledger(self, max_points: int = 50000) -> list[dict[str, Any]]:
        if not self.ledger_file:
            return []
        with self._lock:
            try:
                st = os.stat(self.ledger_file)
            except OSError:
                self._ledger_cache = []
                self._ledger_meta = None
                return []

            meta = self._ledger_meta
            if meta is not None and meta[0] == st.st_mtime_ns and meta[1] == st.st_size and meta[2] == st.st_ino:
                src = self._ledger_cache[-max_points:] if max_points > 0 else self._ledger_cache
                return [dict(x) for x in src]

            if meta is not None and meta[2] == st.st_ino and st.st_size >= meta[3]:
                offset = meta[3]
                pts = self._ledger_cache
            else:
                offset = 0
                pts = []

            try:
                with open(self.ledger_file, "rb") as f:
                    if offset > 0:
                        f.seek(offset)
                    chunk = f.read()
            except OSError:
                return []

            if chunk:
                last_nl = chunk.rfind(b"\n")
                if last_nl == -1:
                    stripped = chunk.strip()
                    if stripped.startswith(b"{") and stripped.endswith(b"}"):
                        complete_bytes = chunk
                    else:
                        complete_bytes = b""
                else:
                    complete_bytes = chunk[: last_nl + 1]
                if complete_bytes:
                    for raw_ln in complete_bytes.splitlines():
                        s = raw_ln.decode("utf-8", errors="replace").strip()
                        if not s:
                            continue
                        try:
                            pts.append(json.loads(s))
                        except Exception:
                            continue
                    offset += len(complete_bytes)

            if len(pts) > 100000:
                pts = pts[-100000:]
            self._ledger_cache = pts
            self._ledger_meta = (st.st_mtime_ns, st.st_size, st.st_ino, offset)
            src = pts[-max_points:] if max_points > 0 else pts
            return [dict(x) for x in src]

    def get_cloud_state(self, force_refresh: bool = False, blocking: bool = False) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            should_refresh = (
                force_refresh
                or self._data is None
                or (now - self._fetched_at > self.ttl_seconds)
            )
        if should_refresh:
            if blocking:
                self._run_fetch()
            else:
                self._trigger_async()

        with self._lock:
            return {
                "available": self._data is not None,
                "fetched_at": int(self._fetched_at) if self._fetched_at else None,
                "fetching": self._fetching,
                "error": self._last_error,
                "ccu": (self._data or {}).get("ccu"),
                "vms": (self._data or {}).get("vms", []),
            }

    def _trigger_async(self) -> None:
        with self._lock:
            if self._fetching:
                return
            self._fetching = True
        t = threading.Thread(target=self._run_fetch, daemon=True)
        t.start()

    def _run_fetch(self) -> None:
        with self._lock:
            self._fetching = True
        try:
            colab_py = resolve_colab_python()
            if not colab_py:
                with self._lock:
                    self._last_error = "colab CLI not installed"
                return
            # Fast-fail if sandboxed without access to ~/.config/colab-cli (avoids Keychain timeout)
            if os.path.exists(self.colab_dir) and not os.access(self.colab_dir, os.R_OK):
                with self._lock:
                    self._last_error = "colab config unreadable in current sandbox"
                return

            probe_dir = self.probe_dir
            try:
                os.makedirs(probe_dir, mode=0o700, exist_ok=True)
                try:
                    os.chmod(probe_dir, 0o700)
                except OSError:
                    pass
            except OSError as exc:
                with self._lock:
                    self._last_error = f"probe dir failed: {exc}"
                return

            helper_path = os.path.join(probe_dir, "colab_probe_helper.py")
            try:
                tmp_h = f"{helper_path}.tmp.{threading.get_ident()}"
                with open(tmp_h, "w", encoding="utf-8") as f:
                    f.write(_CLOUD_PROBE_SCRIPT)
                os.chmod(tmp_h, 0o700)
                os.replace(tmp_h, helper_path)
            except OSError as exc:
                with self._lock:
                    self._last_error = f"probe write failed: {exc}"
                return

            probe_env = dict(os.environ)
            probe_env["AGY_COLAB_PROBE_DIR"] = probe_dir
            rc, stdout_raw, stderr_raw = run_cmd_pg(
                [colab_py, helper_path],
                timeout=38.0,
                env=probe_env,
                timeout_label="colab probe timed out",
            )
            stdout = (stdout_raw or "").strip()
            parsed = None
            for line in reversed(stdout.splitlines()):
                s = line.strip()
                if s.startswith("{") and s.endswith("}"):
                    try:
                        parsed = json.loads(s)
                        break
                    except Exception:
                        continue

            if parsed and "ccu" in parsed:
                now = time.time()
                with self._lock:
                    # Merge sticky hw telemetry (up to 180s) if one distant VM SSH probe timed out
                    for vm in parsed.get("vms", []):
                        ep = vm.get("endpoint", "")
                        hw = vm.get("hw") or {}
                        if hw:
                            self._hw_sticky[ep] = (now, hw)
                        elif ep in self._hw_sticky:
                            prev_ts, prev_hw = self._hw_sticky[ep]
                            if now - prev_ts <= 180:
                                vm["hw"] = prev_hw
                    self._data = parsed
                    self._fetched_at = now
                    self._last_error = ""
                self.update_sku_calibration(parsed, now)
                ccu_d = parsed.get("ccu") or {}
                if ccu_d.get("currentBalance") is not None:
                    self.record_ledger_point(
                        ts=int(now),
                        balance=float(ccu_d["currentBalance"]),
                        rate=float(ccu_d.get("consumptionRateHourly") or 0.0),
                        vms_count=int(ccu_d.get("assignmentsCount") or len(parsed.get("vms") or [])),
                    )
                if self.cache_file:
                    try:
                        c_dir = os.path.dirname(self.cache_file)
                        if c_dir:
                            os.makedirs(c_dir, exist_ok=True)
                        tmp_c = f"{self.cache_file}.tmp.{threading.get_ident()}"
                        with open(tmp_c, "w", encoding="utf-8") as f:
                            json.dump({"fetched_at": now, "data": parsed}, f)
                        os.replace(tmp_c, self.cache_file)
                    except OSError:
                        pass
            else:
                err = redact_secrets((stderr_raw or stdout or f"exit {rc}").strip())
                with self._lock:
                    self._last_error = err[:200]
        except Exception as exc:
            with self._lock:
                self._last_error = redact_secrets(str(exc))[:200]
        finally:
            with self._lock:
                self._fetching = False
