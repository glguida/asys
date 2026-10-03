import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdir, mkdtemp, readdir, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { execFile } from 'node:child_process';
import { promisify } from 'node:util';
import { createServer } from 'node:http';
import { connectNodeAdapter } from '@connectrpc/connect-node';
import { Provider } from '@cyclo/provider/contract';
import { PreparedQueue as Queue } from '../../asys-runtime/test/fixtures.mjs';
import { assistant, model, systemPromptOf } from './helpers.mjs';

const execute = promisify(execFile);
const root = fileURLToPath(new URL('../../', import.meta.url));

for (const named of [true, false, 'project']) test(`${named === 'project' ? 'project-defined' : named ? 'named built-in' : 'ordinary'} agent accepts canonical input through the real Provider`, async t => {
  const directory = await mkdtemp(join(tmpdir(), 'asys-dispatcher-'));
  t.after(() => rm(directory, { recursive: true, force: true }));
  const environment = join(directory, 'environment');
  await mkdir(environment);
  const definitions = named === 'project' ? join(directory, 'definitions') : environment;
  await mkdir(definitions, { recursive: true });
  if (named === 'project') {
    await mkdir(join(definitions, 'agents/engineer'), { recursive: true });
    await writeFile(join(definitions, 'agents/engineer/prompt.md'), 'ROLE_FROM_PROJECT');
    await writeFile(join(environment, 'tools.md'), 'TOOL_FROM_ENVIRONMENT');
  }
  const definition = join(definitions, 'named.json');
  await writeFile(definition, JSON.stringify({ version: 1, kind: 'agent',
    config: { agent: named === 'project' ? 'engineer' : 'simple', system: named !== 'project', model: 'fixture/model', maxSteps: 2 } }));
  const command = named ? [join(root, 'asys-workers/tools/asys-worker'), '--definition', definition]
    : [join(root, 'asys-workers/tools/asys-agent'), '--system-agent', '--agent', 'simple', '--model', 'fixture/model'];
  const config = join(directory, 'runtime.json');
  await writeFile(config, JSON.stringify({ version: 1, types: { named: { command } } }));
  const requests = [];
  const server = createServer(connectNodeAdapter({ routes(router) { router.service(Provider, {
    listModels() { return { models: [model] }; },
    async *infer(request) {
      requests.push(JSON.parse(request.payload));
      if (named === 'project') {
        const prompt = systemPromptOf(requests.at(-1).context);
        assert.match(prompt, /ROLE_FROM_PROJECT/);
        assert.match(prompt, /TOOL_FROM_ENVIRONMENT/);
      }
      const message = assistant([{ type: 'text', text: JSON.stringify({ final: 'Worker finished', exception: null }) }]);
      yield { payload: JSON.stringify({ type: 'done', reason: 'stop', message }) };
    },
  }); } }));
  const socket = join(directory, 'provider.sock');
  await new Promise((resolve, reject) => { server.once('error', reject); server.listen(socket, resolve); });
  t.after(() => new Promise(resolve => { server.closeAllConnections(); server.close(resolve); }));
  const queue = new Queue(join(directory, 'queue'));
  await queue.submit('named', 'canonical', { input: { request: 'Canonical assignment' } });
  await execute('python3', [join(root, 'asys-runtime/tools/asys-runtime'), 'run', config, '--root', queue.root, '--once'],
    { env: { ...process.env, ASYS_ENVIRONMENT_DIR: environment, ...(named === 'project' && { ASYS_DEFINITIONS_DIR: definitions }), DCOMP_IN_INFERENCE: `unix://${socket}` }, timeout: 15000 });
  const state = await queue.state('canonical');
  assert.equal(state.status, 'done', state.error);
  assert.equal(state.result.final, 'Worker finished');
  assert.equal(requests.length, 1);
  assert.ok(requests[0].context.messages.some(message => JSON.stringify(message).includes('Canonical assignment')));
  assert.deepEqual(await readdir(environment), named === 'project' ? ['tools.md'] : ['named.json']);
});
