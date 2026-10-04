// Native Git activities. Each run owns its repository, branches and checkouts;
// the user's index and HEAD are touched only by an explicit ff-only publication.
import { execFile } from 'node:child_process';
import { promisify } from 'node:util';
import { appendFile, copyFile, realpath, rename, stat, unlink } from 'node:fs/promises';
import { basename, join, resolve } from 'node:path';
import { digest } from './values.mjs';
import { readJSON, writeJSON } from '../../asys-runtime/javascript/queue.mjs';
import { makeDirectory } from '../../asys-runtime/javascript/permissions.mjs';

const execute = promisify(execFile);
const SHA = /^(?:[0-9a-f]{40}|[0-9a-f]{64})$/u;
const NAME = /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/u;
const options = ['-c', 'core.hooksPath=/dev/null', '-c', 'commit.gpgSign=false',
  '-c', 'merge.autoStash=false', '-c', 'user.name=ASYS workflow', '-c', 'user.email=workflow@asys.local'];

export class GitFailure extends Error {
  constructor(message, result = {}, code = 'GIT_FAILED') {
    super(message); this.code = code; this.result = result;
  }
}

async function exists(path) {
  try { await stat(path); return true; }
  catch (error) { if (error.code === 'ENOENT') return false; throw error; }
}

export class GitWorkspaces {
  constructor({ root, workspace, id, hostRoot = root, hostWorkspace = workspace }) {
    if (!NAME.test(id)) throw new Error('Git run ID must be an ASYS name');
    this.workspace = resolve(workspace); this.hostWorkspace = resolve(hostWorkspace);
    this.root = join(resolve(root), id); this.hostRoot = join(resolve(hostRoot), id);
    this.repository = join(this.hostRoot, 'repository.git');
    this.registryPath = join(this.root, 'worktrees.json');
    this.pending = Promise.resolve();
  }

  // Serialize repository changes and merges, including competing workflow
  // branches. This lease covers Git activities; workers must finish before
  // their workspace is merged or reused by another writer.
  async locked(action) {
    const before = this.pending;
    let release;
    this.pending = new Promise(resolve => { release = resolve; });
    await before;
    try { return await action(); }
    finally { release(); }
  }

  async git(path, args, { env = {}, signal, allowFailure = false } = {}) {
    signal?.throwIfAborted();
    try {
      const result = await execute('git', [...options, '-C', path, ...args], {
        env: { ...process.env, GIT_TERMINAL_PROMPT: '0', ...env }, signal, maxBuffer: 16 * 1024 * 1024,
      });
      return { ...result, code: 0 };
    } catch (error) {
      if (signal?.aborted) throw signal.reason;
      if (allowFailure && Number.isInteger(error.code)) return { stdout: error.stdout ?? '', stderr: error.stderr ?? '', code: error.code };
      throw new GitFailure(error.stderr?.trim() || error.message);
    }
  }

  async registry() {
    try { return await readJSON(this.registryPath); }
    catch (error) { if (error.code === 'ENOENT') return {}; throw error; }
  }

  async initialise(signal) {
    makeDirectory(this.root, { recursive: true, mode: 0o700 });
    if (await exists(this.repository)) return;
    const staging = `${this.repository}.preparing`;
    // Retain interrupted preparation and clone afresh without erasing it.
    if (await exists(staging)) await rename(staging, `${staging}.interrupted-${Date.now()}`);
    await this.git(this.hostWorkspace, ['clone', '--bare', '--no-local', '--quiet', '--', this.hostWorkspace, staging], { signal });
    for (const key of ['user.name', 'user.email']) {
      const value = await this.git(this.hostWorkspace, ['config', '--local', '--get', key], { allowFailure: true, signal });
      if (value.code === 0) await this.git(staging, ['config', key, value.stdout.trim()], { signal });
      else await this.git(staging, ['config', key, key === 'user.name' ? 'ASYS workflow' : 'workflow@asys.local'], { signal });
    }
    const gitDirectory = (await this.git(this.hostWorkspace, ['rev-parse', '--git-common-dir'], { signal })).stdout.trim();
    const exclude = resolve(this.hostWorkspace, gitDirectory, 'info/exclude');
    if (await exists(exclude)) await copyFile(exclude, join(staging, 'info/exclude'));
    await appendFile(join(staging, 'info/exclude'), '\n.asys/sessions/\n');
    await rename(staging, this.repository);
  }

  async directory(path) {
    if (typeof path !== 'string' || !path || path.includes('\0')) throw new GitFailure('workspace must be a prepared directory');
    const selected = resolve(path);
    const registry = await this.registry();
    if (selected === this.workspace) return this.hostWorkspace;
    const tree = Object.values(registry).find(tree => tree.path === selected);
    if (!tree || !(await exists(tree.path))) throw new GitFailure(`Workspace is not a checkout prepared by this run: ${selected}`);
    return tree.hostPath;
  }

  async head(path, signal) {
    return (await this.git(path, ['rev-parse', '--verify', 'HEAD^{commit}'], { signal })).stdout.trim();
  }

  async dirty(path, signal) {
    return (await this.git(path, ['status', '--porcelain', '--untracked-files=normal', '--', '.', ':(exclude).asys/sessions/**'], { signal })).stdout.length > 0;
  }

  async snapshot(source, parent, operation, signal) {
    const index = join(this.hostRoot, `index-${digest(operation).slice(0, 20)}`);
    const env = { GIT_DIR: this.repository, GIT_WORK_TREE: source, GIT_INDEX_FILE: index };
    try {
      await this.git(source, ['read-tree', parent], { env, signal });
      await this.git(source, ['add', '-A', '--', '.'], { env, signal });
      const tree = (await this.git(source, ['write-tree'], { env, signal })).stdout.trim();
      if ((await this.git(this.repository, ['rev-parse', `${parent}^{tree}`], { signal })).stdout.trim() === tree) return parent;
      return (await this.git(this.repository, ['commit-tree', tree, '-p', parent, '-m', `ASYS workspace snapshot\n\nASYS-Operation: ${operation}`], { signal })).stdout.trim();
    } finally {
      await unlink(index).catch(error => { if (error.code !== 'ENOENT') throw error; });
    }
  }

  async prepareWorktree(spec, current, operation, signal) {
    return this.locked(async () => {
      if (!spec || typeof spec !== 'object' || Array.isArray(spec)) throw new GitFailure('worktree has name, base, snapshot and submodules');
      if (Object.keys(spec).some(key => !['name', 'base', 'snapshot', 'submodules'].includes(key)) ||
          ['snapshot', 'submodules'].some(key => key in spec && typeof spec[key] !== 'boolean')) throw new GitFailure('Invalid worktree options');
      const name = spec.name ?? `tree-${digest(operation).slice(0, 20)}`;
      if (!NAME.test(name)) throw new GitFailure('worktree.name must be an ASYS name');
      const registry = await this.registry();
      if (registry[name]) return { ...registry[name], existing: true };
      const source = await this.directory(current);
      await this.initialise(signal);
      const expression = spec.base ?? 'HEAD';
      if (typeof expression !== 'string' || !expression || expression.includes('\0') || expression.startsWith('-')) throw new GitFailure('worktree.base must name a Git revision');
      // Resolve before the effect and keep the full object ID in the checkpoint.
      const base = (await this.git(source, ['rev-parse', '--verify', `${expression}^{commit}`], { signal })).stdout.trim();
      await this.git(this.repository, ['fetch', '--quiet', '--no-tags', '--no-write-fetch-head', '--', source, base], { signal });
      const sourceCommit = await this.head(source, signal);
      const commit = spec.snapshot ? await this.snapshot(source, base, operation, signal) : base;
      const directory = join(this.root, name), hostPath = join(this.hostRoot, name);
      if (await exists(directory)) throw new GitFailure(`Worktree destination already exists: ${directory}`);
      let branch = `asys/${basename(this.root)}/${name}`;
      if ((await this.git(this.repository, ['check-ref-format', `refs/heads/${branch}`], { allowFailure: true, signal })).code) {
        branch = `asys/run-${digest(basename(this.root)).slice(0, 20)}/tree-${digest(name).slice(0, 20)}`;
      }
      return { name, path: directory, hostPath, branch, base: commit,
        source_commit: sourceCommit, submodules: spec.submodules ?? true, source };
    });
  }

  async createWorktree(plan, signal) {
    return this.locked(async () => {
      const registry = await this.registry();
      if (registry[plan.name] && registry[plan.name].branch !== plan.branch) throw new GitFailure('Worktree identity changed');
      if (!(await exists(join(plan.path, '.git')))) {
        const branch = await this.git(this.repository, ['show-ref', '--verify', `refs/heads/${plan.branch}`], { allowFailure: true, signal });
        const args = branch.code === 0 ? [plan.hostPath, plan.branch] : ['-b', plan.branch, plan.hostPath, plan.base];
        await this.git(this.repository, ['worktree', 'add', '--quiet', '--lock', '--reason', 'ASYS run; retained for resume', ...args], { signal });
      }
      const actual = (await this.git(plan.hostPath, ['symbolic-ref', '--short', 'HEAD'], { signal })).stdout.trim();
      if (actual !== plan.branch) throw new GitFailure(`Worktree ${plan.name} is on ${actual}, expected ${plan.branch}`);
      if (plan.submodules && !registry[plan.name]) await this.modules(await this.moduleSources(plan.source, plan.hostPath), plan.hostPath, signal);
      const { existing: _existing, ...saved } = plan;
      registry[plan.name] = saved;
      await writeJSON(this.registryPath, registry);
      return { name: plan.name, path: plan.path, branch: plan.branch, base: plan.base, source_commit: plan.source_commit,
        commit: await this.head(plan.hostPath, signal), clean: !(await this.dirty(plan.hostPath, signal)) };
    });
  }

  // Local checkouts that may hold module objects: the preferred source first,
  // then the supplied workspace and the run's other checkouts.
  async moduleSources(preferred, target) {
    const trees = Object.values(await this.registry()).map(tree => tree.hostPath);
    return [...new Set([preferred, this.hostWorkspace, ...trees])].filter(path => path && path !== target);
  }

  async initialized(path, signal) {
    if (!(await exists(path))) return false;
    const top = await this.git(path, ['rev-parse', '--show-toplevel'], { allowFailure: true, signal });
    return !top.code && await realpath(top.stdout.trim()) === await realpath(path);
  }

  // Populate fresh module metadata per checkout from the existing local source
  // caches, recursively. Each module's pinned commit comes from the first local
  // checkout that has it, so one checkout's deinitialized modules do not block
  // others. Native activities do not fetch the network; source acquisition is
  // an environment program/worker with its existing egress policy.
  async modules(sources, target, signal) {
    const entries = (await this.git(target, ['ls-files', '--stage', '-z'], { signal })).stdout.split('\0');
    for (const entry of entries) {
      const match = /^160000 ([0-9a-f]+) 0\t([\s\S]+)$/u.exec(entry);
      if (!match) continue;
      const [, commit, path] = match;
      const destination = resolve(target, path);
      if (!destination.startsWith(`${target}/`)) throw new GitFailure('Invalid submodule path');
      const candidates = [];
      for (const source of sources) {
        const original = resolve(source, path);
        if (!original.startsWith(`${source}/`)) throw new GitFailure('Invalid submodule path');
        if (await this.initialized(original, signal)) candidates.push(original);
      }
      let original;
      for (const candidate of candidates) {
        if (!(await this.git(candidate, ['cat-file', '-e', `${commit}^{commit}`], { allowFailure: true, signal })).code) { original = candidate; break; }
      }
      if (!original) throw new GitFailure(`Submodule ${path} revision ${commit} is not available in any local checkout; initialize it in the workspace first`);
      // A module edited in the preferred source must be published as a revision first.
      if (original === resolve(sources[0], path) && (await this.git(original, ['diff', '--name-only', 'HEAD'], { signal })).stdout.trim()) {
        throw new GitFailure(`Submodule ${path} has uncommitted tracked changes; publish its revision first`);
      }
      const names = (await this.git(target, ['config', '--file', '.gitmodules', '--get-regexp', '^submodule\\..*\\.path$'], { signal })).stdout.split('\n');
      const entryName = names.map(line => /^submodule\.(.+)\.path (.+)$/u.exec(line)).find(value => value?.[2] === path)?.[1];
      if (!entryName) throw new GitFailure(`Submodule ${path} has no .gitmodules declaration`);
      // Register the module with its declared URL, so the checkout reports it
      // as initialized; the local source below only supplies its objects.
      await this.git(target, ['submodule', 'init', '--', path], { signal });
      // An existing module keeps its original remote URL. Fetch the exact pin
      // from this merge's local source before checkout, including module
      // commits created by a team that do not exist in the original remote.
      if (await exists(join(destination, '.git'))) {
        await this.git(destination, ['-c', 'protocol.file.allow=always', 'fetch', '--quiet',
          '--no-tags', '--no-write-fetch-head', '--', original, commit], { signal });
      }
      // Local cloning creates independent refs/indexes, and copies or links
      // immutable objects without depending on an alternates file.
      await this.git(target, ['-c', 'protocol.file.allow=always', '-c', `submodule.${entryName}.url=${original}`,
        'submodule', 'update', '--init', '--checkout', '--', path], { signal });
      if (await this.head(destination, signal) !== commit) throw new GitFailure(`Submodule ${path} is not at its recorded revision`);
      const nested = [original, ...candidates.filter(candidate => candidate !== original)];
      await this.modules(nested, destination, signal);
    }
  }

  async prepareMerge(spec, current, operation, signal) {
    return this.locked(async () => {
      if (!spec || typeof spec !== 'object' || Array.isArray(spec) || !SHA.test(spec.commit)) throw new GitFailure('merge.commit must be a full Git commit ID');
      if (Object.keys(spec).some(key => !['commit', 'into', 'mode'].includes(key))) throw new GitFailure('Invalid merge options');
      const path = spec.into ?? current, target = await this.directory(path), mode = spec.mode ?? 'merge';
      if (!['merge', 'ff-only'].includes(mode)) throw new GitFailure('merge.mode is merge or ff-only');
      if (resolve(path) === this.workspace && mode !== 'ff-only') throw new GitFailure('Publishing to the original workspace requires merge.mode: ff-only');
      if (await this.dirty(target, signal)) throw new GitFailure(`Merge target has uncommitted files: ${path}`, { path }, 'DIRTY_WORKSPACE');
      await this.git(this.repository, ['cat-file', '-e', `${spec.commit}^{commit}`], { signal });
      if (target === this.hostWorkspace) await this.git(target,
        ['fetch', '--quiet', '--no-tags', '--no-write-fetch-head', '--', this.repository, spec.commit], { signal });
      const before = await this.head(target, signal);
      if (mode === 'ff-only' && (await this.git(target, ['merge-base', '--is-ancestor', before, spec.commit], { allowFailure: true, signal })).code) {
        throw new GitFailure('Target cannot fast-forward to this exact tested commit', { path, before, source: spec.commit }, 'TARGET_CHANGED');
      }
      const registry = await this.registry();
      let moduleSource;
      const candidates = Object.values(registry).filter(tree => tree.hostPath !== target);
      for (const tree of candidates) {
        if (await this.head(tree.hostPath, signal) === spec.commit) { moduleSource = tree.hostPath; break; }
      }
      for (const tree of moduleSource ? [] : candidates) {
        const contains = await this.git(this.repository, ['merge-base', '--is-ancestor', spec.commit, tree.branch], { allowFailure: true, signal });
        if (!contains.code) { moduleSource = tree.hostPath; break; }
      }
      return { path: resolve(path), target, source: spec.commit, before, mode, operation,
        moduleSource: moduleSource ?? this.hostWorkspace };
    });
  }

  async merge(plan, signal) {
    return this.locked(async () => {
      const { target, source, before, operation, mode } = plan;
      const head = await this.head(target, signal);
      const parents = (await this.git(target, ['show', '-s', '--format=%P%n%B', 'HEAD'], { signal })).stdout;
      // Recover the window between Git committing and the workflow checkpoint.
      if (head === source || (parents.startsWith(`${before} ${source}\n`) && parents.includes(`ASYS-Operation: ${operation}\n`))) {
        await this.modules(await this.moduleSources(plan.moduleSource, target), target, signal);
        return { path: plan.path, before, source, commit: head, status: 'merged' };
      }
      if (head !== before) throw new GitFailure('Merge target changed since this activity was checkpointed', { path: plan.path, before, actual: head }, 'TARGET_CHANGED');
      const merging = await this.git(target, ['rev-parse', '--verify', 'MERGE_HEAD'], { allowFailure: true, signal });
      let result;
      if (merging.code === 0) {
        if (merging.stdout.trim() !== source) throw new GitFailure('Another unresolved merge occupies this workspace');
        result = { code: 1, stderr: 'Merge has unresolved conflicts' };
      } else {
        if (await this.dirty(target, signal)) throw new GitFailure('Merge target changed after preparation', { path: plan.path }, 'DIRTY_WORKSPACE');
        result = await this.git(target, ['merge', mode === 'ff-only' ? '--ff-only' : '--no-ff', '--no-edit',
          '-m', `ASYS merge ${source}\n\nASYS-Operation: ${operation}`, source], { signal, allowFailure: true });
      }
      if (result.code !== 0) {
        const conflicts = (await this.git(target, ['diff', '--name-only', '--diff-filter=U', '-z'], { signal })).stdout.split('\0').filter(Boolean);
        throw new GitFailure(result.stderr.trim() || 'Merge needs resolution', {
          path: plan.path, before, source, conflicts, status: conflicts.length ? 'conflict' : 'failed',
        }, conflicts.length ? 'MERGE_CONFLICT' : 'MERGE_FAILED');
      }
      await this.modules(await this.moduleSources(plan.moduleSource, target), target, signal);
      return { path: plan.path, before, source, commit: await this.head(target, signal), status: 'merged' };
    });
  }
}
