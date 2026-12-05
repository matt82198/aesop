## Troubleshooting

### `wave_templates.py validate <path>` exits 2
That is expected — `validate` only takes `--template {saas,data,library,all}` and accepts no file
argument. To validate a manifest *file*, use `python tools/wave_manifest_lint.py <path>`.

### Manifest Fails Validation
- Check for duplicate file ownership: each slug must own disjoint files
- Verify all required fields (`slug`, `prompt`, `ownsFiles`, `testCmd`) are present
- Ensure `testCmd` is a real executable command (exists on PATH or is a repo-relative script)
- A `WARN: testcmd_validity: No testCmd specified` is expected for this kit: that check reads a
  top-level `testCmd`, while the wave engine reads a per-item `testCmd`. Do not "fix" it by
  adding a top-level key.

### Test Command Fails Locally
- The test commands assume a basic project structure (README.md, tests/, docs/, src/utils/)
- Customize test commands to match your actual project layout
- Use relative paths from the repository root

### Merge Conflicts Despite Disjoint Files
- Verify the manifest by running the validator
- Check for glob patterns in `ownsFiles` that might overlap
- Confirm all 5 branches are up-to-date with main before merging

