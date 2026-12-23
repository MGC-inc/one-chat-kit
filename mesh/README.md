# mesh　離れたパソコンを、自分だけの網でつなぐ

二つあります。まず `mesh.py` で足りるか試してください。

| | 向いている人 | 必要なもの |
|---|---|---|
| `mesh.py` | 2〜5台。1台は外から届く場所にある | wireguard-tools |
| `hub/` | 台数が多い。住所が変わる機械がある。つないでよい向きを決めたい | wireguard-tools、Node 22.5以上、外から見える自分のURL |

## Claude Codeへの頼み方

> このフォルダの mesh/README.md を読んで、家のMac miniとこのノートを mesh.py でつないでください。sudo が要る行は、実行せずに私に見せてください。

## mesh.py

| 命令 | すること |
|---|---|
| `python3 mesh.py init mini --endpoint home.example.com:51820` | まとめ役の1台を決める |
| `python3 mesh.py add laptop` | 機械を足す |
| `python3 mesh.py remove laptop` | 機械を外す。そのあと、まとめ役の設定を書き出して入れ直す |
| `python3 mesh.py conf laptop` | その機械に入れる設定を書き出す |
| `python3 mesh.py status` | どれが起きているか |
| `python3 mesh.py run mini "uptime"` | 離れた機械で命令を一つ動かす |
| `python3 mesh.py always backup "python3 ~/backup.py" --every 900` | このMacで15分おきに動かす。やめるときは `--stop` |

## hub

1. `python3 hub/setup.py init`　合言葉を作る
2. `python3 hub/setup.py run`　ハブを動かす。外の機械からは、自分のドメインのHTTPSを通してつなぎます
3. `python3 hub/setup.py first laptop --hub https://mesh.example.com`　この機械を登録する。最後に出る `sudo` の行は自分で打つ
4. `mesh invite mini`　出てきた1行を、足したいMacで動かす

| 命令 | すること |
|---|---|
| `mesh status` / `mesh devices` | 起きている機械 / 全部の機械とつないでよい向き |
| `mesh invite` / `mesh enroll --linux` / `mesh windows` | Mac / Linux / Windows を足す |
| `mesh remove` | 機械を網から外す。その機械の鍵は、その場で使えなくなる |
| `mesh allow` | この機械で、下の「はじめは切ってあること」を入れる・切る |
| `mesh link A B` / `mesh unlink A B` | AからBへつないでよい / やめる |
| `mesh connect` / `mesh ssh` | つなぐ / 中に入る |
| `mesh send` / `mesh fetch` | ファイルを送る / 取ってくる |
| `mesh repair` / `mesh update` / `mesh forget` | 直す / 新しくする / 覚えた鍵を忘れる |
| `mesh profile` / `mesh deploy-user` | 作業用の利用者を調べる / 作る |
| `mesh project …` | どの機械で何を動かすかの受け持ちと同期 |
| `mesh remote` / `mesh desktop` | 相手のClaudeに頼む / Windowsの画面を操作する |
| `mesh server-commands` | 番号で選ぶ一覧 |

設定は `~/.config/one-chat-kit/mesh-hub.json` に足します。`MESH_ALERT_WEBHOOK`（SlackやDiscordの知らせ先）、`MESH_ALERT_COMMAND`、`MESH_ADMIN_DEVICE`、`MESH_RELAY_DEVICE`、`MESH_NET_PREFIX`、`MESH_PUBLIC_PATH`。

## 先に知っておくこと

- `hub/` は、私が毎日使っているものから、自分の機械の名前や鍵を抜き、安全のために作り直した所が多い版です。この形では、ハブと命令を1台の中で確かめただけで、見張り役、招待、Windowsの入れ方は、まだ本物の機械で通して試していません。まず、困っても直せる1台で試してください。うまくいかない所は [Issues](https://github.com/MGC-inc/one-chat-kit/issues) に書いてもらえると助かります。
- ハブを握った人は、機械どうしのつながりを変えられます。下の二つを入れた機械は、中まで動かせます。合言葉と `~/.wg-mesh` は人に見せないでください。
- 合言葉は機械ごとに違います。招待は一回だけ使え、24時間で切れます。
- ハブは、はじめはこの機械の中（127.0.0.1）だけで待ちます。外から使うときは、必ずHTTPSを通してください。`http://` の住所には、合言葉を送りません。
- `mesh invite` で足したMacでは、リモートログイン（SSH）が入ります。同じWi-Fiの機械からも入口が見えるので、Macのパスワードは強いものにしてください。家のルーターにも、WireGuard用の通り道を一つ開けます。開けたくなければ `--no-upnp` を付けます。スリープもしなくなります。
- 見張り役は管理者の権限で動き、`~/.wg-mesh` とHomebrewの中のものを使います。その利用者として動く悪いプログラムは、管理者になれます。心当たりのないものを入れる機械では使わないでください。
- `mesh enroll` の鍵は画面に出さず、`~/.wg-mesh/enroll-名前/` に置きます。運び終えたら消してください。
- `--full` と `--sudo-nopasswd` は、相手のMacに管理者の利用者を作ります。自分の機械だけに使ってください。
- `mesh windows` は、そのPCを眠らない・画面を自動でロックしない設定にします。出てきた1行は、一回だけ、同じWi-Fiの中で使えます。1行の中に合言葉が入っているので、人に見せないでください。

## はじめは切ってあること

どちらも、その機械の前で入れます。ハブからは入れられません。

| 命令 | 入れるとできること | 切ってある理由 |
|---|---|---|
| `mesh allow update on` | ハブに置いた新しい版を、自分で取り込む。`mesh update` | 版に署名がなく、ハブを取られると、その機械も取られるため |
| `mesh allow remote-admin on` | `mesh deploy-user`、`mesh project deploy` と `sync`、新しいSSHの鍵を受け取る `mesh repair` | ハブから管理者を作り、命令を動かせるため |

切ったまま新しくするときは、キットの `hub/public/bootstrap` にある `wg-agent.py` と `mesh` を入れ直します。Linuxでは `/etc/wg-mesh/agent.json` に `"allow_update": true` のように書きます。

## やめるとき

1. 外す機械で `sudo bash ~/.wg-mesh/uninstall.sh`（Linuxは `/etc/wg-mesh/uninstall.sh`）。先に `--dry-run` を付けると、消すものだけを見られます。Windowsは `hub/tools/windows-installer/uninstall.ps1` を管理者のPowerShellで動かします
2. 管理する機械で `mesh remove 名前`。なくした機械は、これだけでも入れなくなります
3. ハブをやめるときは `setup.py run` を止め、`~/.config/one-chat-kit/mesh-hub.json` と `~/.local/share/one-chat-kit/mesh-hub` を消します
4. `mesh.py` をやめるときは、`mesh.py always 名前 --stop` で仕事を止め、各機械のWireGuardから設定を外し、`~/.config/one-chat-kit/mesh.json` を消します

リモートログイン、スリープの設定、`--full` で作った利用者は残ります。戻し方は `uninstall.sh` の最後に出ます。
