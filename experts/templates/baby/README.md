# {{NAME}}

{{PURPOSE}}

A standalone agent, ejected from one-chat-kit's experts. It runs on its own: this folder is the whole
agent — prompt, captured references, runner. Nothing here calls back into one-chat-kit, and
one-chat-kit does not have to be installed, reachable, or even switched on for this to work.

- slug: `{{SLUG}}` · id: `{{AGENT_ID}}` · parent: `{{PARENT}}`

## Run it

```bash
pip install -r requirements.txt
export ANTHROPIC_API_KEY=sk-ant-...          # the only credential it needs
export AGENT_HOME_SECRET=...                 # printed when it was ejected; see .env.example

python3 bin/home.py --claim                  # ONCE, on the machine it will live on
python3 bin/run.py "your prompt"
```

`bin/run.py --json` returns the result as JSON; `--stdin` reads the prompt from stdin;
`--slack` also posts the answer (needs `SLACK_BOT_TOKEN` + `AGENT_SLACK_CHANNEL`).

## It only runs at home

On the first run it **claims** the machine it is on: hostname, install path, and git remote are
recorded in `home.lock.json`, signed with `AGENT_HOME_SECRET`. Every later run checks that
fingerprint first and **exits without doing any work** if it no longer matches — a stray copy, a
restored backup, or a clone pulled onto the wrong box will not run as this agent.

```bash
python3 bin/home.py --status                 # where it thinks it lives, and whether this is it
```

Moving it is a decision the parent makes, not a local one:

```bash
expert.py rehome {{SLUG}}             # on the parent — prints a one-use token
python3 bin/home.py --claim --token <token>  # here, on the new machine
```

**What this is and isn't.** The signing secret ships with the agent, so someone with full read
access to this folder could forge a claim. This is tamper-evidence and accident-prevention, not
DRM: it stops the copy nobody meant to run, and it makes an unauthorized move visible to the
parent the next time it verifies. It does not stop a determined operator holding these files.

## It declares where it lives

Each run writes `.agent-home/declaration.json` — a signed statement of which machine, which path,
which remote, and when it last ran. With `AGENT_CHECKIN_PUSH=1` it commits and pushes that file,
so the parent can read it from the git remote without any inbound network path to this machine.
On the parent: `expert.py babies --verify`.

## Staying updated

The parent publishes new prompts and runtime to this repo's remote, signed:

```bash
python3 bin/update.py --check                # is an update waiting?
python3 bin/update.py                        # pull, verify every file against runtime.json, keep or roll back
```

An update that isn't signed by the parent is **rejected and rolled back** — a fast-forward from
the remote is not on its own proof of where a change came from.

## Deploying

`Dockerfile` and `agent.service` (systemd) are here as starting points. Two rules on any host:

1. Claim the home **after** the final install path is settled — the path is part of the binding.
2. Keep `.env` out of the image and out of git (`.gitignore` already excludes it).

## What's in here

| Path | What it is |
|---|---|
| `AGENT.md` | The agent's prompt — the thing that makes it this agent |
| `agent.yaml` | Manifest: slug, purpose, sources, and the `runtime:` block (model, effort, max_tokens) |
| `references/` | Source material captured verbatim when it was built |
| `bin/run.py` | Runner — composes the prompt, calls Claude, logs, declares |
| `bin/home.py` | Home binding: claim, enforce, declare |
| `bin/update.py` | Verified update from the parent |
| `home.json` | Identity issued by the parent (committed) |
| `home.lock.json` | The claim itself, signed (written on first claim) |
| `runtime.json` | Parent-signed manifest of the runtime files |
| `runs/` | One JSONL per day of what it did (gitignored) |
