import { spawnSync } from 'node:child_process';
import { createHash, randomUUID } from 'node:crypto';
import { link, mkdir, readFile, unlink, writeFile } from 'node:fs/promises';
import { homedir, tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { applyDefaultProvider, harnessSource, loadRegistry } from './harness.mjs';
import { prepareChangeSummary } from './change_summary.mjs';
import { proofReceiptSchema } from './proof_receipt.mjs';

const usage = 'aesop report <change-summary|proof-receipt> [--haiku-fallback] < packet.json';

async function sealSource(raw, root) {
  const sha256 = createHash('sha256').update(raw).digest('hex');
  const path = resolve(root, 'blobs', sha256.slice(0, 2), sha256 + '.blob');
  await mkdir(dirname(path), { recursive: true, mode: 0o700 });
  const temp = path + '.' + randomUUID() + '.tmp';
  try {
    await writeFile(temp, raw, { flag: 'wx', mode: 0o600 });
    try {
      await link(temp, path);
    } catch (err) {
      if (err.code !== 'EEXIST') throw err;
    }
  } finally {
    await unlink(temp).catch(err => { if (err.code !== 'ENOENT') throw err; });
  }
  if (!(await readFile(path)).equals(raw)) throw new Error('source integrity check failed');
  return { path, bytes: raw.length, sha256 };
}

async function localQwen(prompt, schema) {
  const registry = loadRegistry();
  applyDefaultProvider(registry);
  let failure;
  const source = harnessSource(registry, () => registry.defaultSelection, process.env, {
    responseSchema: schema,
    notify(line) {
      if (/^(error:|cancelled:|stream interrupted)/u.test(line)) failure = line;
    },
  });
  const signal = AbortSignal.timeout(60000);
  let text = '';
  for await (const chunk of source(prompt + '\nReturn the selected JSON value.', { signal })) text += chunk;
  if (signal.aborted) return { retry: !text && !failure?.includes(': window:') };
  if (failure) return { retry: /^error: ollama: (connect|timeout|rate-limit|server):/u.test(failure) };
  return { text };
}

export function headlessHaiku(prompt, menu, launch = spawnSync) {
  // A bounded index keeps source text off argv and preserves quoted or multiline IDs.
  const schema = { type: 'object', required: ['index'], additionalProperties: false,
    properties: { index: { type: 'integer', minimum: 0, maximum: menu.enum.length - 1 } } };
  const args = ['-p', '--model', 'haiku', '--restricted', '--strict-mcp-config', '--tools', '',
    '--disable-slash-commands', '--no-session-persistence', '--system-prompt',
    'Return the zero-based index of the selected option in the index field.', '--output-format', 'json', '--json-schema', JSON.stringify(schema)];
  const proc = launch('claude', args, { input: prompt, encoding: 'utf8', cwd: tmpdir(),
    timeout: 60000, windowsHide: true });
  if (proc.error || proc.status !== 0) return { retry: false };
  try {
    const envelope = JSON.parse(proc.stdout);
    const index = envelope?.structured_output?.index;
    if (envelope?.is_error === false && Number.isInteger(index) && index >= 0 && index < menu.enum.length) {
      return { text: JSON.stringify(menu.enum[index]) };
    }
  } catch { /* A malformed CLI envelope cannot supply a choice. */ }
  return { retry: false };
}

function prepare(operation, context) {
  if (operation === 'change-summary') {
    const summary = prepareChangeSummary(context);
    const choices = summary.selection.purposes;
    return { choices, abstain: null,
      prompt: 'Choose the purpose that best explains this title: ' + JSON.stringify(summary.selection.title),
      render: value => JSON.parse(summary.serialize(value ?? '')) };
  }
  if (operation !== 'proof-receipt') throw new Error(usage);
  const choices = proofReceiptSchema(context).enum.filter(value => value !== 'NONE');
  return { choices, abstain: 'NONE', render: value => value };
}

export async function makeReport(operation, raw, { root, fallback = false, qwen = localQwen, haiku = headlessHaiku }) {
  const spec = prepare(operation, new TextDecoder('utf-8', { fatal: true }).decode(raw));
  const source = await sealSource(raw, root);
  const result = (backend, status, choice) => ({ operation, source, backend, status, result: spec.render(choice) });
  if (operation === 'proof-receipt') {
    const [receipt] = spec.choices;
    return result('source', receipt === undefined ? 'no-options' : 'deterministic', receipt ?? spec.abstain);
  }
  const selected = await selectOption(spec, { fallback, qwen, haiku });
  return result(selected.backend, selected.status, selected.choice);
}

export async function selectOption(spec, { fallback = false, qwen = localQwen, haiku = headlessHaiku } = {}) {
  if (!spec.choices.length) return { backend: 'source', status: 'no-options', choice: spec.abstain };
  const schema = { enum: [...new Set([...spec.choices, spec.abstain])] };
  const prompt = spec.prompt + '\nOptions in order (last option abstains): ' + JSON.stringify(schema.enum);
  const seats = fallback ? [['qwen', qwen], ['haiku', haiku]] : [['qwen', qwen]];
  for (const [backend, select] of seats) {
    const reply = await select(prompt, schema);
    if (reply.text === undefined) {
      if (reply.retry) continue;
      break;
    }
    let choice;
    try { choice = JSON.parse(reply.text); } catch { continue; }
    if (schema.enum.includes(choice)) {
      return { backend, status: choice === spec.abstain ? 'abstained' : 'selected', choice };
    }
  }
  return { backend: 'source', status: 'unavailable', choice: spec.abstain };
}

export async function runReport(argv) {
  if (argv.includes('--help') || argv.includes('-h')) {
    console.log(usage);
    return 0;
  }
  const [operation, option] = argv;
  if (!['change-summary', 'proof-receipt'].includes(operation) || argv.length > 2 ||
      (option !== undefined && option !== '--haiku-fallback') || process.stdin.isTTY) {
    console.error(usage);
    return 2;
  }
  const chunks = [];
  for await (const chunk of process.stdin) chunks.push(chunk);
  const root = process.env.AESOP_CAS_ROOT || join(process.env.HOME || process.env.USERPROFILE || homedir(), '.aesop', 'state', 'cas');
  const report = await makeReport(operation, Buffer.concat(chunks), { root, fallback: Boolean(option) });
  console.log(JSON.stringify(report));
  return 0;
}
