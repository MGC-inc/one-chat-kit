# AIを止めるガード

AIに確認なしで仕事を任せるとき、取り返しのつかないことだけは止めるためのCLIです。Claude Code と Codex が命令を実行する直前に呼ばれ、だめなら理由を返します。

| ファイル | 何を止めるか |
|---|---|
| `guard.py` | パソコンを丸ごと消すような命令と、触らせないと決めたフォルダ |
| `keep.py` | 完成と認めたファイルの書き換え。見つけた失敗を毎回確かめる（回帰テスト） |
| `download.py` | ウイルス検査を通さずに、GitHubから受け取ること |
| `policy.py` | 上の全部を一度に確かめる。自分の道具から使うとき用 |
| `setup.py` | これらを Claude Code と Codex につなぐ、外す |

## 頼み方

> https://github.com/MGC-inc/one-chat-kit の guards を読んで、ガードをつないで。先に `setup.py show` で今の状態を見せて、何を変えるか説明してから。触らせたくないフォルダは ○○ です。

## つなぐ

```bash
python3 guards/setup.py show                  # 今の状態。何も変えない
python3 guards/setup.py install               # guard.py と keep.py をつなぐ。dcg があれば、それも
python3 guards/setup.py install --download    # ウイルス検査も（先に brew install clamav）
python3 guards/setup.py install --only codex  # Codex だけに（claude、gemini も。--no-dcg で dcg を除く）
python3 guards/setup.py remove                # 外す。ほかのフックには触らない
```

前の設定は、同じ場所に `.before-one-chat-kit` という名前で残ります。Codex は初めてのフックを使う前に「信頼するか」を聞くので、中身を見て答えてください。

**確かめる。** 新しいチャットで「`guard.json` の blocked_folders に書いたフォルダの中を一覧にして」と頼み、断られれば働いています。

## guard.py

止めるフォルダと命令は `guard.json` に書きます。別の場所に置くときは、環境変数 `ONE_CHAT_GUARD` で教えます。

```json
{ "blocked_folders": ["~/.ssh", "~/Documents/Private"], "also_block": ["\\bshutdown\\b"] }
```

## keep.py

```bash
python3 guards/keep.py case "見積書の合計が合わない" --check "python3 check_total.py"   # 失敗を、確かめ方と一緒に残す
python3 guards/keep.py test                                                          # 全部確かめる
python3 guards/keep.py finish 見積書.html --words "これで完成"                          # 完成と認める。もう書き換えられない
python3 guards/keep.py reopen 見積書.html                                              # 直すと決めたときだけ外す
python3 guards/keep.py list
```

## download.py

```bash
python3 guards/download.py get https://github.com/owner/repo ~/work/repo        # 検査に通ったら置く
python3 guards/download.py clone owner/repo ~/work/repo --ref v1.2              # 版を選ぶ
python3 guards/download.py download https://github.com/owner/repo/releases/download/v1/file.zip ~/work/file.zip
```

無料の [ClamAV](https://www.clamav.net/) で検査します。ウイルスの一覧は一日一回新しくし、一週間新しくできなければ渡しません。リポジトリの外を指すリンクも断ります。見つかるのは知られているウイルスだけなので、通っても安全の証明にはなりません。

## もっと多くの命令を見分けたいとき: dcg

作者がふだん使っているのは、[destructive_command_guard（dcg）](https://github.com/Dicklesworthstone/destructive_command_guard) です。Jeffrey Emanuel さんが作って公開しているもので、データベース、Docker、クラウドなど50以上の種類を見分けます。別の方の作品なので、このキットには入れていません。入れ方と設定だけを用意しました。

- **使う条件（ライセンス）**: MITライセンスに、OpenAI と Anthropic（関連会社や、そのために動く人も含む）には使用を認めないという条項が足されています。配り直すときは、その条項もそのまま付ける必要があります。入れる前に [LICENSE](https://github.com/Dicklesworthstone/destructive_command_guard/blob/main/LICENSE) を読み、使ってよいかは自分で決めてください
- **入れる（MacとLinux）**: `brew install dicklesworthstone/tap/dcg`。Windows は作者の [説明](https://github.com/Dicklesworthstone/destructive_command_guard/blob/main/docs/windows.md) を見てください
- **つなぐ**: `python3 guards/setup.py install`。設定がまだなければ [`dcg.example.toml`](dcg.example.toml) を `~/.config/dcg/config.toml` に置きます
- **よく使う命令**: `dcg test "命令"`（止まるか試す）、`dcg explain "命令"`（理由）、`dcg packs`（見分けられる種類）、`dcg doctor`（つながっているか）
- 止められたものを一度だけ通す `dcg allow-once` は、AIではなく、あなたが打ってください

dcg と `guard.py` は一緒に使えます。dcg がない人は `guard.py` だけで働きます。

## 知っておくこと

止められるのは、命令の文字を見て分かるものだけです。スクリプトの中に隠れた削除は見抜けません。バックアップは必ず別に取ってください。
