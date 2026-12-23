# TASK: create

Create a new agent's prompt from a free-text intake. This is the build flow driven by
`expert.py new "<intake>"`; the full procedure is `_protocol/BUILD_PROTOCOL.md`.

In short: parse the intake → fetch and capture the sources verbatim into `references/` → author
`AGENT.md` from `AGENT_TEMPLATE.md` with every rule traced to a source → declare `tasks:` and
author the LOCAL policies (`policies/shorten.md`, `policies/research.md`) → `agent validate` →
register. Route at `deep` — assemble carefully.
