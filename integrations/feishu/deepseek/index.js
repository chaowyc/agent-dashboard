import { randomUUID } from 'node:crypto';
import { chmod, lstat, mkdir } from 'node:fs/promises';
import { createServer } from 'node:net';
import { homedir } from 'node:os';
import { dirname, join } from 'node:path';

export const name = 'feishu-native-bridge';
export const inject = ['agents', 'sessionController'];
const sessionId = /^(?:session-)?[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/;
const endpoint = join(homedir(), '.gemini/feishu_bridge/native-private/dsh.sock');

function eligible(agent) {
  return agent && sessionId.test(agent.id) && agent.id === agent.session?.id &&
    agent.session.header?.origin !== 'subagent';
}

function describe(agent) {
  return { id: agent.id, cwd: String(agent.session.header.cwd ?? '').slice(0, 1024),
    status: agent.status === 'running' ? 'running' : 'idle' };
}

function publicText(parts) {
  return Array.isArray(parts) ? parts.filter(part => part?.type === 'text' && typeof part.text === 'string')
    .map(part => part.text.slice(0, 3200)).join('\n').slice(0, 3200) : '';
}

function publicEvents(session) {
  const events = [];
  let budget = 250000;
  for (const event of session.snapshotEvents(Math.max(0, session.seq - 1000)).slice().reverse()) {
    const data = event.data ?? {};
    let kind, value;
    if (event.type === 'user/message' && data.source?.kind === 'user') {
      kind = 'user'; value = publicText(data.content);
    } else if (event.type === 'assistant/message') {
      kind = 'reply'; value = publicText(data.message?.content);
    } else if (event.type === 'tool/call' && typeof data.name === 'string') {
      kind = 'tool'; value = data.name.slice(0, 80);
    }
    if (!value) continue;
    const entry = [kind, value, Number(event.time) || 0];
    budget -= Buffer.byteLength(JSON.stringify(entry)) + 1;
    if (budget < 0) break;
    events.push(entry);
  }
  return events.reverse();
}

export async function dispatch(ctx, request) {
  if (request.op === 'list') return ctx.agents.list().filter(eligible).map(describe);
  if (!sessionId.test(request.id)) throw Error('invalid identity');
  const agent = ctx.agents.get(request.id);
  if (!eligible(agent) || agent.id !== request.id) throw Error('session unavailable');
  if (request.op === 'view') return { ...describe(agent), events: publicEvents(agent.session) };
  if (request.op === 'stop') return ctx.sessionController.cancel({ sessionId: agent.id });
  if (request.op === 'send' && typeof request.text === 'string' && request.text.trim() &&
      request.text.length <= 16000 && !request.text.includes('\0')) {
    return ctx.sessionController.prompt({ sessionId: agent.id, requestId: randomUUID(), mode: 'queue',
      content: [{ type: 'text', text: request.text }] }, AbortSignal.timeout(1800));
  }
  throw Error('unsupported request');
}

export async function listen(ctx, path = endpoint) {
  if (process.platform === 'win32' || typeof process.getuid !== 'function') {
    throw Object.assign(Error('POSIX Unix domain socket required (use macOS, Linux, or WSL2)'), { code: 'ENOTSUP' });
  }
  const folder = dirname(path);
  await mkdir(folder, { mode: 0o700, recursive: true });
  const info = await lstat(folder);
  if (!info.isDirectory() || info.uid !== process.getuid() || (info.mode & 0o077)) throw Error('private directory required');
  const server = createServer(socket => {
    socket.on('error', () => socket.destroy());
    const timer = setTimeout(() => socket.destroy(), 3500);
    socket.once('close', () => clearTimeout(timer));
    let buffer = Buffer.alloc(0);
    let admitted = false;
    socket.on('data', async chunk => {
      if (admitted) return;
      if (buffer.length + chunk.length > 100000) return socket.destroy();
      buffer = Buffer.concat([buffer, chunk]);
      const newline = buffer.indexOf(10);
      if (newline < 0) return;
      admitted = true;
      try {
        if (newline !== buffer.length - 1) throw Error('one request per connection');
        const data = await dispatch(ctx, JSON.parse(buffer.subarray(0, newline).toString()));
        const frame = JSON.stringify({ ok: true, data }) + '\n';
        if (Buffer.byteLength(frame) > 512 * 1024) throw Error('oversize response');
        socket.end(frame);
      } catch {
        socket.end('{"ok":false}\n');
      }
    });
  });
  await new Promise((resolve, reject) => server.once('error', reject).listen(path, resolve));
  try {
    await chmod(path, 0o600);
    return () => server.close();
  } catch (error) {
    server.close();
    throw error;
  }
}

export async function apply(ctx) {
  const close = await listen(ctx);
  ctx.effect(() => close);
}
