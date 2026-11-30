"""Gateway (WebSocket) で受け取ったメッセージを、保存済みのダンプにリアルタイムで追記する (ライブ保存)。

- 対象は保存済み (GUI では選択中) のチャンネル / DM と、その配下のスレッド。
- 新規・編集・削除・リアクションを messages.jsonl に追記し、HTML / txt は数秒おきにまとめて作り直す。
  添付ファイルは受け取った時点でダウンロードするので、すぐ消されたメッセージの添付も残る。
- 取りこぼし (保存残し) を作らないため、チャンネルに書き込む前に REST で差分を取得して最新にしてから追記する。
  開始時は対象をまとめて差分取得し、セッションが作り直されたとき (Resume できなかったとき) は
  次にイベントが来たチャンネルから取り直す。こうしておけば messages.jsonl の「最後の ID までは全部ある」
  という前提が崩れず、通常のダンプの差分取得とそのまま併用できる。
"""
from __future__ import annotations

import json
import queue
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import discord_dumper as dd
import gateway as gw
import render
from render import read_json, write_atomic

# 受け取るイベント
CHANNEL_EVENTS = {"CHANNEL_CREATE", "CHANNEL_UPDATE", "THREAD_CREATE", "THREAD_UPDATE"}
MESSAGE_EVENTS = {
    "MESSAGE_CREATE", "MESSAGE_UPDATE", "MESSAGE_DELETE", "MESSAGE_DELETE_BULK",
    "MESSAGE_REACTION_ADD", "MESSAGE_REACTION_REMOVE",
    "MESSAGE_REACTION_REMOVE_ALL", "MESSAGE_REACTION_REMOVE_EMOJI",
}
HANDLED = {"READY", "GUILD_CREATE", "THREAD_LIST_SYNC", *CHANNEL_EVENTS, *MESSAGE_EVENTS}

# Gateway のメッセージにだけ付いていて REST の形にはないキー
GATEWAY_ONLY_KEYS = ("guild_id", "member", "nonce", "channel_type")

EPHEMERAL = 1 << 6  # メッセージの flags

MAX_CACHED_CHANNELS = 32  # メッセージをメモリに載せておくチャンネル数
RENDER_IDLE = 3.0  # 最後の変更からこの秒数たったら HTML / txt を作り直す
RENDER_MAX_DELAY = 30.0  # 変更が続いていてもこの秒数ごとには作り直す
INDEX_INTERVAL = 30.0
MAX_LOG_LINES = 3000


def normalize(msg: dict[str, Any]) -> dict[str, Any]:
    """Gateway のメッセージを REST (messages.jsonl) と同じ形にする。"""
    out = {k: v for k, v in msg.items() if k not in GATEWAY_ONLY_KEYS}
    if out.get("mentions"):
        out["mentions"] = [{k: v for k, v in u.items() if k != "member"} for u in out["mentions"]]
    if isinstance(out.get("referenced_message"), dict):
        out["referenced_message"] = normalize(out["referenced_message"])
    return out


def _emoji_key(emoji: dict[str, Any] | None) -> str | None:
    emoji = emoji or {}
    return emoji.get("id") or emoji.get("name")


def apply_reaction(
    reactions: list[dict[str, Any]], event: str, d: dict[str, Any], me_id: str | None
) -> list[dict[str, Any]]:
    """リアクションのイベントを REST と同じ形の reactions 配列に反映した新しい配列を返す。"""
    if event == "MESSAGE_REACTION_REMOVE_ALL":
        return []
    key = _emoji_key(d.get("emoji"))
    out = [dict(r, count_details=dict(r.get("count_details") or {})) for r in reactions]
    if event == "MESSAGE_REACTION_REMOVE_EMOJI":
        return [r for r in out if _emoji_key(r.get("emoji")) != key]
    delta = 1 if event == "MESSAGE_REACTION_ADD" else -1
    burst = bool(d.get("burst")) or d.get("type") == 1
    r = next((r for r in out if _emoji_key(r.get("emoji")) == key), None)
    if r is None:
        if delta < 0:
            return out
        emoji = {k: v for k, v in (d.get("emoji") or {}).items() if k in ("id", "name", "animated")}
        r = {"emoji": emoji, "count": 0, "count_details": {"burst": 0, "normal": 0},
             "burst_colors": d.get("burst_colors") or [], "me_burst": False, "burst_me": False,
             "me": False, "burst_count": 0}
        out.append(r)
    field = "burst" if burst else "normal"
    r["count_details"][field] = max(0, r["count_details"].get(field, 0) + delta)
    r["count"] = max(0, r.get("count", 0) + delta)
    if burst:
        r["burst_count"] = r["count_details"]["burst"]
    if me_id and d.get("user_id") == me_id:
        if burst:
            r["me_burst"] = r["burst_me"] = delta > 0
        else:
            r["me"] = delta > 0
    return [r for r in out if r.get("count", 0) > 0]


@dataclass
class LiveChannel:
    """REST で最新にしたあと、ライブで追記しているチャンネル。"""

    ch: dict[str, Any]
    dir: Path
    synced_at: int  # 差分取得を始めた時点のイベント通し番号。これ以前のイベントは REST の結果に含まれている
    msgs: dict[str, dict[str, Any]] | None = None
    size: int = -1  # msgs を読んだ時点の messages.jsonl のサイズ (他のダンプが書き換えたら読み直す)
    dup_lines: int = 0  # 同じ ID の行の数 (多くなったら詰め直す)
    dirty_since: float | None = None
    changed_at: float = 0.0


Event = tuple[int, str, dict[str, Any]]


class LiveRecorder:
    """Gateway の受信スレッドと、保存スレッドの 2 本で動く。

    selection が None なら出力先に保存済みのもの全部、(guilds, dms) なら選択したチャンネル / DM が対象。
    """

    def __init__(
        self,
        api: dd.DiscordApi,
        out: Path,
        *,
        selection: tuple[dict[str, set[str]], set[str]] | None = None,
        attachments: bool = True,
        threads: bool = True,
        formats: set[str] = set(dd.FORMATS),
        refresh_from: int | None = None,
    ):
        self.api = api
        self.out = out
        self.selection = selection
        self.stop_event = threading.Event()
        self.dumper = dd.Dumper(
            api, out, attachments=attachments, threads=threads, formats=formats,
            refresh_from=refresh_from, stop=self.stop_event,
        )
        self.dumper.channel_hook = self._channel_hook
        self.queue: queue.Queue[Event] = queue.Queue()

        # Gateway スレッドが書くもの
        self.seq = 0  # 受け取ったイベントの通し番号
        self.session_seq = 1 << 62  # いまのセッションの READY の通し番号 (READY 前は何も同期済みにしない)
        self.ready = threading.Event()
        self.state = "idle"
        self.detail: str | None = None
        self.gateway: gw.Gateway | None = None

        self.running = False
        self.catching_up = True
        self.error: str | None = None
        self.started_at = time.time()
        self.stats = {"new": 0, "edit": 0, "delete": 0, "reaction": 0, "files": 0}

        # 保存スレッドだけが触るもの
        self.me_id: str | None = None
        self.targets: set[str] = set()
        self.target_guilds: set[str] = set()
        self.chinfo: dict[str, dict[str, Any] | None] = {}  # ID → {type, parent_id, guild_id} (None = 読めない)
        self.dirs: dict[str, Path] = {}  # 保存済みのチャンネル ID → ディレクトリ
        self.live: OrderedDict[str, LiveChannel] = OrderedDict()
        self.pending: dict[str, list[Event]] = {}
        self.dead: set[str] = set()  # 読めないチャンネル
        self.retry_at: dict[str, float] = {}
        self._sync_start: dict[str, int] = {}
        self._index_dirty = False
        self._index_at = 0.0

        self._lines: list[str] = []
        self._first_line = 0
        self._lock = threading.Lock()
        self._threads: list[threading.Thread] = []

    # ---- ログ / 状態

    def log_line(self, msg: str) -> None:
        line = f"[{time.strftime('%H:%M:%S')}] {msg}"
        with self._lock:
            self._lines.append(line)
            if len(self._lines) > MAX_LOG_LINES:
                drop = len(self._lines) - MAX_LOG_LINES
                del self._lines[:drop]
                self._first_line += drop

    def status(self, since: int = 0) -> dict[str, Any]:
        with self._lock:
            lines = self._lines[max(0, since - self._first_line):]
            nxt = self._first_line + len(self._lines)
        return {
            "running": self.running,
            "state": self.state,
            "detail": self.detail,
            "latency_ms": self.gateway.latency_ms if self.gateway else None,
            "catching_up": self.catching_up,
            "error": self.error,
            "stats": dict(self.stats),
            "targets": len(self.targets),
            "started_at": self.started_at,
            "lines": lines,
            "next": nxt,
        }

    def _on_status(self, state: str, detail: str | None) -> None:
        prev = self.state
        self.state, self.detail = state, detail
        if state == "ready" and prev != "ready":
            dd.log("Gateway に接続しました" + (f" ({detail})" if detail else ""))
        elif state == "reconnecting" and detail:
            dd.log(f"Gateway: 再接続します: {detail}")

    # ---- 開始 / 停止

    def start(self) -> None:
        """対象を決めてから (Gateway のイベントを振り分けられるように) 受信と保存のスレッドを起動する。"""
        dd.set_thread_log_hook(self.log_line)
        try:
            self._load_targets()
        finally:
            dd.set_thread_log_hook(None)
        if not self.targets:
            raise ValueError("ライブ保存の対象がありません。先にダンプするかチャンネルを選択してください")
        self.running = True
        for target, name in ((self._gateway_main, "live-gateway"), (self._worker_main, "live-worker")):
            t = threading.Thread(target=target, name=name, daemon=True)
            t.start()
            self._threads.append(t)

    def stop(self, wait: float = 30) -> None:
        self.stop_event.set()
        for t in self._threads:
            t.join(wait)

    def wait(self) -> None:
        for t in self._threads:
            while t.is_alive():
                t.join(0.5)

    # ---- Gateway スレッド

    def _gateway_main(self) -> None:
        dd.set_thread_log_hook(self.log_line)
        try:
            try:
                url = (self.api.get("/gateway") or {}).get("url") or gw.DEFAULT_URL
            except (dd.ApiError, OSError):
                url = gw.DEFAULT_URL
            self.gateway = gw.Gateway(
                self.api.token, self._on_dispatch, stop=self.stop_event, url=url,
                on_status=self._on_status, user_agent=dd.USER_AGENT,
            )
            self.gateway.run()
        except Exception as e:  # noqa: BLE001
            self.error = str(e)
            self.state, self.detail = "error", str(e)
            dd.log(f"ライブ保存を停止します: {e}")
        finally:
            self.stop_event.set()

    def _on_dispatch(self, t: str, d: Any) -> None:
        if t not in HANDLED or not isinstance(d, dict):
            return
        if t in MESSAGE_EVENTS or t in CHANNEL_EVENTS or t == "THREAD_LIST_SYNC":
            gid = d.get("guild_id")
            if gid and gid not in self.target_guilds:
                return  # 対象外のサーバー (キューに溜めない)
        elif t == "GUILD_CREATE" and d.get("id") not in self.target_guilds:
            return
        n = self.seq + 1
        if t == "READY":
            self.session_seq = n
        self.seq = n
        self.queue.put((n, t, d))
        if t == "READY":
            self.ready.set()

    # ---- 保存スレッド

    def _worker_main(self) -> None:
        dd.set_thread_log_hook(self.log_line)
        try:
            dd.log("Gateway に接続しています…")
            while not self.ready.wait(0.5):
                if self.stop_event.is_set():
                    return
            dd.log("=== 保存残しの取得: 対象を REST で最新にしてからライブ保存を始めます ===")
            try:
                self._catch_up()
            except (dd.Cancelled, KeyboardInterrupt):
                raise
            except Exception as e:  # noqa: BLE001
                dd.log(f"差分取得でエラー (届いたイベントのチャンネルから取り直します): {e}")
            self.catching_up = False
            self._render_index()
            dd.log("=== ライブ保存中 (新しいメッセージ・編集・削除・リアクションを保存します) ===")
            while not self.stop_event.is_set():
                self._drain(1.0)
                self._process(sync=True)
                self._maybe_render()
        except dd.Cancelled:
            pass
        except Exception as e:  # noqa: BLE001
            self.error = str(e)
            dd.log(f"エラー: {e}")
        finally:
            self.stop_event.set()
            try:
                self._drain(0)
                self._process(sync=False)
                self._maybe_render(force=True)
            except Exception as e:  # noqa: BLE001
                dd.log(f"終了処理でエラー: {e}")
            self.running = False
            self.state = "error" if self.error else "stopped"
            dd.log("ライブ保存を停止しました")

    def _load_targets(self) -> None:
        saved: dict[str, tuple[Path, dict[str, Any]]] = {}
        if self.out.is_dir():
            for cj in self.out.rglob("channel.json"):
                ch = read_json(cj)
                if ch and ((cj.parent / "messages.jsonl").exists() or ch.get("type") in dd.FORUM_TYPES):
                    saved[ch["id"]] = (cj.parent, ch)
        for cid, (d, ch) in saved.items():
            self.dirs[cid] = d
            self._learn(ch)
        if self.selection is None:
            self.targets = set(saved)
            self.target_guilds = {ch["guild_id"] for _, ch in saved.values() if ch.get("guild_id")}
        else:
            guilds, dms = self.selection
            self.targets = set(dms).union(*guilds.values())
            self.target_guilds = set(guilds)
        dd.log(f"対象: サーバー {len(self.target_guilds)} / チャンネル・DM {len(self.targets)}"
               + (" + 配下のスレッド" if self.dumper.threads else ""))

    def _catch_up(self) -> None:
        if self.selection is None:
            self.dumper.dump_saved()
            return
        guilds, dms = self.selection
        for gid, cids in guilds.items():
            try:
                self.dumper.dump_guild(gid, cids)
            except dd.ApiError as e:
                if e.status not in dd.SKIPPABLE_STATUS:
                    raise
                dd.log(f"サーバー {gid} を取得できないためスキップ: {e}")
        if dms:
            self.dumper.dump_dms(dms)

    def _channel_hook(self, phase: str, ch: dict[str, Any]) -> None:
        """Dumper がチャンネルを REST で取得する前後に呼ばれる。"""
        cid = ch["id"]
        if phase == "start":
            self._sync_start[cid] = self.seq
            return
        start = self._sync_start.pop(cid, self.seq)
        if phase == "skip":
            self.dead.add(cid)
            self.pending.pop(cid, None)
            return
        d = self.dumper.channel_dir(ch)
        self.dirs[cid] = d
        self._learn(ch)
        lc = self.live.get(cid)
        if lc:
            lc.ch, lc.dir, lc.synced_at = ch, d, start
        else:
            self.live[cid] = LiveChannel(ch, d, start)
        if self.catching_up:
            # 差分取得の合間に、最新になったチャンネルの分だけ溜まったイベントを書き込む
            self._drain(0)
            self._process(sync=False)

    # ---- イベントの振り分け

    def _learn(self, ch: dict[str, Any], guild_id: str | None = None) -> None:
        if ch.get("id"):
            self.chinfo[ch["id"]] = {
                "type": ch.get("type"),
                "parent_id": ch.get("parent_id"),
                "guild_id": ch.get("guild_id") or guild_id,
            }

    def _learn_guild(self, g: dict[str, Any]) -> None:
        for ch in [*g.get("channels", []), *g.get("threads", [])]:
            self._learn(ch, g.get("id"))

    def _update_meta(self, ch: dict[str, Any]) -> None:
        """保存済みチャンネルの名前変更などを channel.json に反映する。"""
        d = self.dirs.get(ch.get("id", ""))
        if not d or not (d / "channel.json").exists():
            return
        merged = (read_json(d / "channel.json") or {}) | ch
        write_atomic(d / "channel.json", json.dumps(merged, ensure_ascii=False, indent=2))
        if lc := self.live.get(ch["id"]):
            lc.ch = merged
            lc.dirty_since = lc.dirty_since or time.monotonic()

    def _drain(self, timeout: float) -> None:
        items: list[Event] = []
        try:
            items.append(self.queue.get(timeout=timeout) if timeout > 0 else self.queue.get_nowait())
            while True:
                items.append(self.queue.get_nowait())
        except queue.Empty:
            pass
        for n, t, d in items:
            try:
                self._route(n, t, d)
            except (dd.Cancelled, KeyboardInterrupt):
                raise
            except Exception as e:  # noqa: BLE001  1 件のおかしなイベントで止めない
                dd.log(f"{t} を処理できませんでした: {type(e).__name__}: {e}")

    def _route(self, n: int, t: str, d: dict[str, Any]) -> None:
        if t == "READY":
            self.me_id = (d.get("user") or {}).get("id")
            for g in d.get("guilds", []):
                if g.get("id") in self.target_guilds:
                    self._learn_guild(g)
            for ch in d.get("private_channels", []):
                self._learn(ch)
            return
        if t == "GUILD_CREATE":
            self._learn_guild(d)
            return
        if t in CHANNEL_EVENTS:
            self._learn(d)
            self._update_meta(d)
            return
        if t == "THREAD_LIST_SYNC":
            for th in d.get("threads", []):
                self._learn(th, d.get("guild_id"))
            return
        cid = d.get("channel_id")
        if cid and self._is_target(cid, d.get("guild_id")):
            self.pending.setdefault(cid, []).append((n, t, d))

    def _is_target(self, cid: str, guild_id: str | None) -> bool:
        if cid in self.dead:
            return False
        if cid in self.targets:
            return True
        if not guild_id or guild_id not in self.target_guilds or not self.dumper.threads:
            return False  # 対象外の DM / サーバー
        if cid not in self.chinfo:
            # READY に載っていなかったスレッドなど。1 回だけ REST で調べる
            try:
                self._learn(self.api.get(f"/channels/{cid}"))
            except dd.ApiError:
                self.chinfo[cid] = None
        info = self.chinfo.get(cid)
        return bool(info and info["type"] in dd.THREAD_TYPES and info.get("parent_id") in self.targets)

    # ---- 書き込み

    def _synced(self, cid: str) -> LiveChannel | None:
        lc = self.live.get(cid)
        return lc if lc and lc.synced_at >= self.session_seq else None

    def _process(self, sync: bool) -> None:
        """溜まったイベントを書き込む。sync なら、まだ最新にしていないチャンネルを REST で取り直してから。"""
        for cid in list(self.pending):
            if cid not in self.pending:
                continue
            lc = self._synced(cid)
            if lc is None and sync and self.retry_at.get(cid, 0) <= time.monotonic():
                self._sync(cid)
                lc = self._synced(cid)
            if lc is not None:
                events = self.pending.pop(cid)
                try:
                    self._flush(lc, events)
                except (dd.Cancelled, KeyboardInterrupt):
                    raise
                except Exception as e:  # noqa: BLE001
                    dd.log(f"{render.channel_title(lc.ch)}: {len(events)} 件のイベントを保存できませんでした: "
                           f"{type(e).__name__}: {e}")
                    lc.msgs = None  # 次は読み直す
            elif cid in self.dead:
                self.pending.pop(cid, None)

    def _sync(self, cid: str) -> None:
        """REST で差分取得して最新にする (取りこぼしを埋める)。結果は _channel_hook で受け取る。"""
        try:
            ch = self.api.get(f"/channels/{cid}")
            self.dumper._channel_cache[cid] = ch
            if ch.get("guild_id"):
                self.dumper.guild(ch["guild_id"])
            self.dumper.try_dump_channel(ch)
        except dd.Cancelled:
            raise
        except dd.ApiError as e:
            if e.status in dd.SKIPPABLE_STATUS:
                dd.log(f"# {cid}: 読めないためライブ保存の対象から外します: {e}")
                self.dead.add(cid)
                self.pending.pop(cid, None)
                return
            dd.log(f"# {cid}: 差分取得に失敗しました (1 分後に再試行): {e}")
            self.retry_at[cid] = time.monotonic() + 60
        except Exception as e:  # noqa: BLE001
            dd.log(f"# {cid}: 差分取得に失敗しました (1 分後に再試行): {e}")
            self.retry_at[cid] = time.monotonic() + 60

    def _load(self, lc: LiveChannel, store: dd.ChannelStore) -> dict[str, dict[str, Any]]:
        size = store.jsonl_size()
        if lc.msgs is None or lc.size != size:
            lc.msgs, lc.size = store.load(), size
            lc.dup_lines = store.lines_loaded - len(lc.msgs)
        self.live.move_to_end(lc.ch["id"])
        for other in list(self.live.values())[:-MAX_CACHED_CHANNELS]:
            if other.dirty_since is None:
                other.msgs = None
        return lc.msgs

    def _flush(self, lc: LiveChannel, events: list[Event]) -> None:
        counts = dict.fromkeys(("new", "edit", "delete", "reaction"), 0)
        files_before = self.dumper.files_downloaded
        with dd.channel_lock(lc.ch["id"]):
            store = dd.ChannelStore(lc.dir)
            msgs = self._load(lc, store)
            lines: list[dict[str, Any]] = []
            for n, t, d in events:
                for msg, kind in self._apply(lc, msgs, n, t, d):
                    if msg["id"] in msgs:
                        lc.dup_lines += 1
                    msgs[msg["id"]] = msg
                    lines.append(msg)
                    counts[kind] += 1
            if not lines:
                return
            with open(store.jsonl, "a", encoding="utf-8") as f:
                f.write("".join(json.dumps(m, ensure_ascii=False) + "\n" for m in lines))
            store.save_state(msgs)
            lc.size = store.jsonl_size()
        now = time.monotonic()
        lc.dirty_since = lc.dirty_since or now
        lc.changed_at = now
        files = self.dumper.files_downloaded - files_before
        for k, v in counts.items():
            self.stats[k] += v
        self.stats["files"] += files
        labels = {"new": "新規", "edit": "編集", "delete": "削除", "reaction": "リアクション"}
        summary = " / ".join(f"{labels[k]} {v}" for k, v in counts.items() if v)
        if files:
            summary += f" / 添付 {files}"
        dd.log(f"{render.channel_title(lc.ch)}: {summary}")

    def _apply(
        self, lc: LiveChannel, msgs: dict[str, dict[str, Any]], n: int, t: str, d: dict[str, Any]
    ) -> list[tuple[dict[str, Any], str]]:
        """1 イベント分の、書き込むべきメッセージの新しい版と種類を返す。"""
        # 差分取得より前に届いたイベントの状態は REST の結果に含まれている (削除だけは反映する)
        stale = n <= lc.synced_at
        if t in ("MESSAGE_DELETE", "MESSAGE_DELETE_BULK"):
            out = []
            for mid in d.get("ids") or [d.get("id")]:
                old = msgs.get(mid)
                if old and not old.get("_deleted"):
                    out.append((old | {"_deleted": True, "_deleted_at": dd.now_iso()}, "delete"))
            return out
        if t in ("MESSAGE_CREATE", "MESSAGE_UPDATE") and (not d.get("id") or (d.get("flags") or 0) & EPHEMERAL):
            return []  # 自分にだけ見えるメッセージは REST で取れず、取り直すと削除扱いになるので保存しない
        if t == "MESSAGE_CREATE":
            msg = normalize(d)
            old = msgs.get(msg["id"])
            if old is not None:
                return [] if stale else self._updated(lc, old, msg)
            if self.dumper.attachments:
                self.dumper._save_attachments(lc.dir, msg)
            return [(msg, "new")]
        if stale:
            return []
        if t == "MESSAGE_UPDATE":
            old = msgs.get(d.get("id"))
            if old is None:
                if "author" not in d or "timestamp" not in d:
                    return []  # 部分的な更新で、元のメッセージも持っていない
                msg = normalize(d)
                if self.dumper.attachments:
                    self.dumper._save_attachments(lc.dir, msg)
                return [(msg, "edit")]
            if old.get("_deleted"):
                return []
            new = {k: v for k, v in old.items() if not k.startswith("_")} | normalize(d)
            return self._updated(lc, old, new)
        if t.startswith("MESSAGE_REACTION"):
            old = msgs.get(d.get("message_id"))
            if not old or old.get("_deleted"):
                return []
            before = old.get("reactions") or []
            after = apply_reaction(before, t, d, self.me_id)
            if after == before:
                return []
            new = dict(old)
            if after:
                new["reactions"] = after
            else:
                new.pop("reactions", None)
            return [(new, "reaction")]
        return []

    def _updated(
        self, lc: LiveChannel, old: dict[str, Any], new: dict[str, Any]
    ) -> list[tuple[dict[str, Any], str]]:
        self.dumper._carry_over(old, new)
        files = self.dumper.attachments and self.dumper._save_attachments(lc.dir, new)
        if not files and dd.fingerprint(old) == dd.fingerprint(new):
            return []
        return [(new, "edit")]

    # ---- HTML / txt

    def _maybe_render(self, force: bool = False) -> None:
        """変更のあったチャンネルの HTML / txt を作り直す。force (終了時) なら重複行も詰める。"""
        now = time.monotonic()
        for lc in list(self.live.values()):
            due = lc.dirty_since is not None and (
                force or now - lc.changed_at >= RENDER_IDLE or now - lc.dirty_since >= RENDER_MAX_DELAY)
            if not due and not (force and lc.dup_lines):
                continue
            try:
                self._render(lc, compact=force, html=due)
            except OSError as e:
                dd.log(f"{render.channel_title(lc.ch)}: 書き出しに失敗しました: {e}")
                lc.dirty_since = None
        if self._index_dirty and (force or now - self._index_at >= INDEX_INTERVAL):
            self._render_index()

    def _render(self, lc: LiveChannel, compact: bool, html: bool = True) -> None:
        with dd.channel_lock(lc.ch["id"]):
            store = dd.ChannelStore(lc.dir)
            msgs = self._load(lc, store)
            if lc.dup_lines and (compact or lc.dup_lines >= max(200, len(msgs) // 10)):
                store.compact(msgs)
                store.save_state(msgs)
                lc.size, lc.dup_lines = store.jsonl_size(), 0
            if html:
                self.dumper.render_channel(lc.dir, lc.ch, store.sorted(msgs))
        if html:
            lc.dirty_since = None
            self._index_dirty = True

    def _render_index(self) -> None:
        if "html" in self.dumper.formats:
            render.render_index(self.out)
        self._index_dirty = False
        self._index_at = time.monotonic()
