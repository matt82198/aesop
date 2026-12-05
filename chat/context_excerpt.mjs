// Internal bridge for selecting structural descriptors. Raw evidence stays in the local store.
import { selectOption } from './report.mjs';

const prompts = {
  'repair-diff': 'Choose the changed hunk most relevant to the failed test. Prefer distinct identifiers shared with the diagnostic, then changed lines with matches. If the symptoms give no information, abstain.',
  'context-excerpt': 'Select the diagnostic window. Prefer a traceback row, then an actual failed test row. Mere mentions of errors or assertions in passing test names are weak evidence. The final counts are displayed separately.',
  'transcript-error': 'Select the tool error to feature for diagnosis. Prefer a concrete failing assertion or exception over incidental missing files or generic errors. Each option identifies the latest occurrence of a category and its frequency.',
};
const [operation, mode] = process.argv.slice(2);
if (!Object.hasOwn(prompts, operation)) throw new Error('unknown selection operation');
const chunks = [];
for await (const chunk of process.stdin) chunks.push(chunk);
const choices = JSON.parse(Buffer.concat(chunks).toString('utf8'));
const selected = await selectOption({
  choices, abstain: null,
  prompt: prompts[operation],
}, { fallback: mode === 'qwen-haiku' });
console.log(JSON.stringify({ backend: selected.backend, status: selected.status, index: choices.indexOf(selected.choice) }));
