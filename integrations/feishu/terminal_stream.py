"""One rolling private output card for an explicitly subscribed bridge session."""

import difflib
import json
import logging
import os
import re
import stat
import threading
import uuid
from pathlib import Path

from . import card_navigation, native_agents, terminal_ctl


LOG = logging.getLogger('agy-feishu')
PAGE = 2400
CHUNK = 65536
LOG_DIR = Path.home() / '.gemini/feishu_bridge/terminal-logs'
LOG_LOOKUP = '''on run argv
tell application "iTerm2"
repeat with w in windows
repeat with t in tabs of w
repeat with s in sessions of t
if (unique ID of s as text) is item 1 of argv then
tell s to set dest to variable named "session.logFilename"
if dest is not missing value then return dest
return ""
end if
end repeat
end repeat
end repeat
end tell
return ""
end run'''


class End(Exception):
    pass


def identity(row):
    return tuple(row.get(field) for field in ('session_key', 'conversation_id', 'pid', 'iterm_session_id', 'tmux_pane', 'tty'))


def foreground(row):
    pid = str(row.get('pid') or '')
    if not pid.isdecimal() or int(pid) <= 0:
        return False
    rc, text, _ = terminal_ctl._run_cmd(['/bin/ps', '-p', pid, '-o', 'tty=,pgid=,tpgid=,comm='], timeout=2)
    parts = text.strip().split(None, 3)
    return (rc == 0 and len(parts) == 4 and terminal_ctl.normalize_tty(parts[0]) == row.get('tty')
            and parts[1] == parts[2] and os.path.basename(parts[3]) == row.get('terminal_program', 'agy'))


def explicit_terminal(name):
    if not re.fullmatch(r'(?:/dev/)?ttys\d{3,5}', name):
        raise End('无效终端名称。')
    name = name.removeprefix('/dev/')
    matches = [item for item in terminal_ctl.list_iterm_sessions()[0] if item['tty'] == '/dev/' + name]
    rc, text, _ = terminal_ctl._run_cmd(['/bin/ps', '-t', name, '-o', 'pid=,pgid=,tpgid=,comm='], timeout=2)
    agents = []
    for line in text.splitlines():
        parts = line.strip().split(None, 3)
        if len(parts) == 4 and parts[0] == parts[1] == parts[2] and os.path.basename(parts[3]) in ('agy', 'codex'):
            agents.append((int(parts[0]), os.path.basename(parts[3])))
    if rc or len(matches) != 1 or len(agents) != 1:
        raise End('没有找到唯一匹配、前台正在运行 Codex 或 AGY 的 iTerm2 终端。')
    uid = matches[0]['unique_id']
    pid, program = agents[0]
    return dict(short_id=name, session_key='iterm:' + uid, iterm_session_id=uid, tty='/dev/' + name,
                pid=pid, terminal_program=program)


def target_label(sid):
    return f'#{sid}' if isinstance(sid, int) else str(sid)


class FileSource:
    def __init__(self, path, codex_key=None):
        self.path = path
        self.key = codex_key
        self.label = 'Codex 公开事件（非终端屏幕）' if codex_key else '终端日志（按行追加）'
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        self.file = os.fdopen(fd, 'rb')
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            self.close()
            raise End('输出源不是当前用户的普通文件。')
        self.file.seek(0, os.SEEK_END)
        self.partial = b''
        self.skip = False
        if info.st_size:
            self.skip = os.pread(fd, 1, self.file.tell() - 1) != b'\n'

    def close(self):
        self.file.close()

    def read(self):
        info = os.fstat(self.file.fileno())
        if not os.path.samestat(info, self.path.stat()) or info.st_size < self.file.tell():
            raise End('日志已替换或截短，请重新订阅。')
        if self.key and not native_agents._held(native_agents._codex_home() / 'thread-writer-locks' / (self.key + '.lock')):
            raise End('Codex 会话已退出。')
        chunk = self.file.read(CHUNK)
        if not chunk:
            return ''
        rows = (self.partial + chunk).split(b'\n')
        self.partial = rows.pop()
        if self.skip and rows:
            rows.pop(0)
            self.skip = False
        if self.skip or len(self.partial) > native_agents.FRAME:
            self.partial = b''
            if not self.skip:
                rows.append(None)
            self.skip = True
        output = []
        for row in rows:
            if row is None:
                output.append('〔一条过长记录已略过〕')
            elif self.key:
                try:
                    event = native_agents._codex_event(json.loads(row))
                except (UnicodeError, ValueError, AttributeError, TypeError):
                    continue
                if event and event[0] in ('user', 'reply', 'tool') and event[1]:
                    tag = {'user': '用户', 'reply': 'Agent', 'tool': '工具'}[event[0]]
                    output.append(f'{tag}：{event[1]}')
            else:
                output.append(row.decode('utf-8', 'replace'))
        return terminal_ctl.clean_terminal_tail('\n'.join(output), max_lines=0, strip_chrome=False)


class ScreenSource:
    def __init__(self, app, row):
        self.app, self.row = app, row
        self.label = '公开会话进展（采样）' if native_agents.external(row) else '终端画面（采样，快速滚屏可能跳行）'
        self.previous = self.snapshot()

    def snapshot(self):
        ok, text = self.app.sessions.fetch_live_tail(self.row, max_lines=64)
        if not ok:
            raise End('无法读取选定会话的输出。')
        return terminal_ctl.clean_terminal_tail(text, max_lines=64, strip_chrome=False).splitlines()

    def read(self):
        current = self.snapshot()
        blocks = difflib.SequenceMatcher(None, self.previous, current, autojunk=False).get_opcodes()
        changes = [line for kind, _, _, start, stop in blocks if kind in ('insert', 'replace') for line in current[start:stop]]
        self.previous = current
        return '\n'.join(changes)

    def close(self):
        pass


def source(app, row):
    if row.get('provider') == 'codex':
        thread = row['session_key'].removeprefix('codex:')
        resolved = native_agents._rollout(thread)
        if not resolved:
            raise End('无法验证 Codex 根会话，不会猜测终端。')
        return FileSource(resolved[0], thread)
    if not native_agents.external(row):
        if not foreground(row):
            raise End('所选 Agent 不在该终端前台，未读取屏幕。')
        if row.get('iterm_session_id') and not row.get('tmux_pane'):
            rc, text, _ = terminal_ctl._run_cmd(['/usr/bin/osascript', '-e', LOG_LOOKUP, row['iterm_session_id']], timeout=4)
            path = Path(text.strip())
            if rc == 0 and path.is_absolute() and path.parent == LOG_DIR and LOG_DIR.resolve() == LOG_DIR:
                return FileSource(path)
    return ScreenSource(app, row)


class RollingCard:
    def __init__(self, app, owner, sid, label):
        self.app, self.owner, self.sid, self.label = app, owner, sid, label
        self.text, self.message = '', ''
        self.request = str(uuid.uuid4())

    def send(self, text, notice=''):
        title = f'{target_label(self.sid)} · {self.label}'
        safe = text.replace('```', "'''")
        body = f'```text\n{safe}\n```' if safe else '等待订阅后的新增输出…'
        card = {'config': {'update_multi': True}, 'header': {'title': {'tag': 'plain_text', 'content': title}},
                'elements': [{'tag': 'markdown', 'content': body}, {'tag': 'note', 'elements': [
                    {'tag': 'plain_text', 'content': notice or f'仅此一张 · 最近 {PAGE} 字 · /term off 停止'}]}]}
        card = card_navigation.with_switcher(self.app, card, separate=True)
        if self.message:
            ok = self.app._patch_card(self.message, card)
        else:
            ok, message = self.app._send_to_open_id_with_id(self.owner, 'interactive', card, request_uuid=self.request)
            ok = ok and bool(message)
            if ok:
                self.message = message
        if ok:
            self.text = text
        return ok

    def append(self, pending):
        ok = self.send((self.text + pending)[-PAGE:])
        return ('' if ok else pending), ok


class Streams:
    def __init__(self, app):
        self.app = app
        self.lock = threading.Lock()
        self.active = {}

    def command(self, owner, chat, message, text):
        if not re.match(r'^/term(?:\s|$)', text, re.I):
            return False
        reply = lambda value: self.app._reply_text(message, value, chat_id=chat)
        match = re.fullmatch(r'/term(?:\s+(off|status|#?[1-9]\d{0,8}|(?:/dev/)?ttys\d{3,5}))?', text, re.I)
        if not match:
            reply('用法：/term #编号、/term ttys003、/term status、/term off。输出只发到你与机器人的私聊。')
            return True
        arg = (match[1] or '').lower()
        if arg in ('off', 'status'):
            with self.lock:
                active = self.active.get(owner)
                if active and arg == 'off':
                    active[1].set()
            reply('正在停止订阅。' if active and arg == 'off' else f'正在私聊推送 {target_label(active[0])}。' if active else '没有活动的输出流。')
            return True
        if 'ttys' in arg:
            try:
                row = explicit_terminal(arg)
            except End as exc:
                reply(str(exc))
                return True
            sid = row['short_id']
        else:
            sid = int(arg.lstrip('#')) if arg else self.app._get_focus_id(owner)
            row, err = self.app._resolve_target_session(sid, owner, allow_focus_fallback=False)
            if not row:
                reply(err)
                return True
        with self.lock:
            if owner in self.active:
                busy = True
            else:
                busy = False
                stop = threading.Event()
                self.active[owner] = (sid, stop)
                threading.Thread(target=self.run, args=(owner, row, stop), name='terminal-output', daemon=True).start()
        reply('已有输出流；如需换会话，先发 /term off。' if busy else f'正在为 {target_label(sid)} 打开私聊输出流。')
        return True

    def run(self, owner, row, stop):
        reader, pages = None, None
        pending, failures, delay = '', 0, 0
        notice = '订阅已停止。'
        app, sid = self.app, row['short_id']

        def still_bound():
            fresh = row if row.get('terminal_program') else app.sessions.get_session_by_id(sid, refresh=False)
            return bool(fresh and identity(fresh) == identity(row) and (native_agents.external(row) or foreground(row)))

        try:
            if stop.is_set() or app._stop_event.is_set() or not app._is_authorized(owner):
                return
            reader = source(app, row)
            pages = RollingCard(app, owner, sid, reader.label)
            while not app._stop_event.is_set() and not stop.wait(delay) and app._is_authorized(owner):
                if not still_bound():
                    raise End('会话已结束或终端归属已变化。')
                if not pending:
                    chunk = reader.read()
                    if chunk:
                        pending = ('\n' if pages.text else '') + chunk
                if stop.is_set() or app._stop_event.is_set() or not app._is_authorized(owner):
                    break
                if pending:
                    if not still_bound():
                        raise End('终端归属已变化，未发送缓存输出。')
                    pending, ok = pages.append(pending)
                else:
                    ok = bool(pages.message) or pages.send('')
                failures = 0 if ok else failures + 1
                if failures >= 5:
                    raise End('连续五次投递失败，已停止；最后一批可能未送达。')
                delay = min(30, 2 ** failures) if failures else 1.5
        except End as exc:
            notice = str(exc)
        except Exception:
            LOG.exception('Terminal stream ended unexpectedly for #%s', sid)
            notice = '输出源读取失败，已停止订阅。'
        finally:
            if reader:
                reader.close()
            try:
                if app._is_authorized(owner) and not app._stop_event.is_set() and not stop.is_set():
                    app._send_to_open_id_with_id(owner, 'text', {'text': f'{target_label(sid)}：{notice}'})
            finally:
                with self.lock:
                    self.active.pop(owner, None)
