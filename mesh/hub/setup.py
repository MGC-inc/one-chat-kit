#!/usr/bin/env python3
"""まとめ役（ハブ）の用意。鍵づくり、起動、最初の1台の登録をする。

  python3 setup.py init                     合言葉を2つ作り、設定ファイルに入れる（画面には出さない）
  python3 setup.py run                      ハブを動かす（Node 22.5以上）
  python3 setup.py first <名前> [--hub URL]  この機械を最初の1台にする（鍵はこの機械で作る）
  python3 setup.py show                     設定の項目だけを見る（合言葉は出さない）

設定: ~/.config/one-chat-kit/mesh-hub.json（自分だけが読める）。使える項目は README.md にあります。
"""
import argparse
import json
import os
import secrets
import shutil
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
CONFIG = Path(os.environ.get("ONE_CHAT_KIT_CONFIG") or Path.home() / ".config/one-chat-kit") / "mesh-hub.json"
DATA = Path(os.environ.get("ONE_CHAT_KIT_DATA") or Path.home() / ".local/share/one-chat-kit") / "mesh-hub"
BOOT = HERE / "public/bootstrap"


def private(path, text, mode=0o600):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode), "w") as f:
        f.write(text)


def load():
    if not CONFIG.exists():
        sys.exit("先に setup.py init をしてください。")
    return json.loads(CONFIG.read_text())


def init(_):
    if CONFIG.exists():
        return print(f"もう設定があります: {CONFIG}")
    private(CONFIG, json.dumps({"BROKER_TOKEN": secrets.token_urlsafe(32), "ADMIN_TOKEN": secrets.token_urlsafe(32),
                                "PORT": "8790", "HOST": "127.0.0.1"}, indent=1))
    print(f"作りました: {CONFIG}")


def run(_):
    node = shutil.which("node") or sys.exit("Node がありません。Macなら brew install node で入ります。")
    env = {**os.environ, "DB_PATH": str(DATA / "mesh.db"), "MESH_LOG_DIR": str(DATA / "logs"),
           **{k: str(v) for k, v in load().items()}}
    DATA.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.execve(node, [node, "--no-warnings", str(HERE / "server.cjs")], env)


def call(url, token, body=None):
    req = urllib.request.Request(url, data=json.dumps(body).encode() if body else None,
                                 headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req, timeout=12) as r:
            return json.load(r)
    except (urllib.error.URLError, OSError) as e:
        sys.exit(f"ハブにつながりません（{e}）。別の画面で setup.py run を動かしてください。")


def safe_url(url):
    """合言葉を送ってよい相手か。この機械の中だけは http でよい"""
    u = urllib.parse.urlparse(url)
    return u.scheme == "https" or (u.scheme == "http" and u.hostname in ("127.0.0.1", "localhost", "::1"))


def first(args):
    conf, home = load(), Path.home() / ".wg-mesh"
    if (home / "agent.json").exists():
        sys.exit(f"この機械はもう登録されています: {home}")
    wg = shutil.which("wg") or sys.exit("wg がありません。Macなら brew install wireguard-tools wireguard-go で入ります。")
    hub = (args.hub or f"http://127.0.0.1:{conf.get('PORT', 8790)}").rstrip("/")
    net = conf.get("MESH_NET_PREFIX", "10.77.1")
    if not safe_url(hub):
        sys.exit("--hub は https:// で始まるURLにしてください。http:// では、合言葉が途中で読まれます。")
    if call(f"{hub}/api/status", conf["BROKER_TOKEN"]).get("devices"):
        sys.exit("ハブにはもう機械があります。2台目からは mesh invite <名前> で足します。")
    priv = subprocess.run([wg, "genkey"], capture_output=True, text=True, check=True).stdout.strip()
    pub = subprocess.run([wg, "pubkey"], input=priv, capture_output=True, text=True, check=True).stdout.strip()
    made = call(f"{hub}/api/admin/enroll", conf["ADMIN_TOKEN"], {"id": args.name, "label": args.name, "pubkey": pub, "mesh_ip": f"{net}.1", "wg_port": 51820})
    private(home / "priv.key", priv + "\n")
    private(home / "pub.key", pub + "\n")
    private(home / "admin-token", conf["ADMIN_TOKEN"] + "\n")
    private(home / "wgmm.conf", f"[Interface]\nPrivateKey = {priv}\nAddress = {net}.1/24\nMTU = 1280\nListenPort = 51820\n")
    private(home / "agent.json", json.dumps({
        "id": args.name, "wg_port": 51820, "wg_conf": str(home / "wgmm.conf"), "my_wg_pubkey": pub, "broker_url": hub,
        "broker_token": made["device_token"], "mesh_net": f"{net}.0/24", "hub_dir": str(HERE), "ensure_upnp": args.upnp,
        "interval": 15, "update_interval": 300}, indent=2) + "\n")
    for name in ("wg-agent.py", "install.sh", "uninstall.sh"):
        shutil.copy2(BOOT / name, home / name)
    (Path.home() / "bin").mkdir(exist_ok=True)
    shutil.copy2(BOOT / "mesh", Path.home() / "bin/mesh")
    (Path.home() / "bin/mesh").chmod(0o755)
    print(f"{args.name} を登録しました（{net}.1）。\n次に、管理者の許可が要るので、ご自分で打ってください:  sudo bash {home}/install.sh")


def show(_):
    print("\n".join(f"{k}: {'（隠しています）' if 'TOKEN' in k or 'WEBHOOK' in k else v}" for k, v in load().items()))


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    s = p.add_subparsers(dest="cmd", required=True)
    for name, fn in (("init", init), ("run", run), ("first", first), ("show", show)):
        s.add_parser(name).set_defaults(fn=fn)
    f = s.choices["first"]
    f.add_argument("name")
    f.add_argument("--hub", help="ほかの機械からも見えるハブのURL（https://…）")
    f.add_argument("--upnp", action="store_true", help="家のルーターに、通り道を自動で開けてもらう")
    args = p.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
