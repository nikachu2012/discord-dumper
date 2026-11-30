# discord-dumper

Discord のクライアント API (ユーザートークン) を使って、サーバーのチャンネル・スレッド・DM をダンプするツール。Python 3.10+ の標準ライブラリのみで動きます。

> ⚠️ ユーザートークンでの自動アクセス (セルフボット) は Discord の利用規約違反で、アカウント停止のリスクがあります。自己責任で、自分がアクセスできるデータのバックアップ用途に留めてください。トークンはパスワードと同等なので絶対に共有しないこと。

## トークンの取得

ブラウザ版 Discord で DevTools → Network タブを開き、任意の `/api/v9/...` リクエストの `Authorization` ヘッダーの値をコピー。

```sh
export DISCORD_TOKEN='xxxxx'
```

## GUI

```sh
python3 discord_dumper.py gui            # ブラウザが開く (DISCORD_TOKEN があれば自動ログイン)
python3 discord_dumper.py gui --port 8765 --no-browser
```

- 左でサーバー / DM を選び、チャンネルにチェックを入れて「ダンプ開始」。複数のサーバーにまたがって選択できます。
- カテゴリのチェックで配下のチャンネルを一括選択できます。閲覧権限のないチャンネルは 🔒 でグレーアウトします。
- 保存済みのチャンネル / DM は最初から選択された状態になり、件数と最終更新日時 (添付ファイルの取り残しがあればその件数も) が表示されます。自分でチェックを外したものは次回も外れたままです。選択内容とオプションはブラウザに記憶されるので、次回は「ダンプ開始」を押すだけで差分更新できます。
- 添付ファイルは既定でダウンロードします。以前のダンプで落としていなかった添付ファイル (保存残し) も、次のダンプでまとめて取得します。
- 「ライブ保存」を押すと、選択中のチャンネル / DM (と配下のスレッド) を WebSocket で受信してリアルタイムに保存し続けます (下記)。動いている間は上部に状態が表示され、クリックするとログを確認・停止できます。ダンプと同時に動かしても大丈夫です。
- 「保存済みをすべて更新」を押すと、選択内容に関係なく、出力先に保存済みのチャンネル / スレッド / DM をまとめて差分更新します (`dump saved` と同じ)。下のオプション (添付ファイル・再取得日数など) も効きます。
- 実行中はログが表示され、途中で中止できます (次回は続きから取得)。「結果を開く」でダンプした `index.html` をローカルファイル (file://) として既定のブラウザで開きます (開いたパスも表示されます)。
- サーバーは 127.0.0.1 でだけ待ち受け、起動時にターミナルに表示される鍵付き URL から開いたブラウザだけが操作できます。トークンはプロセスのメモリにだけ保持され、ファイルには保存されません。

## コマンドライン

```sh
python3 discord_dumper.py guilds                 # サーバー一覧
python3 discord_dumper.py channels <GUILD_ID>    # チャンネル一覧
python3 discord_dumper.py dms                    # DM 一覧

python3 discord_dumper.py dump guild <GUILD_ID>            # サーバー全体 (スレッド含む)
python3 discord_dumper.py dump guild <GUILD_ID> --only <CH_ID> <CH_ID>
python3 discord_dumper.py dump channel <CHANNEL_ID>        # 単一チャンネル / スレッド / DM
python3 discord_dumper.py dump dms                         # 全 DM
python3 discord_dumper.py dump all                         # 全サーバー + 全 DM
python3 discord_dumper.py dump saved                       # 保存済みのチャンネル / スレッド / DM だけを更新
python3 discord_dumper.py live                             # 保存済みのものをリアルタイムに保存し続ける (Ctrl+C で停止)

python3 discord_dumper.py render                           # 保存済みデータから HTML / txt を再生成 (トークン不要)
```

ダンプ後は `dump/index.html` をブラウザで開くと、サーバー / チャンネル / スレッド / DM の一覧から各ページに移動できます。

オプション (`dump` / `live`。`--only`, `--after`, `--before` は `dump` だけ):

| オプション | 説明 |
|---|---|
| `-o, --out DIR` | 出力先 (既定 `./dump`) |
| `--no-attachments` | 添付ファイルをダウンロードしない (既定ではダウンロードし、保存残しも取得する。以前の `--attachments` もそのまま使える) |
| `--no-threads` | スレッドを取得しない |
| `--after DATE` / `--before DATE` | 期間指定 (例 `2025-01-01`, `2025-01-01T09:00+09:00`) |
| `--format html,txt` | 出力形式 (既定は両方。`render` でも使える) |
| `--refresh-days N` | 直近 N 日分を取り直し、編集・削除・リアクションの変化を反映 |
| `--full` | 全期間を取り直して編集・削除を反映 (時間がかかる) |

共通: `--token`, `--delay 秒` (既定 0.3), `--bot` (Bot トークンを使う場合)

## 出力

```
dump/
  guilds/<サーバー名>_<id>/
    guild.json, channels.json
    <チャンネル名>_<id>/
      channel.json
      messages.jsonl      # API の生データ (古い順, 1 行 1 メッセージ)
      messages.html       # Discord 風の閲覧用ページ (検索付き)
      messages.txt        # 読みやすいテキスト
      state.json          # 差分更新用の状態 (最終メッセージ ID など)
      attachments/
      threads/<スレッド名>_<id>/...
  dms/<相手の名前>_<id>/...
  index.html              # 全体の目次
```

## 差分更新

同じコマンドを再実行すると差分だけを取得します。どのコマンドで取ったか覚えていなくても、`dump saved` で出力先にある保存済みのチャンネル / スレッド / DM をまとめて更新できます (新しいサーバーやチャンネルは増やしませんが、保存済みチャンネルにできた新しいスレッドは取得します)。

- 前回保存した最後のメッセージより新しいものだけを取得します。チャンネル / スレッドの `last_message_id` が前回から変わっていなければ、メッセージ取得の API を呼ばずにスキップします。
- 中断しても、次回は続きから再開します。
- `--refresh-days N` / `--full` を付けると、指定範囲の保存済みメッセージを取り直して比較します。
  - 編集されたメッセージは最新版に置き換わり、以前の内容は `_edits` に残ります (HTML では「編集履歴」)。
  - 削除されたメッセージは消さずに内容をそのまま残し、`_deleted: true` / `_deleted_at` を付けます (HTML / txt では「DELETED 削除を検知した日時」と表示)。
- チャンネル名やサーバー名が変わっても、ID で既存のディレクトリを探して使い続けます。
- `messages.jsonl` に追加している独自キー (`_files`, `_files_gone`, `_edits`, `_deleted`, `_deleted_at`) は `_` で始まります。

例: 毎日 cron で `dump saved --refresh-days 3` を回すと、新着と直近 3 日の編集・削除を追従できます。取りこぼしなく追いたいなら下のライブ保存を常駐させます。

## 添付ファイルの保存残し

添付ファイルの CDN の URL は署名付きで、1 日ほどで失効します。以前 `--attachments` なしでダンプしたメッセージなど、添付ファイルを落としていないメッセージが残っている場合は、次のダンプ (またはライブ保存の開始時) に `POST /attachments/refresh-urls` で URL を署名し直してからダウンロードします。

- 何件残っているかは `state.json` の `files_missing` に記録され、0 のチャンネルでは調べ直しません (古い `state.json` には無いので、最初の 1 回だけ全メッセージを確認します)。
- 削除済みなどでもう取得できないもの (署名し直せない / 404) は `_files_gone` に記録して、次回からは試しません。通信エラーなら次回また試します。
- 量が多いと時間がかかります。中断しても、取得済みのファイルは次回そのまま使われます。

## ライブ保存 (WebSocket)

discordx の Gateway クライアント (`src-tauri/src/gateway.rs`)と同じ流れ (Hello → Identify / Resume → Heartbeat、ゾンビ接続の検出、Reconnect / Invalid Session / Close code に応じた再接続) を標準ライブラリだけで実装し、受け取ったメッセージを保存済みのダンプにそのまま追記します。

```sh
python3 discord_dumper.py live                    # 出力先の保存済みチャンネル / スレッド / DM すべて
python3 discord_dumper.py live -o dump --no-attachments
```

- 対象は保存済みのチャンネル / DM (GUI では選択中のもの) と、その配下のスレッド (新しくできたスレッドも含む)。対象外のサーバーのイベントは保存しません。
- 新規・編集 (`_edits` に以前の内容)・削除・一括削除・リアクションを `messages.jsonl` に追記し、HTML / txt は変更が落ち着いてから (数秒〜30 秒ごとに) 作り直します。削除されたメッセージは消さずに残して「DELETED」と表示するだけです。添付ファイルは受け取った時点でダウンロードするので、すぐに消されたメッセージの本文も添付も残ります。
- 取りこぼしを作らないよう、開始時はまず対象を REST で差分取得してから (保存残しの添付ファイルも取得して) ライブ保存を始めます。接続が切れても Resume できれば Discord が抜けた分のイベントを送り直してくれます。Resume できずにセッションを作り直したときは、次にイベントが来たチャンネルから REST で取り直してから追記します。なので、ライブ保存と通常の `dump` (差分取得) はそのまま併用できます。
- Gateway の接続は 1 本で、受信したイベントのうちメッセージ関係だけを使います (インテント: GUILDS / GUILD_MESSAGES / GUILD_MESSAGE_REACTIONS / DIRECT_MESSAGES / DIRECT_MESSAGE_REACTIONS / MESSAGE_CONTENT)。Bot トークン (`--bot`) の場合は Developer Portal で MESSAGE CONTENT インテントを有効にしてください。
- 自分にだけ見えるメッセージ (エフェメラル) は REST で取り直せないので保存しません。
- ユーザートークンで Gateway に常時接続するのも、REST と同じくセルフボットの扱いです (冒頭の注意を参照)。

## その他
- HTML のアバター・カスタム絵文字・スタンプは Discord の CDN を参照します。添付ファイルはローカル保存したものを参照します (`--no-attachments` の場合は CDN の URL を参照しますが、一定期間で失効します)。
- スレッドはアクティブ・アーカイブ済みの両方を `threads/search` で列挙し、加えてメッセージから参照されているスレッドも取得します。フォーラムの投稿もスレッドとして保存されます。
- 閲覧権限のないチャンネルはスキップします。レート制限 (429) は自動で待機します。
