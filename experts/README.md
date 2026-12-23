# experts: 専門の担当AI

仕事ごとに担当のAIを作り、名前で呼び出す道具です。1人ずつに、役割の文章、参考資料、覚えたことを書きためるノート（wiki）が付きます。AIは、あなたの Claude Code か Codex のログインで動きます。

## 入れてもらう

Claude Code か Codex に、こう頼みます。

> one-chat-kit の experts を使えるようにして。README を読んで、見積もりを確かめる担当を1人作り、試しに呼び出して見せて。

必要なのは Python 3.9 以上と git、そして `claude` か `codex` です。

## 作って呼ぶ

```bash
python3 experts/expert.py new mitsumori "見積もりの数字と敬語を確かめる"   # 1枚だけの担当（people/mitsumori.md）
python3 experts/expert.py run mitsumori "この見積もりを見て" < 見積もり.txt
python3 experts/expert.py new "見積もりを作る担当。資料: https://example.com/price" --auto   # 資料を読んで育てる担当
```

2つ目の作り方では `people/<名前>/` に、役割（`AGENT.md`）、設定（`agent.yaml`）、資料（`references/`）ができます。自分の担当は git に入りません。

## コマンド

| コマンド | すること |
|---|---|
| `new` / `child 親 "お客様名"` | 担当を作る / 親を受け継ぐ子を作る |
| `run 名前 "頼みごと"` | 呼び出す（`--write` ファイルも直す、`--web` 調べる、`--detach` 裏で動かす） |
| `chat 名前` | 続けて話す |
| `runs` `tail` `kill` | 動いているものの一覧、途中経過、停止 |
| `list` `show` `load` `validate` | 一覧、中身、今のチャットを担当にする、点検 |
| `edit` `shorten` `research` `review` | 直す、短くする、調べて足す、働きぶりを見る |
| `wiki 名前 add/lookup/search/show/doctor` `wikis` `ref` | 覚えたことを足す、探す、点検する / 全員分 / 出どころを開く |
| `link` `unlink` `links` | 別の場所にある担当をつなぐ、外す |
| `eject` `babies` `push` `rehome` | 1人だけで動く形に切り出し（こちらはログインではなく `ANTHROPIC_API_KEY` で動く）、更新を送る |
| `catalog` `install` | 控えの一覧から入れる |
| `tasks` `protocol` `fetch-prompt` `meta-index` | 決まりごとと、AIに渡る文章を見る |

くわしくは `expert.py <コマンド> --help`。

## 設定（なくても動きます）

`~/.config/one-chat-kit/settings.json` に書きます。使える項目は `expertlib/settings.py` の先頭にあります。よく使うのは `ai`（`claude` か `codex`）と `people`（担当を置く場所）です。

`--write` でできるのは、指定したフォルダの中のファイルを直すことと、この道具のコマンドだけです。`"full_access": true` にすると制限がなくなり、どんなコマンドも確認なしで動きます。意味が分かる人だけにしてください。
