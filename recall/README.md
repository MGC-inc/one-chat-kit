# 過去の会話を検索するCLI

Claude Code と Codex の会話の記録は、あなたのパソコンの中にファイルとして残っています。それを、AIが自分で探して読めるようにします。

「前に作った見積もり、あれと同じ感じで」が通じるようになります。

## 入れ方

Claude Code（か Codex）に、こう頼んでください。

> https://github.com/MGC-inc/one-chat-kit の recall/README.md を読んで、過去の会話を検索できるようにして。何を変えるかを先に説明して。

Python 3.9以上だけで動きます。初めて探すときは、今までの会話を全部読むので、数分かかることがあります。次からは、増えた分だけを読みます。

## 使う命令

覚えなくて大丈夫です。AIが使います。

| 命令 | すること |
|---|---|
| `recall.py search "見積もり"` | 言葉で探して、短い一覧を出す。空白で区切ると、全部を含むもの。なければ、どれかを含むもの |
| `recall.py show 123 --around 4` | その番号の前後を読む |
| `recall.py fetch --entry-id 123 --full` | 会話をまるごと読む。`--thinking` で、AIが考えた跡も出す（記録に残っているときだけ） |
| `recall.py ask "単価は前にどう決めた？"` | 関係する会話を集めて、答えと出どころを出す |
| `recall.py ask "何を決めた？" --range last-week` | 期間をしぼる。`today` `yesterday` `this-week` `last-7-days` `2026-01-01..2026-01-31` も使える |
| `recall.py summarize --range yesterday` | 昨日したことの抜き書き。AIは使わない |
| `recall.py retrieve "見積もり"` | `ask` がAIに渡す材料だけを見る |
| `recall.py full-search "見積もり" --assistant --json` | 絞り込みを全部指定できる検索。点数や、会話のファイルの場所も出る |
| `recall.py knowledge add ~/notes --source notes` | メモや資料のフォルダ（.md .txt .csv）を足す。Notionから書き出したフォルダもそのまま使える |
| `recall.py knowledge search "定休日"` | 資料だけを探す。会話と一緒に探すなら `full-search "定休日" --include-knowledge` |
| `recall.py index` | 索引を全部見直す。`--force` で作り直す |
| `recall.py cache status` | `ask` の答えの作り置きを見る。`cache warm --range this-week` で先に作る |
| `recall.py snapshot export ...` | 選んだ会話だけを、別のパソコンで探せる1つのファイルに書き出す |

細かい使い方は、それぞれに `--help` を付けると出ます。

- いま話しているチャット自身は、結果に出しません。
- Codex が圧縮した古い会話（`.jsonl.zst`）を読むには、`brew install zstd` が要ります。
- Claude Code は、古い記録を自動で消すことがあります（`~/.claude/settings.json` の `cleanupPeriodDays`）。一度索引に入った会話は、元のファイルが消えても探せます。

## 外に送るもの

探すだけなら、何も送りません。`ask` だけは、見つけた会話の抜き書きを、**あなたがログインしている** `claude` か `codex` に渡します。送りたくないときは `--no-llm` を付けてください。

鍵やパスワードらしい文字は、索引に入れる前に「［伏せ字］」に変えます。完全ではないので、大事な鍵は会話に貼らないでください。

## 意味で探す（なくても動く）

「見積もり」と話した会話を、「金額の話」でも見つけたいときに使います。計算は全部、自分のパソコンの中です。

```bash
brew install ollama && brew services start ollama
ollama pull bge-m3                               # 約1.2GB
python3 recall/recall.py index --vectors         # 初回は全部の会話を計算するので、時間がかかる
python3 recall/recall.py search "金額の話" --semantic
```

`python3 -m pip install numpy` を入れると、速くなります。

## いつも新しくしておく（Mac。なくても動く）

探すたびに増えた分を読むので、普通は要りません。会話がとても多い人と、意味で探す人向けです。

```bash
brew install fswatch
python3 mesh/mesh.py always recall-watch "bash ~/one-chat-kit/recall/watch_agent_convos.sh"                                # 会話が止まって10秒たったら読む
python3 mesh/mesh.py always recall-vectors "bash ~/one-chat-kit/recall/run_embedding_backfill_once.sh" --every 3600         # 1時間ごとに、意味の索引を足す
python3 mesh/mesh.py always recall-watch --stop                                                                            # やめる
```

## 設定

書かなくても動きます。変えたいところだけ `~/.config/one-chat-kit/registry.json` に書きます。初期値は全部 [`kit_config.py`](kit_config.py) にあります。

```json
{
  "conversation_sources": { "claude": { "extra_projects_roots": ["~/work-account/projects"] } },
  "conversation_index": { "include_tool_output": false },
  "context_index": { "timezone": "Asia/Tokyo", "synthesis": { "provider": "auto" } },
  "knowledge_sources": { "notes": { "time_model": "timeless" } }
}
```

- `extra_projects_roots` は、アカウントを分けている人が、ほかの記録の場所を足すところ。
- `include_tool_output` を `true` にすると、コマンドの出力や、AIが読んだファイルの中身も探せます。索引は大きくなります。
- `conversation_index` の `min_vector_only_score`（初めは0.55）は、意味だけで探すときの近さの線。関係ないものが混ざるなら上げ、見つからないなら下げます。
- `provider` は `auto`（ある方）、`claude_cli`、`codex_cli`、`ollama`（全部自分のパソコンの中。`model` も書く）、`gemini`（自分の鍵を `GEMINI_API_KEY` に入れている人）。
- `timeless` は、書いた日で絞らない資料。

索引は `~/.local/share/one-chat-kit/` にあります。やめるときは、このフォルダの `agent-*.db` を消してください。元の会話には触りません。
