# TASK: shorten

Shorten the artifact to at or under the target 文字数, following the SHORTEN POLICY (global) and
the agent's LOCAL shorten criteria — both provided below. Where they differ, the more preserving
rule wins.

## Procedure
1. Count the current 文字数 (Unicode characters, including Japanese).
2. Remove content in the policy's cut order until you reach the target.
3. Never cut protected content. Preserve behaviour, structure, and language.
4. If you cannot reach the target without cutting protected content, STOP at the smallest safe
   version.

## Output (nothing else)
1. The shortened artifact, paste-ready, in a single fenced code block.
2. `文字数: <before> → <after>  (target <N>)`
3. `Cut:` — a short bullet list of what you removed.
4. If you hit the hard stop: `Hard stop:` — the protected content that blocked further cuts.
