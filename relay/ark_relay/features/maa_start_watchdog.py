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
import time
from datetime import datetime, timedelta
from pathlib import Path

from ark_relay.core import config, texts, winproc
from ark_relay.features import maaend_watchdog

log = logging.getLogger("ark.maa_start_watchdog")

SCRIPT = "MAA"                     # AUTO-MAS task_info 里的脚本名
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
# 单次开游戏过程最多允许 1 次 I/O 计数回落重建基线（防模拟器子进程反复崩溃/读数抖动无限推迟介入）
MAX_IO_DROP_RESETS = 1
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
        "io_high_water",
        "io_drop_resets",
        "io_post_drop_streak",
    )

    def __init__(self, pid: int, at: datetime):
        self.pid = pid
        self.at = at
        self.progress = at
        self.log_progress = at
        self.presses = 0
        self.hot_update = False
        self.io_bytes: int | float | None = None
        self.io_high_water: int | float | None = None
        self.io_drop_resets = 0
        self.io_post_drop_streak = 0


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
    except OSError:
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

    def _sample_emulator_io(self, s: Start, now: datetime) -> bool:
        """信号③：采样模拟器累计读写 I/O，单拍有效增量达到阈值且在宽限上限内说明正在下载热更新，刷新进度时钟。

        返回值：True 表示本拍仅在建立基线或进行回落后单拍确认（尚无可靠增量裁决），调用方本拍暂缓出手：
        - 首次冷接管采样：建初始基线并暂缓本拍（守住「重启中继冷接管不误杀正在热更新的在跑队列」）；
        - 计数器回落：同一次开游戏最多允许 `MAX_IO_DROP_RESETS`（1）次重建基线并暂缓 1 拍；超过上限后绝不降基线、
          绝不暂缓出手，防止计数器连续下降或来回震荡（100→50→99→40）把看门狗无限拖死；
        - 回落后尚未净超过历史高水位时，须连续 2 拍有效增长才确认真下载（挡住单拍假反弹）；
        - 每拍滚动推进基线，杜绝冻屏模拟器慢速背景写盘跨多拍累加骗过阈值；
        - 纯 I/O 延长进度受 `MAX_IO_ONLY_GRACE_SECONDS`（20 分钟）封顶，异常写盘死循环无法永久阻挡介入。
        """
        if self.emu_io is None:
            return False
        try:
            io_state, cur_bytes = self.emu_io()
        except Exception:  # noqa: BLE001 - I/O 采样异常不得阻断看门狗
            return False
        if io_state is not winproc.ProcState.ALIVE:
            return False
        cap = s.log_progress + timedelta(seconds=MAX_IO_ONLY_GRACE_SECONDS)
        if s.io_bytes is None:
            # 首次冷接管采样：只建初始基线与高水位，要求本拍暂缓出手，待下一拍取真实差分样本
            s.io_bytes = cur_bytes
            s.io_high_water = cur_bytes
            return now <= cap
        if cur_bytes < s.io_bytes:
            # 计数器回落：清空回落后连续增长计数；同一次开游戏最多宽限 MAX_IO_DROP_RESETS 次重建基线，
            # 超过后既不降低基线也不推迟出手，按无进展直接进入超时裁决
            s.io_post_drop_streak = 0
            if s.io_drop_resets < MAX_IO_DROP_RESETS and now <= cap:
                s.io_drop_resets += 1
                s.io_bytes = cur_bytes
                return True
            return False
        # 计数器未回落：按单拍真实增量判定，并始终把基线滚到本拍值以防低速噪音跨多拍累计触发
        delta = cur_bytes - s.io_bytes
        s.io_bytes = cur_bytes
        prev_hw = s.io_high_water if s.io_high_water is not None else cur_bytes
        if cur_bytes > prev_hw:
            s.io_high_water = cur_bytes
        if delta < IO_ACTIVE_DELTA_BYTES:
            s.io_post_drop_streak = 0
            return False
        if now > cap:
            # 距上次真实 asst.log 节点推进已超过纯 I/O 宽限上限（20 分钟）：不再延长进度也不给确认宽限
            return False
        if s.io_drop_resets > 0 and cur_bytes < prev_hw + IO_ACTIVE_DELTA_BYTES:
            # 发生过回落且尚未净超历史高水位：第 1 拍只进入观察暂缓（不刷新 progress），
            # 须连续第 2 拍继续真下载才刷新进度，挡住 100→50→99→40 震荡假进展
            s.io_post_drop_streak += 1
            if s.io_post_drop_streak < 2:
                return True
        effective = min(now, cap)
        if effective > s.progress:
            s.progress = effective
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
        # 信号③：先更新模拟器 I/O 活跃度，持续下载热更新时自动刷新进度时钟；
        # 若本拍刚建/重建 I/O 基线，本拍暂缓出手，防止中继重启冷接管正在热更新的 MAA 时首拍误杀
        io_baseline_only = self._sample_emulator_io(s, now)
        # 信号②：检查 AUTO-MAS app.log 是否提示正在热更新，命中时拉长静默容忍期
        if not s.hot_update and self.automas_dir is not None:
            if _automas_hot_update_seen(self.automas_dir, s.at, now):
                s.hot_update = True
                log.info("明日方舟开游戏看门狗：检测到 AUTO-MAS 游戏热更新信号，静默容忍期拉长至 %d 分钟",
                         HOT_UPDATE_LIMIT_SECONDS // 60)
        if io_baseline_only:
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
        except OSError:
            return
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
        except OSError:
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
    """启动明日方舟开游戏三信号看门狗线程（仅 Windows 且已配 MAA 目录时启动）。"""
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

    def run() -> None:
        while True:
            time.sleep(CHECK_EVERY_SECONDS)
            try:
                dog.tick()
            except Exception:
                log.exception("明日方舟开游戏看门狗出错，继续")

    threading.Thread(target=run, name="maa-start-watch", daemon=True).start()
    log.info("已挂上明日方舟开游戏看门狗：结合日志节点推进、热更新信号与模拟器读写量，"
             "%d 分钟无进展且无热更新读写才结束 MAA 让 AUTO-MAS 重开", STARTUP_LIMIT_SECONDS // 60)
    return True
