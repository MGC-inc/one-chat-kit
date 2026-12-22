#!/usr/bin/env python3
"""secret: パスワードを、AIにも画面にも見せずに作って使うCLI（Mac）

パスワードは Mac のキーチェーンに入れる。AIが知るのは「どのサイトの、どの名前か」だけ。

  secret.py new shop-admin tanaka                          強いパスワードを作ってしまう
  secret.py run shop-admin SHOP_PASSWORD -- ./login.sh     そのCLIにだけ渡す。出力に混ざったら伏せる
  secret.py list
"""
import json
import os
import re
import secrets
import string
import subprocess
import sys
from pathlib import Path

BOOK = Path(os.environ.get("ONE_CHAT_KIT_DATA", Path.home() / ".local/share/one-chat-kit")) / "secrets.json"   # 名前だけ。中身は入れない
SERVICE = "one-chat-kit:"


def book():
    return json.loads(BOOK.read_text(encoding="utf-8")) if BOOK.exists() else {}


def new(site, user):
    if not re.fullmatch(r"[\w.-]+", site) or not re.fullmatch(r"[\w.@+-]+", user):
        raise SystemExit("サイトとユーザー名に使えない文字があります")
    if site in book():
        raise SystemExit(f"{site} はもうあります")
    letters = string.ascii_letters + string.digits + "-_"
    password = "".join(secrets.choice(letters) for _ in range(28))
    # 命令の文字として渡すと、ほかのプログラムから見えてしまう。入力として渡す
    subprocess.run(["security", "-i"], input=f'add-generic-password -s "{SERVICE}{site}" -a "{user}" -w "{password}"\n', text=True, check=True, capture_output=True)
    if read(site) != password:
        raise SystemExit("キーチェーンに入れられませんでした")
    BOOK.parent.mkdir(parents=True, exist_ok=True)
    BOOK.write_text(json.dumps({**book(), site: user}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"{site}（{user}）のパスワードを作り、キーチェーンに入れました")


def read(site):
    done = subprocess.run(["security", "find-generic-password", "-s", SERVICE + site, "-w"], capture_output=True, text=True)
    if done.returncode:
        raise SystemExit(f"{site} のパスワードはありません")
    return done.stdout.rstrip("\n")


def run(site, variable, command):
    password = read(site)
    done = subprocess.run(command, env={**os.environ, variable: password}, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    print(done.stdout.replace(password, "［伏せ字］"), end="")
    return done.returncode


if __name__ == "__main__":
    a = sys.argv[1:]
    if a[:1] == ["new"] and len(a) == 3:
        new(a[1], a[2])
    elif a[:1] == ["run"] and len(a) > 4 and a[3] == "--":
        sys.exit(run(a[1], a[2], a[4:]))
    elif a == ["list"]:
        print("\n".join(f"{site}\t{user}" for site, user in book().items()) or "まだありません")
    else:
        print(__doc__)
