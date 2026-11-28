"""手机在线状态心跳层：仅在有人打开页面（watch 租约）时发心跳，自动按 ntfy 用量降频，并同步写腾讯云 COS。"""
from __future__ import annotations

import json
import logging
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from ark_relay.features.phone_parts.wire import (
    COS_TIMEOUT,
    HB_CRAWL_SEC,
    HB_FAST_UNTIL,
    HB_KICK_GAP,
    HB_SLOW_SEC,
    HB_SLOW_UNTIL,
    HB_STOP_AT,
    HEARTBEAT_SEC,
    NTFY,
    QUOTA_SYNC_SEC,
    WATCH_LEASE_SEC,
    Quota,
    _bj,
    _ntfy_code,
    _UA,
    cos_put,
    hb_key,
    ntfy_account,
)

log = logging.getLogger("ark.phone")

HB_COS_SEC = HEARTBEAT_SEC


class Heartbeat:
    """按需心跳器：有人盯着手机页才发心跳，同时把每跳同步写到 COS 供 App 直读；关机/停服务时发 bye。"""

    def __init__(self, topic: str, state_dir: Path, post=None, cos=None, account=None):
        self.topic = (topic or "").strip()
        self.url = f"{NTFY}/{self.topic}-hb"
        self.state_dir = Path(state_dir)
        self.quota = Quota(self.state_dir)
        self.cos = cos
        self._lease = 0.0
        self._last = 0.0          # 上次发 ntfy 心跳的时刻
        self._cos_last = 0.0      # 上次写 COS 心跳的时刻
        self._cos_ok = True       # 用于同一轮 COS 故障只报一次日志
        self._cos_down = None     # 本轮 COS 连续写失败的起点时刻
        self._cos_why = ""        # 首次失败原因
        self._cos_told = False    # 是否已持续超 COS_OUTAGE_SEC 并推群告警
        # 上机自检 #56 读取的本进程 COS 心跳统计
        self.cos_ok_n = 0
        self.cos_fail_n = 0
        self.cos_last_ok = 0.0
        self._synced = 0.0        # 上次向 ntfy 校准真实用量的时刻
        self._stop_told = ""      # 今日已记录停发 ntfy 心跳的 UTC 日期
        self._kick = threading.Event()
        self._post = post or self._http_post
        self._account = account if account is not None else (None if post else ntfy_account)

    def _http_post(self, payload: bytes, title: str) -> None:
        req = urllib.request.Request(self.url, data=payload, method="POST",
                                     headers={"User-Agent": _UA, "Title": title})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                r.read()
        except urllib.error.HTTPError as exc:
            code, text = _ntfy_code(exc)
            if code == 42908:
                self.quota.mark_full(f"心跳被 ntfy 拒：{text or '42908'}")
            raise

    def sync_quota(self) -> None:
        """向 ntfy 查询同 IP 今日真实用量并校准账本；查不到不报错，沿用本地账本。"""
        if self._account is None:
            return
        self._synced = time.time()
        try:
            n = self.quota.sync(self._account())
        except Exception:  # 查询可选，失败静默沿用本地账本
            log.debug("ntfy 的计数没读到，按中继自己的账本算", exc_info=True)
            return
        if n is not None:
            log.info("📱 ntfy 今天这个 IP 已用 %d 条（中继自己发的 %d 条）", n, self.quota.own())

    def watch(self) -> None:
        """收到手机端 watch：续约 10 分钟并唤醒心跳线程立即回一跳。"""
        self._lease = time.time() + WATCH_LEASE_SEC
        self._kick.set()

    def watched(self) -> bool:
        return time.time() < self._lease

    def sent_today(self) -> int:
        """今天（UTC 日）发出的 ntfy 心跳数。"""
        return self.quota.count("hb")

    def interval(self) -> int:
        total = self.quota.total()
        if total < HB_FAST_UNTIL:
            return HEARTBEAT_SEC
        if total < HB_SLOW_UNTIL:
            return HB_SLOW_SEC
        return HB_CRAWL_SEC

    def pace(self) -> int:
        """写入 COS 心跳对象的预期节奏秒数。"""
        every = self.interval()
        return max(every, HB_SLOW_SEC) if self.quota.stops_beats() else every

    # COS 心跳持续写不进去超过 10 分钟才向群里报一次故障，避免瞬态抖动刷群。
    COS_OUTAGE_SEC = 600

    def cos_beat(self, bye: bool = False) -> bool:
        """把当前心跳（或下线 bye 信号）写入 COS 的 hb 对象；永不抛异常。"""
        if self.cos is None or not self.topic:
            return False
        self._cos_last = time.time()
        body = {"at": int(self._cos_last), "every": self.pace(), "cos_every": HB_COS_SEC}
        if bye:
            body["bye"] = True
            try:
                from ark_relay.features import shutdown  # noqa: PLC0415
                body["off"] = shutdown.poweroff_note(self.state_dir)
            except Exception:
                log.debug("下线心跳的关机原因没整理出来", exc_info=True)
        try:
            why = cos_put(self.cos, hb_key(self.topic), json.dumps(body).encode("utf-8"),
                          COS_TIMEOUT, retry=bye)
        except Exception as exc:  # noqa: BLE001 - 签名或序列化异常绝不打断 ntfy 心跳
            why = str(exc) or type(exc).__name__
        if why:
            self.cos_fail_n += 1
            if self._cos_down is None:
                self._cos_down, self._cos_why = self._cos_last, why
            if self._cos_ok or bye:
                log.info("心跳没能写到腾讯云 COS（%s）%s", why,
                         "，App 要等下次打开才知道已下线" if bye else "，ntfy 心跳照旧")
            elif not self._cos_told and self._cos_last - self._cos_down >= self.COS_OUTAGE_SEC:
                self._cos_told = True
                log.warning("心跳从 %s 起一直写不进腾讯云，已经 %.0f 分钟（最近一次：%s）：这段时间 App 打开时读到的是"
                            "写不进之前的那一跳；手机信箱的心跳照旧", _bj(self._cos_down, "%H:%M:%S"),
                            (self._cos_last - self._cos_down) / 60, why)
            self._cos_ok = False
            return False
        if self._cos_down is not None:
            # 心跳重连恢复属事后闭环/瞬态重连成功：记 info（持续超 600 秒的故障已由上方 warning 直推企微群）。
            log.info("心跳又写得进腾讯云了（断了 %.0f 秒%s）\n没写上的原因：%s",
                     self._cos_last - self._cos_down, "，期间报过群" if self._cos_told else "",
                     self._cos_why)
        self._cos_ok, self._cos_down, self._cos_why, self._cos_told = True, None, "", False
        self.cos_ok_n += 1
        self.cos_last_ok = self._cos_last
        return True

    def cos_report(self) -> dict:
        """给上机自检 #56 汇报本进程 COS 心跳的成败统计与当前故障状态。"""
        return {"ok": self.cos_ok_n, "failed": self.cos_fail_n, "last_ok": self.cos_last_ok,
                "down_since": self._cos_down, "why": self._cos_why, "told": self._cos_told,
                "cos": self.cos is not None}

    def beat(self) -> bool:
        """发一跳心跳：COS 始终写，ntfy 未到额度上限时发；返回 ntfy 是否发出。"""
        self.cos_beat()
        if self.quota.full():
            return False
        if self.quota.stops_beats():
            if self._stop_told != Quota.day():
                self._stop_told = Quota.day()
                log.info("📱 ntfy 今天已用 %d 条（到 %d 条就停），心跳只写腾讯云 COS，"
                         "留额度给状态通知和手机的指令", self.quota.total(), HB_STOP_AT)
            return False
        try:
            self._post(f"hb {self.interval()}".encode(), "hb")
        except Exception:
            log.debug("心跳没发出去", exc_info=True)
            return False
        self._last = time.time()
        self.quota.add("hb")
        return True

    def bye(self) -> None:
        """服务停止或关机前发下线信号，让手机页立刻知道机器已关机。"""
        if not self.quota.full():
            try:
                self._post(b"bye", "bye")
                self.quota.add("bye")
                log.info("📱 已发下线心跳（bye）")
            except Exception:
                log.debug("下线心跳没发出去", exc_info=True)
        self.cos_beat(bye=True)

    _slice_s = 1        # 测试可调短切片等待，避免真睡

    def loop(self, stop) -> None:
        """后台心跳主循环：启动先发一跳，有人看时按节奏发，收到 stop 信号立刻发 bye 退出。"""
        self.sync_quota()
        self.beat()
        while not stop():
            kicked = self._kick.is_set()
            self._kick.clear()
            wait = 5
            if self.watched():
                if time.time() - self._synced >= QUOTA_SYNC_SEC:
                    self.sync_quota()
                every = self.interval()
                need = min(every, HB_KICK_GAP) if kicked else every
                since = time.time() - self._last
                stopped = self.quota.stops_beats()
                beat = not stopped and since >= need
                if beat:
                    self.beat()
                    left = every
                elif stopped:
                    left = every
                else:
                    left = every - since
                if self.cos is not None:
                    if not beat and (kicked or time.time() - self._cos_last >= HB_COS_SEC):
                        self.cos_beat()
                    left = min(left, HB_COS_SEC - (time.time() - self._cos_last))
                wait = max(1, int(left + 0.999))
            for _ in range(wait):
                if stop() or self._kick.is_set():
                    break
                time.sleep(self._slice_s)
        self.bye()
