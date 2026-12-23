# CLIの一覧を全部のチャットにつなぐCLI

せっかく作ったCLIも、新しいチャットのAIは知りません。だから、また同じものを作り始めます。

一覧を1か所に置いて、どのチャットからも探せるようにします。渡すのは「どこを探せばいいか」だけ。中身は、必要なときに探してもらいます。

## 入れ方

Claude Code（か Codex）に、こう頼んでください。

> https://github.com/MGC-inc/one-chat-kit の toolbox/README.md を読んで、link と hook on を使えるようにして。何を変えるかを先に説明して。

Python 3.9以上だけで動きます。設定ファイルを変える前に、元のファイルを `.before-kit` という名前で残します。

## 使う命令

| 命令 | すること |
|---|---|
| `toolbox.py find 会話` | 言葉に合うCLI、スキル、仕組み、担当AIだけを出す |
| `toolbox.py add --name oven --what "窯の温度を見る" --when "焼く前" --run "python3 ~/bin/oven.py"` | 一覧に足す。`--words 窯,オーブン` を付けると、その言葉が出たときに自動で知らせる |
| `toolbox.py link` | 「困ったらここを探して」という短い案内を、Claude と Codex の設定に足す |
| `toolbox.py weight` | 毎回読まれている説明の重さを量る |
| `toolbox.py hook on` / `off` | 頼みごとのたびに、合う道具と担当AIを自動で知らせる / やめる |
| `toolbox.py agents` | 担当AIの一覧。★は主担当 |
| `toolbox.py main kosei --words 見積書,請求書` | 担当AIを主担当にする。その言葉が出たら名指しされる。`--cwd <フォルダ>` なら場所で決まる。`--off` で外す |
| `toolbox.py load kosei` | 担当AIの説明を全部出す。チャットのAIがそれを読み、その担当の手順で進める |
| `toolbox.py none "理由"` | このチャットに合う担当はいない、と記録する。もう名指しされない |
| `toolbox.py index` | 知らせる係が読む一覧を作り直す。まちがいがあれば言う |
| `toolbox.py routing` | 自分の過去の頼みごとで、だれが名指しされるかを試す。`--prompt "..."` で1文だけ試す |
| `toolbox.py sync` | 一覧から、説明書 `SYSTEMS.md` と `TOOLS.md` を作る |
| `toolbox.py sync --apply-configs` | 一覧のMCPとフックを、Claude と Codex の両方に入れる |
| `toolbox.py sync --bridge` | 詳しい案内を、Claude と Codex の設定に入れる（`link` の詳しい版） |
| `toolbox.py validate` | 書きまちがいと、なくなったファイルを見つける |
| `toolbox.py audit` | 一覧にないCLI、フォルダ、MCPを見つける |
| `toolbox.py register-tool` / `register-repo` / `register-mcp` / `register-hook` | 細かい項目まで書いて足す |
| `toolbox.py apply-hooks` | 一覧のフックを入れ直す |
| `toolbox.py backup` / `restore --snapshot <場所>` | 設定を写しておく / 戻す。会話とログイン情報は入れない |

細かい使い方は、それぞれに `--help` を付けると出ます。

## フックがすること

`hook on` にすると、あなたが頼みごとを送るたびに、小さなプログラムが言葉を見て、AIにだけ一言足します。AIは呼ばないので、利用枠は案内の分しか使いません。

- 前の仕事の話なら、先に会話を探すように言う
- 合う主担当がいれば名指しする。読むまで、3回くり返す
- `--words` の言葉が出たら、そのCLIを1回だけ知らせる

Codex は、新しいフックを見つけると「信用しますか」と聞きます。このCLIは、代わりに答えません。

## MCPを両方のアプリに入れる

```bash
python3 toolbox/toolbox.py register-mcp --id breadbox --command python3 --arg ~/bin/box.py \
  --env 'BOX_KEY=${BOX_KEY}' --description "パン箱の中を見る" --status active
python3 toolbox/toolbox.py sync --apply-configs
```

鍵は `${BOX_KEY}` のように名前だけを書きます。入れるときに、その名前の環境変数から読みます。一覧には残りませんが、入れた先の `~/.claude.json` と `~/.codex/config.toml` には書かれます。

Codex に入れるときは、Python 3.11以上か `python3 -m pip install tomli` が要ることがあります。足りなければ、そう言って止まります。

## 置き場所

| 場所 | 中身 |
|---|---|
| `~/.config/one-chat-kit/registry.json` | あなたの一覧。`tools` `skills` `systems` `workflows` `mcp_servers` `hooks` `repos` `main_agents` |
| `~/.config/one-chat-kit/bootstrap.md` | 全部のチャットに足したい案内（なくてよい。`sync --bridge` で入る） |
| `~/.config/one-chat-kit/session-policy.md` | 仕事の進め方の決まり（同じく） |
| `~/.config/one-chat-kit/agents/<名前>/` | 自分で作る担当AI。`AGENT.md` と `agent.json` |
| [`tools.json`](tools.json) | このキットのCLI。あなたの分は、ここには入らない |

アカウントを分けている人は、`registry.json` に `"account_homes": {"claude": ["~/work-account"]}` と書くと、そこにもフックが入ります。Antigravity CLI（`agy`）を使っている人には、同じフックとMCPがそちらにも入ります。
