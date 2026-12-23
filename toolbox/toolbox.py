#!/usr/bin/env python3
"""toolbox: 使えるCLIの一覧を、全部のチャットにつなぐCLI

一覧の元は1か所だけ（~/.config/one-chat-kit/registry.json。このキットのCLIは tools.json）。
Claude と Codex には「困ったらここを探して」という短い案内だけを渡す。一覧の中身を毎回読ませないのが大事なところ。

  toolbox.py find 会話         言葉に合うCLI、スキル、仕事の仕組み、担当AIだけを出す
  toolbox.py add --name mitsumori --what "見積書を作る" --when "見積もりを頼まれたとき" --run "python3 ~/bin/mitsumori.py"
  toolbox.py link              案内を Claude と Codex の設定に足す（元のファイルは .before-kit に残す）
  toolbox.py weight            毎回読み込まれている説明の重さを量る
  toolbox.py hook on           頼みごとのたびに、合う道具と担当を自動で知らせる
  toolbox.py main kosei --words 見積書,請求書    その言葉が出たら、担当AI kosei を名指しする
  toolbox.py sync              一覧の説明書（SYSTEMS.md と TOOLS.md）を作り直す
  toolbox.py audit             一覧にないCLIやMCPを見つける

ここは入口だけ。中身は agent_infra.py（一覧、説明書、点検）、account_hooks.py（フックを入れる）、
lookup_hook.py（知らせる）、meta_agents.py（担当AI）にある。
"""
import argparse
import json
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent / "recall")]

import account_hooks  # noqa: E402
import agent_infra as infra  # noqa: E402
import meta_agents  # noqa: E402
from kit_config import CLAUDE_HOME, CODEX_HOME, REGISTRY_PATH, read_data  # noqa: E402

GUIDES = [CLAUDE_HOME / "CLAUDE.md", CODEX_HOME / "AGENTS.md"]
MARK = "<!-- one-chat-kit -->"
HEAVY = 8000   # 文字。これを超えたら減らすことを勧める（目安であって、公式の上限ではない）
HOOK_ID = "one-chat-kit-lookup"
HOOK = f"python3 {shlex.quote(str(HERE / 'lookup_hook.py'))}"
# agent_infra.py にそのまま渡すもの。使い方は toolbox.py <名前> --help
PASS = {
    "sync": "一覧から SYSTEMS.md と TOOLS.md を作る（--apply-configs で MCP とフックも各アプリに入れる。--bridge で共通の案内も入れる）",
    "validate": "一覧の書きまちがいと、なくなったファイルを見つける",
    "audit": "一覧にないCLI、フォルダ、MCPを見つける",
    "register-tool": "CLIを細かい項目まで書いて足す",
    "register-repo": "仕事のフォルダ（リポジトリ）を足す",
    "register-mcp": "MCPを足す（--status active にすると sync --apply-configs で各アプリに入る）",
    "register-hook": "フックを足す",
    "apply-hooks": "一覧のフックを、Claude と Codex の設定に入れ直す",
    "backup": "Claude、Codex、このキットの設定を写しておく（会話とログイン情報は入れない）",
    "restore": "写しから戻す（--apply を付けるまでは、見せるだけ）",
}


def note():
    return (f"\n{MARK}\n使えるCLIがあるか分からないときは `python3 {HERE / 'toolbox.py'} find <言葉>` で探す。"
            f"前にした仕事を頼まれたら、始める前に `python3 {HERE.parent / 'recall/recall.py'} search <言葉>` で前回のやり方を確かめる。\n")


def loaded(path, seen):
    """設定ファイルと、そこから @ で読み込まれるファイル"""
    path = path.expanduser().resolve()
    if path in seen or not path.is_file():
        return
    seen.append(path)
    for name in re.findall(r"^@(\S+)", path.read_text(encoding="utf-8", errors="ignore"), re.M):
        target = Path(name).expanduser()
        loaded(target if target.is_absolute() else path.parent / target, seen)


def words_in(value):
    """一覧の1件の中の言葉を全部"""
    if isinstance(value, dict):
        return " ".join(words_in(v) for k, v in value.items() if k != "env")
    return " ".join(map(words_in, value)) if isinstance(value, list) else str(value)


def find(word):
    registry, low = infra.load_registry(), word.lower().split()
    for section, kind in (("tools", ""), ("skills", "スキル"), ("systems", "仕組み"), ("workflows", "手順"), ("mcp_servers", "MCP"), ("repos", "フォルダ")):
        for entry in infra.active_entries(registry, section):
            if all(w in words_in(entry).lower() for w in low):
                name = entry.get("command") if section == "tools" else (entry.get("names") or [entry.get("name")])[0]
                when = entry.get("use_when") or entry.get("intent_keywords") or []
                run = entry.get("usage") or entry.get("path") or entry.get("repo_path") or entry.get("command") or ""
                yield (f"{f'[{kind}] ' if kind else ''}{name or entry['id']}: {entry.get('summary') or entry.get('description') or entry.get('role') or ''}\n"
                       f"  使うとき: {'、'.join(map(str, when))}\n  {str(run).replace('{kit}', str(HERE.parent))}")
    for slug, _, manifest in meta_agents.discover(registry):
        if all(w in words_in(manifest).lower() for w in low):
            yield f"[担当AI] {slug}: {manifest.get('purpose') or manifest.get('name') or ''}\n  {meta_agents.TOOLBOX} load {slug}"


def split(value):
    return [word.strip() for word in re.split(r"[,、]", value or "") if word.strip()]


def add(args):
    data = read_data(REGISTRY_PATH)
    more = {key: value for key, value in (("words", split(args.words)), ("aliases", split(args.alias))) if value}
    data["tools"] = [t for t in data.get("tools") or [] if t.get("id") != args.name] + [infra.short_entry(args.name, args.what, args.when, args.run, **more)]
    infra.save_registry(data)
    index(quiet=True)
    print(f"{args.name} を足しました。どのチャットからも見つかります")


def index(quiet=False):
    """フックが毎回読む、小さな一覧を作り直す"""
    registry = infra.load_registry()
    built = meta_agents.build_index(meta_agents.discover(registry), registry["tools"])
    problems = meta_agents.index_issues(built)
    for slug, dest, manifest in meta_agents.discover(registry):
        problems += [f"{slug}: {issue}" for issue in meta_agents.validate_meta(manifest, dest)]
    meta_agents.write_index(built)
    if not quiet:
        print("\n".join([*problems, f"主担当 {len(built['agents'])}人、言葉で知らせるCLI {len(built['tools'])}個"]))
    return 1 if problems else 0


def main_agent(args):
    known = {slug: (dest, manifest) for slug, dest, manifest in meta_agents.discover(infra.load_registry())}
    if args.name not in known:
        raise SystemExit(f"{args.name} はいません。toolbox.py agents で確かめてください")
    data = read_data(REGISTRY_PATH)
    chosen = data.setdefault("main_agents", {})
    if args.off:
        chosen[args.name] = {**(chosen.get(args.name) or {}), "enabled": False}
        message = f"{args.name} を主担当から外しました"
    else:
        if not args.words and not args.cwd:
            raise SystemExit("--words（出てきたら名指しする言葉）か --cwd（仕事のフォルダ）を書いてください")
        dest, manifest = known[args.name]
        block = {"enabled": True, "kind": args.kind, "summary": (args.summary or manifest.get("purpose") or args.name)[:80], "cwd": args.cwd or [], "words": split(args.words)}
        load = [f"{args.name}.md"] if dest == meta_agents.PEOPLE else ["AGENT.md"]
        problems = meta_agents.validate_meta({"meta": {"load": load, **block}}, dest)
        if problems:
            raise SystemExit("\n".join(problems))
        chosen[args.name] = block
        message = f"{args.name} を主担当にしました。合う頼みごとで名指しされます（toolbox.py hook on のとき）"
    infra.save_registry(data)
    index(quiet=True)
    print(message)


def load(args):
    found = {slug: (dest, manifest) for slug, dest, manifest in meta_agents.discover(infra.load_registry())}
    if args.name not in found:
        raise SystemExit(f"{args.name} はいません。toolbox.py agents で確かめてください")
    session = args.session or meta_agents.current_session()
    dest, manifest = found[args.name]
    if manifest.get("extends"):    # 親の担当から引き継ぐ担当は、experts のほうが組み立てる
        command = [sys.executable, str(HERE.parent / "experts" / "expert.py"), "load", args.name]
        return subprocess.run(command + (["--session", session] if session else [])).returncode
    if dest == meta_agents.PEOPLE and not isinstance(manifest.get("meta"), dict):
        manifest = {**manifest, "meta": {"enabled": True, "load": [f"{args.name}.md"]}}
    print(meta_agents.compose_load(args.name, manifest, dest))
    if session:
        meta_agents.write_receipt(session, args.name)


def none(args):
    session = args.session or meta_agents.current_session()
    if not session:
        raise SystemExit("チャットの番号が分かりません。--session <番号> を付けてください")
    meta_agents.write_receipt(session, None, args.reason)
    print("記録しました。このチャットでは、もう担当をすすめません")


def hook(args):
    registry, done = infra.load_registry(), []
    if args.state == "on":
        entry = {"id": HOOK_ID, "status": "active", "command": HOOK, "description": "合う道具と担当を、頼みごとのたびに知らせる",
                 "claude": {"event": "UserPromptSubmit", "timeout": 10}, "codex": {"event": "UserPromptSubmit", "timeout": 10},
                 "agy": {"event": "PreInvocation", "claude_event": "UserPromptSubmit", "timeout": 30}}
        only = {"hooks": [entry]}
        index(quiet=True)
        for provider in ("claude", "codex", "agy"):
            groups = account_hooks.desired_agy_hooks(only) if provider == "agy" else account_hooks.desired_groups(only, provider)
            for home in account_hooks.account_homes(provider, registry):
                account_hooks.install_home(home, provider, groups)
                done.append(f"入れました: {home}")
        done.append("Codex は、次に開いたとき「このフックを信用しますか」と聞きます。中身を見て、あなたが答えてください" if CODEX_HOME.is_dir() else "")
    else:
        for provider in ("claude", "codex", "agy"):
            for home in account_hooks.account_homes(provider, registry):
                if account_hooks.remove_command(home, provider, HOOK):
                    done.append(f"外しました: {home}")
    print("\n".join(filter(None, done)) or "変えるところはありませんでした")


def link():
    for guide in GUIDES:
        if not guide.parent.is_dir():
            continue
        text = guide.read_text(encoding="utf-8") if guide.exists() else ""
        if MARK in text:
            print(f"つながっています: {guide}")
            continue
        if guide.exists():
            shutil.copy2(guide, f"{guide}.before-kit")
        guide.write_text(text + note(), encoding="utf-8")
        print(f"つなぎました: {guide}")


def weight():
    for guide in GUIDES:
        files = []
        loaded(guide, files)
        sizes = [(len(p.read_text(encoding="utf-8", errors="ignore")), p) for p in files]
        total = sum(n for n, _ in sizes)
        for n, p in sorted(sizes, reverse=True):
            print(f"{n:>8}字  {p}")
        if files:
            print(f"{total:>8}字  合計（新しいチャットのたびに読まれる）" + ("　重いです。必要なときに探せば足りる説明は、外に出しましょう" if total > HEAVY else ""))


def main():
    parser = argparse.ArgumentParser(description="CLIの一覧を全部のチャットで使う")
    sub = parser.add_subparsers(dest="command", required=True)
    f = sub.add_parser("find", help="言葉で探す")
    f.add_argument("word", nargs="?", default="")
    a = sub.add_parser("add", help="CLIを一覧に足す")
    for name in ("name", "what", "when", "run"):
        a.add_argument(f"--{name}", required=True)
    a.add_argument("--words", help="頼みごとに出てきたら、フックがこのCLIを知らせる言葉（読点かカンマ区切り）")
    a.add_argument("--alias", help="別の呼び名（読点かカンマ区切り）")
    sub.add_parser("link", help="短い案内を Claude と Codex の設定に足す")
    sub.add_parser("weight", help="毎回読まれる説明の重さを量る")
    h = sub.add_parser("hook", help="頼みごとのたびに、合う道具と担当を知らせる")
    h.add_argument("state", choices=["on", "off"])
    sub.add_parser("agents", help="担当AIの一覧（★は主担当）")
    m = sub.add_parser("main", help="担当AIを主担当にする。合う言葉やフォルダで名指しされる")
    m.add_argument("name")
    m.add_argument("--words", help="出てきたら名指しする言葉（読点かカンマ区切り）")
    m.add_argument("--cwd", action="append", help="このフォルダの仕事なら名指しする")
    m.add_argument("--kind", choices=meta_agents.KINDS, default="craft", help="craft=仕事の種類、project=一つの企画")
    m.add_argument("--summary", help="一行の説明")
    m.add_argument("--off", action="store_true")
    o = sub.add_parser("load", help="担当AIの説明を全部出す（チャットがその担当になる）")
    o.add_argument("name")
    o.add_argument("--session")
    n = sub.add_parser("none", help="このチャットに合う主担当はいない、と記録する")
    n.add_argument("reason")
    n.add_argument("--session")
    sub.add_parser("index", help="フックが読む小さな一覧を作り直す")
    sub.add_parser("routing", help="自分の過去の頼みごとで、だれが名指しされるかを試す", add_help=False)
    for name, about in PASS.items():
        sub.add_parser(name, help=about, add_help=False)
    command = sys.argv[1] if len(sys.argv) > 1 else ""
    if command in PASS:
        return infra.main(sys.argv[1:])
    if command == "routing":
        import routing_check

        return routing_check.main(sys.argv[2:])
    args = parser.parse_args()
    if args.command == "find":
        print("\n".join(find(args.word)) or "合うCLIはありません。新しく作ったら toolbox.py add で足してください")
    elif args.command == "agents":
        print("\n".join(f"{'★' if meta_agents.meta_block(m) else '　'}{slug}\t{m.get('purpose') or m.get('name') or ''}"
                        for slug, _, m in meta_agents.discover(infra.load_registry())) or "担当AIはまだいません。experts/expert.py new で作れます")
    elif args.command == "index":
        return index()
    elif args.command in ("link", "weight"):
        {"link": link, "weight": weight}[args.command]()
    else:
        return {"add": add, "main": main_agent, "load": load, "none": none, "hook": hook}[args.command](args) or 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
