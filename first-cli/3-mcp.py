#!/usr/bin/env python3
"""3. MCP: 同じ仕事を、名前の付いたボタンにして、AIに渡すもの

AIに見えるのは、ボタンの名前と説明だけ。中の計算も、表の場所も見えない。
「何個焼けばいいか」の決め方は店の秘密、というときは、この形が向いている。

  claude mcp add bakery -- python3 (このフォルダの場所)/3-mcp.py

ほかに入れるものがないように、AIとのやり取り（一行に一つのJSON）も自分で書いてある。
本格的に作るなら、公式の部品を使うほうが早い: https://modelcontextprotocol.io
"""
import importlib.util
import json
import math
import sys
from pathlib import Path

spec = importlib.util.spec_from_file_location("bread", Path(__file__).parent / "2-bread.py")
bread = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bread)

# 見るだけで、何も変えず、外にもつながらない、という印。これがないと、AIは押す前に人の許可を待つことがある
LOOKS_ONLY = {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False}
TOOLS = [
    {"name": "find_bread_running_low", "description": "明日の分に足りないパンを調べる", "annotations": LOOKS_ONLY, "inputSchema": {"type": "object", "properties": {}}},
    {"name": "how_many_to_bake", "description": "明日の朝、そのパンを何個焼けばいいかを答える", "annotations": LOOKS_ONLY,
     "inputSchema": {"type": "object", "properties": {"bread": {"type": "string", "description": "パンの名前。例: あんぱん"}}, "required": ["bread"]}},
]


def use(name, given):
    rows = bread.read()
    if name == "find_bread_running_low":
        return "、".join(row["パン"] for row in bread.low(rows)) or "足りないパンはありません"
    if name == "how_many_to_bake":
        row = next((r for r in rows if r["パン"] == given.get("bread")), None)
        if not row:
            raise ValueError(f"そのパンはありません。あるのは: {'、'.join(r['パン'] for r in rows)}")
        # 店の決め方。AIには答えだけが届く
        return f"{max(0, math.ceil((row['一日に売れる数'] * 1.2 - row['残り']) / 6) * 6)}個"
    raise ValueError(f"「{name}」という道具はありません")


def answer(asked):
    way, given = asked.get("method"), asked.get("params") or {}
    if way == "initialize":
        return {"protocolVersion": given.get("protocolVersion", "2025-06-18"), "capabilities": {"tools": {}}, "serverInfo": {"name": "bakery", "version": "1.0.0"}}
    if way == "ping":
        return {}
    if way == "tools/list":
        return {"tools": TOOLS}
    if way == "tools/call":
        try:
            return {"content": [{"type": "text", "text": use(given.get("name"), given.get("arguments") or {})}]}
        except ValueError as error:
            return {"content": [{"type": "text", "text": str(error)}], "isError": True}
    return None


if __name__ == "__main__":
    for line in sys.stdin:
        try:
            asked = json.loads(line)
        except ValueError:
            continue
        if "id" not in asked:   # お知らせには返事をしない
            continue
        result = answer(asked)
        print(json.dumps({"jsonrpc": "2.0", "id": asked["id"], **({"result": result} if result is not None else {"error": {"code": -32601, "message": "知らない頼み方です"}})}, ensure_ascii=False), flush=True)
