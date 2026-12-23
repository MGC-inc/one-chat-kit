# パスワードを見せずに使うCLI（Mac）

AIにログインや登録を頼むとき、パスワードを会話に貼らなくて済むようにします。パスワードはMacのキーチェーンに入り、AIが知るのは「どのサイトの、どの名前か」だけです。

- **作る。** 強いパスワードを作り、画面に出さずにしまいます
- **渡す。** 命令には環境変数か標準入力で、Webの入力欄には直接入れます。命令の出力に混ざったら伏せ字にします
- **確かめる。** 開いているページが、そのパスワードのサイトでなければ入れません
- **APIキーもしまう。** コピーしておけば、表示せずにしまいます

## 頼み方

> https://github.com/MGC-inc/one-chat-kit の passwords を読んで、使えるようにして。パスワードは私にも見せずに、`secret.py` で作って、しまって。

パスワードを作って渡すだけなら、Python 3.9以上のMacだけで動きます。Webの入力欄に入れるときだけ、`npm install -g agent-browser`（無料）と、Google Chrome、Node.js が要ります。

## secret.py

```bash
python3 passwords/secret.py new shop-admin tanaka                         # 作って、しまう
python3 passwords/secret.py new example.com --username me --no-symbols    # 記号が使えないサイト（--length で長さ）
python3 passwords/secret.py new example.com --username me --replace       # 作り直す
python3 passwords/secret.py run shop-admin SHOP_PASSWORD -- ./login.sh    # 環境変数で渡す
python3 passwords/secret.py run shop-admin --stdin -- some-cli login      # 標準入力で渡す
python3 passwords/secret.py fill example.com --profile work --field @e4   # 開いてある入力欄に入れる
python3 passwords/secret.py mark example.com --status "登録できた"          # 結果を書いておく
python3 passwords/secret.py paste openai --description "要約に使う"         # コピーしたAPIキーをしまう（--dry-run は形だけ確かめる）
python3 passwords/secret.py paste                                         # どのキーかを窓で選ぶ
python3 passwords/secret.py delete example.com                            # キーチェーンから消す
python3 passwords/secret.py list                                          # しまったものの名前
python3 passwords/secret.py guide                                         # AI向けの説明（英語）
```

`paste` で選べるキーを増やす、[Doppler](https://www.doppler.com/) に入れる、という設定は `~/.config/one-chat-kit/clipboard.json` に書きます。書き方は `clipboard.py` の先頭にあります。

## browser.py

普段のChromeとは別に、AI用のChromeをプロフィールごとに用意します。普段の窓や履歴には触りません。

```bash
python3 passwords/browser.py list                          # Chromeのプロフィールと、AI用の名前
python3 passwords/browser.py login work                    # AI用の窓を開く。最初の一回、あなたがログインする
python3 passwords/browser.py connect work --headless       # AIが使えるようにつなぐ
python3 passwords/browser.py do work "今月の請求書の一覧を読んで" --headless   # 自分の Claude に頼む
python3 passwords/browser.py stop work                     # 閉じる（start で開く、brief でAI向けの説明を出す）
python3 passwords/browser.py open work                     # 普段のChromeを、そのプロフィールで開く
python3 passwords/browser.py ask work "..."                # 普段のChromeで、Claude in Chrome に頼む
python3 passwords/browser.py ext work                      # その準備（ext-set と ext-account で登録）
python3 passwords/browser.py doctor                        # 足りないものを調べる
python3 passwords/browser.py guide                         # AI向けの説明（英語）
```

## 決めてあること

- ログインの確認コードや「人間ですか」の確認は、あなたが答えます。AIは止まって待ちます
- `browser.py do` のAIは、ブラウザの操作と、そのサイトへの入力だけができます。Codex（`--ai codex`）はどの命令も動かせるので、はじめは切ってあります。ページの文章にだまされる危険を分かったうえで使うときだけ、`--any-command` を付けます
- 入力欄に入れたあとのパスワードは、AIがページから読めてしまいます。知らないページをAIに見せるプロフィールと、大事なログインのプロフィールは分けてください
- AI用のChromeが動いている間は、同じMacのほかのプログラムも、それを操作できます。使い終わったら `browser.py stop`
- `https` でないページには、パスワードを入れません
- パスワードを渡した先の命令が、別の場所に書き出すことまでは防げません。渡す相手は選んでください
- 名前の一覧は `~/.local/share/one-chat-kit/secrets.json`、AI用のChromeの設定は `~/.config/one-chat-kit/browser-profiles.json` に入ります

## やめるとき

`secret.py list` に出るものを `secret.py delete` で消し、`browser.py stop` でAI用のChromeを閉じます。そのあと `~/.config/one-chat-kit` と `~/.local/share/one-chat-kit` の中の、上に書いたファイルを消します。AI用のChromeのフォルダは `browser.py connect 名前` の `dir` に出ます。中にログインが残っているので、フォルダごと消してください。
