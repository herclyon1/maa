"""Who started a run: AUTO-MAS's timer, the relay, or a person at AUTO-MAS itself.

AUTO-MAS writes one line per task it creates, in its own debug/app.log:

and later 「任务结束: <id>」, 「任务 <id> 已结束」 or 「中止任务: <id>」. The id is the
taskId that runtime-snapshot reports.

「manual_task」 is every start that is not AUTO-MAS's own timer, including the relay's
/api/dispatch/start (a rerun after a game update, the phone's 「run now」). The relay
records each start it makes (`note_dispatch`); a task is **hand-started** when it is
manual_task and no relay start matches it.

scripts/mac/run-one.sh (dispatch_guard.py) does not note its starts (state file:
only phone/commands.py writes it). A session's own run is not the shift either, so it
counting as hand-started is right: no make-up, no shift checks, and shutdown.py
(_off_shift) keeps the machine on after it.

When app.log cannot be read or has no line for the run, nothing is hand-started.

D-50 加固（白话）：
* 读日志跨轮转：AUTO-MAS 每次启动都会把 app.log 轮转成旧文件；一个任务在轮转前创建、
  轮转后结束，只读 app.log 就看不到它的「创建任务」那一行。现在把最近一天内改过的
  轮转旧文件（app.<时间>.log、app.log.<数字>）按时间顺序接在 app.log 前面一起读。
* 和 taskId 强绑定：中继记下自己发起的运行时可以带上 AUTO-MAS 给的 taskId；带了 taskId
  的记录只认那一个任务，不再按时间窗口去套旁边别的任务。没带 taskId 的老记录照旧按时间
  窗口认，但手里有整份任务列表时，一条记录只认窗口里紧跟它建的那一个手动任务——中继发起
  一次只会建一个任务，同一分钟里有人在 AUTO-MAS 上又点了一个，那一个就是人开的。
* 多任务并发：调用方知道这次尝试属于哪个 taskId 时（hand_started_at 的 task_id），
  直接按那个任务判，不因旁边同时开着别的任务就一律判成「不知道」。不给 task_id 时
  仍是原来的保守判法（同时开着的必须全是人开的）。
"""
from __future__ import annotations

import json
import logging
import re
import stat
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from ark_relay.core.config import SERVER_TZ, atomic_write_text

log = logging.getLogger("ark.trigger")
_DISPATCH_LOCK = threading.Lock()
_APP_LOG_ERR_SAID: set[str] = set()

MANUAL = "manual_task"

_STAMP = r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)(?:\.\d+)? \|[^|]*\| 业务调度 \| "
_CREATE = re.compile(_STAMP + r"创建任务: ([0-9a-fA-F-]+), 模式: (\S+), 触发来源: (\S+)")
_END = re.compile(_STAMP + r"(?:任务结束: ([0-9a-fA-F-]+)|任务 ([0-9a-fA-F-]+) 已结束|中止任务: ([0-9a-fA-F-]+))")

# The relay's own starts, so that 「manual_task」 can be told apart from a person.
DISPATCH_FILE = "relay-dispatches.json"
KEEP_DAYS = 3
# A dispatch call returns once AUTO-MAS has created the task; allow for a slow API.
MATCH_BEFORE_S = 5
MATCH_AFTER_S = 60


@dataclass
class Task:
    id: str
    mode: str
    source: str
    created: datetime
    ended: datetime | None = None


def _when(s: str) -> datetime | None:
    try:
        return datetime.fromisoformat(s).replace(tzinfo=SERVER_TZ)
    except ValueError:
        log.info("解析 AUTO-MAS 调度日志时间戳失败：%r", s)
        return None


def parse(lines) -> list[Task]:
    """Every task AUTO-MAS created in these app.log lines, with its end when logged."""
    tasks: dict[str, Task] = {}
    for line in lines:
        if "业务调度" not in line:
            continue
        if m := _CREATE.match(line):
            # 同一个任务的「创建任务」行出现两次（轮转旧文件和新文件里各有一份）时只认第一次，
            # 不能让后面那份把已经读到的结束时间冲掉。
            if m.group(2) not in tasks:
                ts = _when(m.group(1))
                if ts is not None:
                    tasks[m.group(2)] = Task(m.group(2), m.group(3), m.group(4), ts)
        elif m := _END.match(line):
            t = tasks.get(m.group(2) or m.group(3) or m.group(4))
            if t is not None and t.ended is None:
                ts = _when(m.group(1))
                if ts is not None:
                    t.ended = ts
        elif "创建任务" in line and not _DRIFT_SAID:
            # AUTO-MAS 改了这一行的写法：从此谁开的都认不出，手动单跑会被当成班次、跑完照常关机（10-13 那种）。
            # 报一次群（WARNING 挂留机锁，先别关），不默默当「没人手动开过」。
            _DRIFT_SAID.append(line)
            log.warning("调度日志里「创建任务」这一行的写法变了，认不出运行是谁开的（手动单跑会被当成班次）：%s", line.strip()[:200])
    return sorted(tasks.values(), key=lambda t: t.created)


_DRIFT_SAID: list[str] = []          # 本进程已报过的那一行（只报一次）


# 轮转旧文件的两种名字：loguru 式 app.2026-11-28_21-20-01_123456.log，logging 式 app.log.1。
_ROTATED = re.compile(r"^app\.(?:log\.\d+|[0-9][^/\\]*\.log)$")
# 最多接几个轮转旧文件、每个最多读多少字节（只读末尾）：AUTO-MAS 一次启动一个文件，
# 一天顶多几个；读太多只会拖慢每一跳。
ROTATED_MAX_FILES = 3
ROTATED_MAX_BYTES = 8 * 1024 * 1024


def _log_files(automas_dir, now_wall: float | None = None) -> list[Path]:
    """要读的日志文件，旧的在前：最近 OPEN_CAP（再加一小时余量）里改过的轮转旧文件，
    最后是 app.log 本身。目录列不出来时只读 app.log。"""
    debug = Path(automas_dir) / "debug"
    current = debug / "app.log"
    cutoff = (time.time() if now_wall is None else now_wall) - OPEN_CAP.total_seconds() - 3600
    rotated: list[tuple[float, str, Path]] = []
    try:
        entries = list(debug.iterdir())
    except FileNotFoundError:
        entries = []
    except OSError as exc:
        log.debug("列 AUTO-MAS 调度日志目录 %s 失败：%s", debug, exc)
        log.warning("查看调度日志目录失败，本轮判不出任务来源", exc_info=True)
        entries = []
    for p in entries:
        if not _ROTATED.match(p.name):
            continue
        try:
            st = p.stat()
        except FileNotFoundError:
            continue
        except OSError as exc:
            log.debug("读取轮转调度日志文件属性失败（%s）：%s", p.name, exc)
            log.info("读取历史调度日志属性失败，已跳过该文件", exc_info=True)
            continue
        # 只认普通文件：忽略恰好叫 app.log.99 这类名字的子目录，免得挤占 ROTATED_MAX_FILES 名额。
        if not stat.S_ISREG(st.st_mode):
            continue
        if st.st_mtime >= cutoff:
            rotated.append((st.st_mtime, p.name, p))
    rotated.sort()
    return [p for _m, _n, p in rotated[-ROTATED_MAX_FILES:]] + [current]


def _read_tail(path: Path, limit: int) -> str | None:
    """文件末尾最多 limit 字节的文字；读不了是 None。从中间截断时丢掉第一行半截。"""
    try:
        with path.open("rb") as fh:
            size = fh.seek(0, 2)
            fh.seek(max(0, size - limit))
            text = fh.read().decode("utf-8", errors="replace")
    except FileNotFoundError:
        return None
    except OSError as exc:
        log.debug("读取轮转调度日志 %s 失败：%s", path.name, exc)
        log.info("读取历史调度日志失败，已跳过该文件", exc_info=True)
        return None
    return text.split("\n", 1)[-1] if size > limit else text


def read(automas_dir) -> list[Task]:
    """The tasks in AUTO-MAS's app.log and its recent rotations (oldest first); [] when
    app.log cannot be read (non-FileNotFoundError logs WARNING)."""
    if not automas_dir:
        return []
    files = _log_files(automas_dir)
    path = files[-1]
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return []
    except OSError as exc:
        key = f"{path}:{type(exc).__name__}"
        if key not in _APP_LOG_ERR_SAID:
            log.debug("读取 AUTO-MAS 调度日志 %s 失败：%s", path.name, exc)
            log.warning("读取调度日志失败，本次判不出任务来源", exc_info=True)
            _APP_LOG_ERR_SAID.clear()
            _APP_LOG_ERR_SAID.add(key)
        return []
    _APP_LOG_ERR_SAID.clear()
    lines: list[str] = []
    for old in files[:-1]:
        if got := _read_tail(old, ROTATED_MAX_BYTES):          # 某个旧文件读不了就跳过它，不连累 app.log
            lines.extend(got.splitlines())
    lines.extend(text.splitlines())
    return parse(lines)


# A task with no end line (AUTO-MAS restarted mid-run) stops counting as open after this.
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
    """Every task open when a script attempt started at `when` (two seconds of slack for
    the clocks' rounding). Naive `when` is normalized to SERVER_TZ."""
    if when.tzinfo is None:
        when = when.replace(tzinfo=SERVER_TZ)
    return [t for t in tasks
            if t.created <= when + timedelta(seconds=2)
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
        entry = {"at": now.isoformat(), "what": what}
        if str(task_id or "").strip():
            entry["task_id"] = str(task_id).strip()
        keep.append(entry)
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

    tasks：同一份 app.log 里读到的全部任务（有就给），用来一条中继记录只认一个任务。"""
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


def hand_started(automas_dir, state_dir, when: datetime, task_id: str = "") -> Task | None:
    """The hand-started task a run starting at `when` belongs to, or None (scheduled,
    the relay's own, or not known - all of which keep today's behaviour)."""
    return hand_started_at(read(automas_dir), when, state_dir, task_id=task_id)
