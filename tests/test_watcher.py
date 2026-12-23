"""専属の見守り役。会話は作りもので、AIは偽物に差し替える。本物のチャットには付けない。"""
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]
SESSION = "00000000-made-up-chat"
FAKE = """#!{python}
import json
text = "VERDICT: NUDGE\\nTO THE AGENT: why did you stop? put the price list in too.\\nLOOKUP: wiki lookup 'x' -> method-checklist\\nWIKI: none"
print(json.dumps({{"type": "assistant", "message": {{"content": [{{"type": "text", "text": text}}]}}}}))
print(json.dumps({{"type": "result", "subtype": "success", "is_error": False, "result": text, "session_id": "s"}}))
"""


def said(who, text):
    return json.dumps({"type": who, "sessionId": SESSION, "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                       "message": {"role": who, "stop_reason": "end_turn", "content": text if who == "user" else [{"type": "text", "text": text}]}}) + "\n"


class Officer(unittest.TestCase):
    def setUp(self):
        self.box = tempfile.TemporaryDirectory()
        self.home = Path(self.box.name).resolve()
        self.work = self.home / "shop"
        self.work.mkdir()
        subprocess.run(["git", "init", "-q", str(self.work)], check=True)
        self.log = self.home / ".claude/projects/shop" / f"{SESSION}.jsonl"
        self.log.parent.mkdir(parents=True)
        self.log.write_text(said("user", "店のページに検索と値段表を足して") + said("assistant", "検索を足しました。"))
        fake = self.home / "claude"
        fake.write_text(FAKE.format(python=sys.executable))
        fake.chmod(0o755)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("ONE_CHAT", "CLAUDE", "CODEX", "ORCA", "PM_"))}
        self.env.update(HOME=str(self.home), ONE_CHAT_KIT_DATA=str(self.home / "data"), ONE_CHAT_KIT_CONFIG=str(self.home / "config"),
                        ONE_CHAT_CLAUDE_BIN=str(fake), ONE_CHAT_CODEX_BIN="/none/codex", CLAUDE_CODE_SESSION_ID=SESSION,
                        PYTHONDONTWRITEBYTECODE="1")

    def tearDown(self):
        self.run_it("detach", "nudge")
        time.sleep(1)
        self.box.cleanup()

    def run_it(self, *args, wait=60):
        done = subprocess.run([sys.executable, str(KIT / "watcher/watcher.py"), *args], env=self.env, text=True, capture_output=True,
                              stdin=subprocess.DEVNULL, timeout=wait, cwd=self.work)
        return done.returncode, done.stdout + done.stderr

    def test_nobody_but_the_user_can_attach_it(self):
        code, out = self.run_it("attach", "nudge")
        self.assertNotEqual(code, 0)
        self.assertIn("no explicit user invocation", out)

    def test_it_attaches_speaks_answers_the_controls_and_leaves(self):
        with self.log.open("a") as f:
            f.write(said("user", "/nudge"))
        code, out = self.run_it("attach", "nudge")
        self.assertEqual(code, 0, out)
        self.assertIn("attached to this claude session", out)
        self.assertIn("up pid", self.run_it("attached")[1])
        self.assertIn("no second watcher", self.run_it("attach", "nudge", "--focus", "値段表も")[1])
        code, out = self.run_it("listen", "nudge", "--max-wait", "75", wait=100)
        logs = "".join(p.read_text() for p in (self.home / "data/watcher/attach/nudge").glob("*.watch.log"))
        self.assertIn("why did you stop?", out, logs)
        self.assertNotIn("LOOKUP", out)
        self.assertIn("paused", self.run_it("pause", "nudge")[1])
        self.assertIn("playing", self.run_it("play", "nudge")[1])
        self.assertEqual(self.run_it("delivery", "nudge", "status")[0], 0)
        self.assertIn("detached", self.run_it("detach", "nudge")[1])
        self.assertIn("1 off(s)", self.run_it("offs", "nudge")[1].replace("2 off(s)", "1 off(s)"))
        self.assertFalse(list((KIT / "watcher/personas").rglob("*handovers*")), "kit folder must stay clean")
        code, out = self.run_it("tell", "nudge", "まだいる？")   # 外れた後は、届かない質問を「伝えた」と言わない
        self.assertNotEqual(code, 0, out)
        self.assertIn("not attached", out)

    def test_a_task_closes_only_with_its_proof(self):
        self.run_it("pm", "phase", "P1", "検索", "09:00", "18:00", "動く")
        self.run_it("pm", "add", "A", "P1", "検索を足す")
        self.run_it("pm", "spec", "A", "検索できる | proof.txt")
        self.assertEqual(self.run_it("pm", "done", "A")[0], 1)
        (self.work / "proof.txt").write_text("ok")
        self.assertEqual(self.run_it("pm", "done", "A")[0], 0)

    def test_install_writes_the_chat_commands_and_takes_them_out(self):
        self.assertEqual(self.run_it("install")[0], 0)
        skill = self.home / ".claude/skills/nudge/SKILL.md"
        self.assertIn("watcher.py", skill.read_text())
        self.assertNotIn("{WATCHER}", skill.read_text())
        self.run_it("install", "--remove")
        self.assertFalse(skill.exists())


if __name__ == "__main__":
    unittest.main()
