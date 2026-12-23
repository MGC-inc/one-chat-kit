"""toolbox の中身。設定は全部、作りもののホームの中で変える。"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TOOLBOX = Path(__file__).resolve().parents[1] / "toolbox"


class Toolbox(unittest.TestCase):
    def setUp(self):
        self.box = tempfile.TemporaryDirectory()
        self.home = Path(self.box.name).resolve()
        for name in ("claude", "codex", "bin", "people"):
            (self.home / name).mkdir()
        drop = {"CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID", "MAIN_AGENT_HOOK_OFF", "ONE_CHAT_WATCHING", "ONE_CHAT_KIT_WORKER"}
        self.env = {**{k: v for k, v in os.environ.items() if k not in drop}, "HOME": str(self.home), "CLAUDE_CONFIG_DIR": str(self.home / "claude"),
                    "CODEX_HOME": str(self.home / "codex"), "ONE_CHAT_KIT_DATA": str(self.home / "data"), "ONE_CHAT_KIT_CONFIG": str(self.home / "config"),
                    "ONE_CHAT_KIT_PEOPLE": str(self.home / "people")}
        (self.home / "people/panya.md").write_text("# panya\n\n## 任せること\nパンの見積もりを確かめる\n\n## 進め方\n1. 数を数える\n", encoding="utf-8")
        self.settings = self.home / "claude/settings.json"

    def tearDown(self):
        self.box.cleanup()

    def run_(self, *args, code=0, script="toolbox.py", given=None, **env):
        done = subprocess.run([sys.executable, str(TOOLBOX / script), *args], input=given, capture_output=True, text=True, env={**self.env, **env}, timeout=60)
        self.assertEqual(done.returncode, code, done.stdout + done.stderr)
        return done.stdout + (done.stderr if code else "")

    def says(self, prompt, session="s1", **env):
        event = {"hook_event_name": "UserPromptSubmit", "session_id": session, "cwd": str(self.home), "prompt": prompt}
        out = self.run_(script="lookup_hook.py", given=json.dumps(event), **env)
        return json.loads(out)["hookSpecificOutput"]["additionalContext"] if out else ""

    def add(self, *more):
        return self.run_("add", "--name", "oven", "--what", "窯の温度を見る", "--when", "焼く前", "--run", "python3 ~/bin/oven.py", *more)

    def test_add_goes_to_your_own_list_and_find_sees_both(self):
        before = (TOOLBOX / "tools.json").read_bytes()
        self.add()
        self.add()
        self.assertEqual((TOOLBOX / "tools.json").read_bytes(), before)
        self.assertEqual(len(json.loads((self.home / "config/registry.json").read_text())["tools"]), 1)
        self.assertIn("python3 ~/bin/oven.py", self.run_("find", "窯"))
        self.assertIn("recall.py", self.run_("find", "会話"))
        self.assertIn("load panya", self.run_("find", "見積もり"))
        self.assertIn("ありません", self.run_("find", "ロケット"))

    def test_link_and_weight(self):
        guide = self.home / "claude/CLAUDE.md"
        guide.write_text("自分の決まり\n", encoding="utf-8")
        self.run_("link")
        self.assertIn("つながっています", self.run_("link"))
        self.assertTrue(guide.read_text().startswith("自分の決まり") and guide.read_text().count("<!-- one-chat-kit -->") == 1)
        self.assertEqual((self.home / "claude/CLAUDE.md.before-kit").read_text(), "自分の決まり\n")
        self.assertIn("合計", self.run_("weight"))

    def test_hook_goes_in_once_and_comes_out_alone(self):
        mine = {"model": "sonnet", "hooks": {"UserPromptSubmit": [{"hooks": [{"type": "command", "command": "my-hook"}]}]}}
        self.settings.write_text(json.dumps(mine))
        self.run_("hook", "on")
        self.run_("hook", "on")
        self.assertEqual(self.settings.read_text().count("lookup_hook.py"), 1)
        self.assertEqual((self.home / "codex/hooks.json").read_text().count("lookup_hook.py"), 1)
        self.assertFalse((self.home / "codex/config.toml").exists())       # 「信用する」の答えは、本人が Codex で出す
        self.run_("hook", "off")
        self.assertEqual(json.loads(self.settings.read_text()), mine)

    def test_the_hook_names_the_expert_until_it_is_loaded(self):
        self.run_("main", "panya", "--words", "見積書,食パン")
        said = self.says("食パンの値段を出して")
        self.assertIn("load panya", said)
        self.assertIn("recall.py", said)
        self.assertIn("REPEAT", self.says("食パンをもう一度"))
        self.assertIn("数を数える", self.run_("load", "panya", "--session", "s1"))
        self.assertNotIn("load panya", self.says("食パンをもう一度"))
        self.run_("none", "違う仕事", "--session", "s2")
        self.assertNotIn("Main-agent lookup", self.says("看板の色を直してください", session="s2"))
        self.assertIn("★panya", self.run_("agents"))
        self.run_("main", "panya", "--off")
        self.assertNotIn("load panya", self.says("食パンの値段を出して", session="s3"))

    def test_a_folder_agent_is_found_too(self):
        folder = self.home / "config/agents/web"
        folder.mkdir(parents=True)
        (folder / "AGENT.md").write_text("色は薄い茶色", encoding="utf-8")
        (folder / "agent.json").write_text(json.dumps({"name": "ホームページ係", "meta": {"enabled": True, "kind": "project", "summary": "店のページ", "words": ["ホームページ"]}}))
        self.assertIn("主担当 1人", self.run_("index"))
        self.assertIn("load web", self.says("ホームページを直して"))
        self.assertIn("薄い茶色", self.run_("load", "web"))

    def test_the_hook_names_a_tool_once(self):
        self.add("--words", "窯、オーブン")
        self.assertIn("oven = 窯の温度を見る", self.says("オーブンを確かめて"))
        self.assertNotIn("oven = ", self.says("オーブンを確かめて"))

    def test_the_hook_never_gets_in_the_way(self):
        self.assertEqual(self.says("こんにちは", ONE_CHAT_KIT_WORKER="1"), "")
        self.assertIn("Past-work lookup", json.loads(self.run_(script="lookup_hook.py", given="broken"))["hookSpecificOutput"]["additionalContext"])

    def test_sync_writes_the_lists_and_touches_nothing_else(self):
        self.add()
        self.run_("sync")
        self.assertIn("窯の温度を見る", (self.home / "config/SYSTEMS.md").read_text())
        self.assertIn("oven", (self.home / "config/TOOLS.md").read_text())
        self.assertEqual(list((self.home / "claude").iterdir()), [])
        (self.home / "claude/CLAUDE.md").write_text("自分の決まり\n", encoding="utf-8")
        self.run_("sync", "--bridge")
        self.run_("sync", "--bridge")
        text = (self.home / "claude/CLAUDE.md").read_text()
        self.assertIn("自分の決まり", text)
        self.assertEqual(text.count("# 共通の案内"), 1)

    def test_one_mcp_entry_reaches_both_apps_and_keys_stay_out_of_the_list(self):
        (self.home / "claude/.claude.json").write_text(json.dumps({"mcpServers": {"mine": {"command": "x"}}, "other": 1}))
        (self.home / "codex/config.toml").write_text('model = "x"\n\n[mcp_servers.app]\ncommand = "y"\n')
        self.run_("register-mcp", "--id", "breadbox", "--command", "python3", "--arg", "box.py", "--env", "BOX=${BOX_VALUE}", "--description", "パン箱", "--status", "active")
        self.run_("sync", "--apply-configs", BOX_VALUE="opened")
        self.run_("sync", "--apply-configs")                # 2回目は値がなくても、入っているものを消さない
        claude = json.loads((self.home / "claude/.claude.json").read_text())
        self.assertEqual(claude["mcpServers"]["breadbox"]["env"], {"BOX": "opened"})
        self.assertEqual((claude["other"], claude["mcpServers"]["mine"]), (1, {"command": "x"}))
        codex = (self.home / "codex/config.toml").read_text()
        self.assertEqual((codex.count("[mcp_servers.breadbox]"), codex.count("[mcp_servers.app]"), codex.count('BOX = "opened"')), (1, 1, 1))
        self.assertNotIn("opened", (self.home / "config/registry.json").read_text() + (self.home / "config/generated/codex/mcp_servers.toml").read_text())

    def test_audit_and_validate(self):
        lost = self.home / "bin/lost"
        lost.write_text("#!/bin/sh\n")
        lost.chmod(0o755)
        (self.home / "claude/.claude.json").write_text(json.dumps({"mcpServers": {"unknown": {}}}))
        said = self.run_("audit")
        self.assertIn(str(lost), said)
        self.assertIn("- unknown", said)
        self.run_("register-tool", "--id", "lost", "--path", str(lost), "--status", "active", "--use-when", "探すとき")
        self.assertNotIn(str(lost), self.run_("audit"))
        lost.unlink()
        self.assertIn("Active tool path missing: lost", self.run_("validate", code=1))
        self.run_("register-tool", "--id", "lost", "--path", str(lost), code=1)     # 同じ名前は二つ入らない

    def test_backup_leaves_out_chats_and_sign_ins_and_restore_leaves_them_alone(self):
        self.settings.write_text("{}")
        (self.home / "claude/projects").mkdir()
        (self.home / "claude/projects/a.jsonl").write_text("会話")
        (self.home / "codex/auth.json").write_text("鍵")
        self.run_("backup")
        copy = next((self.home / "data/backups").glob("settings_*"))
        self.assertFalse((copy / "claude-home/projects").exists() or (copy / "codex-home/auth.json").exists())
        self.settings.write_text('{"broken": 1}')
        self.assertIn("Dry run", self.run_("restore", "--snapshot", str(copy)))
        self.run_("restore", "--snapshot", str(copy), "--apply")
        self.assertEqual(self.settings.read_text(), "{}")
        self.assertEqual((self.home / "claude/projects/a.jsonl").read_text(), "会話")
        self.assertEqual((self.home / "codex/auth.json").read_text(), "鍵")

    def test_routing_uses_your_own_past_requests(self):
        log = self.home / "claude/projects/p/s.jsonl"
        log.parent.mkdir(parents=True)
        from datetime import datetime, timezone
        log.write_text(json.dumps({"type": "user", "timestamp": datetime.now(timezone.utc).isoformat(), "message": {"content": "食パンの値段を出してください"}}, ensure_ascii=False) + "\n")
        self.run_("main", "panya", "--words", "食パン")
        subprocess.run([sys.executable, str(TOOLBOX.parent / "recall/recall.py"), "search", "食パン"], env=self.env, check=True, capture_output=True)
        self.assertIn("panya: 1 chats", self.run_("routing"))


if __name__ == "__main__":
    unittest.main()
