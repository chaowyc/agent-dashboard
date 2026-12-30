"""Feishu / Lark Interactive Card JSON builders (Schema v1 compatible across mobile & desktop)."""

from __future__ import annotations

import json
import os
from datetime import datetime
from typing import Any, Dict, List, Optional

from .transcript_view import beautify_mobile_markdown, clip_markdown_preserving_fences


def _safe_md_code(text: str, limit: int = 3400) -> str:
    s = (text or "").replace("```", "'''").strip()
    if len(s) > limit:
        s = "…(已截断前文)\n" + s[-limit:]
    return s or "(无输出)"


def _clip(text: str, limit: int) -> str:
    s = (text or "").strip()
    if limit <= 0:
        return ""
    if len(s) <= limit:
        return s
    if limit <= 1:
        return s[:limit]
    return s[: limit - 1].rstrip() + "…"


def _short_cwd(cwd: str) -> str:
    s = (cwd or "").strip()
    if not s:
        return "-"
    home = os.path.expanduser("~")
    if home and home != "/" and (s == home or s.startswith(home + "/")):
        return "~" + s[len(home) :]
    return s


def _status_badge(status: str) -> str:
    st = (status or "").lower()
    if st == "waiting_approval":
        return "🟠 等待审批"
    if st == "running":
        return "🔵 运行中"
    if st == "error":
        return "🔴 异常停止"
    if st == "exited":
        return "⚫ 已退出"
    return "🟢 空闲待命"


def _turn_status_icon(status: str) -> str:
    st = (status or "").lower()
    if st == "running":
        return "🔵"
    if st == "error":
        return "🔴"
    return "✅"


def _fmt_time(ts: int) -> str:
    if not ts:
        return "--:--:--"
    try:
        return datetime.fromtimestamp(int(ts)).strftime("%H:%M:%S")
    except Exception:
        return "--:--:--"


def _fmt_duration(sec: Any) -> str:
    try:
        total = max(0, int(sec or 0))
    except (TypeError, ValueError):
        return "0秒"
    if total < 60:
        return f"{total}秒"
    mins, rem_s = divmod(total, 60)
    if mins < 60:
        return f"{mins}分{rem_s:02d}秒"
    hrs, rem_m = divmod(mins, 60)
    return f"{hrs}小时{rem_m:02d}分"


def _button(
    label: str,
    value: Dict[str, Any],
    btn_type: str = "default",
) -> Dict[str, Any]:
    return {
        "tag": "button",
        "text": {"tag": "plain_text", "content": label},
        "type": btn_type,
        "value": value,
    }


def _card_json_bytes(card: Dict[str, Any]) -> int:
    return len(json.dumps(card, ensure_ascii=False).encode("utf-8"))


def _fit_card_payload_budget(
    card: Dict[str, Any],
    *,
    max_bytes: int = 26000,
    max_elements: int = 44,
) -> Dict[str, Any]:
    """Ensure Feishu/Lark card stays safely below payload (~30KB) and element (~50) limits."""
    elements = card.get("elements")
    if not isinstance(elements, list):
        return card
    if len(elements) <= max_elements and _card_json_bytes(card) <= max_bytes:
        return card

    # Preserve top bar (global strip + optional feedback + cockpit tabs) and trailing footer (hr + header + action(s) + note)
    footer_start = len(elements)
    while footer_start > 1 and footer_start > len(elements) - 3:
        tag = str(elements[footer_start - 1].get("tag") or "")
        if tag in ("note", "action"):
            footer_start -= 1
        else:
            break
    if footer_start > 1 and elements[footer_start - 1].get("tag") == "markdown":
        md_txt = str(elements[footer_start - 1].get("content") or "")
        if md_txt.startswith("**🌐 全局") or md_txt.startswith("**🔀 切换"):
            footer_start -= 1
            if footer_start > 1 and elements[footer_start - 1].get("tag") == "hr":
                footer_start -= 1

    body_start = 1
    if len(elements) > 5 and elements[2].get("tag") == "action" and elements[3].get("tag") == "hr":
        body_start = 4
    elif len(elements) > 4 and elements[1].get("tag") == "action" and elements[2].get("tag") == "hr":
        body_start = 3
    elif len(elements) > 3 and elements[1].get("tag") == "hr":
        body_start = 2
    body_start = min(body_start, footer_start)

    head = list(elements[:body_start])
    body = list(elements[body_start:footer_start])
    tail = list(elements[footer_start:])

    def _rebuild(extra_note: str = "") -> Dict[str, Any]:
        combined = list(head) + list(body)
        if extra_note:
            combined.append({"tag": "markdown", "content": extra_note})
        combined.extend(tail)
        out = dict(card)
        out["elements"] = combined
        return out

    # Pass 1: Strip interior dividers (`hr`) from bottom up if element budget is tight
    if len(head) + len(body) + len(tail) > max_elements:
        for i in range(len(body) - 1, -1, -1):
            if body[i].get("tag") == "hr":
                body.pop(i)
                if len(head) + len(body) + len(tail) <= max_elements:
                    break

    # Pass 2: Progressively compress longest interior markdown blocks (preserving fenced codeblocks)
    cur = _rebuild()
    if _card_json_bytes(cur) > max_bytes:
        for limit in (900, 600, 380, 220, 140):
            changed = False
            for idx, el in enumerate(body):
                if el.get("tag") == "markdown":
                    txt = str(el.get("content") or "")
                    if len(txt) > limit:
                        body[idx] = {
                            **el,
                            "content": clip_markdown_preserving_fences(txt, limit, suffix="\n…(精简显示)"),
                        }
                        changed = True
            if changed:
                cur = _rebuild()
                if _card_json_bytes(cur) <= max_bytes and len(cur["elements"]) <= max_elements:
                    return cur

    # Pass 3: Trim trailing interior session blocks (markdown + paired action) until within both caps
    dropped_items = 0
    while len(body) > 1 and (
        len(head) + len(body) + len(tail) + (1 if dropped_items > 0 else 0) > max_elements
        or _card_json_bytes(
            _rebuild(
                f"… 其余 {dropped_items} 项受飞书单卡体积限制已折叠，请发送 `/ctx <#id>` 查看详情。"
                if dropped_items > 0
                else ""
            )
        )
        > max_bytes
    ):
        last_el = body.pop()
        if last_el.get("tag") == "markdown":
            dropped_items += 1
        elif last_el.get("tag") == "action" and body and body[-1].get("tag") == "markdown":
            # Drop the paired markdown item together with its action bar
            if len(body) > 1 or len(head) > 1:
                body.pop()
                dropped_items += 1
        # Also remove dangling trailing divider
        while body and body[-1].get("tag") == "hr":
            body.pop()

    fold_msg = (
        f"… 其余 {dropped_items} 项受飞书单卡体积限制已折叠，请发送 `/ctx <#id>` 查看详情。"
        if dropped_items > 0
        else ""
    )
    if not fold_msg and tail and tail[0].get("tag") == "hr":
        while body and body[-1].get("tag") == "hr":
            body.pop()
    return _rebuild(fold_msg)


def _remote_toggle_button(
    rc_obj: Optional[Dict[str, Any]],
    *,
    patch: int = 1,
    connect_type: str = "default",
) -> Dict[str, Any]:
    """1-tap On-Demand Remote Control button shown on every Feishu card."""
    rc = rc_obj if isinstance(rc_obj, dict) else {}
    running = bool(rc.get("running"))
    cloud = rc.get("cloud_connected")
    st = str(rc.get("status") or "").lower()
    if (running and cloud is False) or st == "degraded":
        return _button("🔄 重连 Remote", {"cmd": "remote_restart", "patch": patch}, "danger")
    if running:
        return _button("🔌 断开 Remote", {"cmd": "remote_stop", "patch": patch}, "default")
    return _button("🔗 连接 Remote", {"cmd": "remote_connect", "patch": patch}, connect_type)


def build_session_list_card(
    sessions: List[Dict[str, Any]],
    focus_id: Optional[int],
    *,
    remote_control: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    now_str = datetime.now().strftime("%H:%M:%S")
    waiting_cnt = sum(1 for s in sessions if s.get("status") == "waiting_approval")
    running_cnt = sum(1 for s in sessions if s.get("status") == "running")

    header_template = "orange" if waiting_cnt > 0 else ("blue" if running_cnt > 0 else "green")
    title = f"🖥️ AGY 会话总览 ({len(sessions)} 个活跃实例)"

    elements: List[Dict[str, Any]] = []
    if not sessions:
        elements.append(
            {
                "tag": "markdown",
                "content": (
                    "当前本机未检测到运行中的交互式 `agy` 终端会话。\n\n"
                    "可发送 `/new <目录路径> <初始指令>` 远程新建一个 iTerm2 `agy` 会话。"
                ),
            }
        )
    else:
        for idx, sess in enumerate(sessions[:12]):
            sid = int(sess["short_id"])
            is_focus = focus_id is not None and sid == focus_id
            proj = sess.get("project") or "(project)"
            cwd = _short_cwd(str(sess.get("cwd") or "-"))
            badge = _status_badge(sess.get("status") or "idle")
            focus_mark = " 🎯 **[当前焦点]**" if is_focus else ""
            title_hint = _clip(str(sess.get("title") or ""), 56)
            cid_short = (sess.get("conversation_id") or "")[:8]
            tty = (sess.get("tty") or "").replace("/dev/", "")
            snip = _clip(
                str(sess.get("screen_snippet") or sess.get("last_summary") or "就绪"),
                110,
            ).replace("`", "'")

            lines = [
                f"**#{sid} [{proj}]** · {badge}{focus_mark}",
                f"📁 `{cwd}`  ·  `{tty}`" + (f"  ·  `cid:{cid_short}`" if cid_short else ""),
            ]
            if title_hint:
                lines.append(f"📝 {title_hint}")
            lines.append(f"💬 `{snip}`")

            elements.append({"tag": "markdown", "content": "\n".join(lines)})

            has_cid = bool(str(sess.get("conversation_id") or "").strip())
            view_label = f"💬 上下文 #{sid}" if has_cid else f"👁️ 看进度 #{sid}"
            actions: List[Dict[str, Any]] = [
                _button(view_label, {"cmd": "peek", "sid": sid}, "default"),
                _button(
                    f"✅ 已设为焦点 #{sid}" if is_focus else f"🎯 设为当前 #{sid}",
                    {"cmd": "use", "sid": sid},
                    "default" if is_focus else "primary",
                ),
            ]
            if sess.get("status") == "waiting_approval":
                actions.append(_button(f"✅ 批准 #{sid}", {"cmd": "ok", "sid": sid}, "primary"))
                actions.append(_button(f"❌ 拒绝 #{sid}", {"cmd": "no", "sid": sid}, "danger"))
            elif sess.get("status") == "running":
                actions.append(_button(f"🛑 中断 #{sid}", {"cmd": "stop", "sid": sid}, "danger"))

            elements.append({"tag": "action", "actions": actions})
            if idx < len(sessions[:12]) - 1:
                elements.append({"tag": "hr"})

        if len(sessions) > 12:
            elements.append(
                {
                    "tag": "markdown",
                    "content": f"… 其余 {len(sessions) - 12} 个会话未展开，请直接使用 `/peek <#id>` 或 `/use <#id>`。",
                }
            )

    elements.append(
        {
            "tag": "action",
            "actions": [
                _button("📊 汇报进展", {"cmd": "report"}, "primary"),
                _button("🔄 刷新", {"cmd": "list"}, "default"),
                _button("🛡️ 防休眠/远程", {"cmd": "away_status"}, "default"),
                _remote_toggle_button(remote_control, patch=1),
                _button("📖 帮助", {"cmd": "help"}, "default"),
            ],
        }
    )
    elements.append(
        {
            "tag": "note",
            "elements": [
                {
                    "tag": "plain_text",
                    "content": f"刷新于 {now_str} · 设好焦点后直接发送纯文本即可下发给当前会话",
                }
            ],
        }
    )

    return _fit_card_payload_budget(
        {
            "config": {"wide_screen_mode": True, "enable_forward": True},
            "header": {
                "template": header_template,
                "title": {"tag": "plain_text", "content": title},
            },
            "elements": elements,
        }
    )


def build_context_card(
    session: Dict[str, Any],
    conv_view: Dict[str, Any],
    *,
    focus_id: Optional[int] = None,
    live_tail: str = "",
    remote_control: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Mobile-first conversation context & clickable Turn Mini-Map card (zero extra tokens)."""
    sid = int(session["short_id"])
    is_focus = focus_id is not None and sid == focus_id
    proj = session.get("project") or "(project)"
    status = str(session.get("status") or "idle")
    badge = _status_badge(status)
    cid_short = str(session.get("conversation_id") or conv_view.get("conversation_id") or "")[:8]
    total_n = int(conv_view.get("turn_count") or 0)
    sel = conv_view.get("selected_turn")
    sel_no = int(sel["turn_no"]) if isinstance(sel, dict) else total_n

    if status == "waiting_approval":
        template = "orange"
    elif status == "running":
        template = "blue"
    elif isinstance(sel, dict) and sel.get("status") == "error":
        template = "red"
    else:
        template = "indigo"

    turn_suffix = f"(T{sel_no}/{total_n})" if total_n > 0 else "(暂无轮次)"
    header_title = f"💬 #{sid} [{proj}] 对话上下文 {turn_suffix}"

    meta_lines = [
        f"**状态:** {badge}" + ("  ·  🎯 **当前焦点**" if is_focus else ""),
        f"**目录:** `{_short_cwd(str(session.get('cwd') or '-'))}`"
        + (f"  ·  `cid:{cid_short}`" if cid_short else ""),
    ]

    elements: List[Dict[str, Any]] = [
        {"tag": "markdown", "content": "\n".join(meta_lines)},
    ]

    window_turns = conv_view.get("window_turns") or []
    win_start = int(conv_view.get("window_start") or 0)
    win_end = int(conv_view.get("window_end") or 0)
    page_size = int(conv_view.get("page_size") or 5)

    if window_turns:
        elements.append({"tag": "hr"})
        map_lines = [f"**🗺️ 对话地图 (共 {total_n} 轮 · 第 {win_start + 1}–{win_end} 轮)**"]
        for t in window_turns:
            tno = int(t["turn_no"])
            ptr = "👉 " if tno == sel_no else "· "
            icon = _turn_status_icon(str(t.get("status") or "done"))
            t_time = str(t.get("time_label") or "--:--")
            tc_cnt = int(t.get("tool_count") or 0)
            step_lbl = f"{tc_cnt}步" if tc_cnt > 0 else "对话"
            lbl_txt = _clip(str(t.get("mini_label") or ""), 32).replace("`", "'").replace("\n", " ")
            map_lines.append(f"{ptr}**T{tno}** {icon} `{t_time}` {lbl_txt} _({step_lbl})_")
        elements.append({"tag": "markdown", "content": "\n".join(map_lines)})

        # Mini-Map Turn selector buttons (up to 5 per row)
        jump_btns: List[Dict[str, Any]] = []
        for t in window_turns[:5]:
            tno = int(t["turn_no"])
            is_sel = tno == sel_no
            jump_btns.append(
                _button(
                    f"📍 T{tno}" if is_sel else f"T{tno}",
                    {"cmd": "ctx", "sid": sid, "turn": tno, "p": win_start, "patch": 1},
                    "primary" if is_sel else "default",
                )
            )
        if jump_btns:
            elements.append({"tag": "action", "actions": jump_btns})

        # Pagination + refresh + raw terminal toggle row
        nav_btns: List[Dict[str, Any]] = []
        if win_start > 0:
            prev_p = max(0, win_start - page_size)
            nav_btns.append(
                _button(
                    "⬅️ 更早",
                    {"cmd": "ctx", "sid": sid, "turn": sel_no, "p": prev_p, "patch": 1},
                    "default",
                )
            )
        if win_end < total_n:
            next_p = min(max(0, total_n - page_size), win_start + page_size)
            nav_btns.append(
                _button(
                    "➡️ 较新",
                    {"cmd": "ctx", "sid": sid, "turn": sel_no, "p": next_p, "patch": 1},
                    "default",
                )
            )
        if sel_no != total_n and total_n > 0:
            nav_btns.append(
                _button(
                    f"⏭️ 最新 T{total_n}",
                    {"cmd": "ctx", "sid": sid, "turn": total_n, "patch": 1},
                    "default",
                )
            )
        nav_btns.append(
            _button(
                "🔄 刷新",
                {"cmd": "ctx", "sid": sid, "turn": sel_no, "p": win_start, "patch": 1},
                "default",
            )
        )
        nav_btns.append(_button("⬅️ 返回汇报", {"cmd": "report", "patch": 1}, "default"))
        if len(nav_btns) < 5:
            nav_btns.append(_button("🖥️ 原始终端", {"cmd": "raw", "sid": sid, "patch": 1}, "default"))
        elements.append({"tag": "action", "actions": nav_btns[:5]})

    elements.append({"tag": "hr"})

    if isinstance(sel, dict):
        turn_blocks: List[str] = []
        brief_sum = str(sel.get("brief_summary") or "").strip()
        if brief_sum:
            turn_blocks.append(f"**📝 本轮简要总结 (T{sel_no})**\n{beautify_mobile_markdown(brief_sum)}")
        turn_blocks.append(
            f"**👤 你的指令 (T{sel_no} · {sel.get('time_label') or '--:--'})**\n{sel.get('user_prompt') or '(未记录)'}"
        )
        steps = sel.get("steps") or []
        if steps:
            step_lines = "\n".join(str(s.get("text") or "") for s in steps[:10] if s.get("text"))
            if step_lines:
                turn_blocks.append(f"**🔧 执行脉络 ({int(sel.get('tool_count') or 0)} 次工具调用)**\n{step_lines}")

        edited_files = sel.get("edited_files") or []
        if edited_files:
            files_str = "、".join(f"`{fn}`" for fn in edited_files[:6])
            turn_blocks.append(f"**📁 涉及文件:** {files_str}")

        reply = str(sel.get("assistant_reply") or "").strip()
        thinking = str(sel.get("thinking_preview") or "").strip()
        err_txt = str(sel.get("error_text") or "").strip()
        if reply:
            turn_blocks.append(f"**🤖 助手回复**\n{reply}")
        elif thinking:
            turn_blocks.append(f"**💭 思考进展**\n{thinking}")
        else:
            turn_blocks.append("**🤖 助手回复**\n_本轮暂无文本输出_")

        if err_txt:
            turn_blocks.append(f"**❌ 异常信息**\n{err_txt}")

        elements.append({"tag": "markdown", "content": "\n\n".join(turn_blocks)})
    else:
        elements.append({"tag": "markdown", "content": "_当前对话尚无历史轮次记录。_"})

    if sel_no == total_n and live_tail and live_tail.strip():
        elements.append(
            {
                "tag": "markdown",
                "content": f"**📺 当前终端实况 (最新尾部)**\n```text\n{_safe_md_code(live_tail, limit=1350)}\n```",
            }
        )

    ctrl_actions: List[Dict[str, Any]] = [
        _button(
            "✅ 当前焦点" if is_focus else f"🎯 设为当前 #{sid}",
            {"cmd": "use", "sid": sid},
            "default" if is_focus else "primary",
        )
    ]
    if status == "waiting_approval":
        ctrl_actions.append(_button("✅ 批准执行", {"cmd": "ok", "sid": sid}, "primary"))
        ctrl_actions.append(_button("❌ 拒绝", {"cmd": "no", "sid": sid}, "danger"))
    elif status == "running":
        ctrl_actions.append(_button("🛑 中断 Esc", {"cmd": "stop", "sid": sid}, "danger"))
    if not window_turns:
        ctrl_actions.append(_button("⬅️ 返回汇报", {"cmd": "report", "patch": 1}, "default"))
    ctrl_actions.append(_remote_toggle_button(remote_control, patch=1))
    if len(ctrl_actions) < 5:
        ctrl_actions.append(_button("📊 汇报进展", {"cmd": "report", "patch": 1}, "default"))
    elements.append({"tag": "action", "actions": ctrl_actions[:5]})

    elements.append(
        {
            "tag": "note",
            "elements": [
                {
                    "tag": "plain_text",
                    "content": (
                        f"刷新于 {datetime.now().strftime('%H:%M:%S')} · 零 Token 本地解析 · "
                        f"发送 /ctx {sid} T<轮次> 可直达任意轮次，/raw {sid} 看原始终端"
                    ),
                }
            ],
        }
    )

    return _fit_card_payload_budget(
        {
            "config": {"wide_screen_mode": True, "enable_forward": True},
            "header": {
                "template": template,
                "title": {"tag": "plain_text", "content": header_title},
            },
            "elements": elements,
        }
    )


def build_peek_card(
    session: Dict[str, Any],
    tail_text: str,
    focus_id: Optional[int],
    *,
    remote_control: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    sid = int(session["short_id"])
    is_focus = focus_id is not None and sid == focus_id
    proj = session.get("project") or "(project)"
    status = str(session.get("status") or "idle")
    badge = _status_badge(status)
    has_cid = bool(str(session.get("conversation_id") or "").strip())
    template = "orange" if status == "waiting_approval" else ("blue" if status == "running" else "wathet")

    meta_lines = [
        f"**状态:** {badge}" + ("  ·  🎯 **当前焦点会话**" if is_focus else ""),
        f"**目录:** `{_short_cwd(str(session.get('cwd') or '-'))}`  (`{session.get('tty') or '-'}`)",
    ]
    if session.get("title"):
        meta_lines.append(f"**主题:** {_clip(str(session['title']), 72)}")

    screen_md = f"```text\n{_safe_md_code(tail_text)}\n```"

    nav_actions: List[Dict[str, Any]] = [
        _button("🔄 刷新画面", {"cmd": "raw", "sid": sid, "patch": 1}, "default"),
    ]
    if has_cid:
        nav_actions.append(_button("💬 详情总结", {"cmd": "ctx", "sid": sid, "patch": 1}, "primary"))
    nav_actions.append(_button("📊 汇报进展", {"cmd": "report", "patch": 1}, "default"))

    ctrl_actions: List[Dict[str, Any]] = [
        _button(
            "✅ 当前焦点" if is_focus else f"🎯 设为当前 #{sid}",
            {"cmd": "use", "sid": sid},
            "default" if is_focus else "primary",
        ),
    ]
    if status == "waiting_approval":
        ctrl_actions.append(_button("✅ 批准执行", {"cmd": "ok", "sid": sid}, "primary"))
        ctrl_actions.append(_button("❌ 拒绝", {"cmd": "no", "sid": sid}, "danger"))
    else:
        ctrl_actions.append(_button("🛑 发送中断 (Esc)", {"cmd": "stop", "sid": sid}, "danger"))
    ctrl_actions.append(_remote_toggle_button(remote_control, patch=1))
    ctrl_actions.append(_button("🎛️ 驾驶舱", {"cmd": "cockpit", "tab": "focus", "sid": sid, "patch": 1}, "default"))

    return {
        "config": {"wide_screen_mode": True, "enable_forward": True},
        "header": {
            "template": template,
            "title": {"tag": "plain_text", "content": f"📺 #{sid} [{proj}] 实时终端画面"},
        },
        "elements": [
            {"tag": "markdown", "content": "\n".join(meta_lines)},
            {"tag": "markdown", "content": screen_md},
            {"tag": "action", "actions": nav_actions},
            {"tag": "action", "actions": ctrl_actions[:5]},
            {
                "tag": "note",
                "elements": [
                    {
                        "tag": "plain_text",
                        "content": f"抓取于 {datetime.now().strftime('%H:%M:%S')} · 已去除边框杂讯 · /send {sid} <指令> 或直接发纯文本",
                    }
                ],
            },
        ],
    }


def build_remote_control_card(
    rc_res: Dict[str, Any],
    *,
    patch_self: bool = True,
) -> Dict[str, Any]:
    """Feishu status & one-tap On-Demand connect/disconnect card for `agy remote-control`."""
    rc = rc_res.get("remote_control") if isinstance(rc_res.get("remote_control"), dict) else {}
    ar = rc.get("auto_reconnect") if isinstance(rc.get("auto_reconnect"), dict) else {}
    running = bool(rc.get("running"))
    cloud_connected = rc.get("cloud_connected")
    rc_status = str(rc.get("status") or ("running" if running else "stopped")).lower()
    is_fallback = bool(rc_res.get("fallback"))
    patch_flag = 1 if patch_self else 0

    if running and cloud_connected is True:
        template = "green"
        header_title = "🟢 AGY Remote 隧道在线"
    elif running and cloud_connected is None:
        template = "blue"
        header_title = "🔵 AGY Remote 正在建立连接"
    elif (running and cloud_connected is False) or rc_status == "degraded":
        template = "red"
        header_title = "🔴 AGY Remote 隧道异常断连"
    else:
        template = "wathet"
        header_title = "⚪ AGY Remote 未开启 (按需待命)"

    lines: List[str] = []
    if rc_res.get("message"):
        lines.append(f"**操作结果:** {_clip(str(rc_res['message']), 220)}")

    state_lbl = str(rc.get("state_label") or rc.get("status") or ("在线" if running else "已停止 (按需待命)"))
    source_lbl = "本机直连降级 (Dashboard 离线)" if is_fallback else "AGY Dashboard 按需控制"
    lines.append(f"**连接状态:** `{state_lbl}`  ·  **通道:** `{source_lbl}`")

    meta_parts: List[str] = []
    inst = str(rc.get("instance_name") or "").strip()
    if inst:
        meta_parts.append(f"实例 `{_clip(inst, 48)}`")
    if rc.get("pid"):
        meta_parts.append(f"PID `{rc['pid']}`")
    if rc.get("outbound_conns") is not None:
        meta_parts.append(f"出站连接 `{rc['outbound_conns']}`")
    if rc.get("uptime_sec"):
        meta_parts.append(f"已运行 `{_fmt_duration(rc['uptime_sec'])}`")
    if meta_parts:
        lines.append("**进程详情:** " + "  ·  ".join(meta_parts))

    if ar:
        ar_enabled = "自动重连中" if ar.get("enabled", False) else "按需模式 (不主动轮询重连)"
        breaker = "⛔ **已熔断**" if ar.get("circuit_open") else "正常"
        fails = int(ar.get("consecutive_failures") or 0)
        total_rec = int(ar.get("total_reconnects") or 0)
        lines.append(
            f"**运行模式:** `{ar_enabled}`  ·  **熔断器:** {breaker}  ·  **连续失败:** `{fails}`  ·  **累计恢复:** `{total_rec}`"
        )
        if ar.get("circuit_reason"):
            lines.append(f"**熔断原因:** {_clip(str(ar['circuit_reason']), 180)}")

    cloud_reason = str(rc.get("cloud_reason") or "").strip()
    err_txt = str(rc.get("error") or rc_res.get("error") or "").strip()
    if cloud_reason:
        lines.append(f"**诊断说明:** {_clip(cloud_reason, 200)}")
    elif err_txt and not rc_res.get("ok"):
        lines.append(f"**错误信息:** `{_clip(err_txt, 180)}`")

    portal_url = str(rc.get("portal_url") or "https://antigravity.google.com/remote")
    lines.append(f"**网页入口:** [antigravity.google.com/remote]({portal_url})")

    rc_actions: List[Dict[str, Any]] = [
        _remote_toggle_button(rc, patch=patch_flag, connect_type="primary"),
    ]
    if running or rc_status == "degraded" or ar.get("circuit_open"):
        rc_actions.append(_button("🔄 强制重连", {"cmd": "remote_restart", "patch": patch_flag}, "default"))
    rc_actions.extend(
        [
            _button("🔍 刷新状态", {"cmd": "remote_status", "patch": patch_flag}, "default"),
            _button("🛡️ 防休眠/离开", {"cmd": "away_status"}, "default"),
            _button("📊 汇报进展", {"cmd": "cockpit", "tab": "global", "patch": patch_flag}, "default"),
        ]
    )

    return {
        "config": {"wide_screen_mode": True, "enable_forward": True},
        "header": {
            "template": template,
            "title": {"tag": "plain_text", "content": header_title},
        },
        "elements": [
            {"tag": "markdown", "content": "\n\n".join(lines)},
            {
                "tag": "action",
                "actions": rc_actions[:5],
            },
            {
                "tag": "note",
                "elements": [
                    {
                        "tag": "plain_text",
                        "content": f"探测于 {datetime.now().strftime('%H:%M:%S')} · 按需连接：需要时点「🔗 连接 Remote」，用完点「🔌 断开 Remote」",
                    }
                ],
            },
        ],
    }


def build_away_mode_card(
    away_res: Dict[str, Any],
    *,
    patch_self: bool = True,
    remote_control: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Feishu control & preflight status card for Away Mode (`离开一会`)."""
    away = away_res.get("away_mode") if isinstance(away_res.get("away_mode"), dict) else {}
    rc_info = (
        remote_control
        if isinstance(remote_control, dict) and remote_control
        else (away_res.get("remote_control") if isinstance(away_res.get("remote_control"), dict) else None)
    )
    enabled = bool(away.get("enabled"))
    checklist = away.get("checklist") if isinstance(away.get("checklist"), dict) else {}
    checks = checklist.get("checks") if isinstance(checklist.get("checks"), list) else []
    overall = str(checklist.get("overall") or ("ok" if enabled else "idle")).lower()
    stats = away.get("stats") if isinstance(away.get("stats"), dict) else {}
    patch_flag = 1 if patch_self else 0

    if not enabled:
        template = "blue"
        header_title = "🏠 「离开一会」防护未开启"
    elif overall == "ok":
        template = "green"
        header_title = "🛡️ 「离开一会」防护已开启 · 全面就绪"
    elif overall == "error":
        template = "red"
        header_title = "🚨 「离开一会」已开启 · 存在异常项"
    else:
        template = "orange"
        header_title = "⚠️ 「离开一会」已开启 · 含提醒事项"

    lines: List[str] = []
    if away_res.get("message"):
        lines.append(f"**操作结果:** {_clip(str(away_res['message']), 220)}")

    source_lbl = "本地降级通道 (Dashboard 离线)" if away_res.get("fallback") else "AGY Dashboard 守护系统"
    dur_sec = int(away.get("active_duration_sec") or 0)
    if enabled:
        lines.append(f"**当前模式:** 🟢 **已开启** (持续 `{_fmt_duration(dur_sec)}`)  ·  **通道:** `{source_lbl}`")
    else:
        lines.append(f"**当前模式:** ⚪ **未开启**  ·  **通道:** `{source_lbl}`")

    if checks:
        icon_map = {"pass": "✅", "warn": "⚠️", "fail": "❌", "info": "ℹ️", "idle": "⚪"}
        chk_lines = [
            f"{icon_map.get(str(c.get('status') or ''), '•')} **{c.get('label') or c.get('id')}:** {_clip(str(c.get('detail') or ''), 120)}"
            for c in checks
        ]
        lines.append("**本机防休眠与环境检查清单:**\n" + "\n".join(chk_lines))

    if enabled and stats:
        stat_parts: List[str] = []
        if stats.get("approvals_alerted") is not None:
            stat_parts.append(f"强提醒 `{int(stats['approvals_alerted'])}` 次")
        if stats.get("remote_heals_during_away") is not None:
            stat_parts.append(f"Remote 自愈 `{int(stats['remote_heals_during_away'])}` 次")
        if stats.get("stayawake_heals"):
            stat_parts.append(f"防休眠恢复 `{int(stats['stayawake_heals'])}` 次")
        if stat_parts:
            lines.append("**离开统计:** " + "  ·  ".join(stat_parts))

    if enabled:
        lines.append("**出行提示:** Mac 锁屏快捷键 `⌃⌘Q` 后可保持运转；**请勿合上笔记本盖子**，否则系统会强行睡眠断网。")
    else:
        lines.append("**说明:** 忘记在电脑前点击「离开一会」时，可直接在飞书发 `/away on` 或点击下方按钮一键远程补开。")

    toggle_btn = (
        _button("🏠 退出离开模式", {"cmd": "away_exit", "patch": patch_flag}, "danger")
        if enabled
        else _button("🛡️ 开启离开模式", {"cmd": "away_enter", "patch": patch_flag}, "primary")
    )

    return {
        "config": {"wide_screen_mode": True, "enable_forward": True},
        "header": {
            "template": template,
            "title": {"tag": "plain_text", "content": header_title},
        },
        "elements": [
            {"tag": "markdown", "content": "\n\n".join(lines)},
            {
                "tag": "action",
                "actions": [
                    toggle_btn,
                    _button("🔍 检查防休眠", {"cmd": "away_check", "patch": patch_flag}, "default"),
                    _remote_toggle_button(rc_info, patch=patch_flag),
                    _button("📊 汇报进展", {"cmd": "cockpit", "tab": "global", "patch": patch_flag}, "default"),
                    _button("🎛️ 防休眠/远程", {"cmd": "cockpit", "tab": "ops", "patch": patch_flag}, "default"),
                ],
            },
            {
                "tag": "note",
                "elements": [
                    {
                        "tag": "plain_text",
                        "content": f"状态更新于 {datetime.now().strftime('%H:%M:%S')} · 支持指令 /away on · /away off · /away status",
                    }
                ],
            },
        ],
    }


def build_approval_alert_card(
    alert: Dict[str, Any],
    strong_mode: bool = False,
    *,
    remote_control: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    sid = int(alert["short_id"])
    proj = alert.get("project") or "(project)"
    tool_hint = alert.get("tool_hint") or "工具权限确认"
    tail = _safe_md_code(str(alert.get("tail") or ""), limit=2000)
    wait_s = int(alert.get("stable_sec") or 15)
    cid = str(alert.get("conversation_id") or "").strip()

    info_lines = [
        f"**会话:** `#{sid}` **[{proj}]** (`{_short_cwd(str(alert.get('cwd') or '-'))}`)",
        f"**提示:** `{tool_hint}` · 终端画面已连续静止 **{wait_s}s**",
    ]
    ctx_brief = alert.get("context_brief")
    if isinstance(ctx_brief, dict) and ctx_brief.get("user_prompt"):
        tno = ctx_brief.get("turn_no")
        prefix = f"T{tno} " if tno else ""
        info_lines.append(f"**当前指令 ({prefix}):** {_clip(str(ctx_brief['user_prompt']), 120)}")
    elif alert.get("title"):
        info_lines.append(f"**任务:** {_clip(str(alert['title']), 70)}")

    template = "red" if strong_mode else "orange"
    header_title = (
        f"🚨 【离开模式·强提醒】等待权限审批 · #{sid} [{proj}]"
        if strong_mode
        else f"⚠️ 等待权限审批 · #{sid} [{proj}]"
    )
    note_prefix = f"离开模式强提醒 {datetime.now().strftime('%H:%M:%S')}" if strong_mode else f"告警时间 {datetime.now().strftime('%H:%M:%S')}"

    view_btn = (
        _button("💬 看上下文", {"cmd": "ctx", "sid": sid}, "default")
        if cid
        else _button("👁️ 看最新画面", {"cmd": "peek", "sid": sid}, "default")
    )

    return {
        "config": {"wide_screen_mode": True, "enable_forward": True},
        "header": {
            "template": template,
            "title": {"tag": "plain_text", "content": header_title},
        },
        "elements": [
            {"tag": "markdown", "content": "\n".join(info_lines)},
            {"tag": "markdown", "content": f"```text\n{tail}\n```"},
            {
                "tag": "action",
                "actions": [
                    _button("✅ 批准执行", {"cmd": "ok", "sid": sid, "patch": 1}, "primary"),
                    _button("❌ 拒绝", {"cmd": "no", "sid": sid, "patch": 1}, "danger"),
                    view_btn,
                    _button(f"🎯 设为当前 #{sid}", {"cmd": "use", "sid": sid, "patch": 1}, "default"),
                    _button("📊 汇报进展", {"cmd": "report", "patch": 1}, "default"),
                ],
            },
            {
                "tag": "action",
                "actions": [
                    _remote_toggle_button(remote_control, patch=0),
                    _button("🎛️ 打开驾驶舱", {"cmd": "cockpit", "tab": "focus", "sid": sid, "patch": 0}, "default"),
                ],
            },
            {
                "tag": "note",
                "elements": [
                    {
                        "tag": "plain_text",
                        "content": f"{note_prefix} · 也可回复 /ok {sid} 或 /no {sid}",
                    }
                ],
            },
        ],
    }


def build_stop_done_card(
    stop_info: Dict[str, Any],
    focus_id: Optional[int],
    *,
    remote_control: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    sess = stop_info["session"]
    sid = int(sess["short_id"])
    proj = sess.get("project") or "(project)"
    is_err = bool(stop_info.get("is_error"))
    is_focus = focus_id is not None and sid == focus_id
    has_cid = bool(str(sess.get("conversation_id") or stop_info.get("conversation_id") or "").strip())

    template = "red" if is_err else "green"
    header_title = (
        f"⚠️ AGY 运行停止 · #{sid} [{proj}]"
        if is_err
        else f"✅ AGY 任务完成 · #{sid} [{proj}]"
    )

    body_lines = [
        f"**会话:** `#{sid}` **[{proj}]** · `{_short_cwd(str(sess.get('cwd') or '-'))}`",
        f"**结束原因:** `{stop_info.get('reason') or 'model_stop'}` · 完成时间 `{_fmt_time(sess.get('hook_updated_at') or 0)}`",
    ]
    if stop_info.get("intent"):
        pretty_intent = beautify_mobile_markdown(str(stop_info["intent"]))
        body_lines.append(f"**本轮意图:** {_clip(pretty_intent, 150)}")
    if stop_info.get("actions_summary"):
        body_lines.append(f"**执行动作:** {stop_info['actions_summary']}")
    if stop_info.get("outcome"):
        pretty_outcome = clip_markdown_preserving_fences(
            beautify_mobile_markdown(str(stop_info["outcome"]), shrink_code_over=300),
            480,
            suffix="…",
        )
        body_lines.append(f"**核心结论:**\n{pretty_outcome}")

    actions: List[Dict[str, Any]] = []
    if has_cid:
        actions.append(_button("🗺️ 对话地图", {"cmd": "ctx", "sid": sid, "patch": 1}, "default"))
    actions.append(_button("🖥️ 原始终端", {"cmd": "raw", "sid": sid, "patch": 1}, "default"))
    actions.append(
        _button(
            "✅ 当前焦点" if is_focus else f"🎯 设为当前 #{sid}",
            {"cmd": "use", "sid": sid, "patch": 1},
            "default" if is_focus else "primary",
        )
    )
    actions.append(_button("📊 汇报进展", {"cmd": "report", "patch": 1}, "default"))
    actions.append(_remote_toggle_button(remote_control, patch=0))

    return {
        "config": {"wide_screen_mode": True, "enable_forward": True},
        "header": {
            "template": template,
            "title": {"tag": "plain_text", "content": header_title},
        },
        "elements": [
            {"tag": "markdown", "content": "\n".join(body_lines)},
            {"tag": "action", "actions": actions[:5]},
        ],
    }


def build_help_card(
    focus_session: Optional[Dict[str, Any]],
    *,
    remote_control: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    focus_line = (
        f"当前焦点会话: **#{focus_session['short_id']} [{focus_session.get('project')}]** (`{_short_cwd(str(focus_session.get('cwd') or '-'))}`)"
        if focus_session
        else "当前未绑定焦点会话（使用 `/use <#id>` 或点击卡片按钮即可绑定）"
    )
    content = (
        f"{focus_line}\n\n"
        "**🌐 全局功能（管全部 AGY & 本机守护，不依赖当前焦点）**\n"
        "• `实时` / `/live` — 打开 **「📡 全局实时」**：同屏紧盯所有运行中/待审批 AGY，秒级原位刷新；可开 `🔔 定时:每2分` 自动推送运行进展（全部空闲时静默）\n"
        "• `汇报` / `汇报进展` / `/report` — 打开 **「📊 汇报进展」**：零 Token 从本地对话日志拉取并**全量汇报每个活跃 CLI 的最新进展**，点 **「📋 详情总结」** 看单个详情\n"
        "• `连接remote` / `断开remote` — 一键启停按需 `agy remote-control` 网页隧道（`/remote restart` 强力重连）\n"
        "• `/away on` / `/away off` / `/away check` — 离开模式防 Mac 休眠、全员完成后自动发总汇报（在 **「🛡️ 离开/远程」** 统一设置）\n"
        "• `/new <目录路径> <初始指令>` — 在 iTerm2 新建标签页启动新 `agy` 实例\n\n"
        "**🎯 单机 Focus 专属（仅作用于当前焦点 `#id` 或选中会话）**\n"
        "• 单机卡片底部自带 **「🔀 切换查看 / 关注其它 CLI」** 下拉菜单与 **「⏭️ 下一个 CLI」** / **「📋 全部 CLI」** 按钮，点选即可无缝切换与设为焦点\n"
        "• `/use <#id>`（或点 **「🎯 设为焦点」**）— 切换焦点；随后直接发送**纯文本**即仅下发给当前焦点并在 **「🎯 聚焦 #id」** 跟踪输出\n"
        "• `/ctx <#id>` / `看 #1` / `/t3` — 查看该会话 **「💬 历史」**：含 **📝 本轮简要总结 + 🗺️ 对话地图 Mini-Map**\n"
        "• `/raw <#id>` — 查看该会话去除边框杂讯后的 **🖥️ 原始终端** 画面\n"
        "• `/send <#id> <指令>` · `/ok <#id>` · `/no <#id>` · `/stop <#id>` — 指定会话定向发指令、批准、拒绝或 `Esc` 中断"
    )
    return {
        "config": {"wide_screen_mode": True, "enable_forward": True},
        "header": {
            "template": "indigo",
            "title": {"tag": "plain_text", "content": "🤖 AGY 远程控制指令菜单（全局 vs 单机 Focus）"},
        },
        "elements": [
            {"tag": "markdown", "content": content},
            {
                "tag": "action",
                "actions": [
                    _button("📡 全局实时", {"cmd": "cockpit", "tab": "live", "patch": 1}, "primary"),
                    _button("📊 全局汇报", {"cmd": "report", "patch": 1}, "default"),
                    _remote_toggle_button(remote_control, patch=1),
                    _button("🛡️ 离开/远程", {"cmd": "away_status", "patch": 1}, "default"),
                    _button("📋 会话列表", {"cmd": "list", "patch": 1}, "default"),
                ],
            },
        ],
    }


def build_system_notice_card(
    notice: Dict[str, Any],
    *,
    remote_control: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    severity = str(notice.get("severity") or "info").lower()
    kind = str(notice.get("kind") or "system_notice").strip()
    title = _clip(str(notice.get("title") or "AGY 系统守护通知"), 72).replace("`", "'")
    summary = _clip(str(notice.get("summary") or ""), 420).replace("`", "'")
    details = notice.get("details") if isinstance(notice.get("details"), dict) else {}
    ts_val = int(notice.get("ts") or 0)

    if kind == "away_pending_approval":
        template = "red"
        icon = "🚨"
    elif kind == "away_mode_enabled":
        overall = str(details.get("overall") or "ok").lower()
        if overall == "error" or severity == "error":
            template = "red"
            icon = "🚨"
        elif overall == "warn" or severity == "warning":
            template = "orange"
            icon = "⚠️"
        else:
            template = "green"
            icon = "🛡️"
    elif kind == "away_mode_disabled":
        template = "blue"
        icon = "🏠"
    elif kind == "away_health_warning":
        template = "red"
        icon = "🚨"
    elif severity == "error":
        template = "red"
        icon = "🚨"
    elif severity == "warning":
        template = "orange"
        icon = "⚠️"
    else:
        template = "green"
        icon = "🔄"

    lines: List[str] = []
    if summary:
        lines.append(summary)

    # 1. Special structured rendering for Away Mode strong approval alerts
    if kind == "away_pending_approval":
        sid_val = details.get("sid")
        proj = str(details.get("project") or details.get("workspace_short") or "").strip().replace("`", "'")
        sess_title = _clip(str(details.get("session_title") or ""), 72).replace("`", "'")
        tool_name = str(details.get("tool_name") or "Tool Confirmation").strip().replace("`", "'")
        wait_sec = int(details.get("wait_sec") or 0)
        remind_n = int(details.get("remind_count") or 1)
        cwd_val = _short_cwd(str(details.get("cwd") or "").strip().replace("`", "'"))
        ctx_prompt = _clip(str(details.get("context_intent") or ""), 130).replace("`", "'")

        appr_lines: List[str] = []
        if sid_val is not None:
            appr_lines.append(f"**映射终端:** `#{int(sid_val)}`" + (f" **[{proj}]**" if proj else ""))
        elif proj:
            appr_lines.append(f"**工作区:** `{proj}`")
        if ctx_prompt:
            appr_lines.append(f"**当前指令:** {ctx_prompt}")
        elif sess_title:
            appr_lines.append(f"**任务:** {sess_title}")
        if cwd_val and cwd_val != "-":
            appr_lines.append(f"**目录:** `{cwd_val}`")
        appr_lines.append(
            f"**工具:** `{tool_name}`  ·  **已等待:** `{wait_sec}s`  ·  **第 `{remind_n}` 次提醒**"
            + (f"  ·  **时间:** `{_fmt_time(ts_val)}`" if ts_val else "")
        )
        lines.append("\n".join(appr_lines))

        elements: List[Dict[str, Any]] = [
            {"tag": "markdown", "content": "\n\n".join(lines)},
        ]
        tail_raw = str(details.get("terminal_tail") or "").strip()
        if tail_raw:
            elements.append(
                {"tag": "markdown", "content": f"```text\n{_safe_md_code(tail_raw, limit=1600)}\n```"}
            )
        if sid_val is not None:
            sid_int = int(sid_val)
            view_act = (
                _button(f"💬 上下文 #{sid_int}", {"cmd": "ctx", "sid": sid_int}, "default")
                if details.get("conv_id")
                else _button(f"👁️ 看画面 #{sid_int}", {"cmd": "peek", "sid": sid_int}, "default")
            )
            actions = [
                _button(f"✅ 批准执行 #{sid_int}", {"cmd": "ok", "sid": sid_int, "patch": 1}, "primary"),
                _button(f"❌ 拒绝 #{sid_int}", {"cmd": "no", "sid": sid_int, "patch": 1}, "danger"),
                view_act,
                _button(f"🎯 设为当前 #{sid_int}", {"cmd": "use", "sid": sid_int, "patch": 1}, "default"),
                _remote_toggle_button(remote_control, patch=0),
            ]
            note_txt = f"离开模式强提醒 · 可直接回复 /ok {sid_int} 或 /no {sid_int} · {datetime.now().strftime('%H:%M:%S')}"
        else:
            elements.append(
                {
                    "tag": "markdown",
                    "content": "**提示:** 未自动绑定到单一 iTerm2/tmux TTY（可能为 Antigravity 桌面端会话，或同目录存在多个会话），请点下方查看会话列表。",
                }
            )
            actions = [
                _button("📋 查看 AGY 会话", {"cmd": "list"}, "primary"),
                _remote_toggle_button(remote_control, patch=0),
                _button("🎛️ 打开驾驶舱", {"cmd": "cockpit", "tab": "focus", "patch": 0}, "default"),
                _button("📖 指令帮助", {"cmd": "help"}, "default"),
            ]
            note_txt = f"来自 AGY Dashboard 离开模式强提醒 · {datetime.now().strftime('%H:%M:%S')}"

        elements.append({"tag": "action", "actions": actions})
        elements.append({"tag": "note", "elements": [{"tag": "plain_text", "content": note_txt}]})
        return {
            "config": {"wide_screen_mode": True, "enable_forward": True},
            "header": {
                "template": template,
                "title": {"tag": "plain_text", "content": f"{icon} {title}"},
            },
            "elements": elements,
        }

    # 2. Away Mode enabled / disabled / health / general notices
    checks_txt = str(details.get("checks_text") or "").strip()
    if checks_txt:
        lines.append("**离开前防休眠检查:**\n" + checks_txt.replace("`", "'"))

    meta_parts: List[str] = []
    inst = str(details.get("instance_name") or "").strip().replace("`", "'")
    if inst:
        meta_parts.append(f"实例 `{_clip(inst, 64)}`")
    pid = details.get("pid")
    if pid:
        meta_parts.append(f"PID `{pid}`")
    caff_pid = details.get("caffeinate_pid")
    if caff_pid:
        meta_parts.append(f"防休眠 PID `{caff_pid}`")
    pwr = str(details.get("power_source") or "").strip().replace("`", "'")
    if pwr:
        meta_parts.append(f"电源 `{_clip(pwr, 48)}`")
    dur_lbl = str(details.get("duration_label") or "").strip().replace("`", "'")
    if dur_lbl:
        meta_parts.append(f"离开时长 `{dur_lbl}`")
    reason = str(details.get("reason") or "").strip().replace("`", "'")
    if reason:
        meta_parts.append(f"状态 `{_clip(reason, 40)}`")
    out_conns = details.get("outbound_conns")
    if out_conns is not None:
        meta_parts.append(f"出站连接 `{out_conns}`")
    if meta_parts:
        lines.append("**详情:** " + "  ·  ".join(meta_parts))

    stats_parts: List[str] = []
    if details.get("approvals_alerted") is not None:
        stats_parts.append(f"强提醒 `{int(details['approvals_alerted'])}` 次")
    if details.get("remote_heals") is not None:
        stats_parts.append(f"Remote 恢复 `{int(details['remote_heals'])}` 次")
    if details.get("total_reconnects") is not None:
        stats_parts.append(f"累计自动恢复 `{int(details['total_reconnects'])}` 次")
    if details.get("consecutive_failures"):
        stats_parts.append(f"连续失败 `{int(details['consecutive_failures'])}` 次")
    if ts_val:
        stats_parts.append(f"时间 `{_fmt_time(ts_val)}`")
    if stats_parts:
        lines.append("**统计:** " + "  ·  ".join(stats_parts))

    if kind == "remote_control_circuit_open":
        lines.append(
            "**建议操作:** 可先点击下方「🔄 强制重连 Remote」或「🔗 连接 Remote」强制重置熔断并尝试重连；若仍持续失败再检查电脑端 `agy` 登录状态。"
        )
    elif kind == "away_health_warning":
        lines.append(
            "**建议操作:** 当前为按需连接模式；如需继续用网页端，请点下方「🔗 连接 Remote」或「🔄 强制重连」；如暂不需要也可忽略或点断开。"
        )

    rc_btn = _remote_toggle_button(remote_control, patch=0)
    notice_actions: List[Dict[str, Any]] = [
        _button("🎛️ 打开驾驶舱", {"cmd": "cockpit", "tab": "ops", "patch": 0}, "primary"),
        rc_btn,
    ]
    if (kind.startswith("remote_control") or kind == "away_health_warning") and rc_btn["value"].get("cmd") != "remote_restart":
        notice_actions.append(_button("🔄 强制重连", {"cmd": "remote_restart", "patch": 0}, "danger" if severity == "error" else "default"))
    notice_actions.append(_button("🛡️ 防休眠/离开", {"cmd": "away_status", "patch": 0}, "default"))
    notice_actions.append(_button("📊 汇报进展", {"cmd": "report", "patch": 0}, "default"))
    if len(notice_actions) < 5:
        notice_actions.append(_button("📖 帮助", {"cmd": "help", "patch": 0}, "default"))

    return {
        "config": {"wide_screen_mode": True, "enable_forward": True},
        "header": {
            "template": template,
            "title": {"tag": "plain_text", "content": f"{icon} {title}"},
        },
        "elements": [
            {"tag": "markdown", "content": "\n\n".join(lines) or "收到系统状态通知。"},
            {"tag": "action", "actions": notice_actions[:5]},
            {
                "tag": "note",
                "elements": [
                    {
                        "tag": "plain_text",
                        "content": f"来自 AGY Dashboard 自动守护监控 · {datetime.now().strftime('%H:%M:%S')}",
                    }
                ],
            },
        ],
    }


def build_status_report_card(
    reports: List[Dict[str, Any]],
    focus_id: Optional[int],
    away_enabled: bool,
    *,
    patch_self: bool = True,
    remote_control: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Executive Briefing card summarizing progress across ALL running/idle AGY agents (0 tokens)."""
    now_str = datetime.now().strftime("%H:%M:%S")
    patch_flag = 1 if patch_self else 0

    wait_cnt = sum(1 for r in reports if r.get("status") == "waiting_approval")
    run_cnt = sum(1 for r in reports if r.get("status") == "running")
    err_cnt = sum(1 for r in reports if r.get("status") == "error")
    idle_cnt = max(0, len(reports) - wait_cnt - run_cnt - err_cnt)

    if wait_cnt > 0:
        template = "orange"
        title = f"📊 AGY 全局进展汇报 ({len(reports)} 实例 · {wait_cnt} 待审批)"
    elif run_cnt > 0:
        template = "blue"
        title = f"📊 AGY 全局进展汇报 ({len(reports)} 实例 · {run_cnt} 运行中)"
    elif err_cnt > 0:
        template = "red"
        title = f"📊 AGY 全局进展汇报 ({len(reports)} 实例 · {err_cnt} 异常)"
    else:
        template = "green"
        title = f"📊 AGY 全局进展汇报 ({len(reports)} 实例 · 全部就绪)"

    summary_parts = [
        f"🔵 运行中 **{run_cnt}**",
        f"🟠 待审批 **{wait_cnt}**",
        f"🟢 待命/完成 **{idle_cnt}**",
    ]
    if err_cnt:
        summary_parts.append(f"🔴 异常 **{err_cnt}**")
    focus_str = f"🎯 焦点 `#{focus_id}`" if focus_id is not None else "🎯 焦点 `未设置`"
    away_str = "🛡️ 离开模式 **开启**" if away_enabled else "🏠 普通模式"

    elements: List[Dict[str, Any]] = [
        {
            "tag": "markdown",
            "content": "  ·  ".join(summary_parts) + f"\n{focus_str}  ·  {away_str}",
        }
    ]

    if not reports:
        elements.append(
            {
                "tag": "markdown",
                "content": "当前本机没有活跃的 `agy` 会话。发送 `/new <目录> <指令>` 可立即远程启动。",
            }
        )
    else:
        priority = {"waiting_approval": 0, "running": 1, "error": 2, "idle": 3}
        ordered = sorted(
            reports,
            key=lambda r: (
                priority.get(str(r.get("status") or "idle"), 4),
                0 if (focus_id is not None and int(r["short_id"]) == focus_id) else 1,
                int(r["short_id"]),
            ),
        )
        elements.append({"tag": "hr"})
        for idx, rep in enumerate(ordered[:12]):
            sid = int(rep["short_id"])
            proj = str(rep.get("project") or "(project)")
            st = str(rep.get("status") or "idle")
            badge = _status_badge(st)
            is_focus = focus_id is not None and sid == focus_id
            focus_mark = " 🎯 **[当前焦点]**" if is_focus else ""
            cwd = _short_cwd(str(rep.get("cwd") or "-"))
            tno = int(rep.get("turn_no") or 0)
            tcnt = int(rep.get("turn_count") or 0)
            turn_tag = f" `T{tno}/{tcnt}`" if tcnt > 0 else ""

            lines = [f"**#{sid} [{proj}]** · {badge}{turn_tag}{focus_mark}  ·  `{cwd}`"]
            intent = _clip(str(rep.get("intent") or rep.get("title") or ""), 115)
            if intent:
                lines.append(f"📌 **当前任务:** {beautify_mobile_markdown(intent)}")

            brief_sum = str(rep.get("brief_summary") or "").strip()
            if st == "waiting_approval":
                hint = _clip(str(rep.get("approval_hint") or "需要确认权限"), 90).replace("`", "'")
                lines.append(f"⚠️ **卡点:** `{hint}`")
            elif st == "running":
                step = str(rep.get("latest_step") or "").strip()
                think = str(rep.get("thinking_preview") or "").strip()
                snip = _clip(str(rep.get("screen_snippet") or ""), 110).replace("`", "'")
                if step:
                    lines.append(f"⚙️ **最新进度:** {step}")
                elif snip:
                    lines.append(f"⚙️ **实时画面:** `{snip}`")
                if think:
                    lines.append(f"💭 _{_clip(think, 110)}_")
            elif st == "error":
                err_t = _clip(str(rep.get("error_text") or rep.get("last_summary") or "运行异常停止"), 160)
                lines.append(f"❌ **异常说明:** {err_t}")
            else:
                outcome = str(rep.get("outcome") or rep.get("last_summary") or rep.get("screen_snippet") or "空闲待命").strip()
                outcome_fmt = clip_markdown_preserving_fences(beautify_mobile_markdown(outcome, shrink_code_over=220), 220, suffix="…")
                lines.append(f"📝 **进展总结:** {outcome_fmt}")
            if brief_sum and st != "idle":
                lines.append(f"📋 **摘要:** {beautify_mobile_markdown(_clip(brief_sum, 140))}")

            edited = rep.get("edited_files") or []
            if edited:
                files_s = "、".join(f"`{fn}`" for fn in edited[:5])
                lines.append(f"📁 **涉及文件:** {files_s}")

            elements.append({"tag": "markdown", "content": "\n".join(lines)})

            has_cid = bool(str(rep.get("conversation_id") or "").strip())
            acts: List[Dict[str, Any]] = [
                _button("📋 详情总结", {"cmd": "ctx" if has_cid else "peek", "sid": sid}, "default"),
                _button("📡 实时监控", {"cmd": "cockpit", "tab": "focus", "sid": sid, "patch": 1}, "default"),
                _button(
                    "✅ 当前焦点" if is_focus else f"🎯 焦点 #{sid}",
                    {"cmd": "use", "sid": sid},
                    "default" if is_focus else "primary",
                ),
            ]
            if st == "waiting_approval":
                acts.append(_button(f"✅ 批准 #{sid}", {"cmd": "ok", "sid": sid}, "primary"))
            elif st == "running":
                acts.append(_button(f"🛑 中断 #{sid}", {"cmd": "stop", "sid": sid}, "danger"))
            else:
                acts.append(_button("🖥️ 终端", {"cmd": "raw", "sid": sid}, "default"))
            elements.append({"tag": "action", "actions": acts[:4]})

            if idx < len(ordered[:12]) - 1:
                elements.append({"tag": "hr"})

        if len(reports) > 12:
            elements.append(
                {
                    "tag": "markdown",
                    "content": f"… 其余 {len(reports) - 12} 个会话请使用 `/list` 或 `/ctx <#id>` 查看。",
                }
            )

    elements.append({"tag": "hr"})
    elements.append({"tag": "markdown", "content": "**🌐 全局控制栏**"})
    elements.append(
        {
            "tag": "action",
            "actions": [
                _button("🔄 刷新汇报", {"cmd": "report", "patch": patch_flag}, "primary"),
                _button("📋 会话列表", {"cmd": "list"}, "default"),
                _button("🛡️ 防休眠/远程", {"cmd": "away_status"}, "default"),
                _remote_toggle_button(remote_control, patch=patch_flag),
                _button("📖 帮助", {"cmd": "help"}, "default"),
            ],
        }
    )
    elements.append(
        {
            "tag": "note",
            "elements": [
                {
                    "tag": "plain_text",
                    "content": f"汇总于 {now_str} · 零 Token 本地解析(后续可接 Gemini Desktop 摘要) · 点「📋 详情总结」展开单个 Agent",
                }
            ],
        }
    )
    return _fit_card_payload_budget(
        {
            "config": {"wide_screen_mode": True, "enable_forward": True},
            "header": {
                "template": template,
                "title": {"tag": "plain_text", "content": title},
            },
            "elements": elements,
        }
    )


def build_focus_live_card(
    session: Dict[str, Any],
    progress: Dict[str, Any],
    *,
    prompt_text: str = "",
    watch_enabled: bool = True,
    elapsed_sec: int = 0,
    is_final: bool = False,
    is_error: bool = False,
    reason: str = "",
    tail_text: str = "",
    remote_control: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Real-time Focus execution stream card updated in-place via im.v1.message.patch."""
    sid = int(session["short_id"])
    proj = str(session.get("project") or "(project)")
    status = str(session.get("status") or "running")
    if is_final:
        status = "error" if is_error else "idle"
    badge = _status_badge(status)
    has_cid = bool(str(session.get("conversation_id") or progress.get("conversation_id") or "").strip())

    if status == "waiting_approval" and not is_final:
        template = "orange"
        header_title = f"🟠 Focus 等待审批 · #{sid} [{proj}]"
    elif is_final and is_error:
        template = "red"
        header_title = f"❌ Focus 运行停止 · #{sid} [{proj}]"
    elif is_final:
        template = "green"
        header_title = f"✅ Focus 执行完成 · #{sid} [{proj}]"
    else:
        template = "blue"
        header_title = f"📡 Focus 实时执行中 · #{sid} [{proj}]"

    tno = int(progress.get("turn_no") or 0)
    tcnt = int(progress.get("turn_count") or 0)
    turn_lbl = f"T{tno}/{tcnt}" if tcnt > 0 else "同步中"
    time_lbl = _fmt_duration(elapsed_sec)

    meta = (
        f"**状态:** {badge}  ·  **轮次:** `{turn_lbl}`  ·  **耗时:** `{time_lbl}`\n"
        f"**目录:** `{_short_cwd(str(session.get('cwd') or '-'))}`"
    )
    if is_final and reason:
        meta += f"  ·  **结束:** `{reason}`"

    blocks: List[str] = [meta]
    shown_prompt = beautify_mobile_markdown(_clip(prompt_text or str(progress.get("user_prompt") or ""), 280))
    if shown_prompt:
        blocks.append(f"**👤 下发指令**\n{shown_prompt}")

    if status == "waiting_approval" and not is_final:
        ahint = _clip(str(session.get("approval_hint") or "需要权限确认"), 110).replace("`", "'")
        blocks.append(f"⚠️ **需要你审批:** `{ahint}`")

    steps = progress.get("steps") or []
    if steps:
        step_lines = "\n".join(str(s.get("text") or "") for s in steps[-8:] if s.get("text"))
        if step_lines:
            blocks.append(f"**🔧 实时执行步骤 ({int(progress.get('tool_count') or 0)} 次调用)**\n{step_lines}")

    edited = progress.get("edited_files") or []
    if edited:
        blocks.append("**📁 涉及文件:** " + "、".join(f"`{fn}`" for fn in edited[:8]))

    reply_full = str(progress.get("reply_full") or "").strip()
    thinking = str(progress.get("thinking_preview") or "").strip()
    err_txt = str(progress.get("error_text") or "").strip()

    if reply_full:
        pretty_reply = clip_markdown_preserving_fences(
            beautify_mobile_markdown(reply_full, shrink_code_over=620),
            1650,
        )
        blocks.append(f"**🤖 执行结果 / 最新输出**\n{pretty_reply}")
    elif thinking:
        blocks.append(f"**💭 思考动态**\n{beautify_mobile_markdown(thinking)}")
    elif not is_final:
        blocks.append("**⏳ 动态:** 已投递到终端，正在等待首条进展输出…")

    if err_txt:
        blocks.append(f"**❌ 错误详情**\n{err_txt}")

    elements: List[Dict[str, Any]] = [
        {"tag": "markdown", "content": "\n\n".join(blocks)},
    ]

    if tail_text and tail_text.strip() and (status == "waiting_approval" or not reply_full):
        elements.append(
            {
                "tag": "markdown",
                "content": f"**📺 终端画面片段**\n```text\n{_safe_md_code(tail_text, limit=900)}\n```",
            }
        )

    actions: List[Dict[str, Any]] = []
    if status == "waiting_approval" and not is_final:
        actions.append(_button(f"✅ 批准 #{sid}", {"cmd": "ok", "sid": sid}, "primary"))
        actions.append(_button(f"❌ 拒绝 #{sid}", {"cmd": "no", "sid": sid}, "danger"))
        if has_cid:
            actions.append(_button("🗺️ 对话地图", {"cmd": "ctx", "sid": sid}, "default"))
        actions.append(_button("🔄 刷新", {"cmd": "focus_refresh", "sid": sid, "patch": 1}, "default"))
        actions.append(_remote_toggle_button(remote_control, patch=1))
    elif not is_final:
        actions.append(_button(f"🛑 中断 #{sid}", {"cmd": "stop", "sid": sid}, "danger"))
        if has_cid:
            actions.append(_button("🗺️ 对话地图", {"cmd": "ctx", "sid": sid}, "default"))
        actions.append(_button("🔄 刷新", {"cmd": "focus_refresh", "sid": sid, "patch": 1}, "default"))
        actions.append(
            _button(
                "📡 自动实时流:开" if watch_enabled else "⏸️ 自动实时流:关",
                {"cmd": "watch_toggle", "patch": 1},
                "default",
            )
        )
        actions.append(_remote_toggle_button(remote_control, patch=1))
    else:
        if has_cid:
            actions.append(_button("🗺️ 详情总结", {"cmd": "ctx", "sid": sid}, "primary"))
        actions.append(_button("🖥️ 原始终端", {"cmd": "raw", "sid": sid}, "default"))
        actions.append(_button("📊 汇报进展", {"cmd": "report"}, "default"))
        actions.append(_remote_toggle_button(remote_control, patch=1))
        actions.append(_button("📋 会话列表", {"cmd": "list"}, "default"))

    elements.append({"tag": "action", "actions": actions[:5]})
    elements.append(
        {
            "tag": "note",
            "elements": [
                {
                    "tag": "plain_text",
                    "content": (
                        f"更新于 {datetime.now().strftime('%H:%M:%S')} · Focus 实时流 (零额外 Token)"
                        if not is_final
                        else f"完成于 {datetime.now().strftime('%H:%M:%S')} · 可直接继续发消息给 #{sid}"
                    ),
                }
            ],
        }
    )
    return _fit_card_payload_budget(
        {
            "config": {"wide_screen_mode": True, "enable_forward": True},
            "header": {
                "template": template,
                "title": {"tag": "plain_text", "content": header_title},
            },
            "elements": elements,
        }
    )


def build_away_summary_card(
    completed_items: List[Dict[str, Any]],
    *,
    total_active: int = 0,
    away_duration_sec: int = 0,
    remote_control: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Consolidated batch completion briefing emitted in Away Mode once all background agents finish."""
    n_done = len(completed_items)
    n_err = sum(1 for item in completed_items if item.get("is_error"))
    template = "orange" if n_err > 0 else "green"
    title = (
        f"⚠️ 离开模式总汇报 · {n_done} 个任务已结束 (含 {n_err} 个异常)"
        if n_err > 0
        else f"🎉 离开模式总汇报 · {n_done} 个 Agent 全部完成"
    )

    intro_parts = [f"本轮离开期间共完成 **{n_done}** 个任务"]
    if away_duration_sec > 0:
        intro_parts.append(f"离开已持续 `{_fmt_duration(away_duration_sec)}`")
    if total_active > 0:
        intro_parts.append(f"本机当前 **{total_active}** 个活跃实例已全部进入空闲待命状态")

    elements: List[Dict[str, Any]] = [
        {"tag": "markdown", "content": "  ·  ".join(intro_parts)},
        {"tag": "hr"},
    ]

    for idx, item in enumerate(completed_items[:10]):
        sid = int(item.get("short_id") or 0)
        proj = str(item.get("project") or "(project)")
        is_err = bool(item.get("is_error"))
        icon = "🔴 异常停止" if is_err else "✅ 已完成"
        tno = int(item.get("turn_no") or 0)
        turn_lbl = f" · `T{tno}`" if tno > 0 else ""
        lines = [f"**#{sid} [{proj}]** · {icon}{turn_lbl}"]

        intent = _clip(str(item.get("intent") or ""), 120)
        if intent:
            lines.append(f"📌 **指令:** {beautify_mobile_markdown(intent)}")

        files = item.get("edited_files") or []
        if files:
            lines.append("📁 **涉及文件:** " + "、".join(f"`{fn}`" for fn in files[:6]))

        outcome = str(item.get("outcome") or "").strip()
        if outcome:
            fmt_out = clip_markdown_preserving_fences(beautify_mobile_markdown(outcome, shrink_code_over=260), 340, suffix="…")
            lines.append(f"💡 **执行结果:** {fmt_out}")

        elements.append({"tag": "markdown", "content": "\n".join(lines)})
        if idx < len(completed_items[:10]) - 1:
            elements.append({"tag": "hr"})

    elements.append(
        {
            "tag": "action",
            "actions": [
                _button("📊 汇报进展", {"cmd": "report", "patch": 1}, "primary"),
                _remote_toggle_button(remote_control, patch=0),
                _button("🛡️ 防休眠/远程", {"cmd": "cockpit", "tab": "ops", "patch": 1}, "default"),
                _button("🏠 我回来了 (退出离开模式)", {"cmd": "away_exit", "patch": 1}, "default"),
            ],
        }
    )
    elements.append(
        {
            "tag": "note",
            "elements": [
                {
                    "tag": "plain_text",
                    "content": f"离开模式自动汇总于 {datetime.now().strftime('%H:%M:%S')} · 直接发送 /ctx #编号 可展开完整过程",
                }
            ],
        }
    )
    return _fit_card_payload_budget(
        {
            "config": {"wide_screen_mode": True, "enable_forward": True},
            "header": {
                "template": template,
                "title": {"tag": "plain_text", "content": title},
            },
            "elements": elements,
        }
    )


def _short_status_icon(status: str) -> str:
    st = (status or "").lower()
    if st == "waiting_approval":
        return "🟠"
    if st == "running":
        return "🔵"
    if st == "error":
        return "🔴"
    return "🟢"


def _fmt_periodic_short(sec: int) -> str:
    s = max(0, int(sec or 0))
    if s <= 0:
        return "关"
    if s < 60:
        return f"每{s}秒"
    mins, rem = divmod(s, 60)
    if rem == 0:
        return f"每{mins}分"
    return f"每{mins}分{rem}秒"


def _build_session_switcher_elements(
    sessions: List[Dict[str, Any]],
    cur_sid: int,
    focus_id: Optional[int],
    active_tab: str,
) -> List[Dict[str, Any]]:
    """Build inline CLI dropdown switcher on single-agent cards when >= 2 sessions are active."""
    if len(sessions) < 2:
        return []
    ordered = sorted(sessions, key=lambda s: int(s["short_id"]))
    options: List[Dict[str, Any]] = []
    for s in ordered[:25]:
        s_id = int(s["short_id"])
        icon = _short_status_icon(str(s.get("status") or "idle"))
        proj = _clip(str(s.get("project") or "agy"), 14)
        st_lbl = {
            "waiting_approval": "待批",
            "running": "运行中",
            "error": "异常",
        }.get(str(s.get("status") or "idle"), "空闲")
        marks: List[str] = []
        if s_id == int(cur_sid):
            marks.append("当前查看")
        if focus_id is not None and s_id == int(focus_id):
            marks.append("焦点")
        suffix = f" ({'/'.join(marks)})" if marks else ""
        options.append(
            {
                "text": {"tag": "plain_text", "content": _clip(f"{icon} #{s_id} [{proj}] {st_lbl}{suffix}", 48)},
                "value": str(s_id),
            }
        )
    return [
        {"tag": "hr"},
        {
            "tag": "markdown",
            "content": f"**🔀 切换查看 / 关注其它 CLI** _（当前 `#{cur_sid}` · 共 `{len(sessions)}` 个实例）_",
        },
        {
            "tag": "action",
            "actions": [
                {
                    "tag": "select_static",
                    "placeholder": {
                        "tag": "plain_text",
                        "content": f"🔽 点此选择要切换 / 关注的 CLI (当前 #{cur_sid} · 共{len(sessions)}个)",
                    },
                    "options": options,
                    "value": {"cmd": "switch_select", "tab": active_tab, "patch": 1},
                }
            ],
        },
    ]


def _build_global_cockpit_bar(
    *,
    sessions: List[Dict[str, Any]],
    focus_id: Optional[int],
    selected_sid: Optional[int],
    global_ops: Optional[Dict[str, Any]],
    watch_enabled: bool,
    periodic_sec: int = 0,
    feedback: str = "",
) -> List[Dict[str, Any]]:
    """Build the always-visible top Global Status Strip + feedback banner."""
    ops = global_ops or {}
    away_obj = ops.get("away_mode") if isinstance(ops.get("away_mode"), dict) else {}
    away_on = bool(away_obj.get("enabled", False))
    away_dur = int(away_obj.get("active_duration_sec") or 0)
    if away_on:
        dur_suffix = f"({_fmt_duration(away_dur)})" if away_dur > 0 else ""
        away_str = f"🛡️ 离开:**开启**{dur_suffix}"
    else:
        away_str = "🏠 离开:关闭"

    rc_obj = ops.get("remote_control") if isinstance(ops.get("remote_control"), dict) else {}
    if rc_obj:
        rc_running = bool(rc_obj.get("running"))
        rc_cloud = rc_obj.get("cloud_connected")
        rc_status = str(rc_obj.get("status") or "").lower()
        if rc_running and rc_cloud is True:
            rc_str = "🟢 Remote:**在线** ([打开↗](https://antigravity.google.com/remote))"
        elif rc_running and rc_cloud is None:
            rc_str = "🔵 Remote:**连接中**"
        elif (rc_running and rc_cloud is False) or rc_status == "degraded":
            rc_str = "🟠 Remote:**断连**"
        else:
            rc_str = "⚪ Remote:**待命(按需)**"
    else:
        rc_str = "⚪ Remote:**待命(按需)**"

    watch_str = "📡 全局实时:**开**" if watch_enabled else "⏸️ 全局实时:关"
    per_part = f"  ·  🔔 定时:**{_fmt_periodic_short(periodic_sec)}**" if periodic_sec > 0 else ""
    focus_str = f"🎯 焦点:`#{focus_id}`" if focus_id is not None else "🎯 焦点:`未设`"

    wait_s = [s for s in sessions if s.get("status") == "waiting_approval"]
    run_s = [s for s in sessions if s.get("status") == "running"]
    err_s = [s for s in sessions if s.get("status") == "error"]
    idle_s = [s for s in sessions if s.get("status") not in ("waiting_approval", "running", "error")]

    count_parts = [f"🟠{len(wait_s)}待批", f"🔵{len(run_s)}运行", f"🟢{len(idle_s)}空闲"]
    if err_s:
        count_parts.append(f"🔴{len(err_s)}异常")

    priority = {"waiting_approval": 0, "running": 1, "error": 2, "idle": 3}
    ordered = sorted(
        sessions,
        key=lambda s: (
            priority.get(str(s.get("status") or "idle"), 4),
            0 if (focus_id is not None and int(s["short_id"]) == focus_id) else 1,
            int(s["short_id"]),
        ),
    )
    pills: List[str] = []
    for s in ordered[:6]:
        sid = int(s["short_id"])
        icon = _short_status_icon(str(s.get("status") or "idle"))
        proj = _clip(str(s.get("project") or ""), 12).replace("`", "'")
        fmark = "🎯" if (focus_id is not None and sid == focus_id) else ""
        pills.append(f"{icon}{fmark}#{sid}[{proj}]")
    if len(ordered) > 6:
        pills.append(f"+{len(ordered) - 6}个")

    lines = [
        f"🌐 **全局:** {away_str}  ·  {rc_str}  ·  {watch_str}{per_part}  ·  {focus_str}",
        f"🤖 **实例({len(sessions)}):** " + " · ".join(count_parts) + ("  |  " + " · ".join(pills) if pills else ""),
    ]

    other_waiting = [s for s in wait_s if selected_sid is None or int(s["short_id"]) != int(selected_sid)]
    if other_waiting:
        w = other_waiting[0]
        w_proj = _clip(str(w.get("project") or ""), 16).replace("`", "'")
        lines.append(f"🚨 **跨实例提醒:** `#{w['short_id']} [{w_proj}]` 正在等待审批，请点「📡 全局实时」或「🚨 汇报进展」快捷审批！")

    elements: List[Dict[str, Any]] = [{"tag": "markdown", "content": "\n".join(lines)}]
    fb = (feedback or "").strip()
    if fb:
        elements.append({"tag": "markdown", "content": f"📣 **操作反馈:** {fb}"})
    return elements


def build_cockpit_card(
    *,
    tab: str = "live",
    sessions: List[Dict[str, Any]],
    focus_id: Optional[int],
    selected_session: Optional[Dict[str, Any]] = None,
    global_ops: Optional[Dict[str, Any]] = None,
    watch_enabled: bool = True,
    periodic_sec: int = 0,
    feedback: str = "",
    focus_progress: Optional[Dict[str, Any]] = None,
    prompt_text: str = "",
    elapsed_sec: int = 0,
    is_final: bool = False,
    is_error: bool = False,
    reason: str = "",
    tail_text: str = "",
    conv_view: Optional[Dict[str, Any]] = None,
    reports: Optional[List[Dict[str, Any]]] = None,
    ops_away_res: Optional[Dict[str, Any]] = None,
    ops_rc_res: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Unified User-Centric Cockpit Card clearly separating Global Monitor/Ops vs Per-Agent Focus/Context."""
    active_tab = (tab or "live").lower()
    if active_tab not in ("live", "global", "focus", "ctx", "raw", "ops"):
        active_tab = "live"

    now_str = datetime.now().strftime("%H:%M:%S")
    ops = dict(global_ops or {})
    if isinstance(ops_away_res, dict) and isinstance(ops_away_res.get("away_mode"), dict):
        ops["away_mode"] = ops_away_res["away_mode"]
    if isinstance(ops_rc_res, dict) and isinstance(ops_rc_res.get("remote_control"), dict):
        ops["remote_control"] = ops_rc_res["remote_control"]

    away_obj = ops.get("away_mode") if isinstance(ops.get("away_mode"), dict) else {}
    away_on = bool(away_obj.get("enabled", False))
    rc_obj = ops.get("remote_control") if isinstance(ops.get("remote_control"), dict) else {}

    if selected_session is None and focus_id is not None:
        selected_session = next((s for s in sessions if int(s["short_id"]) == int(focus_id)), None)
    if selected_session is None and sessions:
        selected_session = sessions[0]
    cur_sid: Optional[int] = int(selected_session["short_id"]) if selected_session else (int(focus_id) if focus_id is not None else None)

    wait_s = [s for s in sessions if s.get("status") == "waiting_approval"]
    run_s = [s for s in sessions if s.get("status") == "running"]
    other_waiting = [s for s in wait_s if cur_sid is None or int(s["short_id"]) != int(cur_sid)]

    elements: List[Dict[str, Any]] = []
    elements.extend(
        _build_global_cockpit_bar(
            sessions=sessions,
            focus_id=focus_id,
            selected_sid=cur_sid,
            global_ops=ops,
            watch_enabled=watch_enabled,
            periodic_sec=periodic_sec,
            feedback=feedback,
        )
    )

    tab_actions: List[Dict[str, Any]] = [
        _button(
            f"📡 全局实时({len(run_s) + len(wait_s)})" if (run_s or wait_s) else "📡 全局实时",
            {"cmd": "cockpit", "tab": "live", "sid": cur_sid, "patch": 1},
            "primary" if active_tab == "live" else "default",
        ),
        _button(
            f"🚨 汇报进展({len(wait_s)}待批)" if wait_s else f"📊 汇报进展({len(sessions)})",
            {"cmd": "cockpit", "tab": "global", "sid": cur_sid, "patch": 1},
            "danger" if (wait_s and active_tab != "global") else ("primary" if active_tab == "global" else "default"),
        ),
        _button(
            f"🎯 聚焦 #{cur_sid}" if cur_sid is not None else "🎯 单机聚焦",
            {"cmd": "cockpit", "tab": "focus", "sid": cur_sid, "patch": 1},
            "primary" if active_tab == "focus" else "default",
        ),
        _button(
            f"💬 历史 #{cur_sid}" if cur_sid is not None else "💬 单机历史",
            {"cmd": "cockpit", "tab": "ctx", "sid": cur_sid, "patch": 1},
            "primary" if active_tab in ("ctx", "raw") else "default",
        ),
        _button(
            "🛡️ 离开/远程",
            {"cmd": "cockpit", "tab": "ops", "sid": cur_sid, "patch": 1},
            "primary" if active_tab == "ops" else "default",
        ),
    ]
    elements.append({"tag": "action", "actions": tab_actions})
    elements.append({"tag": "hr"})

    template = "blue"
    header_title = "🎛️ AGY 驾驶舱"
    note_txt = f"更新于 {now_str} · 零额外 Token · 点顶部标签无缝切换「全局」与「单机 Focus」视角"

    # ---- TAB 0: GLOBAL LIVE MULTI-AGENT STREAM ----
    if active_tab == "live":
        rep_list = reports if reports is not None else list(sessions)
        priority = {"waiting_approval": 0, "running": 1, "error": 2, "idle": 3}
        ordered_reps = sorted(
            rep_list,
            key=lambda r: (
                priority.get(str(r.get("status") or "idle"), 4),
                0 if (focus_id is not None and int(r["short_id"]) == int(focus_id)) else 1,
                int(r["short_id"]),
            ),
        )
        live_items = [
            r
            for r in ordered_reps
            if str(r.get("status") or "idle") in ("waiting_approval", "running")
            or bool(r.get("live_just_finished"))
        ]
        idle_items = [r for r in ordered_reps if r not in live_items]

        l_wait = sum(1 for r in ordered_reps if r.get("status") == "waiting_approval")
        l_run = sum(1 for r in ordered_reps if r.get("status") == "running")
        l_fin = sum(
            1
            for r in live_items
            if str(r.get("status") or "idle") not in ("waiting_approval", "running")
        )

        if l_wait > 0:
            template = "orange"
            header_title = f"📡 全局实时监控 ({l_run} 运行 · {l_wait} 待审批)"
        elif l_run > 0:
            template = "blue"
            header_title = f"📡 全局实时监控 ({l_run} 个运行中)"
        elif l_fin > 0:
            template = "green"
            header_title = f"📡 全局实时监控 ({l_fin} 个刚完成)"
        else:
            template = "green"
            header_title = "📡 全局实时监控 · 全部空闲待命"

        if not ordered_reps:
            elements.append(
                {
                    "tag": "markdown",
                    "content": "当前本机没有活跃的 `agy` 会话。发送 `/new <目录> <指令>` 可立即远程启动。",
                }
            )
        elif not live_items:
            elements.append(
                {
                    "tag": "markdown",
                    "content": (
                        f"✅ 当前没有正在运行或待审批的 AGY CLI（共 **{len(idle_items)}** 个活跃实例均处于空闲/已停状态）。\n\n"
                        "• 电脑端或飞书启动新任务后，此处将自动恢复实时滚动播报；\n"
                        "• 若需查看所有 CLI 的完成总结，请点顶部 **「📊 汇报进展」**。"
                    ),
                }
            )
        else:
            for idx, rep in enumerate(live_items[:10]):
                sid = int(rep["short_id"])
                proj = str(rep.get("project") or "(project)")
                st = str(rep.get("status") or "idle")
                badge = _status_badge(st)
                is_focus = focus_id is not None and sid == int(focus_id)
                focus_mark = " 🎯 **[当前焦点]**" if is_focus else ""
                fin_mark = (
                    " ✅"
                    if st not in ("waiting_approval", "running") and bool(rep.get("live_just_finished"))
                    else ""
                )
                cwd = _short_cwd(str(rep.get("cwd") or "-"))
                tno = int(rep.get("turn_no") or 0)
                tcnt = int(rep.get("turn_count") or 0)
                turn_tag = f" `T{tno}/{tcnt}`" if tcnt > 0 else ""

                lines = [f"**#{sid} [{proj}]** · {badge}{fin_mark}{turn_tag}{focus_mark} · `{cwd}`"]
                intent = _clip(str(rep.get("intent") or rep.get("title") or ""), 95)
                if intent:
                    lines.append(f"📌 **任务:** {beautify_mobile_markdown(intent)}")

                if st == "waiting_approval":
                    hint = _clip(str(rep.get("approval_hint") or "需要确认权限"), 90).replace("`", "'")
                    lines.append(f"⚠️ **卡点待批:** `{hint}`")
                elif st == "running":
                    step = str(rep.get("latest_step") or "").strip()
                    snip = _clip(str(rep.get("screen_snippet") or ""), 115).replace("`", "'")
                    think = str(rep.get("thinking_preview") or "").strip()
                    if step:
                        lines.append(f"⚙️ **实时步骤:** {step} _({int(rep.get('tool_count') or 0)}步)_")
                    if snip:
                        lines.append(f"📺 **终端实况:** `{snip}`")
                    if think:
                        lines.append(f"💭 _{_clip(think, 110)}_")
                elif st == "error":
                    err_t = _clip(str(rep.get("error_text") or rep.get("last_summary") or "运行异常停止"), 140)
                    lines.append(f"❌ **异常:** {err_t}")
                else:
                    outcome = str(rep.get("outcome") or rep.get("last_summary") or "已完成").strip()
                    out_fmt = clip_markdown_preserving_fences(beautify_mobile_markdown(outcome, shrink_code_over=180), 180, suffix="…")
                    lines.append(f"📝 **刚刚完成:** {out_fmt}")

                edited = rep.get("edited_files") or []
                if edited:
                    lines.append("📁 **涉及:** " + "、".join(f"`{fn}`" for fn in edited[:4]))

                elements.append({"tag": "markdown", "content": "\n".join(lines)})

                acts: List[Dict[str, Any]] = []
                if st == "waiting_approval":
                    acts.append(_button(f"✅ 批准 #{sid}", {"cmd": "ok", "sid": sid, "patch": 1}, "primary"))
                    acts.append(_button(f"❌ 拒绝 #{sid}", {"cmd": "no", "sid": sid, "patch": 1}, "danger"))
                    acts.append(_button(f"🎯 聚焦 #{sid}", {"cmd": "cockpit", "tab": "focus", "sid": sid, "patch": 1}, "default"))
                    acts.append(_button("📋 详情", {"cmd": "cockpit", "tab": "ctx", "sid": sid, "patch": 1}, "default"))
                else:
                    acts.append(_button(f"🎯 聚焦 #{sid}", {"cmd": "cockpit", "tab": "focus", "sid": sid, "patch": 1}, "default"))
                    acts.append(_button("📋 详情总结", {"cmd": "cockpit", "tab": "ctx", "sid": sid, "patch": 1}, "default"))
                    acts.append(_button("🖥️ 终端", {"cmd": "cockpit", "tab": "raw", "sid": sid, "patch": 1}, "default"))
                    if st == "running":
                        acts.append(_button(f"🛑 中断 #{sid}", {"cmd": "stop", "sid": sid, "patch": 1}, "danger"))
                    else:
                        acts.append(
                            _button(
                                "✅ 当前焦点" if is_focus else f"设为焦点 #{sid}",
                                {"cmd": "use", "sid": sid, "patch": 1},
                                "default" if is_focus else "primary",
                            )
                        )
                elements.append({"tag": "action", "actions": acts[:4]})

                if idx < len(live_items[:10]) - 1:
                    elements.append({"tag": "hr"})

            if len(live_items) > 10:
                elements.append({"tag": "markdown", "content": f"… 其余 {len(live_items) - 10} 个活跃实例请切到顶部「📊 汇报进展」查看。"})

            if idle_items:
                idle_tags = " · ".join(f"#{int(r['short_id'])}[{_clip(str(r.get('project') or ''), 10)}]" for r in idle_items[:8])
                if len(idle_items) > 8:
                    idle_tags += f" 等{len(idle_items)}个"
                elements.append({"tag": "hr"})
                elements.append(
                    {
                        "tag": "markdown",
                        "content": f"🟢 **空闲待命 ({len(idle_items)} 个 · 未计入实时播报):** {idle_tags}",
                    }
                )

        per_lbl = f"🔔 定时:{_fmt_periodic_short(periodic_sec)}" if periodic_sec > 0 else "🔕 定时推报:关"
        elements.append({"tag": "hr"})
        elements.append({"tag": "markdown", "content": "**🌐 全局实时控制栏**"})
        elements.append(
            {
                "tag": "action",
                "actions": [
                    _button("🔄 立即刷新", {"cmd": "live_refresh", "patch": 1}, "primary"),
                    _button("📡 秒级实时:开" if watch_enabled else "⏸️ 秒级实时:关", {"cmd": "watch_toggle", "patch": 1}, "default"),
                    _button(per_lbl, {"cmd": "periodic_toggle", "patch": 1}, "primary" if periodic_sec > 0 else "default"),
                    _remote_toggle_button(rc_obj, patch=1),
                    _button("📖 帮助", {"cmd": "help"}, "default"),
                ],
            }
        )
        per_note = f"每 {_fmt_periodic_short(periodic_sec)} 自动推送新卡" if periodic_sec > 0 else "可点「🔕 定时推报:关」开启每2分自动推报"
        stream_mode = "秒级实时已开(运行中约2.5s原位刷新)" if watch_enabled else "秒级实时已关(点立即刷新查看)"
        note_txt = f"更新于 {now_str} · {stream_mode} · {per_note} · 零额外 Token"

    # ---- TAB 1: SINGLE-SESSION FOCUS / TARGETED REALTIME ----
    elif active_tab == "focus":
        if selected_session is None:
            template = "orange" if wait_s else "blue"
            header_title = "🎛️ AGY 实时驾驶舱 · 暂无活跃会话"
            elements.append(
                {
                    "tag": "markdown",
                    "content": "当前未选中或未检测到活跃 `agy` 会话。\n可发送 `/new <目录> <初始指令>` 远程新建，或点顶部「📊 汇报进展」查看状态。",
                }
            )
            elements.append(
                {
                    "tag": "action",
                    "actions": [
                        _button("🔄 刷新", {"cmd": "cockpit", "tab": "focus", "patch": 1}, "primary"),
                        _button(
                            "🏠 退出离开模式" if away_on else "🛡️ 开启离开模式",
                            {"cmd": "away_exit" if away_on else "away_enter", "patch": 1},
                            "default",
                        ),
                        _remote_toggle_button(rc_obj, patch=1, connect_type="primary"),
                        _button("📖 帮助", {"cmd": "help"}, "default"),
                    ],
                }
            )
        else:
            sid = int(selected_session["short_id"])
            proj = str(selected_session.get("project") or "(project)")
            is_focus = focus_id is not None and sid == int(focus_id)
            status = str(selected_session.get("status") or "idle")
            if is_final:
                status = "error" if is_error else "idle"
            badge = _status_badge(status)
            prog = focus_progress or {}

            if status == "waiting_approval" and not is_final:
                template = "orange"
                header_title = f"🟠 Focus 等待审批 · #{sid} [{proj}]" if is_focus else f"🟠 等待审批 · #{sid} [{proj}]"
            elif is_final and is_error:
                template = "red"
                header_title = f"❌ Focus 运行停止 · #{sid} [{proj}]"
            elif is_final:
                template = "green"
                header_title = f"✅ Focus 执行完成 · #{sid} [{proj}]"
            elif status == "running":
                template = "blue"
                header_title = f"📡 Focus 实时执行中 · #{sid} [{proj}]" if is_focus else f"📡 实时监控 · #{sid} [{proj}]"
            elif status == "error":
                template = "red"
                header_title = f"🔴 会话异常 · #{sid} [{proj}]"
            else:
                template = "green" if is_focus else "wathet"
                header_title = f"🎯 Focus 驾驶舱 · #{sid} [{proj}]" if is_focus else f"👁️ 会话驾驶舱 · #{sid} [{proj}]"

            tno = int(prog.get("turn_no") or 0)
            tcnt = int(prog.get("turn_count") or 0)
            turn_lbl = f"T{tno}/{tcnt}" if tcnt > 0 else "同步中"
            time_lbl = _fmt_duration(elapsed_sec) if elapsed_sec > 0 else str(prog.get("time_label") or "实时")
            focus_badge = "🎯 **当前焦点**" if is_focus else f"📌 正在查看（当前焦点 `#{focus_id if focus_id is not None else '未设'}`）"

            meta_lines = [
                f"**会话:** `#{sid}` **[{proj}]** · {badge} · **轮次:** `{turn_lbl}` · **耗时:** `{time_lbl}`",
                f"{focus_badge} · **目录:** `{_short_cwd(str(selected_session.get('cwd') or '-'))}`",
            ]
            if is_final and reason:
                meta_lines[0] += f" · **结束:** `{reason}`"

            blocks: List[str] = ["\n".join(meta_lines)]
            shown_prompt = beautify_mobile_markdown(_clip(prompt_text or str(prog.get("user_prompt") or selected_session.get("title") or ""), 280))
            if shown_prompt:
                blocks.append(f"**👤 当前 / 下发指令**\n{shown_prompt}")

            if status == "waiting_approval" and not is_final:
                ahint = _clip(str(selected_session.get("approval_hint") or "需要权限确认"), 110).replace("`", "'")
                blocks.append(f"⚠️ **卡点等待审批:** `{ahint}`")

            steps = prog.get("steps") or []
            if steps:
                step_lines = "\n".join(str(s.get("text") or "") for s in steps[-7:] if s.get("text"))
                if step_lines:
                    blocks.append(f"**🔧 执行脉络 ({int(prog.get('tool_count') or 0)} 次调用)**\n{step_lines}")

            edited = prog.get("edited_files") or []
            if edited:
                blocks.append("**📁 涉及文件:** " + "、".join(f"`{fn}`" for fn in edited[:8]))

            reply_full = str(prog.get("reply_full") or "").strip()
            thinking = str(prog.get("thinking_preview") or "").strip()
            err_txt = str(prog.get("error_text") or "").strip()
            if reply_full:
                pretty_reply = clip_markdown_preserving_fences(
                    beautify_mobile_markdown(reply_full, shrink_code_over=520),
                    1350,
                )
                blocks.append(f"**🤖 执行结果 / 最新输出**\n{pretty_reply}")
            elif thinking:
                blocks.append(f"**💭 思考动态**\n{beautify_mobile_markdown(thinking)}")
            elif status == "running" and not is_final:
                blocks.append("**⏳ 执行动态:** 指令已投递至终端，正在处理中（可直接看下方终端实时片段）…")
            elif selected_session.get("last_summary"):
                blocks.append(f"**📝 最近完成摘要:** {beautify_mobile_markdown(_clip(str(selected_session['last_summary']), 260))}")

            if err_txt:
                blocks.append(f"**❌ 错误详情**\n{err_txt}")

            elements.append({"tag": "markdown", "content": "\n\n".join(blocks)})

            if tail_text and tail_text.strip():
                elements.append(
                    {
                        "tag": "markdown",
                        "content": f"**📺 终端实时片段 (末尾)**\n```text\n{_safe_md_code(tail_text, limit=820)}\n```",
                    }
                )

            ctrl_btns: List[Dict[str, Any]] = []
            if status == "waiting_approval":
                ctrl_btns.append(_button(f"✅ 批准 #{sid}", {"cmd": "ok", "sid": sid, "patch": 1}, "primary"))
                ctrl_btns.append(_button(f"❌ 拒绝 #{sid}", {"cmd": "no", "sid": sid, "patch": 1}, "danger"))
                ctrl_btns.append(_button("🔄 刷新", {"cmd": "focus_refresh", "sid": sid, "patch": 1}, "default"))
                ctrl_btns.append(_button("💬 详情总结", {"cmd": "cockpit", "tab": "ctx", "sid": sid, "patch": 1}, "default"))
                if not is_focus:
                    ctrl_btns.append(_button(f"🎯 设为焦点 #{sid}", {"cmd": "use", "sid": sid, "patch": 1}, "default"))
                else:
                    ctrl_btns.append(_button("🖥️ 终端", {"cmd": "cockpit", "tab": "raw", "sid": sid, "patch": 1}, "default"))
            elif status == "running":
                ctrl_btns.append(_button(f"🛑 中断 #{sid}", {"cmd": "stop", "sid": sid, "patch": 1}, "danger"))
                ctrl_btns.append(_button("🔄 刷新", {"cmd": "focus_refresh", "sid": sid, "patch": 1}, "default"))
                ctrl_btns.append(_button("💬 详情总结", {"cmd": "cockpit", "tab": "ctx", "sid": sid, "patch": 1}, "default"))
                ctrl_btns.append(_button("🖥️ 终端", {"cmd": "cockpit", "tab": "raw", "sid": sid, "patch": 1}, "default"))
                if not is_focus:
                    ctrl_btns.append(_button(f"🎯 设为焦点 #{sid}", {"cmd": "use", "sid": sid, "patch": 1}, "primary"))
                else:
                    ctrl_btns.append(
                        _button(
                            "📡 实时流:开" if watch_enabled else "⏸️ 实时流:关",
                            {"cmd": "watch_toggle", "patch": 1},
                            "default",
                        )
                    )
            else:
                ctrl_btns.append(_button("🔄 刷新", {"cmd": "focus_refresh", "sid": sid, "patch": 1}, "default"))
                ctrl_btns.append(
                    _button(
                        "✅ 当前焦点" if is_focus else f"🎯 设为焦点 #{sid}",
                        {"cmd": "use", "sid": sid, "patch": 1},
                        "default" if is_focus else "primary",
                    )
                )
                ctrl_btns.append(_button("💬 详情总结", {"cmd": "cockpit", "tab": "ctx", "sid": sid, "patch": 1}, "default"))
                ctrl_btns.append(_button("🖥️ 终端", {"cmd": "cockpit", "tab": "raw", "sid": sid, "patch": 1}, "default"))
                ctrl_btns.append(
                    _button(
                        "📡 实时流:开" if watch_enabled else "⏸️ 实时流:关",
                        {"cmd": "watch_toggle", "patch": 1},
                        "default",
                    )
                )
            elements.append({"tag": "action", "actions": ctrl_btns[:5]})

            if other_waiting:
                urgent_btns = [
                    _button(
                        f"🟠 切去审批 #{int(w['short_id'])} [{_clip(str(w.get('project') or ''), 10)}]",
                        {"cmd": "cockpit", "tab": "focus", "sid": int(w["short_id"]), "patch": 1},
                        "danger",
                    )
                    for w in other_waiting[:2]
                ]
                elements.append({"tag": "action", "actions": urgent_btns})

            switcher_els = _build_session_switcher_elements(sessions, sid, focus_id, "focus")
            if switcher_els:
                elements.extend(switcher_els)
            else:
                elements.append({"tag": "hr"})

            focus_nav_footer: List[Dict[str, Any]] = []
            if len(sessions) >= 2:
                focus_nav_footer.append(_button("⏭️ 下一个 CLI", {"cmd": "switch_next", "sid": sid, "tab": "focus", "patch": 1}, "default"))
            focus_nav_footer.append(_button("📋 全部 CLI", {"cmd": "cockpit", "tab": "global", "sid": sid, "patch": 1}, "default"))
            focus_nav_footer.append(_remote_toggle_button(rc_obj, patch=1))
            focus_nav_footer.append(
                _button(
                    "🏠 退离开" if away_on else "🛡️ 开离开",
                    {"cmd": "away_exit" if away_on else "away_enter", "patch": 1},
                    "default",
                )
            )
            focus_nav_footer.append(_button("📖 帮助", {"cmd": "help"}, "default"))
            elements.append({"tag": "action", "actions": focus_nav_footer[:5]})

            stream_hint = (
                "自动实时流已开(工作时每~2s自动刷新此卡)"
                if watch_enabled
                else "自动实时流已关(仅点刷新/完成时更新)"
            )
            note_txt = (
                f"更新于 {now_str} · {stream_hint} · 直接发文字即传给 #{focus_id if focus_id is not None else sid}"
            )

    # ---- TAB 2: CTX / TURN MINI-MAP ----
    elif active_tab == "ctx":
        if selected_session is None:
            template = "indigo"
            header_title = "💬 对话上下文 · 暂无会话"
            elements.append({"tag": "markdown", "content": "未检测到活跃会话。请点击顶部「📊 汇报进展」或下方刷新查看实例。"})
            elements.append(
                {
                    "tag": "action",
                    "actions": [
                        _button("🔄 刷新", {"cmd": "cockpit", "tab": "ctx", "patch": 1}, "primary"),
                        _remote_toggle_button(rc_obj, patch=1, connect_type="default"),
                        _button(
                            "🏠 退出离开模式" if away_on else "🛡️ 开启离开模式",
                            {"cmd": "away_exit" if away_on else "away_enter", "patch": 1},
                            "default",
                        ),
                        _button("📖 帮助", {"cmd": "help"}, "default"),
                    ],
                }
            )
        else:
            sid = int(selected_session["short_id"])
            proj = str(selected_session.get("project") or "(project)")
            is_focus = focus_id is not None and sid == int(focus_id)
            status = str(selected_session.get("status") or "idle")
            badge = _status_badge(status)
            cv = conv_view or {}
            total_n = int(cv.get("turn_count") or 0)
            sel = cv.get("selected_turn")
            sel_no = int(sel["turn_no"]) if isinstance(sel, dict) else total_n

            if status == "waiting_approval":
                template = "orange"
            elif status == "running":
                template = "blue"
            elif isinstance(sel, dict) and sel.get("status") == "error":
                template = "red"
            else:
                template = "indigo"

            turn_suffix = f"(T{sel_no}/{total_n})" if total_n > 0 else "(暂无记录)"
            header_title = f"💬 #{sid} [{proj}] 对话上下文 {turn_suffix}"
            cid_short = str(selected_session.get("conversation_id") or cv.get("conversation_id") or "")[:8]
            elements.append(
                {
                    "tag": "markdown",
                    "content": (
                        f"**状态:** {badge}"
                        + (" · 🎯 **当前焦点**" if is_focus else f" · _(焦点 `#{focus_id if focus_id is not None else '未设'}`)_")
                        + f"\n**目录:** `{_short_cwd(str(selected_session.get('cwd') or '-'))}`"
                        + (f" · `cid:{cid_short}`" if cid_short else "")
                    ),
                }
            )

            window_turns = cv.get("window_turns") or []
            win_start = int(cv.get("window_start") or 0)
            win_end = int(cv.get("window_end") or 0)
            page_size = int(cv.get("page_size") or 5)

            if window_turns:
                elements.append({"tag": "hr"})
                map_lines = [f"**🗺️ 对话地图 (共 {total_n} 轮 · 第 {win_start + 1}–{win_end} 轮)**"]
                for t in window_turns:
                    tno = int(t["turn_no"])
                    ptr = "👉 " if tno == sel_no else "· "
                    icon = _turn_status_icon(str(t.get("status") or "done"))
                    t_time = str(t.get("time_label") or "--:--")
                    tc_cnt = int(t.get("tool_count") or 0)
                    step_lbl = f"{tc_cnt}步" if tc_cnt > 0 else "对话"
                    lbl_txt = _clip(str(t.get("mini_label") or ""), 32).replace("`", "'").replace("\n", " ")
                    map_lines.append(f"{ptr}**T{tno}** {icon} `{t_time}` {lbl_txt} _({step_lbl})_")
                elements.append({"tag": "markdown", "content": "\n".join(map_lines)})

                jump_btns = [
                    _button(
                        f"📍 T{int(t['turn_no'])}" if int(t["turn_no"]) == sel_no else f"T{int(t['turn_no'])}",
                        {"cmd": "cockpit", "tab": "ctx", "sid": sid, "turn": int(t["turn_no"]), "p": win_start, "patch": 1},
                        "primary" if int(t["turn_no"]) == sel_no else "default",
                    )
                    for t in window_turns[:5]
                ]
                if jump_btns:
                    elements.append({"tag": "action", "actions": jump_btns})

                nav_btns: List[Dict[str, Any]] = []
                if win_start > 0:
                    prev_p = max(0, win_start - page_size)
                    nav_btns.append(_button("⬅️ 更早", {"cmd": "cockpit", "tab": "ctx", "sid": sid, "turn": sel_no, "p": prev_p, "patch": 1}, "default"))
                if win_end < total_n:
                    next_p = min(max(0, total_n - page_size), win_start + page_size)
                    nav_btns.append(_button("➡️ 较新", {"cmd": "cockpit", "tab": "ctx", "sid": sid, "turn": sel_no, "p": next_p, "patch": 1}, "default"))
                if sel_no != total_n and total_n > 0:
                    nav_btns.append(_button(f"⏭️ 最新 T{total_n}", {"cmd": "cockpit", "tab": "ctx", "sid": sid, "turn": total_n, "patch": 1}, "default"))
                nav_btns.append(_button("🔄 刷新", {"cmd": "cockpit", "tab": "ctx", "sid": sid, "turn": sel_no, "p": win_start, "patch": 1}, "default"))
                nav_btns.append(_button("⬅️ 返回汇报", {"cmd": "cockpit", "tab": "global", "sid": sid, "patch": 1}, "default"))
                elements.append({"tag": "action", "actions": nav_btns[:5]})

            elements.append({"tag": "hr"})
            if isinstance(sel, dict):
                turn_blocks: List[str] = []
                brief_sum = str(sel.get("brief_summary") or "").strip()
                if brief_sum:
                    turn_blocks.append(f"**📝 本轮简要总结 (T{sel_no})**\n{beautify_mobile_markdown(brief_sum)}")
                turn_blocks.append(
                    f"**👤 你的指令 (T{sel_no} · {sel.get('time_label') or '--:--'})**\n{sel.get('user_prompt') or '(未记录)'}"
                )
                steps = sel.get("steps") or []
                if steps:
                    step_lines = "\n".join(str(s.get("text") or "") for s in steps[:10] if s.get("text"))
                    if step_lines:
                        turn_blocks.append(f"**🔧 执行脉络 ({int(sel.get('tool_count') or 0)} 次工具调用)**\n{step_lines}")
                edited_files = sel.get("edited_files") or []
                if edited_files:
                    turn_blocks.append("**📁 涉及文件:** " + "、".join(f"`{fn}`" for fn in edited_files[:6]))
                reply = str(sel.get("assistant_reply") or "").strip()
                thinking = str(sel.get("thinking_preview") or "").strip()
                err_txt = str(sel.get("error_text") or "").strip()
                if reply:
                    turn_blocks.append(f"**🤖 助手回复**\n{reply}")
                elif thinking:
                    turn_blocks.append(f"**💭 思考进展**\n{thinking}")
                else:
                    turn_blocks.append("**🤖 助手回复**\n_本轮暂无文本输出_")
                if err_txt:
                    turn_blocks.append(f"**❌ 异常信息**\n{err_txt}")
                elements.append({"tag": "markdown", "content": "\n\n".join(turn_blocks)})
            else:
                elements.append({"tag": "markdown", "content": "_该会话暂无结构化对话记录，可点上方「🖥️ 终端」直接查看终端输出。_"})

            if (sel_no == total_n or total_n == 0) and tail_text and tail_text.strip():
                elements.append(
                    {
                        "tag": "markdown",
                        "content": f"**📺 当前终端实况 (尾部)**\n```text\n{_safe_md_code(tail_text, limit=900)}\n```",
                    }
                )

            ctx_ctrl: List[Dict[str, Any]] = [
                _button(
                    "✅ 当前焦点" if is_focus else f"🎯 设为当前 #{sid}",
                    {"cmd": "use", "sid": sid, "patch": 1},
                    "default" if is_focus else "primary",
                )
            ]
            if status == "waiting_approval":
                ctx_ctrl.append(_button("✅ 批准执行", {"cmd": "ok", "sid": sid, "patch": 1}, "primary"))
                ctx_ctrl.append(_button("❌ 拒绝", {"cmd": "no", "sid": sid, "patch": 1}, "danger"))
            elif status == "running":
                ctx_ctrl.append(_button("🛑 中断 Esc", {"cmd": "stop", "sid": sid, "patch": 1}, "danger"))
            ctx_ctrl.append(_button("🎯 聚焦监控", {"cmd": "cockpit", "tab": "focus", "sid": sid, "patch": 1}, "default"))
            ctx_ctrl.append(_button("🖥️ 原始终端", {"cmd": "cockpit", "tab": "raw", "sid": sid, "patch": 1}, "default"))
            if len(ctx_ctrl) < 5:
                ctx_ctrl.append(_button("🔄 刷新", {"cmd": "cockpit", "tab": "ctx", "sid": sid, "turn": sel_no, "p": win_start, "patch": 1}, "default"))
            elements.append({"tag": "action", "actions": ctx_ctrl[:5]})

            ctx_switcher_els = _build_session_switcher_elements(sessions, sid, focus_id, "ctx")
            if ctx_switcher_els:
                elements.extend(ctx_switcher_els)
            else:
                elements.append({"tag": "hr"})

            ctx_nav_footer: List[Dict[str, Any]] = []
            if len(sessions) >= 2:
                ctx_nav_footer.append(_button("⏭️ 下一个 CLI", {"cmd": "switch_next", "sid": sid, "tab": "ctx", "patch": 1}, "default"))
            ctx_nav_footer.append(_button("📋 全部 CLI", {"cmd": "cockpit", "tab": "global", "sid": sid, "patch": 1}, "default"))
            ctx_nav_footer.append(_remote_toggle_button(rc_obj, patch=1))
            ctx_nav_footer.append(
                _button(
                    "🏠 退离开" if away_on else "🛡️ 开离开",
                    {"cmd": "away_exit" if away_on else "away_enter", "patch": 1},
                    "default",
                )
            )
            ctx_nav_footer.append(_button("📖 帮助", {"cmd": "help"}, "default"))
            elements.append({"tag": "action", "actions": ctx_nav_footer[:5]})

    # ---- TAB 3: RAW TERMINAL ----
    elif active_tab == "raw":
        if selected_session is None:
            template = "wathet"
            header_title = "📺 实时终端画面 · 暂无会话"
            elements.append({"tag": "markdown", "content": "未检测到活跃会话。"})
            elements.append(
                {
                    "tag": "action",
                    "actions": [
                        _button("🔄 刷新", {"cmd": "cockpit", "tab": "raw", "patch": 1}, "primary"),
                        _remote_toggle_button(rc_obj, patch=1, connect_type="default"),
                        _button(
                            "🏠 退出离开模式" if away_on else "🛡️ 开启离开模式",
                            {"cmd": "away_exit" if away_on else "away_enter", "patch": 1},
                            "default",
                        ),
                        _button("📖 帮助", {"cmd": "help"}, "default"),
                    ],
                }
            )
        else:
            sid = int(selected_session["short_id"])
            proj = str(selected_session.get("project") or "(project)")
            is_focus = focus_id is not None and sid == int(focus_id)
            status = str(selected_session.get("status") or "idle")
            template = "orange" if status == "waiting_approval" else ("blue" if status == "running" else "wathet")
            header_title = f"📺 #{sid} [{proj}] 实时终端画面"
            meta_lines = [
                f"**状态:** {_status_badge(status)}" + (" · 🎯 **当前焦点**" if is_focus else f" · _(焦点 `#{focus_id if focus_id is not None else '未设'}`)_"),
                f"**目录:** `{_short_cwd(str(selected_session.get('cwd') or '-'))}` (`{selected_session.get('tty') or '-'}`)",
            ]
            elements.append({"tag": "markdown", "content": "\n".join(meta_lines)})
            elements.append({"tag": "markdown", "content": f"```text\n{_safe_md_code(tail_text, limit=2500)}\n```"})

            raw_ctrl: List[Dict[str, Any]] = [
                _button("🔄 刷新画面", {"cmd": "cockpit", "tab": "raw", "sid": sid, "patch": 1}, "default"),
                _button(
                    "✅ 当前焦点" if is_focus else f"🎯 设为当前 #{sid}",
                    {"cmd": "use", "sid": sid, "patch": 1},
                    "default" if is_focus else "primary",
                ),
            ]
            if status == "waiting_approval":
                raw_ctrl.append(_button("✅ 批准执行", {"cmd": "ok", "sid": sid, "patch": 1}, "primary"))
                raw_ctrl.append(_button("❌ 拒绝", {"cmd": "no", "sid": sid, "patch": 1}, "danger"))
            else:
                raw_ctrl.append(_button("🛑 发送中断 (Esc)", {"cmd": "stop", "sid": sid, "patch": 1}, "danger"))
            raw_ctrl.append(_button("💬 详情总结", {"cmd": "cockpit", "tab": "ctx", "sid": sid, "patch": 1}, "default"))
            elements.append({"tag": "action", "actions": raw_ctrl[:5]})

            raw_switcher_els = _build_session_switcher_elements(sessions, sid, focus_id, "raw")
            if raw_switcher_els:
                elements.extend(raw_switcher_els)
            else:
                elements.append({"tag": "hr"})

            raw_nav_footer: List[Dict[str, Any]] = []
            if len(sessions) >= 2:
                raw_nav_footer.append(_button("⏭️ 下一个 CLI", {"cmd": "switch_next", "sid": sid, "tab": "raw", "patch": 1}, "default"))
            raw_nav_footer.append(_button("📋 全部 CLI", {"cmd": "cockpit", "tab": "global", "sid": sid, "patch": 1}, "default"))
            raw_nav_footer.append(_remote_toggle_button(rc_obj, patch=1))
            raw_nav_footer.append(
                _button(
                    "🏠 退离开" if away_on else "🛡️ 开离开",
                    {"cmd": "away_exit" if away_on else "away_enter", "patch": 1},
                    "default",
                )
            )
            raw_nav_footer.append(_button("📖 帮助", {"cmd": "help"}, "default"))
            elements.append({"tag": "action", "actions": raw_nav_footer[:5]})
            note_txt = f"抓取于 {now_str} · 已去除边框杂讯 · 下方可直接切换查看或关注其它 CLI"

    # ---- TAB 4: GLOBAL FLEET BRIEFING ----
    elif active_tab == "global":
        rep_list = reports if reports is not None else list(sessions)
        g_wait = sum(1 for r in rep_list if r.get("status") == "waiting_approval")
        g_run = sum(1 for r in rep_list if r.get("status") == "running")
        g_err = sum(1 for r in rep_list if r.get("status") == "error")

        if g_wait > 0:
            template = "orange"
            header_title = f"📊 AGY 全局进展汇报 ({len(rep_list)} 实例 · {g_wait} 待审批)"
        elif g_run > 0:
            template = "blue"
            header_title = f"📊 AGY 全局进展汇报 ({len(rep_list)} 实例 · {g_run} 运行中)"
        elif g_err > 0:
            template = "red"
            header_title = f"📊 AGY 全局进展汇报 ({len(rep_list)} 实例 · {g_err} 异常)"
        else:
            template = "green"
            header_title = f"📊 AGY 全局进展汇报 ({len(rep_list)} 实例 · 全部就绪)"

        if not rep_list:
            elements.append(
                {
                    "tag": "markdown",
                    "content": "当前本机没有活跃的 `agy` 会话。发送 `/new <目录> <指令>` 可立即远程启动。",
                }
            )
        else:
            priority = {"waiting_approval": 0, "running": 1, "error": 2, "idle": 3}
            shown_reps = sorted(
                rep_list,
                key=lambda r: (
                    priority.get(str(r.get("status") or "idle"), 4),
                    0 if (focus_id is not None and int(r["short_id"]) == int(focus_id)) else 1,
                    int(r["short_id"]),
                ),
            )
            dense = len(shown_reps) > 6
            intent_cap = 82 if dense else 110
            outcome_cap = 140 if dense else 200
            brief_cap = 95 if dense else 130

            for idx, rep in enumerate(shown_reps[:12]):
                sid = int(rep["short_id"])
                proj = str(rep.get("project") or "(project)")
                st = str(rep.get("status") or "idle")
                badge = _status_badge(st)
                is_focus = focus_id is not None and sid == int(focus_id)
                focus_mark = " 🎯 **[当前焦点]**" if is_focus else ""
                cwd = _short_cwd(str(rep.get("cwd") or "-"))
                tno = int(rep.get("turn_no") or 0)
                tcnt = int(rep.get("turn_count") or 0)
                turn_tag = f" `T{tno}/{tcnt}`" if tcnt > 0 else ""

                lines = [f"**#{sid} [{proj}]** · {badge}{turn_tag}{focus_mark} · `{cwd}`"]
                intent = _clip(str(rep.get("intent") or rep.get("title") or ""), intent_cap)
                if intent:
                    lines.append(f"📌 **当前任务:** {beautify_mobile_markdown(intent)}")

                brief_sum = str(rep.get("brief_summary") or "").strip()
                if st == "waiting_approval":
                    hint = _clip(str(rep.get("approval_hint") or "需要确认权限"), 90).replace("`", "'")
                    lines.append(f"⚠️ **卡点:** `{hint}`")
                elif st == "running":
                    step = str(rep.get("latest_step") or "").strip()
                    think = str(rep.get("thinking_preview") or "").strip()
                    snip = _clip(str(rep.get("screen_snippet") or ""), 110).replace("`", "'")
                    if step:
                        lines.append(f"⚙️ **最新进度:** {step}")
                    elif snip:
                        lines.append(f"⚙️ **实时画面:** `{snip}`")
                    if think and not dense:
                        lines.append(f"💭 _{_clip(think, 100)}_")
                elif st == "error":
                    err_t = _clip(str(rep.get("error_text") or rep.get("last_summary") or "运行异常停止"), outcome_cap)
                    lines.append(f"❌ **异常:** {err_t}")
                else:
                    outcome = str(rep.get("outcome") or rep.get("last_summary") or rep.get("screen_snippet") or "空闲待命").strip()
                    outcome_fmt = clip_markdown_preserving_fences(beautify_mobile_markdown(outcome, shrink_code_over=outcome_cap), outcome_cap, suffix="…")
                    lines.append(f"📝 **总结:** {outcome_fmt}")
                if brief_sum and st != "idle" and not dense:
                    lines.append(f"📋 **摘要:** {beautify_mobile_markdown(_clip(brief_sum, brief_cap))}")

                edited = rep.get("edited_files") or []
                if edited:
                    lines.append("📁 **文件:** " + "、".join(f"`{fn}`" for fn in edited[: (3 if dense else 4)]))

                elements.append({"tag": "markdown", "content": "\n".join(lines)})

                acts: List[Dict[str, Any]] = []
                if st == "waiting_approval":
                    acts.append(_button(f"✅ 批准 #{sid}", {"cmd": "ok", "sid": sid, "patch": 1}, "primary"))
                    acts.append(_button(f"❌ 拒绝 #{sid}", {"cmd": "no", "sid": sid, "patch": 1}, "danger"))
                    acts.append(_button("📋 详情总结", {"cmd": "cockpit", "tab": "ctx", "sid": sid, "patch": 1}, "default"))
                    acts.append(_button(f"🎯 聚焦 #{sid}", {"cmd": "cockpit", "tab": "focus", "sid": sid, "patch": 1}, "default"))
                else:
                    acts.append(_button("📋 详情总结", {"cmd": "cockpit", "tab": "ctx", "sid": sid, "patch": 1}, "default"))
                    acts.append(_button(f"🎯 聚焦 #{sid}", {"cmd": "cockpit", "tab": "focus", "sid": sid, "patch": 1}, "default"))
                    acts.append(
                        _button(
                            "✅ 当前焦点" if is_focus else f"🎯 设为焦点 #{sid}",
                            {"cmd": "use", "sid": sid, "patch": 1},
                            "default" if is_focus else "primary",
                        )
                    )
                    if st == "running":
                        acts.append(_button(f"🛑 中断 #{sid}", {"cmd": "stop", "sid": sid, "patch": 1}, "danger"))
                    else:
                        acts.append(_button("🖥️ 终端", {"cmd": "cockpit", "tab": "raw", "sid": sid, "patch": 1}, "default"))
                elements.append({"tag": "action", "actions": acts[:4]})

                if idx < len(shown_reps[:12]) - 1:
                    elements.append({"tag": "hr"})

            if len(shown_reps) > 12:
                extra_s = "、".join(f"#{int(r['short_id'])}[{_clip(str(r.get('project') or ''), 12)}]" for r in shown_reps[12:18])
                elements.append({"tag": "markdown", "content": f"… 其余 {len(shown_reps) - 12} 个实例: {extra_s}（发 `/ctx <#id>` 可查看）"})

        elements.append({"tag": "hr"})
        elements.append({"tag": "markdown", "content": "**🌐 全局控制栏**"})
        global_footer_btns: List[Dict[str, Any]] = [
            _button("🔄 刷新汇报", {"cmd": "cockpit", "tab": "global", "sid": cur_sid, "patch": 1}, "primary"),
            _button("📡 全局实时", {"cmd": "cockpit", "tab": "live", "sid": cur_sid, "patch": 1}, "default"),
            _button("🛡️ 离开/远程", {"cmd": "cockpit", "tab": "ops", "sid": cur_sid, "patch": 1}, "default"),
            _remote_toggle_button(rc_obj, patch=1),
            _button("📖 帮助", {"cmd": "help"}, "default"),
        ]
        elements.append({"tag": "action", "actions": global_footer_btns[:5]})
        note_txt = f"汇报于 {now_str} · 已全量拉取全部活跃 AGY 进展（零 Token 本地解析）· 点「📋 详情总结」展开单个对话"

    # ---- TAB 5: OPS (AWAY MODE & REMOTE CONTROL) ----
    else:
        aw_res = ops_away_res if isinstance(ops_away_res, dict) else {}
        rc_res_d = ops_rc_res if isinstance(ops_rc_res, dict) else {}
        away_detail = aw_res.get("away_mode") if isinstance(aw_res.get("away_mode"), dict) else away_obj
        rc_detail = rc_res_d.get("remote_control") if isinstance(rc_res_d.get("remote_control"), dict) else rc_obj

        aw_on = bool(away_detail.get("enabled", away_on))
        aw_dur = int(away_detail.get("active_duration_sec") or 0)
        checklist = away_detail.get("checklist") if isinstance(away_detail.get("checklist"), dict) else {}
        checks = checklist.get("checks") if isinstance(checklist.get("checks"), list) else []
        overall = str(checklist.get("overall") or ("ok" if aw_on else "idle")).lower()
        aw_stats = away_detail.get("stats") if isinstance(away_detail.get("stats"), dict) else {}

        rc_running = bool(rc_detail.get("running"))
        rc_cloud = rc_detail.get("cloud_connected")
        rc_status = str(rc_detail.get("status") or ("running" if rc_running else "stopped")).lower()
        ar = rc_detail.get("auto_reconnect") if isinstance(rc_detail.get("auto_reconnect"), dict) else {}

        if rc_running and rc_cloud is True:
            rc_lbl = "在线"
        elif rc_running and rc_cloud is None:
            rc_lbl = "连接中"
        elif (rc_running and rc_cloud is False) or rc_status == "degraded":
            rc_lbl = "断连"
        else:
            rc_lbl = "按需待命"

        if (rc_detail and rc_lbl == "断连") or (aw_on and overall == "error"):
            template = "red"
        elif aw_on and overall == "warn":
            template = "orange"
        elif aw_on or (rc_running and rc_cloud is True):
            template = "green"
        else:
            template = "blue"
        header_title = f"🛡️ 离开防休眠与 Remote 设置 · 离开:{'开启' if aw_on else '关闭'} · Remote:{rc_lbl}"

        # Section 1: Away Mode
        aw_lines: List[str] = [
            "**🛡️ 「离开一会」防休眠保护**（防止离开电脑后 Mac 休眠断网、以及任务完成自动汇总）"
        ]
        if aw_on:
            aw_lines.append(f"状态: 🟢 **已开启** (持续 `{_fmt_duration(aw_dur)}`)")
        else:
            aw_lines.append("状态: ⚪ **未开启**（忘记在 Mac 开启时，可点下方按钮或发 `/away on` 补开）")
        if checks:
            icon_map = {"pass": "✅", "warn": "⚠️", "fail": "❌", "info": "ℹ️", "idle": "⚪"}
            for c in checks:
                aw_lines.append(f"{icon_map.get(str(c.get('status') or ''), '•')} **{c.get('label') or c.get('id')}:** {_clip(str(c.get('detail') or ''), 110)}")
        else:
            aw_lines.append("检查项: 点下方「🔍 检查防休眠」可核对电源供电、`caffeinate` 防休眠进程与待审批任务。")
        if aw_on and aw_stats:
            sp: List[str] = []
            if aw_stats.get("approvals_alerted") is not None:
                sp.append(f"强提醒 `{int(aw_stats['approvals_alerted'])}` 次")
            if aw_stats.get("remote_heals_during_away") is not None:
                sp.append(f"Remote 自愈 `{int(aw_stats['remote_heals_during_away'])}` 次")
            if aw_stats.get("stayawake_heals"):
                sp.append(f"防休眠恢复 `{int(aw_stats['stayawake_heals'])}` 次")
            if sp:
                aw_lines.append("统计: " + " · ".join(sp))
        if aw_on:
            aw_lines.append("出行提示: 锁屏 `⌃⌘Q` 可继续工作，**请勿合上笔记本盖子**。")

        elements.append({"tag": "markdown", "content": "\n".join(aw_lines)})
        elements.append({"tag": "hr"})

        # Section 2: Remote Control
        rc_lines: List[str] = ["**🌐 AGY Remote 远程隧道（按需连接）**"]
        if not rc_detail:
            rc_lines.append("状态: ⚪ **按需待命**（需要网页端时点下方「🔗 连接 Remote」，闲置零后台轮询）")
        else:
            st_lbl = str(rc_detail.get("state_label") or rc_detail.get("status") or rc_lbl)
            ch_lbl = "本机直连降级" if (rc_res_d.get("fallback")) else "AGY Dashboard 按需控制"
            rc_lines.append(f"连接: **{st_lbl}** (`{rc_lbl}`) · 通道: `{ch_lbl}`")
            mp: List[str] = []
            if rc_detail.get("instance_name"):
                mp.append(f"实例 `{_clip(str(rc_detail['instance_name']), 40)}`")
            if rc_detail.get("pid"):
                mp.append(f"PID `{rc_detail['pid']}`")
            if rc_detail.get("outbound_conns") is not None:
                mp.append(f"出站 `{rc_detail['outbound_conns']}`")
            if rc_detail.get("uptime_sec"):
                mp.append(f"已运行 `{_fmt_duration(rc_detail['uptime_sec'])}`")
            if mp:
                rc_lines.append("进程: " + " · ".join(mp))
            if ar:
                ar_mode = "自动重连中" if ar.get("enabled", False) else "按需模式（闲置关闭轮询）"
                br = "⛔ 已熔断" if ar.get("circuit_open") else "正常"
                rc_lines.append(
                    f"模式: `{ar_mode}` · 熔断: `{br}` · 失败 `{int(ar.get('consecutive_failures') or 0)}` · 恢复 `{int(ar.get('total_reconnects') or 0)}`"
                )
            reason_rc = str(rc_detail.get("cloud_reason") or "").strip()
            if reason_rc:
                rc_lines.append(f"诊断: {_clip(reason_rc, 160)}")
        portal_url = str(rc_detail.get("portal_url") or "https://antigravity.google.com/remote") if rc_detail else "https://antigravity.google.com/remote"
        rc_lines.append(f"入口: [antigravity.google.com/remote]({portal_url})")
        elements.append({"tag": "markdown", "content": "\n".join(rc_lines)})

        ops_actions: List[Dict[str, Any]] = [
            _button(
                "🏠 退出离开模式" if aw_on else "🛡️ 开启离开模式",
                {"cmd": "away_exit" if aw_on else "away_enter", "patch": 1},
                "danger" if aw_on else "primary",
            ),
            _button("🔍 检查防休眠", {"cmd": "away_check", "patch": 1}, "default"),
            _remote_toggle_button(rc_detail, patch=1, connect_type="primary"),
        ]
        if rc_running or rc_lbl == "断连":
            ops_actions.append(_button("🔄 强力重连", {"cmd": "remote_restart", "patch": 1}, "default"))
        ops_actions.append(_button("🔄 刷新状态", {"cmd": "ops_refresh", "patch": 1}, "default"))
        if len(ops_actions) < 5:
            ops_actions.append(_button("📖 帮助", {"cmd": "help"}, "default"))

        elements.append({"tag": "action", "actions": ops_actions[:5]})
        note_txt = f"检测于 {now_str} · 「🔍 检查防休眠」核对电源/防休眠进程；Remote 按需连接、用完可断开"

    elements.append({"tag": "note", "elements": [{"tag": "plain_text", "content": note_txt}]})
    return _fit_card_payload_budget(
        {
            "config": {"wide_screen_mode": True, "enable_forward": True},
            "header": {
                "template": template,
                "title": {"tag": "plain_text", "content": header_title},
            },
            "elements": elements,
        }
    )
