"""Resolve explicit navigation in the callback, without waiting for a fleet scan."""

import logging
import re
import time

from lark_oapi.event.callback.model.p2_card_action_trigger import P2CardActionTriggerResponse

from .feishu_cards import _build_session_switcher_elements, _button, _fit_card_payload_budget, build_cockpit_card


LOG = logging.getLogger('agy-feishu')


def with_switcher(app, card, msg_type='interactive', *, separate=False):
    if msg_type != 'interactive' or not isinstance(card.get('elements'), list):
        return card
    for element in card['elements']:
        for action in element.get('actions', []):
            value = action.get('value')
            if isinstance(value, dict) and (value.get('cmd') == 'switch_select' or value.get('cli_list')):
                return card
    sessions = list(app.sessions.list_cached_active_sessions())
    footer = _build_session_switcher_elements(sessions, None, None, 'focus')
    if separate and footer:
        footer[-1]['actions'][0]['value']['separate'] = True
    if not sessions or len(sessions) > 25:
        label = '📋 全部 CLI' if sessions else '🔀 暂无活跃 CLI · 刷新列表'
        button = _button(label, {'cmd': 'list', 'patch': 0 if separate else 1, 'cli_list': True}, 'default')
        footer.append({'tag': 'action', 'actions': [button]})
    return _fit_card_payload_budget(dict(card, elements=[*card['elements'], *footer]))


def _sid(value):
    if isinstance(value, dict):
        value = value.get('value')
    raw = str(value).strip()
    return int(raw.lstrip('#')) if re.fullmatch(r'#?[1-9][0-9]{0,9}', raw) else None


def _choice(action):
    candidates = []
    option = getattr(action, 'option', None)
    if option not in (None, ''):
        candidates.append(option)
    options = getattr(action, 'options', None)
    if options:
        if len(options) != 1:
            return None
        candidates.extend(options)
    if not candidates:
        return None
    choices = {_sid(value) for value in candidates}
    return choices.pop() if len(choices) == 1 else None


def _toast(message):
    return P2CardActionTriggerResponse({'toast': {'type': 'warning', 'content': message}})


def _still_selected(app, owner, message, sid, tab):
    with app._cockpit_lock:
        state = dict(app._cockpit_state or {})
    return (state.get('owner'), state.get('message_id'), state.get('sid'), state.get('tab')) == (owner, message, sid, tab) and app._get_focus_id(owner) == sid


def _hydrate(app, owner, chat, message, sid, tab):
    try:
        if not _still_selected(app, owner, message, sid, tab):
            return
        session = app.sessions.get_session_by_id(sid, refresh=False)
        if not session:
            return
        card, _ = app._build_cockpit_card_for_state(owner, tab=tab, sid=sid, selected_session=session)
        if not _still_selected(app, owner, message, sid, tab):
            return
        patched = app._patch_card(message, card)
        if patched and tab == 'focus':
            with app._cockpit_lock:
                state = app._cockpit_state or {}
                if (state.get('owner'), state.get('message_id'), state.get('sid'), state.get('tab')) == (owner, message, sid, tab):
                    state['updated_at'] = time.monotonic()
        LOG.info('Navigation details sid=%s tab=%s patched=%s', sid, tab, patched)
        if patched and tab == 'focus' and app._watch_enabled and session.get('status') in ('running', 'waiting_approval') and _still_selected(app, owner, message, sid, tab):
            app._ensure_focus_tracker(session, open_id=owner, chat_id=chat, card_msg_id=message, attached_running=True)
    except Exception:
        LOG.exception('Could not load navigation details for #%s', sid)


def respond(app, owner, chat, message, action, payload):
    cmd = payload.get('cmd')
    tab = payload.get('tab') or 'focus'
    if cmd == 'switch_select':
        sid = _choice(action)
    elif cmd == 'use' or (cmd == 'cockpit' and tab == 'focus' and payload.get('sid') is not None):
        sid, tab = _sid(payload.get('sid')), 'focus'
    else:
        return None
    if sid is None or tab not in ('focus', 'ctx', 'raw') or not message:
        return _toast('无法确定目标会话，未改变焦点。请重新打开 /list。')

    sessions = app.sessions.list_cached_active_sessions()
    session = next((row for row in sessions if row['short_id'] == sid), None)
    if not session:
        return _toast(f'#{sid} 不在当前活跃列表，未改变焦点。请刷新 /list。')
    if cmd == 'switch_select' and payload.get('separate'):
        app._executor.submit(app._dispatch_command_text, owner, chat, message, f'/use #{sid}')
        return P2CardActionTriggerResponse({'toast': {'type': 'info', 'content': f'正在打开 #{sid} 的聚焦卡；此卡继续显示原订阅。'}})
    feedback = f'已聚焦 #{sid} · {session.get("project") or "CLI"}；直接发文字将投递到这个会话。'
    with app._ops_cache_lock:
        ops = dict(app._ops_cache)
    card = build_cockpit_card(tab=tab, sessions=sessions, selected_session=session, focus_id=sid,
                             global_ops=ops, feedback=feedback, watch_enabled=app._watch_enabled,
                             periodic_sec=app._periodic_broadcast_sec, tail_text=session.get('screen_snippet') or '')
    app._set_focus_id(owner, sid)
    with app._focus_lock:
        tracker = app._focus_tracker
        if tracker and (tracker.get('short_id') != sid or tracker.get('card_message_id') != message or tab != 'focus'):
            tracker['finalized'] = True
    app._set_cockpit_state(message, {'tab': tab, 'sid': sid, 'owner': owner, 'chat': chat})
    app._executor.submit(_hydrate, app, owner, chat or app._get_owner_chat_id(), message, sid, tab)
    LOG.info('Navigation acknowledged cmd=%s tab=%s sid=%s', cmd, tab, sid)
    return P2CardActionTriggerResponse({'toast': {'type': 'success', 'content': f'已聚焦 #{sid}'},
                                        'card': {'type': 'raw', 'data': with_switcher(app, card)}})
