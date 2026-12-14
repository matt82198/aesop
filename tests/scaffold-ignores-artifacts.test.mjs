// Contract under test (f-694132f3):
//  - `node bin/cli.js <target>` scaffolds from the package root (bin/..) and must NOT copy
//    ignored build/runtime artifacts (ui/**/node_modules, aesop-fleet/) into the target.
//  - The scaffold call must finish well inside a 45 s budget even when the source tree
//    carries a sizeable ignored artifact tree; a walk that descends into it is a regression.
//
// Fixture: a tmp copy of the repo (bin/, ui/, tools/, ... minus .git) that ALSO contains
//  - ui/web/node_modules/big/   (200 small files)
//  - aesop-fleet/               (50 files, at the repo root)
//
// Run: node --test tests/scaffold-ignores-artifacts.test.mjs

import { test } from 'node:test';
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { cleanupDir } from './helpers/cleanup.mjs';

const REPO_ROOT = path.join(path.dirname(fileURLToPath(import.meta.url)), '..');
// Budget 45 s: this test exercises copyRecursive artifact exclusion (--no-git +
// AESOP_SKIP_PUSH_GATE_ARTIFACTS=1, matching scaffold-hook-install.test.mjs; git init/add and
// the 5 Python push-gate generators have their own 60-120 s Windows budgets and are covered by
// scaffold-fresh-push.test.mjs). A walk that descends into ignored trees still blows the budget
// or leaks forbidden directory names into the target (f-694132f3).
const SCAFFOLD_TIMEOUT_MS = 45000;
const SEED_SKIP_NAMES = new Set([
  '.git',
  'node_modules',
  'aesop-fleet',
  '.venv',
  'venv',
  '.ruff_cache',
  '.pytest_cache',
  '.mypy_cache',
  '__pycache__',
  'coverage',
  'build'
]);

function makeFiles(dir, count, prefix) {
  fs.mkdirSync(dir, { recursive: true });
  for (let i = 0; i < count; i++) {
    fs.writeFileSync(path.join(dir, `${prefix}-${i}.txt`), `artifact ${i}\n`);
  }
}

/** Recursively collect every entry name under dir (files and dirs). */
function collectNames(dir, out = []) {
  if (!fs.existsSync(dir)) return out;
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    out.push(entry.name);
    if (entry.isDirectory()) collectNames(path.join(dir, entry.name), out);
  }
  return out;
}

test('scaffold does not copy ignored artifacts (ui/**/node_modules, aesop-fleet/, .venv/, .ruff_cache/) and finishes under 45 s', () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'aesop-scaffold-ignores-'));
  try {
    // 1. Tmp copy of the repo (package root = templateRoot for the scaffold), skipping
    //    any pre-existing runner node_modules/.venv caches before planting controlled fixtures.
    const repoCopy = path.join(root, 'repo');
    fs.cpSync(REPO_ROOT, repoCopy, {
      recursive: true,
      filter: (src) => !SEED_SKIP_NAMES.has(path.basename(src))
    });

    // 2. Ignored artifacts inside the repo copy (both top-level and inside copied domains).
    makeFiles(path.join(repoCopy, 'ui', 'web', 'node_modules', 'big'), 200, 'pkg');
    makeFiles(path.join(repoCopy, 'aesop-fleet'), 50, 'fleet');
    makeFiles(path.join(repoCopy, 'tools', '.venv', 'lib', 'site-packages', 'pkg'), 50, 'venv');
    makeFiles(path.join(repoCopy, 'driver', '.ruff_cache', '0.9.0'), 10, 'ruff');

    // 3. Scaffold the repo copy into a fresh target, isolating template copy from git-add / push-gate generators.
    const target = path.join(root, 'target');
    const t0 = Date.now();
    const res = spawnSync(
      process.execPath,
      [path.join(repoCopy, 'bin', 'cli.js'), target, '--no-skills', '--no-git'],
      {
        encoding: 'utf8',
        cwd: root,
        env: { ...process.env, AESOP_SKIP_PUSH_GATE_ARTIFACTS: '1', GIT_TERMINAL_PROMPT: '0' },
        timeout: SCAFFOLD_TIMEOUT_MS,
        killSignal: 'SIGKILL'
      }
    );
    const elapsed = Date.now() - t0;

    // 4. Must have finished under the timeout (a timed-out spawn reports signal SIGKILL).
    assert.notEqual(
      res.signal, 'SIGKILL',
      `scaffold did not finish within ${SCAFFOLD_TIMEOUT_MS} ms (elapsed ${elapsed} ms). stdout tail: ${String(res.stdout).slice(-800)}`
    );
    assert.ok(elapsed < SCAFFOLD_TIMEOUT_MS, `scaffold took ${elapsed} ms, budget ${SCAFFOLD_TIMEOUT_MS} ms (elapsed_ms=${elapsed})`);
    assert.equal(res.status, 0, `scaffold exited ${res.status} (elapsed_ms=${elapsed}). stderr tail: ${String(res.stderr).slice(-800)}`);

    // 5. Target must contain no ignored artifact directories anywhere.
    const names = collectNames(target);
    for (const forbidden of ['node_modules', 'aesop-fleet', '.venv', '.ruff_cache']) {
      const hits = names.filter((n) => n === forbidden);
      assert.deepEqual(hits, [], `scaffolded target contains ${forbidden} entries: ${hits.length}`);
    }
  } finally {
    // Windows holds short-lived locks on freshly written trees (AV scan, indexer);
    // retry the teardown so a transient EBUSY/EPERM does not fail a green test.
    cleanupDir(root, { label: 'scaffold-ignores' });
  }
});
