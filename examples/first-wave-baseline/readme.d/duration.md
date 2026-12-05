## Expected End-to-End Duration

These are **planning estimates, not measurements** — nobody timed a real run to produce this
table. Implementation time in particular is dominated by your model, your repo size, and your CI,
so treat it as an order of magnitude only.

| Phase | Estimate | Notes |
|-------|----------|-------|
| Dispatch | seconds | Manifest parsed, items handed to workers |
| Implementation | tens of minutes | Parallel across the 5 items; the dominant term |
| Testing | minutes | The 5 `testCmd`s; see §5 for what they actually assert |
| Verification | minutes | CI on each branch |
| Merge | minutes | 5 independent branches, no file overlap |

