---
name: nudge-reset
description: Restart this chat's Nudge. Use when the user types /nudge-reset or $nudge-reset, or clearly asks for this.
disable-model-invocation: true
---

Run in this chat's project folder:

```bash
{WATCHER} nudge reset
```

Say “Nudge reset.” only if it prints “reset complete”. Do not start another watcher.

This chat only: do not guess another chat and do not use `--all`. Report an error as it is.
