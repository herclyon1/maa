"""当天业务目标（根因 1）：今天排了的每个游戏、在做的每件后续动作，还剩哪些没了结。

关机原来不看「今天的活干完没有」：16 道闸里只有出过事的功能各自报「我还在忙」，
_shift_unfixed 也只看当前这一班（晚班只跑 MAA，早班终末地 / 鸣潮没修好的看不见）。
这里按天看：今天到过点的每个队列逐个对账本，再加上在做的补跑、刷声骸、活跃 / 基质补刷、
客户端更新重跑、在跑的脚本。

A1-2 先影子运行：关机每判一次，shadow() 拿它和旧判定对一遍，不一致只记一行 relay.log
（变了才记），判定照旧。确认一周没有误判再让关机、日报、留机锁改读它。
还没接的：实时体力（resources 森空岛 / activity 库街区）和「做不了」（等 A1-3 账本 outcome）。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime

from ark_relay.core import plan

log = logging.getLogger("ark.daygoals")

NOW, WAIT = "现在能做", "要等"
# 旧判定里关乎「活干完没有」的结论；其余（调试模式、跳过、留机锁、日报、刚开机…）不拿来比
_WORK_CODES = frozenset({"go", "makeup", "running", "farming", "updating", "essence-filler", "shift-failed"})
_last_said: list = [None]


@dataclass(frozen=True)
class Goal:
    game: str
    item: str
    state: str

    def __str__(self) -> str:
        return f"{self.game}：{self.item}（{self.state}）"


def outstanding(eng, now: datetime) -> list[Goal]:
    """今天还没了结的事；空表＝今天的活都了结了。"""
    from ark_relay.features import activity, echofarm, essence, makeup, shutdown  # noqa: PLC0415
    sd = eng.cfg.state_dir
    entries = eng._recent_entries(now)
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    window = int((now - midnight).total_seconds() // 60) + 1
    off = shutdown._off_shift(eng, entries)
    out = [Goal(q["name"], line, NOW)
           for q in plan.recent_due_queues(eng.cfg.automas_dir, now, window_minutes=window) if q["due"] >= midnight
           for line in shutdown._shift_unfixed([q], entries, off)]
    if going := makeup.waiting(eng, now):
        out.append(Goal("补跑", "、".join(going), WAIT))
    if farm := echofarm.current(sd):
        out.append(Goal("鸣潮", f"刷{farm.get('name') or '声骸'}到 {farm.get('until')}", WAIT))
    for game, mod in (("鸣潮", activity), ("终末地", essence)):
        if why := mod.holding(eng, now):
            out.append(Goal(game, why, WAIT))
    if eng._deferred_update_busy():
        out.append(Goal("游戏客户端", "更新或重跑", WAIT))
    if eng._scripts_running():
        out.append(Goal("调度程序", "有脚本在跑", WAIT))
    return out


def shadow(eng, now: datetime, verdict) -> None:
    """影子比对：旧判定说关、这里还有没了结的，或反过来，记一行（同样的不一致只记一次）。"""
    if verdict.code not in _WORK_CODES:
        return
    try:
        goals = outstanding(eng, now)
    except Exception as exc:  # noqa: BLE001 - 影子算不出不许碰关机判定
        key = ("error", type(exc).__name__)
        if _last_said[0] != key:
            _last_said[0] = key
            log.info("当天目标（影子）算不出：%s: %s，旧判定照旧", type(exc).__name__, exc, exc_info=True)
        return
    if (verdict.code != "go") == bool(goals):
        _last_said[0] = None
        return
    key = (verdict.code, tuple(map(str, goals)))
    if _last_said[0] != key:
        _last_said[0] = key
        log.info("当天目标（影子）和关机判定不一致：旧判定「%s：%s」，当天目标%s", verdict.code, verdict.reason,
                 "还剩 " + "；".join(map(str, goals)) if goals else "都了结了")
