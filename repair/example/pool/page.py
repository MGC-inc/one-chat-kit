"""架空の「みずべ市民プール」のページを作る。python3 page.py で index.html ができる"""
import json
from pathlib import Path

HERE = Path(__file__).parent


def minutes(clock):
    hour, minute = clock.split(":")
    return int(hour) * 60 + int(minute)


def page(pool):
    long = (minutes(pool["close"]) - minutes(pool["open"])) // 60
    notice = f"<p class=notice>{pool['notice']}</p>" if pool["notice"] else ""
    return (f"<!doctype html><html lang=ja><meta charset=utf-8><title>{pool['name']}</title><h1>{pool['name']}</h1>{notice}"
            f"<p>営業時間 {pool['open']}〜{pool['close']}（{long}時間）</p><p>定休日 {'、'.join(pool['closed_on'])}</p>")


if __name__ == "__main__":
    (HERE / "index.html").write_text(page(json.loads((HERE / "hours.json").read_text(encoding="utf-8"))), encoding="utf-8")
    print("できた")
