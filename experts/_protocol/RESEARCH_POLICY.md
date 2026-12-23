# RESEARCH POLICY (global)

Applies to every agent's `research` task — finding ADDITIONAL sources so the agent is grounded in
more than one page. Each agent's local `policies/research.md` sets the domain's source tiers,
recency threshold, and whether community sources count. Global rules are the floor: **local rules
may only make acceptance stricter, never looser.**

## Goal
Add sources that genuinely improve grounding. More sources is not the goal — better coverage is.
Reject aggressively; most candidates should fail.

## Acceptance rubric — accept a source ONLY if it passes ALL three gates
1. **Reliability**
   - Accept: first-party / official documentation, official repos, official changelogs,
     standards, primary sources.
   - Accept *conditionally*: community-driven sources (official forums/Discord, well-known
     community cookbooks/repos) — ONLY if the agent's local policy declares this domain
     community-driven and names the allowed communities.
   - Reject: random blog posts / 記事 / Medium / SEO pages / marketing / AI-generated summaries /
     anything whose authorship or authority can't be established.
2. **Recency**
   - The source must show a publication or last-updated date within the domain's recency
     threshold (set locally). Undated pages are rejected for anything version- or time-sensitive.
3. **Marginal value**
   - Reject if it merely duplicates what `references/` already covers. It must add a new rule,
     technique, example, or correction. State in one line what it adds that we lacked.

## On acceptance
- Capture the source VERBATIM into `references/<name>.md` (same rule as the build protocol).
- Append to `agent.yaml` `sources[]`: url, captured path, date, tier (`official` | `community`),
  and a one-line `adds:` note.
- Never silently overwrite an existing reference — add a new file or version it.

## On rejection
- Note the URL and the gate it failed. Do not capture it. Do not cite it.
