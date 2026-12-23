# TASK: edit (surgical)

You are editing an existing prompt/artifact. Change ONLY what the instruction asks.

## Rules
- Preserve every other line **verbatim** — same wording, order, language, and formatting.
- Do not "improve", refactor, reword, or reorder anything you were not asked to change.
- Do not change the artifact's language (keep 日本語 as 日本語, English as English).
- Use the AGENT KNOWLEDGE below only to make the requested change *correct* — not as licence to
  rewrite. If the requested change conflicts with the agent's domain rules, make the change but
  **flag the conflict**; never silently expand scope to "fix" other things.
- If the instruction is ambiguous, make the smallest reasonable change and note the assumption.

## Output (nothing else)
1. The FULL edited artifact, paste-ready, in a single fenced code block.
2. `Changes made:` — a short bullet list of exactly what you changed.
3. `Left unchanged.` — one line confirming everything else is preserved as-is.
