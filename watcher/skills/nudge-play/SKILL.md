---
name: nudge-play
description: Let Nudge speak again in this chat. Use when the user types /nudge-play or $nudge-play, or clearly asks for this.
disable-model-invocation: true
---

Run in this chat's project folder:

```bash
{WATCHER} play nudge
```

On success say “Nudge playing.” If it is not attached, say so; do not attach it.

This chat only: do not guess another chat and do not use `--all`. Report an error as it is.
