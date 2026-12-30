import assert from 'node:assert/strict';
import { mkdtemp, rm, stat } from 'node:fs/promises';
import { createConnection } from 'node:net';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';
import { dispatch, listen } from './index.js';

const id = 'session-11111111-1111-1111-1111-111111111111';
const sibling = id.replaceAll('1', '2'), child = id.replaceAll('1', '3');
const events = [
  { type: 'user/message', data: { source: { kind: 'user' }, content: [{ type: 'text', text: 'question' }] } },
  { type: 'assistant/message', data: { message: { content: [{ type: 'reasoning', text: 'private' }, { type: 'text', text: 'public' }] } } },
  { type: 'tool/call', data: { name: 'bash', arguments: { command: 'secret' } } },
];
function fixture() {
  const items = new Map([id, sibling, child].map(key => [key, { id: key, status: 'running',
    session: { id: key, header: { cwd: '/shared', origin: key === child ? 'subagent' : 'user' },
      seq: events.length, snapshotEvents: () => events } }]));
  const requests = [];
  const accept = request => { requests.push(request); return { accepted: true }; };
  return { items, requests, ctx: { agents: { list: () => [...items.values()], get: key => items.get(key) },
    sessionController: { prompt: accept, cancel: accept } } };
}

test('same cwd, distinct identities; queue and cancel only the selected root', async () => {
  const { ctx, items, requests } = fixture();
  assert.deepEqual((await dispatch(ctx, { op: 'list' })).map(row => row.id), [id, sibling]);
  assert.equal((await dispatch(ctx, { op: 'send', id: sibling, text: '--first\nsecond' })).accepted, true);
  assert.equal(requests[0].sessionId, sibling);
  assert.equal(requests[0].content[0].text, '--first\nsecond');
  assert.equal(requests[0].mode, 'queue');
  await dispatch(ctx, { op: 'stop', id });
  assert.deepEqual(requests[1], { sessionId: id });
  items.delete(sibling);
  for (const item of [{ op: 'send', id: sibling }, { op: 'stop', id: child }, { op: 'approve', id }])
    await assert.rejects(dispatch(ctx, item));
  assert.equal(requests.length, 2);
});

test('view exports only public text and tool names', async () => {
  const { ctx } = fixture();
  const data = await dispatch(ctx, { op: 'view', id });
  assert.deepEqual(data.events.map(entry => entry.slice(0, 2)), [['user', 'question'], ['reply', 'public'], ['tool', 'bash']]);
  assert.doesNotMatch(JSON.stringify(data), /private|secret/);
});

test('private socket serves one framed request and does not evict a live host', async test => {
  if (process.platform === 'win32' || typeof process.getuid !== 'function') {
    return test.skip('POSIX Unix domain sockets require macOS, Linux, or WSL2');
  }
  const folder = await mkdtemp(join(tmpdir(), 'fb-host-'));
  const path = join(folder, 'dsh.sock');
  let close;
  try {
    try { close = await listen(fixture().ctx, path); } catch (error) {
      if (error.code === 'EPERM' || error.code === 'EACCES') return test.skip('sandbox disallows binding Unix sockets');
      throw error;
    }
    assert.equal((await stat(path)).mode & 0o777, 0o600);
    await assert.rejects(listen(fixture().ctx, path), { code: 'EADDRINUSE' });
    const client = createConnection(path);
    client.write('{"op":"list"}\n');
    let response = '';
    for await (const chunk of client) response += chunk;
    assert.equal(JSON.parse(response).data[0].id, id);
  } finally {
    close?.();
    await rm(folder, { recursive: true, force: true });
  }
});
