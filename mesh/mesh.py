#!/usr/bin/env python3
"""家や会社のパソコンを、自分だけの網でつなぐCLI。画面のないMac miniなどに、24時間の仕事を任せるためのもの。

  python3 mesh.py init mini --endpoint home.example.com:51820   まとめ役になる1台を決める
  python3 mesh.py add laptop                                    つなぐ機械を足す（鍵もここで作る）
  python3 mesh.py remove laptop                                 機械を外す（なくした、手放したとき）
  python3 mesh.py conf laptop                                   その機械に入れる設定ファイルを書き出す
  python3 mesh.py status                                        どれが起きているか
  python3 mesh.py run mini "uptime"                             離れた機械で、命令を一つ動かす
  python3 mesh.py always backup "python3 ~/backup.py" --every 900   このMacで、15分おきに動かし続ける
  python3 mesh.py always backup --stop                          それをやめる

つなぐ部分は WireGuard（無料で公開されている、暗号化した通信の仕組み）です。必要なもの: wireguard-tools、離れた機械のSSH。
鍵と一覧は ~/.config/one-chat-kit/mesh.json だけに置き、自分しか読めない設定にします。人に見せたり、GitHubに上げたりしないでください。
"""
import argparse
import ipaddress
import json
import os
import plistlib
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

FILE = Path.home() / ".config" / "one-chat-kit" / "mesh.json"
NET = ipaddress.ip_network("10.77.0.0/24")
AGENTS = Path.home() / "Library" / "LaunchAgents"
NAME = re.compile(r"[a-z][a-z0-9-]{0,30}")


def private_write(path, text):
    """自分だけが読めるファイルとして書く"""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
        f.write(text)


def load():
    if not FILE.exists():
        sys.exit("まだ網がありません。先に init でまとめ役を決めてください。")
    return json.loads(FILE.read_text())


def wg(*args, given=None):
    try:
        return subprocess.run(["wg", *args], input=given, capture_output=True, text=True, check=True).stdout.strip()
    except FileNotFoundError:
        sys.exit("wg がありません。Macなら brew install wireguard-tools で入ります。")


def device(mesh, name):
    if name not in mesh["devices"]:
        sys.exit(f"{name} はありません。今あるのは: {'、'.join(mesh['devices'])}")
    return mesh["devices"][name]


def new_device(mesh, name, user):
    if not NAME.fullmatch(name):
        sys.exit("名前は、英小文字と数字とハイフンで書いてください。")
    if name in mesh["devices"]:
        sys.exit(f"{name} はもうあります。")
    used = {d["ip"] for d in mesh["devices"].values()}
    key = wg("genkey")
    mesh["devices"][name] = {"ip": next(str(ip) for ip in NET.hosts() if str(ip) not in used), "key": key, "public": wg("pubkey", given=key), "user": user}


def conf(mesh, name):
    """WireGuardのアプリや wg-quick が読む設定。まとめ役は全員を知り、ほかの機械はまとめ役だけを知る"""
    me, hub = device(mesh, name), mesh["hub"]
    out = ["[Interface]", f"PrivateKey = {me['key']}", f"Address = {me['ip']}/24"]
    if name == hub:
        out.append(f"ListenPort = {mesh['endpoint'].rsplit(':', 1)[1]}")
        for other, d in mesh["devices"].items():
            if other != hub:
                out += ["", f"# {other}", "[Peer]", f"PublicKey = {d['public']}", f"AllowedIPs = {d['ip']}/32"]
    else:
        out += ["", f"# {hub}", "[Peer]", f"PublicKey = {device(mesh, hub)['public']}", f"Endpoint = {mesh['endpoint']}", f"AllowedIPs = {NET}", "PersistentKeepalive = 25"]
    return "\n".join(out) + "\n"


def awake(ip):
    wait = ["-W", "1500"] if sys.platform == "darwin" else ["-W", "2"]
    return subprocess.run(["ping", "-c", "1", *wait, ip], capture_output=True).returncode == 0


def job(name, command, every):
    """launchd（Macに元からある、決めた時間に動かす係）に渡す内容。止まっても、再起動しても、また動く"""
    log = str(Path.home() / "Library" / "Logs" / f"{name}.log")
    return {"Label": f"one-chat-kit.{name}", "ProgramArguments": ["/bin/zsh", "-lc", command], "RunAtLoad": True, "StandardOutPath": log, "StandardErrorPath": log,
            **({"StartInterval": every} if every else {"KeepAlive": True, "ThrottleInterval": 30})}


def always(a):
    if sys.platform != "darwin":
        sys.exit("always はMac専用です。Linuxでは systemd か cron を使ってください。")
    if not NAME.fullmatch(a.name):
        sys.exit("名前は、英小文字と数字とハイフンで書いてください。")
    path, me = AGENTS / f"one-chat-kit.{a.name}.plist", f"gui/{os.getuid()}"
    if a.stop:
        subprocess.run(["launchctl", "bootout", f"{me}/one-chat-kit.{a.name}"], capture_output=True)
        path.unlink(missing_ok=True)
        return print(f"止めました: {a.name}")
    if not a.command:
        sys.exit("動かす命令を書いてください。")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(plistlib.dumps(job(a.name, a.command, a.every)))
    subprocess.run(["launchctl", "bootout", f"{me}/one-chat-kit.{a.name}"], capture_output=True)
    subprocess.run(["launchctl", "bootstrap", me, str(path)], check=True)
    print(f"動かし始めました: {a.name}（{f'{a.every}秒おき' if a.every else '止まったら自動でまた動きます'}）\n記録: ~/Library/Logs/{a.name}.log")


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    s = p.add_subparsers(dest="do", required=True)
    c = s.add_parser("init"); c.add_argument("name"); c.add_argument("--endpoint", required=True, help="外から届く住所とポート。例 home.example.com:51820"); c.add_argument("--user", default=os.environ.get("USER", ""))
    c = s.add_parser("add"); c.add_argument("name"); c.add_argument("--user", default=os.environ.get("USER", ""), help="その機械に入るときの名前")
    c = s.add_parser("conf"); c.add_argument("name"); c.add_argument("--out", default=".")
    c = s.add_parser("remove"); c.add_argument("name")
    s.add_parser("status")
    c = s.add_parser("run"); c.add_argument("name"); c.add_argument("command")
    c = s.add_parser("always"); c.add_argument("name"); c.add_argument("command", nargs="?"); c.add_argument("--every", type=int, default=0, help="何秒おきか。書かなければ動かし続ける"); c.add_argument("--stop", action="store_true")
    a = p.parse_args(argv)
    if a.do == "always":
        return always(a)
    if a.do == "init":
        if FILE.exists():
            sys.exit(f"もう網があります: {FILE}")
        if not re.fullmatch(r"[A-Za-z0-9.-]+:\d{2,5}", a.endpoint):
            sys.exit("--endpoint は 住所:ポート の形で書いてください。")
        mesh = {"hub": a.name, "endpoint": a.endpoint, "devices": {}}
    else:
        mesh = load()
    if a.do in ("init", "add"):
        new_device(mesh, a.name, a.user)
        private_write(FILE, json.dumps(mesh, indent=1))
        print(f"{a.name}: {mesh['devices'][a.name]['ip']}")
        if a.do == "add":
            print(f"次に: conf {a.name} と conf {mesh['hub']} を書き出し、それぞれの機械に入れ直します。")
    elif a.do == "remove":
        device(mesh, a.name)
        if a.name == mesh["hub"]:
            sys.exit("まとめ役は外せません。網ごとやめるときは README の「やめるとき」を見てください。")
        del mesh["devices"][a.name]
        private_write(FILE, json.dumps(mesh, indent=1))
        print(f"{a.name} を外しました。まだつながります。次に conf {mesh['hub']} を書き出してまとめ役に入れ直すと、入れなくなります。")
    elif a.do == "conf":
        out = Path(a.out).expanduser() / f"{a.name}.conf"
        private_write(out, conf(mesh, a.name))
        print(f"{out}\n中に秘密の鍵が入っています。その機械に入れたら、このファイルは消してください。")
    elif a.do == "status":
        with ThreadPoolExecutor(16) as pool:
            for (name, d), up in zip(mesh["devices"].items(), pool.map(lambda d: awake(d["ip"]), mesh["devices"].values())):
                print(f"{'起きている' if up else '返事がない'}  {name}  {d['ip']}{'  （まとめ役）' if name == mesh['hub'] else ''}")
    elif a.do == "run":
        d = device(mesh, a.name)
        sys.exit(subprocess.run(["ssh", "-o", "ConnectTimeout=8", "--", f"{d['user']}@{d['ip']}" if d["user"] else d["ip"], a.command]).returncode)


if __name__ == "__main__":
    main()
