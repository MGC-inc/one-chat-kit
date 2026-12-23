"""experts の中身。担当も会話も、作りもの。AIは偽物に差し替える。"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]
FAKE = """#!{python}
import json, sys
print(json.dumps({{"type": "assistant", "message": {{"content": [{{"type": "text", "text": "FAKE ANSWER"}}]}}}}))
print(json.dumps({{"type": "result", "subtype": "success", "is_error": False, "result": "FAKE ANSWER", "session_id": "s"}}))
open({log!r}, "a").write(json.dumps(sys.argv[1:]) + "\\n")
"""


class Experts(unittest.TestCase):
    def setUp(self):
        self.box = tempfile.TemporaryDirectory()
        self.home = Path(self.box.name)
        (self.home / "config").mkdir()
        fake = self.home / "claude"
        fake.write_text(FAKE.format(python=sys.executable, log=str(self.home / "calls")))
        fake.chmod(0o755)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("ONE_CHAT", "CLAUDE", "CODEX"))}
        self.env.update(HOME=str(self.home), ONE_CHAT_KIT_DATA=str(self.home / "data"), ONE_CHAT_KIT_CONFIG=str(self.home / "config"),
                        ONE_CHAT_KIT_PEOPLE=str(self.home / "people"), ONE_CHAT_CLAUDE_BIN=str(fake), ONE_CHAT_CODEX_BIN="/none/codex",
                        PYTHONDONTWRITEBYTECODE="1")

    def tearDown(self):
        self.box.cleanup()

    def run_it(self, *args, ok=True, **env):
        done = subprocess.run([sys.executable, str(KIT / "experts/expert.py"), *args], env={**self.env, **env}, text=True,
                              capture_output=True, stdin=subprocess.DEVNULL, timeout=60, cwd=self.home)
        if ok:
            self.assertEqual(done.returncode, 0, done.stderr + done.stdout)
        return done.stdout + done.stderr

    def make(self, slug="bread", **env):
        self.run_it("new", "パンの見積もりを作る担当", "--slug", slug, **env)
        return self.home / "people" / slug

    def test_a_folder_expert_runs_on_the_readers_login(self):
        folder = self.make()
        self.assertTrue((folder / "AGENT.md").exists() and (folder / ".git").exists())
        self.assertIn("bread", self.run_it("list"))
        self.assertIn("FAKE ANSWER", self.run_it("run", "bread", "あんぱん10個"))

    def test_a_command_says_why_the_ai_did_not_answer(self):
        self.make()
        for args in (("new", "パンを焼く担当", "--slug", "oven", "--auto"), ("edit", "bread", "短く", "--self"),
                     ("shorten", "bread", "--max", "200", "--self"), ("research", "bread", "消費税")):
            out = self.run_it(*args, ok=False, ONE_CHAT_CLAUDE_BIN="/none/claude")
            self.assertIn("AIが答えませんでした", out, args)
            self.assertNotIn("文字数:", out)

    def test_the_build_brief_names_a_validator_that_runs(self):
        out = self.run_it("new", "パンを焼く担当", "--slug", "oven")
        self.assertIn(f"python3 {KIT / 'experts/expert.py'} validate oven", out)

    def test_two_japanese_customers_get_two_children(self):
        self.make()
        for name in ("丘の上こども園", "駅前カフェ"):
            self.run_it("child", "bread", name, ok=False)
        self.assertEqual(len(list((self.home / "people/bread").glob("agent-*/agent.yaml"))), 2)

    def test_write_never_lifts_every_limit_unless_asked(self):
        self.make()
        self.run_it("run", "bread", "直して", "--write")
        self.assertNotIn("bypassPermissions", (self.home / "calls").read_text())
        (self.home / "config/settings.json").write_text('{"full_access": true}')
        self.run_it("run", "bread", "もう一度直して", "--write")
        self.assertIn("bypassPermissions", (self.home / "calls").read_text())

    def test_a_child_inherits_and_plain_yaml_reader_is_enough(self):
        self.make(ONE_CHAT_NO_PYYAML="1")
        self.run_it("child", "bread", "Bakery A", ok=False, ONE_CHAT_NO_PYYAML="1")   # 下書きなので、書き足す所を知らせて終わる
        self.assertIn("bread/bakery-a", self.run_it("list", ONE_CHAT_NO_PYYAML="1"))

    def test_the_wiki_keeps_a_fact_with_its_source(self):
        folder = self.make()
        with (folder / "agent.yaml").open("a") as f:
            f.write("\nwiki:\n  purpose: how bread is priced\n")
        self.run_it("wiki", "bread", "add", "rates", "Agent quotes a price -> round up to 100 yen (2026-01-05, session:abcdef12)")
        self.assertIn("100 yen", self.run_it("wiki", "bread", "lookup", "quotes price round"))


if __name__ == "__main__":
    unittest.main()
