import test from 'node:test';
import assert from 'node:assert/strict';
import { execFile } from 'node:child_process';
import { promisify } from 'node:util';
import { mkdir, mkdtemp, readFile, rm, symlink, writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { tmpdir } from 'node:os';
import { GitWorkspaces } from '../src/git-workspaces.mjs';

const exec = promisify(execFile);
const git = async (cwd, ...args) => (await exec('git', ['-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
  '-c', 'protocol.file.allow=always', '-C', cwd, ...args])).stdout.trim();
async function commit(cwd, path, content) {
  await writeFile(join(cwd, path), content);
  await git(cwd, 'add', '--', path);
  await git(cwd, 'commit', '-m', `Update ${path}`);
  return git(cwd, 'rev-parse', 'HEAD');
}
async function fixture(t) {
  const root = await mkdtemp(join(tmpdir(), 'asys-worktrees-'));
  t.after(() => rm(root, { force: true, recursive: true }));
  const workspace = join(root, 'project'), trees = join(root, 'trees');
  await mkdir(workspace); await mkdir(trees);
  await git(workspace, 'init', '-q');
  await git(workspace, 'config', 'user.name', 'Test');
  await git(workspace, 'config', 'user.email', 'test@example.invalid');
  const base = await commit(workspace, 'shared.mk', 'payload=base\n');
  const manager = new GitWorkspaces({ root: trees, workspace, id: 'run' });
  return { root, workspace, trees, base, manager,
    async tree(name, options = {}) { return manager.createWorktree(await manager.prepareWorktree({ name, ...options }, workspace, name)); },
    async merge(tree, sha, operation = sha) { return manager.merge(await manager.prepareMerge({ commit: sha, into: tree.path }, workspace, operation)); },
  };
}

test('parallel teams have different indexes, branches and files; checkout does not discard another team', async t => {
  const f = await fixture(t), a = await f.tree('kernel'), b = await f.tree('adapter');
  const sha = await commit(a.path, 'shared.mk', 'payload=kernel\n');
  await writeFile(join(b.path, 'shared.mk'), 'payload=adapter\n');
  await git(b.path, 'checkout', '--', 'shared.mk');
  assert.equal(await readFile(join(a.path, 'shared.mk'), 'utf8'), 'payload=kernel\n');
  assert.equal(await git(a.path, 'rev-parse', 'HEAD'), sha);
  assert.equal(await git(b.path, 'rev-parse', 'HEAD'), f.base);
  assert.notEqual(await git(a.path, 'rev-parse', '--git-path', 'index'), await git(b.path, 'rev-parse', '--git-path', 'index'));
  assert.equal(await git(f.workspace, 'rev-parse', 'HEAD'), f.base);
  assert.equal(await git(f.workspace, 'status', '--porcelain'), '');
});

test('snapshot includes pending source files while preserving the original HEAD and staged index', async t => {
  const f = await fixture(t);
  await writeFile(join(f.workspace, 'shared.mk'), 'pending kernel changes\n');
  await git(f.workspace, 'add', 'shared.mk');
  const staged = await git(f.workspace, 'write-tree');
  await writeFile(join(f.workspace, 'requirements.md'), 'Pending requirements\n');
  await mkdir(join(f.workspace, '.asys/sessions'), { recursive: true });
  await writeFile(join(f.workspace, '.asys/sessions/session.jsonl'), 'private conversation state\n');
  const tree = await f.tree('project', { snapshot: true });
  assert.equal(await readFile(join(tree.path, 'shared.mk'), 'utf8'), 'pending kernel changes\n');
  assert.equal(await readFile(join(tree.path, 'requirements.md'), 'utf8'), 'Pending requirements\n');
  assert.equal(await git(tree.path, 'ls-files', '.asys/sessions'), '');
  assert.equal(await git(f.workspace, 'write-tree'), staged);
  assert.equal(await git(f.workspace, 'rev-parse', 'HEAD'), f.base);
  assert.equal(tree.clean, true);
});

test('reopening a worktree retains dirty files and its advanced branch', async t => {
  const f = await fixture(t), a = await f.tree('kernel');
  const sha = await commit(a.path, 'kernel.c', 'owned\n');
  await writeFile(join(a.path, 'pending.c'), 'unfinished\n');
  const reopened = await f.tree('kernel', { base: f.base });
  assert.equal(reopened.path, a.path);
  assert.equal(reopened.commit, sha);
  assert.equal(reopened.clean, false);
  assert.equal(await readFile(join(a.path, 'pending.c'), 'utf8'), 'unfinished\n');
});

test('ASYS names that Git cannot use as branch names still select stable checkouts', async t => {
  const f = await fixture(t), tree = await f.tree('component..v1.lock');
  assert.equal(tree.name, 'component..v1.lock');
  assert.equal((await f.tree(tree.name)).branch, tree.branch);
  assert.equal(await git(tree.path, 'rev-parse', 'HEAD'), f.base);
});

test('merge integrates the pinned tested commit rather than a later branch tip', async t => {
  const f = await fixture(t), team = await f.tree('kernel'), integration = await f.tree('integration');
  const tested = await commit(team.path, 'kernel.c', 'tested\n');
  await commit(team.path, 'later.c', 'not tested\n');
  const merged = await f.merge(integration, tested);
  assert.equal(merged.source, tested);
  assert.equal(await git(integration.path, 'ls-files', 'later.c'), '');
  assert.equal(await readFile(join(integration.path, 'kernel.c'), 'utf8'), 'tested\n');
});

test('a merge conflict stays in the candidate and reports paths; the tested baseline is untouched', async t => {
  const f = await fixture(t), a = await f.tree('kernel'), b = await f.tree('adapter'), target = await f.tree('candidate');
  const first = await commit(a.path, 'shared.mk', 'payload=kernel\n');
  const second = await commit(b.path, 'shared.mk', 'payload=adapter\n');
  const admitted = await f.merge(target, first);
  const plan = await f.manager.prepareMerge({ commit: second, into: target.path }, f.workspace, 'conflict');
  await assert.rejects(f.manager.merge(plan), error => error.code === 'MERGE_CONFLICT' && error.result.conflicts[0] === 'shared.mk');
  assert.equal(await git(target.path, 'rev-parse', 'HEAD'), admitted.commit);
  assert.equal(await git(target.path, 'rev-parse', 'MERGE_HEAD'), second);
  assert.equal(await git(f.workspace, 'rev-parse', 'HEAD'), f.base);
  // Recovery reports the same conflict rather than starting another merge.
  await assert.rejects(f.manager.merge(plan), error => error.code === 'MERGE_CONFLICT');
});

test('replaying a completed merge after a lost checkpoint produces no additional commit', async t => {
  const f = await fixture(t), team = await f.tree('kernel'), target = await f.tree('candidate');
  const tested = await commit(team.path, 'kernel.c', 'tested\n');
  const plan = await f.manager.prepareMerge({ commit: tested, into: target.path }, f.workspace, 'lost-checkpoint');
  const first = await f.manager.merge(plan), second = await f.manager.merge(plan);
  assert.equal(first.commit, second.commit);
  assert.equal(await git(target.path, 'rev-list', '--count', 'HEAD'), '3');
});

test('publication requires a clean original checkout and fast-forward-only merging', async t => {
  const f = await fixture(t), team = await f.tree('kernel');
  const sha = await commit(team.path, 'kernel.c', 'tested\n');
  await assert.rejects(f.manager.prepareMerge({ commit: sha }, f.workspace, 'unsafe'), /ff-only/);
  await writeFile(join(f.workspace, 'shared.mk'), 'keep this work\n');
  await assert.rejects(f.manager.prepareMerge({ commit: sha, mode: 'ff-only' }, f.workspace, 'dirty'), error => error.code === 'DIRTY_WORKSPACE');
  assert.equal(await readFile(join(f.workspace, 'shared.mk'), 'utf8'), 'keep this work\n');
  await git(f.workspace, 'checkout', '--', 'shared.mk');
  const merged = await f.manager.merge(await f.manager.prepareMerge({ commit: sha, mode: 'ff-only' }, f.workspace, 'publish'));
  assert.equal(merged.commit, sha);
  assert.equal(await git(f.workspace, 'rev-parse', 'HEAD'), sha);
  await assert.rejects(f.manager.prepareMerge({ commit: f.base, mode: 'ff-only' }, f.workspace, 'old-acceptance'),
    error => error.code === 'TARGET_CHANGED');
});

test('fresh recursive submodule checkouts use independent module indexes without network acquisition', async t => {
  const f = await fixture(t), leaf = join(f.root, 'leaf'), dependency = join(f.root, 'dependency');
  await mkdir(leaf); await mkdir(dependency);
  await git(leaf, 'init', '-q'); await commit(leaf, 'leaf.c', 'leaf\n');
  await git(dependency, 'init', '-q'); await commit(dependency, 'dependency.c', 'dependency\n');
  await git(dependency, 'submodule', 'add', '--', leaf, 'contrib/tool');
  await git(dependency, 'commit', '-am', 'Nested module');
  await git(f.workspace, 'submodule', 'add', '--', dependency, 'nux');
  await git(f.workspace, 'submodule', 'update', '--init', '--recursive');
  await git(f.workspace, 'commit', '-am', 'NUX module');
  const a = await f.tree('kernel'), b = await f.tree('adapter');
  assert.notEqual(await git(join(a.path, 'nux'), 'rev-parse', '--absolute-git-dir'), await git(join(b.path, 'nux'), 'rev-parse', '--absolute-git-dir'));
  assert.notEqual(await git(join(a.path, 'nux/contrib/tool'), 'rev-parse', '--absolute-git-dir'), await git(join(b.path, 'nux/contrib/tool'), 'rev-parse', '--absolute-git-dir'));
  assert.equal(await git(join(a.path, 'nux/contrib/tool'), 'rev-parse', 'HEAD'), await git(leaf, 'rev-parse', 'HEAD'));
  const updated = await commit(join(a.path, 'nux'), 'dependency.c', 'updated dependency\n');
  await git(a.path, 'add', 'nux');
  await git(a.path, 'commit', '-m', 'Update NUX revision');
  const candidate = await f.tree('candidate');
  await f.merge(candidate, await git(a.path, 'rev-parse', 'HEAD'));
  assert.equal(await git(join(candidate.path, 'nux'), 'rev-parse', 'HEAD'), updated);
  assert.equal(await git(candidate.path, 'status', '--porcelain'), '');
  await writeFile(join(a.path, 'nux/dependency.c'), 'unfinished dependency work\n');
  await f.tree(a.name);
  assert.equal(await readFile(join(a.path, 'nux/dependency.c'), 'utf8'), 'unfinished dependency work\n');
});

test('nested submodules are registered in fresh checkouts and merges use any local checkout holding the pin', async t => {
  const f = await fixture(t), leaf = join(f.root, 'leaf'), dependency = join(f.root, 'dependency');
  await mkdir(leaf); await mkdir(dependency);
  await git(leaf, 'init', '-q'); await commit(leaf, 'leaf.c', 'leaf\n');
  await git(dependency, 'init', '-q'); await commit(dependency, 'dependency.c', 'dependency\n');
  await git(dependency, 'submodule', 'add', '--', leaf, 'contrib/tool');
  await git(dependency, 'commit', '-am', 'Nested module');
  await git(f.workspace, 'submodule', 'add', '--', dependency, 'nux');
  await git(f.workspace, 'submodule', 'update', '--init', '--recursive');
  await git(f.workspace, 'commit', '-am', 'NUX module');
  const owner = await f.tree('architect');
  const status = await git(owner.path, 'submodule', 'status', '--recursive');
  assert.equal(status.split('\n').length, 2);
  assert.doesNotMatch(status, /^-/m, 'fresh checkout reports uninitialized modules');
  assert.equal(await git(owner.path, 'status', '--porcelain'), '');
  // An owner deinitializes the nested modules, then publishes an unrelated change.
  await git(join(owner.path, 'nux'), 'submodule', 'deinit', '-f', '--all');
  const sha = await commit(owner.path, 'spec.md', 'contract\n');
  const candidate = await f.tree('candidate');
  await f.merge(candidate, sha);
  assert.equal(await readFile(join(candidate.path, 'spec.md'), 'utf8'), 'contract\n');
  assert.equal(await readFile(join(candidate.path, 'nux/contrib/tool/leaf.c'), 'utf8'), 'leaf\n');
  assert.doesNotMatch(await git(candidate.path, 'submodule', 'status', '--recursive'), /^-/m);
  assert.equal(await git(candidate.path, 'status', '--porcelain'), '');
});

test('queue paths and Git paths may use different aliases to the same mounted directories', async t => {
  const f = await fixture(t), alias = join(f.root, 'queue');
  await mkdir(alias);
  await symlink(f.workspace, join(alias, 'workspace'));
  await symlink(f.trees, join(alias, 'worktrees'));
  const manager = new GitWorkspaces({ root: join(alias, 'worktrees'), workspace: join(alias, 'workspace'), id: 'alias',
    hostRoot: f.trees, hostWorkspace: f.workspace });
  const tree = await manager.createWorktree(await manager.prepareWorktree({ name: 'kernel' }, join(alias, 'workspace'), 'alias'));
  assert.equal(await git(tree.path, 'rev-parse', 'HEAD'), f.base);
  assert.equal(await git(join(f.trees, 'alias/kernel'), 'rev-parse', 'HEAD'), f.base);
});
