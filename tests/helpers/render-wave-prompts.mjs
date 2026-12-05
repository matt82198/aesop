// Execute the shipped template with controlled agent results and capture the exact paid-seat prompts.
import { readFileSync } from 'node:fs';

const template = readFileSync(new URL('../../skills/buildsystem/wave-flat-dispatch.template.mjs', import.meta.url), 'utf8');
const AsyncFunction = Object.getPrototypeOf(async () => {}).constructor;
export async function renderWavePrompts(args, slug, source = template, failureDetail = 'test result') {
  const run = new AsyncFunction('args', 'agent', 'parallel', 'phase', 'log', 'budget', source.replace('export const meta', 'const meta'));
  const prompts = {};
  let verifies = 0;
  const agent = async (prompt, { phase }) => {
    if (phase === 'Build' || phase === 'Repair' && prompt.startsWith('ONE-TURN-WAVE repair')) {
      prompts[phase] = prompt;
      return { slug, wrote: true, filesWritten: [] };
    }
    (prompts.Verify ??= []).push(prompt);
    const green = ++verifies > 1;
    return { green, passed: Number(green), failed: Number(!green), failingItems: green ? [] : [slug], detail: green ? 'test result' : failureDetail };
  };
  const result = await run(args, agent, tasks => Promise.all(tasks.map(task => task())), () => {}, () => {}, { spent: () => 0 });
  return { prompts, result };
}
