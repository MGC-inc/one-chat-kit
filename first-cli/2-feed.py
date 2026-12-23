#!/usr/bin/env python3
"""2. CLI: 同じ仕事に、頼み方を付けたもの。人もAIも、一行打つだけで使える

  python3 2-feed.py list                  全部のえさと残り
  python3 2-feed.py list --low            明日の分に足りないものだけ
  python3 2-feed.py fed イカ 3            食べた分を引く
  python3 2-feed.py list --csv            ほかの命令に渡しやすい形

組み合わせられる: python3 2-feed.py list --csv | sort -t, -k2 -n | head -3
"""
import argparse
import csv
import sys
from pathlib import Path

FILE = Path(__file__).parent / "aquarium/stock.csv"
NAMES = ["えさ", "残り", "一日に食べる量"]


def read(file=FILE):
    with open(file, encoding="utf-8") as f:
        return [{**row, "残り": int(row["残り"]), "一日に食べる量": int(row["一日に食べる量"])} for row in csv.DictReader(f)]


def low(rows):
    return [row for row in rows if row["残り"] < row["一日に食べる量"]]


def fed(name, count, file=FILE):
    """食べた分を引く。間違いには、次にどうすればいいかを返す。AIが自分で直せるように"""
    rows = read(file)
    row = next((r for r in rows if r["えさ"] == name), None)
    if not row:
        raise ValueError(f"「{name}」はありません。あるのは: {'、'.join(r['えさ'] for r in rows)}")
    if not 0 < count <= row["残り"]:
        raise ValueError(f"{name}の残りは{row['残り']}キロです。1から{row['残り']}までの数にしてください" if row["残り"] else f"{name}はもうありません")
    row["残り"] -= count
    with open(file, "w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, NAMES, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    return row["残り"]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ways = parser.add_subparsers(dest="way", required=True)
    show = ways.add_parser("list", help="えさと残りを見る")
    show.add_argument("--low", action="store_true", help="明日の分に足りないものだけ")
    show.add_argument("--csv", action="store_true", help="カンマ区切りで出す")
    eat = ways.add_parser("fed", help="食べた分を引く")
    eat.add_argument("name")
    eat.add_argument("count", type=int)
    asked = parser.parse_args()
    if asked.way == "fed":
        try:
            print(f"{asked.name} 残り{fed(asked.name, asked.count)}キロ")
        except ValueError as error:
            sys.exit(str(error))
    else:
        for row in low(read()) if asked.low else read():
            print(f"{row['えさ']},{row['残り']}" if asked.csv else f"{row['えさ']} 残り{row['残り']}キロ（一日に{row['一日に食べる量']}キロ食べる）")
