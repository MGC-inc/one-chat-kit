# agent-call: AIの呼び方を一つにまとめるCLI

自分のスクリプトからAIを呼ぶとき、`claude -p` や `codex exec` を直接書かずに、間にはさんで使うCLIです。こういうものを「ラッパー」と呼びます。

私のスクリプトは、どれもこれを通してAIを呼んでいます。中で動くのは、公式の Claude Code と Codex です。月額のプランでログインしていれば、そのまま使えます。

## はさむと、何が変わるか

| 直接呼ぶと | agent-call を通すと |
|---|---|
| Claudeが上限に当たると、スクリプトがそこで止まる | Codexが代わりに答える。上限に当たったほうは10分休ませる |
| 昔試したAPIキーが残っていると、気づかないうちに別料金になる | キーを外してから呼ぶ |
| 短い質問でも、ふだんの設定や説明書を全部読み込む | `--lean` で、頼みごとだけを渡す |
| 知らない人が書いたメールを渡すと、その中の命令に従うかもしれない | `--no-tools` で、読んで答えることしかできなくする |
| 何件渡して何件返ってきたか、自分で数える | 必ず数えて、足りなければ言う。同じ命令で続きから始まる |
| 何に使って減ったのか、あとから分からない | だれが、いつ、何秒、どれだけ使ったかが残る（頼んだ文は残さない） |
| 高いモデルをくり返し呼び続けても、だれも止めない | 同じ頼みごとを10分に20回を超えて始めると断る |

モデルの名前が変わったときに直すのも、ここだけです。

## 要るもの

- Claude Code か Codex。どちらか片方でも動きます
- Python 3.9 以上（ほかに入れるものはありません）

## まず、一回頼んでみる

Claude Code か Codex に、こう頼んでください。

> https://github.com/MGC-inc/one-chat-kit の agent-call を読んで、使えるようにして。作り物の問い合わせメールを一通作って、「予約・質問・苦情」のどれかを答えさせて見せて。

自分のスクリプトがもうある人は、こうです。

> 私のスクリプトの中で claude や codex を直接呼んでいる所を探して、agent-call を通す形に替えて。替える前に、一覧を見せて。

<details>
<summary>AIが実際に打つ命令</summary>

```bash
A=~/one-chat-kit/agent-call/agent_call.py

# 一通のメールを分ける
python3 $A run "この問い合わせを、予約・質問・苦情のどれか一語で答えて" --mode instant --lean --no-tools < mail.txt

# 決めた形でしか答えられなくする
python3 $A run "種類と人数を取り出して" --schema shape.json --json < mail.txt

# このフォルダだけ読んでよい
python3 $A run "値段表と合っているか見て" --allow-read ./shop

# 画像を見せる
python3 $A run "この名刺の会社名は？" --image card.jpg

# 同じ会話の続きとして頼む（長い説明は一回で済む）
python3 $A run "続きの8件" --keep shiwake

# 何百件も頼む。一行に一件書いたファイルを渡す
python3 $A batch mails.jsonl --prompt "予約・質問・苦情のどれか一語で答えて" --mode instant --lean --no-tools

python3 $A route      # 今頼んだら、だれが答えるか
python3 $A runs       # 使った記録
python3 $A reset      # 休ませる印を消す
```

`run` は、答えだけを画面に出します。代わりのAIが答えたことや、断った理由は別の出口（標準エラー）に出るので、答えをファイルに入れても混ざりません。うまくいかなかったときは、0以外で終わります。
</details>

## だれに頼むかを、自分で決める

仕事の重さは `--mode` で選びます。軽いほうから `instant`、`proper`（何も書かないとき）、`deep` です。名指しもできます。

```bash
python3 $A run "…" --prefer codex
python3 $A run "…" --prefer "claude:opus@low,codex"     # この順番で
python3 $A run "…" --prefer local:qwen3                 # 自分のパソコンで動かすAI
```

AIを試す順番は `~/.config/one-chat-kit/settings.json` で変えられます。このファイルがなくても動きます。

```json
{
  "ai": "codex",
  "modes": { "instant": ["local:qwen3", "claude:haiku"] },
  "local_url": "http://127.0.0.1:11434/v1",
  "use_api_keys": false
}
```

自分のパソコンで動かすAIは、Ollama や LM Studio のように、OpenAI互換の窓口があるものなら使えます。

## 知っておいてほしいこと

- `--allow-read` と `--allow-cmd` が効くのは Claude だけです。Codex には同じ決め方がないので、Codex が代わりに答えるときは、何も読めない形で動きます
- 使う量を増やす仕組みではありません。月額のプランの上限は、そのままです。上限をよけるためにアカウントを増やす使い方はしないでください
- 仕事の用件ごとに担当のAIを作りたくなったら、[`experts/`](../experts/README.md) へ。中では同じ仕組みで呼んでいます
