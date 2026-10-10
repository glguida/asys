import assert from 'node:assert/strict';
import test from 'node:test';
import { feel, messagePaths } from '../src/expressions.mjs';

test('action input hints come from FEEL paths, not task names or prose', () => {
  assert.deepEqual(messagePaths('= {prompt: "ignore message.fake" + string(message.module), value: message.board.name}'),
    ['message.board.name', 'message.module']);
  assert.deepEqual(messagePaths('= message'), []);
  assert.deepEqual(messagePaths('= {value: other.message.module, name: message["long key"]}'), ['message["long key"]']);
});

test('action validation catches invalid types while FEEL null and guarded optional values retain their meaning', () => {
  const expression = '= {prompt: "Design: " + string(message.module)}';
  assert.deepEqual(feel(expression, { message: {} }), { prompt: null });
  assert.throws(() => feel(expression, { message: {} }, { checkTypes: true }), /module/);
  assert.deepEqual(feel('= {optional: message.module}', { message: {} }, { checkTypes: true }), { optional: null });
  assert.equal(feel('= if message.module = null then "Default" else string(message.module)',
    { message: {} }, { checkTypes: true }), 'Default');
  assert.equal(feel('= 2 + 3', {}, { checkTypes: true }), 5);
  assert.equal(feel('= "text" + " value"', {}, { checkTypes: true }), 'text value');
});

test('action validation rejects field access on encoded JSON without coercing strings or rejecting optional fields', () => {
  const encoded = JSON.stringify({ request: 'One bounded feature' });
  assert.throws(() => feel('message.request', { message: encoded }, { checkTypes: true }), /Property 'request'/);
  assert.equal(feel('message.request', { message: { request: 'One bounded feature' } }, { checkTypes: true }), 'One bounded feature');
  assert.equal(feel('message', { message: encoded }, { checkTypes: true }), encoded);
  assert.deepEqual(feel('message.request', { message: [{ request: 'A' }] }, { checkTypes: true }), ['A']);
  assert.equal(feel('if message.optional = null then "Default" else message.optional.name',
    { message: {} }, { checkTypes: true }), 'Default');
  assert.equal(feel('message.optional.name', { message: { optional: null } }, { checkTypes: true }), null);
  assert.equal(feel('if message = "A" then message else message.request',
    { message: 'A' }, { checkTypes: true }), 'A');
});
