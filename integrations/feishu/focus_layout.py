"""Stable reading order for the initial, live and completed focus cockpit."""

from .transcript_view import beautify_mobile_markdown, clip_markdown_preserving_fences


HEADINGS = ('👤 下发指令', '💭 思考过程（公开计划）', '🔄 动态思考过程（公开进展）',
            '🔧 执行路径', '📺 实时终端输出', '🤖 最终执行结果')


def body(session, progress, *, prompt, status, final, error, terminal):
    def pretty(text, limit):
        return clip_markdown_preserving_fences(beautify_mobile_markdown(text or ''), limit)

    steps = progress.get('steps') or []
    messages = progress.get('public_updates') or [step['text'] for step in steps if step.get('kind') == 'message' and step.get('text')]
    path = [step['text'] for step in steps if step.get('kind') in ('tool', 'other', 'error', 'warn') and step.get('text')]
    files = progress.get('edited_files') or []
    failed = error or status == 'error' or progress.get('turn_status') == 'error'
    ongoing = not (final or failed) and (status in ('running', 'waiting_approval') or progress.get('turn_status') == 'running')
    reply = progress.get('reply_full') or ''
    plan = pretty(messages[0], 320) if messages else '暂无公开计划。'
    update = messages[-1] if len(messages) > 1 else ''
    if not update and ongoing and reply:
        update = reply
    if not update and path:
        update = '最近一步：' + path[-1]
    if status == 'waiting_approval' and not final:
        update = '⚠️ 等待审批：' + (session.get('approval_hint') or '需要权限确认') + ('\n' + update if update else '')
    trace = '\n'.join(path[-7:]) or '暂无工具调用。'
    if files:
        trace += '\n涉及文件：' + '、'.join(files[:8])
    if failed:
        result = progress.get('error_text') or reply or '本轮异常停止。'
    elif ongoing:
        result = '执行中，等待最终结果。'
    else:
        result = reply or '尚未收到本轮最终结果。'
    values = (pretty(prompt or progress.get('user_prompt'), 280) or '等待同步本轮指令。',
              plan, pretty(update, 400) or '暂无新的公开进展。', pretty(trace, 850),
              terminal or '暂无可显示的终端输出。', pretty(result, 1350))
    return [{'tag': 'markdown', 'content': f'**{heading}**\n{value}'} for heading, value in zip(HEADINGS, values)]
