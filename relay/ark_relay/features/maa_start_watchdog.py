"""明日方舟开游戏卡死看门狗：基于客观三信号联合判断，真冻屏才介入，绝不误杀热更新（#137 / D-41）。

客观三信号联合判断（彻底废除只认硬编码 GameStartUpdateOCR / GameStartCheckResourceOCR 两个节点名）：
1. `asst.log` 任意合法 `SubTaskStart` / `SubTaskCompleted` 节点推进（排除反复原地猛点「开始唤醒」的
   `GameStart` 死循环）均刷新进度时钟，上游改热更新/校验节点名也能自动识别；
2. 接入 AUTO-MAS `debug/app.log` 热更新信号（如「检测到待下载的游戏资源热更新」），检测到游戏资源
   热更新时把静默容忍期从 5 分钟拉长至 15 分钟；
3. 接入 `winproc.proc_io_bytes()` 监测模拟器进程（`dnplayer.exe` / `Ld9BoxHeadless.exe` / `MuMu*`）
   磁盘/网络 I/O 增量：只要 I/O 持续增长（单周期增量达到阈值），即判定正在下载热更新绝不误杀；
   只有既无节点推进、又无热更新 I/O 增量的真 ANR 冻屏达到阈值时，才仅按 PID 结束 `MAA.exe` 让 AUTO-MAS 重开。
"""
from __future__ import annotations

import logging
import os
import re
import threading
from datetime import datetime, timedelta
from pathlib import Path

from ark_relay.core import config, texts, winproc
from ark_relay.features import maaend_watchdog

log = logging.getLogger("ark.maa_start_watchdog")

SCRIPT = "MAA"                     # AUTO-MAS 运行快照（task.scripts）里的脚本名
RUNNING = "运行"
MAA_EXE = "maa.exe"
STARTUP_LIMIT_SECONDS = 5 * 60     # 普通开游戏无进展容忍上限（5 分钟）
HOT_UPDATE_LIMIT_SECONDS = 15 * 60  # AUTO-MAS 报热更新时的容忍上限（15 分钟）
HOT_UPDATE_LOOKBACK_SECONDS = 30 * 60
CHECK_EVERY_SECONDS = maaend_watchdog.CHECK_EVERY_SECONDS
BACKLOG_BYTES = 4 * 1024 * 1024
_APP_LOG_TAIL_BYTES = 256 * 1024
# 反复点击标题页「开始唤醒」属于冻屏原地空转（#137），只计次数不刷新进度；其余任意合法子节点均算推进
PRESS_TASK = b"GameStart"
# 模拟器进程白名单（精确名 + MuMu* 前缀），供 winproc.proc_io_bytes 统计热更新下载 I/O
EMULATOR_PROCS = (
    "dnplayer.exe",
    "Ld9BoxHeadless.exe",
    "LdVBoxHeadless.exe",
    "MuMuPlayer.exe",
    "MuMuVMMHeadless.exe",
    "MuMuNxDevice.exe",
    "MuMuNxMain.exe",
)
EMULATOR_PREFIXES = ("mumu",)
# 判定模拟器正在持续下载热更新的最低单拍 I/O 增量（2 MiB/拍 ≈ 68 KiB/s；
# 真热更新通常在 MB/s 级，而冻屏模拟器的系统/SQLite 背景写盘噪音一般低于 500 KiB/30s）
IO_ACTIVE_DELTA_BYTES = 2 * 1024 * 1024
# 纯靠模拟器 I/O（无任何 asst.log 节点推进）单次开游戏最多可延长的宽限上限（20 分钟），防止异常写盘死循环永久挡杀
MAX_IO_ONLY_GRACE_SECONDS = 20 * 60
_HEAD_BYTES = 64

_LINE = re.compile(rb"^\[(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)\.\d+\]\[[A-Z]+\]\[Px(\d+)\]\[Tx\d+\] (.*)$")
_CALLBACK = re.compile(
    rb"Assistant::append_callback \| "
    rb"(TaskChainStart|TaskChainCompleted|TaskChainError|TaskChainStopped|SubTaskStart|SubTaskCompleted) "
)
_TASK = re.compile(rb'"task":"([^"]+)"')
_STARTUP = b'"taskchain":"StartUp"'
_BANNER = b"MaaCore Process Start"
_APP_LOG_STAMP = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)")
_HOT_UPDATE_MARKS = (
    "检测到待下载的游戏资源热更新",
    "游戏资源热更新",
    "检测到游戏热更新",
    "等待游戏资源更新",
)


class Start:
    """一次尚未结束的开游戏过程：记录 MAA PID、开始时刻、日志/总进度时刻、点唤醒次数、热更新与 I/O 状态。"""

    __slots__ = (
        "pid",
        "at",
        "progress",
        "log_progress",
        "presses",
        "hot_update",
        "io_bytes",
        "io_gap_ticks",
        "io_active_streak",
        "io_drop_token",
    )

    def __init__(self, pid: int, at: datetime):
        self.pid = pid
        self.at = at
        self.progress = at
        self.log_progress = at
        self.presses = 0
        self.hot_update = False
        # 单令牌漏桶 + 拍距缩放流式差分 I/O 追踪器的 4 个状态字段：
        self.io_bytes: int | None = None      # 上一有效采样拍的模拟器累计 I/O 字节数（每拍无条件同步为当前值）
        self.io_gap_ticks = 0                 # 距上次有效 ALIVE 采样经过的拍数（有效采样后归 0，防漏拍累加与墙钟跳变）
        self.io_active_streak = 0             # 自上次计数回落后的累计有效增长拍数（静默拍不清零，仅回落清零）
        self.io_drop_token = True             # 单次模拟器重启宽限令牌：掉数时消耗，累计满 2 拍有效增长即补回


def _maa_running(snap) -> bool:
    from ark_relay.core.engine import _task_items  # noqa: PLC0415
    return any(str(i.get("name") or "") == SCRIPT and str(i.get("status") or "") == RUNNING
               for t in (snap or {}).get("tasks") or []
               for i in _task_items(t))


def _emulator_io_bytes() -> tuple[winproc.ProcState, int]:
    """借助 winproc.proc_io_bytes 汇总雷电/MuMu 等模拟器进程的累计读写字节数。

    先查一次进程快照识别所有匹配精确名或 `MuMu*` 前缀的活跃模拟器进程；
    无模拟器运行时直接返 `(ProcState.GONE, 0)`，避免无谓二次枚举。
    """
    state, rows = winproc.snapshot()
    if state is winproc.ProcState.UNKNOWN:
        return winproc.ProcState.UNKNOWN, 0
    exact_low = {n.lower() for n in EMULATOR_PROCS}
    live_names: list[str] = []
    seen: set[str] = set()
    for info in rows:
        low = info.name.lower()
        if not low or low in seen:
            continue
        if low in exact_low or any(low.startswith(p) for p in EMULATOR_PREFIXES):
            seen.add(low)
            live_names.append(info.name)
    if not live_names:
        return winproc.ProcState.GONE, 0
    return winproc.proc_io_bytes(live_names)


def _automas_hot_update_seen(automas_dir: Path | str | None, since: datetime, until: datetime) -> bool:
    """检查 AUTO-MAS `<automas>/debug/app.log` 在 `[since, until]` 内是否出现游戏热更新下载提示。"""
    if not automas_dir:
        return False
    app_log = Path(automas_dir) / "debug" / "app.log"
    try:
        with app_log.open("rb") as fh:
            size = fh.seek(0, os.SEEK_END)
            fh.seek(max(0, size - _APP_LOG_TAIL_BYTES))
            raw = fh.read()
    except FileNotFoundError:
        return False
    except OSError:
        log.warning("读取 AUTO-MAS app.log 检查热更新信号失败（%s）", app_log, exc_info=True)
        return False
    text = raw.decode("utf-8", "replace")
    lo = since.replace(tzinfo=None) - timedelta(seconds=HOT_UPDATE_LOOKBACK_SECONDS)
    hi = until.replace(tzinfo=None) + timedelta(seconds=60)
    for line in text.splitlines():
        if not any(mark in line for mark in _HOT_UPDATE_MARKS):
            continue
        m = _APP_LOG_STAMP.match(line)
        if not m:
            continue
        try:
            at = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue
        if lo <= at <= hi:
            return True
    return False


class Watchdog:
    """基于 asst.log + AUTO-MAS app.log + 模拟器 I/O 三信号的状态机（外部依赖均可注入测试）。"""

    def __init__(self, notifier, maa_dir, *, now=datetime.now, snapshot=maaend_watchdog._snapshot,
                 processes=maaend_watchdog._tasklist, kill=maaend_watchdog._taskkill,
                 active: "bool | None" = None, state_dir=None, automas_dir=None,
                 emu_io=_emulator_io_bytes):
        self.notifier = notifier
        self.state_dir = state_dir      # 写入「超时|MAA|HH:MM:SS」重启标记，供 runwatch.retry_clock 重置班次时钟
        self.automas_dir = Path(automas_dir) if automas_dir else None
        self.path = Path(maa_dir) / "debug" / "asst.log"
        self.now, self.snapshot, self.processes, self.kill = now, snapshot, processes, kill
        self.emu_io = emu_io
        self.active = config.IS_WINDOWS if active is None else active
        self.start: "Start | None" = None
        self._offset: "int | None" = None     # None：首次读取回看 BACKLOG_BYTES
        self._head = b""
        self._rest = b""
        self._handled: set = set()
        self._io_err_warned = False
        self._read_err_warned = False

    def _sample_emulator_io(self, s: Start, now: datetime) -> bool:
        """信号③：单令牌漏桶 + 拍距缩放流式差分 I/O 追踪器，判断模拟器是否在真下载热更新。

        维护 4 个字段（`io_bytes` / `io_gap_ticks` / `io_active_streak` / `io_drop_token`），彻底杜绝旧高水位粘滞、
        漏拍跨多拍累加、墙钟校时前跳误杀与单次回落后的隔拍下载令牌饿死：
        - 返回 True 表示本拍暂缓出手（冷接管首拍建基线、单次合法重启宽限、或未超 20 分钟上限的有效下载）；
        - 返回 False 表示本拍无有效 I/O 保护，由调用方按静默时长直接裁决是否介入。
        """
        if self.emu_io is None:
            return False
        if s.io_bytes is not None:
            s.io_gap_ticks += 1
        try:
            io_state, cur = self.emu_io()
        except Exception:  # noqa: BLE001 - I/O 采样异常不得阻断看门狗
            if not self._io_err_warned:
                self._io_err_warned = True
                log.debug("明日方舟开游戏看门狗：采样模拟器 I/O 失败，本拍按无热更新 I/O 处理", exc_info=True)
                log.warning("明日方舟开游戏看门狗：采样模拟器读写流量失败，本拍按无热更新读写处理", exc_info=True)
            return False
        self._io_err_warned = False
        if io_state is not winproc.ProcState.ALIVE:
            return False
        cap = s.log_progress + timedelta(seconds=MAX_IO_ONLY_GRACE_SECONDS)
        within_cap = now <= cap
        # 1. 首次采样：记下冷接管基线并清零拍距，仅在 20 分钟纯 I/O 上限内暂缓本拍，待下一拍取真实增量
        if s.io_bytes is None:
            s.io_bytes = cur
            s.io_gap_ticks = 0
            s.io_active_streak = 0
            s.io_drop_token = True
            return within_cap
        # 2. 计数器回落：每拍无条件降基线到 cur、清零拍距与累计增长拍数（绝不卡死在旧峰值）；
        #    仅当持有回落令牌且未超 20 分钟上限时消耗令牌宽限 1 拍，连续回落/来回震荡 0 宽限
        if cur < s.io_bytes:
            s.io_bytes = cur
            s.io_gap_ticks = 0
            s.io_active_streak = 0
            if s.io_drop_token and within_cap:
                s.io_drop_token = False
                return True
            return False
        delta = cur - s.io_bytes
        # 按距上次有效采样的拍数等比缩放阈值（每拍 2 MiB；若中间漏 1 拍则跨 2 拍须 >= 4 MiB），
        # 既防 1.5 MiB/30s 的冻屏背景写盘借隔拍读不到跨拍累加骗过阈值，又不受系统墙钟校时前跳干扰
        elapsed_ticks = max(1, s.io_gap_ticks)
        need = IO_ACTIVE_DELTA_BYTES * elapsed_ticks
        # 无论是否达到阈值，基线每拍滚动到当前值并清零拍距，杜绝背景写盘噪音跨多拍累加
        s.io_bytes = cur
        s.io_gap_ticks = 0
        # 3. 有效增长（>= 拍距阈值）：自上次掉数后累计满 2 拍（不要求连续）即证明真持续下载，补回回落令牌；
        #    未超 20 分钟上限时，持有令牌才刷新 s.progress（回落后第 1 拍只观察暂缓，挡住降→弹→降假进展）
        if delta >= need:
            s.io_active_streak += 1
            if s.io_active_streak >= 2:
                s.io_drop_token = True
            if not within_cap:
                return False
            if s.io_drop_token and now > s.progress:
                s.progress = now
            return True
        # 4. 停滞或低于阈值的静默拍：不重置 io_active_streak（仅回落或新开游戏重置，避免隔拍/分块下载
        #    在单次回落后永远凑不出连续 2 拍而饿死令牌），直接交由超时逻辑裁决
        return False

    def tick(self) -> "str | None":
        """单次巡检：返回发出的报警标题，无需动作返回 None。"""
        if not self.active:
            return None
        self._read()
        s = self.start
        # one fault, one push: one hung start, by the PID of the MAA that began it and its start time
        if s is None or (s.pid, s.at) in self._handled:
            return None
        now = self.now()
        # 信号③：先按单令牌漏桶流式差分采样模拟器 I/O，真下载热更新时刷新进度时钟并暂缓本拍出手
        io_hold = self._sample_emulator_io(s, now)
        # 信号②：检查 AUTO-MAS app.log 是否提示正在热更新，命中时拉长静默容忍期
        if not s.hot_update and self.automas_dir is not None:
            if _automas_hot_update_seen(self.automas_dir, s.at, now):
                s.hot_update = True
                log.info("明日方舟开游戏看门狗：检测到 AUTO-MAS 游戏热更新信号，静默容忍期拉长至 %d 分钟",
                         HOT_UPDATE_LIMIT_SECONDS // 60)
        if io_hold:
            return None
        limit = HOT_UPDATE_LIMIT_SECONDS if s.hot_update else STARTUP_LIMIT_SECONDS
        quiet = (now - s.progress).total_seconds()
        if quiet < limit:
            return None
        snap = self.snapshot()
        if snap is None or not _maa_running(snap):
            return None                 # 读不到快照或 AUTO-MAS 没在跑 MAA：绝不盲杀
        procs = self.processes()
        if procs is None:
            return None
        if not any(p == s.pid and n.lower() == MAA_EXE for n, p in procs):
            # 发起这次开游戏的 MAA 已经退出了，忘掉旧记录
            self.start = None
            return None
        return self._end(s, now, quiet)

    # ---------------------------------------------------------------- asst.log

    def _read(self) -> None:
        """读取 asst.log 增量；若 MAA 轮转到 asst.bak.log 则先补读旧文件尾巴再从头读新文件。"""
        try:
            size = self.path.stat().st_size
            with self.path.open("rb") as fh:
                head = fh.read(_HEAD_BYTES)
                first = self._offset is None
                if first:
                    self._offset = max(0, size - BACKLOG_BYTES)
                elif size < self._offset or (self._head and head[:len(self._head)] != self._head):
                    self._feed_rotated_tail(self._offset)
                    self._offset, self._rest = 0, b""
                fh.seek(self._offset)
                data = fh.read()
        except FileNotFoundError:
            return
        except OSError:
            if not self._read_err_warned:
                self._read_err_warned = True
                log.debug("读取 MAA asst.log 失败，明日方舟开游戏看门狗暂时失明（%s）", self.path, exc_info=True)
                log.warning("读取 MAA 日志失败，明日方舟开游戏看门狗暂时失明", exc_info=True)
            return
        self._read_err_warned = False
        self._head = head
        if not data:
            return
        skip_partial = first and self._offset > 0
        self._offset += len(data)
        lines = (self._rest + data).split(b"\n")
        self._rest = lines.pop()
        if skip_partial and lines:
            lines = lines[1:]           # 从文件中间截断读起时丢掉第一条半截行
        for line in lines:
            self._feed(line.rstrip(b"\r"))

    def _feed_rotated_tail(self, offset: int) -> None:
        """补读轮转后的 asst.bak.log 尾巴，防止 StartUp 完成行恰好落在轮转瞬间。"""
        bak = self.path.with_name("asst.bak.log")
        try:
            with bak.open("rb") as fh:
                if bak.stat().st_size < offset:
                    return
                fh.seek(offset)
                data = fh.read(BACKLOG_BYTES)
        except FileNotFoundError:
            return
        except OSError:
            log.warning("补读轮转后的 %s 失败", bak, exc_info=True)
            return
        lines = (self._rest + data).split(b"\n")
        for line in lines:
            self._feed(line.rstrip(b"\r"))

    def _feed(self, line: bytes) -> None:
        m = _LINE.match(line)
        if not m:
            return
        rest = m.group(3)
        if rest.startswith(_BANNER):
            self.start = None           # 新启的 MAA：上一进程未结束的 StartUp 作废
            return
        cb = _CALLBACK.match(rest)
        if not cb:
            return
        if _STARTUP not in rest:
            s = self.start
            if s is not None and cb.group(1) == b"TaskChainStart" and int(m.group(2)) == s.pid:
                self.start = None
            return
        try:
            at = datetime.strptime(m.group(1).decode("ascii"), "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return
        pid, kind = int(m.group(2)), cb.group(1)
        if kind == b"TaskChainStart":
            self.start = Start(pid, at)
            return
        s = self.start
        if s is None or s.pid != pid:
            return
        if kind in (b"SubTaskStart", b"SubTaskCompleted"):
            t = _TASK.search(rest)
            task = t.group(1) if t else b""
            if task == PRESS_TASK:
                # 标题页反复点「开始唤醒」是冻屏原地空转，只累计点击次数，不刷新进度
                if kind == b"SubTaskStart":
                    s.presses += 1
            elif task:
                # 信号①：任意合法子节点推进（不再写死只认两个旧节点名）均刷新日志进度时钟与总进度时钟
                if at > s.log_progress:
                    s.log_progress = at
                if at > s.progress:
                    s.progress = at
            return
        self.start = None               # TaskChainCompleted / TaskChainError / TaskChainStopped

    # ---------------------------------------------------------------- effects

    def _end(self, s: Start, now: datetime, quiet: float) -> str:
        self._handled.add((s.pid, s.at))
        ok, why = self.kill(s.pid, "MAA.exe")
        if ok:
            self._mark_restart(now)
        title = texts.MAA_START_STUCK_KILLED if ok else texts.MAA_START_STUCK_KILL_FAILED
        body = texts.maa_start_stuck_body(s.at.strftime("%H:%M"), int((now - s.at).total_seconds() // 60),
                                          s.presses, ok, why, int(quiet // 60))
        pushed = {}
        try:
            errs = self.notifier.send(title, body, alert=True)
            from ark_relay.features import errwatch  # noqa: PLC0415
            pushed = errwatch.group_pushed(title, errs, self.notifier)
        except Exception:
            log.exception("明日方舟开游戏卡住的报警没发出去")
        log.warning("明日方舟开游戏卡住：MAA（PID %s）%s 开始开游戏，%d 秒没进展，「开始唤醒」点了 %d 次；%s",
                    s.pid, s.at.strftime("%H:%M:%S"), int(quiet), s.presses,
                    "已结束 MAA" if ok else f"没结束成：{why}", extra=pushed)
        return title

    def _mark_restart(self, now: datetime) -> None:
        mark_restart(self.state_dir, SCRIPT, now)


def mark_restart(state_dir, script: str, now: datetime) -> None:
    """写下「超时|<script>|<HH:MM:SS>」当日标记，供 runwatch.retry_clock 从重启时刻重新算超时。"""
    if not state_dir:
        return
    key = f"超时|{script}|{now:%H:%M:%S}"

    def add(got):
        cur = list(got) if isinstance(got, list) else []
        return cur if key in cur else [*cur, key]
    try:
        from ark_relay.core.statestore import StateStore  # noqa: PLC0415
        StateStore(state_dir).update("marks", f"alerted:{now:%Y-%m-%d}", add)
    except Exception:
        log.warning("记不下这次重开的时刻：这一班的超时计时还从排定的开跑时间算", exc_info=True)


def start(cfg, notifier) -> bool:
    """启动明日方舟开游戏三信号看门狗线程（仅 Windows 且已配 MAA 目录时启动；事件驱动目录监听）。"""
    from ark_relay.core import watch  # noqa: PLC0415
    if not config.IS_WINDOWS:
        return False
    if not cfg.maa_dir:
        log.info("没配 MAA 目录，明日方舟开游戏卡住时不会自动重开")
        return False
    dog = Watchdog(
        notifier,
        cfg.maa_dir,
        state_dir=cfg.state_dir,
        automas_dir=getattr(cfg, "automas_dir", None),
    )
    debug = Path(cfg.maa_dir) / "debug"
    wake = threading.Event()
    stop_ev = threading.Event()
    watching = watch.start(debug, wake) if debug.is_dir() else False
    if debug.is_dir() and not watching:
        log.debug("挂不上 MAA debug 目录变更通知（%s），明日方舟开游戏看门狗退回定时巡检", debug)
        log.warning("挂不上 MAA 日志目录变更通知，明日方舟开游戏看门狗退回定时巡检")

    def run() -> None:
        nonlocal watching
        try:
            dog.tick()
        except Exception:
            log.exception("明日方舟开游戏看门狗首次巡检失败，继续")
        while not stop_ev.is_set():
            if not watching and debug.is_dir():
                watching = watch.start(debug, wake)
                if watching:
                    log.info("明日方舟开游戏看门狗已补挂 MAA debug 目录变更通知")
            # 空闲期有目录变更通知时纯事件阻塞等待；进入开游戏流程后按 CHECK_EVERY_SECONDS 采样 I/O 与超时
            wait_s = CHECK_EVERY_SECONDS if (dog.start is not None or not watching) else None
            if wake.wait(timeout=wait_s):
                wake.clear()
                if stop_ev.wait(timeout=0.5):
                    break
            try:
                dog.tick()
            except Exception:
                log.exception("明日方舟开游戏看门狗出错，继续")

    threading.Thread(target=run, name="maa-start-watch", daemon=True).start()
    log.info("已挂上明日方舟开游戏看门狗：结合日志节点推进、热更新信号与模拟器读写量，"
             "%d 分钟无进展且无热更新读写才结束 MAA 让 AUTO-MAS 重开%s",
             STARTUP_LIMIT_SECONDS // 60,
             "" if watching else f"（未挂上目录变更通知，暂按 {CHECK_EVERY_SECONDS:.0f} 秒巡检）")
    return True
