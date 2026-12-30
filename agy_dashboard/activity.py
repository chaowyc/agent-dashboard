"""Evidence for the live activity strip, independent of the token accounting window."""

from __future__ import annotations

from .utils import parse_iso_epoch, redact_secret_text


def activity_row(provider, sid, root, title, event, stamp):
    return dict(provider=provider, id=sid, root_id=root or sid, title=redact_secret_text(title or sid)[:100],
                event=event, at=int(stamp or 0))


def external_activity(provider, nodes, locks, now, live=None):
    live = live or {}
    states = live.get("threads", {})
    groups = {name: [] for name in ("online", "workers", "commands", "approvals", "recent")}
    for sid in sorted(set(states) | set(locks) | {key for key, node in nodes.items() if node["is_active"]}):
        node = nodes.get(sid, {})
        state = states.get(sid, {})
        root = node.get("root_id") or state.get("parent") or sid
        child = root != sid or node.get("nesting_depth", 0) > 0 or state.get("subagent")
        title = node.get("title") or sid
        stamp = node.get("last_active_epoch") or state.get("stamp")
        def add(group, event, when=stamp):
            groups[group].append(activity_row(provider, sid, root, title, event, when))
        if not child and (sid in locks or state):
            add("online", "会话锁已持有" if sid in locks else "daemon 已加载", now)
        elif sid not in locks and not state and node.get("is_active"):
            add("recent", "近期日志写入，未确认在线")
        flags = state.get("flags", [])
        if "waitingOnApproval" in flags:
            add("approvals", "运行时报告等待审批", now)
        if child and not flags and (state.get("status") == "active" or node.get("turn_running") and sid in locks):
            add("workers", "运行时报告执行中" if state else "会话锁 + 未结束的 turn/start", now)
    for sid, process in live.get("commands", []):
        node = nodes.get(sid, {})
        owner = node.get("root_id") or states.get(sid, {}).get("parent") or sid
        groups["commands"].append(activity_row(provider, sid, owner, node.get("title"), f"后台终端 #{process} 正在运行", now))
    return groups


def collect_activity(agy, codex, deepseek, now):
    groups = {name: list(codex.get("activity", {}).get(name, [])) + list(deepseek.get("activity", {}).get(name, []))
              for name in ("online", "workers", "commands", "approvals", "recent")}
    locks = agy["active_locks"]
    waiting = set()
    for item in agy["pending_approvals"]:
        sid = item["conv_id"]
        if sid not in waiting:
            groups["approvals"].append(activity_row("AGY", sid, item["root_id"], item["title"],
                                                    "等待审批：" + item["tool_name"], item["surfaced_at"]))
            waiting.add(sid)
    for sid in set(agy["meta_map"]) | locks:
        meta = agy["meta_map"].get(sid, {})
        root = agy["find_root"](sid)
        child = sid != root or bool(meta.get("parent_conversation_id") or meta.get("nesting_depth"))
        if not child and sid in locks:
            group, event = "online", "Presence 锁已持有"
        elif child and (root in locks or sid in locks) and sid not in waiting and meta.get("status") == "CASCADE_RUN_STATUS_RUNNING":
            group, event = "workers", "运行状态 RUNNING，所属会话在线"
        else:
            continue
        title = agy["ann_map"].get(sid, {}).get("title") or meta.get("title") or meta.get("agent_name")
        stamp = parse_iso_epoch(str(meta.get("last_modified_time") or "")) if group == "workers" else now
        groups[group].append(activity_row("AGY", sid, root, title, event, stamp))
    for rows in groups.values():
        rows.sort(key=lambda row: (-row["at"], row["provider"], row["id"], row["event"]))
    return {**groups, "codex_threads_complete": codex.get("threads_complete", False),
            "codex_commands_complete": codex.get("commands_complete", False)}
