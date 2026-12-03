## How to Use This as a Reference

### For Adopters

1. **Copy the manifest** into your first wave:
   ```bash
   cp examples/first-wave-baseline/wave-manifest.json my-project/wave-manifest.json
   ```

2. **Customize the 5 items** for your project:
   - Replace items with your team's backlog
   - Ensure no file overlaps (the linter's `ownership_disjointness` check proves this)
   - Update prompts and test commands

3. **Validate before dispatch** — note this is `wave_manifest_lint.py`, **not**
   `wave_templates.py validate`, which takes `--template` and no file argument:
   ```bash
   python tools/wave_manifest_lint.py my-project/wave-manifest.json
   ```

4. **Check your own testCmds are fail-closed.** Adapt `verify-testcmds.sh`: put your repo in the
   pre-work state, run each `testCmd`, and confirm every one exits non-zero *before* the work is
   done. Any gate that already passes is measuring nothing.

### For Maintainers

This example is a **shipping artifact**. What is actually verified, and how:

| Claim | How it is checked |
|-------|-------------------|
| Manifest schema is valid | `wave_templates.validate_manifest(..., allow_placeholders=False)` |
| File ownership is disjoint | `wave_manifest_lint.py` -> `PASS: ownership_disjointness` |
| Prompts carry the isolation marker | `wave_manifest_lint.py` -> `PASS: prompt_sanity` |
| Every `testCmd` is fail-closed | `verify-testcmds.sh` (pre-work FAIL / post-work PASS) |
| Command output in this README | Captured from real runs on 2026-08-02, not hand-written |

Known limitation, stated plainly: `simplify-util-functions` gates on the required
`Refactor goal:` marker plus a green test run. That proves the worker touched the file and left
the tests passing; it cannot judge whether the refactor genuinely improved the code. That last
step remains a human review call, and no `testCmd` in this kit pretends otherwise.

