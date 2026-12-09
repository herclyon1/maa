"""Watch a queue while it runs: alarm on every attempt timeout and on a shift overrun.

AUTO-MAS writes a script's record only after its last attempt, so these two
checks read live sources instead. Both run from the tick:

* **Attempt timeout.** AUTO-MAS's own log, `<automas>/debug/app.log`, logs a line
  the moment an attempt is killed for running too long:

* **Config-check skip.** AUTO-MAS checks a script's settings before it starts it;
  a refusal is one app.log line and no history record, and the queue moves on:

The 任务开始 line names the script by its uid (the queue item), so the skip is
  matched to its scheduled run by uid. It is pushed at once with AUTO-MAS's reason,
  and booked as that script's failed run of the shift (check_config_skips).

* **Stuck or overlong shift (check_overrun).** Only three things count, all from the
  one table below (STALL_MIN, TASK_HARD_CAP_MIN, SHIFT_HARD_CAP_MIN): the script that runs
  has not moved for its stall limit, its current attempt is past its hard cap, or the shift
  is past the shift cap without a result. Nothing is guessed from how long past days took.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from ark_relay.core import mastercfg, plan, texts
from ark_relay.core.config import SERVER_TZ

log = logging.getLogger("ark.runwatch")

FRESH_MINUTES = 30
# While anything runs, the loop comes back this often to read app.log.
RUNNING_RECHECK_S = 60
STOPPED_RECHECK_S = 10

# ---------- 超时/卡住：只看三样，阈值全在下面这一张表 ----------
# 1. 卡住：正在跑的脚本这么多分钟日志和状态都没推进（STALL_MIN，按脚本 × 阶段）；
# 2. 单个脚本这一次尝试跑过它的硬上限（TASK_HARD_CAP_MIN，从这一次尝试开跑算）；
# 3. 整班跑过 SHIFT_HARD_CAP_MIN 还没有结论（从这一趟真正开跑算）。
# 不按过去几天、同星期几跑了多久去猜「这一班该跑多久」。
#
# 卡住阈值（分钟），键是（脚本, 阶段），谁盯哪一行：
#   「开游戏」三行：maa_start_watchdog 读明日方舟脚本自己的 asst.log，卡住就结束 MAA 让 AUTO-MAS 重开；
#   「运行」：maaend_watchdog 读终末地脚本的 maafw.log，只有步骤做成才算推进，卡住就结束 MaaEnd；
#   「开着、日志不动」：engine._okww_up，鸣潮脚本日志这么久没写就不再算它在跑；
#   「AUTO-MAS 在跑」：runwatch 自己读 AUTO-MAS 的 app.log 和运行快照，哪个脚本都适用，卡住就进群报。
AUTOMAS_RUNNING = "AUTO-MAS 在跑"
STALL_MIN: dict[tuple[str, str], int] = {
    ("MAA", "开游戏"): 5,                  # 平时开游戏 1 分钟多（#137、#145 卡在「开始唤醒」）
    ("MAA", "开游戏·在下热更新"): 15,       # AUTO-MAS 日志说在下游戏资源热更新
    ("MAA", "开游戏·只有模拟器在读写"): 20,  # 日志不动、只靠模拟器读写量撑着，最多再等这么久
    ("MaaEnd", "运行"): 10,                # 真日志里步骤做成最多隔 4 分 12 秒（10-08、10-13 的 maafw.log）
    ("OK-WW", "开着、日志不动"): 15,       # 干活时最长安静 120 秒（10-27 巢穴赶路那一段）
    ("*", AUTOMAS_RUNNING): 20,
}
# 单个脚本一次尝试的硬上限（分钟），从这一次尝试开跑算（AUTO-MAS 每次重试都写一行「尝试次数: n/m」）：
# 日志一直在刷也算超时。
TASK_HARD_CAP_MIN: dict[str, int] = {
    "MAA": 90,
    "MaaEnd": 120,
    "OK-WW": 150,
}
DEFAULT_TASK_HARD_CAP_MIN = 180
# 整班硬上限（分钟），从这一趟真正开跑算：最慢的周一早班 151 分钟（11-02），留了一倍。
SHIFT_HARD_CAP_MIN = 300


def stall_min(script: str, phase: str = AUTOMAS_RUNNING) -> int:
    """卡住阈值（分钟）：表里有这个脚本这个阶段就用它的，没有就用这个阶段的通用值。"""
    return STALL_MIN.get((str(script or ""), phase)) or STALL_MIN[("*", phase)]


_ANY_ISO_TS = re.compile(r"^\[?(\d{4}-\d\d-\d\d)[ T](\d\d:\d\d:\d\d)")
# A script's own AutoProxy logger: 「MaaEnd 自动代理」「OK-WW 自动代理」; MAA's (the maa_adapter plugin
# since AUTO-MAS's 11-16 update) is plain 「MAA」. Its attempt line says 「账号 …」 since then, 「用户 …」 before.
_STAMP = r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)\.\d+ \|[^|]*\| (\S+?)(?: 自动代理)? \| "
_PROGRESS = re.compile(_STAMP)      # any line a script's own AutoProxy writes
_TIMEOUT = re.compile(_STAMP + r".*?任务结果: \S+ (\S{2}超时)")
_ATTEMPT = re.compile(_STAMP + r"(?:用户|账号) .*?尝试次数: (\d+)/(\d+)")
# A script's start: 「业务调度 | 任务开始: <uid>」 before 11-16, 「<脚本> 调度器 | <uid>已锁定…」 since.
_SCRIPT_START = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)\.\d+ \|[^|]*\| (?:业务调度 \| 任务开始: |\S+ 调度器 \| )([0-9a-fA-F-]{36})(?:\s*$| ?已锁定)")
_CONFIG_SKIP = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)\.\d+ \|[^|]*\| (\S+) 调度器 \| 未通过配置检查: (.+?)\s*$")


def task_hard_cap(script: str) -> int:
    """这个脚本一次尝试的硬上限（分钟），表里没有的脚本取 DEFAULT_TASK_HARD_CAP_MIN。"""
    return TASK_HARD_CAP_MIN.get(str(script or ""), DEFAULT_TASK_HARD_CAP_MIN)


@dataclass(frozen=True)
class LivenessStatus:
    """单个运行中任务的进程/日志活跃度快照。"""

    active: bool               # True：卡住阈值内看到过真实日志/状态推进（健康慢跑不误判）
    stalled: bool              # True：日志和状态连续没推进到了卡住阈值（真正停滞）
    quiet_min: float           # 距上次观察到进展已静默的分钟数
    last_active_at: datetime   # 最近一次观察到进展的时刻
    reason: str = ""           # 白话中文说明


class LivenessTracker:
    """按任务追踪日志与状态活跃度，区分「健康慢跑」与「真实卡死停滞」。"""

    def __init__(self) -> None:
        # task_key -> (上次观察到的 (states_sig, last_log_line), 上次活跃时刻)
        self._seen: dict[str, tuple[tuple[str, str], datetime]] = {}

    def observe(self, task_key: str, *, states_sig: str, log_text: str,
                app_log_ts: datetime | None, now: datetime,
                limit_min: float) -> LivenessStatus:
        """结合任务快照日志、脚本状态变化与 app.log 最新时间戳评估任务活跃度。"""
        now, tail = now.astimezone(SERVER_TZ), last_log_line(log_text)
        sig = (str(states_sig or ""), tail)
        log_ts = next((dt for line in reversed(str(log_text or "").splitlines())
                       if (m := _ANY_ISO_TS.match(line.strip())) and (dt := _parse(f"{m.group(1)} {m.group(2)}"))), None)
        # 汇总任务自身日志与 app.log 里最新的合法时间戳（忽略明显超前于 now+60s 的异常时钟）
        horizon = now + timedelta(seconds=60)
        cands = [ts_bj for ts in (log_ts, app_log_ts) if ts is not None
                 and (ts_bj := (ts if ts.tzinfo else ts.replace(tzinfo=SERVER_TZ)).astimezone(SERVER_TZ)) <= horizon]
        fresh_ts = max(cands) if cands else None
        # 只有真正存在可观测日志来源（任务自带日志文本或 app.log 时间戳）时才能判定日志停滞；
        # 像 AUTO-MAS v5.9 那样快照不带日志正文时，不能把「本来就没给日志」误判成「日志停滞」。
        has_log_source = bool(tail) or fresh_ts is not None
        if (prev := self._seen.get(task_key)) is None:
            if fresh_ts is None:
                # 首次见到且快照与 app.log 均无时间戳：记下起点，中性状态（既不强判活跃也不误判停滞）
                self._seen[task_key] = (sig, now)
                return LivenessStatus(False, False, 0.0, now, "首次观察到任务，尚无日志时间戳")
            self._seen[task_key] = (sig, fresh_ts)
            quiet = max(0.0, (now - fresh_ts).total_seconds() / 60.0)
            return (LivenessStatus(True, False, quiet, fresh_ts, f"日志仍在持续推进（距上次输出 {quiet:.0f} 分钟）")
                    if quiet < limit_min else
                    LivenessStatus(False, True, quiet, fresh_ts, f"日志已停滞 {quiet:.0f} 分钟没有新动静（停滞阈值 {limit_min:.0f} 分钟）"))
        prev_sig, last_active = prev
        progressed = sig != prev_sig or (fresh_ts is not None and fresh_ts > last_active)
        if sig != prev_sig:
            last_active = max(last_active, now)
        if fresh_ts is not None and fresh_ts > last_active:
            last_active = fresh_ts
        self._seen[task_key] = (sig, last_active)
        quiet = max(0.0, (now - last_active).total_seconds() / 60.0)
        if progressed or (fresh_ts is not None and quiet < limit_min):
            return LivenessStatus(True, False, quiet, last_active, f"日志与任务状态仍在活跃推进（距上次进展 {quiet:.0f} 分钟）")
        if has_log_source and quiet >= limit_min:
            return LivenessStatus(False, True, quiet, last_active, f"日志与任务状态已连续停滞 {quiet:.0f} 分钟（停滞阈值 {limit_min:.0f} 分钟）")
        return LivenessStatus(False, False, quiet, last_active, f"暂未见新输出（已静默 {quiet:.0f} 分钟，未达停滞阈值或无在线日志流）")

    def drop(self, task_key: str) -> None:
        self._seen.pop(task_key, None)


@dataclass
class Timeout:
    at: datetime
    script: str
    what: str                  # AUTO-MAS's own wording of the timeout, kept for the log
    attempt: int = 0           # 0 when no attempt line was seen before it
    of: int = 0
    began: datetime | None = None
    unsent: bool = False       # check_timeouts failed to push it and handed it back


@dataclass
class ConfigSkip:
    at: datetime
    script: str                # AUTO-MAS's type name in the line ("MaaEnd"), for the log
    reason: str                # AUTO-MAS's own words, kept for the log
    uid: str = ""              # the script uid of the script-start line before it; "" when none was seen
    unsent: bool = False


def _when(s: str) -> datetime:
    return datetime.fromisoformat(s).replace(tzinfo=SERVER_TZ)


class AppLog:
    """Reads what app.log gained since last time and turns it into Timeouts.

    Stateful across reads: the attempt line (「尝试次数: 2/3」) comes long before
    the result line of the same attempt, often in an earlier read.
    """

    def __init__(self, path: Path | None):
        self.path = path
        self._offset = 0
        self._tail = ""
        self._attempt: dict[str, tuple[int, int, datetime]] = {}
        self._started_uid = ""
        self._ino: int | None = None
        self._said = ""                  # the read failure said last (one push per failure)
        # 每个脚本自己的「<脚本> 自动代理」行最近一次的时刻，供停滞检测按正在跑的那个脚本读取；
        # AUTO-MAS 别的杂项行不算这个脚本在推进。
        self.activity_at: dict[str, datetime] = {}
        # Config-check skips read so far and not yet taken (take_skips).
        self.skips: list[ConfigSkip] = []

    def feed(self, lines) -> list[Timeout]:
        out: list[Timeout] = []
        for line in lines:
            if (m_p := _PROGRESS.match(line)) and (ts := _parse(m_p.group(1))) is not None:
                if (prev := self.activity_at.get(m_p.group(2))) is None or ts > prev:
                    self.activity_at[m_p.group(2)] = ts
            if ("业务调度" in line or "已锁定" in line) and (m := _SCRIPT_START.match(line)):
                self._started_uid = m.group(2).lower()
            elif "未通过配置检查" in line and (m := _CONFIG_SKIP.match(line)):
                self.skips.append(ConfigSkip(_when(m.group(1)), m.group(2), m.group(3), self._started_uid))
            elif "尝试次数" in line or "任务结果" in line:
                if m := _ATTEMPT.match(line):
                    self._attempt[m.group(2)] = (int(m.group(3)), int(m.group(4)), _when(m.group(1)))
                elif m := _TIMEOUT.match(line):
                    out.append(Timeout(_when(m.group(1)), m.group(2), m.group(3), *self._attempt.get(m.group(2), (0, 0, None))))
        return out

    def poll(self) -> list[Timeout]:
        if self.path is None:
            return []
        try:
            st = self.path.stat()
            # AUTO-MAS rotates app.log when it starts: a new file (another inode), or one
            # shorter than what was read. A new file that already grew past the old offset
            # is still read from its start.
            if st.st_size < self._offset or (self._ino is not None and st.st_ino != self._ino):
                self._offset, self._tail = 0, ""
            self._ino = st.st_ino
            with self.path.open("rb") as fh:
                fh.seek(self._offset)
                data = fh.read()
        except FileNotFoundError:
            return []                    # AUTO-MAS has not written one yet
        except OSError as exc:
            if (said := f"{type(exc).__name__}: {exc}") != self._said:
                self._said = said
                log.warning("AUTO-MAS 的 app.log 读不了（%s），单次超时和开跑前没过检查的告警这段时间看不到", said)
            return []
        self._said = ""
        if not data:
            return []
        self._offset += len(data)
        text, _, self._tail = (self._tail + data.decode("utf-8", "replace")).rpartition("\n")
        return self.feed(text.splitlines())

    def take_skips(self) -> list[ConfigSkip]:
        got, self.skips = self.skips, []
        return got


def applog_path(automas_dir) -> Path | None:
    return Path(automas_dir) / "debug" / "app.log" if automas_dir else None


# ---------------------------------------------------------------- first timeout

def check_timeouts(eng, events: list[Timeout], now: datetime) -> list[Timeout]:
    """Push every timeout. Returns the ones that could not be sent: app.log is read
    only once, so the caller has to hand them back next tick."""
    from ark_relay.features import errwatch, handle  # noqa: PLC0415
    from ark_relay.features import trigger  # noqa: PLC0415
    unsent: list[Timeout] = []
    tasks = None
    for ev in events:
        if now - ev.at > timedelta(minutes=FRESH_MINUTES):
            if ev.unsent:
                # Handed back after failed sends until it went stale: said once, not dropped silently.
                log.warning("⏱️ %s %s 的超时告警 %d 分钟都没推出去，不再重试（第 %s 次%s）", ev.script,
                            ev.at.strftime("%H:%M"), FRESH_MINUTES, ev.attempt or "?", ev.what)
            continue
        day = ev.at.strftime("%Y-%m-%d")
        key = f"超时|{ev.script}|{ev.at:%H:%M:%S}"      # this one line, not the script
        # one fault, one push: one timeout line of app.log (its own time stamp), seen again when app.log is re-read
        if handle._already_alerted(eng, day, key):
            continue
        if tasks is None:
            tasks = trigger.read(eng.cfg.state_dir)
        title = texts.attempt_timeout(plan._GAME_OF.get(ev.script, ev.script), ev.script)
        body = texts.attempt_timeout_body(ev.attempt, ev.of, ev.began, ev.at)
        if trigger.hand_started_at(tasks, ev.began or ev.at, eng.cfg.state_dir):
            body = texts.HAND_STARTED_NOTE + "\n" + body
        if errs := eng.notifier.send(title, body, alert=True):
            log.error("超时告警没推出去，下一轮再试：%s", ev.script)
            ev.unsent = True
            unsent.append(ev)
            continue
        handle._mark_alerted(eng, day, key)
        log.warning("⏱️ %s 第 %s 次%s，已告警（AUTO-MAS 还在重试）", ev.script, ev.attempt or "?", ev.what,
                    extra=errwatch.group_pushed(title, errs, eng.notifier))
    return unsent


# ---------------------------------------------------------------- config-check skip

def _script_of(automas_dir, uid: str) -> tuple[str, str]:
    """(kind, first user's name) of script `uid` in AUTO-MAS's scripts.yaml; "" where
    unknown. Raises (OSError / ValueError) when scripts.yaml cannot be read."""
    if not automas_dir or not uid:
        return "", ""
    data = mastercfg.read(Path(automas_dir) / "config" / mastercfg.SCRIPTS)
    for entry, node in mastercfg.iter_nodes(data):
        if str(entry.get("uid") or "").lower() != uid.lower():
            continue
        kind = mastercfg.TYPE_KIND.get(str(entry.get("type") or ""), "")
        users = mastercfg.script_users(entry, node).values()
        names = [str(mastercfg.info_view(u).get("Name") or "") for u in users if isinstance(u, dict)]
        return kind, next((n for n in names if n), "")
    return "", ""


def _queue_times(automas_dir):
    """(queue, "HH:MM", hh, mm) for every time of every timed queue; a time that does not
    parse is skipped (plan._queues already said so: it normalises to HH:MM)."""
    for q in plan.schedule(automas_dir):
        for hhmm in q.get("times", []):
            try:
                hh, mm = (int(x) for x in hhmm.split(":")[:2])
            except ValueError:
                continue
            yield q, hhmm, hh, mm


def check_config_skips(eng, refusals: list[ConfigSkip], now: datetime) -> list[ConfigSkip]:
    """Push every config-check skip once, with AUTO-MAS's reason in plain words, and book a
    scheduled one onto the ledger. Its key is missed's own (漏跑|<day>/<queue>/<HH:MM>/<kind>),
    so the timed missing-item check (missed._check_partial_queues) does not say it again.
    Returns the skips whose push failed, for the next tick (app.log is read once); while any
    is left, shutdown.decide holds the machine on ("pending"), as for a held failure."""
    from ark_relay.core.config import RunRecord, both_clocks  # noqa: PLC0415
    from ark_relay.features import errwatch, handle, shutdown, trigger  # noqa: PLC0415
    unsent, tasks = [], None
    for ref in refusals:
        try:
            kind, user = _script_of(eng.cfg.automas_dir, ref.uid)
        except (OSError, ValueError) as exc:
            log.debug("scripts.yaml 读不了（%s: %s），%s 按 app.log 名字报", type(exc).__name__, exc, ref.script)
            log.info("调度程序的脚本设置读不了，开跑前没过检查这一条按日志里的名字报", exc_info=True)
            kind, user = "", ""
        kind = kind or ref.script
        if tasks is None:
            tasks = trigger.read(eng.cfg.state_dir)
        hand = trigger.hand_started_at(tasks, ref.at, eng.cfg.state_dir)
        shift = None
        if not hand:
            scripts = plan._scripts(Path(eng.cfg.automas_dir) / "config") if not ref.uid and eng.cfg.automas_dir else {}
            for q, hhmm, hh, mm in _queue_times(eng.cfg.automas_dir):
                for back in (0, 1):
                    due = (ref.at - timedelta(days=back)).replace(hour=hh, minute=mm, second=0, microsecond=0)
                    if not due - timedelta(minutes=5) <= ref.at < due + timedelta(minutes=eng.cfg.partial_window):
                        continue
                    items = [str(i).lower() for i in plan.runs_at(q, hhmm, due)]
                    hit = ref.uid in items if ref.uid else any((scripts.get(i) or {}).get("kind") == kind for i in items)
                    if hit and (shift is None or due > shift[2]):
                        shift = (q, hhmm, due)
        if shift is not None:
            q, hhmm, due = shift
            # Past the missing-item window the missed check no longer looks either (app.log
            # keeps earlier days until AUTO-MAS restarts).
            if now - ref.at > timedelta(minutes=eng.cfg.partial_window):
                if ref.unsent:
                    log.warning("🔌 %s %s 开跑前没过检查的告警到缺项核对的时限都没推出去，不再重试（%s）", kind, ref.at.strftime("%H:%M"), ref.reason)
                continue
            queue, day = q["name"], due.strftime("%Y-%m-%d")
            key, who = f"{day}/{queue}/{hhmm}/{kind}", user or kind
            rec = RunRecord(run_id=f"{ref.at:%Y-%m-%d}/{who}/{kind}-skip-{ref.at:%H-%M-%S}", script=kind, user=who,
                            started=ref.at, finished=ref.at, ok=False, failed_tasks=[],
                            raw={"automas_config_skip": ref.reason, "queue": queue})
            # The same refusal line read again (a restart re-reads app.log): known by what it is,
            # not by the run_id, whose user part depends on reading scripts.yaml that time.
            if not any(e.get("script") == kind and e.get("started") == rec.started.isoformat()
                       and (e.get("raw") or {}).get("automas_config_skip") == ref.reason
                       for e in eng.state.read_ledger(f"{ref.at:%Y-%m-%d}")):
                eng.state.append_ledger(rec)
                # The shift's last result, seen by this process (a line read again after a restart is not:
                # shutdown._seen_landing keeps a relay restarted after the shift from powering off).
                if ref.at >= eng._started_at:
                    eng._handled_any = True
                    shutdown.note_handled(eng, now)
            # one fault, one push: one script refused at one queue run (missed's own key), re-read after a restart
            if handle._settled(eng, day, key):
                continue
        else:
            if now - ref.at > timedelta(minutes=FRESH_MINUTES):
                if ref.unsent:
                    log.warning("🔌 %s %s 开跑前没过检查的告警 %d 分钟都没推出去，不再重试（%s）", kind, ref.at.strftime("%H:%M"), FRESH_MINUTES, ref.reason)
                continue
            queue, day, key = "", ref.at.strftime("%Y-%m-%d"), f"配置检查|{kind}|{ref.at:%H:%M:%S}"
            # one fault, one push: one refusal line of app.log (its own time stamp), seen again when app.log is re-read
            if handle._already_alerted(eng, day, key):
                continue
        game = plan._GAME_OF.get(kind, kind)
        title = texts.missing(texts.not_run_in(kind, queue or "手动开的一趟"))
        body = (f"AUTO-MAS 开跑前检查没过：{texts.config_skip_why(ref.reason)}。\n{game}这一项 {both_clocks(ref.at)} 没开跑就被跳过了，游戏没开，{f'{queue}这一班的' if queue else '这一趟的'}{game}没做。\n设置不改的话，下次排到它还会一样被跳过，要有人去改。")
        if hand:
            body = texts.HAND_STARTED_NOTE + "\n" + body
        if errs := eng.notifier.send(title, body, alert=True):
            log.error("开跑前没过检查的告警没推出去，下一轮再试：%s", kind)
            ref.unsent = True
            unsent.append(ref)
            continue
        (handle._settle if shift is not None else handle._mark_alerted)(eng, day, key)
        log.warning("🔌 %s %s 开跑前没过 AUTO-MAS 的配置检查，没开跑：%s，已告警", queue or "手动开的一趟", kind,
                    ref.reason, extra=errwatch.group_pushed(title, errs, eng.notifier))
    return unsent


# ---------------------------------------------------------------- shift overrun

def _parse(v) -> datetime | None:
    try:
        t = datetime.fromisoformat(str(v))
    except (TypeError, ValueError):
        return None
    return (t if t.tzinfo else t.replace(tzinfo=SERVER_TZ)).astimezone(SERVER_TZ)


def _timed_out(e: dict) -> bool:
    """A record AUTO-MAS ended on its time limit. MAA's and MaaEnd's own result keys count
    too: a MaaEnd that did every task and then hung is booked ok with no failed task
    (collector._judge_result, maaend_done_then_hung) and kept its 「超时」 only in
    raw["maaend_result"] (audit 11-08 B-D17)."""
    raw = e.get("raw") or {}
    words = list(e.get("failed_tasks") or []) + [str(raw.get(k) or "")
                                                  for k in ("general_result", "maa_result", "maaend_result")]
    return any("超时" in str(w) for w in words)


def _since_others(entries: list[dict], due: datetime, start: datetime, script: str) -> datetime:
    """这一班里轮到 `script` 的时刻（估算它开跑）：这一班别的脚本最晚一条记录的结束，没有就是这一趟的开跑时刻。
    只算排定时刻（早 5 分钟内也算）以后、不是人手动开的记录。"""
    since = start
    for e in entries:
        s = _parse(e.get("started"))
        if (s is None or s < due - timedelta(minutes=5) or (e.get("raw") or {}).get("hand_started")
                or str(e.get("script") or "") == script):
            continue
        since = max(since, _parse(e.get("finished")) or s)
    return since


def _attempt_start(eng, script: str, since: datetime) -> datetime:
    """`script` 这一次尝试的开跑时刻：AUTO-MAS app.log 里它最新一行「尝试次数: n/m」；比 `since` 早的
    （上一趟的）不算。看门狗结束了卡住的脚本、AUTO-MAS 重试时会再写这一行，硬上限就从重试那一刻重新算。"""
    got = (getattr(getattr(eng, "_applog", None), "_attempt", None) or {}).get(script)
    return max(since, got[2]) if got else since


def _latest_runs(eng, now: datetime):
    """(queue, "HH:MM", due) for the latest due of every time of every timed queue, when that time
    runs something on that day."""
    for q, hhmm, hh, mm in _queue_times(eng.cfg.automas_dir):
        due = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if due > now:
            due -= timedelta(days=1)
        if plan.runs_at(q, hhmm, due):
            yield q, hhmm, due


def _open_shifts(eng, now: datetime):
    """(queue, due, missing scripts) for each shift that came due on this boot and still has scripts
    without a record. A script the missing-item check already reported (handle's key, also set by
    check_config_skips) is that fault's one push and is left out."""
    from ark_relay.features import handle, shutdown  # noqa: PLC0415
    booted = eng._boot_time(now)
    if booted is None or eng._shutdown_issued:
        return
    entries = eng._recent_entries(now)
    for q in shutdown._shift_queues(eng, now, booted):
        due = q["due"].astimezone(SERVER_TZ)
        day, hhmm = due.strftime("%Y-%m-%d"), due.strftime("%H:%M")
        if missing := [k for k in shutdown._missing_kinds(eng, q, entries)
                       if not handle._settled(eng, day, f"{day}/{q['name']}/{hhmm}/{k}")]:
            yield q, due, missing


def overdue_moments(eng, now: datetime) -> list[tuple[datetime, str]]:
    """Engine.next_deadline: wake when a shift still lacking a record passes the shift cap. Nothing
    else may wake the loop then (no script running, AUTO-MAS not answering)."""
    return [(end, f"核对「{q['name']}」{due:%H:%M} 那趟有没有出结果")
            for q, due, _ in _open_shifts(eng, now) if (end := due + timedelta(minutes=SHIFT_HARD_CAP_MIN)) > now]


def last_log_line(log_text, limit: int = 200) -> str:
    """The last non-empty line of AUTO-MAS's task log, at most `limit` characters."""
    for line in reversed(str(log_text or "").splitlines()):
        if s := line.strip():
            return s if len(s) <= limit else s[: limit - 1] + "…"
    return ""


def _queue_task(snap, uid, name: str = ""):
    """Find the queue's task in runtime-snapshot, preferring an unfinished entry
    over historical terminal tasks of the same queue or name."""
    from ark_relay.core import engine as _engine  # noqa: PLC0415
    fallback = None
    for task in (snap or {}).get("tasks") or []:
        if not isinstance(task, dict):
            continue
        info = (task.get("task") or {}).get("info") if isinstance(task.get("task"), dict) else None
        if not ((uid and task.get("queueId") == uid)
                or (name and not task.get("queueId") and isinstance(info, dict) and str(info.get("name") or "") == name)):
            continue
        if _engine._task_unfinished(task):
            return task
        fallback = fallback or task
    return fallback


def _not_the_shift(eng, task, app=False) -> bool:
    """True when this task is one a person started at AUTO-MAS (trigger.py).

    Such a task is not the shift, so the overrun alarm (which says the shift
    started at its due time is still running) does not apply; its failures and
    timeouts still alarm (handle, check_timeouts). A task the relay has not seen
    is treated as the shift. `app`: the task's entry when the caller has read it
    already (_app_task).
    """
    from ark_relay.features import trigger  # noqa: PLC0415
    t = _app_task(eng, task) if app is False else app
    return t is not None and trigger.hand_started_task(t, eng.cfg.state_dir)


def _app_task(eng, task):
    """This runtime-snapshot task as the relay remembered it (trigger.Task), None when unseen."""
    from ark_relay.features import trigger  # noqa: PLC0415
    if not (tid := str(task.get("taskId") or "")):
        return None
    return next((t for t in trigger.read(eng.cfg.state_dir) if t.id == tid or (len(tid) >= 8 and t.id.startswith(tid))), None)


def _running_overrun(eng, now: datetime, tracker: LivenessTracker, task, name: str, hhmm: str,
                     due: datetime, entries: list[dict]) -> "tuple[str, str, str] | None":
    """这一班的任务 AUTO-MAS 还显示在跑：在跑的脚本卡住、它这一次尝试过了硬上限、或整班过了硬上限时，
    返回（标题, 正文, 判定原因）；都没有返回 None。人手动开的那一趟不算这一班（_not_the_shift）。"""
    from ark_relay.core import engine as _engine  # noqa: PLC0415
    from ark_relay.features import trigger  # noqa: PLC0415
    app = _app_task(eng, task)
    if _not_the_shift(eng, task, app):
        return None
    # 这一趟真正开跑的时刻：手机「现在跑」、补跑这类晚于排定时刻建的任务（manual），从中继第一次看见它算起
    # （#151：00:52 重跑 21:30 那一班，7 秒后就按 21:30 报了已跑 202 分钟）。AUTO-MAS 到点自己建的
    # （timed）还按排定时刻：中继半路重启才第一次看见它，也不能把这一班的起点挪后。
    start = (app.created if app is not None and app.source == trigger.MANUAL
             and app.created.replace(second=0, microsecond=0) > due else due)
    items = _engine._task_items(task)
    states = "、".join(f"{i.get('name')} {i.get('status')}" for i in items)
    # 没跑完的里排第一个（运行，或卡在等待/启动中）就是这一班正在跑的那个
    script = next((str(i.get("name") or "") for i in items if str(i.get("status") or "") not in _engine._SNAPSHOT_DONE), "")
    # 只认这个脚本自己的「<脚本> 自动代理」行，而且是这一趟开跑以后的
    seen = (getattr(getattr(eng, "_applog", None), "activity_at", None) or {}).get(script)
    limit = stall_min(script)
    live = tracker.observe(f"{due:%Y-%m-%d}|{name}|{hhmm}|{task.get('taskId') or ''}", states_sig=states,
                           log_text=str(task.get("log") or ""), now=now, limit_min=limit,
                           app_log_ts=seen if seen is not None and seen >= start - timedelta(minutes=2) else None)
    ran = (now - start).total_seconds() / 60
    took = (now - _attempt_start(eng, script, _since_others(entries, due, start, script))).total_seconds() / 60
    if ran >= SHIFT_HARD_CAP_MIN:
        why = f"整班已跑 {ran:.0f} 分钟，过了一班最多给的 {SHIFT_HARD_CAP_MIN} 分钟"
    elif script and took >= (cap := task_hard_cap(script)):
        why = f"{script} 这一次已跑 {took:.0f} 分钟，过了它一次最多给的 {cap} 分钟（日志还在刷也算）"
    elif script and live.stalled:
        why = f"{script} 日志和任务状态已经 {live.quiet_min:.0f} 分钟没推进（{limit} 分钟不动就算卡住）"
    else:
        return None
    body = texts.shift_overrun_body(name, due, now, states, last_log_line(task.get("log")), why,
                                    started=start if start != due else None)
    return texts.shift_overrun(name), body, why


def check_overrun(eng, now: datetime, snap) -> None:
    """一班一条「超时/卡住」群告警，只看三样（见文件头那张表）：

    - AUTO-MAS 运行快照里这一班还在跑：在跑的脚本卡住、它这一次尝试过了硬上限、整班过了硬上限
      （_running_overrun）；日志在推进、也没过硬上限的慢跑不报；
    - 快照里没在跑（AUTO-MAS 问不到、任务没了），这次开机后到点的一班却还有脚本没记录：整班过了
      SHIFT_HARD_CAP_MIN 就报「一直没出结果」。AUTO-MAS 说还在跑或排队等着的脚本归上一条管。
    `snap` 为 None（AUTO-MAS 问不到）时只看第二样。两样同一个键：一班只报一次。
    """
    from ark_relay.core import engine as _engine  # noqa: PLC0415
    tracker = getattr(eng, "_liveness_tracker", None) or LivenessTracker()
    eng._liveness_tracker = tracker
    entries = None
    for q, hhmm, due in _latest_runs(eng, now):
        if snap is None or (task := _queue_task(snap, q.get("uid"), q["name"])) is None or not _engine._task_unfinished(task):
            continue
        if _alerted(eng, q["name"], due):
            continue
        if entries is None:
            entries = eng._recent_entries(now)
        if got := _running_overrun(eng, now, tracker, task, q["name"], hhmm, due, entries):
            _push(eng, q["name"], due, *got)
    for q, due, missing in _open_shifts(eng, now):
        if now < due + timedelta(minutes=SHIFT_HARD_CAP_MIN) or _alerted(eng, q["name"], due):
            continue
        if snap is not None and not (missing := [k for k in missing if not _engine._script_unfinished(snap, k)]):
            continue
        why = f"{'、'.join(missing)} 还没有记录，AUTO-MAS 也没显示它在跑"
        _push(eng, q["name"], due, texts.shift_no_result(q["name"]),
              texts.shift_no_result_body(q["name"], due, now, "、".join(missing), SHIFT_HARD_CAP_MIN), why)


def _alarm_key(name: str, due: datetime) -> tuple[str, str]:
    """(day, key) of the one overrun alarm of shift run `name` due at `due`."""
    return due.strftime("%Y-%m-%d"), f"队列超时|{name}|{due:%H:%M}"


def _alerted(eng, name: str, due: datetime) -> bool:
    from ark_relay.features import handle  # noqa: PLC0415
    # one fault, one push: one shift run (queue + its due time) stuck, overlong or without a result, re-checked every minute
    return handle._already_alerted(eng, *_alarm_key(name, due))


def _push(eng, name: str, due: datetime, title: str, body: str, why: str) -> None:
    from ark_relay.features import errwatch, handle  # noqa: PLC0415
    if errs := eng.notifier.send(title, body, alert=True):
        log.error("队列超时告警没推出去，下一轮再试：%s", name)
        return
    handle._mark_alerted(eng, *_alarm_key(name, due))
    log.warning("⏰ %s %s 那一班：%s，已告警", name, f"{due:%H:%M}", why, extra=errwatch.group_pushed(title, errs, eng.notifier))


def next_moments(eng, now: datetime, running: bool) -> list[tuple[datetime, str]]:
    """While anything runs, come back every RUNNING_RECHECK_S seconds.

    That one moment covers both checks: a timeout line can only appear while a
    script runs, and a shift can only overrun while it is still running - so an
    idle machine adds no wake-ups at all.

    One more wake STOPPED_RECHECK_S after running is first seen false: a config-check
    skip of the queue's last item lands in app.log after the record that woke the loop,
    when nothing runs any more (10-16: OK-WW's record 09:34:04.906, MaaEnd's skip line
    09:34:05.023). Kept until it passes, so a second ask in the meantime gets it too.
    """
    if running:
        eng._watch_running, eng._watch_stopped = True, None
        return [(now + timedelta(seconds=RUNNING_RECHECK_S), "在跑巡查：读 AUTO-MAS 日志、核对有没有超时")]
    if getattr(eng, "_watch_running", False):
        eng._watch_running, eng._watch_stopped = False, now + timedelta(seconds=STOPPED_RECHECK_S)
    stop = getattr(eng, "_watch_stopped", None)
    if stop is not None and stop > now:
        return [(stop, "队列刚停：再读一次 AUTO-MAS 日志，看有没有开跑前被跳过的项")]
    eng._watch_stopped = None
    return []
