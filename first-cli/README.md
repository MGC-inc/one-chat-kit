# はじめてのCLI（スクリプト、CLI、MCPを見くらべる）

架空の水族館の「えさがあと何キロあるか」という一つの仕事を、三つの形で作ってあります。どれも短いので、中を見くらべてください。

| 形 | たとえると | 向いているとき | ファイル |
|---|---|---|---|
| スクリプト | 決まった手順書。最初から最後まで同じことをする | 毎回まったく同じ仕事 | [`1-script.py`](1-script.py) |
| CLI | 一言で頼める小さな道具。頼み方を変えられて、ほかの道具ともつなげる | 自分のAIに、いろいろな頼み方で使わせたい | [`2-feed.py`](2-feed.py) |
| MCP | 名前の付いたボタン。押せば答えが出て、中は見えない | 同じ仕事を何度もさせたい。中の決め方は見せたくない。ほかの人のAIにも使わせたい | [`3-mcp.py`](3-mcp.py) |

APIは、よその会社のデータを受け取るための差し込み口です。会社ごとに決まりが違い、出してもらえないこともあります。CLIもMCPも、中でAPIを呼んでいることがよくあります。

## 試す

Claude Code か Codex に、こう頼んでください。Python 3.9 以上があれば動きます。

> https://github.com/MGC-inc/one-chat-kit の first-cli を読んで、三つを順番に動かして、違いを見せて。

```bash
python3 1-script.py
python3 2-feed.py list --low
python3 2-feed.py fed イカ 3
python3 2-feed.py list --csv | sort -t, -k2 -n | head -3   # ほかの命令とつなぐ
claude mcp add aquarium -- python3 "$PWD/3-mcp.py"           # MCPとしてつなぐ
```

## CLAUDE.md を重ねる

`CLAUDE.md` は、AIが仕事を始める前に読む、普通の文章のメモです。フォルダごとに置くと、重なっていきます。

```
aquarium/CLAUDE.md          水族館の全部に共通すること。CLIの場所もここに書く
├── hall/CLAUDE.md          展示室だけの決まり
└── kitchen/CLAUDE.md       調餌室（えさを作る部屋）だけの決まり
```

- `aquarium/kitchen` で Claude を開くと、`aquarium` のメモと `kitchen` のメモの両方を、上から順に読みます。`hall` のメモは読みません
- `aquarium` で開くと、まず `aquarium` のメモだけ。`kitchen` の中のファイルを触ったときに、`kitchen` のメモが足されます
- 下のメモが上のメモを消すのではなく、足されます。食い違うことを書くと、どちらに従うか分かりません
- 自分の全部の仕事に効かせたいことは `~/.claude/CLAUDE.md` に書きます

メモはお願いであって、鍵ではありません。絶対にさせたくないことは、[止める場所を自分で決めるCLI](../guards/guard.py) のように、仕組みで止めてください。

くわしい決まり: https://code.claude.com/docs/en/memory
