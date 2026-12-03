## Next Steps

Once you've walked through this example:

1. **Read the architecture guide**: `docs/ARCHITECTURE.md` explains the wave engine
2. **Explore the driver**: `driver/wave_loop.py` shows the actual dispatch and merge logic
3. **Try a real wave**: use the `/buildsystem` skill, or drive the engine directly:
   ```bash
   python driver/wave_loop.py --manifest examples/first-wave-baseline/wave-manifest.json --one-turn
   ```
   (`aesop wave` is a namespace, not a runner — its verbs are `preflight`, `manifest-lint`,
   `template`, `scorecard`, and `resume`. `aesop wave <manifest>` exits 2 with
   `Unknown verb`.)

