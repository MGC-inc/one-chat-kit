"""skills/reddit-search, offline: a preload script stands in for Chrome and shows made-up pages; time runs 500x faster."""
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "skills/reddit-search/reddit.mjs"

FAKE = r"""
const real = setTimeout; let now = Date.now(); const realNow = Date.now.bind(Date), t0 = realNow();
Date.now = () => now + (realNow() - t0) * 500;
globalThis.setTimeout = (f, ms, ...a) => real(f, ms / 500, ...a);
const wall = process.env.WALL === '1';
const node = (attrs = {}, text = '', slots = {}) => ({ innerText: text, getAttribute: k => attrs[k] ?? null, querySelector: s => slots[s] ?? null });
const link = (id, title) => ({ ...node({}, title), href: `https://www.reddit.com/r/sample/comments/${id}/x/?ref=1` });
let url = 'about:blank';
globalThis.location = { get href() { return url; } };
globalThis.document = {
  get title() { return 'sample'; },
  get body() { return { innerText: wall ? 'Prove your humanity' : 'made-up page' }; },
  querySelectorAll(s) {
    if (s.startsWith('a[')) return url.includes('/search/') && !url.includes('q=nothing') ? [link('a1', 'A made-up first post'), link('a2', 'A made-up second post'), link('a3', 'A made-up third post')] : [];
    return [node({ score: '7' }, '', { '[slot="comment"]': node({}, 'made-up\n comment') })];
  },
  querySelector() {
    if (!url.includes('/comments/')) return null;
    return node({ 'subreddit-prefixed-name': 'r/sample', score: '12', 'comment-count': '1', 'created-timestamp': '2030-01-02T03:04:05Z' }, '',
      { '[slot="text-body"]': node({}, 'word '.repeat(600) + 'THE-END') });
  },
};
globalThis.fetch = async () => ({ json: async () => ({ id: 't', webSocketDebuggerUrl: 'ws://fake' }) });
let navigated = 0;
globalThis.WebSocket = class {
  constructor() { real(() => this.onopen(), 0); }
  send(raw) {
    const { id, method, params } = JSON.parse(raw);
    real(async () => {
      let result = {};
      if (method === 'Page.navigate') { url = params.url; process.stderr.write(`NAV ${Math.round(Date.now())} ${url}\n`); }
      if (method === 'Runtime.evaluate') result = { result: { value: await eval(params.expression) } };
      this.onmessage({ data: JSON.stringify({ id, result }) });
    }, 0);
  }
  close() {}
};
"""


@unittest.skipUnless(shutil.which("node"), "needs Node")
class RedditSearch(unittest.TestCase):
    def run_it(self, *words, **env):
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "fake.mjs").write_text(FAKE)
            done = subprocess.run(["node", "--import", (Path(folder) / "fake.mjs").as_uri(), str(SCRIPT), *words], cwd=folder, capture_output=True,
                                  text=True, timeout=60, env={**os.environ, "PORT": "1", "SUB": "", "OUT": "", "BODY_CHARS": "", "GAP_MS": "", **env})
            saved = Path(folder) / "new/out.txt"
            done.saved = saved.read_text() if saved.exists() else None
            done.pages = [(int(a), b) for tag, a, b in (line.split(" ", 2) for line in done.stderr.splitlines() if line.startswith("NAV "))]
            return done

    def test_reads_posts_and_saves_them(self):
        done = self.run_it("made up words", PER_SEARCH="2", OUT="new/out.txt")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.saved, done.stdout)
        for part in ["##### SEARCH: made up words", "3 posts found", "https://www.reddit.com/r/sample/comments/a1/x/\n",
                     "r/sample | score 12 | comments 1 | 2030-01-02", "[7] made-up comment", "##### DONE: searches 1/1 | posts read 2 | not read 0"]:
            self.assertIn(part, done.stdout)
        self.assertNotIn("comments/a3", done.stdout)

    def test_post_text_length(self):
        short, long = self.run_it("x", PER_SEARCH="1"), self.run_it("x", PER_SEARCH="1", BODY_CHARS="9000")
        self.assertIn("…(切れています)", short.stdout)
        self.assertNotIn("THE-END", short.stdout)
        self.assertGreater(len(short.stdout), 1500)
        self.assertIn("THE-END", long.stdout)

    def test_keeps_a_human_pace(self):
        done = self.run_it("x", PER_SEARCH="2", GAP_MS="1")
        times = [at for at, _ in done.pages]
        self.assertEqual(len(times), 3)
        self.assertTrue(all(b - a >= 8900 for a, b in zip(times, times[1:])), times)

    def test_stops_at_the_human_check(self):
        done = self.run_it("first", "second", WALL="1", OUT="new/out.txt")
        self.assertEqual(done.returncode, 1)
        self.assertIn("STOPPED:", done.saved)
        self.assertIn("searches 0/2", done.saved)
        self.assertEqual(len(done.pages), 1)

    def test_no_results_says_what_the_page_showed(self):
        done = self.run_it("nothing")
        self.assertIn("not ready: ", done.stdout)
        self.assertIn("made-up page", done.stdout)

    def test_refuses_bad_input(self):
        self.assertEqual(self.run_it().returncode, 2)
        self.assertEqual(self.run_it("x", SUB="a/b").returncode, 2)


if __name__ == "__main__":
    unittest.main()
