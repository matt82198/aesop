#!/usr/bin/env node
/**
 * INDEX: appends one chat reply line to <state>/chat/<turn_id>.jsonl (orchestrator side of the chat channel).
 * Append one reply line for a chat turn: <state>/chat/<turn_id>.jsonl.
 *
 *   node tools/chat_reply.mjs <turn_id> --text-file <path> [--final]
 *
 * The text is read from a file, never from a shell string. The turn id must have
 * the exact generated shape (t- plus 16 hex chars), so it cannot name a path
 * outside <state>/chat/. The line is written with one write() on an O_APPEND
 * descriptor. State root: env AESOP_STATE_ROOT, else <repo>/state.
 */
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { isTurnId } from '../chat/backends/orchestrator_channel.mjs';

const REPO_ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');

/**
 * Append one reply record.
 * @param {{turnId: string, text: string, final: boolean, stateRoot: string, now?: Date}} opts
 * @returns {{file: string, record: object}}
 */
export function appendReply({ turnId, text, final, stateRoot, now = new Date() }) {
  if (!isTurnId(turnId)) {
    throw new Error(`refusing turn id outside the generated shape: ${JSON.stringify(turnId)}`);
  }
  const dir = path.join(stateRoot, 'chat');
  fs.mkdirSync(dir, { recursive: true });
  const file = path.join(dir, `${turnId}.jsonl`);
  const record = { turn_id: turnId, ts: now.toISOString(), text: String(text), final: Boolean(final) };
  const line = Buffer.from(JSON.stringify(record) + '\n', 'utf8');
  const fd = fs.openSync(file, 'a');
  try {
    fs.writeSync(fd, line);
  } finally {
    fs.closeSync(fd);
  }
  return { file, record };
}

function parseArgs(argv) {
  const out = { turnId: undefined, textFile: undefined, final: false };
  for (let i = 0; i < argv.length; i += 1) {
    const a = argv[i];
    if (a === '--text-file') {
      out.textFile = argv[++i];
    } else if (a === '--final') {
      out.final = true;
    } else if (out.turnId === undefined) {
      out.turnId = a;
    } else {
      throw new Error(`unexpected argument: ${a}`);
    }
  }
  if (out.turnId === undefined || out.textFile === undefined) {
    throw new Error('usage: node tools/chat_reply.mjs <turn_id> --text-file <path> [--final]');
  }
  return out;
}

function main(argv) {
  let args;
  try {
    args = parseArgs(argv);
  } catch (err) {
    process.stderr.write(`chat_reply: ${err.message}\n`);
    return 2;
  }
  if (!isTurnId(args.turnId)) {
    process.stderr.write(`chat_reply: refusing turn id ${JSON.stringify(args.turnId)}\n`);
    return 2;
  }
  const text = fs.readFileSync(args.textFile, 'utf8').replace(/\r?\n$/, '');
  const stateRoot = process.env.AESOP_STATE_ROOT || path.join(REPO_ROOT, 'state');
  const { file } = appendReply({ turnId: args.turnId, text, final: args.final, stateRoot });
  process.stdout.write(`chat_reply: appended to ${file}\n`);
  return 0;
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  process.exitCode = main(process.argv.slice(2));
}
