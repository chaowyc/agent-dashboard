"""Read-only Dashboard projection of the local MCP bridge event database."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import threading
import time
from collections import OrderedDict
from concurrent.futures import Future
from contextlib import closing
from pathlib import Path

from .utils import resolve_default_data_dir
from .utils.redact import redact_all_text


def _resolve_default_db() -> Path:
    return Path(resolve_default_data_dir()) / "mcp_bridge" / "bridge.db"


DEFAULT_DB = _resolve_default_db()
PROVIDERS = ("gemini-desktop", "agy-cli", "codex", "deepseek")
DIRECTIONS = frozenset((s, t) for s in PROVIDERS for t in PROVIDERS if s != t)
HANDOFF_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._:-]{1,95}")
PAGE_SIZE = 50
EVENT_LIMIT = 200
NEXT_STEPS = {
    "queued": "等待桥接服务投递。",
    "dispatched": "桥已发出，目标尚未确认。可核对目标会话。",
    "acknowledged": "目标已收，等待进一步的执行记录。",
    "running": "可在目标会话核对进度，等待终态回执。",
    "completed": "核对目标产出及结果引用。",
    "failed": "检查失败事件的来源和证据，再核对目标或适配器。",
    "conflict": "同一次尝试出现互斥终态，请核对目标回执。",
}

# The coordinator's materialized status can include source/bridge events or
# other attempts. Only a receipt from the addressed target (instance or its
# adapter) can confirm target progress. Bridge rejections precede dispatch.
_PROJECTION = """
WITH addressed AS (
    SELECT h.id, h.source_id, h.target_id, h.created_at, h.observed_at, h.current_attempt_id, h.attention_acked_at,
           dashboard_title(h.id, h.title, {goal}, {explicit}) AS title,
           COALESCE({pair_source}src.provider, substr(h.source_id, 1, instr(h.source_id || ':', ':') - 1)) AS source_provider,
           COALESCE({pair_target}tgt.provider, substr(h.target_id, 1, instr(h.target_id || ':', ':') - 1)) AS target_provider
    FROM handoffs h {pair_join}
    LEFT JOIN endpoints src ON src.id = h.source_id
    LEFT JOIN endpoints tgt ON tgt.id = h.target_id
    {where}
), receipts AS (
    SELECT h.*,
           MIN(CASE WHEN e.kind = 'dispatched' AND e.producer LIKE 'bridge:%' THEN e.received_at END) AS sent_at,
           MIN(CASE WHEN e.kind = 'acknowledged' AND {target} THEN e.received_at END) AS ack_at,
           MAX(CASE WHEN e.kind = 'running' AND {target} THEN 1 ELSE 0 END) AS running,
           MAX(CASE WHEN e.kind = 'completed' AND {target} THEN 1 ELSE 0 END) AS completed,
           MAX(CASE WHEN e.kind = 'failed' AND {target} THEN 1 ELSE 0 END) AS failed,
           MAX(CASE WHEN e.kind = 'failed' AND e.producer = 'bridge:adapter'
                    AND e.evidence_ref IN ('unsupported-direction', 'unsupported-provider')
                    THEN 1 ELSE 0 END) AS rejected,
           MAX(e.seq) AS last_event
    FROM addressed h
    LEFT JOIN handoff_events e ON e.handoff_id = h.id AND e.attempt_id = h.current_attempt_id
    GROUP BY h.id
), progress AS (
    SELECT *, CASE WHEN completed AND (failed OR rejected) THEN 'conflict'
                   WHEN completed THEN 'completed' WHEN failed OR rejected THEN 'failed'
                   WHEN running THEN 'running' WHEN ack_at IS NOT NULL THEN 'acknowledged'
                   WHEN sent_at IS NOT NULL THEN 'dispatched' ELSE 'queued' END AS status
    FROM receipts
)
"""
_TARGET = "e.producer IN ('target:' || h.target_id, 'target:' || h.target_provider)"
_EVENT_FIELDS = "event_id, handoff_id, attempt_id, producer, kind, occurred_at, received_at, evidence_ref"


class BridgeError(Exception):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status = status
        self.payload = {"ok": False, "error": code, "message": message}


def _warning(code, message, source_id=None):
    return {"code": code, "message": message, "source_id": source_id}


def _snapshot(data, now, observed_at, warnings, state=None):
    state = state or ("partial" if warnings else "ok")
    content = json.dumps([data, state, warnings], sort_keys=True, separators=(",", ":"))
    return {"schema_version": 1, "revision": hashlib.sha256(content.encode()).hexdigest()[:20],
            "generated_at": now, "observed_at": observed_at, "state": state, "data": data, "warnings": warnings}


def _empty_data(page):
    return {"endpoints": [], "routes": [], "handoffs": [], "attention": [], "attention_page": page,
            "page_size": PAGE_SIZE, "metrics": {"attention_count": 0, "capability_declared_count": 0,
            "capability_verified_count": 0, "capability_total_count": len(DIRECTIONS),
            "window_24h_total": 0, "window_24h_by_status": {}}}


def _display_title(hid, title, goal, explicit):
    title = (title or "").strip()
    if not title or explicit == 0 or (explicit is None and goal is None):
        return hid
    lines = (goal or "").strip().splitlines()
    first_line = lines[0].strip() if lines else ""
    if title == first_line:
        return hid
    # Legacy rows have no provenance flag and can contain a clipped first line.
    prefix = title.removesuffix("…").removesuffix("...").rstrip()
    if (explicit is None or prefix != title) and first_line.startswith(prefix):
        return hid
    return redact_all_text(title)


def _projection(conn, where=""):
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(handoffs)")}
    has_pair = "pair_id" in columns
    return _PROJECTION.format(
        explicit="h.title_explicit IS 1" if "title_explicit" in columns else "NULL",
        goal="h.goal" if "goal" in columns else "NULL",
        pair_join="LEFT JOIN pairs p ON p.pair_id = h.pair_id" if has_pair else "",
        pair_source="p.source_provider, " if has_pair else "",
        pair_target="p.target_provider, " if has_pair else "",
        target=_TARGET, where=where)


def _provider(endpoint_id, providers):
    return providers.get(endpoint_id, endpoint_id.partition(":")[0])


def _route(row, routes):
    src, tgt = row["source_id"], row["target_id"]
    return routes.get((src, tgt)) or routes.get((row["source_provider"], row["target_provider"]))


def _summary(row, now, timeout, route):
    status = row["status"]
    since = reason = None
    if row["attention_acked_at"] is None:
        if status in ("conflict", "failed"):
            reason = "conflicting_terminal_events" if status == "conflict" else (
                "dispatch_rejected" if row["rejected"] else "target_failed")
            since = row["observed_at"]
        elif status in ("queued", "dispatched"):
            start = row["sent_at"] if status == "dispatched" else row["created_at"]
            expects_receipt = not route or route["proof_level"] != "dispatch"
            if now - start >= timeout and (status == "queued" or expects_receipt):
                reason = "queue_timeout" if status == "queued" else "ack_timeout"
                since = start
    return {"id": row["id"], "source_id": row["source_id"], "target_id": row["target_id"],
            "source_provider": row["source_provider"], "target_provider": row["target_provider"],
            "title": row["title"], "status": status, "observed_at": row["observed_at"],
            "created_at": row["created_at"], "current_attempt_id": row["current_attempt_id"],
            "needs_attention": bool(reason), "attention_reason": reason, "attention_since": since,
            "last_event": row["last_event"]}


def _read_routes(conn):
    rows = conn.execute("SELECT source_id, target_id, capability, reason, verified_at, proof_level "
                        "FROM routes ORDER BY source_id, target_id")
    routes = {}
    for row in rows:
        route = dict(row)
        route["reason"] = redact_all_text(route["reason"])
        routes[(row["source_id"], row["target_id"])] = route
    return routes


class MCPBridge:
    def __init__(self, db_path=None, *, clock=time.time, ack_timeout_sec=60):
        if db_path is None:
            db_env = os.environ.get("MCP_BRIDGE_DB")
            data_dir = os.environ.get("MCP_BRIDGE_DATA_DIR")
            if db_env:
                db_path = Path(db_env).expanduser()
            elif data_dir:
                db_path = Path(data_dir).expanduser() / "bridge.db"
            else:
                db_path = DEFAULT_DB
        self.path = Path(db_path)
        self.clock = clock
        self.ack_timeout = ack_timeout_sec
        self._lock = threading.Lock()
        self._inflight = {}
        self._cache = OrderedDict()

    def overview(self, attention_page=1):
        return self._read(("overview", attention_page))

    def handoff(self, handoff_id):
        if not HANDOFF_ID.fullmatch(handoff_id):
            raise BridgeError(400, "invalid_handoff_id", "交接 ID 格式无效。")
        return self._read(("handoff", handoff_id))

    def _read(self, key):
        with self._lock:
            pending = self._inflight.get(key)
            if pending is None:
                self._inflight[key] = future = Future()
            previous = self._cache.get(key)
        if pending is not None:
            return pending.result()
        now = int(self.clock())
        try:
            try:
                self.path.stat()
                uri = self.path.absolute().as_uri() + "?mode=ro"
                with closing(sqlite3.connect(uri, uri=True, timeout=0.5)) as conn:
                    conn.row_factory = sqlite3.Row
                    conn.create_function("dashboard_title", 4, _display_title)
                    deadline = time.monotonic() + 3
                    conn.set_progress_handler(lambda: int(time.monotonic() > deadline), 5000)
                    conn.execute("PRAGMA query_only=ON")
                    conn.execute("BEGIN")
                    snapshot = self._query(conn, key, now)
                with self._lock:
                    self._cache[key] = snapshot
                    self._cache.move_to_end(key)
                    if len(self._cache) > 64:
                        self._cache.popitem(last=False)
            except (OSError, sqlite3.Error) as exc:
                warning = _warning("source_unavailable", "暂时无法读取桥接数据库，请检查本机桥接服务或稍后刷新。")
                if previous:
                    snapshot = _snapshot(previous["data"], now, previous["observed_at"],
                                         [*previous["warnings"], warning], "stale")
                elif isinstance(exc, FileNotFoundError):
                    data = _empty_data(key[1]) if key[0] == "overview" else {"handoff": None}
                    snapshot = _snapshot(data, now, None, [
                        _warning("not_configured", "尚未配置桥接数据库。请在本机 MCP 桥接服务中初始化数据库并登记端点。")])
                else:
                    raise BridgeError(503, warning["code"], warning["message"]) from exc
            future.set_result(snapshot)
            return snapshot
        except Exception as exc:
            if isinstance(exc, BridgeError) and exc.status == 404:
                with self._lock:
                    self._cache.pop(key, None)
            future.set_exception(exc)
            raise
        finally:
            with self._lock:
                del self._inflight[key]

    def _query(self, conn, key, now):
        rows = conn.execute("SELECT id, provider, label, availability, observed_at FROM endpoints ORDER BY provider, id")
        endpoints = [dict(row, label=redact_all_text(row["label"])) for row in rows]
        providers = {e["id"]: e["provider"] for e in endpoints}
        routes = _read_routes(conn)
        if key[0] == "handoff":
            return self._detail(conn, key[1], now, routes)

        page = key[1]
        data = _empty_data(page)
        data.update(endpoints=endpoints, routes=list(routes.values()))
        metrics = data["metrics"]
        declared = {(_provider(s, providers), _provider(t, providers))
                    for (s, t), route in routes.items() if route["capability"] == "supported"}
        verified = set()
        last_observed = max((e["observed_at"] for e in endpoints if e["observed_at"] is not None), default=0)
        last_observed = max(last_observed, max((r["verified_at"] or 0 for r in routes.values()), default=0))
        counts = metrics["window_24h_by_status"]
        # Stream in alert age order; retain only the requested alert page and
        # the 50 most recent handoffs, while counting across the whole store.
        start = (page - 1) * PAGE_SIZE
        query = _projection(conn) + """
            SELECT *, ROW_NUMBER() OVER (ORDER BY created_at DESC, id) AS recency
            FROM progress ORDER BY CASE status WHEN 'queued' THEN created_at
                WHEN 'dispatched' THEN sent_at ELSE observed_at END, id"""
        conflicts = 0
        for row in conn.execute(query):
            route = _route(row, routes)
            if route and route["capability"] == "supported":
                direction = (row["source_provider"], row["target_provider"])
                declared.add(direction)
                target_receipt = row["ack_at"] is not None or row["running"] or row["completed"] or row["failed"]
                if target_receipt and route["proof_level"] in ("ack", "acknowledged", "result"):
                    verified.add(direction)
            item = _summary(row, now, self.ack_timeout, route)
            if row["recency"] <= PAGE_SIZE:
                data["handoffs"].append(item)
            if item["needs_attention"]:
                if start <= metrics["attention_count"] < start + PAGE_SIZE:
                    data["attention"].append(item)
                metrics["attention_count"] += 1
            if item["status"] == "conflict":
                conflicts += 1
            if now - 86400 <= row["created_at"] <= now:
                counts[item["status"]] = counts.get(item["status"], 0) + 1
            last_observed = max(last_observed, row["observed_at"])
        data["handoffs"].sort(key=lambda h: (-h["created_at"], h["id"]))
        metrics["capability_declared_count"] = len(declared & DIRECTIONS)
        metrics["capability_verified_count"] = len(verified & DIRECTIONS)
        metrics["window_24h_total"] = sum(counts.values())
        warnings = []
        if conflicts:
            warnings.append(_warning("conflicting_receipts", f"{conflicts} 条交接存在互斥终态。"))
        if not endpoints:
            warnings.append(_warning("no_endpoints", "桥接库中尚无端点，请在桥接服务中登记或探测。"))
        for ep in endpoints:
            if ep["availability"] in ("unknown", "unavailable"):
                warnings.append(_warning("endpoint_unknown", "端点可用性待核。", ep["id"]))
        return _snapshot(data, now, last_observed or None, warnings)

    def _detail(self, conn, hid, now, routes):
        query = _projection(conn, where="WHERE h.id = ?") + "SELECT * FROM progress"
        row = conn.execute(query, (hid,)).fetchone()
        if row is None:
            raise BridgeError(404, "handoff_not_found", "没有这条交接记录。")
        route = _route(row, routes)
        item = _summary(row, now, self.ack_timeout, route)
        events = []
        producer_ids = ("target:" + row["target_id"], "target:" + row["target_provider"])
        for event in conn.execute(f"SELECT {_EVENT_FIELDS} FROM handoff_events WHERE handoff_id = ? "
                                  "ORDER BY seq DESC LIMIT ?", (hid, EVENT_LIMIT)):
            entry = dict(event)
            entry["evidence_ref"] = redact_all_text(entry["evidence_ref"])
            entry["target_receipt"] = (entry["attempt_id"] == row["current_attempt_id"]
                                       and entry["producer"] in producer_ids)
            events.append(entry)
        events.reverse()
        count = conn.execute("SELECT COUNT(*) FROM handoff_events WHERE handoff_id = ?", (hid,)).fetchone()[0]
        # Only use a result reference associated with this attempt's target receipt.
        result = conn.execute("""SELECT CASE WHEN json_valid(detail_json)
            THEN json_extract(detail_json, '$.result_ref') END FROM handoff_events
            WHERE handoff_id = ? AND attempt_id = ? AND kind = 'completed' AND producer IN (?, ?)
            ORDER BY seq DESC LIMIT 1""", (hid, row["current_attempt_id"], *producer_ids)).fetchone()
        latency = None
        if row["ack_at"] is not None and row["sent_at"] is not None and row["ack_at"] >= row["sent_at"]:
            latency = row["ack_at"] - row["sent_at"]
        next_step = NEXT_STEPS[item["status"]]
        if item["status"] == "acknowledged" and route and route["proof_level"] in ("ack", "acknowledged", "dispatch"):
            next_step = "此方向未登记执行结果回执，可到目标会话核对结果。"
        if item["attention_reason"] == "dispatch_rejected":
            next_step = "适配器在发出前拒绝投递，请核对目标类型与方向。"
        item.update(events=events, event_count=count, route=route, ack_latency_sec=latency, next_step=next_step,
                    result_ref=redact_all_text(result[0]) if result and isinstance(result[0], str)
                    and item["status"] == "completed" else None)
        warnings = [_warning("conflicting_receipts", next_step, hid)] if item["status"] == "conflict" else []
        return _snapshot({"handoff": item}, now, row["observed_at"], warnings)
