"""Debug mode (调试模式) and skip mode (跳过模式) - the operator's two levers
over what should NOT happen.

Debug mode  The machine is being worked on: boot it, farm nothing, and above
            all do not power it off. One file carries the whole state - the
            moment the mode stops holding - so it survives restarts, applies
            identically in local and service mode, and expires on its own
            instead of relying on anyone remembering to turn it off. While it
            holds, the engine will not power the machine off (the idle
            checkpoint included) and will not raise missed-run alarms.

            It ends ten minutes before the next scheduled power-on, not at
            midnight: "leave it alone tonight" means until the next cycle is
            about to start, and midnight falls in the middle of that. The ten
            minutes let the ordinary cycle start with the mode already gone.

Skip mode   One queue sits out one occasion. The first tick that sees the
            flag disables that queue inside AUTO-MAS, and a restore marker
            re-enables it once the occasion is over, so a skip does not
            become a permanent stop. The queue's own times are
            captured into the marker at disable time, because a disabled queue
            disappears from plan.schedule and can no longer answer "when was
            I due".
"""
from __future__ import annotations

import sys as _sys

import logging
import threading
from datetime import datetime, timedelta
from pathlib import Path

import os

from ark_relay.core import config as names, texts
from ark_relay.core.config import SERVER_TZ
from ark_relay.core.statestore import StateCorruptError

log = logging.getLogger("ark.modes")

# How long past the skipped queue's last time of day the restore may happen.
# Generous on purpose: restoring while the occasion is arguably still in
# progress would defeat the skip.
RESTORE_GRACE_MIN = 30

# Scheduled power-on times, server clock. The relay cannot read these from
# anywhere: the morning one is a Mi Home plug cutting and restoring mains so
# the board's "restore on AC" boots it, the evening one is the board's own RTC
# alarm. Neither leaves a record on the machine. Override with ARK_BOOT_TIMES
# ("HH:MM,HH:MM") if the plug or the BIOS alarm is moved.
_BOOT_TIMES_DEFAULT = tuple(
    s.strip() for s in os.environ.get("ARK_BOOT_TIMES", "08:40,21:20").split(",")
    if s.strip())
BOOT_TIMES = _BOOT_TIMES_DEFAULT


def boot_times() -> tuple[str, ...]:
    """调用期读取 ARK_BOOT_TIMES（避免 import 早于 .env 加载锁死），同时兼容测试改写 modes.BOOT_TIMES。"""
    if BOOT_TIMES != _BOOT_TIMES_DEFAULT:
        return BOOT_TIMES
    return tuple(
        s.strip() for s in os.environ.get("ARK_BOOT_TIMES", "08:40,21:20").split(",")
        if s.strip())


# How far ahead of a power-on debug mode releases, so the ordinary cycle starts
# with the mode already gone rather than racing it.
DEBUG_LEAD_MIN = 10
# A power-on this close is the cycle already under way, not the next one. Asked
# at 21:00 for "leave it alone tonight", releasing at 21:10 - ten minutes
# before the 21:20 wake - would be an absurd reading of the request; the run it
# is meant to cover has not even started. Comfortably longer than a queue
# (~85 min) so the whole cycle is inside it.
CURRENT_CYCLE_MIN = 150


def _boots(now: datetime, days: tuple[int, ...]):
    """Every scheduled power-on `days` (offsets, 0 = `now`'s own day) after `now`'s date;
    an entry that is not "HH:MM" is skipped."""
    for day in days:
        for hhmm in boot_times():
            try:
                hh, mm = (int(x) for x in hhmm.split(":"))
            except ValueError:
                continue
            yield (now + timedelta(days=day)).replace(
                hour=hh, minute=mm, second=0, microsecond=0)


def next_boot(now: datetime, min_ahead_min: int = 0) -> datetime:
    """The next scheduled power-on more than `min_ahead_min` away."""
    now = now.astimezone(SERVER_TZ)
    floor = now + timedelta(minutes=min_ahead_min)
    future = sorted(c for c in _boots(now, (0, 1, 2)) if c > floor)
    # No parseable entry at all -> fall back to tomorrow, which keeps the mode
    # on rather than dropping it. Wrong in the safe direction.
    return future[0] if future else now + timedelta(days=1)


def _store(state_dir: Path):
    from ark_relay.core.statestore import StateStore  # noqa: PLC0415 - avoids an import cycle
    return StateStore(state_dir)


def skip_armed(state_dir: Path) -> bool:
    """Whether the one-shot 「下次跑完不关机」 mark is armed and not yet spent.

The control for a **human**: the phone page and the desktop
    `中继关机开关.bat` both set it. It is a one-time mark, not a state, and it
    carries no time. What happens to it (shutdown.execute_tick / ShutdownExecutionFSM, take_skip):

* It is spent at the first shutdown attempt that passes every gate, i.e.
      when a scheduled 早班/晚班 queue run has finished. Spending it records that
      shutdown occasion as skipped (mark_shutdown_skipped with the occasion's
      key), so the machine does not power off.
    * After that the periodic re-checks of the same occasion stop at
      decide()'s "skipped" gate and never power off; the machine stays on until
      the NEXT queue run finishes, and that one shuts down as usual.
    * Once spent there is nothing left to cancel. Pulling it back
      (set_skip_shutdown off) only means something before it is spent.
    * Arming it again while the current occasion is already skipped carries it
      to the next queue run (decide() stops at "skipped" before take_skip is
      reached), so that run does not shut down either.
    """
    return bool(_store(state_dir).get("modes", "skip_next_shutdown"))


def set_skip_shutdown(state_dir: Path, on: bool) -> tuple[bool, str]:
    """Arm the 「下次跑完不关机」 mark, or pull back one that is not yet spent.

    Shared by the phone order and the desktop switch. The receipts reach the
    user, so they say which run is meant. Turning it off cannot tell "never
    armed" from "already spent" (there is no engine here), so the receipt for
    that case is worded to be true either way. See skip_armed for the full
    behaviour.
    """
    store = _store(state_dir)
    if on:
        store.set("modes", "skip_next_shutdown", True)
        return True, "已记下「下次跑完不关机」：下一趟早班/晚班跑完不关机，只管一次"
    if store.get("modes", "skip_next_shutdown"):
        store.pop("modes", "skip_next_shutdown")
        return True, "已撤回还没用上的「下次跑完不关机」：下一趟早班/晚班跑完照常关机"
    return True, "没有还没用上的「下次跑完不关机」可撤回（没按过，或已经用掉了）；下一趟早班/晚班跑完照常关机"


def take_skip(state_dir: Path) -> bool:
    """Spend the 「下次跑完不关机」 mark; True if it was armed.

    Called once per occasion, after every shutdown gate has passed (the queue
    run has finished). The caller then records the occasion as skipped, so the
    re-checks that follow do not power off; the next queue run shuts down as
    usual. Afterwards the mark is gone - there is nothing left to cancel.
    """
    store = _store(state_dir)
    if not store.get("modes", "skip_next_shutdown"):
        return False
    store.pop("modes", "skip_next_shutdown")
    return True


MANUAL_SHUTDOWN_MAX_H = 6


def arm_manual_shutdown(state_dir: Path, queue: str, kinds: "list[str] | None" = None,
                        now: "datetime | None" = None, boot: "datetime | None" = None) -> dict:
    """记录手机发来的「补跑一趟，跑完自动关机」约定（有效 6 小时、仅限当次开机）。"""
    cur = (now or datetime.now(tz=SERVER_TZ)).astimezone(SERVER_TZ)
    rec = {
        "queue": names.canonical(queue),
        "kinds": [str(k) for k in (kinds or []) if k],
        "at": cur.isoformat(timespec="seconds"),
        "boot": boot.astimezone(SERVER_TZ).isoformat(timespec="seconds") if boot is not None else "",
    }
    _store(state_dir).set("modes", "manual_shutdown_after", rec)
    return dict(rec)


def manual_shutdown_active(state_dir: Path, now: "datetime | None" = None,
                           booted: "datetime | None" = None) -> "dict | None":
    """读取当前有效的「补跑完自动关机」约定；过期或跨次开机则返 None。"""
    raw = _store(state_dir).get("modes", "manual_shutdown_after")
    if not isinstance(raw, dict) or not raw.get("queue") or not raw.get("at"):
        return None
    cur = (now or datetime.now(tz=SERVER_TZ)).astimezone(SERVER_TZ)
    try:
        at_dt = _parse_bj(raw["at"])
    except ValueError:
        return None
    if cur < at_dt - timedelta(minutes=5) or cur - at_dt > timedelta(hours=MANUAL_SHUTDOWN_MAX_H):
        return None
    if booted is not None and raw.get("boot"):
        try:
            rec_boot = _parse_bj(raw["boot"])
            if abs((booted.astimezone(SERVER_TZ) - rec_boot).total_seconds()) > 120:
                return None
        except ValueError:
            pass
    elif booted is not None and booted.astimezone(SERVER_TZ) > at_dt + timedelta(minutes=2):
        return None
    return dict(raw)


def clear_manual_shutdown(state_dir: Path) -> bool:
    """清除「补跑完自动关机」约定；原有约定被清掉返 True。"""
    store = _store(state_dir)
    if not store.get("modes", "manual_shutdown_after"):
        return False
    store.pop("modes", "manual_shutdown_after")
    return True


def shutdown_skipped_raw(state_dir: Path) -> str:
    """Raw stored `modes.shutdown_skipped` string (including any `|debug` / `|alarm` suffix)."""
    return str(_store(state_dir).get("modes", "shutdown_skipped") or "")


def shutdown_skipped(state_dir: Path) -> str:
    """Key of the shutdown occasion that has been skipped; '' means none."""
    raw = shutdown_skipped_raw(state_dir)
    for tag in (DEBUG_SKIP_TAG, ALARM_SKIP_TAG):
        if raw.endswith(tag):
            return raw[:-len(tag)]
    return raw


# Appended to the stored key when debug mode or alarm hold wrote the skip.
# A value without a tag - the human mark, a press inside the countdown, or any older build - is kept.
DEBUG_SKIP_TAG = "|debug"
ALARM_SKIP_TAG = "|alarm"

# Snapshot of modes.alarm_hold taken at _stage_bootstrap() before errwatch is installed,
# consumed once by boot_stages.audit_boot_alarm_hold().
_BOOT_HOLD_SNAP = None


def mark_shutdown_skipped(state_dir: Path, key: str, by_debug: bool = False,
                          by_alarm: bool = False) -> None:
    tag = DEBUG_SKIP_TAG if by_debug else (ALARM_SKIP_TAG if by_alarm else "")
    _store(state_dir).set("modes", "shutdown_skipped", key + tag)


def _parse_bj(value: str | datetime) -> datetime:
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str) and value.strip():
        dt = datetime.fromisoformat(value.strip())
    else:
        raise ValueError(f"无法解析时间: {value!r}")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=SERVER_TZ)
    return dt.astimezone(SERVER_TZ)


def in_preboot_blackout(now: datetime) -> bool:
    """Whether `now` is inside the pre-boot release blackout [boot-10m, boot)."""
    cur = now.astimezone(SERVER_TZ)
    hi = cur + timedelta(minutes=DEBUG_LEAD_MIN)
    return any(cur < boot <= hi for boot in _boots(cur, (0, 1)))


def _valid_alarm_hold(raw) -> tuple[datetime, datetime, datetime, datetime] | None:
    if not isinstance(raw, dict):
        return None
    try:
        end_dt = _parse_bj(raw.get("until"))
        boot_dt = _parse_bj(raw.get("boot"))
        created_dt = _parse_bj(raw.get("created_at"))
        at_dt = _parse_bj(raw.get("at"))
    except ValueError:
        return None
    return end_dt, boot_dt, created_dt, at_dt


# 内存级 fail-closed 故障留机标志（按 state_dir 绝对路径隔离，线程安全）：
# 当 state.json 写盘异常导致故障留机锁没能写进磁盘时，立刻在内存挂起留机保护，
# 确保关机判定不会因为写盘失败而静默放行自动关机（仍严格服从硬锁 08:40 断电前 GO_CUT）。
_MEM_ALARM_LOCK = threading.Lock()
_MEM_ALARM_HOLDS: dict[str, dict] = {}


def _mem_hold_key(state_dir: Path) -> str:
    """将 state_dir 规范为内存留机表的稳定键，避免不同目录或测试沙箱互相串扰。"""
    try:
        return str(Path(state_dir).resolve())
    except OSError:
        return str(state_dir)


def _new_hold(cur: datetime, reason: str, at: datetime, boot_at: str) -> dict:
    """A fresh alarm_hold record made at `cur` for an event at `at`: it holds until
    DEBUG_LEAD_MIN before the next scheduled power-on."""
    boot_dt = next_boot(cur, DEBUG_LEAD_MIN)
    end_dt = boot_dt - timedelta(minutes=DEBUG_LEAD_MIN)
    return {
        "until": end_dt.strftime("%Y-%m-%d %H:%M"),
        "boot": boot_dt.strftime("%Y-%m-%d %H:%M"),
        "reason": reason,
        "created_at": at.isoformat(timespec="seconds"),
        "at": at.isoformat(timespec="seconds"),
        "boot_at": boot_at,
    }


def set_memory_alarm_hold(state_dir: Path, reason: str, now: datetime | None = None) -> dict:
    """故障留机写盘失败时挂起内存级 fail-closed 留机保护，阻止后续自动关机。"""
    cur = (now or datetime.now(tz=SERVER_TZ)).astimezone(SERVER_TZ)
    clean_reason = str(reason or "").strip()[:200] or "故障留机保存失败"
    rec = {**_new_hold(cur, clean_reason, cur, ""), "memory_only": True}
    with _MEM_ALARM_LOCK:
        _MEM_ALARM_HOLDS[_mem_hold_key(state_dir)] = rec
    return dict(rec)


def clear_memory_alarm_hold(state_dir: Path) -> None:
    """清除指定状态目录的内存级 fail-closed 故障留机标志（写盘成功或人工解锁后调用）。"""
    with _MEM_ALARM_LOCK:
        _MEM_ALARM_HOLDS.pop(_mem_hold_key(state_dir), None)


def _memory_alarm_hold_info(state_dir: Path, cur: datetime) -> dict | None:
    """读取尚未到期的内存级 fail-closed 留机记录；已到期则自动清理并返回 None。"""
    key = _mem_hold_key(state_dir)
    with _MEM_ALARM_LOCK:
        mem = _MEM_ALARM_HOLDS.get(key)
        if not isinstance(mem, dict):
            return None
        parsed = _valid_alarm_hold(mem)
        if parsed is None:
            _MEM_ALARM_HOLDS.pop(key, None)
            return None
        if cur < parsed[0]:
            return dict(mem)
        _MEM_ALARM_HOLDS.pop(key, None)
        return None


def alarm_hold_raw(state_dir: Path):
    return _store(state_dir).get("modes", "alarm_hold")


_CORRUPT_LOCK_SAID: set[tuple[str, str]] = set()


def alarm_hold_info(state_dir: Path, now: datetime | None = None) -> dict | None:
    """读取当前生效的故障留机锁（读库失败时优先用内存留机锁，否则 fail-closed 返回损坏留机禁止误关机）。"""
    cur = (now or datetime.now(tz=SERVER_TZ)).astimezone(SERVER_TZ)
    try:
        raw = alarm_hold_raw(state_dir)
    except Exception as exc:
        # 读盘失败必须 fail-closed 禁止误关机（对外文案走纯白话中文，原始异常仅记日志）
        log.error("读取故障留机锁失败（%s: %s），转查内存级防误关标志并保守留机",
                  type(exc).__name__, exc, exc_info=True)
        return _memory_alarm_hold_info(state_dir, cur) or {
            "corrupt": True,
            "reason": "留机锁状态暂时读不出",
        }
    if raw is None:
        return _memory_alarm_hold_info(state_dir, cur)
    parsed = _valid_alarm_hold(raw)
    if parsed is None:
        ckey = (_mem_hold_key(state_dir), f"alarm:{raw!r}")
        if ckey not in _CORRUPT_LOCK_SAID:
            _CORRUPT_LOCK_SAID.add(ckey)
            log.debug("故障留机锁 alarm_hold 内容损坏（%r），fail-closed 保守留机禁止误关机", raw)
            log.error("故障留机锁内容损坏，保守留机禁止误关机")
        return {"corrupt": True, "reason": "留机锁状态损坏"}
    end_dt = parsed[0]
    if cur < end_dt:
        return dict(raw)
    return _memory_alarm_hold_info(state_dir, cur)


def set_alarm_hold(state_dir: Path, reason: str, now: datetime | None = None,
                   at: str | datetime | None = None, *, external: bool = False,
                   boot_at: str = "") -> bool:
    """Acquire or refresh the fault alarm_hold lock. Returns True when written to disk."""
    live_clock = now is None
    cur = (datetime.now(tz=SERVER_TZ) if live_clock else now).astimezone(SERVER_TZ)
    if in_preboot_blackout(cur):
        return False
    evt_at = min(_parse_bj(at), cur) if at else cur
    cur_boot: datetime | None = None
    if boot_at:
        cur_boot = _parse_bj(boot_at)
    elif live_clock:
        try:
            from ark_relay.features import shutdown as _sd  # noqa: PLC0415
            cur_boot = _sd._boot_time(None, cur)
        except (ImportError, OSError, AttributeError, ValueError):
            cur_boot = None
    clean_reason = str(reason or "").strip()[:200]
    store = _store(state_dir)

    def _mutate(sec: dict) -> bool:
        if external:
            cleared_raw = sec.get("alarm_hold_cleared_at")
            if cleared_raw:
                try:
                    if evt_at <= _parse_bj(cleared_raw):
                        return False
                except ValueError:
                    pass
        existing = sec.get("alarm_hold")
        parsed = _valid_alarm_hold(existing)
        same_boot = False
        if parsed is not None:
            end_dt, _boot_dt, created_dt, old_at = parsed
            same_boot = (cur < end_dt and (cur_boot is None or created_dt >= cur_boot - timedelta(seconds=60)))
        if same_boot:
            new_at = max(old_at, evt_at)
            updated = dict(existing)
            updated["at"] = new_at.isoformat(timespec="seconds")
            if evt_at > old_at or not updated.get("reason"):
                updated["reason"] = clean_reason or str(updated.get("reason") or "")
            sec["alarm_hold"] = updated
            return True
        sec["alarm_hold"] = _new_hold(cur, clean_reason, evt_at,
                                      cur_boot.isoformat(timespec="seconds") if cur_boot else "")
        return True

    ok = bool(store.atomic("modes", _mutate))
    if ok:
        # 已成功写进磁盘后，清理内存级临时防误关标志，以磁盘记录为准
        clear_memory_alarm_hold(state_dir)
    return ok


def clear_alarm_hold(state_dir: Path, expected_at: str = "", expected_created_at: str = "",
                     now: datetime | None = None, *, corrupt_only: bool = False) -> tuple[bool, str]:
    """Atomically clear alarm_hold (with strict CAS when expected_* given; or only corrupt entries when corrupt_only)."""
    cur = (now or datetime.now(tz=SERVER_TZ)).astimezone(SERVER_TZ)
    exp_at_dt: datetime | None = None
    exp_created_dt: datetime | None = None
    if expected_at:
        try:
            exp_at_dt = _parse_bj(expected_at)
        except ValueError:
            return False, "解锁时间格式不对，未解锁"
    if expected_created_at:
        try:
            exp_created_dt = _parse_bj(expected_created_at)
        except ValueError:
            return False, "建锁时间格式不对，未解锁"

    store = _store(state_dir)
    outcome = {"log": ""}

    def _mutate(sec: dict) -> tuple[bool, str]:
        if "alarm_hold" not in sec or sec["alarm_hold"] is None:
            return (False, "本来就没有故障留机锁") if corrupt_only else (True, "本来就没有故障留机锁")
        parsed = _valid_alarm_hold(sec["alarm_hold"])
        if parsed is None:
            sec.pop("alarm_hold", None)
            if str(sec.get("shutdown_skipped") or "").endswith(ALARM_SKIP_TAG):
                sec.pop("shutdown_skipped", None)
            outcome["log"] = "corrupt"
            return True, "已清理损坏的故障留机锁"
        if corrupt_only:
            return False, "已有有效故障留机锁，未按损坏锁清理"
        _end_dt, _boot_dt, created_dt, at_dt = parsed
        if exp_created_dt is not None and created_dt != exp_created_dt:
            return False, "已有新一轮故障留机锁，未解锁"
        if exp_at_dt is not None and at_dt > exp_at_dt:
            return False, "有更新的故障报警尚未处理，未解锁"
        sec.pop("alarm_hold", None)
        if str(sec.get("shutdown_skipped") or "").endswith(ALARM_SKIP_TAG):
            sec.pop("shutdown_skipped", None)
        hw = max(at_dt, exp_at_dt or cur)
        prev_cleared = sec.get("alarm_hold_cleared_at")
        if prev_cleared:
            try:
                hw = max(hw, _parse_bj(prev_cleared))
            except ValueError:
                pass
        sec["alarm_hold_cleared_at"] = hw.isoformat(timespec="seconds")
        sec["alarm_hold_off_at"] = cur.isoformat(timespec="seconds")
        outcome["log"] = "closed"
        return True, "故障留机锁已关闭"

    ok, msg = store.atomic("modes", _mutate)
    if ok and not corrupt_only:
        clear_memory_alarm_hold(state_dir)
    if outcome["log"] == "corrupt":
        log.info("已清理损坏的故障留机锁")
    elif outcome["log"] == "closed":
        log.info("故障留机锁已关闭")
    return ok, msg


def expire_alarm_hold_if_due(state_dir: Path, now: datetime | None = None) -> tuple[dict | None, bool]:
    """检查故障留机锁是否到释放时刻；状态库损坏时 fail-closed 返回 (None, False)，绝不误释放或崩主循环。"""
    cur = (now or datetime.now(tz=SERVER_TZ)).astimezone(SERVER_TZ)
    try:
        raw = alarm_hold_raw(state_dir)
    except StateCorruptError as exc:
        # 状态库损坏时保守保留留机保护，不释放锁且不抛出未处理异常中断巡查
        log.error("检查故障留机锁到期时状态库损坏（%s），保守保留留机状态不释放", exc)
        return None, False
    if not isinstance(raw, dict):
        # 磁盘无锁时，顺手检查并清理已到期的内存级防误关标志
        _memory_alarm_hold_info(state_dir, cur)
        return None, False
    try:
        end_dt = _parse_bj(raw.get("until"))
    except ValueError:
        return None, False
    if cur < end_dt:
        return None, False
    store = _store(state_dir)

    def _mutate(sec: dict) -> tuple[dict | None, bool]:
        raw2 = sec.get("alarm_hold")
        if not isinstance(raw2, dict):
            return None, False
        try:
            end2 = _parse_bj(raw2.get("until"))
        except ValueError:
            return None, False
        if cur < end2:
            return None, False
        try:
            boot2 = _parse_bj(raw2.get("boot"))
        except ValueError:
            boot2 = end2 + timedelta(minutes=DEBUG_LEAD_MIN)
        in_window = cur < boot2 - timedelta(minutes=2)
        old = dict(raw2)
        sec.pop("alarm_hold", None)
        if in_window and str(sec.get("shutdown_skipped") or "").endswith(ALARM_SKIP_TAG):
            sec.pop("shutdown_skipped", None)
        return old, in_window

    try:
        return store.atomic("modes", _mutate)
    except StateCorruptError as exc:
        log.error("释放到期故障留机锁时状态库损坏（%s），保守保留留机状态", exc)
        return None, False


def just_switched_off(state_dir: Path) -> dict[str, datetime]:
    """{「调试模式」/「故障留机锁」: 人手关掉它的时刻}，给 busy 判「刚关」用；没记过或记坏的不列。"""
    out = {}
    for what, key in (("调试模式", "debug_off_at"), ("故障留机锁", "alarm_hold_off_at")):
        try:
            out[what] = _parse_bj(_store(state_dir).get("modes", key))
        except ValueError:
            continue
    return out


def debug_until(state_dir: Path) -> str:
    """The moment debug mode holds through ('YYYY-MM-DD HH:MM'), '' when off."""
    return str(_store(state_dir).get("modes", "debug_until") or "")


def _parse_debug_until(until: str) -> datetime | None:
    """Parse debug_until ('YYYY-MM-DD HH:MM'); None if empty/malformed."""
    if not until:
        return None
    try:
        return datetime.strptime(until, "%Y-%m-%d %H:%M").replace(tzinfo=SERVER_TZ)
    except ValueError:
        return None


def debug_end(state_dir: Path) -> datetime | None:
    """Parsed expiry moment of debug mode, or None when off / unparseable."""
    return _parse_debug_until(debug_until(state_dir))


def debug_active(state_dir: Path, now: datetime | None = None) -> bool:
    """判断调试模式当前是否生效；状态库读失败或截止时间损坏一律 fail-closed 按生效处理。"""
    try:
        until = debug_until(state_dir)
    except Exception as exc:
        # 状态库损坏/读失败保守按调试中处理，绝不误关机
        log.error("读取调试模式状态 debug_until 失败（%s: %s），保守按调试模式生效处理，禁止误关机",
                  type(exc).__name__, exc, exc_info=True)
        return True
    if not until:
        return False
    end = _parse_debug_until(until)
    if end is None:
        ckey = (_mem_hold_key(state_dir), f"debug:{until!r}")
        if ckey not in _CORRUPT_LOCK_SAID:
            _CORRUPT_LOCK_SAID.add(ckey)
            log.debug("调试模式截止时刻 debug_until 格式损坏（%r），fail-closed 按调试模式生效处理禁止误关机", until)
            log.error("调试模式截止时刻格式损坏，按调试模式生效处理禁止误关机")
        return True
    cur = (now or datetime.now(tz=SERVER_TZ)).astimezone(SERVER_TZ)
    return cur < end


def expire_debug_if_due(state_dir: Path, now: datetime | None = None) -> str | None:
    """调试模式到点自动清理并释放 |debug 跳过记号；状态库损坏时 fail-closed 返回 None，绝不崩主循环与关机路径。

    Never clears an untagged human `skip_next_shutdown` skip or an `|alarm` skip.
    Returns the expired `debug_until` string when expired, else None.
    """
    try:
        until = debug_until(state_dir)
    except StateCorruptError as exc:
        # 状态库损坏时保守不释放调试锁，防止误关机，也不抛未捕获异常打断 08:25-08:40 GO_CUT
        log.error("检查调试模式到期时状态库损坏（%s），保守按未到期处理", exc)
        return None
    if not until:
        return None
    end = _parse_debug_until(until)
    if end is None:
        return None
    cur = (now or datetime.now(tz=SERVER_TZ)).astimezone(SERVER_TZ)
    if cur < end:
        return None
    store = _store(state_dir)

    def _mutate(sec: dict) -> str | None:
        until2 = str(sec.get("debug_until") or "")
        end2 = _parse_debug_until(until2)
        if end2 is None or cur < end2:
            return None
        sec.pop("debug_until", None)
        if str(sec.get("shutdown_skipped") or "").endswith(DEBUG_SKIP_TAG):
            sec.pop("shutdown_skipped", None)
        return until2

    try:
        return store.atomic("modes", _mutate)
    except StateCorruptError as exc:
        log.error("清理到期调试模式时状态库损坏（%s），保守按未到期处理", exc)
        return None


def set_debug(state_dir: Path, cycles: int = 1, off: bool = False,
              now: datetime | None = None, release_skip: bool = False) -> tuple[bool, str]:
    """Hold until ten minutes before a scheduled power-on.

    `cycles=1` - the default and what "leave it alone tonight" means - releases
    at the next power-on. `cycles=2` skips one more, and so on. Counting cycles
    rather than days is the whole point: the boundary that matters is the start
    of the next run, and midnight falls in the middle of the night with the
    machine still being worked on.
    """
    store = _store(state_dir)
    if off:
        store.pop("modes", "debug_until")
        store.set("modes", "debug_off_at", (now or datetime.now(tz=SERVER_TZ)).astimezone(SERVER_TZ).isoformat(timespec="seconds"))
        skipped = str(store.get("modes", "shutdown_skipped") or "")
        if skipped and not skipped.endswith(ALARM_SKIP_TAG) and (release_skip or skipped.endswith(DEBUG_SKIP_TAG)):
            store.pop("modes", "shutdown_skipped")
        return True, "调试模式已关闭"
    try:
        cycles = max(1, int(cycles))
    except (TypeError, ValueError):
        return False, f"轮数不是整数: {cycles!r}"
    at = (now or datetime.now(tz=SERVER_TZ)).astimezone(SERVER_TZ)
    # The first hop skips a power-on that is already imminent; later hops are
    # plain "the one after that".
    boot = next_boot(at, CURRENT_CYCLE_MIN)
    for _ in range(cycles - 1):
        boot = next_boot(boot)
    end = boot - timedelta(minutes=DEBUG_LEAD_MIN)
    # Atomic write: by design a torn value falls towards "debug is on", i.e. the
    # machine will not power itself off. That fallback is deliberate, but it must
    # not be triggered by a power cut - the write of state.json is itself atomic.
    store.set("modes", "debug_until", end.strftime("%Y-%m-%d %H:%M"))
    return True, (f"🔧 调试模式已开启，至 {end:%m-%d %H:%M}"
                  f"（下次预定开机 {boot:%m-%d %H:%M} 前 {DEBUG_LEAD_MIN} 分钟）："
                  "不关机。注意：要让机器什么都不刷，还需停用相应队列。")


# ---------- skip mode (跳过模式) ----------

def _restore_markers(state_dir: Path) -> list:
    """Skip mode's restore markers: per disabled queue, the day and its last time slot.

    One queue out is stored as a single dict - the shape every earlier build
    writes and reads, so a rollback still restores it - and two or more as a
    list of dicts (the page has one skip switch per queue).
    Entries are returned unchecked; _maybe_restore reports and drops bad ones.
    """
    d = _store(state_dir).get("queues", "skip_restore")
    if isinstance(d, dict):
        return [d] if d else []
    return list(d) if isinstance(d, list) else []


# Phone commands (unskip, skip_today) run on the phone-mailbox thread while
# process_skip runs on the engine loop, and both rewrite whole list values.
# Every read-modify-write of skip_day / skip_restore goes through this lock, so
# a skip pressed while a queue is being disabled is not written over.
_SKIP_LOCK = threading.RLock()


def _drop_markers(state_dir: Path, gone: list) -> None:
    with _SKIP_LOCK:
        _save_markers(state_dir, [m for m in _restore_markers(state_dir) if m not in gone])


def _drop_day_queue(store, day: str, queue: str) -> None:
    with _SKIP_LOCK:
        _set_day_queues(store, day, [q for q in _day_queues(store, day) if q != queue])


def _save_markers(state_dir: Path, markers: list) -> None:
    # 统一落盘为列表形态（读取端 _restore_markers 仍兼容历史单条 dict）
    store = _store(state_dir)
    if not markers:
        store.pop("queues", "skip_restore")
    else:
        store.set("queues", "skip_restore", list(markers))


def _marker_queue(info) -> str | None:
    if not isinstance(info, dict):
        return None
    return names.canonical(str(info.get("queue") or names.MORNING))


def _day_queues(store, day: str) -> list[str]:
    """Queues flagged to sit out `day`, not yet engaged.

    Same storage rule as the markers: one name is a plain string (what earlier
    builds wrote; an empty string still means the default queue), two or more
    a list.
    """
    v = store.get("queues", f"skip_day:{day}")
    if v is None:
        return []
    if not isinstance(v, list):
        return [names.canonical(str(v).strip() or names.MORNING)]
    out: list[str] = []
    for x in v:
        q = names.canonical(str(x).strip())
        if q and q not in out:
            out.append(q)
    return out


def _set_day_queues(store, day: str, queues: list[str]) -> None:
    # 统一落盘为列表形态（读取端 _day_queues 仍兼容历史单条字符串）
    key = f"skip_day:{day}"
    if not queues:
        store.pop("queues", key)
    else:
        store.set("queues", key, list(queues))


def add_day_queue(state_dir: Path, day: str, queue: str) -> None:
    """Flag `queue` to sit out `day`, keeping any queue already flagged."""
    store = _store(Path(state_dir))
    with _SKIP_LOCK:
        have = _day_queues(store, day)
        if queue not in have:
            _set_day_queues(store, day, [*have, queue])


def process_skip(state_dir: Path, automas_dir: Path | None,
                 now: datetime | None = None, *, queue_busy=None) -> list[str]:
    """Advance the skip state machine by one step. Returns operator messages.

    Cheap when idle - two existence checks - so the engine can call it every
    tick and the flag takes effect at the first tick after it is written,
    which on a boot means before the queue's scheduled time.
    `queue_busy(queue_name)`: 可选按队列粒度的判忙回调，只跳过正在跑的那一个队列，
    不因早班在跑而拦住晚班的跳过/恢复。
    """
    now = (now or datetime.now(tz=SERVER_TZ)).astimezone(SERVER_TZ)
    state_dir = Path(state_dir)
    out: list[str] = []
    out.extend(_maybe_restore(state_dir, automas_dir, now, queue_busy=queue_busy))
    out.extend(_maybe_engage(state_dir, automas_dir, now, queue_busy=queue_busy))
    return out


def _is_day(text: str) -> bool:
    """Whether that part of the key is a YYYY-MM-DD date.

    Other features keep their keys in this same section, among them
    skip_next_shutdown (the one-shot 「下次跑完不关机」 mark). The
    stale-marker cleanup accepts only the date shape, so it never deletes
    those.
    """
    try:
        datetime.strptime(text, "%Y-%m-%d")
    except ValueError:
        return False
    return True


def _maybe_engage(state_dir: Path, automas_dir: Path | None,
                  now: datetime, *, queue_busy=None) -> list[str]:
    day = now.strftime("%Y-%m-%d")
    store = _store(state_dir)
    # Yesterday's flag with no marker means the skip never engaged (machine
    # was off all day). Say so rather than silently applying it to the wrong
    # day or leaving the file to confuse the next reader.
    stale = sorted(k for k in store.section("queues")
                   if k.startswith("skip_day:") and k != f"skip_day:{day}"
                   and _is_day(k.split(":", 1)[1]))
    out = []
    for k in stale:
        store.pop("queues", k)
        out.append(f"过期的跳过标记 {k.split(':', 1)[1]} 未曾生效（当天机器没开机），已清除")
    wanted = _day_queues(store, day)
    if not wanted:
        return out
    if not automas_dir:
        for q in wanted:
            _drop_day_queue(store, day, q)
            out.append(_engage_failed(state_dir, q, "没有 AUTO-MAS 目录"))
        return out

    from ark_relay.core import plan  # noqa: PLC0415
    from ark_relay.features import queues  # noqa: PLC0415 - avoids an import cycle
    schedule = plan.schedule(automas_dir)
    for queue in wanted:
        if queue_busy is not None and queue_busy(queue):
            continue
        markers = _restore_markers(state_dir)
        if any(_marker_queue(m) == queue for m in markers):
            continue        # this queue's earlier skip must resolve first
        times = next((q.get("times") or [] for q in schedule
                      if q["name"] == queue), [])
        if not times:
            _drop_day_queue(store, day, queue)
            msg = f"跳过「{queue}」：该队列本就没有启用的排期，无需处理"
            _skip_receipt(state_dir, "skip_today", True, msg)
            out.append(msg)
            continue
        # Marker BEFORE disable. A crash between a disable and its marker would
        # leave the queue gone from plan.schedule, so the next tick would report
        # "该队列本就没有启用的排期", drop the flag, and the queue would stay
        # disabled. With the marker first, a crash before the disable leaves a
        # marker whose restore re-enables an already-enabled queue: a no-op.
        # Atomic: the machine is hard power-cut twice a day, and a torn marker
        # makes _maybe_restore drop it and leave the queue disabled.
        entry = {"queue": queue, "day": day, "last_time": max(times)}
        with _SKIP_LOCK:
            _save_markers(state_dir, [*_restore_markers(state_dir), entry])
        ok, detail = queues.apply(Path(automas_dir), queue, enabled=False)
        if not ok:
            # Let go of the day: the snapshot shows the queue running today and
            # a red receipt says why; pressing the switch again is the retry.
            # Keeping the flag would leave 「今天跳过队列」 listing the queue,
            # so the page would show the skip as applied while the queue runs.
            _drop_markers(state_dir, [entry])
            _drop_day_queue(store, day, queue)
            out.append(_engage_failed(state_dir, queue, detail))
            continue
        _drop_day_queue(store, day, queue)
        # The receipt carries queues.apply's own answer, which says
        # 「调度程序已确认」 only when the backend read the value back.
        _skip_receipt(state_dir, "skip_today", True,
                      f"今天（{day}）跳过队列「{queue}」：{detail}，过后自动恢复")
        out.append(f"今天（{day}）跳过队列「{queue}」：已临时停用，过后自动恢复")
    return out


def _engage_failed(state_dir: Path, queue: str, detail: str) -> str:
    """The message for a skip that did not take, written as a red receipt too; returns it for the push."""
    msg = f"跳过「{queue}」失败：{detail}——没生效，今天照常跑；要跳过请再按一次"
    _skip_receipt(state_dir, "skip_today", False, msg)
    return msg


def _skip_receipt(state_dir: Path, action: str, ok: bool, text: str) -> None:
    """Put a skip outcome on the phone page's receipts under the switch's own action.

    `action` is what the page's skip switch sends (skip_today / unskip_today,
    web/view.js QUEUE_SWITCHES), so the receipt reads as the answer to that
    switch. A restore that keeps failing is retried every tick with the same
    words; one receipt per day is enough, so an identical one already listed
    for today is not added again. Never raises: the receipt is secondary to
    the skip itself.
    """
    try:
        # 仅按带年份的完整 YYYY-MM-DD 日期前缀去重，杜绝无年份 MM-DD 跨年撞期
        now = datetime.now(tz=SERVER_TZ)
        today = now.strftime("%Y-%m-%d")
        text = str(text)[:200]

        def _is_today(r: dict) -> bool:
            at_iso = str(r.get("at_iso") or "")
            if at_iso:
                return at_iso.startswith(today)
            return str(r.get("at") or "").startswith(today)

        if any(r.get("action") == action and r.get("ok") is bool(ok) and r.get("text") == text
               and _is_today(r)
               for r in receipts(state_dir)):
            return
        add_receipt(state_dir, action, ok, text)
    except Exception:
        log.exception("跳过队列的回执没记下")
        # engine.skip_failed tells a failure from an acknowledgement by its red
        # receipt; a lost one must not turn a failed skip into a quiet 「已跳过」.
        # Kept in memory under _RECEIPTS_LOCK, receipts() lists it for the rest of this process.
        now_fb = datetime.now(tz=SERVER_TZ)
        with _RECEIPTS_LOCK:
            _UNWRITTEN.append((str(Path(state_dir)), _receipt_item(now_fb, action, ok, text)))
            del _UNWRITTEN[:-RECEIPTS_KEEP]


# Skip receipts add_receipt could not write: (state_dir, receipt), listed by receipts().
_UNWRITTEN: list[tuple[str, dict]] = []


def skipped_today_all(state_dir: Path, now: datetime | None = None) -> list[str]:
    """Every queue sitting out today - flags not yet engaged, then engaged markers."""
    now = (now or datetime.now(tz=SERVER_TZ)).astimezone(SERVER_TZ)
    day = now.strftime("%Y-%m-%d")
    out = _day_queues(_store(Path(state_dir)), day)
    for m in _restore_markers(Path(state_dir)):
        q = _marker_queue(m)
        if q and str(m.get("day")) == day and q not in out:
            out.append(q)
    return out


def _mark_sat_out(state_dir: Path, day: str, queue: str) -> None:
    """Remember that `queue` sat `day` out once its restore has dropped the marker."""
    store = _store(Path(state_dir))
    key = f"skip_done:{day}"
    with _SKIP_LOCK:
        v = store.get("queues", key)
        have = list(v) if isinstance(v, list) else ([str(v)] if v else [])
        if queue not in have:
            store.set("queues", key, [*have, queue])


def sat_out(state_dir: Path, day: str) -> list[str]:
    """Every queue that sits `day` out: flagged, engaged, or already restored after its slot.

    For the checks that judge a slot of `day` (missed.py, shutdown.py). The phone
    switch keeps reading skipped_today_all: once restored, the switch is off again.
    """
    noon = datetime.strptime(day, "%Y-%m-%d").replace(hour=12, tzinfo=SERVER_TZ)
    out = skipped_today_all(state_dir, noon)
    v = _store(Path(state_dir)).get("queues", f"skip_done:{day}")
    for q in (v if isinstance(v, list) else [v] if v else []):
        q = names.canonical(str(q))
        if q and q not in out:
            out.append(q)
    return out


def skipped_today(state_dir: Path, now: datetime | None = None) -> str | None:
    """The first queue sitting out today, for readers that show one name.

    Read by the phone snapshot so the page can show the skip as a switch that
    reflects the machine; None when nothing is skipped today.
    """
    got = skipped_today_all(state_dir, now)
    return got[0] if got else None


def unskip(state_dir: Path, automas_dir: Path | None, queue: str,
           now: datetime | None = None) -> tuple[bool, str]:
    """Cancel today's skip for `queue`: drop the flag if it has not engaged, or
    re-enable the queue right away if it has (the restore that the marker would
    have done after the occasion, done now). The switch on the phone page
    turns back on through this."""
    now = (now or datetime.now(tz=SERVER_TZ)).astimezone(SERVER_TZ)
    day = now.strftime("%Y-%m-%d")
    state_dir = Path(state_dir)
    store = _store(state_dir)
    queue = names.canonical(queue)
    with _SKIP_LOCK:
        flagged = _day_queues(store, day)
        if queue in flagged:
            _set_day_queues(store, day, [q for q in flagged if q != queue])
    if queue in flagged:
        return True, f"今天（{day}）不再跳过队列「{queue}」"
    info = next((m for m in _restore_markers(state_dir)
                 if _marker_queue(m) == queue and str(m.get("day")) == day), None)
    if info is not None:
        if not automas_dir:
            return False, f"取消跳过「{queue}」失败：没有 AUTO-MAS 目录"
        from ark_relay.features import queues  # noqa: PLC0415
        ok, detail = queues.apply(Path(automas_dir), queue, enabled=True)
        if not ok:
            return False, f"取消跳过「{queue}」失败：{detail}"
        _drop_markers(state_dir, [info])
        return True, f"队列「{queue}」今天的跳过已取消，定时已恢复"
    # Say what IS skipped: a bare 「本来就没有跳过」 reads as if the earlier skip
    # had been lost.
    others = skipped_today_all(state_dir, now)
    if others:
        named = "、".join(f"「{o}」" for o in others)
        return False, f"队列「{queue}」今天本来就没有跳过（今天跳过的是{named}）"
    return False, f"队列「{queue}」今天本来就没有跳过"


def _maybe_restore(state_dir: Path, automas_dir: Path | None,
                   now: datetime, *, queue_busy=None) -> list[str]:
    markers = _restore_markers(state_dir)
    if not markers:
        return []
    out: list[str] = []
    gone: list = []
    for info in markers:
        try:
            day, last_time = str(info["day"]), str(info.get("last_time") or "23:59")
            queue = names.canonical(str(info["queue"]))
            hh, mm = (int(x) for x in last_time.split(":"))
            occasion_end = (datetime.strptime(day, "%Y-%m-%d")
                            .replace(hour=hh, minute=mm, tzinfo=SERVER_TZ)
                            + timedelta(minutes=RESTORE_GRACE_MIN))
        except (KeyError, ValueError, TypeError, AttributeError):
            # An unreadable marker must not strand the queue disabled forever.
            gone.append(info)
            msg = texts.SKIP_MARK_BROKEN
            _skip_receipt(state_dir, "unskip_today", False, msg)
            out.append(msg)
            continue
        if now < occasion_end or not automas_dir:
            continue
        if queue_busy is not None and queue_busy(queue):
            continue
        from ark_relay.features import queues  # noqa: PLC0415
        ok, detail = queues.apply(Path(automas_dir), queue, enabled=True)
        if not ok:
            msg = f"跳过「{queue}」后恢复失败：{detail}；已交给我们这边去查"
            _skip_receipt(state_dir, "unskip_today", False, msg)
            out.append(msg)
            continue
        gone.append(info)
        _mark_sat_out(state_dir, day, queue)
        _skip_receipt(state_dir, "unskip_today", True, f"队列「{queue}」的跳过已结束：{detail}")
        out.append(f"队列「{queue}」的跳过已结束，定时已恢复")
    if gone:
        _drop_markers(state_dir, gone)
    return out


# ── MAA Task.IfFight temporary disable: auto-restore the day after ─────────
def maa_fight_restore_after(state_dir) -> str:
    """Return stored YYYY-MM-DD deadline after which MAA Task.IfFight auto-restores, or ''."""
    if not state_dir:
        return ""
    raw = str(_store(state_dir).get("modes", "maa_fight_restore_after") or "").strip()
    if not raw:
        return ""
    try:
        datetime.strptime(raw, "%Y-%m-%d")
        return raw
    except ValueError:
        return ""


def set_maa_fight_restore_after(state_dir, day: str) -> None:
    """Persist YYYY-MM-DD deadline after which MAA Task.IfFight auto-restores."""
    clean = str(day or "").strip()
    datetime.strptime(clean, "%Y-%m-%d")
    _store(state_dir).set("modes", "maa_fight_restore_after", clean)


def clear_maa_fight_restore_after(state_dir) -> None:
    """Remove any pending auto-restore deadline for MAA Task.IfFight."""
    if state_dir:
        _store(state_dir).pop("modes", "maa_fight_restore_after")


def maybe_restore_maa_fight(cfg, *, now: datetime | None = None, apply_cmd=None) -> tuple[bool, str]:
    """Re-enable MAA Task.IfFight when a dated temporary disable has passed."""
    sd = getattr(cfg, "state_dir", None)
    if not sd:
        return False, ""
    day = maa_fight_restore_after(sd)
    if not day:
        return False, ""
    cur = (now or datetime.now(tz=SERVER_TZ)).astimezone(SERVER_TZ)
    if cur.strftime("%Y-%m-%d") <= day:
        return False, ""
    from ark_relay.features import hardlock  # noqa: PLC0415
    if hardlock.active(sd):
        return False, ""
    from ark_relay.features import commands  # noqa: PLC0415
    cmd = {"action": "set_config", "script": "MAA", "path": "Task.IfFight", "value": True, "confirmed": True}
    ok, msg = (apply_cmd(cmd) if apply_cmd is not None else commands.apply_for_cfg(cfg, cmd))
    if ok:
        clear_maa_fight_restore_after(sd)
        log.info("明日方舟「不刷理智」临时开关已过 %s，已自动恢复开启：%s", day, msg)
        return True, msg
    log.warning("明日方舟「不刷理智」已过 %s，自动恢复开启理智作战失败：%s", day, msg)
    return False, msg


# ── Tacet settlement screenshot push: a phone switch, off by default ─────────
def tacet_shots_on(state_dir) -> bool:
    return (Path(state_dir) / "tacet-shots.on").exists()


def set_tacet_shots(state_dir, on: bool) -> str:
    """开关无音区结算截图（落盘走 atomic_write_text，防止断电残留空/半截开关文件）。"""
    from ark_relay.core.config import atomic_write_text  # noqa: PLC0415
    f = Path(state_dir) / "tacet-shots.on"
    if on:
        f.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(f, "on\n")
        return "无音区结算截图：以后日报后面会带上"
    f.unlink(missing_ok=True)
    return "无音区结算截图：不发了"


_RECEIPTS = "phone-receipts.json"
RECEIPTS_KEEP = 12
# Two writers: the phone-mailbox thread (order answers) and the engine thread
# (skip outcomes). The lock keeps the read-append-write below from dropping one
# of two receipts landing together.
_RECEIPTS_LOCK = threading.Lock()


def _read_receipts_file(path: Path) -> list[dict]:
    """严格读取 phone-receipts.json：文件不存在返 []，已存在但读失败或损坏则显式打 ERROR 并抛异常（fail-closed）。"""
    import json  # noqa: PLC0415
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    except OSError as exc:
        log.error("读取手机回执文件 %s 失败（%s: %s），fail-closed 拒绝静默返回空列表",
                  path.name, type(exc).__name__, exc, exc_info=True)
        raise
    try:
        data = json.loads(raw)
    except ValueError as exc:
        log.error("手机回执文件 %s JSON 已损坏（%s），fail-closed 拒绝静默清空覆写",
                  path.name, exc, exc_info=True)
        raise
    if not isinstance(data, list):
        exc = ValueError(f"手机回执文件 {path.name} 顶层必须是列表，实际是 {type(data).__name__}")
        log.error("%s，fail-closed 拒绝静默清空覆写", exc)
        raise exc
    return data


def _receipt_item(now: datetime, action: str, ok: bool, text: str) -> dict:
    """One receipt as add_receipt stores it (and _skip_receipt keeps one it could not store)."""
    return {
        "at": now.strftime("%m-%d %H:%M"),
        "at_iso": now.strftime("%Y-%m-%d %H:%M:%S"),
        "action": action,
        "ok": bool(ok),
        "text": str(text)[:200],
    }


def add_receipt(state_dir, action: str, ok: bool, text: str, sent: "int | None" = None,
                queued: bool = False, target: str = "", cmd_id: str = "") -> None:
    """写入一条手机指令回执（at/sent 严格保持 %m-%d %H:%M 兼容 ark-remote，增量附加带年份 at_iso/sent_iso；读旧回执失败时 fail-closed）。

    每条回执都带 `cmd_id`（App 发指令时给的编号，旧版没给是空串）和 `target`（改的是哪一项：
    游戏:路径 / 脚本:路径 / 队列名，整机动作是空串），App 按 cmd_id 精确认回执，不再拿时间和文字去套。"""
    import json  # noqa: PLC0415
    from ark_relay.core.config import atomic_write_text  # noqa: PLC0415
    p = Path(state_dir) / _RECEIPTS
    with _RECEIPTS_LOCK:
        # 已有回执文件读失败或损坏时直接抛错退出，绝不静默当成 [] 把历史回执覆盖清盘
        items = _read_receipts_file(p)
        item = _receipt_item(datetime.now(tz=SERVER_TZ), action, ok, text)
        if isinstance(sent, int):
            sent_dt = datetime.fromtimestamp(sent, tz=SERVER_TZ)
            item["sent"] = sent_dt.strftime("%m-%d %H:%M")
            item["sent_iso"] = sent_dt.strftime("%Y-%m-%d %H:%M:%S")
            item["ts"] = sent
        item["target"] = str(target or "")[:120]
        item["cmd_id"] = str(cmd_id or "")[:64]
        if queued:
            item["queued"] = True
        items.append(item)
        p.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(p, json.dumps(items[-RECEIPTS_KEEP:], ensure_ascii=False))


def unwritten_receipts(state_dir) -> list[dict]:
    """返回本进程因磁盘回执读写失败暂存于内存 _UNWRITTEN 的回执列表（线程安全，不碰磁盘）。"""
    key = str(Path(state_dir))
    with _RECEIPTS_LOCK:
        return [dict(r) for d, r in _UNWRITTEN if d == key]


def receipts(state_dir) -> list[dict]:
    """读取手机指令回执列表（含本进程未落盘的内存兜底回执）；磁盘回执损坏时 fail-closed 显式抛错。"""
    p = Path(state_dir) / _RECEIPTS
    data = _read_receipts_file(p)
    return data + unwritten_receipts(state_dir)


def receipts_with_fallback(state_dir) -> list[dict]:
    """优先读取磁盘回执并合并内存 _UNWRITTEN；若磁盘回执损坏或读不出，退回仅查内存 _UNWRITTEN（绝不覆写磁盘）。"""
    try:
        return receipts(state_dir)
    except (OSError, ValueError):
        return unwritten_receipts(state_dir)

_sys.modules.setdefault(__name__ + ".modes", _sys.modules[__name__])
