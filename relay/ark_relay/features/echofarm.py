"""Farm 4-cost boss echoes until a wall-clock time.

Two rules:

* **The previous FarmEchoTask config is saved and put back.** That file is shared
  with the daily's weekly-boss step, so leaving it pointed at an overworld boss
  would silently change what the 09:00 run does.
* **Starting is a session-1 problem.** The relay lives in session 0 and has no
  desktop, so OK-WW is launched the way AUTO-MAS is revived - a .bat run through
  a scheduled task - not with Popen, which would start a process that can never
  see the game window.
"""
from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import time
from datetime import datetime, timedelta
from pathlib import Path

from ark_relay.core import texts, winproc
from ark_relay.core.config import SERVER_TZ, USER_TZ, atomic_write_text, okww_root, programdata_path

log = logging.getLogger("ark.echofarm")

TASK_NAME = "ark-okww-farm"
BAT = programdata_path("ark-okww-farm.bat")
# FarmEchoTask is one-time task 2 in OK-WW's own list (okww-task.sh --list).
OKWW_TASK_INDEX = 2
# High enough that the clock always ends the run, low enough to be a real number.
BIG_COUNT = 100000
# While this file exists the claim patch in FarmEchoTask refuses to claim the boss
# reward. Farming 4-cost echoes is free; claiming costs 60 waveplates every time, and
# an unattended overnight loop would empty both the waveplates and the reserve.
NO_CLAIM = programdata_path("ark-okww-farm.no-claim")
# Give up only after restarts have genuinely had their chance. From the second
# restart the game is killed too, so half an hour with no lap at all means neither
# the script nor a fresh client can get anywhere - worth stopping and saying so.
STALL_MINUTES = 30
# OK-WW v3.7.4 gets back up after a death by itself only up to 3 times, and only
# with teleport-to-boss on (FarmEchoTask.do_run, max_recovery_retries=3,
# FarmEchoTask.py:209-222); after that it logs 「exceeded recovery retries」 and
# stops, and any other failure ends the task. So an unattended farm still has to
# get back up on its own: silence this long relaunches it. A lap takes about a
# minute; a death plus a revive about two. Five minutes without a single lap means
# it is stuck, however busy the log looks.
RESTART_QUIET_MINUTES = 5
# Enough to cover a night, few enough that something genuinely broken still gives up
# and says so instead of relaunching into a wall until morning.
MAX_RESTARTS = 40
FARM_LEVEL = "80"
# How many overworld bosses OK-WW's Boss Challenge list has: FarmEchoTask.total_boss_number
# = 20 (v3.7.4, FarmEchoTask.py:64), the total teleport_to_configured_boss passes to
# click_on_book_target (:284, :298). A position past it cannot be clicked. Same source
# as weeklyboss.WEEKLY_BOSSES.
BOSSES = 20


# OK-WW's live config lives under its pyappify working directory, not at the
# install root - the same working directory okww_overlay.py installs into.
_WORKING = ("data", "apps", "ok-ww", "working")


def _cfg_path(okww_dir) -> "Path | None":
    if not okww_dir:
        return None
    root = Path(okww_dir)
    here = root.joinpath(*_WORKING, "configs", "FarmEchoTask.json")
    if here.is_file():
        return here
    # A directory that already points inside working/ is accepted as it is.
    flat = root / "configs" / "FarmEchoTask.json"
    return flat if flat.is_file() else here


def _store(state_dir):
    from ark_relay.core.statestore import StateStore  # noqa: PLC0415 - avoids an import cycle
    return StateStore(Path(state_dir))


CLOSE_RETRY_SECONDS = 300
MAX_CLOSE_RETRIES = 5


def current(state_dir) -> dict:
    """The farm in progress, or {}."""
    rec = _store(state_dir).get("queues", "echo_farm")
    return dict(rec) if isinstance(rec, dict) else {}


def closing_pending(state_dir) -> dict:
    """收工未彻底清理完时的独立重试记录（queues.echo_farm_closing），或 {}。"""
    rec = _store(state_dir).get("queues", "echo_farm_closing")
    return dict(rec) if isinstance(rec, dict) else {}


def deadline_of(rec: dict) -> datetime | None:
    try:
        return datetime.strptime(str(rec.get("until")), "%Y-%m-%d %H:%M").replace(tzinfo=SERVER_TZ)
    except (TypeError, ValueError):
        return None


def _stamp(text) -> datetime | None:
    try:
        return datetime.strptime(str(text), "%Y-%m-%d %H:%M").replace(tzinfo=SERVER_TZ)
    except (TypeError, ValueError):
        return None


def _stamp_s(text) -> datetime | None:
    try:
        return datetime.strptime(str(text), "%Y-%m-%d %H:%M:%S").replace(tzinfo=SERVER_TZ)
    except (TypeError, ValueError):
        return _stamp(text)


def _started_at(rec: dict) -> datetime | None:
    # "started_s" (to the second, 2026-11-20): drops are counted from it, and a farm stopped
    # and started again within one minute must not count the earlier one's last drops.
    return _stamp_s(rec.get("started_s")) or _stamp(rec.get("started"))


def resolve_until(hhmm: str, now: datetime | None = None) -> datetime | None:
    """'08:30' -> the next moment it is 08:30 on the machine's clock."""
    now = (now or datetime.now(tz=SERVER_TZ)).astimezone(SERVER_TZ)
    try:
        hh, mm = (int(x) for x in str(hhmm).strip().split(":"))
    except (TypeError, ValueError):
        return None
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        return None
    when = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    return when if when > now else when + timedelta(days=1)


def _write_cfg(path: Path, values: dict) -> dict:
    doc = json.loads(path.read_text(encoding="utf-8"))
    doc.update(values)
    atomic_write_text(path, json.dumps(doc, ensure_ascii=False, indent=1))
    return json.loads(path.read_text(encoding="utf-8"))


SCHTASKS_TIMEOUT = 30


def _decode_cli(raw: bytes | str | None) -> str:
    """Decode Windows CLI output: UTF-8 when valid, otherwise Chinese Windows GBK/CP936."""
    if not raw:
        return ""
    if isinstance(raw, str):
        return raw.strip()
    try:
        return raw.decode("utf-8").strip()
    except UnicodeDecodeError:
        return raw.decode("gbk", "replace").strip()


def _run_schtasks(args: list[str]) -> tuple[subprocess.CompletedProcess | None, str]:
    """Run schtasks with a timeout guard. Returns (result, '') or (None, plain_reason)."""
    try:
        return subprocess.run(["schtasks", *args], capture_output=True, timeout=SCHTASKS_TIMEOUT), ""
    except subprocess.TimeoutExpired:
        return None, f"超过 {SCHTASKS_TIMEOUT} 秒没回应"
    except (OSError, subprocess.SubprocessError) as exc:
        log.warning("调用计划任务命令失败（%s）：%s", " ".join(args[:2]), exc)
        return None, "计划任务命令没能运行"


def _launch() -> tuple[bool, str]:
    """Start OK-WW's FarmEchoTask on the interactive desktop."""
    root = okww_root()
    py = root / "data" / "apps" / "ok-ww" / "python" / "pythonw.exe"
    main = root.joinpath(*_WORKING, "main.py")
    if not py.is_file() or not main.is_file():
        return False, f"找不到 OK-WW 的程序（{py} / {main}）"
    # `start ""` and nothing else: the .bat must hand OK-WW off and end immediately.
    # A .bat that waited on pythonw would keep cmd.exe's console window open over the
    # game, and OK-WW, which screenshots the game window, would read the console
    # instead (every teleport then fails). pythonw.exe has no console of its own, so
    # once the .bat exits nothing covers the game.
    atomic_write_text(
        Path(BAT),
        f'@echo off\r\ncd /d "{main.parent}"\r\n'
        f'start "" "{py}" "{main}" -t {OKWW_TASK_INDEX} -e\r\n',
    )
    _, del_err = _run_schtasks(["/delete", "/tn", TASK_NAME, "/f"])
    if del_err:
        log.warning("开刷声骸：删旧计划任务失败（%s），继续重建", del_err)
    mk, mk_err = _run_schtasks(["/create", "/tn", TASK_NAME, "/tr", BAT, "/sc", "once",
                                "/st", "00:00", "/ru", "Administrator", "/it", "/f"])
    if mk is None:
        return False, f"建计划任务失败：{mk_err}"
    if mk.returncode != 0:
        why = _decode_cli(getattr(mk, "stderr", None)) or _decode_cli(getattr(mk, "stdout", None))
        return False, f"建计划任务失败：{why[:120]}"
    run, run_err = _run_schtasks(["/run", "/tn", TASK_NAME])
    if run is None:
        return False, f"启动计划任务失败：{run_err}"
    if run.returncode != 0:
        why = _decode_cli(getattr(run, "stderr", None)) or _decode_cli(getattr(run, "stdout", None))
        return False, f"启动计划任务失败：{why[:120]}"
    return True, ""


def _set_no_claim(on: bool) -> None:
    """Turn the do-not-claim marker on or off. Never raises: a farm must still stop
    even when the marker cannot be removed, and the removal is reported instead."""
    try:
        if on:
            atomic_write_text(Path(NO_CLAIM), "farming 4c echoes, do not spend waveplates\n")
        else:
            Path(NO_CLAIM).unlink(missing_ok=True)
    except OSError:
        log.warning("不领奖标记文件 %s 写不动（on=%s）", NO_CLAIM, on)


def no_claim_on() -> bool:
    return Path(NO_CLAIM).exists()


# What counts as the farm getting somewhere. A wedged game still produces plenty of
# log lines - window-size changes, update checks, feature loads - so 「the log is
# moving」 is not the same as 「the farm is moving」: a game hung on a loading screen
# keeps the log scrolling.
# Each entry is a sentence OK-WW v3.7.4 or the overrides write today:
#   farm echo / enter combat       a lap picked up / fought (FarmEchoTask.py:188-200,
#                                  combat/CombatCheck.py:181)
#   teleport_to_boss prepared as   back in the realm (FarmEchoTask.py:271)
#   限时提前开放：确认后直接进场       the early-open entry put us in the arena (overrides)
#   刷声骸模式：复活成功               revived and farming on (overrides)
# Not the bare 「刷声骸模式」 prefix: its other sentences are 「not recognised, not
# clicking」, which is the farm stuck, not moving.
PROGRESS = ("farm echo", "enter combat", "teleport_to_boss prepared as",
            "限时提前开放：确认后直接进场", "刷声骸模式：复活成功")
_TAIL_BYTES = 300_000
# How many rotated OK-WW logs quiet_minutes may read past the newest one (one day each).
_OLDER_FILES = 2


def _is_progress_line(line: str) -> bool:
    """判断单行 OK-WW 日志是否属于刷声骸真实进展行（支持 zh_CN/英文双语，免疫 ERROR 堆栈误算进展）。"""
    from ark_relay.features import outcome  # noqa: PLC0415 - avoids an import cycle
    # 含中文字符时先走安全行级中→英归一化（ERROR/堆栈/OCR 原文不会被洗成进展词）
    norm = outcome.normalize_okww_log(line) if not line.isascii() else line
    return any(k in norm for k in PROGRESS)


def _line_time(line: str) -> "datetime | None":
    """The timestamp an OK-WW log line starts with (「2026-09-07 10:06:52,779 INFO …」)."""
    try:
        return datetime.strptime(line[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=SERVER_TZ)
    except ValueError:
        return None


_LOG_READ_WARNED: set[str] = set()


def _warn_log_read(key: str, msg: str, *args) -> None:
    if key not in _LOG_READ_WARNED:
        _LOG_READ_WARNED.add(key)
        log.warning(msg, *args, exc_info=True)


def quiet_minutes(now: datetime | None = None, since: "datetime | None" = None) -> "float | None":
    """Minutes since the farm last got anywhere. None when there is no log to read,
    or nothing to measure from.

    Measured from the newest line that says something actually happened, not from
    the file's mtime: a stuck game is noisy, and noise is not progress.

    `since` is the floor of the silence window (the current stall episode's `stalled_since`,
    else the run record's `restarted` or `started`).
    When the tail holds no progress line since then, the farm has got nowhere since
    at least then, so the quiet time is measured from it. The file's mtime cannot stand
    in: a game stuck in a retry loop logs 20-39 KB a minute, so the 300 KB tail spans
    only 8-35 minutes and the file is always fresh - quiet read about 0 and neither
    the restart nor the stall stop ever fired. Without `since`, the first timestamp
    in the tail is the floor (no progress at least since then).
    """
    from ark_relay.features.weeklyboss import _okww_log  # noqa: PLC0415 - avoids an import cycle
    f = _okww_log()
    if not f:
        return None
    now = (now or datetime.now(tz=SERVER_TZ)).astimezone(SERVER_TZ)
    last = None
    first = None
    # OK-WW starts a new ok-script.log at midnight and renames the old one
    # (ok-script.2026-11-19.log). Reading the newest file alone, two seconds after the
    # 2026-11-20 00:00:00 switch the new file had no progress line yet, the floor fell
    # back to the launch (22:57) and a farm fighting normally was relaunched as
    # 「OK-WW 停了 63 分钟」 (00:00:02, group alarm #185); the old file's last progress was
    # 23:58:54. So while a whole file holds no progress line, the next older one is read,
    # newest first: only files written since `since`, and only after a file read whole
    # (one cut at _TAIL_BYTES has unread lines before its tail, so its tail's first line
    # stays the floor, as before).
    # Only the newest file's own rotations (ok-script.log -> ok-script.2026-11-19.log): another
    # log in the folder must not take a rotated one's place among the _OLDER_FILES read (blind
    # review 2026-11-20). One file that cannot be looked at is skipped, never the list.
    same = re.compile(re.escape(f.stem) + r"\.\d{4}-\d{2}-\d{2}" + re.escape(f.suffix) + "$")
    older = []
    for q in f.parent.iterdir() if f.parent.is_dir() else ():
        if q == f or not same.match(q.name):
            continue
        try:
            older.append((q.stat().st_mtime, q.name, q))
        except OSError:
            continue
    older = [q for _m, _n, q in sorted(older, reverse=True)]
    for q in [f, *older[:_OLDER_FILES]]:
        if q is not f and since is not None:
            try:
                if q.stat().st_mtime < since.timestamp():
                    break
            except OSError:
                continue
        try:
            # The size from the open handle, not a stat before it: at the switch the name can
            # be a new, empty file by the time it is opened.
            with q.open("rb") as fh:
                size = fh.seek(0, os.SEEK_END)
                fh.seek(max(0, size - _TAIL_BYTES))
                tail = fh.read().decode("utf-8", "replace")
        except OSError:
            log.debug("刷声骸：读取 OK-WW 日志失败（%s）", q, exc_info=True)
            _warn_log_read(f"quiet:{q}", "刷声骸：读取 OK-WW 日志失败，停滞监控暂时失明")
            if q is f:
                return None
            continue
        _LOG_READ_WARNED.discard(f"quiet:{q}")
        for line in tail.splitlines():
            at = _line_time(line)
            if at is None:
                continue
            first = at if first is None or at < first else first
            if _is_progress_line(line) and (last is None or at > last):
                last = at
        if last is not None or size > _TAIL_BYTES:
            break
    if last is None:
        # Nothing in the whole tail: either the run just started (tick already skips
        # a run that young) or it has been stuck for longer than the tail covers.
        last = since or first
        if last is None:
            return None
    elif since is not None and last < since:
        last = since
    return (now - last).total_seconds() / 60.0


def progress_since(started: "datetime | None") -> "int | None":
    """How many progress lines (PROGRESS) OK-WW logged since `started`; None when
    that cannot be told (no start time, no log, unreadable). Every log file in the
    folder written since the start is read, so a night that crosses OK-WW's log
    rotation is counted whole."""
    lines = _lines_since(started)
    if lines is None:
        return None
    return sum(1 for _at, line in lines if _is_progress_line(line))


def _lines_since(started: "datetime | None", only: str = "") -> "list[tuple[datetime, str]] | None":
    """(time, line) of every OK-WW log line since `started`, oldest first, from every
    log file written since then; None when that cannot be read. `only`: just the lines
    holding it (looked for before any timestamp is parsed - a night's log is big)."""
    from ark_relay.features.weeklyboss import _okww_log  # noqa: PLC0415 - avoids an import cycle
    f = _okww_log()
    if started is None or not f:
        return None
    # The newest file and its own rotations only, as quiet_minutes reads them.
    same = re.compile(re.escape(f.stem) + r"\.\d{4}-\d{2}-\d{2}" + re.escape(f.suffix) + "$")
    try:
        files = {f} | {q for q in f.parent.glob("*.log*")
                       if same.match(q.name) and q.is_file() and q.stat().st_mtime >= started.timestamp()}
        out = []
        for q in files:
            for line in q.read_text(encoding="utf-8", errors="replace").splitlines():
                if only and only not in line:
                    continue
                at = _line_time(line)
                if at is not None and at >= started:
                    out.append((at, line))
        out.sort(key=lambda x: x[0])
        _LOG_READ_WARNED.discard(f"lines:{f}")
        return out
    except OSError:
        log.debug("刷声骸：读取 OK-WW 进展/掉落日志失败（%s）", f, exc_info=True)
        _warn_log_read(f"lines:{f}", "刷声骸：读取 OK-WW 进展与掉落日志失败")
        return None


# Farming by main stat (2026-11-20, the owner: 「收工要确认真的刷到」, not by time or by
# what probability says). The overlay logs one 「刷声骸掉落：stat=<stat|unknown> …」 line per
# echo picked up (okww_files/parts/weekly_boss.py.txt, _echo_drop_stat); these are counted.
# The same six stats as the overlay's ECHO_STATS (test_okww checks the two match).
ECHO_STATS = ("暴击伤害", "暴击", "治疗效果加成", "攻击", "生命", "防御")
# The 3.x sonata sets the overlay tells apart by the toast's badge (its ECHO_SET_BADGES keys).
# A boss drops more than one (千傀重楼: 茜染怀想之花 and 羽落空尘之歌, about half each), so a
# target may name one; then only that set counts and an unread badge never does.
ECHO_SETS = ("长路启航之星", "斑驳粉饰之沫", "听唤语义之愿", "雪落无声之愿", "剪心辑梦之影", "羽落空尘之歌",
             "清邪荡煞之心", "冥途夜行之灯", "衔梦照世之心", "镜影流电之瞬", "茜染怀想之花")
DROP_LINE = "刷声骸掉落："
_DROP = re.compile(r"刷声骸掉落：stat=(\S+)(?: set=(\S+))?")
MAX_TARGET = 500


def drops_since(started: "datetime | None") -> "dict | None":
    """{"总捡": all echoes picked up, "未读出": those whose stat was not read, "套装未读出":
    those with a stat but no set read, <stat>: n, "套装": {(stat, set): n}} since `started`,
    from the overlay's drop lines; None when the log cannot be read. Only this farm's
    lines: an earlier farm tonight, or the bag, is not in it."""
    lines = _lines_since(started, only=DROP_LINE)
    if lines is None:
        return None
    out: dict = {"总捡": 0, "未读出": 0, "套装未读出": 0, "套装": {}}
    for _at, line in lines:
        m = _DROP.search(line)
        if not m:
            continue
        out["总捡"] += 1
        stat, sonata = m.group(1), m.group(2) or "unknown"
        if stat not in ECHO_STATS:
            out["未读出"] += 1
            continue
        out[stat] = out.get(stat, 0) + 1
        if sonata in ECHO_SETS:
            out["套装"][(stat, sonata)] = out["套装"].get((stat, sonata), 0) + 1
        else:
            out["套装未读出"] += 1
    return out


def hits(drops: "dict | None", stat: str, sonata: str = "") -> int:
    """How many of `drops` count toward the target: the stat, and the set when one is named."""
    if not drops:
        return 0
    return drops["套装"].get((stat, sonata), 0) if sonata else drops.get(stat, 0)


# The share of pickups expected to hit before any are seen: one stat in six, and one set in
# two (the bosses drop two), as ETA_PRIOR pickups' worth of evidence.
ETA_PRIOR = 12


def eta_minutes(drops: "dict | None", stat: str, sonata: str, target: int,
                minutes: float) -> "int | None":
    """For the phone only - never a reason to stop (the owner, 2026-11-20: a time from a
    probability is not 「完成」): about how many more minutes at this farm's pace.

    Pickups per minute from this farm; the share of them that hit from this farm too, pulled
    toward 1/6 (1/12 with a set) by ETA_PRIOR pickups, so one early hit or miss does not swing
    it by hours. None before the first pickup."""
    if not drops or minutes <= 0 or not drops.get("总捡"):
        return None
    total = drops["总捡"]
    got = hits(drops, stat, sonata)
    left = max(0, target - got)
    prior = 1 / 6 / (2 if sonata else 1)
    share = (got + prior * ETA_PRIOR) / (total + ETA_PRIOR)
    return round(left / share * minutes / total)


def unread(drops: "dict | None", sonata: str = "") -> int:
    """Drops that might have been the target but could not be read: no stat, or (a set
    named) no set."""
    if not drops:
        return 0
    return drops["未读出"] + (drops["套装未读出"] if sonata else 0)


_BOSS_STRING = re.compile(r"FarmEchoTask:boss_string is \[(.*)\]")
_BOSS_BOX = re.compile(r"^L[Vv]\.?\s*(\d{1,3})\.?\s*(.*?)_\d+(?:\.\d+)?$")


def level_since(started: "datetime | None") -> "tuple[str, str] | None":
    """(level, boss name as read) from the newest boss_string line since `started`
    that holds a level; None when none was read (or the log cannot be read)."""
    found = None
    for _at, line in _lines_since(started) or []:
        m = _BOSS_STRING.search(line)
        if not m:
            continue
        for box in m.group(1).split(", "):
            b = _BOSS_BOX.match(box.strip())
            if b:
                found = (b.group(1), b.group(2).strip())
                break
    return found


# What 「收工」 has to leave behind: nothing of OK-WW's and nothing of the game's.
GAME_PROCS = ("ok-ww.exe", "Wuthering Waves.exe",
              "Client-Win64-Shipping.exe", "KRSDKExternal.exe")
STOP_BAT = programdata_path("ark-okww-stop.bat")
STOP_TASK = "ark-okww-stop"


# What game_alive names when tasklist itself fails: not a process name, so nothing
# is ever killed by it, and never [] - an unreadable list is not a clean desktop
# (the way preupdate_okww._okww_left names an unreadable launcher list).
UNREADABLE = "鸣潮（读不到正在运行的程序列表，查不到它还开没开着）"


# What game_alive names when OK-WW's python processes cannot be listed.
UNREADABLE_SCRIPT = "OK-WW 脚本（查不到它还开没开着）"


# What game_alive names for OK-WW's python while it runs - once, however many there
# are; the owner reads this, so no program file name and no process number.
OKWW_SCRIPT = "OK-WW 脚本"


def game_alive(timeout: "float | None" = None) -> "list[str]":
    """检查鸣潮游戏本体与 OK-WW Python 脚本是否仍在运行，仅全部确认关净时返回 []。

    游戏进程走 Win32 原生 winproc.any_running（零 tasklist 子进程、无 25 字符截断，
    读不到返回 [UNREADABLE] 绝不误报已收工）；OK-WW 以 pythonw.exe 运行，仍通过
    preupdate.okww_python_pids 按命令行精准识别。
    """
    state, matched = winproc.any_running(GAME_PROCS)
    if state is winproc.ProcState.UNKNOWN:
        log.info("读不到正在运行的程序列表（UNKNOWN），游戏算作没确认关掉")
        return [UNREADABLE]
    from ark_relay.features.preupdate import okww_python_pids  # noqa: PLC0415 - preupdate_okww imports this module
    pids = okww_python_pids(timeout)
    script = [UNREADABLE_SCRIPT] if pids is None else [OKWW_SCRIPT] if pids else []
    return [n for n in GAME_PROCS if n in matched] + script


STOP_SCRIPT_SECONDS = 15


def stop_okww_script(sleep=time.sleep, clock=time.monotonic) -> str:
    """Stop only OK-WW's python (the script), leaving the game up. '' once none is
    left; "running" when one is still listed at the end; "unreadable" when the list
    could not be read twice in a row.

    Before a relaunch: `_launch` starts a new `pythonw main.py -t 2 -e`, and an old
    one still alive would drive the same game alongside it. Every PowerShell call
    gets only the time left of STOP_SCRIPT_SECONDS (at least one second), so the
    step ends in about that long whatever pwsh does."""
    from ark_relay.features.preupdate import _stop_okww_python, okww_python_pids  # noqa: PLC0415
    end = clock() + STOP_SCRIPT_SECONDS

    def left() -> float:
        return max(1.0, end - clock())

    _stop_okww_python(timeout=left())
    misses = 0
    while True:
        pids = okww_python_pids(timeout=left())
        if pids == []:
            return ""
        if pids is None:
            misses += 1
            if misses >= 2:
                return "unreadable"
            continue            # an unreadable list is asked again at once, once
        misses = 0
        if clock() >= end:
            return "running"
        sleep(1)


def _kill_on_desktop(pids=()) -> None:
    """Kill the game from the interactive desktop instead of from session 0.

    The relay is a service in session 0, and `taskkill /F /IM` fired from there does
    not reach the game - it runs under the anti-cheat, in the logged-in session. So
    the kill goes out the same door the launch does: a .bat run by a scheduled task
    in the interactive session.

    `pids`: processes to stop by PID as well - the Kuro launcher, whose names
    (launcher.exe / launcher_main.exe) are too common to kill by name.
    """
    lines = [f'taskkill /F /IM "{n}"' for n in GAME_PROCS]
    lines += [f"taskkill /F /PID {int(p)}" for p in pids]
    try:
        atomic_write_text(Path(STOP_BAT), "@echo off\r\n" + "\r\n".join(lines) + "\r\n")
    except OSError:
        log.warning("收工：写不出 %s，没法从桌面那边关游戏", STOP_BAT)
        return
    _, del_err = _run_schtasks(["/delete", "/tn", STOP_TASK, "/f"])
    if del_err:
        log.warning("收工：删旧的关游戏计划任务失败（%s），继续重建", del_err)
    mk, mk_err = _run_schtasks(["/create", "/tn", STOP_TASK, "/tr", STOP_BAT, "/sc", "once",
                                "/st", "00:00", "/ru", "Administrator", "/it", "/f"])
    if mk is None:
        log.warning("收工：建不了关游戏的计划任务（%s）", mk_err)
        return
    if mk.returncode != 0:
        why = _decode_cli(getattr(mk, "stderr", None)) or _decode_cli(getattr(mk, "stdout", None))
        log.warning("收工：建不了关游戏的计划任务%s", f"：{why[:120]}" if why else "")
        return
    run, run_err = _run_schtasks(["/run", "/tn", STOP_TASK])
    if run is None:
        log.warning("收工：启动关游戏的计划任务失败（%s）", run_err)
    elif run.returncode != 0:
        why = _decode_cli(getattr(run, "stderr", None)) or _decode_cli(getattr(run, "stdout", None))
        log.warning("收工：启动关游戏的计划任务失败%s", f"：{why[:120]}" if why else "")


STOP_OKWW_SECONDS = 60


def stop_okww(sleep=time.sleep, clock=time.monotonic) -> str:
    """End the farm and the game. '' when the desktop really is clean, otherwise a
    line saying what is still up - saying 「已收工」 over a running game is a lie.

    Bounded by STOP_OKWW_SECONDS: each PowerShell call gets only the time left (at
    least one second), and the looks stop when it runs out. Out of time without a
    clean look, the line says the game or the script may still be up. The taskkill
    / tasklist / schtasks calls keep their own guards and are not cut short.
    """
    end = clock() + STOP_OKWW_SECONDS

    def left() -> float:
        return max(1.0, end - clock())

    _, end_err = _run_schtasks(["/end", "/tn", TASK_NAME])
    if end_err:
        log.warning("收工：结束刷声骸计划任务失败（%s），继续停进程", end_err)
    from ark_relay.features.preupdate import _okww_quiesce, okww_python_pids  # noqa: PLC0415
    _okww_quiesce(sleep=sleep, left=left)
    still = game_alive(left())
    if not still:
        return ""
    _kill_on_desktop(pids=okww_python_pids(left()) or ())
    for _ in range(10):
        if clock() >= end:
            return texts.echo_farm_stop_unconfirmed(still)
        still = game_alive(left())
        if not still:
            return ""
        sleep(1)
    return texts.echo_farm_game_left(still)


# Every field start() changes; all of them have to read back after the farm.
RESTORE_KEYS = ("Teleport to Boss", "Boss Level", "Repeat Farm Count",
                "Which Boss Challenge to Teleport", "Which Weekly Boss to Teleport")


def _truth(cfg, working: Path) -> "dict | None":
    """What FarmEchoTask.json should look like after the farm: the AUTO-MAS master ONLY.

    绝不退回脏 working/configs/FarmEchoTask.json 顶包：working 可能残留上一趟声骸的 100000 次设置，
    母本读不到或损坏时必须返回 None 让 start() 拒绝开刷，避免污染周本配置。
    """
    from ark_relay.core.config import master_config_dir  # noqa: PLC0415
    d = master_config_dir(getattr(cfg, "automas_dir", None), "DailyTask.json")
    master = (d / "FarmEchoTask.json") if d else None
    if not master or not master.is_file():
        log.debug("刷声骸：找不到 AUTO-MAS 母本 FarmEchoTask.json（master=%s），拒绝拿 working 顶包", master)
        log.warning("刷声骸：找不到 AUTO-MAS 刷声骸母本配置，拒绝拿运行目录临时文件顶包")
        return None
    try:
        data = json.loads(master.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError(f"not dict: {type(data).__name__}")
        return data
    except (OSError, ValueError):
        log.debug("刷声骸：母本 %s 读不出来或损坏，拒绝拿 working 顶包", master, exc_info=True)
        log.warning("刷声骸：AUTO-MAS 刷声骸母本配置读不出来或损坏，拒绝拿运行目录临时文件顶包", exc_info=True)
        return None


def start(cfg, boss: int, until_hhmm: str, name: str = "",
          now: datetime | None = None, sent: datetime | None = None,
          weekly: bool = False, target_stat: str = "", target_count=0,
          target_set: str = "") -> tuple[bool, str]:
    """Point OK-WW at one overworld boss and farm it until `until_hhmm`.

`target_stat` / `target_count` (2026-11-20): farm until this farm has picked up
    `target_count` echoes whose main stat read as `target_stat` (drops_since); then
    `until_hhmm` is only the backstop, and reaching it first is said as 「目标未满」.
    0 (the default) is the old way: farm until the time. `target_set` ('' = any set): only
    echoes of that sonata set count.

`now` pins the clock in tests.

`sent` is when the phone sent the order. A press made while the machine was off
    waits in the mailbox until the next boot; read against the boot time, 「刷到
    08:30」 sent at 22:00 and acted on at 08:45 would roll to the next day's 08:30.
    So the deadline is resolved against `sent`, and an order whose deadline passed
    before it could be acted on is refused, as skip_today refuses a day already gone.
    """
    # Only a whole number (or its digits as text) or nothing: True would be 1, 3.9 would be 3,
    # and [] or False would quietly mean 「by time」.
    if target_count is None or target_count == "":
        target_count = 0
    elif isinstance(target_count, str) and target_count.strip().isascii() and target_count.strip().isdigit():
        target_count = int(target_count.strip())
    elif type(target_count) is not int:
        return False, f"「刷几个」要是整数，收到 {target_count!r}"
    target_stat = str(target_stat or "").strip()
    target_set = str(target_set or "").strip()
    if target_count:
        if not 1 <= target_count <= MAX_TARGET:
            return False, f"「刷几个」超出范围：{target_count}（1 到 {MAX_TARGET}）"
        if target_stat not in ECHO_STATS:
            return False, f"主词条不认识：{target_stat!r}（只认 {'、'.join(ECHO_STATS)}）"
        if target_set and target_set not in ECHO_SETS:
            return False, f"套装不认识：{target_set!r}（只认 {'、'.join(ECHO_SETS)}，或不限套装）"
    elif target_stat or target_set:
        return False, f"给了主词条或套装（{target_set}{target_stat}）却没给刷几个，没有开刷"
    path = _cfg_path(getattr(cfg, "okww_dir", None) or os.environ.get("ARK_OKWW_DIR"))
    if not path or not path.is_file():
        return False, "找不到 OK-WW 的 FarmEchoTask 配置"
    try:
        boss = int(boss)
    except (TypeError, ValueError):
        return False, f"「第几个」要是数字，收到 {boss!r}"
    # The weekly boss as the daily's weekly step writes it: same teleport mode, index
    # key and 1..9 range. The level is not: farming claims no reward (the no-claim
    # marker below), and the 4C echo a weekly boss drops is the same at 80 as at 90
    # with less HP to chew through (user, 2026-11-19 17:16: 「能选等级的，就选80级」).
    # So both kinds farm at FARM_LEVEL; only the daily's reward claim
    # (weeklyboss.py) stays at its MAX_LEVEL 90, where the level sets the reward tier.
    from ark_relay.features.weeklyboss import WEEKLY, WEEKLY_BOSSES  # noqa: PLC0415
    top = WEEKLY_BOSSES if weekly else BOSSES
    if not 1 <= boss <= top:
        return False, f"「第几个」超出范围：{boss}（OK-WW 的列表只有 1 到 {top}）"
    until = resolve_until(until_hhmm, sent or now)
    if until is None:
        return False, f"结束时刻看不懂：{until_hhmm!r}（要 08:30 这种）"
    at = (now or datetime.now(tz=SERVER_TZ)).astimezone(SERVER_TZ)
    if sent is not None and until <= at:
        return False, (f"这条「刷到 {until:%H:%M}」是 {sent.astimezone(SERVER_TZ):%m-%d %H:%M} 发的，"
                       f"机器 {at:%m-%d %H:%M} 才收到，那时已经过了 {until:%H:%M}，没有开刷。"
                       "要刷就再按一次")
    running = current(cfg.state_dir)
    if running:
        r_until = _stamp(running.get("until"))
        return False, (f"已经在刷{running.get('name') or ''}了，刷到 "
                       f"{user_clock(r_until, at) if r_until else running.get('until')}。"
                       "要换目标先停掉现在这一趟")

    saved = _truth(cfg, path)
    if saved is None:
        return False, "读不到 AUTO-MAS 母本的 FarmEchoTask 配置，拒绝拿工作目录顶包，没有开刷"
    which = "Which Weekly Boss to Teleport" if weekly else "Which Boss Challenge to Teleport"
    back = _write_cfg(path, {"Teleport to Boss": WEEKLY if weekly else "Boss Challenge",
                             which: boss,
                             "Boss Level": FARM_LEVEL,
                             "Repeat Farm Count": BIG_COUNT})
    wrote = {"Teleport to Boss": WEEKLY if weekly else "Boss Challenge", which: boss,
             "Boss Level": FARM_LEVEL, "Repeat Farm Count": BIG_COUNT}
    if any(back.get(k) != v for k, v in wrote.items()):
        atomic_write_text(path, json.dumps(saved, ensure_ascii=False, indent=1))
        return False, "写进去之后读出来和写的不一样，设置已改回，没有开跑"

    _set_no_claim(True)
    ok, why = _launch()
    if not ok:
        _set_no_claim(False)
        atomic_write_text(path, json.dumps(saved, ensure_ascii=False, indent=1))
        return False, f"{why}；配置已还原"

    begun = (now or datetime.now(tz=SERVER_TZ)).astimezone(SERVER_TZ)
    st = _store(cfg.state_dir)
    st.pop("queues", "echo_farm_closing")
    st.set("queues", "echo_farm", {
        "boss": boss, "name": name or f"第 {boss} 个", "weekly": weekly,
        "until": until.strftime("%Y-%m-%d %H:%M"),
        "started": begun.strftime("%Y-%m-%d %H:%M"),
        "started_s": begun.strftime("%Y-%m-%d %H:%M:%S"),       # the same moment, to the second
        "saved": saved,
        **({"target_stat": target_stat, "target_count": target_count, "target_set": target_set}
           if target_count else {}),
    })
    if target_count:
        want = f"{target_set}·{target_stat}" if target_set else target_stat
        return True, (f"开始刷{name or f'第 {boss} 个'}，「{want}」捡满 {target_count} 个才收工"
                      f"（只数这一趟捡到的），没捡够最晚也在 {user_clock(until, at)} 停下")
    return True, f"开始刷{name or f'第 {boss} 个'}，刷到 {user_clock(until, at)} 为止"


def user_clock(t: datetime, now: "datetime | None" = None) -> str:
    """A moment as the owner's phone shows it: "HH:MM" on its clock (USER_TZ), with "明天 " in
    front when it is tomorrow there. The receipts reach the App, where every other time is the
    phone's (App review 10-14: 「刷到 12:20 为止（机器时间）」 sat beside a 12:54 receipt time)."""
    t = t.astimezone(USER_TZ)
    today = (now or datetime.now(tz=SERVER_TZ)).astimezone(USER_TZ).date()
    return f"{t:%H:%M}" if t.date() == today else (f"明天 {t:%H:%M}" if t.date() == today + timedelta(days=1)
                                                 else f"{t:%m-%d %H:%M}")


def retime(cfg, until_hhmm: str, now: datetime | None = None) -> tuple[bool, str]:
    """Move a running farm's finishing time, earlier or later."""
    rec = current(cfg.state_dir)
    if not rec:
        return False, "现在没有在刷声骸，没有可改的时刻"
    until = resolve_until(until_hhmm, now)
    if until is None:
        return False, f"结束时刻看不懂：{until_hhmm!r}（要 21:00 这种）"
    now = (now or datetime.now(tz=SERVER_TZ)).astimezone(SERVER_TZ)
    was = rec.get("until")
    rec["until"] = until.strftime("%Y-%m-%d %H:%M")
    _store(cfg.state_dir).set("queues", "echo_farm", rec)
    # A time already past rolls to tomorrow, exactly as it does when a farm is
    # started - one rule, not two. Stopping now is what the 收工 button is for.
    mins = int((until - now).total_seconds() // 60)
    old = _stamp(was)
    return True, (f"刷{rec.get('name') or '声骸'}的收工时刻从 {user_clock(old, now) if old else str(was)[11:]} 改成 "
                  f"{user_clock(until, now)}（还剩 {mins // 60} 小时 {mins % 60} 分）")


# Wrap-up lines of a stop by hand (finish(): the phone's stop-farm order, the red button)
# that say something went wrong, waiting for the phone channel to push them to the
# group (push_manual_trouble) - those callers have no notifier of their own.
MANUAL_TROUBLE: list[str] = []


def finish(cfg, why: str) -> str:
    """Stop the farm and put the config back. '' when nothing was running."""
    note, failed = _finish(cfg, why)
    if failed:
        # 立即记 WARNING 走 errwatch 直推，不再仅依赖纯内存 MANUAL_TROUBLE（防崩溃丢告警）
        log.warning("刷声骸手动收工异常：%s", note)
        MANUAL_TROUBLE.append(note)
    return note


def push_wrapup(notifier, note: str, failed: bool):
    """Push one wrap-up line: one that went wrong is a group alarm, a clean one info."""
    if failed:
        return notifier.send(texts.ECHO_FARM_TROUBLE, note, alert=True)
    return notifier.send(texts.ECHO_FARM_DONE, note)


def push_manual_trouble(notifier) -> None:
    """Push every queued failed wrap-up of a stop by hand (MANUAL_TROUBLE) to the group,
    the same alarm as at the deadline. A clean one stays on the phone receipt."""
    while MANUAL_TROUBLE:
        push_wrapup(notifier, MANUAL_TROUBLE.pop(0), True)


_UNREAD = object()


def _finish(cfg, why: str, failed: bool = False, judge_progress: bool = False,
            drops=_UNREAD) -> "tuple[str, bool]":
    """finish(), and whether its line says something went wrong: `failed` (the farm was
    stopped by a fault: the caller says so), the game left open, the no-claim marker left,
    the boss setting not put back, the config not found.

    The line says how many progress lines OK-WW logged since the start.
    `judge_progress` (the deadline): none, or a count that cannot be read, is a
    failure too - a night that farmed nothing used to end as a clean 「到点了」.
    A stop by hand is not judged on it: it may come minutes after the start."""
    rec = current(cfg.state_dir)
    if not rec:
        return "", False
    laps = progress_since(_started_at(rec))
    level = level_since(_started_at(rec))
    note = stop_okww() or ""
    _set_no_claim(False)
    note += "" if not no_claim_on() else texts.echo_farm_no_claim_left(NO_CLAIM)
    path = _cfg_path(getattr(cfg, "okww_dir", None) or os.environ.get("ARK_OKWW_DIR"))
    saved = rec.get("saved")
    if path and path.is_file():
        fresh = _truth(cfg, path)
        if isinstance(fresh, dict) and fresh.get("Repeat Farm Count") != BIG_COUNT:
            saved = fresh
        elif fresh is None:
            log.warning("收工时母本读不出来，用开刷时记下的那份还原")
    if path and path.is_file() and isinstance(saved, dict):
        try:
            atomic_write_text(path, json.dumps(saved, ensure_ascii=False, indent=1))
            back = json.loads(path.read_text(encoding="utf-8"))
            if any(back.get(k) != saved.get(k) for k in RESTORE_KEYS):
                note += texts.echo_farm_boss_not_back(True)
        except OSError:
            note += texts.echo_farm_boss_not_back(False)
    else:
        note += "；**找不到配置文件，没能还原**"
    end = datetime.now(tz=SERVER_TZ)
    st = _store(cfg.state_dir)
    st.pop("queues", "echo_farm")
    if note:
        # 进程未关净或配置未还原：先清掉已过期的 echo_farm 主键（绝不留给 current()/关机/闹钟 1 秒空转），
        # 改存独立键 queues.echo_farm_closing，按 retry_at +300s 温和重试至上限后报警放手。
        st.set("queues", "echo_farm_closing", {
            "saved": saved,
            "name": rec.get("name") or "",
            "close_error": note,
            "retry_at": (end + timedelta(seconds=CLOSE_RETRY_SECONDS)).isoformat(),
            "retries": 0,
        })
    else:
        st.pop("queues", "echo_farm_closing")
    # 「从 12:54 刷到 12:57」 on the phone's clock; no 「配置已还原」 (the App's reader acts on
    # nothing there: a failure to put things back is still said, in bold, by `note`)
    begun = _started_at(rec)
    span = f"从 {user_clock(begun, end)} 刷到 {user_clock(end, end)}" if begun else f"{rec.get('started') or '?'} 开始"
    tries = int(rec.get("restarts") or 0)
    again = f"，中途角色阵亡重开了 {tries} 次" if tries else ""
    if judge_progress and not laps:
        failed = True
    name = rec.get("name") or ""
    if drops is _UNREAD:
        drops = drops_since(begun) if rec.get("target_count") else None
    picked = (texts.echo_farm_drops(drops, rec.get("target_stat") or "", rec.get("target_set") or "")
              if rec.get("target_count") else "")
    return (f"刷{name}{texts.echo_farm_level(level, name)}结束（{why}），{span}{again}，{texts.echo_farm_progress(laps)}"
            f"{picked}{note}", failed or bool(note))


def tick(cfg, now: datetime | None = None) -> str:
    """Called every engine tick. Returns a line to push when the farm just ended."""
    return tick_result(cfg, now)[0]


def _retry_recover_closing(cfg, rec: dict, now: datetime) -> None:
    """后台温和重试收尾未成功的收工（按 retry_at 每 5 分钟一次，满 MAX_CLOSE_RETRIES 次报警放手）。"""
    retry_iso = rec.get("retry_at")
    if retry_iso:
        try:
            due = datetime.fromisoformat(str(retry_iso))
            if due.tzinfo is None:
                due = due.replace(tzinfo=SERVER_TZ)
            if now < due:
                return
        except ValueError:
            pass
    note = stop_okww() or ""
    _set_no_claim(False)
    if no_claim_on():
        note += texts.echo_farm_no_claim_left(NO_CLAIM)
    path = _cfg_path(getattr(cfg, "okww_dir", None) or os.environ.get("ARK_OKWW_DIR"))
    saved = rec.get("saved")
    if path and path.is_file() and isinstance(saved, dict):
        try:
            atomic_write_text(path, json.dumps(saved, ensure_ascii=False, indent=1))
            back = json.loads(path.read_text(encoding="utf-8"))
            if any(back.get(k) != saved.get(k) for k in RESTORE_KEYS):
                note += texts.echo_farm_boss_not_back(True)
        except OSError:
            note += texts.echo_farm_boss_not_back(False)
    else:
        note += "；**找不到配置文件，没能还原**"
    st = _store(cfg.state_dir)
    if not note:
        st.pop("queues", "echo_farm_closing")
        log.info("刷声骸：此前收工未彻底清理的状态现已全部恢复并还原配置")
        return
    retries = int(rec.get("retries") or 0) + 1
    if retries >= MAX_CLOSE_RETRIES:
        st.pop("queues", "echo_farm_closing")
        log.debug("刷声骸：收工失败连续重试 %d 次仍未恢复，放弃继续重试（%s）", retries, note)
        log.warning("刷声骸：收工失败后连续重试 %d 次仍未能清理恢复，已停止自动重试", retries)
        return
    rec["retries"] = retries
    rec["close_error"] = note
    rec["retry_at"] = (now + timedelta(seconds=CLOSE_RETRY_SECONDS)).isoformat()
    st.set("queues", "echo_farm_closing", rec)


def tick_result(cfg, now: datetime | None = None) -> "tuple[str, bool]":
    """tick(), and whether the wrap-up line says something went wrong (_finish): the
    engine pushes such a line to the group, a clean one to Server酱."""
    now = (now or datetime.now(tz=SERVER_TZ)).astimezone(SERVER_TZ)
    if closing := closing_pending(cfg.state_dir):
        _retry_recover_closing(cfg, closing, now)
    rec = current(cfg.state_dir)
    if not rec:
        return "", False
    until = deadline_of(rec)
    if until is None:
        return _finish(cfg, "结束时刻读不出来，为安全起见停掉", failed=True)
    target = rec.get("target_count") if type(rec.get("target_count")) is int else 0
    if target > 0:
        # By main stat: done only when the count read off the toasts reaches the target.
        # Never by time or by an estimate (the owner, 2026-11-20: 「你拿一个概率的事件说任务
        # 已完成」); the deadline is a backstop and says the target was not met.
        stat = rec.get("target_stat") or ""
        sonata = rec.get("target_set") or ""
        drops = drops_since(_started_at(rec))
        got = hits(drops, stat, sonata)
        if drops is not None:
            begun = _started_at(rec)
            spent = (now - begun).total_seconds() / 60.0 if begun else 0.0
            seen = {"已出": got, "总捡": drops["总捡"], "未读出": unread(drops, sonata),
                    "参考剩余分钟": eta_minutes(drops, stat, sonata, target, spent)}
            if any(rec.get(k) != v for k, v in seen.items()):
                rec.update(seen)
                _store(cfg.state_dir).set("queues", "echo_farm", rec)
        want = f"{sonata}·{stat}" if sonata else stat
        # The wrap-up reports these same counts (drops=): read once, so the line cannot say
        # 29/30 and 「其中 30 个」 at once.
        if drops is not None and got >= target:
            return _finish(cfg, f"刷满了：「{want}」已出 {got}/{target} 个", drops=drops)
        if now >= until:
            count = f"已出 {got}/{target} 个" if drops is not None else "个数没读到"
            return _finish(cfg, f"到了最晚收工时刻（{user_clock(until, now)}）停下，**目标未满**：「{want}」{count}",
                           judge_progress=True, drops=drops)
    elif now >= until:
        return _finish(cfg, f"到点了（{user_clock(until, now)}）", judge_progress=True)
    return _check_stall(cfg, rec, now)


def _check_stall(cfg, rec: dict, now: datetime) -> "tuple[str, bool]":
    """Restart a quiet farm after RESTART_QUIET_MINUTES; stop once STALL_MINUTES
    pass without progress across restarts (or after MAX_RESTARTS)."""
    # Anchor silence at the current stall episode's start (stalled_since), not at
    # `restarted`: `restarted` moves forward on every 5-min relaunch, which clamped
    # quiet_minutes back to 0..5 min and made STALL_MINUTES (30 min) unreachable.
    stalled = _stamp_s(rec.get("stalled_since"))
    since = stalled or _stamp(rec.get("restarted")) or _started_at(rec)
    quiet = quiet_minutes(now, since)
    if quiet is None:
        return "", False
    if quiet < RESTART_QUIET_MINUTES:
        if stalled is not None:
            rec.pop("stalled_since", None)
            _store(cfg.state_dir).set("queues", "echo_farm", rec)
        return "", False
    # Do not judge a run that only just started, and leave a relaunch time to write
    # its first line before deciding it is quiet again.
    for key in ("restarted", "started"):
        when = _stamp(rec.get(key))
        if when is not None:
            if (now - when).total_seconds() / 60.0 < RESTART_QUIET_MINUTES:
                return "", False
            break
    quiet_from = (now - timedelta(minutes=quiet) + timedelta(microseconds=500_000)).replace(microsecond=0)
    if stalled is None or quiet_from > stalled + timedelta(seconds=1):
        stalled = quiet_from
    tries = int(rec.get("restarts") or 0)
    if tries >= MAX_RESTARTS or (tries and quiet >= STALL_MINUTES):
        return _finish(cfg, f"已经 {quiet:.0f} 分钟没刷到任何东西"
                            + (f"，重开 {tries} 次都没救回来" if tries else "")
                            + "，先停下来", failed=True)
    # The first relaunch restarts OK-WW only, which is cheap and fixes the common
    # case (the script died, the game is fine). From the second on, the game is
    # restarted too: when the game itself wedges on a loading screen
    # (「等不到回大世界」), relaunching the script against it does nothing.
    if tries >= 1:
        log.warning("刷声骸：重开脚本没用，连游戏一起重启（第 %d 次）", tries + 1)
        stop_okww()
    else:
        # The game stays up on the first try, but the old OK-WW must not: a second
        # `pythonw main.py -t 2 -e` next to a live one has two scripts driving one game.
        # A script still listed at the end, or a list unreadable twice, gets the full
        # stop instead: a relaunch next to a script nobody can see is the case above.
        why = stop_okww_script()
        if why:
            log.warning("刷声骸：旧的 OK-WW 脚本%s，连游戏一起关了再重开",
                        "停不掉" if why == "running" else "停没停查了两次都查不到")
            stop_okww()
    ok, why = _launch()
    rec["restarts"] = tries + 1
    rec["restarted"] = now.strftime("%Y-%m-%d %H:%M")
    rec["stalled_since"] = stalled.strftime("%Y-%m-%d %H:%M:%S")
    _store(cfg.state_dir).set("queues", "echo_farm", rec)
    if ok:
        log.warning("刷声骸：OK-WW 停了 %.0f 分钟，已经重开第 %d 次", quiet, tries + 1)
        return "", False
    return _finish(cfg, f"OK-WW 停了，重开也失败了：{why}", failed=True)
