# First-Wave Replay Kit: Verified Baseline Example

- Overview -> readme.d/overview.md | 539 B | 9 lines | f2ec6813 | Scope of the five-item replay and its captured evidence.
- What this demonstrates -> readme.d/demonstration.md | 356 B | 7 lines | 8ea1e83f | Manifest design, parallel dispatch, tests and merging.
- Prerequisites -> readme.d/prerequisites.md | 188 B | 7 lines | b675410c | Required tools and repository setup.
- Quick start -> readme.d/quick-start.md | 6983 B | 182 lines | 797298c0 | Run the walkthrough from cloning through the merge phase.

The wave engine's own merge behaviour is in `driver/wave_loop.py`; this kit does not ship a
captured merge transcript, because the output depends on your remote, your branch protection
rules, and your CI. Do not treat any timing below as a measurement of your repo.

- Expected end-to-end duration -> readme.d/duration.md | 670 B | 14 lines | 4587cb60 | Planning estimates for each phase.
- Files in this example -> readme.d/kit-files.md | 417 B | 8 lines | 500c09e4 | Contents of the replay kit.
- Using the kit -> readme.d/using-the-kit.md | 1902 B | 41 lines | 1cec3e2c | Adopter instructions and maintainer verification criteria.
- Troubleshooting -> readme.d/troubleshooting.md | 1202 B | 24 lines | b06dc353 | Resolve manifest, test command and merge failures.

- A `WARN: testcmd_validity: No testCmd specified` is expected for this kit: that check reads a
  top-level `testCmd`, while the wave engine reads a per-item `testCmd`. Do not "fix" it by
  adding a top-level key.

- Next steps -> readme.d/next-steps.md | 628 B | 14 lines | c5216432 | Read the architecture and run the wave engine.
- Questions -> readme.d/questions.md | 142 B | 8 lines | d1f59986 | Documentation and the CLI health check.

- Wave manifest -> wave-manifest.json | 3881 B | 56 lines | 6b77d2ee | Five file-disjoint items and their test commands.
- Sample backlog -> sample-backlog.md | 5203 B | 101 lines | 5ffbdf9b | Per-item evidence and expected effort.
- Verification script -> verify-testcmds.sh | 5837 B | 161 lines | 91fd6765 | Exercises each test command before and after implementation.
- Manifest lint -> ../../tools/wave_manifest_lint.py | 22822 B | 655 lines | 849b1c13 | Lint a manifest file.
- Manifest schema -> ../../tools/wave_templates.py | 14697 B | 391 lines | 2783e65d | Validate the schema and inspect built-in presets.
- Architecture guide -> ../../docs/ARCHITECTURE.md | 13477 B | 329 lines | c2856d9f | Wave-engine architecture.
- Wave driver -> ../../driver/wave_loop.py | 135606 B | 3457 lines | cd35019b | Dispatch and merge implementation.
