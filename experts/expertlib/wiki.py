"""Per-persona wiki: an agent's own growing body of knowledge, in people/<slug>/wiki/.

    expert.py wiki <slug> search WORDS...        ranked pages + the matching line
    expert.py wiki <slug> show PAGE
    expert.py wiki <slug> add PAGE "fact (evidence)" [--title T]   append-only; evidence required
    expert.py wiki <slug> purpose                what this wiki is for (agent.yaml `wiki:`; required before add)
    expert.py wiki <slug> lookup "situation" [--project P] [-n 8]   FASTEST: the most relevant facts
    expert.py wiki <slug> brief --project P      everything for a project + parent(s), then top 共通
    expert.py wiki <slug> projects [--sync]      project list (agent.yaml wiki.projects_cmd, or settings.json projects_cmd)
    expert.py wiki <slug> index | lint | log [N]
    expert.py wiki <slug> revert SHA             undo one write (git revert in the agent's repo)
    expert.py wiki <slug> gc                     `git gc --prune=now` on the agent's repo; prints size before/after

Follows the WUPHF wiki schema
and Karpathy's "LLM wiki" pattern: index.md (one line per page, read first), log.md (append-only
date | author | what), pages/<page>.md (one concept per page), facts/<page>.jsonl (append-only
facts with a deterministic id, so a repeated fact is refused). Every write is committed to the
agent's own git repo, authored by the writer (env AGENT, default the slug), so it is revertible.

ONE_CHAT_WIKI_DIR=<dir> redirects every operation to a copy and skips commits (for test runs).
<dir> is either one wiki copy (pages/, facts/, ...) or a folder of copies, one per slug (<dir>/<slug>/).
`expert.py wikis` honours it the same way, so both report the same sizes.

Evidence (rule W2) is any of: a URL, a file path, an recall.py search hit (`entry:123`,
`session:<id>`), or a date next to a quoted reaction.
"""
from __future__ import annotations

import hashlib
import fcntl
import tempfile
import json
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any, Callable

from . import settings

SLUG_RE = re.compile(r"[a-z0-9-]{3,48}")
MAX_FACT = 700
# Size limits so no wiki can eat the disk. Override per agent: agent.yaml wiki.limits.
# repo_mb bounds the agent's git repo (every add is a commit); `gc` packs it, history is never rewritten.
# Hybrid lookup blend: share of word matching, and the cosine treated as "unrelated" (tuned on the
# retrieval tests; env overrides are for tests only).
LEX_W = float(os.environ.get("ONE_CHAT_WIKI_LEX_W", "0.4"))
SEM_FLOOR = float(os.environ.get("ONE_CHAT_WIKI_SEM_FLOOR", "0.3"))
FLOOR_SHARE = float(os.environ.get("ONE_CHAT_WIKI_LEX_FLOOR", "0.25"))
NEAR_DUP = 0.6  # token overlap at which a new fact counts as a reworded copy of an existing one
DEFAULT_LIMITS = {"page_kb": 16, "wiki_mb": 5, "max_pages": 200, "log_lines": 500, "repo_mb": 50}
EVIDENCE_RE = re.compile(
    r"https?://\S+"
    r"|[\w./~-]+\.(?:md|py|jsonl|json|csv|yaml|yml|txt|png|pdf|html)\b"
    r"|\bentry[:= #]?\d+\b"
    r"|\bsession[:= ]?[0-9a-f][0-9a-f-]{7,}\b"
    r"|\b20\d\d-[01]\d-[0-3]\d\b",
    re.I,
)


PROJECT_LINE_RE = re.compile(r"^(?P<id>[0-9a-f]{8})\s+(?P<name>.+?)\s{2,}\[(?P<status>[^\]]+)\](?:.*?\(子 of (?P<parent>.+?)\)?\s*$)?")


def _tokens(text: str) -> list[str]:
    """Search tokens: lowercase ASCII words plus CJK character bigrams (works for 日本語 without a tokenizer)."""
    text = text.lower()
    toks = re.findall(r"[a-z0-9][a-z0-9_.-]{1,}", text)
    for run in re.findall(r"[\u3040-\u30ff\u3400-\u9fff\uff66-\uff9f][\u3040-\u30ff\u3400-\u9fff\uff66-\uff9f0-9０-９]*", text):
        toks += [run[i:i + 2] for i in range(max(1, len(run) - 1))]
    return toks


class Wiki:
    def __init__(self, agent_root: Path, author: str, root: Path | None = None, spec: dict | None = None):
        self.spec = spec or {}  # agent.yaml `wiki:` — purpose, belongs, does_not_belong
        self.agent_root = agent_root
        self.root = root or agent_root / "wiki"
        self.sandbox = root is not None  # a test copy: never committed to the agent's repo
        self.pages = self.root / "pages"
        self.facts = self.root / "facts"
        self.author = author

    # ---------------------------------------------------------------- helpers
    @property
    def limits(self) -> dict:
        return {**DEFAULT_LIMITS, **(self.spec.get("limits") or {})}

    def size_bytes(self) -> int:
        return sum(f.stat().st_size for f in self.root.rglob("*") if f.is_file()) if self.root.exists() else 0

    def repo_bytes(self) -> int | None:
        """Size of the agent's own git repo (.git), or None when it has none."""
        g = self.agent_root / ".git"
        if not g.exists():
            return None
        return sum(f.stat().st_size for f in g.rglob("*") if f.is_file())

    def gc(self) -> dict:
        """Pack the agent's repo (`git gc --prune=now`). Never squashes or rewrites history.
        A sandbox run (ONE_CHAT_WIKI_DIR) never touches the real repo."""
        before = self.repo_bytes()
        if before is None:
            return {"status": "no-git", "before_kb": None, "after_kb": None}
        if self.sandbox:
            return {"status": "sandbox-skipped", "before_kb": round(before / 1024), "after_kb": round(before / 1024)}
        r = self.git("gc", "--prune=now", "--quiet")
        if r.returncode != 0:
            raise RuntimeError(f"git gc failed: {(r.stderr or r.stdout).strip()[:300]}")
        after = self.repo_bytes() or 0
        return {"status": "ok", "before_kb": round(before / 1024), "after_kb": round(after / 1024)}

    # ---------------------------------------------------------------- projects (your own list is the source)
    def projects_file(self) -> Path:
        return self.root / "projects.json"

    def projects(self, sync_if_stale: bool = True) -> list[dict]:
        f = self.projects_file()
        stale = not f.exists() or time.time() - f.stat().st_mtime > 24 * 3600
        if stale and sync_if_stale and (self.spec.get("projects_cmd") or settings.get("projects_cmd")):
            try:
                self.sync_projects()
            except Exception:
                pass
        try:
            return json.loads(f.read_text())
        except (OSError, ValueError):
            return []

    def sync_projects(self) -> list[dict]:
        """Pull the project list (agent.yaml wiki.projects_cmd, or settings.json projects_cmd) into projects.json."""
        cmd = [str(c) for c in self.spec.get("projects_cmd") or settings.get("projects_cmd") or []]
        if not cmd:
            raise ValueError("no wiki.projects_cmd in agent.yaml")
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=60).stdout
        rows = []
        for line in out.splitlines():
            m = PROJECT_LINE_RE.match(line.strip())
            if m:
                rows.append({"id": m["id"], "name": m["name"].strip(), "status": m["status"],
                             "parent_hint": (m["parent"] or "").strip()})
        for r in rows:  # parent names are truncated in the listing: resolve by prefix
            hint = r.pop("parent_hint")
            par = next((x for x in rows if hint and x["name"].startswith(hint[:12])), None) if hint else None
            r["parent"] = par["id"] if par else ""
        if rows:
            self.root.mkdir(parents=True, exist_ok=True)
            self.projects_file().write_text(json.dumps(rows, ensure_ascii=False, indent=1))
        return rows

    def resolve_project(self, q: str | None) -> dict | None:
        """A project by id prefix or (part of) its name; None for 共通 / unknown."""
        if not q or q.strip().lower() in ("", "共通", "common", "kyoutsuu", "none"):
            return None
        q = q.strip()
        for alias, real in (self.spec.get("project_aliases") or {}).items():  # a short name -> the full project name
            q = re.sub(re.escape(alias), real, q, flags=re.I)
        rows = self.projects()
        exact = [r for r in rows if r["id"].startswith(q.lower()) or r["name"] == q]
        if exact:
            return exact[0]
        part = [r for r in rows if q in r["name"] or r["name"] in q]
        if not part:  # token overlap
            qt = set(_tokens(q))
            scored = sorted(((len(qt & set(_tokens(r["name"]))), r) for r in rows), key=lambda x: -x[0])
            part = [r for sc, r in scored if sc and sc == scored[0][0]]
        if not part:
            return None
        ids = {r["id"] for r in part}
        parents = [r for r in part if any(x.get("parent") == r["id"] for x in part)]  # vague name -> umbrella project
        if parents:
            return min(parents, key=lambda r: len(r["name"]))
        roots = [r for r in part if not r.get("parent") or r["parent"] not in ids]
        rows_by_id = {r["id"]: r for r in rows}
        umbrella = {r.get("parent") for r in part if r.get("parent")}
        if len(part) > 1 and all(r.get("parent") for r in part) and len(umbrella) == 1 and next(iter(umbrella)) in rows_by_id:
            return rows_by_id[next(iter(umbrella))]
        return min(roots or part, key=lambda r: len(r["name"]))

    def project_chain(self, proj: dict | None) -> list[str]:
        chain, rows = [], {r["id"]: r for r in self.projects(sync_if_stale=False)}
        while proj and proj["id"] not in chain:
            chain.append(proj["id"])
            proj = rows.get(proj.get("parent") or "")
        return chain

    # ---------------------------------------------------------------- fast lookup over facts
    def all_facts(self) -> list[dict]:
        """Every fact. A compiled page (one record) is split into its bullets/paragraphs, so each rule in
        it stays findable on its own instead of only the first part of the page."""
        out = []
        for f in sorted(self.facts.glob("*.jsonl")) if self.facts.exists() else []:
            facts, _ = self.facts_of(f.stem)
            pf = self.pages / f"{f.stem}.md"
            title = self.title(pf) if pf.exists() else f.stem.replace("-", " ")
            for x in facts:
                x.setdefault("page", f.stem)
                if x.get("type") != "compiled":
                    out.append({**x, "context": title})
                    continue
                # each chunk keeps its page title and section heading: "Correct: return the link" alone
                # loses the situation it answers
                chunks, cur, section = [], [], ""
                for line in x.get("text", "").splitlines():
                    if line.startswith("#") or not line.strip():
                        if cur:
                            chunks.append((section, " ".join(cur))); cur = []
                        if line.startswith("## "):
                            section = line.lstrip("#").strip()
                        continue
                    if line.lstrip().startswith(("- ", "* ")) and cur:
                        chunks.append((section, " ".join(cur))); cur = []
                    cur.append(line.strip())
                if cur:
                    chunks.append((section, " ".join(cur)))
                for i, (sec, c) in enumerate(chunks):
                    out.append({**x, "id": f"{x.get('id')}.{i}", "text": c, "context": title + (f" / {sec}" if sec else "")})
        return out

    # Meaning-based matching.
    # Local Ollama bge-m3 (multilingual: Japanese + English); vectors cached outside the repo; any failure
    # falls back to word matching, so lookup never breaks.
    EMBED_MODEL = os.environ.get("ONE_CHAT_WIKI_EMBED_MODEL", "bge-m3")  # read at import; evals override per process
    EMBED_URL = os.environ.get("ONE_CHAT_WIKI_EMBED_URL", "http://localhost:11434/api/embed")
    # How long Ollama keeps bge-m3 loaded after a lookup. 5 min like every other caller. A reload costs ~3 s on a busy Mac, warm ~0.03 s.
    EMBED_KEEP_ALIVE = os.environ.get("ONE_CHAT_WIKI_EMBED_KEEP_ALIVE", "5m")

    def _embed(self, texts: list[str], timeout: float = 20) -> list[list[float]] | None:
        if os.environ.get("ONE_CHAT_WIKI_EMBED") == "0" or not texts:
            return None
        import urllib.request
        try:
            req = urllib.request.Request(self.EMBED_URL, data=json.dumps(
                {"model": self.EMBED_MODEL, "input": texts, "keep_alive": self.EMBED_KEEP_ALIVE}).encode(),
                headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                vecs = json.loads(r.read()).get("embeddings")
        except Exception:
            return None
        if not vecs or len(vecs) != len(texts):
            return None
        out = []
        for v in vecs:
            n = sum(a * a for a in v) ** 0.5 or 1.0
            out.append([round(a / n, 5) for a in v])
        return out

    def _embed_cache_path(self) -> Path:
        key = hashlib.sha256(str(self.root.resolve()).encode()).hexdigest()[:12]
        return settings.EXPERT_DATA / "wiki-embed" / f"{key}-{self.EMBED_MODEL.replace(':', '_')}.json"

    def fact_vectors(self, facts: list[dict]) -> dict[str, list[float]] | None:
        path = self._embed_cache_path()
        def read_cache():
            try:
                return json.loads(path.read_text())
            except (OSError, ValueError):
                return {}
        key = lambda x: hashlib.sha256((x.get("situations", "") + "|" + x.get("context", "") + "|" + x.get("page", "") + "|" + x.get("text", "")).encode()).hexdigest()[:16]
        cache = read_cache()
        available = lambda: {x.get("id"): cache[key(x)] for x in facts if key(x) in cache} or None
        if all(key(x) in cache for x in facts) or os.environ.get("ONE_CHAT_WIKI_EMBED") == "0":
            return available()
        # One cache builder, no queue of waiting sessions. Other lookups use
        # available vectors/lexical fallback immediately and retry next time.
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(str(path) + ".lock", "a+") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return available()
            cache = read_cache()
            missing = [x for x in facts if key(x) not in cache]
            for i in range(0, len(missing), 64):
                batch = missing[i:i + 64]
                vecs = self._embed([((x.get("context") or x.get("page", "").replace("-", " ")) + ": " + x.get("text", "")
                                     + ("\nWhen it applies: " + x["situations"] if x.get("situations") else ""))[:2000] for x in batch], timeout=120)
                if vecs is None:
                    return available()
                for x, v in zip(batch, vecs):
                    cache[key(x)] = v
            if missing:
                # Unique atomic replacement: readers never observe truncated JSON.
                live = {key(x) for x in facts}
                cache = {k: v for k, v in cache.items() if k in live}
                fd, name = tempfile.mkstemp(prefix=path.name, suffix=".tmp", dir=path.parent)
                try:
                    with os.fdopen(fd, "w") as stream:
                        json.dump(cache, stream)
                    os.replace(name, path)
                finally:
                    if os.path.exists(name):
                        os.unlink(name)
            return available()

    # ---------------------------------------------------------------- situation keys
    # A lesson is written as the rule ("hands manual work back"); a live chat shows the behaviour in the
    # agent's words ("please run this and paste the output"). For each fact a cheap model writes a few
    # short "what the chat looks like" lines once; lookup searches them with the fact.
    @property
    def keys_file(self) -> Path:
        return self.root / "keys.json"

    @staticmethod
    def fact_key(x: dict) -> str:
        return hashlib.sha256((x.get("page", "") + "|" + x.get("text", "")).encode()).hexdigest()[:16]

    def situation_keys(self) -> dict[str, list[str]]:
        try:
            return json.loads(self.keys_file.read_text())
        except (OSError, ValueError):
            return {}

    def expand(self, batch: int = 25, workers: int = 4, limit: int | None = None) -> int:
        import concurrent.futures as cf
        import tempfile
        keys = self.situation_keys()
        todo = [x for x in self.all_facts() if self.fact_key(x) not in keys and len(x.get("text", "")) > 40]
        todo = todo[:limit] if limit else todo
        batches = [todo[i:i + batch] for i in range(0, len(todo), batch)]

        def run(b: list[dict]) -> dict[str, list[str]]:
            items = [{"k": self.fact_key(x), "lesson": ((x.get("context") or x["page"]) + ": " + x["text"])[:700]} for x in b]
            prompt = ("Each item below is a lesson an officer agent uses to correct AI coding agents. For EACH item write 3 "
                      "short lines (max 18 words each) describing what the live chat looks like at the moment the officer should "
                      "apply this lesson: what the agent is doing or saying WRONG (or is about to choose), in the agent's own "
                      "words where possible (quote typical phrases it would write), plus one line in plain Japanese if the "
                      "lesson involves Japanese work. Describe the agent's behaviour, never the fix or the rule. "
                      "Return ONLY a JSON object mapping each item's k to its list of lines.")
            prompt += "\nThe items:\n" + json.dumps(items, ensure_ascii=False)
            # a light model is enough: this only describes situations
            from .router import run_with_router
            reply = run_with_router(prompt, mode="fast", prefer=os.environ.get("ONE_CHAT_WIKI_EXPAND_MODEL"), cwd=Path(tempfile.gettempdir()),
                                    timeout=600, env_extra={"ONE_CHAT_LEAN": "1"}).get("output_text") or ""
            m = re.search(r"\{.*\}", reply, re.S)
            try:
                out = json.loads(m.group(0)) if m else {}
            except ValueError:
                out = {}
            ok = {x["k"] for x in items}
            return {k: [str(l)[:200] for l in v][:4] for k, v in out.items() if k in ok and isinstance(v, list)}

        done = 0
        with cf.ThreadPoolExecutor(max_workers=workers) as ex:
            for got in ex.map(run, batches):
                keys.update(got)
                done += len(got)
                self.keys_file.write_text(json.dumps(keys, ensure_ascii=False, indent=0))
        if done and not self.sandbox:
            self.commit(f"situation keys for {done} facts")
        return done

    def lookup(self, query: str, project: str | None = None, limit: int = 8) -> list[dict]:
        """Most relevant FACTS for a situation, by words and meaning together; this project first, then
        its parent(s), then 共通, then other projects (still shown: one project's lesson can apply to another)."""
        import math
        facts = self.all_facts()
        if not facts:
            return []
        skeys = self.situation_keys()
        for x in facts:
            k = skeys.get(self.fact_key(x))
            if k:
                x["situations"] = " ".join(k)
        proj = self.resolve_project(project)
        chain = self.project_chain(proj)
        docs = [_tokens(x.get("situations", "") + " " + x.get("context", "") + " " + x.get("text", "") + " " + x.get("page", "").replace("-", " ")) for x in facts]
        sets = [set(d) for d in docs]
        df: dict[str, int] = {}
        for d in sets:
            for t in d:
                df[t] = df.get(t, 0) + 1
        q = set(_tokens(query))  # no stopword list: "let me know", "want me to", "should I" ARE the signal here
        n = len(facts)
        avg = sum(len(d) for d in docs) / n
        lex = []
        for d, st in zip(docs, sets):  # BM25: long facts no longer win just by having more words
            tf = {}
            for t in d:
                if t in q:
                    tf[t] = tf.get(t, 0) + 1
            lex.append(sum(math.log(1 + n / df[t]) * tf[t] * 2.2 / (tf[t] + 1.2 * (0.25 + 0.75 * len(d) / avg)) for t in tf))
        # relative to the best hit, but never below a quarter of a full match: a lone weak match (one
        # shared common word) must not score 1.0, and long situation queries keep their word signal
        ideal = sum(math.log(1 + n / df.get(t, 1)) for t in q)  # every query word, found in the wiki or not
        top_lex = max(max(lex), FLOOR_SHARE * ideal) or 1.0
        sem = None
        vecs = self.fact_vectors(facts)
        qprefix = os.environ.get("ONE_CHAT_WIKI_QUERY_PREFIX", "")
        qv = self._embed([qprefix + query], timeout=10) if vecs else None
        if vecs and qv:
            qv = qv[0]
            sem = [sum(a * b for a, b in zip(qv, vecs[x.get("id")])) if x.get("id") in vecs else 0.0 for x in facts]
        names = {r["id"]: r["name"] for r in self.projects(sync_if_stale=False)}
        scored = []
        for i, x in enumerate(facts):
            rel = lex[i] / top_lex
            if sem is not None:
                rel = LEX_W * rel + (1 - LEX_W) * max(0.0, (sem[i] - SEM_FLOOR) / (1 - SEM_FLOOR))
            if rel <= 0.05:
                continue
            pj = x.get("project") or ""
            if pj and pj in chain:
                scope, boost = ("this project" if pj == chain[0] else "parent project"), (1.3 if pj == chain[0] else 1.2)
            elif not pj:
                scope, boost = "共通", 1.0
            else:
                scope, boost = f"other project: {names.get(pj, pj)}", 0.85
            scored.append((rel * boost, scope, x))
        scored.sort(key=lambda t: -t[0])
        top = scored[:limit]
        self.touch_usage(list(dict.fromkeys(x["page"] for _, _, x in top)))
        return [{"score": round(sc, 2), "scope": scope, "page": x["page"], "id": x.get("id"),
                 "text": x.get("text", "")} for sc, scope, x in top]

    def brief(self, project: str | None, limit: int = 25) -> str:
        """Everything known for a project + its parents, then the most-used 共通 rules."""
        proj = self.resolve_project(project)
        chain = self.project_chain(proj)
        names = {r["id"]: r["name"] for r in self.projects(sync_if_stale=False)}
        facts = self.all_facts()
        lines = [f"# Wiki brief — {proj['name'] if proj else '共通 only'}", self.purpose_block()[:300], ""]
        for pid in chain:
            mine = [x for x in facts if x.get("project") == pid]
            lines.append(f"## {names.get(pid, pid)} ({len(mine)} facts)")
            lines += [f"- [{x['page']}] {x.get('text', '')[:300]}" for x in mine[-limit:]] or ["- (nothing yet)"]
            lines.append("")
        use = self.usage()
        common = [x for x in facts if not x.get("project")]
        common.sort(key=lambda x: -use.get(x["page"], {}).get("hits", 0))
        lines.append(f"## 共通 (most used first; {len(common)} facts — use `lookup` for the rest)")
        lines += [f"- [{x['page']}] {x.get('text', '')[:220]}" for x in common[:limit]]
        if proj:
            self.touch_usage(list(dict.fromkeys(x["page"] for x in facts if x.get("project") in chain)))
        return "\n".join(lines)

    # usage: which pages get read, so unused ones can be found (kept out of git: wiki/.gitignore)
    def _usage_path(self) -> Path:
        return self.root / ".usage.json"

    def usage(self) -> dict:
        try:
            return json.loads(self._usage_path().read_text())
        except (OSError, ValueError):
            return {}

    def touch_usage(self, pages: list[str]) -> None:
        if not pages or not self.root.exists():
            return
        u = self.usage(); now = time.strftime("%Y-%m-%dT%H:%M:%S")
        for p in pages:
            row = u.setdefault(p, {"hits": 0})
            row["hits"] += 1; row["last_used"] = now
        self._usage_path().write_text(json.dumps(u, ensure_ascii=False))

    @property
    def purpose(self) -> str:
        return str(self.spec.get("purpose") or "").strip()

    def purpose_block(self) -> str:
        lines = [f"PURPOSE: {self.purpose or '(not declared: set wiki.purpose in agent.yaml)'}"]
        for key, label in (("belongs", "BELONGS"), ("does_not_belong", "DOES NOT BELONG")):
            items = self.spec.get(key) or []
            if items:
                lines.append(f"{label}:")
                lines += [f"- {x}" for x in items]
        return "\n".join(lines)

    def ensure(self) -> None:
        self.pages.mkdir(parents=True, exist_ok=True)
        self.facts.mkdir(parents=True, exist_ok=True)
        (self.root / "SCHEMA.md").write_text(
            "# Wiki schema\n\n" + self.purpose_block() + "\n\n"
            "One concept per page in pages/<page>.md: title, one-line summary, then dated facts.\n"
            "QUERY first (`expert.py wiki <slug> search`), INGEST after learning something reusable that fits\n"
            "the PURPOSE (`expert.py wiki <slug> add <page> \"fact (evidence)\"`). Facts are append-only and need\n"
            "evidence: URL, file path, recall.py search `entry:<id>` / `session:<id>`, or a date next to a quote.\n"
            "Prefer adding to an existing page over creating a new one. Off-purpose facts do not go here.\n")
        (self.root / "log.md").touch()
        gi = self.root / ".gitignore"
        if not gi.exists():
            gi.write_text(".usage.json\n")

    def page_files(self) -> list[Path]:
        return sorted(self.pages.glob("*.md"))

    @staticmethod
    def title(f: Path) -> str:
        for line in f.read_text(encoding="utf-8").splitlines():
            if line.startswith("# "):
                return line[2:].strip()
        return f.stem

    def reindex(self) -> None:
        lines = ["# Wiki index (read this first; `expert.py wiki <slug> search <words>`)", "", self.purpose_block(), ""]
        for f in self.page_files():
            body = f.read_text(encoding="utf-8").splitlines()
            summary = next((l for l in body[1:] if l.strip() and not l.startswith("#")), "")[:140]
            lines.append(f"- [[{f.stem}]] {self.title(f)}: {summary}")
        (self.root / "index.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

    def git(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(["git", "-C", str(self.agent_root), *args], capture_output=True, text=True)

    def commit(self, msg: str) -> str:
        if self.sandbox or not (self.agent_root / ".git").exists():
            return "no-git"
        self.git("add", "--", "wiki")
        r = self.git("-c", f"user.name={self.author}", "-c", f"user.email={self.author}@agents.local",
                     "commit", "-q", "-m", f"wiki({self.author}): {msg}", "--", "wiki")
        if r.returncode != 0:
            return "nothing-to-commit"
        return self.git("rev-parse", "--short", "HEAD").stdout.strip()

    # ---------------------------------------------------------------- operations
    def search(self, words: list[str]) -> list[str]:
        words = [w.lower() for w in words if w.strip()]
        hits = []
        for f in self.page_files():
            text = f.read_text(encoding="utf-8")
            score = sum(text.lower().count(w) for w in words)
            if score:
                line = next((l for l in text.splitlines() if any(w in l.lower() for w in words)), "")
                hits.append((score, f.stem, line.strip()[:120]))
        top = sorted(hits, reverse=True)[:10]
        self.touch_usage([stem for _, stem, _ in top[:3]])
        return [f"{stem:<36} {score:>3}  {line}" for score, stem, line in top]

    def similar_pages(self, page: str) -> list[str]:
        """Existing pages a new page name probably meant (same 'pNN-' style prefix, or most words shared)."""
        words = set(page.split("-"))
        out = []
        for f in self.page_files():
            other = f.stem
            if other == page:
                return []
            ow = set(other.split("-"))
            same_prefix = page.split("-")[0] == other.split("-")[0] and re.fullmatch(r"[a-z]?\d+", page.split("-")[0] or "")
            overlap = len(words & ow) / max(1, min(len(words), len(ow)))
            if same_prefix or overlap >= 0.6:
                out.append(other)
        return out

    def add(self, page: str, text: str, title: str | None = None, new: bool = False, project: str | None = None,
            supersedes: list[str] | None = None) -> str:
        if not self.purpose:
            raise ValueError("this agent's wiki has no declared purpose; add `wiki: {purpose: ...}` to its agent.yaml first")
        if not SLUG_RE.fullmatch(page):
            raise ValueError("page must be lowercase-kebab, 3..48 characters")
        if not EVIDENCE_RE.search(text):
            raise ValueError("a fact needs evidence: URL, file path, entry:<id>, session:<id>, or a date with the quote")
        if len(text) > MAX_FACT:
            raise ValueError(f"max {MAX_FACT} characters per fact; split it")
        near = [] if new or (self.pages / f"{page}.md").exists() else self.similar_pages(page)
        if near:
            raise ValueError(f"no page {page}, but similar page(s) exist: {', '.join(near)}. Add to one of those, "
                             f"or pass --new if this really is a new topic")
        lim = self.limits
        pfile0 = self.pages / f"{page}.md"
        if pfile0.exists() and pfile0.stat().st_size + len(text.encode()) > lim["page_kb"] * 1024:
            raise ValueError(f"page {page} is full ({pfile0.stat().st_size // 1024} KB, limit {lim['page_kb']} KB): "
                             f"compile it first (`expert.py wiki <slug> compact {page} --from FILE`, the wiki-maintainer does this daily)")
        if self.size_bytes() > lim["wiki_mb"] * 1024 * 1024:
            raise ValueError(f"wiki is over its {lim['wiki_mb']} MB limit; run the wiki-maintainer (compact/delete) first")
        if not pfile0.exists() and len(self.page_files()) >= lim["max_pages"]:
            raise ValueError(f"wiki already has {lim['max_pages']} pages; merge or delete pages before adding new ones")
        proj = self.resolve_project(project) if project else None
        if project and not proj and project.strip().lower() not in ("共通", "common", "kyoutsuu", "none"):
            raise ValueError(f"unknown project {project!r}; see `expert.py wiki <slug> projects` (or leave it off for 共通)")
        self.ensure()
        old_facts = []
        for prefix in supersedes or []:
            hit = [x for x in self.all_facts() if str(x.get("id", "")).startswith(prefix) and x.get("type") != "compiled"]
            if len(hit) != 1:
                raise ValueError(f"--supersedes {prefix}: {'no live fact' if not hit else 'ambiguous'} with that id")
            old_facts.append(hit[0])
        fid = hashlib.sha256(f"{page}|{text}".encode()).hexdigest()[:12]
        fpath = self.facts / f"{page}.jsonl"
        if fpath.exists() and any(json.loads(l).get("id") == fid for l in fpath.read_text().splitlines() if l.strip()):
            raise ValueError("duplicate fact (same id), not added")
        if fpath.exists():
            # Near-duplicate guard: a reworded copy of a fact already on this page is noise (nudge stored the
            # same correction again and again in one chat). Overlap = shared tokens / smaller fact.
            mine = set(_tokens(text))
            for line in fpath.read_text(encoding="utf-8").splitlines():
                try:
                    old = json.loads(line)
                except ValueError:
                    continue
                if old.get("id") in {x["id"] for x in old_facts}:
                    continue  # the fact this one supersedes: a correction naturally reads like it
                theirs = set(_tokens(old.get("text", "")))
                if (min(len(mine), len(theirs)) >= 12  # short stubs can't be judged by overlap
                        and len(mine & theirs) / min(len(mine), len(theirs)) >= NEAR_DUP):
                    raise ValueError(f"near-duplicate of fact {old.get('id')} on {page} (already recorded: "
                                     f"{old.get('text', '')[:120]}...). Add only what is new, as a shorter fact")
        now = time.strftime("%Y-%m-%dT%H:%M:%S")
        with fpath.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"id": fid, "page": page, "text": text, "evidence": EVIDENCE_RE.findall(text),
                                 "project": proj["id"] if proj else "", "created_at": now, "created_by": self.author,
                                 **({"supersedes": [x["id"] for x in old_facts]} if old_facts else {})},
                                ensure_ascii=False) + "\n")
        for x in old_facts:  # strike the old lesson on its page too, so `search`/`show` don't serve it either
            op = self.pages / f"{x['page']}.md"
            if op.exists():
                body = op.read_text(encoding="utf-8")
                op.write_text(body.replace(x["text"], f"~~{x['text']}~~ (superseded by {page}#{fid})", 1), encoding="utf-8")
        pfile = self.pages / f"{page}.md"
        stamp = time.strftime("%Y-%m-%d %H:%M")
        if not pfile.exists():
            pfile.write_text(f"# {title or page.replace('-', ' ').capitalize()}\n\n{text}\n\n## Facts\n", encoding="utf-8")
        with pfile.open("a", encoding="utf-8") as fh:
            fh.write(f"- ({stamp} {self.author})" + (f" [{proj['name']}]" if proj else " [共通]") + f" {text}\n")
        with (self.root / "log.md").open("a", encoding="utf-8") as fh:
            fh.write(f"- {stamp} | {self.author} | {page}: {text[:100]}\n")
        self.reindex()
        sha = self.commit(f"add {fid} to {page}" + (f" (supersedes {', '.join(x['id'] for x in old_facts)})" if old_facts else ""))
        return f"{fid} ({sha})"

    def retired_ids(self) -> set:
        """Ids of facts a newer fact has superseded (`add --supersedes`). A wrong lesson must stop being
        found the moment it is corrected, not keep ranking first."""
        files = sorted(self.facts.glob("*.jsonl")) if self.facts.exists() else []
        key = tuple((f.name, f.stat().st_mtime_ns) for f in files)
        if getattr(self, "_retired_cache", (None,))[0] == key:
            return self._retired_cache[1]
        out: set = set()
        for f in files:
            for line in f.read_text(encoding="utf-8").splitlines():
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if rec.get("type") != "compiled":
                    out.update(rec.get("supersedes") or [])
        self._retired_cache = (key, out)
        return out

    def facts_of(self, page: str, include_retired: bool = False) -> tuple[list[dict], int]:
        retired = set() if include_retired else self.retired_ids()
        good, bad = [], 0
        fp = self.facts / f"{page}.jsonl"
        if fp.exists():
            for line in fp.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    bad += 1
                    continue
                if rec.get("id") not in retired:
                    good.append(rec)
        return good, bad

    def stats(self) -> dict:
        lim, use = self.limits, self.usage()
        pages = []
        for f in self.page_files():
            facts, bad = self.facts_of(f.stem)
            created = min((x.get("created_at", "") for x in facts), default="")
            pages.append({"page": f.stem, "kb": round(f.stat().st_size / 1024, 1), "facts": len(facts), "bad_fact_lines": bad,
                          "created": created[:10], "hits": use.get(f.stem, {}).get("hits", 0),
                          "last_used": use.get(f.stem, {}).get("last_used", "")[:10],
                          "over_soft_limit": f.stat().st_size > lim["page_kb"] * 1024 * 0.7})
        repo = self.repo_bytes()
        return {"root": str(self.root), "purpose": self.purpose, "kb": round(self.size_bytes() / 1024, 1),
                "limits": lim, "pages": pages,
                "repo_git_kb": round(repo / 1024) if repo is not None else None,
                "repo_over_limit": repo is not None and repo > lim["repo_mb"] * 1024 * 1024}

    def doctor(self, fix: bool = False) -> list[str]:
        """Find (and with fix=True repair) anything that isn't supposed to happen in a wiki."""
        found = []
        if not self.purpose:
            found.append("no declared purpose (agent.yaml wiki.purpose)")
        pages = {f.stem for f in self.page_files()}
        fact_files = {f.stem for f in self.facts.glob("*.jsonl")} if self.facts.exists() else set()
        for stem in sorted(fact_files - pages):
            found.append(f"orphan facts (no page): {stem}")
            if fix:
                facts, _ = self.facts_of(stem)
                body = "\n".join(f"- ({x.get('created_at', '')[:16]} {x.get('created_by', '?')}) {x.get('text', '')}" for x in facts)
                (self.pages / f"{stem}.md").write_text(f"# {stem.replace('-', ' ').capitalize()}\n\n(rebuilt from facts by doctor)\n\n## Facts\n{body}\n")
        for stem in sorted(pages):
            text = (self.pages / f"{stem}.md").read_text(encoding="utf-8")
            facts, bad = self.facts_of(stem)
            if stem not in fact_files:
                found.append(f"page without facts file (edited outside the CLI): {stem}")
            if bad:
                found.append(f"{bad} corrupt fact line(s): {stem}")
                if fix:
                    (self.facts / f"{stem}.jsonl").write_text("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in facts))
            if not text.startswith("# "):
                found.append(f"page has no title line: {stem}")
                if fix:
                    (self.pages / f"{stem}.md").write_text(f"# {stem.replace('-', ' ').capitalize()}\n\n" + text)
            for link in re.findall(r"\[\[([\w-]+)\]\]", text):
                if link not in pages:
                    found.append(f"broken link {stem} -> {link}")
            if (self.pages / f"{stem}.md").stat().st_size > self.limits["page_kb"] * 1024:
                found.append(f"page over size limit: {stem} (compact it)")
        stray = [f for f in self.root.iterdir() if f.name not in {"pages", "facts", "index.md", "log.md", "SCHEMA.md", ".gitignore", ".usage.json", "projects.json", "keys.json"}] \
            if self.root.exists() else []
        for f in stray:
            found.append(f"stray file in wiki root: {f.name}")
        log = self.root / "log.md"
        if log.exists():
            lines = log.read_text(encoding="utf-8").splitlines()
            if len(lines) > self.limits["log_lines"]:
                found.append(f"log.md has {len(lines)} lines (keeps {self.limits['log_lines']}; older ones stay in git)")
                if fix:
                    log.write_text("\n".join(lines[-self.limits["log_lines"]:]) + "\n")
        if fix:
            self.ensure(); self.reindex()
            self.commit("doctor --fix")
            if (self.agent_root / ".git").exists():
                self.git("gc", "--auto", "--quiet")
        return found

    def compact(self, page: str, compiled: str, why: str) -> str:
        """Replace a page with a compiled version (written by the maintainer). Old facts are superseded
        by one compiled record; the full history stays in git, so it is reversible."""
        pfile = self.pages / f"{page}.md"
        if not pfile.exists():
            raise ValueError(f"no page {page}")
        compiled = compiled.strip() + "\n"
        if not compiled.startswith("# "):
            raise ValueError("compiled page must start with a '# Title' line")
        if not EVIDENCE_RE.search(compiled):
            raise ValueError("compiled page must keep evidence (dates / session: / entry: / paths / URLs)")
        if len(compiled.encode()) > self.limits["page_kb"] * 1024 * 0.6:
            raise ValueError(f"compiled page is still too big ({len(compiled.encode()) // 1024} KB); aim under "
                             f"{int(self.limits['page_kb'] * 0.6)} KB")
        old, _ = self.facts_of(page)
        before = pfile.stat().st_size
        pfile.write_text(compiled, encoding="utf-8")
        rec = {"id": hashlib.sha256(f"{page}|compiled|{compiled}".encode()).hexdigest()[:12], "page": page, "type": "compiled",
               "text": compiled, "evidence": sorted(set(EVIDENCE_RE.findall(compiled))),
               "supersedes": [x.get("id") for x in old], "why": why,
               # keep the project tag when every superseded fact shared one (else the page becomes 共通)
               "project": (lambda ps: ps.pop() if len(ps) == 1 else "")({x.get("project") or "" for x in old}),
               "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"), "created_by": self.author}
        (self.facts / f"{page}.jsonl").write_text(json.dumps(rec, ensure_ascii=False) + "\n", encoding="utf-8")
        with (self.root / "log.md").open("a", encoding="utf-8") as fh:
            fh.write(f"- {time.strftime('%Y-%m-%d %H:%M')} | {self.author} | {page}: compacted {len(old)} facts, "
                     f"{before // 1024}->{len(compiled.encode()) // 1024} KB ({why[:80]})\n")
        self.reindex()
        return self.commit(f"compact {page} ({len(old)} facts -> compiled): {why[:60]}")

    def delete(self, page: str, why: str) -> str:
        if not why.strip():
            raise ValueError("say why (--why)")
        for f in (self.pages / f"{page}.md", self.facts / f"{page}.jsonl"):
            if f.exists():
                f.unlink()
        with (self.root / "log.md").open("a", encoding="utf-8") as fh:
            fh.write(f"- {time.strftime('%Y-%m-%d %H:%M')} | {self.author} | {page}: deleted ({why[:100]})\n")
        self.reindex()
        return self.commit(f"delete {page}: {why[:60]}")

    def tag(self, fact_id: str, project: str | None) -> str:
        proj = self.resolve_project(project)
        if project and not proj and project.strip().lower() not in ("共通", "common", "none"):
            raise ValueError(f"unknown project {project!r}")
        for f in self.facts.glob("*.jsonl"):
            facts, bad = self.facts_of(f.stem)
            hit = [x for x in facts if str(x.get("id", "")).startswith(fact_id)]
            if hit:
                for x in hit:
                    x["project"] = proj["id"] if proj else ""
                f.write_text("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in facts), encoding="utf-8")
                return self.commit(f"tag {fact_id} -> {proj['name'] if proj else '共通'}")
        raise ValueError(f"no fact {fact_id}")

    def lint(self) -> list[str]:
        out = []
        for f in self.page_files():
            for link in re.findall(r"\[\[([\w-]+)\]\]", f.read_text(encoding="utf-8")):
                if not (self.pages / f"{link}.md").exists():
                    out.append(f"broken link {f.stem} -> {link}")
            if not (self.facts / f"{f.stem}.jsonl").exists():
                out.append(f"no facts file (edited outside the CLI?): {f.stem}")
        return out


# ---------------------------------------------------------------- CLI

def register_parser(sub: Any) -> None:
    w = sub.add_parser("wiki", help="A persona's own wiki (people/<slug>/wiki): search, show, add facts with evidence")
    w.add_argument("slug")
    ws = w.add_subparsers(dest="wiki_command", required=True)
    s = ws.add_parser("search"); s.add_argument("words", nargs="+")
    sh = ws.add_parser("show"); sh.add_argument("page")
    a = ws.add_parser("add"); a.add_argument("page"); a.add_argument("text"); a.add_argument("--title")
    a.add_argument("--new", action="store_true", help="create a new page even if a similar one exists")
    a.add_argument("--project", help="project name/id this fact belongs to (omit = 共通)")
    a.add_argument("--supersedes", nargs="+", metavar="FACT_ID",
                   help="fact id(s) this one corrects; they stop showing in lookup/brief/corrections (history stays in git)")
    ex = ws.add_parser("expand", help="write 'what the chat looks like' keys for facts that lack them (cheap model)")
    ex.add_argument("--limit", type=int)
    lk = ws.add_parser("lookup", help="fastest path: the most relevant facts for a situation")
    lk.add_argument("query"); lk.add_argument("--project"); lk.add_argument("-n", type=int, default=5); lk.add_argument("--json", action="store_true")
    br = ws.add_parser("brief", help="everything for a project + its parents, then top 共通 rules")
    br.add_argument("--project"); br.add_argument("-n", type=int, default=25)
    tg = ws.add_parser("tag", help="set the project of an existing fact (omit --project = 共通)")
    tg.add_argument("fact_id"); tg.add_argument("--project")
    pj = ws.add_parser("projects", help="the project list (from the command in wiki.projects_cmd or settings.json projects_cmd)")
    pj.add_argument("--sync", action="store_true")
    ws.add_parser("index"); ws.add_parser("lint"); ws.add_parser("purpose")
    lg = ws.add_parser("log"); lg.add_argument("n", nargs="?", default="30")
    rv = ws.add_parser("revert"); rv.add_argument("sha")
    st = ws.add_parser("stats"); st.add_argument("--json", action="store_true")
    dr = ws.add_parser("doctor"); dr.add_argument("--fix", action="store_true")
    cp = ws.add_parser("compact"); cp.add_argument("page"); cp.add_argument("--from", dest="from_file", required=True)
    cp.add_argument("--why", default="compiled by wiki-maintainer")
    de = ws.add_parser("delete"); de.add_argument("page"); de.add_argument("--why", required=True)
    ws.add_parser("gc", help="git gc --prune=now on the agent's repo (no history rewrite); size before/after")
    sub.add_parser("wikis", help="Every agent that keeps a wiki: purpose set?, size, pages, doctor findings")


def _is_wiki_dir(p: Path) -> bool:
    return any((p / n).exists() for n in ("pages", "facts", "index.md", "log.md", "SCHEMA.md"))


def sandbox_root(slug: str, override: str | None = None) -> Path | None:
    """Where ONE_CHAT_WIKI_DIR puts this agent's wiki: <dir>/<slug>/ in a folder of copies,
    else <dir> itself (one copy). None when no sandbox is set."""
    override = os.environ.get("ONE_CHAT_WIKI_DIR") if override is None else override
    if not override:
        return None
    p = Path(override)
    return p / slug if (p / slug).is_dir() else p


def list_wikis(agent_dirs: list[tuple[str, Path]], load_manifest: Callable[[str], dict]) -> int:
    override = os.environ.get("ONE_CHAT_WIKI_DIR")
    multi = bool(override) and not _is_wiki_dir(Path(override))  # a folder of per-slug copies
    if override:
        print(f"[sandbox ONE_CHAT_WIKI_DIR={override}]")
    for slug, root in agent_dirs:
        # a folder of copies: the slugs it holds; one copy (or no sandbox): agents that really keep a wiki
        if not ((Path(override) / slug).is_dir() if multi else (root / "wiki").exists()):
            continue
        sb = sandbox_root(slug, override)
        m = load_manifest(slug) or {}
        w = Wiki(root, "wikis", sb, spec=m.get("wiki") if isinstance(m.get("wiki"), dict) else {})
        found = w.doctor(fix=False)
        st = w.stats()
        repo = f"repo {st['repo_git_kb']} KB" + (" OVER LIMIT" if st["repo_over_limit"] else "") if st["repo_git_kb"] is not None else "repo -"
        print(f"{slug:<28} {st['kb']:>7} KB  {len(st['pages']):>3} pages  {repo}  purpose {'yes' if w.purpose else 'NO'}  "
              f"doctor: {len(found)} finding(s)" + (f" ({found[0]})" if found else ""))
    return 0


def run_command(args: Any, *, agent_dir: Callable[[str], Path], load_manifest: Callable[[str], dict] | None = None) -> int:
    root = agent_dir(args.slug)
    if not root.exists():
        raise SystemExit(f"expert.py wiki: unknown agent {args.slug}")
    # ONE_CHAT_WIKI_DIR points the wiki at a copy (regression tests), so test runs can't teach the
    # real wiki fake lessons.
    manifest = load_manifest(args.slug) if load_manifest else {}
    spec = manifest.get("wiki") if isinstance(manifest.get("wiki"), dict) else {}
    wiki = Wiki(root, os.environ.get("AGENT") or args.slug, sandbox_root(args.slug), spec)
    cmd = args.wiki_command
    if cmd == "purpose":
        print(wiki.purpose_block())
    elif cmd == "expand":
        print(f"wiki {args.slug}: situation keys written for {wiki.expand(limit=args.limit)} fact(s)")
    elif cmd == "lookup":
        rows = wiki.lookup(args.query, args.project, args.n)
        if args.json:
            print(json.dumps(rows, ensure_ascii=False, indent=1))
        else:
            proj = wiki.resolve_project(args.project)
            print(f"lookup {args.query!r}" + (f" in {proj['name']}" if proj else "") + f": {len(rows)} hit(s)")
            for r in rows:  # short: the full fact is one `expert.py ref` away
                t = r["text"]
                print(f"- [{r['page']}#{r['id']}] ({r['scope']}) {t[:300]}" + ("…" if len(t) > 300 else ""))
            if rows:
                print(f"full text: expert.py ref wiki:{args.slug}/<page>#<id>")
    elif cmd == "tag":
        try:
            print(f"wiki {args.slug}: tagged {args.fact_id} ({wiki.tag(args.fact_id, args.project)})")
        except ValueError as exc:
            raise SystemExit(f"REFUSED: {exc}")
    elif cmd == "brief":
        print(wiki.brief(args.project, args.n))
    elif cmd == "projects":
        rows = wiki.sync_projects() if args.sync else wiki.projects()
        for r in rows:
            print(f"{r['id']}  {r['name']}  [{r['status']}]" + (f"  parent {r['parent']}" if r.get("parent") else ""))
        print(f"{len(rows)} project(s)" + (" (synced)" if args.sync else ""))
    elif cmd == "search":
        print("\n".join(wiki.search(args.words)) or "no matches")
    elif cmd == "show":
        f = wiki.pages / f"{args.page}.md"
        if not f.exists():
            raise SystemExit(f"no page {args.page}; try: expert.py wiki {args.slug} search <words>")
        wiki.touch_usage([args.page])
        print(f.read_text(encoding="utf-8"))
    elif cmd == "add":
        try:
            print(f"wiki {args.slug}: {args.page} fact {wiki.add(args.page, args.text, args.title, new=args.new, project=args.project, supersedes=args.supersedes)}")
        except ValueError as exc:
            raise SystemExit(f"REFUSED: {exc}")
    elif cmd == "index":
        wiki.ensure(); wiki.reindex()
        print((wiki.root / "index.md").read_text(encoding="utf-8"))
    elif cmd == "lint":
        print("\n".join(wiki.lint()) or "ok")
    elif cmd == "log":
        print(wiki.git("log", "--format=%h %ad %an %s", "--date=format:%m-%d %H:%M", "-n", args.n, "--", "wiki").stdout or "no history")
    elif cmd == "stats":
        st = wiki.stats()
        if args.json:
            print(json.dumps(st, ensure_ascii=False, indent=1))
        else:
            print(f"{args.slug}: {st['kb']} KB wiki, {len(st['pages'])} pages, git repo {st['repo_git_kb']} KB"
                  + (f" OVER repo_mb {st['limits']['repo_mb']} (run `expert.py wiki {args.slug} gc`)" if st["repo_over_limit"] else "")
                  + f", limits {st['limits']}")
            for p in sorted(st["pages"], key=lambda x: -x["kb"]):
                print(f"  {p['page']:<46} {p['kb']:>6} KB {p['facts']:>3} facts  hits {p['hits']:>3}  last used {p['last_used'] or '-':<10}"
                      + ("  NEAR LIMIT" if p["over_soft_limit"] else ""))
    elif cmd == "doctor":
        found = wiki.doctor(fix=args.fix)
        print("\n".join(("fixed/seen: " if args.fix else "") + f for f in found) or "healthy")
    elif cmd in ("compact", "delete"):
        try:
            sha = wiki.compact(args.page, Path(args.from_file).read_text(encoding="utf-8"), args.why) if cmd == "compact" \
                else wiki.delete(args.page, args.why)
        except (ValueError, OSError) as exc:
            raise SystemExit(f"REFUSED: {exc}")
        print(f"wiki {args.slug}: {cmd} {args.page} ({sha})")
    elif cmd == "gc":
        try:
            r = wiki.gc()
        except RuntimeError as exc:
            raise SystemExit(f"FAILED: {exc}")
        print(f"wiki {args.slug}: gc {r['status']}: repo {r['before_kb']} KB -> {r['after_kb']} KB"
              + (f" (limit {wiki.limits['repo_mb']} MB)" if r["after_kb"] is not None else ""))
    elif cmd == "revert":
        r = wiki.git("revert", "--no-edit", args.sha)
        print(r.stdout or r.stderr)
        wiki.reindex(); wiki.commit(f"reindex after revert {args.sha}")
    return 0
