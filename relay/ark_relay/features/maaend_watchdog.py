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

import gzip
import logging
import os
import re
import threading
import time
import zlib
from datetime import datetime
from pathlib import Path

from ark_relay.core import config, maafw_parser, texts, winproc
from ark_relay.core.config import SERVER_TZ
# 阻塞终末地的弹窗文案常量（仅通过 maafw_parser 真实 OCR 命中计数，绝不从 param_.expected 误触发）
from ark_relay.features.collector_maaend import AGREEMENT_TEXT, LOGGED_OUT_TEXT

log = logging.getLogger("ark.maaend_watchdog")
cw_log = logging.getLogger("ark.collect_watch")

ENTRY = "AutoCollectSchedule"
_ROUTE_ACTION_NAME = re.compile(r"(?:__)?AutoCollect((?:Common)?Route\d+|[A-Za-z]+?\d+)Failed")
_ROUTE_PIPE_NAME = re.compile(r"AutoCollect([A-Za-z]+?\d+)[A-Z][A-Za-z]*")
_TASK = re.compile(r"\[msg=Tasker\.Task\.(Starting|Completed|Failed)\].*?\"entry\":\"" + ENTRY + r"\"")
_ROUTE_FAILED = re.compile(
    r"\[msg=Node\.Action\.Starting\].*?\"name\":\"(?:__)?AutoCollect((?:Common)?Route\d+|[A-Za-z]+?\d+)Failed\""
    r"|\[msg=Node\.PipelineNode\.Failed\].*?\"name\":\"AutoCollect([A-Za-z]+?\d+)[A-Z][A-Za-z]*\"")
_STAMP = re.compile(r"^\[(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)")
# 只认 EventDispatcher::notify 本尊，过滤代理进程的同事件回显
_NOTIFY = "EventDispatcher::notify"
_PREFILTER = "AutoCollect"
_TASK_EVENT = "Tasker.Task."
COALESCE_SECONDS = 2.0
TICK_SECONDS = 60.0     # 无日志写入时的最长休眠周期，也是看门狗的心跳周期

SCRIPT = "MaaEnd"                  # the script's name in AUTO-MAS's runtime snapshot (task.scripts)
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
    except Exception:
        log.exception("结束 %s 失败", image)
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
    return {} if state is winproc.ProcState.UNKNOWN else {p.pid: p.exe for p in infos if p.exe}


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
        self.notifier, self.state_dir = notifier, state_dir
        # Wall clock for the 「超时|MaaEnd|…」 mark (`clock` is monotonic): the machine's time,
        # which runwatch.retry_clock reads on SERVER_TZ.
        self.wall = wall or (lambda: datetime.now(tz=SERVER_TZ))
        self._killed: "dict | None" = None   # the last kill, until it is known whether MaaEnd went
        self.stderr = Path(debug_dir) / "go-service.stderr.log"
        # Plugins are only ended when they run from MaaEnd's own agent folder: trailing sep prevents agent2 match.
        self.agent_dir = str(Path(debug_dir).parent / "agent").lower() + os.sep
        self.clock, self.snapshot, self.processes, self.kill = clock, snapshot, processes, kill
        self.plugin_paths = plugin_paths
        self.active = config.IS_WINDOWS if active is None else active
        now = clock()
        self._lines: "int | None" = None
        self._last_stamp = self._pid_stamp = self._crash = ""
        self._progress_at = self._pid_seen_at = self._dialog_since = now
        self._last_check = float("-inf")
        self._pid: "int | None" = None
        self._gone_since: "float | None" = None
        self._handled: set[int] = set()
        self._blind: set[int] = set()           # PIDs already reported as unreadable
        self._pid_lines: "int | None" = None   # 当前 MaaEnd PID 的行数基线
        # lines_seen at the immediately preceding 30 s check ONLY when that check cleanly
        # observed no running MaaEnd (WAITING/DONE or no MaaEnd.exe); None initially, while
        # a PID is running, or after snap/processes returned None so a new PID can never
        # inherit an old PID's or pre-outage lines and get killed blind.
        self._checked_lines: "int | None" = None
        # Blocking dialogs (「协议更新」 and 「登录认证已失效」): counted for the MaaEnd running since _dialog_since.
        self._dialog_counts = {"agreement": 0, "logout": 0}
        self._dialog_sightings: dict[str, list[float]] = {"agreement": [], "logout": []}
        # Start from now, like Watcher does for maafw.log: an old crash belongs to a gone MaaEnd.
        self._err_offset, self._err_head = self._stderr_now()

    def _stderr_now(self) -> "tuple[int, bytes]":
        try:
            with self.stderr.open("rb") as fh:
                head = fh.read(_HEAD_BYTES)
            return self.stderr.stat().st_size, head
        except OSError:
            return 0, b""

    def _dialog_reset(self, since: float, *, drop_all: bool = False) -> None:
        self._dialog_since = since
        for kind in self._dialog_sightings:
            self._dialog_sightings[kind] = [] if drop_all else [t for t in self._dialog_sightings[kind] if t >= since]

    def tick(self, lines_seen: int, last_stamp: str, agreement_seen: int = 0, logout_seen: int = 0) -> "str | None":
        """单次巡检：`lines_seen` / `last_stamp` / `agreement_seen` / `logout_seen` 来自 Watcher。"""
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
        since_last, self._last_check = self._last_check, now
        if (k := self._killed) is not None:
            k_procs, waited = self.processes(), int(now - k["at"])
            if k_procs is not None and not any(p == k["pid"] and n.lower() == MAAEND_EXE for n, p in k_procs):
                self._killed = None
            elif waited >= GONE_WAIT_SECONDS:
                if k_procs is not None:
                    log.warning("结束 MaaEnd（PID %s）的命令说成功了，过了 %d 秒它还在跑", k["pid"], waited)
                self._killed = None
        if (snap := self.snapshot()) is None:
            self._checked_lines = None
            return None                 # 读不到 AUTO-MAS 快照：绝不盲杀
        if not _maaend_running(snap):
            # Waiting or done: the 10 minutes start over once it is 「运行」 again.
            self._progress_at, self._gone_since, self._checked_lines = now, None, lines_seen
            self._dialog_reset(now, drop_all=True)
            return None
        if (procs := self.processes()) is None:
            self._checked_lines = None
            return None
        if (pid := next((p for n, p in procs if n.lower() == MAAEND_EXE), None)) is None:
            # Windows 会复用 PID，进程消失后清空状态，防止新进程继承旧计数
            self._pid, self._gone_since, self._checked_lines = None, None, lines_seen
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
            self._dialog_reset(max(since_last, now - CHECK_EVERY_SECONDS)
                               if (clean_idle and since_last != float("-inf")) else now)
            self._err_offset, self._err_head = self._stderr_now()
        self._checked_lines = None
        try:
            from ark_relay.features.efstart import helper_alive  # noqa: PLC0415 - pulls the desktop code
            starting = helper_alive(self.state_dir, procs)
        except Exception:  # never in the watchdog's way; without it the old behaviour holds
            log.debug("看门狗：读不了开游戏助手的状态", exc_info=True)
            starting = False
        if starting:
            self._pid_seen_at, self._progress_at, self._gone_since = now, now, None
            return None
        # one fault, one push: one hung MaaEnd, by its PID (forgotten once MaaEnd is gone)
        if pid in self._handled:
            return None
        try:
            size = self.stderr.stat().st_size
            with self.stderr.open("rb") as fh:
                head = fh.read(_HEAD_BYTES)
                if size < self._err_offset or not head.startswith(self._err_head):
                    self._err_offset = 0          # rewritten by a relaunched go-service
                fh.seek(self._err_offset)
                data = fh.read()
            self._err_offset += len(data)
            self._err_head = head
            if not self._crash and data:
                for line in data.decode("utf-8", "replace").splitlines():
                    if any(mark in line for mark in _CRASH_MARKS):
                        self._crash = line.strip()
                        # INFO: the same tick ends MaaEnd in _end, whose one group push names the crash and its code.
                        log.info("MaaEnd 的插件 go-service 崩溃，stderr 首行：%s", self._crash)
                        break
        except OSError:
            pass
        # 综合崩溃日志、插件缺席+日志停滞、阻塞弹窗与 10 分钟静默判定是否真卡死：
        # 彻底废除「满 3 分钟不见 go-service.exe 即盲杀」，仅当 go-service 缺席且日志同步停滞才处置；
        # 100% 保留 #187 协议更新与登录认证已失效弹窗提前结束逻辑。
        quiet_s = now - max(self._progress_at, self._pid_seen_at)
        has_progress = (self._lines != self._pid_lines
                        or (bool(self._last_stamp) and self._last_stamp > self._pid_stamp))
        reason = None
        if self._crash:
            m = _CODE.search(self._crash)
            reason = (f"判定原因：MaaEnd 的插件 agent\\go-service.exe 崩溃了"
                      f"{f'（错误码 {m.group(1)}）' if m else '（原文在 debug\\go-service.stderr.log）'}，之后 MaaEnd 不会再往下走。")
        else:
            if (now - self._pid_seen_at >= PLUGIN_GRACE_SECONDS
                    and not any(n.lower() == GO_SERVICE for n, _ in procs)
                    and quiet_s >= PLUGIN_GONE_STALL_SECONDS):
                if self._gone_since is None:
                    self._gone_since = now
                elif now - self._gone_since >= GONE_CONFIRM_SECONDS:
                    reason = texts.maaend_plugin_gone_reason(int(now - self._gone_since))
            else:
                # 只要 go-service.exe 在跑，或框架日志仍在正常推进，就重置失踪计时器，绝不误杀
                self._gone_since = None
            if reason is None:
                for kind, fn in (("logout", texts.maaend_logged_out_reason),
                                 ("agreement", texts.maaend_agreement_reason)):
                    seen = [t for t in self._dialog_sightings[kind] if t >= self._dialog_since]
                    if seen and seen[-1] - seen[0] >= AGREEMENT_AGAIN_SECONDS:
                        reason = fn()
                        break
            if reason is None and quiet_s >= STALL_SECONDS:
                if not has_progress:
                    # 这一趟一行日志都没读到：可能是目录变了或权限问题，只报读不到，绝不盲杀
                    if pid in self._blind:
                        return None
                    self._blind.add(pid)
                    mins, pushed = int(quiet_s // 60), {}
                    try:
                        errs = self.notifier.send(
                            texts.MAAEND_WATCH_BLIND,
                            f"MaaEnd 已经跑了 {mins} 分钟，看门狗一行运行日志（debug\\maafw.log）都没读到。\n"
                            "读不到日志说明不了 MaaEnd 卡没卡，所以这次不结束它；已交给我们这边去查这个日志还在不在原处。",
                            alert=True)
                        from ark_relay.features import errwatch  # noqa: PLC0415
                        pushed = errwatch.group_pushed(texts.MAAEND_WATCH_BLIND, errs, self.notifier)
                    except Exception:
                        log.exception("看门狗读不到日志的报警没发出去")
                    log.warning("看门狗读不到 maafw.log：MaaEnd（PID %s）运行 %d 分钟，一行都没读到，不判卡死",
                                pid, mins, extra=pushed)
                    return texts.MAAEND_WATCH_BLIND
                reason = texts.maaend_stall_reason(int(quiet_s // 60), last_stamp[11:19] if last_stamp else "")
        return None if reason is None else self._end(pid, procs, reason, now)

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
                        fresh_procs, fresh_checked = self.processes(), True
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
        # One hang, one group push: the ⚠️ group alarm, and the WARNING that follows repeats it.
        pushed = {}
        try:
            errs = self.notifier.send(title, body, alert=True)
            from ark_relay.features import errwatch  # noqa: PLC0415
            pushed = errwatch.group_pushed(title, errs, self.notifier)
        except Exception:
            log.exception("MaaEnd 卡死的报警没发出去")
        log.warning("MaaEnd 卡死（PID %s）：%s；%s", pid, reason, "已结束" if ok else f"没结束成：{why}",
                    extra=pushed)
        if ok:
            self._killed = {"pid": pid, "reason": reason, "ok": ok, "why": why, "at": now}
        return title


# ---------------------------------------------------------------- dual-dir maafw.log watcher (folded from collect_watch.py)


class Watcher:
    """消费双目录 maafw.log 增量文本：追踪采集失败路线、弹窗命中与推进时间戳。测试可直接调用 `feed()`。"""

    def __init__(self, cfg, notifier, shots=None):
        self.cfg, self.notifier, self.shots = cfg, notifier, shots
        self.failed: list[str] = []      # 本趟没走通的路线代号，例如 Route10
        # 主目录 <maaend>/debug/maafw.log 与子代理目录的独立游标状态（保持原属性名兼容既有测试）
        self._offset, self._tail, self._last_mtime, self._read_baks = 0, "", 0.0, set()
        self._cpp_offset, self._cpp_tail, self._cpp_last_mtime, self._cpp_read_baks = 0, "", 0.0, set()
        # 供看门狗读取：累计完整行数、最新时间戳与 #187 阻塞弹窗真实 OCR 命中次数（物理免疫 param_.expected）
        self.lines_seen, self.last_stamp, self.agreement_seen, self.logout_seen = 0, "", 0, 0
        self._shots_broken = False       # 本趟任务截图排队异常仅告警一次
        self._read_err_warned: set[str] = set()  # 读日志异常按路径去重告警，恢复后清除

    def feed(self, text: str) -> list[str]:
        """消费增量日志文本（任意行数），返回本批记录下来的说明。"""
        lines = text.splitlines()
        # 严格经 maafw_parser 真实 OCR 命中检测（物理丢弃 [param_.expected=...] 配置区）
        if any(maafw_parser.ocr_hit_contains(ln, (AGREEMENT_TEXT,)) for ln in lines):
            self.agreement_seen += 1
        if any(maafw_parser.ocr_hit_contains(ln, (LOGGED_OUT_TEXT,)) for ln in lines):
            self.logout_seen += 1
        for line in lines:
            if _NOTIFY not in line:
                continue
            if self.shots is not None and _TASK_EVENT in line:
                try:
                    self.shots.on_line(line)    # 只入队，不阻塞等截图完成
                except Exception:  # 截图出错不打断日志监听；本趟只报一次
                    if not self._shots_broken:
                        self._shots_broken = True
                        cw_log.warning("任务截图排队出错，这一趟后面的任务截图可能都没有", exc_info=True)
            if _PREFILTER not in line:
                continue
            rid, kind = "", ""
            if (ev := maafw_parser.parse_event_line(line)) is not None:
                name = str(ev.details.get("name") or "")
                if ev.msg == "Node.Action.Starting" and (m := _ROUTE_ACTION_NAME.fullmatch(name)):
                    rid = m.group(1)
                elif ev.msg == "Node.PipelineNode.Failed" and (m := _ROUTE_PIPE_NAME.fullmatch(name)):
                    rid = m.group(1)
                elif ev.msg in ("Tasker.Task.Starting", "Tasker.Task.Completed", "Tasker.Task.Failed") and ev.details.get("entry") == ENTRY:
                    kind = ev.msg.rsplit(".", 1)[-1]
            elif m := _ROUTE_FAILED.search(line):
                rid = m.group(1) or m.group(2)
            elif m := _TASK.search(line):
                kind = m.group(1)
            if rid:
                if rid not in self.failed:
                    self.failed.append(rid)
            elif kind == "Starting":
                self.failed = []
            elif kind == "Failed":
                when = (_STAMP.match(line) or [None, "?"])[1]
                cw_log.info("自动采集这一趟失败（%s），没走通：%s", when,
                            "、".join(self.failed) if self.failed else "日志里没有点名哪条路线")
        return []

    def log_path(self) -> Path | None:
        """主框架日志 `<maaend>/debug/maafw.log`。"""
        return Path(self.cfg.maaend_dir) / "debug" / "maafw.log" if self.cfg.maaend_dir else None

    def _arm_stream(self, p: Path | None, *, cpp: bool = False) -> None:
        """启动时把游标定位到现有文件末尾，避免把开机前旧日志的弹窗当成本趟事件。"""
        if p is None:
            return
        pre = "_cpp_" if cpp else "_"
        try:
            st = p.stat()
            baks = {q.name for q in [*p.parent.glob("maafw.bak.*.log"), *p.parent.glob("maafw.bak.*.log.gz")]
                    if not q.name.endswith(".tmp")}
            setattr(self, pre + "offset", st.st_size)
            setattr(self, pre + "last_mtime", st.st_mtime)
            setattr(self, pre + "read_baks", baks)
            self._read_err_warned.discard(str(p))
        except FileNotFoundError:
            pass
        except OSError:
            if (key := str(p)) not in self._read_err_warned:
                self._read_err_warned.add(key)
                cw_log.debug("初始化定位 MaaEnd 日志末尾失败（%s）", p, exc_info=True)
                cw_log.warning("初始化定位 MaaEnd 日志末尾失败", exc_info=True)

    def _poll_one(self, p: Path | None, *, cpp: bool = False) -> list[str]:
        """按单个日志流增量读取最新字节，并跟进该目录独立的 `.bak.*.log[.gz]` 轮转。"""
        if p is None:
            return []
        try:
            st = p.stat()
            size, mtime = st.st_size, st.st_mtime
        except FileNotFoundError:
            return []
        except OSError:
            if (key := str(p)) not in self._read_err_warned:
                self._read_err_warned.add(key)
                cw_log.debug("读取 MaaEnd 日志状态失败（%s）", p, exc_info=True)
                cw_log.warning("读取 MaaEnd 日志状态失败，日志跟踪暂时失明", exc_info=True)
            return []
        pre = "_cpp_" if cpp else "_"
        offset, last_mtime, read_baks = getattr(self, pre + "offset"), getattr(self, pre + "last_mtime"), getattr(self, pre + "read_baks")
        notes: list[str] = []
        if size < offset:
            # 发现文件变短（MaaFW 已把旧文件轮转成 maafw.bak.<stamp>.log[.gz]）：补读旧文件尾巴，忽略未写完的 .tmp。
            baks = []
            for q in [*p.parent.glob("maafw.bak.*.log"), *p.parent.glob("maafw.bak.*.log.gz")]:
                if q.name.endswith(".tmp") or q.name in read_baks:
                    continue
                try:
                    qm = q.stat().st_mtime
                except OSError:
                    continue
                if not last_mtime or qm >= last_mtime - 2.0:
                    baks.append((qm, q))
            if baks:
                chosen = max(baks)[1]
                read_baks.add(chosen.name)
                notes.extend(self._read_from(chosen, offset, final=True, cpp=cpp))
            offset = 0
            setattr(self, pre + "offset", 0)
            setattr(self, pre + "tail", "")
        setattr(self, pre + "last_mtime", mtime)
        notes.extend(self._read_from(p, offset, track=True, cpp=cpp))
        return notes

    def poll(self) -> list[str]:
        """同步拉取主目录 `debug/` 与子代理目录 `debug/cpp-algo/debug/` 的增量日志。"""
        cpp_p = Path(self.cfg.maaend_dir) / "debug" / "cpp-algo" / "debug" / "maafw.log" if self.cfg.maaend_dir else None
        return self._poll_one(self.log_path(), cpp=False) + self._poll_one(cpp_p, cpp=True)

    def _read_from(self, p: Path, offset: int, *, track: bool = False, final: bool = False, cpp: bool = False) -> list[str]:
        try:
            with (gzip.open(p, "rb") if p.suffix == ".gz" else p.open("rb")) as fh:
                fh.seek(offset)
                data = fh.read()
        except FileNotFoundError:
            return []
        except (OSError, EOFError, zlib.error):
            if (key := str(p)) not in self._read_err_warned:
                self._read_err_warned.add(key)
                cw_log.debug("读取 MaaEnd 日志内容失败（%s）", p, exc_info=True)
                cw_log.warning("读取 MaaEnd 日志内容失败，采集与看门狗已漏读本段日志", exc_info=True)
            return []
        self._read_err_warned.discard(str(p))
        if not data:
            return []
        pre = "_cpp_" if cpp else "_"
        raw = getattr(self, pre + "tail") + data.decode("utf-8", "replace")
        text, rest = (raw.rstrip("\r\n"), "") if final else raw.rpartition("\n")[::2]
        if text:
            self.lines_seen += text.count("\n") + 1
            for line in reversed(text.splitlines()):
                if m := _STAMP.match(line):
                    # 双目录并行写入时只往前推进最新时间戳，不让旧目录时间戳倒退
                    if m.group(1) > self.last_stamp:
                        self.last_stamp = m.group(1)
                    break
        if track:
            setattr(self, pre + "offset", offset + len(data))
            setattr(self, pre + "tail", rest)
        return self.feed(text)


_ACTIVE_LOCK = threading.Lock()
_ACTIVE: list[tuple[threading.Event, threading.Event, threading.Thread]] = []


def stop_all(timeout: float = 1.5) -> None:
    """优雅停止全部由 start() 启动的 MaaEnd 采集日志监听线程（供退出或单测回收）。"""
    with _ACTIVE_LOCK:
        items = list(_ACTIVE)
    for stop_ev, wake, _th in items:
        stop_ev.set()
        wake.set()
    for _stop_ev, _wake, th in items:
        if th.is_alive() and threading.current_thread() is not th:
            th.join(timeout=timeout)


def start(cfg, notifier) -> bool:
    """启动双目录 MaaEnd 日志监听与看门狗线程；未配置目录或目录不存在时返回 False。"""
    from ark_relay.features import task_shots  # noqa: PLC0415
    from ark_relay.core import watch  # noqa: PLC0415
    try:
        task_shots.prune(cfg.state_dir)
    except Exception:
        cw_log.warning("清旧的任务截图出错", exc_info=True)
    if not cfg.maaend_dir:
        cw_log.info("没配 MaaEnd 目录，不盯采集日志")
        return False
    debug = Path(cfg.maaend_dir) / "debug"
    if not debug.is_dir():
        cw_log.info("MaaEnd 的 debug 目录不存在（%s），不盯采集日志", debug)
        return False
    shots = None
    try:
        shots = task_shots.start(cfg)
    except Exception:
        cw_log.warning("任务截图线程起不来，不截图", exc_info=True)
    w = Watcher(cfg, notifier, shots)
    w._arm_stream(w.log_path(), cpp=False)
    w._arm_stream(debug / "cpp-algo" / "debug" / "maafw.log", cpp=True)
    dog = Watchdog(notifier, debug, state_dir=cfg.state_dir)
    wake = threading.Event()
    if not watch.start(debug, wake):
        cw_log.warning("挂不上 MaaEnd debug 目录的变更通知，MaaEnd 卡死看门狗和任务截图不工作")
        return False
    # Windows 下 watch.start(debug) 已自带子树监听；非 Windows 平台顺带挂上 cpp-algo/debug 目录通知。
    if not config.IS_WINDOWS and (cpp_debug := debug / "cpp-algo" / "debug").is_dir():
        watch.start(cpp_debug, wake)
    stop_ev, item_ref = threading.Event(), []

    def run() -> None:
        try:
            while not stop_ev.is_set():
                if wake.wait(timeout=TICK_SECONDS):
                    wake.clear()
                    if stop_ev.is_set() or stop_ev.wait(timeout=COALESCE_SECONDS):     # MaaFW 每秒写数千行，合并 2 秒再批量读
                        break
                if stop_ev.is_set():
                    break
                try:
                    w.poll()
                except Exception:
                    cw_log.exception("盯采集日志出错，继续")
                # 独立异常保护：看门狗异常绝不能停掉日志读取
                try:
                    dog.tick(w.lines_seen, w.last_stamp, w.agreement_seen, w.logout_seen)
                except Exception:
                    cw_log.exception("MaaEnd 卡死看门狗出错，继续")
        finally:
            with _ACTIVE_LOCK:
                for entry in item_ref:
                    if entry in _ACTIVE:
                        _ACTIVE.remove(entry)

    th = threading.Thread(target=run, name="collect-watch", daemon=True)
    entry = (stop_ev, wake, th)
    item_ref.append(entry)
    with _ACTIVE_LOCK:
        _ACTIVE.append(entry)
    th.start()
    cw_log.info("已挂上 MaaEnd 双目录日志监听：记下没走通的采集路线；MaaEnd 卡死就结束它%s",
                "；每个任务结束截一张桌面" if shots is not None else "")
    return True
