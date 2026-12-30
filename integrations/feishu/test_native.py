"""Offline integration with the installed bridge sources; uses a disposable HOME."""

import fcntl
import importlib.util
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import install


_BUNDLED_RUNTIME = Path(__file__).resolve().parent / 'runtime'
_DEFAULT_BRIDGE = (
    _BUNDLED_RUNTIME
    if os.path.isdir(_BUNDLED_RUNTIME / 'bridge_lib')
    else (Path.home() / '.gemini/feishu_bridge')
)
BRIDGE = Path(os.environ.get('FEISHU_BRIDGE_SOURCE', _DEFAULT_BRIDGE))
FIRST = '11111111-1111-1111-1111-111111111111'
SECOND = FIRST.replace('1', '2')
CHILD = FIRST.replace('1', '3')


@unittest.skipUnless(
    os.path.isdir(BRIDGE / 'bridge_lib') and importlib.util.find_spec('lark_oapi') is not None,
    'Feishu bridge source (~/.gemini/feishu_bridge/bridge_lib) or lark_oapi not installed',
)
class NativeIntegration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.stack = ExitStack()
        cls.addClassCleanup(cls.stack.close)
        cls.root = Path(cls.stack.enter_context(tempfile.TemporaryDirectory()))
        cls.lib = cls.root / '.gemini/feishu_bridge/bridge_lib'
        cls.lib.mkdir(parents=True)
        for path in (BRIDGE / 'bridge_lib').glob('*.py'):
            backup = BRIDGE / '.native-bridge-backup-v1' / path.name
            if path.name not in ('native_agents.py', 'card_navigation.py', 'terminal_stream.py', 'focus_output.py', 'remote_terminal.py', 'output_scope.py', 'focus_layout.py'):
                shutil.copyfile(backup if path.name in install.UPSTREAM and backup.is_file() else path, cls.lib / path.name)
        cls.profile = cls.root / '.dsh/profiles/desktop'
        cls.profile.mkdir(parents=True)
        cls.manifest = {'dependencies': {}, 'dsh': {'profile': {'bundles': ['@deepseek-ai/dsh-base', '@deepseek-ai/dsh-web-app']}}}
        (cls.profile / 'package.json').write_text(json.dumps(cls.manifest))
        cls.install_cmd = [sys.executable, str(install.HERE / 'install.py'), '--bridge-dir', str(cls.lib.parent), '--profile-dir', str(cls.profile)]
        subprocess.run(cls.install_cmd, check=True, capture_output=True)
        cls.home = cls.root / '.codex'
        cls.stack.enter_context(patch.dict(os.environ, HOME=str(cls.root), CODEX_HOME=str(cls.home)))
        sys.path.insert(0, str(cls.lib.parent))
        cls.stack.callback(sys.path.remove, str(cls.lib.parent))
        saved_mods = {
            k: sys.modules.pop(k)
            for k in list(sys.modules)
            if k == 'bridge_lib' or k.startswith('bridge_lib.')
        }
        def _restore_bridge_mods() -> None:
            for k in list(sys.modules):
                if k == 'bridge_lib' or k.startswith('bridge_lib.'):
                    sys.modules.pop(k, None)
            sys.modules.update(saved_mods)
        cls.stack.callback(_restore_bridge_mods)
        from bridge_lib import native_agents, session_manager, terminal_ctl, transcript_view
        cls.native, cls.manager, cls.ctl, cls.tx = native_agents, session_manager, terminal_ctl, transcript_view
        for dirname in ('sessions', 'thread-writer-locks'):
            (cls.home / dirname).mkdir(parents=True)
        db = sqlite3.connect(cls.home / 'state_5.sqlite')
        db.execute('CREATE TABLE threads (id,rollout_path)')
        for thread in (FIRST, SECOND, CHILD):
            log = cls.home / 'sessions' / f'rollout-test-{thread}.jsonl'
            rows = [{'type': 'session_meta', 'payload': dict(id=thread, cwd='/same', source={'subagent': {}} if thread == CHILD else 'cli')}]
            rows.extend({'type': 'event_msg', 'payload': data} for data in [
                {'type': 'task_started'},
                {'type': 'item_completed', 'item': {'type': 'UserMessage', 'content': [{'type': 'text', 'text': 'question ' + thread[-1]}]}},
                {'type': 'item_completed', 'item': {'type': 'AgentMessage', 'phase': 'commentary', 'content': [{'type': 'Text', 'text': 'public plan'}]}},
                {'type': 'item_completed', 'item': {'type': 'Reasoning', 'raw_content': 'private reasoning'}},
                {'type': 'item_completed', 'item': {'type': 'CommandExecution', 'aggregated_output': 'private output'}},
                {'type': 'agent_message', 'phase': 'commentary', 'message': 'public update'},
                {'type': 'item_completed', 'item': {'type': 'AgentMessage', 'phase': 'final_answer', 'content': [{'type': 'Text', 'text': 'result sk-secret1234567890123456789'}]}},
                {'type': 'task_complete'},
            ])
            log.write_text(''.join(json.dumps(row) + '\n' for row in rows))
            db.execute('INSERT INTO threads VALUES (?, ?)', (thread, str(log)))
            lock = cls.stack.enter_context((cls.home / 'thread-writer-locks' / (thread + '.lock')).open('wb'))
            fcntl.flock(lock, fcntl.LOCK_EX)
        db.commit()
        db.close()

    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        for name, result in [('discover_agy_processes', []), ('list_tmux_panes', []), ('list_iterm_sessions', ([], '')),
                             ('_scan_cli_log_confirmations', {})]:
            stack.enter_context(patch.object(self.manager, name, return_value=result))
        self.dsh = stack.enter_context(patch.object(self.native, '_dsh', side_effect=self.fake_dsh))
        self.term = stack.enter_context(patch.object(self.ctl, 'capture_tmux_tail', side_effect=AssertionError('terminal fallback')))
        self.sessions = self.manager.SessionManager()

    def fake_dsh(self, request):
        item = dict(id='session-' + FIRST, cwd='/same', status='running')
        if request['op'] == 'list':
            return [item]
        self.assertEqual(request['id'], item['id'])
        if request['op'] == 'view':
            return dict(item, events=[['user', 'dsh question', 0], ['reply', 'dsh plan', 0], ['tool', 'read', 0],
                                      ['reply', 'dsh update', 0], ['tool', 'check', 0], ['reply', 'public answer', 0]])
        return {'accepted': request['op'] in ('send', 'stop')}

    def test_session_routing(self):
        rows = {item['session_key']: item for item in self.sessions.get_active_sessions()}
        self.assertEqual(set(rows), {'codex:' + FIRST, 'codex:' + SECOND, 'deepseek:session-' + FIRST})
        self.assertIsNone(self.sessions.match_session_for_notice(cwd='/same', refresh_if_miss=False))
        records = self.manager.SessionManager().get_active_sessions()
        self.assertEqual({item['session_key']: item['short_id'] for item in records}, {key: item['short_id'] for key, item in rows.items()})
        for key, row in rows.items():
            self.assertFalse(row['tty'] or row['tmux_pane'] or row['iterm_session_id'])
            self.assertEqual(self.sessions.refresh_session_live(row['short_id'])['status'], row['status'])
            progress = self.tx.extract_agent_progress_snapshot(key)
            self.assertTrue(progress['has_transcript'])
            tail = self.sessions.fetch_live_tail(row)[1]
            if key.startswith('codex:'):
                self.assertEqual(progress['public_updates'], ['public plan', 'public update'])
                self.assertIn('result', progress['reply_full'])
                self.assertIn('[REDACTED]', tail)
                self.assertIn('CommandExecution', tail)
                self.assertNotIn('private', tail)
                self.assertNotIn('secret', json.dumps(progress))
            else:
                self.assertEqual(progress['public_updates'], ['dsh plan', 'dsh update'])
                self.assertEqual(progress['reply_full'], 'public answer')
            for fn in [self.ctl.send_approve, self.ctl.send_reject]:
                self.assertFalse(fn(dict(row, tmux_pane='%1'))[0])
        with patch.object(self.native.subprocess, 'run', return_value=MagicMock(returncode=0)) as queue:
            self.assertTrue(self.ctl.send_text_and_enter(rows['codex:' + SECOND], '--flag\nhello')[0])
            self.assertEqual(queue.call_args.args[0][1:], ['queue', '--thread', SECOND, '--message=--flag\nhello'])
            self.assertFalse(self.ctl.send_text_and_enter(dict(rows['codex:' + SECOND], conversation_id='codex:' + FIRST), 'no')[0])
            self.assertEqual(queue.call_count, 1)
        deep = rows['deepseek:session-' + FIRST]
        self.assertTrue(self.ctl.send_interrupt(deep)[0])
        self.dsh.side_effect = OSError
        self.assertFalse(self.ctl.send_text_and_enter(deep, 'no')[0])
        self.assertIsNone(self.sessions.get_session_by_id(deep['short_id']))

    def test_bounded_history_and_partial_append(self):
        native = self.native
        path = self.root / 'bounded.jsonl'
        def event(payload):
            return (json.dumps(dict(type='event_msg', payload=payload)) + '\n').encode()
        path.write_bytes(b' ' * (native.WINDOW + 1024) + b'\n' + event(dict(type='agent_message', message='still visible')))
        turns, status = native._codex_tail(path, path.stat())
        self.assertEqual(status, 'running')
        self.assertEqual(turns[0]['assistant_reply'], 'still visible')
        self.assertFalse(turns[0]['user_prompt'])
        raw = event(dict(type='user_message', message='split append'))
        with path.open('ab') as stream:
            stream.write(raw[:-4]); stream.flush()
            self.assertEqual(len(native._codex_tail(path, path.stat())[0]), 1)
            stream.write(raw[-4:] + event(dict(type='task_complete')))
        turns, status = native._codex_tail(path, path.stat())
        self.assertEqual(status, 'idle')
        self.assertEqual(turns[-1]['user_prompt'], 'split append')

    def test_codex_interrupt_requires_current_turn_and_server_ack(self):
        proxy = self.root / 'fake-codex'
        trace = self.root / 'rpc.jsonl'
        proxy.write_text(f'#!{sys.executable}\n' + '''import json, os, sys
for line in sys.stdin:
    request = json.loads(line)
    with open(os.environ['TRACE'], 'a') as log:
        log.write(line)
    if 'id' not in request:
        continue
    result = {'data': [{'id': 'turn-1', 'status': os.environ['TURN_STATUS']}]} if request['method'] == 'thread/turns/list' else {}
    if request['method'] == 'turn/interrupt' and os.environ.get('REJECT') == '1':
        print(json.dumps({'id':request['id'], 'error':{}}), flush=True)
    else:
        print(json.dumps({'id':request['id'], 'result':result}), flush=True)
''')
        proxy.chmod(0o700)
        session = next(item for item in self.sessions.get_active_sessions() if item['session_key'] == 'codex:' + FIRST)
        with patch.object(self.native, '_codex_bin', return_value=str(proxy)), patch.dict(os.environ, TRACE=str(trace), TURN_STATUS='completed'):
            self.assertFalse(self.ctl.send_interrupt(session)[0])
            self.assertNotIn('turn/interrupt', trace.read_text())
            os.environ['TURN_STATUS'] = 'inProgress'
            self.assertTrue(self.ctl.send_interrupt(session)[0])
            self.assertEqual(json.loads(trace.read_text().splitlines()[-1])['params'], {'threadId': FIRST, 'turnId': 'turn-1'})
            os.environ['REJECT'] = '1'
            self.assertFalse(self.ctl.send_interrupt(session)[0])

    def test_feishu_input(self):
        from bridge_lib.daemon import FeishuBridgeApp
        from bridge_lib.env_config import BridgeConfig
        config = str(self.root / 'example.json')
        BridgeConfig(app_id='test', app_secret='test', allowed_open_ids=['owner'], owner_chat_id='chat').save(config)
        app = FeishuBridgeApp(config_path=config)
        app.sessions = self.sessions
        app._watch_enabled = False
        app._emit_cockpit_bottom = MagicMock(return_value=(True, 'message'))
        app._reply_text = MagicMock()
        app._patch_cockpit_in_place = MagicMock(return_value=(True, 'message'))
        app._get_global_ops_snapshot = MagicMock(return_value={})
        rows = app.sessions.get_active_sessions()
        deep = next(row for row in rows if row['provider'] == 'deepseek')
        codex = next(row for row in rows if row['session_key'] == 'codex:' + SECOND)
        with patch.object(self.native.subprocess, 'run', return_value=MagicMock(returncode=0)) as queue:
            def message(user, text):
                app._handle_message_async(user, 'chat', 'm', 'text', text)
            message('stranger', f"/send #{codex['short_id']} denied")
            self.assertFalse(queue.called)
            message('owner', '/list')
            card = json.dumps(app._emit_cockpit_bottom.call_args.kwargs['card'])
            self.assertIn('Codex', card)
            self.assertIn('DeepSeek', card)
            message('owner', f"/send #{codex['short_id']} only here")
            self.assertEqual(queue.call_args.args[0][-3:], ['--thread', SECOND, '--message=only here'])
            app._handle_card_action_async('owner', 'chat', 'm', dict(cmd='use', sid=deep['short_id']))
            message('owner', 'follow up')
            self.assertTrue(any(call.args[0] == {'op': 'send', 'id': 'session-' + FIRST, 'text': 'follow up'} for call in self.dsh.call_args_list))
            app._handle_card_action_async('owner', 'chat', 'm', dict(cmd='stop', sid=deep['short_id']))
            self.assertTrue(any(call.args[0]['op'] == 'stop' for call in self.dsh.call_args_list))
            app._handle_card_action_async('owner', 'chat', 'm', dict(cmd='ok', sid=codex['short_id']))
            self.assertEqual(queue.call_count, 1)

    def test_card_navigation_callback(self):
        import lark_oapi as lark
        from lark_oapi.core.json import JSON
        from bridge_lib.daemon import FeishuBridgeApp
        from bridge_lib.env_config import BridgeConfig
        config = str(self.root / 'navigation.json')
        BridgeConfig(app_id='test', app_secret='test', allowed_open_ids=['owner'], owner_chat_id='chat').save(config)
        app = FeishuBridgeApp(config_path=config)
        app.sessions = self.sessions
        app._watch_enabled = False
        app._patch_card = MagicMock(return_value=True)
        app._emit_cockpit_bottom = MagicMock(side_effect=AssertionError('unexpected new message'))
        app._get_global_ops_snapshot = MagicMock(return_value={})
        rows = self.sessions.get_active_sessions()
        first, second = [row['short_id'] for row in rows if row['provider'] == 'codex']
        deep = next(row['short_id'] for row in rows if row['provider'] == 'deepseek')
        agy = dict(short_id=51, session_key='iterm:test', project='AGY test', status='idle', active=True)
        self.sessions._sessions[51] = agy
        handler = lark.EventDispatcherHandler.builder('', '').register_p2_card_action_trigger(app.on_card_action).build()
        pending = []
        def callback(cmd, tab='focus', user='owner', sid=None, option=None, options=None):
            value = {'cmd': cmd, 'tab': tab, 'patch': 1}
            if sid is not None:
                value['sid'] = sid
            action = {'value': value, 'tag': 'select_static' if cmd == 'switch_select' else 'button'}
            if option is not None:
                action['option'] = option
            if options is not None:
                action['options'] = options
            event = {'schema': '2.0', 'header': {'event_type': 'card.action.trigger'},
                     'event': {'action': action, 'operator': {'open_id': user},
                               'context': {'open_message_id': 'clicked', 'open_chat_id': 'chat'}}}
            return json.loads(JSON.marshal(handler._do_without_validation(json.dumps(event).encode())))
        with patch.object(app._executor, 'submit', side_effect=lambda fn, *args: pending.append((fn, args))):
            def assert_navigation(reply, expected):
                self.assertEqual(reply['card']['type'], 'raw')
                rendered = reply['card']['data']
                self.assertIn(f'#{expected} [', rendered['header']['title']['content'])
                select = next(item for element in rendered['elements'] for item in element.get('actions', []) if item['tag'] == 'select_static')
                self.assertEqual(select['initial_option'], str(expected))
                self.assertEqual(BridgeConfig.load(config).focus_by_user['owner'], expected)

            assert_navigation(callback('cockpit', sid=first), first)
            app._focus_tracker = {'short_id': first, 'card_message_id': 'clicked', 'finalized': False}
            assert_navigation(callback('switch_select', tab='ctx', options=[str(deep)]), deep)
            self.assertTrue(app._focus_tracker['finalized'])
            assert_navigation(callback('switch_select', option='51'), 51)
            assert_navigation(callback('use', sid=second), second)
            with patch.object(app.sessions, 'scan_and_refresh', side_effect=AssertionError('scan during callback')):
                assert_navigation(callback('switch_select', option={'value': str(second)}), second)
            for invalid in [dict(option='bad'), dict(options=[first, deep]), dict(option=second, options=[first]), dict(option='99999')]:
                self.assertNotIn('card', callback('switch_select', **invalid))
            self.assertNotIn('card', callback('switch_select', user='stranger', option=str(first)))
            self.assertEqual(app._get_focus_id('owner'), second)
            for fn, args in pending[:3]:
                fn(*args)
            app._patch_card.assert_not_called()
            fn, args = pending[-1]
            fn(*args)
            self.assertEqual(app._patch_card.call_args.args[0], 'clicked')
            self.assertIn(f'#{second} [', app._patch_card.call_args.args[1]['header']['title']['content'])
            self.assertFalse(app._emit_cockpit_bottom.called)
        with patch.object(self.native.subprocess, 'run', return_value=MagicMock(returncode=0)) as queue:
            app._emit_cockpit_bottom = MagicMock(return_value=(True, 'reply'))
            app._handle_message_async('owner', 'chat', 'm', 'text', 'focus verification')
            selected = next(row for row in rows if row['short_id'] == second)
            self.assertEqual(queue.call_args.args[0][-3:], ['--thread', selected['session_key'].split(':')[1], '--message=focus verification'])

    def test_switcher_on_actual_outbound_cards(self):
        from bridge_lib import card_navigation, daemon, feishu_cards as cards
        from bridge_lib.env_config import BridgeConfig
        config = str(self.root / 'outbound-navigation.json')
        BridgeConfig(allowed_open_ids=['owner']).save(config)
        app = daemon.FeishuBridgeApp(config_path=config)
        app.sessions = MagicMock()
        rows = [dict(short_id=sid, project=project, status='running', screen_snippet='UNWATCHED_OUTPUT')
                for sid, project in [(17, 'AGY'), (24, 'Codex'), (31, 'DeepSeek')]]
        app.sessions.list_cached_active_sessions.return_value = rows
        app._api_client = MagicMock()
        messages = app._api_client.im.v1.message
        summary = cards.build_away_summary_card([dict(short_id=17, project='AGY')])

        def menu(request):
            card = json.loads(request.request_body.content)
            select, = [action for el in card['elements'] for action in el.get('actions', [])
                       if action.get('value', {}).get('cmd') == 'switch_select']
            self.assertEqual([option['value'] for option in select['options']], ['17', '24', '31'])
            self.assertNotIn('UNWATCHED_OUTPUT', json.dumps(select))
            return select

        self.assertTrue(app._send_to_owner('interactive', summary))
        selected = menu(messages.create.call_args.args[0])
        self.assertNotIn('initial_option', selected)
        self.assertNotIn('switch_select', json.dumps(summary))
        self.assertIsNone(app._get_focus_id('owner'))
        app._send_to_chat('chat', 'interactive', cards.build_away_mode_card({}))
        menu(messages.create.call_args.args[0])
        app._reply_message_raw('summary', 'interactive', cards.build_help_card(None))
        menu(messages.reply.call_args.args[0])
        app._send_to_open_id_with_id('owner', 'interactive', cards.build_approval_alert_card({'short_id': 17}))
        menu(messages.create.call_args.args[0])
        for card in (summary, cards.build_system_notice_card({}), cards.build_stop_done_card({'session': rows[0]}, None),
                     cards.build_remote_control_card({}), *(cards.build_cockpit_card(tab=tab, sessions=rows,
                         selected_session=rows[0], focus_id=17) for tab in ('global', 'live', 'focus', 'ctx', 'raw', 'ops'))):
            self.assertTrue(app._patch_card('summary', card))
            menu(messages.patch.call_args.args[0])
        app.sessions.scan_and_refresh.assert_not_called(); app.sessions.fetch_live_tail.assert_not_called()

        with patch.object(app._executor, 'submit'):
            response = card_navigation.respond(app, 'owner', 'chat', 'summary',
                MagicMock(option=selected['options'][1]['value'], options=[]), selected['value'])
            self.assertIsNotNone(response.card)
            self.assertEqual(app._get_focus_id('owner'), 24)
            self.assertEqual(app._cockpit_state['message_id'], 'summary')
        app.sessions.list_cached_active_sessions.reset_mock()
        app._send_to_chat('chat', 'text', {'text': 'plain'})
        self.assertEqual(json.loads(messages.create.call_args.args[0].request_body.content), {'text': 'plain'})
        app.sessions.list_cached_active_sessions.assert_not_called()

    def test_switcher_empty_single_and_subscription_navigation(self):
        from bridge_lib import card_navigation, terminal_stream
        app = MagicMock()
        base = {'elements': [{'tag': 'markdown', 'content': 'summary'}]}
        app.sessions.list_cached_active_sessions.return_value = []
        empty = card_navigation.with_switcher(app, base)
        self.assertTrue(empty['elements'][-1]['actions'][0]['value']['cli_list'])
        self.assertIs(card_navigation.with_switcher(app, empty), empty)
        rows = [dict(short_id=24, project='Codex', status='running')]
        app.sessions.list_cached_active_sessions.return_value = rows
        page = terminal_stream.RollingCard(app, 'owner', 3, '日志')
        app._send_to_open_id_with_id.return_value = True, 'stream-card'
        self.assertTrue(page.send('subscribed'))
        select = app._send_to_open_id_with_id.call_args.args[2]['elements'][-1]['actions'][0]
        self.assertEqual([opt['value'] for opt in select['options']], ['24'])
        reply = card_navigation.respond(app, 'owner', 'chat', 'stream-card', MagicMock(option='24', options=[]), select['value'])
        self.assertIsNone(reply.card)
        app._executor.submit.assert_called_once_with(app._dispatch_command_text, 'owner', 'chat', 'stream-card', '/use #24')
        self.assertTrue(page.send('still subscribed'))
        self.assertEqual(app._patch_card.call_args.args[0], 'stream-card')
        self.assertEqual(page.sid, 3)

        from bridge_lib.feishu_cards import build_away_summary_card
        app.sessions.list_cached_active_sessions.return_value = [dict(short_id=sid, project='实验' * 14) for sid in range(1, 41)]
        summary = build_away_summary_card([dict(short_id=sid, outcome='结果' * 180) for sid in range(1, 11)])
        large = card_navigation.with_switcher(app, summary)
        self.assertLessEqual(len(large['elements']), 44)
        self.assertLessEqual(len(json.dumps(large, ensure_ascii=False).encode()), 26000)
        actions = [action for element in large['elements'] for action in element.get('actions', [])]
        select, = [action for action in actions if action['tag'] == 'select_static']
        self.assertEqual(len(select['options']), 25)
        self.assertTrue(any(action['value'].get('cli_list') for action in actions))
        self.assertTrue(any(action['value'].get('cmd') == 'away_exit' for action in actions))

    def test_stream_keeps_one_card_even_after_overflow_and_retry(self):
        from bridge_lib import terminal_stream as stream
        app = MagicMock()
        app._send_to_open_id_with_id.side_effect = [(False, ''), (True, 'p1')]
        pages = stream.RollingCard(app, 'owner', 24, '日志')
        self.assertEqual(pages.append('abc'), ('abc', False))
        self.assertEqual(pages.append('abc'), ('', True))
        self.assertEqual(*(call.kwargs['request_uuid'] for call in app._send_to_open_id_with_id.call_args_list))
        more = 'x' * (stream.PAGE * 100) + 'last'
        app._patch_card.side_effect = [False, True, True]
        self.assertEqual(pages.append(more), (more, False))
        self.assertEqual(pages.text, 'abc')
        self.assertEqual(pages.append(more), ('', True))
        self.assertEqual(pages.text, more[-stream.PAGE:])
        self.assertEqual(pages.append('next'), ('', True))
        self.assertEqual(pages.text, (more + 'next')[-stream.PAGE:])
        self.assertEqual({call.args[0] for call in app._patch_card.call_args_list}, {'p1'})
        self.assertEqual(app._send_to_open_id_with_id.call_count, 2)
        app._send_to_chat_with_id.assert_not_called()

    def test_stream_file_cursor_and_public_codex_events(self):
        from bridge_lib import terminal_stream as stream
        secret = 'sk-secret1234567890123456789'
        with tempfile.TemporaryDirectory() as dirname:
            path = Path(dirname) / 'log'
            path.write_bytes(b'old text\npartial')
            source = stream.FileSource(path)
            self.addCleanup(source.close)
            with path.open('ab', buffering=0) as writer:
                writer.write(b' hidden\nnew ' + '进'.encode()[:1])
                self.assertEqual(source.read(), '')
                writer.write('进度'.encode()[1:] + (' ' + secret + '\n').encode())
                self.assertEqual(source.read(), 'new 进度 [REDACTED]')
                self.assertEqual(source.read(), '')
            path.write_bytes(b'')
            with self.assertRaises(stream.End):
                source.read()
            row = next(item for item in self.sessions.get_active_sessions() if item['session_key'] == 'codex:' + FIRST)
            source = stream.source(MagicMock(), row)
            self.addCleanup(source.close)
            self.assertEqual(source.read(), '')
            with source.path.open('ab') as writer:
                for typ, obj in [('response_item', {'type': 'function_call_output', 'output': 'private'}),
                                 ('event_msg', {'type': 'item_completed', 'item': {'type': 'Reasoning', 'raw_content': 'private'}}),
                                 ('event_msg', {'type': 'agent_message', 'message': 'public progress ' + secret})]:
                    writer.write((json.dumps({'type': typ, 'payload': obj}) + '\n').encode())
            self.assertEqual(source.read(), 'Agent：public progress [REDACTED]')

    def test_stream_sampling_and_terminal_identity(self):
        from bridge_lib import terminal_stream as stream
        row = dict(pid=4321, tty='/dev/ttys024', session_key='iterm:test', iterm_session_id='test')
        app = MagicMock()
        app.sessions.fetch_live_tail.side_effect = [(True, 'one\ntwo'), (True, 'two\nthree'), (True, 'two\nthree')]
        with patch.object(stream.terminal_ctl, '_run_cmd', side_effect=[(0, 'ttys024 8 8 agy', ''), (0, '', '')]):
            source = stream.source(app, row)
        self.assertIn('采样', source.label)
        self.assertEqual([source.read(), source.read()], ['three', ''])
        with patch.object(stream.terminal_ctl, '_run_cmd', return_value=(0, 'ttys024 8 9 agy', '')):
            with self.assertRaises(stream.End):
                stream.source(app, row)
        with patch.object(stream.terminal_ctl, 'list_iterm_sessions', return_value=([{'tty': '/dev/ttys024', 'unique_id': 'uid'}], 'another')), patch.object(stream.terminal_ctl, '_run_cmd') as lookup:
            lookup.return_value = (0, '4321 4321 4321 codex', '')
            self.assertEqual(stream.explicit_terminal('/dev/ttys024')['session_key'], 'iterm:uid')
            lookup.return_value = (0, '4321 4321 7 codex', '')
            with self.assertRaises(stream.End):
                stream.explicit_terminal('ttys024')

    def test_worker_keeps_idle_session_streaming(self):
        from bridge_lib import terminal_stream as stream
        row = dict(short_id=17, session_key='codex:' + FIRST, provider='codex', status='idle')
        app = MagicMock()
        app._stop_event.is_set.return_value = False
        app.sessions.get_session_by_id.return_value = row
        reader, stop = MagicMock(), MagicMock()
        reader.label = '测试'
        reader.read.side_effect = ['', 'first line', 'second line']
        app._send_to_open_id_with_id.return_value = True, 'page'
        stop.wait.side_effect = [False, False, False, True]
        stop.is_set.return_value = False
        tracker = stream.Streams(app)
        with patch.object(stream, 'source', return_value=reader):
            tracker.run('owner', row, stop)
        last = app._patch_card.call_args.args[1]
        self.assertIn('first line\nsecond line', last['elements'][0]['content'])
        self.assertIn('停止', app._send_to_open_id_with_id.call_args.args[2]['text'])
        self.assertNotIn('owner', tracker.active)
        app._send_to_chat_with_id.assert_not_called()

    def test_stream_command_authorization_and_stop(self):
        from bridge_lib.daemon import FeishuBridgeApp
        from bridge_lib.env_config import BridgeConfig
        from bridge_lib import terminal_stream as stream
        config = str(self.root / 'stream-auth.json')
        BridgeConfig(app_id='test', app_secret='test', allowed_open_ids=['owner']).save(config)
        app = FeishuBridgeApp(config_path=config)
        app.sessions = self.sessions
        app._reply_text = MagicMock()
        row = self.sessions.get_active_sessions()[0]
        sid = row['short_id']
        with patch.object(stream.threading, 'Thread') as worker:
            app._handle_message_async('stranger', 'chat', 'm', 'text', f'/term #{sid}')
            worker.assert_not_called()
            app._handle_message_async('owner', 'chat', 'm', 'text', f'/term #{sid}')
            worker.return_value.start.assert_called_once()
            self.assertEqual(worker.call_args.kwargs['args'][1]['session_key'], row['session_key'])
            app._handle_message_async('owner', 'chat', 'm', 'text', '/term off')
            self.assertTrue(app._terminal_streams.active['owner'][1].is_set())

    def test_focus_feed_accepts_only_selected_public_output(self):
        from bridge_lib import focus_output as focus
        with patch.object(focus.threading, 'Thread'):
            feed = focus.CodexFeed(FIRST)
        def event(thread, method, **fields):
            feed.event(dict(method=method, params=dict(threadId=thread, **fields)))
        event(FIRST, 'item/commandExecution/outputDelta', itemId='cmd', delta='still ')
        event(FIRST, 'item/commandExecution/outputDelta', itemId='cmd', delta='running')
        self.assertEqual(feed.snapshot()[0], 'still running')
        event(SECOND, 'item/commandExecution/outputDelta', itemId='cmd', delta='wrong thread')
        event(FIRST, 'item/reasoning/textDelta', itemId='private', delta='not for card')
        event(FIRST, 'item/agentMessage/delta', itemId='reply', delta='progress')
        event(FIRST, 'item/completed', item={'id': 'cmd', 'type': 'commandExecution', 'aggregatedOutput': 'still running'})
        self.assertEqual(feed.snapshot()[0], 'still running\nprogress')

    def test_focus_card_output_idle_switch_and_privacy(self):
        from bridge_lib import daemon, focus_output as focus
        from bridge_lib.env_config import BridgeConfig
        config = str(self.root / 'focus-layout.json')
        BridgeConfig(allowed_open_ids=['owner'], focus_by_user={'owner': 24}).save(config)
        app = daemon.FeishuBridgeApp(config_path=config)
        app.sessions = MagicMock()
        app._patch_card = MagicMock(return_value=True)
        app._watch_enabled = True
        state = dict(owner='owner', chat='chat', tab='focus', sid=24, message_id='card')
        app._cockpit_state = dict(state)
        app.sessions.get_session_by_id.return_value = dict(short_id=24, session_key='iterm:test', status='idle', conversation_id=FIRST)
        app.sessions.fetch_live_tail.return_value = True, 'step 15\nsk-secret1234567890123456789'

        def assert_layout(output, *expected):
            message, card = app._patch_card.call_args.args
            self.assertEqual(message, state['message_id'])
            slots = self.focus_slots(card)
            self.assertIn(output, slots[4])
            for value, slot in zip(expected, [*slots[:4], slots[-1]]):
                self.assertIn(value, slot)

        watcher = focus.FocusOutput(app)
        with patch.object(watcher, 'private', return_value=True), patch.object(focus.terminal_stream, 'foreground', return_value=True), \
                patch.object(daemon, 'extract_agent_progress_snapshot', return_value=dict(user_prompt='run checks',
                    turn_status='running', public_updates=['inspect', 'testing'], steps=[dict(kind='tool', text='pytest')])) as progress:
            watcher.tick(state)
            assert_layout('step 15\n[REDACTED]', 'run checks', 'inspect', 'testing', 'pytest', '等待最终结果')
            watcher.tick(state)
            app._patch_card.assert_called_once()
            watcher.next_progress_check = 0
            watcher.tick(state)
            app._patch_card.assert_called_once()
            progress.return_value.update(turn_status='done', reply_full='all passed')
            watcher.next_progress_check = 0
            watcher.tick(state)
            assert_layout('step 15', 'run checks', 'inspect', 'testing', 'pytest', 'all passed')
            app._cockpit_state = dict(state, sid=25)
            app.sessions.fetch_live_tail.return_value = True, 'old output'
            watcher.tick(state)
            self.assertEqual(app._patch_card.call_count, 2)
            app.config.focus_by_user['owner'] = 25
            app.sessions.get_session_by_id.return_value = dict(short_id=25, provider='codex', session_key='codex:' + SECOND)
            with patch.object(focus, 'CodexFeed') as factory:
                factory.return_value.snapshot.return_value = 'new output', focus.WAITING
                watcher.tick(app._cockpit_state)
                factory.assert_called_once_with(SECOND)
                assert_layout('new output', '等待同步', '暂无公开计划', '暂无新的公开进展', '暂无工具调用', '尚未收到')
                watcher.tick(dict(state, tab='ctx'))
                factory.return_value.close.assert_called_once()
        with patch.object(watcher, 'private', return_value=False):
            watcher.tick(app._cockpit_state)
            self.assertEqual(app._patch_card.call_count, 3)

        app.config.focus_by_user['owner'] = 24
        app._cockpit_state = state
        app.sessions.get_session_by_id.side_effect = [dict(short_id=24, session_key='iterm:old'), dict(short_id=24, session_key='iterm:new')]
        with patch.object(watcher, 'private', return_value=True), patch.object(focus.terminal_stream, 'foreground', return_value=True):
            watcher.tick(state)
            self.assertEqual(app._patch_card.call_count, 3)

    def focus_slots(self, card):
        expected = ['👤 下发指令', '💭 思考过程（公开计划）', '🔄 动态思考过程（公开进展）', '🔧 执行路径', '📺 实时终端输出', '🤖 最终执行结果']
        sections = [item['content'].partition('\n') for item in card['elements'] if item.get('tag') == 'markdown']
        slots = [(name.strip('*'), value) for name, _, value in sections if name.strip('*') in expected]
        self.assertEqual([name for name, _ in slots], expected)
        return [value for _, value in slots]

    def test_initial_running_and_final_focus_layout(self):
        from bridge_lib.feishu_cards import build_cockpit_card
        session = dict(short_id=24, project='demo', status='running', last_summary='previous turn')
        def render(**extra):
            return self.focus_slots(build_cockpit_card(tab='focus', sessions=[session], selected_session=session,
                                                       focus_id=24, **extra))
        initial = render(prompt_text='new instruction')
        self.assertIn('new instruction', initial[0]); self.assertIn('暂无', initial[1]); self.assertIn('暂无', initial[4])
        self.assertNotIn('previous turn', ''.join(initial))
        built = self.tx._build_turn_steps(list(enumerate([
            dict(type='PLANNER_RESPONSE', content='first plan', thinking='PRIVATE', tool_calls=[dict(name='first_tool')]),
            dict(type='PLANNER_RESPONSE', content='public update', thinking='PRIVATE', tool_calls=[dict(name='next_tool')]),
            dict(type='PLANNER_RESPONSE', content='final answer', status='DONE')])), {})
        progress = dict(built, reply_full=built['assistant_reply'])
        final = render(prompt_text='new instruction', tail_text='screen output', focus_progress=progress, is_final=True)
        self.assertIn('first plan', final[1]); self.assertIn('public update', final[2]); self.assertIn('next_tool', final[3])
        self.assertIn('screen output', final[4]); self.assertIn('final answer', final[5])
        self.assertNotIn('PRIVATE', ''.join(final)); self.assertNotIn('final answer', ''.join(final[:5]))
        running = render(focus_progress=dict(turn_status='running', reply_full='still working'))
        self.assertIn('still working', running[2]); self.assertNotIn('still working', running[5])
        session.update(status='waiting_approval', approval_hint='allow build?')
        self.assertIn('allow build?', render()[2])
        failed = render(focus_progress=dict(error_text='test failed'), is_final=True, is_error=True)
        self.assertIn('test failed', failed[5])

    def test_global_live_refresh_ignores_background_output(self):
        from bridge_lib import daemon
        from bridge_lib.env_config import BridgeConfig
        config = str(self.root / 'global-scope.json')
        BridgeConfig(allowed_open_ids=['owner'], focus_by_user={'owner': 1}).save(config)
        app = daemon.FeishuBridgeApp(config_path=config)
        rows = [dict(short_id=sid, status='running', session_key='test:'+str(sid), project=f'project-{sid}',
                     conversation_id=str(sid), title='private-title', screen_snippet=f'output-{sid}') for sid in (1, 2)]
        app._set_cockpit_state('message', dict(tab='live', sid=1, owner='owner', chat='chat'))
        app._patch_card = MagicMock(return_value=True)
        with patch.object(daemon, 'extract_agent_progress_snapshot') as extract:
            self.assertTrue(app._refresh_global_live_once(pre_sessions=rows))
            wire = json.dumps(app._patch_card.call_args.args[1]); self.assertIn('project-2', wire)
            self.assertNotIn('output-', wire); self.assertNotIn('private-title', wire)
            for index in range(20):
                rows[1].update(screen_snippet=f'changed-{index}', last_summary=str(index), approval_hint=str(index))
                app._live_global_last_patch_at = 0
                self.assertFalse(app._refresh_global_live_once(pre_sessions=rows))
            extract.assert_not_called(); app._patch_card.assert_called_once()
            app._build_cockpit_card_for_state('owner', tab='global', sessions=rows)
            self.assertEqual([call.args[0] for call in extract.call_args_list], ['1'])
            card, _ = app._build_cockpit_card_for_state('owner', tab='global', reports=rows, sessions=rows)
            wire = json.dumps(card); self.assertIn('output-1', wire); self.assertNotIn('changed-19', wire)

    def test_background_notices_and_stale_tracker_do_not_send_output(self):
        from bridge_lib import daemon, output_scope
        from bridge_lib.env_config import BridgeConfig
        config = str(self.root / 'notice-scope.json'); sid = 24
        BridgeConfig(allowed_open_ids=['owner'], focus_by_user={'owner': sid}, owner_chat_id='chat').save(config)
        app = daemon.FeishuBridgeApp(config_path=config); app.sessions = MagicMock(); app._patch_card = MagicMock()
        app._focus_output.private = MagicMock(return_value=True)
        app._set_cockpit_state('current', dict(owner='owner', chat='chat', sid=sid, tab='focus'))
        self.assertTrue(output_scope.owner_watching(app, sid)); self.assertFalse(output_scope.owner_watching(app, 25))
        app._focus_tracker = dict(short_id=25, open_id='owner', card_message_id='stale')
        self.assertFalse(app._refresh_focus_tracker_once(force_patch=True, target_msg_id='current'))
        app.sessions.get_session_by_id.assert_not_called(); app._patch_card.assert_not_called()
        info = dict(session=dict(short_id=25, project='p', screen_snippet='LEAK'), outcome='LEAK', actions_summary='LEAK')
        self.assertNotIn('LEAK', json.dumps(daemon.build_stop_done_card(output_scope.stop_notice(info), sid)))
        needle = 'UNFOLLOWED-LIVE-OUTPUT'
        evt = dict(kind='away_pending_approval', title=needle, summary=needle, details=dict(terminal_tail=needle, conv_id='foreign'))
        app.sessions.match_session_for_notice.return_value = dict(short_id=25, conversation_id='foreign')
        app._send_to_owner = MagicMock(return_value=True)
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / 'notify_test.json').write_text(json.dumps(evt))
            self.assertEqual(app._drain_notify_queue(folder), 1)
        self.assertNotIn(needle, json.dumps(app._send_to_owner.call_args.args[1]))
        app.sessions.fetch_live_tail.assert_not_called()
        app.config.allowed_open_ids.append('other'); self.assertIsNone(app._get_focus_id('other'))
        self.assertFalse(output_scope.owner_watching(app, sid))

    def test_unsubscribe_during_read_drops_pending_chunk(self):
        from bridge_lib import terminal_stream as stream
        app = MagicMock(); app._stop_event.is_set.return_value = False
        row = dict(short_id=7, provider='codex', session_key='codex:' + FIRST)
        app.sessions.get_session_by_id.return_value = row
        reader, stop = MagicMock(), MagicMock(); stop.is_set.return_value = False
        stop.wait.return_value = False
        def cancel():
            stop.is_set.return_value = True
            return 'NEVER-TRANSMIT'
        reader.read.side_effect = cancel
        with patch.object(stream, 'source', return_value=reader):
            stream.Streams(app).run('owner', row, stop)
        app._send_to_open_id_with_id.assert_not_called(); app._patch_card.assert_not_called()

    def test_terminal_view_rechecks_focus_before_render_and_releases_feed(self):
        from bridge_lib import remote_terminal as remote
        from bridge_lib.env_config import BridgeConfig
        config = BridgeConfig(allowed_open_ids=['owner'], focus_by_user={'owner': 24})
        row = dict(short_id=24, provider='codex', session_key='codex:' + FIRST, conversation_id='codex:' + FIRST)
        with patch.object(remote.BridgeConfig, 'load', return_value=config), patch.object(remote, 'active_row', return_value=row), \
                patch.object(remote.focus_output, 'CodexFeed') as factory, patch('builtins.print') as output:
            factory.return_value.snapshot.return_value = ('new output\x9b31m', remote.focus_output.WAITING)
            remote.view(None, once=True)
            self.assertIn('new output', output.call_args.args[0]); self.assertNotIn('\x9b', output.call_args.args[0])
            output.reset_mock()
            def switch():
                config.focus_by_user['owner'] = 23
                return 'stale text', remote.focus_output.WAITING
            factory.return_value.snapshot.side_effect = switch
            with self.assertRaises(remote.terminal_stream.End):
                remote.view(None, once=True)
            output.assert_not_called()
            self.assertEqual(factory.return_value.close.call_count, 2)
            config.allowed_open_ids.append('other')
            with self.assertRaises(remote.terminal_stream.End):
                remote.selected_id(config)

    def test_remote_terminal_does_not_read_reassigned_window(self):
        from bridge_lib import remote_terminal as remote
        row = dict(tty='/dev/ttys024', iterm_session_id='old', session_key='iterm:old')
        with patch.object(remote.terminal_stream, 'foreground', return_value=True), \
                patch.object(remote.terminal_ctl, 'list_iterm_sessions', return_value=([dict(unique_id='old', tty='/dev/ttys023')], 'old')), \
                patch.object(remote.terminal_ctl, 'get_iterm_session_tail') as capture:
            with self.assertRaises(remote.terminal_stream.End):
                remote.sample(row)
            capture.assert_not_called()

    def test_installer(self):
        def run(*extra, check=True):
            return subprocess.run(self.install_cmd + list(extra), check=check, capture_output=True, text=True)
        self.assertIn('Already installed', run().stdout)
        self.assertTrue(os.access(self.lib.parent / 'agy-focus', os.X_OK))
        path = self.lib / 'terminal_ctl.py'
        source = path.read_bytes()
        path.write_bytes(source + b'\n')
        self.assertNotEqual(run('--uninstall', check=False).returncode, 0)
        path.write_bytes(source)
        run('--uninstall')
        self.assertFalse((self.lib.parent / 'agy-focus').exists())
        self.assertEqual(json.loads((self.profile / 'package.json').read_bytes()), self.manifest)
        self.assertFalse((self.profile / 'node_modules' / install.PACKAGE).is_symlink())
        for name, expected in install.UPSTREAM.items():
            self.assertEqual(install.digest((self.lib / name).read_bytes()), expected)
        run()


if __name__ == '__main__':
    unittest.main()
