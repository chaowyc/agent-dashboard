"""Install the native-provider extension into a known Feishu bridge revision."""

from __future__ import annotations

import argparse
try:
    import fcntl
except ImportError:  # pragma: no cover - Windows compatibility guard
    fcntl = None  # type: ignore[assignment]
import hashlib
import json
import os
import stat
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path


HERE = Path(__file__).resolve().parent
PACKAGE = '@local/feishu-native-bridge'
PREVIOUS = {
    'daemon.py': '08083425a442b2185b99e48498bfceba1b92b0da1aa7428059f2d018d09a8fe6',
    'feishu_cards.py': 'f688c9e1e28d67ac8940944ce8666a9c606a405ed1dea12146f8c1658b585b9f',
}
LEGACY_UPSTREAM = {
    'terminal_ctl.py': {'ef7726302c73de3e1f3c2255a3a7f72ddb0f4b683642b051bf9051fade283407'},
    'daemon.py': {'e2843074ed15a23af14a75f43ce8439c83e26ad7810b6dfc536b082b07e45546'},
}
UPSTREAM = {
    'terminal_ctl.py': '35a24c1b8886342041579b31ab060a1745e7d2f08b096e6f0eb6719b70e420ed',
    'session_manager.py': '6f0c45e46703d29f3a5255f59e7fb67bed2e8290cce3de22bd80b8c50aaf2661',
    'daemon.py': 'f14cf3b2f95838900a9cc718fd6cf016075754ccd78ba91961b9e37764551d99',
    'transcript_view.py': '57d221165249ec838e002144c5fafa1e4035e82548f3c4fafa27cac0b2780f1d',
    'feishu_cards.py': 'fb6e0344b0a71b7281ef62636defeb9e6aaf465fc5abd8d1a371bb8d358dbacf',
}


def replace(source, before, after, count=1):
    if source.count(before) != count:
        raise ValueError('bridge hook no longer matches upstream: ' + before[:72])
    return source.replace(before, after)


def attach(filename, original):
    future = 'from __future__ import annotations\n'
    source = replace(original.decode(), future, future + '\nfrom . import native_agents\n')
    if filename == 'terminal_ctl.py':
        for api, op, args in [('send_text_and_enter', 'send', ', text'), ('send_approve', 'approve', ''),
                              ('send_reject', 'reject', ''), ('send_interrupt', 'stop', '')]:
            doc = source.index('"""', source.index('def ' + api + '('))
            pos = source.index('\n', source.index('"""', doc + 3)) + 1
            source = source[:pos] + f"    if native_agents.external(session):\n        return native_agents.action(session, '{op}'{args})\n" + source[pos:]
    elif filename == 'session_manager.py':
        marker = '        log_confirmations = _scan_cli_log_confirmations(active_cids)'
        source = replace(source, marker, '        native_sessions = native_agents.discover()\n' + marker)
        marker = '            # Mark disappeared sessions inactive'
        source = replace(source, marker, '''            for rec in native_sessions:
                key = rec['session_key']
                if key not in self._key_to_id:
                    registry_dirty = True
                sid = self._assign_id_locked(key)
                seen_ids.add(sid)
                rec.update(short_id=sid, updated_at=now)
                self._sessions[sid] = rec
                self._save_session_locked(rec)

''' + marker)
        marker = '        ok_t, raw_tail = self.fetch_live_tail(rec, max_lines=35)'
        source = replace(source, marker, '        if native_agents.external(rec):\n            return rec\n' + marker)
        marker = '        tmux_pane = str(session.get("tmux_pane") or "").strip()'
        source = replace(source, marker, '        if native_agents.external(session):\n            return native_agents.tail(session, max_lines)\n' + marker)
        active = 'active_recs = [r for r in self._sessions.values() if r.get("active")]'
        source = replace(source, active, active[:-1] + ' and not native_agents.external(r)]', 2)
    elif filename == 'transcript_view.py':
        marker = '    last_any_content = ""'
        source = replace(source, marker, marker + '\n    public_updates = []')
        marker = '                last_any_content = content_txt'
        source = replace(source, marker, '''                if last_any_content != content_txt:
                    native_agents.remember_update(public_updates, last_any_content)
                if tcs:
                    native_agents.remember_update(public_updates, content_txt)
''' + marker)
        marker = '        "assistant_reply": assistant_reply,'
        source = replace(source, marker, marker + '\n        "public_updates": public_updates,')
        marker = '        "assistant_reply": sel_built["assistant_reply"],'
        source = replace(source, marker, marker + '\n        "public_updates": sel_built["public_updates"],')
        marker = '        "reply_full": reply_clipped,'
        source = replace(source, marker, marker + '\n        "public_updates": list(st.get("public_updates") or []),')
        marker = '    tp_path, full_path = resolve_transcript_paths('
        source = replace(source, marker, '''    if (conversation_id or '').partition(':')[0] in native_agents.PROVIDERS:
        return native_agents.view(conversation_id, target_turn, page_start, page_size)
''' + marker)
    elif filename == 'daemon.py':
        source = replace(source, 'from . import native_agents\n', 'from . import card_navigation, focus_output, native_agents, output_scope, terminal_stream\n')
        source = replace(source, 'json.dumps(content_dict, ensure_ascii=False)',
                         'json.dumps(card_navigation.with_switcher(self, content_dict, msg_type), ensure_ascii=False)', 4)
        source = replace(source, 'json.dumps(card_dict, ensure_ascii=False)',
                         'json.dumps(card_navigation.with_switcher(self, card_dict), ensure_ascii=False)')
        marker = '        fetch_tail: bool = True,\n'
        source = replace(source, marker, marker + '        focus_output_md: str = "",\n')
        marker = '            focus_progress=prog_val,\n'
        source = replace(source, marker, marker + '            focus_output_md=focus_output_md,\n')
        marker = '        self._stop_event = threading.Event()'
        source = replace(source, marker, marker + '\n        self._terminal_streams = terminal_stream.Streams(self)\n        self._focus_output = focus_output.FocusOutput(self)')
        marker = '                "turn": meta.get("turn"),'
        source = replace(source, marker, '                "owner": meta.get("owner"),\n                "chat": meta.get("chat"),\n' + marker)
        marker = '        meta = {\n            "tab": active_tab,'
        source = replace(source, marker, marker + '\n            "owner": open_id,')
        source = replace(source, 'self._set_cockpit_state(msg_id, meta)', 'self._set_cockpit_state(msg_id, dict(meta, chat=target_chat))')
        source = replace(source, 'self._set_cockpit_state(message_id, meta)', 'self._set_cockpit_state(message_id, dict(meta, chat=chat_id))')
        marker = '''                    if cur_c and msgs_since < 2 and cur_tab == "live":
                        self._refresh_global_live_once(force_patch=False)
                    else:
                        self._refresh_focus_tracker_once(force_patch=False)'''
        source = replace(source, marker, '''                    if not self._focus_output.tick(cur_c) and cur_c and msgs_since < 2 and cur_tab == "live":
                        self._refresh_global_live_once(force_patch=False)''')
        marker = '                if self._periodic_broadcast_sec > 0:\n                    self._maybe_emit_periodic_global_live()'
        source = replace(source, marker, '                else:\n                    self._focus_output.reset()\n' + marker)
        marker = '        # Global fleet briefing / list'
        source = replace(source, marker, '''        if self._terminal_streams.command(open_id, chat_id, message_id, txt):
            return

''' + marker)
        source = replace(source, 'def _send_to_open_id_with_id(self, open_id: str, msg_type: str, content_dict: Dict[str, Any])',
                         'def _send_to_open_id_with_id(self, open_id: str, msg_type: str, content_dict: Dict[str, Any], *, request_uuid=None)')
        source = replace(source, '                    .receive_id(open_id)', '                    .uuid(request_uuid)\n                    .receive_id(open_id)')
        marker = '        self._executor.submit(\n            self._handle_card_action_async,'
        source = replace(source, marker, '''        navigation = card_navigation.respond(self, open_id, open_chat_id, open_msg_id, action, payload)
        if navigation is not None:
            return navigation
''' + marker)
        marker = '        patched_ok = self._patch_card(card_msg_id, card)\n        if patched_ok:\n            self._set_cockpit_state(card_msg_id, meta)'
        source = replace(source, marker, '''        with self._focus_lock:
            current = self._focus_tracker or {}
            if current.get('finalized') or current.get('short_id') != sid or current.get('card_message_id') != tr.get('card_message_id'):
                return False
''' + marker)
        marker = '                    patched_ok = self._patch_card(card_msg_id, card)'
        source = replace(source, marker, '''                    with self._cockpit_lock:
                        current = self._cockpit_state or {}
                        if current.get('message_id') != card_msg_id or current.get('tab') != 'live':
                            return False
''' + marker)
        marker = '        patched_ok = self._patch_card(card_msg_id, card)\n        if patched_ok and cur_c'
        source = replace(source, marker, '''        with self._cockpit_lock:
            current = self._cockpit_state or {}
            if current.get('message_id') == card_msg_id and (current.get('sid') != sid or current.get('tab') != 'focus'):
                return False
''' + marker)
        marker = '            log_pending = _scan_cli_log_confirmations({cid}).get(cid) if cid else None'
        source = replace(source, marker, marker.replace('if cid else', 'if cid and not native_agents.external(sess) else'))
        marker = '                st_cls, _, hint = _classify_screen_state(raw_tail, log_pending)'
        source = replace(source, marker, marker.replace('_classify_screen_state(raw_tail, log_pending)',
                         "(status, '', '') if native_agents.external(sess) else _classify_screen_state(raw_tail, log_pending)"))
        source = replace(source, '        if status == "idle" and cid:', '        if status == "idle" and cid and not native_agents.external(sess):')
        source = replace(source, 'self._set_cockpit_state(card_msg_id, meta)', 'self._set_cockpit_state(card_msg_id, dict(meta, chat=tr.get("chat_id")))')
        marker = '            return self.config.focus_session_id'
        source = replace(source, marker, '            return None')
        marker = '        if sel is None and sess_list:'
        source = replace(source, marker, '''        if active_tab in ('focus', 'raw', 'ctx') and (not sel or sel.get('short_id') != (sid if sid is not None else focus_id)):
            active_tab = 'global'
''' + marker)
        marker = 'def _collect_reports(self, sessions: List[Dict[str, Any]])'
        source = replace(source, marker, marker.replace(']])', ']], detail_sid: Optional[int] = None)'))
        marker = '        for sess in sessions:\n            st = str(sess.get("status") or "idle")'
        source = replace(source, marker, '''        for sess in sessions:
            if detail_sid is None or sess.get('short_id') != detail_sid:
                reports.append(output_scope.metadata(sess))
                continue
            st = str(sess.get("status") or "idle")''')
        source = replace(source, 'rep_list = self._collect_reports(sess_list)', 'rep_list = self._collect_reports(sess_list, focus_id if active_tab == "global" else None)')
        source = replace(source, 'raw_reps = self._collect_reports(fresh_sess_list)', 'raw_reps = self._collect_reports(fresh_sess_list, self._get_focus_id(open_id) if target_tab == "global" else None)')
        source = replace(source, '\n        reports = self._collect_reports(sessions)', '\n        reports = self._collect_reports(sessions, self._get_focus_id(open_id))')
        marker = '        if not active_live:'
        source = replace(source, marker, '''        with self._cockpit_lock:
            focus_card_open = (self._cockpit_state or {}).get('tab') == 'focus'
        if focus_card_open or not any(row['short_id'] == self._get_focus_id(open_id) for row in active_live):''')
        marker = '        if not chat_id and not card_msg_id:\n            return\n        sid = int(sess["short_id"])'
        source = replace(source, marker, marker + '\n        if not output_scope.current_card(self, open_id, sid, card_msg_id):\n            return')
        marker = '        # Tab-awareness: never overwrite'
        source = replace(source, marker, '        if not output_scope.current_card(self, open_id, sid, card_msg_id):\n            return False\n\n' + marker)
        marker = '        patched_ok = self._patch_card(card_msg_id, card)\n        if patched_ok'
        source = replace(source, marker, '        if not output_scope.current_card(self, open_id, sid, card_msg_id):\n            return False\n' + marker, 2)
        marker = 'build_stop_done_card(stop_info, focus_id, remote_control=rc_snap)'
        source = replace(source, marker, 'build_stop_done_card(stop_info if output_scope.owner_watching(self, stop_info["session"]["short_id"]) else output_scope.stop_notice(stop_info), focus_id, remote_control=rc_snap)')
        marker = '                            alert,\n                            strong_mode='
        source = replace(source, marker, marker.replace('alert,', 'alert if output_scope.owner_watching(self, sid) else output_scope.metadata(alert),'))
        marker = '            batch,\n            total_active='
        source = replace(source, marker, marker.replace('batch,', '[item if output_scope.owner_watching(self, item["short_id"]) else output_scope.metadata(item) for item in batch],'))
        marker = '                if matched_sess:\n                    sid = int(matched_sess["short_id"])'
        source = replace(source, marker, '''                detail_ok = bool(matched_sess and matched_sess.get('conversation_id') and matched_sess['conversation_id'] == safe_details.get('conv_id') and output_scope.owner_watching(self, matched_sess['short_id']))
                if detail_ok:
                    sid = int(matched_sess["short_id"])''')
        source = replace(source, '                if conv_for_brief:', '                if detail_ok and conv_for_brief:')
        marker = '            _LOG.info("Dispatching system notice card'
        source = replace(source, marker, '''            if kind == 'away_pending_approval' and not (detail_ok and output_scope.owner_watching(self, matched_sess['short_id'])):
                safe_ev = output_scope.approval_notice(safe_ev, matched_sess)
''' + marker)
    elif filename == 'feishu_cards.py':
        source = replace(source, 'from . import native_agents\n', 'from . import focus_layout, native_agents, output_scope\n')
        marker = '    cur_sid: int,\n    focus_id: Optional[int],'
        source = replace(source, marker, marker.replace('cur_sid: int', 'cur_sid: Optional[int]'))
        source = replace(source, '    if len(sessions) < 2:\n        return []',
                         '    if not sessions:\n        return []\n    current = f"当前 #{cur_sid} · " if cur_sid is not None else ""')
        source = replace(source, 'if s_id == int(cur_sid):', 'if s_id == cur_sid:')
        source = replace(source, '当前 `#{cur_sid}` · 共', '{current}共')
        source = replace(source, '当前 #{cur_sid} · 共', '{current}共')
        source = replace(source, '单机卡片底部自带 **「🔀 切换查看 / 关注其它 CLI」** 下拉菜单与 **「⏭️ 下一个 CLI」** / **「📋 全部 CLI」** 按钮，点选即可无缝切换与设为焦点',
                         '每张卡片都有 **「🔀 切换查看 / 关注其它 CLI」** 入口，包括离开汇总；选中即切换焦点。`/term` 订阅卡会另开聚焦卡，保留原输出')
        marker = '    focus_progress: Optional[Dict[str, Any]] = None,\n'
        source = replace(source, marker, marker + '    focus_output_md: str = "",\n')
        start = source.index('            blocks: List[str] = ["\\n".join(meta_lines)]')
        end = source.index('            ctrl_btns: List[Dict[str, Any]] = []', start)
        source = source[:start] + '''            elements.append({"tag": "markdown", "content": "\\n".join(meta_lines)})
            terminal = focus_output_md
            if not terminal and tail_text and tail_text.strip():
                label = "公开会话进展" if native_selected else "终端画面（末尾采样）"
                terminal = f"{label}\\n```text\\n{_safe_md_code(tail_text, limit=820)}\\n```"
            elements.extend(focus_layout.body(selected_session, prog, prompt=prompt_text, status=status,
                                              final=is_final, error=is_error, terminal=terminal))

''' + source[end:]
        marker = '        rep_list = reports if reports is not None else list(sessions)'
        source = replace(source, marker, '        rep_list = output_scope.fleet(reports if reports is not None else sessions, focus_id if active_tab == "global" else None)', 2)
        marker = '                    "options": options,\n                    "value": {"cmd": "switch_select"'
        source = replace(source, marker, '                    **({"initial_option": str(cur_sid)} if any(opt["value"] == str(cur_sid) for opt in options) else {}),\n' + marker)
        marker = '    cur_sid: Optional[int] = int(selected_session["short_id"])'
        source = replace(source, marker, '''    fleet = "多 Agent" if any(native_agents.external(row) for row in sessions) else "AGY"
    native_selected = selected_session is not None and native_agents.external(selected_session)
''' + marker)
        source = replace(source, 'AGY 全局进展汇报 ({len(rep_list)}', '{fleet} 全局进展汇报 ({len(rep_list)}', 4)
        source = replace(source, '全部活跃 AGY 进展', '全部活跃 {fleet} 进展')
        marker = '            header_title = f"📺 #{sid} [{proj}] 实时终端画面"'
        source = replace(source, marker, '''            raw_label = "公开会话进展" if native_selected else "实时终端画面"
            header_title = f"📺 #{sid} [{proj}] {raw_label}"''')
        source = replace(source, 'raw_ctrl.append(_button("🛑 发送中断 (Esc)",', 'raw_ctrl.append(_button("🛑 中断当前会话" if native_selected else "🛑 发送中断 (Esc)",')
    compile(source, filename, 'exec')
    return source.encode()


def digest(data):
    return hashlib.sha256(data).hexdigest()


def regular(path):
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError(f'unexpected file type: {path}')
    return path.read_bytes() if path.exists() else None


def atomic(path, data):
    if data is None:
        path.unlink(missing_ok=True)
        return
    mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else (0o700 if path.name == 'agy-focus' else 0o600)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temporary:
        tmp = Path(temporary.name)
        try:
            temporary.write(data)
            temporary.flush()
            os.fchmod(temporary.fileno(), mode)
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


def plan(bridge, profile, undo):
    lib = bridge / 'bridge_lib'
    backup = bridge / '.native-bridge-backup-v1'
    writes = []
    for name, expected in UPSTREAM.items():
        path = lib / name
        actual = regular(path)
        saved = regular(backup / name)
        original = saved if saved is not None else actual
        if original is None or (digest(original) != expected and digest(original) not in LEGACY_UPSTREAM.get(name, set())):
            raise ValueError(f'unsupported or modified upstream: {name}; no changes made')
        patched = attach(name, original)
        recent = {'daemon.py': 'c359e18e5118765f4eee698ba7d9f5edf19bfefb04d2688a1ac3717ce3894a89',
                  'feishu_cards.py': 'fe71c2b17497bc25a1fb73d73f05b7217f3a34e04e44c28e25b75a8945535dc0'}
        stream_release = {'daemon.py': '381ae35d2b6e8ff839bceb36165107c18a2b14364cabc0797be79b16bb74e5d7',
                          'feishu_cards.py': 'e674015459621915d73a19438ce535a579e6388b8ba79979ab59e4951066deba'}
        focus_release = {'daemon.py': 'ca52f315de861a9ffae175375bdade045143e17de2b957ded5e8b428279eedce',
                         'feishu_cards.py': '26ee560ae5632574ee77ac4d2c787117f8d99a8b2a03ec80fcd2a3d025d3efd7'}
        scoped_release = {'daemon.py': '794b4a6c4d9d4dce24b38a43ca5f0fdd7ceaec8305c925af3670bdee1079fb23',
                          'feishu_cards.py': 'b70c549b49143bb8f713bc5da1010b44b29e7f7f62df95a3007a1b0b052611e8'}
        layout_release = {'feishu_cards.py': '8a786b07b25d445160a0dfcacdcd0e3978ce112d47a1ec7958f5b1292f5ffefc',
                          'transcript_view.py': '3617c56ddb5ea72d81d064c3cc296b857bbdb6e2032fe9575398ae9256eb797a'}
        six_sections = {'daemon.py': '761b92c1b2c44685a2528fd7b39a2e6c4e36e37ad9d421532e8a535ebf1a0a06',
                        'feishu_cards.py': 'd7f6e5d223c51c9f36679ad5d46874f0d1fee5db51f238aa00f1be13e05f11c1'}
        previous = actual is not None and saved is not None and digest(actual) in (PREVIOUS.get(name), recent.get(name), stream_release.get(name), focus_release.get(name), scoped_release.get(name), layout_release.get(name), six_sections.get(name))
        if (actual not in (original, patched) and not previous) or (actual != original and saved is None):
            raise ValueError(f'locally modified: {name}; no changes made')
        if not undo and saved is None:
            writes.append((backup / name, None, original))
        writes.append((path, actual, original if undo else patched))
    known_modules = {'card_navigation.py': '7f1facd41e27122a94fbcba9dab662b425b900d39362c9e70524d42642df6352',
                     'terminal_stream.py': 'e7ac8b66c4e62a066d19d505478c6eca14864aad05483a0f4105039ac444b88a',
                     'focus_output.py': '9f366a72da7fda69426e9f7588abfbc58701fd813c1557d70d05c393a4af451e'}
    for module in ('native_agents.py', 'card_navigation.py', 'terminal_stream.py', 'focus_output.py', 'remote_terminal.py', 'output_scope.py', 'focus_layout.py'):
        path = lib / module
        runtime = (HERE / module).read_bytes()
        compile(runtime, module, 'exec')
        actual = regular(path)
        rolling_release = {'terminal_stream.py': '699f0a68184723346901669262deb40a7f3e5bfda1b222d0e25b197966bca6e4',
                           'focus_output.py': '2b97bd3e9b65eeba9f09d11d296c8c8c7f1862091a9ac33ebc695b5ad4fd3fef'}
        scoped_modules = {'focus_output.py': '40fe724818761146eda2d6ef7ea4a00ddb94ec6b8354ea73fb630d3a3e689ffb'}
        layout_modules = {'focus_output.py': 'd0d527dcdb780ae8529a5464d68fe2c1a1d2e64071ab865a801dfaad3f2ba655',
                          'native_agents.py': 'd939e99e222769ed8ec2dfeee33869ae6299879654249c189ca196be311e6161'}
        six_section_modules = {'card_navigation.py': '52dccfe9b254209c3aa2940d3ee67c16eb09e5a52e0545ac2da7176a841c2c74',
                               'terminal_stream.py': '3e3b7db90ead736179a6346fb8cc233c61562491bbac3bbad32928323f40bbdc'}
        if actual not in (None, runtime) and digest(actual) not in (known_modules.get(module), rolling_release.get(module), scoped_modules.get(module), layout_modules.get(module), six_section_modules.get(module)):
            raise ValueError(f'unrecognized runtime: {path}')
        writes.insert(0, (path, actual, None if undo else runtime))
    wrapper = bridge / 'agy-focus'
    before = regular(wrapper)
    script = (HERE / 'agy-focus').read_bytes()
    if before not in (None, script):
        raise ValueError(f'unrecognized runtime: {wrapper}')
    writes.append((wrapper, before, None if undo else script))
    link = None
    if profile:
        config = profile / 'package.json'
        before = regular(config)
        if not before:
            raise ValueError('desktop profile missing (use --bridge-only for Codex only)')
        manifest = json.loads(before)
        bundles = manifest['dsh']['profile']['bundles']
        deps = manifest.setdefault('dependencies', {})
        target = HERE / 'deepseek'
        link_path = profile / 'node_modules' / PACKAGE
        expected = 'link:' + str(target)
        if deps.get(PACKAGE) not in (None, expected) or (link_path.is_symlink() and link_path.readlink() != target) or (link_path.exists() and not link_path.is_symlink()):
            raise ValueError('existing plugin conflicts with this installation')
        if not isinstance(bundles, list) or bundles.count(PACKAGE) > 1:
            raise ValueError('unexpected desktop bundle list')
        changed = False
        if undo:
            if PACKAGE in deps:
                del deps[PACKAGE]
                changed = True
            if PACKAGE in bundles:
                bundles.remove(PACKAGE)
                changed = True
        else:
            if PACKAGE not in deps:
                deps[PACKAGE] = expected
                changed = True
            if PACKAGE not in bundles:
                bundles.append(PACKAGE)
                changed = True
        if link_path.is_symlink() == undo:
            link = (link_path, target)
        if changed:
            writes.append((config, before, (json.dumps(manifest, indent=2, ensure_ascii=False) + '\n').encode()))
    return [(path, old, new) for path, old, new in writes if old != new], link


@contextmanager
def locked(bridge, check):
    if fcntl is None or sys.platform == 'win32':
        raise ValueError('Native Windows (win32) is not supported; please run inside WSL2 (Ubuntu/Debian), Linux, or macOS.')
    fd = os.open(bridge, os.O_RDONLY)
    try:
        fcntl.flock(fd, (fcntl.LOCK_SH if check else fcntl.LOCK_EX) | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bridge-dir', type=Path, default=Path.home() / '.gemini/feishu_bridge')
    parser.add_argument('--profile-dir', type=Path, default=Path.home() / '.dsh/profiles/desktop')
    parser.add_argument('--bridge-only', action='store_true')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--check', action='store_true')
    mode.add_argument('--uninstall', action='store_true')
    args = parser.parse_args()
    undo = args.uninstall
    with locked(args.bridge_dir, args.check):
        writes, link = plan(args.bridge_dir, None if args.bridge_only else args.profile_dir, undo)
        if args.check:
            print('Preflight OK:', 'installation needed' if writes or link else 'already installed')
            return
        applied = []
        link_changed = False
        try:
            if link:
                path, target = link
                path.parent.mkdir(parents=True, exist_ok=True)
                path.unlink() if undo else path.symlink_to(target, target_is_directory=True)
                link_changed = True
            for path, old, new in writes:
                path.parent.mkdir(mode=0o700, exist_ok=True, parents=True)
                if regular(path) != old:
                    raise ValueError(f'concurrent modification: {path}')
                atomic(path, new)
                applied.append((path, old))
        except BaseException:
            for path, old in reversed(applied):
                atomic(path, old)
            if link_changed:
                path, target = link
                path.symlink_to(target, target_is_directory=True) if undo else path.unlink()
            raise
    print('Uninstalled.' if undo else 'Installed.' if writes or link else 'Already installed.')


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, KeyError, TypeError) as error:
        sys.exit(str(error))
