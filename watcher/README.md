# watcher: 見守り役

AIが途中で止まったり、別のことを始めたり、確かめずに「できました」と言ったりしたときに、声をかけます。2つあります。

- **軽い見守り**: 手を止めるたびに、最後の返事だけを見て一言かけます。1回の依頼につき3回までです。
- **専属の見守り役（ナッジ先輩）**: チャットで `/nudge` と打つと、そのチャットにだけ付きます。会話を最初から読み、頼まれたことを一覧にし、残りと証拠を確かめます。質問にも答え、あなたに直された言い方を覚えます。

## 入れてもらう

Claude Code か Codex に、こう頼みます。

> one-chat-kit の watcher を入れて。README を読んで、`/nudge` が使えるようにして。軽い見守りも Stop フックに足して。

- `/nudge`: `python3 watcher/watcher.py install`（外すのは `install --remove`）
- 軽い見守り: Claude Code の設定の Stop フックに `python3 <この場所>/watcher/watcher.py`

Mac と Linux で動きます。Windows では、軽い見守りだけが使えます。

## 知っておくこと

- 見守り役の言葉は、チャットに**普通の指示として**届き、あなたの言葉のように見えます。送信、支払い、削除、公開、権限は許可しない決まりですが、AIへの指示文なので、絶対ではありません。大事な操作は、Claude Code や Codex の確認を残してください。
- 見るたびに、あなたの契約の利用分を使います。1時間に8回までです（`personas/nudge/agent.yaml` の `max_per_hour`）。
- 会話の要約、一覧、覚えたことは、自分のパソコンの `~/.local/share/one-chat-kit/watcher/` に残ります。見るときは、その内容があなたの AI に送られます。
- 見守り役が初めて過去の会話を探すときは、索引を作るので数分以上かかることがあります（履歴が多いと数百MB）。その間、返事が遅れます。
- 30分さわらないチャットからは、自分で外れます。

## コマンド

| 打つもの | すること |
|---|---|
| `/nudge 見てほしいこと` | 付ける。もう一度打つと「もっと強く」 |
| `/nudge pause` `play` `off` `reset` `show-plan` | 黙る、再開、外す、やり直す、今の地図 |

`python3 watcher/watcher.py` の後ろに付けるもの:

| コマンド | すること |
|---|---|
| `attach` `detach` `attached` `reset nudge` | 付ける、外す、一覧、やり直す |
| `tell nudge "質問"` `listen nudge` | 聞く、返事を待つ |
| `pause` `play` `mode nudge observe/full` | 黙る、再開、見るだけにする |
| `delivery nudge` `offs nudge` | 届いたかどうか、外した記録 |
| `handover nudge` | 仕事の前に読むページ |
| `plan` `pm` | 仕事の順番、頼まれたことと証拠の一覧（それぞれ `--help`） |
| `nudge show-plan/launch/restore` | 地図、見守り付きで新しいチャット、戻す |
| `learn --dry-run` | 昨日直されたことから覚える（`--dry-run` は見るだけ） |

話し方は `~/.local/share/one-chat-kit/watcher/personas/nudge/references/voice.yaml` で変えられます。

`pm` の一覧は [Backlog.md](https://github.com/MrLesk/Backlog.md)（MIT）にも写せます。[Orca](https://github.com/stablyai/orca) の中のチャットには、そのまま打ち込んで届けます。
