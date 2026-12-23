"""1. スクリプト: 決めた順番どおりに、一つのことをする。いつ動かしても、することは同じ

  python3 1-script.py
"""
import csv
from pathlib import Path

for row in csv.DictReader((Path(__file__).parent / "bakery/stock.csv").open(encoding="utf-8")):
    print(f"{row['パン']} 残り{row['残り']}個")
