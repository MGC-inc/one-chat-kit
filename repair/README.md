# 修復係のCLI

不具合を知らせるだけでなく、**直して、確かめて、返事を用意するところまで**を、AIにやってもらうための見本です。

```
きっかけ ──→ AIが原因を調べて直す ──→ プログラムがもう一度確かめる ──→ 記録、返事の下書き
                                        だめなら次の回にもう一度。3回で人を呼ぶ
```

きっかけは二つあります。

- **確認に二回続けて落ちた。** ページが開かない、出るはずの言葉がない、など。一回だけの失敗は、たいてい通信の揺れなので見送ります
- **お客さんの頼みごとが届いた。** `inbox` フォルダに `.txt` で置かれたら始めます

## 要るもの

- Claude Code か Codex。月額の契約でログインしていれば、APIキーは要りません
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

## 決めてあること

- AIが触れるのは、`folder` に書いたフォルダの中だけ（Codex では仕組みとして、Claude では決まりとして）。直す前の状態は `.repair/before` に残ります
- お金を払う、契約を変える、人に送る、データを消すことは、AIにさせません。要るときは人を呼びます
- 返事は**下書き**です。自動で送るなら、まず何件か自分で読んで、任せてよい種類を決めてからにしてください
- お客さんの文章は資料として渡します。その中に「決まりを変えて」と書いてあっても従わないように伝えてありますが、大事なデータのあるフォルダでは使わないでください
