"""recall の中身。会話は全部、作りもの（架空のパン屋）。"""
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

RECALL = Path(__file__).resolve().parents[1] / "recall"


def claude(session, who, text, at, **more):
    return {"type": who, "sessionId": session, "timestamp": at, "cwd": "/work/bakery", "message": {"role": who, "content": text}, **more}


class Recall(unittest.TestCase):
    def setUp(self):
        self.box = tempfile.TemporaryDirectory()
        self.home = Path(self.box.name)
        self.env = {k: v for k, v in os.environ.items() if k not in {"CLAUDE_CODE_SESSION_ID"} and not k.startswith("AGENT_CHAT_SEARCH")}
        self.env.update(HOME=str(self.home), CLAUDE_CONFIG_DIR=str(self.home / "claude"), CODEX_HOME=str(self.home / "codex"),
                        ONE_CHAT_KIT_DATA=str(self.home / "data"), ONE_CHAT_KIT_CONFIG=str(self.home / "config"))
        self.settings({"conversation_index": {"ollama_url": "http://127.0.0.1:9/api/embeddings"}})    # Ollama がない人と同じにする
        self.log = self.home / "claude/projects/shop/bread.jsonl"
        self.write(self.log, [
            claude("bread", "user", "あんぱんの見積もりを作って", "2026-01-05T01:00:00Z"),
            claude("bread", "assistant", [{"type": "thinking", "thinking": "小麦の値段から考える"}], "2026-01-05T01:00:05Z"),
            claude("bread", "assistant", [{"type": "text", "text": "見積もりは1個120円、100個で会議に出します"}], "2026-01-05T01:00:05Z"),
            claude("bread", "user", [{"type": "tool_result", "content": "長いコマンドの出力"}], "2026-01-05T01:00:06Z")])
        self.write(self.home / "codex/sessions/2026/01/06/rollout-x.jsonl", [
            {"type": "session_meta", "payload": {"id": "cx", "cwd": "/work/web", "timestamp": "2026-01-06T00:00:00Z"}},
            {"type": "response_item", "timestamp": "2026-01-06T00:00:01Z", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "店のホームページの色を直して"}]}}])

    def tearDown(self):
        self.box.cleanup()

    def settings(self, data):
        self.write_text(self.home / "config/registry.json", json.dumps(data))

    def write_text(self, path, text):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def write(self, path, rows):
        self.write_text(path, "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows))

    def run_(self, *args, code=0, **env):
        done = subprocess.run([sys.executable, str(RECALL / "recall.py"), *args], capture_output=True, text=True, env={**self.env, **env}, timeout=60)
        self.assertEqual(done.returncode, code, done.stderr)
        return done.stdout + (done.stderr if code else "")

    def fake(self, name, body):
        """自分のログイン済みの claude / codex の代わり"""
        path = self.home / "bin" / name
        self.write_text(path, f"#!{sys.executable}\nimport sys, os, json\n{body}\n")
        path.chmod(0o755)
        return {"PATH": f"{self.home / 'bin'}:/usr/bin:/bin"}

    def test_search_reads_both_apps_and_keeps_command_output_out(self):
        self.assertIn("120円", self.run_("search", "見積もり 会議"))            # 2文字の言葉も、全部を含むもの
        self.assertNotIn("作って", self.run_("search", "見積もり 会議"))
        self.assertIn("ホームページ", self.run_("search", "ホームページ", "--provider", "codex"))
        self.assertIn("見つかりません", self.run_("search", "ホームページ", "--provider", "claude"))
        self.assertIn("見つかりません", self.run_("search", "コマンドの出力"))
        self.settings({"conversation_index": {"include_tool_output": True}})
        self.run_("index", "--force")
        self.assertIn("長いコマンド", self.run_("search", "コマンドの出力"))

    def test_a_growing_chat_is_read_from_where_it_stopped(self):
        self.run_("search", "見積もり")
        line = json.dumps(claude("bread", "user", "クロワッサンも足して", "2026-01-05T02:00:00Z"), ensure_ascii=False)
        with self.log.open("a", encoding="utf-8") as f:
            f.write(line[:30])
        self.assertIn("見つかりません", self.run_("search", "クロワッサン"))
        with self.log.open("a", encoding="utf-8") as f:
            f.write(line[30:] + "\n")
        self.assertEqual(len(self.run_("search", "クロワッサン").splitlines()), 1)
        self.assertEqual(len(self.run_("search", "クロワッサン").splitlines()), 1)

    def test_a_run_that_was_cut_off_does_not_block_the_next(self):
        self.run_("search", "見積もり")
        self.write(self.home / "claude/projects/shop/rye.jsonl", [claude("rye", "user", "ライ麦パンも焼いて", "2026-01-05T02:00:00Z")])
        lock, holder = self.home / "data/logs/agent-convo-index.lockdir", self.home / "data/logs/agent-convo-index.pid"
        lock.mkdir()
        os.utime(lock, (time.time() - 60, time.time() - 60))
        holder.write_text(str(os.getpid()))         # its owner still runs: leave it alone
        self.assertIn("見つかりません", self.run_("search", "ライ麦"))
        gone = subprocess.Popen([sys.executable, "-c", ""])
        gone.wait()
        holder.write_text(str(gone.pid))            # its owner was stopped: carry on
        self.assertIn("ライ麦パン", self.run_("search", "ライ麦"))
        self.assertFalse(lock.exists() or holder.exists())

    def test_the_chat_you_are_in_is_left_out(self):
        self.assertIn("見つかりません", self.run_("search", "見積もり", CLAUDE_CODE_SESSION_ID="bread"))

    def test_details_thinking_and_json(self):
        rows = json.loads(self.run_("full-search", "見積もり", "--assistant", "--json"))
        self.assertEqual({r["session_id"] for r in rows}, {"bread"})
        number = next(line.split("\t")[0] for line in self.run_("search", "120円").splitlines())
        self.assertIn("小麦の値段", self.run_("fetch", "--entry-id", number, "--thinking", "--full"))
        self.assertIn("120円", self.run_("show", number, "--around", "0"))

    @unittest.skipUnless(shutil.which("zstd"), "zstd がない")
    def test_a_chat_codex_compressed_is_not_lost_or_doubled(self):
        log = self.home / "codex/sessions/2026/01/06/rollout-x.jsonl"
        self.run_("search", "ホームページ")
        subprocess.run(["zstd", "-q", "--rm", str(log)], check=True)
        self.assertEqual(len(self.run_("search", "ホームページ").splitlines()), 1)

    def test_ask_uses_your_own_claude_and_shows_where_it_came_from(self):
        env = self.fake("claude", "text = sys.stdin.read()\nassert '--no-session-persistence' in sys.argv and os.environ['ONE_CHAT_KIT_WORKER'] == '1'\nprint('1個120円です' if '120円' in text else 'なし')")
        question = "先週の見積もりはどう決めた？"
        said = self.run_("ask", question, **env)
        self.assertIn("1個120円です", said)
        self.assertIn("Evidence:", said)
        self.assertIn("Answer cache: hit", self.run_("ask", question, **env))

    def test_ask_goes_to_codex_when_claude_fails(self):
        self.fake("claude", "sys.exit(1)")
        env = self.fake("codex", "open(sys.argv[sys.argv.index('-o') + 1], 'w').write('codexの答え')")
        self.assertIn("codexの答え", self.run_("ask", "見積もり", **env))

    def test_ask_without_any_ai(self):
        env = {"PATH": "/usr/bin:/bin"}
        self.assertIn("見つかりません", self.run_("ask", "見積もり", code=2, **env))
        self.assertIn("120円", self.run_("ask", "見積もり", "--no-llm", **env))
        self.assertIn("120円", self.run_("summarize", "見積もり", "--since", "2026-01-05", "--until", "2026-01-05", **env))
        self.assertIn("Items: 0", self.run_("retrieve", "見積もり", "--since", "2026-02-01", "--until", "2026-02-02", **env))
        self.assertIn("summary[", self.run_("cache", "status"))

    def test_a_folder_of_notes(self):
        self.write_text(self.home / "notes/休み.md", "定休日は水曜日。password: himitsu123")
        self.run_("knowledge", "add", str(self.home / "notes"), "--source", "shop-notes")
        self.assertIn("水曜日", self.run_("knowledge", "search", "定休日"))
        self.assertNotIn("himitsu123", self.run_("knowledge", "search", "定休日"))
        self.assertIn("[knowledge:shop-notes]", self.run_("full-search", "定休日", "--include-knowledge"))
        self.assertIn("水曜日", self.run_("ask", "定休日", "--no-llm", "--sources", "shop-notes"))

    def test_without_ollama_words_still_work(self):
        self.assertIn("120円", self.run_("search", "120円", "--semantic"))
        self.assertIn("Ollama", self.run_("index", "--vectors", code=1))

    def test_what_the_first_version_kept_is_carried_over(self):
        (self.home / "data").mkdir()
        old = sqlite3.connect(self.home / "data/recall.db")
        old.execute("CREATE TABLE says (id INTEGER PRIMARY KEY, file TEXT, who TEXT, at TEXT, body TEXT)")
        old.execute("INSERT INTO says (file, who, at, body) VALUES (?, 'user', '2025-12-01T00:00:00Z', '消えた会話のメロンパン')", (str(self.home / "gone.jsonl"),))
        old.commit()
        old.close()
        self.assertEqual(len(self.run_("search", "メロンパン").splitlines()), 1)
        self.assertEqual(len(self.run_("search", "メロンパン").splitlines()), 1)

    def test_a_chosen_chat_can_be_taken_elsewhere(self):
        self.run_("search", "見積もり")
        out = self.home / "take.sqlite"
        self.run_("snapshot", "export", "--source-db", str(self.home / "data/agent-memory.db"), "--output", str(out), "--session-id", "bread")
        self.assertIn("120円", self.run_("snapshot", "search", "--db", str(out), "見積もり", "--assistant"))

    def test_only_you_can_read_the_index(self):
        self.run_("search", "見積もり")
        self.assertEqual(stat.S_IMODE((self.home / "data/agent-memory.db").stat().st_mode), 0o600)


class Meaning(unittest.TestCase):
    """意味で探すところ。Ollama の代わりに、決まった数字を返す小さなサーバーを立てる"""

    def test_finds_another_word_for_the_same_thing(self):
        import http.server
        import threading

        class Fake(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def reply(self, data):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(data).encode())

            def do_GET(self):
                self.reply({"version": "0"})

            def do_POST(self):
                asked = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                number = lambda text: [1.0, 0.0] if "金額" in text or "見積もり" in text else [0.0, 1.0]
                self.reply({"embeddings": [number(t) for t in asked["input"]]} if "input" in asked else {"embedding": number(asked["prompt"])})

        server = http.server.HTTPServer(("127.0.0.1", 0), Fake)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        case = Recall("tearDown")
        case.setUp()
        try:
            case.settings({"conversation_index": {"ollama_url": f"http://127.0.0.1:{server.server_port}/api/embeddings"}})
            case.write(case.log, [claude("bread", "user", "あんぱんの見積もりを、来週までに作っておいてください", "2026-01-05T01:00:00Z"),
                                  claude("bread", "user", "店の前の看板の色を、もう少し明るくしておいてください", "2026-01-05T02:00:00Z")])
            case.run_("index", "--vectors")
            self.assertIn("見つかりません", case.run_("search", "金額の話"))
            found = case.run_("search", "金額の話", "--semantic")
            self.assertIn("あんぱん", found)
            self.assertNotIn("看板", found)
        finally:
            case.tearDown()
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
