import { makeDirectory } from '../../asys-runtime/javascript/permissions.mjs';
import { join } from 'node:path';
import { setTimeout } from 'node:timers/promises';
import { readJSON, writeJSON } from '../../asys-runtime/javascript/queue.mjs';
import { digest } from './values.mjs';
import { isDeepStrictEqual } from 'node:util';

// A program can use these filesystem actions without Pi or BPMN. The producer
// advertises available actions in the immutable job request's metadata.
export class Actions {
  constructor(jobDirectory, entries, { cancel = false } = {}) {
    this.directory = join(jobDirectory, 'actions'); this.entries = entries; this.canCancel = cancel;
  }
  async start(id, action, input, { signal } = {}) {
    if (!this.entries.some(entry => entry.id === action)) throw new Error(`Unknown action ${action}`);
    id = digest(id);
    makeDirectory(join(this.directory, 'requests'), { recursive: true, mode: 0o700 });
    const path = join(this.directory, 'requests', `${id}.json`);
    const request = { id, action, input: input ?? null };
    let existing;
    try { existing = await readJSON(path); } catch (error) { if (error.code !== 'ENOENT') throw error; }
    if (existing && !isDeepStrictEqual(existing, request)) throw new Error('Action call ID already has different input');
    if (!existing) await writeJSON(path, request);
    return this.wait(id, { signal, accepted: true });
  }
  async wait(id, { signal, accepted = false } = {}) {
    if (!/^[a-f0-9]{64}$/u.test(id)) throw new Error('Invalid action request ID');
    for (;;) {
      signal?.throwIfAborted();
      let state;
      try { state = await readJSON(join(this.directory, 'results', `${id}.json`)); }
      catch (error) { if (error.code !== 'ENOENT') throw error; }
      if (state?.status === 'failed') throw new Error(state.error);
      if (state && (['completed', 'cancelled'].includes(state.status) || (accepted && state.status === 'running'))) {
        return { id, action: state.request.action, status: state.status, ...(state.status === 'completed' && { result: state.result }) };
      }
      if (!state && !await this.known(id)) {
        throw new Error('Unknown action request ID; wait only for an ID that start_action returned');
      }
      await setTimeout(50, undefined, { signal });
    }
  }
  // An ID nobody started has no result to wait for. This job's own requests
  // are files; those inherited through a job-replacing resume have none, but
  // the producer lists them in state.json, which it writes after their results.
  // Until the producer has published that list, the ID may still be inherited.
  async known(id) {
    const read = async file => {
      try { return await readJSON(join(this.directory, file)); }
      catch (error) { if (error.code !== 'ENOENT') throw error; }
    };
    if (await read(join('requests', `${id}.json`))) return true;
    const state = await read('state.json');
    return !state || Object.hasOwn(state.actions ?? {}, id);
  }
  async cancel(id, { signal } = {}) {
    if (!this.canCancel) throw new Error('This workflow does not support action cancellation');
    if (!/^[a-f0-9]{64}$/u.test(id)) throw new Error('Invalid action request ID');
    let request;
    try { request = await readJSON(join(this.directory, 'requests', `${id}.json`)); }
    catch (error) {
      if (error.code !== 'ENOENT') throw error;
      // Job-replacing resume republishes inherited actions here, without
      // copying their original request files into the new coordinator job.
      let state;
      try { state = await readJSON(join(this.directory, 'results', `${id}.json`)); }
      catch (error) { if (error.code !== 'ENOENT') throw error; }
      if (['running', 'completed', 'cancelled', 'failed'].includes(state?.status)) request = state.request;
    }
    if (request?.id !== id || !this.entries.some(entry => entry.id === request.action)) throw new Error('Unknown action request ID');
    signal?.throwIfAborted();
    makeDirectory(join(this.directory, 'cancellations'), { recursive: true, mode: 0o700 });
    await writeJSON(join(this.directory, 'cancellations', `${id}.json`), { id });
    return this.wait(id, { signal });
  }
  async list() {
    try { return await readJSON(join(this.directory, 'state.json')); }
    catch (error) { if (error.code !== 'ENOENT') throw error; return { entries: this.entries, running: [], actions: {} }; }
  }
}

export function actionTools(actions) {
  const text = result => ({ content: [{ type: 'text', text: JSON.stringify(result) }], details: result });
  const inputs = actions.entries.filter(entry => entry.inputPaths?.length)
    .map(entry => `${entry.id} reads ${entry.inputPaths.join(', ')}.`).join('\n');
  return [
    { name: 'list_actions', label: 'List available work', description: 'List available actions, active activities, and submitted action requests.',
      parameters: { type: 'object', properties: {}, additionalProperties: false },
      async execute() { return text(await actions.list()); } },
    { name: 'start_action', label: 'Start work', description: 'Select and start an enabled action. The input argument becomes the action\'s message unchanged: a path such as message.part means input must contain a part field. Use the input paths below when constructing the argument. An invalid call returns an error so you can correct it and try again. Returns its request ID; use wait_action for its result. Completion may enable other actions, which must be selected explicitly.' + (inputs ? `\n${inputs}` : ''),
      // Explicit JSON types keep structured messages structured at the model
      // boundary; an empty schema can make providers emit objects as strings.
      // Scalar and array messages remain valid and are forwarded unchanged.
      parameters: { type: 'object', properties: { action: { type: 'string', enum: actions.entries.map(entry => entry.id) },
        input: { type: ['object', 'array', 'string', 'number', 'boolean', 'null'] } }, required: ['action'], additionalProperties: false },
      async execute(callId, args, signal) { return text(await actions.start(callId, args.action, args.input, { signal })); } },
    { name: 'wait_action', label: 'Wait for work', description: 'Wait for a previously started action to complete and return its result. The id is the request ID that start_action returned; an ID that was never started is an error.',
      parameters: { type: 'object', properties: { id: { type: 'string' } }, required: ['id'], additionalProperties: false },
      async execute(_callId, args, signal) { return text(await actions.wait(args.id, { signal })); } },
    ...(actions.canCancel ? [{ name: 'cancel_action', label: 'Cancel work',
      description: 'Request cancellation of one previously started action and wait for acknowledgement. Returns cancelled, or its real result if completion won the race. Other actions and the coordinator continue.',
      parameters: { type: 'object', properties: { id: { type: 'string' } }, required: ['id'], additionalProperties: false },
      async execute(_callId, args, signal) { return text(await actions.cancel(args.id, { signal })); } }] : []),
  ];
}
