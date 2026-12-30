"""Follow the selected agent, not the frontmost terminal or the last /term subscription."""

import json
import os
import stat
import threading
import time

from lark_oapi.api.im.v1 import GetChatRequest
from websockets.sync.client import unix_connect

from . import focus_layout, native_agents, terminal_stream
from .terminal_ctl import clean_terminal_tail


LIMIT = 2200
WAITING = '已连接，等待这个 Agent 的新输出…'


class CodexFeed:
    def __init__(self, thread):
        self.thread = thread
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.text = ''
        self.status = '正在连接当前 Codex 会话…'
        self.item = None
        self.seen = {}
        self.worker = threading.Thread(target=self.listen, daemon=True, name='codex-focus-output')
        self.worker.start()

    def close(self):
        self.stop.set()

    def snapshot(self):
        with self.lock:
            return self.text, self.status

    def event(self, message):
        params = message.get('params') or {}
        if params.get('threadId') != self.thread or 'id' in message:
            return
        method = message.get('method')
        if method in ('item/commandExecution/outputDelta', 'item/agentMessage/delta', 'item/fileChange/outputDelta'):
            key, text = params.get('itemId'), params.get('delta')
        elif method == 'item/completed':
            item = params.get('item') or {}
            key = item.get('id')
            if key in self.seen:
                return
            text = {'commandExecution': item.get('aggregatedOutput'), 'agentMessage': item.get('text')}.get(item.get('type'))
        else:
            return
        if not key or not isinstance(text, str) or not text:
            return
        with self.lock:
            separator = '\n' if self.text and self.item != key else ''
            self.text = (self.text + separator + text)[-LIMIT * 3:]
            self.item = key
            self.seen[key] = True
            if len(self.seen) > 128:
                del self.seen[next(iter(self.seen))]

    def listen(self):
        while not self.stop.is_set():
            try:
                path = native_agents._codex_home() / 'app-server-control/app-server-control.sock'
                info = path.stat()
                if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                    raise ValueError('untrusted socket')
                with unix_connect(str(path), uri='ws://localhost/', open_timeout=2, close_timeout=.2, max_size=8 << 20) as sock:
                    def rpc(number, method, params):
                        sock.send(json.dumps(dict(id=number, method=method, params=params)))
                        deadline = time.monotonic() + 4
                        while not self.stop.is_set() and time.monotonic() < deadline:
                            msg = json.loads(sock.recv(timeout=max(.05, deadline - time.monotonic())))
                            if msg.get('id') == number and 'method' not in msg:
                                return msg.get('result') or {}
                            if number == 3:
                                self.event(msg)
                        raise TimeoutError

                    if not rpc(1, 'initialize', {'clientInfo': {'name': 'feishu_focus', 'version': '1'},
                                                 'capabilities': {'experimentalApi': True}}):
                        raise ValueError('initialize failed')
                    sock.send('{"method":"initialized","params":{}}')
                    if self.thread not in rpc(2, 'thread/loaded/list', {'limit': 1000}).get('data', []):
                        raise ValueError('thread not loaded')
                    resolved = native_agents._rollout(self.thread)
                    if not resolved or self.stop.is_set():
                        raise ValueError('no active writer')
                    joined = rpc(3, 'thread/resume', {'threadId': self.thread, 'path': str(resolved[0]), 'excludeTurns': True})
                    if (joined.get('thread') or {}).get('id') != self.thread:
                        raise ValueError('thread mismatch')
                    with self.lock:
                        self.status = WAITING
                    while not self.stop.is_set():
                        try:
                            self.event(json.loads(sock.recv(timeout=.5)))
                        except TimeoutError:
                            pass
            except Exception:
                with self.lock:
                    self.status = '实时连接暂不可用，正在重试。'
                self.stop.wait(4)


class FocusOutput:
    def __init__(self, app):
        self.app = app
        self.key = self.feed = self.last = None
        self.next_progress_check = 0
        self.chats = {}

    def reset(self):
        if self.feed:
            self.feed.close()
        self.key = self.feed = self.last = None

    def private(self, chat):
        now = time.monotonic()
        if chat not in self.chats or self.chats[chat][1] <= now:
            if len(self.chats) >= 64:
                self.chats.clear()
            try:
                response = self.app._api_client.im.v1.chat.get(GetChatRequest.builder().chat_id(chat).build())
                valid = response.success() and response.data.chat_mode == 'p2p'
            except Exception:
                valid = False
            self.chats[chat] = valid, now + (600 if valid else 30)
        return self.chats[chat][0]

    def selected(self, state):
        app = self.app
        if not state or state.get('tab') != 'focus' or not app._watch_enabled:
            return False
        owner = state.get('owner')
        return bool(owner and state.get('chat') and state.get('message_id') and state.get('sid')
                    and app._is_authorized(owner) and app._get_focus_id(owner) == state['sid'])

    def tick(self, state):
        app = self.app
        if not self.selected(state) or not self.private(state['chat']):
            self.reset()
            return False
        sid, owner, message = state['sid'], state['owner'], state['message_id']
        row = app.sessions.get_session_by_id(sid, refresh=False)
        if not row:
            self.reset()
            return False
        key = (owner, state['chat'], message, sid, terminal_stream.identity(row))
        if self.key != key:
            self.reset()
            self.key = key
            if row.get('provider') == 'codex':
                self.feed = CodexFeed(row['session_key'].removeprefix('codex:'))
        if self.feed:
            text, status = self.feed.snapshot()
            label = 'Codex 实时事件'
        else:
            external = native_agents.external(row)
            ok, text = app.sessions.fetch_live_tail(row, max_lines=40) if external or terminal_stream.foreground(row) else (False, '')
            status = '等待新输出…' if ok else '无法确认输出源；未读取其他窗口。'
            label = '公开进展采样' if external else '终端画面采样'
            if not ok:
                text = ''
        text = clean_terminal_tail(text, max_lines=40, strip_chrome=False)[-LIMIT:]
        signature = (state.get('updated_at'), text, status, row.get('status'), row.get('approval_hint'), row.get('last_summary'))
        now = time.monotonic()
        if self.last and self.last[0] == signature and now < self.next_progress_check:
            return True
        shown = text if text and status == WAITING else '\n'.join(filter(None, (text, status if not text or self.feed else '')))
        output_md = (f'{label}\n```text\n' + shown.replace('```', "'''")
                     + f'\n```\n已 SSH 登录这台 Mac？运行 `~/.gemini/feishu_bridge/agy-focus {sid}` 只读查看。')
        card, _ = app._build_cockpit_card_for_state(owner, tab='focus', sid=sid, selected_session=row,
                                                   focus_output_md=output_md, tail_text='', fetch_tail=False)
        public_sections = tuple(item['content'] for item in card['elements'] if item.get('tag') == 'markdown'
                                and item['content'].split('\n', 1)[0].strip('*') in focus_layout.HEADINGS)
        signature = (signature, public_sections)
        self.next_progress_check = now + 4
        if self.last == signature:
            return True
        with app._cockpit_lock:
            current = dict(app._cockpit_state or {})
        if (all(current.get(field) == state.get(field) for field in ('owner', 'chat', 'message_id', 'sid', 'tab', 'updated_at'))
                and self.selected(current) and terminal_stream.identity(app.sessions.get_session_by_id(sid, refresh=False) or {}) == key[-1]
                and (not text or native_agents.external(row) or terminal_stream.foreground(row)) and app._patch_card(message, card)):
            self.last = signature
        return True
