"""在线、空闲时自更新（根因 8）：COS 上有新版不再等下次开机，也不靠人记得跑部署。

不定时去问 COS：主循环每次醒来（跑完的记录落盘、AUTO-MAS 退出、闹钟）调 maybe()，只在机器
「从忙变闲」那一下问一次；进程起来后第一次闲着也算一下（开机那次没问成的，这里再问一遍）。
闲不闲问 busy（在跑、刷声骸、补跑、母本没改回、留机锁），再加上硬锁、调试模式、关机倒计时、
断电前、离下一个队列不到 QUIET_BEFORE_QUEUE。

换版本前写 state/restart-reason.json：新版起到主循环算正常（mark_ready）；起不来，packaging/launch.py
连着 MAX_STARTS 次之后自己退回换之前那一版、给坏版记回滚下限（rolled-back-from.txt，自更新不会再装回它），
退回来的那一版起来时报一声。

重启后再起来的中继（同一次开机）赶上机器在忙，动 AUTO-MAS 的开机步骤不做，挪到闲下来的那一下再做（defer）。
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta
from pathlib import Path

from ark_relay.core.config import SERVER_TZ, atomic_write_text

log = logging.getLogger("ark.selfupdate")

REASON = "restart-reason.json"          # packaging/launch.py 读同一个文件
QUIET_BEFORE_QUEUE = timedelta(minutes=30)
_was_busy = [True]                      # 进程刚起来按忙算：第一次闲着就是「变闲」那一下
_deferred: list = []                    # 再起来时赶上在忙、挪后做的开机步骤（name, fn）


def why_not_now(eng, now: datetime | None = None) -> str:
    """现在不能换版本重启的原因；'' 是可以。"""
    now = (now or datetime.now(tz=SERVER_TZ)).astimezone(SERVER_TZ)
    from ark_relay.core import plan  # noqa: PLC0415
    from ark_relay.features import busy, errwatch, hardlock, modes  # noqa: PLC0415
    sd = eng.cfg.state_dir
    if why := busy.reasons(sd, now, scripts_running=eng._scripts_running, holds=True):
        return why[0]
    if eng._shutdown_issued:
        return "关机倒计时在走"
    if errwatch.going_down():
        return "中继正在停"
    if hardlock.active(sd) or modes.debug_active(sd, now=now):
        return "硬锁或调试模式开着"
    if hardlock.before_power_cut(now):
        return "快到断电时刻"
    for q in plan.schedule(eng.cfg.automas_dir):
        for hhmm in q.get("times") or []:
            hh, mm = (int(x) for x in hhmm.split(":"))
            for day in (now, now + timedelta(days=1)):
                due = day.replace(hour=hh, minute=mm, second=0, microsecond=0)
                if now <= due < now + QUIET_BEFORE_QUEUE and plan.runs_at(q, hhmm, due):
                    return f"{q['name']} {hhmm} 就要跑"
    return ""


def started_before(eng, now: datetime | None = None) -> bool:
    """这次开机里中继起来过没有（部署、自更新、崩溃后再起来）；顺手记下这次开机。读不出开机时刻按头一回起来算。"""
    from ark_relay.features import shutdown  # noqa: PLC0415
    if (booted := shutdown._boot_time(eng, now)) is None:
        return False
    try:
        got = eng.state.store.get("marks", "relay_boot")
        eng.state.store.set("marks", "relay_boot", booted.isoformat(timespec="seconds"))
        seen = datetime.fromisoformat(got) if got else None
    except Exception:  # noqa: BLE001 - 判不出就按头一回起来：开机步骤照做
        log.warning("读写这次开机标记出错，按头一回起来算", exc_info=True)
        return False
    return seen is not None and abs((seen - booted).total_seconds()) <= shutdown.BOOT_SLACK_S


def why_not_step(eng, scope: "tuple[str, str] | None" = None, now: datetime | None = None) -> str:
    """开机补做步骤能不能跑（与整机换版重启解耦）：仅看该步骤自己的目标作用域是否在跑，
    绝不因离下一班不足 30 分钟、调试模式、留机锁或别的游戏在跑而饿死 OK-WW 补丁/关卡门。"""
    if scope is None:
        return why_not_now(eng, now)
    tb = getattr(eng, "target_busy", None)
    sr = getattr(eng, "_scripts_running", None)
    if not callable(tb) and not callable(sr):
        return why_not_now(eng, now)
    from ark_relay.features import errwatch, hardlock  # noqa: PLC0415
    cfg = getattr(eng, "cfg", None)
    sd = getattr(cfg, "state_dir", None)
    if getattr(eng, "_shutdown_issued", False):
        return "关机倒计时在走"
    if errwatch.going_down():
        return "中继正在停"
    if sd is not None and hardlock.active(sd):
        return "硬锁开着"
    busy_now = bool(tb(scope)) if (scope[0] != "all" and callable(tb)) else bool(sr()) if callable(sr) else False
    if busy_now:
        return f"{scope[1]} 正在跑" if scope[1] else "有脚本在跑"
    return ""


def defer(name: str, fn, *, scope: "tuple[str, str] | None" = None) -> None:
    """开机步骤赶上在忙：对应目标空闲时立即补做。"""
    if scope is not None:
        try:
            fn._step_scope = scope
        except (AttributeError, TypeError):
            pass
    _deferred.append((name, fn))


def _drain_deferred(eng, now: datetime | None = None) -> None:
    """逐项按各自作用域放行已就绪的挪后开机步骤，不因整机自更新条件未满或别的游戏在跑而饿死。"""
    if not _deferred:
        return
    kept = []
    while _deferred:
        name, fn = _deferred.pop(0)
        scope = getattr(fn, "_step_scope", None)
        try:
            step_why = why_not_step(eng, scope, now)
        except Exception:  # noqa: BLE001 - 判不出按忙留着下次
            kept.append((name, fn))
            continue
        if step_why:
            kept.append((name, fn))
            continue
        log.info("目标已空闲，补做开机时挪后的「%s」", name)
        try:
            fn()
        except Exception:  # noqa: BLE001 - 一步出错不挡后面
            log.exception("补做开机步骤「%s」出错", name)
    if kept:
        _deferred[:0] = kept


def maybe(eng, now: datetime | None = None) -> bool:
    """闲下来那一下：先按各自作用域补做挪后的开机步骤，再在整机全闲时问 COS 有没有新版、有就换上。True = 已排好重启，主循环该退出了。"""
    _drain_deferred(eng, now)
    try:
        why = why_not_now(eng, now)
    except Exception:  # noqa: BLE001 - 判不出闲不闲就按忙算
        if not _was_busy[0]:            # 一直判不出只报头一次，不每次醒来都进群
            log.warning("判不出现在能不能自更新，按忙算", exc_info=True)
        why = "判不出"
    edge, _was_busy[0] = _was_busy[0] and not why, bool(why)
    if why:
        return False
    apply = getattr(eng, "_apply_update", None)
    return bool(edge and apply is not None and apply())


def note_restart(state_dir, old: str, new: str) -> None:
    """换版本重启前记下从哪版换到哪版；launch.py 据此在新版起不来时退回。记不下不挡重启。"""
    try:
        atomic_write_text(Path(state_dir) / REASON, json.dumps(
            {"why": "selfupdate", "from": old, "to": new, "at": datetime.now(tz=SERVER_TZ).isoformat(timespec="seconds"),
             "starts": 0, "ready": False}, ensure_ascii=False))
    except OSError:
        log.warning("记不下换版原因，%s 起不来时不会自动退回 %s", new, old, exc_info=True)


def mark_ready(state_dir, running: str) -> None:
    """起到主循环了：自更新换上的这一版记成正常；是 launch.py 退回来的这一版就报一声（WARNING 进群）。"""
    if not state_dir:
        return
    p = Path(state_dir) / REASON
    try:
        r = json.loads(p.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return
    except (OSError, ValueError):
        log.warning("重启原因文件 %s 读不了，删掉", p, exc_info=True)
        p.unlink(missing_ok=True)
        return
    if r.get("why") == "rolled_back" and not r.get("said"):
        log.warning("自更新换上的 %s 连着 %s 次起不来，已自动退回 %s（坏版记了回滚下限，自更新不会再装回它）",
                    r.get("to"), r.get("starts"), running)
        r["said"] = True
    elif r.get("why") == "selfupdate" and r.get("to") == running and not r.get("ready"):
        log.info("自更新换上的 %s 已正常起来（从 %s 换过来）", running, r.get("from"))
        r["ready"] = True
    else:
        return
    atomic_write_text(p, json.dumps(r, ensure_ascii=False))
