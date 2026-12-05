"""A desktop picture at the end of every MaaEnd task, kept as evidence.

Where the moment comes from: not the AUTO-MAS history log - AUTO-MAS writes
it only once the whole script run is over (collect_watch.py's docstring,
docs/CODE-HISTORY.md「engine.py:_scripts_running」). MaaFW's own
`<maaend>/debug/maafw.log` is live and is already tailed by collect_watch; every
task MXU posts shows up there as

[msg=Tasker.Task.Starting]  [details={"entry":"GiftOperatorMain","task_id":200000001,...}]
    [msg=Tasker.Task.Succeeded] [details={"entry":"GiftOperatorMain","task_id":200000001,...}]

One picture per Succeeded / Failed, and one at the first Starting of each
MaaEnd launch (the 'before' picture), saved as
`state/shots/<day>/MaaEnd-<HH-MM-SS of that first start>/<HHMMSS>-<name>.png`.
The folder cannot carry AUTO-MAS's own run name (MaaEnd-06-39-48): that is
only known when the record lands. Bundles pick shots by time instead
(`in_window`).

PNG, ~1.5 MB per 1280x720 picture: the desktop agent can only save PNG today
and changing its PowerShell cannot be checked off the machine. Three days are
kept (`prune`, at service start).
"""
from __future__ import annotations

import json
import logging
import queue
import re
import shutil
import threading
from datetime import date, datetime, timedelta
from pathlib import Path

from ark_relay.core.config import SERVER_TZ

log = logging.getLogger("ark.task_shots")

KEEP_DAYS = 3
ECHO_SECONDS = 5
QUEUE_MAX = 256

# MaaFW names a finished task Tasker.Task.Succeeded (MaaEnd's own log-analysis
# notes, .agents/skills/maaend-issue-log-analysis/SKILL.md: 「Starting / Succeeded /
# Failed」); Completed is accepted too in case a build spells it that way.
_EVENT = re.compile(r"\[msg=Tasker\.Task\.(Starting|Succeeded|Completed|Failed)\]\s*\[details=(\{.*?\})\]")
_STAMP = re.compile(r"^\[(\d{4}-\d\d-\d\d) (\d\d):(\d\d):(\d\d)")
_DAY = re.compile(r"^\d{4}-\d\d-\d\d$")
# Leading emoji / symbols of a MaaEnd label (「🎁赠送干员礼物」, 「❌关闭游戏（PC）」).
_LEAD = re.compile(r"^[^\w（(]+")
_UNSAFE = re.compile(r'[\\/:*?"<>|\s]+')


def root(state_dir) -> Path:
    return Path(state_dir) / "shots"


def plain_name(label: str) -> str:
    """「🎁赠送干员礼物」 -> 「赠送干员礼物」, safe as a Windows file name."""
    s = _LEAD.sub("", str(label or "")).strip()
    s = _UNSAFE.sub("_", s).strip("._")
    return s or "task"


def entry_labels(maaend_dir) -> dict:
    """entry -> the label AUTO-MAS prints (「🎁赠送干员礼物」); {} when unreadable."""
    if not maaend_dir:
        return {}
    from ark_relay.features import collect_retry  # noqa: PLC0415
    from ark_relay.core import mastercfg  # noqa: PLC0415
    try:
        _, tasks = mastercfg._maaend_defs(maaend_dir)
        zh = collect_retry._locale(Path(maaend_dir))
    except Exception:
        log.warning("读不到 MaaEnd 的任务名，截图用入口名命名", exc_info=True)
        return {}
    out: dict = {}
    for t in tasks.values():
        entry, label = t.get("entry"), str(t.get("label") or "")
        if not entry or entry in out:
            continue
        if label.startswith("$"):
            label = str(zh.get(label[1:]) or "")
        out[entry] = label or t.get("name") or entry
    return out


class Shooter:
    """maafw.log task events in, pictures out. `on_line` never blocks; `drain` takes the pictures.

    `shot(out_dir, name) -> Path | None` takes one picture (evidence.desktop_shot by
    default); `labels` maps MaaFW entries to task names.
    """

    def __init__(self, state_dir, labels: "dict | None" = None, shot=None):
        self.root = root(state_dir)
        self.labels = labels or {}
        self._shot = shot
        self.queue: "queue.Queue[tuple[Path, str]]" = queue.Queue(maxsize=QUEUE_MAX)
        self.run_dir: "Path | None" = None
        self._seen: set = set()          # (kind, task_id) this run: the agent echoes each event once more
        self._last_id = 0
        self._last_at: "datetime | None" = None
        self._warned: "Path | None" = None   # the run a failed picture was already logged for

    # ---------------------------------------------------------------- parsing

    def on_line(self, line: str) -> "Path | None":
        """One maafw.log line. Queues a picture when it is a task end (or a run's first start)."""
        m = _EVENT.search(line)
        st = _STAMP.match(line)
        if not m or not st:
            return None
        kind = m.group(1)
        try:
            details = json.loads(m.group(2))
        except ValueError:
            return None
        entry = str(details.get("entry") or "")
        try:
            task_id = int(details.get("task_id") or 0)
        except (TypeError, ValueError):
            task_id = 0
        day, hh, mm, ss = st.groups()
        try:
            at = datetime.strptime(f"{day} {hh}:{mm}:{ss}", "%Y-%m-%d %H:%M:%S")
        except ValueError:
            log.info("任务截图忽略无效日志时间戳：%s %s:%s:%s", day, hh, mm, ss)
            return None
        key = (kind, task_id)
        new_run = self.run_dir is None
        if key in self._seen:
            if self._last_at is not None and (at - self._last_at).total_seconds() <= ECHO_SECONDS:
                return None      # the agent's echo of the event just handled
            if kind != "Starting":
                return None
            new_run = True       # the same task number started again: MaaEnd was launched anew
        elif kind == "Starting" and task_id and task_id < self._last_id:
            new_run = True
        if new_run:
            self.run_dir = self.root / day / f"MaaEnd-{hh}-{mm}-{ss}"
            self._seen = set()
            self._last_id = 0
        run_dir = self.run_dir
        self._seen.add(key)
        self._last_id = max(self._last_id, task_id)
        self._last_at = at
        if kind == "Starting" and not new_run:
            return None
        name = f"{hh}{mm}{ss}-{plain_name(self.labels.get(entry) or entry)}"
        try:
            self.queue.put_nowait((run_dir, name))
        except queue.Full:
            log.debug("任务截图队列已满（上限 %d），丢弃：%s", QUEUE_MAX, name)
            log.info("任务截图队列已满（上限 %d），已丢弃本次截图请求", QUEUE_MAX)
            return None
        return run_dir / f"{name}.png"

    # ---------------------------------------------------------------- pictures

    def drain(self) -> int:
        """Take every queued picture now. Returns how many were saved."""
        n = 0
        while True:
            try:
                out_dir, name = self.queue.get_nowait()
            except queue.Empty:
                return n
            n += self._take(out_dir, name)

    def _take(self, out_dir: Path, name: str) -> int:
        from ark_relay.core import desktop  # noqa: PLC0415
        why = ""
        try:
            # 统一持全局跨进程桌面排他锁 Global\ArkRelayDesktopLock，避免与启动器 OCR/UIA/亮屏争抢桌面
            with desktop.acquire_desktop_lock(timeout=45.0):
                got = self._shoot(out_dir, name)
        except Exception as exc:  # 单张截图失败绝不中断下一张任务截图
            got = None
            why = f"{type(exc).__name__}: {exc}"
            log.debug("任务截图出错 %s", name, exc_info=True)
        if got:
            return 1
        if self._warned != out_dir:
            self._warned = out_dir
            from ark_relay.features import errwatch  # noqa: PLC0415
            log.debug("MaaEnd 任务截图没拿到（%s；原因：%s）", name, why or "无返回")
            log.warning("终末地任务截图没拿到（这一趟后面的失败不再逐张记）", extra=errwatch.no_hold())
        return 0

    def _shoot(self, out_dir: Path, name: str):
        if self._shot is not None:
            return self._shot(out_dir, name)
        raise RuntimeError("no screenshot function")

    def _run_forever(self) -> None:
        while True:
            out_dir, name = self.queue.get()
            self._take(out_dir, name)


def start(cfg) -> "Shooter | None":
    """The picture thread, fed by collect_watch. None off Windows (no desktop to take)."""
    from ark_relay.core import config  # noqa: PLC0415
    if not config.IS_WINDOWS:
        return None
    from ark_relay.features import evidence  # noqa: PLC0415

    def shot(out_dir: Path, name: str):
        return evidence.desktop_shot(cfg, out_dir, name=name, move=True, quiet=True)

    s = Shooter(cfg.state_dir, entry_labels(cfg.maaend_dir), shot)
    threading.Thread(target=s._run_forever, name="task-shots", daemon=True).start()
    return s


# ---------------------------------------------------------------- bundles, retention

def in_window(state_dir, window: "tuple[float, float]") -> list[Path]:
    """Every saved picture whose file time is inside `window` (epoch seconds), oldest first."""
    r = root(state_dir)
    if not r.is_dir():
        return []
    out = []
    for p in r.glob("*/*/*.png"):
        try:
            t = p.stat().st_mtime
        except OSError:
            continue
        if window[0] <= t <= window[1]:
            out.append((t, p))
    return [p for _, p in sorted(out)]


def prune(state_dir, today: "date | None" = None, keep_days: int = KEEP_DAYS) -> list[str]:
    """Delete day folders under state/shots/ older than `keep_days` (today counts as one, SERVER_TZ). Returns deleted names."""
    r = root(state_dir)
    if not r.is_dir():
        return []
    today = today or datetime.now(tz=SERVER_TZ).date()
    oldest = today - timedelta(days=keep_days - 1)
    gone = []
    for d in sorted(r.iterdir()):
        if not (d.is_dir() and _DAY.match(d.name)):
            continue
        try:
            day = date.fromisoformat(d.name)
        except ValueError:
            continue
        if day < oldest:
            target = r / d.name
            try:
                shutil.rmtree(target)
            except OSError:
                log.debug("清理过期任务截图目录失败：%s", d.name)
                log.info("清理过期任务截图目录失败", exc_info=True)
                continue
            if not target.exists():
                gone.append(d.name)
    if gone:
        log.info("任务截图只留 %d 天，删了 %s", keep_days, "、".join(gone))
    return gone
