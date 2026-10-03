import { readFileSync } from 'node:fs';
import { Actions, actionTools } from '../src/actions.mjs';

// Compatibility adapter for existing projects. The agent runner now supplies
// workflow action tools automatically.
export default function bpmnExtension(pi) {
  if (process.env.ASYS_AUTOMATIC_ACTIONS === '1') return;
  const request = JSON.parse(readFileSync(process.env.ASYS_REQUEST, 'utf8'));
  const actions = request.metadata.actions;
  if (!actions) return;
  if (actions.version !== 1 || !Array.isArray(actions.entries)) throw new Error('Coordinator requires an actions assignment');
  for (const tool of actionTools(new Actions(process.env.ASYS_JOB_DIR, actions.entries))) pi.registerTool(tool);
}
