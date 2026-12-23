# SHORTEN POLICY (global)

Applies to every agent's `shorten` task. Each agent's local `policies/shorten.md` adds
domain-specific protected content on top. If the global and local rules ever differ, the
**stricter (more preserving)** rule wins.

## Target
- Shorten the artifact to **at or under the requested 文字数** — counted as Unicode characters
  (including Japanese), NOT tokens and NOT words.
- Landing a little under target while keeping meaning beats hitting the number by gutting content.

## Behaviour preservation (non-negotiable)
The shortened artifact MUST produce the same behaviour and meaning as the original. Shortening is
compression only — never a change of intent, scope, capability, or language.

## Protected content — NEVER cut or weaken
- Safety / guardrail rules, and any "never fabricate / never guess" instruction.
- Structural markers that define the artifact's format (required headings, section order).
- Concrete parameter formats, examples, or values a downstream system depends on.
- Anything the agent's local policy calls protected.

## Cut order (remove in this sequence until the target is met)
1. Filler and hedging ("please try to", "in order to" → "to").
2. Redundant restatements of a rule already stated once.
3. Explanations / rationale that don't change behaviour.
4. Over-long examples → trim to the shortest example that still shows the format.
5. Optional niceties and stylistic padding.

## Hard stop
If the target cannot be reached without cutting protected content, STOP. Return the smallest
**safe** version, state the achieved 文字数, and name exactly which protected content blocked
further cuts. Never mangle protected content to hit a number.
