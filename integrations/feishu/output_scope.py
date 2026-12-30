"""Payloads allowed outside a private, explicitly selected live stream."""


def metadata(row):
    return {key: row[key] for key in ('short_id', 'session_key', 'conversation_id', 'project', 'cwd', 'status',
                                      'live_just_finished', 'is_error', 'hook_updated_at') if key in row}


def fleet(rows, detail_sid=None):
    return [row if detail_sid is not None and row.get('short_id') == detail_sid else metadata(row) for row in rows]


def current_card(app, owner, sid, message):
    with app._cockpit_lock:
        state = dict(app._cockpit_state or {})
    return (bool(message) and state.get('message_id') == message and state.get('owner') == owner
            and state.get('sid') == sid and app._focus_output.selected(state) and app._focus_output.private(state['chat']))


def owner_watching(app, sid):
    with app._cfg_lock:
        owners = tuple(app.config.allowed_open_ids)
        chat = app.config.owner_chat_id
    with app._cockpit_lock:
        state = dict(app._cockpit_state or {})
    return (len(owners) == 1 and state.get('chat') == chat and state.get('owner') == owners[0] and state.get('sid') == sid
            and app._focus_output.selected(state) and app._focus_output.private(chat))


def stop_notice(info):
    return {'session': metadata(info['session']), 'is_error': bool(info.get('is_error'))}


def approval_notice(notice, matched):
    details = notice['details']
    safe = {key: details[key] for key in ('wait_sec', 'remind_count') if key in details}
    if matched:
        safe.update(sid=matched['short_id'], project=matched.get('project'))
    return dict(notice, title='等待权限审批', summary='请打开目标会话查看详情。', details=safe)
