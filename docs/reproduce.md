# Reproducing Aesop

This document explains how to reproduce the project's claims from a clean checkout or installed package.

## Quick Start: One-Command Verification

From the root of an Aesop checkout, run its CLI directly:

```bash
node bin/cli.js reproduce
```

With the npm package installed on PATH, use `aesop reproduce`. The CLI inspects its own package root to select the suite.

- **Repository checkout**: Checks Node and shell syntax, runs Node, shell, React component and Python tests, then runs the offline benchmark.
- **Installed package**: Runs shipped self-checks (preflight checks, health score, secret-scan selftest, packaging assertions)

The output lists each step as `PASS`, `SKIP` or `FAIL` with its timing. Exit code 0 means no step reported failure. A `SKIP` row identifies a check that did not run.

## Overview

The Aesop project includes:
1. **Full test suites** (Node.js + Python) that verify core functionality
2. **An offline benchmark scorer** that proves the benchmark scoring logic works correctly

The mock benchmark runs offline without model API keys. A clean checkout needs Node and Python test dependencies. Installing them can require network access.

## Reproducing from a Clean Clone

### Prerequisites

- **Node.js**: use the version in [`.nvmrc`](../.nvmrc) for the test suites
- **Python**: 3.12 or later
- **Git** and **Bash** on PATH

### Steps

1. Clone the repository (no special flags needed):
   ```bash
   git clone https://github.com/matt82198/aesop.git
   cd aesop
   ```

2. Verify Node.js and Python are installed:
   ```bash
   node --version
   python --version
   ```

3. Install the Node and Python test dependencies in the checkout. Use the Python environment that will run discovery.
   ```bash
   npm ci
   python -m pip install -r requirements-ci.txt
   ```

4. Run the Node and Python suites:
   ```bash
   # Run Node.js tests
   npm run test:node
   
   # Run Python tests
   python -m unittest discover -s tests
   ```

5. Run the benchmark scorer offline:
   ```bash
   # Run the benchmark unit tests (syntax, ground truth format, etc.)
   python -m unittest tests.test_bench_runner -v
   
   # Run the offline mock benchmark
   python tools/bench_runner.py --runner mock
   ```

## Local and GitHub Actions verification

Local repo mode and `.github/workflows/reproduce.yml` both exercise the language suites and the mock benchmark. The workflow also runs Playwright browser proofs.

### GitHub Actions Workflow (`reproduce.yml`)

The `reproduce` workflow in GitHub Actions automates testing:

1. **Fresh checkout**: Uses a clean clone (no state reuse from other CI jobs)
2. **Syntax checks**: Checks tracked `.sh` scripts with Bash and tracked `.mjs` files with Node, excluding `*.template.mjs` workflow templates from the Node check.
3. **Node.js tests**: Runs the full test suite with `npm run test:node`
4. **Python tests**: Selects Git-tracked `tests/test_*.py` modules, imports them and loads their tests with `unittest.TestLoader`.
5. **Benchmark scorer**: Proves the offline mock benchmark reproduces (no external API calls)
6. **Browser proofs**: Validates UI components with Playwright

The workflow is triggered:
- **Manually**: Via GitHub Actions "Run workflow" button (workflow_dispatch)
- **Weekly**: Every Sunday at 2:00 AM UTC (schedule)

### Local Reproduction

From the checkout root after installing the dependencies above:

```bash
node bin/cli.js reproduce
```

Local repo mode uses `unittest discover` for Python and Vitest for React components. Look at the `reproduce` workflow results for the Playwright browser proofs.

## What Is and Isn't Reproduced

### Covered by the local suite

- ✓ Node, shell and Python suites, plus React component tests when their prerequisites are present
- ✓ The benchmark **scorer logic** (matching, scoring, reporting)
- ✓ The benchmark **mock runner** (deterministic offline accuracy score)
- ✓ The committed benchmark files (`bench/tasks.jsonl`, `bench/ground_truth.jsonl`)

### Outside the local suite

- ✗ A real multi-model benchmark (calling Claude API, OpenAI, etc.)
- ✗ The dashboard browser tests (Playwright, requires UI setup)
- ✗ Performance/timing benchmarks
- ✗ The full CI job's additional linting and drift checks

The benchmark mock runner always returns the same accuracy score because it uses a hardcoded heuristic (plain string/regex matching), not a real model. This is intentional — the tests prove the *scorer* works correctly, not that any model achieves a specific accuracy.

## Interpreting Results

### Success

```
YAML is valid
All Node.js tests pass
All Python tests pass
Benchmark reproduction successful
```

### Failure

If any step fails, the workflow exits with a non-zero exit code and prints the failure details. Common issues:

1. **Node.js test failure**: Check `tests/*.test.mjs` for the specific failing test.
2. **Python test failure**: Check the error message; most often a missing test fixture or a test isolation bug.
3. **Benchmark reproduction failure**: Run `python tools/bench_runner.py --runner mock` manually to see the exact error.

## For Project Maintainers

When you add new features or tests:

1. Ensure all tests pass locally: `npm run test:all` (or individually per suite)
2. The `reproduce` workflow will catch any regressions automatically
3. If reproduction fails, it indicates the committed test fixtures or scorer are inconsistent

## References

- Test discovery: `python -m unittest discover --help`
- Benchmark scorer: `python tools/bench_runner.py --help`
- GitHub Actions workflow syntax: https://docs.github.com/en/actions
