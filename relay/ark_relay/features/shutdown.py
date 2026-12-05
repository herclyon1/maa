"""Shutdown decision: should this round power the machine off, and why.

`decide` judges and writes nothing; `execute_tick` (`ShutdownExecutionFSM`) does what follows a "go" (the
command itself is Engine._power_off); `abort_countdown` cancels the relay's own
countdown when a phone order asks for it.
"""
from __future__ import annotations

import logging
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta

from statemachine import State, StateMachine

from ark_relay.features import modes
from ark_relay.core import texts, plan
from ark_relay.features import stagegate
from ark_relay.features import selfcheck as tape
from ark_relay.core.config import SERVER_TZ
from ark_relay.core.statestore import StateCorruptError

log = logging.getLogger("ark.shutdown")

# How far a round's FIRST record may sit from a scheduled time and still count
# as that scheduled round. Only the first record is tested: a queue's later
# scripts legitimately land 40+ minutes in (MAA then MaaEnd), so testing every
# record against this window would call every healthy morning "manual".
MANUAL_WINDOW_MIN = 30


def _entry_time(e: dict, key: str = "started") -> datetime:
    """A ledger entry's `key` timestamp on the relay's clock."""
    return datetime.fromisoformat(e[key]).astimezone(SERVER_TZ)


def _boot_time(eng, now: datetime | None = None) -> datetime | None:
    """When this machine last booted, or None when it cannot be told.

    来龙去脉见 docs/CODE-HISTORY.md「shutdown.py:_boot_time」。
    """
    now = (now or datetime.now(tz=SERVER_TZ)).astimezone(SERVER_TZ)
    try:
        import ctypes  # noqa: PLC0415 - Windows only, imported where used
        # The return value is 64-bit; without a declared restype ctypes truncates it
        # to a 32-bit int, and any uptime past 24.8 days turns negative.
        ctypes.windll.kernel32.GetTickCount64.restype = ctypes.c_ulonglong
        ms = ctypes.windll.kernel32.GetTickCount64()
    except (AttributeError, OSError):
        return None
    if not ms or ms < 0:
        return None
    return now - timedelta(milliseconds=int(ms))


def _recent_entries(eng, now: datetime) -> list[dict]:
    """Today's ledger plus yesterday's, for queue-completion checks.

    The ledger is keyed by each run's *start* date, so an evening queue
    checked just after midnight has its records in yesterday's file; a
    today-only read makes a finished queue look like it never ran.
    """
    return (eng.state.read_ledger(now.strftime("%Y-%m-%d"))
            + eng.state.read_ledger((now - timedelta(days=1)).strftime("%Y-%m-%d")))


def _missing_kinds(eng, q: dict, entries: list[dict]) -> list[str]:
    """The scripts of queue `q` not recorded since its own time."""
    from ark_relay.features import handle as missed  # noqa: PLC0415
    if missed._sat_out(eng, q["due"].astimezone(SERVER_TZ).strftime("%Y-%m-%d"), q["name"]):
        return []
    # Only runs started at or after this queue's own time count -
    # otherwise the morning's MaaEnd would satisfy the evening queue.
    ran = {e["script"] for e in entries if _entry_time(e) >= q["due"] - timedelta(minutes=5)}
    # MAA the stage gate pulled from this run is not waited for (stagegate.py).
    return [k for k in q["kinds"] if k not in ran
            and not (k == "MAA" and stagegate.excused(eng.cfg.state_dir, q["name"], q["due"]))]


def _missing_scripts(eng, queues: list[dict], entries: list[dict]) -> list[str]:
    """For each queue, the scripts it has not recorded since its own time (one line per queue)."""
    return [f"队列「{q['name']}」还差 {'、'.join(missing)}"
            for q in queues if (missing := _missing_kinds(eng, q, entries))]


def _unfinished_queues(eng, now: datetime, entries: list[dict]) -> list[str]:
    """Queues that came due recently and are still missing one of their scripts.

    来龙去脉见 docs/CODE-HISTORY.md「shutdown.py:_unfinished_queues」。
    """
    return _missing_scripts(eng, plan.recent_due_queues(eng.cfg.automas_dir, now), entries)


# How far ahead a scheduled queue still counts as the one this boot was woken for
# (the machine wakes 15 minutes before the morning shift, 10 before the evening one).
SHIFT_AHEAD_MIN = 60


def _shift_queues(eng, now: datetime, booted: datetime) -> list[dict]:
    """The AUTO-MAS queues (morning / evening shift) that came due while this boot was up.

    No two-hour cut-off as in recent_due_queues' default: an OK-WW shift can run for two
    hours, and its end would fall out of the window it began in. A shift the stage gate
    emptied (stagegate.recent_pulled) is a shift too.
    今日已按 skip_today 有意跳过的队列（missed._sat_out 为真）不计入本轮到点排期：
    既严守 D-1010「跳过不关机」，也防止恢复定时后触发假 LANDING_UNSEEN 告警与假 alarm_hold（#233）。
    """
    from ark_relay.features import handle as missed  # noqa: PLC0415
    window = int((now - booted).total_seconds() // 60) + 1
    found = (plan.recent_due_queues(eng.cfg.automas_dir, now, window_minutes=window)
             + stagegate.recent_pulled(eng.cfg.state_dir, now, window_min=window))
    return [
        q for q in found
        if q["due"] >= booted
        and not missed._sat_out(eng, q["due"].astimezone(SERVER_TZ).strftime("%Y-%m-%d"), q["name"])
    ]


BOOT_UNKNOWN = "看不出这次是什么时候开的机"
LANDING_UNSEEN = "这趟跑完以后中继重启过，重启前后都没看到这趟跑完"
# Stay-on reasons that are the relay losing track, not a state: ShutdownExecutionFSM._log_wait_change logs them as WARNING.
RELAY_LOST_TRACK = (BOOT_UNKNOWN, LANDING_UNSEEN)


def _current_shift(shift: list[dict]) -> list[dict]:
    """The newest shift among the queues due on this boot: the latest-due queue and those due
    within RETRY_LINK_H before the one after them. A boot the power-off skipped (debug mode,
    「下次跑完不关机」) can hold the morning shift and the evening one; until 11-08 a script
    the morning shift never recorded (one the evening queue does not run, so no later record
    stands in for it) kept every decision of the evening at 「还差」 and the machine on for
    good (audit 11-08 A-16). The morning's own alarms are not this function's: it is used
    for the power-off and the after-shift check only (_shift_overdue still sees every queue).
    """
    out = sorted(shift, key=lambda q: q["due"], reverse=True)
    for i in range(1, len(out)):
        if out[i - 1]["due"] - out[i]["due"] > timedelta(hours=RETRY_LINK_H):
            return out[:i]
    return out


def _not_shift(eng, now: datetime, entries: list[dict], booted, shift: list[dict]) -> "tuple[str, str] | None":
    """Why this decision is not the one right after a morning / evening shift finished:
    (code, why), or None when it is (or the shift is still running). Code 「shift-held」:
    the shift finished but its power-off was cancelled (1075) or never went down (_forfeited,
    written only by _give_up_poweroff); decide reads it as not-shift.

    The user's rule (quoted in USER-SWITCHES.txt at shutdown.py:_say_if_moment_passed):
    only a shift from the AUTO-MAS schedule, run on this boot, whose records this
    relay saw land, may end in a power-off. Everything else - a boot by hand, a run started
    by hand, a relay restarted without seeing the shift land - leaves the machine on.
    中继自己派的补跑（makeup）和游戏客户端更新后的追跑（updating）属于这一班的收尾：进行/等待期间
    只暂缓关机，结束后照常 D-1010 关机（用户 2026-12-05 17:41「你们干啥吃的又不是他自己自动开机」；
    2026-10-15 起把它们记成「这一班关机机会已过」，害 12-05 早班补跑 10:56 走通后空转 6 个多小时）。
    """
    if booted is None:
        return "not-shift", BOOT_UNKNOWN
    shift = _current_shift(shift)
    if not shift:
        ahead = plan.recent_due_queues(eng.cfg.automas_dir, now + timedelta(minutes=SHIFT_AHEAD_MIN),
                                       window_minutes=SHIFT_AHEAD_MIN)
        if soon := [q for q in ahead if q["due"] > now]:
            return "shift-ahead", f"排期 {min(q['due'] for q in soon):%H:%M} 那趟还没开始"
        return "not-shift", f"这次是 {booted.astimezone(SERVER_TZ):%m-%d %H:%M} 开的机，之后没有到点的排期"
    if missing := _missing_scripts(eng, shift, entries):
        # Still running, or failed: nothing to judge before every script of the shift
        # has recorded.
        return "shift-running", "；".join(missing)
    if held := _forfeited(eng, shift):
        # The shift did finish (shiftcheck still counts it); only its power-off is gone.
        return "shift-held", held
    if not _seen_landing(eng, booted, shift):
        return "not-shift", LANDING_UNSEEN
    if eng._last_round_manual(now, entries):
        return "not-shift", "最近一轮是手动触发的"
    return None


BOOT_SLACK_S = 120   # the boot time is now - uptime, so two reads of one boot differ by seconds


# A failed run nobody here can fix: the game's servers down (maintenance / maaend_unreachable /
# okww_unreachable), MAA short on sanity (maa_sanity_short, ledger.episode_kinds "nosanity"),
# a MaaEnd update restart after the round was already done, or the user's own stop (manual_stop).
UNFIXABLE = ("maintenance", "maaend_unreachable", "okww_unreachable", "maa_sanity_short",
             "maaend_update_after_done", "manual_stop")


def _incomplete_unfixed(e: dict) -> str:
    """Remaining undone summary of an ok=True record after dropping gathering-only items
    (which collect_retry re-runs at the power-off moment); '' when nothing else is undone."""
    why = str(e.get("incomplete") or "").strip()
    if not why:
        return ""
    if e.get("script") == "MaaEnd":
        from ark_relay.core.ledger import strip_incomplete_items  # noqa: PLC0415
        from ark_relay.features.collect_retry import GATHERING_UNDONE  # noqa: PLC0415
        why = strip_incomplete_items(why, GATHERING_UNDONE).strip()
    return why


_LEADING_EMOJI = re.compile(r"^[^\u4e00-\u9fffA-Za-z0-9]+")


def _strip_task_emoji(name: str) -> str:
    """去掉任务名前缀 emoji/符号，避免跨模块导入 collector_maaend 私有 helper。"""
    return _LEADING_EMOJI.sub("", str(name or "")).strip()


def _shift_unfixed(shift: list[dict], entries: list[dict], off: "set[int] | frozenset" = frozenset()) -> list[str]:
    """「明日方舟（开始唤醒）」 for each (script, user, mode) of the current shift (_current_shift)
    whose latest record since the shift's time failed or ended incomplete, unless that failure is
    UNFIXABLE or gathering only. A later clean record (an AUTO-MAS retry, the make-up, a run by
    hand) fixes it. manual_stop records neither fix nor fail (ledger.manual_stop) and are skipped
    so they never mask an earlier real failure. Off-shift (`off`: test or hand-started) runs that
    failed or ended incomplete do not count against the shift; a clean off-shift run fixes it.
    Transitional records are superseded by any non-transitional record of the same key, while a
    shift whose only record for a key is a failed transitional one (e.g. a MaaEnd update restart
    with RunTimesLimit=1) still holds."""
    from ark_relay.core import ledger as core  # noqa: PLC0415
    from ark_relay.features.handle import GAME  # noqa: PLC0415 - handle imports this module
    from ark_relay.features.makeup import GATHERING  # noqa: PLC0415
    cur = _current_shift(shift)
    if not cur:
        return []
    since = min(q["due"] for q in cur) - timedelta(minutes=5)
    kinds = {k for q in cur for k in q.get("kinds", [])}
    latest_final: dict = {}
    latest_trans: dict = {}
    corrupt_count = 0
    for e in entries:
        try:
            if e.get("script") not in kinds or _entry_time(e) < since or core.manual_stop(e):
                continue
            clean_ok = bool(e.get("ok")) and not _incomplete_unfixed(e)
            if id(e) in off and not clean_ok:
                continue
            key = (e["script"], str(e.get("user") or ""), core.maa_mode(e))
            bucket = latest_trans if e.get("transitional") else latest_final
            if key not in bucket or _entry_time(e) >= _entry_time(bucket[key]):
                bucket[key] = e
        except (KeyError, TypeError, ValueError) as exc:
            corrupt_count += 1
            log.debug("核查本班账本条目损坏（%s: %s）", type(exc).__name__, exc)
            log.warning("核查本班账本条目时内容或时间损坏，保守按未修异常留机", exc_info=True)
    latest = {**latest_trans, **latest_final}
    out = []
    if corrupt_count:
        out.append(f"账本有 {corrupt_count} 条记录时间或内容损坏，保守留机")
    for (script, _user, mode), e in sorted(latest.items()):
        raw = e.get("raw") or {}
        label = ({"OK-WW": "鸣潮", **GAME}).get(script, script) + ("剿灭" if mode == "剿灭" else "")
        if e.get("ok"):
            if undone := _incomplete_unfixed(e):
                out.append(f"{label}（{core._incomplete_note(undone)}）")
            continue
        if any(raw.get(k) for k in UNFIXABLE):
            continue
        if raw.get("automas_config_skip") and any(
                s2 == script and m2 == mode and _entry_time(e2) >= _entry_time(e)
                and bool(e2.get("ok")) and not _incomplete_unfixed(e2)
                for (s2, _u2, m2), e2 in latest_final.items()):
            continue
        failed = [str(t) for t in e.get("failed_tasks") or []]
        if failed and all(_strip_task_emoji(t) == GATHERING for t in failed):
            continue
        what = "、".join(failed[:3]) + ("…" if len(failed) > 3 else "")
        out.append(f"{label}（{what or '没说是哪一项'}）")
    return out


def _newest_shift(shift: list[dict]) -> "dict | None":
    return max(shift, key=lambda q: q["due"]) if shift else None


def _shift_tag(q: dict) -> str:
    """One shift run: its queue and due time (a later shift on the same boot is another)."""
    return f"{q.get('name')}|{q['due'].astimezone(SERVER_TZ).isoformat()}"


def _forfeited(eng, shift: list[dict]) -> str:
    """读取本班是否已失去关机机会（_note_forfeit）；状态存储读失败时显式打 ERROR 并 fail-closed 禁误关。"""
    q = _newest_shift(shift)
    try:
        got = eng.state.store.get("marks", "shutdown_forfeit")
    except Exception as exc:
        # 状态库损坏或读失败必须 fail-closed，严禁返回空放行关机（对外文案走纯白话中文，原始异常仅记日志）
        log.error("读取关机机会标记 shutdown_forfeit 失败（%s: %s），保守按已失去本次关机机会处理，禁止误关机",
                  type(exc).__name__, exc, exc_info=True)
        return "状态记录暂时读不出，保守不关机"
    if q is None or not isinstance(got, dict) or got.get("shift") != _shift_tag(q):
        return ""
    return str(got.get("why") or "")


def _note_forfeit(eng, now: datetime, hold: str) -> None:
    """本次开机最新那一班的关机被 1075 人工取消、或发出 10 分钟没关下去（只由 _give_up_poweroff 调用）：
    记进 state.json marks.shutdown_forfeit，本进程或同一次开机里重启的中继都不再给这一班关机，
    只进群报一句；下一趟早班/晚班跑完照常关机。补跑、游戏更新只暂缓关机，不写这个标记。"""
    booted = eng._boot_time(now)
    q = _newest_shift(_shift_queues(eng, now, booted)) if booted is not None else None
    if q is None:
        return
    tag = _shift_tag(q)
    try:
        got = eng.state.store.get("marks", "shutdown_forfeit")
        if isinstance(got, dict) and got.get("shift") == tag:
            return
        done = _shift_finished(eng, now, q)
        why = (f"{q.get('name')} {q['due'].astimezone(SERVER_TZ):%H:%M} 那趟"
               + (f" {done:%H:%M} 跑完" if done else "跑完")
               + f"后，{now:%H:%M} 关机没成（{hold}），这一班不再自动关机；下一趟早班/晚班跑完照常关机")
        eng.state.store.set("marks", "shutdown_forfeit", {"shift": tag, "why": why, "at": now.isoformat()})
    except Exception:  # the process keeps judging; a restart would forget it
        log.warning("「这一班不再自动关机」没记到磁盘，中继重启后可能再给这一班关一次机", exc_info=True)
        return
    log.info("这一班不再自动关机：%s", why)


def _shift_finished(eng, now: datetime, q: dict) -> "datetime | None":
    """When shift run `q` finished: the latest end among its scripts' records since its time."""
    since = q["due"] - timedelta(minutes=5)
    ends = []
    for e in eng._recent_entries(now):
        try:
            if e.get("script") in q.get("kinds", []) and _entry_time(e) >= since:
                ends.append(_entry_time(e, "finished") if e.get("finished") else _entry_time(e))
        except (KeyError, TypeError, ValueError) as exc:
            log.debug("计算班次结束时刻时跳过损坏账本记录（%s: %s）", type(exc).__name__, exc)
            log.warning("计算班次结束时刻时跳过一条损坏的账本记录", exc_info=True)
            continue
    return max(ends) if ends else None


def _poweroff_why(eng, now: datetime) -> dict:
    """Why the relay powers off now, for state.json and the last heartbeat: which shift,
    when it finished. {"why", "shift", "due", "finished"}."""
    booted = eng._boot_time(now)
    q = _newest_shift(_shift_queues(eng, now, booted)) if booted is not None else None
    if q is None:
        return {"why": f"中继 {now:%H:%M} 判定本轮已处理完毕，发出关机"}
    due = q["due"].astimezone(SERVER_TZ)
    done = _shift_finished(eng, now, q)
    return {"why": f"{q.get('name')}（排期 {due:%H:%M}）"
                   + (f"{done:%H:%M} 跑完，" if done else "跑完，") + f"中继 {now:%H:%M} 发出关机",
            "shift": q.get("name"), "due": due.isoformat(),
            "finished": done.isoformat() if done else None}


def note_handled(eng, now: datetime) -> None:
    """Records landed on this boot: keep {boot, at} in state.json marks, so a relay restarted
    on the same boot still counts the shift as seen landing (_seen_landing)."""
    booted = eng._boot_time(now)
    if booted is None:
        return
    try:
        eng.state.store.set("marks", "handled_boot", {"boot": booted.isoformat(), "at": now.isoformat()})
    except Exception:  # the in-memory flag still holds for this process
        log.warning("「这次开机看到过记录落账」没记到磁盘，中继重启后会当作没看到", exc_info=True)


def _seen_landing(eng, booted: datetime, shift: list[dict]) -> bool:
    """This process saw records land, or one before it did on this same boot after the shift came due."""
    if eng._handled_any:
        return True
    try:
        got = eng.state.store.get("marks", "handled_boot")
    except Exception as exc:
        # 状态库读失败时 fail-closed，绝不放行误关机
        log.error("读取落账标记 handled_boot 失败（%s: %s），保守按未见过落账处理，禁止误关机",
                  type(exc).__name__, exc, exc_info=True)
        return False
    if not isinstance(got, dict) or not shift:
        return False
    try:
        boot, at = datetime.fromisoformat(got["boot"]), datetime.fromisoformat(got["at"])
    except (KeyError, TypeError, ValueError):
        return False
    return abs((boot - booted).total_seconds()) <= BOOT_SLACK_S and at >= max(q["due"] for q in shift)


def _schedule_times(eng) -> list[tuple[dict, str]]:
    """(queue, "HH:MM") for every scheduled queue time in AUTO-MAS's own queue config;
    _near_due asks plan.runs_at whether that time runs anything on the day."""
    return [(q, t) for q in plan.schedule(eng.cfg.automas_dir) for t in q.get("times", [])]


def _near_due(first: datetime, times: list[tuple[dict, str]]) -> bool:
    """`first` is within MANUAL_WINDOW_MIN of a scheduled time that runs something that
    day. A time off that weekday, or whose items all sit the day out (the relay's own
    one-day skip), is no shift: a hand start next to it stays a hand start (audit,
    10-13: raw queue times read without the weekday rule)."""
    for q, hhmm in times:
        try:
            hh, mm = (int(x) for x in hhmm.split(":"))
        except ValueError:
            continue
        due = first.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if abs((first - due).total_seconds()) <= MANUAL_WINDOW_MIN * 60 and plan.runs_at(q, hhmm, due):
            return True
    return False


def _round_is_manual(eng, new_entries: list[dict]) -> bool:
    """Whether this round was triggered by hand rather than by the schedule.

    来龙去脉见 docs/CODE-HISTORY.md「shutdown.py:_round_is_manual」。
    """
    times = _schedule_times(eng)
    if not times or not new_entries:
        return False
    try:
        first = min(_entry_time(e) for e in new_entries)
    except (KeyError, TypeError, ValueError) as exc:
        log.debug("判断本轮是否手动触发时账本时间戳解析失败（%s: %s）", type(exc).__name__, exc)
        log.warning("判断本轮是否手动触发时账本时间解析失败，保守按手动触发留机", exc_info=True)
        return True
    return not _near_due(first, times)


# How far apart two consecutive records may be and still belong to one round:
# a full queue is MAA then MaaEnd then OK-WW back to back, a hand-started run
# comes hours after the morning one.
ROUND_GAP_H = 2
# AUTO-MAS retries a failed script inside the same queue run, but only after
# its own timeout has expired on the failed attempt, which can be hours later.
# Such a retry belongs to the round of the attempt it repeats; the bound only
# keeps a hand-run repeat the next afternoon from being chained back.
RETRY_LINK_H = 4
TIMEOUT_LIMIT_MIN = {"OK-WW": 120, "MaaEnd": 40, "MAA": 45}
TIMEOUT_SLACK_MIN = 10
# A single script the relay itself dispatched (commands.run_script: the make-up,
# the re-run after a client update) notes 「脚本 <name>」 in relay-dispatches.json.
# Its first record's start is the script's first log line, which comes after the
# game or emulator is up: allowed this long after the note (and makeup.SLACK
# before it, two clocks on one machine).
RELAY_RUN_START_MIN = 15
RELAY_RUN_EARLY = timedelta(minutes=2)
# The power-off is `shutdown /s /t 60` (Engine._power_off); Windows stops the relay
# within a minute or two after the countdown. A relay still deciding this long after
# issuing it is on a machine that did not go down.
ISSUED_STUCK_MIN = 10

# 1074: "The process <param1> has initiated the power off of computer ... on behalf of
# user <param7>"; 1075: that power-off was aborted (User32, the System log).
_EVT_NS = "{http://schemas.microsoft.com/win/2004/08/events/event}"


def shutdown_event_xml(window_s: int, ids: "tuple[int, ...]" = (1074, 1075)) -> "list[str] | None":
    """The System log's events `ids` (1074 / 1075 unless asked) of the last `window_s`
    seconds, newest first, as event XML (Windows Event Log API, EvtQuery + EvtRender);
    None when it cannot be read."""
    try:
        import win32evtlog  # noqa: PLC0415
        which = " or ".join(f"EventID={int(i)}" for i in ids)
        q = win32evtlog.EvtQuery(
            "System", win32evtlog.EvtQueryChannelPath | win32evtlog.EvtQueryReverseDirection,
            f"*[System[({which}) and TimeCreated[timediff(@SystemTime) <= {int(window_s * 1000)}]]]")
        out = []
        while True:
            got = win32evtlog.EvtNext(q, 10)
            if not got:
                break
            out += [win32evtlog.EvtRender(e, win32evtlog.EvtRenderEventXml) for e in got]
    except Exception as exc:  # noqa: BLE001 - unknown, not "no event"; the caller says so
        log.debug("读取 Windows 系统事件日志（%s）失败：%s: %s", ids, type(exc).__name__, exc)
        log.warning("读取系统关机事件日志失败", exc_info=True)
        tape.syslog(ids, window_s, None, error=exc)
        return None
    tape.syslog(ids, window_s, out)
    return out


def _stamp(ev) -> "datetime | None":
    from datetime import timezone  # noqa: PLC0415
    t = ev.find(f"{_EVT_NS}System/{_EVT_NS}TimeCreated")
    raw = (t.get("SystemTime") or "") if t is not None else ""
    try:
        return datetime.fromisoformat(raw.rstrip("Z").split(".")[0]).replace(tzinfo=timezone.utc)
    except ValueError as exc:
        log.debug("解析系统事件时间戳 %r 失败：%s", raw, exc)
        log.warning("解析系统事件时间失败，已忽略该条时间", exc_info=True)
        return None


def _events(xmls: "list[str]") -> list:
    import xml.etree.ElementTree as ET  # noqa: PLC0415
    out = []
    for x in xmls:
        try:
            ev = ET.fromstring(x)
        except ET.ParseError as exc:
            log.debug("解析系统事件 XML 失败：%s", exc)
            log.warning("解析系统事件记录内容失败，跳过该条", exc_info=True)
            continue
        eid = (ev.findtext(f"{_EVT_NS}System/{_EVT_NS}EventID") or "").strip()
        data = {d.get("Name") or str(k): (d.text or "").strip()
                for k, d in enumerate(ev.iter(f"{_EVT_NS}Data"))}
        out.append((eid, _stamp(ev), data))
    return out


def cancel_event(xmls: "list[str]") -> "tuple[datetime | None, str] | None":
    """From System log XML, newest first: (UTC time, account) of a 1075 newer than every
    1074 - the power-off was aborted and nothing asked again - else None. Time None when
    its stamp does not parse; account "" when absent.

    A 1075 holds param1 = computer, param2 = account (read on the machine: `INS` /
    `INS\\Administrator`). A remote `shutdown /a` run as that account is logged the
    same way as a person at the machine."""
    for eid, when, data in _events(xmls):
        if eid == "1074":
            return None
        if eid == "1075":
            return when, data.get("param2") or data.get("1") or ""
    return None


def cancelled_at(xmls: "list[str]") -> "str | None":
    """cancel_event's time as relay-clock HH:MM:SS ("时刻读不出" on a bad stamp), else None."""
    got = cancel_event(xmls)
    if got is None:
        return None
    return got[0].astimezone(SERVER_TZ).strftime("%H:%M:%S") if got[0] else "时刻读不出"


def _round_of_newest(entries: list[dict]) -> list[dict]:
    """The records that make up the round the newest record belongs to.

    Walk back from the newest record: the previous one is part of the same
    round when this one starts within ROUND_GAP_H of its end, or when this one
    is a retry of it (same script and user, the previous one failed, within
    RETRY_LINK_H), or when the previous one timed out and this one starts
    before AUTO-MAS's limit for it could have run out.
    """
    ordered = sorted(entries, key=_entry_time)
    group = [ordered[-1]]
    for prev in reversed(ordered[:-1]):
        if _linked(prev, group[0]):
            group.insert(0, prev)
        else:
            break
    return group


def _linked(prev: dict, cur: dict) -> bool:
    """`cur` continues the round `prev` is part of (the rules of _round_of_newest)."""
    cur_start = _entry_time(cur)
    prev_end = _entry_time(prev, "finished") if prev.get("finished") else _entry_time(prev)
    gap = cur_start - prev_end
    same_script = (prev.get("script") == cur.get("script")
                   and prev.get("user") == cur.get("user"))
    retry = same_script and not prev.get("ok") and gap <= timedelta(hours=RETRY_LINK_H)
    # A timed-out record's "finished" can be its log's last line, not the
    # moment AUTO-MAS killed it, so the gap after it can look longer than
    # ROUND_GAP_H. What starts before AUTO-MAS's own limit for that script
    # could have run out (+ TIMEOUT_SLACK_MIN) is the same round; anything
    # later (a hand-started re-run) is not.
    timed_out = not prev.get("ok") and any(
        "超时" in str(w) for w in list(prev.get("failed_tasks") or [])
        + [str((prev.get("raw") or {}).get("general_result") or "")])
    moved_on = False
    if timed_out and (limit := TIMEOUT_LIMIT_MIN.get(str(prev.get("script")))):
        # OK-WW's and MAA's limits run from the start; MaaEnd's from its last
        # log line.
        anchor = prev_end if prev.get("script") == "MaaEnd" else _entry_time(prev)
        moved_on = cur_start <= anchor + timedelta(minutes=limit + TIMEOUT_SLACK_MIN)
    return gap <= timedelta(hours=ROUND_GAP_H) or retry or moved_on


OPEN_WINDOW_MAX_H = 3     # ledger_report.OPEN_TEST_WINDOW_MAX_H reads open windows the same way


def _test_spans(eng) -> list[tuple[datetime, datetime]]:
    """The test windows run-one.sh marked (report.test_windows) as (since, until);
    an open one ends OPEN_WINDOW_MAX_H after it opened. [] when none or no state dir."""
    from ark_relay.features import report  # noqa: PLC0415 - avoids an import cycle
    spans = []
    for w in report.test_windows(getattr(getattr(eng, "cfg", None), "state_dir", None)):
        try:
            since = datetime.fromisoformat(w["since"]).astimezone(SERVER_TZ)
            until = (datetime.fromisoformat(w["until"]).astimezone(SERVER_TZ) if w.get("until")
                     else since + timedelta(hours=OPEN_WINDOW_MAX_H))
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
        spans.append((since, until))
    return spans


def _off_shift(eng, entries: list[dict]) -> set[int]:
    """id() of every record in `entries` that is no part of a 早班/晚班.

Off-shift is a run a person started at AUTO-MAS (raw.hand_started, written by
    handle._book), or one inside a marked test window that is not a scheduled run.
    A window can never swallow a shift: an in-window record still belongs to a
    shift when it starts within MANUAL_WINDOW_MIN of a scheduled time, or continues
    (_linked) the shift record before it with no window opened in between -
    run-one.sh's busy gate dispatches a test only on an idle queue, so a window
    opened after the previous record ended marks the next start as the test's.
    """
    spans = _test_spans(eng)
    times = _schedule_times(eng) if spans else []
    try:
        ordered = sorted(entries, key=_entry_time)
    except (KeyError, ValueError, TypeError):
        return {id(e) for e in entries if (e.get("raw") or {}).get("hand_started")}
    off: set[int] = set()
    prev = None
    for e in ordered:
        if (e.get("raw") or {}).get("hand_started"):
            off.add(id(e))
            continue
        start = _entry_time(e)
        if any(since <= start <= until for since, until in spans):
            shift = _near_due(start, times)
            if not shift and prev is not None and _linked(prev, e):
                prev_end = _entry_time(prev, "finished") if prev.get("finished") else _entry_time(prev)
                shift = not any(prev_end <= since <= start for since, _ in spans)
            if not shift:
                off.add(id(e))
                continue
        prev = e
    return off


def _last_round_manual(eng, now: datetime, entries: list[dict]) -> bool:
    """True when the day's most recent round was triggered by hand.

    The newest record being hand-started or a test run (_off_shift) makes it manual;
    otherwise the round is built from the scheduled records only.
    来龙去脉见 docs/CODE-HISTORY.md「shutdown.py:_last_round_manual」。
    """
    if not entries:
        return False
    try:
        newest_entry = max(entries, key=_entry_time)
    except (KeyError, TypeError, ValueError) as exc:
        log.debug("判定最近一轮是否手动触发时账本时间戳损坏（%s: %s）", type(exc).__name__, exc)
        log.warning("判定最近一轮是否手动触发时账本时间损坏，保守按手动触发留机", exc_info=True)
        return True
    newest = _entry_time(newest_entry)
    off = _off_shift(eng, entries)
    if id(newest_entry) in off:
        return True
    # 中继在游戏客户端更新后自己派的追跑不是手动跑：它是这一班的收尾，跑完照常关机。
    since = getattr(eng, "_gu_rerun_at", None)
    if since is not None and newest >= since:
        return False
    try:
        group = _round_of_newest([e for e in entries if id(e) not in off])
    except (KeyError, TypeError, ValueError) as exc:
        log.debug("归并最近一轮账本记录时时间戳损坏（%s: %s）", type(exc).__name__, exc)
        log.warning("归并最近一轮账本记录时时间损坏，保守按手动触发留机", exc_info=True)
        return True
    if _relay_dispatched(eng, group):
        return False
    return eng._round_is_manual(group)


def _relay_dispatched(eng, group: list[dict]) -> bool:
    """The round opens with a script the relay dispatched itself (run_script's note).

    The make-up (makeup.py) waits for an idle queue and can start hours after
    it, beyond what _round_of_newest chains to the scheduled round; read by the
    schedule alone it would be a hand-started round. A queue started from the
    phone (「队列 …」) is not matched here. 中继自己派的补跑是这一班的收尾，不算手动；
    补跑干净结束、别的闸门也放行时照常关机。"""
    from ark_relay.features import trigger  # noqa: PLC0415
    try:
        first = min(group, key=lambda e: datetime.fromisoformat(e["started"]))
        start = datetime.fromisoformat(first["started"]).astimezone(SERVER_TZ)
    except (KeyError, ValueError, TypeError):
        return False
    want = f"脚本 {first.get('script')}"
    for d in trigger._read_dispatches(getattr(getattr(eng, "cfg", None), "state_dir", None)):
        if str(d.get("what") or "") != want:
            continue
        try:
            at = datetime.fromisoformat(str(d.get("at")))
        except ValueError:
            continue
        at = (at if at.tzinfo else at.replace(tzinfo=SERVER_TZ)).astimezone(SERVER_TZ)
        if at - RELAY_RUN_EARLY <= start <= at + timedelta(minutes=RELAY_RUN_START_MIN):
            return True
    return False


# ---------- power off, once everything has actually been delivered ----------

def _shutdown_key(eng, now: datetime) -> str:
    """Identifier for this one "time to power off" opportunity.

    It is the day and count of the ledger entries that belong to the latest 早班/晚班
    (not _off_shift): the count grows every time a scheduled queue's script records, so
    "the one after the evening shift" and "the one after the morning shift" are two
    different opportunities, while a hand-started or test run in between leaves the
    key - and a skip recorded on it - as it was. When today has no shift records yet
    (e.g. at the 00:00 midnight wake after yesterday's evening shift), the key stays on
    yesterday's shift count so a skipped evening shift does not power off at midnight.
    """
    day = now.strftime("%Y-%m-%d")
    yday = (now - timedelta(days=1)).strftime("%Y-%m-%d")
    today = eng.state.read_ledger(day)
    yesterday = eng.state.read_ledger(yday)
    off = _off_shift(eng, today + yesterday)
    today_n = sum(1 for e in today if id(e) not in off)
    if today_n or not yesterday:
        return f"{day}:{today_n}"
    yday_n = sum(1 for e in yesterday if id(e) not in off)
    return f"{yday}:{yday_n}" if yday_n else f"{day}:0"


@dataclass(frozen=True)
class Verdict:
    """Power off or not, why, and which gate. `code` drives the caller's side effects
    and de-duplication; `reason` is what a human reads.
    """

    go: bool
    code: str
    reason: str
    say: str = ""      # the one line pushed to the group (「cancelled」 / 「not-down」 only)


def _cancel_verdict(at: datetime, when) -> Verdict:
    """An aborted power-off (a 1075 after the command): 「cancelled」, whoever aborted it.

    The relay does not look at console input and does not name who aborted it."""
    clock = when.astimezone(SERVER_TZ).strftime("%H:%M:%S") if when else "时刻读不出"
    say = f"关机被取消（{when.astimezone(SERVER_TZ):%H:%M}）" if when else f"关机被取消（关机命令 {at:%H:%M} 发出后）"
    return Verdict(False, "cancelled", f"关机命令 {at:%H:%M} 发出后，{clock} 被取消了（系统事件 1075），中继不会再自己关机", say)


def _boot_imminent(eng, now: datetime) -> str:
    """Return a wait reason when `now` is inside [boot-2m, due) for an imminent scheduled shift."""
    cur = now.astimezone(SERVER_TZ)
    cands: list[datetime] = []
    for day in (-1, 0, 1):
        for hhmm in modes.BOOT_TIMES:
            try:
                hh, mm = (int(x) for x in hhmm.split(":"))
            except ValueError:
                continue
            cands.append((cur + timedelta(days=day)).replace(
                hour=hh, minute=mm, second=0, microsecond=0))
    if not cands:
        return ""
    for q in plan.recent_due_queues(eng.cfg.automas_dir, cur + timedelta(minutes=62), window_minutes=62):
        due = q["due"].astimezone(SERVER_TZ)
        if due <= cur:
            continue
        for boot in cands:
            if boot - timedelta(minutes=2) <= cur < due and boot <= due <= boot + timedelta(minutes=60):
                return f"距下次定时开机（{boot:%H:%M}）与排期（{due:%H:%M}）太近，先不关机"
    return ""


def _safe_debug_until(state_dir) -> str:
    """安全读取调试模式截止时刻文案，供硬锁留机提示展示（读库异常时返回未知，不掩盖留机结论）。"""
    try:
        return modes.debug_until(state_dir) or "未知"
    except Exception:  # noqa: BLE001 - 状态库异常时已由 debug_active 保守拦下
        return "状态记录暂时读不出"


class ShutdownFSM(StateMachine):
    """单一显式关机有限状态机（基于 python-statemachine）。

    严格锁定 BLOCKER-05 真实优先级链与 D-1010 关机红线：
    - 仅决定是否软关机，严禁睡眠、严禁检测前台键鼠活跃度；
    - 系统事件 1075 人工取消关机后仅进群报 1 句且本班永不再关；
    - 顶层入口：1. off -> 2. _shutdown_issued（issued / cancelled / not-down）-> 3. hardlock_branch -> 4. normal_branch；
    - 硬锁支路：boot_unknown -> 手动冷启 -> uptime -> running -> GO_CUT（08:25-08:40 压过 debug 与 alarm_hold）-> debug -> alarm_hold -> go；
    - 正常支路：严格按 1..16 顺序评估全部门禁，全部通过才转入 go。
    """

    # ---- 状态定义 ----
    start = State(initial=True)
    hardlock_branch = State()
    normal_branch = State()

    off = State(final=True)
    issued = State(final=True)
    cancelled = State(final=True)
    not_down = State(final=True)
    hardlock_hold = State(final=True)
    go_cut = State(final=True)
    hold = State(final=True)
    go = State(final=True)

    # ---- 1. 顶层分流（严格优先级：off -> _shutdown_issued -> hardlock -> normal） ----
    route = (
        start.to(off, cond="g_off", on="a_off")
        | start.to(cancelled, cond="g_issued_cancelled", on="a_issued_cancelled")
        | start.to(not_down, cond="g_issued_not_down", on="a_issued_not_down")
        | start.to(issued, cond="g_issued_waiting", on="a_issued_waiting")
        | start.to(hardlock_branch, cond="g_hardlock_active")
        | start.to(normal_branch)
    )

    # ---- 2. 硬锁支路（GO_CUT 08:25-08:40 必须排在 debug_active 与 alarm_hold_info 之前！） ----
    eval_hardlock = (
        hardlock_branch.to(hardlock_hold, cond="hl_boot_unknown", on="a_hl_boot_unknown")
        | hardlock_branch.to(hardlock_hold, cond="hl_manual_boot", on="a_hl_manual_boot")
        | hardlock_branch.to(hold, cond="g_uptime_short", on="a_uptime")
        | hardlock_branch.to(hold, cond="g_scripts_running", on="a_running")
        | hardlock_branch.to(go_cut, cond="hl_before_power_cut", on="a_hl_go_cut")
        | hardlock_branch.to(hardlock_hold, cond="hl_debug_active", on="a_hl_debug")
        | hardlock_branch.to(hardlock_hold, cond="hl_alarm_hold", on="a_hl_alarm_hold")
        | hardlock_branch.to(go, on="a_hl_go")
    )

    # ---- 3. 正常支路（严格锁定 BLOCKER-05 的 1..16 门禁先后顺序，绝不可排反） ----
    eval_normal = (
        normal_branch.to(hold, cond="n01_not_shift", on="a_n01_not_shift")
        | normal_branch.to(hold, cond="n02_boot_imminent", on="a_n02_boot_imminent")
        | normal_branch.to(hold, cond="g_uptime_short", on="a_uptime")
        | normal_branch.to(hold, cond="n04_makeup_in_flight", on="a_n04_makeup_in_flight")
        | normal_branch.to(hold, cond="g_scripts_running", on="a_running")
        | normal_branch.to(hold, cond="n06_echofarm_current", on="a_n06_echofarm_current")
        | normal_branch.to(hold, cond="n07_pending_or_skips", on="a_n07_pending_or_skips")
        | normal_branch.to(hold, cond="n08_updating", on="a_n08_updating")
        | normal_branch.to(hold, cond="n09_makeup_waiting", on="a_n09_makeup_waiting")
        | normal_branch.to(hold, cond="n10_activity_holding", on="a_n10_activity_holding")
        | normal_branch.to(hold, cond="n11_shift_unfixed", on="a_n11_shift_unfixed")
        | normal_branch.to(hold, cond="n12_report_pending", on="a_n12_report_pending")
        | normal_branch.to(hold, cond="n13_debug_active", on="a_n13_debug_active")
        | normal_branch.to(hold, cond="n14_human_skipped", on="a_n14_human_skipped")
        | normal_branch.to(hold, cond="n15_alarm_hold", on="a_n15_alarm_hold")
        | normal_branch.to(hold, cond="n16_alarm_skipped", on="a_n16_alarm_skipped")
        | normal_branch.to(go, on="a_normal_go")
    )

    def __init__(self, eng, now: datetime, *, force_hardlock: bool = False) -> None:
        self.eng = eng
        self.now = now
        self._force_hardlock = bool(force_hardlock)
        self.verdict: Verdict | None = None
        # 本次单轮判定内的惰性缓存，保证昂贵探针（事件日志/账本/开机时刻）只读一次且纯判定零写盘
        self._stuck_probed = False
        self._stuck_verdict: Verdict | None = None
        self._hl_booted_loaded = False
        self._hl_booted: datetime | None = None
        self._hl_hold: dict | None = None
        self._normal_ctx_loaded = False
        self._entries: list[dict] = []
        self._booted: datetime | None = None
        self._shift: list[dict] = []
        self._not_shift_res: tuple[str, str] | None = None
        self._imminent_why = ""
        self._makeup_going: list[str] = []
        self._farm_rec: dict | None = None
        self._makeup_waiting: list[str] = []
        self._activity_why = ""
        self._essence_why = ""
        self._unfixed: list[str] = []
        self._skip_loaded = False
        self._skip_corrupt = False
        self._skip_key = ""
        self._raw_skip = ""
        self._alarm_hold: dict | None = None
        super().__init__()

    # ---- 顶层条件与动作 ----

    def g_off(self) -> bool:
        return not self.eng.cfg.shutdown_after_run

    def a_off(self) -> None:
        self.verdict = Verdict(False, "off", "关机功能没开")

    def _probe_issued_stuck(self) -> Verdict | None:
        """已发关机超过 ISSUED_STUCK_MIN（10 分钟）后查系统日志 1075 区分人工取消与关机失败。"""
        if not self.eng._shutdown_issued:
            return None
        if self._stuck_probed:
            return self._stuck_verdict
        self._stuck_probed = True
        at = getattr(self.eng, "_shutdown_issued_at", None)
        if at is None or self.now - at < timedelta(minutes=ISSUED_STUCK_MIN):
            self._stuck_verdict = None
            return None
        seen = getattr(self.eng, "_cancel_verdict", None)
        if seen and seen[0] == at:
            self._stuck_verdict = seen[1]
            return self._stuck_verdict
        xmls = shutdown_event_xml(int((self.now - at).total_seconds()) + 120, (1074, 1075, 566))
        got = cancel_event(xmls) if xmls is not None else None
        if got is not None:
            v = _cancel_verdict(at, got[0])
            self.eng._cancel_verdict = (at, v)
            self._stuck_verdict = v
            return v
        if xmls is None:
            self._stuck_verdict = Verdict(
                False, "not-down",
                f"关机命令 {at:%H:%M} 就发出去了，过了 {ISSUED_STUCK_MIN} 分钟机器还开着（系统事件日志读不出，无法区分是否被 1075 取消）",
                f"关机没成功（关机命令 {at:%H:%M} 发出，过了 {ISSUED_STUCK_MIN} 分钟机器还开着；系统日志读不出，请核查是否被取消）",
            )
            return self._stuck_verdict
        self._stuck_verdict = Verdict(False, "not-down",
                                      f"关机命令 {at:%H:%M} 就发出去了，过了 {ISSUED_STUCK_MIN} 分钟机器还开着，没有关下去",
                                      f"关机没成功（关机命令 {at:%H:%M} 发出，过了 {ISSUED_STUCK_MIN} 分钟机器还开着）")
        return self._stuck_verdict

    def g_issued_cancelled(self) -> bool:
        v = self._probe_issued_stuck()
        return v is not None and v.code == "cancelled"

    def a_issued_cancelled(self) -> None:
        self.verdict = self._probe_issued_stuck()

    def g_issued_not_down(self) -> bool:
        v = self._probe_issued_stuck()
        return v is not None and v.code == "not-down"

    def a_issued_not_down(self) -> None:
        self.verdict = self._probe_issued_stuck()

    def g_issued_waiting(self) -> bool:
        return bool(self.eng._shutdown_issued)

    def a_issued_waiting(self) -> None:
        self.verdict = Verdict(False, "issued", "关机命令已经发出去了，机器正在关")

    def g_hardlock_active(self) -> bool:
        if self._force_hardlock:
            return True
        from ark_relay.features import hardlock  # noqa: PLC0415
        return bool(hardlock.active(self.eng.state.dir))

    # ---- 共享基础条件 ----

    def g_uptime_short(self) -> bool:
        return (self.now - self.eng._started_at).total_seconds() < self.eng.cfg.shutdown_min_uptime

    def a_uptime(self) -> None:
        self.verdict = Verdict(False, "uptime", "开机不够久")

    def g_scripts_running(self) -> bool:
        return bool(self.eng._scripts_running())

    def a_running(self) -> None:
        self.verdict = Verdict(False, "running", "还有脚本或游戏在跑")

    # ---- 硬锁支路条件与动作 ----

    def _get_hl_booted(self) -> datetime | None:
        if not self._hl_booted_loaded:
            self._hl_booted = self.eng._boot_time(self.now)
            self._hl_booted_loaded = True
        return self._hl_booted

    def hl_boot_unknown(self) -> bool:
        return self._get_hl_booted() is None

    def a_hl_boot_unknown(self) -> None:
        self.verdict = Verdict(False, "hardlock-hold", "硬锁中；" + BOOT_UNKNOWN)

    def hl_manual_boot(self) -> bool:
        from ark_relay.features import hardlock  # noqa: PLC0415
        booted = self._get_hl_booted()
        return booted is not None and not hardlock.scheduled_boot(booted)

    def a_hl_manual_boot(self) -> None:
        booted = self._get_hl_booted()
        self.verdict = Verdict(False, "hardlock-hold",
                               f"硬锁中；这次是 {booted.astimezone(SERVER_TZ):%m-%d %H:%M} 手动开的机，不关")

    def hl_before_power_cut(self) -> bool:
        from ark_relay.features import hardlock  # noqa: PLC0415
        return bool(hardlock.before_power_cut(self.now))

    def a_hl_go_cut(self) -> None:
        from ark_relay.features import hardlock  # noqa: PLC0415
        self.verdict = Verdict(True, hardlock.GO_CUT,
                               f"硬锁中：离 {hardlock.POWER_CUT} 插座断电不到 {hardlock.CUT_LEAD_MIN} 分钟，"
                               "调试模式和故障留机锁都不再留机，按设计关机")

    def hl_debug_active(self) -> bool:
        return bool(modes.debug_active(self.eng.state.dir, self.now))

    def a_hl_debug(self) -> None:
        self.verdict = Verdict(False, "hardlock-hold",
                               f"硬锁中；调试模式开着（到 {_safe_debug_until(self.eng.state.dir)}），到点就按设计关机")

    def hl_alarm_hold(self) -> bool:
        self._hl_hold = modes.alarm_hold_info(self.eng.state.dir, self.now)
        return bool(self._hl_hold)

    def a_hl_alarm_hold(self) -> None:
        hold = self._hl_hold or {}
        self.verdict = Verdict(False, "hardlock-hold",
                               f"硬锁中；故障留机锁开着（留机至 {hold.get('until') or '?'}），到点就按设计关机")

    def a_hl_go(self) -> None:
        self.verdict = Verdict(True, "go", "硬锁中：定时开机这一轮不跑班，没东西在跑，按设计关机")

    # ---- 正常支路 1..16 条件与动作 ----

    def _ensure_normal_ctx(self) -> None:
        if not self._normal_ctx_loaded:
            self._entries = self.eng._recent_entries(self.now)
            self._booted = self.eng._boot_time(self.now)
            self._shift = _shift_queues(self.eng, self.now, self._booted) if self._booted is not None else []
            self._normal_ctx_loaded = True

    def n01_not_shift(self) -> bool:
        # 门禁 1：_not_shift 必须排在最前——不是排期班次刚跑完（含手动开机/手动触发/测试窗/未落账/已 forfeit）绝不关机
        self._ensure_normal_ctx()
        self._not_shift_res = _not_shift(self.eng, self.now, self._entries, self._booted, self._shift)
        return self._not_shift_res is not None

    def a_n01_not_shift(self) -> None:
        code, why = self._not_shift_res
        if code in ("shift-ahead", "shift-running"):
            self.verdict = Verdict(False, code, f"等排期的那趟跑完再判关机（{why}）")
        else:
            # 「shift-held」（_forfeited：本班关机被 1075 取消或没关下去）对下游一律按 not-shift 处理
            self.verdict = Verdict(False, "not-shift", f"不是早班/晚班跑完，不关机（{why}）")

    def n02_boot_imminent(self) -> bool:
        self._imminent_why = _boot_imminent(self.eng, self.now)
        return bool(self._imminent_why)

    def a_n02_boot_imminent(self) -> None:
        self.verdict = Verdict(False, "boot-imminent", self._imminent_why)

    def n04_makeup_in_flight(self) -> bool:
        from ark_relay.features import makeup  # noqa: PLC0415
        self._makeup_going = makeup.in_flight(self.eng.cfg.state_dir, self.now)
        return bool(self._makeup_going)

    def a_n04_makeup_in_flight(self) -> None:
        self.verdict = Verdict(False, "makeup", f"{'、'.join(self._makeup_going)} 正在补跑")

    def n06_echofarm_current(self) -> bool:
        from ark_relay.features import echofarm  # noqa: PLC0415
        try:
            self._farm_rec = echofarm.current(self.eng.cfg.state_dir)
        except StateCorruptError as exc:
            # 状态库损坏时保守拦截普通关机，对外文案走纯白话中文
            log.error("关机判定读取刷声骸状态失败（%s），保守不关机", exc)
            self._farm_rec = {"corrupt": True}
            return True
        return bool(self._farm_rec)

    def a_n06_echofarm_current(self) -> None:
        rec = self._farm_rec or {}
        if rec.get("corrupt"):
            self.verdict = Verdict(False, "farming", "状态记录暂时读不出，保守不关机")
            return
        self.verdict = Verdict(False, "farming",
                               f"正在刷{rec.get('name') or '声骸'}，刷到 {rec.get('until')} 才收工")

    def n07_pending_or_skips(self) -> bool:
        from ark_relay.features import makeup  # noqa: PLC0415
        held = [r for r in self.eng._pending.values() if not makeup.holding(self.eng, r, self.now)]
        return bool(held or getattr(self.eng, "_unsent_skips", None))

    def a_n07_pending_or_skips(self) -> None:
        self.verdict = Verdict(False, "pending", "还有告警没推出去")

    def n08_updating(self) -> bool:
        return bool(self.eng._deferred_update_busy())

    def a_n08_updating(self) -> None:
        self.verdict = Verdict(False, "updating", "游戏客户端正在更新或重跑")

    def n09_makeup_waiting(self) -> bool:
        from ark_relay.features import makeup  # noqa: PLC0415
        self._makeup_waiting = makeup.waiting(self.eng, self.now)
        return bool(self._makeup_waiting)

    def a_n09_makeup_waiting(self) -> None:
        self.verdict = Verdict(False, "makeup", f"{'、'.join(self._makeup_waiting)} 补跑还没完")

    def n10_activity_holding(self) -> bool:
        from ark_relay.features import activity, essence  # noqa: PLC0415
        self._activity_why = activity.holding(self.eng, self.now)
        self._essence_why = "" if self._activity_why else essence.holding(self.eng, self.now)
        return bool(self._activity_why or self._essence_why)

    def a_n10_activity_holding(self) -> None:
        if self._activity_why:
            self.verdict = Verdict(False, "makeup", self._activity_why)
        else:
            # 基质切刷垫子后的单跑补刷紧接在早/晚班之后立即运行，只暂缓关机，跑完照常 D-1010 关机。
            self.verdict = Verdict(False, "essence-filler", self._essence_why)

    def n11_shift_unfixed(self) -> bool:
        self._ensure_normal_ctx()
        self._unfixed = _shift_unfixed(self._shift, self._entries, _off_shift(self.eng, self._entries))
        return bool(self._unfixed)

    def a_n11_shift_unfixed(self) -> None:
        self.verdict = Verdict(False, "shift-failed", "这一班有游戏任务没跑完、还没修好：" + "；".join(self._unfixed))

    def n12_report_pending(self) -> bool:
        day = self.now.strftime("%Y-%m-%d")
        cutoff = self.eng._report_cutoff(self.now)
        if self.now < cutoff:
            return False
        try:
            sent = self.eng.state.report_sent(day)
        except StateCorruptError as exc:
            log.error("关机判定读取日报发送标记失败（%s），保守按未发日报处理不关机", exc)
            return True
        return bool(not sent and self.eng.state.read_ledger(day))

    def a_n12_report_pending(self) -> None:
        self.verdict = Verdict(False, "report", "到点该关机了，但日报还没发出去，继续等")

    def n13_debug_active(self) -> bool:
        return bool(modes.debug_active(self.eng.state.dir, self.now))

    def a_n13_debug_active(self) -> None:
        self.verdict = Verdict(False, "debug", "调试模式开着，这一次关机跳过")

    def _ensure_skip_info(self) -> None:
        if not self._skip_loaded:
            self._skip_key = self.eng._shutdown_key(self.now)
            try:
                self._raw_skip = modes.shutdown_skipped_raw(self.eng.state.dir)
            except StateCorruptError as exc:
                log.error("关机判定读取跳过关机标记失败（%s），保守不关机", exc)
                self._raw_skip = ""
                self._skip_corrupt = True
            self._skip_loaded = True

    def n14_human_skipped(self) -> bool:
        self._ensure_skip_info()
        return self._skip_corrupt or self._raw_skip == self._skip_key

    def a_n14_human_skipped(self) -> None:
        if self._skip_corrupt:
            self.verdict = Verdict(False, "skipped", "状态记录暂时读不出，保守不关机")
            return
        self.verdict = Verdict(False, "skipped", "这一次关机已经跳过了（手机上点了「下次跑完不关机」）")

    def n15_alarm_hold(self) -> bool:
        self._alarm_hold = modes.alarm_hold_info(self.eng.state.dir, self.now)
        return bool(self._alarm_hold)

    def a_n15_alarm_hold(self) -> None:
        hold = self._alarm_hold or {}
        why = str(hold.get("reason") or "有未修完的故障报警")
        until = str(hold.get("until") or "")
        tail = f"（留机至 {until}）" if until else ""
        self.verdict = Verdict(False, "alarm-hold", f"故障留机锁开着，先不关机：{why}{tail}")

    def n16_alarm_skipped(self) -> bool:
        self._ensure_skip_info()
        return self._raw_skip == self._skip_key + modes.ALARM_SKIP_TAG

    def a_n16_alarm_skipped(self) -> None:
        self.verdict = Verdict(False, "skipped",
                               "这一次关机已经跳过了（故障留机锁到期时临近下次开机，等下一趟再判）")

    def a_normal_go(self) -> None:
        self.verdict = Verdict(True, "go", "本轮已处理完毕")

    # ---- 统一运行入口 ----

    @classmethod
    def evaluate(cls, eng, now: datetime, *, force_hardlock: bool = False) -> Verdict:
        """执行完整关机有限状态机判定并返回最终 Verdict（纯判定，不写磁盘）。"""
        fsm = cls(eng, now, force_hardlock=force_hardlock)
        fsm.send("route")
        if fsm.hardlock_branch.is_active:
            fsm.send("eval_hardlock")
        elif fsm.normal_branch.is_active:
            fsm.send("eval_normal")
        assert fsm.verdict is not None
        return fsm.verdict


def _locked_verdict(eng, now: datetime) -> Verdict:
    """硬锁状态下的关机判定入口（统一委托给 ShutdownFSM 硬锁支路执行，不私改 FSM 内部状态）。"""
    return ShutdownFSM.evaluate(eng, now, force_hardlock=True)


def decide(eng, now: datetime) -> Verdict:
    """纯关机判定入口：由单一显式有限状态机 ShutdownFSM 按 BLOCKER-05 优先级链裁决，不写磁盘。"""
    return ShutdownFSM.evaluate(eng, now)


# The relay's own power-off, under way: nothing to say.
RELAY_POWER_OFF = "issued"


def _say_if_moment_passed(eng, now: datetime, v) -> None:
    """Push 「关机被取消」 once per power-off when the relay's command went out and the machine
    is still up: aborted (「cancelled」, a 1075) or never went down (「not-down」).

    Every other reason the machine stays on is a state with its own push path, so it
    goes to relay.log only (why each is not a fault: USER-SWITCHES.txt at
    shutdown.py:_say_if_moment_passed); the two that are the relay losing track
    (RELAY_LOST_TRACK) are a WARNING in ShutdownExecutionFSM._log_wait_change.
    """
    if not v.say:
        return        # ShutdownExecutionFSM._log_wait_change has logged the reason
    at = getattr(eng, "_shutdown_issued_at", None)
    # one fault, one push: one per power-off command
    if getattr(eng, "_cancel_noted", None) == at:
        return
    log.info("关机被取消，进群：%s（%s）", v.say, v.reason)
    try:
        errs = eng.notifier.send(texts.SHUTDOWN_CANCELLED, v.say, alert=True)
    except Exception:
        log.warning("「关机被取消」这条没推出去，下轮再试", exc_info=True)
        return
    if errs:
        log.error("「关机被取消」推送失败，下轮再试：%s", "；".join(map(str, errs)))
        return
    eng._cancel_noted = at


def _shift_overdue(eng, now: datetime):
    """(queue, due, missing scripts, limit, deadline, days, turn) for each shift queue of this boot
    that still lacks a record, and whose run check_overrun has not alarmed on. The limit is
    check_overrun's: runwatch.planned_minutes + OVERRUN_SLACK_MIN from the queue's time; the
    deadline waits, as check_overrun does, until the script whose turn it is has spent its
    own planned minutes (runwatch.turn_deadline; `turn` is its answer when it waited, else None)."""
    from ark_relay.features import handle, handle as missed  # noqa: PLC0415
    from ark_relay.features import runwatch  # noqa: PLC0415
    booted = eng._boot_time(now)
    if booted is None:
        return
    entries = eng._recent_entries(now)
    for q in _shift_queues(eng, now, booted):
        due = q["due"].astimezone(SERVER_TZ)
        day, hhmm = due.strftime("%Y-%m-%d"), due.strftime("%H:%M")
        # A script already in the group as missing from this run (missed's key, also settled by
        # runwatch.check_config_skips) is that fault's one push; only the others are overdue.
        # Per script, not per shift: a second script hanging in the same run is still said.
        if not (missing := [k for k in _missing_kinds(eng, q, entries)
                            if not missed._settled(eng, day, f"{day}/{q['name']}/{hhmm}/{k}")]):
            continue
        # one fault, one push: one shift run (queue + its due time) without a record past its end, re-checked every tick
        if (handle._already_alerted(eng, day, f"{OVERDUE_KEY}|{q['name']}|{hhmm}")
                or handle._already_alerted(eng, day, f"队列超时|{q['name']}|{hhmm}")):
            continue
        limit, days = runwatch.planned_minutes(eng, due.hour, due.minute, due)
        start = _overdue_from(eng, due, missing, limit)
        deadline, turn = runwatch.turn_deadline(eng, due, start, start + timedelta(minutes=limit + runwatch.OVERRUN_SLACK_MIN),
                                                list(q.get("kinds") or []), entries)
        yield q, due, missing, limit, deadline, days, turn


def _overdue_from(eng, due: datetime, missing: list[str], limit: int | None = None) -> datetime:
    """When the shift's clock starts for the scripts still missing: the queue's time, or - when the
    client update held all of them out of the queue and the relay re-ran them itself afterwards
    (engine._gu_reran) - the re-run's start. 2026-11-01: 明日方舟 updated, MAA was skipped in the
    09:00 早班 and re-run at 12:02; at 12:04 「⏰ 早班有脚本一直没出结果」 counted 142 + 30 minutes
    from 09:00. Timed from the re-run it still alarms if the re-run itself hangs.
    With `limit` (the shift's planned minutes) a script of the run that timed out and was
    retried by AUTO-MAS restarts the clock too (runwatch.retry_clock, 2026-11-05 ledger #138);
    the later of the two starts wins."""
    from ark_relay.features import runwatch  # noqa: PLC0415
    start = due
    since = getattr(eng, "_gu_rerun_at", None)
    if since is not None and since >= due and set(missing) <= set(getattr(eng, "_gu_reran", ())):
        start = since.astimezone(SERVER_TZ)
    if limit is not None and (retried := runwatch.retry_clock(eng, due, limit)) is not None:
        start = max(start, retried.astimezone(SERVER_TZ))
    return start


OVERDUE_KEY = "班次无结果"


def overdue_moments(eng, now: datetime) -> list[tuple[datetime, str]]:
    """Engine.next_deadline: wake when a shift still lacking a record becomes overdue. Nothing
    else may wake the loop then (no script running, AUTO-MAS not answering), and the backstop
    is an hour."""
    if eng._shutdown_issued:
        return []
    return [(deadline, f"核对「{q['name']}」{due:%H:%M} 那趟有没有跑完")
            for q, due, _, _, deadline, _, _ in _shift_overdue(eng, now) if deadline > now]


def _alarm_shift_overdue(eng, now: datetime) -> None:
    """A shift script still without a record past the shift's planned end: one group alarm
    per shift run (key: the queue and its due time; re-checked every tick).
    """
    from ark_relay.features import errwatch, handle  # noqa: PLC0415
    from ark_relay.features import runwatch  # noqa: PLC0415
    for q, due, missing, limit, deadline, days, turn in list(_shift_overdue(eng, now)):
        if now < deadline:
            continue
        title = texts.shift_no_result(q["name"])
        start = _overdue_from(eng, due, missing, limit)
        body = texts.shift_no_result_body(q["name"], due, now, "、".join(missing),
                                          limit, runwatch.OVERRUN_SLACK_MIN, days,
                                          restarted=start if start != due else None)
        if turn is not None:
            body += "\n" + texts.own_turn_note(turn[0], turn[1], now, turn[2], runwatch.OVERRUN_SLACK_MIN)
        if errs := eng.notifier.send(title, body, alert=True):
            log.error("班次没出结果的告警没推出去，下一轮再试：%s", q["name"])
            continue
        handle._mark_alerted(eng, due.strftime("%Y-%m-%d"), f"{OVERDUE_KEY}|{q['name']}|{due:%H:%M}")
        log.warning("⏰ %s %s 开跑，%s 还没有 %s 的记录（计划 %d 分钟 + %d），已告警",
                    q["name"], f"{due:%H:%M}", now.strftime("%H:%M"), "、".join(missing), limit,
                    runwatch.OVERRUN_SLACK_MIN, extra=errwatch.group_pushed(title, errs, eng.notifier))


def _handle_alarm_hold_side_effects(eng, now: datetime) -> bool:
    """故障留机期间的副作用（记 |alarm 跳过、尝试一次采集补跑、补发当前进度）；状态库损坏时安全降级不崩主循环。"""
    key = eng._shutdown_key(now)
    try:
        if modes.shutdown_skipped(eng.state.dir) != key:
            modes.mark_shutdown_skipped(eng.state.dir, key, by_alarm=True)
    except StateCorruptError as exc:
        log.error("故障留机阶段读写跳过关机标记失败（%s），继续保守留机", exc)
    if getattr(eng, "_alarm_retry_key", None) != key:
        eng._alarm_retry_key = key
        try:
            from ark_relay.features import collect_retry  # noqa: PLC0415
            if collect_retry.maybe_run(eng, now):
                log.info("补跑刚做完，这一轮关机判断从头再来")
                return True
        except Exception:
            log.exception("故障留机阶段采集补跑步骤异常，跳过本次补跑继续补发当前进度")
    day = now.strftime("%Y-%m-%d")
    try:
        need_interim = (eng.cfg.report_before_shutdown and not eng.state.report_sent(day)
                        and not eng.state.interim_sent(day) and eng.state.read_ledger(day))
    except StateCorruptError as exc:
        log.error("故障留机阶段读取日报状态失败（%s），本次暂不补发当前进度", exc)
        need_interim = False
    if need_interim:
        log.info("故障留机期间补发一份当前进度")
        if eng.send_daily_now(mark=False):
            try:
                eng.state.mark_interim_sent(day, len(eng.state.read_ledger(day)))
            except StateCorruptError as exc:
                log.error("故障留机补发当前进度后写入标记失败（%s）", exc)
    return False


def _issue_poweroff(eng, now: datetime, live_clock: bool, gen0: int, why: dict, *,
                    is_go_cut: bool = False) -> bool:
    """Issue eng._power_off() with Condition + try/finally anti-deadlock & instant mid-issue abort.

    `is_go_cut=True`（08:25–08:40 断电前软关机）免疫 gen 变更与故障留机锁打断，防止 08:40 硬断电。
    """
    with _SHUTDOWN_COND:
        if (not is_go_cut) and _ISSUE_STATE["gen"] != gen0:
            log.info("🚨 关机准备期间出现新故障留机：取消本次关机")
            return False
        _ISSUE_STATE.update(
            issuing=True, tid=threading.get_ident(), abort=False, mark_skipped=False,
            outcome=None, go_cut=bool(is_go_cut),
        )
        _ISSUED[0] = eng
    from ark_relay.features import errwatch  # noqa: PLC0415
    try:
        issue_t0 = datetime.now(tz=SERVER_TZ)
        issued_at = issue_t0 if live_clock else now
        _record_poweroff(eng, issued_at, why)
        ok = eng._power_off()
        issue_t1 = datetime.now(tz=SERVER_TZ)
        if not ok:
            with _SHUTDOWN_COND:
                _ISSUE_STATE.update(outcome=("none", ""), issuing=False, tid=None, go_cut=False)
                _ISSUED[0] = None
                _SHUTDOWN_COND.notify_all()
            _record_poweroff(eng, None)
            return False
        with _SHUTDOWN_COND:
            need_abort = _ISSUE_STATE["abort"] or ((not is_go_cut) and _ISSUE_STATE["gen"] != gen0)
            want_skip = _ISSUE_STATE["mark_skipped"]
            if not need_abort:
                eng._shutdown_issued = True
                eng._shutdown_issued_at = issued_at
                eng._shutdown_is_go_cut = bool(is_go_cut)
                eng._poweroff_window = (issue_t0, issue_t1)
                _ISSUE_STATE.update(issuing=False, tid=None, go_cut=False)
                errwatch.mark_stopping()
                _SHUTDOWN_COND.notify_all()
                issued_done = True
            else:
                issued_done = False
        if issued_done:
            log.info("关机原因：%s", why["why"])
            return True
        rc = eng._abort_power_off()
        if rc in (0, NO_SHUTDOWN_IN_PROGRESS):
            with _SHUTDOWN_COND:
                _record_self_abort((issue_t0, issue_t1))
                _ISSUE_STATE.update(
                    outcome=("aborted", "已取消正在倒计时的关机，这一次不关；下一趟早班/晚班跑完照常关机"),
                    issuing=False, tid=None, go_cut=False,
                )
                _ISSUED[0] = None
                errwatch.clear_stopping()
                _SHUTDOWN_COND.notify_all()
            _record_poweroff(eng, None)
            if want_skip:
                try:
                    modes.mark_shutdown_skipped(eng.state.dir, eng._shutdown_key(issued_at))
                except StateCorruptError as exc:
                    log.error("撤回关机倒计时后写入跳过标记失败（%s）", exc)
            log.info("🚨 关机发出瞬间命中取消或故障留机，已撤回关机倒计时")
            return False
        with _SHUTDOWN_COND:
            _ISSUE_STATE.update(
                outcome=("failed", f"取消关机失败（退出码 {rc}），机器还会关"),
                issuing=False, tid=None, go_cut=False,
            )
            eng._shutdown_issued = True
            eng._shutdown_issued_at = issued_at
            eng._shutdown_is_go_cut = bool(is_go_cut)
            eng._poweroff_window = (issue_t0, issue_t1)
            errwatch.mark_stopping()
            _SHUTDOWN_COND.notify_all()
        _ABORT_ERR_TLS.busy = True
        try:
            log.error("关机发出瞬间命中取消或故障留机，但取消关机倒计时失败（退出码 %s），机器还会关", rc)
        finally:
            _ABORT_ERR_TLS.busy = False
        return True
    finally:
        cleanup_needed = False
        with _SHUTDOWN_COND:
            if _ISSUE_STATE["issuing"]:
                _ISSUE_STATE.update(issuing=False, tid=None, outcome=("none", ""), go_cut=False)
                _ISSUED[0] = None
                _SHUTDOWN_COND.notify_all()
                cleanup_needed = True
        if cleanup_needed:
            _record_poweroff(eng, None)


# The locked power-off right before the 08:40 mains cut (hardlock.GO_CUT): nothing holds it then.
_CUT = "go-cut"


class ShutdownExecutionFSM(StateMachine):
    """端到端关机执行有限状态机（基于 python-statemachine）。

    以显式状态拓扑与纯守卫转换直接驱动整轮关机生命周期：
      standby -> deciding -> (cancelled_1075 | held | retrying)
      retrying -> (retry_deferred | cutting | pre_reporting)
      cutting -> (aborted | staging)
      pre_reporting -> (aborted | checking_guards) -> (aborted | staging)
      staging -> (aborted | done)
    其中 cutting（08:25–08:40 断电前软关机）在状态拓扑上直接绕过 checking_guards，
    结构上保证调试模式、故障留机锁与一次性跳过绝不会阻塞断电前软关机。
    """

    standby = State(initial=True)
    deciding = State()
    cancelled_1075 = State(final=True)
    held = State(final=True)
    retrying = State()
    retry_deferred = State(final=True)
    cutting = State()
    pre_reporting = State()
    checking_guards = State()
    staging = State()
    aborted = State(final=True)
    done = State(final=True)

    advance = (
        standby.to(deciding)
        | deciding.to(cancelled_1075, cond="is_aborted_poweroff")
        | deciding.to(held, cond="is_held")
        | deciding.to(retrying)
        | retrying.to(retry_deferred, cond="retry_ran")
        | retrying.to(cutting, cond="is_go_cut")
        | retrying.to(pre_reporting)
        | cutting.to(aborted, cond="hook_started_script", on="on_hook_script_abort")
        | cutting.to(staging)
        | pre_reporting.to(aborted, cond="is_blocked")
        | pre_reporting.to(checking_guards)
        | checking_guards.to(aborted, cond="is_blocked")
        | checking_guards.to(staging)
        | staging.to(aborted, cond="late_alarm_hold", on="on_late_alarm_abort")
        | staging.to(done)
    )

    def __init__(self, eng, now: datetime | None = None) -> None:
        self.eng = eng
        self.live_clock = now is None
        self.now = (datetime.now(tz=SERVER_TZ) if self.live_clock else now).astimezone(SERVER_TZ)
        self.verdict: Verdict | None = None
        self._retry_ran = False
        self._hook_ran = False
        self._blocked = False
        self._gen0 = 0
        self._why: dict = {}
        self.powered_off = False
        super().__init__()

    # ---- 纯布尔守卫 ----

    def is_aborted_poweroff(self) -> bool:
        return self.verdict is not None and self.verdict.code in ("cancelled", "not-down")

    def is_held(self) -> bool:
        return self.verdict is not None and not self.verdict.go

    def retry_ran(self) -> bool:
        return self._retry_ran

    def is_go_cut(self) -> bool:
        return self.verdict is not None and self.verdict.code == _CUT

    def is_blocked(self) -> bool:
        return self._blocked

    def hook_started_script(self) -> bool:
        return self._hook_ran and bool(self.eng._scripts_running())

    def late_alarm_hold(self) -> bool:
        return (not self.is_go_cut()) and bool(modes.alarm_hold_info(self.eng.state.dir, self.now))

    # ---- 共享执行原语 ----

    def _log_wait_change(self, v: Verdict) -> None:
        if v.reason == self.eng._last_wait_note:
            return
        self.eng._last_wait_note = v.reason
        emit = log.warning if any(r in v.reason for r in RELAY_LOST_TRACK) else log.info
        emit("不关机：%s", v.reason)

    def _persist_skip(self, kind: str) -> tuple[str, bool]:
        """按 kind（'debug' | 'alarm' | 'human'）持久化跳过关机标记，返回 (key, 是否新写入)。"""
        key = self.eng._shutdown_key(self.now)
        sd = self.eng.state.dir
        try:
            if kind == "debug":
                if modes.shutdown_skipped_raw(sd) in (key, key + modes.DEBUG_SKIP_TAG):
                    return key, False
                modes.mark_shutdown_skipped(sd, key, by_debug=True)
            elif kind == "alarm":
                if modes.shutdown_skipped(sd) == key:
                    return key, False
                modes.mark_shutdown_skipped(sd, key, by_alarm=True)
            else:
                modes.mark_shutdown_skipped(sd, key)
            return key, True
        except StateCorruptError as exc:
            log.error("留机期间读写跳过关机标记失败（%s），继续保守不关机", exc)
            return key, False

    def _pre_report(self, *, fail_open: bool) -> bool:
        """关机前补发当前进度：cutting 态 fail_open=True 全异常打堆栈放行，常规态坏库 fail-closed。"""
        if not self.eng.cfg.report_before_shutdown:
            return True
        day = self.now.strftime("%Y-%m-%d")
        step = "读取日报状态"
        try:
            need = (not self.eng.state.report_sent(day)
                    and not self.eng.state.interim_sent(day)
                    and bool(self.eng.state.read_ledger(day)))
            if not need:
                return True
            log.info("关机前补发一份当前进度")
            step = "补发当前进度"
            if self.eng.send_daily_now(mark=False):
                step = "补发当前进度后写入标记"
                self.eng.state.mark_interim_sent(day, len(self.eng.state.read_ledger(day)))
        except StateCorruptError as exc:
            if fail_open:
                log.exception("断电前软关机%s失败，继续软关机", step)
                return True
            post_mark = step == "补发当前进度后写入标记"
            log.error("关机前%s失败（%s）%s", step, exc, "" if post_mark else "，保守取消本次普通关机")
            return post_mark
        except Exception:
            if not fail_open:
                raise
            log.exception("断电前软关机%s失败，继续软关机", step)
            return True
        return True

    def _invoke_hook(self, *, fail_open: bool = False) -> bool:
        if self.eng._before_shutdown is None:
            return False
        self._hook_ran = True
        try:
            self.eng._before_shutdown()
        except Exception:
            if fail_open:
                log.warning("断电前软关机的待办检查失败，继续按设计软关机", exc_info=True)
            else:
                log.warning("关机前的待办检查失败，保守暂缓本次普通关机（防止漏接「下次跑完不关机」）", exc_info=True)
                self._blocked = True
        return True

    def _capture_gen(self) -> None:
        with _SHUTDOWN_COND:
            self._gen0 = _ISSUE_STATE["gen"]

    # ---- 状态与转换回调 ----

    def on_hook_script_abort(self) -> None:
        log.info("关机前刚派了脚本：先不关机，等它跑完再判")

    def on_late_alarm_abort(self) -> None:
        log.info("🚨 关机前发现故障留机锁：取消本次关机")

    def on_enter_deciding(self) -> None:
        try:
            if expired_until := modes.expire_debug_if_due(self.eng.state.dir, self.now):
                log.info("🔧 调试模式（至 %s）已到期，释放被吞的关机机会并重新判关机", expired_until)
        except StateCorruptError as exc:
            log.error("关机前检查调试模式到期失败（%s），保守按未到期处理", exc)
        self.verdict = decide(self.eng, self.now)

    def on_enter_cancelled_1075(self) -> None:
        assert self.verdict is not None
        self._log_wait_change(self.verdict)
        _say_if_moment_passed(self.eng, self.now, self.verdict)
        _give_up_poweroff(self.eng, self.now, self.verdict)

    def on_enter_held(self) -> None:
        assert self.verdict is not None
        v = self.verdict
        if v.code == "debug":
            key, wrote = self._persist_skip("debug")
            if wrote:
                log.info("🔧 调试模式：这一次关机暂缓（%s）；到期或关闭后会释放机会重新判关机", key)
        elif v.code == "alarm-hold" and _handle_alarm_hold_side_effects(self.eng, self.now):
            return
        if v.code in ("shift-running", "off"):
            _alarm_shift_overdue(self.eng, self.now)
        self._log_wait_change(v)

    def on_enter_retrying(self) -> None:
        self.eng._last_wait_note = ""
        try:
            from ark_relay.features import collect_retry  # noqa: PLC0415
            self._retry_ran = bool(collect_retry.maybe_run(self.eng, self.now))
        except Exception:
            log.exception("关机前采集补跑步骤异常，跳过本次补跑继续关机流程")
            self._retry_ran = False

    def on_enter_retry_deferred(self) -> None:
        log.info("补跑刚做完，这一轮关机判断从头再来")

    def on_enter_cutting(self) -> None:
        self._pre_report(fail_open=True)
        self._invoke_hook(fail_open=True)
        self._capture_gen()

    def on_enter_pre_reporting(self) -> None:
        self._blocked = not self._pre_report(fail_open=False)

    def on_enter_checking_guards(self) -> None:
        sd = self.eng.state.dir
        if self._invoke_hook(fail_open=False):
            if self._blocked:
                return
            if modes.debug_active(sd, self.now):
                key, _ = self._persist_skip("debug")
                log.info("🔧 关机前刚收到调试模式：这一次关机跳过（%s）", key)
                self._blocked = True
                return
            if modes.alarm_hold_info(sd, self.now):
                key, _ = self._persist_skip("alarm")
                log.info("🚨 关机前刚挂上故障留机锁：先不关机（%s）", key)
                self._blocked = True
                return
            if self.eng._scripts_running():
                log.info("关机前刚派了脚本：先不关机，等它跑完再判")
                self._blocked = True
                return
        self._capture_gen()
        if modes.alarm_hold_info(sd, self.now):
            log.info("🚨 故障留机锁刚挂上：先不关机")
            self._blocked = True
            return
        try:
            took_skip = modes.take_skip(sd)
        except StateCorruptError as exc:
            log.error("关机前读取「下次跑完不关机」标记失败（%s），保守取消本次普通关机", exc)
            self._blocked = True
            return
        if took_skip:
            key, _ = self._persist_skip("human")
            log.info("⏸ 「下次跑完不关机」用掉了：这一次关机跳过（%s），"
                     "机器开着，等下一趟早班/晚班跑完照常关机", key)
            self._blocked = True

    def on_enter_staging(self) -> None:
        try:
            from ark_relay.features import evidence as error_evidence  # noqa: PLC0415
            up = error_evidence.upload_daily_logs(self.eng.cfg, force=True)
        except Exception as exc:  # noqa: BLE001 - 证据上传问题（含模块导入失败）绝不拖延关机
            up = {"errors": [f"upload raised {type(exc).__name__}: {exc}"]}
        for err in (up or {}).get("errors") or []:
            log.warning("关机前证据上传失败：%s", err)
        try:
            if sd := getattr(self.eng.cfg, "state_dir", None):
                from pathlib import Path  # noqa: PLC0415
                from ark_relay.core.statestore import prune_evidence_dir  # noqa: PLC0415
                prune_evidence_dir(Path(sd) / "evidence")
        except Exception:
            log.warning("关机前轮转清理证据目录失败，继续关机", exc_info=True)
        try:
            self._why = _poweroff_why(self.eng, self.now)
        except Exception:
            log.warning("关机原因没整理出来", exc_info=True)
            self._why = {"why": f"中继 {self.now:%H:%M} 判定本轮已处理完毕，发出关机"}

    def on_enter_done(self) -> None:
        self.powered_off = _issue_poweroff(
            self.eng, self.now, self.live_clock, self._gen0, self._why,
            is_go_cut=self.is_go_cut(),
        )

    @classmethod
    def run_tick(cls, eng, now: datetime | None = None) -> ShutdownExecutionFSM:
        """创建并推进端到端关机执行状态机直至终态。"""
        fsm = cls(eng, now)
        while not any(s.final for s in fsm.configuration):
            fsm.send("advance")
        return fsm


def execute_tick(eng, now: datetime | None = None) -> bool:
    """以端到端有限状态机 ShutdownExecutionFSM 执行一轮完整关机判定与副作用。"""
    return ShutdownExecutionFSM.run_tick(eng, now).powered_off


def _give_up_poweroff(eng, now: datetime, v: "Verdict") -> None:
    """The power-off was aborted or never took: this shift has lost its power-off.
    这是唯一写 marks.shutdown_forfeit 的地方（_note_forfeit）：本班不再重关，下一班照常。
    Clear the "issued" state so engine.next_deadline, the alarms and the next
    shift's power-off work again (before 11-08 they stayed dead until a restart)."""
    try:
        _note_forfeit(eng, now, v.reason)
    except Exception:  # the reset below matters more than the mark
        log.warning("「这一班不再关机」没记下来", exc_info=True)
    from ark_relay.features import errwatch  # noqa: PLC0415
    with _SHUTDOWN_COND:
        eng._shutdown_issued = False
        eng._shutdown_issued_at = None
        eng._shutdown_is_go_cut = False
        eng._poweroff_window = None
        eng._cancel_verdict = None
        _ISSUED[0] = None
        errwatch.clear_stopping()
    _record_poweroff(eng, None)
    log.info("关机没成：这一班不再关机，定时报警和下一班关机恢复正常")


def _record_poweroff(eng, at: datetime | None, why: "dict | None" = None) -> None:
    """Keep the moment the relay issued its own power-off in state.json (None: the
    countdown was cancelled), and why (`relay_poweroff_why`, _poweroff_why: which
    shift, when it finished) for the last heartbeat (poweroff_note).
    eng._shutdown_issued_at lives in this process only;
    `app_main.py stop-push` runs in the watchdog's process at the same power-off and
    reads this (relay_poweroff_recorded). Never raises: the power-off goes on."""
    try:
        if at is None:
            eng.state.store.pop("marks", "relay_poweroff")
            eng.state.store.pop("marks", "relay_poweroff_why")
        else:
            eng.state.store.set("marks", "relay_poweroff", at.isoformat())
            eng.state.store.set("marks", "relay_poweroff_why", dict(why or {}, at=at.isoformat()))
    except Exception:  # the relay's own probe (boot_stages._relay_poweroff_live) still answers
        log.warning("没能把中继自己发出的关机记进 state.json，看门服务代发时认不出是中继关的机", exc_info=True)


def poweroff_note(state_dir, now: datetime | None = None) -> dict:
    """Who stopped the machine, for the last COS heartbeat (heartbeat.Heartbeat.bye):
    {"by": "relay" | "windows" | "service", "why", "at" (unix seconds)}.

    "relay": the relay issued its own power-off less than ISSUED_STUCK_MIN ago
    (relay_poweroff_recorded), with the reason _record_poweroff kept. "windows":
    Windows is shutting down (SvcShutdown ran, or the session says so) without that
    command - a person, Windows Update or anything else. "service": the relay service
    stopped and the machine is not going down (a deploy, `sc stop`). Never raises."""
    from ark_relay.features import errwatch  # noqa: PLC0415
    now = (now or datetime.now(tz=SERVER_TZ)).astimezone(SERVER_TZ)
    try:
        if relay_poweroff_recorded(state_dir, now):
            from ark_relay.core.statestore import StateStore  # noqa: PLC0415
            store = StateStore(state_dir)
            issued = datetime.fromisoformat(str(store.get("marks", "relay_poweroff")))
            got = store.get("marks", "relay_poweroff_why")
            why = (str(got.get("why") or "") if isinstance(got, dict)
                   and got.get("at") == issued.isoformat() else "")
            return {"by": "relay", "why": why or "中继发出了关机命令（原因没记下）",
                    "at": int(issued.timestamp())}
    except Exception:  # fall through to what Windows says
        log.warning("中继自己的关机记录读不出，改按系统关机状态判断", exc_info=True)
    if errwatch.os_shutdown() or errwatch.system_shutting_down():
        return {"by": "windows", "why": "Windows 在关机，不是中继发的关机命令（有人关机或系统自己关）",
                "at": int(now.timestamp())}
    return {"by": "service", "why": "中继服务停了，机器没有关", "at": int(now.timestamp())}


def relay_poweroff_recorded(state_dir, now: datetime | None = None) -> bool:
    """检查中继是否在最近 ISSUED_STUCK_MIN 分钟内记录了自己发出的关机命令。

    读库失败时显式打 ERROR 日志并 fail-closed 返回 False（绝不误判为中继主动关机而压掉报错）。
    """
    try:
        from ark_relay.core.statestore import StateStore  # noqa: PLC0415
        at = StateStore(state_dir).get("marks", "relay_poweroff")
        if not at:
            return False
        at = datetime.fromisoformat(str(at))
    except Exception as exc:
        # 读失败必须显式报错并 fail-closed 返 False，绝不误压报警
        log.error("读取中继关机记录 relay_poweroff 失败（%s: %s），保守按非中继主动关机处理",
                  type(exc).__name__, exc, exc_info=True)
        return False
    now = (now or datetime.now(tz=SERVER_TZ)).astimezone(SERVER_TZ)
    return timedelta(0) <= now - at < timedelta(minutes=ISSUED_STUCK_MIN)


# ---------- 「下次跑完不关机」 pressed while the 60-second countdown is already running ----------
# The engine whose _power_off was accepted, so a phone order (commands.apply_command,
# which has no engine) can cancel a countdown that is already running.
_ISSUED: list = [None]
NO_SHUTDOWN_IN_PROGRESS = 1116     # shutdown /a: ERROR_NO_SHUTDOWN_IN_PROGRESS

_SHUTDOWN_COND = threading.Condition(threading.Lock())
_ISSUE_STATE: dict = {
    "gen": 0,
    "issuing": False,
    "tid": None,
    "abort": False,
    "mark_skipped": False,
    "outcome": None,
    "go_cut": False,
}
_RECENT_SELF_ABORTS: list[tuple[datetime, datetime, float]] = []
_ABORT_ERR_TLS = threading.local()
_GUARD_QUEUE: list = [None]


def register_guard_queue(q) -> None:
    with _SHUTDOWN_COND:
        _GUARD_QUEUE[0] = q


def in_abort_error() -> bool:
    return bool(getattr(_ABORT_ERR_TLS, "busy", False))


def _record_self_abort(win: tuple[datetime, datetime] | None) -> None:
    now_m = time.monotonic()
    _RECENT_SELF_ABORTS[:] = [x for x in _RECENT_SELF_ABORTS if x[2] > now_m]
    if win is not None:
        _RECENT_SELF_ABORTS.append((win[0] - timedelta(seconds=2), win[1] + timedelta(seconds=2), now_m + 30.0))


def poweroff_in_progress(event_at: datetime | None = None) -> bool:
    """True when the relay is issuing/holding a power-off, or just self-aborted one covering `event_at`."""
    now_m = time.monotonic()
    with _SHUTDOWN_COND:
        _RECENT_SELF_ABORTS[:] = [x for x in _RECENT_SELF_ABORTS if x[2] > now_m]
        if _ISSUE_STATE["issuing"]:
            return True
        eng = _ISSUED[0]
        if eng is not None and getattr(eng, "_shutdown_issued", False):
            return True
        if _RECENT_SELF_ABORTS:
            if event_at is None:
                return True
            ev = event_at.astimezone(SERVER_TZ)
            for lo, hi, _ in _RECENT_SELF_ABORTS:
                if lo <= ev <= hi:
                    return True
    return False


def on_alarm_hold() -> None:
    """Bump alarm generation and cancel any relay or pending external shutdown countdown.

    08:25–08:40 断电前软关机（GO_CUT）免疫故障留机锁打断，避免 08:40 插座硬断电。
    """
    with _SHUTDOWN_COND:
        _ISSUE_STATE["gen"] += 1
        if _ISSUE_STATE["issuing"]:
            if _ISSUE_STATE.get("go_cut"):
                log.info("断电前软关机（GO_CUT）进行中，忽略故障留机锁打断")
                return
            _ISSUE_STATE["abort"] = True
            return
        eng = _ISSUED[0]
        issued = eng is not None and getattr(eng, "_shutdown_issued", False)
        issued_go_cut = eng is not None and bool(getattr(eng, "_shutdown_is_go_cut", False))
        guard_q = _GUARD_QUEUE[0]
    if issued and not in_abort_error():
        if issued_go_cut:
            log.info("断电前软关机（GO_CUT）倒计时中，忽略故障留机锁撤回")
            return
        abort_countdown(mark_skipped=False)
        return
    if guard_q is not None:
        try:
            guard_q.put(("alarm_hold", None))
        except Exception:  # noqa: BLE001 - guard queue put must never raise
            log.warning("通知外部关机守卫队列失败", exc_info=True)


def abort_countdown(now: datetime | None = None, *, mark_skipped: bool = True) -> tuple[str, str]:
    """Cancel the relay's own power-off if its countdown is still running.

    Returns (outcome, text): "aborted" - cancelled; "none" - no countdown of ours is
    running; "failed" - `shutdown /a` was refused, the machine is still going down.
    """
    with _SHUTDOWN_COND:
        if _ISSUE_STATE["issuing"]:
            _ISSUE_STATE["abort"] = True
            _ISSUE_STATE["mark_skipped"] = _ISSUE_STATE["mark_skipped"] or bool(mark_skipped)
            if threading.get_ident() == _ISSUE_STATE["tid"]:
                return "aborted", ""
            while _ISSUE_STATE["issuing"]:
                _SHUTDOWN_COND.wait()
            return _ISSUE_STATE["outcome"] or ("none", "")
        eng = _ISSUED[0]
        if eng is None or not getattr(eng, "_shutdown_issued", False):
            return "none", ""
        issued_at = getattr(eng, "_shutdown_issued_at", None)
        win = getattr(eng, "_poweroff_window", None)
    now = (now or datetime.now(tz=SERVER_TZ)).astimezone(SERVER_TZ)
    rc = eng._abort_power_off()
    # Error branch MUST precede any errwatch.system_shutting_down() check (test_texts MUTE-guard).
    if rc not in (0, NO_SHUTDOWN_IN_PROGRESS):
        _ABORT_ERR_TLS.busy = True
        try:
            if mark_skipped:
                log.error("收到「下次跑完不关机」，取消关机倒计时失败（退出码 %s），机器还会关", rc)
            else:
                log.error("故障留机触发取消关机倒计时失败（退出码 %s），机器还会关", rc)
        finally:
            _ABORT_ERR_TLS.busy = False
        return "failed", f"取消关机失败（退出码 {rc}），机器还会关"
    from ark_relay.features import errwatch  # noqa: PLC0415
    if rc == NO_SHUTDOWN_IN_PROGRESS:
        if not (errwatch.os_shutdown() or errwatch.system_shutting_down()):
            anchor = (win[0] if win else (issued_at or now)).astimezone(SERVER_TZ).replace(microsecond=0)
            real_now = datetime.now(tz=SERVER_TZ)
            window_s = max(120, min(3600, int((real_now - anchor).total_seconds()) + 120))
            xmls = shutdown_event_xml(window_s, (1074, 1075, 566))
            got = cancel_event(xmls) if xmls is not None else None
            if got is not None and got[0] is not None and got[0].astimezone(SERVER_TZ) >= anchor:
                cleared = False
                with _SHUTDOWN_COND:
                    if _ISSUED[0] is eng and getattr(eng, "_shutdown_issued_at", None) == issued_at:
                        eng._shutdown_issued = False
                        eng._shutdown_issued_at = None
                        eng._shutdown_is_go_cut = False
                        eng._poweroff_window = None
                        eng._cancel_verdict = None
                        _ISSUED[0] = None
                        errwatch.clear_stopping()
                        cleared = True
                if cleared:
                    _record_poweroff(eng, None)
        if mark_skipped:
            log.info("收到「下次跑完不关机」：系统里已经没有关机倒计时（退出码 1116），照常记下这个标记")
        else:
            log.info("故障留机取消关机：系统里已经没有关机倒计时（退出码 1116）")
        return "none", ""
    cleared = False
    with _SHUTDOWN_COND:
        if _ISSUED[0] is eng and getattr(eng, "_shutdown_issued_at", None) == issued_at:
            _record_self_abort(win)
            eng._shutdown_issued = False
            eng._shutdown_issued_at = None
            eng._shutdown_is_go_cut = False
            eng._poweroff_window = None
            eng._cancel_verdict = None
            _ISSUED[0] = None
            errwatch.clear_stopping()
            cleared = True
    if cleared:
        _record_poweroff(eng, None)
        if mark_skipped:
            key = eng._shutdown_key(issued_at or now)
            try:
                modes.mark_shutdown_skipped(eng.state.dir, key)
            except StateCorruptError as exc:
                log.error("取消关机倒计时后写入跳过标记失败（%s）", exc)
    if mark_skipped:
        log.info("⏸ 收到「下次跑完不关机」：已取消正在倒计时的关机，这一次不关；下一趟早班/晚班跑完照常关机")
        return "aborted", "已取消正在倒计时的关机，这一次不关；下一趟早班/晚班跑完照常关机"
    log.info("🚨 故障留机触发：已取消正在倒计时的关机")
    return "aborted", "已取消正在倒计时的关机"
