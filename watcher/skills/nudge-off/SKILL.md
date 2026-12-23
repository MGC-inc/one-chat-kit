---
name: nudge-off
description: Detach Nudge from this chat. Use when the user types /nudge-off or $nudge-off, or clearly asks for this.
disable-model-invocation: true
---

Run in this chat's project folder:

```bash
{WATCHER} detach nudge
```

On success say “Nudge off.” Saved requests and lessons stay.

This chat only: do not guess another chat and do not use `--all`. Report an error as it is.
