// The workflow/1 interpreter, through the same runtime, store and filesystem
// queue as BPMN runs. Documents are given in the resolved form the host sends.
import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdir, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { execFile, spawn } from 'node:child_process';
import { promisify } from 'node:util';
import { once } from 'node:events';
import { Environments } from '../../asys-runtime/javascript/environments.mjs';
import { AsyncStore as Store } from '../src/async-store.mjs';
import { WorkflowRuntime } from '../src/runtime.mjs';
import { FLOW_ENGINE } from '../src/flow.mjs';
import { GitWorkspaces } from '../src/git-workspaces.mjs';
import { Actions, actionTools } from '../../asys-workers/src/actions.mjs';
import { workflowResources } from '../../asys-workers/src/workflow-resources.mjs';
import { HumanService } from '../../asys-human-interface/src/human-service.mjs';
import { humanServer } from '../../asys-human-interface/src/human-server.mjs';
import { until } from './helpers.mjs';

const executor = fileURLToPath(new URL('../../asys-runtime/tools/asys-runtime', import.meta.url));
const worker = fileURLToPath(new URL('./job-worker.py', import.meta.url));
const coordinator = fileURLToPath(new URL('./coordinator.py', import.meta.url));
const executeGit = promisify(execFile);
const git = async (cwd, ...args) => (await executeGit('git', ['-c', 'user.name=Test', '-c', 'user.email=test@example.invalid', '-C', cwd, ...args])).stdout.trim();
async function gitFixture(t) {
  const f = await fixture(t), workspace = join(f.root, 'workspace');
  await git(workspace, 'init', '-q');
  await writeFile(join(workspace, '.gitignore'), 'executions\nsaved-work.txt\npartial.txt\n');
  await writeFile(join(workspace, 'base'), 'base\n');
  await git(workspace, 'add', '-A'); await git(workspace, 'commit', '-m', 'Base');
  f.git = new GitWorkspaces({ root: f.runtime.worktrees, workspace, id: 'run' });
  f.tree = async name => f.git.createWorktree(await f.git.prepareWorktree({ name }, workspace, name));
  f.commit = async (tree, name) => {
    await writeFile(join(tree.path, name), `${name}\n`);
    await git(tree.path, 'add', '--', name); await git(tree.path, 'commit', '-m', name);
    return git(tree.path, 'rev-parse', 'HEAD');
  };
  return f;
}

const document = (steps, extra = {}, files = {}) => ({ root: 'main.yaml', files: {
  'main.yaml': { data: { asys: 'workflow/1', name: 'Test', start: Object.keys(steps)[0], steps, ...extra }, calls: extra.calls ?? {} },
  ...files } });

async function fixture(t, { human = false } = {}) {
  const root = await mkdtemp(join(tmpdir(), 'asys-flow-'));
  await mkdir(join(root, 'workspace'));
  const environments = new Environments(join(root, 'runtime'));
  const state = join(root, 'workflow');
  const directory = join(root, 'env', 'test');
  await mkdir(directory, { recursive: true });
  let service, server;
  const env = { ...process.env, PYTHONDONTWRITEBYTECODE: '1' };
  if (human) {
    service = new HumanService(join(root, 'human'));
    server = humanServer(service);
    const path = join(root, 'human.sock');
    await new Promise((resolve, reject) => { server.once('error', reject); server.listen(path, resolve); });
    Object.assign(env, { DCOMP_IN_HUMAN: `unix://${path}`, DCOMP_COMPONENT_NAME: 'workers' });
  }
  await writeFile(join(directory, 'workers.json'), JSON.stringify({ version: 1, name: 'test', types: {
    program: { command: ['python3', worker] }, coordinator: { command: ['python3', coordinator] },
    ...(human && { human: { command: [process.execPath, fileURLToPath(new URL('../../asys-workers/tools/asys-human', import.meta.url))] } }),
  } }));
  const child = spawn('python3', [executor, 'run', directory, '--root', environments.root], { env, stdio: ['ignore', 'pipe', 'pipe'] });
  let errors = '';
  child.stderr.on('data', chunk => { errors += chunk; });
  const exited = once(child, 'exit');
  const f = { root, state, human: service, queue: environments.queue('test'), runtime: new WorkflowRuntime({ store: new Store(state), environments }),
    async start(workflow, variables = {}, id = 'run') {
      const { workflowId } = await this.runtime.loadWorkflow({ workflow });
      await this.runtime.startRun({ environment: 'test', id, workflowId, variablesJson: JSON.stringify(variables) });
      return workflowId;
    },
    jobs(id = 'run') { return Object.values(this.runtime.record(id).jobs); },
    async restart() {
      await this.runtime.close();
      this.runtime = new WorkflowRuntime({ store: new Store(state), environments });
      await this.runtime.recover();
    } };
  t.after(async () => {
    await f.runtime.close();
    child.kill('SIGTERM');
    const [code] = await exited;
    assert.equal(code, 0, errors);
    if (server) {
      server.closeConnections();
      await new Promise(resolve => server.close(resolve));
      service.close();
    }
    await rm(root, { recursive: true, force: true });
  });
  await until(async () => (await environments.list()).some(environment => environment.name === 'test'));
  return f;
}

async function settled(f, id = 'run') {
  return until(() => {
    const run = f.runtime.getRun({ id }).run;
    return ['completed', 'failed', 'cancelled'].includes(run.status) && run;
  }, { timeout: 20000 });
}

async function finished(f, id = 'run') {
  const run = await settled(f, id);
  assert.equal(run.status, 'completed', run.error);
  return { ...run, output: JSON.parse(run.outputJson), variables: JSON.parse(run.variablesJson) };
}

test('steps run in sequence, a switch chooses, and the file output is the result', async t => {
  const f = await fixture(t);
  await f.start(document({
    review: { run: 'program', input: { approved: true, topic: '${topic}', note: 'About ${topic}: ${count([1, 2])}' }, next: 'decide' },
    decide: { switch: [{ when: 'review.approved = false', next: 'rejected' }], default: 'accept' },
    accept: { run: 'program', input: { accepted: '${review.approved}' }, next: 'done' },
    rejected: { end: 'Rejected' },
    done: { end: 'Accepted' },
  }, { output: '${{topic: review.topic, accepted: accept.accepted}}' }), { topic: 'routes' });
  const run = await finished(f);
  assert.deepEqual(run.output, { topic: 'routes', accepted: true });
  assert.equal(run.variables.review.note, 'About routes: 2');
  assert.equal(f.runtime.record('run').engine, FLOW_ENGINE);
  assert.deepEqual(f.jobs().map(job => job.activityId), ['review', 'accept']);
});

test('a malformed expression is rejected when the workflow loads', async t => {
  const f = await fixture(t);
  await assert.rejects(f.runtime.loadWorkflow({ workflow: document({
    first: { run: 'program', input: { n: '${count(}' }, next: 'done' }, done: { end: 'Done' } }) }),
  /main\.yaml: steps\.first\.input: invalid FEEL/);
  await assert.rejects(f.runtime.loadWorkflow({ workflow: document({
    first: { repeat: { step: { run: 'program' }, until: 'step.n >' }, next: 'done' }, done: { end: 'Done' } }) }),
  /steps\.first\.repeat\.until/);
});

test('parallel branches join, and a group returns its steps results', async t => {
  const f = await fixture(t);
  await f.start(document({
    work: { parallel: ['search', 'implement'], join: 'evidence' },
    search: { group: { start: 'global', steps: {
      global: { run: 'program', input: { route: 'A' }, next: 'local' },
      local: { run: 'program', input: { route: '${global.route}B' } } } } },
    implement: { run: 'program', input: { code: 'route.py' } },
    evidence: { run: 'program', input: { route: '${search.local.route}', code: '${implement.code}' }, next: 'done' },
    done: { end: 'Done' },
  }));
  const run = await finished(f);
  assert.deepEqual(run.output, { route: 'AB', code: 'route.py' });
  assert.deepEqual(run.variables.search, { global: { route: 'A' }, local: { route: 'AB' } });
  assert.deepEqual(f.jobs().map(job => job.activityId).sort(), ['evidence', 'implement', 'search/global', 'search/local']);
});

test('for_each runs items in order or together, and until stops the rest', async t => {
  const f = await fixture(t);
  const hold = join(f.root, 'never');
  await f.start(document({
    each: { run: 'program', for_each: '${parts}', as: 'part', input: { part: '${part}', index: '${index}' }, next: 'ordered' },
    ordered: { run: 'program', for_each: '${parts}', sequential: true, input: { ok: '${item != "b"}' },
      until: '${count(ordered[ok = false]) > 0}', next: 'first' },
    first: { run: 'program', for_each: '${[1, 2, 3]}', input: { n: '${item}', wait: '${if item = 1 then null else hold}' },
      until: '${count(first) >= 1}', next: 'grouped' },
    grouped: { group: { start: 'square', steps: { square: { run: 'program', input: { n: '${item * item}' } } } }, for_each: '${[2, 3]}', next: 'done' },
    done: { end: 'Done' },
  }), { parts: ['a', 'b', 'c'], hold });
  const run = await finished(f);
  assert.deepEqual(run.variables.each, [{ part: 'a', index: 1 }, { part: 'b', index: 2 }, { part: 'c', index: 3 }]);
  assert.deepEqual(run.variables.ordered, [{ ok: true }, { ok: false }]);
  assert.deepEqual(run.variables.first, [{ n: 1, wait: null }]);
  assert.deepEqual(run.variables.grouped, [{ square: { n: 4 } }, { square: { n: 9 } }]);
  const stopped = f.jobs().filter(job => job.activityId === 'first' && job.input.n > 1);
  assert.equal(stopped.length, 2);
  for (const job of stopped) assert.equal((await f.queue.wait(job.id, { timeoutMs: 3000 })).status, 'cancelled');
});

test('a call runs another file with its inputs and returns its output', async t => {
  const f = await fixture(t);
  await f.start(document({
    review: { call: 'review.yaml', input: { request: 'Review ${topic}.' }, next: 'after' },
    after: { run: 'program', input: { verdict: '${review}' }, next: 'done' },
    done: { end: 'Done' },
  }, { calls: { 'review.yaml': 'review.yaml' } }, {
    'review.yaml': { calls: {}, data: { asys: 'workflow/1', start: 'check', output: '${check.request}', steps: {
      check: { run: 'program', input: { request: '${request}', secret: '${if topic = null then "hidden" else "leaked"}' }, next: 'end' },
      end: { end: 'Reviewed' } } } },
  }), { topic: 'routes' });
  const run = await finished(f);
  assert.equal(run.variables.after.verdict, 'Review routes.');
  // A called file sees its inputs, not the caller's variables.
  assert.equal(f.jobs().find(job => job.activityId === 'check').input.secret, 'hidden');
});

test('repeat runs its step until the condition holds, or max times', async t => {
  const f = await fixture(t);
  await f.start(document({
    polish: { repeat: { step: { run: 'program', input: { version: '${if polish = null then 1 else polish.version + 1}' } },
      until: '${step.version >= 3}' }, next: 'bounded' },
    bounded: { repeat: { step: { run: 'program', input: { n: 1 } }, max: 2 }, next: 'done' },
    done: { end: 'Done' },
  }));
  const run = await finished(f);
  assert.equal(f.jobs().filter(job => job.activityId === 'polish/step').length, 3);
  assert.deepEqual(run.variables.polish, { version: 3 });
  assert.equal(f.jobs().filter(job => job.activityId === 'bounded/step').length, 2);
});

test('a revision loop runs a step again as new work and sees the latest results', async t => {
  const f = await fixture(t);
  await f.start(document({
    draft: { run: 'program', input: { version: '${if draft = null then 1 else draft.version + 1}' }, next: 'check' },
    check: { switch: [{ when: 'draft.version < 2', next: 'draft' }], default: 'done' },
    done: { end: 'Done' },
  }));
  const run = await finished(f);
  assert.deepEqual(run.variables.draft, { version: 2 });
  assert.equal(new Set(f.jobs().map(job => job.id)).size, 2);
});

test('steps sharing a result name update one ledger, as BPMN result variables do', async t => {
  const f = await fixture(t);
  // Two steps write ledger; the loop reads whichever wrote last.
  const workflowId = (await f.runtime.loadWorkflow({ workflowJson: JSON.stringify(document({
    open: { run: 'program', result: 'ledger', input: { count: 1 }, next: 'bump' },
    bump: { run: 'program', result: 'ledger', input: { count: '${ledger.count + 1}' }, next: 'enough' },
    enough: { switch: [{ when: 'ledger.count < 3', next: 'bump' }], default: 'done' },
    done: { end: 'Counted' },
  })) })).workflowId;
  await f.runtime.startRun({ environment: 'test', id: 'run', workflowId, variablesJson: '{}' });
  const run = await finished(f);
  assert.deepEqual(run.variables.ledger, { count: 3 });
  assert.deepEqual(run.variables.open, { count: 1 });
  assert.equal(f.jobs().filter(job => job.activityId === 'bump').length, 2);
});

test('on_error continues with the failure, and on_timeout cancels the work', async t => {
  const f = await fixture(t);
  await f.start(document({
    risky: { run: 'program', input: { fail: true }, on_error: 'report' },
    report: { run: 'program', input: { saw: '${risky.exception}' }, next: 'slow' },
    slow: { run: 'program', input: { wait: '${hold}' }, timeout: 'PT0.3S', on_timeout: 'done', next: 'done' },
    done: { end: 'Done' },
  }), { hold: join(f.root, 'never') });
  const run = await finished(f);
  assert.match(run.variables.report.saw, /17|failed/);
  assert.match(run.variables.slow.exception, /timed out/);
  const slow = f.jobs().find(job => job.activityId === 'slow');
  assert.equal((await f.queue.wait(slow.id, { timeoutMs: 3000 })).status, 'cancelled');
});

test('a failure fails the run, and resume reruns only the failed job', async t => {
  const f = await fixture(t);
  await f.start(document({
    first: { run: 'program', input: { step: 'first' }, next: 'flaky' },
    flaky: { run: 'program', input: { failOnce: true }, next: 'done' },
    done: { end: 'Done' },
  }));
  const failed = await settled(f);
  assert.equal(failed.status, 'failed');
  const [first] = f.jobs().filter(job => job.activityId === 'first');
  await f.runtime.resumeRun({ id: 'run' });
  await finished(f);
  assert.deepEqual(f.jobs().filter(job => job.activityId === 'first').map(job => job.id), [first.id]);
  assert.ok(f.jobs().find(job => job.activityId === 'flaky').metadata.retry_of);
});

for (const legacy of [false, true]) test(`cancel and resume retain finished work and replace interrupted jobs${legacy ? ' from an older checkpoint' : ''}`, async t => {
  const f = await fixture(t);
  const hold = join(f.root, 'release');
  await f.start(document({
    first: { run: 'program', input: { step: 'first' }, next: 'split' },
    split: { parallel: ['quick', 'slow'], join: 'done' },
    quick: { run: 'program', input: { step: 'quick' } },
    slow: { call: 'child.yaml', input: { hold: '${hold}' } },
    done: { end: 'Done' },
  }, { calls: { 'child.yaml': 'child.yaml' } }, {
    'child.yaml': { calls: {}, data: { asys: 'workflow/1', start: 'inside', steps: {
      inside: { run: 'program', input: { wait: '${hold}', step: 'slow' }, next: 'done' },
      done: { end: 'Done' },
    } } },
  }), { hold });
  const first = await until(() => f.jobs().find(job => job.activityId === 'first' && job.status === 'completed'));
  const quick = await until(() => f.jobs().find(job => job.activityId === 'quick' && job.status === 'completed'));
  const slow = await until(() => f.jobs().find(job => job.activityId === 'inside' && job.status === 'submitted'));
  assert.equal((await f.runtime.cancelRun({ id: 'run' })).run.status, 'cancelled');
  assert.equal((await f.queue.wait(slow.id, { timeoutMs: 3000 })).status, 'cancelled');
  if (legacy) {
    const record = f.runtime.record('run');
    delete record.recovery;
    await f.runtime.store.save(record);
  }
  await f.restart();
  assert.equal(f.runtime.getRun({ id: 'run' }).run.status, 'cancelled');
  await writeFile(hold, 'continue');
  await f.runtime.resumeRun({ id: 'run' });
  await finished(f);
  assert.equal(f.jobs().find(job => job.activityId === 'first').id, first.id);
  assert.equal(f.jobs().find(job => job.activityId === 'quick').id, quick.id);
  const replacement = f.jobs().find(job => job.activityId === 'inside');
  assert.notEqual(replacement.id, slow.id);
  assert.equal(replacement.metadata.retry_of, slow.id);
  assert.equal((await f.queue.state(slow.id)).status, 'cancelled');
});

test('cancel and resume restore a coordinator and its called action without repeating completed work', async t => {
  const f = await fixture(t);
  const hold = join(f.root, 'release');
  await f.start(document({
    first: { run: 'program', input: { step: 'first' }, next: 'project' },
    project: { choose: { coordinator: 'coordinator', actions: ['module'], input: {
      select: [{ action: 'module', input: { hold: '${hold}' } }],
    } }, next: 'done' },
    module: { call: 'child.yaml', input: { hold: '${input.hold}' } },
    done: { end: 'Done' },
  }, { calls: { 'child.yaml': 'child.yaml' } }, {
    'child.yaml': { calls: {}, data: { asys: 'workflow/1', start: 'before', steps: {
      before: { run: 'program', input: { step: 'module-before' }, next: 'inside' },
      inside: { run: 'program', input: { wait: '${hold}' }, next: 'done' },
      done: { end: 'Done' },
    } } },
  }), { hold });
  const before = await until(() => f.jobs().find(job => job.activityId === 'before' && job.status === 'completed'));
  const inside = await until(() => f.jobs().find(job => job.activityId === 'inside' && job.status === 'submitted'));
  const project = f.jobs().find(job => job.activityId === 'project');
  await f.runtime.cancelRun({ id: 'run' });
  await Promise.all([inside, project].map(job => f.queue.wait(job.id, { timeoutMs: 3000 })));
  await f.restart();
  await writeFile(hold, 'continue');
  await f.runtime.resumeRun({ id: 'run' });
  await finished(f);
  assert.equal(f.jobs().find(job => job.activityId === 'before').id, before.id);
  assert.equal(f.jobs().find(job => job.activityId === 'inside').metadata.retry_of, inside.id);
  assert.equal(f.jobs().find(job => job.activityId === 'project').metadata.retry_of, project.id);
});

test('a wait takes a message sent before or after it starts, across a restart', async t => {
  const f = await fixture(t);
  await f.start(document({
    early: { wait: 'go', next: 'approval' },
    approval: { wait: 'approved', next: 'done' },
    done: { end: 'Done' },
  }));
  await f.runtime.sendMessage({ runId: 'run', target: 'approved', id: 'm2', payloadJson: '{"by":"me"}' });
  await f.runtime.sendMessage({ runId: 'run', target: 'go', id: 'm1', payloadJson: '{"n":1}' });
  const run = await finished(f);
  assert.deepEqual([run.variables.early, run.variables.approval], [{ n: 1 }, { by: 'me' }]);

  await f.start(document({ approval: { wait: 'approved', next: 'done' }, done: { end: 'Done' } }), {}, 'later');
  await until(() => f.runtime.getRun({ id: 'later' }).run.status === 'waiting');
  await f.restart();
  await assert.rejects(f.runtime.sendMessage({ runId: 'later', target: 'unknown', id: 'x', payloadJson: '{}' }), /wait step/);
  await f.runtime.sendMessage({ runId: 'later', target: 'approved', id: 'm', payloadJson: '{"ok":true}' });
  assert.deepEqual((await finished(f, 'later')).variables.approval, { ok: true });
});

test('a delay survives a restart and compensate undoes completed steps latest first', async t => {
  const f = await fixture(t);
  await f.start(document({
    reserve: { run: 'program', input: { step: 'reserve' }, undo: 'release', next: 'charge' },
    charge: { run: 'program', input: { step: 'charge' }, undo: 'refund', next: 'pause' },
    pause: { delay: 'PT0.5S', next: 'rollback' },
    rollback: { compensate: 'all', next: 'done' },
    release: { run: 'program', input: { undone: 'reserve' } },
    refund: { run: 'program', input: { undone: 'charge' } },
    done: { end: 'Rolled back' },
  }));
  await until(() => f.runtime.getRun({ id: 'run' }).run.status === 'waiting');
  await f.restart();
  const run = await finished(f);
  assert.deepEqual(f.jobs().map(job => job.activityId), ['reserve', 'charge', 'refund', 'release']);
  assert.deepEqual(run.variables.refund, { undone: 'charge' });
});

test('a coordinator chooses actions, which read its request as message', async t => {
  const f = await fixture(t);
  await f.start(document({
    build: { choose: { coordinator: 'coordinator', actions: ['module', 'unused'],
      input: { select: [{ action: 'module', input: { name: 'a' } }, { action: 'module', input: { name: 'b' } }] } }, next: 'done' },
    module: { run: 'program', input: { built: '${message.name}' }, description: 'Build one module.' },
    unused: { run: 'program', input: {} },
    done: { end: 'Done' },
  }));
  const run = await finished(f);
  assert.deepEqual(run.variables.build.module, [{ built: 'a' }, { built: 'b' }]);
  assert.deepEqual(run.variables.build.unused, []);
  assert.deepEqual(run.variables.build.report, [{ built: 'a' }, { built: 'b' }]);
  const job = f.jobs().find(job => job.activityId === 'build');
  assert.deepEqual(job.metadata.actions.entries[0], { id: 'module', name: 'module', description: 'Build one module.', inputPaths: ['message.name'] });
});

async function cancellableActions(f, hold, steps, { cancel = true } = {}) {
  await f.start(document({
    coordinate: { choose: { coordinator: 'coordinator', actions: Object.keys(steps), input: { select: [], hold } }, next: 'done' },
    ...steps, done: { end: 'Done' },
  }));
  const job = await until(() => f.jobs().find(job => job.metadata?.actions && job.status === 'submitted'));
  assert.equal(job.metadata.actions.cancel === true, cancel);
  return new Actions((await f.queue.paths(job.id)).directory, job.metadata.actions.entries, { cancel });
}

test('cancel_action withdraws a claimed native Human request and preserves coordinator and sibling', async t => {
  const f = await fixture(t, { human: true }), hold = join(f.root, 'finish'), release = join(f.root, 'release');
  const actions = await cancellableActions(f, hold, {
    approval: { run: 'human', input: { prompt: 'Obsolete question' } },
    work: { run: 'program', input: { wait: release, value: 'sibling result' } },
  });
  const approval = await actions.start('owner-question', 'approval');
  const work = await actions.start('sibling', 'work');
  const task = await until(() => f.human.listTasks().tasks[0]);
  const { token } = f.human.claimTask({ id: task.id, claimant: 'owner', claimId: 'claim' });
  const result = await actions.cancel(approval.id, { signal: AbortSignal.timeout(10000) });
  assert.deepEqual(result, { id: approval.id, action: 'approval', status: 'cancelled' });
  await until(() => f.human.getTask({ id: task.id }).task.status === 'cancelled');
  assert.throws(() => f.human.completeTask({ id: task.id, token, completionId: 'late', resultJson: 'true' }), /no longer waiting/);
  assert.ok(!['failed', 'cancelled', 'completed'].includes(f.runtime.getRun({ id: 'run' }).run.status));
  assert.equal((await actions.list()).actions[work.id].status, 'running');
  assert.deepEqual(await actions.cancel(approval.id), result);
  const before = f.jobs().map(job => job.id);
  await f.restart();
  assert.deepEqual(await actions.wait(approval.id), result);
  assert.deepEqual(f.jobs().map(job => job.id), before);
  await writeFile(release, 'go');
  assert.equal((await actions.wait(work.id)).result.value, 'sibling result');
  await writeFile(hold, 'done');
  await finished(f);
});

test('cancel_action replays persisted intent after engine restart before queue cancellation', async t => {
  const f = await fixture(t), hold = join(f.root, 'finish');
  const actions = await cancellableActions(f, hold, {
    work: { run: 'program', input: { wait: join(f.root, 'never') } },
  });
  const work = await actions.start('work', 'work');
  const job = await until(() => f.jobs().find(job => job.activityId === 'work' && job.status === 'submitted'));
  const execution = f.runtime.active.get('run');
  let interrupted = false;
  execution.queue.cancel = async id => { interrupted = true; return f.queue.state(id); };
  const pending = actions.cancel(work.id, { signal: AbortSignal.timeout(10000) });
  pending.catch(() => {});
  await until(() => interrupted && job.cancelRequested);
  assert.ok(['pending', 'running'].includes((await f.queue.state(job.id)).status));
  await f.restart();
  assert.equal((await pending).status, 'cancelled');
  assert.equal((await f.queue.wait(job.id)).status, 'cancelled');
  assert.equal(f.jobs().filter(entry => entry.activityId === 'work').length, 1);
  assert.equal((await actions.cancel(work.id)).status, 'cancelled');
  await writeFile(hold, 'done');
  await finished(f);
});

test('cancel_action preserves a real queue completion that wins the cancellation race', async t => {
  const f = await fixture(t), hold = join(f.root, 'finish'), release = join(f.root, 'release');
  const actions = await cancellableActions(f, hold, {
    work: { run: 'program', input: { wait: release, answer: 'actual result' } },
  });
  const work = await actions.start('work', 'work');
  const job = await until(() => f.jobs().find(job => job.activityId === 'work' && job.status === 'submitted'));
  const execution = f.runtime.active.get('run'), cancel = execution.queue.cancel.bind(execution.queue);
  let raced = false;
  execution.queue.cancel = async id => {
    if (id === job.id) {
      raced = true;
      await writeFile(release, 'go');
      assert.equal((await f.queue.wait(id)).status, 'done');
    }
    return cancel(id);
  };
  const result = await actions.cancel(work.id, { signal: AbortSignal.timeout(10000) });
  assert.equal(raced, true);
  assert.equal(result.status, 'completed');
  assert.equal(result.result.answer, 'actual result');
  assert.deepEqual(await actions.cancel(work.id), result);
  await writeFile(hold, 'done');
  await finished(f);
});

test('cancel_action stops a nested wait without starting its later job', async t => {
  const f = await fixture(t), hold = join(f.root, 'finish');
  const actions = await cancellableActions(f, hold, {
    group: { group: { start: 'waiting', steps: {
      waiting: { wait: 'owner-message', next: 'after' }, after: { run: 'program', input: { unexpected: true } },
    } } },
  });
  const group = await actions.start('group', 'group');
  await until(() => f.runtime.getEvents({ runId: 'run', limit: 1000 }).events.some(event => event.type === 'step.waiting'));
  assert.equal((await actions.cancel(group.id, { signal: AbortSignal.timeout(10000) })).status, 'cancelled');
  assert.equal(f.jobs().length, 1);
  await writeFile(hold, 'done');
  await finished(f);
});

test('cancel_action recovers persisted cancellation of a nested message wait', async t => {
  const f = await fixture(t), hold = join(f.root, 'finish');
  const actions = await cancellableActions(f, hold, {
    group: { group: { start: 'waiting', steps: {
      waiting: { wait: 'owner-message', next: 'after' }, after: { run: 'program', input: { unexpected: true } },
    } } },
  });
  const group = await actions.start('group', 'group');
  await until(() => f.runtime.getEvents({ runId: 'run', limit: 1000 }).events.some(event => event.type === 'step.waiting'));
  const execution = f.runtime.active.get('run');
  let interrupted = false;
  execution.cancelActionFrame = async frame => {
    // Stop after the intent is durable, before the existing wait is aborted.
    frame.cancelRequested = true;
    await execution.checkpoint();
    interrupted = true;
  };
  const pending = actions.cancel(group.id, { signal: AbortSignal.timeout(3000) });
  pending.catch(() => {});
  await until(() => interrupted);
  const jobs = f.jobs().map(job => job.id);
  try {
    await f.restart();
    assert.equal((await pending).status, 'cancelled');
    assert.deepEqual(f.jobs().map(job => job.id), jobs);
    assert.deepEqual(await actions.cancel(group.id), { id: group.id, action: 'group', status: 'cancelled' });
    await writeFile(hold, 'done');
    await finished(f);
  } finally {
    // A regression must also release its stuck waiter so fixture shutdown can finish.
    if (f.runtime.active.get('run')?.waiters.get('owner-message')?.length) {
      await f.runtime.sendMessage({ runId: 'run', target: 'owner-message', id: 'cleanup', payloadJson: 'null' });
    }
  }
});

test('cancel_action during workspace preparation does not publish a new job', async t => {
  const f = await fixture(t), hold = join(f.root, 'finish');
  const actions = await cancellableActions(f, hold, {
    work: { run: 'program', workspace: join(f.root, 'workspace'), input: { unexpected: true } },
  });
  const execution = f.runtime.active.get('run'), directory = execution.git.directory.bind(execution.git);
  let preparing = false, release;
  const preparation = new Promise(resolve => { release = resolve; });
  execution.git.directory = async path => {
    const result = await directory(path);
    preparing = true;
    await preparation;
    return result;
  };
  try {
    const work = await actions.start('work', 'work');
    await until(() => preparing);
    const pending = actions.cancel(work.id, { signal: AbortSignal.timeout(10000) });
    pending.catch(() => {});
    await until(() => Object.values(execution.state.frames).some(frame => frame.cursor === 'work' && frame.cancelRequested));
    release();
    assert.equal((await pending).status, 'cancelled');
    assert.equal(f.jobs().length, 1);
    await writeFile(hold, 'done');
    await finished(f);
  } finally {
    release();
  }
});

for (const oldMetadata of [false, true]) test(`cancel_action accepts inherited action IDs after cancelled-run resume replaces the coordinator job (old metadata: ${oldMetadata})`, async t => {
  const f = await fixture(t), hold = join(f.root, 'finish');
  const queue = f.runtime.environments.queue.bind(f.runtime.environments);
  if (oldMetadata) f.runtime.environments.queue = name => {
    const value = queue(name), submit = value.submit.bind(value);
    value.submit = (type, id, options) => {
      // Simulate the old native engine before its immutable job publication.
      if (options.metadata?.actions) delete options.metadata.actions.cancel;
      return submit(type, id, options);
    };
    return value;
  };
  const actions = await cancellableActions(f, hold, {
    work: { run: 'program', input: { wait: join(f.root, 'never') } },
  }, { cancel: !oldMetadata });
  f.runtime.environments.queue = queue;
  const work = await actions.start('inherited-work', 'work');
  const originalWork = await until(() => f.jobs().find(job => job.activityId === 'work' && job.status === 'submitted'));
  const originalCoordinator = f.jobs().find(job => job.metadata?.actions);
  const originalRequest = await readFile(join(f.queue.directory(originalCoordinator.id), 'request.json'), 'utf8');
  await f.runtime.cancelRun({ id: 'run' });
  await Promise.all([originalWork, originalCoordinator].map(job => f.queue.wait(job.id)));
  await f.runtime.resumeRun({ id: 'run' });
  const coordinator = await until(() => f.jobs().find(job => job.metadata?.actions
    && job.id !== originalCoordinator.id && job.status === 'submitted'));
  const directory = (await f.queue.paths(coordinator.id)).directory;
  assert.equal((await f.queue.request(coordinator.id)).metadata.actions.cancel, true);
  assert.ok(workflowResources(directory, join(f.queue.directory(coordinator.id), 'request.json'))
    .tools.some(tool => tool.name === 'cancel_action'));
  assert.equal(await readFile(join(f.queue.directory(originalCoordinator.id), 'request.json'), 'utf8'), originalRequest);
  const inherited = new Actions(directory, coordinator.metadata.actions.entries, { cancel: true });
  await until(async () => (await inherited.list()).actions[work.id]?.status === 'running');
  await assert.rejects(readFile(join(directory, 'actions/requests', `${work.id}.json`)), { code: 'ENOENT' });
  const replacement = await until(() => f.jobs().find(job => job.activityId === 'work' && job.status === 'submitted'));
  assert.notEqual(replacement.id, originalWork.id);
  const result = await inherited.cancel(work.id, { signal: AbortSignal.timeout(10000) });
  assert.deepEqual(result, { id: work.id, action: 'work', status: 'cancelled' });
  assert.equal((await f.queue.wait(replacement.id)).status, 'cancelled');
  assert.deepEqual(await inherited.cancel(work.id), result);
  assert.ok(!['failed', 'cancelled', 'completed'].includes(f.runtime.getRun({ id: 'run' }).run.status));
  await writeFile(hold, 'done');
  await finished(f);
});

test('grouped actions reject encoded input, let the coordinator retry, and preserve the exact assignment', async t => {
  const f = await fixture(t), hold = join(f.root, 'finish-coordinator');
  const assignment = 'Implement one HAL feature. Acceptance: targeted tests pass. Do not repeat the full project.';
  await f.start(document({
    surgeon: { choose: { coordinator: 'coordinator', actions: ['implement'], input: { select: [], hold } }, next: 'done' },
    implement: { group: { start: 'outcome', steps: {
      outcome: { run: 'program', input: {
        request: 'Assignment and acceptance criteria:\n${message.request}\n\nProject context:\n${request}',
      }, next: 'after' },
      // This depends on a result that does not exist at the dispatch boundary.
      after: { run: 'program', input: { request: '${"Reviewed: " + outcome.request}' } },
    } } },
    done: { end: 'Done' },
  }), { request: 'Reimplement the whole OS' });
  const surgeon = await until(() => f.jobs().find(job => job.metadata?.actions && job.status === 'submitted'));
  const entries = surgeon.metadata.actions.entries;
  const actions = new Actions((await f.queue.paths(surgeon.id)).directory, entries);
  const start = actionTools(actions).find(tool => tool.name === 'start_action');
  assert.match(start.description, /implement reads message\.request/);
  await assert.rejects(start.execute('bad', { action: 'implement', input: JSON.stringify({ request: assignment }) }),
    /implement: invalid action input:.*request.*object.*JSON-encoded string/);
  assert.equal(f.jobs().length, 1, 'no work starts for the malformed call');
  assert.ok(!['failed', 'cancelled'].includes(f.runtime.getRun({ id: 'run' }).run.status));
  const accepted = (await start.execute('corrected', { action: 'implement', input: { request: assignment } })).details;
  const completed = await actions.wait(accepted.id);
  const expected = `Assignment and acceptance criteria:\n${assignment}\n\nProject context:\nReimplement the whole OS`;
  assert.equal(completed.result.outcome.request, expected);
  assert.equal(f.jobs().find(job => job.activityId === 'implement/outcome').input.request, expected);
  assert.equal(completed.result.after.request, `Reviewed: ${expected}`);
  await writeFile(hold, 'done');
  await finished(f);
  assert.equal(f.runtime.getEvents({ runId: 'run', limit: 1000 }).events.filter(event => event.type === 'job.failed').length, 0);
});

test('a nested coordinator receives the outer assignment and dispatches its own message', async t => {
  const f = await fixture(t), hold = join(f.root, 'finish-surgeon');
  await f.start(document({
    surgeon: { choose: { coordinator: 'coordinator', actions: ['testing'], input: { select: [], hold } }, next: 'done' },
    testing: { group: { start: 'reply', steps: {
      reply: { choose: { coordinator: 'coordinator', actions: ['deliver'], input: {
        request: 'Mode: ${message.mode}. Surgeon asks: ${message.request}',
        select: [{ action: 'deliver', input: { feature: 'Test just the assigned feature' } }],
      } } },
      deliver: { group: { start: 'outcome', steps: {
        outcome: { run: 'program', input: { request: '${message.feature}' } },
      } } },
    } } },
    done: { end: 'Done' },
  }));
  const surgeon = await until(() => f.jobs().find(job => job.activityId === 'surgeon' && job.status === 'submitted'));
  assert.deepEqual(surgeon.metadata.actions.entries[0].inputPaths, ['message.mode', 'message.request']);
  const actions = new Actions((await f.queue.paths(surgeon.id)).directory, surgeon.metadata.actions.entries);
  const input = { mode: 'assess', request: 'Assess the HAL feature' };
  await assert.rejects(actions.start('bad', 'testing', JSON.stringify(input)), /testing: invalid action input/);
  assert.equal(f.jobs().length, 1);
  const accepted = await actions.start('corrected', 'testing', input);
  await actions.wait(accepted.id);
  const tester = f.jobs().find(job => job.activityId === 'testing/reply');
  assert.equal(tester.input.request, 'Mode: assess. Surgeon asks: Assess the HAL feature');
  assert.deepEqual(tester.metadata.actions.entries[0].inputPaths, ['message.feature']);
  assert.equal(f.jobs().find(job => job.activityId === 'testing/deliver/outcome').input.request, 'Test just the assigned feature');
  await writeFile(hold, 'done');
  await finished(f);
});

test('action validation respects optional fields, scalar messages, repeat wrappers and loop locals', async t => {
  const f = await fixture(t), hold = join(f.root, 'finish-coordinator');
  await f.start(document({
    choose: { choose: { coordinator: 'coordinator', actions: ['optional', 'scalar', 'repeat', 'loop', 'args'], input: { select: [], hold } }, next: 'done' },
    optional: { group: { start: 'work', steps: {
      work: { run: 'program', input: { request: '${if message.request = null then "Default" else message.request}' } },
    } } },
    scalar: { run: 'program', input: { request: '${message}' } },
    repeat: { repeat: { max: 1, step: { group: { start: 'work', steps: {
      work: { run: 'program', input: { request: '${message.request}' } },
    } } } } },
    loop: { for_each: '${message.parts}', as: 'part', group: { start: 'work', steps: {
      work: { run: 'program', input: { request: '${"Part: " + part}' } },
    } } },
    args: { run: 'program', args: ['${"--part=" + message.part}'] },
    done: { end: 'Done' },
  }));
  const coordinatorJob = await until(() => f.jobs().find(job => job.metadata?.actions && job.status === 'submitted'));
  const actions = new Actions((await f.queue.paths(coordinatorJob.id)).directory, coordinatorJob.metadata.actions.entries);
  for (const [id, action, input, expected] of [
    ['optional', 'optional', {}, { work: { request: 'Default' } }],
    ['scalar', 'scalar', 'A plain string', { request: 'A plain string' }],
    ['repeat', 'repeat', { request: 'One feature' }, { work: { request: 'One feature' } }],
    ['loop', 'loop', { parts: ['A'] }, [{ work: { request: 'Part: A' } }]],
  ]) {
    const accepted = await actions.start(id, action, input);
    assert.deepEqual((await actions.wait(accepted.id)).result, expected);
  }
  await assert.rejects(actions.start('bad-repeat', 'repeat', '{"request":"Lost"}'), /repeat: invalid action input/);
  await assert.rejects(actions.start('bad-args', 'args', {}), /args: invalid action input/);
  assert.equal(f.jobs().filter(job => job.activityId === 'args').length, 0);
  await writeFile(hold, 'done');
  await finished(f);
});

test('a failed action stops a coordinator that keeps waiting, and resume retries its failed job', async t => {
  const f = await fixture(t);
  await f.start(document({
    build: { choose: { coordinator: 'coordinator', actions: ['module'],
      input: { ignoreFailure: true, select: [{ action: 'module' }] } }, next: 'done' },
    module: { run: 'program', input: { failOnce: true } },
    done: { end: 'Done' },
  }));
  const run = await until(() => {
    const current = f.runtime.getRun({ id: 'run' }).run;
    return current.status === 'failed' && current;
  }, { timeout: 3000 });
  assert.match(run.error, /action module failed/);
  const failed = f.jobs().find(job => job.activityId === 'module');
  const leader = f.jobs().find(job => job.activityId === 'build');
  assert.equal(failed.status, 'failed');
  assert.equal(leader.cancelRequested, true);
  await f.runtime.resumeRun({ id: 'run' });
  await finished(f);
  assert.equal(f.jobs().filter(job => job.activityId === 'module' && job.status === 'completed').length, 1);
});

test('recovery resumes nested frames without running finished or submitted jobs again', async t => {
  const f = await fixture(t);
  const release = join(f.root, 'release');
  await f.start(document({
    work: { parallel: ['left', 'right'], join: 'after' },
    left: { group: { start: 'one', steps: { one: { run: 'program', input: { n: 1 }, next: 'two' },
      two: { run: 'program', input: { wait: release } } } } },
    right: { run: 'program', input: { side: 'right' } },
    after: { run: 'program', input: { both: '${[left.two.wait, right.side]}' }, next: 'done' },
    done: { end: 'Done' },
  }));
  await until(() => f.jobs().some(job => job.activityId === 'left/two' && job.status === 'submitted')
    && f.jobs().some(job => job.activityId === 'right' && job.status === 'completed'));
  const before = f.jobs().map(job => job.id);
  await f.restart();
  await writeFile(release, 'go');
  const run = await finished(f);
  assert.deepEqual(run.variables.after.both, [release, 'right']);
  assert.equal(f.jobs().length, 4);
  assert.ok(before.every(id => f.jobs().some(job => job.id === id)));
});

test('called workflow jobs carry only the extensions selected in their own file', async t => {
  const f = await fixture(t);
  const workflow = document({
    local: {run:'program', input:{where:'root'}, next:'child'},
    child: {call:'child.yaml', next:'done'}, done:{end:'child'}
  }, {calls:{'child.yaml':'nested/child.yaml'}}, {
    'nested/child.yaml': {data:{asys:'workflow/1', start:'work', steps:{work:{run:'program', input:{where:'child'}}}},
      calls:{}, extensions:{program:['/opt/asys/workflow-extensions/child/index.mjs']}}
  });
  workflow.files['main.yaml'].extensions = {coordinator:['/opt/asys/workflow-extensions/root/index.mjs']};
  await f.start(workflow);
  await finished(f);
  const jobs = f.jobs();
  assert.deepEqual(jobs.find(job => job.input.where === 'root').metadata.extensions,[]);
  assert.deepEqual(jobs.find(job => job.input.where === 'child').metadata.extensions,
    ['/opt/asys/workflow-extensions/child/index.mjs']);
});

test('a workspace on a group propagates through a called flow and its nested coordinator actions', async t => {
  const f = await gitFixture(t);
  await f.start(document({
    checkout: { worktree: { name: 'team' }, next: 'team' },
    team: { group: { start: 'call', steps: { call: { call: 'team.yaml', input: { request: 'component' } } } },
      workspace: '${checkout.path}', next: 'done' },
    done: { end: 'Done' },
  }, { calls: { 'team.yaml': 'team.yaml' } }, {
    'team.yaml': { data: { asys: 'workflow/1', start: 'choose', steps: {
      choose: { choose: { coordinator: 'coordinator', actions: ['work'], input: { select: [{ action: 'work' }] } }, next: 'done' },
      work: { run: 'program', input: { step: 'component' } }, done: { end: 'Done' },
    } }, calls: {} },
  }));
  const run = await finished(f), path = run.variables.checkout.path;
  assert.ok(f.jobs().every(job => job.workspace === path));
  for (const job of f.jobs()) assert.equal((await f.queue.paths(job.id)).workspace, path);
  assert.equal(await readFile(join(path, 'component.txt'), 'utf8'), 'component');
  assert.equal(await git(join(f.root, 'workspace'), 'status', '--porcelain'), '');
});

test('for_each scopes evaluate workspace selection for each team', async t => {
  const f = await gitFixture(t), a = await f.tree('kernel'), b = await f.tree('adapter');
  await f.start(document({
    teams: { group: { start: 'work', steps: { work: { run: 'program', input: { step: '${item.name}' } } } },
      for_each: '${teams_input}', workspace: '${item.path}', next: 'done' }, done: { end: 'Done' },
  }), { teams_input: [a, b] });
  const run = await finished(f);
  assert.deepEqual(run.variables.teams.map(item => item.work.step), ['kernel', 'adapter']);
  assert.deepEqual(f.jobs().map(job => job.workspace).sort(), [a.path, b.path].sort());
});

test('parallel merge activities serialize preparation and preserve both contributions', async t => {
  const f = await gitFixture(t), a = await f.tree('kernel'), b = await f.tree('adapter'), target = await f.tree('integration');
  const first = await f.commit(a, 'kernel.c'), second = await f.commit(b, 'adapter.c');
  await f.start(document({
    integrate: { parallel: ['first', 'second'], join: 'done' },
    first: { merge: { commit: '${first_commit}', into: '${target}' } },
    second: { merge: { commit: '${second_commit}', into: '${target}' } }, done: { end: 'Done' },
  }), { first_commit: first, second_commit: second, target: target.path });
  await finished(f);
  assert.equal(await readFile(join(target.path, 'kernel.c'), 'utf8'), 'kernel.c\n');
  assert.equal(await readFile(join(target.path, 'adapter.c'), 'utf8'), 'adapter.c\n');
  assert.equal(f.jobs().length, 0);
});

test('a merge conflict reaches on_error with source, baseline and conflict paths', async t => {
  const f = await gitFixture(t), a = await f.tree('kernel'), b = await f.tree('adapter'), target = await f.tree('candidate');
  const first = await f.commit(a, 'shared.c');
  // Different contents on the two branches trigger a real content conflict.
  await writeFile(join(b.path, 'shared.c'), 'adapter changes\n'); await git(b.path, 'add', 'shared.c'); await git(b.path, 'commit', '-m', 'Different');
  const incoming = await git(b.path, 'rev-parse', 'HEAD');
  await f.git.merge(await f.git.prepareMerge({ commit: first, into: target.path }, join(f.root, 'workspace'), 'first'));
  await f.start(document({
    merge_component: { merge: { commit: '${incoming}', into: '${target}' }, on_error: 'report', next: 'done' },
    report: { run: 'program', input: { conflict: '${merge_component}' }, next: 'done' }, done: { end: 'Done' },
  }), { incoming, target: target.path });
  const run = await finished(f);
  assert.deepEqual(run.variables.report.conflict.conflicts, ['shared.c']);
  assert.equal(run.variables.report.conflict.source, incoming);
  assert.equal(run.variables.report.conflict.status, 'conflict');
});

test('cancel and resume keep the same worktree and replace only its interrupted worker job', async t => {
  const f = await gitFixture(t), release = join(f.root, 'release-team');
  await f.start(document({
    checkout: { worktree: { name: 'team' }, next: 'work' },
    work: { run: 'program', workspace: '${checkout.path}', input: { wait: '${release}' }, next: 'done' }, done: { end: 'Done' },
  }), { release });
  await until(() => f.jobs().some(job => job.status === 'submitted'));
  const first = f.jobs()[0], path = first.workspace;
  await f.runtime.cancelRun({ id: 'run' });
  await f.restart();
  await f.runtime.resumeRun({ id: 'run' });
  await writeFile(release, 'go');
  await finished(f);
  const resumed = f.jobs()[0];
  assert.notEqual(resumed.id, first.id);
  assert.equal(resumed.workspace, path);
  assert.equal((await f.queue.paths(resumed.id)).workspace, path);
});

test('a failed native activity can resume after its prerequisite is fixed', async t => {
  const f = await gitFixture(t), source = await f.tree('kernel'), target = await f.tree('candidate');
  const incoming = await f.commit(source, 'kernel.c');
  await writeFile(join(target.path, 'pending.c'), 'pending\n');
  await f.start(document({
    integrate: { merge: { commit: '${incoming}', into: '${target}' }, next: 'done' }, done: { end: 'Done' },
  }), { incoming, target: target.path });
  assert.equal((await settled(f)).status, 'failed');
  await rm(join(target.path, 'pending.c'));
  await f.runtime.resumeRun({ id: 'run' });
  await finished(f);
  assert.equal(await readFile(join(target.path, 'kernel.c'), 'utf8'), 'kernel.c\n');
});
