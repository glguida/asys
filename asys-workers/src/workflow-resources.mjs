import { existsSync, readFileSync } from 'node:fs';
import { isAbsolute, join } from 'node:path';
import { Actions, actionTools } from './actions.mjs';

// Read the outer runtime assignment, including when a dispatcher has adapted
// its input for an agent, goal or Senate.
export function workflowResources(jobDirectory, request = join(jobDirectory, 'request.json'), actionsDirectory = jobDirectory) {
  if (!existsSync(request)) return { extensions: [], tools: [] };
  const metadata = JSON.parse(readFileSync(request, 'utf8')).metadata ?? {};
  const extensions = metadata.extensions ?? [];
  if (!Array.isArray(extensions) || extensions.some(path => typeof path !== 'string' || !isAbsolute(path))) {
    throw new Error('Workflow extensions must be absolute paths');
  }
  const actions = metadata.actions;
  if (actions && (actions.version !== 1 || !Array.isArray(actions.entries))) {
    throw new Error('Coordinator requires an actions assignment');
  }
  // The queue request carries metadata; action requests belong to the outer
  // execution directory watched by the engine, including during inner phases.
  return { extensions, tools: actions ? actionTools(new Actions(actionsDirectory, actions.entries, { cancel: actions.cancel === true })) : [] };
}
