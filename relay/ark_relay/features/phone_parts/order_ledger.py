"""手机配置指令的新旧顺序账本（OrderLedger）：防跨通道旧指令覆盖新设置，同时抵御远未来时钟偏斜与异常状态文件。

核心职责：
- 定义手机与本机的最大合理时钟偏快幅度 `MAX_CLOCK_SKEW_MS = 300_000`（5 分钟）；
- 读盘与写盘合并 `queues.phone_order` 时自动丢弃非整数、布尔值、`<= 0`、损坏键名，以及超出本机时间 5 分钟以上的远未来异常条目；
- 校验来件毫秒时间戳：正常时钟范围内维持严格单调递增防回盖（B新绝不被A旧覆盖）；若来件时间比本机快超 5 分钟，仅记 1 条纯中文告警提醒检查手机时间，且拒绝把该偏快时刻记入顺序账，避免后续正常指令被锁死。
"""
from __future__ import annotations

import logging
import threading
import time

log = logging.getLogger("ark.phone")

# 手机相对本机允许的最大时钟偏快幅度（5 分钟 = 300,000 毫秒）；
# 超过此上限即视为远未来异常时钟，既不写入顺序账，也在读盘和合并写盘时自动过滤。
MAX_CLOCK_SKEW_MS = 300_000
# 顺序账默认最多保留最近活跃的多少个配置主键。
DEFAULT_ORDER_KEEP = 256
# 远未来时钟告警的近期指令标识去重上限，防止同一条指令经排序、预检、认领重复刷告警。
_SKEW_WARN_KEEP = 256

_skew_warn_lock = threading.Lock()
_skew_warned_ids: list[str] = []


def _now_ms_default() -> int:
    """返回当前本机时钟的整数毫秒时间戳。"""
    return int(time.time() * 1000)


def _warn_skew_once(token: str) -> None:
    """对同一条远未来偏快指令最多发出 1 条纯中文群告警，避免在排序与认领步骤重复刷群。"""
    with _skew_warn_lock:
        if token and token in _skew_warned_ids:
            return
        if token:
            _skew_warned_ids.append(token)
            if len(_skew_warned_ids) > _SKEW_WARN_KEEP:
                del _skew_warned_ids[:-_SKEW_WARN_KEEP]
    log.warning("手机发来的指令时间比本机快了超过 5 分钟，已交由这边核对时钟；本次照常执行，但不按该偏快时间锁住后续正常指令")


class OrderLedger:
    """配置/开关类指令的单调时间戳账本（带 5 分钟远未来偏斜保护与异常值容错）。"""

    MAX_CLOCK_SKEW_MS = MAX_CLOCK_SKEW_MS

    def __init__(self, keep: int = DEFAULT_ORDER_KEEP, *, now_ms=None):
        self.keep = max(1, int(keep))
        self._now_ms = now_ms if now_ms is not None else _now_ms_default
        self.entries: dict[tuple[str, str], int] = {}
        self._skew_warned = False

    def current_ms(self) -> int:
        """获取当前本机毫秒时刻（测试可注入假时钟）。"""
        return int(self._now_ms())

    @staticmethod
    def encode_key(key: "tuple[str, str]") -> str:
        """把 `(类别, 目标键)` 编码成可存进状态文件的单串键名。"""
        return f"{key[0]}|{key[1]}"

    @staticmethod
    def decode_key(raw: object) -> "tuple[str, str] | None":
        """把状态文件里的顺序账键名还原回 `(类别, 目标键)`；格式损坏时返回 None。"""
        if not isinstance(raw, str) or "|" not in raw:
            return None
        cat, target = raw.split("|", 1)
        return (cat, target) if cat else None

    @classmethod
    def is_valid_ts(cls, ts_ms: object, now_ms: int) -> bool:
        """判断毫秒时间戳是否为正整数且未超出本机时间 + 5 分钟上限（拒绝布尔、浮点、负数、0 与远未来值）。"""
        return (
            isinstance(ts_ms, int)
            and not isinstance(ts_ms, bool)
            and 0 < ts_ms <= int(now_ms) + cls.MAX_CLOCK_SKEW_MS
        )

    @staticmethod
    def raw_ts_ms(body: "dict | None") -> "int | None":
        """从指令 `_meta` 提取原始毫秒发出时刻（优先取与 `sent` 对齐的 13 位 `cmd_id` 毫秒前缀，否则 `sent * 1000`）。"""
        meta = (body or {}).get("_meta") or {}
        sent = meta.get("sent")
        if not isinstance(sent, int) or isinstance(sent, bool):
            nt = meta.get("ntfy_time")
            sent = nt if isinstance(nt, int) and not isinstance(nt, bool) else None
        if sent is None or sent <= 0:
            return None
        cid = str(meta.get("cmd_id") or "").strip()
        head = cid.split("-", 1)[0] if "-" in cid else ""
        if len(head) == 13 and head.isdigit():
            ms = int(head)
            if ms // 1000 == sent:
                return ms
        return sent * 1000

    def load_dict(self, raw_order: object, *, now_ms: "int | None" = None) -> "dict[tuple[str, str], int]":
        """从状态文件的 `queues.phone_order` 加载有效项，丢弃损坏或远未来异常项并汇总记告警。"""
        cur_ms = self.current_ms() if now_ms is None else int(now_ms)
        if raw_order is None:
            return dict(self.entries)
        if not isinstance(raw_order, dict):
            log.debug("手机指令新旧顺序账本格式不是字典（%s）", type(raw_order).__name__)
            log.info("手机指令新旧顺序账本格式不对，已忽略")
            return dict(self.entries)
        dropped = 0
        for rk, rv in raw_order.items():
            dk = self.decode_key(rk)
            if dk is None or not self.is_valid_ts(rv, cur_ms):
                dropped += 1
                continue
            prev = self.entries.get(dk)
            if prev is None or rv > prev:
                self.entries[dk] = rv
        if dropped:
            from ark_relay.features import errwatch  # noqa: PLC0415
            log.warning("读取手机指令新旧顺序账本时丢弃了 %d 条损坏或异常时间记录", dropped, extra=errwatch.no_hold())
        return dict(self.entries)

    def merge_snapshot(
        self,
        cur: object,
        current: "dict[tuple[str, str], int] | None" = None,
        *,
        keep: "int | None" = None,
        now_ms: "int | None" = None,
    ) -> "dict[str, int]":
        """合并磁盘旧账与内存新账：两边先过滤非整数/布尔/`<= 0`/超 5 分钟远未来项（丢弃时汇总告警），再同键取大并保留最近 `keep` 条。"""
        cur_ms = self.current_ms() if now_ms is None else int(now_ms)
        limit = self.keep if keep is None else max(1, int(keep))
        merged: dict[str, int] = {}
        dropped = 0
        if cur is not None and not isinstance(cur, dict):
            log.debug("合并手机指令新旧顺序账本时磁盘旧账格式不是字典（%s）", type(cur).__name__)
            log.info("合并手机指令新旧顺序账本时磁盘旧账格式不对，已忽略")
        elif isinstance(cur, dict):
            for rk, rv in cur.items():
                if self.decode_key(rk) is not None and self.is_valid_ts(rv, cur_ms):
                    merged[rk] = rv
                else:
                    dropped += 1
        source = self.entries if current is None else current
        for dk, dv in source.items():
            if not self.is_valid_ts(dv, cur_ms):
                dropped += 1
                continue
            ek = self.encode_key(dk)
            prev = merged.get(ek)
            if prev is None or dv > prev:
                merged[ek] = dv
        if dropped:
            from ark_relay.features import errwatch  # noqa: PLC0415
            log.warning("合并手机指令新旧顺序账本时丢弃了 %d 条损坏或异常时间记录", dropped, extra=errwatch.no_hold())
        if len(merged) > limit:
            top = sorted(merged.items(), key=lambda kv: kv[1], reverse=True)[:limit]
            merged = dict(top)
        return merged

    def sanitize_ts(self, ts_ms: "int | None", *, now_ms: "int | None" = None, warn: bool = True) -> "int | None":
        """核验单条来件毫秒时刻：正常时间原样返回；若比本机快超 5 分钟，告警一次并返回 None，避免毒化顺序账。"""
        if ts_ms is None or isinstance(ts_ms, bool) or not isinstance(ts_ms, int) or ts_ms <= 0:
            return None
        cur_ms = self.current_ms() if now_ms is None else int(now_ms)
        if ts_ms > cur_ms + self.MAX_CLOCK_SKEW_MS:
            if warn and not self._skew_warned:
                self._skew_warned = True
                log.warning("手机发来的指令时间比本机快了超过 5 分钟，已交由这边核对时钟；本次照常执行，但不按该偏快时间锁住后续正常指令")
            return None
        return ts_ms


def sanitize_cmd_ts(body: "dict | None", *, now_ms: "int | None" = None) -> "int | None":
    """信箱排序与单调守卫的统一取时入口：远未来超 5 分钟时钟只告警 1 次且返回 None，绝不锁死后续正常指令。"""
    ts_ms = OrderLedger.raw_ts_ms(body)
    if ts_ms is None:
        return None
    cur_ms = _now_ms_default() if now_ms is None else int(now_ms)
    if ts_ms > cur_ms + MAX_CLOCK_SKEW_MS:
        meta = (body or {}).get("_meta") or {}
        token = str(meta.get("cmd_id") or meta.get("ntfy_id") or meta.get("cos_key") or ts_ms).strip()
        _warn_skew_once(token)
        return None
    return ts_ms
