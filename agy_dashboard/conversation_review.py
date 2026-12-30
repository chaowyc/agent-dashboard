"""Conversation History Archive & Summary Review engine for AGY Dashboard.

Supports dual-channel ingestion:
1. Incremental byte-stat parsing of AGY transcript.jsonl + conversation_summaries.db + presence/*.lock.
2. Non-blocking Antigravity `Stop` hook local JSON receiver (`POST /api/review/hook`).

Provides two configurable summarization engines:
- Mode A (Default ON, 0 external LLM tokens): deterministic extraction of
  `intent` (<=150 chars), `actions` (file edits/writes, commands, tool counts),
  and `outcome` (core conclusion paragraph / bullets + termination status).
- Mode B (Opt-in OFF by default): strictly async side-channel lightweight LLM
  summarizer running in a background queue thread without blocking HTTP or
  mutating any AGY session state.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from typing import Any, Callable

from .hooks import resolve_default_hook_endpoint, resolve_hook_commands
from .review_llm import _ReviewLlmWorker
from .utils import enforce_private_file_perms, ensure_private_dir, resolve_default_data_dir
from .review_parser import (
    _CODE_FENCE_RE,
    _KNOWN_ERROR_REASONS,
    _LEADING_SYSTEM_PREFIXES,
    _TERMINAL_DONE_REASONS,
    _TIME_RANGES,
    _TRUNCATED_MARKER_RE,
    _XML_BLOCK_RE,
    _clean_path_label,
    _clip_text,
    _decode_tool_arg,
    _extract_rule_tags,
    _infer_cwd_from_tool_calls,
    _parse_iso_epoch,
    build_handoff_markdown,
    compose_session_summary,
    extract_core_conclusion,
    extract_user_intent,
    format_outcome_line,
    parse_transcript_turns,
    summarize_turn_actions,
)
from .utils import redact_secret_text


class ConversationReviewStore:
    """SQLite-backed archive + incremental transcript/hook review engine."""

    DEFAULT_CONFIG = {
        "summary_mode": "A",
        "llm_async_enabled": False,
        "llm_provider": "auto",
        "llm_model": "",
        "llm_endpoint": "",
        "approval_os_notify": False,
    }

    def __init__(
        self,
        db_path: str | None = None,
        config_path: str | None = None,
        hooks_json_path: str | None = None,
        llm_call_fn: Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]] | None = None,
    ) -> None:
        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        data_dir = resolve_default_data_dir()
        ensure_private_dir(data_dir)
        self.db_path = db_path or os.path.join(data_dir, "conversation_reviews.db")
        db_parent = os.path.dirname(os.path.abspath(self.db_path))
        if db_parent:
            ensure_private_dir(db_parent)
        self.config_path = config_path or os.path.join(data_dir, "review_config.json")
        home = os.path.expanduser("~")
        self.hooks_json_path = hooks_json_path or os.path.join(home, ".gemini", "config", "hooks.json")
        hook_cmd, installer_cmd, hook_label = resolve_hook_commands(repo_root)
        self.hook_command = hook_cmd
        self.installer_cmd = installer_cmd
        self.hook_script_path = hook_label
        self.installer_script_path = os.path.join(repo_root, "scripts", "install_stop_hook.py")

        self._db_lock = threading.Lock()
        self._conn_info: tuple[sqlite3.Connection, str, int] | None = None
        self._fts_enabled = True
        self._hook_endpoint = resolve_default_hook_endpoint()
        self._cfg_lock = threading.Lock()
        self._stat_lock = threading.Lock()
        # sid -> (mtime_ns, size, title, cwd, status, gross, is_open, in_tok, out_tok, reason, agent_name)
        self._stat_cache: dict[str, tuple[int, int, str, str, str, int, int, int, int, str, str]] = {}
        self._config: dict[str, Any] = self._load_config()
        self._init_db()
        self._load_stat_cache()
        self.llm_worker = _ReviewLlmWorker(self, llm_call_fn=llm_call_fn)

    def _connect(self) -> sqlite3.Connection:
        db_parent = os.path.dirname(os.path.abspath(self.db_path))
        if db_parent:
            ensure_private_dir(db_parent)
        if not os.path.exists(self.db_path):
            try:
                fd_init = os.open(self.db_path, os.O_WRONLY | os.O_CREAT, 0o600)
                os.close(fd_init)
            except OSError:
                pass
        conn = sqlite3.connect(self.db_path, timeout=10.0, check_same_thread=False)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            enforce_private_file_perms(self.db_path)
        except sqlite3.Error:
            conn.close()
            raise
        return conn

    def _conn(self) -> sqlite3.Connection:
        """Get the store's shared connection. Caller holds _db_lock throughout use."""
        abs_path = os.path.abspath(self.db_path)
        try:
            cur_ino = os.stat(abs_path).st_ino
        except OSError:
            cur_ino = 0

        if self._conn_info is not None:
            cached_conn, cached_path, cached_ino = self._conn_info
            if cached_path == abs_path and cached_ino == cur_ino:
                return cached_conn
            self._conn_info = None
            cached_conn.close()

        conn = self._connect()
        try:
            cur_ino = os.stat(abs_path).st_ino
        except OSError:
            cur_ino = 0
        self._conn_info = (conn, abs_path, cur_ino)
        return conn

    def close(self) -> None:
        with self._db_lock:
            if self._conn_info is not None:
                conn, _, _ = self._conn_info
                self._conn_info = None
                conn.close()

    def set_hook_endpoint(self, host: str, port: int) -> None:
        h = (host or "").strip()
        if not h or h in ("0.0.0.0", "::"):
            h = "127.0.0.1"
        self._hook_endpoint = f"http://{h}:{int(port)}/api/review/hook"

    def _init_db(self) -> None:
        os.makedirs(os.path.dirname(os.path.abspath(self.db_path)), exist_ok=True)
        with self._db_lock:
            conn = self._conn()
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS review_sessions (
                    session_id TEXT PRIMARY KEY,
                    root_session_id TEXT NOT NULL DEFAULT '',
                    is_subagent INTEGER NOT NULL DEFAULT 0,
                    agent_name TEXT NOT NULL DEFAULT '',
                    title TEXT NOT NULL DEFAULT '',
                    cwd TEXT NOT NULL DEFAULT '',
                    cwd_short TEXT NOT NULL DEFAULT '',
                    surface TEXT NOT NULL DEFAULT 'cli',
                    provider TEXT NOT NULL DEFAULT 'subscription',
                    models_json TEXT NOT NULL DEFAULT '[]',
                    primary_model TEXT NOT NULL DEFAULT '',
                    started_at INTEGER NOT NULL DEFAULT 0,
                    last_active_at INTEGER NOT NULL DEFAULT 0,
                    turn_count INTEGER NOT NULL DEFAULT 0,
                    in_tokens INTEGER NOT NULL DEFAULT 0,
                    cache_tokens INTEGER NOT NULL DEFAULT 0,
                    out_tokens INTEGER NOT NULL DEFAULT 0,
                    gross_tokens INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'Completed',
                    termination_reason TEXT NOT NULL DEFAULT '',
                    is_terminal_open INTEGER NOT NULL DEFAULT 0,
                    subagent_count INTEGER NOT NULL DEFAULT 0,
                    hook_synced INTEGER NOT NULL DEFAULT 0,
                    last_hook_at INTEGER NOT NULL DEFAULT 0,
                    session_summary_json TEXT NOT NULL DEFAULT '{}',
                    search_text TEXT NOT NULL DEFAULT '',
                    transcript_path TEXT NOT NULL DEFAULT '',
                    transcript_mtime_ns INTEGER NOT NULL DEFAULT 0,
                    transcript_size INTEGER NOT NULL DEFAULT 0,
                    updated_at INTEGER NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS review_turns (
                    session_id TEXT NOT NULL,
                    turn_index INTEGER NOT NULL,
                    start_step_index INTEGER NOT NULL DEFAULT 0,
                    end_step_index INTEGER NOT NULL DEFAULT 0,
                    started_at INTEGER NOT NULL DEFAULT 0,
                    ended_at INTEGER NOT NULL DEFAULT 0,
                    model TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'Completed',
                    termination_reason TEXT NOT NULL DEFAULT '',
                    in_tokens INTEGER NOT NULL DEFAULT 0,
                    cache_tokens INTEGER NOT NULL DEFAULT 0,
                    out_tokens INTEGER NOT NULL DEFAULT 0,
                    total_tokens INTEGER NOT NULL DEFAULT 0,
                    intent TEXT NOT NULL DEFAULT '',
                    actions_json TEXT NOT NULL DEFAULT '{}',
                    outcome TEXT NOT NULL DEFAULT '',
                    conclusion TEXT NOT NULL DEFAULT '',
                    mode_b_summary TEXT NOT NULL DEFAULT '',
                    mode_b_tags_json TEXT NOT NULL DEFAULT '[]',
                    mode_b_model TEXT NOT NULL DEFAULT '',
                    source TEXT NOT NULL DEFAULT 'transcript',
                    PRIMARY KEY (session_id, turn_index)
                );

                CREATE INDEX IF NOT EXISTS idx_review_sessions_active
                    ON review_sessions (last_active_at DESC);
                CREATE INDEX IF NOT EXISTS idx_review_sessions_cwd
                    ON review_sessions (cwd);
                CREATE INDEX IF NOT EXISTS idx_review_sessions_status
                    ON review_sessions (status);
                """
            )
            cols = {
                str(r["name"])
                for r in conn.execute("PRAGMA table_info(review_sessions)").fetchall()
            }
            if "agent_name" not in cols:
                conn.execute("ALTER TABLE review_sessions ADD COLUMN agent_name TEXT NOT NULL DEFAULT ''")
            turn_cols = {
                str(r["name"])
                for r in conn.execute("PRAGMA table_info(review_turns)").fetchall()
            }
            if "conclusion" not in turn_cols:
                conn.execute("ALTER TABLE review_turns ADD COLUMN conclusion TEXT NOT NULL DEFAULT ''")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_review_sessions_agent ON review_sessions (agent_name)"
            )
            try:
                conn.execute(
                    """
                    CREATE VIRTUAL TABLE IF NOT EXISTS review_sessions_fts USING fts5(
                        session_id UNINDEXED,
                        search_text,
                        tokenize='trigram'
                    )
                    """
                )
                conn.execute(
                    """
                    INSERT INTO review_sessions_fts (session_id, search_text)
                    SELECT s.session_id, s.search_text
                    FROM review_sessions AS s
                    WHERE NOT EXISTS (
                        SELECT 1 FROM review_sessions_fts AS f WHERE f.session_id = s.session_id
                    )
                    """
                )
                self._fts_enabled = True
            except sqlite3.Error:
                self._fts_enabled = False
            conn.commit()
            enforce_private_file_perms(self.db_path)

    def _sync_fts_row(self, conn: sqlite3.Connection, session_id: str, search_text: str) -> None:
        if not self._fts_enabled or not session_id:
            return
        conn.execute("DELETE FROM review_sessions_fts WHERE session_id = ?", (session_id,))
        conn.execute(
            "INSERT INTO review_sessions_fts (session_id, search_text) VALUES (?, ?)",
            (session_id, search_text),
        )

    @staticmethod
    def _build_fts_match(q_tokens: list[str]) -> str | None:
        """Build an FTS5 trigram phrase query ONLY from >=3-char tokens without LIKE wildcards."""
        fts_parts: list[str] = []
        for tok in q_tokens:
            if len(tok) >= 3 and "%" not in tok and "_" not in tok:
                escaped = tok.replace('"', '""')
                fts_parts.append(f'"{escaped}"')
        if not fts_parts:
            return None
        return " AND ".join(fts_parts)

    def _load_stat_cache(self) -> None:
        rows: list[sqlite3.Row] = []
        with self._db_lock:
            conn = self._conn()
            rows = conn.execute(
                """
                SELECT session_id, transcript_mtime_ns, transcript_size, title, cwd, status,
                       in_tokens, cache_tokens, out_tokens, gross_tokens, is_terminal_open,
                       termination_reason, agent_name
                FROM review_sessions
                """
            ).fetchall()
        with self._stat_lock:
            for row in rows:
                self._stat_cache[row["session_id"]] = (
                    int(row["transcript_mtime_ns"] or 0),
                    int(row["transcript_size"] or 0),
                    str(row["title"] or ""),
                    str(row["cwd"] or ""),
                    str(row["status"] or ""),
                    int(row["gross_tokens"] or 0),
                    int(row["is_terminal_open"] or 0),
                    int(row["in_tokens"] or 0),
                    int(row["out_tokens"] or 0),
                    str(row["termination_reason"] or ""),
                    str(row["agent_name"] or ""),
                )

    def _load_config(self) -> dict[str, Any]:
        cfg = dict(self.DEFAULT_CONFIG)
        if os.path.isfile(self.config_path):
            try:
                with open(self.config_path, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                if isinstance(loaded, dict):
                    cfg.update({k: loaded[k] for k in self.DEFAULT_CONFIG if k in loaded})
            except Exception:
                pass
        env_mode = (os.environ.get("AGY_REVIEW_MODE") or "").strip().upper()
        env_enabled = (os.environ.get("AGY_REVIEW_LLM_ENABLED") or "").strip().lower()
        if env_mode == "B" or env_enabled in ("1", "true", "yes"):
            cfg["summary_mode"] = "B"
            cfg["llm_async_enabled"] = True
        cfg["llm_async_enabled"] = bool(cfg.get("llm_async_enabled", False))
        cfg["approval_os_notify"] = bool(cfg.get("approval_os_notify", False))
        cfg["summary_mode"] = "B" if cfg["llm_async_enabled"] else "A"
        return cfg

    def get_config(self) -> dict[str, Any]:
        with self._cfg_lock:
            cfg = dict(self._config)
        prov, mod, ep, key = _ReviewLlmWorker.resolve_provider(cfg)
        return {
            **cfg,
            "resolved_provider": prov,
            "resolved_model": mod,
            "endpoint_configured": bool(ep),
            "credentials_available": prov != "unconfigured",
            "token_cost_default": "0 Token (本地结构化提取)",
        }

    def update_config(self, updates: dict[str, Any]) -> dict[str, Any]:
        with self._cfg_lock:
            cfg = dict(self._config)
            if "llm_async_enabled" in updates:
                cfg["llm_async_enabled"] = bool(updates["llm_async_enabled"])
            if "summary_mode" in updates and str(updates["summary_mode"]).upper() in ("A", "B"):
                mode = str(updates["summary_mode"]).upper()
                cfg["summary_mode"] = mode
                if "llm_async_enabled" not in updates:
                    cfg["llm_async_enabled"] = mode == "B"
            cfg["summary_mode"] = "B" if cfg["llm_async_enabled"] else "A"
            if "approval_os_notify" in updates:
                cfg["approval_os_notify"] = bool(updates["approval_os_notify"])
            for k in ("llm_provider", "llm_model", "llm_endpoint"):
                if k in updates and isinstance(updates[k], str):
                    val = redact_secret_text(updates[k].strip())
                    cfg[k] = val
            self._config = cfg
            try:
                cfg_dir = os.path.dirname(os.path.abspath(self.config_path))
                if cfg_dir:
                    ensure_private_dir(cfg_dir)
                tmp_cfg = f"{self.config_path}.tmp.{threading.get_ident()}"
                fd_cfg = os.open(tmp_cfg, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                try:
                    with os.fdopen(fd_cfg, "w", encoding="utf-8") as f:
                        json.dump(cfg, f, ensure_ascii=False, indent=2)
                    os.chmod(tmp_cfg, 0o600)
                    os.replace(tmp_cfg, self.config_path)
                    os.chmod(self.config_path, 0o600)
                except OSError:
                    try:
                        os.unlink(tmp_cfg)
                    except OSError:
                        pass
            except OSError:
                pass
        return self.get_config()

    def _build_search_text(
        self,
        *,
        session_id: str,
        title: str,
        cwd: str,
        models: list[str],
        turns: list[dict[str, Any]],
        summary_obj: dict[str, Any],
        agent_name: str = "",
        root_session_id: str = "",
        is_subagent: bool = False,
    ) -> str:
        chunks = [
            session_id,
            root_session_id,
            agent_name,
            "subagent 子代理" if is_subagent else "main 主对话",
            title,
            cwd,
            " ".join(models),
            " ".join(summary_obj.get("tags") or []),
            " ".join(summary_obj.get("llm_tags") or []),
            str(summary_obj.get("llm_summary") or ""),
            " ".join(summary_obj.get("files_changed") or []),
        ]
        for t in turns:
            act = t.get("actions") or {}
            cmds_txt = " ".join(
                (c.get("cmd") or "") + " " + (c.get("summary") or "")
                for c in (act.get("commands") or [])
                if isinstance(c, dict)
            )
            chunks.extend(
                [
                    str(t.get("intent_search") or t.get("intent") or ""),
                    str(act.get("summary_text") or ""),
                    " ".join(act.get("files_edited") or []),
                    " ".join(act.get("files_written") or []),
                    " ".join(act.get("subagents") or []),
                    cmds_txt,
                    str(t.get("outcome") or ""),
                    str(t.get("mode_b_summary") or ""),
                ]
            )
        return redact_secret_text(" ".join(c for c in chunks if c)).lower()

    def _upsert_session_tx(
        self,
        conn: sqlite3.Connection,
        *,
        session_id: str,
        root_session_id: str,
        is_subagent: bool,
        agent_name: str = "",
        title: str,
        cwd: str,
        surface: str,
        provider: str,
        models: list[str],
        started_at: int,
        last_active_at: int,
        turns: list[dict[str, Any]],
        in_tokens: int,
        cache_tokens: int,
        out_tokens: int,
        gross_tokens: int,
        status: str,
        termination_reason: str,
        is_terminal_open: bool,
        subagent_count: int,
        hook_synced: bool,
        last_hook_at: int,
        transcript_path: str,
        transcript_mtime_ns: int,
        transcript_size: int,
        now_sec: int,
    ) -> None:
        existing = conn.execute(
            "SELECT session_id, cwd, hook_synced, last_hook_at, termination_reason, session_summary_json, status, agent_name, turn_count, models_json, primary_model, search_text FROM review_sessions WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        prev_sum: dict[str, Any] = {}
        eff_cwd = cwd
        eff_hook_synced = hook_synced
        eff_last_hook_at = last_hook_at
        eff_reason = termination_reason
        eff_agent = _clip_text(redact_secret_text(str(agent_name or "").strip()), 64)
        preserve_turns_meta = False
        if existing is not None:
            try:
                prev_sum = json.loads(existing["session_summary_json"] or "{}")
            except Exception:
                prev_sum = {}
            if not eff_cwd:
                eff_cwd = str(existing["cwd"] or "")
            if not eff_agent:
                eff_agent = str(existing["agent_name"] or "")
            eff_hook_synced = eff_hook_synced or bool(existing["hook_synced"])
            eff_last_hook_at = max(eff_last_hook_at, int(existing["last_hook_at"] or 0))
            if not eff_reason:
                eff_reason = str(existing["termination_reason"] or "")
            if not turns and int(existing["turn_count"] or 0) > 0:
                preserve_turns_meta = True

        eff_cwd = eff_cwd.rstrip("/")
        cwd_short = os.path.basename(eff_cwd) if eff_cwd else ""
        clean_title = _clip_text(redact_secret_text(title or (turns[0]["intent"] if turns else session_id[:8])), 140)
        if preserve_turns_meta:
            eff_models = models
            if not eff_models:
                try:
                    eff_models = json.loads(existing["models_json"] or "[]")
                except Exception:
                    eff_models = []
            primary_model = str(existing["primary_model"] or "") or (eff_models[-1] if eff_models else "")
            eff_turn_count = int(existing["turn_count"] or 0)
            summary_obj = prev_sum or compose_session_summary(
                session_id=session_id,
                title=clean_title,
                cwd=eff_cwd,
                models=eff_models,
                turns=turns,
                prev_summary=prev_sum,
            )
            extra_search = self._build_search_text(
                session_id=session_id,
                title=clean_title,
                cwd=eff_cwd,
                models=eff_models,
                turns=[],
                summary_obj=summary_obj,
                agent_name=eff_agent,
                root_session_id=root_session_id or session_id,
                is_subagent=is_subagent,
            )
            prev_search = str(existing["search_text"] or "")
            search_text = prev_search
            for part in extra_search.split():
                if part not in search_text:
                    search_text = f"{search_text} {part}".strip()
        else:
            eff_models = models
            primary_model = eff_models[-1] if eff_models else ""
            eff_turn_count = len(turns)
            summary_obj = compose_session_summary(
                session_id=session_id,
                title=clean_title,
                cwd=eff_cwd,
                models=eff_models,
                turns=turns,
                prev_summary=prev_sum,
            )
            search_text = self._build_search_text(
                session_id=session_id,
                title=clean_title,
                cwd=eff_cwd,
                models=eff_models,
                turns=turns,
                summary_obj=summary_obj,
                agent_name=eff_agent,
                root_session_id=root_session_id or session_id,
                is_subagent=is_subagent,
            )

        conn.execute(
            """
            INSERT INTO review_sessions (
                session_id, root_session_id, is_subagent, agent_name, title, cwd, cwd_short,
                surface, provider, models_json, primary_model, started_at, last_active_at,
                turn_count, in_tokens, cache_tokens, out_tokens, gross_tokens,
                status, termination_reason, is_terminal_open, subagent_count,
                hook_synced, last_hook_at, session_summary_json, search_text,
                transcript_path, transcript_mtime_ns, transcript_size, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(session_id) DO UPDATE SET
                root_session_id=excluded.root_session_id,
                is_subagent=excluded.is_subagent,
                agent_name=CASE WHEN excluded.agent_name != '' THEN excluded.agent_name ELSE review_sessions.agent_name END,
                title=excluded.title,
                cwd=excluded.cwd,
                cwd_short=excluded.cwd_short,
                surface=excluded.surface,
                provider=excluded.provider,
                models_json=excluded.models_json,
                primary_model=excluded.primary_model,
                started_at=CASE WHEN excluded.started_at > 0 THEN excluded.started_at ELSE review_sessions.started_at END,
                last_active_at=MAX(review_sessions.last_active_at, excluded.last_active_at),
                turn_count=excluded.turn_count,
                in_tokens=excluded.in_tokens,
                cache_tokens=excluded.cache_tokens,
                out_tokens=excluded.out_tokens,
                gross_tokens=excluded.gross_tokens,
                status=excluded.status,
                termination_reason=excluded.termination_reason,
                is_terminal_open=excluded.is_terminal_open,
                subagent_count=excluded.subagent_count,
                hook_synced=MAX(review_sessions.hook_synced, excluded.hook_synced),
                last_hook_at=MAX(review_sessions.last_hook_at, excluded.last_hook_at),
                session_summary_json=excluded.session_summary_json,
                search_text=excluded.search_text,
                transcript_path=CASE WHEN excluded.transcript_path != '' THEN excluded.transcript_path ELSE review_sessions.transcript_path END,
                transcript_mtime_ns=MAX(review_sessions.transcript_mtime_ns, excluded.transcript_mtime_ns),
                transcript_size=CASE WHEN excluded.transcript_size > 0 THEN excluded.transcript_size ELSE review_sessions.transcript_size END,
                updated_at=excluded.updated_at
            """,
            (
                session_id,
                root_session_id or session_id,
                1 if is_subagent else 0,
                eff_agent,
                clean_title,
                eff_cwd,
                cwd_short,
                surface,
                provider,
                json.dumps(eff_models, ensure_ascii=False),
                primary_model,
                started_at,
                last_active_at,
                eff_turn_count,
                in_tokens,
                cache_tokens,
                out_tokens,
                gross_tokens,
                status,
                eff_reason,
                1 if is_terminal_open else 0,
                subagent_count,
                1 if eff_hook_synced else 0,
                eff_last_hook_at,
                json.dumps(summary_obj, ensure_ascii=False),
                search_text,
                transcript_path,
                transcript_mtime_ns,
                transcript_size,
                now_sec,
            ),
        )

        self._sync_fts_row(conn, session_id, search_text)

        # Preserve existing mode_b_* on matching turn_index via row-level diffing
        if turns or existing is None:
            prev_indices: set[int] = set()
            prev_turns_b: dict[int, tuple[str, str, str]] = {}
            for row in conn.execute(
                "SELECT turn_index, mode_b_summary, mode_b_tags_json, mode_b_model FROM review_turns WHERE session_id = ?",
                (session_id,),
            ).fetchall():
                idx_existing = int(row["turn_index"])
                prev_indices.add(idx_existing)
                if row["mode_b_summary"]:
                    prev_turns_b[idx_existing] = (
                        str(row["mode_b_summary"]),
                        str(row["mode_b_tags_json"] or "[]"),
                        str(row["mode_b_model"] or ""),
                    )

            new_indices = {int(t["turn_index"]) for t in turns}
            stale_indices = sorted(prev_indices - new_indices)
            if stale_indices:
                placeholders = ",".join("?" for _ in stale_indices)
                conn.execute(
                    f"DELETE FROM review_turns WHERE session_id = ? AND turn_index IN ({placeholders})",
                    (session_id, *stale_indices),
                )

            if turns:
                upsert_rows: list[tuple[Any, ...]] = []
                for t in turns:
                    t_idx = int(t["turn_index"])
                    b_sum, b_tags_j, b_mod = prev_turns_b.get(
                        t_idx,
                        (
                            str(t.get("mode_b_summary") or ""),
                            json.dumps(t.get("mode_b_tags") or [], ensure_ascii=False),
                            str(t.get("mode_b_model") or ""),
                        ),
                    )
                    upsert_rows.append(
                        (
                            session_id,
                            t_idx,
                            int(t.get("start_step_index") or 0),
                            int(t.get("end_step_index") or 0),
                            int(t.get("started_at") or 0),
                            int(t.get("ended_at") or 0),
                            str(t.get("model") or ""),
                            str(t.get("status") or "Completed"),
                            str(t.get("termination_reason") or ""),
                            int(t.get("in_tokens") or 0),
                            int(t.get("cache_tokens") or 0),
                            int(t.get("out_tokens") or 0),
                            int(t.get("total_tokens") or 0),
                            str(t.get("intent") or ""),
                            json.dumps(t.get("actions") or {}, ensure_ascii=False),
                            str(t.get("outcome") or ""),
                            str(t.get("conclusion") or ""),
                            b_sum,
                            b_tags_j,
                            b_mod,
                            str(t.get("source") or "transcript"),
                        )
                    )
                conn.executemany(
                    """
                    INSERT INTO review_turns (
                        session_id, turn_index, start_step_index, end_step_index,
                        started_at, ended_at, model, status, termination_reason,
                        in_tokens, cache_tokens, out_tokens, total_tokens,
                        intent, actions_json, outcome, conclusion,
                        mode_b_summary, mode_b_tags_json, mode_b_model, source
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(session_id, turn_index) DO UPDATE SET
                        start_step_index=excluded.start_step_index,
                        end_step_index=excluded.end_step_index,
                        started_at=excluded.started_at,
                        ended_at=excluded.ended_at,
                        model=excluded.model,
                        status=excluded.status,
                        termination_reason=excluded.termination_reason,
                        in_tokens=excluded.in_tokens,
                        cache_tokens=excluded.cache_tokens,
                        out_tokens=excluded.out_tokens,
                        total_tokens=excluded.total_tokens,
                        intent=excluded.intent,
                        actions_json=excluded.actions_json,
                        outcome=excluded.outcome,
                        conclusion=excluded.conclusion,
                        mode_b_summary=excluded.mode_b_summary,
                        mode_b_tags_json=excluded.mode_b_tags_json,
                        mode_b_model=excluded.mode_b_model,
                        source=excluded.source
                    """,
                    upsert_rows,
                )

        with self._stat_lock:
            self._stat_cache[session_id] = (
                transcript_mtime_ns,
                transcript_size,
                clean_title,
                eff_cwd,
                status,
                gross_tokens,
                1 if is_terminal_open else 0,
                in_tokens,
                out_tokens,
                eff_reason,
                eff_agent,
            )

    def sync_from_snapshot(
        self,
        *,
        sessions_meta: list[dict[str, Any]],
        now_sec: int,
    ) -> dict[str, int]:
        """Incrementally sync sessions whose transcript stat or metadata changed."""
        to_parse: list[dict[str, Any]] = []
        meta_updates: list[tuple[str, str, str, str, int, int, int, int, int, int, dict[str, Any]]] = []
        with self._stat_lock:
            stat_snapshot = dict(self._stat_cache)

        for item in sessions_meta:
            sid = item["session_id"]
            tp = str(item.get("transcript_path") or "")
            mtime_ns = 0
            size = 0
            if tp and os.path.isfile(tp):
                try:
                    st = os.stat(tp)
                    mtime_ns = st.st_mtime_ns
                    size = st.st_size
                except OSError:
                    pass

            cached = stat_snapshot.get(sid)
            if cached is None:
                to_parse.append({**item, "mtime_ns": mtime_ns, "size": size})
                continue

            c_mt, c_sz, c_title, c_cwd, c_status, c_gross, c_open, c_in, c_out, _, c_agent = cached
            if mtime_ns != c_mt or size != c_sz:
                to_parse.append({**item, "mtime_ns": mtime_ns, "size": size})
            else:
                new_title = item.get("title") or c_title
                new_cwd = (item.get("cwd") or c_cwd).rstrip("/")
                new_agent = _clip_text(redact_secret_text(str(item.get("agent_name") or "").strip()), 64) or c_agent
                new_open = 1 if item.get("is_terminal_open") else 0
                new_in = int(item.get("in_tokens") or 0)
                new_cache = int(item.get("cache_tokens") or 0)
                new_out = int(item.get("out_tokens") or 0)
                new_gross = int(item.get("gross_tokens") or 0)
                new_sub_cnt = int(item.get("subagent_count") or 0)
                is_running_flag = bool(item.get("is_running"))
                # Preserve Error if transcript ended in Error and not currently running
                new_status = "Running" if is_running_flag else ("Completed" if c_status == "Running" else c_status)
                if (
                    new_title != c_title
                    or (new_cwd and new_cwd != c_cwd)
                    or (new_agent and new_agent != c_agent)
                    or new_status != c_status
                    or new_gross != c_gross
                    or new_open != c_open
                    or new_in != c_in
                    or new_out != c_out
                ):
                    meta_updates.append(
                        (
                            sid,
                            new_title,
                            new_cwd,
                            new_status,
                            new_in,
                            new_cache,
                            new_out,
                            new_gross,
                            new_open,
                            new_sub_cnt,
                            {**item, "agent_name": new_agent},
                        )
                    )

        # Parse changed transcripts outside _db_lock so SQLite readers stay unblocked
        parsed_items: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for item in to_parse:
            tp = str(item.get("transcript_path") or "")
            parsed = (
                parse_transcript_turns(
                    tp,
                    workspace_cwd=str(item.get("cwd") or ""),
                    is_session_running=bool(item.get("is_running")),
                    now_epoch=now_sec,
                    fallback_prompt=str(item.get("title") or ""),
                )
                if (tp and os.path.isfile(tp))
                else {
                    "turns": [],
                    "inferred_cwd": str(item.get("cwd") or ""),
                    "models": [],
                    "started_at": int(item.get("started_at") or 0),
                    "last_active_at": int(item.get("last_active_at") or 0),
                    "in_tokens": 0,
                    "cache_tokens": 0,
                    "out_tokens": 0,
                    "gross_tokens": 0,
                    "status": "Running" if item.get("is_running") else "Completed",
                    "termination_reason": "",
                }
            )
            parsed_items.append((item, parsed))

        enqueue_ids: list[str] = []
        if parsed_items or meta_updates:
            with self._db_lock:
                conn = self._conn()
                try:
                    for item, parsed in parsed_items:
                        sid = item["session_id"]
                        tp = str(item.get("transcript_path") or "")
                        turns = parsed["turns"]
                        eff_cwd = str(item.get("cwd") or "") or str(parsed["inferred_cwd"] or "")
                        eff_status = parsed["status"]
                        if item.get("is_running"):
                            eff_status = "Running"

                        fam_in = int(item.get("in_tokens") or 0) or parsed["in_tokens"]
                        fam_cache = int(item.get("cache_tokens") or 0) or parsed["cache_tokens"]
                        fam_out = int(item.get("out_tokens") or 0) or parsed["out_tokens"]
                        fam_gross = int(item.get("gross_tokens") or 0) or parsed["gross_tokens"]
                        last_act = max(int(item.get("last_active_at") or 0), int(parsed["last_active_at"] or 0))
                        started = int(item.get("started_at") or 0) or int(parsed["started_at"] or 0) or last_act

                        self._upsert_session_tx(
                            conn,
                            session_id=sid,
                            root_session_id=str(item.get("root_session_id") or sid),
                            is_subagent=bool(item.get("is_subagent")),
                            agent_name=str(item.get("agent_name") or ""),
                            title=str(item.get("title") or ""),
                            cwd=eff_cwd,
                            surface=str(item.get("surface") or "cli"),
                            provider=str(item.get("provider") or "subscription"),
                            models=list(parsed["models"] or []),
                            started_at=started,
                            last_active_at=last_act,
                            turns=turns,
                            in_tokens=fam_in,
                            cache_tokens=fam_cache,
                            out_tokens=fam_out,
                            gross_tokens=fam_gross,
                            status=eff_status,
                            termination_reason=str(parsed.get("termination_reason") or ""),
                            is_terminal_open=bool(item.get("is_terminal_open")),
                            subagent_count=int(item.get("subagent_count") or 0),
                            hook_synced=False,
                            last_hook_at=0,
                            transcript_path=tp,
                            transcript_mtime_ns=int(item.get("mtime_ns") or 0),
                            transcript_size=int(item.get("size") or 0),
                            now_sec=now_sec,
                        )
                        if turns and eff_status != "Running" and not item.get("is_subagent"):
                            enqueue_ids.append(sid)

                    stat_patches: dict[str, tuple[int, int, str, str, str, int, int, int, int, str, str]] = {}
                    for (
                        sid,
                        new_title,
                        new_cwd,
                        new_status,
                        new_in,
                        new_cache,
                        new_out,
                        new_gross,
                        new_open,
                        new_sub_cnt,
                        item,
                    ) in meta_updates:
                        clean_t = _clip_text(redact_secret_text(new_title), 140)
                        cwd_short = os.path.basename(new_cwd) if new_cwd else ""
                        new_ag = _clip_text(redact_secret_text(str(item.get("agent_name") or "").strip()), 64)
                        new_ag_lo = new_ag.lower()
                        conn.execute(
                            """
                            UPDATE review_sessions
                            SET title = ?,
                                agent_name = CASE WHEN ? != '' THEN ? ELSE agent_name END,
                                search_text = CASE WHEN ? != '' AND INSTR(search_text, ?) = 0 THEN search_text || ' ' || ? ELSE search_text END,
                                cwd = CASE WHEN ? != '' THEN ? ELSE cwd END,
                                cwd_short = CASE WHEN ? != '' THEN ? ELSE cwd_short END,
                                status = ?,
                                in_tokens = ?,
                                cache_tokens = ?,
                                out_tokens = ?,
                                gross_tokens = ?,
                                is_terminal_open = ?,
                                subagent_count = ?,
                                last_active_at = MAX(last_active_at, ?),
                                updated_at = ?
                            WHERE session_id = ?
                            """,
                            (
                                clean_t,
                                new_ag,
                                new_ag,
                                new_ag_lo,
                                new_ag_lo,
                                new_ag_lo,
                                new_cwd,
                                new_cwd,
                                cwd_short,
                                cwd_short,
                                new_status,
                                new_in,
                                new_cache,
                                new_out,
                                new_gross,
                                new_open,
                                new_sub_cnt,
                                int(item.get("last_active_at") or 0),
                                now_sec,
                                sid,
                            ),
                        )
                        if new_ag_lo != "" and self._fts_enabled:
                            st_row = conn.execute(
                                "SELECT search_text FROM review_sessions WHERE session_id = ?",
                                (sid,),
                            ).fetchone()
                            if st_row is not None:
                                self._sync_fts_row(conn, sid, str(st_row["search_text"] or ""))
                        prev_c = stat_snapshot.get(sid)
                        if prev_c is not None:
                            stat_patches[sid] = (
                                prev_c[0],
                                prev_c[1],
                                clean_t,
                                new_cwd or prev_c[3],
                                new_status,
                                new_gross,
                                new_open,
                                new_in,
                                new_out,
                                prev_c[9],
                                new_ag or prev_c[10],
                            )
                    conn.commit()
                    if stat_patches:
                        with self._stat_lock:
                            self._stat_cache.update(stat_patches)
                except Exception:
                    try:
                        conn.rollback()
                    except Exception:
                        pass
                    raise

        with self._cfg_lock:
            llm_enabled = bool(self._config.get("llm_async_enabled"))
        if llm_enabled:
            for sid in enqueue_ids[:8]:
                self.llm_worker.enqueue(sid)

        return self.get_quick_counts()

    def ingest_hook(self, payload: dict[str, Any], now_epoch: int | None = None) -> dict[str, Any]:
        """Process Antigravity Stop hook metadata + optional tail turn digest."""
        now_sec = now_epoch or int(time.time())
        fully_idle = payload.get("fullyIdle")
        if fully_idle is None and "fully_idle" in payload:
            fully_idle = payload.get("fully_idle")
        if fully_idle is False:
            return {"ok": True, "ignored": "not_fully_idle"}

        sid = str(
            payload.get("conversationId")
            or payload.get("conversation_id")
            or payload.get("session_id")
            or ""
        ).strip()
        if not sid:
            return {"ok": False, "error": "missing_session_id"}

        root_sid = str(payload.get("rootConversationId") or payload.get("root_session_id") or sid).strip() or sid
        is_subagent = root_sid != sid

        raw_cwd = payload.get("cwd")
        if not raw_cwd:
            wpaths = payload.get("workspacePaths") or payload.get("workspace_paths") or []
            if isinstance(wpaths, list) and wpaths:
                raw_cwd = wpaths[0]
        cwd = redact_secret_text(str(raw_cwd or "").strip()).rstrip("/")

        tp = str(payload.get("transcriptPath") or payload.get("transcript_path") or "").strip()
        reason = str(payload.get("terminationReason") or payload.get("termination_reason") or "NO_TOOL_CALL").strip()
        err_text = redact_secret_text(str(payload.get("error") or "").strip())
        model_hint = str(payload.get("modelName") or payload.get("model") or "").strip()
        agent_name = _clip_text(
            redact_secret_text(str(payload.get("agentName") or payload.get("agent_name") or "").strip()),
            64,
        )
        last_input = str(payload.get("lastUserInput") or payload.get("last_user_input") or "")

        surface = "desktop" if ("/.gemini/antigravity/" in tp and "/antigravity-cli/" not in tp) else "cli"

        parsed: dict[str, Any]
        mt_ns = 0
        sz = 0
        if tp and os.path.isfile(tp):
            try:
                st = os.stat(tp)
                mt_ns = st.st_mtime_ns
                sz = st.st_size
            except OSError:
                pass
            parsed = parse_transcript_turns(
                tp,
                workspace_cwd=cwd,
                is_session_running=False,
                now_epoch=now_sec,
                hook_termination=reason,
                hook_error=err_text,
                fallback_prompt=last_input,
            )
            turns = parsed["turns"]
            models = list(parsed["models"] or ([model_hint] if model_hint else []))
            in_tok = int(parsed["in_tokens"])
            cache_tok = int(parsed["cache_tokens"])
            out_tok = int(parsed["out_tokens"])
            gross_tok = int(parsed["gross_tokens"])
            started_at = int(parsed["started_at"] or now_sec)
            last_act = max(int(parsed["last_active_at"] or 0), now_sec)
            if not cwd:
                cwd = str(parsed["inferred_cwd"] or "")
        else:
            # Hook-only fallback (e.g. unit test or hook tail summary without readable transcript)
            turn_sum = payload.get("turn_summary") or payload.get("turnSummary") or {}
            intent_txt = str(turn_sum.get("intent") or "")
            if not intent_txt:
                intent_txt, _ = extract_user_intent(last_input, limit=150)
            intent_txt = intent_txt or "(Hook 捕获轮次)"
            actions = turn_sum.get("actions") if isinstance(turn_sum.get("actions"), dict) else summarize_turn_actions([])
            is_err = (reason.upper() in _KNOWN_ERROR_REASONS) or bool(err_text) or ("CANCEL" in reason.upper())
            t_status = "Error" if is_err else "Completed"
            outcome = str(turn_sum.get("outcome") or "").strip() or format_outcome_line(
                conclusion=extract_core_conclusion(str(turn_sum.get("assistant_message") or "")),
                turn_status=t_status,
                termination_reason=reason,
                error_text=err_text,
            )
            in_tok = int(turn_sum.get("in_tokens") or 0)
            cache_tok = int(turn_sum.get("cache_tokens") or 0)
            out_tok = int(turn_sum.get("out_tokens") or 0)
            gross_tok = in_tok + cache_tok + out_tok
            models = [model_hint] if model_hint else []
            turns = [
                {
                    "turn_index": int(turn_sum.get("turn_index") or 1),
                    "start_step_index": int(turn_sum.get("start_step_index") or 0),
                    "end_step_index": int(turn_sum.get("end_step_index") or 0),
                    "started_at": now_sec,
                    "ended_at": now_sec,
                    "model": model_hint,
                    "status": t_status,
                    "termination_reason": reason,
                    "in_tokens": in_tok,
                    "cache_tokens": cache_tok,
                    "out_tokens": out_tok,
                    "total_tokens": gross_tok,
                    "intent": _clip_text(redact_secret_text(intent_txt), 150),
                    "intent_search": redact_secret_text(intent_txt),
                    "actions": actions,
                    "outcome": outcome,
                    "conclusion": outcome,
                    "source": "hook",
                }
            ]
            started_at = now_sec
            last_act = now_sec

        reason_up = reason.upper()
        if reason_up in _KNOWN_ERROR_REASONS or bool(err_text) or "CANCEL" in reason_up:
            sess_status = "Error"
        elif turns:
            sess_status = "Error" if turns[-1]["status"] == "Error" else "Completed"
        else:
            sess_status = "Completed"

        with self._db_lock:
            conn = self._conn()
            try:
                existing = conn.execute(
                    "SELECT title, in_tokens, cache_tokens, out_tokens, gross_tokens, subagent_count, provider FROM review_sessions WHERE session_id = ?",
                    (sid,),
                ).fetchone()
                ex_title = str(existing["title"] or "") if existing else ""
                ex_sub_cnt = int(existing["subagent_count"] or 0) if existing else 0
                ex_prov = str(existing["provider"] or "subscription") if existing else "subscription"
                if existing and int(existing["gross_tokens"] or 0) > gross_tok:
                    in_tok = int(existing["in_tokens"] or in_tok)
                    cache_tok = int(existing["cache_tokens"] or cache_tok)
                    out_tok = int(existing["out_tokens"] or out_tok)
                    gross_tok = int(existing["gross_tokens"] or gross_tok)
                if not turns and existing:
                    # Do not clobber existing turns if hook came without transcript
                    pass

                fallback_title = ex_title or (turns[0]["intent"] if turns else sid[:8])
                self._upsert_session_tx(
                    conn,
                    session_id=sid,
                    root_session_id=root_sid,
                    is_subagent=is_subagent,
                    agent_name=agent_name,
                    title=fallback_title,
                    cwd=cwd,
                    surface=surface,
                    provider=ex_prov,
                    models=models,
                    started_at=started_at,
                    last_active_at=last_act,
                    turns=turns,
                    in_tokens=in_tok,
                    cache_tokens=cache_tok,
                    out_tokens=out_tok,
                    gross_tokens=gross_tok,
                    status=sess_status,
                    termination_reason=reason,
                    is_terminal_open=True,
                    subagent_count=ex_sub_cnt,
                    hook_synced=True,
                    last_hook_at=now_sec,
                    transcript_path=tp,
                    transcript_mtime_ns=mt_ns,
                    transcript_size=sz,
                    now_sec=now_sec,
                )
                conn.commit()
            except Exception:
                try:
                    conn.rollback()
                except Exception:
                    pass
                raise

        with self._cfg_lock:
            llm_enabled = bool(self._config.get("llm_async_enabled"))
        if llm_enabled and turns:
            self.llm_worker.enqueue(sid)

        return {
            "ok": True,
            "session_id": sid,
            "cwd": cwd,
            "status": sess_status,
            "termination_reason": reason,
            "turn_count": len(turns),
        }

    def run_mode_b_for_session(
        self,
        session_id: str,
        llm_call_fn: Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Execute Mode B lightweight LLM summary out-of-band & persist result."""
        detail = self.get_session_detail(session_id)
        if not detail:
            return {"ok": False, "error": "session_not_found"}
        turns = detail.get("turns") or []
        if not turns:
            return {"ok": False, "error": "no_turns"}

        fn = llm_call_fn or _ReviewLlmWorker.default_llm_call
        ctx_turns = [
            {
                "turn": t["turn_index"],
                "intent": t["intent"],
                "actions": (t.get("actions") or {}).get("summary_text") or "",
                "outcome": t["outcome"],
                "status": t["status"],
            }
            for t in turns[-6:]
        ]
        llm_input = {
            "title": detail.get("title") or "",
            "cwd": detail.get("cwd_short") or detail.get("cwd") or "",
            "status": detail.get("status") or "",
            "turn_count": detail.get("turn_count") or len(turns),
            "recent_turns": ctx_turns,
        }
        cfg = self.get_config()
        try:
            res = fn(llm_input, cfg)
            llm_summary = _clip_text(redact_secret_text(str(res.get("summary") or "")), 280)
            llm_tags = [
                _clip_text(redact_secret_text(str(tg)), 28)
                for tg in (res.get("tags") or [])[:5]
                if str(tg).strip()
            ]
            llm_model = str(res.get("model") or cfg.get("resolved_model") or "llm")
            now_sec = int(time.time())
            with self._db_lock:
                conn = self._conn()
                try:
                    row = conn.execute(
                        "SELECT session_summary_json, search_text FROM review_sessions WHERE session_id = ?",
                        (session_id,),
                    ).fetchone()
                    if row:
                        sum_obj = json.loads(row["session_summary_json"] or "{}")
                        if llm_summary:
                            sum_obj["mode"] = "B"
                            sum_obj["llm_summary"] = llm_summary
                            sum_obj["llm_tags"] = llm_tags
                            sum_obj["llm_model"] = llm_model
                            sum_obj["llm_updated_at"] = now_sec
                            sum_obj.pop("llm_error", None)
                        extra_search = f"{row['search_text']} {llm_summary} {' '.join(llm_tags)}".lower()
                        conn.execute(
                            "UPDATE review_sessions SET session_summary_json = ?, search_text = ? WHERE session_id = ?",
                            (json.dumps(sum_obj, ensure_ascii=False), extra_search, session_id),
                        )
                        self._sync_fts_row(conn, session_id, extra_search)
                        if llm_summary and turns:
                            conn.execute(
                                """
                                UPDATE review_turns
                                SET mode_b_summary = ?, mode_b_tags_json = ?, mode_b_model = ?
                                WHERE session_id = ? AND turn_index = ?
                                """,
                                (
                                    llm_summary,
                                    json.dumps(llm_tags, ensure_ascii=False),
                                    llm_model,
                                    session_id,
                                    int(turns[-1]["turn_index"]),
                                ),
                            )
                        conn.commit()
                except Exception:
                    try:
                        conn.rollback()
                    except Exception:
                        pass
                    raise
            return {"ok": True, "session_id": session_id, "llm_summary": llm_summary, "tags": llm_tags}
        except Exception as exc:
            err_msg = _clip_text(redact_secret_text(str(exc)), 160)
            with self._db_lock:
                conn = self._conn()
                try:
                    row = conn.execute(
                        "SELECT session_summary_json FROM review_sessions WHERE session_id = ?",
                        (session_id,),
                    ).fetchone()
                    if row:
                        sum_obj = json.loads(row["session_summary_json"] or "{}")
                        sum_obj["llm_error"] = err_msg
                        conn.execute(
                            "UPDATE review_sessions SET session_summary_json = ? WHERE session_id = ?",
                            (json.dumps(sum_obj, ensure_ascii=False), session_id),
                        )
                        conn.commit()
                except Exception:
                    try:
                        conn.rollback()
                    except Exception:
                        pass
            return {"ok": False, "error": err_msg}

    def get_quick_counts(self, include_subagents: bool = False) -> dict[str, int]:
        where = "" if include_subagents else "WHERE is_subagent = 0"
        with self._db_lock:
            conn = self._conn()
            row = conn.execute(
                f"""
                SELECT COUNT(*) AS total,
                       SUM(CASE WHEN status = 'Running' THEN 1 ELSE 0 END) AS running_cnt,
                       SUM(CASE WHEN status = 'Completed' THEN 1 ELSE 0 END) AS completed_cnt,
                       SUM(CASE WHEN status = 'Error' THEN 1 ELSE 0 END) AS error_cnt,
                       SUM(turn_count) AS turns_cnt,
                       SUM(CASE WHEN hook_synced = 1 THEN 1 ELSE 0 END) AS hook_cnt
                FROM review_sessions
                {where}
                """
            ).fetchone()
            return {
                "total_sessions": int(row["total"] or 0),
                "running_count": int(row["running_cnt"] or 0),
                "completed_count": int(row["completed_cnt"] or 0),
                "error_count": int(row["error_cnt"] or 0),
                "total_turns": int(row["turns_cnt"] or 0),
                "hook_synced_count": int(row["hook_cnt"] or 0),
            }

    def get_transcript_path(self, session_id: str) -> str:
        if not session_id:
            return ""
        with self._db_lock:
            conn = self._conn()
            row = conn.execute(
                "SELECT transcript_path FROM review_sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            return str(row["transcript_path"] or "") if row else ""

    def get_transcript_paths(self, session_ids: list[str]) -> dict[str, str]:
        clean_ids = [str(s) for s in session_ids if s]
        if not clean_ids:
            return {}
        out: dict[str, str] = {}
        with self._db_lock:
            conn = self._conn()
            for i in range(0, len(clean_ids), 200):
                chunk = clean_ids[i : i + 200]
                placeholders = ",".join("?" for _ in chunk)
                for row in conn.execute(
                    f"SELECT session_id, transcript_path FROM review_sessions WHERE session_id IN ({placeholders})",
                    chunk,
                ).fetchall():
                    tp = str(row["transcript_path"] or "")
                    if tp:
                        out[str(row["session_id"])] = tp
        return out

    def _hook_status(self, hook_synced_count: int) -> dict[str, Any]:
        hooks_registered = False
        try:
            hooks_file_exists = os.path.isfile(self.hooks_json_path)
        except OSError:
            hooks_file_exists = False
        if hooks_file_exists:
            try:
                with open(self.hooks_json_path, "r", encoding="utf-8", errors="replace") as f:
                    raw = f.read()
                if "agy_stop_review_hook.py" in raw or "agy_dashboard.hooks" in raw:
                    hooks_registered = True
            except Exception:
                pass
        singular_path = os.path.join(os.path.dirname(self.hooks_json_path), "hook.json")
        try:
            legacy_exists = os.path.exists(singular_path)
        except OSError:
            legacy_exists = False
        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        hook_cmd, installer_cmd, hook_label = resolve_hook_commands(repo_root)
        return {
            "hooks_json_path": self.hooks_json_path,
            "hooks_file_exists": hooks_file_exists,
            "hooks_registered": hooks_registered,
            "legacy_singular_hook_exists": legacy_exists,
            "hook_script_path": hook_label,
            "hook_command": hook_cmd,
            "installer_cmd": installer_cmd,
            "hook_synced_count": hook_synced_count,
            "endpoint": self._hook_endpoint,
        }

    @staticmethod
    def _snippet_around(text: str, needle: str, max_len: int = 130) -> str:
        clean = " ".join(str(text or "").split())
        if not clean:
            return ""
        if not needle:
            return _clip_text(clean, max_len)
        idx = clean.lower().find(needle.lower())
        if idx < 0:
            return _clip_text(clean, max_len)
        pad = max(24, (max_len - len(needle)) // 2)
        start = max(0, idx - pad)
        end = min(len(clean), idx + len(needle) + pad)
        seg = clean[start:end].strip()
        if start > 0:
            seg = "…" + seg
        if end < len(clean):
            seg = seg + "…"
        return _clip_text(seg, max_len + 2)

    @classmethod
    def _extract_matched_turns(
        cls,
        turns: list[dict[str, Any]],
        q_tokens: list[str],
    ) -> tuple[list[dict[str, Any]], list[int]]:
        if not turns or not q_tokens:
            return [], []
        hits: list[dict[str, Any]] = []
        hit_indices: list[int] = []
        for t in turns:
            act = t.get("actions") or {}
            cmds_txt = " ".join(
                (c.get("cmd") or "") + " " + (c.get("summary") or "")
                for c in (act.get("commands") or [])
                if isinstance(c, dict)
            )
            fields = [
                ("intent", str(t.get("intent") or "")),
                ("outcome", str(t.get("outcome") or "")),
                (
                    "actions",
                    " ".join(
                        p
                        for p in (
                            str(act.get("summary_text") or ""),
                            " ".join(act.get("files_edited") or []),
                            " ".join(act.get("files_written") or []),
                            " ".join(act.get("subagents") or []),
                            cmds_txt,
                        )
                        if p
                    ),
                ),
                ("mode_b", str(t.get("mode_b_summary") or "")),
            ]
            combined_lo = " ".join(val for _, val in fields if val).lower()
            if not all(tok in combined_lo for tok in q_tokens):
                continue
            t_idx = int(t.get("turn_index") or 0)
            hit_indices.append(t_idx)
            if len(hits) < 6:
                chosen_field = "intent"
                chosen_val = fields[0][1]
                for fname, fval in fields:
                    f_lo = fval.lower()
                    if any(tok in f_lo for tok in q_tokens):
                        chosen_field = fname
                        chosen_val = fval
                        break
                first_tok = next((tok for tok in q_tokens if tok in chosen_val.lower()), q_tokens[0])
                hits.append(
                    {
                        "turn_index": t_idx,
                        "field": chosen_field,
                        "snippet": cls._snippet_around(chosen_val, first_tok, max_len=130),
                        "status": str(t.get("status") or "Completed"),
                        "started_at": int(t.get("started_at") or 0),
                    }
                )
        return hits, hit_indices

    def query_sessions(
        self,
        *,
        range_key: str = "all",
        cwd: str = "",
        status: str = "all",
        query: str = "",
        agent: str = "",
        include_subagents: bool = False,
        include_turns: bool = False,
        order: str = "desc",
        limit: int = 200,
        now_epoch: int | None = None,
    ) -> dict[str, Any]:
        """Query persisted sessions with filters (`cwd`, `agent`, time range, status, keyword search, chronological order)."""
        now_sec = now_epoch or int(time.time())
        rkey = range_key if range_key in _TIME_RANGES else "all"
        dur = _TIME_RANGES[rkey]
        cutoff = (now_sec - dur) if dur > 0 else 0
        ord_norm = "asc" if str(order or "").strip().lower() == "asc" else "desc"
        agent_norm = (agent or "").strip()

        if agent_norm == "__main__":
            eff_include_subagents = False
        elif agent_norm in ("__all__", "__subagent__", "__unnamed__") or bool(agent_norm):
            eff_include_subagents = True
        else:
            eff_include_subagents = bool(include_subagents)

        conds: list[str] = []
        params: list[Any] = []
        if agent_norm == "__subagent__":
            conds.append("is_subagent = 1")
        elif agent_norm == "__unnamed__":
            conds.append("agent_name = ''")
        elif agent_norm and agent_norm not in ("__all__", "__main__"):
            conds.append("LOWER(agent_name) = LOWER(?)")
            params.append(agent_norm)
        elif not eff_include_subagents:
            conds.append("is_subagent = 0")

        if cutoff > 0:
            conds.append("last_active_at >= ?")
            params.append(cutoff)
        if cwd and cwd != "all":
            if cwd == "__unassigned__":
                conds.append("cwd = ''")
            else:
                conds.append("cwd = ?")
                params.append(cwd.rstrip("/"))
        st_norm = (status or "all").strip()
        if st_norm in ("Running", "Completed", "Error"):
            conds.append("status = ?")
            params.append(st_norm)
        q_norm = (query or "").strip().lower()
        q_tokens = [t for t in q_norm.split() if t]
        fts_match = self._build_fts_match(q_tokens) if (q_tokens and self._fts_enabled) else None
        if q_tokens:
            if fts_match:
                conds.append(
                    "session_id IN (SELECT session_id FROM review_sessions_fts WHERE review_sessions_fts MATCH ?)"
                )
                params.append(fts_match)
            for tok in q_tokens:
                conds.append("search_text LIKE ?")
                params.append(f"%{tok}%")

        where_sql = ("WHERE " + " AND ".join(conds)) if conds else ""
        order_sql = (
            "ORDER BY last_active_at ASC, started_at ASC"
            if ord_norm == "asc"
            else "ORDER BY CASE WHEN status = 'Running' THEN 0 ELSE 1 END, last_active_at DESC"
        )

        with self._db_lock:
            conn = self._conn()
            facet_conds = [] if eff_include_subagents else ["is_subagent = 0"]
            facet_params: list[Any] = []
            if cutoff > 0:
                facet_conds.append("last_active_at >= ?")
                facet_params.append(cutoff)
            facet_where = ("WHERE " + " AND ".join(facet_conds)) if facet_conds else ""

            cwd_rows = conn.execute(
                f"""
                SELECT cwd, cwd_short,
                       COUNT(*) AS session_count,
                       SUM(CASE WHEN status = 'Running' THEN 1 ELSE 0 END) AS running_count,
                       SUM(CASE WHEN status = 'Error' THEN 1 ELSE 0 END) AS error_count,
                       MAX(last_active_at) AS last_active_at
                FROM review_sessions
                {facet_where}
                GROUP BY cwd
                ORDER BY last_active_at DESC
                """,
                facet_params,
            ).fetchall()

            counts_row = conn.execute(
                f"""
                SELECT COUNT(*) AS total,
                       SUM(CASE WHEN status = 'Running' THEN 1 ELSE 0 END) AS running_cnt,
                       SUM(CASE WHEN status = 'Completed' THEN 1 ELSE 0 END) AS completed_cnt,
                       SUM(CASE WHEN status = 'Error' THEN 1 ELSE 0 END) AS error_cnt,
                       SUM(turn_count) AS turns_cnt,
                       SUM(CASE WHEN hook_synced = 1 THEN 1 ELSE 0 END) AS hook_cnt
                FROM review_sessions
                {facet_where}
                """,
                facet_params,
            ).fetchone()

            agent_facet_conds: list[str] = []
            agent_facet_params: list[Any] = []
            if cutoff > 0:
                agent_facet_conds.append("last_active_at >= ?")
                agent_facet_params.append(cutoff)
            if cwd and cwd != "all":
                if cwd == "__unassigned__":
                    agent_facet_conds.append("cwd = ''")
                else:
                    agent_facet_conds.append("cwd = ?")
                    agent_facet_params.append(cwd.rstrip("/"))
            agent_facet_where = ("WHERE " + " AND ".join(agent_facet_conds)) if agent_facet_conds else ""

            scope_row = conn.execute(
                f"""
                SELECT COUNT(*) AS total_all,
                       SUM(CASE WHEN is_subagent = 0 THEN 1 ELSE 0 END) AS main_cnt,
                       SUM(CASE WHEN is_subagent = 1 THEN 1 ELSE 0 END) AS sub_cnt
                FROM review_sessions
                {agent_facet_where}
                """,
                agent_facet_params,
            ).fetchone()

            agent_rows = conn.execute(
                f"""
                SELECT agent_name,
                       COUNT(*) AS session_count,
                       SUM(CASE WHEN is_subagent = 1 THEN 1 ELSE 0 END) AS subagent_count,
                       SUM(CASE WHEN status = 'Running' THEN 1 ELSE 0 END) AS running_count,
                       MAX(last_active_at) AS last_active_at
                FROM review_sessions
                {agent_facet_where}
                GROUP BY agent_name
                HAVING agent_name != ''
                ORDER BY running_count DESC, last_active_at DESC
                """,
                agent_facet_params,
            ).fetchall()

            hidden_subagent_matches = 0
            if q_tokens and not eff_include_subagents and agent_norm in ("", "__main__"):
                h_conds = ["is_subagent = 1"]
                h_params: list[Any] = []
                if cutoff > 0:
                    h_conds.append("last_active_at >= ?")
                    h_params.append(cutoff)
                if cwd and cwd != "all":
                    if cwd == "__unassigned__":
                        h_conds.append("cwd = ''")
                    else:
                        h_conds.append("cwd = ?")
                        h_params.append(cwd.rstrip("/"))
                if st_norm in ("Running", "Completed", "Error"):
                    h_conds.append("status = ?")
                    h_params.append(st_norm)
                if fts_match:
                    h_conds.append(
                        "session_id IN (SELECT session_id FROM review_sessions_fts WHERE review_sessions_fts MATCH ?)"
                    )
                    h_params.append(fts_match)
                for tok in q_tokens:
                    h_conds.append("search_text LIKE ?")
                    h_params.append(f"%{tok}%")
                h_row = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM review_sessions WHERE " + " AND ".join(h_conds),
                    h_params,
                ).fetchone()
                hidden_subagent_matches = int(h_row["cnt"] or 0) if h_row else 0

            rows = conn.execute(
                f"""
                SELECT * FROM review_sessions
                {where_sql}
                {order_sql}
                LIMIT ?
                """,
                (*params, max(1, min(int(limit), 500))),
            ).fetchall()

            sids = [str(r["session_id"]) for r in rows]
            turns_by_sid: dict[str, list[dict[str, Any]]] = {}
            preload_sids = sids if (include_turns or len(sids) <= 80) else sids[:80]
            if preload_sids and (include_turns or q_tokens):
                placeholders = ",".join("?" for _ in preload_sids)
                t_rows = conn.execute(
                    f"SELECT * FROM review_turns WHERE session_id IN ({placeholders}) ORDER BY session_id, turn_index ASC",
                    preload_sids,
                ).fetchall()
                for tr in t_rows:
                    turns_by_sid.setdefault(str(tr["session_id"]), []).append(self._row_to_turn(tr))

            sessions_out = []
            for r in rows:
                sid = str(r["session_id"])
                turns_list = turns_by_sid.get(sid)
                s_obj = self._row_to_session(r, turns=turns_list)
                if q_tokens:
                    m_hits, m_indices = self._extract_matched_turns(turns_list or [], q_tokens)
                    s_obj["matched_turns"] = m_hits
                    s_obj["matched_turn_indices"] = m_indices
                else:
                    s_obj["matched_turns"] = []
                    s_obj["matched_turn_indices"] = []
                sessions_out.append(s_obj)

            cwds = [
                {
                    "cwd": str(cr["cwd"] or ""),
                    "cwd_short": str(cr["cwd_short"] or "未绑定工作区"),
                    "session_count": int(cr["session_count"] or 0),
                    "running_count": int(cr["running_count"] or 0),
                    "error_count": int(cr["error_count"] or 0),
                    "last_active_at": int(cr["last_active_at"] or 0),
                }
                for cr in cwd_rows
            ]
            agents = [
                {
                    "agent_name": str(ar["agent_name"] or ""),
                    "session_count": int(ar["session_count"] or 0),
                    "subagent_count": int(ar["subagent_count"] or 0),
                    "running_count": int(ar["running_count"] or 0),
                    "last_active_at": int(ar["last_active_at"] or 0),
                }
                for ar in agent_rows
            ]
            hook_cnt = int(counts_row["hook_cnt"] or 0)
            return {
                "generated_at": now_sec,
                "range": rkey,
                "order": ord_norm,
                "agent": agent_norm,
                "effective_include_subagents": eff_include_subagents,
                "summary": {
                    "total_sessions": int(counts_row["total"] or 0),
                    "running_count": int(counts_row["running_cnt"] or 0),
                    "completed_count": int(counts_row["completed_cnt"] or 0),
                    "error_count": int(counts_row["error_cnt"] or 0),
                    "total_turns": int(counts_row["turns_cnt"] or 0),
                    "hook_synced_count": hook_cnt,
                    "filtered_count": len(sessions_out),
                    "hidden_subagent_match_count": hidden_subagent_matches,
                    "total_all_sessions": int((scope_row["total_all"] if scope_row else 0) or 0),
                    "main_sessions_count": int((scope_row["main_cnt"] if scope_row else 0) or 0),
                    "subagent_sessions_count": int((scope_row["sub_cnt"] if scope_row else 0) or 0),
                    "mode_b_queue_len": self.llm_worker.queue_size(),
                },
                "config": self.get_config(),
                "hook_status": self._hook_status(hook_cnt),
                "cwds": cwds,
                "agents": agents,
                "sessions": sessions_out,
            }

    def get_session_detail(self, session_id: str) -> dict[str, Any] | None:
        if not session_id:
            return None
        with self._db_lock:
            conn = self._conn()
            row = conn.execute(
                "SELECT * FROM review_sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            if row is None:
                return None
            t_rows = conn.execute(
                "SELECT * FROM review_turns WHERE session_id = ? ORDER BY turn_index ASC",
                (session_id,),
            ).fetchall()
            turns = [self._row_to_turn(tr) for tr in t_rows]
            sess = self._row_to_session(row, turns=turns)
            sess["handoff_markdown"] = build_handoff_markdown(sess, turns)
            return sess

    @staticmethod
    def _row_to_turn(row: sqlite3.Row) -> dict[str, Any]:
        try:
            actions = json.loads(row["actions_json"] or "{}")
        except Exception:
            actions = {}
        try:
            b_tags = json.loads(row["mode_b_tags_json"] or "[]")
        except Exception:
            b_tags = []
        return {
            "turn_index": int(row["turn_index"] or 0),
            "start_step_index": int(row["start_step_index"] or 0),
            "end_step_index": int(row["end_step_index"] or 0),
            "started_at": int(row["started_at"] or 0),
            "ended_at": int(row["ended_at"] or 0),
            "model": str(row["model"] or ""),
            "status": str(row["status"] or "Completed"),
            "termination_reason": str(row["termination_reason"] or ""),
            "in_tokens": int(row["in_tokens"] or 0),
            "cache_tokens": int(row["cache_tokens"] or 0),
            "out_tokens": int(row["out_tokens"] or 0),
            "total_tokens": int(row["total_tokens"] or 0),
            "intent": str(row["intent"] or ""),
            "actions": actions,
            "outcome": str(row["outcome"] or ""),
            "conclusion": str(row["conclusion"] or ""),
            "mode_b_summary": str(row["mode_b_summary"] or ""),
            "mode_b_tags": b_tags,
            "mode_b_model": str(row["mode_b_model"] or ""),
            "source": str(row["source"] or "transcript"),
        }

    @staticmethod
    def _row_to_session(row: sqlite3.Row, turns: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        try:
            models = json.loads(row["models_json"] or "[]")
        except Exception:
            models = []
        try:
            summary_obj = json.loads(row["session_summary_json"] or "{}")
        except Exception:
            summary_obj = {}
        sid = str(row["session_id"])
        try:
            ag_name = str(row["agent_name"] or "")
        except Exception:
            ag_name = ""
        sess: dict[str, Any] = {
            "session_id": sid,
            "short_id": sid[:8],
            "root_session_id": str(row["root_session_id"] or sid),
            "is_subagent": bool(row["is_subagent"]),
            "agent_name": ag_name,
            "title": str(row["title"] or sid[:8]),
            "cwd": str(row["cwd"] or ""),
            "cwd_short": str(row["cwd_short"] or "未绑定工作区"),
            "surface": str(row["surface"] or "cli"),
            "provider": str(row["provider"] or "subscription"),
            "models": models,
            "primary_model": str(row["primary_model"] or (models[-1] if models else "")),
            "started_at": int(row["started_at"] or 0),
            "last_active_at": int(row["last_active_at"] or 0),
            "turn_count": int(row["turn_count"] or 0),
            "in_tokens": int(row["in_tokens"] or 0),
            "cache_tokens": int(row["cache_tokens"] or 0),
            "out_tokens": int(row["out_tokens"] or 0),
            "gross_tokens": int(row["gross_tokens"] or 0),
            "status": str(row["status"] or "Completed"),
            "termination_reason": str(row["termination_reason"] or ""),
            "is_terminal_open": bool(row["is_terminal_open"]),
            "subagent_count": int(row["subagent_count"] or 0),
            "hook_synced": bool(row["hook_synced"]),
            "last_hook_at": int(row["last_hook_at"] or 0),
            "session_summary": summary_obj,
        }
        if turns is not None:
            sess["turns"] = turns
            sess["turns_loaded"] = True
            sess["handoff_markdown"] = build_handoff_markdown(sess, turns)
        else:
            sess["turns"] = []
            sess["turns_loaded"] = False
        return sess
