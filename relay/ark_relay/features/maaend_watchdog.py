"""End MaaEnd.exe when it hangs, so AUTO-MAS judges and retries the run now.

When MaaEnd.exe exits, AUTO-MAS judges the run from MaaEnd's log at once:
unfinished tasks are retried, a finished run just closes. Without this, AUTO-MAS
ends MaaEnd only after 40 minutes without a log line.

Judged only while AUTO-MAS's runtime-snapshot says MaaEnd is exactly 「运行」
(no snapshot -> no judgment, no kill). Hung means one of:

Then only MaaEnd.exe is ended, plus its two plugins by their own PIDs - never
with `taskkill /T`: MaaEnd can launch Endfield.exe itself, so the game may sit
in MaaEnd's process tree, and the game is never killed here. One alarm per
MaaEnd PID, whether the kill worked or not.

No timer of its own: collect_watch's thread calls `tick` on every wake, at
least once a minute.
"""
from __future__ import annotations

import logging
import os
import re
import time
from datetime import datetime
from pathlib import Path

from ark_relay.core import config, texts, winproc
from ark_relay.core.config import SERVER_TZ

log = logging.getLogger("ark.maaend_watchdog")

SCRIPT = "MaaEnd"                  # the script's name in AUTO-MAS's task_info
RUNNING = "运行"
MAAEND_EXE = "maaend.exe"
GO_SERVICE = "go-service.exe"
PLUGINS = (GO_SERVICE, "cpp-algo.exe")   # both live in <maaend>\agent\, started ~16 s after MaaEnd
STALL_SECONDS = 10 * 60
PLUGIN_GRACE_SECONDS = 3 * 60      # 启动前 3 分钟插件可能尚未拉起，不判失踪
GONE_CONFIRM_SECONDS = 60          # 插件缺席且日志停滞持续确认时长（秒）
PLUGIN_GONE_STALL_SECONDS = 60     # 插件缺席时要求框架日志同步停滞至少 60 秒才判异常（绝不盲杀健康推进中的进程）
CHECK_EVERY_SECONDS = 30           # MaaFW 每 ~2 秒唤醒线程一次，看门狗每 30 秒核一次进程表即可
# After taskkill said 「成功」, how long MaaEnd's PID is given to leave the process
# list before the machine check of the kill (#31) calls it still there; 「成功」
# alone is not taken as MaaEnd gone. Looked at on the next checks
# (CHECK_EVERY_SECONDS), never waited for here.
GONE_WAIT_SECONDS = 10
# The one-time 「协议更新」 dialog (2026-11-20, #187): MaaEnd has no node for it, and each task
# waited 5 min 33 s and failed, 83 minutes for the 早班, with maafw.log writing all along (so the
# stall check never fired). MaaFW's OCR read the dialog once at each task's start, 1-2 s in
# (09:34:28, 09:40:03, 09:45:35 … in the rotated logs). Held: read, and read again
# AGREEMENT_AGAIN_SECONDS or more later - on 11-20 at 09:40:03, the second task's start. One
# read, or two on the same screen, is not enough; once anyone clicks 同意 the line stops.
# A task failing is not used: after a click it fails for its own reasons.
AGREEMENT_AGAIN_SECONDS = 60
_CRASH_MARKS = ("Exception 0x", "panic:", "fatal error")
_CODE = re.compile(r"Exception (0x[0-9A-Fa-f]+)")
_HEAD_BYTES = 64


def _snapshot():
    from ark_relay.core.engine import _automas_snapshot  # noqa: PLC0415 - engine imports half the relay
    return _automas_snapshot()


def _tasklist() -> "list[tuple[str, int]] | None":
    """返回当前所有进程的 (进程名, PID) 列表；底层走 winproc.snapshot()，进程表不可读返回 None。"""
    state, rows = winproc.snapshot()
    if state is winproc.ProcState.UNKNOWN:
        return None
    out = [(p.name, p.pid) for p in rows if p.name]
    return out or None


def _pid_alive(pid: int, image: str, procs_fn=None) -> "bool | None":
    """复核指定 (PID, 进程名) 是否仍在进程表里；读不到返回 None。"""
    rows = (_tasklist if procs_fn is None else procs_fn)()
    if rows is None:
        return None
    want = image.lower()
    return any(p == pid and n.lower() == want for n, p in rows)


def _taskkill(pid: int, image: str) -> "tuple[bool, str]":
    """只结束指定的单个 PID（先核验进程名防 PID 复用，严禁 tree=True 连杀 Endfield.exe）。

    - 底层走 Win32 原生 winproc.terminate_pid(..., tree=False)；
    - 若目标进程在终止瞬间正处于退出收尾（Windows 上可能短暂报拒绝访问，对应历史 #210/#211
      cpp-algo.exe 竞态），最多复查 3 次确认已自行退出即算成功，不发误报。
    """
    try:
        ok, why = winproc.terminate_pid(pid, expected_name=image, tree=False, timeout=30.0)
    except Exception as exc:
        log.debug("结束 PID %s（%s）原始异常（%s）", pid, image, type(exc).__name__, exc_info=True)
        log.warning("结束 %s 失败：结束命令执行失败", image)
        return False, "结束命令执行失败"
    if ok:
        return True, ""
    # 复核是否属于进程刚退出导致的短暂竞态（例如插件在 MaaEnd 退出后几毫秒自行中止）
    for attempt in range(3):
        if _pid_alive(pid, image) is False:
            log.info("结束 PID %s（%s）后复核：进程已自行退出（原反馈：%s）", pid, image, why)
            return True, ""
        if attempt < 2:
            time.sleep(0.2)
    log.warning("结束 PID %s（%s）失败：%s", pid, image, why)
    return False, why


def _plugin_paths() -> "dict[int, str]":
    """查询所有 go-service.exe / cpp-algo.exe 的 PID -> 完整可执行文件路径；读不到返回 {}。"""
    state, infos = winproc.find_by_name(PLUGINS)
    if state is winproc.ProcState.UNKNOWN:
        return {}
    return {p.pid: p.exe for p in infos if p.exe}


def _maaend_running(snap) -> bool:
    from ark_relay.core.engine import _task_items  # noqa: PLC0415
    return any(str(i.get("name") or "") == SCRIPT and str(i.get("status") or "") == RUNNING
               for t in (snap or {}).get("tasks") or []
               for i in _task_items(t))


class Watchdog:
    """Pure state machine; everything outside (clock, snapshot, processes, kill) is injectable."""

    def __init__(self, notifier, debug_dir, *, clock=time.monotonic, snapshot=_snapshot,
                 processes=_tasklist, kill=_taskkill, plugin_paths=_plugin_paths,
                 active: "bool | None" = None, state_dir=None, wall=None):
        self.notifier = notifier
        self.state_dir = state_dir      # where the machine check of a kill (#31) keeps its verdict
        # Wall clock for the 「超时|MaaEnd|…」 mark (`clock` is monotonic): the machine's time,
        # which runwatch.retry_clock reads on SERVER_TZ.
        self.wall = wall or (lambda: datetime.now(tz=SERVER_TZ))
        self._killed: "dict | None" = None   # the last kill, until it is known whether MaaEnd went
        self.stderr = Path(debug_dir) / "go-service.stderr.log"
        # Plugins are only ended when they run from MaaEnd's own agent folder: the
        # names alone could belong to anything else on the machine.
        # Trailing separator, or <maaend>\agent2\ would pass as agent too.
        self.agent_dir = str(Path(debug_dir).parent / "agent").lower() + os.sep
        self.clock, self.snapshot, self.processes, self.kill = clock, snapshot, processes, kill
        self.plugin_paths = plugin_paths
        self.active = config.IS_WINDOWS if active is None else active
        now = clock()
        self._lines: "int | None" = None
        self._last_stamp = ""           # 最新读到的框架日志时间戳（与行数共同作为推进信号）
        self._progress_at = now         # 最近一次框架日志推进（或 MaaEnd 不在运行）的时刻
        self._last_check = float("-inf")
        self._pid: "int | None" = None
        self._pid_seen_at = now
        self._gone_since: "float | None" = None
        self._crash = ""                # 当前 MaaEnd 的插件 stderr 首次崩溃行
        self._handled: set[int] = set()
        self._pid_lines: "int | None" = None   # 当前 MaaEnd PID 的行数基线
        self._pid_stamp = ""                   # 当前 MaaEnd PID 首次见到时的日志时间戳基线
        # lines_seen at the immediately preceding 30 s check ONLY when that check cleanly
        # observed no running MaaEnd (WAITING/DONE or no MaaEnd.exe); None initially, while
        # a PID is running, or after snap/processes returned None so a new PID can never
        # inherit an old PID's or pre-outage lines and get killed blind.
        self._checked_lines: "int | None" = None
        self._blind: set[int] = set()           # PIDs already reported as unreadable
        # Blocking dialogs (_dialog_held: 「协议更新」 and 「登录认证已失效」): when each
        # dialog's line was read (recorded on every tick, not only the 30 s look), counted for
        # the MaaEnd running since _dialog_since. Like every other kill here, one group alarm
        # per MaaEnd ended (holding back retries' ones would be a mute, which only the user decides).
        self._dialog_counts = {"agreement": 0, "logout": 0}
        self._dialog_sightings: dict[str, list[float]] = {"agreement": [], "logout": []}
        self._dialog_since = now
        # Start from now, like collect_watch does for maafw.log: an old crash in the
        # file belongs to a MaaEnd that is already gone.
        self._err_offset, self._err_head = self._stderr_now()

    # ---------------------------------------------------------------- the loop

    def _saw_progress_for_pid(self) -> bool:
        """当前 MaaEnd PID 启动以来是否真实读到过框架日志推进（避免在盲区下误杀）。"""
        return (
            self._lines != self._pid_lines
            or (bool(self._last_stamp) and self._last_stamp > self._pid_stamp)
        )

    def _judge_hang_reason(self, pid: int, procs, now: float, last_stamp: str) -> "tuple[str | None, bool]":
        """综合崩溃日志、插件缺席+日志停滞、阻塞弹窗与 10 分钟静默判定是否真卡死。

        返回 `(reason, blind_triggered)`：
        - 彻底废除「满 3 分钟不见 go-service.exe 即盲杀」：只要框架日志持续推进，绝不误杀；
        - 仅当 `go-service.exe` 缺席 **且** 框架日志已停滞达到阈值（真实卡死/活锁）时才处置；
        - 100% 保留 #187 协议更新与登录认证已失效弹窗提前结束逻辑。
        """
        if self._crash:
            m = _CODE.search(self._crash)
            return texts.maaend_crash_reason(m.group(1) if m else ""), False

        quiet_s = now - max(self._progress_at, self._pid_seen_at)
        has_progress = self._saw_progress_for_pid()
        go_absent = (
            now - self._pid_seen_at >= PLUGIN_GRACE_SECONDS
            and not any(n.lower() == GO_SERVICE for n, _ in procs)
        )
        if go_absent and quiet_s >= PLUGIN_GONE_STALL_SECONDS:
            if self._gone_since is None:
                self._gone_since = now
            elif now - self._gone_since >= GONE_CONFIRM_SECONDS:
                return texts.maaend_plugin_gone_reason(int(now - self._gone_since)), False
        else:
            # 只要 go-service.exe 在跑，或框架日志仍在正常推进，就重置失踪计时器，绝不误杀
            self._gone_since = None

        if self._dialog_held("logout"):
            return texts.maaend_logged_out_reason(), False
        if self._dialog_held("agreement"):
            return texts.maaend_agreement_reason(), False

        if quiet_s >= STALL_SECONDS:
            if not has_progress:
                # 这一趟一行日志都没读到：可能是目录变了或权限问题，只报读不到，绝不盲杀
                return None, True
            return texts.maaend_stall_reason(int(quiet_s // 60), last_stamp[11:19] if last_stamp else ""), False
        return None, False

    def tick(self, lines_seen: int, last_stamp: str, agreement_seen: int = 0, logout_seen: int = 0) -> "str | None":
        """单次巡检：`lines_seen` / `last_stamp` / `agreement_seen` / `logout_seen` 来自 collect_watch.Watcher。"""
        if not self.active:
            return None
        now = self.clock()
        for kind, count in (("agreement", agreement_seen), ("logout", logout_seen)):
            if count > self._dialog_counts[kind]:
                self._dialog_sightings[kind].append(now)
            self._dialog_counts[kind] = count
        if lines_seen != self._lines or (last_stamp and last_stamp > self._last_stamp):
            self._lines = lines_seen
            if last_stamp and last_stamp > self._last_stamp:
                self._last_stamp = last_stamp
            self._progress_at = now
        if now - self._last_check < CHECK_EVERY_SECONDS:
            return None
        # What was read since the previous look belongs to whichever MaaEnd runs now when none
        # was running before; bounded to CHECK_EVERY_SECONDS (< AGREEMENT_AGAIN_SECONDS) so a
        # brand-new PID can never inherit an old sighting and die on its first check.
        since_last = self._last_check
        self._last_check = now
        self._verify_kill(now)

        snap = self.snapshot()
        if snap is None:
            self._checked_lines = None
            return None                 # 读不到 AUTO-MAS 快照：绝不盲杀
        if not _maaend_running(snap):
            # Waiting or done: the 10 minutes start over once it is 「运行」 again.
            self._progress_at, self._gone_since = now, None
            self._checked_lines = lines_seen
            self._dialog_reset(now, drop_all=True)
            return None
        procs = self.processes()
        if procs is None:
            self._checked_lines = None
            return None
        pid = next((p for n, p in procs if n.lower() == MAAEND_EXE), None)
        if pid is None:
            # Windows 会复用 PID，进程消失后清空状态，防止新进程继承旧计数
            self._pid, self._gone_since = None, None
            self._checked_lines = lines_seen
            self._handled.clear()
            self._blind.clear()
            self._dialog_reset(now, drop_all=True)
            return None
        if pid != self._pid:
            prev_pid = self._pid
            self._pid, self._pid_seen_at, self._gone_since, self._crash = pid, now, None, ""
            clean_idle = prev_pid is None and self._checked_lines is not None
            self._pid_lines = self._checked_lines if clean_idle else self._lines
            self._pid_stamp = last_stamp or self._last_stamp
            baseline = max(since_last, now - CHECK_EVERY_SECONDS) if (
                clean_idle and since_last != float("-inf")) else now
            self._dialog_reset(baseline)
            self._err_offset, self._err_head = self._stderr_now()
        self._checked_lines = None
        if self._starting(procs):
            self._pid_seen_at = self._progress_at = now
            self._gone_since = None
            return None
        # one fault, one push: one hung MaaEnd, by its PID (forgotten once MaaEnd is gone)
        if pid in self._handled:
            return None
        self._read_stderr()

        reason, is_blind = self._judge_hang_reason(pid, procs, now, last_stamp)
        if is_blind:
            quiet_s = now - max(self._progress_at, self._pid_seen_at)
            return self._blind_alarm(pid, int(quiet_s // 60))
        if reason is None:
            return None
        return self._end(pid, procs, reason, now)

    def _dialog_reset(self, since: float, *, drop_all: bool = False) -> None:
        """A new MaaEnd, or none running: keep only sightings from `since` on (or none at all)."""
        self._dialog_since = since
        for kind in self._dialog_sightings:
            self._dialog_sightings[kind] = [] if drop_all else [t for t in self._dialog_sightings[kind] if t >= since]

    def _dialog_held(self, kind: str) -> bool:
        """Is this MaaEnd held at dialog `kind`: read, and read again AGREEMENT_AGAIN_SECONDS or more later?"""
        seen = [t for t in self._dialog_sightings[kind] if t >= self._dialog_since]
        return bool(seen) and seen[-1] - seen[0] >= AGREEMENT_AGAIN_SECONDS

    def _starting(self, procs) -> bool:
        try:
            from ark_relay.features.efstart import helper_alive  # noqa: PLC0415 - pulls the desktop code
            return helper_alive(self.state_dir, procs)
        except Exception:  # never in the watchdog's way; without it the old behaviour holds
            log.debug("看门狗：读不了开游戏助手的状态", exc_info=True)
            return False

    # ---------------------------------------------------------------- effects

    def _blind_alarm(self, pid: int, minutes: int) -> "str | None":
        # one fault, one push: one MaaEnd whose log cannot be read, by its PID (forgotten once MaaEnd is gone)
        if pid in self._blind:
            return None
        self._blind.add(pid)
        # The group alarm first; the WARNING repeating it stays out of the group only
        # when that alarm really reached it (errwatch.group_pushed), as in _end.
        pushed = {}
        try:
            errs = self.notifier.send(texts.MAAEND_WATCH_BLIND, texts.maaend_watch_blind_body(minutes), alert=True)
            from ark_relay.features import errwatch  # noqa: PLC0415
            pushed = errwatch.group_pushed(texts.MAAEND_WATCH_BLIND, errs, self.notifier)
        except Exception:
            log.exception("看门狗读不到日志的报警没发出去")
        log.warning("看门狗读不到 maafw.log：MaaEnd（PID %s）运行 %d 分钟，一行都没读到，不判卡死", pid, minutes,
                    extra=pushed)
        return texts.MAAEND_WATCH_BLIND

    def _end(self, pid: int, procs, reason: str, now: float) -> str:
        self._handled.add(pid)
        ok, why = self.kill(pid, "MaaEnd.exe")
        if ok:
            from ark_relay.features.maa_start_watchdog import mark_restart  # noqa: PLC0415
            mark_restart(self.state_dir, "MaaEnd", self.wall())
        # Plugins left running (skipped or kill failed), in path form: the texts gate
        # refuses a bare English name or a PID.
        left = []
        if ok:
            paths = self.plugin_paths()
            fresh_procs: "list[tuple[str, int]] | None" = None
            fresh_checked = False
            for name, p in procs:
                if name.lower() not in PLUGINS:
                    continue
                if p not in paths:
                    if not fresh_checked:
                        fresh_procs = self.processes()
                        fresh_checked = True
                    if fresh_procs is not None and not any(q == p and n.lower() == name.lower() for n, q in fresh_procs):
                        log.info("MaaEnd 的插件 %s（%s）已随 MaaEnd 自行退出", name, p)
                        continue
                if not str(paths.get(p, "")).lower().startswith(self.agent_dir):
                    log.warning("%s（%s）不在 MaaEnd 的 agent 目录下（%s），不结束", name, p, paths.get(p, "读不到路径"))
                    left.append(paths.get(p) or "agent\\" + name)
                    continue
                done, w = self.kill(p, name)
                if not done:
                    log.warning("MaaEnd 的插件 %s（%s）没结束掉：%s", name, p, w)
                    left.append("agent\\" + name)
        self._crash, self._gone_since, self._progress_at = "", None, now
        self._dialog_reset(now, drop_all=True)
        title = texts.MAAEND_STUCK_KILLED if ok else texts.MAAEND_STUCK_KILL_FAILED
        body = texts.maaend_stuck_body(reason, ok, why, left=left)
        # One hang, one group push: the ⚠️ group alarm, and the WARNING that follows
        # repeats it. errwatch.group_pushed keeps that WARNING out of the group only
        # when the ⚠️ send really reached the group robot, so the fault still reaches
        # the group once.
        pushed = {}
        try:
            errs = self.notifier.send(title, body, alert=True)
            from ark_relay.features import errwatch  # noqa: PLC0415
            pushed = errwatch.group_pushed(title, errs, self.notifier)
        except Exception:
            log.exception("MaaEnd 卡死的报警没发出去")
        log.warning("MaaEnd 卡死（PID %s）：%s；%s", pid, reason, "已结束" if ok else f"没结束成：{why}",
                    extra=pushed)
        result = {"pid": pid, "reason": reason, "ok": ok, "why": why, "at": now}
        if ok:
            self._killed = result       # gone or not: the next checks look (_verify_kill)
        else:
            self._machinecheck({"action": "kill", "result": dict(result, gone=False, waited=0)})
        return title

    def _verify_kill(self, now: float) -> None:
        """After a kill taskkill called a success: is MaaEnd's PID really gone from the
        process list? Gone, or still there GONE_WAIT_SECONDS after the kill, goes to the
        machine check #31 with what was seen; a list that cannot be read is said as such."""
        k = self._killed
        if k is None:
            return
        procs = self.processes()
        waited = int(now - k["at"])
        if procs is not None and not any(p == k["pid"] and n.lower() == MAAEND_EXE for n, p in procs):
            gone = True
        elif waited >= GONE_WAIT_SECONDS:
            gone = None if procs is None else False
            if gone is False:
                log.warning("结束 MaaEnd（PID %s）的命令说成功了，过了 %d 秒它还在跑", k["pid"], waited)
        else:
            return
        self._killed = None
        self._machinecheck({"action": "kill", "result": dict(k, gone=gone, waited=waited)})

    def _machinecheck(self, ctx: dict) -> None:
        """Hand what the watchdog did to the machine checks (machinecheck.py, event
        「watchdog」). Never raises (judge logs a broken check as ERROR)."""
        if not self.state_dir:
            return
        try:
            from ark_relay.features import machinecheck  # noqa: PLC0415
            from ark_relay.core.statestore import StateStore  # noqa: PLC0415
            machinecheck.judge(self.state_dir, "watchdog", ctx, notifier=self.notifier,
                               version=str(StateStore(self.state_dir).get("versions", "code") or ""))
        except Exception:
            log.exception("上机核对（看门狗那一步）自己出错，看门狗照常")

    # ---------------------------------------------------------------- stderr

    def _stderr_now(self) -> "tuple[int, bytes]":
        try:
            with self.stderr.open("rb") as fh:
                head = fh.read(_HEAD_BYTES)
            return self.stderr.stat().st_size, head
        except OSError:
            return 0, b""

    def _read_stderr(self) -> None:
        """Read what go-service.stderr.log gained; start over when MaaEnd rewrote it."""
        try:
            size = self.stderr.stat().st_size
            with self.stderr.open("rb") as fh:
                head = fh.read(_HEAD_BYTES)
                if size < self._err_offset or not head.startswith(self._err_head):
                    self._err_offset = 0          # rewritten by a relaunched go-service
                fh.seek(self._err_offset)
                data = fh.read()
        except OSError:
            return
        self._err_offset += len(data)
        self._err_head = head
        if self._crash or not data:
            return
        for line in data.decode("utf-8", "replace").splitlines():
            if any(mark in line for mark in _CRASH_MARKS):
                self._crash = line.strip()
                # INFO: the same tick ends MaaEnd in _end, whose one group push names the crash and its code.
                log.info("MaaEnd 的插件 go-service 崩溃，stderr 首行：%s", self._crash)
                return
