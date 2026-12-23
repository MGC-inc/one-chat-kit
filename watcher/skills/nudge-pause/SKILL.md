---
name: nudge-pause
description: Silence Nudge in this chat. Use when the user types /nudge-pause or $nudge-pause, or clearly asks for this.
disable-model-invocation: true
---

Run in this chat's project folder:

```bash
{WATCHER} pause nudge
```

On success say “Nudge paused.” Do not detach or reset.

This chat only: do not guess another chat and do not use `--all`. Report an error as it is.
