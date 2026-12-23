"""Nothing here touches the real Keychain, a real Chrome or a real clipboard."""
import contextlib
import io
import json
import socket
import string
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "passwords"))
import browser  # noqa: E402
import clipboard  # noqa: E402
import secret  # noqa: E402

KEY = "test-key-" + "aB3" * 9
ECHO = [sys.executable, "-c", "import os, sys; print('[' + os.environ['P'] + ']'); sys.exit(3)"]
CAT = [sys.executable, "-c", "print(input())"]


class Box(unittest.TestCase):
    def setUp(self):
        self.box = tempfile.TemporaryDirectory()
        self.addCleanup(self.box.cleanup)
        self.home, self.keys = Path(self.box.name), {}
        data = self.home / "Chrome"
        data.mkdir()
        (data / "Local State").write_text(json.dumps({"profile": {"info_cache": {
            "Default": {"name": "Home", "user_name": ""},
            "Profile 1": {"name": "Work", "user_name": "hanako.work@example.com"},
            "Profile 3": {"name": "Shop", "user_name": "shop@example.com"}}}}))
        for where, name, value in (
                (secret, "INDEX_PATH", self.home / "secrets.json"),
                (secret, "keychain_save", lambda s, u, p, n: self.keys.__setitem__((s, u), p)),
                (secret, "keychain_read", lambda s, u: self.keys.get((s, u))),
                (secret.sys, "platform", "darwin"),
                (browser, "CHROME_DATA", data), (browser, "ALIASES_PATH", self.home / "conf/browser-profiles.json"),
                (browser, "AUTOMATION_ROOT", self.home / "browsers"), (browser, "CFT_ROOT", self.home / "cft"),
                (clipboard, "SETTINGS", self.home / "clipboard.json")):
            p = mock.patch.object(where, name, value)
            p.start()
            self.addCleanup(p.stop)

    def run_(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = secret.main(list(args))
        return code, out.getvalue() + err.getvalue()


class Secret(Box):
    def test_the_short_form_of_the_first_version_still_works_and_hides_the_password(self):
        code, said = self.run_("new", "shop-admin", "tanaka")
        self.assertEqual(code, 0)
        self.assertNotIn(self.keys[("shop-admin", "tanaka")], said)
        self.assertEqual(self.run_("run", "shop-admin", "P", "--", *ECHO), (3, "[********]\n"))
        self.assertEqual(self.run_("run", "shop-admin", "--env", "P", "--", *ECHO), (3, "[********]\n"))
        self.assertEqual(self.run_("run", "shop-admin", "--stdin", "--", *CAT), (0, "********\n"))
        self.assertIn("tanaka", self.run_("list")[1])
        self.assertEqual(self.run_("new", "shop-admin", "tanaka")[0], 2)

    def test_the_old_list_is_read(self):
        secret.INDEX_PATH.write_text('{"Old-Site": "sato"}')
        self.keys[("Old-Site", "sato")] = "x" * 20
        self.assertEqual(self.run_("run", "Old-Site", "P", "--", "true")[0], 0)
        self.run_("new", "https://www.example.com/signup", "--username", "a")
        self.assertEqual({v["site"] for v in secret.load_index().values()}, {"Old-Site", "example.com"})

    def test_two_logins_and_marks(self):
        self.run_("new", "example.com", "a")
        self.run_("new", "example.com", "b", "--no-symbols", "--length", "30")
        self.assertTrue(self.keys[("example.com", "b")].isalnum())
        self.assertIn("several logins", self.run_("run", "example.com", "P", "--", "true")[1])
        self.assertIn("account created", self.run_("mark", "example.com", "--username", "a", "--status", "account created")[1])

    def test_every_group_and_only_safe_characters(self):
        allowed = set(string.ascii_letters + string.digits + secret.SYMBOLS)
        for _ in range(100):
            made = secret.generate(24)
            self.assertTrue(set(made) <= allowed and any(c in secret.SYMBOLS for c in made) and any(c.isdigit() for c in made))

    def test_a_plain_http_page_gets_no_password(self):
        for url, ok in (("https://example.com/login", True), ("http://localhost:3000/", True), ("http://example.com/login", False), ("data:text/html,x", False)):
            with mock.patch.object(secret, "_agent_browser", return_value=[{"result": {"url": url}}]):
                if ok:
                    self.assertTrue(secret._page_host({}))
                else:
                    with self.assertRaises(secret.PasswordError):
                        secret._page_host({})

    def test_a_password_goes_only_to_its_own_site(self):
        self.assertTrue(secret.same_site("accounts.example.com", "example.com"))
        self.assertFalse(secret.same_site("example.com.evil.test", "example.com"))
        conn = {"alias": "work", "session": "auto-work", "port": 1}
        with mock.patch.object(secret, "_page_host", return_value="evil.test"), mock.patch.object(secret, "_agent_browser") as typed:
            with self.assertRaises(secret.PasswordError):
                secret.fill_fields(conn, ["@e4"], "pw", "example.com")
        typed.assert_not_called()


class Clipboard(Box):
    def test_paste_saves_without_showing(self):
        with mock.patch.object(clipboard, "read_clipboard", return_value=KEY + "\n"):
            self.assertIn("まだ保存していません", self.run_("paste", "openai", "--dry-run")[1])
            self.assertEqual(self.keys, {})
            code, said = self.run_("paste", "openai", "--description", "blog summaries")
        self.assertEqual(code, 0)
        self.assertNotIn(KEY, said)
        self.assertEqual(self.keys, {("openai", "OPENAI_API_KEY"): KEY})
        self.assertEqual(self.run_("run", "openai", "P", "--", *ECHO)[1], "[********]\n")

    def test_what_is_not_one_key_is_refused(self):
        for bad in ("", "short", "two words " * 5, "API_KEY=" + KEY, "a" * 30):
            with self.assertRaises(clipboard.ClipboardSecretError):
                clipboard.validate_api_key(bad)

    def test_doppler_gets_the_key_on_stdin_only(self):
        clipboard.SETTINGS.write_text(json.dumps({"contexts": [
            {"id": "mail", "secret_name": "MAIL_KEY", "project": "shop", "config": "dev"}]}))
        runner = mock.Mock(return_value=mock.Mock(returncode=0))
        clipboard.write_doppler_secret_from_clipboard(secret_name="MAIL_KEY", project="shop", config="dev", dry_run=False,
                                                      clipboard_reader=lambda: KEY, which=lambda n: "/bin/" + n, runner=runner)
        self.assertNotIn(KEY, " ".join(runner.call_args[0][0]))
        self.assertEqual(runner.call_args[1]["input"], KEY)
        self.assertEqual(clipboard.resolve_secret_context("mail").project, "shop")


class Browser(Box):
    def test_names_and_ports_do_not_move(self):
        first = browser.load_aliases()
        self.assertEqual(set(first), {"home", "hanako-work", "shop"})
        self.assertEqual(len({p["port"] for p in first.values()}), 3)
        self.assertEqual(browser.load_aliases(), first)
        self.assertEqual(browser.resolve("hanako")[1]["dir"], "Profile 1")
        with self.assertRaises(browser.BrowserError):
            browser.resolve("nobody")

    def test_one_extension_belongs_to_one_profile(self):
        browser.set_extension("home", "dev-1")
        browser.set_extension("shop", "dev-1")
        aliases = browser.load_aliases()
        self.assertEqual(aliases["shop"]["extension"], "dev-1")
        self.assertNotIn("extension", aliases["home"])

    def test_the_agent_in_the_real_chrome_uses_the_readers_own_login(self):
        home = self.home / "claude-b"
        home.mkdir()
        (home / ".claude.json").write_text(json.dumps({"oauthAccount": {"emailAddress": "shop@example.com"}}))
        profile = {"dir": "Profile 3", "email": "", "name": "", "extension": "dev-1", "claude_account": "shop@example.com"}
        with mock.patch.object(browser, "CLAUDE_HOMES", [home]), mock.patch.object(browser, "open_real_window"), \
                mock.patch.object(browser.shutil, "which", return_value="/x"), mock.patch.object(browser.subprocess, "run") as run:
            run.return_value.returncode = 0
            self.assertEqual(browser.ask_real_chrome("shop", profile, "do it", None, "sonnet", 60), 0)
        self.assertEqual(run.call_args[0][0][:2], ["claude", "-p"])
        self.assertEqual(run.call_args[1]["env"]["CLAUDE_CONFIG_DIR"], str(home))
        self.assertIn("do it", run.call_args[1]["input"])

    def test_a_page_cannot_make_the_agent_hand_a_password_to_a_command(self):
        conn = {"alias": "work", "email": "", "session": "s", "port": 1, "mode": "headless"}

        def do(*a):
            args = browser.build_parser().parse_args(["do", "work", *a])
            return args.func(args)
        with mock.patch.object(browser, "_connect", return_value=conn), mock.patch.object(browser, "_run_agent", return_value=0) as run:
            do("read the page")
            command = run.call_args[0][0]
            allowed = command[command.index("--allowedTools") + 1]
            self.assertIn("secret.py fill *)", allowed)
            self.assertNotIn("secret.py *)", allowed)
            self.assertNotIn("secret.py run", allowed)
            self.assertIn("--restricted", command)
            run.reset_mock()
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertNotEqual(do("x", "--ai", "codex"), 0)
            run.assert_not_called()
            do("x", "--ai", "codex", "--any-command")
            run.assert_called_once()

    def test_a_saved_password_can_be_deleted(self):
        self.keys[("example.com", "me")] = "x"
        secret.save_index({"site": "example.com", "username": "me"})
        gone = mock.patch.object(secret, "keychain_delete", lambda s, u: self.keys.pop((s, u)))
        with gone, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(secret.main(["delete", "example.com"]), 0)
        self.assertEqual((self.keys, secret.load_index()), ({}, {}))

    def test_a_pinned_browser_is_left_alone(self):
        folder = self.home / "browsers/work"
        folder.mkdir(parents=True)
        (folder / browser.PIN_FILE).write_text(json.dumps({"mode": "headed", "owner": "other tool"}))
        with mock.patch.object(browser, "_port_open", return_value=True), mock.patch.object(browser, "stop_automation") as stop:
            conn = browser.start_automation("work", {"port": 9301, "email": ""}, headless=True)
        stop.assert_not_called()
        self.assertEqual((conn["mode"], conn["pinned"]), ("headed", True))

    def test_a_sign_in_is_done_by_the_person(self):
        self.assertFalse(browser.signed_in(["https://example.com/login?next=/"]))
        self.assertTrue(browser.signed_in(["https://example.com/home", "about:blank"]))
        said = browser.agent_brief({"alias": "a", "email": "", "mode": "headed", "session": "s", "port": 1})
        self.assertIn("CAPTCHA is for the user", said)

    def test_closing_message_is_a_valid_websocket_frame(self):
        server, got = socket.create_server(("127.0.0.1", 0)), []

        def serve():
            c, _ = server.accept()
            c.recv(4096)
            c.sendall(b"HTTP/1.1 101 Switching Protocols\r\n\r\n")
            frame = c.recv(4096)
            got.append(bytes(b ^ frame[2:6][i % 4] for i, b in enumerate(frame[6:])).decode())
            c.close()
        t = threading.Thread(target=serve)
        t.start()
        browser._ws_send(server.getsockname()[1], "/x", '{"id": 1}')
        t.join(5)
        server.close()
        self.assertEqual(got, ['{"id": 1}'])


if __name__ == "__main__":
    unittest.main()
