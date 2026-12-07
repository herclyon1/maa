"""一趟没成、为什么不算普通失败：原因（账本 raw 里的旗标）→ 处置。原来关机（UNFIXABLE）、补跑（eligible）、
日报（episode_kinds）各列一份名单、互相不一样，现在都只查这一张表；新原因在这里加一行。

shutdown_waits：关机前还要不要等它修好。False 是这里谁都修不了（停服、进不了游戏、理智不够、有人按了停），
或关机前另有人补（只差自动采集：collect_retry 单独补那几条路线）；True 是要人来管（有人手动开的、协议更新等人点同意），照旧留着。
kind：日报里这一趟算哪类（ledger.episode_kinds）；空串是照普通失败报。
有原因的一律不补跑：补跑跑的是同一份配置、同一个游戏，原因还在。
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Remedy:
    why: str
    shutdown_waits: bool
    kind: str = ""


# 顺序就是一条记录带了几个旗标时认哪个：先认这里修不了的
CAUSES: dict[str, Remedy] = {
    "manual_stop": Remedy("有人按了停", False, "manual"),
    "maintenance": Remedy("撞上官方维护", False, "maintenance"),
    "maaend_unreachable": Remedy("终末地进不了游戏（客户端待更新）", False, "maintenance"),
    "okww_unreachable": Remedy("鸣潮等不到游戏窗口（客户端待更新）", False, "maintenance"),
    "maa_sanity_short": Remedy("理智不够打一次", False, "nosanity"),
    "maaend_update_after_done": Remedy("这一班做完后装新版自重启", False, "update"),
    "hand_started": Remedy("有人在 AUTO-MAS 上手动开的", True),
    "maaend_agreement_at": Remedy("协议更新要人点同意", True),
    # 不是 raw 里的旗标：失败的任务只剩自动采集时由 ledger.outcome 认（of 永远认不到它）
    "gathering_left": Remedy("只差自动采集，关机前单独补跑", False),
}

# MaaEnd 自动采集：账本 incomplete 里那一项检查的 key，也是它失败时任务名去掉表情后的样子
GATHERING = "自动采集"


def of(raw: "dict | None") -> str:
    """这条记录的原因（CAUSES 的键）；'' 是没有，照普通失败处理。"""
    raw = raw or {}
    return next((k for k in CAUSES if raw.get(k)), "")
