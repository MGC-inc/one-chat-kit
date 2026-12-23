# BUILD PROTOCOL

**You are building a new expert (an agent). Follow this protocol exactly.**
Its whole purpose is to keep you on rails: do these steps, in this order, and nothing else.
Do not improvise structure, do not add capabilities the sources do not support, do not
skip the reference-capture step. If you cannot complete a mandatory step, STOP and report —
never fabricate.

An "agent" here is a **named, reusable persona** stored as its own folder under
`experts/people/<slug>/`. Once built, it is invoked with `expert.py run <slug> "<prompt>"`
so the research/expertise is done **once** and reused forever — never re-researched per call.

---

## 0. Intake (everything comes from the intake prompt — not from flags)

You are given a single free-text **intake prompt**. It describes what the agent should be,
and it contains any source links inline. Parse it into:

- **slug** — short kebab-case id (e.g. `estimate-helper`). Derive from the intake;
  the scaffold may have suggested one — keep it unless it is wrong.
- **name** — human-readable title.
- **purpose** — one sentence: what this agent turns an input into.
- **sources[]** — every URL found in the intake prompt. These are authoritative.
- **scope / tone / constraints** — any behavioural notes stated in the intake.
- **tools** — only if the intake says the agent must call tools/MCP.

If the intake names no source and the agent's job depends on external knowledge, STOP and
say so — do not build an "expert" agent from memory.

---

## 0b. New agent, sub-agent, or a section of an existing one? (right size)

Separate only when the behaviour is clearly different or it is getting too complicated; do not overdo it.

- Keep **one main agent per kind of work** that owns the overall procedure (手順) and calls the others. It decides what happens next; it does not do every detail itself.
- Create a separate agent (or a sub-agent such as `<project>/<part>`) only when at least one holds, and write which one in the intake:
  1. **Clearly different behaviour or audience:** different access, permissions or risk (example: one that may only read and check, next to one that may change files).
  2. **Too complicated to stay in one:** its instructions dominate the existing agent, or changes for it keep breaking the rest.
  3. **Reused by several agents or projects.**
- Otherwise extend the existing agent with a method file. Not for a single task, a one-off, or a different topic with the same behaviour.
- Each fact and rule lives in one agent; the others point to it. When one agent's files are shipped elsewhere (a skill export), keep the other agent's material out of those files.
- The size is proven by results: if a split produces more hand-off mistakes than it removes, merge it back.

## 1. Fetch the sources (do not build from memory)

Fetch **every** URL in `sources[]`. Read them fully. If a fetch fails, retry once, then
STOP and report the dead source — do not guess its contents.

## 2. Capture sources verbatim into `references/` (MANDATORY)

For each source, save its content **verbatim** (cleaned to readable Markdown is fine, but do
not summarise or editorialise) into `experts/people/<slug>/references/<name>.md`. The reference file
is the agent's shipped knowledge — the guide travels *inside* the agent so nothing needs
re-fetching later. Record the mapping in `agent.yaml` under `sources[].captured`.

## 3. Author `AGENT.md` from the template (constrained fill only)

Copy `experts/_protocol/AGENT_TEMPLATE.md` and fill its sections. Rules:

- Use **only** the template's sections. Do not add, rename, or reorder them.
- Every MUST/NEVER rule and every step of the operating procedure must **trace to a captured
  reference** — cite it inline, e.g. `(ref: pricing-guide.md — "Guardrails")`.
- Do not introduce capabilities, claims, tools, or numbers absent from the sources.
- If the source implies adjacent scope, list it under **Out of scope** — do not build it.
- Write it operationally: someone running the agent should get a correct result without ever
  reading the source. This is the "detailed MD" — be specific, not generic.

## 4. Complete `agent.yaml`

Fill every field (see `AGENT_TEMPLATE.md` header for the schema): `slug`, `name`, `version`,
`purpose`, `default_mode`, `tools`, `sources[]` (each with `captured`), `created_by`,
`created_at`, `status: active`.

- `default_mode` is a routing mode (`instant|cheap|fast|proper|deep|chat`).
  Research/expert agents that assemble careful output → `deep`. Quick transformers → `fast`.

## 4b. Declare tasks and author the agent's LOCAL policies

Every agent supports the generic tasks `edit`, `shorten`, and `research` out of the box. In
`agent.yaml`, declare `tasks:` and `policies:` (see `AGENT_TEMPLATE.md`), and — this is required —
**author the agent's local policy files**, because `create` owns creating them:

- `policies/shorten.md` — domain-specific protected content + cut rules, extending
  `_protocol/SHORTEN_POLICY.md`. (What must never be cut when shortening this agent's prompts?)
- `policies/research.md` — domain source tiers, recency threshold, and whether community sources
  count, extending `_protocol/RESEARCH_POLICY.md`.

Local policies may only make the global policy STRICTER, never looser. Declaring a `shorten` or
`research` task without its local policy makes `agent validate` fail.

## 5. Validate

Run `expert.py validate <slug>`. It must exit 0. Fix anything it flags. See
`experts/_protocol/VALIDATOR.md` for the checks and the manual gates it cannot enforce.

## 5b. Review against the 共通 standards (behavioral gate)

Run `expert.py review <slug>`. It judges the agent against
`experts/_protocol/AGENT_STANDARDS.md` (behavior — trust-the-model, act-don't-propose, grounding,
safety/reversibility, etc.) via an LLM judge, and must return `VERDICT: PASS`. Fix any REVISE items.
This gate runs **automatically** after `agent new --auto`, and MUST be re-run after any 修正 to an
existing agent. (`agent validate` covers structure; `agent review` covers behavior.)

## 6. Publish

There is nothing to register: `expert.py list` shows every folder in `experts/people/`. Add `aliases:` and
`intent_keywords:` to `agent.yaml` so a chat can tell when this agent is the right one. Then commit inside the
agent's own repo (a new agent gets one automatically): `bash experts/_protocol/bin/agent_git.sh experts/people/<slug> "<msg>"`.

## Anti-tangent rules (the whole point of this file)

1. **One agent = one job.** The intake defines the job. Do not widen it.
2. **No source, no rule.** If you can't cite a captured reference for a rule, cut the rule.
3. **Template is fixed.** Sections come from `AGENT_TEMPLATE.md` — do not redesign the format.
4. **Capture before author.** `references/` must be populated before `AGENT.md` is written.
5. **Fail loud.** Unreachable source, ambiguous scope, missing intake info → STOP and report;
   never paper over it with invented content.
