import assert from 'node:assert/strict';
import test from 'node:test';
import { actionTools } from '../src/actions.mjs';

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
