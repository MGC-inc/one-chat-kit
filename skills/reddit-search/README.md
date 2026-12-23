# reddit-search　Redditの声を、出どころ付きで集める

自分のChromeで開いた一つのタブを使い、ゆっくり検索して、投稿と返信を読みます。人の確認画面が出たら止まるので、自分で答えてください。

## Claude Codeへの頼み方

> skills/reddit-search を使って、「一人で店をやっている人が、予約の管理で困っていること」をRedditで調べてください。見つけた話には、日付とURLを付けてください。

## 命令

`node reddit.mjs "検索のことば" "別のことば"`

結果をファイルにも残すには `OUT=reddit-raw.txt node reddit.mjs "検索のことば"`。

使い方の細かい決まりは `SKILL.md` にあります。変えられる値: `SUB`（掲示板をしぼる）、`TIME`（`year`、`all` など）、`PER_SEARCH`（一つの検索で読む投稿の数）、`BODY_CHARS`（本文を出す長さ）、`OUT`（書き出すファイル）、`GAP_MS`（ページの間隔を長くする）、`PORT`（Chromeの番号）。
