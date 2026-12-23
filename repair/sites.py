#!/usr/bin/env python3
"""sites: 持っているサイトを、全部まとめて確かめるCLI

  sites.py own      自分のドメインのサイト（Cloudflareのドメインのつながりも）
  sites.py demos    そのほかの公開中のもの: *.pages.dev、*.vercel.app、*.workers.dev
  sites.py list     全部のサイトと、最後の答え
  sites.py relink HOST   切れてしまった Cloudflare Pages のドメインをつなぎ直し、使えるまで待つ

一覧は Cloudflare と Vercel に聞くので、新しいサイトは自動で加わり、消したものは自動で外れる。どちらも使っていなければ、
設定に書いたサイトだけを見る。設定: ~/.config/one-chat-kit/repair/sites.json
  {"extra": ["example.com"], "left_out": {"old.example.com": "理由"}, "cloudflare_account": "アカウントID", "vercel": true}
Cloudflare のキー（読むだけの権限でよい。relink には Pages の編集権限）は、環境変数 CLOUDFLARE_API_TOKEN で渡す。
Vercel は、環境変数 VERCEL_TOKEN か、vercel のCLIのログインを使う。

落ちている = 答えがない、5xx か 402、前は開いたのに 404/410。401/403 は、鍵のかかったサイトが正しく働いているだけ。
全部よければ 0 で終わる。だめなら FAIL の行に、落ちているサイトを全部書く。
"""
from __future__ import annotations

import fnmatch
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from helper import CONFIG as SETTINGS, DATA as STATE, SHELL  # noqa: E402

CONFIG = SETTINGS / "sites.json"
VERCEL_AUTH = Path.home() / ("Library/Application Support/com.vercel.cli/auth.json" if sys.platform == "darwin" else ".local/share/com.vercel.cli/auth.json")
SHARED = (".pages.dev", ".vercel.app", ".workers.dev")
LINK_BROKEN = ("deactivated", "error", "blocked")
RELIST_S, STALE_S = 6 * 3600, 3 * 86400
UA = "one-chat-kit repair"


def api(url: str, token: str, method: str = "GET") -> dict:
    req = urllib.request.Request(url, method=method, data=b"{}" if method != "GET" else None,
                                 headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def config() -> dict:
    return json.loads(CONFIG.read_text(encoding="utf-8")) if CONFIG.exists() else {}


def cf() -> str:
    return f"https://api.cloudflare.com/client/v4/accounts/{config()['cloudflare_account']}"


def cf_token() -> str:
    return os.environ["CLOUDFLARE_API_TOKEN"]


def cloudflare() -> dict:
    """{host: Pages project, or '' for a worker}"""
    t, out, page = cf_token(), {}, 1
    while True:
        got = api(f"{cf()}/pages/projects?per_page=10&page={page}", t)["result"]
        for p in got:
            out.update({h: p["name"] for h in p.get("domains") or []})
        if len(got) < 10:
            break
        page += 1
    sub = api(f"{cf()}/workers/subdomain", t)["result"]["subdomain"]
    for w in api(f"{cf()}/workers/scripts", t)["result"]:
        if (api(f"{cf()}/workers/scripts/{w['id']}/subdomain", t).get("result") or {}).get("enabled"):
            out[f"{w['id']}.{sub}.workers.dev"] = ""
    out.update({d["hostname"]: "" for d in api(f"{cf()}/workers/domains", t)["result"]})
    return out


def vercel() -> dict:
    def auth() -> dict:
        if os.environ.get("VERCEL_TOKEN"):
            return {"token": os.environ["VERCEL_TOKEN"], "expiresAt": time.time() + 3600}
        return json.loads(VERCEL_AUTH.read_text(encoding="utf-8"))
    a = auth()
    if a.get("expiresAt", 0) < time.time() + 60:      # the CLI renews its own login
        subprocess.run([SHELL, "-lc", "vercel whoami"], capture_output=True, timeout=60)
        a = auth()
    out = {}
    for team in api("https://api.vercel.com/v2/teams", a["token"])["teams"]:
        since = ""
        while True:
            got = api(f"https://api.vercel.com/v9/projects?teamId={team['id']}&limit=100{since}", a["token"])
            for p in got["projects"]:
                alias = ((p.get("targets") or {}).get("production") or {}).get("alias") or []
                shared = [h for h in alias if h.endswith(SHARED)]
                out.update({h: "" for h in alias if h not in shared})
                out.update({h: "" for h in shared[:1]})     # the others are the same site under a longer name
            nxt = (got.get("pagination") or {}).get("next")
            if not nxt:
                break
            since = f"&until={nxt}"
    return out


def asked() -> list:
    """The host companies this person uses, by the settings."""
    conf = config()
    return ([("cloudflare", cloudflare)] if conf.get("cloudflare_account") else []) + ([("vercel", vercel)] if conf.get("vercel") else [])


def relist(st: dict) -> None:
    """Refresh the list, one host company at a time: when one cannot be asked, its last list stays in use."""
    for name, ask in asked():
        try:
            st.setdefault("lists", {})[name] = {"at": time.time(), "hosts": ask()}
        except Exception as e:  # noqa: BLE001
            print(f"{name}: list not refreshed ({type(e).__name__}: {str(e)[:120]})", file=sys.stderr)


def answer(host: str) -> int:
    code = 0
    for wait in (0, 6):
        time.sleep(wait)
        try:
            with urllib.request.urlopen(urllib.request.Request(f"https://{host}/", headers={"user-agent": UA}), timeout=25) as r:
                code = r.status
        except urllib.error.HTTPError as e:
            code = e.code
        except Exception:  # noqa: BLE001
            code = 0
        if code and code < 400:
            break
    return code


def is_down(code: int, was: int | None, own: bool) -> bool:
    """was = the answer this site gave when it was last fine (None: never seen fine)."""
    if was is None and not own:
        return False                                  # a demo that never opened is not an outage
    if code == 0 or code >= 500 or code == 402:
        return True
    return code in (404, 410) and (was is None or was < 400)


def hosts(st: dict, conf: dict, own: bool) -> dict:
    out = {h: p for li in reversed(list(st.get("lists", {}).values())) for h, p in li["hosts"].items()}
    out.update({h: out.get(h, "") for h in conf.get("extra", [])})
    # A domain that opened before stays watched even if its project lost it: that is an outage, not a deletion.
    out.update({h: "" for h in st.get("fine", {}) if h not in out and not h.endswith(SHARED)})
    skip = list(conf.get("left_out", {}))
    return {h: p for h, p in sorted(out.items())
            if h.endswith(SHARED) != own and not any(fnmatch.fnmatch(h, s) for s in skip)}


def links(found: dict) -> dict:
    """{host: status} for Pages domains Cloudflare has switched off."""
    t, out = cf_token(), {}
    for project in sorted({p for p in found.values() if p}):
        for d in api(f"{cf()}/pages/projects/{project}/domains", t)["result"]:
            if d["name"] in found and d["status"] in LINK_BROKEN:
                out[d["name"]] = d["status"]
    return out


def check(own: bool) -> int:
    ledger = STATE / ("sites-own.json" if own else "sites-demos.json")
    st = json.loads(ledger.read_text(encoding="utf-8")) if ledger.exists() else {}
    conf, hosted = config(), bool(asked())
    fine, last = st.setdefault("fine", {}), st.setdefault("last", {})

    def age() -> float:
        return time.time() - min([li["at"] for li in st.get("lists", {}).values()] or [0])

    def sweep() -> list[tuple[str, int]]:
        found = hosts(st, conf, own)
        with ThreadPoolExecutor(12) as pool:
            codes = dict(zip(found, pool.map(answer, found)))
        last.clear()
        last.update(codes)
        bad = [(h, c) for h, c in codes.items() if is_down(c, fine.get(h), own)]
        fine.update({h: c for h, c in codes.items()
                     if h not in dict(bad) and c and c < 500 and c != 402 and not (c in (404, 410) and h in fine)})
        return bad

    if hosted and (len(st.get("lists", {})) < len(asked()) or age() > RELIST_S):
        relist(st)
    down = sweep()
    if hosted and down and not own and age() > 600:               # deleted on purpose since the last list?
        relist(st)
        down = sweep()
    said = [f"{h}（{'応答なし' if not c else f'HTTP {c}'}）" for h, c in down]
    if own and conf.get("cloudflare_account"):
        try:
            said += [f"{h}（Cloudflareのドメイン接続が {s}）" for h, s in links(hosts(st, conf, True)).items()]
        except Exception as e:  # noqa: BLE001
            print(f"links not read: {type(e).__name__}: {str(e)[:120]}", file=sys.stderr)
    if hosted and own and age() > STALE_S:
        said.append("サイト一覧を3日以上更新できていない（CloudflareかVercelのログイン）")
    tmp = ledger.with_suffix(".tmp")
    tmp.parent.mkdir(parents=True, exist_ok=True)
    tmp.write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(ledger)
    if said:
        print(f"FAIL {len(said)}件: " + "、".join(said))
        return 1
    print(f"ok {len(last)} sites")
    return 0


def relink(host: str) -> int:
    t = cf_token()
    project = cloudflare().get(host)
    if not project:
        print(f"{host} is not a Cloudflare Pages domain of ours")
        return 2
    url = f"{cf()}/pages/projects/{project}/domains/{host}"
    api(url, t, "PATCH")
    for _ in range(30):
        time.sleep(10)
        status = api(url, t)["result"]["status"]
        print(host, status, flush=True)
        if status == "active":
            return 0
    return 1


def show() -> int:
    for f in ("sites-own.json", "sites-demos.json"):
        st = json.loads((STATE / f).read_text(encoding="utf-8")) if (STATE / f).exists() else {}
        for h, c in st.get("last", {}).items():
            print(f"{c or '---'}  {h}" + ("" if h in st["fine"] else "   (never opened)"))
    return 0


if __name__ == "__main__":
    a = sys.argv[1:]
    if a in (["own"], ["demos"]):
        sys.exit(check(a[0] == "own"))
    if a == ["list"]:
        sys.exit(show())
    if len(a) == 2 and a[0] == "relink":
        sys.exit(relink(a[1]))
    print(__doc__)
    sys.exit(2)
