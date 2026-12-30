"""Mobile transcript parsing, selective hydration & tool-call normalization."""

from __future__ import annotations

import json
import os
import re
import time
from typing import Any

from .review_parser import (
    _TRUNCATED_MARKER_RE,
    _XML_BLOCK_RE,
    _clean_path_label,
    _clip_text,
    _decode_tool_arg,
    _parse_iso_epoch,
    extract_core_conclusion,
    extract_user_intent,
    format_outcome_line,
    summarize_turn_actions,
)
from .utils import redact_secret_text


_PROMPT_WRAPPER_TAGS = (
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
)


def extract_full_user_prompt(raw_content: str, *, max_chars: int = 16000) -> str:
    """Extract clean, untruncated user request prose without system prompt scaffolding."""
    if not raw_content:
        return ""
    s = str(raw_content)
    matches = re.findall(
        r"<USER_REQUEST>\s*(.*?)\s*(?:</USER_REQUEST>|$)",
        s,
        flags=re.DOTALL,
    )
    candidate = ""
    for m_txt in reversed(matches):
        cleaned = m_txt.strip()
        if cleaned:
            candidate = cleaned
            break
    if not candidate:
        stripped = s
        for tag in _PROMPT_WRAPPER_TAGS:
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
    candidate = redact_secret_text(candidate).strip()
    if len(candidate) > max_chars:
        candidate = candidate[: max_chars - 1].rstrip() + "…"
    return candidate


def _summarize_tool_call(tc: dict[str, Any], workspace_cwd: str = "") -> dict[str, Any]:
    """Normalize a single tool call object into mobile-friendly structured metadata."""
    name = str(tc.get("name") or "").strip()
    raw_args = tc.get("args") if isinstance(tc.get("args"), dict) else {}
    args = {k: _decode_tool_arg(v) for k, v in raw_args.items()}

    path_raw = str(
        args.get("Path")
        or args.get("AbsolutePath")
        or args.get("TargetFile")
        or args.get("path")
        or ""
    ).strip()
    path_lbl = _clean_path_label(path_raw, workspace_cwd) if path_raw else ""

    cmd_raw = redact_secret_text(str(args.get("CommandLine") or args.get("command") or "").strip())
    cmd_sum = redact_secret_text(str(args.get("toolSummary") or "").strip())
    query_raw = redact_secret_text(
        str(args.get("query") or args.get("Query") or args.get("Pattern") or "").strip()
    )
    role_raw = redact_secret_text(
        str(args.get("Role") or args.get("TypeName") or args.get("name") or "").strip()
    )

    summary = ""
    if name in ("edit_file", "multi_edit_file", "replace_file_content"):
        summary = f"修改 {path_lbl or '文件'}"
    elif name in ("write_file", "write_to_file", "create_file"):
        summary = f"写入 {path_lbl or '文件'}"
    elif name in ("read_file", "view_file", "view_file_outline", "view_code_item"):
        summary = f"读取 {path_lbl or '文件'}"
    elif name in ("run_command", "run_shell", "command_status"):
        short_cmd = cmd_sum or _clip_text(" ".join(cmd_raw.splitlines()), 72)
        summary = f"运行 {short_cmd}" if short_cmd else "执行命令"
    elif name in ("invoke_subagent", "swarm", "manage_subagents", "send_message"):
        summary = f"{name}: {role_raw or _clip_text(str(args.get('action') or ''), 32)}"
    elif name in ("search_web", "grep_search", "find_by_name", "read_url_content"):
        summary = f"{name}: {_clip_text(query_raw or path_lbl, 64)}"
    elif name == "ask_question":
        q_val = args.get("questions")
        q_txt = ""
        if isinstance(q_val, list) and q_val and isinstance(q_val[0], dict):
            q_txt = str(q_val[0].get("question") or "").strip()
        summary = f"询问确认: {_clip_text(q_txt, 64)}" if q_txt else "等待用户选择"
    else:
        summary = _clip_text(f"{name}: {path_lbl or cmd_sum or query_raw}".rstrip(": "), 80) or name

    return {
        "name": name,
        "summary": summary,
        "path": path_lbl,
        "command": _clip_text(cmd_raw, 180) if cmd_raw else "",
        "query": _clip_text(query_raw, 120) if query_raw else "",
    }


def _split_complete_jsonl_bytes(raw: bytes) -> tuple[int, list[bytes]]:
    """Consume strictly through final LF so partial writes wait and line indices stay 1:1 with enumerate(f)."""
    if not raw:
        return 0, []
    last_nl = raw.rfind(b"\n")
    if last_nl == -1:
        return 0, []
    complete = raw[: last_nl + 1]
    return len(complete), complete[:-1].split(b"\n")


def _read_jsonl_lines_indexed(path: str) -> list[tuple[int, dict[str, Any]]]:
    """Read valid JSON object records paired with 0-based JSONL line numbers."""
    rows: list[tuple[int, dict[str, Any]]] = []
    if not path or not os.path.isfile(path):
        return rows
    try:
        with open(path, "rb") as f:
            for idx, raw_line in enumerate(f):
                s = raw_line.strip()
                if not s:
                    continue
                try:
                    obj = json.loads(s)
                except Exception:
                    continue
                if isinstance(obj, dict):
                    rows.append((idx, obj))
    except OSError:
        return []
    return rows


def _hydrate_lines_from_full(
    full_path: str,
    needed_indices: set[int],
) -> dict[int, dict[str, Any]]:
    """Selectively hydrate ONLY the requested line indices from `transcript_full.jsonl`."""
    hydrated: dict[int, dict[str, Any]] = {}
    if not needed_indices or not full_path or not os.path.isfile(full_path):
        return hydrated
    max_needed = max(needed_indices)
    remaining = set(needed_indices)
    try:
        with open(full_path, "rb") as f:
            for idx, raw_line in enumerate(f):
                if idx > max_needed or not remaining:
                    break
                if idx not in remaining:
                    continue
                remaining.discard(idx)
                s = raw_line.strip()
                if not s:
                    continue
                try:
                    obj = json.loads(s)
                except Exception:
                    continue
                if isinstance(obj, dict):
                    hydrated[idx] = obj
    except OSError:
        return hydrated
    return hydrated


def parse_mobile_transcript_turns(
    transcript_path: str,
    full_path: str = "",
    *,
    workspace_cwd: str = "",
    is_session_running: bool = False,
    from_turn: int = 0,
    limit: int = 30,
    order: str = "asc",
    include_thinking: bool = False,
    include_steps: bool = True,
    now_epoch: int = 0,
    max_reply_chars: int = 32000,
) -> dict[str, Any]:
    """Parse transcript.jsonl into paginated, selectively hydrated full mobile turns."""
    now_sec = now_epoch or int(time.time())
    try:
        st = os.stat(transcript_path)
        fallback_mtime = int(st.st_mtime)
    except OSError:
        fallback_mtime = now_sec

    rows = _read_jsonl_lines_indexed(transcript_path)
    if not rows:
        return {
            "turns": [],
            "total_turns": 0,
            "has_more": False,
            "inferred_cwd": workspace_cwd,
        }

    turn_groups: list[dict[str, Any]] = []
    cur_group: dict[str, Any] | None = None

    def _new_group(first_idx: int, prompt_raw: str) -> dict[str, Any]:
        intent_150, _ = extract_user_intent(prompt_raw, limit=150)
        return {
            "line_indices": [first_idx],
            "intent_preview": intent_150,
            "has_non_user_event": False,
        }

    for idx, ev in rows:
        etype = str(ev.get("type") or "")
        if etype == "USER_INPUT":
            raw_content = str(ev.get("content") or "")
            next_intent, _ = extract_user_intent(raw_content, limit=150)
            if (
                cur_group is not None
                and not cur_group["has_non_user_event"]
                and next_intent == cur_group["intent_preview"]
            ):
                cur_group["line_indices"].append(idx)
                continue
            if cur_group is not None:
                turn_groups.append(cur_group)
            cur_group = _new_group(idx, raw_content)
        else:
            if cur_group is None:
                cur_group = _new_group(idx, "[系统/子代理任务自动启动]")
            cur_group["line_indices"].append(idx)
            cur_group["has_non_user_event"] = True

    if cur_group is not None:
        turn_groups.append(cur_group)

    total_turns = len(turn_groups)
    ord_norm = "desc" if (order or "").strip().lower() == "desc" else "asc"
    eff_limit = max(1, min(int(limit), 200))

    indexed_groups = list(enumerate(turn_groups, start=1))
    if ord_norm == "desc":
        if from_turn > 0:
            filtered_groups = [(tno, g) for tno, g in reversed(indexed_groups) if tno <= from_turn]
        else:
            filtered_groups = list(reversed(indexed_groups))
    else:
        if from_turn > 0:
            filtered_groups = [(tno, g) for tno, g in indexed_groups if tno >= from_turn]
        else:
            filtered_groups = indexed_groups

    selected_groups = filtered_groups[:eff_limit]
    has_more = len(filtered_groups) > len(selected_groups)

    row_by_idx = {idx: ev for idx, ev in rows}
    needed_hydrate: set[int] = set()
    for _, grp in selected_groups:
        for line_idx in grp["line_indices"]:
            ev = row_by_idx.get(line_idx) or {}
            trunc = ev.get("truncated_fields") or []
            if not isinstance(trunc, list) or not trunc:
                continue
            trunc_set = {str(x) for x in trunc}
            if "content" in trunc_set or "tool_calls" in trunc_set or (
                include_thinking and "thinking" in trunc_set
            ):
                needed_hydrate.add(line_idx)

    hydrated_map = _hydrate_lines_from_full(full_path, needed_hydrate)

    built_turns: list[dict[str, Any]] = []
    for tno, grp in selected_groups:
        is_last_turn = tno == total_turns
        turn_events: list[tuple[int, dict[str, Any]]] = []
        for lidx in grp["line_indices"]:
            ev = row_by_idx[lidx]
            full_ev = hydrated_map.get(lidx)
            if full_ev is not None:
                merged = dict(ev)
                for k in ("content", "tool_calls", "thinking", "error"):
                    if k in full_ev and full_ev[k] is not None:
                        merged[k] = full_ev[k]
                turn_events.append((lidx, merged))
            else:
                turn_events.append((lidx, ev))

        built = _compile_single_mobile_turn(
            turn_index=tno,
            events=turn_events,
            workspace_cwd=workspace_cwd,
            is_last_turn=is_last_turn,
            is_session_running=is_session_running,
            include_thinking=include_thinking,
            include_steps=include_steps,
            fallback_mtime=fallback_mtime,
            now_sec=now_sec,
            max_reply_chars=max_reply_chars,
        )
        built_turns.append(built)

    return {
        "turns": built_turns,
        "total_turns": total_turns,
        "has_more": has_more,
        "inferred_cwd": workspace_cwd,
    }


def _compile_single_mobile_turn(
    *,
    turn_index: int,
    events: list[tuple[int, dict[str, Any]]],
    workspace_cwd: str,
    is_last_turn: bool,
    is_session_running: bool,
    include_thinking: bool,
    include_steps: bool,
    fallback_mtime: int,
    now_sec: int,
    max_reply_chars: int = 32000,
) -> dict[str, Any]:
    start_step = 0
    end_step = 0
    started_at = 0
    ended_at = 0
    in_tok = cache_tok = out_tok = 0
    primary_model = ""
    user_prompt = ""
    user_intent = ""
    all_tool_calls: list[dict[str, Any]] = []
    error_msgs: list[str] = []
    steps_out: list[dict[str, Any]] = []
    last_non_tool_content = ""
    last_any_content = ""
    last_thinking = ""
    last_planner_status = ""
    last_event_is_error = False
    has_running_step = False
    was_truncated = False

    first_line = events[0][0] if events else 0
    last_line = events[-1][0] if events else 0

    for line_idx, ev in events:
        etype = str(ev.get("type") or "")
        status_raw = str(ev.get("status") or "").upper()
        step_idx = int(ev.get("step_index") or 0)
        ep = _parse_iso_epoch(str(ev.get("created_at") or "")) or fallback_mtime

        if start_step == 0 or (step_idx > 0 and step_idx < start_step):
            start_step = step_idx
        if step_idx > end_step:
            end_step = step_idx
        if started_at == 0 or (ep > 0 and ep < started_at):
            started_at = ep
        if ep > ended_at:
            ended_at = ep

        in_t = int(ev.get("input_tokens") or 0)
        c_t = int(ev.get("cache_read_tokens") or 0)
        o_t = int(ev.get("output_tokens") or 0)
        in_tok += in_t
        cache_tok += c_t
        out_tok += o_t

        mod = str(ev.get("model") or "").strip()
        if mod:
            primary_model = mod

        if status_raw == "RUNNING":
            has_running_step = True

        if etype == "USER_INPUT":
            raw_u = str(ev.get("content") or "")
            if raw_u:
                prompt_full = extract_full_user_prompt(raw_u)
                intent_150, _ = extract_user_intent(raw_u, limit=150)
                if prompt_full:
                    user_prompt = prompt_full
                if intent_150:
                    user_intent = intent_150
            continue

        if etype == "PLANNER_RESPONSE":
            last_planner_status = status_raw or "DONE"
            last_event_is_error = status_raw == "ERROR"
            tcs = ev.get("tool_calls") or []
            if not isinstance(tcs, list):
                tcs = []
            if tcs:
                all_tool_calls.extend(tcs)

            content_raw = str(ev.get("content") or "").strip()
            thinking_raw = str(ev.get("thinking") or "").strip()
            err_val = redact_secret_text(str(ev.get("error") or "").strip())

            content_clean = redact_secret_text(_TRUNCATED_MARKER_RE.sub("", content_raw)).strip()
            if content_clean:
                last_any_content = content_clean
                if not tcs:
                    last_non_tool_content = content_clean
            elif tcs and not last_any_content:
                last_tc = tcs[-1] if isinstance(tcs[-1], dict) else {}
                if last_tc.get("name") == "ask_question":
                    q_args = _decode_tool_arg((last_tc.get("args") or {}).get("questions"))
                    if isinstance(q_args, list) and q_args and isinstance(q_args[0], dict):
                        q_txt = str(q_args[0].get("question") or "").strip()
                        if q_txt:
                            last_non_tool_content = f"等待用户选择: {q_txt}"

            if thinking_raw:
                last_thinking = redact_secret_text(_TRUNCATED_MARKER_RE.sub("", thinking_raw)).strip()
            if err_val:
                error_msgs.append(err_val)
                last_event_is_error = True

            if include_steps and (tcs or content_clean or err_val or status_raw == "RUNNING" or thinking_raw):
                norm_tcs = [_summarize_tool_call(tc, workspace_cwd) for tc in tcs if isinstance(tc, dict)]
                step_entry: dict[str, Any] = {
                    "line_index": line_idx,
                    "step_index": step_idx,
                    "type": etype,
                    "status": status_raw or "DONE",
                    "created_at": ep,
                    "model": mod,
                    "text": _clip_text(content_clean, 4000) if tcs else _clip_text(content_clean, 8000),
                    "tool_calls": norm_tcs,
                    "error": err_val,
                }
                if include_thinking and thinking_raw:
                    step_entry["thinking"] = _clip_text(last_thinking, 4000)
                steps_out.append(step_entry)
            continue

        if etype == "ERROR_MESSAGE" or status_raw == "ERROR" or ev.get("error"):
            err_txt = redact_secret_text(str(ev.get("error") or ev.get("content") or "").strip())
            if err_txt:
                error_msgs.append(err_txt)
            if etype == "ERROR_MESSAGE" or status_raw == "ERROR":
                last_event_is_error = True
            if include_steps and err_txt:
                steps_out.append(
                    {
                        "line_index": line_idx,
                        "step_index": step_idx,
                        "type": etype or "ERROR_MESSAGE",
                        "status": "ERROR",
                        "created_at": ep,
                        "model": mod,
                        "text": "",
                        "tool_calls": [],
                        "error": _clip_text(err_txt, 1500),
                    }
                )

    actions = summarize_turn_actions(all_tool_calls, error_msgs, workspace_cwd=workspace_cwd)
    err_snippet = error_msgs[-1] if error_msgs else ""
    if last_planner_status == "CANCELED":
        turn_reason = "USER_CANCELED"
    elif last_event_is_error:
        turn_reason = "ERROR"
    else:
        turn_reason = "NO_TOOL_CALL"

    if last_event_is_error or last_planner_status == "CANCELED":
        turn_status = "Error"
    elif is_last_turn and (
        is_session_running
        or (
            has_running_step
            and not last_non_tool_content
            and (now_sec - (ended_at or now_sec)) <= 120
        )
        or (
            not last_non_tool_content
            and last_planner_status not in ("CANCELED", "ERROR")
            and (now_sec - (ended_at or 0)) <= 45
        )
    ):
        turn_status = "Running"
        turn_reason = "CASCADE_RUN_STATUS_RUNNING"
    else:
        turn_status = "Completed"

    raw_reply = last_non_tool_content or last_any_content
    if not raw_reply and turn_status == "Running" and last_thinking:
        raw_reply = "💭 思考中: " + _clip_text(last_thinking, 800)

    if len(raw_reply) > max_reply_chars:
        assistant_reply = raw_reply[: max_reply_chars - 1].rstrip() + "…"
        was_truncated = True
    else:
        assistant_reply = raw_reply

    conclusion = extract_core_conclusion(raw_reply, limit=320)
    outcome = format_outcome_line(
        conclusion=conclusion,
        turn_status=turn_status,
        termination_reason=turn_reason,
        error_text=err_snippet if turn_status == "Error" else "",
    )

    out_obj: dict[str, Any] = {
        "turn_index": turn_index,
        "start_step_index": start_step,
        "end_step_index": end_step,
        "started_at": started_at,
        "ended_at": ended_at,
        "model": primary_model,
        "status": turn_status,
        "termination_reason": turn_reason,
        "tokens": {
            "in": in_tok,
            "cache": cache_tok,
            "out": out_tok,
            "total": in_tok + cache_tok + out_tok,
        },
        "user_prompt": user_prompt or user_intent or "(未记录用户输入)",
        "user_intent": user_intent or _clip_text(user_prompt, 150) or "(未记录用户输入)",
        "actions": actions,
        "assistant_reply": assistant_reply,
        "conclusion": conclusion,
        "outcome": outcome,
        "error_text": _clip_text(err_snippet, 1200) if err_snippet else "",
        "truncated": was_truncated,
        "pending_approval": None,
        "line_range": [first_line, last_line],
    }
    if include_thinking:
        out_obj["thinking"] = _clip_text(last_thinking, 12000) if last_thinking else ""
    if include_steps:
        out_obj["steps"] = steps_out[-80:]
    return out_obj
