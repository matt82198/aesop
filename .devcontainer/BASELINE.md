# Linux baseline: aesop origin/main (d65f17ad)

Recorded 2026-12-01 (America/Chicago). Source sha: `d65f17ad0a551dfa5d4b7c3484df97ddfbdcb249`
(fix(receipt): derive per-part receipt budget from shard timing (#1535)).

Two result sets follow. Each is labelled with where it ran. Do not merge their numbers.

1. **WSL Ubuntu 26.04.1** (host-side WSL2 distro, kernel 6.18 WSL2), clone at `~/aesop-baseline`.
2. **Docker image `aesop-ubuntu-baseline`** built from `.devcontainer/Dockerfile` (ubuntu:24.04), build context = the WSL clone at the same sha.

## Image status

The image is BUILT (`docker build` exit 0, Docker server 29.9.3). Setup and suites were run inside it.
A first build used the Windows worktree as context and failed the git-dependent suites
(`.git` is a pointer file to a Windows path). Rebuilt from the WSL clone. The `AESOP_ROOT`
pin was removed from the Dockerfile after it made three scaffold push tests refuse to run.

## WSL Ubuntu 26.04.1: tool versions

| tool | version | path |
|---|---|---|
| node | v22.22.1 | /usr/bin/node |
| npm | **ABSENT on Linux** (only the Windows npm.exe is reachable through WSL interop at `/mnt/c/Program Files/nodejs/npm`) | - |
| python3 | 3.14.4 | /usr/bin/python3 |
| pip | **ABSENT** | - |
| git | 2.53.0 | /usr/bin/git |

## WSL setup result

- `npm ci`: NOT VALID. The first attempt resolved `npm` to the Windows binary through interop, so it is
  not a Linux install. The Linux npm package is missing (a missing system package, see below).
- Python venv: FAILED. `python3 -m venv` exits with "ensurepip is not available". Missing system package:
  **python3.14-venv** (`apt install python3.14-venv` would provide it). Not installed, per the no-apt rule.
  No pip, so no PyYAML, pyflakes, pytest, cryptography, anthropic, or playwright.

## WSL test results

| suite | result | notes |
|---|---|---|
| node (`test:node` command run directly, npm absent) | 1061 tests, 1048 pass, 10 fail, 3 skipped | wrapper reported exit 0 with 10 failing tests |
| shell (`test:sh`) | not run | needs bash test runner plus pip-provided tools; skipped in this pass |
| python (`test:py`) | INCOMPLETE: killed at the 160s foreground limit before the summary; no pass or fail count | wrapper printed exit 0 anyway |

WSL node failures by cause:
- **missing binary (Linux npm, via Windows npm interop):** 5 tests (`bin/cli.js` npm-pack and tarball-list checks, MCP helper, provenance receipt). Error: `npm pack exited 38` with a UNC path `\\wsl.localhost\Ubuntu\Ubuntu\root\...`.
- **missing Python package (pyflakes, not installed):** 5 tests (`713` doctor PASS on a fresh scaffold, and `859`-`862` scaffold push and bootstrap). Error: `.pyflakes-baseline.json must PASS on a fresh scaffold`; the push tests then fail `BOOTSTRAP` with no pyflakes baseline. Attribution to pyflakes is inferred from the baseline message and not separately proven.
- path, shell, CRLF: none seen in the node failures.

## Docker image: test results

| step | result |
|---|---|
| `docker build` | OK (Node 22.22.1, Python 3.12.3, git 2.43.0, gh 2.45.0, npm 10.9.4) |
| setup `npm ci` + venv `pip install -r requirements-ci.txt -r requirements.txt` | OK |
| node (`npm run test:node`) | 961 tests, 958 pass, 0 fail, 3 skipped; exit 0 |
| shell (`npm run test:sh`) | 32 passed, 0 failed; exit 0 |
| python (`npm run test:py`) | 8094 tests in 514s; FAILED (failures=5, skipped=40). The wrapped command exited 1. |

Image Python failures by cause:
- **environment, live origin reachable from the container (3):** remote-refs tripwire reported `refs/heads/main`, `agy/chat-render-perf`, `fix/ae-receipt-failure-explained` moved during the run. The container's `origin` is the real GitHub remote, not a local bare repo. Not product code.
- **missing credentials (2):** `zero-retrigger` tests (#801, #710) fail on `gh workflow run` with "workflow dispatch refused". `gh` has no auth in the image.
- No path, shell, CRLF, or missing-binary failures in the image run.

Earlier image failures, now resolved:
- 3 scaffold push tests failed because `ENV AESOP_ROOT=/workspaces/aesop` disagreed with the fixture root. Removed from the Dockerfile and devcontainer.
- `gitattributes-eol` and `domain-map-drift` failures came from a worktree build context, not product code.

## Discrepancies not explained

- Node test counts differ: WSL direct run 1061 tests, image 961. Same glob, same node version family. Not resolved in this pass.
- The `npm run` and direct wrapper runs in WSL report exit 0 while tests fail. The wrapper exit status is not a reliable gate signal on this path.

## Not done

- No product code or assertion was changed.
- `gh` was not checked inside WSL. The image has gh 2.45.0.
