"""Read-only viewer run locally or over an existing SSH login. No server or input channel."""

import argparse
import json
import re
import sys
import time
from pathlib import Path

from . import focus_output, native_agents, terminal_ctl, terminal_stream
from .env_config import BridgeConfig, SESSIONS_DIR


def selected_id(config):
    if len(config.allowed_open_ids) != 1:
        raise terminal_stream.End('无法唯一确定飞书用户，请显式指定会话编号。')
    sid = config.focus_by_user.get(config.allowed_open_ids[0], config.focus_session_id)
    if not isinstance(sid, int) or sid < 1:
        raise terminal_stream.End('尚未聚焦，请先在飞书选择 Agent，或显式指定会话编号。')
    return sid


def active_row(sid):
    row = json.loads((Path(SESSIONS_DIR) / f'session_{sid}.json').read_bytes())
    if (row.get('short_id') != sid or not row.get('active') or not row.get('session_key')
            or not 0 <= time.time() - int(row.get('updated_at') or 0) <= 120):
        raise terminal_stream.End('会话已关闭或桥接器登记已过期。')
    return row


def sample(row):
    if row.get('provider') == 'deepseek' and row.get('session_key') == row.get('conversation_id'):
        ok, text = native_agents.tail(row, 80)
        return text if ok else '等待公开进展…'
    if native_agents.external(row) or not terminal_stream.foreground(row):
        raise terminal_stream.End('无法确认所选 Agent 的终端归属。')
    if row.get('tmux_pane'):
        panes = terminal_ctl.list_tmux_panes()
        if any(p['pane_id'] == row['tmux_pane'] and p['tty'] == row['tty'] for p in panes):
            return terminal_ctl.capture_tmux_tail(row['tmux_pane'], max_lines=80)
    elif row.get('iterm_session_id'):
        windows, _ = terminal_ctl.list_iterm_sessions()
        if any(w['unique_id'] == row['iterm_session_id'] and w['tty'] == row['tty'] for w in windows):
            ok, text = terminal_ctl.get_iterm_session_tail(row['iterm_session_id'], max_lines=80)
            if ok:
                return text
    raise terminal_stream.End('未找到匹配的终端窗口。')


def view(sid, once=False):
    config = BridgeConfig.load()
    terminal_ctl.register_secret_literal(config.app_secret)
    follow_focus = sid is None
    sid = selected_id(config) if follow_focus else sid
    row = active_row(sid)
    pinned = terminal_stream.identity(row)
    feed = None
    if row.get('provider') == 'codex':
        key = row['session_key']
        if key != row.get('conversation_id') or not key.startswith('codex:') or not native_agents._rollout(key[6:]):
            raise terminal_stream.End('无法验证所选 Codex 根线程。')
        feed = focus_output.CodexFeed(key[6:])
    label = 'Codex 执行输出' if feed else 'DeepSeek 公开进展采样' if row.get('provider') == 'deepseek' else '终端画面采样'

    def check():
        if follow_focus and selected_id(BridgeConfig.load()) != sid:
            raise terminal_stream.End('飞书焦点已改变；重新连接即可查看新焦点。')
        if terminal_stream.identity(active_row(sid)) != pinned:
            raise terminal_stream.End('会话身份发生变化；已停止显示。')

    previous = None
    deadline = time.monotonic() + 8
    try:
        while True:
            check()
            if feed:
                text, status = feed.snapshot()
                if once and not text and status != focus_output.WAITING:
                    if time.monotonic() >= deadline:
                        raise terminal_stream.End('未能连接到所选 Codex 实时流。')
                    time.sleep(.2)
                    continue
                text = '\n'.join(filter(None, (text, status if not text or status != focus_output.WAITING else '')))
            else:
                text = sample(row)
            text = terminal_ctl.clean_terminal_tail(text, max_lines=80, strip_chrome=False)
            text = re.sub(r'[\x00-\x08\x0b-\x1f\x7f-\x9f]', '', text)[-10000:]
            if text != previous:
                check()
                prefix = '\033[2J\033[H' if sys.stdout.isatty() and not once else ''
                print(f'{prefix}#{sid} · {label} · 只读（Ctrl-C 退出）\n{text}', flush=True)
                previous = text
            if once:
                break
            time.sleep(.8)
    finally:
        if feed:
            feed.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('session', nargs='?', help='会话编号；省略时使用当前飞书焦点')
    parser.add_argument('--once', action='store_true', help='显示当前快照后退出')
    args = parser.parse_args()
    if args.session is not None and not re.fullmatch(r'#?[1-9][0-9]{0,8}', args.session):
        parser.error('需要一个有效会话编号')
    try:
        view(int(args.session.lstrip('#')) if args.session else None, args.once)
    except BrokenPipeError:
        return 0
    except KeyboardInterrupt:
        return 0
    except terminal_stream.End as exc:
        print(str(exc), file=sys.stderr)
    except (OSError, ValueError, TypeError, KeyError):
        print('无法验证或读取所选会话，未回退到其他窗口。', file=sys.stderr)
    else:
        return 0
    return 1


if __name__ == '__main__':
    sys.exit(main())
