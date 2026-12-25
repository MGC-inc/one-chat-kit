"""agent-call の中身。AIは偽物に差し替える。本物のAIにも、外にも、つながない。"""
import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]
CLAUDE = """#!{python}
import json, os, sys
said = sys.argv[sys.argv.index("--") + 1] if "--" in sys.argv else sys.stdin.read()
open({log!r}, "a").write(json.dumps({{"who": "claude", "args": sys.argv[1:], "said": said, "key": os.environ.get("ANTHROPIC_API_KEY")}}) + "\\n")
if os.path.exists({full!r}):
    sys.stderr.write("You have hit your usage limit"); sys.exit(1)
answer = "CLAUDE " + said.splitlines()[-1]
print(json.dumps({{"type": "assistant", "message": {{"content": [{{"type": "text", "text": answer}}]}}}}))
print(json.dumps({{"type": "result", "is_error": False, "result": answer, "usage": {{"input_tokens": 100, "output_tokens": 5}}}}))
"""
CODEX = """#!{python}
import json, sys
open({log!r}, "a").write(json.dumps({{"who": "codex", "args": sys.argv[1:], "said": sys.argv[-1]}}) + "\\n")
open(sys.argv[sys.argv.index("--output-last-message") + 1], "w").write("CODEX " + sys.argv[-1].splitlines()[-1])
"""


class AgentCall(unittest.TestCase):
    def setUp(self):
        self.box = tempfile.TemporaryDirectory()
        self.home = Path(self.box.name).resolve()
        (self.home / "config").mkdir()
        for name, text in (("claude", CLAUDE), ("codex", CODEX)):
            (self.home / name).write_text(text.format(python=sys.executable, log=str(self.home / "calls"), full=str(self.home / "full")))
            (self.home / name).chmod(0o755)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("ONE_CHAT", "CLAUDE", "CODEX", "ANTHROPIC"))}
        self.env.update(HOME=str(self.home), ONE_CHAT_KIT_DATA=str(self.home / "data"), ONE_CHAT_KIT_CONFIG=str(self.home / "config"),
                        ONE_CHAT_CLAUDE_BIN=str(self.home / "claude"), ONE_CHAT_CODEX_BIN=str(self.home / "codex"), PYTHONDONTWRITEBYTECODE="1")

    def tearDown(self):
        self.box.cleanup()

    def call(self, *args, code=0, given="", **env):
        done = subprocess.run([sys.executable, str(KIT / "agent-call/agent_call.py"), *map(str, args)], env={**self.env, **env}, text=True,
                              input=given, capture_output=True, timeout=60, cwd=self.home)
        self.assertEqual(done.returncode, code, done.stderr + done.stdout)
        return done.stdout, done.stderr

    def calls(self):
        file = self.home / "calls"
        return [json.loads(line) for line in file.read_text().splitlines()] if file.exists() else []

    def test_one_question_with_a_mail_from_the_pipe(self):
        out, _ = self.call("run", "三つに分けて", given="土曜に4名で行けますか\n")
        self.assertEqual(out, "CLAUDE 土曜に4名で行けますか\n")
        self.assertTrue(self.calls()[0]["said"].startswith("三つに分けて"))

    def test_the_other_ai_answers_when_one_is_at_its_limit_and_is_asked_first_for_a_while(self):
        (self.home / "full").touch()
        out, said = self.call("run", "やあ")
        self.assertEqual((out, "codex" in said), ("CODEX やあ\n", True))
        self.call("run", "もう一度")
        self.assertEqual([c["who"] for c in self.calls()], ["claude", "codex", "codex"])
        self.assertIn("休ませています", self.call("route")[0])
        self.call("reset")
        self.assertNotIn("休ませています", self.call("route")[0])
        self.assertIn("claude:quota", self.call("runs")[0])

    def test_nobody_answers_is_said_and_is_not_an_answer(self):
        (self.home / "full").touch()
        out, said = self.call("run", "やあ", "--no-fallback", code=1)
        self.assertEqual(out, "")
        self.assertIn("AIが答えませんでした", said)

    def test_a_forgotten_key_is_not_used(self):
        self.call("run", "やあ", ANTHROPIC_API_KEY="old")
        self.assertIsNone(self.calls()[0]["key"])
        (self.home / "config/settings.json").write_text('{"use_api_keys": true}')
        self.call("run", "やあ", ANTHROPIC_API_KEY="old")
        self.assertEqual(self.calls()[1]["key"], "old")

    def test_what_it_may_do(self):
        (self.home / "shop").mkdir()
        self.call("run", "読んで", "--allow-read", self.home / "shop", "--allow-cmd", "date")
        args = self.calls()[0]["args"]
        self.assertIn(f"Read(/{self.home}/shop/**)", args)
        self.assertIn("Bash(date:*)", args)
        self.assertEqual(args[args.index("--permission-mode") + 1], "dontAsk")
        self.assertEqual(args[args.index("--setting-sources") + 1], "")
        self.call("run", "x", "--no-tools")
        args = self.calls()[1]["args"]
        self.assertEqual(args[args.index("--tools") + 1], "")
        for wrong in (["--allow-read", "/"], ["--allow-read", "/nowhere"], ["--allow-cmd", "ls; rm"], ["--no-tools", "--write"], ["--allow-cmd", "date", "--web"]):
            self.assertIn("頼みませんでした", self.call("run", "x", *wrong, code=2)[1])
        self.assertEqual(len(self.calls()), 2)

    def test_it_does_not_ask_when_something_is_missing(self):
        self.assertIn("値段表", self.call("run", "見積もって", "--require", "値段表", code=2)[1])
        self.assertIn("空です", self.call("run", code=2)[1])
        self.assertIn("画像がありません", self.call("run", "見て", "--image", "no.png", code=2)[1])
        self.assertEqual(self.calls(), [])

    def test_a_picture_and_a_shape(self):
        (self.home / "a.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 20)
        (self.home / "shape.json").write_text('{"type": "object"}')
        self.call("run", "何の絵", "--image", "a.png", "--schema", "shape.json")
        first = self.calls()[0]
        self.assertEqual([part["type"] for part in json.loads(first["said"])["message"]["content"]], ["image", "text"])
        self.assertIn('{"type": "object"}', first["args"])
        self.call("run", "何の絵", "--image", "a.png", "--schema", "shape.json", "--prefer", "codex")
        args = self.calls()[1]["args"]
        self.assertEqual(args[-4:-1], ["--image", str(self.home / "a.png"), "--"])
        self.assertIn("--output-schema", args)

    def test_the_same_conversation_again(self):
        self.call("run", "長い説明", "--keep", "shop")
        self.call("run", "次の8件", "--keep", "shop")
        first, second = (c["args"] for c in self.calls())
        self.assertEqual(first[first.index("--session-id") + 1], second[second.index("--resume") + 1])
        (self.home / "full").touch()
        self.call("run", "次の8件", "--keep", "shop", code=1)   # another AI does not know the conversation
        self.assertNotIn("codex", [c["who"] for c in self.calls()])

    def test_many_and_on_from_where_it_stopped(self):
        (self.home / "jobs.jsonl").write_text('{"id": "a", "prompt": "一"}\n二\n{"id": "c", "prompt": "三"}\n')
        (self.home / "full").touch()
        out, said = self.call("batch", "jobs.jsonl", "--prompt", "分けて", "--no-fallback", "--workers", 1, code=1)
        self.assertIn("渡した数 3件、返ってきた数 0件", out)
        self.assertEqual(len(self.calls()), 1, "stops at the limit instead of asking three times")
        (self.home / "full").unlink()
        self.call("reset")
        out, _ = self.call("batch", "jobs.jsonl", "--prompt", "分けて")
        self.assertIn("渡した数 3件、返ってきた数 3件", out)
        rows = {r["id"]: r for r in map(json.loads, (self.home / "jobs.answers.jsonl").read_text().splitlines()) if r["ok"]}
        self.assertEqual({k: r["answer"] for k, r in rows.items()}, {"a": "CLAUDE 一", "2": "CLAUDE 二", "c": "CLAUDE 三"})
        before = len(self.calls())
        self.assertIn("3件は済んでいます", self.call("batch", "jobs.jsonl", "--prompt", "分けて")[1])
        self.assertEqual(len(self.calls()), before)
        (self.home / "twice.jsonl").write_text('{"id": "a", "prompt": "一"}\n{"id": "a", "prompt": "二"}\n')
        self.assertIn("二回あります", self.call("batch", "twice.jsonl", code=2)[1])

    def test_an_ai_on_your_own_computer(self):
        class Local(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                asked = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                body = json.dumps({"choices": [{"message": {"content": f"LOCAL {asked['model']} {asked['messages'][0]['content']}"}}]}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass
        server = http.server.HTTPServer(("127.0.0.1", 0), Local)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            (self.home / "config/settings.json").write_text(json.dumps({"local_url": f"http://127.0.0.1:{server.server_port}/v1"}))
            self.assertEqual(self.call("run", "やあ", "--prefer", "local:small")[0], "LOCAL small やあ\n")
            self.assertEqual(self.call("run", "直して", "--prefer", "local:small", "--write")[0], "CLAUDE 直して\n", "it cannot touch files")
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(self.call("run", "やあ", "--prefer", "local:small")[0], "CLAUDE やあ\n")

    def test_the_record_does_not_keep_what_was_asked(self):
        self.call("run", "山田さんの電話番号")
        file = self.home / "data/agent-call/runs.jsonl"
        self.assertNotIn("山田", file.read_text())
        self.assertEqual(file.stat().st_mode & 0o77, 0)


if __name__ == "__main__":
    unittest.main()
