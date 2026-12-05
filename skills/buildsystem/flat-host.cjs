'use strict';

const { execFile, spawnSync } = require('node:child_process');
const { readFileSync } = require('node:fs');
const { availableParallelism, cpus } = require('node:os');
const path = require('node:path');
const { promisify } = require('node:util');

const exec = promisify(execFile);
const cli = path.resolve(__dirname, '../../bin/cli.js');
const template = path.join(__dirname, 'wave-flat-dispatch.template.mjs');
const usage = 'Usage: aesop wave flat --manifest <trusted-manifest.json>';

function checkOnHost(input) {
  const bash = process.env.CLAUDE_CODE_GIT_BASH_PATH || (process.platform === 'win32' && process.env.ProgramFiles
    ? path.join(process.env.ProgramFiles, 'Git', 'bin', 'bash.exe') : 'bash');
  const child = spawnSync(process.execPath,
    [cli, 'wave', 'check', 'self', '--manifest', '-', '--url-encoded', '--bash', bash],
    { cwd: path.dirname(cli), input: encodeURIComponent(JSON.stringify(input)), encoding: 'utf8',
      windowsHide: true, maxBuffer: 16 * 1024 * 1024 });
  if (child.error || (child.status !== 0 && child.status !== 1)) {
    console.error('Host verification failed:', child.error?.message || child.stderr || child.signal || child.status);
    return { selfCheckReceipt: '' };
  }
  return { selfCheckReceipt: child.stdout };
}

async function claudeSeat(prompt, options, cwd) {
  const args = ['-p', '--model', options.model === 'haiku' ? 'claude-haiku-5-5' : options.model,
    '--no-session-persistence', '--output-format', 'json', '--json-schema', JSON.stringify(options.schema)];
  if (options.effort) args.push('--effort', options.effort);
  const { resolveExecutable } = await import('../../chat/launch_kinds.mjs');
  const { command, prefixArgs } = resolveExecutable('claude', { cwd });
  const running = exec(command, [...prefixArgs, ...args], { cwd, windowsHide: true, timeout: 600000, maxBuffer: 16 * 1024 * 1024 });
  running.child.stdin.on('error', error => { if (error.code !== 'EPIPE') running.child.kill(); });
  running.child.stdin.end(prompt);
  const { stdout } = await running;
  const reply = JSON.parse(stdout);
  if (reply.is_error || !reply.structured_output || !Number.isSafeInteger(reply.usage?.output_tokens)) {
    throw new Error(`Missing structured response or usage for ${options.label}`);
  }
  return { report: reply.structured_output, outputTokens: reply.usage.output_tokens, costUSD: reply.total_cost_usd };
}

async function parallel(jobs) {
  const limit = Number(process.env.CLAUDE_CODE_WORKFLOW_MAX_CONCURRENT_AGENTS ??
    Math.min(16, availableParallelism?.() ?? cpus().length));
  if (!Number.isInteger(limit) || limit < 1 || limit > 256) {
    throw new Error('CLAUDE_CODE_WORKFLOW_MAX_CONCURRENT_AGENTS must be an integer from 1 to 256');
  }
  const results = [];
  for (let i = 0; i < jobs.length; i += limit) {
    const batch = await Promise.allSettled(jobs.slice(i, i + limit).map(job => job()));
    for (const item of batch) {
      if (item.status === 'rejected') throw item.reason;
      results.push(item.value);
    }
  }
  return results;
}

async function runFlatWave(manifest, seat = claudeSeat, log = console.error) {
  // Compile only the bundled Workflow. The caller's manifest stays a data argument.
  const body = readFileSync(template, 'utf8').replace('export const meta', 'const meta');
  const AsyncFunction = Object.getPrototypeOf(async () => {}).constructor;
  const run = new AsyncFunction('args', 'agent', 'parallel', 'phase', 'log', 'budget', 'waveHost', body);
  let spent = 0;
  const agent = async (prompt, options) => {
    log(`agent ${options.label}`);
    const { report, outputTokens, costUSD } = await seat(prompt, options, manifest.workDir);
    spent += outputTokens;
    if (Number.isFinite(costUSD)) log(`usage ${options.label} outputTokens=${outputTokens} usd=${costUSD}`);
    return report;
  };
  return run(manifest, agent, parallel, log, log, { spent: () => spent }, { check: checkOnHost });
}

async function main(args) {
  if (args.length === 1 && ['-h', '--help'].includes(args[0])) { console.log(usage); return 0; }
  if (args.length !== 2 || args[0] !== '--manifest') throw new Error(usage);
  const manifest = JSON.parse(readFileSync(args[1], 'utf8'));
  if (!manifest || typeof manifest.workDir !== 'string') throw new Error('Manifest requires workDir');
  manifest.workDir = path.resolve(manifest.workDir);
  const report = await runFlatWave(manifest);
  console.log(JSON.stringify(report));
  return report.mergeReady && !report.aborted ? 0 : 1;
}

module.exports = { runFlatWave, main };
