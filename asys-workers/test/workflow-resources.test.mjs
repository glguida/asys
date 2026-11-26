import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdir, mkdtemp, readFile, readdir, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { setTimeout as sleep } from 'node:timers/promises';
import { writeJSON } from '../../asys-runtime/javascript/queue.mjs';
import { toolsOf, assistant, model } from './helpers.mjs';
import { agent } from '../src/agent.mjs';
import { workflowResources } from '../src/workflow-resources.mjs';

for (const innerPhase of [false, true]) {
  test(`coordinator actions reach the engine execution directory from ${innerPhase ? 'an inner phase' : 'a runtime queue assignment'}`, async t => {
    const workspace = await mkdtemp(join(tmpdir(), 'asys-action-routing-'));
    t.after(() => rm(workspace, { recursive: true, force: true }));
    const execution = join(workspace, 'jobs/coordinator');
    const queueRecord = join(workspace, 'runtime/environments/test/jobs/coordinator');
    const jobDirectory = innerPhase ? join(execution, 'attempts/1/implement') : execution;
    const environment = join(workspace, 'environment');
    for (const directory of [jobDirectory, queueRecord, join(environment, 'agents/test'),
      join(execution, 'actions/requests'), join(execution, 'actions/results')]) {
      await mkdir(directory, { recursive: true });
    }
    const entries = ['architecture', 'testing', 'services'].map(id => ({ id }));
    await writeFile(join(queueRecord, 'request.json'), JSON.stringify({
      directory: '../../../jobs/coordinator',
      metadata: { actions: { version: 1, entries } },
    }));
    const controller = new AbortController();
    const deadline = setTimeout(() => controller.abort(new Error('Engine received no action requests')), 3000);
    const accepted = new Map();
    const service = (async () => {
      while (!controller.signal.aborted) {
        for (const file of await readdir(join(execution, 'actions/requests'))) {
          if (!file.endsWith('.json') || accepted.has(file)) continue;
          const request = JSON.parse(await readFile(join(execution, 'actions/requests', file), 'utf8'));
          accepted.set(file, request);
          await writeJSON(join(execution, 'actions/results', file), { request, status: 'running' });
        }
        await sleep(10);
      }
    })();
    let calls = 0;
    const provider = {
      async listModels() { return { models: [model] }; },
      async *infer(request) {
        const context = JSON.parse(request.payload).context;
        let content, stopReason = 'toolUse';
        if (++calls === 1) {
          content = entries.map(({ id }) => ({ type: 'toolCall', id: `start-${id}`, name: 'start_action',
            arguments: { action: id, input: { request: id } } }));
        } else if (calls === 2) {
          const replies = context.messages.filter(message => message.role === 'toolResult');
          assert.equal(replies.length, 3);
          assert.equal(accepted.size, 3);
          for (const reply of replies) assert.equal(JSON.parse(reply.content[0].text).status, 'running');
          for (const [file, proposal] of accepted) {
            await writeJSON(join(execution, 'actions/results', file), {
              request: proposal, status: 'completed', result: { approved: true },
            });
          }
          content = [...accepted.values()].map(proposal => ({ type: 'toolCall', id: `wait-${proposal.action}`,
            name: 'wait_action', arguments: { id: proposal.id } }));
        } else {
          const replies = context.messages.filter(message => message.role === 'toolResult').slice(-3);
          assert.equal(replies.length, 3);
          for (const reply of replies) assert.deepEqual(JSON.parse(reply.content[0].text).result, { approved: true });
          content = [{ type: 'text', text: JSON.stringify({ final: 'All actions completed', exception: null }) }];
          stopReason = 'stop';
        }
        const message = assistant(content, stopReason);
        yield { payload: JSON.stringify({ type: 'done', reason: message.stopReason, message }) };
      },
    };
    try {
      const result = await agent({ job: { id: 'coordinator', directory: jobDirectory, workspace,
        result: join(jobDirectory, 'result.json'), input: { request: 'Coordinate three actions', maxSteps: 3 } },
        argv: ['--agent', 'test', '--model', 'fixture/model'],
        env: { ASYS_ENVIRONMENT_DIR: environment, ASYS_JOB_DIR: execution, ASYS_REQUEST: join(queueRecord, 'request.json') },
        signal: controller.signal }, { provider, event() {} });
      assert.equal(result.final, 'All actions completed');
      assert.equal(calls, 3);
      assert.deepEqual(await readdir(queueRecord), ['request.json']);
      if (innerPhase) assert.ok(!(await readdir(jobDirectory)).includes('actions'));
    } finally {
      clearTimeout(deadline);
      controller.abort();
      await service;
    }
  });
}

test('a coordinator automatically loads its declared extension and action tools in a real Pi session', async t => {
  const workspace = await mkdtemp(join(tmpdir(), 'asys-workflow-tools-'));
  t.after(() => rm(workspace, { recursive: true, force: true }));
  const jobDirectory = join(workspace, 'test-job');
  await mkdir(jobDirectory);
  const outerJob = join(workspace, 'outer-job');
  await mkdir(outerJob);
  const environment = join(workspace, 'environment');
  await mkdir(join(environment, 'agents/test'), {recursive:true});
  const extension = join(workspace, 'checks.mjs');
  await writeFile(extension, `export default function(pi) { pi.registerTool({
    name: 'check_contract', label: 'Check contract', description: 'Read the contract',
    parameters: {type:'object', properties:{}, additionalProperties:false},
    async execute() { return {content:[{type:'text',text:'Contract verified'}], details:{verified:true}}; }
  }); }`);
  await writeFile(join(outerJob, 'request.json'), JSON.stringify({ metadata: {
    extensions: [extension], actions: {version:1, entries:[{id:'review'}]}
  }}));
  let calls = 0;
  const provider = {
    async listModels() { return {models:[model]}; },
    async *infer(request) {
      const context = JSON.parse(request.payload).context;
      const names = toolsOf(context).map(tool => tool.name);
      for (const name of ['check_contract','list_actions','start_action','wait_action']) assert.equal(names.filter(n => n === name).length, 1);
      const message = ++calls === 1
        ? assistant([{type:'toolCall', id:'check', name:'check_contract', arguments:{}}], 'toolUse')
        : assistant([{type:'text',text:JSON.stringify({final:'Verified',exception:null})}]);
      if (calls === 2) assert.ok(context.messages.some(message => message.role === 'toolResult' && message.content.some(part => part.text === 'Contract verified')));
      yield {payload:JSON.stringify({type:'done',reason:message.stopReason,message})};
    }
  };
  const result = await agent({job:{id:'coordinator', directory:jobDirectory, workspace,
    result:join(jobDirectory,'result.json'), input:{request:'Check the contract',maxSteps:3}},
    argv:['--agent','test','--model','fixture/model'],
    env:{ASYS_ENVIRONMENT_DIR:environment, ASYS_REQUEST:join(outerJob,'request.json')},
    signal:new AbortController().signal}, {provider,event(){}});
  assert.equal(result.final,'Verified');
  assert.equal(calls,2);
});

test('workflow metadata is optional and malformed extension bindings fail before inference', async t => {
  const directory = await mkdtemp(join(tmpdir(), 'asys-workflow-resources-'));
  t.after(() => rm(directory,{recursive:true,force:true}));
  assert.deepEqual(workflowResources(directory),{extensions:[],tools:[]});
  await writeFile(join(directory,'request.json'),JSON.stringify({metadata:{extensions:['relative.mjs']}}));
  assert.throws(() => workflowResources(directory),/absolute paths/);
});

test('only workflow metadata that supports cancellation advertises cancel_action', async t => {
  const directory = await mkdtemp(join(tmpdir(), 'asys-workflow-cancel-'));
  t.after(() => rm(directory, { recursive: true, force: true }));
  for (const cancel of [false, true]) {
    await writeFile(join(directory, 'request.json'), JSON.stringify({ metadata: {
      actions: { version: 1, entries: [{ id: 'approval' }], cancel },
    } }));
    assert.equal(workflowResources(directory).tools.some(tool => tool.name === 'cancel_action'), cancel);
  }
});
