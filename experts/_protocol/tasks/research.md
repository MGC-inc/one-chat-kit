# TASK: research

Find ADDITIONAL sources to strengthen this agent's grounding, under the RESEARCH POLICY (global)
and the agent's LOCAL research criteria — both provided below. Local rules may only make
acceptance stricter.

## Procedure
1. Review what `references/` already covers (listed below) so you don't add duplicates.
2. Search for candidate sources on the given topic.
3. For each candidate, apply the three gates — reliability, recency, marginal value. Reject
   aggressively; most candidates should fail.
4. For each ACCEPTED source: capture it verbatim into `references/<name>.md`, and append it to
   `agent.yaml` `sources[]` with url, captured path, date, tier, and a one-line `adds:` note.
5. Do NOT touch `AGENT.md`. Do NOT weaken or remove existing references.

## Output (nothing else)
- `Accepted:` — for each: url, tier, date, one-line `adds:`.
- `Rejected:` — for each: url, and which gate it failed (reliability / recency / duplicate).
- `references/ now:` — the updated list of captured files.
