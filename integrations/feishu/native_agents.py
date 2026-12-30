"""Native providers for the Feishu bridge. Installed alongside bridge_lib.terminal_ctl."""

from __future__ import annotations

import fcntl
import json
import os
import re
import selectors
import shutil
import socket
import sqlite3
import stat
import subprocess
import threading
import time
from collections import OrderedDict
from datetime import datetime
from functools import lru_cache
from pathlib import Path


UUID = r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}"
DSH_ID = rf"(?:session-)?{UUID}"
FRAME = 512 * 1024
WINDOW = 2 * 1024 * 1024
MAX_MESSAGE = 16000
SOCKET = Path.home() / '.gemini/feishu_bridge/native-private/dsh.sock'
_CACHE = OrderedDict()
_CACHE_LOCK = threading.Lock()


def clean(text, limit):
    from .terminal_ctl import redact_secrets
    if not isinstance(text, str):
        return ''
    return redact_secrets(re.sub(r'[\x00-\x08\x0b-\x1f\x7f]', '', text.strip()))[:limit]


def external(session):
    return bool(session.get('provider') not in (None, '', 'agy') or any(
        str(session.get(field, '')).startswith(tuple(name + ':' for name in PROVIDERS))
        for field in ('session_key', 'conversation_id')))


def _held(path):
    try:
        with path.open('rb') as stream:
            try:
                fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
    except OSError:
        pass
    return False


def _codex_home():
    return Path(os.environ.get('CODEX_HOME') or Path.home() / '.codex')


def _codex_bin():
    return shutil.which('codex') or '/opt/homebrew/bin/codex'


def _rollout(thread):
    if not re.fullmatch(UUID, thread):
        return None
    home = _codex_home()
    if not _held(home / 'thread-writer-locks' / (thread + '.lock')):
        return None
    db = sqlite3.connect((home / 'state_5.sqlite').resolve().as_uri() + '?mode=ro', uri=True, timeout=.2)
    try:
        row = db.execute('SELECT rollout_path FROM threads WHERE id = ?', (thread,)).fetchone()
    finally:
        db.close()
    if not row or not row[0]:
        return None
    path = Path(row[0]).resolve()
    if not path.is_relative_to((home / 'sessions').resolve()) or not path.name.endswith('-' + thread + '.jsonl'):
        return None
    info = path.stat()
    meta = _meta(path, info.st_ino)
    if not meta or meta[0] != thread:
        return None
    return path, info, meta[1]


@lru_cache(maxsize=128)
def _meta(path, inode):
    with path.open('rb') as stream:
        header = json.loads(stream.readline(FRAME))
    data = header.get('payload') or {}
    source = data.get('source')
    if header.get('type') == 'session_meta' and not data.get('parent_thread_id') and not (
        isinstance(source, dict) and 'subagent' in source or source == 'subagent'
    ):
        return data.get('id'), data.get('cwd', '')
    return None


def _parts(blocks, kinds):
    return '\n'.join(part['text'] for part in blocks if isinstance(part, dict)
                     and part.get('type') in kinds and isinstance(part.get('text'), str))


def remember_update(updates, text):
    if not text:
        return
    message = clean(text, 500)
    if message and (not updates or updates[-1] != message):
        updates[:] = updates[:1] + [message]


def _codex_event(row, *, split_commentary=False):
    data = row.get('payload') or {}
    if row.get('type') != 'event_msg' or not isinstance(data, dict):
        return None
    kind = data.get('type')
    if kind == 'item_completed':
        item = data.get('item') or {}
        kind = item.get('type')
        if kind in ('UserMessage', 'AgentMessage'):
            public = 'progress' if split_commentary and item.get('phase') == 'commentary' else 'reply'
            return ('user' if kind == 'UserMessage' else public, _parts(item.get('content') or [], ('text', 'Text')))
        if kind in ('CommandExecution', 'FileChange', 'WebSearch', 'McpToolCall', 'DynamicToolCall'):
            return 'tool', kind
    if kind in ('user_message', 'agent_message'):
        public = 'progress' if split_commentary and data.get('phase') == 'commentary' else 'reply'
        return ('user' if kind == 'user_message' else public, data.get('message'))
    if kind in ('task_started', 'turn_started'):
        return 'start', ''
    if kind in ('task_complete', 'turn_complete', 'turn_aborted'):
        return 'end', ''
    return None


def _codex_tail(path, info):
    with _CACHE_LOCK:
        cached = _CACHE.pop(path, None)
        reset = (not cached or cached[0] != info.st_ino or info.st_size < cached[1] or
                 (info.st_size == cached[1] and info.st_mtime_ns != cached[2]))
        offset, turns, status = (0, [], 'idle') if reset else cached[3:]
        if info.st_size - offset > WINDOW:
            offset, turns, status = info.st_size - WINDOW, [], 'idle'
            skip_fragment = True
        else:
            skip_fragment = False
        if offset < info.st_size:
            events = []
            with path.open('rb') as stream:
                stream.seek(offset)
                chunk = stream.read(info.st_size - offset)
            end = chunk.rfind(b'\n') + 1
            for line in chunk[:end].splitlines()[1 if skip_fragment else 0:]:
                try:
                    row = json.loads(line)
                    event = _codex_event(row, split_commentary=True)
                    if event:
                        events.append((event[0], clean(event[1], 3200), row.get('timestamp')))
                except (ValueError, AttributeError, TypeError):
                    continue
            turns, status = _turns(events, turns, status)
            offset += end
            if not end and skip_fragment:
                offset = max(0, info.st_size - 1)
        _CACHE[path] = info.st_ino, info.st_size, info.st_mtime_ns, offset, turns, status
        if len(_CACHE) > 48:
            _CACHE.popitem(last=False)
        return [dict(turn) for turn in turns], status


def _time_label(value):
    try:
        instant = (datetime.fromtimestamp(value / 1000) if isinstance(value, (int, float)) else
                   datetime.fromisoformat(value.replace('Z', '+00:00')).astimezone())
        return instant.strftime('%H:%M')
    except (OSError, ValueError, AttributeError, OverflowError):
        return '--:--'


def _turns(events, turns=None, status='idle'):
    turns = [] if turns is None else turns
    running = status == 'running'
    for kind, value, stamp in events:
        if kind == 'start':
            running = True
        elif kind == 'end':
            running = False
        elif kind in ('user', 'tool', 'progress', 'reply') and value and (kind == 'user' or not turns):
            prompt = value if kind == 'user' else ''
            turns.append(dict(user_prompt=prompt, mini_label=prompt[:42] or '较早的提问不在最近记录内',
                              turn_no=len(turns) + 1, time_label=_time_label(stamp), assistant_reply='',
                              tool_count=0, steps=[], public_updates=[], thinking_preview='', error_text='', edited_files=[], commands=[]))
        if kind in ('tool', 'progress', 'reply'):
            running = True
        if len(turns) > 64:
            del turns[0]
            for idx, turn in enumerate(turns, 1):
                turn['turn_no'] = idx
        if turns and value and kind in ('progress', 'reply', 'tool'):
            turn = turns[-1]
            previous = turn['assistant_reply']
            for message in (previous if previous != value else '', value if kind == 'progress' else ''):
                remember_update(turn['public_updates'], message)
            turn['assistant_reply'] = value if kind == 'reply' else ''
            if kind == 'tool':
                turn['tool_count'] += 1
                turn['steps'] = (turn['steps'] + [{'kind': 'other', 'text': value[:80]}])[-12:]
    for turn in turns:
        turn['brief_summary'] = turn['assistant_reply'][:160] or turn['mini_label']
    return turns, 'running' if running else 'idle'


class Codex:
    label = 'Codex'
    pattern = UUID

    def snapshot(self, thread):
        resolved = _rollout(thread)
        if not resolved:
            return None
        path, info, cwd = resolved
        turns, status = _codex_tail(path, info)
        return cwd, status, turns

    def discover(self):
        for lock in (_codex_home() / 'thread-writer-locks').glob('*.lock'):
            try:
                data = self.snapshot(lock.stem)
                if data:
                    yield lock.stem, *data[:2]
            except PROVIDER_ERRORS:
                continue

    def action(self, thread, op, text):
        if not _rollout(thread):
            return False, 'Codex 会话已离线，未投递'
        if op == 'stop':
            return _interrupt_turn(thread)
        result = subprocess.run([_codex_bin(), 'queue', '--thread', thread, '--message=' + text],
                                timeout=8, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, check=False)
        return (True, 'Codex 已入队') if result.returncode == 0 else (False, 'Codex 未确认入队，请检查本机会话')


def _interrupt_turn(thread):
    with subprocess.Popen([_codex_bin(), 'app-server', 'proxy', '--sock', str(_codex_home() /
                          'app-server-control/app-server-control.sock')], stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0) as proc:
        try:
            buffered = bytearray()
            with selectors.DefaultSelector() as poll:
                poll.register(proc.stdout, selectors.EVENT_READ)

                def rpc(method, params, seq=None):
                    request = dict(method=method, params=params)
                    if seq is not None:
                        request['id'] = seq
                    proc.stdin.write(json.dumps(request).encode() + b'\n')
                    deadline = time.monotonic() + 2
                    while seq is not None and time.monotonic() < deadline:
                        while b'\n' not in buffered:
                            if not poll.select(max(0, deadline - time.monotonic())):
                                raise TimeoutError
                            chunk = os.read(proc.stdout.fileno(), 16384)
                            if not chunk or len(buffered) > FRAME:
                                raise ValueError('invalid RPC frame')
                            buffered.extend(chunk)
                        raw, _, rest = buffered.partition(b'\n')
                        buffered[:] = rest
                        msg = json.loads(raw)
                        if msg.get('id') == seq and 'method' not in msg:
                            if 'result' not in msg:
                                raise ValueError('RPC rejected')
                            return msg['result']
                    if seq is not None:
                        raise TimeoutError

                rpc('initialize', {'clientInfo': {'name': 'feishu_bridge', 'version': '1'}}, 1)
                rpc('initialized', {})
                result = rpc('thread/turns/list', dict(threadId=thread, limit=1, itemsView='notLoaded'), 2)
                turns = result.get('data') or []
                if not turns or turns[0].get('status') != 'inProgress' or not turns[0].get('id'):
                    return False, '没有可确认的运行中 Codex 轮次'
                rpc('turn/interrupt', dict(threadId=thread, turnId=turns[0]['id']), 3)
                return True, 'Codex 已确认中断请求'
        finally:
            proc.kill()


def _dsh(request):
    folder = SOCKET.parent.lstat()
    peer = SOCKET.lstat()
    if not (stat.S_ISDIR(folder.st_mode) and stat.S_ISSOCK(peer.st_mode)
            and all(item.st_uid == os.getuid() and not item.st_mode & 0o077 for item in (folder, peer))):
        raise PermissionError('private socket required')
    with socket.socket(socket.AF_UNIX) as conn:
        conn.settimeout(2)
        conn.connect(str(SOCKET))
        conn.sendall(json.dumps(request, ensure_ascii=False).encode() + b'\n')
        with conn.makefile('rb') as stream:
            frame = stream.readline(FRAME + 1)
    if len(frame) > FRAME or not frame.endswith(b'\n'):
        raise ValueError('invalid frame')
    result = json.loads(frame)
    if result.get('ok') is not True:
        raise ValueError('native request rejected')
    return result['data']


class DeepSeek:
    label = 'DeepSeek'
    pattern = DSH_ID

    def discover(self):
        for item in _dsh({'op': 'list'}):
            yield item['id'], item['cwd'], item['status']

    def snapshot(self, thread):
        data = _dsh({'op': 'view', 'id': thread})
        if data['id'] != thread:
            return None
        turns, _ = _turns((kind, clean(value, 3200), stamp) for kind, value, stamp in data['events'])
        return data['cwd'], data['status'], turns

    def action(self, thread, op, text):
        result = _dsh({'op': op, 'id': thread, 'text': text})
        if result.get('accepted') is not True:
            return False, 'DeepSeek 未确认操作'
        return True, 'DeepSeek 已入队' if op == 'send' else 'DeepSeek 已确认中断请求'


PROVIDERS = {'codex': Codex(), 'deepseek': DeepSeek()}
PROVIDER_ERRORS = (OSError, ValueError, TypeError, AttributeError, KeyError, sqlite3.Error, subprocess.SubprocessError)


def discover():
    records = []
    for name, adapter in PROVIDERS.items():
        try:
            for thread, cwd, status in adapter.discover():
                if not re.fullmatch(adapter.pattern, thread) or status not in ('running', 'idle'):
                    continue
                key = f'{name}:{thread}'
                records.append(dict(provider=name, session_key=key, conversation_id=key, active=True,
                                    cwd=clean(cwd, 1024), project=adapter.label + ' · ' + clean(Path(cwd).name, 64),
                                    title=f'{adapter.label} · {thread[-8:]}', status=status, pid=0,
                                    tty='', tmux_pane='', iterm_session_id='', etime='', approval_hint='',
                                    screen_snippet='', last_summary='', last_reason=''))
        except PROVIDER_ERRORS:
            continue
    return records


def _resolve(key):
    name, _, thread = key.partition(':')
    adapter = PROVIDERS.get(name)
    if adapter and re.fullmatch(adapter.pattern, thread):
        return adapter, thread
    raise ValueError('invalid provider identity')


def action(session, op, text=''):
    try:
        key = session['session_key']
        adapter, thread = _resolve(key)
        if not session.get('active') or key != session.get('conversation_id') or PROVIDERS.get(session.get('provider')) is not adapter:
            return False, '会话身份不匹配，未发送'
        if op not in ('send', 'stop'):
            return False, f'请在本机 {adapter.label} 界面处理该审批；飞书不会代按确认键'
        if op == 'send' and (not isinstance(text, str) or not text.strip() or len(text) > MAX_MESSAGE or '\0' in text):
            return False, '消息为空、过长或包含无效字符'
        return adapter.action(thread, op, text)
    except PROVIDER_ERRORS:
        return False, '未收到目标 Agent 的确认；请在本机检查状态，不会改发其他会话'


def view(key, target_turn=None, page_start=None, page_size=5):
    try:
        adapter, thread = _resolve(key)
        data = adapter.snapshot(thread)
        if not data:
            return None
        _, status, turns = data
        for idx, turn in enumerate(turns):
            turn['status'] = 'running' if idx == len(turns) - 1 and status == 'running' else 'done'
        total = len(turns)
        pos = total - 1 if target_turn is None else max(0, min(total - 1, int(target_turn) - 1))
        size = max(3, min(6, int(page_size)))
        start = max(0, min(max(total - size, 0), int(page_start) if page_start is not None else pos - size + 2))
        return dict(conversation_id=key, turn_count=total, turns=turns, selected_turn=turns[pos] if total else None,
                    window_start=start, window_end=min(total, start + size), window_turns=turns[start:start + size], page_size=size)
    except PROVIDER_ERRORS:
        return None


def tail(session, max_lines):
    snapshot = view(session.get('conversation_id', '')) or {}
    turn = snapshot.get('selected_turn') or {}
    lines = [turn.get('user_prompt', ''), *turn.get('public_updates', []), *(step['text'] for step in turn.get('steps', [])), turn.get('assistant_reply', '')]
    text = '\n'.join(filter(None, lines)).splitlines()
    return bool(text), '\n'.join(text[-max(1, max_lines):]) or '暂无可公开的会话进展'
