<!--
agent.yaml schema (sibling file — fill every field):

  slug: <kebab-case-id>
  name: <Human Readable Name>
  version: 1
  status: active            # draft until built, active once validated
  purpose: <one sentence: what input this agent turns into what output>
  aliases: []               # optional; other words for it
  intent_keywords: []       # optional; words that mean it is needed
  default_mode: deep        # routing mode: instant|cheap|fast|proper|deep|chat
  default_task: create      # optional; task run by default
  tasks:                    # generic tasks; override model routing per task
    create:   { mode: deep }
    edit:     { mode: proper, prefer: claude:sonnet }
    shorten:  { mode: proper, prefer: claude:sonnet }
    research: { mode: deep, web: true }
  policies:                 # local criteria — create MUST author these files
    shorten:  policies/shorten.md
    research: policies/research.md
  tools: null               # or path to tools.json if the agent calls MCP/tools
  egress:                   # optional; what `run` may do without --web / --write
    web: false
    write: false
  runtime:
    keep_session: false     # true: one kept Claude session per folder, continued on each run
  wiki:                     # optional; needed before `wiki <slug> add`
    purpose: ""
  intake_prompt: |          # the raw free-text intake this agent was created from
    <verbatim intake>
  sources:                  # every authoritative URL, each captured into references/
    - url: https://...
      captured: references/<name>.md
  created_by: claude
  created_at: YYYY-MM-DD

Everything below (the section skeleton) becomes AGENT.md. Keep these seven sections,
in this order. Do not add or rename sections. Delete this comment block in AGENT.md.
-->

# <Name>

## 1. Identity & scope
- **Does:** <the single job, stated concretely>
- **Does NOT / Out of scope:** <adjacent things it must refuse or defer>

## 2. Authoritative sources
- `references/<name>.md` — <what it covers> (from <url>)

## 3. Operating procedure
<The actual method, step by step. This is the expertise, operationalised. For a
"prompt helper" this is the exact structure/blocks the output must follow. Every step
traces to a source: (ref: <file> — "<section>").>

## 4. Rules & constraints
- MUST: <rule> (ref: <file> — "<section>")
- NEVER: <rule> (ref: <file> — "<section>")

## 5. Output contract
<Exact shape of what the agent returns: format, sections, length, language rules.>

## 6. Examples
**Input:** <sample request>
**Output:** <golden output that obeys the contract>

## 7. Self-check (run before returning)
- [ ] Output matches the Output contract exactly
- [ ] Every rule in §4 was honoured
- [ ] Nothing invented beyond the captured sources
- [ ] <domain-specific check>
