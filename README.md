# one-chat-kit

**1つのチャットに一言頼めば、AIが前のやり方を自分で調べて、続きをやってくれる。** そのために私が毎日使っているCLIです。私や仕事の名前、鍵、自分のサーバーにしかつながらない所だけを抜いて、できることはそのまま残しました。

CLIは、AIが文字で呼び出す小さなプログラムのこと。あなたが覚える必要はありません。AIが使います。

> 「前に作った3Dデモ、今度はこの商品で」

これだけで通じるようにするには、賢いAIより先に、**AIが前の成功を見返せること**が要りました。AIは、渡されたことしか知りません。でも、毎回ぜんぶ説明し直すのは、もう嫌だったんです。

## 入っているもの

| CLI | すること | 場所 |
|---|---|---|
| はじめてのCLI | スクリプト、CLI、MCPを、同じ小さな仕事で見くらべる。CLAUDE.md の重ね方も | [`first-cli/`](first-cli/README.md) |
| 動く3Dサイトのひな形 | マウスを追って回り、スクロールするとばらける3Dのページ。自分のモデルに差し替えられる | [`3d-site/`](3d-site/README.md) |
| 過去の会話を検索するCLI | Claude と Codex の会話から、前のやり方や決めたことを探す。質問すれば、出どころつきで答える | [`recall/`](recall/README.md) |
| AIの呼び方を一つにまとめるCLI | スクリプトからAIを呼ぶときに、間にはさむ（ラッパー）。上限に当たったら別のAIに回し、残っていたAPIキーは外し、何件返ったかと使った量を残す | [`agent-call/`](agent-call/README.md) |
| 専門の担当AIを作るCLI | 説明書1枚から担当AIを作れる。資料を読ませ、直されたことを覚えさせ、お客様ごとに分けられる | [`experts/`](experts/README.md) |
| CLIの一覧を全部のチャットにつなぐCLI | 一覧は1か所。頼みごとに合うCLIや担当AIを、その場でAIに知らせる。毎回読ませている説明の長さも測れる | [`toolbox/`](toolbox/README.md) |
| 見守りCLI | AIが途中で止まったり、それたりしたら、別のAIが一言かける。`/nudge` で、そのチャット専属の見守り役も付けられる | [`watcher/`](watcher/README.md) |
| 止める場所を自分で決めるCLI | パソコンを丸ごと消すような命令と、触らせないフォルダを止める | [`guards/guard.py`](guards/guard.py) |
| 前にできたことを壊させないCLI | 見つけた失敗を毎回確かめる（回帰テスト）。完成と認めたファイルは、AIに書き換えさせない | [`guards/keep.py`](guards/keep.py) |
| AIに仕事を少しずつ渡すCLI | 何百件、何千件の仕分けを、一つのAIに続けてやってもらう。順番と決まりはCLIが持つ。架空のパン屋の例つき | [`leash/`](leash/README.md) |
| 修復係のCLI | 不具合や頼みごとをきっかけに、AIが直し、プログラムが確かめ、返事の下書きまで用意する。架空の市民プールの例つき | [`repair/`](repair/README.md) |
| 検査してから受け取るCLI | GitHubのファイルを、ウイルス検査に通してから渡す | [`guards/download.py`](guards/download.py) |
| パスワードを見せずに使うCLI | AIにも画面にも出さずに、作って、渡す（Mac） | [`passwords/`](passwords/README.md) |
| メッシュのCLI | 自分のパソコンどうしをつなぎ、画面のないMac miniなどに24時間の仕事を任せる | [`mesh/`](mesh/README.md) |

中身は長めですが、読むのも動かすのもAIです。どれも、フォルダの中の `README.md` に頼み方と命令の一覧があります。ほかに入れるものはほとんどありません（Python 3.9以上。検査には ClamAV）。

## 始め方

ターミナルを使ったことがなくても大丈夫です。Claude Code（デスクトップアプリの「コード」でも可）に、こう頼んでください。

> https://github.com/MGC-inc/one-chat-kit を読んで、まず「過去の会話を検索するCLI」だけを使えるようにして。何を変えるかを先に説明して。

ひとつずつ入れるのがおすすめです。最初は検索だけで十分変わります。

<details>
<summary>自分で入れる場合</summary>

```bash
git clone https://github.com/MGC-inc/one-chat-kit ~/one-chat-kit
cd ~/one-chat-kit
python3 recall/recall.py search "請求書"     # 過去の会話を探す
python3 toolbox/toolbox.py link             # 全部のチャットに「ここを探して」と伝える
```

見守りと、止める役は、Claude Code の設定 `~/.claude/settings.json` に足します。すでに `hooks` があるときは、中身を合わせてください。

```json
{
  "hooks": {
    "PreToolUse": [
      { "matcher": "Bash|Read|Write|Edit|NotebookEdit", "hooks": [
        { "type": "command", "command": "python3 ~/one-chat-kit/guards/guard.py", "timeout": 10, "onFailure": "block" } ] },
      { "matcher": "Write|Edit|NotebookEdit", "hooks": [
        { "type": "command", "command": "python3 ~/one-chat-kit/guards/keep.py hook", "timeout": 10, "onFailure": "block" } ] },
      { "matcher": "Bash", "hooks": [
        { "type": "command", "command": "python3 ~/one-chat-kit/guards/download.py hook", "timeout": 10, "onFailure": "block" } ] }
    ],
    "Stop": [
      { "hooks": [ { "type": "command", "command": "python3 ~/one-chat-kit/watcher/watcher.py", "timeout": 90 } ] }
    ]
  }
}
```

ウイルス検査は `brew install clamav` のあと、`freshclam` でウイルスの一覧を取り込むと動きます。一覧がないときは、ファイルを渡しません。
</details>

## スキル

スキルは、AIに渡す仕事の手順書です。入れておくと、普通の言葉で頼むだけで使われます。

| スキル | すること | 場所 |
|---|---|---|
| `reddit-search` | Redditで、実際に使っている人の話を探して読み、機械と数字、投稿のアドレスつきで答える | [`skills/reddit-search/`](skills/reddit-search/SKILL.md) |

```bash
npx github:MGC-inc/one-chat-kit add reddit-search
```

Node.js 22以上と Google Chrome が要ります。入れたら新しいチャットを開いて、こう頼みます。

> Redditで、M4のMac miniで動くAIを速くする方法を、この一か月の投稿から調べて。使った機械と数字も書いて。

- 初めてのとき、Redditが「人間ですか」と確認を出すことがあります。開いた窓で、あなたが答えてください。AIは代わりに答えません。
- 読むだけです。自分の調べもののために、人が読むくらいの速さで動きます。大量に集めるには、Redditの公式の窓口（API）が要ります。

## 画面のないMac miniを、24時間の係にする

私のMac miniは、画面をつないでいません。決まった時間に動く仕事だけを任せて、手元のMacBookから様子を見ています。

```bash
brew install wireguard-tools
python3 mesh/mesh.py init mini --endpoint home.example.com:51820   # まとめ役にする1台。住所は自分のものに
python3 mesh/mesh.py add laptop                                    # つなぐ機械を足す
python3 mesh/mesh.py conf laptop                                   # その機械のWireGuardに入れる設定を書き出す
python3 mesh/mesh.py status                                        # どれが起きているか
python3 mesh/mesh.py run mini "uptime"                             # 離れた機械で命令を動かす
python3 mesh/mesh.py always backup "python3 ~/backup.py" --every 900   # 15分おきに動かし続ける（Mac）
```

外から届くように、まとめ役のあるルーターで、使うポート（例では51820のUDP）を開ける必要があります。ノートパソコンどうしのように、まとめ役を通って話す機械があるときは、まとめ役で通信の中継も許可します（Macなら `sudo sysctl -w net.inet.ip.forwarding=1`）。よく分からないときは、Claude Codeに「この手順を読んで、何を変えるかを先に説明して」と頼んでください。鍵の入った `mesh.json` と `.conf` は、人に渡したりGitHubに上げたりしないでください。

## 使ってみて分かったこと

**一度、最後まで成功させる。** 見返せる成功が1つあれば、次からは「あれと同じ感じで」が通じます。逆に、成功がないうちは、どんなに検索できても近道はありません。

**説明を読ませすぎない。** 便利だからと説明書を何枚もつなぐと、AIは作業の前に毎回それを全部読みます。答えはぼやけ、利用枠も早く減ります。渡すのは「どこを探せばいいか」だけ。中身は、必要になったときに探してもらいます。`toolbox.py weight` で、今の重さが分かります。

**一度直したことは、二度と直さない形にする。** 長い仕事では、一つ直すと、前にできていたことが壊れます。見つけた失敗は `keep.py case` で確かめ方ごと残し、作業の終わりに `keep.py test` でまとめて確かめます。完成と認めたものは `keep.py finish` で登録すると、AIは書き換えられません。（`test` は、仕事のフォルダの `.keep.json` に書かれた命令を実行します。人からもらったフォルダでは、先に中身を見てください）

**止める場所は、先に自分で決める。** AIが迷うたびに聞かれるのも、AI任せで止まる・止まらないが決まるのも、私には合いませんでした。触らせない場所を自分で決めて、あとは任せています。

## 確認を全部省く設定（bypassPermissions）を使う前に

ここは正直に書きます。

- Claude Code の公式の説明では、この設定は[隔離した環境だけで使うように](https://code.claude.com/docs/en/permission-modes)と書かれています。普段のパソコンで使うのは、私の判断です。
- `guard.py` のようなフックは、この設定でも効きます（[公式の説明](https://code.claude.com/docs/en/hooks-guide)）。ただし、止められるのは命令の文字を見て分かるものだけ。スクリプトの中に隠れた削除は見抜けません。
- ウイルス検査で見つかるのは、すでに知られているものだけです。
- **だから、先にバックアップ。** 消えて困るものが1か所にしかないなら、まずそこからです。

私が普段使っているのは、もっと多くの命令を見分ける [destructive_command_guard](https://github.com/Dicklesworthstone/destructive_command_guard)（別の方が作って公開しているもの）です。人の作ったものなので、ここには写さず、つなぎ方だけを [`guards/README.md`](guards/README.md) に書きました。ここの `guard.py` は、それを入れない人のための小さなガードです。

## 会話の記録と個人情報

- `recall` の索引は、自分のパソコンの中（`~/.local/share/one-chat-kit`）だけに置きます。探すだけなら、どこにも送りません。`recall.py ask` で質問したときだけ、見つけた会話の抜き書きを、あなたがログインしている Claude か Codex に渡します。
- 鍵らしい文字は索引に入れる前に伏せますが、完全ではありません。鍵は会話に貼らず、`secret.py` を使ってください。
- Claude Code は、古い会話を標準では30日で消します。長く残すには、設定の `cleanupPeriodDays` を増やします。
- 会話の記録の形は公式に約束されたものではなく、版によって変わることがあります。
- `watcher` は、会話を Claude か Codex に送って判断します。軽い見守りは最後の依頼と返事だけ、`/nudge` の見守り役はその会話の全体です。普段と同じ送り先で、その分の利用枠を使います。

## 確かめ方

```bash
python3 -m unittest discover tests
```

## あなたのやり方も教えてください

「うちではこう止めている」「この聞き方だと一言で通じた」があれば、[Issues](https://github.com/MGC-inc/one-chat-kit/issues) に書いてもらえるとうれしいです。私もまだ試している途中です。

---

**In English:** the command-line tools we use every day behind a "one chat does everything" setup for Claude Code and Codex, with only names, keys and private servers taken out: search and ask past conversations, expert agents that keep references and lessons, a shared tool list that stays out of your context until needed, a watcher that nudges the agent when it stops early, guards you configure yourself, scanned GitHub downloads, passwords the AI never sees, a small WireGuard mesh for a headless Mac mini, and a skill that reads Reddit (`npx github:MGC-inc/one-chat-kit add reddit-search`). Comments are in Japanese. MIT license.
