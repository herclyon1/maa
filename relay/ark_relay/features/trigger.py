"""Who started a run: AUTO-MAS's timer, the relay, or a person at AUTO-MAS itself.

AUTO-MAS's runtime-snapshot lists every running task with its `trigger`
(app/models TaskTriggerReason: manual / timed / startup / cycle). It used to log one
「业务调度 | 创建任务: <id>, 模式: …, 触发来源: …」 line per task in debug/app.log; since its
2026-11-16 update (the repo backend) it writes none (the machine's app.log, read 12-09: 0 such
lines since 11-20), and this module read nothing for three weeks without a word. Now every
snapshot the relay reads (Engine._run_watch, each tick) is remembered here (`remember`,
TASKS_FILE): taskId -> trigger, mode, first and last seen; a task the newest snapshot no
longer lists has ended. A listed task without a known `trigger` is said at once (WARNING,
the group): never again silently "nobody started anything by hand".

「manual」 is every start that is not AUTO-MAS's own timer, including the relay's own
/api/dispatch/start (a make-up, a rerun after a game update, the phone's 「run now」). The
relay records each start it makes with the taskId AUTO-MAS answers (`note_dispatch`); a
task is **hand-started** when it is manual and no relay start matches it.

scripts/mac/run-one.sh (dispatch_guard.py) does not note its starts (state file:
only phone/commands.py writes it). A session's own run is not the shift either, so it
counting as hand-started is right: no make-up, no shift checks, and shutdown.py
(_off_shift) keeps the machine on after it.

A run no snapshot was read for (the relay down, AUTO-MAS not answering) is not hand-started.
"""
from __future__ import annotations

import json
import logging
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from ark_relay.core.config import SERVER_TZ, atomic_write_text

log = logging.getLogger("ark.trigger")
_DISPATCH_LOCK = threading.Lock()

MANUAL = "manual"
KNOWN_TRIGGERS = frozenset({MANUAL, "timed", "startup", "cycle"})

# The relay's own starts, so that 「manual」 can be told apart from a person.
DISPATCH_FILE = "relay-dispatches.json"
KEEP_DAYS = 3
# A dispatch call returns once AUTO-MAS has created the task; allow for a slow API.
MATCH_BEFORE_S = 5
MATCH_AFTER_S = 60
# The taskId AUTO-MAS answers a dispatch with goes onto that dispatch's own note, made just before the call.
TAG_WITHIN = timedelta(minutes=5)

# The tasks the relay saw in AUTO-MAS's runtime-snapshot: {"open": [ids listed last], "tasks":
# {id: {trigger, mode, first, last}}}. Written when the listed set changes, and every SAVE_EVERY
# while a task is listed (its end is its last sighting; memory keeps it exact meanwhile).
TASKS_FILE = "automas-tasks.json"
SAVE_EVERY = timedelta(seconds=60)
# A task is first seen at the relay's next tick after AUTO-MAS created it: a script attempt
# that started up to this long before that sighting still belongs to it.
SEEN_LATE = timedelta(minutes=2)
_TASKS_LOCK = threading.Lock()
_SEEN: dict = {}            # state_dir -> {"open", "tasks", "saved"}: the file, kept in memory
_UNKNOWN_SAID: set[str] = set()


@dataclass
class Task:
    id: str
    mode: str
    source: str
    created: datetime
    ended: datetime | None = None


def _at(v) -> datetime | None:
    try:
        t = datetime.fromisoformat(str(v))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=SERVER_TZ)


def _load(state_dir) -> dict:
    """The remembered tasks of `state_dir` (memory first, then TASKS_FILE); {} when none."""
    key = str(state_dir)
    if key not in _SEEN:
        try:
            got = json.loads((Path(state_dir) / TASKS_FILE).read_text(encoding="utf-8"))
        except FileNotFoundError:
            got = {}
        except (OSError, ValueError) as exc:
            log.debug("读不出记下的调度程序任务 %s：%s", TASKS_FILE, exc)
            log.warning("读不出记下的调度程序任务（谁开的），这之前的运行按不是手动开的算", exc_info=True)
            got = {}
        got = got if isinstance(got, dict) else {}
        _SEEN[key] = {"open": list(got.get("open") or []), "tasks": dict(got.get("tasks") or {}), "saved": None}
    return _SEEN[key]


def remember(state_dir, snap, now: datetime | None = None) -> None:
    """Remember the tasks of one AUTO-MAS runtime-snapshot (None: AUTO-MAS not asked). Never raises."""
    if not state_dir or not isinstance(snap, dict):
        return
    now = (now or datetime.now(tz=SERVER_TZ)).astimezone(SERVER_TZ)
    listed = [t for t in snap.get("tasks") or [] if isinstance(t, dict) and str(t.get("taskId") or "")]
    try:
        with _TASKS_LOCK:
            mem = _load(state_dir)
            ids = []
            for t in listed:
                tid, trig = str(t["taskId"]), str(t.get("trigger") or "")
                ids.append(tid)
                if trig not in KNOWN_TRIGGERS and trig not in _UNKNOWN_SAID:
                    _UNKNOWN_SAID.add(trig)
                    log.warning("调度程序运行快照里任务的「触发原因」认不出（trigger=%r），认不出哪趟是人手动开的，"
                                "手动单跑会被当成班次（补跑、跑完关机都照班次办）", trig or None)
                mem["tasks"].setdefault(tid, {"trigger": trig, "mode": str(t.get("mode") or ""),
                                              "first": now.isoformat()})["last"] = now.isoformat()
            if ids == mem["open"] and (not ids or (mem["saved"] is not None and now - mem["saved"] < SAVE_EVERY)):
                return
            cutoff = now - timedelta(days=KEEP_DAYS)
            mem["tasks"] = {k: v for k, v in mem["tasks"].items() if (_at(v.get("last")) or cutoff) > cutoff or k in ids}
            mem["open"], mem["saved"] = ids, now
            p = Path(state_dir) / TASKS_FILE
            p.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(p, json.dumps({"open": ids, "tasks": mem["tasks"]}, ensure_ascii=False))
    except Exception:  # noqa: BLE001 - never breaks the tick
        log.warning("没能记下调度程序运行快照里的任务（谁开的），这一跳的不算手动开的", exc_info=True)


def read(state_dir) -> list[Task]:
    """The tasks the relay saw in AUTO-MAS's runtime-snapshot (oldest first); open ones have no end."""
    if not state_dir:
        return []
    with _TASKS_LOCK:
        mem = _load(state_dir)
        out = [Task(tid, str(e.get("mode") or ""), str(e.get("trigger") or ""), first,
                    None if tid in mem["open"] else _at(e.get("last")))
               for tid, e in mem["tasks"].items() if isinstance(e, dict) and (first := _at(e.get("first")))]
    return sorted(out, key=lambda t: t.created)


# A task still listed when the relay last looked (it went down mid-run) stops counting as open after this.
OPEN_CAP = timedelta(hours=24)


def _same_task(a: str, b: str) -> bool:
    """两个 taskId 是不是同一个任务：完全相同，或者一方是另一方至少 8 位的前缀
    （runtime-snapshot 和日志里偶尔只给前一段）。"""
    a, b = str(a or "").strip().lower(), str(b or "").strip().lower()
    if not a or not b:
        return False
    if a == b:
        return True
    short, long_ = sorted((a, b), key=len)
    return len(short) >= 8 and long_.startswith(short)


def tasks_at(tasks: list[Task], when: datetime) -> list[Task]:
    """Every task open when a script attempt started at `when` (a task first seen up to
    SEEN_LATE after it counts). Naive `when` is normalized to SERVER_TZ."""
    if when.tzinfo is None:
        when = when.replace(tzinfo=SERVER_TZ)
    return [t for t in tasks
            if t.created - SEEN_LATE <= when
            and (t.ended >= when if t.ended else when - t.created <= OPEN_CAP)]


# ── the relay's own starts ─────────────────────────────────────────

# The unreadable-file condition last logged. The file is read every tick (shutdown
# decision, runwatch), so each condition is logged once and forgotten once the file
# reads again. Holds at most one key; mutated in place.
_DISPATCH_SAID: set[str] = set()


def _read_dispatches(state_dir) -> list[dict]:
    p = Path(state_dir) / DISPATCH_FILE if state_dir else None
    with _DISPATCH_LOCK:
        try:
            got = json.loads(p.read_text(encoding="utf-8")) if p else []
        except FileNotFoundError:
            got = []                        # nothing dispatched yet: the normal case
        except (OSError, ValueError) as exc:
            key = f"{p}:{type(exc).__name__}"
            if key not in _DISPATCH_SAID:
                log.debug("读不出中继自己发起的运行记录 %s：%s", p.name, exc)
                log.warning("读不出中继自己发起的运行记录，中继自己开的运行会被当成有人手动开的", exc_info=True)
                _DISPATCH_SAID.clear()
                _DISPATCH_SAID.add(key)
            return []
        if not isinstance(got, list):
            key = f"{p}:not_list"
            if key not in _DISPATCH_SAID:
                log.debug("中继运行记录 %s 格式不是列表", p.name if p else DISPATCH_FILE)
                log.warning("中继自己发起的运行记录格式不是列表，已忽略")
                _DISPATCH_SAID.clear()
                _DISPATCH_SAID.add(key)
            return []
        _DISPATCH_SAID.clear()
        return got


def note_dispatch(state_dir, what: str, now: datetime | None = None, task_id: str = "") -> None:
    """Remember that the relay itself just asked AUTO-MAS to start `what`. Never raises.

    task_id：AUTO-MAS 给这次运行的 taskId（知道就带上）。带了它的记录只认这一个任务（D-50）。"""
    if not state_dir:
        return
    p = Path(state_dir) / DISPATCH_FILE
    now = now or datetime.now(tz=SERVER_TZ)
    if now.tzinfo is None:
        now = now.replace(tzinfo=SERVER_TZ)
    cutoff = now - timedelta(days=KEEP_DAYS)
    with _DISPATCH_LOCK:
        try:
            raw_list = json.loads(p.read_text(encoding="utf-8"))
        except FileNotFoundError:
            raw_list = []
        except (OSError, ValueError) as exc:
            log.debug("写入中继运行记录前读旧文件 %s 失败：%s", p.name, exc)
            log.warning("写入中继运行记录前读旧记录失败，不丢弃当前条", exc_info=True)
            raw_list = []
        if not isinstance(raw_list, list):
            log.debug("中继运行记录 %s 格式不是列表", p.name)
            log.warning("中继自己发起的运行记录格式不对，重置后再记")
            raw_list = []
        keep = []
        for d in raw_list:
            at = _dispatch_at(d)
            if at is not None and at >= cutoff:
                keep.append(d)
        tid = str(task_id or "").strip()
        # 派发前先记下（没有 taskId）、调度程序回了 taskId 再补到同一条上：一次派发一条记录
        mine = next((d for d in reversed(keep) if tid and d.get("what") == what and not d.get("task_id")
                     and now - (_dispatch_at(d) or cutoff) <= TAG_WITHIN), None)
        if mine is not None:
            mine["task_id"] = tid
        else:
            keep.append({"at": now.isoformat(), "what": what, **({"task_id": tid} if tid else {})})
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(p, json.dumps(keep, ensure_ascii=False))
        except OSError:
            log.warning("没能记下中继自己发起的运行（%s），这一趟会被当成有人手动开的", what)


def _dispatch_at(d) -> datetime | None:
    """一条中继发起记录的时刻（北京时间）；记录坏了是 None。"""
    if not isinstance(d, dict):
        return None
    try:
        at = datetime.fromisoformat(str(d.get("at")))
    except ValueError:
        return None
    return at.replace(tzinfo=SERVER_TZ) if at.tzinfo is None else at


def _in_window(task: Task, at: datetime) -> bool:
    return at - timedelta(seconds=MATCH_BEFORE_S) <= task.created <= at + timedelta(seconds=MATCH_AFTER_S)


def _claimed(tasks: list[Task], dispatches: list[dict]) -> set[str]:
    """手里有整份任务列表时，中继发起的是哪几个任务（taskId 集合）。

    带 task_id 的记录认它写明的那个；不带的按时间先后，每条认窗口里还没被认走的、
    记录之后最早建的那个手动任务（中继发起一次只建一个任务）。"""
    claimed: set[str] = set()
    manual = sorted((t for t in tasks if t.source == MANUAL), key=lambda t: t.created)
    untagged: list[datetime] = []
    for d in dispatches:
        at = _dispatch_at(d)
        tid = str(d.get("task_id") or "").strip() if isinstance(d, dict) else ""
        if tid:
            claimed.update(t.id for t in manual if _same_task(t.id, tid))
        elif at is not None:
            untagged.append(at)
    for at in sorted(untagged):
        # 中继先记下这条再去调接口，它建的任务落在记录时刻之后（留 2 秒给两边时钟取整）；
        # 窗口里早于记录时刻的手动任务只在后面没有候选时才认，免得把人刚点的那个认走。
        free = [t for t in manual if t.id not in claimed and _in_window(t, at)]
        free.sort(key=lambda t: (t.created < at - timedelta(seconds=2), t.created))
        if free:
            claimed.add(free[0].id)
    return claimed


def _relay_started(task: Task, dispatches: list[dict], tasks: list[Task] | None = None) -> bool:
    """这个任务是不是中继自己发起的。

    tasks 给了（整份任务列表）就按 _claimed 一条记录认一个；没给时带 task_id 的记录只认
    同一个 taskId，不带的照旧按时间窗口认（D-50）。"""
    if tasks is not None:
        return task.id in _claimed(tasks if any(t.id == task.id for t in tasks) else [*tasks, task],
                                   dispatches)
    for d in dispatches:
        tid = str(d.get("task_id") or "").strip() if isinstance(d, dict) else ""
        if tid:
            if _same_task(task.id, tid):
                return True
            continue        # 写明了 taskId 的记录不按时间窗口去套别的任务
        at = _dispatch_at(d)
        if at is not None and _in_window(task, at):
            return True
    return False


def hand_started_task(task: Task | None, state_dir, tasks: list[Task] | None = None) -> bool:
    """A task a person started at AUTO-MAS: manual_task and not one of the relay's own.

    tasks：read() 读到的全部任务（有就给），用来一条中继记录只认一个任务。"""
    if task is None or task.source != MANUAL:
        return False
    return not _relay_started(task, _read_dispatches(state_dir), tasks)


def hand_started_at(tasks: list[Task], when: datetime, state_dir, task_id: str = "") -> Task | None:
    """The hand-started task an attempt at `when` belongs to - only when every task open
    then is hand-started. Any doubt (none open, or a scheduled or relay one among them)
    is None: the run keeps today's alarms.

    task_id：调用方知道这次尝试属于哪个 AUTO-MAS 任务时给出；在 tasks 里找到它就只按它判，
    旁边同时开着的别的任务不再牵连（D-50）。找不到时退回上面的保守判法。"""
    tid = str(task_id or "").strip()
    if tid:
        mine = [t for t in tasks if _same_task(t.id, tid)]
        if mine:
            t = mine[-1]
            return t if hand_started_task(t, state_dir, tasks) else None
    open_ = tasks_at(tasks, when)
    if not open_ or not all(hand_started_task(t, state_dir, tasks) for t in open_):
        return None
    return open_[-1]


def hand_started(state_dir, when: datetime, task_id: str = "") -> Task | None:
    """The hand-started task a run starting at `when` belongs to, or None (scheduled,
    the relay's own, or not known - all of which keep today's behaviour)."""
    return hand_started_at(read(state_dir), when, state_dir, task_id=task_id)
