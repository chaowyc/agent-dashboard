"""Deterministic zero-token Mode A conversation review extractors & transcript turn parser."""

from __future__ import annotations

import json
import os
import re
import time
from collections import Counter
from typing import Any
from urllib.parse import unquote, urlparse

from .utils import parse_iso_epoch as _parse_iso_epoch, redact_secret_text


_XML_BLOCK_RE = re.compile(r"<([A-Za-z0-9_:-]+)[^>]*>.*?</\1>", re.DOTALL)
_TRUNCATED_MARKER_RE = re.compile(r"\[?\.\.\.\s*truncated[^\]]*\]?", re.IGNORECASE)
_CODE_FENCE_RE = re.compile(r"```.*?```", re.DOTALL)
_LEADING_SYSTEM_PREFIXES = (
    "<USER_REQUEST>",
    "<ADDITIONAL_METADATA>",
    "<CONTEXT_SUMMARY>",
    "<CONVERSATION_SUMMARIES>",
    "<CRITICAL_INSTRUCTIONS>",
)
_KNOWN_ERROR_REASONS = frozenset(
    {
        "ERROR",
        "MAX_TOKEN_BUDGET_EXCEEDED",
        "FAILED",
    }
)
_TERMINAL_DONE_REASONS = frozenset(
    {
        "NO_TOOL_CALL",
        "MODEL_STOP",
        "INJECTED_RESPONSE",
        "TERMINAL_STEP_TYPE",
        "USER_CANCELED",
        "MAX_INVOCATIONS",
        "MAX_FORCED_INVOCATIONS",
        "TERMINAL_CUSTOM_HOOK",
    }
)

_EDIT_TOOLS = frozenset({"edit_file", "multi_edit_file", "replace_file_content"})
_WRITE_TOOLS = frozenset({"write_file", "write_to_file", "create_file"})
_READ_TOOLS = frozenset({"read_file", "view_file", "view_file_outline", "view_code_item"})
_CMD_TOOLS = frozenset({"run_command", "run_shell", "command_status"})
_SUBAGENT_TOOLS = frozenset({"invoke_subagent", "swarm", "manage_subagents", "send_message"})
_SEARCH_TOOLS = frozenset({"search_web", "grep_search", "find_by_name", "read_url_content"})

_TIME_RANGES = {
    "1h": 3600,
    "5h": 5 * 3600,
    "24h": 24 * 3600,
    "7d": 7 * 86400,
    "30d": 30 * 86400,
    "all": 0,
}


def _decode_tool_arg(raw_val: Any) -> Any:
    """Safely unwrap protojson double-encoded string args seen in transcript.jsonl."""
    if not isinstance(raw_val, str):
        return raw_val
    s = raw_val.strip()
    if len(s) >= 2 and (
        (s[0] == '"' and s[-1] == '"')
        or (s[0] == "[" and s[-1] == "]")
        or (s[0] == "{" and s[-1] == "}")
    ):
        try:
            return json.loads(s)
        except Exception:
            if s[0] == '"' and s[-1] == '"':
                return s[1:-1]
    return raw_val


def _clean_path_label(path_str: str, workspace_cwd: str = "") -> str:
    """Normalize a file path into a concise project-relative or redacted label."""
    if not path_str:
        return ""
    p = redact_secret_text(str(path_str).strip())
    if p.startswith("file://"):
        try:
            p = unquote(urlparse(p).path)
        except Exception:
            pass
    ws = (workspace_cwd or "").rstrip("/")
    if ws and (p == ws or p.startswith(ws + "/")):
        rel = p[len(ws) :].lstrip("/")
        return rel or os.path.basename(p) or p
    home = os.path.expanduser("~").rstrip("/")
    if home and p.startswith(home + "/"):
        return "~/" + p[len(home) + 1 :]
    return p


def _clip_text(text: str, limit: int) -> str:
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    if limit <= 1:
        return text[:limit]
    return text[: limit - 1].rstrip() + "…"


def extract_user_intent(raw_content: str, limit: int = 150) -> tuple[str, str]:
    """Extract clean user prompt intent (strict <=150 chars) & search excerpt."""
    if not raw_content:
        return "", ""
    s = str(raw_content)

    # Prefer explicit <USER_REQUEST> block (tolerate truncated closing tag)
    matches = re.findall(
        r"<USER_REQUEST>\s*(.*?)\s*(?:</USER_REQUEST>|$)",
        s,
        flags=re.DOTALL,
    )
    candidate = ""
    for m_txt in reversed(matches):
        cleaned_m = m_txt.strip()
        if cleaned_m:
            candidate = cleaned_m
            break
    if not candidate:
        stripped = s
        for tag in (
            "ADDITIONAL_METADATA",
            "CRITICAL_INSTRUCTIONS",
            "CONVERSATION_SUMMARIES",
            "CONTEXT_SUMMARY",
            "identity",
            "terminal_sandbox",
            "skills",
            "guidelines",
            "communication_style",
            "cli_overrides",
            "user_information",
        ):
            stripped = re.sub(
                rf"<{tag}[^>]*>.*?(?:</{tag}>|$)",
                "",
                stripped,
                flags=re.DOTALL | re.IGNORECASE,
            )
        stripped = _XML_BLOCK_RE.sub(" ", stripped)
        candidate = stripped.strip()

    candidate = re.sub(r"</?(?:USER_REQUEST|ADDITIONAL_METADATA|CONTEXT_SUMMARY)[^>]*>", " ", candidate)
    candidate = _TRUNCATED_MARKER_RE.sub(" ", candidate)
    candidate = redact_secret_text(candidate)
    normalized = " ".join(part.strip() for part in candidate.splitlines() if part.strip())
    if not normalized:
        return "", ""
    return _clip_text(normalized, limit), _clip_text(normalized, 600)


def extract_core_conclusion(raw_content: str, limit: int = 320) -> str:
    """Extract the opening conclusion paragraph or key Markdown bullets from assistant output."""
    if not raw_content:
        return ""
    s = str(raw_content)
    s = _TRUNCATED_MARKER_RE.sub("", s)
    s = _CODE_FENCE_RE.sub(" [代码块] ", s)
    s = redact_secret_text(s)
    s = re.sub(r"\[([^\]]+)\]\((?:file|https?|conversation)://[^)]+\)", r"\1", s)

    blocks: list[str] = []
    headings: list[str] = []
    bullets: list[str] = []
    cur_para: list[str] = []

    for raw_line in s.splitlines():
        ln = raw_line.strip()
        if not ln or ln in ("---", "***", "___"):
            if cur_para:
                blocks.append(" ".join(cur_para))
                cur_para = []
            continue
        if re.match(r"^#{1,6}\s+", ln):
            if cur_para:
                blocks.append(" ".join(cur_para))
                cur_para = []
            hd = re.sub(r"^#{1,6}\s+", "", ln).replace("**", "").strip()
            if hd:
                headings.append(hd)
            continue
        ln_clean = ln.replace("**", "").strip()
        if not ln_clean:
            continue
        if re.match(r"^(?:[-*+]|\d+\.)\s+", ln):
            if cur_para:
                blocks.append(" ".join(cur_para))
                cur_para = []
            item = re.sub(r"^(?:[-*+]|\d+\.)\s+", "• ", ln).replace("**", "").strip()
            bullets.append(item)
            if len(bullets) >= 3 and blocks:
                break
        else:
            cur_para.append(ln_clean)
            if len(" ".join(cur_para)) >= limit and not bullets:
                break

    if cur_para:
        blocks.append(" ".join(cur_para))

    parts: list[str] = []
    if blocks:
        parts.append(blocks[0])
    if bullets:
        bullet_line = " | ".join(bullets[:3])
        if not blocks or len(blocks[0]) < 140:
            parts.append(bullet_line)
    if not parts and headings:
        parts.append(headings[0])
    if not parts and len(blocks) > 1:
        parts.append(blocks[1])

    combined = " — ".join(p for p in parts if p).strip()
    if not combined:
        combined = " ".join(s.split())
    return _clip_text(combined, limit)


def summarize_turn_actions(
    tool_calls: list[dict[str, Any]],
    error_msgs: list[str] | None = None,
    *,
    workspace_cwd: str = "",
) -> dict[str, Any]:
    """Build Mode A zero-token structured actions dictionary for one conversation turn."""
    tool_counts: Counter[str] = Counter()
    files_edited: list[str] = []
    files_written: list[str] = []
    files_read: list[str] = []
    commands: list[dict[str, str]] = []
    subagents: list[str] = []
    searches: list[str] = []

    seen_edited: set[str] = set()
    seen_written: set[str] = set()
    seen_read: set[str] = set()
    seen_cmds: set[str] = set()
    seen_subs: set[str] = set()
    seen_searches: set[str] = set()

    for tc in tool_calls:
        if not isinstance(tc, dict):
            continue
        name = str(tc.get("name") or "").strip()
        if not name:
            continue
        tool_counts[name] += 1
        raw_args = tc.get("args") if isinstance(tc.get("args"), dict) else {}
        args = {k: _decode_tool_arg(v) for k, v in raw_args.items()}

        if name in _EDIT_TOOLS:
            p = str(args.get("Path") or args.get("TargetFile") or args.get("path") or "").strip()
            lbl = _clean_path_label(p, workspace_cwd)
            if lbl and lbl not in seen_edited:
                seen_edited.add(lbl)
                files_edited.append(lbl)
        elif name in _WRITE_TOOLS:
            p = str(args.get("Path") or args.get("TargetFile") or args.get("path") or "").strip()
            lbl = _clean_path_label(p, workspace_cwd)
            if lbl and lbl not in seen_written:
                seen_written.add(lbl)
                files_written.append(lbl)
        elif name in _READ_TOOLS:
            p = str(args.get("Path") or args.get("AbsolutePath") or args.get("path") or "").strip()
            lbl = _clean_path_label(p, workspace_cwd)
            if lbl and lbl not in seen_read:
                seen_read.add(lbl)
                files_read.append(lbl)
        elif name in _CMD_TOOLS:
            cmd_line = redact_secret_text(
                str(args.get("CommandLine") or args.get("command") or "").strip()
            )
            cmd_sum = redact_secret_text(str(args.get("toolSummary") or "").strip())
            if cmd_line:
                short_cmd = _clip_text(" ".join(cmd_line.splitlines()), 140)
                if short_cmd not in seen_cmds:
                    seen_cmds.add(short_cmd)
                    commands.append({"cmd": short_cmd, "summary": _clip_text(cmd_sum, 60)})
        elif name in _SUBAGENT_TOOLS:
            role = redact_secret_text(str(args.get("Role") or args.get("TypeName") or args.get("name") or "").strip())
            if role and role not in seen_subs:
                seen_subs.add(role)
                subagents.append(_clip_text(role, 50))
        elif name in _SEARCH_TOOLS:
            q = redact_secret_text(str(args.get("query") or args.get("Query") or args.get("Pattern") or "").strip())
            if q and q not in seen_searches:
                seen_searches.add(q)
                searches.append(_clip_text(q, 80))

    clean_errors = [
        _clip_text(redact_secret_text(" ".join(str(e).splitlines())), 160)
        for e in (error_msgs or [])
        if str(e).strip()
    ]

    summary_parts: list[str] = []
    if files_edited:
        sample = ", ".join(os.path.basename(f) or f for f in files_edited[:3])
        more = f" +{len(files_edited) - 3}" if len(files_edited) > 3 else ""
        summary_parts.append(f"修改 {len(files_edited)} 文件 ({sample}{more})")
    if files_written:
        sample = ", ".join(os.path.basename(f) or f for f in files_written[:3])
        more = f" +{len(files_written) - 3}" if len(files_written) > 3 else ""
        summary_parts.append(f"新建/写入 {len(files_written)} 文件 ({sample}{more})")
    if commands:
        cmd_cnt = sum(tool_counts.get(c, 0) for c in _CMD_TOOLS)
        first_cmd = commands[0]["summary"] or _clip_text(commands[0]["cmd"], 36)
        summary_parts.append(f"执行 {cmd_cnt} 次命令 ({first_cmd})")
    if subagents:
        summary_parts.append(f"调用子代理 ({', '.join(subagents[:2])})")
    if files_read and not (files_edited or files_written or commands):
        summary_parts.append(f"读取 {len(files_read)} 个文件")
    if searches and len(summary_parts) < 3:
        summary_parts.append(f"检索 {len(searches)} 项")

    total_calls = sum(tool_counts.values())
    if total_calls > 0:
        summary_parts.append(f"共 {total_calls} 次工具调用")
    elif clean_errors:
        summary_parts.append(f"异常事件 {len(clean_errors)} 次")
    else:
        summary_parts.append("纯对话回复（无工具调用）")

    return {
        "total_tool_calls": total_calls,
        "tool_counts": dict(tool_counts.most_common(16)),
        "files_edited": files_edited[:30],
        "files_written": files_written[:30],
        "files_read": files_read[:20],
        "commands": commands[:20],
        "subagents": subagents[:10],
        "searches": searches[:10],
        "error_count": len(clean_errors),
        "error_samples": clean_errors[:5],
        "summary_text": " · ".join(summary_parts),
    }


def _infer_cwd_from_tool_calls(tool_calls: list[dict[str, Any]]) -> str:
    """Fallback CWD inference from file paths referenced in tool_calls."""
    counts: Counter[str] = Counter()
    home = os.path.expanduser("~").rstrip("/")
    work_prefix = os.path.join(home, "Work") + "/"
    for tc in tool_calls:
        if not isinstance(tc, dict):
            continue
        raw_args = tc.get("args") if isinstance(tc.get("args"), dict) else {}
        for key in ("Path", "AbsolutePath", "TargetFile", "Cwd", "path"):
            if key not in raw_args:
                continue
            val = _decode_tool_arg(raw_args[key])
            if not isinstance(val, str):
                continue
            p = val.strip()
            if p.startswith(work_prefix):
                rest = p[len(work_prefix) :].split("/", 1)[0]
                if rest:
                    counts[os.path.join(home, "Work", rest)] += 1
            elif p.startswith("/") and key == "Cwd":
                counts[p.rstrip("/")] += 2
    if counts:
        return counts.most_common(1)[0][0]
    return ""


def format_outcome_line(
    *,
    conclusion: str,
    turn_status: str,
    termination_reason: str = "",
    error_text: str = "",
) -> str:
    """Format turn outcome pairing core conclusion + explicit completion state."""
    reason_up = (termination_reason or "").upper()
    if turn_status == "Running":
        badge = "进行中"
        body = conclusion or "Agent 正在执行当前轮次…"
    elif turn_status == "Error":
        badge = "异常中断"
        err_part = _clip_text(redact_secret_text(error_text), 180)
        if conclusion and err_part:
            body = f"{conclusion}（错误: {err_part}）"
        else:
            body = err_part or conclusion or f"执行异常终止 ({termination_reason or 'ERROR'})"
    elif "CANCEL" in reason_up or "INTERRUPT" in reason_up:
        badge = "异常中断 (已取消)"
        body = conclusion or "用户中断或取消本轮执行"
    else:
        badge = "正常完成"
        body = conclusion or "本轮已完成"
    return f"[{badge}] {body}"


def parse_transcript_turns(
    transcript_path: str,
    *,
    workspace_cwd: str = "",
    is_session_running: bool = False,
    now_epoch: int = 0,
    hook_termination: str = "",
    hook_error: str = "",
    fallback_prompt: str = "",
) -> dict[str, Any]:
    """Parse one `transcript.jsonl` file into structured turns + Mode A summaries."""
    now_sec = now_epoch or int(time.time())
    events: list[dict[str, Any]] = []
    try:
        st = os.stat(transcript_path)
        fallback_mtime = int(st.st_mtime)
    except OSError:
        fallback_mtime = now_sec
        st = None

    try:
        with open(transcript_path, "rb") as f:
            raw_bytes = f.read()
    except OSError:
        raw_bytes = b""

    for raw_line in raw_bytes.splitlines():
        s = raw_line.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
        except Exception:
            continue
        if isinstance(obj, dict):
            events.append(obj)

    if not events:
        return {
            "turns": [],
            "inferred_cwd": workspace_cwd,
            "models": [],
            "started_at": 0,
            "last_active_at": 0,
            "in_tokens": 0,
            "cache_tokens": 0,
            "out_tokens": 0,
            "gross_tokens": 0,
            "status": "Running" if is_session_running else "Completed",
            "termination_reason": hook_termination or "",
        }

    raw_turns: list[dict[str, Any]] = []
    cur_turn: dict[str, Any] | None = None
    all_tool_calls: list[dict[str, Any]] = []
    cur_model = ""

    def start_new_turn(
        *,
        step_idx: int,
        ep: int,
        intent_raw: str,
        source: str,
    ) -> dict[str, Any]:
        intent_150, intent_full = extract_user_intent(intent_raw, limit=150)
        return {
            "start_step_index": step_idx,
            "end_step_index": step_idx,
            "started_at": ep,
            "ended_at": ep,
            "intent": intent_150 or fallback_prompt[:150] or "(未记录用户输入)",
            "intent_search": intent_full or intent_150,
            "models": [],
            "model_set": set(),
            "in_tokens": 0,
            "cache_tokens": 0,
            "out_tokens": 0,
            "tool_calls": [],
            "error_msgs": [],
            "last_non_tool_content": "",
            "last_any_content": "",
            "last_thinking": "",
            "last_planner_status": "",
            "last_event_is_error": False,
            "has_running_step": False,
            "source": source,
        }

    for ev in events:
        etype = str(ev.get("type") or "")
        status_raw = str(ev.get("status") or "").upper()
        step_idx = int(ev.get("step_index") or 0)
        ep = _parse_iso_epoch(str(ev.get("created_at") or "")) or fallback_mtime

        if etype == "USER_INPUT":
            raw_content = str(ev.get("content") or "")
            next_intent, _ = extract_user_intent(raw_content, limit=150)
            if (
                cur_turn is not None
                and cur_turn["in_tokens"] == 0
                and cur_turn["out_tokens"] == 0
                and not cur_turn["tool_calls"]
                and not cur_turn["last_any_content"]
                and next_intent == cur_turn["intent"]
            ):
                cur_turn["start_step_index"] = step_idx
                cur_turn["started_at"] = cur_turn["started_at"] or ep
                cur_turn["ended_at"] = max(cur_turn["ended_at"], ep)
                continue

            if cur_turn is not None:
                raw_turns.append(cur_turn)
            cur_turn = start_new_turn(
                step_idx=step_idx,
                ep=ep,
                intent_raw=raw_content,
                source="transcript",
            )
            continue

        if cur_turn is None:
            cur_turn = start_new_turn(
                step_idx=step_idx,
                ep=ep,
                intent_raw=fallback_prompt or "[系统/子代理任务自动启动]",
                source="transcript",
            )

        cur_turn["end_step_index"] = max(cur_turn["end_step_index"], step_idx)
        cur_turn["ended_at"] = max(cur_turn["ended_at"], ep)
        if not cur_turn["started_at"]:
            cur_turn["started_at"] = ep

        in_tok = int(ev.get("input_tokens") or 0)
        cache_tok = int(ev.get("cache_read_tokens") or 0)
        out_tok = int(ev.get("output_tokens") or 0)
        if in_tok or cache_tok or out_tok:
            cur_turn["in_tokens"] += in_tok
            cur_turn["cache_tokens"] += cache_tok
            cur_turn["out_tokens"] += out_tok

        mod = str(ev.get("model") or "").strip()
        if mod:
            cur_model = mod
            if mod not in cur_turn["model_set"]:
                cur_turn["model_set"].add(mod)
                cur_turn["models"].append(mod)

        if status_raw == "RUNNING":
            cur_turn["has_running_step"] = True

        if etype == "PLANNER_RESPONSE":
            cur_turn["last_planner_status"] = status_raw or "DONE"
            cur_turn["last_event_is_error"] = status_raw == "ERROR"
            tcs = ev.get("tool_calls") or []
            if isinstance(tcs, list) and tcs:
                cur_turn["tool_calls"].extend(tcs)
                all_tool_calls.extend(tcs)
            content_txt = str(ev.get("content") or "").strip()
            thinking_txt = str(ev.get("thinking") or "").strip()
            if content_txt:
                cur_turn["last_any_content"] = content_txt
                if not tcs:
                    cur_turn["last_non_tool_content"] = content_txt
            elif not cur_turn["last_any_content"] and tcs:
                last_tc = tcs[-1] if isinstance(tcs[-1], dict) else {}
                if last_tc.get("name") == "ask_question":
                    q_args = _decode_tool_arg((last_tc.get("args") or {}).get("questions"))
                    if isinstance(q_args, list) and q_args and isinstance(q_args[0], dict):
                        q_txt = str(q_args[0].get("question") or "").strip()
                        if q_txt:
                            cur_turn["last_non_tool_content"] = f"等待用户确认: {q_txt}"
            if thinking_txt:
                cur_turn["last_thinking"] = thinking_txt
            err_val = str(ev.get("error") or "").strip()
            if err_val:
                cur_turn["error_msgs"].append(err_val)
                cur_turn["last_event_is_error"] = True

        elif etype == "ERROR_MESSAGE" or status_raw == "ERROR" or ev.get("error"):
            err_txt = str(ev.get("error") or ev.get("content") or "").strip()
            if err_txt:
                cur_turn["error_msgs"].append(err_txt)
            if etype == "ERROR_MESSAGE" or status_raw == "ERROR":
                cur_turn["last_event_is_error"] = True

    if cur_turn is not None:
        raw_turns.append(cur_turn)

    resolved_cwd = (workspace_cwd or "").rstrip("/") or _infer_cwd_from_tool_calls(all_tool_calls)

    built_turns: list[dict[str, Any]] = []
    session_models: list[str] = []
    seen_models: set[str] = set()
    tot_in = tot_cache = tot_out = 0
    started_at = 0
    last_active_at = 0

    total_n = len(raw_turns)
    for idx, rt in enumerate(raw_turns, start=1):
        is_last = idx == total_n
        in_tok = rt["in_tokens"]
        cache_tok = rt["cache_tokens"]
        out_tok = rt["out_tokens"]
        tot_in += in_tok
        tot_cache += cache_tok
        tot_out += out_tok

        for m in rt["models"]:
            if m not in seen_models:
                seen_models.add(m)
                session_models.append(m)
        primary_turn_model = rt["models"][-1] if rt["models"] else cur_model

        if rt["started_at"] and (started_at == 0 or rt["started_at"] < started_at):
            started_at = rt["started_at"]
        if rt["ended_at"] > last_active_at:
            last_active_at = rt["ended_at"]

        actions = summarize_turn_actions(
            rt["tool_calls"],
            rt["error_msgs"],
            workspace_cwd=resolved_cwd,
        )

        turn_reason = ""
        err_snippet = rt["error_msgs"][-1] if rt["error_msgs"] else ""
        if is_last and hook_termination:
            turn_reason = hook_termination
        elif rt["last_planner_status"] == "CANCELED":
            turn_reason = "USER_CANCELED"
        elif rt["last_event_is_error"]:
            turn_reason = "ERROR"
        elif rt["last_non_tool_content"] and rt["last_planner_status"] == "DONE":
            turn_reason = "NO_TOOL_CALL"

        if is_last and (hook_termination or "").upper() in _KNOWN_ERROR_REASONS or (is_last and hook_error):
            turn_status = "Error"
            if hook_error:
                err_snippet = hook_error
        elif rt["last_event_is_error"]:
            turn_status = "Error"
        elif is_last and (
            is_session_running
            or (
                rt["has_running_step"]
                and not rt["last_non_tool_content"]
                and (now_sec - (rt["ended_at"] or now_sec)) <= 120
            )
            or (
                not rt["last_non_tool_content"]
                and rt["last_planner_status"] not in ("CANCELED", "ERROR")
                and (now_sec - (rt["ended_at"] or 0)) <= 45
            )
        ):
            turn_status = "Running"
            turn_reason = turn_reason or "CASCADE_RUN_STATUS_RUNNING"
        elif rt["last_planner_status"] == "CANCELED":
            turn_status = "Error"
        else:
            turn_status = "Completed"
            turn_reason = turn_reason or "NO_TOOL_CALL"

        raw_final = rt["last_non_tool_content"] or rt["last_any_content"]
        if not raw_final and turn_status == "Running" and rt["last_thinking"]:
            raw_final = "思考中: " + rt["last_thinking"].splitlines()[0]
        conclusion = extract_core_conclusion(raw_final, limit=300)
        outcome = format_outcome_line(
            conclusion=conclusion,
            turn_status=turn_status,
            termination_reason=turn_reason,
            error_text=err_snippet if turn_status == "Error" else "",
        )

        built_turns.append(
            {
                "turn_index": idx,
                "start_step_index": rt["start_step_index"],
                "end_step_index": rt["end_step_index"],
                "started_at": rt["started_at"],
                "ended_at": rt["ended_at"],
                "model": primary_turn_model,
                "status": turn_status,
                "termination_reason": turn_reason,
                "in_tokens": in_tok,
                "cache_tokens": cache_tok,
                "out_tokens": out_tok,
                "total_tokens": in_tok + cache_tok + out_tok,
                "intent": rt["intent"],
                "intent_search": rt["intent_search"],
                "actions": actions,
                "outcome": outcome,
                "conclusion": conclusion,
                "mode_b_summary": "",
                "mode_b_tags": [],
                "mode_b_model": "",
                "source": "transcript",
            }
        )

    last_turn = built_turns[-1] if built_turns else None
    sess_status = last_turn["status"] if last_turn else ("Running" if is_session_running else "Completed")
    sess_reason = (last_turn["termination_reason"] if last_turn else "") or hook_termination

    return {
        "turns": built_turns,
        "inferred_cwd": resolved_cwd,
        "models": session_models,
        "started_at": started_at,
        "last_active_at": last_active_at,
        "in_tokens": tot_in,
        "cache_tokens": tot_cache,
        "out_tokens": tot_out,
        "gross_tokens": tot_in + tot_cache + tot_out,
        "status": sess_status,
        "termination_reason": sess_reason,
    }


def _extract_rule_tags(cwd: str, models: list[str], turns: list[dict[str, Any]], title: str) -> list[str]:
    """Generate zero-token Mode A semantic tags from workspace, tools, and prompts."""
    tags: list[str] = []
    seen: set[str] = set()

    def add_tag(val: str) -> None:
        v = val.strip()
        if v and v not in seen and len(tags) < 6:
            seen.add(v)
            tags.append(v)

    if cwd:
        base = os.path.basename(cwd.rstrip("/"))
        if base:
            add_tag(base)

    all_files: list[str] = []
    all_cmds: list[str] = []
    text_blob = (title + " " + " ".join(t.get("intent", "") + " " + t.get("outcome", "") for t in turns[:6])).lower()
    for t in turns:
        act = t.get("actions") or {}
        all_files.extend(act.get("files_edited") or [])
        all_files.extend(act.get("files_written") or [])
        all_cmds.extend((c.get("cmd") or "") for c in (act.get("commands") or []))

    files_s = " ".join(all_files).lower()
    cmds_s = " ".join(all_cmds).lower()
    if any(ext in files_s for ext in (".py", "pytest", "unittest")) or "python" in cmds_s:
        add_tag("Python")
    if any(ext in files_s for ext in (".html", ".css", ".js", ".ts", ".tsx")):
        add_tag("Frontend")
    if any(ext in files_s for ext in (".tex", ".bib")) or any(k in text_blob for k in ("paper", "manuscript", "latex", "arxiv", "conference")):
        add_tag("Paper/LaTeX")
    if "colab" in cmds_s or "colab" in text_blob:
        add_tag("Colab GPU")
    if "git " in cmds_s:
        add_tag("Git")
    if any(k in cmds_s for k in ("pytest", "unittest", "test_", "npm test")):
        add_tag("Testing")
    if any("subagent" in k or "swarm" in k for t in turns for k in (t.get("actions", {}).get("tool_counts") or {})):
        add_tag("Multi-Agent")
    return tags


def build_handoff_markdown(session: dict[str, Any], turns: list[dict[str, Any]]) -> str:
    """Build concise, copy-ready Markdown Handoff summary for cross-session resume."""
    sid = str(session.get("session_id") or "")
    title = str(session.get("title") or sid[:8] or "Untitled Session")
    cwd = str(session.get("cwd") or "未绑定")
    status = str(session.get("status") or "Completed")
    reason = str(session.get("termination_reason") or "")
    models = session.get("models") or []
    model_str = ", ".join(models[:3]) if models else (session.get("primary_model") or "—")
    turn_cnt = int(session.get("turn_count") or len(turns))
    in_t = int(session.get("in_tokens") or 0)
    cache_t = int(session.get("cache_tokens") or 0)
    out_t = int(session.get("out_tokens") or 0)
    gross_t = int(session.get("gross_tokens") or (in_t + cache_t + out_t))

    summary_obj = session.get("session_summary") or {}
    goal = str(summary_obj.get("goal") or (turns[0]["intent"] if turns else title))
    last_outcome = str(summary_obj.get("last_outcome") or (turns[-1]["outcome"] if turns else ""))
    llm_sum = str(summary_obj.get("llm_summary") or "").strip()

    lines: list[str] = [
        f"# AGY Session Handoff: {title}",
        "",
        f"- **Session ID**: `{sid}` (恢复命令: `agy -r {sid}`)",
        f"- **工作目录 (`cwd`)**: `{cwd}`",
        f"- **当前状态**: `{status}`" + (f" (`{reason}`)" if reason else "") + f" · **总轮次**: {turn_cnt} · **模型**: `{model_str}`",
        f"- **累计 Token**: Gross {gross_t:,} (未缓存 {in_t:,} / 缓存 {cache_t:,} / 输出 {out_t:,})",
        "",
        "## 会话目标 (Goal)",
        goal or "—",
    ]
    if llm_sum:
        lines.extend(["", "## 语义摘要 (Mode B)", llm_sum])

    lines.extend(["", "## 关键轮次时间线 (Turns)"])
    if turns:
        if len(turns) <= 10:
            selected = turns
        else:
            keep_idx = {0}
            for i in range(max(1, len(turns) - 5), len(turns)):
                keep_idx.add(i)
            for i, t in enumerate(turns):
                act = t.get("actions") or {}
                if act.get("files_edited") or act.get("files_written") or t.get("status") == "Error":
                    keep_idx.add(i)
                if len(keep_idx) >= 12:
                    break
            selected = [turns[i] for i in sorted(keep_idx)]
            if len(selected) < len(turns):
                lines.append(f"_（共 {len(turns)} 轮，以下摘录核心 {len(selected)} 轮）_")

        for t in selected:
            act_sum = (t.get("actions") or {}).get("summary_text") or "无工具调用"
            out_short = _clip_text(str(t.get("outcome") or ""), 160)
            lines.append(
                f"- **Turn {t.get('turn_index')}** [{t.get('status')}]: "
                f"{t.get('intent')} → {act_sum} → {out_short}"
            )
    else:
        lines.append("- 暂无轮次记录")

    files_changed = summary_obj.get("files_changed") or []
    if files_changed:
        lines.extend(["", "## 改动 / 新建文件 (Files Changed)"])
        for fp in files_changed[:20]:
            lines.append(f"- `{fp}`")

    cmds = summary_obj.get("commands_run") or []
    if cmds:
        lines.extend(["", "## 关键命令 (Key Commands)"])
        for c in cmds[:8]:
            lines.append(f"- `{c}`")

    lines.extend(["", "## 最新结论 / 当前断点 (Last Outcome)", last_outcome or "—"])
    return "\n".join(lines)


def compose_session_summary(
    *,
    session_id: str,
    title: str,
    cwd: str,
    models: list[str],
    turns: list[dict[str, Any]],
    prev_summary: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Assemble session-level Mode A summary preserving any Mode B semantic fields."""
    prev = prev_summary or {}
    goal = title
    for t in turns:
        it = str(t.get("intent") or "").strip()
        if it and not it.startswith("[系统/子代理"):
            goal = it
            break

    files_changed: list[str] = []
    seen_files: set[str] = set()
    cmds_run: list[str] = []
    seen_cmds: set[str] = set()
    for t in turns:
        act = t.get("actions") or {}
        for fp in (act.get("files_written") or []) + (act.get("files_edited") or []):
            if fp and fp not in seen_files:
                seen_files.add(fp)
                files_changed.append(fp)
        for cmd_obj in act.get("commands") or []:
            c_txt = (cmd_obj.get("cmd") or "").strip() if isinstance(cmd_obj, dict) else str(cmd_obj)
            if c_txt and c_txt not in seen_cmds:
                seen_cmds.add(c_txt)
                cmds_run.append(c_txt)

    last_turn = turns[-1] if turns else {}
    latest_intent = str(last_turn.get("intent") or "").strip() or goal
    last_outcome = str(last_turn.get("outcome") or "").strip()
    rule_tags = _extract_rule_tags(cwd, models, turns, title)

    summary_obj: dict[str, Any] = {
        "mode": "B" if prev.get("llm_summary") else "A",
        "goal": goal,
        "latest_intent": latest_intent,
        "completed_turns": sum(1 for t in turns if t.get("status") == "Completed"),
        "error_turns": sum(1 for t in turns if t.get("status") == "Error"),
        "running_turns": sum(1 for t in turns if t.get("status") == "Running"),
        "files_changed": files_changed[:40],
        "commands_run": cmds_run[:25],
        "command_count": sum(
            len(((t.get("actions") or {}).get("commands") or []))
            for t in turns
        ),
        "last_outcome": last_outcome,
        "latest_outcome": last_outcome,
        "tags": rule_tags,
    }
    for k in ("llm_summary", "llm_tags", "llm_model", "llm_updated_at", "llm_digest", "llm_error"):
        if prev.get(k):
            summary_obj[k] = prev[k]
    return summary_obj
