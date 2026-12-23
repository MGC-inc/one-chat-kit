# VALIDATOR

`expert.py validate <slug>` enforces the structural guarantees the BUILD PROTOCOL
depends on. It exits non-zero if any check fails.

## Automated checks (`agent validate`)

1. **Folder** `experts/people/<slug>/` exists.
2. **Manifest** `agent.yaml` parses and has every required key:
   `slug, name, version, status, purpose, default_mode, sources, created_by, created_at`.
3. **Slug match** — `agent.yaml:slug` equals the folder name.
4. **Mode valid** — `default_mode` is a real routing mode.
5. **AGENT.md exists** and contains all seven template section headers
   (`Identity & scope`, `Authoritative sources`, `Operating procedure`,
   `Rules & constraints`, `Output contract`, `Examples`, `Self-check`).
6. **Sources captured** — every `sources[].captured` path exists and is non-empty, and lives
   under `references/`.
7. **Traceability signal** — `AGENT.md` references at least one file in `references/`
   (the agent must actually use its captured knowledge).
8. **No template leftovers** — `AGENT.md` contains no `<...>` placeholder tokens and no
   `AGENT_TEMPLATE` comment block.
9. **Tasks resolve** — every declared `tasks[*]` has an existing procedure file (local `entry` or
   the shared `_protocol/tasks/<name>.md`) and a valid `mode`.
10. **Local policies present** — any declared `policies[*]` file exists and is non-empty, and if a
    `shorten` or `research` task is declared, its local policy exists (`create` must author it).

## Behavioral gate (`agent review` — separate from this structural validator)

`expert.py review <slug>` judges the agent's **behavior** against
`experts/_protocol/AGENT_STANDARDS.md` using an LLM judge (it reasons; it is not a hardcoded
checklist). It returns `VERDICT: PASS` / `REVISE`. Runs automatically after `agent new --auto`, and
must be re-run after any 修正. Add cross-cutting behavioral rules to `AGENT_STANDARDS.md` (one place),
and every agent is re-judged against them on its next review. Several "manual gates" below are now
covered by this judge.

## Manual gates (validator cannot enforce — the builder is responsible)

- Every rule/step genuinely traces to the cited reference (not just *a* reference).
- Nothing in `AGENT.md` exceeds what the sources support.
- Scope was not widened beyond the intake.
- The golden example actually obeys the Output contract.
