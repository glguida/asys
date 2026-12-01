import assert from 'node:assert/strict';
import test from 'node:test';
import { Actions, actionTools } from '../src/actions.mjs';
import { mkdtemp, mkdir, readFile, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { writeJSON } from '../../asys-runtime/javascript/queue.mjs';

test('cancellation is capability-gated and rejects unknown action IDs before publication', async t => {
  const directory = await mkdtemp(join(tmpdir(), 'asys-actions-'));
  t.after(() => rm(directory, { recursive: true, force: true }));
  assert.ok(!actionTools(new Actions(directory, [])).some(tool => tool.name === 'cancel_action'));
  const actions = new Actions(directory, [{ id: 'approval' }], { cancel: true });
  assert.ok(actionTools(actions).some(tool => tool.name === 'cancel_action'));
  await assert.rejects(actions.cancel('bad'), /Invalid action request ID/);
  await assert.rejects(actions.cancel('a'.repeat(64)), /Unknown action request ID/);
});

test('waiting for an action nobody started fails instead of blocking', async t => {
  const directory = await mkdtemp(join(tmpdir(), 'asys-actions-'));
  t.after(() => rm(directory, { recursive: true, force: true }));
  const actions = new Actions(directory, [{ id: 'approval' }]);
  const wait = actionTools(actions).find(tool => tool.name === 'wait_action');
  const id = 'a'.repeat(64), invented = 'b'.repeat(64), request = { id, action: 'approval', input: {} };
  for (const sub of ['requests', 'results']) await mkdir(join(directory, 'actions', sub), { recursive: true });
  const within = signal => ({ signal: AbortSignal.any([signal, AbortSignal.timeout(2000)]) });
  // Regression: a coordinator waited for an ID it had made up, in the same
  // message as the start that would have returned the real one, and never woke.
  await writeJSON(join(directory, 'actions/state.json'), { entries: [], running: [], actions: {} });
  await assert.rejects(wait.execute('call', { id: invented }, AbortSignal.timeout(2000)), /Unknown action request ID/);
  await assert.rejects(wait.execute('call', { id: 'not an id' }), /Invalid action request ID/);

  // A request the producer has not answered yet is still awaited.
  await writeJSON(join(directory, 'actions/requests', `${id}.json`), request);
  const pending = new AbortController();
  const waiting = actions.wait(id, within(pending.signal));
  await writeJSON(join(directory, 'actions/results', `${id}.json`), { request, status: 'completed', result: 'done' });
  assert.deepEqual(await waiting, { id, action: 'approval', status: 'completed', result: 'done' });

  // So is an inherited action: listed by the producer, without a request file.
  await rm(join(directory, 'actions/requests', `${id}.json`));
  await rm(join(directory, 'actions/results', `${id}.json`));
  await writeJSON(join(directory, 'actions/state.json'),
    { entries: [], running: ['approval'], actions: { [id]: { action: 'approval', status: 'running' } } });
  const inherited = actions.wait(id, within(pending.signal));
  await writeJSON(join(directory, 'actions/results', `${id}.json`), { request, status: 'cancelled' });
  assert.deepEqual(await inherited, { id, action: 'approval', status: 'cancelled' });

  // Before the producer has published anything, an ID cannot be ruled out.
  await rm(join(directory, 'actions/state.json'));
  await assert.rejects(actions.wait(invented, { signal: AbortSignal.timeout(300) }), /aborted|timeout/i);
});

for (const inherited of [false, true]) for (const status of ['cancelled', 'completed']) {
  test(`cancellation is durable and idempotent and preserves ${status} (inherited: ${inherited})`, async t => {
    const directory = await mkdtemp(join(tmpdir(), 'asys-actions-'));
    t.after(() => rm(directory, { recursive: true, force: true }));
    const actions = new Actions(directory, [{ id: 'approval' }], { cancel: true });
    const id = 'a'.repeat(64), request = { id, action: 'approval', input: {} };
    for (const sub of ['requests', 'results']) await mkdir(join(directory, 'actions', sub), { recursive: true });
    if (!inherited) await writeJSON(join(directory, 'actions/requests', `${id}.json`), request);
    await writeJSON(join(directory, 'actions/results', `${id}.json`), { request, status,
      ...(status === 'completed' && { result: { answer: 'actual owner answer' } }) });
    const result = await actions.cancel(id);
    assert.deepEqual(await actions.cancel(id), result);
    assert.deepEqual(await actions.wait(id), result);
    assert.deepEqual(JSON.parse(await readFile(join(directory, 'actions/cancellations', `${id}.json`))), { id });
    assert.equal(result.status, status);
    if (status === 'cancelled') assert.equal('result' in result, false);
    else assert.deepEqual(result.result, { answer: 'actual owner answer' });
  });
}

test('inherited cancellation rejects mismatched IDs and actions outside this coordinator', async t => {
  const directory = await mkdtemp(join(tmpdir(), 'asys-actions-'));
  t.after(() => rm(directory, { recursive: true, force: true }));
  const actions = new Actions(directory, [{ id: 'approval' }], { cancel: true });
  const id = 'a'.repeat(64);
  await mkdir(join(directory, 'actions/results'), { recursive: true });
  for (const request of [{ id: 'b'.repeat(64), action: 'approval' }, { id, action: 'foreign' }]) {
    await writeJSON(join(directory, 'actions/results', `${id}.json`), { request, status: 'running' });
    await assert.rejects(actions.cancel(id), /Unknown action request ID/);
    await assert.rejects(readFile(join(directory, 'actions/cancellations', `${id}.json`)), { code: 'ENOENT' });
  }
});

test('the coordinator sees which action input fields its workflow consumes', () => {
  const actions = { entries: [
    { id: 'design_module', inputPaths: ['message.module'] },
    { id: 'review', inputPaths: ['message.design', 'message.criteria'] },
  ] };
  const start = actionTools(actions).find(tool => tool.name === 'start_action');
  assert.match(start.description, /input.*message.*unchanged/s);
  assert.match(start.description, /design_module.*message\.module/);
  assert.match(start.description, /review.*message\.design.*message\.criteria/);
});

test('action tools advertise JSON types and preserve structured and scalar messages', async () => {
  const received = [];
  const start = actionTools({ entries: [{ id: 'dispatch', inputPaths: ['message.request'] }],
    async start(id, action, input) { received.push({ id, action, input }); return { id, action, status: 'running' }; },
  }).find(tool => tool.name === 'start_action');
  // Regression: an untyped schema made live Opus calls encode input objects as
  // strings even after error feedback explicitly requested an object.
  assert.deepEqual(start.parameters.properties.input.type,
    ['object', 'array', 'string', 'number', 'boolean', 'null']);
  const messages = [{ request: 'Review', nested: { value: 3 } }, ['a', { b: false }],
    'literal text', '{"request":"keep this string"}', 42, false, null];
  for (const [index, input] of messages.entries()) {
    await start.execute(String(index), { action: 'dispatch', input });
    assert.deepEqual(received[index], { id: String(index), action: 'dispatch', input });
  }
});
