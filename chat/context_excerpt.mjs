// Internal bridge from driver/context_evidence.py. The input contains numeric window descriptors only.
import { selectOption } from './report.mjs';

const chunks = [];
for await (const chunk of process.stdin) chunks.push(chunk);
const choices = JSON.parse(Buffer.concat(chunks).toString('utf8'));
const selected = await selectOption({
  choices, abstain: null,
  prompt: 'Select the diagnostic window. Prefer a traceback row, then an actual failed test row. Mere mentions of errors or assertions in passing test names are weak evidence. The final counts are displayed separately.',
}, { fallback: process.argv[2] === 'qwen-haiku' });
console.log(JSON.stringify({ backend: selected.backend, status: selected.status, index: choices.indexOf(selected.choice) }));
