"""mesh/hub: 本物のハブを127.0.0.1で動かし、登録、招待、一覧、知らせまでを一時フォルダの中だけで確かめる"""
import hashlib
import hmac
import importlib.machinery
import importlib.util
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import warnings
from pathlib import Path
from unittest import mock

HUB = Path(__file__).resolve().parents[1] / "mesh/hub"
BOOT = HUB / "public/bootstrap"


def node_ok():
    node = shutil.which("node")
    return bool(node) and subprocess.run([node, "--no-warnings", "-e", "require('node:sqlite')"], capture_output=True).returncode == 0


class Files(unittest.TestCase):
    def test_manifest_matches_files(self):
        for item in json.loads((BOOT / "manifest.json").read_text())["files"]:
            self.assertEqual(hashlib.sha256((BOOT / item["name"]).read_bytes()).hexdigest(), item["sha256"], item["name"])

    def test_python_and_shell_parse(self):
        for f in (BOOT / "mesh", BOOT / "wg-agent.py", BOOT / "mesh_project_sdk.py", *HUB.glob("tools/*/*.py")):
            compile(f.read_text(), str(f), "exec")
        for f in BOOT.glob("*.sh"):
            self.assertEqual(subprocess.run(["bash", "-n", str(f)]).returncode, 0, f.name)


@unittest.skipUnless(node_ok(), "Node 22.5以上がない")
class Hub(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.env = {**os.environ, "HOME": tmp.name, "ONE_CHAT_KIT_CONFIG": tmp.name + "/c", "ONE_CHAT_KIT_DATA": tmp.name + "/d"}
        self.setup("init")
        conf = self.home / "c/mesh-hub.json"
        self.assertEqual(conf.stat().st_mode & 0o777, 0o600)
        self.conf = {**json.loads(conf.read_text()), "PORT": str(self.port),
                     "MESH_ALERT_COMMAND": f'printf "%s" "$MESH_ALERT_TITLE" > "{tmp.name}/alert"'}
        conf.write_text(json.dumps(self.conf))
        self.hub = subprocess.Popen([sys.executable, str(HUB / "setup.py"), "run"], env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: (self.hub.terminate(), self.hub.wait()))
        for _ in range(50):
            try:
                self.api("/api/health")
                break
            except OSError:
                time.sleep(0.1)

    def setup(self, *a):
        return subprocess.run([sys.executable, str(HUB / "setup.py"), *a], env=self.env, capture_output=True, text=True)

    def api(self, path, body=None, token=""):
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=json.dumps(body).encode() if body else None,
                                     headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=10) as r:
            raw = r.read().decode()
        return json.loads(raw) if raw.startswith("{") else raw

    def refused(self, code, *a):
        with self.assertRaises(urllib.error.HTTPError) as e:
            self.api(*a)
        self.assertEqual(e.exception.code, code, a[0])

    def cli(self, *a):
        done = subprocess.run([sys.executable, str(BOOT / "mesh"), *a], env=self.env, capture_output=True, text=True, timeout=60)
        return done.stdout + done.stderr

    def fake_wg(self):
        """genkey and pubkey only, so that no real WireGuard is needed or touched"""
        box = self.home / "fake"
        box.mkdir()
        (box / "wg").write_text(f"#!{sys.executable}\nimport base64, hashlib, os, sys\n"
                                "raw = os.urandom(32) if sys.argv[1] == 'genkey' else hashlib.sha256(sys.stdin.read().encode()).digest()\n"
                                "print(base64.b64encode(raw).decode())\n")
        (box / "ping").write_text("#!/bin/sh\nexit 1\n")                             # no packet leaves this machine
        (box / "ssh").write_text("#!/bin/sh\nexit 1\n")
        for f in box.iterdir():
            f.chmod(0o755)
        self.env["PATH"] = f"{box}:{self.env['PATH']}"

    def test_no_key_no_entry_and_no_key_in_the_address(self):
        for path in ("/api/status", "/api/peers?id=x", "/api/signal?id=x", "/api/admin/devices", "/api/admin/logs"):
            self.refused(401, path)
            self.refused(401, path + ("&" if "?" in path else "?") + "token=" + self.conf["ADMIN_TOKEN"])
        for path in ("/api/register", "/api/logs", "/api/connect", "/api/admin/invite", "/api/admin/enroll", "/api/admin/signal"):
            self.refused(401, path, {"id": "x1"})
        self.refused(401, "/api/admin/devices", None, self.conf["BROKER_TOKEN"])      # a device is not an administrator

    def test_an_invite_works_once_and_each_device_has_its_own_key(self):
        admin, claim = self.conf["ADMIN_TOKEN"], "/api/invite/claim"
        key, other = "A" * 43 + "=", "B" * 43 + "="
        inv = self.api("/api/admin/invite", {"id": "mini"}, admin)["invite"]
        self.refused(403, claim, {"id": "mini", "invite": "guess", "pubkey": key})
        got = self.api(claim, {"id": "mini", "invite": inv, "pubkey": key})
        self.assertNotIn(self.conf["BROKER_TOKEN"], json.dumps(got))
        for again in ({"invite": inv, "pubkey": key}, {"invite": inv, "pubkey": other}, {"invite": "anything", "pubkey": key}):
            self.refused(409, claim, {"id": "mini", **again})                         # it used to hand the hub's key to anyone with the public key
        self.refused(404, f"/i/mini/{inv}")
        mine = got["broker_token"]
        self.assertTrue(self.api("/api/register", {"id": "mini", "endpoint": "192.0.2.1:51820"}, mine)["ok"])
        self.refused(400, "/api/register", {"id": "mini", "endpoint": "x:1\nPostUp = id"}, mine)
        self.api("/api/admin/enroll", {"id": "laptop", "pubkey": other, "mesh_ip": "10.77.1.9"}, admin)
        self.refused(403, "/api/register", {"id": "laptop"}, mine)                    # cannot speak for another machine
        self.refused(401, "/api/signal?id=laptop", None, mine)
        self.api("/api/admin/enroll", {"id": "mini", "remove": True}, admin)
        self.refused(401, "/api/status", None, mine)                                  # taken out: its key is dead at once

    def test_what_goes_into_the_script_cannot_become_a_command(self):
        admin = self.conf["ADMIN_TOKEN"]
        inv = self.api("/api/admin/invite", {"id": "mini"}, admin)["invite"]
        self.refused(400, f"/api/bootstrap?id=mini&invite={inv}&broker=https://$(id)")
        for bad in ("-oProxyCommand=id", "a b", "../x", "$(id)"):
            self.refused(400, "/api/admin/invite", {"id": bad}, admin)
            self.refused(400, "/api/admin/enroll", {"id": bad, "pubkey": "A" * 43 + "=", "mesh_ip": "10.77.1.3"}, admin)
        self.refused(400, "/api/admin/enroll", {"id": "far", "pubkey": "A" * 43 + "=", "mesh_ip": "8.8.8.8"}, admin)

    def test_the_whole_way_with_two_machines(self):
        self.fake_wg()
        self.assertIn("https://", self.setup("first", "laptop", "--hub", "http://hub.example.com").stderr)
        done = self.setup("first", "laptop")
        self.assertEqual(done.returncode, 0, done.stderr)
        wg = self.home / ".wg-mesh"
        agent = json.loads((wg / "agent.json").read_text())
        self.assertNotEqual(agent["broker_token"], self.conf["BROKER_TOKEN"])
        self.assertEqual((wg / "agent.json").stat().st_mode & 0o777, 0o600)
        self.assertIn("laptop", self.cli("status"))
        spec = {"id": "box", "pubkey": "C" * 43 + "=", "mesh_ip": "10.77.1.2"}
        self.api("/api/admin/enroll", spec, self.conf["ADMIN_TOKEN"])
        self.assertIn("box", self.cli("link", "laptop", "box"))
        self.assertIn("box", self.cli("devices"))
        self.assertEqual([p["id"] for p in self.api("/api/peers?id=laptop", None, agent["broker_token"])["peers"]], ["box"])
        self.assertIn("/i/mini/", self.cli("invite", "mini"))
        self.assertIn("signal sent", self.cli("repair", "box", "--no-ssh"))
        self.cli("unlink", "laptop", "box")
        self.assertEqual([p["id"] for p in self.api("/api/peers?id=laptop", None, agent["broker_token"])["peers"]], ["mini"])
        self.assertIn("box is out", self.cli("remove", "box"))
        self.assertNotIn("box", self.cli("status"))
        self.assertIn("on this machine", self.cli("allow", "update", "on"))
        self.assertIs(json.loads((wg / "agent.json").read_text())["allow_update"], True)
        self.assertEqual((wg / "agent.json").stat().st_mode & 0o777, 0o600)

    def test_enroll_shows_no_key(self):
        self.fake_wg()
        self.setup("first", "laptop")
        text = (BOOT / "mesh").read_text().replace("/opt/homebrew/bin:/usr/bin:/bin", str(self.home / "fake") + ":/usr/bin:/bin")
        (self.home / "cli").write_text(text)
        said = subprocess.run([sys.executable, str(self.home / "cli"), "enroll", "box", "--linux"], env=self.env, capture_output=True, text=True)
        out = self.home / ".wg-mesh/enroll-box"
        self.assertEqual((out.stat().st_mode & 0o777, (out / "priv.key").stat().st_mode & 0o777), (0o700, 0o600), said.stderr)
        self.assertNotIn((out / "priv.key").read_text().strip(), said.stdout)
        token = json.loads((out / "agent.json").read_text())["broker_token"]
        self.assertNotIn(token, said.stdout)
        self.assertTrue(self.api("/api/register", {"id": "box"}, token)["ok"])

    def test_enroll_invite_status_alert(self):
        agent, admin = self.conf["BROKER_TOKEN"], self.conf["ADMIN_TOKEN"]
        self.refused(401, "/api/status")
        key = "A" * 43 + "="
        self.api("/api/admin/enroll", {"id": "laptop", "pubkey": key, "mesh_ip": "10.77.1.1"}, admin)
        inv = self.api("/api/admin/invite", {"id": "mini", "links": [{"src": "laptop", "dst": "mini"}]}, admin)
        self.assertEqual(inv["mesh_ip"], "10.77.1.2")
        script = self.api(f"/i/mini/{inv['invite']}")
        self.assertEqual(subprocess.run(["bash", "-n"], input=script, text=True).returncode, 0)
        self.assertIn("SETUP_MODE='basic'", script)
        self.assertIn("SUDO_NOPASSWD='0'", script)
        self.assertTrue(self.api("/api/alert/relay", {"id": "laptop", "key": "k", "title": "止まりました"}, agent)["ok"])
        self.assertEqual((self.home / "alert").read_text(), "止まりました")
        wg = self.home / ".wg-mesh"
        wg.mkdir()
        (wg / "agent.json").write_text(json.dumps({"id": "laptop", "broker_url": f"http://127.0.0.1:{self.port}", "broker_token": agent}))
        (wg / "admin-token").write_text(admin)
        out = subprocess.run([sys.executable, str(BOOT / "mesh"), "devices"], env=self.env, capture_output=True, text=True)
        self.assertIn("mini", out.stdout, out.stderr)
        self.assertIn("laptop", out.stdout)


def load(path, env):
    """A program of the kit as a module, with its settings in a temporary folder. main() is never called."""
    loader = importlib.machinery.SourceFileLoader(path.name.replace("-", "_").split(".")[0] + "_under_test", str(path))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    warnings.simplefilter("ignore", ResourceWarning)
    with mock.patch.dict(os.environ, env), mock.patch.object(sys, "dont_write_bytecode", True):
        loader.exec_module(module)
    return module


class Daemon(unittest.TestCase):
    """The part that runs as root, without root: every command it would start is recorded, none is run."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.conf = Path(tmp.name) / "agent.json"
        self.write()
        self.agent = load(BOOT / "wg-agent.py", {"WG_AGENT_CONF": str(self.conf)})
        env = mock.patch.dict(os.environ, {"WG_AGENT_CONF": str(self.conf)})
        env.start()
        self.addCleanup(env.stop)
        run = mock.patch.object(self.agent.subprocess, "run", side_effect=AssertionError("started a command"))
        self.run_ = run.start()
        self.addCleanup(run.stop)
        self.agent.report = mock.Mock()

    def write(self, **more):
        self.conf.write_text(json.dumps({"id": "box", "broker_url": "https://hub.example.com", "broker_token": "t", "wg_conf": "/nowhere",
                                         "my_wg_pubkey": "k", "ssh_pubkey": "ssh-ed25519 AAAA me", **more}))

    def test_the_hub_cannot_update_or_command_until_the_owner_says_so(self):
        a = self.agent
        with mock.patch.object(a, "fetch_bytes", side_effect=AssertionError("downloaded")):
            self.assertEqual(a.maybe_update(force=True)["skipped"], "off")
            a.handle_update_signal({"update": {"request_id": "1"}})
        called = []
        with mock.patch.dict(a.REMOTE_ADMIN, {k: (lambda s, k=k: called.append(k)) for k in a.REMOTE_ADMIN}):
            for action in ("deploy_user", "project_deploy", "project_sync"):
                a.handle_remote_admin(action, {action: {"request_id": "7", "allow_remote_admin": True}})
                self.assertFalse(a.report.call_args[0][1]["ok"])
                self.assertEqual(a.report.call_args[0][1]["request_id"], "7")
            self.assertEqual(called, [])
            self.write(allow_remote_admin=True)
            a.handle_remote_admin("deploy_user", {})
            self.assertEqual(called, ["deploy_user"])

    def test_repair_lets_in_only_the_key_it_joined_with(self):
        with mock.patch.object(self.agent, "enable_ssh") as let_in:
            self.agent.handle_repair_signal({"ts": 1, "ssh_pubkey": "ssh-ed25519 BBBB thief"})
            let_in.assert_not_called()
            self.agent.handle_repair_signal({"ts": 2, "ssh_pubkey": "ssh-ed25519 AAAA me"})
            let_in.assert_called_once()

    def test_no_plain_http_and_nothing_strange_from_the_hub(self):
        a = self.agent
        for url, ok in (("https://x.example.com", True), ("http://127.0.0.1:8790", True), ("http://10.77.1.4", True), ("http://x.example.com", False),
                        ("http://10.77.1.4.evil.example", False), ("file:///etc/passwd", False)):
            self.assertEqual(a.safe_url(url), ok, url)
        with self.assertRaises(RuntimeError):
            a.fetch_bytes("http://x.example.com/wg-agent.py")
        good = {"pubkey": "A" * 43 + "=", "mesh_ip": "10.77.1.2", "endpoint": "192.0.2.1:1"}
        self.assertTrue(a.valid_peer(good))
        for bad in ({"mesh_ip": "8.8.8.8"}, {"mesh_ip": "10.77.1.2\n"}, {"endpoint": "192.0.2.1:1\n"}, {"pubkey": "x"}):
            self.assertFalse(a.valid_peer({**good, **bad}), bad)
        with self.assertRaises(RuntimeError):
            a._run_project_command("id", "/", "x; id")                               # used to run as root


class Commands(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        (self.home / ".wg-mesh").mkdir()
        (self.home / ".wg-mesh/agent.json").write_text(json.dumps({"id": "laptop", "broker_url": "https://hub.example.com", "broker_token": "t"}))
        (self.home / ".wg-mesh/admin-token").write_text("a")
        self.env = {"HOME": tmp.name}

    def test_a_login_name_from_another_machine_is_not_an_ssh_option(self):
        mesh = load(BOOT / "mesh", self.env)
        for name in ("-oProxyCommand=id", "a@b", "x;id", "$(id)"):
            with mock.patch.object(mesh, "_known_ssh_user", return_value=name), self.assertRaises(SystemExit):
                mesh._ssh_user("box")
        with mock.patch.object(mesh, "_known_ssh_user", return_value="田中 太郎"):
            self.assertEqual(mesh._ssh_user("box"), "田中 太郎")
        with mock.patch.object(mesh, "http", return_value={"devices": [{"id": "box", "mesh_ip": "-oX"}]}):
            self.assertIsNone(mesh._dev_ip("box"))
        self.assertIn("https", load(BOOT / "mesh", self.env).http("GET", "/x", broker="http://hub.example.com")["error"])

    def test_the_windows_page_is_checked_and_registers_once(self):
        srv = load(HUB / "tools/windows-installer/server.py", self.env)
        calls, lines, codes = [], [], []

        def visit(*said):
            lines.append(" ".join(map(str, said)))
            if "MESH_CODE" not in lines[-1] or codes:
                return
            line = lines[-1]
            code, base = line.split("MESH_CODE='")[1].split("'")[0], line.split("irm ")[1].split("/i.ps1")[0]
            codes.append(code)

            def post(path, **body):
                try:
                    with urllib.request.urlopen(urllib.request.Request(base + path, data=json.dumps(body).encode()), timeout=5) as r:
                        return r.status
                except urllib.error.HTTPError as e:
                    return e.code

            def go():
                time.sleep(0.3)
                key = "A" * 43 + "="
                proof = hmac.new(code.encode(), key.encode(), hashlib.sha256).hexdigest()
                with urllib.request.urlopen(base + "/i.ps1", timeout=5) as r:
                    page = r.read()
                shown = line.split("-ne '")[1].split("'")[0].replace("-", "").lower()
                codes.append((shown == hashlib.sha256(page).hexdigest(), post("/done", user="x"), post("/register", pubkey=key, proof="guess"),
                              post("/register", pubkey=key, proof=proof), post("/register", pubkey=key, proof=proof), post("/i.ps1"),
                              post("/done", host="PC", user="-oProxyCommand=id")))
            threading.Thread(target=go, daemon=True).start()

        with mock.patch.object(srv, "print", visit, create=True), mock.patch.object(srv, "lan_ip", return_value="127.0.0.1"), \
                mock.patch.object(srv, "render", return_value="Write-Host 'x'"), mock.patch.object(srv, "forget_local_pin"), \
                mock.patch.object(srv, "HOME", str(self.home)), mock.patch.object(sys, "argv", ["server.py", "pc", "--port", "0", "--ttl-min", "1"]), \
                mock.patch.object(srv, "broker", side_effect=lambda m, p, b=None, admin=True: calls.append(p) or {"devices": []}):
            with socket.socket() as s:
                s.bind(("127.0.0.1", 0))
                port = str(s.getsockname()[1])
            sys.argv[3] = port
            self.assertEqual(srv.main(), 0, lines)
        self.assertEqual(codes[1], (True, 404, 403, 200, 403, 404, 200))
        self.assertEqual(calls.count("/api/admin/enroll"), 1)
        saved = json.loads((self.home / ".wg-mesh/agent.json").read_text())
        self.assertNotIn("pc", saved.get("ssh_users", {}))

    def test_leaving_is_possible_and_the_dry_run_changes_nothing(self):
        before = sorted(p.name for p in (self.home / ".wg-mesh").iterdir())
        done = subprocess.run(["bash", str(BOOT / "uninstall.sh"), "--dry-run"], env={**os.environ, **self.env}, capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        for word in ("sudoers.d", ".wg-mesh", "nothing was changed"):
            self.assertIn(word, done.stdout)
        self.assertEqual(before, sorted(p.name for p in (self.home / ".wg-mesh").iterdir()))


if __name__ == "__main__":
    unittest.main()
