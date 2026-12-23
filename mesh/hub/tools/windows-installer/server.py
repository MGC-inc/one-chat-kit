#!/usr/bin/env python3
"""One-shot installer server for adding a Windows PC to the mesh.   Usage: mesh windows <name> [--port N] [--ttl-min N]

Run on the admin Mac. It serves a generated PowerShell installer once, the PC generates its own WireGuard key
(no private key travels), POSTs only the public key to /register, and this server enrolls it with the broker
(admin token never leaves the Mac), links it to this Mac (and the always-on hub device, if set) and clears stale key pins.
Every step is in installer.ps1.tpl (tunnel, SSH, power, Claude rc, watchdog).
"""
import base64, hashlib, hmac, json, os, re, secrets, socket, subprocess, sys, threading, time, urllib.parse, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
HOME = os.path.expanduser("~")
CONF = json.load(open(f"{HOME}/.wg-mesh/agent.json"))
BROKER = CONF["broker_url"].rstrip("/")
ADMIN = open(f"{HOME}/.wg-mesh/admin-token").read().strip()
MY_ID = CONF["id"]
HUB = CONF.get("hub_device") or ""   # optional: an always-on mesh device with a fixed public address
NET = CONF.get("mesh_net", "10.77.1.0/24")
PINS = f"{HOME}/.wg-mesh/peer-pins.json"


def broker(method, path, body=None, admin=True):
    tok = ADMIN if admin else CONF["broker_token"]
    if not BROKER.startswith("https://") and urllib.parse.urlparse(BROKER).hostname not in ("127.0.0.1", "localhost", "::1"):
        raise RuntimeError("hub address must be https")
    req = urllib.request.Request(f"{BROKER}{path}",
                                 data=json.dumps(body).encode() if body is not None else None, method=method,
                                 headers={"Content-Type": "application/json", "User-Agent": "mesh-cli", "Authorization": f"Bearer {tok}"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read().decode())


def sh(cmd):
    return subprocess.run(cmd, shell=True, capture_output=True, text=True).stdout.strip()


def lan_ip():
    return sh("ipconfig getifaddr en0") or sh("ipconfig getifaddr en1")


def forget_local_pin(name):
    try:
        pins = json.load(open(PINS))
        if pins.pop(name, None) is not None:
            json.dump(pins, open(PINS, "w"))
            return True
    except Exception:
        pass
    return False


def forget_hub_pin(name):
    """The hub device pins the first key it sees per device; a re-install makes a new key, so drop the old pin."""
    if not HUB:
        return ""
    code = ("import json;p='/etc/wg-mesh/peer-pins.json';d=json.load(open(p));"
            f"print(d.pop('{name}',None));json.dump(d,open(p,'w'))")
    b64 = base64.b64encode(code.encode()).decode()
    return sh(f"mesh ssh {HUB} \"echo {b64} | base64 -d | sudo python3 -\"")


def render(name, mesh_ip, wg_port, base):
    devices = broker("GET", "/api/admin/devices").get("devices", [])
    hub = next((d for d in devices if d["id"] == HUB), None)
    hub_peer = f"""[Peer]
PublicKey = {hub["pubkey"]}
Endpoint = {hub["endpoint"]}
AllowedIPs = {NET}
PersistentKeepalive = 25
""" if hub and hub.get("endpoint") else ""
    mac_pub = open(f"{HOME}/.wg-mesh/pub.key").read().strip()
    mac_host = (sh("scutil --get LocalHostName") or sh("hostname -s")) + ".local"
    mac_port = CONF.get("wg_port", 51820)
    vals = {
        "NAME": name, "MESH_IP": mesh_ip, "WG_PORT": str(wg_port),
        "HUB_PEER": hub_peer, "MESH_NET": NET,
        "MAC_PUB": mac_pub, "MAC_LAN_ENDPOINT": f"{lan_ip()}:{mac_port}", "MAC_MESH_IP": next(
            d["mesh_ip"] for d in devices if d["id"] == MY_ID),
        "MAC_HOST_LOCAL": mac_host, "SSH_PUBKEY": open(f"{HOME}/.ssh/id_ed25519.pub").read().strip(),
        "BASE": base,
    }
    def fill(t):
        for k, v in vals.items():
            t = t.replace(f"@@{k}@@", v)
        left = [x for x in re.findall(r"@@[A-Z_]+@@", t) if x != "@@CLAUDE_PATH@@"]  # filled on the PC
        return t, left
    wd, _ = fill(open(f"{HERE}/payload/mesh-watchdog.ps1").read())
    crc = open(f"{HERE}/payload/claude-rc.ps1").read().replace("@@NAME@@", name)  # @@CLAUDE_PATH@@ filled on the PC
    vals["WATCHDOG_B64"] = base64.b64encode(wd.encode()).decode()
    vals["CLAUDERC_B64"] = base64.b64encode(crc.encode()).decode()
    out, left = fill(open(f"{HERE}/installer.ps1.tpl").read())
    assert not left, f"unfilled placeholders: {left}"
    assert out.isascii(), "installer must be ASCII"
    return out


def main():
    a = sys.argv[1:]
    if not a or a[0].startswith("-"):
        print("usage: mesh windows <name> [--port N] [--ttl-min N]"); return 2
    name = a[0]
    port = int(a[a.index("--port") + 1]) if "--port" in a else 8140
    ttl = int(a[a.index("--ttl-min") + 1]) if "--ttl-min" in a else 45
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,30}", name):
        print("name must be lowercase letters, digits, dashes"); return 2

    devices = broker("GET", "/api/admin/devices").get("devices", [])
    existing = next((d for d in devices if d["id"] == name), None)
    if existing:
        mesh_ip, wg_port = existing["mesh_ip"], 51821
    else:
        used = {int(d["mesh_ip"].split(".")[-1]) for d in devices if d.get("mesh_ip")}
        n = 1
        while n in used or n == 254:
            n += 1
        mesh_ip, wg_port = f"{NET.rsplit('.', 1)[0]}.{n}", 51821
    token = secrets.token_urlsafe(18)
    ip = lan_ip()
    base = f"http://{ip}:{port}/{token}"
    if not ip:
        print("no Wi-Fi/LAN address on this Mac; connect it to the same network as the PC"); return 1
    state = {"registered": False, "done": False}
    # The page travels over plain http inside the house. The pasted line carries what the network never sees: the page's
    # fingerprint (a changed page is not run) and a code that signs the PC's key (nobody else can register).
    code = secrets.token_urlsafe(18)
    page = render(name, mesh_ip, wg_port, base)
    line = (f"$env:MESH_CODE='{code}'; $s=irm {base}/i.ps1; "
            "if([BitConverter]::ToString([Security.Cryptography.SHA256]::Create().ComputeHash([Text.Encoding]::ASCII.GetBytes($s))) "
            f"-ne '{'-'.join(hashlib.sha256(page.encode()).hexdigest()[i:i + 2] for i in range(0, 64, 2)).upper()}')"
            "{throw 'installer was changed on the way'}; iex $s")

    class H(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            print("  [%s] %s" % (self.address_string(), fmt % args))

        def _send(self, code, body, ctype="text/plain; charset=utf-8"):
            data = body.encode() if isinstance(body, str) else body
            self.send_response(code); self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data)

        def do_GET(self):
            if self.path == f"/{token}/i.ps1" and not state["registered"]:
                self._send(200, page)
            else:
                self._send(404, "not found")

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            if not 0 <= n <= 65536 or not self.path.startswith(f"/{token}/"):
                return self._send(404, "not found")
            try:
                body = json.loads(self.rfile.read(n) or b"{}")
            except Exception:
                return self._send(400, json.dumps({"ok": False, "error": "bad json"}), "application/json")
            if self.path == f"/{token}/register":
                pub = str(body.get("pubkey", ""))
                if not re.fullmatch(r"[A-Za-z0-9+/]{43}=", pub):
                    return self._send(400, json.dumps({"ok": False, "error": "bad pubkey"}), "application/json")
                want = hmac.new(code.encode(), pub.encode(), hashlib.sha256).hexdigest()
                if state["registered"] or not hmac.compare_digest(want.encode(), str(body.get("proof", "")).encode()):
                    return self._send(403, json.dumps({"ok": False, "error": "already used, or not the pasted line"}), "application/json")
                try:
                    old = existing["pubkey"] if existing else None
                    if old and old != pub:
                        print("  re-install with a new key: clearing old pins")
                        forget_hub_pin(name)
                    forget_local_pin(name)
                    r = broker("POST", "/api/admin/enroll", {
                        "id": name, "label": name, "pubkey": pub, "mesh_ip": mesh_ip, "wg_port": wg_port,
                        "network": {"ensure_upnp": False, "upnp_interval": 900}})
                    if r.get("error"):
                        raise RuntimeError(r["error"])
                    for s, d in ((MY_ID, name), (name, MY_ID), *(((HUB, name), (name, HUB)) if HUB else ())):
                        broker("POST", "/api/admin/link", {"src": s, "dst": d})
                    state["registered"] = True
                    print(f"  enrolled {name} {mesh_ip} {pub[:12]}...")
                    self._send(200, json.dumps({"ok": True}), "application/json")
                except Exception as e:
                    print("  register failed:", e)
                    self._send(500, json.dumps({"ok": False, "error": str(e)}), "application/json")
            elif self.path == f"/{token}/done" and state["registered"] and not state["done"]:
                # These two are used later in ssh commands on this Mac.
                body["user"] = str(body.get("user") or "") if re.fullmatch(r"\w[\w. -]{0,63}", str(body.get("user") or "")) else ""
                body["host"] = re.sub(r"[^\w.-]", "", str(body.get("host") or ""))[:64]
                print("\n  installer report from", body.get("host"))
                for k, v in (body.get("results") or {}).items():
                    print(f"    {k:60s} {v}")
                state["done"] = True
                try:   # remember how to reach it: status/menu judge agentless devices by TCP 22, login = this user
                    c = json.load(open(f"{HOME}/.wg-mesh/agent.json"))
                    if body.get("user"):
                        c.setdefault("ssh_users", {})[name] = body["user"]
                    c.setdefault("static_devices", {})[name] = {"host": body.get("host") or name, "port": 22,
                                                               "os": "windows", "ip": mesh_ip}
                    json.dump(c, open(f"{HOME}/.wg-mesh/agent.json", "w"), indent=2)
                    print(f"  saved {name} in agent.json (ssh user {body.get('user')})")
                except Exception as e:
                    print("  could not update agent.json:", e)
                self._send(200, json.dumps({"ok": True}), "application/json")
            else:
                self._send(404, "not found")

    srv = ThreadingHTTPServer((ip, port), H)      # this network only, never every interface
    print(f"Installer for '{name}' ({mesh_ip}) is being served for {ttl} min, once. On the Windows PC,")
    print("open PowerShell as ADMINISTRATOR (right-click Start > Terminal (Admin)) and paste:\n")
    print(f"  {line}\n")
    print("(add  $env:MESH_DRYRUN=1;  in front to preview without changing anything)")
    print("Waiting... Ctrl+C to cancel.\n")
    deadline = time.time() + ttl * 60
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        while time.time() < deadline and not state["done"]:
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    srv.shutdown()
    print("\nfinished." if state["done"] else "\nstopped (installer did not finish).")
    if state["done"]:
        print(f"Try:  mesh ssh {name}")
    return 0 if state["done"] else 1


if __name__ == "__main__":
    sys.exit(main())
