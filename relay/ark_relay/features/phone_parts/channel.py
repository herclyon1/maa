"""手机主通道与指令编排层：Mailbox（ntfy 长连接 + COS cmd/* 离线持久化补收）、指令执行/排队、StatePusher 与状态拼装。

严格遵循 BLOCKER-02 双通道持久化契约：
- 开机 `fetch()` 除读 ntfy 积压外，做 1 次腾讯云 COS `cmd/*` 补收（配置 7 天、即时开跑 12 小时，执行/失效/畸形后立即 DELETE）；
- 在线 `ntfy` 正常连接时保持秒级实时送达，并附带低频有界 COS 安全兜底巡检（默认每 60s 最多 1 次 LIST），防手机侧 42908 仅写 COS 时在线收不到；
- 当 `ntfy` 断流或本机限流（429/42908 / quota.full()）时启用指数退避（30s -> 60s -> 120s）`LIST` COS `cmd/*` 补收；
- 在线经 ntfy 执行后异步清理对应 COS 副本，防止 COS 堆积及 `SEEN_KEEP=2000` 溢出重放；
- 跨通道按 `(动作, 目标键)` 维护单调时间戳守卫，杜绝旧指令乱序覆盖已执行的新设置。
"""
from __future__ import annotations

import contextlib
import functools
import json
import logging
import os
import queue
import socket
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

from ark_relay.core import config, texts
from ark_relay.core.config import SERVER_TZ
from ark_relay.features.phone_parts.mas_options import SHOWN, _options
from ark_relay.features.phone_parts.monthcard import (
    DISPATCHING_ACTIONS,
    QUEUED,
    RESENT,
    CmdQueue,
    cmd_expired,
    item_sent,
    status,
)
from ark_relay.features.phone_parts.wire import (
    BLIND_KEEP,
    COS_FALLBACK_BACKOFF,
    COS_IMMEDIATE_ACTIONS,
    COS_IMMEDIATE_MAX_AGE,
    COS_ONLINE_SWEEP_SEC,
    COS_TIMEOUT,
    MARK_SAVE_SEC,
    NTFY,
    NTFY_CACHE_SEC,
    NOTICE_STOP_AT,
    SEEN_KEEP,
    SEEN_WAIT_WHY,
    Quota,
    SeenUnread,
    _bj,
    _idle_timeout,
    _ntfy_code,
    _retry_after,
    _UA,
    _why,
    cmd_dedup_id,
    cos_cmd_key,
    cos_delete,
    cos_put,
    fetch_cos_cmds,
    pack,
    pack_chunks,
    stale_cmd,
    stamp,
    state_key,
    unpack,
)

log = logging.getLogger("ark.phone")
_REAL_SLEEP = time.sleep


def _cmd_order_key(body: "dict | None") -> "tuple[str, str] | None":
    """提取需要跨通道防乱序覆盖的配置/开关类指令主键 `(类别, 目标键)`。

    仅覆盖「把某个配置或开关改成某值」的指令；即时触发或累加类动作（如 run_now / estop / refresh / watch / monthcard）不在此列。
    """
    if not isinstance(body, dict):
        return None
    action = str(body.get("action") or "").strip()
    if action == "set_master":
        return ("set_master", f"{body.get('game') or ''}:{body.get('path') or ''}")
    if action == "set_config":
        return ("set_config", f"{body.get('script') or ''}:{body.get('path') or ''}")
    if action in ("set_stage", "set_medicine", "set_wait_time",
                  "weekly_boss", "skip_shutdown", "debug_mode",
                  "tacet_shots", "echo_farm_until"):
        return (action, "")
    if action in ("skip_today", "unskip_today"):
        # skip_today 与 unskip_today 操作同一队列的跳过状态，共用主键防止旧跳过覆盖新恢复
        return ("skip_today_state", str(body.get("queue") or "").strip())
    return None


def _cmd_order_ts(body: "dict | None") -> "int | None":
    """提取指令发出时刻（毫秒级整数）：委派给 OrderLedger 核验 5 分钟远未来偏斜，防止偏快手机时钟毒化顺序账。"""
    from ark_relay.features.phone_parts.order_ledger import sanitize_cmd_ts  # noqa: PLC0415
    return sanitize_cmd_ts(body)


class Mailbox:
    """手机信箱核心类：开机补收（ntfy + COS cmd/*）、在线长连接监听 + 有界 COS 兜底巡检、以及状态发布（COS + ntfy）。"""

    # 在线异步清理 COS 副本队列上限（匹配 SEEN_KEEP，防止极端突发下占内存）
    COS_CLEANUP_QUEUE_MAX = 2048
    # 持久化防乱序时间戳账本（queues/phone_order）最多保留最近活跃的多少个配置主键
    ORDER_KEEP = 256

    def __init__(self, topic: str, pin: str, state_dir: Path, cos=None, cmd_cos=None):
        self.topic = (topic or "").strip()
        self.pin = (pin or "").strip()
        self.state_dir = Path(state_dir)
        self.quota = Quota(self.state_dir)
        # 主状态/心跳 COS 桶（state_cos）；None 时退回 ntfy 分片发送
        self.cos = cos
        # 离线指令只写桶（diag_cos，默认 ark-diag-1315873325）；None 时仅走 ntfy
        self.cmd_cos = cmd_cos
        # 由 _start_phone_channel 置 True 时，把开机 COS 指令的 DELETE 延后到指令真正执行完成之后
        self._defer_cos_delete = False
        # 由 _start_phone_channel 置 True 时，把开机/迟到积压的去重与防乱序认领延后到逐条执行前的一刻
        self._defer_claim = False
        # 由 _start_phone_channel 置 True 表示开机积压在后台线程并行补收，初始长连接从开机时刻起订阅
        self._boot_async = False
        self.cos_cmd_error = ""
        self._cos_cmd_down: "float | None" = None
        self._seen: list[str] = []
        self._seen_loaded = False
        self._cmd_lock = threading.RLock()
        # 可重入 COS 巡检互斥锁：串行化开机补收与在线/退避巡检，绝不允许两路同时 LIST/GET 同一批 cmd/* 对象
        self._cos_sweep_lock = threading.RLock()
        self._read_tls = threading.local()
        # 兼容默认 fetch()（已预登记 _seen）随后再逐条调用 claim_for_exec/dispatch_one 的一次性交接令牌
        self._fetched_unclaimed: dict[int, str] = {}
        # 每个 `(类别, 目标键)` 已执行的最新指令毫秒时间戳（同步落盘 queues/phone_order），防跨通道或重启后旧值回盖
        self._applied_order: dict[tuple[str, str], int] = {}
        # 单线程异步清理在线 ntfy 已执行指令对应的 COS 副本（惰性启动，不阻塞实时长连接）
        self._cleanup_lock = threading.Lock()
        self._cleanup_cond = threading.Condition(self._cleanup_lock)
        self._cleanup_q: "queue.Queue[str | None] | None" = None
        self._cleanup_pending: set[str] = set()
        self._cleanup_stop = threading.Event()
        self._stop_ev = threading.Event()
        self._cleanup_thread: "threading.Thread | None" = None
        self._mark_lock = threading.Lock()
        try:
            self._ensure_seen()
        except SeenUnread as exc:
            log.info("开机拿不到手机指令去重名单（%s），读回来之前不读信箱、不重跑旧指令", exc)
        self._resp = None
        self._publish_lock = threading.RLock()
        self.last_error = ""
        self.backlog_missed = False
        self.backlog_why = ""
        self.backlog_late: "dict | None" = None
        self.connected = False
        self.down_since: "float | None" = None
        self.drops: "list[dict]" = []
        self.last_route = ""
        self._mark: "int | None" = None
        self._sleep = time.sleep
        self._prev_mark = self._load_mark()
        self._mark_saved: "int | None" = None
        self.blind: "dict | None" = None
        self._booted = int(time.time())
        if self.enabled:
            self._note_blind(self._booted)

    @property
    def enabled(self) -> bool:
        return bool(self.topic and self.pin)

    # ---------- 信箱空窗记录（ntfy 12 小时缓存外的时间段） ----------

    def _load_mark(self) -> "int | None":
        try:
            v = self._store().get("queues", "phone_mark")
        except Exception:
            log.warning("上次读手机信箱读到哪儿没读出来，这次开机不判断有没有读不到的时段", exc_info=True)
            return None
        return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None

    def _save_mark(self, *, force: bool = False, upto: "int | None" = None) -> None:
        """定期把信箱已读时刻落盘，用于下次开机判断有没有超出 ntfy 缓存的空窗。"""
        with self._mark_lock:
            m = upto if upto is not None else self._mark
            if m is None:
                return
            m = int(m)
            if self._mark_saved is not None and (m <= self._mark_saved or
                                                 (not force and m - self._mark_saved < MARK_SAVE_SEC)):
                return
        try:
            self._store().set("queues", "phone_mark", m)
        except OSError:
            log.warning("手机信箱读到哪儿没存下来，下次开机算读不到的时段会偏长", exc_info=True)
            return
        with self._mark_lock:
            if self._mark_saved is None or m > self._mark_saved:
                self._mark_saved = m

    def _note_blind(self, read_at: int) -> None:
        """若距上次读取已超过 ntfy 12 小时缓存，记录这段信箱空窗到 state.json 供 App 展示。"""
        prev = self._prev_mark
        if prev is None:
            return
        edge = int(read_at) - NTFY_CACHE_SEC
        if prev >= edge:
            return
        gap = {"from": int(prev), "to": edge, "boot": self._booted}
        if gap == self.blind:
            return
        self.blind = gap
        try:
            store = self._store()
            kept = store.get("queues", "phone_blind")
            kept = [g for g in kept if isinstance(g, dict) and g.get("boot") != gap["boot"]] \
                if isinstance(kept, list) else []
            store.set("queues", "phone_blind", [*kept, gap][-BLIND_KEEP:])
        except OSError:
            log.warning("读不到的时段没存下来，手机上这次看不到", exc_info=True)
        log.info("📱 上次读到手机信箱是 %s，这次 %s 读，隔了 %.1f 小时，超过 ntfy 只留 %d 小时："
                 "%s 到 %s 之间手机发的指令已被 ntfy 清掉，机器读不到（状态里 relay.信箱空窗 带着这一段）",
                 _bj(prev), _bj(read_at), (int(read_at) - prev) / 3600, NTFY_CACHE_SEC // 3600,
                 _bj(prev), _bj(edge))

    # ---------- 跨通道已处理指令去重表（queues/phone_seen） ----------

    def _store(self):
        from ark_relay.core.statestore import StateStore  # noqa: PLC0415
        return StateStore(self.state_dir)

    @staticmethod
    def _encode_order_key(key: "tuple[str, str]") -> str:
        """把 `(类别, 目标键)` 编码为可落盘到 state.json 的单串主键。"""
        return f"{key[0]}|{key[1]}"

    @staticmethod
    def _decode_order_key(raw: str) -> "tuple[str, str] | None":
        """把 state.json 里的防乱序主键还原回 `(类别, 目标键)`；格式损坏时返回 None。"""
        if not isinstance(raw, str) or "|" not in raw:
            return None
        cat, target = raw.split("|", 1)
        return (cat, target) if cat else None

    def _ensure_seen(self) -> None:
        if self._seen_loaded:
            return
        from ark_relay.features.phone_parts.order_ledger import OrderLedger  # noqa: PLC0415
        store = self._store()
        try:
            data = store.get("queues", "phone_seen", fresh=True)
        except OSError as exc:
            raise SeenUnread(f"{SEEN_WAIT_WHY}（{type(exc).__name__}）") from exc
        disk = [str(x) for x in data] if isinstance(data, list) else []
        self._seen = list(dict.fromkeys([*disk, *self._seen]))[-SEEN_KEEP:]
        # 同一次 state.json 刷新顺手加载防乱序账（由 OrderLedger 自动丢弃非法值与超 5 分钟远未来条目）
        loaded = OrderLedger(keep=self.ORDER_KEEP).load_dict(store.get("queues", "phone_order"))
        for dk, rv in loaded.items():
            prev = self._applied_order.get(dk)
            if prev is None or rv > prev:
                self._applied_order[dk] = rv
        self._seen_loaded = True

    def _save_order(self) -> None:
        """把配置/开关主键已执行的最新毫秒时刻合并写入 state.json（queues/phone_order），防重启后旧指令回盖。"""
        if not self._seen_loaded:
            return
        from ark_relay.features.phone_parts.order_ledger import OrderLedger  # noqa: PLC0415
        ledger = OrderLedger(keep=self.ORDER_KEEP)
        snap = dict(self._applied_order)

        def _merge(cur):
            return ledger.merge_snapshot(cur, snap)

        try:
            self._store().update("queues", "phone_order", _merge)
        except OSError:
            log.warning("手机指令的新旧顺序记录写不进状态文件，重启后旧指令会盖回新设置", exc_info=True)

    def _save_seen(self) -> None:
        if not self._seen_loaded:
            log.warning("已处理指令名单开机还没读回来，暂不覆写 state.json 里的 phone_seen")
            return
        snap = list(self._seen[-SEEN_KEEP:])

        def _merge(cur):
            prev = [str(x) for x in cur] if isinstance(cur, list) else []
            return list(dict.fromkeys([*prev, *snap]))[-SEEN_KEEP:]

        try:
            self._store().update("queues", "phone_seen", _merge)
        except OSError:
            log.warning("处理过的消息 id 存不下来，同一条指令可能被执行两次",
                        exc_info=True)

    # ---------- 状态发布（COS 优先 + ntfy 短通知/分片兜底） ----------

    INLINE_MAX = 4096
    MAX_BODY = INLINE_MAX
    CHUNK_ROOM = 400

    def publish(self, body: dict, kind: str = "state") -> bool:
        """把状态推到手机可读的地方（COS 存成功或 ntfy 整包/全分片发通均返回 True）。"""
        with self._publish_lock:
            return self._publish_locked(body, kind)

    def _publish_locked(self, body: dict, kind: str = "state") -> bool:
        self.last_error = ""
        self.last_route = ""
        if not self.enabled:
            self.last_error = "没配手机信箱"
            return False
        data = pack(self.pin, body, kind).encode("utf-8")
        if len(data) > self.INLINE_MAX:
            packed = pack(self.pin, body, kind, gz=True).encode("utf-8")
            if len(packed) < len(data):
                log.info("状态 %d 字节，压缩到 %d 字节", len(data), len(packed))
                data = packed
        cos_why = ""
        if kind == "state" and self.cos is not None:
            cos_why = self._cos_put(data)
        stored = kind == "state" and self.cos is not None and not cos_why
        if len(data) <= self.INLINE_MAX:
            if self._post(data, kind):
                self._carried_by_ntfy(cos_why)
                self.last_route = "腾讯云" if stored else "手机信箱"
                return True
            if stored:
                self._carried_by_cos("state")
                self.last_error = ""
                self.last_route = "腾讯云"
                return True
            self.last_error = self._both(cos_why, self.last_error)
            return False
        if stored:
            self._notice(data)
            self.last_route = "腾讯云"
            return True
        parts = pack_chunks(self.pin, body, kind,
                            self.INLINE_MAX - self.CHUNK_ROOM)
        log.info("状态 %d 字节，切成 %d 条普通消息发（附件只活 3 小时，消息活 12 小时）",
                 len(data), len(parts))
        for n, piece in enumerate(parts):
            if not self._post(piece.encode("utf-8"), kind):
                if n + 1 < len(parts):
                    log.info("第 %d/%d 片没发出去（%s），这一份状态剩下的 %d 片不发了"
                             "（缺一片手机也拼不起来，手机上留着上一份完整的）",
                             n + 1, len(parts), self.last_error, len(parts) - n - 1)
                self.last_error = self._both(
                    cos_why, f"切成 {len(parts)} 片发 ntfy，第 {n + 1} 片没发出去：{self.last_error}")
                return False
        self._carried_by_ntfy(cos_why)
        self.last_route = "手机信箱"
        return True

    @staticmethod
    def _carried_by_ntfy(cos_why: str) -> None:
        """腾讯云 COS 拒绝存状态、靠手机信箱补发：属于真实通道故障，保持 warning 直推企微群。"""
        if cos_why:
            log.warning("状态没存上腾讯云，这一份改走手机信箱发到了\n腾讯云：%s", cos_why)

    def _carried_by_cos(self, what: str) -> None:
        """手机信箱发送失败但腾讯云 COS 已存上：配额用完时仅记 info（配额满已单独报群），其余真实失败直推企微群。"""
        if self.quota.full():
            log.info("状态已存到腾讯云 COS；ntfy 上%s没发出去（%s），App 打开或刷新时照样读得到",
                     "那一条" if what == "state" else "的通知", self.last_error)
            return
        log.warning("状态%s没发到手机信箱，状态已存到腾讯云，手机打开或刷新时照样读得到\n手机信箱：%s",
                    "" if what == "state" else "的通知", self.last_error)

    @staticmethod
    def _both(cos_why: str, ntfy_why: str) -> str:
        if cos_why:
            return f"腾讯云 COS 没存上（{cos_why}），ntfy 也没发出去（{ntfy_why}）"
        return ntfy_why

    def _notice(self, data: bytes) -> None:
        total = self.quota.total()
        if total >= NOTICE_STOP_AT:
            log.info("状态已存到腾讯云 COS；ntfy 今天已用 %d 条（到 %d 条就不发通知），"
                     "App 打开或刷新时读得到", total, NOTICE_STOP_AT)
            return
        if not self._post(f"state {int(time.time())} {len(data)}".encode("ascii"), "state"):
            self._carried_by_cos("notice")
            self.last_error = ""

    COS_TIMEOUT = COS_TIMEOUT

    def _cos_put(self, data: bytes) -> str:
        why = cos_put(self.cos, state_key(self.topic), data, self.COS_TIMEOUT)
        if why:
            log.info("状态没能存到腾讯云 COS（%s），这一份改走 ntfy", why)
        return why or ""

    RETRY_AFTER = 3.0
    RETRY_AFTER_MAX = 30.0
    ATTEMPTS = 2
    POST_TIMEOUT = 20

    def _post(self, data: bytes, kind: str) -> bool:
        """往 ntfy 发一条消息（瞬态 42901/5xx/超时重试一次，42908 立刻标当日满额不重试）。"""
        self.last_error = ""
        if self.quota.full():
            self.last_error = "ntfy 今天的额度已经用完（北京时间 8 点清零）"
            return False
        req = urllib.request.Request(f"{NTFY}/{self.topic}", data=data,
                                     method="POST",
                                     headers={"User-Agent": _UA,
                                              "Title": kind})
        why, waited = "", 0.0
        for i in range(self.ATTEMPTS):
            hint = 0.0
            try:
                with urllib.request.urlopen(req, timeout=self.POST_TIMEOUT) as r:
                    status_code = r.status
                if 200 <= status_code < 300:
                    self.quota.add(kind)
                    if i:
                        log.info("发到手机信箱第一次没成，%.0f 秒后再发一次，发出去了\n第一次：%s",
                                 waited, why)
                    return True
                self.last_error = f"ntfy 回 {status_code}"
                return False
            except urllib.error.HTTPError as exc:
                code, text = _ntfy_code(exc)
                why = f"ntfy 回 {exc.code}" + (f" {code}" if code else "") + (f" {text}" if text else "")
                if code == 42908:
                    self.quota.mark_full(why)
                    self.last_error = f"{why}（今天的额度用完了，北京时间 8 点清零）"
                    return False
                if exc.code != 429 and exc.code < 500:
                    self.last_error = why
                    return False
                hint = _retry_after(exc)
            except Exception as exc:  # noqa: BLE001 - 网络超时、重置、DNS 失败
                why = _why(exc)
            if i + 1 < self.ATTEMPTS:
                wait = max(self.RETRY_AFTER, min(hint, self.RETRY_AFTER_MAX))
                log.info("发到信箱没成（%s），%.0f 秒后再试一次", why, wait)
                self._sleep(wait)
                waited += wait
        self.last_error = f"{why}（试了 {self.ATTEMPTS} 次）"
        return False

    # ---------- COS cmd/* 离线指令补收、跨通道防乱序与副本清理 ----------

    @staticmethod
    def _body_dedup_id(body: "dict | None") -> str:
        """从已贴 `_meta` 的指令体提取跨通道统一去重 ID（优先 cmd_id，回退 ntfy_id / cos_key）。"""
        meta = (body or {}).get("_meta") or {}
        for field in ("cmd_id", "ntfy_id", "cos_key"):
            val = str(meta.get(field) or "").strip()
            if val:
                return val
        return ""

    def _is_order_stale(self, body: dict) -> bool:
        """只读检查一条指令是否已严格早于已执行的同主键指令（不改写 `_applied_order`）。"""
        key = _cmd_order_key(body)
        if key is None:
            return False
        ts = _cmd_order_ts(body)
        if ts is None:
            return False
        prev = self._applied_order.get(key)
        return prev is not None and ts < prev

    def _accept_order(self, body: dict) -> bool:
        """单调时间戳守卫：若同一配置/开关主键已执行过严格更新的指令，跳过这条乱序旧指令，不覆盖新值。"""
        key = _cmd_order_key(body)
        if key is None:
            return True
        ts = _cmd_order_ts(body)
        if ts is None:
            return True
        prev = self._applied_order.get(key)
        if prev is not None and ts < prev:
            log.info("📱 跳过跨通道乱序旧指令 %s（%s）：发出时刻 %s 早于已执行的新指令 %s，不覆盖新值",
                     body.get("action") or "?", key[1] or "-",
                     _bj(ts // 1000), _bj(prev // 1000))
            return False
        if prev is None or ts > prev:
            self._applied_order[key] = ts
            self._save_order()
        return True

    def _register_fetched(self, body: dict) -> None:
        """须已持有 `_cmd_lock`：为直接 `fetch()` 返回的指令登记一次性交接令牌，避免后续再走 `claim_for_exec` 被误拦。"""
        self._fetched_unclaimed[id(body)] = self._body_dedup_id(body)
        while len(self._fetched_unclaimed) > SEEN_KEEP:
            self._fetched_unclaimed.pop(next(iter(self._fetched_unclaimed)))

    def _claim_locked(self, body: dict, *, check_live_only: bool = False) -> bool:
        """须已持有 `_cmd_lock`：唯一原子闸门，逐条完成去重核验、仅实时拦截、单调防乱序校验与落账。"""
        dedup_id = self._body_dedup_id(body)
        action = str((body or {}).get("action") or "").strip()
        self._ensure_seen()
        handoff_id = self._fetched_unclaimed.pop(id(body), None)
        pre_claimed = handoff_id is not None and handoff_id == dedup_id
        if not pre_claimed and dedup_id and dedup_id in self._seen:
            return False
        if dedup_id and dedup_id not in self._seen:
            self._seen = [*self._seen[-(SEEN_KEEP - 1):], dedup_id]
            self._save_seen()
        if check_live_only and action in LIVE_ONLY_ACTIONS and _before(body, self._booted):
            log.info("跳过开机前遗留在云端的仅实时指令「%s」", action)
            return False
        if not self._accept_order(body):
            return False
        return True

    def claim_for_exec(self, body: dict) -> bool:
        """单条指令执行前唯一原子认领闸门：锁内同时核验跨通道去重与单调防乱序，放行前即原子落账。"""
        with self._cmd_lock:
            return self._claim_locked(body)

    def dispatch_one(
        self,
        body: dict,
        on_cmd,
        *,
        check_live_only: bool = False,
        err_msg: str = "手机指令执行没成功，通道继续运行",
    ) -> bool:
        """在 `_cmd_lock` 下原子完成「去重校验 → 仅实时/防乱序校验 → 落账」，释放锁后再执行回调，避免慢指令锁死全通道。"""
        with self._cmd_lock:
            if not self._claim_locked(body, check_live_only=check_live_only):
                return False
        try:
            on_cmd(body)
        except Exception:
            from ark_relay.features import errwatch  # noqa: PLC0415
            log.exception(err_msg, extra=errwatch.no_hold())
        return True

    def mark_seen(self, body: dict) -> None:
        """把被开机过滤拦截的指令记入去重名单（不改写防乱序时间戳账），避免下次重读刷屏。"""
        dedup_id = self._body_dedup_id(body)
        with self._cmd_lock:
            self._fetched_unclaimed.pop(id(body), None)
            if not dedup_id:
                return
            self._ensure_seen()
            if dedup_id not in self._seen:
                self._seen = [*self._seen[-(SEEN_KEEP - 1):], dedup_id]
                self._save_seen()

    def dispatch_backlog(self, cmds: "list[dict]", on_cmd, *, started: "float | None" = None, log=log) -> int:
        """逐条执行开机积压或迟到补读指令：每条确认认领/过滤后才删云端 COS 副本；遇 SeenUnread 绝不删未执行指令。"""
        kept = boot_backlog(cmds, log, started)
        kept_ids = {id(b) for b in kept}
        ran = 0
        for body in cmds:
            done_safe = False
            try:
                if id(body) in kept_ids:
                    if self.dispatch_one(body, on_cmd, err_msg="开机积压的手机指令执行没成功，通道继续运行"):
                        ran += 1
                else:
                    self.mark_seen(body)
                done_safe = True
            except SeenUnread as exc:
                from ark_relay.features import errwatch  # noqa: PLC0415
                log.debug("处理开机积压手机指令时拿不到已处理名单：%s", exc)
                log.warning("处理开机积压手机指令时拿不到已处理名单，保留云端指令留待下次补收",
                            exc_info=True, extra=errwatch.no_hold())
                break
            finally:
                if done_safe:
                    # 删 COS 对象必须在 _cmd_lock 之外进行，且仅在确认已认领或过滤后才清理
                    self.ack_cos_cmd(body)
                    meta = (body or {}).get("_meta") or {}
                    if not meta.get("cos_key"):
                        ck = cos_cmd_key(meta.get("sent"), str(meta.get("cmd_id") or ""))
                        if ck:
                            self._schedule_cos_cleanup(ck)
        return ran

    def _cos_cleanup_loop(self, q: "queue.Queue[str | None]") -> None:
        """单个后台清理线程：把在线经 ntfy 已执行指令的 COS 副本逐一 DELETE，防止堆积与 SEEN_KEEP 溢出重放。

        阻塞等下一条，不定时醒；close() 塞一个 None 叫醒它。停了以后剩下的键不再删（下次开机 COS 补收照样清），
        清到队列空或拿到 None 就退出。
        """
        while True:
            cos_key = q.get()
            try:
                if cos_key is not None and not self._cleanup_stop.is_set() and self.cmd_cos is not None:
                    derr = cos_delete(self.cmd_cos, cos_key, self.COS_TIMEOUT)
                    if derr:
                        log.debug("在线异步清理 COS 指令副本 %s 未成功（%s），下次巡检再清", cos_key, derr)
            except Exception:
                log.debug("在线异步清理 COS 指令副本出错", exc_info=True)
            finally:
                if cos_key is not None:
                    with self._cleanup_cond:
                        self._cleanup_pending.discard(cos_key)
                        if not self._cleanup_pending:
                            self._cleanup_cond.notify_all()
                q.task_done()
            if self._cleanup_stop.is_set() and (cos_key is None or q.empty()):
                return

    def _schedule_cos_cleanup(self, cos_key: str) -> None:
        """非阻塞投递一条待删 COS 指令键到单线程后台清理队列（404 视为已删，若尚未写完则由 60s 巡检兜底清掉）。"""
        key = str(cos_key or "").strip()
        if not key or self.cmd_cos is None or self._cleanup_stop.is_set():
            return
        with self._cleanup_cond:
            if key in self._cleanup_pending:
                return
            if self._cleanup_q is None:
                self._cleanup_q = queue.Queue(maxsize=self.COS_CLEANUP_QUEUE_MAX)
            q = self._cleanup_q
            if self._cleanup_thread is None or not self._cleanup_thread.is_alive():
                self._cleanup_thread = threading.Thread(
                    target=self._cos_cleanup_loop, args=(q,),
                    name="phone-cos-cleanup", daemon=True,
                )
                self._cleanup_thread.start()
            try:
                q.put_nowait(key)
                self._cleanup_pending.add(key)
            except queue.Full:
                log.debug("COS 副本清理队列已满，%s 留待下轮在线巡检清理", key)

    def flush_cos_cleanup(self, timeout: float = 5.0) -> bool:
        """等待当前排队的 COS 副本异步删除全部完成（事件通知等待，零忙轮询）。"""
        deadline = time.monotonic() + max(0.0, timeout)
        with self._cleanup_cond:
            while self._cleanup_pending:
                left = deadline - time.monotonic()
                if left <= 0:
                    return False
                self._cleanup_cond.wait(timeout=left)
            return True

    def ack_cos_cmd(self, body: dict) -> bool:
        """执行完一条来自 COS `cmd/*` 的指令后立即删除对应云端对象，防止下次开机再下载。"""
        cos_key = str(((body or {}).get("_meta") or {}).get("cos_key") or "").strip()
        if not cos_key or self.cmd_cos is None:
            return False
        derr = cos_delete(self.cmd_cos, cos_key, self.COS_TIMEOUT)
        if derr:
            log.info("COS 离线指令 %s 执行后删除没成（%s），已记去重不会重跑", cos_key, derr)
            return False
        return True

    def _read_cos_cmds(
        self,
        *,
        now: "float | None" = None,
        auto_delete: bool = True,
        record_seen: "bool | None" = None,
    ) -> "list[dict]":
        """执行 1 次 COS `cmd/*` 列表补收：串行化 COS 巡检锁，并在拉完后于 `_cmd_lock` 下复核实时去重表防并发重跑。"""
        if not self.enabled or self.cmd_cos is None:
            return []
        should_record = getattr(self._read_tls, "claim", not self._defer_claim) if record_seen is None else bool(record_seen)
        with self._cos_sweep_lock:
            with self._cmd_lock:
                self._ensure_seen()
                seen_snap = set(self._seen)
            cmds, _fresh, err = fetch_cos_cmds(
                self.cmd_cos, self.pin, seen_snap,
                timeout=self.COS_TIMEOUT, now=now, auto_delete=auto_delete,
            )
            if err:
                self.cos_cmd_error = err
                if self._cos_cmd_down is None:
                    self._cos_cmd_down = time.time()
                    log.debug("从腾讯云补收离线指令没成功：%s", err)
                    log.warning("从腾讯云补收离线指令没成功，稍后再试")
                else:
                    log.info("从腾讯云 COS 补收离线指令仍未成功（%s）", err)
                return []
            self.cos_cmd_error = ""
            if self._cos_cmd_down is not None:
                log.info("腾讯云 COS 离线指令补收已恢复")
                self._cos_cmd_down = None
            kept: list[dict] = []
            to_mark: list[str] = []
            dup_to_delete: list[dict] = []
            with self._cmd_lock:
                # 必须复核当前最新的 self._seen：防止 fetch_cos_cmds 进行期间实时通道已执行同 cmd_id
                live_seen = set(self._seen)
                for body in cmds:
                    dedup_id = self._body_dedup_id(body)
                    if dedup_id and dedup_id in live_seen:
                        if not auto_delete:
                            dup_to_delete.append(body)
                        continue
                    if dedup_id:
                        live_seen.add(dedup_id)
                        if should_record:
                            to_mark.append(dedup_id)
                    kept.append(body)
                if to_mark:
                    self._seen = list(dict.fromkeys([*self._seen, *to_mark]))[-SEEN_KEEP:]
                    self._save_seen()
            for body in dup_to_delete:
                self.ack_cos_cmd(body)
            return kept

    def _drain_cos_fallback(self, on_cmd) -> int:
        """拉一次 COS `cmd/*` 补收有效指令，经唯一原子闸门逐条核验去重、仅实时与乱序后执行，并立即 `delete_object`。"""
        if not self.enabled or self.cmd_cos is None:
            return 0
        if not self._cos_sweep_lock.acquire(blocking=False):
            # 另一路（如开机补收或边界巡检）正在扫描 COS，直接跳过不重叠 LIST/GET，也不阻塞死锁
            return 0
        try:
            try:
                with self._cmd_lock:
                    self._ensure_seen()
                    seen_snap = set(self._seen)
                cmds, _fresh, err = fetch_cos_cmds(
                    self.cmd_cos, self.pin, seen_snap,
                    timeout=self.COS_TIMEOUT, auto_delete=False,
                )
            except SeenUnread as exc:
                log.info("暂时拿不到去重名单（%s），本次跳过 COS 离线指令补收", exc)
                return 0
            except Exception:
                log.exception("云端离线指令补收没成功，等待下一轮再试")
                return 0
            if err:
                self.cos_cmd_error = err
                if self._cos_cmd_down is None:
                    self._cos_cmd_down = time.time()
                    log.debug("从腾讯云补收离线指令没成功：%s", err)
                    log.warning("从腾讯云补收离线指令没成功，稍后再试")
                else:
                    log.info("从腾讯云 COS 补收离线指令仍未成功（%s）", err)
                return 0
            self.cos_cmd_error = ""
            if self._cos_cmd_down is not None:
                log.info("腾讯云 COS 离线指令补收已恢复")
                self._cos_cmd_down = None
            ran = 0
            for body in cmds:
                done_safe = False
                try:
                    if self.dispatch_one(
                        body,
                        on_cmd,
                        check_live_only=True,
                        err_msg="云端补收的手机指令执行没成功，通道继续运行",
                    ):
                        ran += 1
                    done_safe = True
                except SeenUnread as exc:
                    from ark_relay.features import errwatch  # noqa: PLC0415
                    log.debug("云端补收手机指令时拿不到已处理名单：%s", exc)
                    log.warning("云端补收手机指令时拿不到已处理名单，保留云端指令留待下次补收",
                                exc_info=True, extra=errwatch.no_hold())
                    break
                finally:
                    if done_safe:
                        self.ack_cos_cmd(body)
            return ran
        finally:
            self._cos_sweep_lock.release()

    # ---------- 开机一次补收（ntfy 积压 + COS cmd/* 离线补收） ----------

    def fetch(
        self,
        since: str = "24h",
        *,
        auto_delete: "bool | None" = None,
        claim: "bool | None" = None,
    ) -> "list[dict]":
        """开机补收全部积压指令：先读 ntfy，再做 1 次 COS `cmd/*` 补收并按 cmd_id 跨通道去重与时间升序排列。

        就算开机时 ntfy 超时或 42908 失败，COS `cmd/*` 仍照常补收，保证关机期间配置指令不丢。
        当 `claim=False`（生产 `_defer_claim=True`）时，仅过滤已执行与已过期旧序，不提前锁死 `_seen`/`_applied_order`，
        交由 `dispatch_backlog` 在每条真正执行前一刻经唯一原子闸门认领。
        """
        if not self.enabled:
            return []
        should_claim = (not self._defer_claim) if claim is None else bool(claim)
        prev_tls = getattr(self._read_tls, "claim", None)
        self._read_tls.claim = should_claim
        ntfy_cmds: list[dict] = []
        cos_cmds: list[dict] = []
        try:
            try:
                ntfy_cmds = self._read_backlog(since)
                self.backlog_missed = False
            except Exception as exc:  # noqa: BLE001 - ntfy 开机失败留待 listen() 补读，且不影响下方 COS 补收
                self.backlog_missed = True
                self.backlog_why = _why(exc)
                log.info("开机读手机信箱没成（%s），手机通道连上后再补读，补读完成后经群告警通道上报", self.backlog_why)
            if self.cmd_cos is not None:
                delete_now = (not self._defer_cos_delete) if auto_delete is None else auto_delete
                try:
                    cos_cmds = self._read_cos_cmds(auto_delete=delete_now, record_seen=should_claim)
                except SeenUnread as exc:
                    log.info("开机拿不到去重名单（%s），暂不补收 COS 离线指令", exc)
                except Exception:
                    log.exception("开机补收云端离线指令没成功，稍后在通道重连时再试")
        finally:
            if prev_tls is None:
                if hasattr(self._read_tls, "claim"):
                    delattr(self._read_tls, "claim")
            else:
                self._read_tls.claim = prev_tls

        # 合并 ntfy 与 COS 两路积压：若延迟认领期间同一 cmd_id 同时出现在两路，只留 1 条并保留 cos_key 供执行后清理
        merged_by_id: dict[str, dict] = {}
        combined: list[dict] = []
        for body in (*ntfy_cmds, *cos_cmds):
            did = self._body_dedup_id(body)
            if did and did in merged_by_id:
                existing_meta = merged_by_id[did].get("_meta")
                new_meta = (body or {}).get("_meta") or {}
                if isinstance(existing_meta, dict) and not existing_meta.get("cos_key") and new_meta.get("cos_key"):
                    existing_meta["cos_key"] = new_meta["cos_key"]
                continue
            if did:
                merged_by_id[did] = body
            combined.append(body)

        if len(combined) > 1:
            combined.sort(key=lambda b: _cmd_order_ts(b) or 0)

        accepted: list[dict] = []
        stale_to_ack: list[dict] = []
        with self._cmd_lock:
            for body in combined:
                if should_claim:
                    if self._accept_order(body):
                        self._register_fetched(body)
                        accepted.append(body)
                    else:
                        stale_to_ack.append(body)
                else:
                    if self._is_order_stale(body):
                        self.mark_seen(body)
                        stale_to_ack.append(body)
                    else:
                        accepted.append(body)
        for body in stale_to_ack:
            # 被更新指令覆盖的旧 COS 副本在锁外顺手删掉，不留在桶里
            self.ack_cos_cmd(body)
        return accepted

    def _read_backlog(self, since: str = "24h") -> "list[dict]":
        """从 ntfy 拉取开机积压指令；统一优先用 `cmd_id`（无 `cmd_id` 回退 ntfy `id`）跨通道去重。"""
        with self._cmd_lock:
            self._ensure_seen()
        url = f"{NTFY}/{self.topic}/json?poll=1&since={since}"
        req = urllib.request.Request(url, headers={"User-Agent": _UA})
        started = int(time.time())
        if self.backlog_missed:
            self._note_blind(started)
        with urllib.request.urlopen(req, timeout=25) as r:
            raw = r.read().decode("utf-8", "replace")
        out: list[dict] = []
        fresh: list[str] = []
        newest = None
        should_record = getattr(self._read_tls, "claim", not self._defer_claim)
        with self._cmd_lock:
            seen = set(self._seen)
            for line in raw.splitlines():
                if not line.strip():
                    continue
                try:
                    env = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(env, dict):
                    continue
                if isinstance(env.get("time"), int):
                    newest = env["time"] if newest is None else max(newest, env["time"])
                if env.get("event") != "message":
                    continue
                mid = str(env.get("id") or "")
                if mid and mid in seen:
                    continue
                raw_msg = str(env.get("message") or "")
                msg = unpack(self.pin, raw_msg)
                if msg and msg.get("kind") == "cmd":
                    dedup_id = cmd_dedup_id(msg, env)
                    if dedup_id and dedup_id in seen:
                        continue
                    out.append(stamp(msg, env, "backlog"))
                    if dedup_id:
                        seen.add(dedup_id)
                        if should_record:
                            fresh.append(dedup_id)
                elif mid and stale_cmd(self.pin, raw_msg):
                    # 超过 ntfy 24 小时上限丢弃：仅记 ntfy id 防止重打日志，不记 cmd_id 以免拦截 COS 7 天补收
                    seen.add(mid)
                    fresh.append(mid)
            if fresh:
                self._seen = list(dict.fromkeys([*self._seen, *fresh]))[-SEEN_KEEP:]
                self._save_seen()
            with self._mark_lock:
                if newest is not None:
                    self._mark = newest if self._mark is None else max(self._mark, newest)
                elif self._mark is None:
                    self._mark = started - 300
                upto = max(self._mark, started - 300)
            self._save_mark(force=True, upto=upto)
        return out

    # ---------- 长连接监听（在线 60s 安全兜底巡检 COS；断流/429/42908 时 30s→60s→120s 退避补收 COS） ----------

    def close(self) -> None:
        """立刻切断阻塞中的长连接并停止后台清理线程，保证 Windows 服务停止不卡死在 STOP_PENDING。"""
        self._stop_ev.set()
        self._cleanup_stop.set()
        with self._cleanup_cond:
            self._cleanup_cond.notify_all()
            cleanup_q = self._cleanup_q
        if cleanup_q is not None:
            try:
                cleanup_q.put_nowait(None)      # 叫醒阻塞在 get() 上的清理线程
            except queue.Full:
                pass                            # 它正忙着；停了以后清到队列空就自己退出
        r, self._resp = self._resp, None
        self._save_mark(force=True)
        if r is not None:
            sock = getattr(getattr(getattr(r, "fp", None), "raw", None), "_sock", None)
            if sock is not None:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    log.debug("手机通道的连接已经断了，不用再断", exc_info=True)
                if config.IS_WINDOWS:
                    try:
                        socket.close(sock.detach())
                    except OSError:
                        log.debug("手机通道的连接关不掉，忽略", exc_info=True)
            try:
                r.close()
            except Exception:
                log.debug("手机通道关不掉，忽略", exc_info=True)

    def _since(self) -> str:
        """重连时的 since 起点：从上次读到的时刻回退 30 秒重叠补漏（由去重表防重跑），最多回溯 12 小时。
        若开机积压正在后台线程并行补收且尚未写入水位，则从本进程开机时刻起订阅，防止关机期间的仅实时指令绕过 boot_backlog。
        """
        with self._mark_lock:
            mark = self._mark
        if mark is None:
            return str(self._booted) if self._boot_async else "10m"
        return str(max(int(mark) - 30, int(time.time()) - 12 * 3600))

    OUTAGE_SEC = 0

    def _late_backlog(self, on_cmd, on_backlog) -> None:
        """开机读手机信箱失败、连上长连接后补读：开机读失败属于真实通道异常，保持 warning 直推企微群。"""
        raw_cmds = self._read_backlog()
        if len(raw_cmds) > 1:
            raw_cmds.sort(key=lambda b: _cmd_order_ts(b) or 0)
        cmds: list[dict] = []
        with self._cmd_lock:
            for body in raw_cmds:
                if self._defer_claim:
                    if self._is_order_stale(body):
                        self.mark_seen(body)
                    else:
                        cmds.append(body)
                elif on_backlog is not None:
                    if self._accept_order(body):
                        self._register_fetched(body)
                        cmds.append(body)
                else:
                    if not self._is_order_stale(body):
                        cmds.append(body)
        self.backlog_missed = False
        self.backlog_late = {"at": time.time(), "n": len(cmds), "why": self.backlog_why}
        log.warning("开机时没读到手机信箱，手机通道连上后补读到了 %d 条指令\n开机那次：%s",
                    len(cmds), self.backlog_why or "原因没记下")
        try:
            if on_backlog is not None:
                on_backlog(cmds)
            else:
                for body in cmds:
                    if self._defer_claim:
                        self.dispatch_one(body, on_cmd, err_msg="补读到的手机指令执行没成功，通道继续运行")
                    else:
                        with self._cmd_lock:
                            if self._accept_order(body):
                                on_cmd(body)
        except Exception:
            log.exception("补读到的手机指令执行没成功，通道继续运行")
        for body in raw_cmds:
            meta = (body or {}).get("_meta") or {}
            ck = cos_cmd_key(meta.get("sent"), str(meta.get("cmd_id") or ""))
            if ck:
                self._schedule_cos_cleanup(ck)

    DROPS_KEEP = 50

    def report(self) -> dict:
        """上机自检 #41 / #45 读取的信箱连接健康报告。"""
        return {"connected": self.connected, "down_since": self.down_since,
                "drops": [dict(d) for d in self.drops[-self.DROPS_KEEP:]],
                "backlog_missed": self.backlog_missed, "backlog_why": self.backlog_why,
                "backlog_late": dict(self.backlog_late) if self.backlog_late else None,
                "blind": dict(self.blind) if self.blind else None}

    @staticmethod
    def _connected(down_since: "float | None", fault: str, warned: bool) -> None:
        """报告手机通道连接恢复（已报群闭环记 INFO，未报群真实断连记 WARNING，空闲超时记 INFO）。"""
        if down_since is None:
            log.info("📱 手机通道已连上（长连接，不轮询）")
        elif warned:
            log.info("手机通道断过 %.0f 秒，已经自己连上，断开期间的指令照样补收（期间报过群）\n断开原因：%s",
                     time.time() - down_since, fault or "读的时候超时")
        elif fault:
            log.warning("手机通道断过 %.0f 秒，已经自己连上，断开期间的指令照样补收\n断开原因：%s",
                        time.time() - down_since, fault)
        else:
            log.info("📱 手机通道又连上了（断了 %.0f 秒，断开期间的指令照样补收）",
                     time.time() - down_since)

    def _online_clock(self) -> float:
        """在线 COS 安全兜底巡检时钟：取当前时间与 ntfy 服务端事件时间戳的较大值。
        真网下两者同步；测试灌入带递增服务端时间戳的 keepalive 流时也能按虚拟时间触发巡检。
        """
        now = time.time()
        with self._mark_lock:
            mark = self._mark
        if isinstance(mark, int) and mark > now:
            return float(mark)
        return now

    def _maybe_online_cos_sweep(self, on_cmd, state: dict) -> None:
        """ntfy 长连接健康且本机未满额时，按 COS_ONLINE_SWEEP_SEC（默认 60s）最多执行 1 次 COS 安全兜底巡检。"""
        if self.cmd_cos is None or not self.connected or self.quota.full():
            return
        interval = max(0.05, float(COS_ONLINE_SWEEP_SEC))
        now = self._online_clock()
        next_at = state.get("online_sweep_at")
        if next_at is None:
            state["online_sweep_at"] = now + interval
            return
        if now < next_at:
            return
        if not self._cos_sweep_lock.acquire(blocking=False):
            return
        try:
            # 拿锁后再复核一次，防止主循环与后台巡检线程在边界时刻重叠发 LIST
            now = self._online_clock()
            if not self.connected or self.quota.full() or now < (state.get("online_sweep_at") or 0):
                return
            # 先推后下次巡检时刻，保证无论本次 COS 耗时多久都绝不超过 1 LIST / COS_ONLINE_SWEEP_SEC
            state["online_sweep_at"] = now + interval
            self._drain_cos_fallback(on_cmd)
        finally:
            self._cos_sweep_lock.release()

    def _tick_cos_fallback(self, on_cmd, cos_next_at: "float | None", cos_step: int) -> "tuple[float | None, int]":
        """到达退避时点时拉一次 COS 离线指令，并按 30s -> 60s -> 120s 推进下次间隔。"""
        if self.cmd_cos is None or cos_next_at is None:
            return cos_next_at, cos_step
        now = time.time()
        if now < cos_next_at:
            return cos_next_at, cos_step
        got = self._drain_cos_fallback(on_cmd)
        # 收到新指令时把退避重置到 30 秒，连按多条响应更快；空列表则逐级退避至 120 秒
        next_step = 0 if got > 0 else min(cos_step + 1, len(COS_FALLBACK_BACKOFF) - 1)
        return time.time() + COS_FALLBACK_BACKOFF[next_step], next_step

    def _handle_stream_line(self, line: str, on_cmd) -> None:
        """处理 ntfy 长连接收到的一行 JSON：更新水位、跨通道去重、防乱序守卫、回调指令并异步清理 COS 副本。"""
        try:
            env = json.loads(line)
        except json.JSONDecodeError:
            return
        if not isinstance(env, dict):
            return
        if isinstance(env.get("time"), int):
            with self._mark_lock:
                self._mark = env["time"]
            self._save_mark()
        if env.get("event") != "message":
            return
        mid = str(env.get("id") or "")
        raw_msg = str(env.get("message") or "")
        with self._cmd_lock:
            if mid and mid in self._seen:
                return
        msg = unpack(self.pin, raw_msg)
        if not msg or msg.get("kind") != "cmd":
            if mid and stale_cmd(self.pin, raw_msg):
                with self._cmd_lock:
                    if mid not in self._seen:
                        self._seen = [*self._seen[-(SEEN_KEEP - 1):], mid]
                        self._save_seen()
            return
        dedup_id = cmd_dedup_id(msg, env)
        cos_key = cos_cmd_key(msg.get("ts"), str(msg.get("cmd_id") or ""))
        stamped = None
        claimed = False
        with self._cmd_lock:
            self._ensure_seen()
            if not (dedup_id and dedup_id in self._seen):
                stamped = stamp(msg, env, "live")
                claimed = self._claim_locked(stamped)
        if claimed and stamped is not None:
            try:
                on_cmd(stamped)
            except Exception:
                from ark_relay.features import errwatch  # noqa: PLC0415
                log.exception("手机指令执行没成功，通道继续运行", extra=errwatch.no_hold())
        if cos_key:
            self._schedule_cos_cleanup(cos_key)

    def _start_online_sweep_thread(
        self, on_cmd, stop, sweep_stop: threading.Event, sweep_state: dict,
    ) -> "threading.Thread | None":
        """启动与 SSE 长连接并行的低频 COS 安全兜底巡检线程；未配 COS 桶时不启动任何额外线程。"""
        if self.cmd_cos is None:
            return None

        def _online_sweep_loop() -> None:
            # 仅在 ntfy 长连接健康且本机未满额时按 COS_ONLINE_SWEEP_SEC（60s）兜底巡检，停机秒退
            while not sweep_stop.is_set() and not stop():
                interval = max(0.05, float(COS_ONLINE_SWEEP_SEC))
                next_at = sweep_state.get("online_sweep_at")
                if next_at is not None and self.connected and not self.quota.full():
                    wait_s = max(0.05, min(next_at - self._online_clock(), interval, 1.0))
                else:
                    wait_s = min(interval, 1.0)
                if sweep_stop.wait(wait_s) or stop():
                    break
                self._maybe_online_cos_sweep(on_cmd, sweep_state)

        th = threading.Thread(target=_online_sweep_loop, name="phone-cos-sweep", daemon=True)
        th.start()
        return th

    def _consume_stream(
        self, r, on_cmd, stop, on_backlog,
        cos_next_at: "float | None", cos_step: int, sweep_state: dict,
    ) -> "tuple[float | None, int, bool]":
        """消费已建好的 ntfy SSE 响应流，并在流内驱动在线 COS 兜底巡检或满额退避补收。"""
        if not self.quota.full():
            cos_next_at, cos_step = None, 0
            if self.cmd_cos is not None and sweep_state["online_sweep_at"] is None:
                sweep_state["online_sweep_at"] = self._online_clock() + max(0.05, float(COS_ONLINE_SWEEP_SEC))
        elif self.cmd_cos is not None and cos_next_at is None:
            sweep_state["online_sweep_at"] = None
            cos_next_at, cos_step = time.time() + COS_FALLBACK_BACKOFF[0], 0
        for raw_line in r:
            if stop():
                return cos_next_at, cos_step, True
            line = raw_line.decode("utf-8", "replace").strip()
            if line:
                self._handle_stream_line(line, on_cmd)
            if self.backlog_missed:
                self._late_backlog(on_cmd, on_backlog)
            if self.cmd_cos is not None and self.quota.full():
                sweep_state["online_sweep_at"] = None
                if cos_next_at is None:
                    cos_next_at, cos_step = time.time() + COS_FALLBACK_BACKOFF[0], 0
                cos_next_at, cos_step = self._tick_cos_fallback(on_cmd, cos_next_at, cos_step)
            else:
                cos_next_at, cos_step = None, 0
                if self.cmd_cos is not None:
                    self._maybe_online_cos_sweep(on_cmd, sweep_state)
        return cos_next_at, cos_step, False

    def listen(self, on_cmd, stop, on_backlog=None) -> None:
        """保持 ntfy 长连接实时收指令；在线健康时每 60s 做 1 次有界 COS 兜底巡检，断流或本机 429/42908 时启用 30s→60s→120s 退避补收。"""
        if not self.enabled:
            return
        delay = 5
        down_since: "float | None" = None
        warned = False
        fault = ""
        cos_next_at: "float | None" = None
        cos_step = 0
        sweep_stop = threading.Event()
        sweep_state: dict = {"online_sweep_at": None}
        sweep_thread = self._start_online_sweep_thread(on_cmd, stop, sweep_stop, sweep_state)
        try:
            while not stop():
                streaming = False
                try:
                    self._ensure_seen()
                    if self.backlog_missed:
                        self._late_backlog(on_cmd, on_backlog)
                    url = f"{NTFY}/{self.topic}/json?since={self._since()}"
                    req = urllib.request.Request(url, headers={"User-Agent": _UA})
                    # 正常在线保持 90s 读超时；本机 ntfy 当日满额且配有 COS 指令桶时设为 60s（> 45s keepalive，避免每 35s 无谓断流重连）
                    read_timeout = 60 if (self.cmd_cos is not None and self.quota.full()) else 90
                    with urllib.request.urlopen(req, timeout=read_timeout) as r:
                        self._resp = r
                        try:
                            self._connected(down_since, fault, warned)
                            down_since, warned, delay, fault = None, False, 5, ""
                            self.connected, self.down_since = True, None
                            streaming = True
                            cos_next_at, cos_step, stopped = self._consume_stream(
                                r, on_cmd, stop, on_backlog, cos_next_at, cos_step, sweep_state,
                            )
                            if stopped:
                                return
                        finally:
                            if self._resp is r:
                                self._resp = None
                except Exception as exc:  # noqa: BLE001 - 任何断流都走指数重连
                    if stop():
                        return
                    now = time.time()
                    if down_since is None:
                        down_since = now
                    idle = streaming and _idle_timeout(exc)
                    is_rate_limit = isinstance(exc, urllib.error.HTTPError) and exc.code == 429
                    why = _why(exc)
                    if is_rate_limit and "42908" in why:
                        self.quota.mark_full(why)
                    self.connected, self.down_since = False, down_since
                    sweep_state["online_sweep_at"] = None
                    self.drops = [*self.drops[-(self.DROPS_KEEP - 1):],
                                  {"at": now, "why": why, "idle": bool(idle)}]
                    if not fault and not idle:
                        fault = why
                    # 仅当非正常空闲断流，或命中 429/42908/满额限流时，挂上 30s->60s->120s 退避 COS 补收
                    if self.cmd_cos is not None and (not idle or is_rate_limit or self.quota.full()):
                        if cos_next_at is None:
                            cos_step = 0
                            cos_next_at = now + COS_FALLBACK_BACKOFF[0]
                    if not warned and ((not idle and now - down_since >= self.OUTAGE_SEC) or (idle and self.OUTAGE_SEC > 0 and now - down_since >= self.OUTAGE_SEC)):
                        warned = True
                        # The first line is what the group reads (plain words); the raw reason
                        # goes on the next line, as in _connected.
                        from ark_relay.features import errwatch  # noqa: PLC0415
                        log.warning("手机通道连不上手机信箱：这段时间手机发的指令到不了机器，"
                                    "页面也等不到应答%s；连上后自动补收这段时间的指令\n断开原因：%s",
                                    "，开机前手机上按的指令也还没读到" if self.backlog_missed else "",
                                    why, extra=errwatch.no_hold())
                    else:
                        log.info("手机通道断了（%s），%d 秒后重连", why, delay)
                remaining = float(delay)
                while remaining > 0 and not stop():
                    step = remaining
                    if self.cmd_cos is not None and cos_next_at is not None:
                        until_cos = cos_next_at - time.time()
                        if until_cos <= 0:
                            cos_next_at, cos_step = self._tick_cos_fallback(on_cmd, cos_next_at, cos_step)
                            continue
                        step = min(step, until_cos)
                    if self._sleep is not _REAL_SLEEP:
                        self._sleep(step)
                    else:
                        if self._stop_ev.wait(timeout=step):
                            return
                    remaining -= step
                    if self.cmd_cos is not None and cos_next_at is not None:
                        cos_next_at, cos_step = self._tick_cos_fallback(on_cmd, cos_next_at, cos_step)
                delay = min(delay * 2, 60)
        finally:
            sweep_stop.set()
            if sweep_thread is not None:
                sweep_thread.join(timeout=0.5)


# ---------- 手机指令编排（开机积压过滤、在线执行、脚本在跑时入队等待） ----------

# 仅实时动作（红按钮 / 刷新 / 在线租约）：关机期间按下的开机绝不重放。
LIVE_ONLY_ACTIONS = ("estop", "refresh", "watch")


def receipt_target(body: "dict | None") -> str:
    """提炼指令对应的目标键，供回执精确匹配到具体设置项或队列。"""
    body = body or {}
    action = str(body.get("action") or "")
    if action == "set_master":
        return f"{body.get('game') or ''}:{body.get('path') or ''}"
    if action == "set_config":
        return f"{body.get('script') or ''}:{body.get('path') or ''}"
    if action in ("skip_today", "unskip_today"):
        return str(body.get("queue") or "")
    return ""


def _before(body, started) -> bool:
    """判断一条指令是否在本次中继进程启动前发出（开机前按下的仅实时指令不补执行）。"""
    if started is None:
        return True
    meta = (body or {}).get("_meta") or {}
    raw_t = meta.get("ntfy_time")
    if raw_t is None:
        raw_t = meta.get("sent")
    try:
        return float(raw_t) < float(started)
    except (TypeError, ValueError):
        return True


def boot_backlog(cmds: list[dict], log, started: float | None = None) -> list[dict]:
    """过滤开机积压指令：丢弃关机期间按下的仅实时指令（红按钮/刷新/租约）、过期留机锁，以及超 12 小时的即时开跑指令。"""
    out: list[dict] = []
    ref_now = float(started) if started is not None else time.time()
    for body in cmds:
        action = str((body or {}).get("action") or "")
        if action in LIVE_ONLY_ACTIONS and _before(body, started):
            if action == "estop":
                from ark_relay.features import errwatch  # noqa: PLC0415
                log.warning("信箱里有一条关机期间按的「%s」，开机不执行（当时和现在都没有在跑的东西）",
                            texts.action_name(action), extra=errwatch.no_hold())
            else:
                log.info("信箱里有一条关机期间按的仅实时指令「%s」，开机不重放", action)
            continue
        if action in COS_IMMEDIATE_ACTIONS:
            meta = (body or {}).get("_meta") or {}
            sent = meta.get("sent") if isinstance(meta.get("sent"), (int, float)) and not isinstance(meta.get("sent"), bool) else meta.get("ntfy_time")
            if isinstance(sent, (int, float)) and not isinstance(sent, bool) and abs(ref_now - float(sent)) > COS_IMMEDIATE_MAX_AGE:
                log.info("信箱里有一条已超过 12 小时的「%s」（%.1f 小时前发出），按 12 小时作废规矩开机不执行",
                         action, (ref_now - float(sent)) / 3600)
                continue
        if action == "alarm_hold" and _before(body, started):
            if not (bool(body.get("off")) and bool(str(body.get("expected_at") or "").strip())):
                log.info("信箱里有一条重启前的「alarm_hold」，开机不执行")
                continue
        out.append(body)
    return out


def _phone_answer(receipt, log, push_state, action: str, sent, ok: bool, msg: str, target: str = "") -> None:
    """记录回执并立即推一份新状态给手机页。"""
    try:
        receipt(action, sent, ok, msg, target=target)
    except Exception:
        log.exception("手机指令回执没记下")
    push_state("改完配置")


def _phone_stamp_sent(body: dict, sent, meta: dict | None) -> None:
    """刷声骸截止时刻按指令发出时间算（优先用服务端时间防止手机表快）。"""
    ntime = (meta or {}).get("ntfy_time")
    when = ntime if isinstance(ntime, int) else sent
    if when is not None:
        body["sent"] = when


def _push_farm_trouble(notifier, log) -> None:
    """手动停刷声骸收尾出错时补发与到点同款的群告警。"""
    from ark_relay.features import echofarm  # noqa: PLC0415
    try:
        echofarm.push_manual_trouble(notifier)
    except Exception:
        log.exception("刷声骸收工出问题没推出去")


def _phone_execute(apply_command, notifier, log, push_state, receipt,
                   body: dict, action: str, sent, notify: bool, meta: dict | None = None,
                   *, state_dir=None, via: str = "live", queued_at=None, wake=None) -> None:
    """真正落地执行一条手机指令、写回执、清运行缓存、按需推告警并刷新手机状态。"""
    from ark_relay.core import engine as _engine_mod  # noqa: PLC0415
    if action == "echo_farm":
        _phone_stamp_sent(body, sent, meta)
    ok, msg = apply_command(body)
    if ok and action == "alarm_hold" and body.get("off") and wake is not None:
        wake()
    if action == "alarm_hold" and body.get("internal"):
        if not ok:
            log.info("内部留机锁指令未生效：%s", msg)
        else:
            log.info("内部留机锁指令已执行：%s", msg)
        return
    log.info("📱 手机指令 %s：%s", action, msg)
    _push_farm_trouble(notifier, log)
    _engine_mod.forget_scripts_cache()
    try:
        receipt(action, sent, ok, msg, target=receipt_target(body))
    except Exception:
        log.exception("手机指令回执没记下")
    if notify or not ok:
        errs = notifier.send(texts.CONFIG_CHANGED if ok else texts.CONFIG_FAILED, msg, alert=not ok)
        if errs:
            from ark_relay.features import errwatch  # noqa: PLC0415
            log.debug("手机指令结果推送失败（%s）：%s", action, "；".join(str(e) for e in errs))
            log.error("手机指令结果推送失败", extra=errwatch.no_hold())
    push_state("改完配置")


def _phone_enqueue(queue, log, queued_receipt, raw: dict, action: str, mid: str, sent) -> None:
    """把脚本运行期间收到的配置指令入队落盘，并立刻回一条「排队中」回执（D207）。"""
    got = queue.add(raw)
    if got == QUEUED:
        log.info("📱 手机指令 %s 排队，等脚本跑完再执行（id %s）", action, mid)
    elif got == RESENT:
        log.info("📱 手机指令 %s 又按了一次，和排着的那条一样，不重复排（id %s）", action, mid)
    else:
        log.info("📱 手机指令 %s 已经排过队或执行过，不再重复（id %s）", action, mid)
    if queued_receipt is not None and got in (QUEUED, RESENT):
        queued_receipt(action, sent, receipt_target(raw))


def _expired_span_label(action: str, meta: dict) -> str:
    """按通道与动作返回排队过期提示里的有效时长中文口径（12 小时 / 7 天 / 24 小时）。"""
    if meta.get("via") == "cos":
        return "12 小时" if action in COS_IMMEDIATE_ACTIONS else "7 天"
    return "24 小时"


def _make_phone_cmd(engine, notifier, log, hb, push_state, cfg_state_dir=None, wake=None):
    """组装手机指令处理回调 `run_phone_cmd` 与排空入口 `run_phone_cmd.drain`。"""
    from ark_relay.features.commands import apply_command  # noqa: PLC0415

    state_dir = cfg_state_dir if cfg_state_dir is not None else os.environ.get("ARK_STATE_DIR", "./ark-state")
    queue = CmdQueue(state_dir)
    drain_lock = threading.Lock()

    def _receipt(action, sent, ok, msg, queued=False, target=""):
        from ark_relay.features import modes as _modes  # noqa: PLC0415
        _modes.add_receipt(cfg_state_dir, action, ok, msg, sent=sent, queued=queued, target=target)

    def _queued_receipt(action: str, sent, target: str = "") -> None:
        try:
            _receipt(action, sent, True, texts.PHONE_QUEUED, queued=True, target=target)
        except Exception:
            log.exception("手机指令排队回执没记下")
        push_state("指令排队")

    _execute = functools.partial(_phone_execute, apply_command, notifier, log, push_state, _receipt,
                                 state_dir=state_dir, wake=wake)

    def _refuse_dispatch(action: str, sent) -> None:
        msg = f"「{texts.action_name(action)}」没执行：{texts.phone_busy_reason(action)}"
        log.info("📱 手机指令 %s 在跑的时候到，不排队：%s", action, msg)
        _phone_answer(_receipt, log, push_state, action, sent, False, msg)

    def drain() -> int:
        """脚本停下后按先进先出排空排队指令（位于每轮 tick 关机决策之前）。"""
        if not len(queue):
            return 0
        n = 0
        held = getattr(push_state, "held", None)
        with drain_lock, (held() if held is not None else contextlib.nullcontext()):
            while True:
                if engine.scripts_running():
                    break
                try:
                    item = queue.pop()
                except (OSError, ValueError):
                    log.error("读取手机指令排队文件失败，停止排空以免丢失排队指令", exc_info=True)
                    break
                if item is None:
                    break
                body = dict(item["body"])
                meta = body.pop("_meta", None) or {}
                sent = item_sent(item)
                action = str(body.get("action") or "")
                if action in DISPATCHING_ACTIONS:
                    _refuse_dispatch(action, sent)
                    n += 1
                    continue
                if cmd_expired(item):
                    span = _expired_span_label(action, meta)
                    msg = (f"「{texts.action_name(action)}」等这一趟跑完时已过了 {span}，"
                           "过期没执行；需要就重新发一次")
                    from ark_relay.features import errwatch  # noqa: PLC0415
                    log.warning("📱 排队的手机指令「%s」过期没执行\n指令编号：%s",
                                texts.action_name(action), meta.get("cmd_id") or meta.get("ntfy_id") or "?",
                                extra=errwatch.no_hold())
                    _phone_answer(_receipt, log, push_state, action, sent, False, msg, target=receipt_target(body))
                    n += 1
                    continue
                try:
                    qts = datetime.fromtimestamp(int(item.get("queued") or 0), tz=SERVER_TZ).strftime("%H:%M:%S")
                except (TypeError, ValueError, OverflowError, OSError):
                    qts = "?"
                log.info("📱 脚本已停，执行排队的手机指令 %s（id %s，%s 排进来）",
                         action, meta.get("cmd_id") or meta.get("ntfy_id") or "?", qts)
                _execute(body, action, sent, notify=False, meta=meta, via="drained",
                         queued_at=item.get("queued"))
                n += 1
        return n

    def run_phone_cmd(body: dict) -> None:
        """响应一条手机按键指令：刷新/保活/红按钮即时处理，其余配置指令在脚本运行时自动入队。"""
        raw = dict(body or {})
        meta = (body or {}).get("_meta") or {}
        body = {k: v for k, v in (body or {}).items() if k != "_meta"}
        sent = meta.get("sent") if isinstance(meta.get("sent"), int) else None

        def receipt(ok, msg):
            _receipt(action, sent, ok, msg, target=receipt_target(body))

        action = str((body or {}).get("action") or "")
        if action == "refresh":
            answered = getattr(push_state, "answered", None)
            if answered is not None and answered(meta.get("ntfy_time")):
                return
            import boot_stages  # noqa: PLC0415
            boot_stages.ensure_automas()
            push_state("手机请求")
            return
        if action == "watch":
            hb.watch()
            return
        if action == "estop":
            from ark_relay.features import commands as _cmd  # noqa: PLC0415
            ok, msg = _cmd.estop(state_dir=cfg_state_dir)
            (log.info if ok else log.warning)("🛑 红按钮：%s", msg)
            _push_farm_trouble(notifier, log)
            try:
                receipt(ok, msg)
            except Exception:
                log.exception("红按钮回执没记下")
            errs = notifier.send(texts.ESTOP if ok else texts.ESTOP_FAILED, msg, alert=not ok)
            if errs:
                from ark_relay.features import errwatch  # noqa: PLC0415
                log.debug("红按钮结果推送失败：%s", "；".join(str(e) for e in errs))
                log.error("红按钮结果推送失败", extra=errwatch.no_hold())
            push_state("红按钮")
            return
        if action not in ("skip_shutdown", "debug_mode", "alarm_hold", "echo_farm_stop", "echo_farm_until",
                          "monthcard", "tacet_shots"):
            running = engine.scripts_running()
            if action in DISPATCHING_ACTIONS:
                if not running and len(queue):
                    drain()
                    running = engine.scripts_running()
                if running:
                    _refuse_dispatch(action, sent)
                    return
            elif running or len(queue):
                _phone_enqueue(queue, log, _queued_receipt if running else None,
                               raw, action, meta.get("cmd_id") or meta.get("ntfy_id") or "?", sent)
                if not running:
                    drain()
                return
        _execute(body, action, sent, notify=True, meta=meta)

    run_phone_cmd.drain = drain
    return run_phone_cmd


# ---------- 手机状态防抖推送（StatePusher）与状态载荷拼装 ----------

_last_error: dict[str, str] = {}
REFRESH_ANSWERED_SEC = 20


class StatePusher:
    """统一节流合并状态推送：省 ntfy 每日配额，同时保证「停止前」「关机前」永不被延后。"""

    def __init__(self, publish):
        self._publish = publish
        self._lock = threading.Lock()
        self._publish_lock = threading.RLock()
        self._done = 0.0
        self._held = 0
        self._pending: list[str] = []

    def answered(self, asked_at=None) -> bool:
        """若刚刚已经推过一份覆盖 `asked_at` 的状态，则跳过重复刷新。"""
        try:
            asked = float(asked_at)
        except (TypeError, ValueError):
            asked = time.time()
        with self._lock:
            done = self._done
        if done and asked <= done + REFRESH_ANSWERED_SEC:
            log.info("📱 手机要刷新（%s 收到）：%s 已发完一份状态，它收得到，不再重发（省 ntfy 额度）",
                     _bj(asked, "%H:%M:%S"), _bj(done, "%H:%M:%S"))
            return True
        return False

    NEVER_HELD = ("停止前", "关机前")

    def __call__(self, why: str) -> bool:
        with self._lock:
            if self._held and why not in self.NEVER_HELD:
                self._pending.append(why)
                return False
        with self._publish_lock:
            ok = bool(self._publish(why))
            if ok:
                with self._lock:
                    self._done = time.time()
            return ok

    @contextlib.contextmanager
    def held(self):
        """批量处理积压指令期间暂存多次状态推送，结束时合并只推一次。"""
        with self._lock:
            self._held += 1
        try:
            yield self
        finally:
            with self._lock:
                self._held -= 1
                whys = self._pending if self._held == 0 else []
                if self._held == 0:
                    self._pending = []
            if whys:
                names = list(dict.fromkeys(whys))
                self("、".join(names) + (f"（{len(whys)} 次合成一次）" if len(whys) > 1 else ""))


def mailbox_status(state_dir) -> list[dict]:
    """整理给手机端显示的 `relay.信箱空窗` 列表（按时间升序）。"""
    from ark_relay.core.statestore import StateStore  # noqa: PLC0415
    kept = StateStore(Path(state_dir)).get("queues", "phone_blind")
    out = []
    for g in kept if isinstance(kept, list) else []:
        if isinstance(g, dict) and all(isinstance(g.get(k), int) for k in ("from", "to", "boot")):
            out.append({"从": g["from"], "到": g["to"], "开机": g["boot"]})
    return out


def state_payload(cfg, state_dir: Path) -> dict:
    """拼装手机 App 展示所需的整份状态字典（运行态、配置、班次、中继开关、母本、明日计划与森空岛会话）。"""
    from ark_relay.core import plan  # noqa: PLC0415
    from ark_relay.features import modes, snapshot  # noqa: PLC0415
    out: dict = {"at": int(time.time())}
    keep = {k.split(".", 1)[1] for k in SHOWN} | {"关卡", "理智药", "剿灭",
            "作战开关", "活动关优先", "活动关序号"}
    try:
        full = snapshot.read_runtime()
        from ark_relay.core.config import ORCHESTRATOR_PROC  # noqa: PLC0415
        orch = ORCHESTRATOR_PROC[:-4]
        out["run"] = {"服务": full.get("ark-relay"),
                      "在跑的": [n for n, on in (full.get("程序") or {}).items() if on and n != orch]}
    except Exception:
        log.warning("快照读不到，服务和在跑的程序这次不报", exc_info=True)
    try:
        maa = snapshot.maa_from_files(getattr(cfg, "automas_dir", None))
        out["config"] = {"MAA": {k: v for k, v in maa.items() if k in keep}}
    except Exception as exc:  # noqa: BLE001
        from ark_relay.features import errwatch  # noqa: PLC0415
        log.warning("手机状态里明日方舟配置读不到", exc_info=True, extra=errwatch.no_hold())
        out["config"] = {"_错误": f"{type(exc).__name__}: {exc}"}
    try:
        out["queues"] = plan.queue_rows(getattr(cfg, "automas_dir", None))
    except Exception as exc:
        log.warning("班次名单读不到", exc_info=True)
        out["queues"] = [{"_错误": f"{type(exc).__name__}: {exc}"}]
    try:
        from ark_relay.features import annihilation, annihilation as garden, echofarm, weeklyboss  # noqa: PLC0415
        automas = getattr(cfg, "automas_dir", None)
        wb = weeklyboss.WeeklyBossGate(state_dir, automas).settings()
        farm_cur = echofarm.current(state_dir)
        farm_out = (
            {
                "名字": farm_cur.get("name"),
                "到": farm_cur.get("until"),
                "从": farm_cur.get("started"),
                **({
                    "目标词条": farm_cur.get("target_stat"),
                    "目标套装": farm_cur.get("target_set") or "",
                    "目标数": farm_cur.get("target_count"),
                    "已出": farm_cur.get("已出", 0),
                    "总捡": farm_cur.get("总捡", 0),
                    "未读出": farm_cur.get("未读出", 0),
                    "参考剩余分钟": farm_cur.get("参考剩余分钟"),
                } if farm_cur.get("target_count") else {}),
            }
            if farm_cur else {}
        )
        out["relay"] = {
            "调试模式": modes.debug_until(state_dir) if modes.debug_active(state_dir) else "",
            "刷声骸": farm_out,
            "下次别关机": modes.skip_armed(state_dir),
            "今天跳过": modes.skipped_today(state_dir) or "",
            "今天跳过队列": modes.skipped_today_all(state_dir),
            "无音区截图": modes.tacet_shots_on(state_dir),
            "月卡": status(state_dir),
            "最近指令": modes.receipts(state_dir),
            "信箱空窗": mailbox_status(state_dir),
            "周本": wb,
            "周常": {
                "剿灭": annihilation.WeeklyGate(state_dir, automas).settings(),
                "周常乐园": garden.GardenGate(state_dir, automas).settings(),
                "周本": wb,
            },
        }
        _last_error.pop("relay", None)
    except Exception as exc:
        if _last_error.get("relay") != (key := f"{type(exc).__name__}: {exc}"):
            log.warning("手机状态里中继那一段读不到，App 上的开关、周常和月卡这次是空的", exc_info=True)
            _last_error["relay"] = key
        out["relay"] = {"_错误": key}
    try:
        out["options"] = _options(cfg)
    except Exception:  # noqa: BLE001
        log.info("手机状态里配置项中文名整理失败", exc_info=True)
        out["options"] = {}
    try:
        from ark_relay.core import mastercfg  # noqa: PLC0415
        out["master"] = {
            "MAA": mastercfg.read_maa(getattr(cfg, "automas_dir", None)),
            "MaaEnd": mastercfg.read_maaend(getattr(cfg, "automas_dir", None),
                                            getattr(cfg, "maaend_dir", None)),
            "OK-WW": mastercfg.read_okww(getattr(cfg, "automas_dir", None),
                                         getattr(cfg, "okww_dir", None)),
        }
    except Exception:
        log.warning("母本配置读不到", exc_info=True)
        out["master"] = {}
    try:
        out["plan"] = plan.next_plan(cfg.automas_dir)
        _last_error.pop("plan", None)
    except Exception as exc:
        if _last_error.get("plan") != (key := f"{type(exc).__name__}: {exc}"):
            log.warning("明日安排算不出来，App 上那一段这次是空的", exc_info=True)
            _last_error["plan"] = key
        out["plan"] = ""
    try:
        from ark_relay.core.ledger import State  # noqa: PLC0415
        from ark_relay.features import resources  # noqa: PLC0415
        out["密钥"] = {"sk": resources.skland_session(cfg)}
        out["今天"] = resources.today(State(Path(state_dir)), datetime.now(tz=SERVER_TZ).strftime("%Y-%m-%d"))
    except Exception:
        log.warning("森空岛会话和今天的统计读不到", exc_info=True)
    return out


STOP_WHY = "停止前"
STOP_PUSHED_FILE = "stop-pushed.txt"


def stop_pushed(state_dir) -> bool:
    """判断本进程「停止前」那份状态是否已经送达手机（供关机看门服务防重复推送）。"""
    return (Path(state_dir) / STOP_PUSHED_FILE).is_file()


def clear_stop_pushed(state_dir) -> None:
    """开机手机通道拉起时清掉上一趟留下的停止前记号。"""
    try:
        (Path(state_dir) / STOP_PUSHED_FILE).unlink(missing_ok=True)
    except OSError:
        log.info("上次停止前那份的记号删不掉，这次关机时看门服务可能不补发", exc_info=True)
