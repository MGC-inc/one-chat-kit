#!/usr/bin/env python3
"""expert: 専門の担当AIを作り、育て、呼び出すCLI

担当AIは2通り。どちらも、普段のチャットのAIが必要なときに呼び出す。
  1枚の説明書      people/名前.md            すぐ作れる。new に名前と仕事を渡す
  フォルダの担当   people/名前/AGENT.md ほか  資料を集め、直されたことを覚え、子の担当に引き継ぐ。new に頼みごとを1文で渡す

  expert.py new kosei "見積書の数字と敬語を確かめる"
  expert.py new "見積書を確かめる担当。基準は https://example.com/kijun にある" --slug mitsumori
  expert.py list
  expert.py run kosei "この見積書を見て: ..."

ほかの命令は expert.py --help と README.md に。
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from expertlib import agents, onepage, parser  # noqa: E402


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    agents.ensure_dirs()
    if onepage.wants(argv):   # people/名前.md のほう
        return onepage.command(argv)
    args = parser.build_parser().parse_args(argv)
    code = int(args.func(args) or 0)
    if argv[0] == "list" and "--json" not in argv:
        onepage.show()
    return code


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except BrokenPipeError:
        raise SystemExit(0)
