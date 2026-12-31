"""Non-intrusive Colab GPU fleet, CCU balance, hardware telemetry & agent attribution."""

from __future__ import annotations

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows compatibility guard
    fcntl = None  # type: ignore[assignment]
import glob
import heapq
import itertools
import json
import math
import os
import re
import stat
import threading
import time
from bisect import bisect_left
from collections import OrderedDict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .colab_probe import (
    EST_CCU_HOURLY,
    _CLOUD_PROBE_SCRIPT,
    ColabCloudFetcher,
    normalize_shape,
    resolve_colab_python,
)
from .utils import (
    format_dur_compact,
    lru_get,
    lru_set,
    parse_etime_seconds,
    parse_iso_utc,
    redact_secrets,
    resolve_default_data_dir,
    run_cmd_pg,
)


_MAX_SAFE_COLAB_EPOCH = 4_102_444_800
_MAX_PARALLEL_SESSIONS = 512
_MAX_PARALLEL_DIR_SCAN = 65536
_MAX_PARALLEL_INDEXES_PER_SESSION = 256
_MAX_PARALLEL_TASKS_PER_OWNER = 64
_MAX_PARALLEL_JSON_CACHE = 557056
_MAX_OWNER_PROGRESS_CACHE = 131072
_MAX_PARALLEL_DIR_CACHE = 2048
_MAX_PARALLEL_IGNORED_INOS = 65536
_MAX_SESSION_STORES = 16384
_MAX_BRAIN_DIRS = 16384
_MAX_TASK_LOGS_SCAN = 65536
_MAX_DIR_LISTING_CACHE = 262144
_MAX_RUN_LOG_CACHE = 65536
_PARALLEL_JSON_KEEP_KEYS = (
    "owner",
    "session",
    "run_id",
    "local_out",
    "started_epoch",
    "updated_epoch",
    "interval",
    "sync",
    "name",
    "tag",
    "step",
    "exit_code",
    "missing_expected_files",
)
_MACOS_SYSTEM_ROOT_LINKS = {
    "/var": "/private/var",
    "/tmp": "/private/tmp",
    "/etc": "/private/etc",
}


def _has_no_unsafe_symlink_components(path: Path) -> bool:
    """Reject symlinks anywhere along `path` (leaf or intermediate), allowing only macOS top-level /var,/tmp,/etc."""
    s = str(path or "")
    if not s or "\x00" in s:
        return False
    if not path.is_absolute() or ".." in path.parts:
        return False
    parts = path.parts
    for idx in range(1, len(parts)):
        cur = Path(*parts[: idx + 1])
        cur_s = str(cur)
        try:
            lst = os.lstat(cur_s)
        except FileNotFoundError:
            # Target leaf (or uncreated sub-tree) does not exist yet; deeper components cannot exist either.
            return True
        except OSError:
            return False
        if stat.S_ISLNK(lst.st_mode):
            expected_real = _MACOS_SYSTEM_ROOT_LINKS.get(cur_s)
            if not expected_real:
                return False
            try:
                if os.path.realpath(cur_s) != expected_real:
                    return False
            except OSError:
                return False
        elif idx < len(parts) - 1 and not stat.S_ISDIR(lst.st_mode):
            return False
    return True


def _is_safe_real_dir(path: Path) -> bool:
    if not _has_no_unsafe_symlink_components(path):
        return False
    try:
        lst = os.lstat(str(path))
        return stat.S_ISDIR(lst.st_mode)
    except OSError:
        return False


def _read_task_json(path: Path) -> tuple[dict[str, Any] | None, int]:
    """Read a bounded <=64 KiB regular JSON object file non-blockingly without following leaf symlinks."""
    fd = -1
    try:
        p_str = str(path)
        lst = os.lstat(p_str)
        if not stat.S_ISREG(lst.st_mode) or lst.st_size <= 0 or lst.st_size > 65536:
            return None, 0
        flags = (
            os.O_RDONLY
            | getattr(os, "O_NONBLOCK", 0)
            | getattr(os, "O_NOFOLLOW", 0)
        )
        fd = os.open(p_str, flags)
        st = os.fstat(fd)
        if (
            not stat.S_ISREG(st.st_mode)
            or st.st_ino != lst.st_ino
            or st.st_dev != lst.st_dev
            or st.st_size <= 0
            or st.st_size > 65536
        ):
            return None, 0
        with os.fdopen(fd, "rb") as stream:
            fd = -1
            raw = stream.read(65537)
        if len(raw) > 65536:
            return None, 0
        value = json.loads(raw)
        return (value, int(st.st_mtime)) if isinstance(value, dict) else (None, 0)
    except (OSError, ValueError, RecursionError):
        return None, 0
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


def _slim_parallel_json(payload: dict[str, Any] | None) -> dict[str, Any] | None:
    """Retain only task-schema fields in cached JSON objects so large caches use minimal memory."""
    if payload is None:
        return None
    out: dict[str, Any] = {}
    for k in _PARALLEL_JSON_KEEP_KEYS:
        if k not in payload:
            continue
        val = payload[k]
        if k == "missing_expected_files" and isinstance(val, list):
            out[k] = [True] if val else []
        else:
            out[k] = val
    return out


def _read_task_json_cached(
    path: Path,
    json_cache: OrderedDict[str, tuple[tuple[int, int, int, int], dict[str, Any] | None, int]] | None = None,
    cache_lock: threading.Lock | None = None,
    *,
    max_entries: int | None = None,
) -> tuple[dict[str, Any] | None, int]:
    """Stat-guarded cached wrapper around `_read_task_json` eliminating redundant file opens and `json.loads`."""
    p_str = str(path)
    try:
        lst = os.lstat(p_str)
    except OSError:
        return None, 0
    if not stat.S_ISREG(lst.st_mode) or lst.st_size <= 0 or lst.st_size > 65536:
        return None, 0
    if json_cache is None:
        return _read_task_json(path)
    sig = (int(lst.st_mtime_ns), int(lst.st_size), int(lst.st_ino), int(lst.st_dev))
    if cache_lock is not None:
        with cache_lock:
            c_val = lru_get(json_cache, p_str, None)
    else:
        c_val = lru_get(json_cache, p_str, None)
    if c_val is not None and c_val[0] == sig:
        return c_val[1], c_val[2]
    payload, mt = _read_task_json(path)
    slimmed = _slim_parallel_json(payload)
    eff_mt = mt if mt > 0 else int(lst.st_mtime)
    entry_val = (sig, slimmed, eff_mt)
    eff_cap = _MAX_PARALLEL_JSON_CACHE if max_entries is None else max_entries
    if cache_lock is not None:
        with cache_lock:
            lru_set(json_cache, p_str, entry_val, eff_cap)
    else:
        lru_set(json_cache, p_str, entry_val, eff_cap)
    return slimmed, eff_mt


def _coerce_bounded_epoch(value: Any) -> int:
    if isinstance(value, bool) or value is None:
        return 0
    try:
        num = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0
    if not math.isfinite(num) or num < 0.0 or num > float(_MAX_SAFE_COLAB_EPOCH):
        return 0
    return int(num)


def _coerce_bounded_interval(value: Any, default: float = 60.0) -> float:
    if isinstance(value, bool) or value is None:
        return default
    try:
        num = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    if not math.isfinite(num) or num <= 0.0:
        return default
    return min(21600.0, num)


def _owner_local_progress(
    local_out: str,
    min_epoch: int = 0,
    *,
    json_cache: OrderedDict[str, tuple[tuple[int, int, int, int], dict[str, Any] | None, int]] | None = None,
    cache_lock: threading.Lock | None = None,
) -> dict[str, Any]:
    """Fallback owner step progress from `<local_out>/progress.json` when stdout tail rolled past JSON events."""
    clean = str(local_out or "").rstrip("/\\")
    if not clean or "\x00" in clean:
        return {}
    out = Path(clean)
    if not _is_safe_real_dir(out):
        return {}
    payload, mtime = _read_task_json_cached(
        out / "progress.json",
        json_cache=json_cache,
        cache_lock=cache_lock,
        max_entries=_MAX_OWNER_PROGRESS_CACHE,
    )
    if not payload or (min_epoch > 0 and mtime < min_epoch - 30):
        return {}
    step = payload.get("step")
    if type(step) is not int or step < 0:
        return {}
    tag = str(payload.get("tag") or payload.get("name") or "").strip()
    return {"step": step, "name": redact_secrets(tag)[:96] if tag else ""}


def _parallel_tasks(
    state_dirs: str | list[str],
    now_sec: int,
    known_owners: set[tuple[str, str]] | None = None,
    *,
    index_cache: OrderedDict[str, tuple[tuple[int, int, int, int], dict[str, Any] | None, int]] | None = None,
    dir_cache: OrderedDict[
        str,
        tuple[tuple[int, int, int, int], dict[str, int], tuple[str, ...], tuple[str, ...]],
    ]
    | None = None,
    cache_lock: threading.Lock | None = None,
) -> dict[tuple[str, str], list[dict[str, Any]]]:
    """Group mirrored workers by exact owner across active/fallback state dirs with bounded cached scanning."""
    if isinstance(state_dirs, str):
        roots = [state_dirs] if state_dirs else []
    else:
        roots = [d for d in state_dirs if d]
    if not roots:
        return {}
    if known_owners is not None and not known_owners:
        return {}

    staged: dict[tuple[str, str], list[tuple[tuple[int, str, str], dict[str, Any]]]] = {}
    seen_task_keys: set[tuple[str, str, str]] = set()
    seen_roots: set[str] = set()
    seen_root_ids: set[tuple[int, int]] = set()

    cand_sess_entries: list[tuple[int, str, int, Path, os.stat_result]] = []
    for sdir in roots:
        abs_root = os.path.abspath(sdir)
        if abs_root in seen_roots:
            continue
        seen_roots.add(abs_root)
        parallel_root = Path(abs_root) / "parallel"
        if not _is_safe_real_dir(parallel_root):
            continue
        try:
            pr_id_st = os.lstat(str(parallel_root))
        except OSError:
            continue
        pr_fid = (int(pr_id_st.st_dev), int(pr_id_st.st_ino))
        if pr_fid in seen_root_ids:
            continue
        seen_root_ids.add(pr_fid)

        if known_owners is not None:
            candidate_sessions = sorted({sess for sess, _ in known_owners if sess and not sess.startswith(".")})
            sess_dirs = [parallel_root / sess for sess in candidate_sessions]
        else:
            proot_str = str(parallel_root)
            try:
                plst = os.lstat(proot_str)
            except OSError:
                continue
            proot_sig = (
                int(plst.st_mtime_ns),
                int(plst.st_ctime_ns),
                int(plst.st_size) ^ (int(getattr(plst, "st_nlink", 0)) << 32),
                int(plst.st_ino),
            )
            proot_key = f"__proot__:{proot_str}"
            p_cached = None
            if dir_cache is not None:
                if cache_lock is not None:
                    with cache_lock:
                        p_cached = lru_get(dir_cache, proot_key, None)
                else:
                    p_cached = lru_get(dir_cache, proot_key, None)
            if p_cached is not None and p_cached[0] == proot_sig:
                sess_dirs = [parallel_root / nm for nm in p_cached[2]]
            else:
                try:
                    with os.scandir(proot_str) as p_it:
                        sess_names = tuple(
                            sorted(
                                d.name
                                for d in itertools.islice(p_it, _MAX_PARALLEL_DIR_SCAN)
                                if not d.name.startswith(".")
                            )
                        )
                except OSError:
                    continue
                if dir_cache is not None:
                    proot_payload: tuple[tuple[int, int, int, int], dict[str, int], tuple[str, ...], tuple[str, ...]] = (
                        proot_sig,
                        {},
                        sess_names,
                        (),
                    )
                    if cache_lock is not None:
                        with cache_lock:
                            lru_set(dir_cache, proot_key, proot_payload, _MAX_PARALLEL_DIR_CACHE)
                    else:
                        lru_set(dir_cache, proot_key, proot_payload, _MAX_PARALLEL_DIR_CACHE)
                sess_dirs = [parallel_root / nm for nm in sess_names]

        for sess_dir in sess_dirs:
            session = sess_dir.name
            if not session or session.startswith(".") or not _is_safe_real_dir(sess_dir):
                continue
            try:
                dir_lst = os.lstat(str(sess_dir))
            except OSError:
                continue
            cand_sess_entries.append((int(dir_lst.st_mtime_ns), session, len(cand_sess_entries), sess_dir, dir_lst))

    if len(cand_sess_entries) > _MAX_PARALLEL_SESSIONS:
        cand_sess_entries.sort(key=lambda item: (item[0], item[1]), reverse=True)
        cand_sess_entries = cand_sess_entries[:_MAX_PARALLEL_SESSIONS]
        cand_sess_entries.sort(key=lambda item: item[2])

    for _, session, _, sess_dir, dir_lst in cand_sess_entries:
            sess_dir_str = str(sess_dir)

            dir_sig = (
                int(dir_lst.st_mtime_ns),
                int(dir_lst.st_ctime_ns),
                int(dir_lst.st_size),
                int(dir_lst.st_ino),
            )
            d_cached: (
                tuple[tuple[int, int, int, int], dict[str, int], tuple[str, ...], tuple[str, ...]] | None
            ) = None
            if dir_cache is not None:
                if cache_lock is not None:
                    with cache_lock:
                        d_cached = lru_get(dir_cache, sess_dir_str, None)
                else:
                    d_cached = lru_get(dir_cache, sess_dir_str, None)

            empty_promoted = False
            if d_cached is not None and d_cached[0] == dir_sig and d_cached[3]:
                for enm in d_cached[3]:
                    try:
                        elst = os.lstat(os.path.join(sess_dir_str, enm))
                        if stat.S_ISREG(elst.st_mode) and 0 < elst.st_size <= 65536:
                            empty_promoted = True
                            break
                    except OSError:
                        continue

            entries_meta: list[tuple[int, str, str]] = []
            if d_cached is not None and d_cached[0] == dir_sig and not empty_promoted:
                for nm in d_cached[2]:
                    idx_p = os.path.join(sess_dir_str, nm)
                    entries_meta.append((0, nm, idx_p))
            else:
                prev_ignored_inos: dict[str, int] = dict(d_cached[1]) if d_cached is not None else {}
                top_heap: list[tuple[int, str, str, int]] = []
                valid_inos: dict[str, int] = {}
                empty_watch: list[str] = []
                try:
                    with os.scandir(sess_dir_str) as it:
                        for dent in itertools.islice(it, _MAX_PARALLEL_DIR_SCAN):
                            nm = dent.name
                            if not nm.endswith(".json") or nm.startswith(".") or ".tmp" in nm:
                                continue
                            try:
                                d_ino = int(dent.inode())
                            except OSError:
                                d_ino = 0
                            if d_ino and prev_ignored_inos.get(nm) == d_ino:
                                valid_inos[nm] = d_ino
                                continue
                            try:
                                lst = dent.stat(follow_symlinks=False)
                            except OSError:
                                continue
                            if not stat.S_ISREG(lst.st_mode):
                                continue
                            if lst.st_size <= 0:
                                if len(empty_watch) < _MAX_PARALLEL_DIR_SCAN:
                                    empty_watch.append(nm)
                                continue
                            if lst.st_size > 65536:
                                continue
                            eff_ino = int(lst.st_ino)
                            valid_inos[nm] = eff_ino
                            cand_item = (int(lst.st_mtime_ns), nm, dent.path, eff_ino)
                            if len(top_heap) < _MAX_PARALLEL_INDEXES_PER_SESSION:
                                heapq.heappush(top_heap, cand_item)
                            elif (cand_item[0], cand_item[1]) > (top_heap[0][0], top_heap[0][1]):
                                heapq.heapreplace(top_heap, cand_item)
                except OSError:
                    continue
                top_sorted = sorted(top_heap, key=lambda item: (item[0], item[1]), reverse=True)
                entries_meta = [(item[0], item[1], item[2]) for item in top_sorted]
                top_names_set = {item[1] for item in top_sorted}
                top_names_tuple = tuple(sorted(top_names_set))
                new_ignored: dict[str, int] = {}
                for v_nm, v_ino in valid_inos.items():
                    if v_nm not in top_names_set:
                        new_ignored[v_nm] = v_ino
                        if len(new_ignored) >= _MAX_PARALLEL_IGNORED_INOS:
                            break
                if dir_cache is not None:
                    cache_payload = (dir_sig, new_ignored, top_names_tuple, tuple(empty_watch))
                    if cache_lock is not None:
                        with cache_lock:
                            lru_set(dir_cache, sess_dir_str, cache_payload, _MAX_PARALLEL_DIR_CACHE)
                    else:
                        lru_set(dir_cache, sess_dir_str, cache_payload, _MAX_PARALLEL_DIR_CACHE)

            entries_meta.sort(key=lambda item: item[1])

            for _, nm, idx_path in entries_meta:
                try:
                    run_id = nm[:-5]
                    if not run_id or run_id.startswith("."):
                        continue
                    rec, idx_mtime = _read_task_json_cached(
                        Path(idx_path), json_cache=index_cache, cache_lock=cache_lock
                    )
                    if not rec:
                        continue
                    owner = rec.get("owner")
                    if not isinstance(owner, str) or not owner or owner == run_id:
                        continue
                    if rec.get("session") != session or rec.get("run_id") != run_id:
                        continue
                    if known_owners is not None and (session, owner) not in known_owners:
                        continue
                    dedup_k = (session, owner, run_id)
                    if dedup_k in seen_task_keys:
                        continue

                    raw_out = str(rec.get("local_out") or "").rstrip("/\\")
                    if not raw_out or "\x00" in raw_out:
                        continue
                    out = Path(raw_out)
                    if out.name != run_id or not _has_no_unsafe_symlink_components(out):
                        continue

                    out_exists = _is_safe_real_dir(out)
                    identity, _ = (
                        _read_task_json_cached(
                            out / "parallel_run.json", json_cache=index_cache, cache_lock=cache_lock
                        )
                        if out_exists
                        else (None, 0)
                    )
                    if identity is not None and any(identity.get(k) != rec[k] for k in ("owner", "session", "run_id")):
                        continue
                    progress, progress_mtime = (
                        _read_task_json_cached(
                            out / "progress.json", json_cache=index_cache, cache_lock=cache_lock
                        )
                        if (out_exists and identity is not None)
                        else (None, 0)
                    )
                    final, final_mtime = (
                        _read_task_json_cached(
                            out / f"_colab_run_manifest_{session}.json",
                            json_cache=index_cache,
                            cache_lock=cache_lock,
                        )
                        if (out_exists and identity is not None)
                        else (None, 0)
                    )
                    if final is not None:
                        if final.get("run_id") != run_id:
                            continue
                        if "session" in final and final.get("session") != session:
                            continue

                    started_ep = _coerce_bounded_epoch(rec.get("started_epoch"))
                    updated_ep = _coerce_bounded_epoch(rec.get("updated_epoch"))
                    base_ep = started_ep or updated_ep or idx_mtime
                    interval_sec = _coerce_bounded_interval(rec.get("interval"), 60.0)
                    stale_window = max(240, min(86400, int(4.0 * interval_sec)))

                    if final is not None:
                        stamp = final_mtime or updated_ep or base_ep
                        raw_ec = final.get("exit_code")
                        raw_mef = final.get("missing_expected_files")
                        valid_zero_ec = type(raw_ec) is int and raw_ec == 0
                        explicit_bad_ec = "exit_code" in final and not valid_zero_ec
                        valid_empty_mef = isinstance(raw_mef, list) and len(raw_mef) == 0
                        nonempty_mef = isinstance(raw_mef, list) and len(raw_mef) > 0
                        if final.get("session") == session and valid_zero_ec and valid_empty_mef:
                            phase = "done"
                        elif explicit_bad_ec or nonempty_mef:
                            phase = "failed"
                        else:
                            # Incomplete/unconfirmed completion manifest: surface warning while VM lives, `lost` once released.
                            phase = "stale"
                    elif progress is not None:
                        stamp = progress_mtime or updated_ep or base_ep
                        phase = "stale" if (now_sec - stamp > stale_window) else "running"
                    else:
                        stamp = base_ep
                        phase = "stale" if (stamp > 0 and now_sec - stamp > stale_window) else "pending"

                    step = progress.get("step") if isinstance(progress, dict) else None
                    raw_sync = rec.get("sync")
                    sync = (
                        raw_sync
                        if isinstance(raw_sync, str) and raw_sync
                        else ("local" if identity is not None else "pending")
                    )
                    name = redact_secrets(str(rec.get("name") or out.parent.name))[:96]
                    sort_key = (started_ep or base_ep, name, run_id)
                    seen_task_keys.add(dedup_k)
                    staged.setdefault((session, owner), []).append(
                        (
                            sort_key,
                            {
                                "run_id": run_id,
                                "role": "parallel",
                                "phase": phase,
                                "name": name,
                                "step": step if type(step) is int and step >= 0 else None,
                                "sync": sync if sync in ("drive", "local", "retry", "error") else "pending",
                                "updated_epoch": int(stamp),
                            },
                        )
                    )
                except Exception:
                    continue

    out_groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for key, entries in staged.items():
        ordered = [item for _, item in sorted(entries, key=lambda pair: pair[0])]
        if len(ordered) > _MAX_PARALLEL_TASKS_PER_OWNER:
            ordered = ordered[-_MAX_PARALLEL_TASKS_PER_OWNER:]
        out_groups[key] = ordered
    return out_groups


def extract_region_from_url(url: str) -> str:
    """Extract GCP region from Colab runtime URL (e.g. `...us-east1.prod.r.colab.dev` -> `us-east1`)."""
    if not url:
        return ""
    host = urlparse(url).hostname or ""
    # Typical host: 8080-gpu-a100-s-use1b0-xxx-b.us-east1.prod.r.colab.dev
    parts = host.split(".")
    if len(parts) >= 5 and parts[-3:] == ["prod", "r", "colab"] or "colab.dev" in host:
        for p in parts[1:]:
            if re.match(r"^[a-z]+-[a-z]+\d+$", p):
                return p
    return ""


def normalize_variant(raw_var: Any, accelerator: str = "") -> str:
    if raw_var in (1, "1", "GPU"):
        return "GPU"
    if raw_var in (2, "2", "TPU"):
        return "TPU"
    if accelerator and accelerator not in ("NONE", "CPU"):
        return "TPU" if accelerator.startswith("V") else "GPU"
    return "DEFAULT"


def parse_gpu_procs(raw: Any) -> list[dict[str, Any]]:
    """Parse `nvidia-smi --query-compute-apps` semicolon-joined rows into structured process dicts."""
    if isinstance(raw, list):
        out: list[dict[str, Any]] = []
        for item in raw:
            if isinstance(item, dict) and item.get("name"):
                out.append(item)
        return out
    if not isinstance(raw, str) or not raw.strip():
        return []
    procs: list[dict[str, Any]] = []
    for seg in re.split(r"[;\n]+", raw):
        part = seg.strip()
        if not part or part.lower().startswith("[no"):
            continue
        cols = [c.strip() for c in part.split(",")]
        if len(cols) < 3:
            continue
        try:
            pid = int(cols[0])
        except ValueError:
            pid = 0
        try:
            mem_mib = float(cols[1]) if cols[1] not in ("", "[N/A]", "N/A") else 0.0
        except ValueError:
            mem_mib = 0.0
        raw_pname = ",".join(cols[2:]).strip()
        if not raw_pname:
            continue
        head_tok = raw_pname.split()[0]
        short_name = os.path.basename(head_tok) if "/" in head_tok else raw_pname[:64]
        procs.append(
            {
                "pid": pid,
                "vram_mib": round(mem_mib, 1),
                "name": short_name,
                "raw_name": redact_secrets(raw_pname)[:120],
            }
        )
    procs.sort(key=lambda x: (-float(x.get("vram_mib") or 0.0), int(x.get("pid") or 0)))
    return procs


def parse_colab_gpu_spec(raw: Any) -> tuple[str, str]:
    """Normalize GPU specs like `A100-hm`, `A100(high-mem)`, `L4`, `NONE` into `(accelerator, shape)`."""
    s = str(raw or "").strip()
    if not s:
        return "", "STANDARD"
    high_ram = False
    low = s.lower()
    if low.endswith("-hm") or "(high-mem)" in low or "high_ram" in low or "high-ram" in low or low == "a100-80g":
        high_ram = True
    clean = re.sub(r"(?:-hm|\(high-mem\)|-80g|high[-_ ]?ram)", "", s, flags=re.IGNORECASE).strip().upper()
    if clean in ("NONE", "CPU", ""):
        acc = "CPU" if clean in ("NONE", "CPU") else ""
    elif clean == "REUSED":
        acc = ""
    else:
        acc = clean
    return acc, ("HIGH_RAM" if high_ram else "STANDARD")


def parse_session_line(sline: str) -> dict[str, str]:
    """Parse `[name] endpoint | Hardware: A100 | Shape: High-RAM | Variant: GPU`."""
    raw = str(sline or "").strip()
    if not raw:
        return {"endpoint": "", "accelerator": "", "shape": "", "variant": ""}
    m_ep = re.match(r"^\[[^\]]+\]\s+([A-Za-z0-9_-]+)(?:\s*\||\s*$)", raw)
    m_hw = re.search(r"Hardware:\s*([A-Za-z0-9_-]+)", raw, re.IGNORECASE)
    m_sh = re.search(r"Shape:\s*([A-Za-z0-9_-]+)", raw, re.IGNORECASE)
    m_var = re.search(r"Variant:\s*([A-Za-z0-9_-]+)", raw, re.IGNORECASE)
    acc_raw = m_hw.group(1).upper() if m_hw else ""
    if acc_raw == "NONE":
        acc_raw = "CPU"
    return {
        "endpoint": m_ep.group(1) if m_ep else "",
        "accelerator": acc_raw,
        "shape": normalize_shape(m_sh.group(1)) if m_sh else "",
        "variant": normalize_variant(m_var.group(1) if m_var else "", acc_raw),
    }


def format_bytes_compact(num_bytes: int) -> str:
    val = max(0, int(num_bytes or 0))
    if val >= 1024 * 1024 * 1024:
        return f"{val / (1024 * 1024 * 1024):.1f}GB"
    if val >= 1024 * 1024:
        return f"{val / (1024 * 1024):.1f}MB"
    if val >= 1024:
        return f"{val / 1024:.0f}KB"
    return f"{val}B"


class ColabMonitor:
    """Combines fast local session/history/process/log telemetry with async cloud GPU & CCU probes."""

    # Heartbeat pattern 1: `[CCS + 41.6m | GPU=19, 13644, 81920 | +0B] stage...`
    _HB_GPU_RE = re.compile(
        r"GPU=\s*(\d+(?:\.\d+)?)\s*,\s*(\d+(?:\.\d+)?)\s*,\s*(\d+(?:\.\d+)?)\s*(?:\|[^\]]*)?\]\s*(.*)"
    )
    # Heartbeat pattern 2: `[heartbeat +4515.7s] stage=... | cuda_mem=0MB`
    _HB_STAGE_RE = re.compile(r"stage=([^|\r\n]+)(?:\|\s*cuda_mem=(\d+(?:\.\d+)?)\s*MB)?")
    # Heartbeat pattern 3: `[COLAB-RUN-HB] {"stage": "running", "gpu": "Tesla T4, 100 %, 8213 MiB, 15360 MiB", ...}`
    _COLAB_RUN_HB_RE = re.compile(r"\[COLAB-RUN-HB\]\s*(\{.*\})")
    _COLAB_RUN_META_RE = re.compile(r"\[COLAB-RUN-(?:INIT|STAGE|DONE)\]\s*(\{.*\})")
    _COLAB_RUN_DONE_RE = re.compile(r"\[COLAB-RUN-DONE\]\s*(\{.*\})")
    _COLAB_RUN_STAGE_RE = re.compile(r"\[COLAB-RUN-(?:INIT|STAGE)\]\s*(\{.*\})")
    _COLAB_RUN_LOG_SESS_RE = re.compile(r"\[colab-run:([A-Za-z0-9_.-]+)\]")
    _CR_HDR_RE = re.compile(r"^===\s*colab-run\b")
    _CR_HDR_RUN_ID_RE = re.compile(r"\brun_id=([A-Za-z0-9_.:-]+)")
    _CR_ROUND_REQ_RE = re.compile(
        r"\[Round\s+(\d+)\]\s+Requesting\s+([^\s]+)\s*(via US SOCKS5|\(direct\))?",
        re.IGNORECASE,
    )
    _CR_CAND_FAIL_RE = re.compile(r"->\s+([^\s]+)\s+unavailable\s+\(([^,)]+)(?:,\s*([0-9.]+)s)?\)")
    _CR_UPLOAD_PROG_RE = re.compile(
        r"Uploading\s+(?:\((\d+)/(\d+)\)\s+)?([^\s(]+)\s*(?:\([^)]*\))?\s*->",
        re.IGNORECASE,
    )
    _DELAY_SEC_RE = re.compile(r"--delay-sec(?:=|\s+)(\d+)")
    # Session flag `-s <name>` or `--session <name>`
    _SESS_FLAG_RE = re.compile(r"(?:-s|--session)(?:=|\s+)['\"]?([A-Za-z0-9_.-]+)['\"]?")
    _CREATING_SESS_RE = re.compile(
        r"(?:Creating session|Reusing active warm session)\s+['\"]([A-Za-z0-9_.-]+)['\"]"
    )
    _SYNC_SESS_RE = re.compile(r"\[sync\]\s+([A-Za-z0-9_.-]+):")
    _EXEC_CMD_RE = re.compile(
        r"(?:^|\n)\s*(?:\[[^\]]+\]\s+)?(?:\S*python[0-9.]*\s+)?(?:\S+/)?colab\s+(?:exec|run|new|upload|drivemount|ssh|repl)\b"
    )
    _BRAIN_CID_RE = re.compile(r"/brain/([0-9a-fA-F-]{8,})/")
    _LOG_FULL_TS_RE = re.compile(
        r"\[(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}:\d{2})(?:\.\d+)?(Z|[+-]\d{2}:?\d{2})?\]"
    )
    _LOG_HMS_RE = re.compile(r"(?:^|\n)\s*\[(\d{2}):(\d{2}):(\d{2})\]")
    # Custom `--config <path>`
    _CFG_FLAG_RE = re.compile(r"--config(?:=|\s+)['\"]?([^\s'\"]+)['\"]?")
    # AGY resume flag `agy -r <cid>`
    _AGY_RESUME_RE = re.compile(r"\bagy\b.*?(?:-r|--resume)\s+([0-9a-fA-F-]{8,})")
    _COLAB_RUN_GPU_RE = re.compile(
        r"^([^,]+),\s*(\d+(?:\.\d+)?)\s*%?\s*,\s*(\d+(?:\.\d+)?)\s*(?:MiB)?\s*,\s*(\d+(?:\.\d+)?)\s*(?:MiB)?",
        re.IGNORECASE,
    )

    def __init__(
        self,
        cli_dir: str,
        colab_dir: str | None = None,
        cache_path: str | None = None,
        ledger_path: str | None = None,
        enable_cloud_probe: bool = True,
        colab_run_state_dir: str | None = None,
    ) -> None:
        self.cli_dir = cli_dir
        self.colab_dir = colab_dir or os.path.expanduser("~/.config/colab-cli")
        self._allow_tmp_colab_run: bool = (colab_run_state_dir is None)
        self.colab_run_state_dir = (
            os.path.expanduser("~/.local/state/colab-run")
            if colab_run_state_dir is None
            else colab_run_state_dir
        )
        self.enable_cloud_probe = enable_cloud_probe
        default_data_dir = resolve_default_data_dir()
        default_ledger = os.path.join(default_data_dir, "ccu_ledger.jsonl")
        default_cache = os.path.join(default_data_dir, "colab_cache.json")
        self.cloud_fetcher = ColabCloudFetcher(
            colab_dir=self.colab_dir,
            cache_file=cache_path or default_cache,
            ledger_file=ledger_path or default_ledger,
            probe_dir=(
                os.path.join(os.path.dirname(os.path.abspath(cache_path)), ".colab_probe")
                if cache_path
                else os.path.join(default_data_dir, "colab_probe")
            ),
        )
        self._lock = threading.Lock()
        self._history_cache: OrderedDict[str, tuple[int, int, int, int, list[dict[str, Any]], dict[str, Any] | None]] = OrderedDict()
        self._store_cache: OrderedDict[tuple[int, int], tuple[int, int, list[dict[str, Any]]]] = OrderedDict()
        self._tasklog_cache: OrderedDict[str, tuple[int, int, int, dict[str, Any] | None]] = OrderedDict()
        self._taskdir_cache: OrderedDict[
            str, tuple[int, int, int, int, list[tuple[str, dict[str, Any]]]]
        ] = OrderedDict()
        self._colab_run_cache: OrderedDict[str, tuple[int, int, int, dict[str, Any] | None]] = OrderedDict()
        self._colab_run_history_cache: OrderedDict[str, tuple[int, int, int, int, int, dict[tuple[Any, ...], dict[str, Any]]]] = OrderedDict()
        self._parallel_index_cache: OrderedDict[
            str, tuple[tuple[int, int, int, int], dict[str, Any] | None, int]
        ] = OrderedDict()
        self._owner_progress_cache: OrderedDict[
            str, tuple[tuple[int, int, int, int], dict[str, Any] | None, int]
        ] = OrderedDict()
        self._parallel_dir_cache: OrderedDict[
            str, tuple[tuple[int, int, int, int], dict[str, int], tuple[str, ...], tuple[str, ...]]
        ] = OrderedDict()
        self._dir_listing_cache: OrderedDict[
            tuple[str, str], tuple[tuple[int, int, int, int], tuple[str, ...]]
        ] = OrderedDict()
        self._run_log_cache: OrderedDict[
            str, tuple[tuple[int, int, int, int], list[str], bool, frozenset[str]]
        ] = OrderedDict()
        self._run_log_hints_cache: OrderedDict[
            tuple[str, tuple[int, int, int, int], tuple[str, str]], dict[str, Any]
        ] = OrderedDict()
        self._last_snapshot: dict[str, Any] | None = None
        self._ps_cache_at: float = 0.0
        self._ps_cached: dict[str, Any] = {
            "us_tunnel_online": False,
            "keepalives_by_session": {},
            "runners_by_session": {},
            "warm_reapers_by_session": {},
            "uploads_by_session": {},
            "all_pids": set(),
            "config_paths": [],
            "script_to_cid": {},
        }

    @staticmethod
    def _classify_colab_cmd(cmd: str) -> tuple[str, str]:
        """Classify a process command involving `colab` vs `colab-run` without `-run` regex ambiguity."""
        tokens = cmd.split()
        for idx, tok in enumerate(tokens):
            base = os.path.basename(tok.strip("'\"")).lower()
            if base in ("colab-run", "colab-run.py"):
                sub = ""
                skip_next = False
                for nxt in tokens[idx + 1 :]:
                    if skip_next:
                        skip_next = False
                        continue
                    if nxt in ("-s", "--session", "--config"):
                        skip_next = True
                        continue
                    if nxt.startswith("-"):
                        continue
                    sub = nxt
                    break
                if sub == "_reap-if-idle":
                    return "warm_reaper", sub
                if sub == "run":
                    opt_tokens = itertools.takewhile(lambda t: t != "--", tokens[idx + 1 :])
                    if any(t.split("=", 1)[0] == "--alongside-run" for t in opt_tokens):
                        return "parallel", sub
                    return "runner", sub
                return "other", sub

            if base in ("colab", "colab.py"):
                sub = ""
                skip_next = False
                for nxt in tokens[idx + 1 :]:
                    if skip_next:
                        skip_next = False
                        continue
                    if nxt in ("-s", "--session", "--config", "--authuser"):
                        skip_next = True
                        continue
                    if nxt.startswith("-"):
                        continue
                    sub = nxt
                    break
                if sub in ("exec", "run", "repl", "ssh"):
                    return "keepalive", sub
                if sub == "upload":
                    return "upload", sub
                return "other", sub

        return "other", ""

    def _scan_host_processes(self, ps_override: str | None = None) -> dict[str, Any]:
        """Inspect host `ps` for US SOCKS5 tunnel (`127.0.0.1:10808`), live `colab` keepalives, `colab-run` lifecycles & AGY parent PIDs."""
        now = time.time()
        if ps_override is None:
            with self._lock:
                if now - self._ps_cache_at < 3.0:
                    return self._ps_cached

        raw_ps = ps_override
        if raw_ps is None:
            rc, out_ps, _ = run_cmd_pg(
                ["ps", "-axww", "-o", "pid,ppid,etime,command"],
                timeout=2.0,
            )
            if rc == 0:
                raw_ps = out_ps

        if not raw_ps:
            with self._lock:
                return self._ps_cached

        procs: dict[int, tuple[int, str, str]] = {}
        for line in raw_ps.splitlines()[1:]:
            parts = line.strip().split(None, 3)
            if len(parts) < 4:
                continue
            try:
                pid = int(parts[0])
                ppid = int(parts[1])
            except ValueError:
                continue
            procs[pid] = (ppid, parts[2], parts[3])

        us_tunnel_online = False
        keepalives: dict[str, list[dict[str, Any]]] = {}
        runners: dict[str, list[dict[str, Any]]] = {}
        warm_reapers: dict[str, list[dict[str, Any]]] = {}
        uploads: dict[str, list[dict[str, Any]]] = {}
        config_paths: set[str] = set()
        script_to_cid: dict[str, str] = {}
        ppid_to_cids: dict[int, list[str]] = {}

        for pid, (ppid, _, cmd) in procs.items():
            m_b = re.search(r"/brain/([0-9a-fA-F-]{8,})/", cmd)
            if m_b and ppid > 1:
                cids = ppid_to_cids.setdefault(ppid, [])
                if m_b.group(1) not in cids:
                    cids.append(m_b.group(1))

        def find_ancestor_agy_cid(start_pid: int) -> str:
            cur = start_pid
            for _ in range(10):
                info = procs.get(cur)
                if not info:
                    break
                ppid, _, cmd = info
                m_agy = self._AGY_RESUME_RE.search(cmd)
                if m_agy:
                    return m_agy.group(1)
                m_brain = re.search(r"/brain/([0-9a-fA-F-]{8,})/", cmd)
                if m_brain:
                    return m_brain.group(1)
                # If an `agy` root process (without `-r <cid>`) has another child referencing `/brain/<cid>/`
                exe = os.path.basename(cmd.split(None, 1)[0]) if cmd.strip() else ""
                if exe == "agy" and len(ppid_to_cids.get(cur, [])) == 1:
                    return ppid_to_cids[cur][0]
                if cur == ppid or ppid <= 1:
                    break
                cur = ppid
            return ""

        for pid, (ppid, etime, cmd) in procs.items():
            if "10808" in cmd and "ssh" in cmd and "-D" in cmd:
                us_tunnel_online = True

            if "colab" not in cmd or "agy_dashboard" in cmd or "inspect_colab" in cmd:
                continue

            m_cfg = self._CFG_FLAG_RE.search(cmd)
            if m_cfg:
                config_paths.add(os.path.expanduser(m_cfg.group(1)))

            role, _ = self._classify_colab_cmd(cmd)
            if role not in ("keepalive", "runner", "warm_reaper", "upload"):
                continue

            m_sess = self._SESS_FLAG_RE.search(cmd)
            sess_name = m_sess.group(1) if m_sess else ""
            cid = find_ancestor_agy_cid(pid)
            m_file = re.search(r"(?:-f|--file)\s+['\"]?([^\s'\"]+)['\"]?", cmd)
            script_file = m_file.group(1) if m_file else ""
            if script_file and cid:
                script_to_cid[script_file] = cid
            if sess_name:
                proc_rec = {
                    "pid": pid,
                    "etime": etime,
                    "elapsed_sec": parse_etime_seconds(etime),
                    "cid": cid,
                    "script": script_file,
                    "cmd": redact_secrets(cmd)[:160],
                }
                if role == "keepalive":
                    keepalives.setdefault(sess_name, []).append(proc_rec)
                elif role == "runner":
                    runners.setdefault(sess_name, []).append(proc_rec)
                elif role == "warm_reaper":
                    m_delay = self._DELAY_SEC_RE.search(cmd)
                    delay_s = int(m_delay.group(1)) if m_delay else 0
                    proc_rec["delay_sec"] = delay_s
                    proc_rec["remaining_sec"] = (
                        max(0, delay_s - int(proc_rec["elapsed_sec"])) if delay_s > 0 else None
                    )
                    warm_reapers.setdefault(sess_name, []).append(proc_rec)
                elif role == "upload":
                    uploads.setdefault(sess_name, []).append(proc_rec)

        parsed = {
            "us_tunnel_online": us_tunnel_online,
            "keepalives_by_session": keepalives,
            "runners_by_session": runners,
            "warm_reapers_by_session": warm_reapers,
            "uploads_by_session": uploads,
            "all_pids": set(procs.keys()),
            "config_paths": sorted(config_paths),
            "script_to_cid": script_to_cid,
        }
        if ps_override is None:
            with self._lock:
                self._ps_cached = parsed
                self._ps_cache_at = now
        return parsed

    def _load_local_session_stores(self, extra_configs: list[str]) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
        """Load `~/.config/colab-cli/sessions.json` plus any custom `--config` files across AGY brains."""
        by_endpoint: dict[str, dict[str, Any]] = {}
        by_name: dict[str, dict[str, Any]] = {}
        seen_paths: set[str] = set()
        seen_file_ids: dict[tuple[int, int], list[dict[str, Any]]] = {}
        pending_cid_file_ids: set[tuple[int, int]] = set()
        max_stores = _MAX_SESSION_STORES

        def _is_complete() -> bool:
            return len(seen_file_ids) >= max_stores and not pending_cid_file_ids

        def _ingest_store_candidate(raw_path: str, brain_cid: str) -> bool:
            if _is_complete():
                return True
            if len(seen_file_ids) >= max_stores and not brain_cid:
                return False
            abspath = os.path.abspath(raw_path)
            if abspath in seen_paths:
                return _is_complete()
            try:
                st = os.stat(abspath)
            except OSError:
                return False
            if not stat.S_ISREG(st.st_mode):
                return False
            seen_paths.add(abspath)
            file_id = (int(st.st_dev), int(st.st_ino))
            prev_emitted = seen_file_ids.get(file_id)
            if prev_emitted is not None:
                if brain_cid:
                    for em_r in prev_emitted:
                        if not em_r.get("brain_cid"):
                            em_r["brain_cid"] = brain_cid
                    pending_cid_file_ids.discard(file_id)
                return _is_complete()
            if len(seen_file_ids) >= max_stores:
                return False
            with self._lock:
                cached = lru_get(self._store_cache, file_id, None)
            if cached and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
                base_recs = cached[2]
            else:
                base_recs = []
                try:
                    with open(abspath, "r", encoding="utf-8", errors="replace") as f:
                        raw = json.load(f)
                except Exception:
                    raw = None
                if isinstance(raw, dict):
                    for k, val in raw.items():
                        if not isinstance(val, dict) or "endpoint" not in val:
                            continue
                        base_recs.append(
                            {
                                "name": val.get("name") or k,
                                "endpoint": val.get("endpoint") or "",
                                "url": val.get("url") or "",
                                "accelerator": val.get("accelerator") or "NONE",
                                "variant": val.get("variant") or "DEFAULT",
                                "machine_shape": normalize_shape(val.get("machine_shape")),
                                "kernel_id": val.get("kernel_id"),
                                "running": val.get("running"),
                                "last_execution": val.get("last_execution"),
                            }
                        )
                with self._lock:
                    lru_set(
                        self._store_cache,
                        file_id,
                        (st.st_mtime_ns, st.st_size, base_recs),
                        max_stores,
                    )
            emitted_recs: list[dict[str, Any]] = []
            for base_r in base_recs:
                rec = {**base_r, "config_path": abspath, "brain_cid": brain_cid}
                emitted_recs.append(rec)
                if rec["endpoint"]:
                    by_endpoint[rec["endpoint"]] = rec
                by_name[rec["name"]] = rec
            seen_file_ids[file_id] = emitted_recs
            if not brain_cid and emitted_recs:
                pending_cid_file_ids.add(file_id)
            return _is_complete()

        if _ingest_store_candidate(os.path.join(self.colab_dir, "sessions.json"), ""):
            return by_endpoint, by_name
        for cp in extra_configs:
            m_b = re.search(r"/brain/([0-9a-fA-F-]{8,})/", cp)
            if _ingest_store_candidate(cp, m_b.group(1) if m_b else ""):
                return by_endpoint, by_name

        # Also scan `<cli_dir>/brain/*/scratch/*.json` for custom `--config` files (directory-stat cached)
        brain_root = os.path.join(self.cli_dir, "brain")
        if os.path.isdir(brain_root):
            for bdir in self._list_dir_entries_cached(brain_root, dirs_only=True):
                if _is_complete():
                    break
                scratch_d = os.path.join(bdir, "scratch")
                if not os.path.isdir(scratch_d):
                    continue
                for p in self._list_dir_entries_cached(
                    scratch_d, suffix=".json", name_tokens=("colab", "session")
                ):
                    m_b = re.search(r"/brain/([0-9a-fA-F-]{8,})/", p)
                    if _ingest_store_candidate(p, m_b.group(1) if m_b else ""):
                        break

        return by_endpoint, by_name

    @staticmethod
    def _copy_history_span(sp: dict[str, Any]) -> dict[str, Any]:
        return {
            **sp,
            "upload_cids": list(sp.get("upload_cids") or ()),
            "other_cids": list(sp.get("other_cids") or ()),
            "upload_paths": list(sp.get("upload_paths") or ()),
            "other_paths": list(sp.get("other_paths") or ()),
        }

    def _scan_history_logs(self) -> list[dict[str, Any]]:
        """Parse all lifecycle spans from `~/.config/colab-cli/history/*.jsonl` with incremental offset caching."""
        hist_dir = os.path.join(self.colab_dir, "history")
        if not os.path.isdir(hist_dir):
            return []

        all_spans: list[dict[str, Any]] = []
        for p in self._list_dir_entries_cached(hist_dir, suffix=".jsonl"):
            try:
                st = os.stat(p)
            except OSError:
                continue
            with self._lock:
                cached = lru_get(self._history_cache, p, None)
            if cached and cached[0] == st.st_mtime_ns and cached[1] == st.st_size and cached[2] == st.st_ino:
                all_spans.extend(cached[4])
                if cached[5] is not None:
                    all_spans.append(self._copy_history_span(cached[5]))
                continue

            if cached and cached[2] == st.st_ino and st.st_size >= cached[3]:
                offset = cached[3]
                spans = list(cached[4])
                curr: dict[str, Any] | None = (
                    self._copy_history_span(cached[5]) if cached[5] is not None else None
                )
            else:
                offset = 0
                spans = []
                curr = None

            sess_name = os.path.basename(p)[:-6]

            def flush_curr(fallback_end: int = 0) -> None:
                nonlocal curr
                if curr is None:
                    return
                if not curr["terminated_epoch"] and fallback_end > 0:
                    curr["last_event_epoch"] = max(curr["last_event_epoch"], fallback_end)
                spans.append(curr)
                curr = None

            def _record_clues(target: dict[str, Any], ev_obj: dict[str, Any]) -> None:
                ev_type = str(ev_obj.get("event_type") or "")
                op_kind = str(ev_obj.get("op") or "").lower()
                is_upload = (ev_type == "file_operation" and op_kind == "upload")
                for fld in ("local", "remote", "path", "code"):
                    val = str(ev_obj.get(fld) or "")
                    if not val:
                        continue
                    for mb in self._BRAIN_CID_RE.finditer(val):
                        cid_hit = mb.group(1)
                        dest_cids = target["upload_cids"] if is_upload else target["other_cids"]
                        if cid_hit not in dest_cids:
                            dest_cids.append(cid_hit)
                    if (
                        fld == "local"
                        and val.startswith("/")
                        and "/.gemini/" not in val
                        and "/T/colab_run_" not in val
                        and not val.startswith(("/tmp/", "/private/tmp/", "/var/folders/", "/private/var/", "/var/tmp/"))
                    ):
                        dest_paths = target["upload_paths"] if is_upload else target["other_paths"]
                        if val not in dest_paths:
                            dest_paths.append(val)

            try:
                with open(p, "rb") as f:
                    if offset > 0:
                        f.seek(offset)
                    chunk = f.read()
            except OSError:
                continue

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
                            ev = json.loads(s)
                        except Exception:
                            continue
                        ts = parse_iso_utc(ev.get("timestamp", ""))
                        etype = ev.get("event_type", "")
                        if etype == "session_created":
                            if curr is not None and not curr["terminated_epoch"]:
                                curr["terminated_epoch"] = curr["last_event_epoch"] or ts
                                curr["term_reason"] = "recreated"
                            flush_curr()
                            curr = {
                                "name": sess_name,
                                "endpoint": ev.get("endpoint") or "",
                                "accelerator": ev.get("accelerator") or "NONE",
                                "variant": ev.get("variant") or "DEFAULT",
                                "machine_shape": normalize_shape(ev.get("machine_shape")),
                                "created_epoch": ts,
                                "last_event_epoch": ts,
                                "terminated_epoch": 0,
                                "term_reason": "",
                                "exec_count": 0,
                                "file_ops": 0,
                                "drive_mounted": False,
                                "upload_cids": [],
                                "other_cids": [],
                                "upload_paths": [],
                                "other_paths": [],
                            }
                            _record_clues(curr, ev)
                        else:
                            if curr is None:
                                curr = {
                                    "name": sess_name,
                                    "endpoint": "",
                                    "accelerator": "NONE",
                                    "variant": "DEFAULT",
                                    "machine_shape": "STANDARD",
                                    "created_epoch": ts,
                                    "last_event_epoch": ts,
                                    "terminated_epoch": 0,
                                    "term_reason": "",
                                    "exec_count": 0,
                                    "file_ops": 0,
                                    "drive_mounted": False,
                                    "upload_cids": [],
                                    "other_cids": [],
                                    "upload_paths": [],
                                    "other_paths": [],
                                }
                            if ts > curr["last_event_epoch"]:
                                curr["last_event_epoch"] = ts
                            _record_clues(curr, ev)
                            if etype == "session_terminated":
                                curr["terminated_epoch"] = ts
                                curr["term_reason"] = str(ev.get("reason") or "terminated")
                                flush_curr()
                            elif etype == "execution":
                                curr["exec_count"] += 1
                            elif etype == "file_operation":
                                curr["file_ops"] += 1
                            elif etype == "automation" and ev.get("op") == "drivemount":
                                curr["drive_mounted"] = True
                    offset += len(complete_bytes)

            with self._lock:
                lru_set(
                    self._history_cache,
                    p,
                    (st.st_mtime_ns, st.st_size, st.st_ino, offset, spans, curr),
                    _MAX_PARALLEL_DIR_SCAN,
                )
            all_spans.extend(spans)
            if curr is not None:
                all_spans.append(self._copy_history_span(curr))

        return all_spans

    @classmethod
    def _parse_colab_run_gpu(cls, gpu_str: str) -> dict[str, Any]:
        m = cls._COLAB_RUN_GPU_RE.match((gpu_str or "").strip())
        if not m:
            return {}
        return {
            "gpu_name": m.group(1).strip(),
            "gpu_util_pct": float(m.group(2)),
            "vram_used_mib": float(m.group(3)),
            "vram_total_mib": float(m.group(4)),
        }

    @classmethod
    def _normalize_colab_run_record(
        cls,
        raw: dict[str, Any],
        default_session: str,
        source_dir: str,
        fallback_mtime: int,
        is_latest_for_session: bool = True,
    ) -> dict[str, Any] | None:
        if not isinstance(raw, dict):
            return None
        sname = str(raw.get("session") or default_session or "").strip()
        if not sname:
            return None
        sline = redact_secrets(str(raw.get("session_line") or ""))
        sline_info = parse_session_line(sline)
        hb_obj = raw.get("last_heartbeat") if isinstance(raw.get("last_heartbeat"), dict) else {}
        vm_m = raw.get("vm_manifest") if isinstance(raw.get("vm_manifest"), dict) else {}
        if raw.get("run_id") and vm_m.get("run_id") and vm_m["run_id"] != raw["run_id"]:
            vm_m = {}
        has_vm_manifest = bool(vm_m)
        gpu_info = cls._parse_colab_run_gpu(str(hb_obj.get("gpu") or raw.get("gpu_live") or ""))
        upd_ep = parse_iso_utc(str(raw.get("updated_utc") or "")) or fallback_mtime
        started_ep = parse_iso_utc(str(raw.get("started_utc") or ""))
        finished_ep = parse_iso_utc(str(raw.get("finished_utc") or ""))
        manifest_finished_ep = parse_iso_utc(str(vm_m.get("finished_utc") or ""))

        stage_raw = redact_secrets(str(hb_obj.get("stage") or "").strip())[:160]
        hb_sync_seq = int(hb_obj.get("sync_seq") or 0)
        manifest_sync_seq = int(vm_m.get("sync_seq") or 0) if has_vm_manifest else 0
        host_pulled_seq = int(raw.get("host_pulled_seq") or 0)
        gdrive_synced_seq = int(raw.get("gdrive_synced_seq") or 0)
        vm_sync_seq = max(hb_sync_seq, manifest_sync_seq, host_pulled_seq)
        sync_seq = max(hb_sync_seq, host_pulled_seq)

        raw_sf = raw.get("synced_files")
        if raw_sf is None and has_vm_manifest:
            raw_sf = vm_m.get("synced_files")
        if raw_sf is None:
            raw_sf = hb_obj.get("synced_files")
        synced_files = int(raw_sf or 0)

        raw_sb = raw.get("synced_bytes")
        if raw_sb is None and has_vm_manifest:
            raw_sb = vm_m.get("synced_bytes")
        if raw_sb is None:
            raw_sb = hb_obj.get("synced_bytes")
        synced_bytes = int(raw_sb or 0)

        stage_txt = ""
        if stage_raw:
            stage_txt = f"colab-run: {stage_raw}"
            if sync_seq > 0:
                stage_txt += f" (sync #{sync_seq}, {synced_files} 文件)"
        try:
            pid_val = int(raw.get("pid") or 0)
        except (TypeError, ValueError):
            pid_val = 0

        alloc_gpu_raw = str(raw.get("allocated_gpu") or "").strip()
        alloc_acc, alloc_shape = parse_colab_gpu_spec(alloc_gpu_raw)
        eff_acc = sline_info["accelerator"] or alloc_acc
        eff_shape = sline_info["shape"] or alloc_shape

        raw_ccu_est = raw.get("allocated_ccu_hr_est")
        alloc_ccu_est = (
            float(raw_ccu_est)
            if isinstance(raw_ccu_est, (int, float)) and not isinstance(raw_ccu_est, bool)
            else None
        )

        raw_grab = raw.get("last_grab_results")
        grab_results: list[dict[str, Any]] = []
        if isinstance(raw_grab, list):
            for item in raw_grab[:24]:
                if not isinstance(item, dict):
                    continue
                grab_results.append(
                    {
                        "candidate": redact_secrets(str(item.get("candidate") or ""))[:40],
                        "code": redact_secrets(str(item.get("code") or ""))[:48],
                        "elapsed_sec": round(float(item.get("elapsed_sec") or 0.0), 1),
                    }
                )

        raw_exit = raw.get("exit_code")
        if raw_exit is None and has_vm_manifest:
            raw_exit = vm_m.get("exit_code")
        exit_code = (
            int(raw_exit)
            if isinstance(raw_exit, int) and not isinstance(raw_exit, bool)
            else None
        )

        raw_gdrive_synced = raw.get("gdrive_synced")
        gdrive_synced = (
            bool(raw_gdrive_synced)
            if isinstance(raw_gdrive_synced, bool)
            else None
        )
        raw_rclone_pulled = raw.get("rclone_pulled")
        rclone_pulled = (
            bool(raw_rclone_pulled)
            if isinstance(raw_rclone_pulled, bool)
            else None
        )
        raw_drive_mounted = raw.get("drive_mounted")
        if raw_drive_mounted is None and has_vm_manifest:
            raw_drive_mounted = vm_m.get("drive_mounted")
        drive_mounted = (
            bool(raw_drive_mounted)
            if isinstance(raw_drive_mounted, bool)
            else None
        )

        raw_sync_mode = str(raw.get("sync_mode") or vm_m.get("sync_mode") or "").strip()
        if not raw_sync_mode:
            if gdrive_synced is not None or raw.get("host_pulled_seq") is not None or raw.get("gdrive_synced_seq") is not None:
                raw_sync_mode = "host_rclone_bridge"
            elif rclone_pulled is not None or drive_mounted is not None:
                raw_sync_mode = "legacy_rclone_pull"

        missing_files: list[str] = []
        for raw_mf in list(raw.get("missing_expected_files") or []) + list(vm_m.get("missing_expected_files") or []):
            if raw_mf:
                mf_clean = redact_secrets(str(raw_mf))[:80]
                if mf_clean not in missing_files:
                    missing_files.append(mf_clean)
            if len(missing_files) >= 12:
                break

        sync_errors = max(
            int(raw.get("sync_errors") or 0),
            int(vm_m.get("sync_errors") or 0) if has_vm_manifest else 0,
        )
        manifest_elapsed = (
            int(float(vm_m.get("elapsed_sec") or 0))
            if has_vm_manifest and vm_m.get("elapsed_sec") is not None
            else 0
        )
        elapsed_sec = int(float(hb_obj.get("elapsed_sec") or raw.get("elapsed_sec") or manifest_elapsed or 0))
        last_sync_ep = parse_iso_utc(str(hb_obj.get("last_sync_utc") or "")) or manifest_finished_ep

        stage_timestamps: dict[str, int] = {}
        raw_st_ts = raw.get("stage_timestamps")
        if isinstance(raw_st_ts, dict):
            for k, v in raw_st_ts.items():
                ep_v = 0
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    ep_v = int(v)
                elif v:
                    ep_v = parse_iso_utc(str(v))
                if ep_v > 0:
                    stage_timestamps[str(k)] = ep_v

        stage_durations_sec: dict[str, float] = {}
        raw_st_dur = raw.get("stage_durations_sec")
        if isinstance(raw_st_dur, dict):
            for k, v in raw_st_dur.items():
                if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0:
                    stage_durations_sec[str(k)] = round(float(v), 1)

        try:
            att_val = int(raw.get("attempt") or 1)
            if att_val < 1:
                att_val = 1
        except (TypeError, ValueError):
            att_val = 1

        raw_proxy = raw.get("us_proxy_active")
        us_proxy_active = bool(raw_proxy) if isinstance(raw_proxy, bool) else None

        phase_up = str(raw.get("phase") or "").upper()
        return {
            "session": sname,
            "run_id": str(raw.get("run_id") or "").strip()[:80],
            "attempt": att_val,
            "reused_from_run_id": str(raw.get("reused_from_run_id") or "").strip()[:80],
            "project": redact_secrets(str(raw.get("project") or ""))[:80],
            "phase": phase_up,
            "substep": redact_secrets(str(raw.get("substep") or "").strip())[:64],
            "pid": pid_val,
            "sync_mode": raw_sync_mode,
            "gdrive_path": redact_secrets(str(raw.get("gdrive_path") or ""))[:180],
            "vm_drive_dir": redact_secrets(str(raw.get("vm_drive_dir") or ""))[:180],
            "local_out": str(raw.get("local_out") or ""),
            "remote_out": str(raw.get("remote_out") or "/content/out"),
            "repo_root": str(raw.get("repo_root") or ""),
            "log_file": str(raw.get("log_file") or ""),
            "gpu_tier": str(raw.get("gpu_tier") or ""),
            "gpu_ladder": [str(g) for g in (raw.get("gpu_ladder") or [])[:8] if g],
            "allocated_gpu": alloc_gpu_raw,
            "allocated_accelerator": eff_acc,
            "allocated_shape": eff_shape,
            "allocated_ccu_hr_est": alloc_ccu_est,
            "reused_warm_session": bool(raw.get("reused_warm_session", False)),
            "session_line": sline[:200],
            "endpoint": sline_info["endpoint"],
            "vm_released": bool(raw.get("vm_released", False)),
            "hold_token": str(raw.get("hold_token") or ""),
            "grab_round": int(raw.get("grab_round") or 0),
            "grab_candidate": redact_secrets(str(raw.get("grab_candidate") or "").strip())[:48],
            "us_proxy_active": us_proxy_active,
            "last_grab_results": grab_results,
            "gdrive_inputs_requested": [
                redact_secrets(str(x))[:120]
                for x in (raw.get("gdrive_inputs_requested") or [])[:12]
                if x
            ],
            "upload_total_bytes": int(raw.get("upload_total_bytes") or 0),
            "bootstrap_upload_idx": int(raw.get("bootstrap_upload_idx") or 0),
            "bootstrap_upload_total": int(raw.get("bootstrap_upload_total") or 0),
            "bootstrap_upload_file": redact_secrets(str(raw.get("bootstrap_upload_file") or "").strip())[:80],
            "expected_files": [
                redact_secrets(str(x))[:80]
                for x in (raw.get("expected_files") or [])[:12]
                if x
            ],
            "vm_sync_seq": vm_sync_seq,
            "host_pulled_seq": host_pulled_seq,
            "gdrive_synced_seq": gdrive_synced_seq,
            "sync_seq": sync_seq,
            "synced_files": synced_files,
            "synced_bytes": synced_bytes,
            "gdrive_synced": gdrive_synced,
            "rclone_pulled": rclone_pulled,
            "rclone_push_error": redact_secrets(str(raw.get("rclone_push_error") or "").strip())[:200],
            "drive_mounted": drive_mounted,
            "last_sync_epoch": last_sync_ep,
            "last_gdrive_sync_local": str(raw.get("last_gdrive_sync_local") or ""),
            "has_vm_manifest": has_vm_manifest,
            "manifest_finished_epoch": manifest_finished_ep,
            "manifest_elapsed_sec": manifest_elapsed,
            "missing_expected_files": missing_files,
            "sync_errors": sync_errors,
            "exit_code": exit_code,
            "started_epoch": started_ep,
            "updated_epoch": upd_ep,
            "finished_epoch": finished_ep,
            "elapsed_sec": elapsed_sec,
            "stage_timestamps": stage_timestamps,
            "stage_durations_sec": stage_durations_sec,
            "stage_raw": stage_raw,
            "stage": stage_txt,
            "last_error": redact_secrets(str(raw.get("last_error") or ""))[:200],
            "is_dry_run": bool(raw.get("dry_run") or phase_up == "DRY_RUN_OK"),
            "is_latest_for_session": is_latest_for_session,
            "is_archived_attempt": not is_latest_for_session,
            "source_dir": source_dir,
            **gpu_info,
        }

    def _list_dir_entries_cached(
        self,
        dir_path: str,
        *,
        suffix: str = "",
        dirs_only: bool = False,
        name_tokens: tuple[str, ...] = (),
        exclude_substrings: tuple[str, ...] = (),
    ) -> tuple[str, ...]:
        """Stat-guarded directory entry listing filtering eligible entries before caching so unrelated files cannot truncate discovery."""
        abs_dir = os.path.abspath(dir_path)
        try:
            st = os.lstat(abs_dir)
        except OSError:
            return ()
        if not stat.S_ISDIR(st.st_mode):
            return ()
        dsig = (
            int(st.st_mtime_ns),
            int(st.st_ctime_ns),
            int(st.st_size) ^ (int(getattr(st, "st_nlink", 0)) << 32),
            int(st.st_ino),
        )
        ckey = (
            abs_dir,
            f"{'d' if dirs_only else 'f'}:{suffix}:{','.join(name_tokens)}:{','.join(exclude_substrings)}",
        )
        with self._lock:
            cached = lru_get(self._dir_listing_cache, ckey, None)
        if cached is not None and cached[0] == dsig:
            return cached[1]
        matched: list[str] = []
        try:
            with os.scandir(abs_dir) as it:
                for dent in it:
                    nm = dent.name
                    if nm.startswith("."):
                        continue
                    if suffix and not nm.endswith(suffix):
                        continue
                    if exclude_substrings and any(ex in nm for ex in exclude_substrings):
                        continue
                    if name_tokens:
                        nm_low = nm.lower()
                        if not any(tok in nm_low for tok in name_tokens):
                            continue
                    if dirs_only:
                        try:
                            if not dent.is_dir(follow_symlinks=False):
                                continue
                        except OSError:
                            continue
                    matched.append(dent.path)
        except OSError:
            return ()
        matched.sort()
        res = tuple(matched)
        with self._lock:
            lru_set(self._dir_listing_cache, ckey, (dsig, res), _MAX_DIR_LISTING_CACHE)
        return res

    def _candidate_colab_run_state_dirs(self, extra_dirs: list[str] | None = None) -> list[str]:
        cand_dirs: list[str] = []
        seen: set[str] = set()
        seen_dir_ids: set[tuple[int, int]] = set()
        raw_list = [
            self.colab_run_state_dir,
            "/tmp/colab-run-state" if self._allow_tmp_colab_run else "",
            *(extra_dirs or []),
        ]
        for d in raw_list:
            if not d:
                continue
            abs_d = os.path.abspath(d)
            if abs_d in seen:
                continue
            try:
                dst = os.stat(abs_d)
            except OSError:
                continue
            if not stat.S_ISDIR(dst.st_mode):
                continue
            seen.add(abs_d)
            did = (int(dst.st_dev), int(dst.st_ino))
            if did in seen_dir_ids:
                continue
            seen_dir_ids.add(did)
            cand_dirs.append(d)
        return cand_dirs

    def _scan_colab_run_states(self, now_sec: int) -> dict[str, dict[str, Any]]:
        """Read `~/.local/state/colab-run/*.json` (and `/tmp/colab-run-state` fallback) for lifecycle telemetry."""
        out: dict[str, dict[str, Any]] = {}
        cand_dirs = self._candidate_colab_run_state_dirs()
        if not cand_dirs:
            return out

        cand_files: list[str] = []
        for cdir in cand_dirs:
            cand_files.extend(self._list_dir_entries_cached(cdir, suffix=".json", exclude_substrings=(".tmp",)))

        seen_state_paths: set[str] = set()
        seen_state_file_ids: set[tuple[int, int]] = set()
        for path in cand_files:
            if len(seen_state_file_ids) >= _MAX_PARALLEL_DIR_SCAN:
                break
            if ".tmp" in os.path.basename(path):
                continue
            abspath = os.path.abspath(path)
            if abspath in seen_state_paths:
                continue
            try:
                st = os.stat(abspath)
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            seen_state_paths.add(abspath)
            sfid = (int(st.st_dev), int(st.st_ino))
            if sfid in seen_state_file_ids:
                continue
            seen_state_file_ids.add(sfid)
            with self._lock:
                cached = lru_get(self._colab_run_cache, abspath, None)
            if cached and cached[0] == st.st_mtime_ns and cached[1] == st.st_size and cached[2] == st.st_ino:
                rec = cached[3]
            else:
                rec = None
                try:
                    with open(abspath, "r", encoding="utf-8", errors="replace") as f:
                        raw = json.load(f)
                    rec = self._normalize_colab_run_record(
                        raw,
                        default_session=os.path.basename(abspath)[:-5],
                        source_dir=os.path.dirname(abspath),
                        fallback_mtime=int(st.st_mtime),
                        is_latest_for_session=True,
                    )
                except Exception:
                    rec = None
                with self._lock:
                    lru_set(
                        self._colab_run_cache,
                        abspath,
                        (st.st_mtime_ns, st.st_size, int(st.st_ino), rec),
                        _MAX_PARALLEL_DIR_SCAN,
                    )
            if rec and rec.get("session") and rec["session"] not in out:
                out[rec["session"]] = rec
        return out

    def _scan_colab_run_history(
        self,
        now_sec: int,
        current_states: dict[str, dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Read append-only `runs_history.jsonl`, upserting by `run_id` and skipping rows already represented by live `<session>.json`."""
        cand_files: list[str] = []
        if self.colab_run_state_dir:
            hp = os.path.join(self.colab_run_state_dir, "runs_history.jsonl")
            if os.path.isfile(hp):
                cand_files.append(hp)
        if self._allow_tmp_colab_run:
            tp = "/tmp/colab-run-state/runs_history.jsonl"
            if os.path.isfile(tp) and tp not in cand_files:
                cand_files.append(tp)
        if not cand_files:
            return []

        deduped_global: dict[tuple[Any, ...], dict[str, Any]] = {}
        for path in cand_files:
            try:
                st = os.stat(path)
            except OSError:
                continue
            with self._lock:
                cached = lru_get(self._colab_run_history_cache, path, None)
            if cached and cached[0] == st.st_mtime_ns and cached[1] == st.st_size and cached[2] == st.st_ino:
                recs = list(cached[5].values())
            else:
                if cached and cached[2] == st.st_ino and st.st_size >= cached[3]:
                    offset = cached[3]
                    line_idx = cached[4]
                    by_key: dict[tuple[Any, ...], dict[str, Any]] = dict(cached[5])
                else:
                    offset = 0
                    line_idx = 0
                    by_key = {}
                sdir = os.path.dirname(path)
                fallback_mt = int(st.st_mtime)
                try:
                    with open(path, "rb") as f:
                        if offset > 0:
                            f.seek(offset)
                        chunk = f.read()
                except OSError:
                    continue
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
                        raw_lines = complete_bytes.splitlines()
                        for idx, raw_ln in enumerate(raw_lines, start=line_idx):
                            s = raw_ln.decode("utf-8", errors="replace").strip()
                            if not s:
                                continue
                            try:
                                raw = json.loads(s)
                            except Exception:
                                continue
                            rec = self._normalize_colab_run_record(
                                raw,
                                default_session="",
                                source_dir=sdir,
                                fallback_mtime=fallback_mt,
                                is_latest_for_session=False,
                            )
                            if not rec:
                                continue
                            rid = rec.get("run_id") or ""
                            if rid:
                                k: tuple[Any, ...] = ("rid", rid)
                            else:
                                k = ("sess_ts", rec["session"], rec["started_epoch"] or rec["updated_epoch"] or idx)
                            prev = by_key.get(k)
                            if prev is None or rec["updated_epoch"] >= prev["updated_epoch"]:
                                by_key[k] = rec
                        offset += len(complete_bytes)
                        line_idx += len(raw_lines)
                with self._lock:
                    lru_set(
                        self._colab_run_history_cache,
                        path,
                        (
                            st.st_mtime_ns,
                            st.st_size,
                            st.st_ino,
                            offset,
                            line_idx,
                            by_key,
                        ),
                        64,
                    )
                recs = list(by_key.values())

            for rec in recs:
                rid = rec.get("run_id") or ""
                gk: tuple[Any, ...] = ("rid", rid) if rid else ("sess_ts", rec["session"], rec["started_epoch"], rec["updated_epoch"])
                prev_g = deduped_global.get(gk)
                if prev_g is None or rec["updated_epoch"] >= prev_g["updated_epoch"]:
                    deduped_global[gk] = rec

        out: list[dict[str, Any]] = []
        for rec in deduped_global.values():
            cur = current_states.get(rec["session"])
            if cur is not None:
                c_rid = cur.get("run_id") or ""
                r_rid = rec.get("run_id") or ""
                if c_rid and r_rid and c_rid == r_rid:
                    continue
                if not (c_rid and r_rid):
                    c_st = int(cur.get("started_epoch") or 0)
                    r_st = int(rec.get("started_epoch") or 0)
                    if c_st > 0 and r_st > 0 and abs(c_st - r_st) <= 3:
                        continue
            out.append(rec)

        out.sort(
            key=lambda r: max(int(r.get("finished_epoch") or 0), int(r.get("updated_epoch") or 0), int(r.get("started_epoch") or 0)),
            reverse=True,
        )
        return out

    @classmethod
    def _parse_log_start_epoch(cls, head: str, mtime: int, birthtime: int = 0) -> int:
        m_full = cls._LOG_FULL_TS_RE.search(head)
        m_hms = cls._LOG_HMS_RE.search(head)

        full_cand: int | None = None
        if m_full:
            d_part, t_part, tz_part = m_full.group(1), m_full.group(2), m_full.group(3)
            try:
                if tz_part:
                    dt_str = f"{d_part}T{t_part}{tz_part}"
                    dt = datetime.fromisoformat(dt_str.replace("Z", "+00:00") if dt_str.endswith("Z") else dt_str)
                    full_cand = int(dt.timestamp())
                else:
                    dt_loc = datetime.strptime(f"{d_part} {t_part}", "%Y-%m-%d %H:%M:%S")
                    ep_loc = int(dt_loc.timestamp())
                    ep_utc = int(dt_loc.replace(tzinfo=timezone.utc).timestamp())
                    if 0 < birthtime <= mtime + 60:
                        full_cand = ep_utc if abs(ep_utc - birthtime) < abs(ep_loc - birthtime) else ep_loc
                    elif mtime > 0 and ep_loc < mtime - 3600 and abs(ep_utc - mtime) < abs(ep_loc - mtime):
                        full_cand = ep_utc
                    else:
                        full_cand = ep_loc
            except Exception:
                full_cand = None

        hms_cand: int | None = None
        if m_hms:
            try:
                hh, mm, ss = int(m_hms.group(1)), int(m_hms.group(2)), int(m_hms.group(3))
                base_ep = birthtime if (0 < birthtime <= mtime + 60) else mtime
                if base_ep > 0:
                    base_dt = datetime.fromtimestamp(base_ep)
                    cand = int(base_dt.replace(hour=hh, minute=mm, second=ss, microsecond=0).timestamp())
                    if cand > mtime + 120:
                        cand -= 86400
                    hms_cand = cand
            except Exception:
                hms_cand = None

        chosen: int | None = None
        if full_cand is not None and hms_cand is not None:
            chosen = hms_cand if m_hms.start() <= m_full.start() else full_cand
        elif hms_cand is not None:
            chosen = hms_cand
        elif full_cand is not None:
            chosen = full_cand

        if chosen is not None:
            return min(chosen, mtime) if mtime > 0 else chosen
        if 0 < birthtime <= mtime:
            return int(birthtime)
        return mtime

    def _scan_presence_lock_cids(self) -> set[str]:
        active: set[str] = set()
        pdir = os.path.join(self.cli_dir, "presence")
        if fcntl is None or not os.path.isdir(pdir):
            return active
        for lock_path in self._list_dir_entries_cached(pdir, suffix=".lock"):
            name = os.path.basename(lock_path)
            try:
                lst = os.lstat(lock_path)
            except OSError:
                continue
            if not stat.S_ISREG(lst.st_mode):
                continue
            fd = -1
            try:
                fd = os.open(lock_path, os.O_RDONLY)
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                fcntl.flock(fd, fcntl.LOCK_UN)
            except BlockingIOError:
                active.add(name[:-5])
            except OSError:
                pass
            finally:
                if fd >= 0:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
        return active

    def _scan_task_log_heartbeats(self, now_sec: int) -> dict[str, dict[str, Any]]:
        """Read tails of recent AGY background task logs (`<8h`) for live Colab GPU heartbeats & thread ownership."""
        by_session, _ = self._scan_task_logs(now_sec)
        return by_session

    def _scan_task_logs(
        self,
        now_sec: int,
        active_cids: set[str] | None = None,
    ) -> tuple[dict[str, dict[str, Any]], dict[str, list[dict[str, Any]]]]:
        """Scan AGY background task logs (`*.log`) with dir-mtime + `(mtime_ns, size)` caching for both live heartbeats (`<8h`) and full historical session attribution."""
        by_session: dict[str, dict[str, Any]] = {}
        events_by_session: dict[str, list[dict[str, Any]]] = {}
        brain_root = os.path.join(self.cli_dir, "brain")
        if not os.path.isdir(brain_root):
            return by_session, events_by_session

        eff_active = active_cids if active_cids is not None else self._scan_presence_lock_cids()
        recent_cutoff_sec = 43200  # 12h (> 8h heartbeat window) keeps stale historical dirs out of stat loops
        logs_scanned = 0
        task_dirs_seen = 0

        for bdir_path in self._list_dir_entries_cached(brain_root, dirs_only=True):
            if task_dirs_seen >= _MAX_BRAIN_DIRS:
                break
            cid_name = os.path.basename(bdir_path)
            tasks_dir = os.path.join(bdir_path, ".system_generated", "tasks")
            try:
                dir_st = os.stat(tasks_dir)
            except OSError:
                continue
            if not stat.S_ISDIR(dir_st.st_mode):
                continue
            task_dirs_seen += 1

            with self._lock:
                cached_dir = lru_get(self._taskdir_cache, tasks_dir, None)

            if (
                cached_dir is not None
                and cached_dir[0] == dir_st.st_mtime_ns
                and cached_dir[1] == dir_st.st_size
                and cached_dir[2] == dir_st.st_ino
                and cid_name not in eff_active
                and (now_sec - cached_dir[3]) > recent_cutoff_sec
            ):
                for sname, ev_obj in cached_dir[4]:
                    events_by_session.setdefault(sname, []).append(ev_obj)
                continue

            dir_events: list[tuple[str, dict[str, Any]]] = []
            max_file_mtime = 0
            log_paths = self._list_dir_entries_cached(tasks_dir, suffix=".log")

            for path in log_paths:
                if logs_scanned >= _MAX_TASK_LOGS_SCAN:
                    break
                try:
                    st = os.lstat(path)
                except OSError:
                    continue
                if not stat.S_ISREG(st.st_mode):
                    continue
                logs_scanned += 1

                mtime_ep = int(st.st_mtime)
                if mtime_ep > max_file_mtime:
                    max_file_mtime = mtime_ep
                birthtime = int(getattr(st, "st_birthtime", 0) or 0)
                with self._lock:
                    cached = lru_get(self._tasklog_cache, path, None)
                if cached and cached[0] == st.st_mtime_ns and cached[1] == st.st_size and cached[2] == st.st_ino:
                    info = cached[3]
                else:
                    info = self._parse_single_task_log(path, st.st_size, mtime_ep, birthtime)
                    with self._lock:
                        lru_set(
                            self._tasklog_cache,
                            path,
                            (st.st_mtime_ns, st.st_size, int(st.st_ino), info),
                            _MAX_TASK_LOGS_SCAN,
                        )

                if not info or info.get("is_readonly_probe"):
                    continue

                if info.get("is_ownership_signal"):
                    sessions = info.get("sessions") or []
                    if info.get("is_runner") or len(sessions) <= 1:
                        for sname in sessions:
                            ev_obj = {
                                "session": sname,
                                "cid": info["cid"],
                                "start": info["start"],
                                "end": info["mtime"],
                                "is_runner": bool(info.get("is_runner")),
                                "created_session": bool(info.get("created_session")),
                                "is_sync_only": bool(info.get("is_sync_only")),
                            }
                            dir_events.append((sname, ev_obj))
                            events_by_session.setdefault(sname, []).append(ev_obj)

                if now_sec - mtime_ep > 28800:
                    continue

                sname = info.get("session") or ""
                if sname:
                    prev = by_session.get(sname)
                    if prev is None:
                        by_session[sname] = info
                    else:
                        # Within 120s, avoid overwriting an active heartbeat/stage log with a telemetry-less log (e.g. `colab status -s`)
                        prev_has = prev.get("gpu_util_pct") is not None or bool(prev.get("stage"))
                        cur_has = info.get("gpu_util_pct") is not None or bool(info.get("stage"))
                        if abs(info["mtime"] - prev["mtime"]) <= 120:
                            if (
                                1 if cur_has else 0,
                                1 if info.get("is_runner") else 0,
                                info["mtime"],
                            ) >= (
                                1 if prev_has else 0,
                                1 if prev.get("is_runner") else 0,
                                prev["mtime"],
                            ):
                                by_session[sname] = info
                        elif info["mtime"] >= prev["mtime"]:
                            by_session[sname] = info
                if info.get("bundle_hint"):
                    key = f"__hint__:{info['bundle_hint']}"
                    prev_h = by_session.get(key)
                    if prev_h is None or info["mtime"] >= prev_h["mtime"]:
                        by_session[key] = info

            with self._lock:
                lru_set(
                    self._taskdir_cache,
                    tasks_dir,
                    (dir_st.st_mtime_ns, dir_st.st_size, int(dir_st.st_ino), max_file_mtime, dir_events),
                    _MAX_BRAIN_DIRS,
                )

        return by_session, events_by_session

    @classmethod
    def _extract_colab_run_log_hints(
        cls,
        text_lines: list[str],
        target_run_id: str = "",
    ) -> dict[str, Any]:
        """Extract latest colab-run sub-phase hints, progress line & redacted tail from chronological log lines."""
        slice_lines = list(text_lines)
        saw_any_run_id_hdr = False
        if target_run_id:
            saw_any_run_id_hdr = any(cls._CR_HDR_RUN_ID_RE.search(ln) for ln in text_lines if cls._CR_HDR_RE.match(ln.strip()))
            if saw_any_run_id_hdr:
                match_start: int | None = None
                match_end: int | None = None
                for idx, raw_ln in enumerate(text_lines):
                    st = raw_ln.strip()
                    if cls._CR_HDR_RE.match(st):
                        m_rid = cls._CR_HDR_RUN_ID_RE.search(st)
                        if m_rid and m_rid.group(1) == target_run_id:
                            match_start = idx
                            match_end = None
                        elif match_start is not None and match_end is None:
                            match_end = idx
                if match_start is None:
                    return {
                        "grab_round": 0,
                        "grab_candidate": "",
                        "grab_proxy": "",
                        "grab_fails": [],
                        "bootstrap_step": "",
                        "upload_idx": 0,
                        "upload_total": 0,
                        "upload_file": "",
                        "teardown_step": "",
                        "done_meta": None,
                        "last_cr_stage": "",
                        "backoff_sleep": False,
                        "rclone_push_error": "",
                        "latest_progress_line": "",
                        "training_progress": {},
                        "log_tail": [],
                    }
                slice_lines = text_lines[match_start:match_end]
        else:
            last_hdr_idx = -1
            for idx, raw_ln in enumerate(text_lines):
                st = raw_ln.strip()
                if "=== colab-run " in st or cls._CR_HDR_RE.match(st):
                    last_hdr_idx = idx
            if last_hdr_idx >= 0:
                slice_lines = text_lines[last_hdr_idx:]

        grab_round = 0
        grab_candidate = ""
        grab_proxy = ""
        grab_fails: dict[str, str] = {}
        bootstrap_step = ""
        upload_idx = 0
        upload_total = 0
        upload_file = ""
        teardown_step = ""
        done_meta: dict[str, Any] | None = None
        last_cr_stage = ""
        backoff_sleep = False
        rclone_push_error = ""

        for raw_ln in slice_lines:
            ln = raw_ln.strip()
            if not ln:
                continue
            if "=== colab-run " in ln or "Reusing active warm session" in ln:
                bootstrap_step = ""
                teardown_step = ""
                done_meta = None
                grab_fails = {}
                backoff_sleep = False
                if "Reusing active warm session" in ln:
                    bootstrap_step = "reused_warm"
            m_rnd = cls._CR_ROUND_REQ_RE.search(ln)
            if m_rnd:
                rnd = int(m_rnd.group(1))
                if rnd != grab_round:
                    grab_fails = {}
                grab_round = rnd
                grab_candidate = redact_secrets(m_rnd.group(2))[:40]
                grab_proxy = "us_socks5" if (m_rnd.group(3) and "socks5" in m_rnd.group(3).lower()) else "direct"
                teardown_step = ""
                done_meta = None
                backoff_sleep = False
                continue
            m_fail = cls._CR_CAND_FAIL_RE.search(ln)
            if m_fail:
                grab_fails[redact_secrets(m_fail.group(1))[:40]] = redact_secrets(m_fail.group(2))[:48]
                continue
            if "All candidates busy; sleeping" in ln:
                backoff_sleep = True
                continue
            if "Pre-staging input via Mac rclone" in ln:
                bootstrap_step = "pre_staging"
            elif "Uploading " in ln and " -> " in ln:
                bootstrap_step = "uploading"
                m_up = cls._CR_UPLOAD_PROG_RE.search(ln)
                if m_up:
                    upload_idx = int(m_up.group(1) or 0)
                    upload_total = int(m_up.group(2) or 0)
                    upload_file = redact_secrets(m_up.group(3) or "")[:80]
            elif "Installing runtime-core packages" in ln:
                bootstrap_step = "installing_pip"
            elif "Starting blocking WebSocket runner" in ln:
                bootstrap_step = "starting_exec"

            m_st = cls._COLAB_RUN_STAGE_RE.search(ln)
            if m_st:
                try:
                    meta = json.loads(m_st.group(1))
                    if isinstance(meta, dict) and meta.get("stage"):
                        last_cr_stage = redact_secrets(str(meta["stage"]).strip())[:100]
                except Exception:
                    pass
                continue
            m_done = cls._COLAB_RUN_DONE_RE.match(ln)
            if m_done:
                try:
                    dm = json.loads(m_done.group(1))
                    if isinstance(dm, dict) and (not target_run_id or dm.get("run_id") == target_run_id
                                                 or (not dm.get("run_id") and saw_any_run_id_hdr)):
                        done_meta = dm
                except Exception:
                    pass
                continue

            if "WARNING: rclone push exited" in ln:
                rclone_push_error = redact_secrets(ln.split("WARNING:", 1)[1].strip())[:180]
            if "Stopping Colab VM (" in ln:
                teardown_step = "stopping_vm"
            elif "Verified [" in ln and "released" in ln:
                teardown_step = "released"
            elif "[EARLY-FAIL HOLD]" in ln:
                teardown_step = "early_fail_hold"
            elif "WARNING: --keep-warm requested" in ln:
                teardown_step = "keep_warm"

        # Scan backwards for real training/execution stdout progress line & curated non-HB log tail
        latest_progress_line = ""
        training_progress = {}
        tail_preview: list[str] = []
        for raw_ln in reversed(slice_lines):
            s = raw_ln.strip()
            if not s:
                continue
            is_hb = "[COLAB-RUN-HB]" in s
            is_meta_json = "[COLAB-RUN-INIT]" in s or "[COLAB-RUN-STAGE]" in s or "[COLAB-RUN-DONE]" in s
            if not training_progress and not is_hb and not is_meta_json and s.startswith("{") and '"step"' in s:
                try:
                    event = json.loads(s)
                    if isinstance(event, dict) and type(event.get("step")) is int and event["step"] >= 0:
                        training_progress = {
                            "step": event["step"],
                            "name": redact_secrets(str(event.get("tag") or event.get("name") or ""))[:96],
                        }
                except (ValueError, RecursionError):
                    pass
            if not is_hb and len(tail_preview) < 14:
                tail_preview.append(redact_secrets(s)[:220])
            if (
                not latest_progress_line
                and not is_hb
                and not is_meta_json
                and "[colab-run:" not in s
                and not cls._CR_HDR_RE.match(s)
                and "\"sync_seq\":" not in s
                and not s.startswith(("{", "}", "\""))
            ):
                latest_progress_line = redact_secrets(s)[:140]
        tail_preview.reverse()

        return {
            "grab_round": grab_round,
            "grab_candidate": grab_candidate,
            "grab_proxy": grab_proxy,
            "grab_fails": [
                {"candidate": k, "code": v} for k, v in list(grab_fails.items())[:12]
            ],
            "bootstrap_step": bootstrap_step,
            "upload_idx": upload_idx,
            "upload_total": upload_total,
            "upload_file": upload_file,
            "teardown_step": teardown_step,
            "done_meta": done_meta,
            "last_cr_stage": last_cr_stage,
            "backoff_sleep": backoff_sleep,
            "rclone_push_error": rclone_push_error,
            "latest_progress_line": latest_progress_line,
            "training_progress": training_progress,
            "log_tail": tail_preview,
        }

    def _inspect_runner_log_file(
        self,
        log_path: str,
        min_epoch: int = 0,
        run_id: str = "",
    ) -> dict[str, Any]:
        """Tail-read `colab_run_<session>.log` (16 KiB) with `(mtime_ns, size, ino, dev)` and canonical `run_id` hint caching."""
        if not log_path:
            return {}
        try:
            st = os.stat(log_path)
        except OSError:
            return {}
        if not stat.S_ISREG(st.st_mode):
            return {}
        if min_epoch > 0 and int(st.st_mtime) < min_epoch - 30:
            return {}
        file_sig = (int(st.st_mtime_ns), int(st.st_size), int(st.st_ino), int(st.st_dev))
        eff_rid = str(run_id or "")
        with self._lock:
            cached = lru_get(self._run_log_cache, log_path, None)
        if cached is not None and cached[0] == file_sig:
            tail_lines = cached[1]
            saw_hdr = cached[2]
            hdr_rids = cached[3]
        else:
            try:
                with open(log_path, "rb") as f:
                    if st.st_size > 16384:
                        f.seek(st.st_size - 16384)
                    tail = f.read().decode("utf-8", errors="replace")
                tail_lines = tail.splitlines()
            except OSError:
                tail_lines = []
            found_rids: set[str] = set()
            for raw_ln in tail_lines:
                st_ln = raw_ln.strip()
                if self._CR_HDR_RE.match(st_ln):
                    m_rid = self._CR_HDR_RUN_ID_RE.search(st_ln)
                    if m_rid:
                        found_rids.add(m_rid.group(1))
            saw_hdr = bool(found_rids)
            hdr_rids = frozenset(found_rids)
            with self._lock:
                lru_set(
                    self._run_log_cache,
                    log_path,
                    (file_sig, tail_lines, saw_hdr, hdr_rids),
                    _MAX_RUN_LOG_CACHE,
                )

        if not tail_lines:
            return {}

        if not eff_rid:
            canon_rid = ("empty", "")
        elif not saw_hdr:
            canon_rid = ("all_nonempty", "")
        elif eff_rid in hdr_rids:
            canon_rid = ("matched", eff_rid)
        else:
            canon_rid = ("unmatched", "")

        hint_key = (log_path, file_sig, canon_rid)
        with self._lock:
            cached_hints = lru_get(self._run_log_hints_cache, hint_key, None)

        if cached_hints is not None:
            out_copy = dict(cached_hints)
            if isinstance(out_copy.get("training_progress"), dict):
                out_copy["training_progress"] = dict(out_copy["training_progress"])
            if isinstance(out_copy.get("last_cr_stage"), dict):
                out_copy["last_cr_stage"] = dict(out_copy["last_cr_stage"])
            if isinstance(out_copy.get("log_tail"), list):
                out_copy["log_tail"] = list(out_copy["log_tail"])
            out_copy["mtime"] = int(st.st_mtime)
            return out_copy

        hints = self._extract_colab_run_log_hints(tail_lines, target_run_id=eff_rid)
        stored_hints = dict(hints)
        with self._lock:
            lru_set(self._run_log_hints_cache, hint_key, stored_hints, _MAX_RUN_LOG_CACHE)
        out_fresh = dict(hints)
        out_fresh["mtime"] = int(st.st_mtime)
        return out_fresh

    def _parse_single_task_log(
        self, path: str, size: int, mtime: int, birthtime: int = 0
    ) -> dict[str, Any] | None:
        try:
            with open(path, "rb") as f:
                head = f.read(4096).decode("utf-8", errors="replace")
                if size > 4096:
                    f.seek(size - 4096)
                else:
                    f.seek(0)
                tail = f.read().decode("utf-8", errors="replace")
        except OSError:
            return None

        combined = head + "\n" + tail
        if not any(
            k in combined
            for k in (
                "colab",
                "COLAB-RUN-",
                "GPU=",
                "[heartbeat",
                "nvidia-smi",
                "Creating session",
                "active warm session",
                "GPU-Grab",
                "[CCS-",
            )
        ):
            return None

        is_readonly_probe = any(
            marker in combined
            for marker in (
                "=== Colab Account Live Usage ===",
                "=== A. Custom --config paths",
                "Total parallel probe",
                "agy_dashboard",
                "=== GPU-Status ===",
            )
        )

        m_cid = self._BRAIN_CID_RE.search(path)
        cid = m_cid.group(1) if m_cid else ""

        sessions: list[str] = []

        def _add_sess(cand: str) -> None:
            c = (cand or "").strip()
            if c and not c.startswith("-") and c not in sessions:
                sessions.append(c)

        for m in self._COLAB_RUN_LOG_SESS_RE.finditer(combined):
            _add_sess(m.group(1))
        for m in self._CREATING_SESS_RE.finditer(combined):
            _add_sess(m.group(1))
        for m in self._COLAB_RUN_META_RE.finditer(combined):
            try:
                meta = json.loads(m.group(1))
                if isinstance(meta, dict) and meta.get("session"):
                    _add_sess(str(meta["session"]))
            except Exception:
                pass
        for m in self._SESS_FLAG_RE.finditer(combined):
            _add_sess(m.group(1))
        for m in self._SYNC_SESS_RE.finditer(combined):
            _add_sess(m.group(1))

        sess = sessions[0] if sessions else ""

        created_session = bool(
            "Creating session " in combined
            or "Reusing active warm session " in combined
            or "[COLAB-RUN-INIT]" in combined
            or "colab new" in combined
        )
        is_parallel_worker = bool(
            not created_session
            and ("] Parallel run: " in combined or "] Parallel VM pid: " in combined)
        )
        is_runner = bool(
            not is_parallel_worker
            and (
                any(
                    k in combined
                    for k in (
                        "[colab-run:",
                        "[COLAB-RUN-",
                        "Creating session ",
                        "Reusing active warm session ",
                        "Refreshing code bundle",
                        "Mounting Google Drive",
                        "[GPU-Grab]",
                        "[CCS-COLAB]",
                        "[CCS +",
                        "[heartbeat +",
                        "GPU=",
                        "colab-run ",
                    )
                )
                or self._EXEC_CMD_RE.search(combined)
            )
        )
        is_sync_only = bool(
            not is_runner
            and not is_parallel_worker
            and ("[sync]" in combined or "sync_colab" in combined)
        )
        is_ownership_signal = bool(
            not is_readonly_probe
            and not is_parallel_worker
            and (is_runner or created_session or is_sync_only)
        )
        start_ep = self._parse_log_start_epoch(head, mtime, birthtime)

        gpu_name = None
        gpu_util = None
        vram_used = None
        vram_total = None
        stage = ""

        tail_lines = tail.splitlines()
        for idx in range(len(tail_lines) - 1, -1, -1):
            s = tail_lines[idx].strip()
            if not s:
                continue
            m_cr_hb = self._COLAB_RUN_HB_RE.search(s)
            if m_cr_hb:
                try:
                    hb = json.loads(m_cr_hb.group(1))
                except Exception:
                    hb = {}
                if isinstance(hb, dict):
                    ginfo = self._parse_colab_run_gpu(str(hb.get("gpu") or ""))
                    if ginfo:
                        gpu_name = ginfo["gpu_name"]
                        gpu_util = ginfo["gpu_util_pct"]
                        vram_used = ginfo["vram_used_mib"]
                        vram_total = ginfo["vram_total_mib"]
                    # Prefer recent non-heartbeat training line above if present, else `stage (sync #N)`
                    progress_line = ""
                    for back in range(idx - 1, max(-1, idx - 20), -1):
                        prev_ln = tail_lines[back].strip()
                        if (
                            prev_ln
                            and "[COLAB-RUN-" not in prev_ln
                            and "[colab-run:" not in prev_ln
                            and "\"sync_seq\":" not in prev_ln
                            and not prev_ln.startswith(("{", "}", "\""))
                        ):
                            progress_line = redact_secrets(prev_ln)[:2048]
                            break
                    hb_stage = str(hb.get("stage") or "running").strip()
                    sync_seq = int(hb.get("sync_seq") or 0)
                    stage = progress_line or (
                        f"colab-run: {hb_stage}" + (f" (sync #{sync_seq})" if sync_seq > 0 else "")
                    )
                    break
            m_gpu = self._HB_GPU_RE.search(s)
            if m_gpu:
                gpu_util = float(m_gpu.group(1))
                vram_used = float(m_gpu.group(2))
                vram_total = float(m_gpu.group(3))
                stage = redact_secrets(m_gpu.group(4).strip())[:2048]
                break
            m_st = self._HB_STAGE_RE.search(s)
            if m_st:
                stage = redact_secrets(m_st.group(1).strip())[:2048]
                if m_st.group(2) is not None:
                    vram_used = float(m_st.group(2))
                break

        bundle_hint = "all_in_one" if "colab_all_in_one" in combined else ""
        lifecycle_hints = self._extract_colab_run_log_hints(tail_lines)
        if not stage and lifecycle_hints.get("last_cr_stage"):
            stage = f"colab-run: {lifecycle_hints['last_cr_stage']}"
        elif not stage and lifecycle_hints.get("bootstrap_step"):
            bmap = {
                "pre_staging": "pre-staging gdrive inputs",
                "uploading": "uploading workspace bundle",
                "installing_pip": "installing packages & restarting kernel",
                "starting_exec": "starting remote runner",
                "reused_warm": "reusing warm session",
            }
            if lifecycle_hints["bootstrap_step"] in bmap:
                stage = f"colab-run: {bmap[lifecycle_hints['bootstrap_step']]}"

        if not sess and not stage:
            return None

        return {
            "session": sess,
            "sessions": sessions,
            "cid": cid,
            "start": start_ep,
            "mtime": mtime,
            "is_readonly_probe": is_readonly_probe,
            "is_runner": is_runner,
            "created_session": created_session,
            "is_sync_only": is_sync_only,
            "is_ownership_signal": is_ownership_signal,
            "gpu_name": gpu_name,
            "gpu_util_pct": gpu_util,
            "vram_used_mib": vram_used,
            "vram_total_mib": vram_total,
            "stage": stage,
            "bundle_hint": bundle_hint,
            "lifecycle_hints": lifecycle_hints,
        }

    @staticmethod
    def _make_stage(
        key: str,
        step: int,
        label: str,
        status: str,
        summary: str,
        detail: str = "",
        meta: dict[str, Any] | None = None,
        duration_sec: int | None = None,
        started_epoch: int | None = None,
        ended_epoch: int | None = None,
    ) -> dict[str, Any]:
        return {
            "key": key,
            "step": step,
            "label": label,
            "status": status,
            "summary": redact_secrets(summary)[:120],
            "detail": redact_secrets(detail)[:260] if detail else "",
            "meta": meta or {},
            "duration_sec": duration_sec,
            "started_epoch": started_epoch,
            "ended_epoch": ended_epoch,
        }

    @classmethod
    def _build_colab_run_job(
        cls,
        cr_rec: dict[str, Any],
        vm: dict[str, Any] | None,
        runner_list: list[dict[str, Any]],
        ka_list: list[dict[str, Any]],
        upload_list: list[dict[str, Any]],
        reaper_list: list[dict[str, Any]],
        all_pids: set[int],
        us_tunnel_online: bool,
        hb: dict[str, Any] | None,
        runner_hints: dict[str, Any],
        cloud_available: bool,
        now_sec: int,
        thread_tuple: tuple[str, str, str],
        est_ccu_per_hr: float,
        est_ccu_burned: float,
        in_session_store: bool | None = None,
    ) -> dict[str, Any]:
        sname = cr_rec["session"]
        run_id = str(cr_rec.get("run_id") or "")
        attempt = int(cr_rec.get("attempt") or 1)
        is_archived = bool(cr_rec.get("is_archived_attempt", False))
        cr_phase = (cr_rec.get("phase") or "UNKNOWN").upper()
        cr_substep = str(cr_rec.get("substep") or "").strip().lower()
        vm_present = vm is not None
        cr_pid = int(cr_rec.get("pid") or 0)
        upd_ep = int(cr_rec.get("updated_epoch") or 0)
        started_ep = int(cr_rec.get("started_epoch") or 0)
        finished_ep = int(cr_rec.get("finished_epoch") or 0)
        upd_age = max(0, now_sec - upd_ep) if upd_ep > 0 else 999999
        in_progress_phase = cr_phase in ("INITIALIZING", "GRABBING_GPU", "BOOTSTRAPPING", "RUNNING")

        hb_hints = (hb or {}).get("lifecycle_hints") or {}
        eff_hints: dict[str, Any] = {}
        if in_progress_phase and not is_archived:
            if hb_hints:
                eff_hints.update(hb_hints)
                if run_id and (hb_hints.get("done_meta") or {}).get("run_id") != run_id:
                    eff_hints.pop("done_meta", None)
                    eff_hints.pop("teardown_step", None)
        if runner_hints and ((in_progress_phase and not is_archived) or cr_phase == "PROCESS_LOST" or bool(run_id)):
            for hk, hv in runner_hints.items():
                if hv:
                    eff_hints[hk] = hv

        explicit_lost = cr_phase == "PROCESS_LOST"
        any_host_proc = bool(runner_list or ka_list or upload_list or reaper_list)
        process_lost = bool(
            explicit_lost
            or (
                in_progress_phase
                and not vm_present
                and (
                    is_archived
                    or (
                        not any_host_proc
                        and (
                            (all_pids and cr_pid > 0 and cr_pid not in all_pids and upd_age > 30)
                            or (upd_age > 180 and cr_phase != "GRABBING_GPU")
                            or (upd_age > 600 and cr_phase == "GRABBING_GPU")
                        )
                    )
                )
            )
        )

        grab_round = max(int(cr_rec.get("grab_round") or 0), int(eff_hints.get("grab_round") or 0))
        grab_results = list(cr_rec.get("last_grab_results") or [])
        if not grab_results and eff_hints.get("grab_fails"):
            grab_results = [
                {"candidate": x["candidate"], "code": x["code"], "elapsed_sec": 0.0}
                for x in eff_hints["grab_fails"][:24]
            ]
        ladder = list(cr_rec.get("gpu_ladder") or [])
        gpu_tier = cr_rec.get("gpu_tier") or (" -> ".join(ladder) if ladder else "")
        grab_candidate = str(
            cr_rec.get("grab_candidate")
            or eff_hints.get("grab_candidate")
            or (ladder[0] if ladder else "")
        )
        if eff_hints.get("grab_proxy") == "us_socks5":
            us_proxy_active = True
        elif cr_rec.get("us_proxy_active") is not None:
            us_proxy_active = bool(cr_rec["us_proxy_active"])
        else:
            us_proxy_active = bool(us_tunnel_online)

        acc = ((vm or {}).get("accelerator") or cr_rec.get("allocated_accelerator") or "").upper()
        if vm and vm.get("shape"):
            shape = vm["shape"]
        elif cr_rec.get("allocated_shape") == "HIGH_RAM":
            shape = "High-RAM"
        elif acc:
            shape = "Standard"
        else:
            shape = ""
        sku_label = f"{acc} ({shape})" if (acc and shape == "High-RAM") else (acc or cr_rec.get("allocated_gpu") or gpu_tier or "待分配")
        reused_warm = bool(cr_rec.get("reused_warm_session"))
        has_vm = bool(vm_present or cr_rec.get("allocated_gpu") or cr_rec.get("endpoint") or cr_rec.get("session_line"))

        reaper_rem: int | None = None
        if reaper_list:
            for rproc in reaper_list:
                if rproc.get("remaining_sec") is not None:
                    reaper_rem = int(rproc["remaining_sec"])
                    break

        bootstrap_step = str(eff_hints.get("bootstrap_step") or "")
        teardown_step = str(eff_hints.get("teardown_step") or "")
        done_meta = eff_hints.get("done_meta") if isinstance(eff_hints.get("done_meta"), dict) else None

        up_idx = int(cr_rec.get("bootstrap_upload_idx") or eff_hints.get("upload_idx") or 0)
        up_tot = int(cr_rec.get("bootstrap_upload_total") or eff_hints.get("upload_total") or 0)
        up_file = str(cr_rec.get("bootstrap_upload_file") or eff_hints.get("upload_file") or "")

        eff_substep = cr_substep
        if not eff_substep and in_progress_phase and not is_archived:
            if cr_phase == "INITIALIZING":
                eff_substep = (
                    "pre_staging_gdrive_in" if bootstrap_step == "pre_staging"
                    else ("checking_warm_session" if bootstrap_step == "reused_warm" else "initializing")
                )
            elif cr_phase == "GRABBING_GPU":
                eff_substep = "backoff_sleep" if eff_hints.get("backoff_sleep") else "requesting_gpu"
            elif cr_phase == "BOOTSTRAPPING":
                eff_substep = {
                    "uploading": "uploading_bundles",
                    "installing_pip": "pip_installing_restart",
                    "starting_exec": "starting_exec",
                    "reused_warm": "reused_warm",
                }.get(bootstrap_step, "bootstrapping")
            elif cr_phase == "RUNNING":
                if teardown_step == "stopping_vm":
                    eff_substep = "releasing_vm"
                elif teardown_step == "early_fail_hold":
                    eff_substep = "spawning_warm_hold"
                elif eff_hints.get("last_cr_stage") == "pip_install":
                    eff_substep = "vm_pip_install"
                else:
                    eff_substep = "executing"

        has_manifest = bool(cr_rec.get("has_vm_manifest"))
        eff_exit = cr_rec.get("exit_code")
        if eff_exit is None and done_meta and isinstance(done_meta.get("exit_code"), int):
            eff_exit = int(done_meta["exit_code"])

        vm_sync_seq = int(cr_rec.get("vm_sync_seq") or 0)
        host_pulled_seq = int(cr_rec.get("host_pulled_seq") or 0)
        gdrive_synced_seq = int(cr_rec.get("gdrive_synced_seq") or 0)
        synced_files = int(cr_rec.get("synced_files") or 0)
        synced_bytes = int(cr_rec.get("synced_bytes") or 0)
        bytes_lbl = format_bytes_compact(synced_bytes) if synced_bytes > 0 else ""
        gdrive_synced = cr_rec.get("gdrive_synced")
        rclone_pulled = cr_rec.get("rclone_pulled")
        rclone_push_error = str(
            cr_rec.get("rclone_push_error")
            or runner_hints.get("rclone_push_error")
            or ""
        )
        sync_mode = cr_rec.get("sync_mode") or ""
        gdrive_path = cr_rec.get("gdrive_path") or ""
        last_gdrive_sync_local = cr_rec.get("last_gdrive_sync_local") or ""
        expected_files = list(cr_rec.get("expected_files") or [])
        missing_files = list(cr_rec.get("missing_expected_files") or [])
        sync_errors = int(cr_rec.get("sync_errors") or 0)
        last_error = cr_rec.get("last_error") or ""
        vm_released = bool(cr_rec.get("vm_released"))

        elapsed_sec = int((vm or {}).get("uptime_sec") or 0)
        if elapsed_sec <= 0:
            elapsed_sec = int(cr_rec.get("elapsed_sec") or cr_rec.get("manifest_elapsed_sec") or 0)
        if elapsed_sec <= 0 and started_ep > 0:
            ref_end = finished_ep or (now_sec if (in_progress_phase and not process_lost) else upd_ep)
            if ref_end >= started_ep:
                elapsed_sec = ref_end - started_ep
        dur_lbl = format_dur_compact(elapsed_sec) if elapsed_sec > 0 else ""

        ladder_str = " -> ".join(ladder) if ladder else gpu_tier
        fail_preview = ""
        if grab_results:
            fail_preview = ", ".join(
                f"{g['candidate']}:{g['code']}" for g in grab_results[:3] if g.get("candidate") or g.get("code")
            )
        req_detail_parts = []
        if ladder_str:
            req_detail_parts.append(f"梯度: {ladder_str}")
        if us_proxy_active:
            req_detail_parts.append("US SOCKS5(10808)")
        if fail_preview:
            req_detail_parts.append(f"近期响应: {fail_preview}")
        req_detail = " · ".join(req_detail_parts)

        req_done_summary = (
            "复用活跃暖 VM (0s)"
            if reused_warm
            else (
                f"第 {grab_round} 轮命中 {acc or sku_label}"
                if grab_round > 0
                else f"已拿到 {acc or sku_label}"
            )
        )
        boot_done_summary = (
            f"暖复用启动 {sku_label}"
            if reused_warm
            else f"已部署 {sku_label} 并启动 exec"
        )
        mid_has_data = bool(vm_sync_seq > 0 or host_pulled_seq > 0 or synced_files > 0)
        mid_done_summary = (
            f"快照 #{max(vm_sync_seq, host_pulled_seq)} · {synced_files}文件"
            + (f" ({bytes_lbl})" if bytes_lbl else "")
            if mid_has_data
            else ("仅终态同步" if gdrive_synced is True else "无中途快照")
        )
        mid_detail_parts = []
        if sync_mode:
            mid_detail_parts.append(f"模式: {sync_mode}")
        if gdrive_path:
            mid_detail_parts.append(f"Drive: {gdrive_path}")
        if last_gdrive_sync_local:
            mid_detail_parts.append(f"最近推送: {last_gdrive_sync_local}")
        mid_detail = " · ".join(mid_detail_parts)

        sync_issue = bool(
            sync_errors > 0
            or missing_files
            or bool(rclone_push_error)
            or (gdrive_synced is False)
            or (host_pulled_seq > gdrive_synced_seq and cr_phase not in ("INITIALIZING", "GRABBING_GPU", "BOOTSTRAPPING", "RUNNING"))
        )

        def _final_sync_done_or_warn() -> dict[str, Any]:
            if (
                sync_errors > 0
                or missing_files
                or rclone_push_error
                or gdrive_synced is False
                or (
                    cr_phase not in ("INITIALIZING", "GRABBING_GPU", "BOOTSTRAPPING", "RUNNING")
                    and host_pulled_seq > gdrive_synced_seq
                )
            ):
                reasons = []
                if missing_files:
                    reasons.append(f"缺 {len(missing_files)} 预期文件")
                if rclone_push_error:
                    reasons.append("Drive rclone 推送报错")
                if sync_errors > 0:
                    reasons.append(f"sync_errors={sync_errors}")
                if gdrive_synced is False and not rclone_push_error:
                    reasons.append("Drive rclone 未完成")
                elif host_pulled_seq > gdrive_synced_seq:
                    reasons.append(f"Mac #{host_pulled_seq} 未完全推入 Drive #{gdrive_synced_seq}")
                det = mid_detail
                if rclone_push_error:
                    det = (det + " · " if det else "") + f"错误: {rclone_push_error}"
                return cls._make_stage(
                    "final_sync",
                    5,
                    "最终同步",
                    "warn",
                    " / ".join(reasons) or "终态同步告警",
                    det,
                    {
                        "missing_expected_files": missing_files[:5],
                        "sync_errors": sync_errors,
                        "rclone_push_error": rclone_push_error,
                    },
                )
            if (
                gdrive_synced is True
                or rclone_pulled is True
                or (gdrive_synced_seq > 0 and gdrive_synced_seq >= host_pulled_seq)
            ):
                seq_part = f"#{gdrive_synced_seq} " if gdrive_synced_seq > 0 else ""
                cnt_part = f"· {synced_files}文件" if synced_files > 0 else "完成"
                sz_part = f" ({bytes_lbl})" if bytes_lbl else ""
                return cls._make_stage(
                    "final_sync",
                    5,
                    "最终同步",
                    "done",
                    f"Drive {seq_part}{cnt_part}{sz_part}",
                    mid_detail,
                )
            return cls._make_stage("final_sync", 5, "最终同步", "skipped", "无终态同步产物", mid_detail)

        stages: list[dict[str, Any]] = []
        is_live = False
        effective_phase = cr_phase
        overall_state = "unknown"
        overall_label = cr_phase
        current_step = 1
        keep_warm_unreleased = False

        ts_map = dict(cr_rec.get("stage_timestamps") or {})
        lost_stage = "run"
        if cr_phase in ("INITIALIZING", "GRABBING_GPU"):
            lost_stage = "req"
        elif cr_phase == "BOOTSTRAPPING":
            lost_stage = "boot"
        elif explicit_lost:
            if (
                ts_map.get("running")
                or vm_sync_seq > 0
                or host_pulled_seq > 0
                or has_manifest
            ):
                lost_stage = "run"
            elif ts_map.get("allocated") or ts_map.get("bootstrapping") or has_vm:
                lost_stage = "boot"
            else:
                lost_stage = "req"

        if process_lost:
            effective_phase = "PROCESS_LOST"
            overall_state = "lost"
            overall_label = (
                "已由后续尝试接管"
                if is_archived
                else ("进程丢失 (Runner 已退出)" if explicit_lost else "进程丢失 (状态陈旧)")
            )
            if lost_stage == "req":
                current_step = 1
                stages = [
                    cls._make_stage("request_gpu", 1, "申请 GPU", "failed", f"R{grab_round or 1} 本地进程已退出", req_detail),
                    cls._make_stage("allocate_start", 2, "获取 & 启动", "skipped", "未拿到 VM"),
                    cls._make_stage("mid_sync", 3, "中途同步", "skipped", "未运行"),
                    cls._make_stage("exp_finish", 4, "实验结束", "skipped", "未运行"),
                    cls._make_stage("final_sync", 5, "最终同步", "skipped", "无同步"),
                    cls._make_stage("release_gpu", 6, "释放 GPU", "done", "0 CCU (未开卡)"),
                ]
            elif lost_stage == "boot":
                current_step = 2
                stages = [
                    cls._make_stage("request_gpu", 1, "申请 GPU", "done", req_done_summary, req_detail),
                    cls._make_stage("allocate_start", 2, "获取 & 启动", "failed", f"启动 {sku_label} 时进程丢失"),
                    cls._make_stage("mid_sync", 3, "中途同步", "skipped", "未进入同步"),
                    cls._make_stage("exp_finish", 4, "实验结束", "skipped", "启动中断"),
                    cls._make_stage("final_sync", 5, "最终同步", "skipped", "无同步"),
                    cls._make_stage("release_gpu", 6, "释放 GPU", "done", "VM 已离场"),
                ]
            else:
                current_step = 4
                stages = [
                    cls._make_stage("request_gpu", 1, "申请 GPU", "done", req_done_summary, req_detail),
                    cls._make_stage("allocate_start", 2, "获取 & 启动", "done", boot_done_summary),
                    cls._make_stage("mid_sync", 3, "中途同步", "done" if mid_has_data else "skipped", mid_done_summary, mid_detail),
                    cls._make_stage("exp_finish", 4, "实验结束", "failed", "本地 runner 失联 / 无在线 VM"),
                    _final_sync_done_or_warn(),
                    cls._make_stage("release_gpu", 6, "释放 GPU", "done", "云端无在线 VM"),
                ]

        elif cr_phase in ("INITIALIZING", "GRABBING_GPU") and not vm_present:
            is_live = True
            is_grab = bool(
                cr_phase == "GRABBING_GPU"
                or eff_substep in ("requesting_gpu", "backoff_sleep")
                or grab_round > 0
                or (eff_substep == "" and grab_candidate)
                or grab_results
            )
            effective_phase = "GRABBING_GPU" if is_grab else "INITIALIZING"
            overall_state = "grabbing"
            current_step = 1
            sub1_labels = {
                "pre_staging_gdrive_in": "Rclone 预拉取 --gdrive-in",
                "packing_workspace": "打包代码与权重 bundle",
                "checking_tunnel": "检测 US 10808 隧道",
                "checking_warm_session": "检测可复用暖会话",
                "backoff_sleep": f"第 {grab_round} 轮全忙 · 退避等待下轮",
            }
            if eff_substep in sub1_labels:
                overall_label = sub1_labels[eff_substep]
                step1_sum = sub1_labels[eff_substep]
            elif grab_round > 0:
                overall_label = f"抢卡排队 · Round {grab_round}"
                step1_sum = (
                    f"Round {grab_round} · 尝试 {grab_candidate}"
                    if grab_candidate
                    else f"Round {grab_round} · 梯度排队中"
                )
            elif eff_substep == "requesting_gpu" and grab_candidate:
                overall_label = f"请求 GPU · {grab_candidate}"
                step1_sum = f"Round 1 · 尝试 {grab_candidate}"
            elif is_grab:
                overall_label = "抢卡排队中"
                step1_sum = f"尝试 {grab_candidate}" if grab_candidate else "梯度排队中"
            else:
                overall_label = "初始化 & 准备输入"
                step1_sum = "准备输入 / 隧道 / 暖会话检测"
            if fail_preview and eff_substep not in ("pre_staging_gdrive_in", "packing_workspace"):
                step1_sum = f"{step1_sum} ({fail_preview.split(',')[0]})"
            stages = [
                cls._make_stage("request_gpu", 1, "申请 GPU", "active", step1_sum, req_detail, {"grab_round": grab_round, "substep": eff_substep}),
                cls._make_stage("allocate_start", 2, "获取 & 启动", "pending", "等待分配 GPU VM"),
                cls._make_stage("mid_sync", 3, "中途同步", "pending", "待运行 (每60s同步)"),
                cls._make_stage("exp_finish", 4, "实验结束", "pending", "待执行"),
                cls._make_stage("final_sync", 5, "最终同步", "pending", "待终态 rclone"),
                cls._make_stage("release_gpu", 6, "释放 GPU", "pending", "待释放"),
            ]

        elif cr_phase in ("ALLOCATION_FAILED", "ABORTED") and not has_vm:
            is_abort = (cr_phase == "ABORTED")
            effective_phase = cr_phase
            overall_state = "aborted" if is_abort else "failed"
            overall_label = "申请阶段中止 (0 CCU)" if is_abort else "申请 GPU 失败 (0 CCU)"
            current_step = 1
            err_msg = (
                f"第 {grab_round} 轮被中止" if (is_abort and grab_round > 0)
                else ("申请阶段被中断" if is_abort else (last_error[:45] or (f"第 {grab_round} 轮全梯度耗尽" if grab_round > 0 else "全候选 GPU 无库存")))
            )
            stages = [
                cls._make_stage("request_gpu", 1, "申请 GPU", "aborted" if is_abort else "failed", err_msg, req_detail),
                cls._make_stage("allocate_start", 2, "获取 & 启动", "skipped", "未拿到 VM"),
                cls._make_stage("mid_sync", 3, "中途同步", "skipped", "未运行"),
                cls._make_stage("exp_finish", 4, "实验结束", "skipped", "未运行"),
                cls._make_stage("final_sync", 5, "最终同步", "skipped", "无产出"),
                cls._make_stage("release_gpu", 6, "释放 GPU", "done", "0 CCU (未开卡)"),
            ]

        elif cr_phase in ("INITIALIZING", "BOOTSTRAPPING"):
            is_live = True
            effective_phase = "BOOTSTRAPPING"
            overall_state = "bootstrapping"
            overall_label = f"已获 {acc or sku_label} · 初始化实验中"
            current_step = 2
            if eff_substep == "uploading_bundles" and up_tot > 0:
                boot_sum = f"上传包 ({up_idx}/{up_tot}) {up_file}".strip()
            else:
                bmap = {
                    "pre_staging_gdrive_in": "预拉取 --gdrive-in 输入数据",
                    "packing_workspace": "打包工作区代码与权重",
                    "uploading_bundles": f"上传 {up_file}" if up_file else "上传代码包与种子数据",
                    "pip_installing_restart": "pip 安装核心依赖 & 重启内核",
                    "starting_exec": "启动远程实验 (colab exec)",
                    "reused_warm": f"暖复用 {sku_label} · 准备上传",
                }
                if eff_substep in bmap:
                    boot_sum = bmap[eff_substep]
                elif upload_list:
                    boot_sum = f"正在上传文件到 {sku_label}"
                else:
                    boot_sum = f"已分配 {sku_label} · 部署环境"
            stages = [
                cls._make_stage("request_gpu", 1, "申请 GPU", "done", req_done_summary, req_detail),
                cls._make_stage("allocate_start", 2, "获取 & 启动", "active", boot_sum, meta={"substep": eff_substep}),
                cls._make_stage("mid_sync", 3, "中途同步", "pending", "启动后周期同步"),
                cls._make_stage("exp_finish", 4, "实验结束", "pending", "待运行"),
                cls._make_stage("final_sync", 5, "最终同步", "pending", "待终态同步"),
                cls._make_stage("release_gpu", 6, "释放 GPU", "pending", "结束后自动释放"),
            ]

        elif cr_phase == "RUNNING":
            if ts_map.get("releasing") and eff_substep not in ("keep_warm_hold", "spawning_warm_hold"):
                eff_substep = "releasing_vm"
            in_teardown = bool(
                has_manifest
                or done_meta
                or ts_map.get("vm_done") or ts_map.get("final_syncing")
                or eff_substep in ("final_pulling_out", "final_rclone_push", "releasing_vm", "spawning_warm_hold", "keep_warm_hold")
                or teardown_step in ("stopping_vm", "early_fail_hold", "keep_warm")
            )
            if in_teardown:
                is_live = True
                overall_state = "teardown"
                if eff_substep in ("releasing_vm", "spawning_warm_hold", "keep_warm_hold") or teardown_step in ("stopping_vm", "early_fail_hold", "keep_warm"):
                    effective_phase = "RELEASING_GPU"
                    overall_label = "终态同步完成 · 释放 GPU 中"
                    current_step = 6
                else:
                    effective_phase = "FINAL_SYNCING"
                    overall_label = "实验结束 · 最终文件同步中"
                    current_step = 5

                if eff_exit == 0:
                    st4 = cls._make_stage("exp_finish", 4, "实验结束", "done", f"exit=0 完成{(' · ' + dur_lbl) if dur_lbl else ''}")
                elif eff_exit is not None:
                    st4 = cls._make_stage("exp_finish", 4, "实验结束", "failed", f"异常退出 exit={eff_exit}{(' · ' + dur_lbl) if dur_lbl else ''}")
                else:
                    st4 = cls._make_stage("exp_finish", 4, "实验结束", "done", "执行已结束 · 退出码未上报")

                if eff_substep in ("releasing_vm", "spawning_warm_hold") or teardown_step == "stopping_vm" or gdrive_synced is True:
                    st5 = cls._make_stage(
                        "final_sync",
                        5,
                        "最终同步",
                        "done",
                        f"Drive 已同步 #{gdrive_synced_seq}" if gdrive_synced_seq > 0 else "终态 rclone 已完成",
                        mid_detail,
                    )
                else:
                    sync_lbl = (
                        "rclone 推送至 Google Drive"
                        if eff_substep == "final_rclone_push"
                        else f"终态拉取 & rclone 推送 (#{host_pulled_seq} -> Drive)"
                    )
                    st5 = cls._make_stage("final_sync", 5, "最终同步", "active", sync_lbl, mid_detail)

                if eff_substep == "releasing_vm" or teardown_step == "stopping_vm":
                    st6 = cls._make_stage("release_gpu", 6, "释放 GPU", "active", "正在 colab stop & 核验释放")
                elif eff_substep == "spawning_warm_hold" or teardown_step == "early_fail_hold":
                    st6 = cls._make_stage("release_gpu", 6, "释放 GPU", "hold", "准备 10m 暖保留保护")
                elif eff_substep == "keep_warm_hold" or teardown_step == "keep_warm":
                    st6 = cls._make_stage("release_gpu", 6, "释放 GPU", "warn", "--keep-warm 保留 VM")
                else:
                    st6 = cls._make_stage("release_gpu", 6, "释放 GPU", "pending", "同步完成后立即释放")

                stages = [
                    cls._make_stage("request_gpu", 1, "申请 GPU", "done", req_done_summary, req_detail),
                    cls._make_stage("allocate_start", 2, "获取 & 启动", "done", boot_done_summary),
                    cls._make_stage("mid_sync", 3, "中途同步", "done" if mid_has_data else "skipped", mid_done_summary, mid_detail),
                    st4,
                    st5,
                    st6,
                ]
            else:
                is_live = True
                effective_phase = "RUNNING"
                overall_state = "running"
                overall_label = f"{acc or sku_label} 实验中 · 中途同步"
                current_step = 3
                if sync_mode == "legacy_rclone_pull":
                    st3_sum = f"旧版 rclone 拉取 · {synced_files}文件" if synced_files > 0 else "旧版 rclone 运行中"
                elif vm_sync_seq > host_pulled_seq or host_pulled_seq > gdrive_synced_seq:
                    st3_sum = f"VM #{vm_sync_seq} · Mac #{host_pulled_seq} · Drive #{gdrive_synced_seq}（同步尚未追平）"
                elif gdrive_synced_seq > 0:
                    st3_sum = f"Drive #{gdrive_synced_seq} · {synced_files}文件" + (f" ({bytes_lbl})" if bytes_lbl else "")
                else:
                    st3_sum = "等待首个 /content/out 快照"

                st4_pend_msg = (
                    "启动远程执行 (colab exec)..."
                    if eff_substep == "starting_exec"
                    else (
                        "VM 解压工作区..."
                        if eff_substep == "vm_setup_extract"
                        else ("VM pip install 依赖中..." if eff_substep == "vm_pip_install" else (f"已运行 {dur_lbl}" if dur_lbl else "实验执行中"))
                    )
                )
                stages = [
                    cls._make_stage("request_gpu", 1, "申请 GPU", "done", req_done_summary, req_detail),
                    cls._make_stage("allocate_start", 2, "获取 & 启动", "done", boot_done_summary),
                    cls._make_stage(
                        "mid_sync",
                        3,
                        "中途同步",
                        "active",
                        st3_sum,
                        mid_detail or (cr_rec.get("stage_raw") or ""),
                        {
                            "vm_sync_seq": vm_sync_seq,
                            "host_pulled_seq": host_pulled_seq,
                            "gdrive_synced_seq": gdrive_synced_seq,
                        },
                    ),
                    cls._make_stage("exp_finish", 4, "实验结束", "pending", st4_pend_msg),
                    cls._make_stage("final_sync", 5, "最终同步", "pending", "结束后最终推送 Drive"),
                    cls._make_stage("release_gpu", 6, "释放 GPU", "pending", "结束后自动 colab stop"),
                ]

        elif cr_phase == "SUCCEEDED":
            effective_phase = "SUCCEEDED"
            overall_state = "succeeded"
            overall_label = "完成 · 同步告警" if sync_issue else "成功完成 · GPU 已释放"
            current_step = 5 if sync_issue else 6
            st6_sum = "VM 已核验释放 (0 CCU)" if (vm_released or not vm_present) else "等待确认 VM 释放"
            stages = [
                cls._make_stage("request_gpu", 1, "申请 GPU", "done", req_done_summary, req_detail),
                cls._make_stage("allocate_start", 2, "获取 & 启动", "done", boot_done_summary),
                cls._make_stage("mid_sync", 3, "中途同步", "done" if mid_has_data else "skipped", mid_done_summary, mid_detail),
                cls._make_stage("exp_finish", 4, "实验结束", "done", f"exit=0 正常结束{(' · ' + dur_lbl) if dur_lbl else ''}"),
                _final_sync_done_or_warn(),
                cls._make_stage("release_gpu", 6, "释放 GPU", "done" if (vm_released or not vm_present) else "warn", st6_sum),
            ]

        elif cr_phase == "FAILED_HELD_WARM":
            is_held_active = bool(
                not is_archived
                and not vm_released
                and (
                    vm_present
                    or reaper_list
                    or (not cloud_available and upd_age <= 720 and in_session_store is not False)
                )
            )
            is_live = is_held_active
            fail_sum = f"早期失败 exit={eff_exit}" if eff_exit is not None else (last_error[:42] or "失败触发暖保留")
            if is_held_active:
                effective_phase = "FAILED_HELD_WARM"
                overall_state = "hold"
                current_step = 6
                if reaper_rem is not None:
                    overall_label = f"失败暖保留 · {format_dur_compact(reaper_rem)} 后释放"
                    st6 = cls._make_stage("release_gpu", 6, "释放 GPU", "hold", f"10m 暖保留倒计时 ({format_dur_compact(reaper_rem)})")
                elif reaper_list:
                    overall_label = "失败暖保留中 (10m 自动释放)"
                    st6 = cls._make_stage("release_gpu", 6, "释放 GPU", "hold", "10m 暖保留等待复跑/自动释放")
                else:
                    overall_label = "失败后 VM 暖保留中"
                    st6 = cls._make_stage("release_gpu", 6, "释放 GPU", "hold", "VM 仍暖保留中 (仍在扣 CCU)")
            else:
                effective_phase = "RELEASED"
                overall_state = "failed"
                overall_label = "早期失败 · VM 已离开云端"
                current_step = 6
                st6 = cls._make_stage("release_gpu", 6, "释放 GPU", "done", "暖保留已结束 / VM 已离开")
            stages = [
                cls._make_stage("request_gpu", 1, "申请 GPU", "done", req_done_summary, req_detail),
                cls._make_stage("allocate_start", 2, "获取 & 启动", "done", boot_done_summary),
                cls._make_stage("mid_sync", 3, "中途同步", "done" if mid_has_data else "skipped", mid_done_summary, mid_detail),
                cls._make_stage("exp_finish", 4, "实验结束", "failed", fail_sum, last_error),
                _final_sync_done_or_warn(),
                st6,
            ]

        elif cr_phase == "SUCCEEDED_HELD_WARM":
            still_held = bool(
                not is_archived
                and not vm_released
                and (vm_present or (not cloud_available and in_session_store is not False))
            )
            is_live = still_held
            keep_warm_unreleased = still_held
            if still_held:
                effective_phase = "SUCCEEDED_HELD_WARM"
                overall_state = "hold"
                overall_label = "完成 · --keep-warm 持卡计费中"
                current_step = 6
                st6 = cls._make_stage("release_gpu", 6, "释放 GPU", "warn", "--keep-warm 未释放 (仍在扣 CCU)")
            else:
                effective_phase = "RELEASED"
                overall_state = "succeeded"
                overall_label = "完成 · Keep-Warm VM 已释放"
                current_step = 6
                st6 = cls._make_stage("release_gpu", 6, "释放 GPU", "done", "VM 已离开云端")
            stages = [
                cls._make_stage("request_gpu", 1, "申请 GPU", "done", req_done_summary, req_detail),
                cls._make_stage("allocate_start", 2, "获取 & 启动", "done", boot_done_summary),
                cls._make_stage("mid_sync", 3, "中途同步", "done" if mid_has_data else "skipped", mid_done_summary, mid_detail),
                cls._make_stage("exp_finish", 4, "实验结束", "done", f"exit=0 正常结束{(' · ' + dur_lbl) if dur_lbl else ''}"),
                _final_sync_done_or_warn(),
                st6,
            ]

        elif cr_phase in ("FAILED", "FAILED_AUTO_REAPED"):
            is_reaped = (cr_phase == "FAILED_AUTO_REAPED")
            still_online = bool(not is_archived and vm_present and not vm_released)
            is_live = still_online
            effective_phase = cr_phase
            overall_state = "failed"
            current_step = 6
            overall_label = (
                "失败 · 暖保留到期自动释放" if is_reaped
                else ("运行失败 · VM 仍在线" if still_online else "运行失败 · GPU 已释放")
            )
            fail_sum = f"失败 exit={eff_exit}" if eff_exit is not None else (last_error[:45] or "实验执行失败")
            st2_ok = bool(has_vm or eff_exit is not None or synced_files > 0)
            st6_msg = (
                "闲置 10m 自动释放 (0 CCU)" if is_reaped
                else ("VM 仍在线需确认释放" if still_online else "失败后已释放 VM (0 CCU)")
            )
            stages = [
                cls._make_stage("request_gpu", 1, "申请 GPU", "done", req_done_summary, req_detail),
                cls._make_stage("allocate_start", 2, "获取 & 启动", "done" if st2_ok else "failed", boot_done_summary if st2_ok else "初始化失败"),
                cls._make_stage("mid_sync", 3, "中途同步", "done" if mid_has_data else "skipped", mid_done_summary, mid_detail),
                cls._make_stage("exp_finish", 4, "实验结束", "failed", fail_sum, last_error),
                _final_sync_done_or_warn(),
                cls._make_stage("release_gpu", 6, "释放 GPU", "warn" if still_online else "done", st6_msg),
            ]

        elif cr_phase in ("STOPPED_MANUALLY", "ABORTED"):
            still_online = bool(not is_archived and vm_present and not vm_released)
            is_live = still_online
            effective_phase = cr_phase
            is_man = (cr_phase == "STOPPED_MANUALLY")
            overall_state = "stopped" if is_man else "aborted"
            overall_label = (
                ("手动终止 · VM 仍在线" if still_online else "手动终止 · GPU 已释放")
                if is_man
                else ("运行中止 · VM 仍在线" if still_online else "运行中止 · GPU 已释放")
            )
            current_step = 6 if (vm_released or not still_online) else 4
            st4_sum = "外部手动停机 (Stopped externally)" if is_man else (last_error[:42] or "信号中止")
            st6_msg = "停机已释放 VM" if (vm_released or not still_online) else "VM 仍在线"
            stages = [
                cls._make_stage("request_gpu", 1, "申请 GPU", "done", req_done_summary, req_detail),
                cls._make_stage("allocate_start", 2, "获取 & 启动", "done" if has_vm else "skipped", boot_done_summary if has_vm else "未启动"),
                cls._make_stage("mid_sync", 3, "中途同步", "done" if mid_has_data else "skipped", mid_done_summary, mid_detail),
                cls._make_stage("exp_finish", 4, "实验结束", "aborted", st4_sum, last_error),
                _final_sync_done_or_warn(),
                cls._make_stage("release_gpu", 6, "释放 GPU", "warn" if still_online else "done", st6_msg),
            ]

        elif cr_phase == "DRY_RUN_OK":
            effective_phase = "DRY_RUN_OK"
            overall_state = "succeeded"
            overall_label = "Dry-Run 校验通过 (0 CCU)"
            current_step = 6
            st1_sum = (
                f"预检梯队 {ladder_str}"
                if ladder_str
                else "参数/会话梯队校验通过"
            )
            stages = [
                cls._make_stage("request_gpu", 1, "申请 GPU", "done", st1_sum, req_detail),
                cls._make_stage("allocate_start", 2, "获取 & 启动", "skipped", "Dry-Run 未开卡"),
                cls._make_stage("mid_sync", 3, "中途同步", "skipped", "未运行"),
                cls._make_stage("exp_finish", 4, "实验结束", "skipped", "Dry-Run 跳过执行"),
                cls._make_stage("final_sync", 5, "最终同步", "skipped", "无同步产物"),
                cls._make_stage("release_gpu", 6, "释放 GPU", "done", "0 CCU (Dry-Run 未计费)"),
            ]

        else:
            effective_phase = cr_phase
            overall_state = "running" if vm_present else "ended"
            overall_label = cr_phase
            current_step = 3 if vm_present else 6
            stages = [
                cls._make_stage("request_gpu", 1, "申请 GPU", "done" if has_vm else "pending", req_done_summary, req_detail),
                cls._make_stage("allocate_start", 2, "获取 & 启动", "done" if has_vm else "pending", boot_done_summary),
                cls._make_stage("mid_sync", 3, "中途同步", "done" if mid_has_data else "skipped", mid_done_summary, mid_detail),
                cls._make_stage("exp_finish", 4, "实验结束", "done" if eff_exit == 0 else "pending", cr_phase),
                _final_sync_done_or_warn(),
                cls._make_stage("release_gpu", 6, "释放 GPU", "done" if vm_released else "pending", "已释放" if vm_released else "未知"),
            ]

        # Derive & attach per-stage timestamps (`started_epoch` / `ended_epoch`) and durations (`stage_durations_sec` + per-stage `duration_sec`)
        exp_durs = dict(cr_rec.get("stage_durations_sec") or {})
        t_req0 = ts_map.get("grabbing_gpu") or ts_map.get("initializing") or started_ep
        t_alloc = ts_map.get("allocated") or ts_map.get("bootstrapping") or 0
        t_run = ts_map.get("running") or 0
        t_vmdone = ts_map.get("vm_done") or 0
        t_fsync = ts_map.get("final_syncing") or t_vmdone or 0
        t_rel = ts_map.get("releasing") or 0
        t_fin = ts_map.get("finished") or finished_ep or 0

        derived_durs: dict[str, int] = {}
        for st_obj in stages:
            sk = st_obj["key"]
            ss = st_obj["status"]

            s_ep: int | None = None
            e_ep: int | None = None
            if ss != "skipped":
                if ss == "pending":
                    if sk == "exp_finish" and effective_phase == "RUNNING" and t_run > 0:
                        s_ep = int(t_run)
                elif sk == "request_gpu":
                    if t_req0 > 0:
                        s_ep = int(t_req0)
                    if ss != "active":
                        e_cand = (
                            t_alloc
                            or (t_rel if (not has_vm and cr_phase == "STOPPED_MANUALLY") else 0)
                            or (
                                t_fin
                                if cr_phase in ("ALLOCATION_FAILED", "ABORTED", "DRY_RUN_OK", "PROCESS_LOST")
                                or (not has_vm and cr_phase == "STOPPED_MANUALLY")
                                else 0
                            )
                            or (upd_ep if process_lost and lost_stage == "req" else 0)
                        )
                        if e_cand > 0 and (s_ep is None or e_cand >= s_ep):
                            e_ep = int(e_cand)
                elif sk == "allocate_start":
                    if t_alloc > 0:
                        s_ep = int(t_alloc)
                    if ss != "active":
                        e_cand = (
                            t_run
                            or (
                                (t_rel or t_fin)
                                if (ss in ("failed", "aborted") or (t_alloc > 0 and cr_phase in ("STOPPED_MANUALLY", "ABORTED")))
                                else 0
                            )
                            or (upd_ep if process_lost and lost_stage == "boot" else 0)
                        )
                        if e_cand > 0 and (s_ep is None or e_cand >= s_ep):
                            e_ep = int(e_cand)
                elif sk == "mid_sync":
                    if t_run > 0:
                        s_ep = int(t_run)
                    if ss != "active":
                        e_cand = (
                            t_vmdone
                            or t_fsync
                            or (t_rel if t_rel >= (t_run or 0) else 0)
                            or (t_fin if (t_run > 0 or t_vmdone > 0 or t_fsync > 0 or (process_lost and lost_stage == "run")) else 0)
                            or (upd_ep if process_lost and lost_stage == "run" else 0)
                        )
                        if e_cand > 0 and (s_ep is None or e_cand >= s_ep):
                            e_ep = int(e_cand)
                elif sk == "exp_finish":
                    if t_run > 0:
                        s_ep = int(t_run)
                    if ss != "active" and effective_phase != "RUNNING":
                        e_cand = (
                            t_vmdone
                            or t_fsync
                            or (t_rel if not has_manifest else 0)
                            or (t_fin if (t_run > 0 or t_vmdone > 0 or t_fsync > 0 or (process_lost and lost_stage == "run")) else 0)
                            or (upd_ep if process_lost and lost_stage == "run" else 0)
                        )
                        if e_cand > 0 and (s_ep is None or e_cand >= s_ep):
                            e_ep = int(e_cand)
                elif sk == "final_sync":
                    if t_fsync > 0:
                        s_ep = int(t_fsync)
                    if ss != "active" and t_fsync > 0:
                        e_cand = t_rel or t_fin
                        if e_cand > 0 and (s_ep is None or e_cand >= s_ep):
                            e_ep = int(e_cand)
                elif sk == "release_gpu":
                    if ss == "active":
                        rel_start = t_rel or (upd_ep if effective_phase == "RELEASING_GPU" and upd_ep > 0 else 0)
                        if rel_start > 0:
                            s_ep = int(rel_start)
                    elif ss == "hold" or keep_warm_unreleased or (ss == "warn" and vm_present and not vm_released):
                        hold_start = t_rel or t_fsync or t_vmdone or t_fin
                        if hold_start > 0:
                            s_ep = int(hold_start)
                    elif t_rel > 0:
                        s_ep = int(t_rel)
                        if t_fin > 0 and t_fin >= s_ep:
                            e_ep = int(t_fin)
                    elif t_fin > 0:
                        e_ep = int(t_fin)

            st_obj["started_epoch"] = s_ep
            st_obj["ended_epoch"] = e_ep

            if ss in ("pending", "skipped"):
                continue
            if ss != "active" and sk in exp_durs and float(exp_durs[sk]) >= 0:
                d_val = int(round(float(exp_durs[sk])))
                st_obj["duration_sec"] = d_val
                derived_durs[sk] = d_val
                continue
            d_calc: int | None = None
            if sk == "request_gpu" and t_req0 > 0:
                e_req = now_sec if ss == "active" else (
                    t_alloc
                    or (t_fin if cr_phase in ("ALLOCATION_FAILED", "ABORTED", "DRY_RUN_OK", "PROCESS_LOST") else 0)
                    or (upd_ep if process_lost and lost_stage == "req" else 0)
                )
                if e_req >= t_req0:
                    d_calc = e_req - t_req0
            elif sk == "allocate_start" and t_alloc > 0:
                e_boot = now_sec if ss == "active" else (
                    t_run
                    or (t_fin if ss == "failed" else 0)
                    or (upd_ep if process_lost and lost_stage == "boot" else 0)
                )
                if e_boot >= t_alloc:
                    d_calc = e_boot - t_alloc
            elif sk == "mid_sync":
                if ss == "active" and t_run > 0 and now_sec >= t_run:
                    d_calc = now_sec - t_run
                elif t_run > 0 and (t_vmdone or t_fsync or t_fin) >= t_run:
                    d_calc = (t_vmdone or t_fsync or t_fin) - t_run
            elif sk == "exp_finish":
                if not is_live and int(cr_rec.get("manifest_elapsed_sec") or 0) > 0:
                    d_calc = int(cr_rec["manifest_elapsed_sec"])
                elif t_run > 0:
                    e_exec = now_sec if effective_phase == "RUNNING" else (
                        t_vmdone or t_fsync or t_fin or (upd_ep if process_lost else 0)
                    )
                    if e_exec >= t_run:
                        d_calc = e_exec - t_run
                elif elapsed_sec > 0 and ss in ("done", "failed", "aborted"):
                    d_calc = elapsed_sec
            elif sk == "final_sync" and t_fsync > 0:
                e_fs = now_sec if ss == "active" else (t_rel or t_fin)
                if e_fs >= t_fsync:
                    d_calc = e_fs - t_fsync
            elif sk == "release_gpu" and t_rel > 0:
                e_rel = now_sec if ss == "active" else t_fin
                if e_rel >= t_rel:
                    d_calc = e_rel - t_rel

            if d_calc is not None and d_calc >= 0:
                st_obj["duration_sec"] = int(d_calc)
                derived_durs[sk] = int(d_calc)

        latest_prog = str(runner_hints.get("latest_progress_line") or "")
        vm_stage_txt = (vm or {}).get("stage") or ""
        is_vm_generic = vm_stage_txt.startswith("colab-run:")
        stage_txt = vm_stage_txt if (vm_stage_txt and not is_vm_generic) else ""
        if not stage_txt and latest_prog and (is_live or effective_phase in ("FAILED", "FAILED_HELD_WARM", "FAILED_AUTO_REAPED")):
            stage_txt = latest_prog
        if not stage_txt and vm_stage_txt:
            stage_txt = vm_stage_txt
        if not stage_txt and eff_hints.get("last_cr_stage"):
            stage_txt = f"colab-run: {eff_hints['last_cr_stage']}"
        if not stage_txt:
            stage_txt = cr_rec.get("stage") or ""
        if not stage_txt and eff_substep:
            stage_txt = f"colab-run: {eff_substep}"

        if run_id:
            job_id = f"colab-run:{sname}:{run_id}"
        elif is_archived:
            job_id = f"colab-run:{sname}:arch-{started_ep or upd_ep}"
        else:
            job_id = f"colab-run:{sname}"

        tid, ttitle, tprovider = thread_tuple
        return {
            "job_id": job_id,
            "run_id": run_id,
            "attempt": attempt,
            "reused_from_run_id": str(cr_rec.get("reused_from_run_id") or ""),
            "is_archived_attempt": is_archived,
            "session": sname,
            "project": cr_rec.get("project") or "",
            "source": "colab_run",
            "phase": cr_phase,
            "substep": eff_substep,
            "effective_phase": effective_phase,
            "overall_state": overall_state,
            "overall_label": overall_label,
            "is_live": is_live,
            "process_lost": process_lost,
            "current_step": current_step,
            "endpoint": (vm or {}).get("endpoint") or cr_rec.get("endpoint") or "",
            "accelerator": acc,
            "shape": shape,
            "sku_label": sku_label,
            "reused_warm_session": reused_warm,
            "gpu_tier": gpu_tier,
            "gpu_ladder": ladder,
            "grab_round": grab_round,
            "grab_candidate": grab_candidate,
            "last_grab_results": grab_results,
            "us_proxy_active": us_proxy_active,
            "gdrive_inputs_requested": list(cr_rec.get("gdrive_inputs_requested") or []),
            "upload_total_bytes": int(cr_rec.get("upload_total_bytes") or 0),
            "bootstrap_upload_idx": up_idx,
            "bootstrap_upload_total": up_tot,
            "bootstrap_upload_file": up_file,
            "expected_files": expected_files,
            "sync_mode": sync_mode,
            "gdrive_path": gdrive_path,
            "local_out": cr_rec.get("local_out") or "",
            "repo_root": cr_rec.get("repo_root") or "",
            "log_file": cr_rec.get("log_file") or "",
            "log_tail": list(runner_hints.get("log_tail") or []),
            "vm_sync_seq": vm_sync_seq,
            "host_pulled_seq": host_pulled_seq,
            "gdrive_synced_seq": gdrive_synced_seq,
            "synced_files": synced_files,
            "synced_bytes": synced_bytes,
            "synced_bytes_label": bytes_lbl,
            "gdrive_synced": gdrive_synced,
            "rclone_pulled": rclone_pulled,
            "rclone_push_error": redact_secrets(rclone_push_error)[:200],
            "last_gdrive_sync_local": last_gdrive_sync_local,
            "last_sync_epoch": int(cr_rec.get("last_sync_epoch") or 0),
            "exit_code": eff_exit,
            "missing_expected_files": missing_files,
            "sync_errors": sync_errors,
            "sync_issue": sync_issue,
            "last_error": last_error,
            "vm_present": vm_present,
            "vm_released": vm_released or (effective_phase == "RELEASED"),
            "reaper_remaining_sec": reaper_rem,
            "keep_warm_unreleased": keep_warm_unreleased,
            "est_ccu_per_hr": round(float(est_ccu_per_hr), 2),
            "est_ccu_burned": round(float(est_ccu_burned), 2),
            "gpu_util_pct": (vm or {}).get("gpu_util_pct") if (vm or {}).get("gpu_util_pct") is not None else cr_rec.get("gpu_util_pct"),
            "vram_used_mib": (vm or {}).get("vram_used_mib") if (vm or {}).get("vram_used_mib") is not None else cr_rec.get("vram_used_mib"),
            "vram_total_mib": (vm or {}).get("vram_total_mib") if (vm or {}).get("vram_total_mib") is not None else cr_rec.get("vram_total_mib"),
            "stage_text": redact_secrets(stage_txt)[:160],
            "started_epoch": started_ep or upd_ep,
            "updated_epoch": upd_ep,
            "finished_epoch": finished_ep,
            "elapsed_sec": elapsed_sec,
            "stage_timestamps": ts_map,
            "stage_durations_sec": derived_durs,
            "thread_id": tid,
            "thread_title": ttitle,
            "thread_provider": tprovider,
            "stages": stages,
        }

    @classmethod
    def _build_cli_vm_job(cls, vm: dict[str, Any], us_tunnel_online: bool, now_sec: int) -> dict[str, Any]:
        sname = vm.get("name") or "?"
        ep = vm.get("endpoint") or ""
        acc = vm.get("accelerator") or "CPU"
        shape = vm.get("shape") or "Standard"
        sku_label = f"{acc} ({shape})" if shape == "High-RAM" else acc
        boot = bool(vm.get("bootstrapping"))
        hold = bool(vm.get("warm_hold"))
        kstate = vm.get("kernel_state") or "unknown"
        drive_m = vm.get("drive_mounted")
        uptime_sec = int(vm.get("uptime_sec") or 0)
        dur_lbl = format_dur_compact(uptime_sec) if uptime_sec > 0 else ""

        if hold:
            overall_state = "hold"
            overall_label = "暖保留中 (未释放)"
            eff_phase = "HELD_WARM"
            cur_step = 6
        elif boot:
            overall_state = "bootstrapping"
            overall_label = "colab-cli 启动中"
            eff_phase = "BOOTSTRAPPING"
            cur_step = 2
        else:
            overall_state = "running"
            overall_label = "colab-cli 在线运行中"
            eff_phase = "RUNNING"
            cur_step = 4

        st3 = (
            cls._make_stage("mid_sync", 3, "中途同步", "done", "Drive FUSE 已挂载 (/content/drive)")
            if drive_m is True
            else cls._make_stage("mid_sync", 3, "中途同步", "pending" if boot else "warn", "待同步" if boot else "原生 colab CLI (无 rclone-bridge)")
        )
        cli_started_ep = max(0, now_sec - uptime_sec) if uptime_sec > 0 else 0
        stages = [
            cls._make_stage("request_gpu", 1, "申请 GPU", "done", f"已分配 {sku_label}"),
            cls._make_stage(
                "allocate_start",
                2,
                "获取 & 启动",
                "active" if boot else "done",
                "上传/初始化内核" if boot else f"内核 {kstate}",
                started_epoch=cli_started_ep if (boot and cli_started_ep > 0) else None,
            ),
            st3,
            cls._make_stage(
                "exp_finish",
                4,
                "实验结束",
                "pending" if (boot or hold) else "active",
                (vm.get("stage") or "运行中") if not (boot or hold) else (vm.get("warm_hold_error") or "挂起中"),
                duration_sec=uptime_sec if (uptime_sec > 0 and not (boot or hold)) else None,
                started_epoch=cli_started_ep if (cli_started_ep > 0 and not (boot or hold)) else None,
            ),
            cls._make_stage("final_sync", 5, "最终同步", "pending", "手动 colab download"),
            cls._make_stage("release_gpu", 6, "释放 GPU", "hold" if hold else "pending", "空闲暖保留中 (计费)" if hold else "运行后需手动释放"),
        ]
        return {
            "job_id": f"colab-cli:{sname}:{ep}",
            "run_id": "",
            "attempt": 1,
            "reused_from_run_id": "",
            "is_archived_attempt": False,
            "session": sname,
            "project": "",
            "source": "colab_cli",
            "phase": eff_phase,
            "substep": "",
            "effective_phase": eff_phase,
            "overall_state": overall_state,
            "overall_label": overall_label,
            "is_live": True,
            "process_lost": False,
            "current_step": cur_step,
            "endpoint": ep,
            "accelerator": acc,
            "shape": shape,
            "sku_label": sku_label,
            "reused_warm_session": False,
            "gpu_tier": sku_label,
            "gpu_ladder": [],
            "grab_round": 0,
            "grab_candidate": "",
            "last_grab_results": [],
            "us_proxy_active": us_tunnel_online,
            "gdrive_inputs_requested": [],
            "upload_total_bytes": 0,
            "bootstrap_upload_idx": 0,
            "bootstrap_upload_total": 0,
            "bootstrap_upload_file": "",
            "expected_files": [],
            "sync_mode": "colab_cli",
            "gdrive_path": "",
            "local_out": "",
            "repo_root": "",
            "log_file": "",
            "log_tail": [],
            "vm_sync_seq": 0,
            "host_pulled_seq": 0,
            "gdrive_synced_seq": 0,
            "synced_files": 0,
            "synced_bytes": 0,
            "synced_bytes_label": "",
            "gdrive_synced": None,
            "rclone_pulled": None,
            "rclone_push_error": "",
            "last_gdrive_sync_local": "",
            "last_sync_epoch": 0,
            "exit_code": None,
            "missing_expected_files": [],
            "sync_errors": 0,
            "sync_issue": False,
            "last_error": vm.get("warm_hold_error") or "",
            "vm_present": True,
            "vm_released": False,
            "reaper_remaining_sec": None,
            "keep_warm_unreleased": False,
            "est_ccu_per_hr": float(vm.get("est_ccu_per_hr") or 0.0),
            "est_ccu_burned": float(vm.get("est_ccu_burned") or 0.0),
            "gpu_util_pct": vm.get("gpu_util_pct"),
            "vram_used_mib": vm.get("vram_used_mib"),
            "vram_total_mib": vm.get("vram_total_mib"),
            "stage_text": (vm.get("stage") or (f"运行 {dur_lbl}" if dur_lbl else "")),
            "started_epoch": max(0, now_sec - uptime_sec) if uptime_sec > 0 else now_sec,
            "updated_epoch": now_sec,
            "finished_epoch": 0,
            "elapsed_sec": uptime_sec,
            "stage_timestamps": {},
            "stage_durations_sec": {},
            "thread_id": vm.get("thread_id") or "",
            "thread_title": vm.get("thread_title") or "",
            "thread_provider": vm.get("thread_provider") or "",
            "stages": stages,
        }

    def collect(
        self,
        threads: list[dict[str, Any]],
        find_root_fn: Any,
        window_seconds: int,
        now_sec: int,
        timeline_start: int = 0,
        bucket_sec: int = 600,
        num_buckets: int = 30,
        refresh_cloud: bool = False,
        blocking_cloud: bool = False,
        ps_override: str | None = None,
        active_cids: set[str] | None = None,
        external_threads: dict[str, list[dict[str, Any]]] | None = None,
    ) -> dict[str, Any]:
        """Assemble unified Colab GPU status, CCU balance & ledger, windowed CCU attribution, active VMs & history."""
        ps_info = self._scan_host_processes(ps_override=ps_override)
        by_endpoint, by_name = self._load_local_session_stores(ps_info["config_paths"])
        history_spans = self._scan_history_logs()
        latest_hist_by_name: dict[str, dict[str, Any]] = {}
        for sp in history_spans:
            prev_sp = latest_hist_by_name.get(sp["name"])
            if prev_sp is None or sp["created_epoch"] >= prev_sp["created_epoch"]:
                latest_hist_by_name[sp["name"]] = sp
        task_hb, task_events_by_session = self._scan_task_logs(now_sec, active_cids=active_cids)
        cr_states = self._scan_colab_run_states(now_sec)
        cr_history = self._scan_colab_run_history(now_sec, cr_states)
        cr_by_name_all: dict[str, list[dict[str, Any]]] = {}
        for _cr in list(cr_states.values()) + cr_history:
            cr_by_name_all.setdefault(_cr["session"], []).append(_cr)
        has_local_store = bool(
            os.path.isfile(os.path.join(self.colab_dir, "sessions.json"))
            or any(os.path.isfile(cp) for cp in ps_info["config_paths"])
            or by_name
        )
        session_store_names = set(by_name.keys())

        if self.enable_cloud_probe:
            cloud = self.cloud_fetcher.get_cloud_state(
                force_refresh=refresh_cloud,
                blocking=blocking_cloud,
            )
        else:
            cloud = {
                "available": False,
                "fetched_at": None,
                "fetching": False,
                "error": "",
                "ccu": None,
                "vms": [],
            }

        thread_entries_by_id: dict[str, list[dict[str, Any]]] = {}
        for t in threads:
            thread_entries_by_id.setdefault(t["id"], []).append(t)

        tagged_threads = [(thread.get("provider") or "", thread) for thread in threads]
        launches_by_session: dict[str, list[tuple[int, tuple[str, str, str]]]] = {}
        external_workspaces: dict[str, list[dict[str, Any]]] = {}
        for provider, group in (external_threads or {}).items():
            for thread in group:
                tagged_threads.append((provider, thread))
                owner = (thread["id"], thread["title"], provider)
                for session, epoch in thread.get("colab_launches", ()):
                    launches_by_session.setdefault(session, []).append((epoch, owner))
                workspace = (thread.get("workspace_path") or "").rstrip("/")
                if workspace:
                    external_workspaces.setdefault(workspace, []).append(thread)

        owners_by_start: dict[tuple[str, int], set[tuple[str, str, str]]] = {}
        for session, launches in launches_by_session.items():
            starts = sorted({record["started_epoch"] for record in cr_by_name_all.get(session, ()) if record["started_epoch"]})
            for epoch, owner in launches:
                pos = bisect_left(starts, epoch)
                nearby = [start for start in starts[max(0, pos - 1):pos + 1] if epoch - 5 <= start <= epoch + 120]
                if nearby:
                    closest = min(nearby, key=lambda start: abs(start - epoch))
                    if sum(abs(start - epoch) == abs(closest - epoch) for start in nearby) == 1:
                        owners_by_start.setdefault((session, closest), set()).add(owner)

        def launch_owner(session: str, started: int) -> tuple[str, str, str] | None:
            owners = owners_by_start.get((session, started))
            if not owners:
                return None
            return next(iter(owners)) if len(owners) == 1 else ("", "", "")

        endpoint_owners: dict[str, set[tuple[str, str, str] | None]] = {}
        for session, records in cr_by_name_all.items():
            for record in records:
                if record["endpoint"]:
                    endpoint_owners.setdefault(record["endpoint"], set()).add(launch_owner(session, record["started_epoch"]))
        shared_endpoints = {endpoint for endpoint, owners in endpoint_owners.items() if len(owners) > 1}

        def external_workspace_overlap(paths: list[str], epoch: int) -> bool:
            for path in paths:
                parent = os.path.normpath(path)
                while os.path.isabs(parent) and parent != os.path.dirname(parent):
                    for thread in external_workspaces.get(parent, ()):
                        last = thread.get("last_active_epoch") or 0
                        first = thread.get("first_active_epoch") or last
                        if last and first - 300 <= epoch <= last + 600:
                            return True
                    parent = os.path.dirname(parent)
            return False

        def _title_affinity(t: dict[str, Any], sess_name: str) -> int:
            sname_low = (sess_name or "").lower()
            prefix = sname_low.split("-")[0]
            if not prefix or prefix == "?":
                return 0
            prefix_norm = prefix.replace("-", "")
            t_title = (t.get("title") or "").lower()
            t_base = re.sub(r"-v$", "", t_title)
            t_ws = (t.get("workspace_short") or "").lower()
            if t_title == prefix or t_base == prefix or t_title.replace("-", "") == prefix_norm:
                return 3
            if t_title.startswith(prefix) or t_ws.replace("-", "") == prefix_norm:
                return 2
            if len(prefix) >= 2 and (
                prefix in t_title or prefix in t_ws or (t_ws and t_ws in sname_low)
            ):
                return 1
            return 0

        def _thread_temporal_score(
            t: dict[str, Any], span_start: int, span_end: int
        ) -> tuple[int, int, int, int]:
            t_first = int(t.get("first_active_epoch") or 0)
            t_last = int(t.get("last_active_epoch") or 0)
            eff_end = span_end if span_end >= span_start else span_start
            if t_first > 0 and t_last >= t_first:
                launched = 1 if (t_first - 300 <= span_start <= t_last + 600) else 0
                ov_sec = max(0, min(eff_end + 300, t_last + 600) - max(span_start, t_first - 300))
                if eff_end >= t_first and span_start <= t_last:
                    dist = 0
                elif t_first > eff_end:
                    dist = t_first - eff_end
                else:
                    dist = span_start - t_last
                return launched, (1 if ov_sec > 0 else 0), ov_sec, -dist
            if t_last > 0:
                alive = 1 if t_last >= span_start - 600 else 0
                dist = 0 if alive else max(0, span_start - t_last)
                return alive, alive, 0, -dist
            return 0, 0, 0, -10**12

        def _pick_entry_by_cid(
            cid_cand: str,
            sess_name: str,
            span_start: int = 0,
            span_end: int = 0,
        ) -> dict[str, Any] | None:
            rid = find_root_fn(cid_cand) if callable(find_root_fn) else cid_cand
            entries = thread_entries_by_id.get(rid)
            if not entries:
                return None
            if len(entries) == 1:
                return entries[0]
            if span_start > 0 or span_end > 0:
                return max(
                    entries,
                    key=lambda t: (
                        _thread_temporal_score(t, span_start, span_end),
                        _title_affinity(t, sess_name),
                        t.get("last_active_epoch") or 0,
                    ),
                )
            return max(
                entries,
                key=lambda t: (
                    1 if t.get("is_active") else 0,
                    1 if t.get("provider") in ("vertex", "aistudio") else 0,
                    t.get("last_active_epoch") or 0,
                ),
            )

        def resolve_thread(
            sess_name: str,
            brain_cid: str = "",
            keepalive_cids: list[str] | None = None,
            hb_cid: str = "",
            running_str: str = "",
            cr_rec: dict[str, Any] | None = None,
            span_start: int = 0,
            span_end: int = 0,
            span_upload_cids: list[str] | None = None,
            span_other_cids: list[str] | None = None,
            span_upload_paths: list[str] | None = None,
            span_other_paths: list[str] | None = None,
        ) -> tuple[str, str, str]:
            is_historical = bool(span_start > 0 or span_end > 0)
            started = int((cr_rec or {}).get("started_epoch") or span_start)
            external_owner = launch_owner(sess_name, started) if cr_rec else None
            if external_owner is not None:
                return external_owner

            if is_historical:
                eff_end = span_end if span_end >= span_start else span_start

                # Tier 1: Time-overlapping non-readonly ownership task logs
                best_tlog_choice: tuple[tuple[Any, ...], dict[str, Any]] | None = None
                for ev in task_events_by_session.get(sess_name, ()):
                    if not ev.get("cid"):
                        continue
                    if ev["end"] < span_start - 600 or ev["start"] > eff_end + 15:
                        continue
                    entry = _pick_entry_by_cid(ev["cid"], sess_name, span_start, eff_end)
                    if not entry:
                        continue
                    overlap = max(0, min(ev["end"], eff_end) - max(ev["start"], span_start))
                    launched_for_span = 1 if (span_start - 900 <= ev["start"] <= span_start + 300) else 0
                    before_end = 1 if ev["start"] <= eff_end else 0
                    t_score = _thread_temporal_score(entry, span_start, eff_end)
                    score = (
                        1 if ev.get("is_runner") else 0,
                        before_end,
                        1 if (ev.get("created_session") and launched_for_span) else 0,
                        launched_for_span,
                        1 if overlap > 0 else 0,
                        overlap,
                        t_score[0],
                        t_score[1],
                        _title_affinity(entry, sess_name),
                        t_score[2],
                        t_score[3],
                        entry.get("last_active_epoch") or 0,
                    )
                    if best_tlog_choice is None or score > best_tlog_choice[0]:
                        best_tlog_choice = (score, entry)
                if best_tlog_choice is not None:
                    win_t = best_tlog_choice[1]
                    return win_t["id"], win_t["title"], win_t.get("provider") or ""

                # Tier 2: Per-span /brain/<cid>/ clues from history (uploads ranked ahead of downloads/code)
                for cid_tier in (span_upload_cids or (), span_other_cids or ()):
                    matched_entries: list[dict[str, Any]] = []
                    for c in cid_tier:
                        entry = _pick_entry_by_cid(c, sess_name, span_start, eff_end)
                        if entry:
                            matched_entries.append(entry)
                    if matched_entries:
                        win_t = max(
                            matched_entries,
                            key=lambda t: (
                                _thread_temporal_score(t, span_start, eff_end),
                                _title_affinity(t, sess_name),
                                t.get("last_active_epoch") or 0,
                            ),
                        )
                        return win_t["id"], win_t["title"], win_t.get("provider") or ""

                # Tier 3: Per-span local workspace paths (fallback to cr_rec only if span paths empty & timely)
                path_tiers: list[list[str]] = []
                if span_upload_paths:
                    path_tiers.append(span_upload_paths)
                if span_other_paths:
                    path_tiers.append(span_other_paths)
                if (
                    not path_tiers
                    and cr_rec
                    and span_start - 1800 <= int(cr_rec.get("updated_epoch") or 0) <= eff_end + 3600
                ):
                    cr_paths = [
                        p_str for p_str in (cr_rec.get("repo_root") or "", cr_rec.get("local_out") or "") if p_str
                    ]
                    if cr_paths:
                        path_tiers.append(cr_paths)

                if external_workspace_overlap([path for paths in path_tiers for path in paths], started):
                    return "", "", ""
                for path_list in path_tiers:
                    ws_candidates: dict[tuple[str, str], dict[str, Any]] = {}
                    for p_str in path_list:
                        for t in threads:
                            wp = (t.get("workspace_path") or "").rstrip("/")
                            if wp and (p_str == wp or p_str.startswith(wp + "/")):
                                ws_candidates[(t["id"], t.get("provider") or "")] = t
                    if ws_candidates:
                        win_t = max(
                            ws_candidates.values(),
                            key=lambda t: (
                                _thread_temporal_score(t, span_start, eff_end),
                                _title_affinity(t, sess_name),
                                t.get("last_active_epoch") or 0,
                            ),
                        )
                        return win_t["id"], win_t["title"], win_t.get("provider") or ""

                # Tier 4: Temporal session-prefix / workspace-short match
                aff_matches = [t for t in threads if _title_affinity(t, sess_name) > 0]
                if aff_matches:
                    win_t = max(
                        aff_matches,
                        key=lambda t: (
                            _thread_temporal_score(t, span_start, eff_end),
                            _title_affinity(t, sess_name),
                            t.get("last_active_epoch") or 0,
                        ),
                    )
                    return win_t["id"], win_t["title"], win_t.get("provider") or ""
                return "", "", ""

            # Live active VM attribution
            candidates: list[str] = []
            if keepalive_cids:
                candidates.extend(c for c in keepalive_cids if c)
            if brain_cid:
                candidates.append(brain_cid)
            if hb_cid:
                candidates.append(hb_cid)
            for c in candidates:
                entry = _pick_entry_by_cid(c, sess_name)
                if entry:
                    return entry["id"], entry["title"], entry.get("provider") or ""
            # Fallback: match `/tmp/colab_all_in_one.py` bundle hint
            if "colab_all_in_one" in (running_str or ""):
                hint = task_hb.get("__hint__:all_in_one")
                if hint and hint.get("cid"):
                    entry = _pick_entry_by_cid(hint["cid"], sess_name)
                    if entry:
                        return entry["id"], entry["title"], entry.get("provider") or ""
            # Fallback: match `colab-run` local_out / repo_root against thread workspace_path
            if cr_rec:
                ws_candidates_live: list[dict[str, Any]] = []
                if external_workspace_overlap([cr_rec.get("repo_root") or "", cr_rec.get("local_out") or ""], started or now_sec):
                    return "", "", ""
                for p_str in (cr_rec.get("repo_root") or "", cr_rec.get("local_out") or ""):
                    if p_str:
                        for t in threads:
                            wp = (t.get("workspace_path") or "").rstrip("/")
                            if wp and (p_str == wp or p_str.startswith(wp + "/")):
                                ws_candidates_live.append(t)
                if ws_candidates_live:
                    ws_candidates_live.sort(
                        key=lambda t: (
                            _title_affinity(t, sess_name),
                            1 if t.get("is_active") else 0,
                            t.get("last_active_epoch") or 0,
                        ),
                        reverse=True,
                    )
                    win_t = ws_candidates_live[0]
                    return win_t["id"], win_t["title"], win_t.get("provider") or ""
            # Fallback: prefix / workspace match session name
            aff_live = [t for t in threads if _title_affinity(t, sess_name) > 0]
            if aff_live:
                aff_live.sort(
                    key=lambda t: (
                        _title_affinity(t, sess_name),
                        1 if t.get("is_active") else 0,
                        t.get("last_active_epoch") or 0,
                    ),
                    reverse=True,
                )
                win_t = aff_live[0]
                return win_t["id"], win_t["title"], win_t.get("provider") or ""
            return "", "", ""

        # Build active VMs list: prefer authoritative cloud assignments when available, else fallback to local stores
        cloud_vms = cloud.get("vms") or []
        active_vms: list[dict[str, Any]] = []
        seen_endpoints: set[str] = set()
        seen_names: set[str] = set()
        state_names_by_endpoint: dict[str, set[str]] = {}
        for name, record in cr_states.items():
            if record.get("endpoint"):
                state_names_by_endpoint.setdefault(record["endpoint"], set()).add(name)

        source_vms = cloud_vms if cloud["available"] else [
            {
                "endpoint": rec["endpoint"],
                "accelerator": rec["accelerator"],
                "variant": rec["variant"],
                "machine_shape": rec["machine_shape"],
                "url": rec["url"],
                "kernels": [],
                "hw": {},
            }
            for rec in by_endpoint.values()
        ]

        for raw_vm in source_vms:
            ep = raw_vm.get("endpoint") or ""
            seen_endpoints.add(ep)
            local_rec = by_endpoint.get(ep, {})
            sname = local_rec.get("name") or "?"
            if sname == "?" and len(state_names_by_endpoint.get(ep, ())) == 1:
                sname = next(iter(state_names_by_endpoint[ep]))
            if sname != "?":
                seen_names.add(sname)

            acc_raw = str(raw_vm.get("accelerator") or local_rec.get("accelerator") or "NONE").upper()
            acc_label = "CPU" if acc_raw == "NONE" else acc_raw
            shape_norm = normalize_shape(raw_vm.get("machine_shape", local_rec.get("machine_shape")))
            shape_label = "High-RAM" if shape_norm == "HIGH_RAM" else "Standard"
            variant_label = normalize_variant(raw_vm.get("variant"), acc_raw)
            url = raw_vm.get("url") or local_rec.get("url") or ""
            region = extract_region_from_url(url)

            ka_list = ps_info["keepalives_by_session"].get(sname, [])
            runner_list = (ps_info.get("runners_by_session") or {}).get(sname, [])
            reaper_list = (ps_info.get("warm_reapers_by_session") or {}).get(sname, [])
            upload_list = (ps_info.get("uploads_by_session") or {}).get(sname, [])
            all_pids = ps_info.get("all_pids") or set()
            hb = task_hb.get(sname)
            if hb is None and "colab_all_in_one" in str(local_rec.get("running") or ""):
                hb = task_hb.get("__hint__:all_in_one")
            cr_rec = cr_states.get(sname)
            cr_ep_ok = bool(cr_rec and (not cr_rec.get("endpoint") or cr_rec["endpoint"] == ep))
            cr_phase = (cr_rec.get("phase") or "") if (cr_ep_ok and cr_rec) else ""
            cr_pid = int((cr_rec or {}).get("pid") or 0) if cr_ep_ok else 0
            cr_pid_alive = bool(runner_list or (cr_pid > 0 and cr_pid in all_pids))
            cr_upd_age = (now_sec - int(cr_rec.get("updated_epoch") or 0)) if (cr_ep_ok and cr_rec) else 999999

            tid, ttitle, tprovider = resolve_thread(
                sess_name=sname,
                brain_cid=local_rec.get("brain_cid") or "",
                keepalive_cids=[
                    k["cid"]
                    for k in (ka_list + runner_list + upload_list + reaper_list)
                    if k.get("cid")
                ],
                hb_cid=(hb or {}).get("cid") or "",
                running_str=str(local_rec.get("running") or ""),
                cr_rec=cr_rec if cr_ep_ok else None,
            )
            if ep in shared_endpoints:
                tid, ttitle, tprovider = "", "", ""

            # Kernel status from `/api/kernels` + local keepalives
            kernels = raw_vm.get("kernels") or []
            kernel_conns = sum(int(k.get("connections") or 0) for k in kernels)
            states = [str(k.get("execution_state") or "").lower() for k in kernels]

            is_warm_hold = bool(
                not ka_list
                and not runner_list
                and kernel_conns == 0
                and (
                    reaper_list
                    or (
                        cr_ep_ok
                        and cr_phase in ("FAILED_HELD_WARM", "SUCCEEDED_HELD_WARM")
                        and not cr_rec.get("vm_released")
                        and cr_upd_age <= 720
                    )
                )
            )
            is_bootstrapping = bool(
                not is_warm_hold
                and not ka_list
                and (
                    upload_list
                    or (
                        runner_list
                        and (
                            not cr_ep_ok
                            or cr_phase in ("", "INITIALIZING", "GRABBING_GPU", "BOOTSTRAPPING")
                        )
                    )
                    or (
                        cr_ep_ok
                        and cr_phase in ("INITIALIZING", "BOOTSTRAPPING")
                        and (cr_pid_alive or cr_upd_age <= 180)
                    )
                )
            )
            warm_hold_err = (cr_rec.get("last_error") or "") if (is_warm_hold and cr_ep_ok and cr_rec) else ""

            if "busy" in states or ka_list or (local_rec.get("running") and not is_warm_hold and "idle" not in states):
                kernel_state = "busy"
            elif states:
                kernel_state = states[0]
            else:
                kernel_state = "unknown"

            last_k_act = max(
                (parse_iso_utc(str(k.get("last_activity") or "")) for k in kernels),
                default=0,
            )

            hw = dict(raw_vm.get("hw") or {})
            # Overlay fresher (<90s) local colab-run state or (<60s) task-log GPU heartbeats
            if cr_ep_ok and cr_rec and cr_rec.get("phase") == "RUNNING" and (now_sec - int(cr_rec.get("updated_epoch") or 0) <= 90):
                if cr_rec.get("gpu_name") and not hw.get("gpu_name"):
                    hw["gpu_name"] = cr_rec["gpu_name"]
                if cr_rec.get("gpu_util_pct") is not None and hw.get("gpu_util_pct") is None:
                    hw["gpu_util_pct"] = cr_rec["gpu_util_pct"]
                if cr_rec.get("vram_used_mib") is not None and hw.get("vram_used_mib") is None:
                    hw["vram_used_mib"] = cr_rec["vram_used_mib"]
                if cr_rec.get("vram_total_mib") is not None and not hw.get("vram_total_mib"):
                    hw["vram_total_mib"] = cr_rec["vram_total_mib"]
                if not hw.get("hw_source"):
                    hw["hw_source"] = "colab_run_state"

            cloud_fetched_at = int(cloud.get("fetched_at") or 0)
            cloud_is_fresher = bool(hb and cloud_fetched_at > hb["mtime"] and cloud_fetched_at <= now_sec + 60)
            if hb and (now_sec - hb["mtime"] <= 60) and (hw.get("gpu_util_pct") is None or not cloud_is_fresher):
                if hb.get("gpu_name") and not hw.get("gpu_name"):
                    hw["gpu_name"] = hb["gpu_name"]
                if hb.get("gpu_util_pct") is not None:
                    hw["gpu_util_pct"] = hb["gpu_util_pct"]
                if hb.get("vram_used_mib") is not None and (hw.get("vram_used_mib") is None or hb["vram_used_mib"] > 0):
                    hw["vram_used_mib"] = hb["vram_used_mib"]
                if hb.get("vram_total_mib") is not None and not hw.get("vram_total_mib"):
                    hw["vram_total_mib"] = hb["vram_total_mib"]
                if not hw.get("hw_source"):
                    hw["hw_source"] = "task_log"

            hist_rec = latest_hist_by_name.get(sname, {})
            uptime_sec = int(hw.get("uptime_sec") or 0)
            if uptime_sec <= 0 and cr_ep_ok and cr_rec and cr_rec.get("elapsed_sec"):
                uptime_sec = int(cr_rec["elapsed_sec"])
            if uptime_sec <= 0 and hist_rec.get("created_epoch") and hist_rec.get("endpoint") == ep:
                uptime_sec = max(0, now_sec - int(hist_rec["created_epoch"]))
            if uptime_sec <= 0 and ka_list:
                uptime_sec = max((k["elapsed_sec"] for k in ka_list), default=0)

            est_rate, rate_src = self.cloud_fetcher.get_sku_rate(acc_raw, shape_norm)
            est_burned_ccu = round((uptime_sec / 3600.0) * est_rate, 2) if uptime_sec > 0 else 0.0

            stage = (hb or {}).get("stage") or ""
            if is_warm_hold and not (hb and now_sec - hb["mtime"] <= 60 and hb.get("stage")):
                if cr_ep_ok and cr_phase == "SUCCEEDED_HELD_WARM":
                    stage = "SUCCEEDED_HELD_WARM (--keep-warm 暖保留)"
                else:
                    stage = (
                        f"FAILED_HELD_WARM: {warm_hold_err}"
                        if warm_hold_err
                        else "FAILED_HELD_WARM (10m 暖保留 · 空闲将自动释放)"
                    )
            elif is_bootstrapping and not (hb and now_sec - hb["mtime"] <= 60 and hb.get("stage")):
                stage = f"colab-run: {cr_phase or 'BOOTSTRAPPING'} (上传/初始化远程环境…)"
            if not stage and cr_ep_ok and cr_rec and cr_rec.get("stage"):
                stage = cr_rec["stage"]
            if not stage and local_rec.get("running") and not is_warm_hold:
                stage = redact_secrets(str(local_rec["running"]))

            drive_mounted = hw.get("drive_mounted")
            if drive_mounted is None and hist_rec.get("endpoint") == ep:
                drive_mounted = hist_rec.get("drive_mounted")

            gpu_procs = parse_gpu_procs(hw.get("gpu_procs"))

            active_vms.append(
                {
                    "name": sname,
                    "is_orphan": sname == "?",
                    "endpoint": ep,
                    "accelerator": acc_label,
                    "variant": variant_label,
                    "shape": shape_label,
                    "region": region or "unknown",
                    "kernel_state": kernel_state,
                    "kernel_connections": max(kernel_conns, 1 if ka_list else 0),
                    "keepalive_count": len(ka_list),
                    "colab_run_phase": cr_phase,
                    "bootstrapping": is_bootstrapping,
                    "warm_hold": is_warm_hold,
                    "warm_hold_error": warm_hold_err,
                    "reused_warm": bool(cr_ep_ok and cr_rec and cr_rec.get("reused_warm_session")),
                    "last_activity_epoch": last_k_act,
                    "uptime_sec": uptime_sec,
                    "est_ccu_per_hr": est_rate,
                    "rate_source": rate_src,
                    "est_ccu_burned": est_burned_ccu,
                    "gpu_name": hw.get("gpu_name") or acc_label,
                    "gpu_util_pct": hw.get("gpu_util_pct"),
                    "vram_used_mib": hw.get("vram_used_mib"),
                    "vram_total_mib": hw.get("vram_total_mib"),
                    "temp_c": hw.get("temp_c"),
                    "power_w": hw.get("power_w"),
                    "ram_used_mib": hw.get("ram_used_mib"),
                    "ram_total_mib": hw.get("ram_total_mib"),
                    "disk_used_mib": hw.get("disk_used_mib"),
                    "disk_total_mib": hw.get("disk_total_mib"),
                    "drive_mounted": drive_mounted,
                    "gpu_procs": gpu_procs,
                    "hw_source": hw.get("hw_source") or "",
                    "stage": stage,
                    "colab_run": None,
                    "stages": [],
                    "thread_id": tid,
                    "thread_title": ttitle,
                    "thread_provider": tprovider,
                }
            )

        # Sort active VMs: highest CCU burn rate first, then session name
        active_vms.sort(key=lambda v: (-v["est_ccu_per_hr"], v["name"]))

        gpus_by_key: dict[str, list[dict[str, Any]]] = {}
        for vm in active_vms:
            if vm["thread_id"]:
                g_key = (
                    f"{vm['thread_provider']}:{vm['thread_id']}"
                    if vm.get("thread_provider")
                    else vm["thread_id"]
                )
                gpus_by_key.setdefault(g_key, []).append(vm)

        for t_prov, t in tagged_threads:
            g_key = f"{t_prov}:{t['id']}" if t_prov else t["id"]
            tg = gpus_by_key.get(g_key, [])
            t["colab_gpus"] = tg
            t["active_gpu_count"] = len(tg)
            if tg:
                counts: dict[str, int] = {}
                for g in tg:
                    counts[g["accelerator"]] = counts.get(g["accelerator"], 0) + 1
                t["active_gpu_summary"] = "+".join(
                    f"{cnt}×{acc}" if cnt > 1 else acc for acc, cnt in counts.items()
                )
            else:
                t["active_gpu_summary"] = ""

        # Historical terminated spans + unified CCU interval accounting across windows & buckets
        cutoff = (now_sec - window_seconds) if window_seconds > 0 else 0
        if timeline_start <= 0:
            timeline_start = now_sec - max(3600, window_seconds or 5 * 3600)
        bucket_sec = max(60, bucket_sec)
        num_buckets = max(1, num_buckets)

        # Calibrate active VM rates so sum matches Google's exact `consumptionRateHourly` when available.
        # When some SKUs have verified observed rates and others only catalog defaults, keep observed SKUs fixed
        # and absorb the residual on catalog SKUs (falling back to uniform scaling if residual is extreme).
        ccu_raw = cloud.get("ccu") or {}
        balance = ccu_raw.get("currentBalance")
        raw_burn_rate = ccu_raw.get("consumptionRateHourly")
        est_sum = sum(v["est_ccu_per_hr"] for v in active_vms)
        rate_calibrated = bool(
            raw_burn_rate is not None and float(raw_burn_rate) > 0 and est_sum > 0
        )
        raw_rate_f = float(raw_burn_rate) if rate_calibrated else 0.0
        if rate_calibrated:
            obs_sum = sum(v["est_ccu_per_hr"] for v in active_vms if v.get("rate_source") == "observed")
            cat_sum = sum(v["est_ccu_per_hr"] for v in active_vms if v.get("rate_source") != "observed")
            residual = raw_rate_f - obs_sum
            can_split_residual = (obs_sum > 0 and cat_sum > 0 and residual >= 0.05 * cat_sum)
            for v in active_vms:
                base_r = round(v["est_ccu_per_hr"], 2)
                v["base_ccu_per_hr"] = base_r
                if abs(raw_rate_f - est_sum) <= 0.02:
                    v["est_ccu_per_hr"] = base_r
                    if v.get("rate_source") == "catalog":
                        v["rate_source"] = "calibrated"
                elif can_split_residual:
                    if v.get("rate_source") == "observed":
                        v["est_ccu_per_hr"] = base_r
                    else:
                        v["est_ccu_per_hr"] = round(base_r * (residual / cat_sum), 2)
                        v["rate_source"] = "calibrated"
                else:
                    v["est_ccu_per_hr"] = round(base_r * (raw_rate_f / est_sum), 2)
                    if v.get("rate_source") == "catalog":
                        v["rate_source"] = "calibrated"
                v["ccu_rate_calibrated"] = True
                v["est_ccu_burned"] = round((v["uptime_sec"] / 3600.0) * v["est_ccu_per_hr"], 2)
        else:
            for v in active_vms:
                v["base_ccu_per_hr"] = round(v["est_ccu_per_hr"], 2)
                v["ccu_rate_calibrated"] = False
                v["est_ccu_burned"] = round((v["uptime_sec"] / 3600.0) * v["est_ccu_per_hr"], 2)

        # Collect all billable intervals: `(start_ep, end_ep, rate_hr, sess_name, acc_lbl, shape_lbl, tid, ttitle, tprovider, is_active)`
        intervals: list[dict[str, Any]] = []
        for v in active_vms:
            if v["uptime_sec"] > 0:
                intervals.append(
                    {
                        "start": max(0, now_sec - v["uptime_sec"]),
                        "end": now_sec,
                        "rate_hr": v["est_ccu_per_hr"],
                        "name": v["name"],
                        "accelerator": v["accelerator"],
                        "shape": v["shape"],
                        "thread_id": v["thread_id"],
                        "thread_title": v["thread_title"],
                        "thread_provider": v.get("thread_provider") or "",
                        "is_active": True,
                    }
                )

        recent_history: list[dict[str, Any]] = []
        all_history: list[dict[str, Any]] = []
        for h in history_spans:
            if h["endpoint"] and h["endpoint"] in seen_endpoints:
                continue
            if h["name"] in seen_names and not h["terminated_epoch"]:
                continue
            end_ep = h["terminated_epoch"] or h["last_event_epoch"]
            start_ep = h["created_epoch"]
            dur_sec = max(0, end_ep - start_ep) if (end_ep and start_ep and end_ep >= start_ep) else 0
            acc_raw = (h["accelerator"] or "NONE").upper()
            acc_lbl = "CPU" if acc_raw == "NONE" else acc_raw
            shp_norm = normalize_shape(h["machine_shape"])
            shp_lbl = "High-RAM" if shp_norm == "HIGH_RAM" else "Standard"
            est_rate, hist_rate_src = self.cloud_fetcher.get_sku_rate(acc_raw, shp_norm)

            h_ep = h.get("endpoint") or ""
            cr_cands = cr_by_name_all.get(h["name"], [])
            cr_hist: dict[str, Any] | None = None
            if cr_cands:
                ep_matches = [
                    r for r in cr_cands
                    if h_ep and (r.get("endpoint") or "") == h_ep
                ]
                if ep_matches:
                    cr_hist = max(ep_matches, key=lambda r: int(r.get("updated_epoch") or 0))
                elif end_ep > 0 and start_ep > 0:
                    time_matches = []
                    for r in cr_cands:
                        cr_ep = r.get("endpoint") or ""
                        if cr_ep and h_ep and cr_ep != h_ep:
                            continue
                        cr_upd = int(r.get("updated_epoch") or 0)
                        cr_st = int(r.get("started_epoch") or 0)
                        if (start_ep - 300 <= cr_upd <= end_ep + 300) and (cr_st == 0 or cr_st >= start_ep - 300):
                            time_matches.append(r)
                    if time_matches:
                        cr_hist = max(time_matches, key=lambda r: int(r.get("updated_epoch") or 0))

            tid, ttitle, tprovider = resolve_thread(
                sess_name=h["name"],
                cr_rec=cr_hist,
                span_start=start_ep,
                span_end=end_ep,
                span_upload_cids=h.get("upload_cids"),
                span_other_cids=h.get("other_cids"),
                span_upload_paths=h.get("upload_paths"),
                span_other_paths=h.get("other_paths"),
            )
            if h_ep in shared_endpoints:
                tid, ttitle, tprovider = "", "", ""

            if dur_sec > 0:
                intervals.append(
                    {
                        "start": start_ep,
                        "end": end_ep,
                        "rate_hr": est_rate,
                        "name": h["name"],
                        "accelerator": acc_lbl,
                        "shape": shp_lbl,
                        "thread_id": tid,
                        "thread_title": ttitle,
                        "thread_provider": tprovider,
                        "is_active": False,
                    }
                )

            hist_row = {
                "name": h["name"],
                "endpoint": h["endpoint"],
                "accelerator": acc_lbl,
                "shape": shp_lbl,
                "created_epoch": start_ep,
                "ended_epoch": end_ep,
                "duration_sec": dur_sec,
                "est_ccu_per_hr": round(est_rate, 2),
                "rate_source": hist_rate_src,
                "est_ccu_burned": round((dur_sec / 3600.0) * est_rate, 2),
                "exec_count": h["exec_count"],
                "file_ops": h["file_ops"],
                "drive_mounted": h["drive_mounted"],
                "reason": h["term_reason"] or "ended",
                "run_id": (cr_hist.get("run_id") or "") if cr_hist else "",
                "attempt": int(cr_hist.get("attempt") or 1) if cr_hist else 1,
                "run_phase": (cr_hist.get("phase") or "") if cr_hist else "",
                "sync_mode": (cr_hist.get("sync_mode") or "") if cr_hist else "",
                "gdrive_path": (cr_hist.get("gdrive_path") or "") if cr_hist else "",
                "gdrive_synced": cr_hist.get("gdrive_synced") if cr_hist else None,
                "rclone_pulled": cr_hist.get("rclone_pulled") if cr_hist else None,
                "rclone_push_error": (cr_hist.get("rclone_push_error") or "") if cr_hist else "",
                "host_pulled_seq": int(cr_hist.get("host_pulled_seq") or 0) if cr_hist else 0,
                "gdrive_synced_seq": int(cr_hist.get("gdrive_synced_seq") or 0) if cr_hist else 0,
                "synced_files": int(cr_hist.get("synced_files") or 0) if cr_hist else 0,
                "synced_bytes": int(cr_hist.get("synced_bytes") or 0) if cr_hist else 0,
                "exit_code": cr_hist.get("exit_code") if cr_hist else None,
                "vm_released": cr_hist.get("vm_released") if cr_hist else None,
                "grab_round": int(cr_hist.get("grab_round") or 0) if cr_hist else 0,
                "run_error": (
                    (cr_hist.get("last_error") or cr_hist.get("rclone_push_error") or "")
                    if (
                        cr_hist
                        and (
                            str(cr_hist.get("phase") or "").startswith("FAIL")
                            or cr_hist.get("rclone_push_error")
                        )
                    )
                    else ""
                ),
                "thread_id": tid,
                "thread_title": ttitle,
                "thread_provider": tprovider,
            }
            all_history.append(hist_row)
            if cutoff == 0 or (end_ep > 0 and end_ep >= cutoff):
                recent_history.append(hist_row)
        recent_history.sort(key=lambda x: x["ended_epoch"], reverse=True)
        all_history.sort(key=lambda x: x["ended_epoch"], reverse=True)
        latest_history_ended_epoch = max((x["ended_epoch"] for x in all_history), default=0)

        # Aggregate windowed & all-time CCU usage by thread, by provider, by SKU, and per timeline bucket
        win_ccu_active = 0.0
        win_ccu_hist = 0.0
        all_ccu_total = 0.0

        thread_ccu_acc: dict[str, dict[str, Any]] = {}
        sku_ccu_acc: dict[str, dict[str, Any]] = {}
        provider_ccu_acc: dict[str, dict[str, Any]] = {
            provider: {"win_ccu": 0.0, "all_ccu": 0.0, "burn_rate_hourly": 0.0, "active_gpus": 0}
            for provider in ("subscription", "vertex", "aistudio", "codex", "deepseek", "unattributed")
        }
        for v in active_vms:
            pk = v.get("thread_provider") or ""
            pk_key = pk if pk in provider_ccu_acc else "unattributed"
            provider_ccu_acc[pk_key]["active_gpus"] += 1
            provider_ccu_acc[pk_key]["burn_rate_hourly"] += float(v["est_ccu_per_hr"])

        ccu_buckets: list[dict[str, Any]] = [
            {"ts": timeline_start + i * bucket_sec, "ccu": 0.0, "by_owner": {}}
            for i in range(num_buckets)
        ]

        for iv in intervals:
            s_ep = iv["start"]
            e_ep = iv["end"]
            if e_ep <= s_ep:
                continue
            rate_hr = float(iv["rate_hr"])
            all_dur = e_ep - s_ep
            all_c = (all_dur / 3600.0) * rate_hr
            all_ccu_total += all_c

            w_start = max(s_ep, cutoff) if cutoff > 0 else s_ep
            w_dur = max(0, e_ep - w_start)
            win_c = (w_dur / 3600.0) * rate_hr
            if iv["is_active"]:
                win_ccu_active += win_c
            else:
                win_ccu_hist += win_c

            t_prov = iv.get("thread_provider") or ""
            p_key = t_prov if t_prov in provider_ccu_acc else "unattributed"
            provider_ccu_acc[p_key]["win_ccu"] += win_c
            provider_ccu_acc[p_key]["all_ccu"] += all_c

            owner_key = (
                f"{t_prov}:{iv['thread_id']}"
                if (iv["thread_id"] and t_prov)
                else (iv["thread_id"] or f"__sess__:{iv['name']}")
            )
            owner_title = iv["thread_title"] or f"[{iv['name']}]"
            t_acc = thread_ccu_acc.setdefault(
                owner_key,
                {
                    "thread_id": iv["thread_id"],
                    "provider": t_prov,
                    "title": owner_title,
                    "active_gpus": 0,
                    "burn_rate_hourly": 0.0,
                    "win_ccu": 0.0,
                    "all_ccu": 0.0,
                    "win_hours": 0.0,
                    "all_hours": 0.0,
                },
            )
            if iv["is_active"]:
                t_acc["active_gpus"] += 1
                t_acc["burn_rate_hourly"] += rate_hr
            t_acc["win_ccu"] += win_c
            t_acc["all_ccu"] += all_c
            t_acc["win_hours"] += w_dur / 3600.0
            t_acc["all_hours"] += all_dur / 3600.0

            sku_key = f"{iv['accelerator']} ({iv['shape']})" if iv["shape"] == "High-RAM" else iv["accelerator"]
            s_acc = sku_ccu_acc.setdefault(
                sku_key,
                {
                    "sku": sku_key,
                    "accelerator": iv["accelerator"],
                    "shape": iv["shape"],
                    "active_count": 0,
                    "burn_rate_hourly": 0.0,
                    "win_ccu": 0.0,
                    "all_ccu": 0.0,
                    "win_hours": 0.0,
                },
            )
            if iv["is_active"]:
                s_acc["active_count"] += 1
                s_acc["burn_rate_hourly"] += rate_hr
            s_acc["win_ccu"] += win_c
            s_acc["all_ccu"] += all_c
            s_acc["win_hours"] += w_dur / 3600.0

            # Distribute across overlapping timeline buckets
            if e_ep > timeline_start:
                b_first = max(0, (max(s_ep, timeline_start) - timeline_start) // bucket_sec)
                b_last = min(num_buckets - 1, (e_ep - timeline_start) // bucket_sec)
                for bi in range(b_first, b_last + 1):
                    bs = timeline_start + bi * bucket_sec
                    be = bs + bucket_sec
                    ov = min(e_ep, be) - max(s_ep, bs)
                    if ov > 0:
                        bc = (ov / 3600.0) * rate_hr
                        ccu_buckets[bi]["ccu"] += bc
                        by_o = ccu_buckets[bi]["by_owner"]
                        by_o[owner_key] = by_o.get(owner_key, 0.0) + bc

        win_ccu_total = win_ccu_active + win_ccu_hist

        by_thread_ccu = sorted(
            [
                {
                    "key": k,
                    "thread_id": v["thread_id"],
                    "provider": v["provider"],
                    "title": v["title"],
                    "active_gpus": v["active_gpus"],
                    "burn_rate_hourly": round(v["burn_rate_hourly"], 2),
                    "win_ccu": round(v["win_ccu"], 2),
                    "all_ccu": round(v["all_ccu"], 2),
                    "win_hours": round(v["win_hours"], 2),
                    "all_hours": round(v["all_hours"], 2),
                    "share": round(v["win_ccu"] / win_ccu_total, 4) if win_ccu_total > 0 else 0.0,
                }
                for k, v in thread_ccu_acc.items()
                if v["win_ccu"] > 0 or v["active_gpus"] > 0 or (cutoff == 0 and v["all_ccu"] > 0)
            ],
            key=lambda x: (x["win_ccu"], x["burn_rate_hourly"], x["all_ccu"]),
            reverse=True,
        )

        by_provider_ccu = {
            pk: {
                "win_ccu": round(pv["win_ccu"], 2),
                "all_ccu": round(pv["all_ccu"], 2),
                "burn_rate_hourly": round(pv["burn_rate_hourly"], 2),
                "active_gpus": pv["active_gpus"],
                "share": round(pv["win_ccu"] / win_ccu_total, 4) if win_ccu_total > 0 else 0.0,
            }
            for pk, pv in provider_ccu_acc.items()
        }

        by_sku_ccu = sorted(
            [
                {
                    "sku": v["sku"],
                    "accelerator": v["accelerator"],
                    "shape": v["shape"],
                    "active_count": v["active_count"],
                    "burn_rate_hourly": round(v["burn_rate_hourly"], 2),
                    "win_ccu": round(v["win_ccu"], 2),
                    "all_ccu": round(v["all_ccu"], 2),
                    "win_hours": round(v["win_hours"], 2),
                    "share": round(v["win_ccu"] / win_ccu_total, 4) if win_ccu_total > 0 else 0.0,
                }
                for v in sku_ccu_acc.values()
                if v["win_ccu"] > 0 or v["active_count"] > 0 or (cutoff == 0 and v["all_ccu"] > 0)
            ],
            key=lambda x: (x["win_ccu"], x["burn_rate_hourly"]),
            reverse=True,
        )

        # Attach per-thread CCU stats onto `threads`
        t_ccu_map = {item["key"]: item for item in by_thread_ccu if item["thread_id"]}
        for t_prov, t in tagged_threads:
            lookup_key = f"{t_prov}:{t['id']}" if t_prov else t["id"]
            tc = t_ccu_map.get(lookup_key) or t_ccu_map.get(t["id"])
            if tc:
                t["colab_ccu"] = {
                    "burn_rate_hourly": tc["burn_rate_hourly"],
                    "win_ccu": tc["win_ccu"],
                    "all_ccu": tc["all_ccu"],
                    "win_hours": tc["win_hours"],
                    "share": tc["share"],
                }
            else:
                all_acc = thread_ccu_acc.get(lookup_key) or thread_ccu_acc.get(t["id"])
                t["colab_ccu"] = {
                    "burn_rate_hourly": 0.0,
                    "win_ccu": 0.0,
                    "all_ccu": round(all_acc["all_ccu"], 2) if all_acc else 0.0,
                    "win_hours": 0.0,
                    "share": 0.0,
                }

        # Format CCU timeline series & buckets
        top_owners = [x["key"] for x in by_thread_ccu[:6]]
        owner_labels = {x["key"]: x["title"] for x in by_thread_ccu}
        for cb in ccu_buckets:
            cb["ccu"] = round(cb["ccu"], 2)
            raw_bo = cb["by_owner"]
            clean_bo: dict[str, float] = {}
            other_c = 0.0
            for ok, ov in raw_bo.items():
                if ok in top_owners:
                    clean_bo[ok] = round(ov, 2)
                else:
                    other_c += ov
            if other_c > 0:
                clean_bo["__other__"] = round(other_c, 2)
            cb["by_owner"] = clean_bo

        # Ledger-based ground-truth observed CCU delta & balance sparkline
        if balance is not None and cloud.get("fetched_at"):
            self.cloud_fetcher.record_ledger_point(
                ts=int(cloud["fetched_at"]),
                balance=float(balance),
                rate=float(raw_burn_rate or 0.0),
                vms_count=len(active_vms),
            )
        ledger_pts = self.cloud_fetcher.read_ledger()
        observed_burned = 0.0
        observed_span_sec = 0
        win_pts = [p for p in ledger_pts if cutoff == 0 or int(p.get("ts") or 0) >= cutoff]
        if len(win_pts) >= 2:
            observed_span_sec = max(0, int(win_pts[-1]["ts"]) - int(win_pts[0]["ts"]))
            for idx in range(1, len(win_pts)):
                diff_b = float(win_pts[idx - 1]["balance"]) - float(win_pts[idx]["balance"])
                if diff_b > 0:
                    observed_burned += diff_b

        peak_bal = max(
            [float(p["balance"]) for p in ledger_pts] + ([float(balance)] if balance is not None else [0.0])
        )
        # Reference tier cap for visual gauge (standard Colab tiers: 100, 500, 1000, 2500, 5000 CCU)
        tier_cap = 500.0
        for cap_cand in (100.0, 500.0, 1000.0, 2500.0, 5000.0, 10000.0):
            if peak_bal <= cap_cand:
                tier_cap = cap_cand
                break
        else:
            tier_cap = max(peak_bal, 5000.0)

        burn_rate = raw_burn_rate
        if burn_rate is None and active_vms:
            burn_rate = round(sum(v["est_ccu_per_hr"] for v in active_vms), 2)
        burn_rate_f = round(float(burn_rate), 2) if burn_rate is not None else 0.0
        runway_hours = (
            round(float(balance) / burn_rate_f, 1)
            if (balance is not None and burn_rate_f > 0)
            else None
        )

        vram_used_sum = sum(float(v["vram_used_mib"] or 0) for v in active_vms)
        vram_total_sum = sum(float(v["vram_total_mib"] or 0) for v in active_vms)
        utils = [float(v["gpu_util_pct"]) for v in active_vms if v["gpu_util_pct"] is not None]
        avg_gpu_util = round(sum(utils) / len(utils), 1) if utils else None

        sku_counts: dict[str, int] = {}
        for v in active_vms:
            key = f"{v['accelerator']} ({v['shape']})" if v["shape"] == "High-RAM" else v["accelerator"]
            sku_counts[key] = sku_counts.get(key, 0) + 1

        spark_src = win_pts if len(win_pts) >= 2 else ledger_pts[-40:]
        if len(spark_src) <= 40:
            sampled_pts = spark_src
        else:
            sampled_pts = [
                spark_src[min(len(spark_src) - 1, round(i * (len(spark_src) - 1) / 39))]
                for i in range(40)
            ]
        spark_vals = [round(float(p["balance"]), 2) for p in sampled_pts]
        spark_span_sec = (
            max(0, int(sampled_pts[-1]["ts"]) - int(sampled_pts[0]["ts"]))
            if len(sampled_pts) >= 2
            else 0
        )

        # Build unified 6-stage agent Colab GPU lifecycle jobs (`colab-run` states + fallback live `colab-cli` VMs)
        vm_by_ep = {v["endpoint"]: v for v in active_vms if v.get("endpoint")}
        vm_by_name = {v["name"]: v for v in active_vms if v.get("name") and v["name"] != "?"}
        hist_by_ep = {h["endpoint"]: h for h in all_history if h.get("endpoint")}
        all_pids = ps_info.get("all_pids") or set()
        agent_jobs_all: list[dict[str, Any]] = []
        covered_vm_keys: set[str] = set()
        all_cr_records = list(cr_states.values()) + cr_history
        known_owners = {
            (str(r.get("session") or ""), str(r.get("run_id") or ""))
            for r in all_cr_records
            if r.get("session") and r.get("run_id")
        }
        extra_state_dirs = [str(r.get("source_dir") or "") for r in all_cr_records if r.get("source_dir")]
        parallel = _parallel_tasks(
            self._candidate_colab_run_state_dirs(extra_state_dirs),
            now_sec,
            known_owners=known_owners,
            index_cache=self._parallel_index_cache,
            dir_cache=self._parallel_dir_cache,
            cache_lock=self._lock,
        )

        runner_logs_inspected = 0
        for cr_rec in all_cr_records:
            sname = cr_rec["session"]
            run_id = str(cr_rec.get("run_id") or "")
            is_latest = bool(cr_rec.get("is_latest_for_session", True))
            cr_ep = cr_rec.get("endpoint") or ""
            cr_phase = (cr_rec.get("phase") or "").upper()
            matched_vm: dict[str, Any] | None = None
            if is_latest:
                if cr_ep:
                    matched_vm = vm_by_ep.get(cr_ep)
                elif cr_phase in ("INITIALIZING", "GRABBING_GPU", "BOOTSTRAPPING", "RUNNING") or (
                    cr_phase in ("FAILED_HELD_WARM", "SUCCEEDED_HELD_WARM") and not cr_rec.get("vm_released")
                ):
                    matched_vm = vm_by_name.get(sname)

            runner_list = ((ps_info.get("runners_by_session") or {}).get(sname, [])) if is_latest else []
            ka_list = ((ps_info.get("keepalives_by_session") or {}).get(sname, [])) if is_latest else []
            upload_list = ((ps_info.get("uploads_by_session") or {}).get(sname, [])) if is_latest else []
            reaper_list = ((ps_info.get("warm_reapers_by_session") or {}).get(sname, [])) if is_latest else []

            hb_cand = task_hb.get(sname) if is_latest else None
            if is_latest and hb_cand is None and cr_rec.get("repo_root"):
                hb_cand = task_hb.get("__hint__:all_in_one")

            cr_st = int(cr_rec.get("started_epoch") or 0)
            cr_upd = int(cr_rec.get("updated_epoch") or 0)
            cr_fin = int(cr_rec.get("finished_epoch") or 0)

            hb_for_run: dict[str, Any] | None = None
            if hb_cand and cr_phase in ("INITIALIZING", "GRABBING_GPU", "BOOTSTRAPPING", "RUNNING"):
                min_hb_ep = (cr_st - 60) if cr_st > 0 else (cr_upd - 600)
                if hb_cand["mtime"] >= min_hb_ep:
                    hb_for_run = hb_cand

            runner_hints: dict[str, Any] = {}
            if cr_rec.get("log_file") and (is_latest or run_id) and runner_logs_inspected < _MAX_RUN_LOG_CACHE:
                runner_logs_inspected += 1
                runner_hints = self._inspect_runner_log_file(
                    cr_rec["log_file"],
                    min_epoch=cr_st or cr_upd,
                    run_id=run_id,
                )

            tid = ""
            ttitle = ""
            tprovider = ""
            external_owner = launch_owner(sname, cr_st)
            if external_owner is not None:
                tid, ttitle, tprovider = external_owner
            elif matched_vm and matched_vm.get("thread_id"):
                tid = matched_vm["thread_id"]
                ttitle = matched_vm.get("thread_title") or ""
                tprovider = matched_vm.get("thread_provider") or ""
            else:
                proc_cids = [
                    k["cid"]
                    for k in (runner_list + ka_list + upload_list + reaper_list)
                    if k.get("cid")
                ]
                for pcid in proc_cids:
                    ent = _pick_entry_by_cid(pcid, sname, cr_st or cr_upd, now_sec)
                    if ent:
                        tid, ttitle, tprovider = ent["id"], ent["title"], ent.get("provider") or ""
                        break
                if not tid and hb_for_run and hb_for_run.get("cid"):
                    ent = _pick_entry_by_cid(hb_for_run["cid"], sname, cr_st or cr_upd, now_sec)
                    if ent:
                        tid, ttitle, tprovider = ent["id"], ent["title"], ent.get("provider") or ""
                if not tid:
                    in_prog = bool(is_latest and cr_phase in ("INITIALIZING", "GRABBING_GPU", "BOOTSTRAPPING", "RUNNING"))
                    sp_start = cr_st or cr_upd
                    sp_end = now_sec if (matched_vm or in_prog) else max(sp_start, cr_fin or cr_upd)
                    cr_paths = [p_str for p_str in (cr_rec.get("repo_root") or "", cr_rec.get("local_out") or "") if p_str]
                    tid, ttitle, tprovider = resolve_thread(
                        sess_name=sname,
                        cr_rec=cr_rec,
                        span_start=sp_start,
                        span_end=sp_end,
                        span_other_paths=cr_paths or None,
                    )

            # Estimate CCU/hr & burned CCU
            if matched_vm:
                job_ccu_rate = float(matched_vm.get("est_ccu_per_hr") or 0.0)
                job_ccu_burned = float(matched_vm.get("est_ccu_burned") or 0.0)
            else:
                h_row = hist_by_ep.get(cr_ep) if cr_ep else None
                if h_row:
                    job_ccu_rate = float(h_row.get("est_ccu_per_hr") or 0.0)
                    job_ccu_burned = float(h_row.get("est_ccu_burned") or 0.0)
                else:
                    acc_for_rate = cr_rec.get("allocated_accelerator") or ""
                    shp_for_rate = cr_rec.get("allocated_shape") or "STANDARD"
                    if cr_rec.get("allocated_ccu_hr_est") is not None:
                        job_ccu_rate = float(cr_rec["allocated_ccu_hr_est"])
                    elif acc_for_rate:
                        job_ccu_rate, _ = self.cloud_fetcher.get_sku_rate(acc_for_rate, shp_for_rate)
                    else:
                        job_ccu_rate = 0.0
                    dur_for_ccu = int(cr_rec.get("elapsed_sec") or cr_rec.get("manifest_elapsed_sec") or 0)
                    if dur_for_ccu <= 0 and cr_st > 0 and (cr_fin or cr_upd) >= cr_st:
                        dur_for_ccu = (cr_fin or cr_upd) - cr_st
                    if cr_phase == "DRY_RUN_OK":
                        job_ccu_rate = 0.0
                        job_ccu_burned = 0.0
                    elif cr_phase in ("ALLOCATION_FAILED", "INITIALIZING", "GRABBING_GPU") and not cr_rec.get("allocated_gpu"):
                        job_ccu_burned = 0.0
                    else:
                        job_ccu_burned = round((dur_for_ccu / 3600.0) * job_ccu_rate, 2) if (dur_for_ccu > 0 and job_ccu_rate > 0) else 0.0

            job = self._build_colab_run_job(
                cr_rec=cr_rec,
                vm=matched_vm,
                runner_list=runner_list,
                ka_list=ka_list,
                upload_list=upload_list,
                reaper_list=reaper_list,
                all_pids=all_pids,
                us_tunnel_online=ps_info["us_tunnel_online"],
                hb=hb_for_run,
                runner_hints=runner_hints,
                cloud_available=bool(cloud["available"]),
                now_sec=now_sec,
                thread_tuple=(tid, ttitle, tprovider),
                est_ccu_per_hr=job_ccu_rate,
                est_ccu_burned=job_ccu_burned,
                in_session_store=(sname in session_store_names if has_local_store else None),
            )
            children = parallel.get((sname, run_id))
            if children:
                progress = runner_hints.get("training_progress") or _owner_local_progress(
                    job["local_out"],
                    min_epoch=cr_st or cr_upd,
                    json_cache=self._owner_progress_cache,
                    cache_lock=self._lock,
                )
                sync = "pending"
                if job["sync_issue"]:
                    sync = "error"
                elif job["host_pulled_seq"] > job["gdrive_synced_seq"]:
                    sync = "local"
                elif job["gdrive_synced_seq"]:
                    sync = "drive"
                owner_base = os.path.basename(str(job["local_out"] or "").rstrip("/\\"))
                owner_name = (
                    progress.get("name")
                    or (redact_secrets(owner_base)[:96] if owner_base else "")
                    or sname
                )
                owner_vm_dead = bool(job.get("vm_released")) or (
                    matched_vm is None
                    and (not job["is_live"] or job["overall_state"] in ("ended", "failed", "lost"))
                )
                resolved_children: list[dict[str, Any]] = []
                for child in children:
                    c_copy = dict(child)
                    if owner_vm_dead and c_copy["phase"] in ("running", "pending", "stale"):
                        c_copy["phase"] = "lost"
                    resolved_children.append(c_copy)
                job["tasks"] = [
                    {
                        "role": "owner",
                        "run_id": run_id,
                        "phase": job["overall_state"],
                        "name": owner_name,
                        "step": progress.get("step"),
                        "sync": sync,
                        "updated_epoch": cr_upd or cr_st,
                    },
                    *resolved_children,
                ]
            agent_jobs_all.append(job)

            if matched_vm is not None:
                vm_key = matched_vm.get("endpoint") or f"name:{matched_vm.get('name')}"
                covered_vm_keys.add(vm_key)
                matched_vm["stages"] = job["stages"]
                if children:
                    matched_vm["tasks"] = [dict(t) for t in job["tasks"]]
                matched_vm["colab_run"] = {
                    "run_id": job["run_id"],
                    "attempt": job["attempt"],
                    "phase": job["phase"],
                    "substep": job["substep"],
                    "effective_phase": job["effective_phase"],
                    "overall_state": job["overall_state"],
                    "overall_label": job["overall_label"],
                    "current_step": job["current_step"],
                    "sync_mode": job["sync_mode"],
                    "gdrive_path": job["gdrive_path"],
                    "local_out": job["local_out"],
                    "gpu_tier": job["gpu_tier"],
                    "gpu_ladder": job["gpu_ladder"],
                    "grab_round": job["grab_round"],
                    "last_grab_results": job["last_grab_results"],
                    "vm_sync_seq": job["vm_sync_seq"],
                    "host_pulled_seq": job["host_pulled_seq"],
                    "gdrive_synced_seq": job["gdrive_synced_seq"],
                    "synced_files": job["synced_files"],
                    "synced_bytes": job["synced_bytes"],
                    "synced_bytes_label": job["synced_bytes_label"],
                    "gdrive_synced": job["gdrive_synced"],
                    "rclone_push_error": job["rclone_push_error"],
                    "last_gdrive_sync_local": job["last_gdrive_sync_local"],
                    "reaper_remaining_sec": job["reaper_remaining_sec"],
                    "exit_code": job["exit_code"],
                    "sync_issue": job["sync_issue"],
                    "stage_durations_sec": job["stage_durations_sec"],
                }

        for vm in active_vms:
            vm_key = vm.get("endpoint") or f"name:{vm.get('name')}"
            if vm_key in covered_vm_keys:
                continue
            cli_job = self._build_cli_vm_job(vm, us_tunnel_online=ps_info["us_tunnel_online"], now_sec=now_sec)
            vm["stages"] = cli_job["stages"]
            agent_jobs_all.append(cli_job)

        agent_jobs_all.sort(
            key=lambda j: (
                j["is_live"] and not any(stage["status"] == "failed" for stage in j["stages"]),
                max(int(j.get("updated_epoch") or 0), int(j.get("finished_epoch") or 0), int(j.get("started_epoch") or 0)),
            ),
            reverse=True,
        )
        agent_jobs_window = [
            j
            for j in agent_jobs_all
            if j["is_live"]
            or cutoff == 0
            or max(int(j.get("updated_epoch") or 0), int(j.get("finished_epoch") or 0), int(j.get("started_epoch") or 0)) >= cutoff
        ]

        live_jobs_count = sum(1 for j in agent_jobs_all if j["is_live"])
        grabbing_count = sum(1 for j in agent_jobs_all if j["is_live"] and j["overall_state"] == "grabbing")
        bootstrapping_count = sum(1 for j in agent_jobs_all if j["is_live"] and j["overall_state"] == "bootstrapping")
        running_jobs_count = sum(1 for j in agent_jobs_all if j["is_live"] and j["overall_state"] == "running")
        teardown_count = sum(1 for j in agent_jobs_all if j["is_live"] and j["overall_state"] == "teardown")
        warm_hold_count = sum(1 for j in agent_jobs_all if j["is_live"] and j["overall_state"] == "hold")
        a100_hm_used = sum(
            1 for v in active_vms
            if v.get("accelerator") == "A100" and v.get("shape") == "High-RAM"
        )

        res = {
            "installed": resolve_colab_python() is not None,
            "cloud_available": cloud["available"],
            "fetching": cloud["fetching"],
            "fetched_at": cloud["fetched_at"],
            "error": cloud["error"],
            "us_tunnel_online": ps_info["us_tunnel_online"],
            "ccu": {
                "balance": round(float(balance), 2) if balance is not None else None,
                "tier_reference_cap": round(max(tier_cap, peak_bal), 2),
                "peak_observed_balance": round(peak_bal, 2) if peak_bal > 0 else None,
                "burn_rate_hourly": burn_rate_f,
                "daily_projected_ccu": round(burn_rate_f * 24.0, 1),
                "runway_hours": runway_hours,
                "win_used_ccu": round(win_ccu_total, 2),
                "win_active_ccu": round(win_ccu_active, 2),
                "win_hist_ccu": round(win_ccu_hist, 2),
                "all_used_ccu": round(all_ccu_total, 2),
                "observed_burned_ccu": round(observed_burned, 2),
                "observed_span_sec": observed_span_sec,
                "balance_sparkline": spark_vals,
                "balance_sparkline_span_sec": spark_span_sec,
                "balance_start": spark_vals[0] if spark_vals else None,
                "learned_sku_rates": self.cloud_fetcher.get_learned_sku_rates(),
                "assignments_count": int(ccu_raw.get("assignmentsCount") or len(active_vms)),
                "eligible_gpus": ccu_raw.get("eligibleGpus") or [],
                "eligible_tpus": ccu_raw.get("eligibleTpus") or [],
                "by_thread": by_thread_ccu,
                "by_provider": by_provider_ccu,
                "by_sku": by_sku_ccu,
                "timeline": {
                    "bucket_seconds": bucket_sec,
                    "series": [{"id": ok, "title": owner_labels.get(ok, ok)} for ok in top_owners],
                    "buckets": ccu_buckets,
                },
            },
            "fleet": {
                "active_count": len(active_vms),
                "slots_used": len(active_vms),
                "slots_limit": 5,
                "a100_hm_used": a100_hm_used,
                "a100_hm_limit": 2,
                "sku_breakdown": sku_counts,
                "avg_gpu_util_pct": avg_gpu_util,
                "vram_used_mib": round(vram_used_sum, 1),
                "vram_total_mib": round(vram_total_sum, 1),
                "agent_jobs_live_count": live_jobs_count,
                "grabbing_count": grabbing_count,
                "bootstrapping_count": bootstrapping_count,
                "running_count": running_jobs_count,
                "teardown_count": teardown_count,
                "warm_hold_count": warm_hold_count,
            },
            "active_vms": active_vms,
            "agent_jobs": agent_jobs_window[:100],
            "agent_jobs_total_count": len(agent_jobs_window),
            "agent_jobs_all": agent_jobs_all[:200],
            "agent_jobs_all_count": len(agent_jobs_all),
            "history": recent_history[:200],
            "history_total_count": len(recent_history),
            "history_all": all_history[:200],
            "history_all_count": len(all_history),
            "latest_history_ended_epoch": latest_history_ended_epoch,
        }
        with self._lock:
            self._last_snapshot = res
        return res

    def get_cached_snapshot(self) -> dict[str, Any] | None:
        with self._lock:
            return self._last_snapshot
