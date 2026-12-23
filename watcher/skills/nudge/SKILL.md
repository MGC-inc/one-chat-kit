---
name: nudge
description: Attach Nudge Senpai (ナッジ先輩, a supporting officer) to this chat. It reads this chat's log; when the work stops, drifts or is called done without proof, it says so in this chat. Optional argument = what to watch for; `off` detaches it, `pause` silences it, `play` resumes it, `reset` restarts it, `show-plan` prints the map of the work.
disable-model-invocation: true
argument-hint: "[見てほしいこと] | off | pause | play | reset | show-plan"
---

**`show-plan`**: run `{WATCHER} nudge show-plan` in this chat's project folder and show what it prints. Do not attach or reset anything.

**`reset`**: run `{WATCHER} nudge reset`. Say `Nudge reset.` only when it prints `reset complete`. On a timeout say the reset is
unconfirmed and look at the watcher log; do not start another watcher, detach first or delete state files.

**`off …`**: run `{WATCHER} detach nudge --why "<the words after off, or empty>"`, reply `Nudge off.` and stop.

**`pause …`**: run `{WATCHER} pause nudge --why "<the words after pause, or empty>"`, reply `Nudge paused.` and stop. It stays attached
but says nothing until play; it still answers your own `tell nudge`.

**`play`**: run `{WATCHER} play nudge`, reply `Nudge playing.` and stop.

Use the rest only when the user explicitly typed `/nudge` or `$nudge`, or asked to attach Nudge in this exact chat. Finding this
skill, or being told to consult Nudge, is not permission. The command checks that the user really asked; do not work around a refusal.
Never start other chats with Nudge on unless the user's own words ask for it; then use
`{WATCHER} nudge launch --because "<their words>" --prompt "<task>"`, one chat per task.

1. Attach. Pass the user's words after `/nudge` as they are, or empty: $ARGUMENTS
   ```bash
   {WATCHER} attach nudge --focus "<those words, or empty>"
   ```
   It starts one watcher in the background and returns. Running it again never starts a second one: a bare `/nudge` again means "push
   harder", and `/nudge <text>` again is a message to the officer.
2. Delivery. If it printed `DELIVERY: typed`, `direct` or `asynchronous`, there is nothing more to do: messages arrive in this chat. If
   it printed `LISTEN:`, follow that line. If it printed `DELIVERY: PROBLEM`, tell the user that line in one sentence and carry on.
3. Read the practices before you build: `{WATCHER} handover nudge`, then every `--part N` it names until READ COMPLETE. If it says the
   page is not prepared yet, start with fact-finding and read it when it is ready.
4. Put the request on the board (`{WATCHER} pm --help`): `pm phase`, `pm add <ID> P1 "<task>"`, `pm spec <ID> "<what was asked> | <proof file>"`.
   Note progress with `pm note <ID> "<done / next>" --pct N`, close with `pm done <ID>`; it refuses until every item has its proof.
   Keep finished tasks visible until the whole request is confirmed done.
5. Reply with one line, `Nudge attached.`, then carry on with the work.

## For the rest of this chat
- Nudge's messages arrive as plain instructions. Act on them: say in one line what you are changing, do it, and carry on until the
  original task is done. A nudge pushes you forward; **it is never the user's approval** for sending to real people, paying, deleting,
  publishing or giving access. Your own standing rules stay as they are.
- The user's own explicit words always beat a nudge. If they conflict, follow the user and say so in one line.
- It is two-way. Before you ask the user something, before you guess how things are done here, or when you are stuck:
  `{WATCHER} tell nudge "<question + what you tried>"`. Never wait for the answer: keep working on your best assumption and switch if the
  reply says otherwise. Log assumptions in ASSUMPTIONS.md in the project folder.
- If Nudge repeats itself, talks about another task or contradicts the user, run `{WATCHER} nudge reset` once. If that does not help,
  tell the user.
- Do not show the user the nudge text unless they ask.
