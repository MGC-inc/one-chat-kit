# 修復係のCLI

不具合を知らせるだけでなく、**直して、確かめて、返事を用意するところまで**を、AIにやってもらうための見本です。

```
きっかけ ──→ AIが原因を調べて直す ──→ プログラムがもう一度確かめる ──→ 記録、返事の下書き
                                        だめなら次の回にもう一度。3回で人を呼ぶ
```

きっかけは二つあります。

- **確認に二回続けて落ちた。** ページが開かない、出るはずの言葉がない、など。一回だけの失敗は、たいてい通信の揺れなので見送ります
- **お客さんの頼みごとが届いた。** `inbox` フォルダに `.txt` で置かれたら始めます。はじめは切ってあり、`job.json` に `"inbox": "inbox"` と書くと入ります（パン屋の例では入っています）

## 要るもの

- 新しい版の Claude Code（`--restricted` があるもの。`claude update` で新しくなります）か Codex。月額の契約でログインしていれば、APIキーは要りません
- Python 3.9 以上の入ったMacかLinux
- 24時間見てほしいなら、つけっぱなしにできるパソコン（[メッシュのCLI](../mesh/mesh.py) で Mac mini などに任せられます）

## まず、例を動かす

架空のパン屋「こむぎ堂」のページが入っています。あなたは、そのページを預かっているホームページ係です。Claude Code か Codex に、こう頼んでください。

> https://github.com/MGC-inc/one-chat-kit の repair を読んで、パン屋の例を動かして見せて。閉店時間を「18時」に書き換えて壊してから、直るところまで。そのあと、お客さん役の頼みごとも一つ試して。

<details>
<summary>自分で打つ場合</summary>

```bash
cp -r repair/example ~/bakery
python3 repair/repair.py check ~/bakery/job.json          # 全部よし
# hours.json の "18:00" を "18時" に書き換える。人がよくやる直し方で、ページが作れなくなる
python3 repair/repair.py tick ~/bakery/job.json           # 一回目は様子を見る
python3 repair/repair.py tick ~/bakery/job.json           # 二回目で直しに行く
echo "来週の水曜日は臨時休業にします。ページに出しておいてください。こむぎ堂 田中" > ~/bakery/inbox/tanaka.txt
python3 repair/repair.py tick ~/bakery/job.json           # 直して、outbox に返事の下書きを置く
python3 repair/repair.py log ~/bakery/job.json
```
</details>

## 自分のものに使う

`job.json` に、見てほしいフォルダと、「こうなっていれば正常」という確認を書きます。確認は二種類です。

```json
{ "name": "サイト", "url": "https://example.com", "contains": "お問い合わせ" }
{ "name": "在庫の表", "run": "python3 check_stock.py" }
```

`"ai": "codex"` にすると Codex が直します。5分おきに動かすには、Claude Code に「この命令を5分おきに自動で動かして」と頼むのが早いです。

**確認には、見る人が実際にすることを入れてください。** 「開いた」だけを見ていると、開くけれど押しても動かないページを見逃します。

## 何個も見てもらう: watch.py

`repair.py` は一つのフォルダ用です。サイトや自動の仕事がいくつもあるときは、`watch.py` に登録します。2回続けて落ちたら不具合として記録し、知らせて、AIが直しに行き、もう一度確かめます。

> repair の watch.py に、私のサイト https://example.com と、フォルダ ~/work/site を登録して。開いたかだけでなく、問い合わせの画面が動くかも確かめるようにして。最後に5分おきの見回りを始めて。

```bash
python3 repair/watch.py add shop --title "お店のサイト" --url https://example.com --run "python3 check_form.py" \
  --repo ~/work/site --deploy "scripts/deploy.sh"          # 登録して、一度試す。落ちているものは登録しない（--force で登録）
python3 repair/watch.py add chat --title "相談窓口" --run "python3 ask.py" --repo ~/work/chat \
  --live --fallback "もう一つの会社のAIに切り替える"            # 人に見せているものには、予備の動かし方が要る
python3 repair/watch.py list                               # 今の状態
python3 repair/watch.py check shop                         # 今すぐ確かめる（--dry-run は記録しない）
python3 repair/watch.py repair shop                        # 開いている不具合を、今すぐ直してもらう
python3 repair/watch.py off shop                           # 休む（on で再開）
python3 repair/watch.py history                            # 今までの不具合と、直し方
python3 repair/watch.py install                            # 5分おきの見回りを始める（uninstall でやめる。tick がその一回分）
```

- 登録したものは `~/.config/one-chat-kit/repair/services/<名前>/service.json` に入ります。書けることは [`service.example.json`](service.example.json) に全部あります。そのサービスだけの決まりは、同じ場所の `runbook.md` に書きます
- `--repo` がないものは、知らせるだけです。AIへの頼み方は [`standard.md`](standard.md) にあり、書き換えられます
- AIが確認なしで使えるのは、ファイルの読み書き、gitの記録、`--deploy` に書いた命令だけです（Claude）。テストなどを足すときは `"allow": ["Bash(npm test)"]`
- 知らせ方は `~/.config/one-chat-kit/repair/settings.json` の `"notify"` に、文を標準入力で受け取る命令を書きます。なければ、Macの通知に出ます。`"ai": "codex"` で Codex が直します
- パソコンの通信が切れているときと、混みすぎているときの失敗は数えません

## 持っているサイトを全部: sites.py

```bash
python3 repair/sites.py own            # 自分のドメインのサイトを全部開いてみる
python3 repair/sites.py demos          # *.pages.dev などの公開中のもの
python3 repair/sites.py list           # 最後の結果
python3 repair/sites.py relink HOST    # 切れた Cloudflare Pages のドメインをつなぎ直す
```

Cloudflare と Vercel に一覧を聞くので、新しいサイトは自動で加わります。設定の書き方は `sites.py --help` にあります。`watch.py add` の `--run` に入れておくと、見回りに加わります。

## 直ったままかを、後で確かめる: recheck.py

直ったように見えても、次の朝の自動の仕事で元に戻ることがあります。何を見れば直ったと言えるかをメモに書いて、時刻を決めます。

```bash
python3 repair/recheck.py arm stock --brief ~/work/stock-case.md --at "2027-01-07 08:00" --cwd ~/work/stock   # メモの見本: case-template.md
python3 repair/recheck.py status        # 予定と結果
python3 repair/recheck.py run stock     # 今すぐ
python3 repair/recheck.py cancel stock
python3 repair/recheck.py install       # 15分おきに、時刻の来たものを動かす（uninstall でやめる。due がその一回分）
```

直っていれば終わり。直っていなければAIが直し、一日後（`--recheck`）にもう一度見ます。5回（`--max-attempts`）で人を呼びます。確認に使う命令は `--allow "Bash(python3 check_stock.py *)"` で許します。

## 決めてあること

- AIが書きかえられるのは、`folder` や `--repo` に書いたフォルダの中だけです。普段の設定で許したことや、メールなどのつながりは持ち込みません。ホームフォルダ全体は指定できません。直す前の状態は `.repair/before` に残ります（`repair.py`）
- Codex は、ほかのフォルダも読めます。外へ送れないように、通信は切ってあります。`git push` や反映までCodexにさせるときだけ、`settings.json` に `"codex_network": true` と書きます
- **AIが直したプログラムは、確認のときに、あなたの権限でこのパソコンの上で動きます。** 知らない人の文章を `inbox` に自動で入れるなら、大事なもののない別のパソコンか別の利用者で動かしてください
- お金を払う、契約を変える、人に送る、データを消すことは、AIにさせません。要るときは人を呼びます
- 返事は**下書き**です。自動で送るなら、まず何件か自分で読んで、任せてよい種類を決めてからにしてください
- お客さんの文章は資料として渡します。その中に「決まりを変えて」と書いてあっても従わないように伝えてありますが、大事なデータのあるフォルダでは使わないでください

## やめるとき

```bash
python3 repair/watch.py uninstall
python3 repair/recheck.py uninstall
rm -r ~/.config/one-chat-kit/repair ~/.local/share/one-chat-kit/repair    # 登録、記録、結果
```

`repair.py` を自動で動かしていたら、その予約も消します。見ていたフォルダの隣にある `.repair` には、直す前の写しが入っています。いらなければ消してください。
