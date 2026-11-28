"""系统关机判定（1074 / 1075）、纯 Win32/psutil 进程启动监听（零 WMI COM）与外部关机实时拦截（EvtSubscribe）。"""
from __future__ import annotations

import logging
import threading
import time
try:
    import win32event
except ImportError:
    win32event = None  # type: ignore[assignment]
from datetime import datetime, timedelta, timezone
from ark_relay.core import winproc
from ark_relay.core.config import SERVER_TZ

GOING_DOWN_SETTLE_SECONDS = 15.0


SHUTDOWN_EVENT_WINDOW_SECONDS = 3600


# The System-log events read for a standing request: requested, aborted, booted.
SHUTDOWN_EVENT_IDS = (1074, 1075, 6005)


_EVT_NS = "{http://schemas.microsoft.com/win/2004/08/events/event}"


_SETTLE_STEP = 0.5


def _going_down_soon(seconds: "float | None" = None) -> bool:
    """True when the relay ITSELF has issued the machine power-off, now or within `seconds`."""
    from ark_relay.features import errwatch  # noqa: PLC0415
    if seconds is None:
        seconds = GOING_DOWN_SETTLE_SECONDS
    deadline = time.monotonic() + seconds
    while not errwatch.relay_shutdown_issued():
        left = deadline - time.monotonic()
        if left <= 0:
            return False
        time.sleep(min(_SETTLE_STEP, left))
    return True


def _down_reason() -> str:
    """The words the log line uses for the relay's own power-off."""
    return "中继自己发出了关机命令"


def _shutdown_event_xml(window_s: int = SHUTDOWN_EVENT_WINDOW_SECONDS) -> "list[str] | None":
    """The System log's 1074 / 1075 / 6005 events of the last `window_s` seconds, newest first,
    as event XML; None when it cannot be read (ark_relay.features.shutdown.shutdown.shutdown_event_xml)."""
    from ark_relay.features import shutdown  # noqa: PLC0415
    return shutdown.shutdown_event_xml(window_s, SHUTDOWN_EVENT_IDS)


def shutdown_requested(xmls: "list[str]") -> "dict | None":
    """From 1074 / 1075 / 6005 event XML, newest first: the shutdown request still standing, or None.

    1074 (User32): "The process <param1> has initiated the power off of computer ... on
    behalf of user <param7>"; 1075: that shutdown was aborted; 6005: the machine booted
    (the request before it is over). The newest of the three decides. Returns
    {"clock": HH:MM:SS on the relay's clock, "process": ..., "user": ...}."""
    import xml.etree.ElementTree as ET  # noqa: PLC0415
    for x in xmls:
        try:
            ev = ET.fromstring(x)
        except ET.ParseError:
            continue
        eid = (ev.findtext(f"{_EVT_NS}System/{_EVT_NS}EventID") or "").strip()
        if eid in ("1075", "6005"):
            return None
        if eid != "1074":
            continue
        data = [d.text or "" for d in ev.iter(f"{_EVT_NS}Data")]
        stamp = ev.find(f"{_EVT_NS}System/{_EVT_NS}TimeCreated")
        clock, when = "", None
        if stamp is not None and stamp.get("SystemTime"):
            raw = stamp.get("SystemTime").rstrip("Z")
            head = raw.split(".")[0]
            try:
                when = datetime.fromisoformat(head).replace(tzinfo=timezone.utc)
                clock = when.astimezone(SERVER_TZ).strftime("%H:%M:%S")
            except ValueError:
                clock, when = "", None
        return {"clock": clock, "at": when, "process": data[0] if data else "",
                "user": data[6] if len(data) > 6 else "",
                "comment": data[5] if len(data) > 5 else ""}
    return None


FARM_POWEROFF_MARK = "ark-farm-poweroff.json"
FARM_POWEROFF_SCRIPTS = ("spa_run.py", "is_run.py")
FARM_POWEROFF_MAX_LEAD_SECONDS = 1800


def farm_poweroff_planned(asked: "dict | None", base=None) -> "dict | None":
    """The farm's own power-off mark that explains the standing request `asked` (shutdown_requested), else None.
    -> {"by": script, "at": HH:MM:SS on the relay's clock, "outcome": ...}."""
    import json  # noqa: PLC0415
    from pathlib import Path  # noqa: PLC0415
    from ark_relay.core.config import PROGRAMDATA  # noqa: PLC0415
    if not asked or "shutdown.exe" not in str(asked.get("process") or "").lower() or asked.get("at") is None:
        return None
    try:
        mark = json.loads((Path(base or PROGRAMDATA) / FARM_POWEROFF_MARK).read_text(encoding="utf-8"))
        at = float(mark.get("at") or 0)
        by, outcome = str(mark.get("by") or ""), str(mark.get("outcome") or "")
    except (OSError, ValueError, TypeError, AttributeError):
        return None
    lead = asked["at"].timestamp() - at
    if by not in FARM_POWEROFF_SCRIPTS or not outcome or outcome == "failed" \
            or not -SHUTDOWN_BEFORE_SLACK_SECONDS <= lead <= FARM_POWEROFF_MAX_LEAD_SECONDS:
        return None
    return {"by": by, "at": datetime.fromtimestamp(at, SERVER_TZ).strftime("%H:%M:%S"), "outcome": outcome}


# A power-off request logged up to this long after the drop began still counts as
# before it: the 1074 stamp and the monotonic drop time are read on different clocks.
SHUTDOWN_BEFORE_SLACK_SECONDS = 2


# How far back the 1074 is looked for: `shutdown -s -t N` is logged when given, N earlier.
SHUTDOWN_BEFORE_WINDOW_SECONDS = 3600


def _shutdown_before(since_mono: float) -> "dict | None":
    """The standing Windows power-off request (shutdown_requested) when Windows is shutting
    down (SvcShutdown ran) and the request was logged before the moment `since_mono`
    (time.monotonic()); else None. Unreadable System log -> None, so the caller pushes."""
    from ark_relay.features import errwatch  # noqa: PLC0415
    if not errwatch.os_shutdown():
        return None
    xmls = _shutdown_event_xml(SHUTDOWN_BEFORE_WINDOW_SECONDS)
    asked = shutdown_requested(xmls) if xmls else None
    if asked is None or asked.get("at") is None:
        return None
    began = datetime.now(tz=timezone.utc) - timedelta(seconds=time.monotonic() - since_mono)
    return asked if asked["at"] <= began + timedelta(seconds=SHUTDOWN_BEFORE_SLACK_SECONDS) else None


def _span(seconds: float) -> str:
    """A duration in words: 「45 秒」 under two minutes, 「12 分钟」 after."""
    seconds = max(0.0, float(seconds))
    return f"{seconds:.0f} 秒" if seconds < 120 else f"{seconds / 60:.0f} 分钟"


def _uptime() -> str:
    """Time since Windows booted, h:mm:ss, or '?' where it cannot be read."""
    try:
        import ctypes  # noqa: PLC0415
        k = ctypes.windll.kernel32
        k.GetTickCount64.restype = ctypes.c_ulonglong   # 64-bit; do not truncate
        s = int(k.GetTickCount64()) // 1000
    except Exception:  # noqa: BLE001 - not Windows
        return "?"
    return f"{s // 3600}:{s // 60 % 60:02d}:{s % 60:02d}"


# 进程启动监听默认关注的目标宿主（AUTO-MAS 后台为 python.exe，OK-WW 为 pythonw.exe）
WATCH_TARGETS = ("python.exe", "pythonw.exe")
# 基于 winproc.snapshot() 差量对比的扫描间隔（进程内直接调用原生 API，耗时 <1ms、零子进程、零 COM）
POLL_INTERVAL_SECONDS = 2.0


def _signal_event(evt) -> None:
    """触发主循环唤醒事件：兼容 Python threading.Event 与 Windows win32event 句柄。"""
    if evt is None:
        return
    if hasattr(evt, "set") and callable(evt.set):
        evt.set()
        return
    if win32event is not None:
        win32event.SetEvent(evt)


def _watch_error(exc: BaseException) -> "tuple[str, str]":
    """把进程监听器抛出的异常整理成 (给人看的白话原因, 写入中继日志的细节)。"""
    import traceback  # noqa: PLC0415
    detail = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)[-3:]).strip()
    if isinstance(exc, OSError):
        return "读取系统程序列表失败", detail
    return "程序启动通知读取异常", detail


class _SnapshotSource:
    """基于 winproc.snapshot() 差量对比的纯 Win32/psutil 进程监听源（零 COM 初始化、零 WMI 订阅）。

    每次创建时先抓一份初始基线快照；之后每隔 interval 秒对比一次目标进程集合
    (pid, 小写进程名, create_time)，一旦出现新进程或目标变化立即返回 "event" 唤醒主循环；
    若某次快照返回 ProcState.UNKNOWN（fail-closed），立即上报 ("done", ...) 触发退避与告警。

    事件严格拆分：
    - outer_stop：整条 proc-watch 线程停机事件，仅由 _ProcessWatch.stopping() 触发；
    - self._cancelled：单轮订阅取消事件，cancel() 只置位本轮事件，绝不置位 outer_stop。
    """

    def __init__(
        self,
        outer_stop: threading.Event,
        *,
        snapshot_fn=None,
        targets: "tuple[str, ...]" = WATCH_TARGETS,
        interval: float = POLL_INTERVAL_SECONDS,
    ) -> None:
        self._outer_stop = outer_stop
        self._cancelled = threading.Event()
        self._snapshot_fn = snapshot_fn or winproc.snapshot
        self._targets = {t.lower() for t in targets if t}
        self._interval = max(0.01, float(interval))
        state, rows = self._snapshot_fn()
        if state is winproc.ProcState.UNKNOWN:
            raise RuntimeError("程序列表不可读（UNKNOWN）")
        self._seen = self._extract(rows)

    def _extract(self, rows: "list[winproc.ProcInfo]") -> "set[tuple[int, str, float]]":
        """抽出目标进程的 (pid, 小写进程名, 创建时间戳) 签名集合，避免 PID 复用漏检。"""
        out: set[tuple[int, str, float]] = set()
        for p in rows:
            low = (p.name or "").lower()
            if not self._targets or low in self._targets:
                out.add((int(p.pid), low, float(p.create_time)))
        return out

    def _wait_interval(self) -> "str | None":
        """按轮询间隔等待：外层停机立刻返回 'stop'，本轮取消返回 'cancelled'，到期返回 None。"""
        if self._outer_stop.is_set():
            return "stop"
        if self._cancelled.is_set():
            return "cancelled"
        # 分段等待（上限 0.2s）：既保证外层停机零延迟唤醒，也保证并发调用单轮 cancel() 能及时退出当前轮次。
        deadline = time.monotonic() + self._interval
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                return None
            if self._outer_stop.wait(min(left, 0.2)):
                return "stop"
            if self._cancelled.is_set():
                return "cancelled"

    def wait(self):
        """阻塞等待直到：① 外层停机 -> 'stop'；② 本轮取消/快照失败 -> ('done', ...)；③ 发现新目标进程 -> 'event'。"""
        while True:
            stop_kind = self._wait_interval()
            if stop_kind == "stop":
                return "stop"
            if stop_kind == "cancelled":
                return "done", ("本轮程序启动通知已取消", "snapshot source cancelled")
            state, rows = self._snapshot_fn()
            if state is winproc.ProcState.UNKNOWN:
                return "done", ("读取系统程序列表失败", "winproc.snapshot returned ProcState.UNKNOWN")
            cur = self._extract(rows)
            added = cur - self._seen
            self._seen = cur
            if added:
                return "event"

    def cancel(self) -> None:
        """仅置位本轮订阅取消事件，绝不置位外层 outer_stop（幂等、无 COM 句柄、永不抛异常）。"""
        self._cancelled.set()


# 沿用 ark.service 日志名，与主循环、上机核对 #59 和既有日志查询口径保持一致。
log = logging.getLogger("ark.service")


# 降级路径（进程监听不可用）时复查 AUTO-MAS 存活的保底周期（秒）。
AUTOMAS_CHECK_SECONDS = 120


# 进程监听连续断连超过该时长仍未恢复时，发一条 ERROR 群告警。
OUTAGE_ALARM_SECONDS = 600.0


# 服务停止时等待监听线程退出的上限（秒），远小于 SvcStop 15 秒强退护栏。
CANCEL_WAIT_SECONDS = 2.0


# 本进程启动时的单调时钟基准，用于诊断行输出中继已运行时长。
_STARTED = time.monotonic()


class _ProcessWatch:
    """进程启动监听器状态机：负责订阅/差量轮询、发现新进程唤醒主循环、异常退避重试与关机甄别。"""

    def __init__(self, evt, alive: dict, log, subscribe, wake=None):
        self.evt, self.alive, self.log = evt, alive, log
        self._subscribe = subscribe
        self._wake = wake          # 唤醒阻塞中的监听源，使其立刻返回 "stop"
        # 停止信号：stopping() 置位后不再发起新的监听周期
        self._stop = threading.Event()
        # 标记是否正处于活跃监听中，与 _stop 同受 _lock 保护
        self._busy = False
        self._lock = threading.Lock()
        # 监听线程彻底退出后置位，stopping() 等待此信号确认无残留线程
        self.ended = threading.Event()
        self.delay = 5.0
        self.down_since = None     # 当前掉线周期的单调时钟起点；正常监听时为 None
        self.alarmed = False       # 本轮掉线是否已推送过长时故障告警或归因于关机
        self.sub = None            # 当前活跃监听信息：{"at", "events", "last"}
        # 当前掉线周期尚未结案的故障上下文：{"why", "detail", "live", "t0", "diag"}
        self.fault = None

    def run(self) -> None:
        """循环执行监听周期，遇异常退避重连，直到收到停止信号为止。"""
        while self.cycle():
            pass

    def cycle(self) -> bool:
        """单个监听生命周期：建立监听源 -> 等待事件直至停止或失败 -> 汇报并退避。"""
        with self._lock:
            if self._stop.is_set():
                return False
            self._busy = True
        source, failure = None, None
        try:
            source = self._subscribe()
            self.sub = {"at": time.monotonic(), "events": 0, "last": None}
            self._subscribed()
            while True:
                got = source.wait()
                if got == "event":
                    self.sub["events"] += 1
                    self.sub["last"] = time.monotonic()
                    _signal_event(self.evt)
                    continue
                if got != "stop":
                    failure = got[1]
                break
        except Exception as exc:  # noqa: BLE001 - 所有监听异常统一转交 _failed 分级汇报
            failure = _watch_error(exc)
        finally:
            if source is not None:
                source.cancel()
            source = None
            with self._lock:
                self._busy = False
        if failure is None or self._stop.is_set():
            return False
        time.sleep(self._failed(failure))
        self.delay = min(self.delay * 2, 60.0)
        return True

    def _subscribed(self) -> None:
        """监听建立/恢复成功时刷新健康状态；若此前经历过未报群掉线则发 WARNING 暴露原因。"""
        released = self._release_if_cancelled()
        if self.down_since is not None:
            down = time.monotonic() - self.down_since
            fault = self.fault
            if fault is not None and (fault["diag"] or released):
                # 期间已报过群的恢复属事后闭环，改记 info（不重复刷群、不进日报）；
                # 未报过群的真实断连恢复必须保持 warning 直推企微群暴露故障。
                if self.alarmed:
                    self.log.info("系统的程序启动通知%s %.0f 秒（%s），已经自己%s订上（期间报过群）\n%s",
                                  "断过" if fault["live"] else "订不上的情况持续了", down, fault["why"],
                                  "重新" if fault["live"] else "", fault["diag"])
                else:
                    self.log.warning("系统的程序启动通知%s %.0f 秒（%s），已经自己%s订上\n%s",
                                     "断过" if fault["live"] else "订不上的情况持续了", down, fault["why"],
                                     "重新" if fault["live"] else "", fault["diag"])
            else:
                self.log.info("系统的程序启动通知已重新订上（断了 %.0f 秒），不再每 %d 秒查一次 AUTO-MAS",
                              down, AUTOMAS_CHECK_SECONDS)
        self.down_since, self.alarmed, self.delay, self.fault = None, False, 5.0, None
        self.alive["ok"] = True

    def stopping(self) -> None:
        """中继停止前先结算尚未恢复的掉线故障，再取消监听源并等待监听线程收尾退出。"""
        self._push_open_drop()
        self._cancel()

    def _cancel(self) -> None:
        """向监听线程发停止信号并最多等待 CANCEL_WAIT_SECONDS 秒确认其退出（幂等）。"""
        with self._lock:
            if self._stop.is_set():
                return
            self._stop.set()
            busy = self._busy
        if not busy:
            return
        t0 = time.monotonic()
        if self._wake is not None:
            self._wake()
        if self.ended.wait(CANCEL_WAIT_SECONDS):
            self.log.info("系统的程序启动通知已取消订阅（用了 %.1f 秒），中继停下时不留订阅",
                          time.monotonic() - t0)
        else:
            self.log.warning("中继停下前，系统的程序启动通知的订阅 %.0f 秒内没取消完，中继照常停下",
                             CANCEL_WAIT_SECONDS)

    def _push_open_drop(self) -> None:
        """中继停止时若监听仍处于掉线状态，除确属关机收尾外一律推 ERROR 群告警。"""
        from ark_relay.features import errwatch  # noqa: PLC0415
        self._release_if_cancelled()
        fault, since = self.fault, self.down_since
        if fault is None or since is None or self.alarmed:
            return
        if not fault["diag"] and errwatch.relay_shutdown_issued():
            self.log.info("%s，系统的程序启动通知断开后中继也停下了", _down_reason())
            return
        asked = _shutdown_before(since)
        if asked is not None:
            self.log.info("Windows 关机（%s 于 %s 发起，账户 %s），系统的程序启动通知在那之后断开，"
                          "随后中继停下，按正常关机处理，不算故障", asked["process"] or "读不到",
                          asked["clock"] or "读不到", asked["user"] or "读不到")
            return
        self.alarmed = True
        self.log.error("系统的程序启动通知断了 %.0f 秒（%s），到中继停下时还没重新订上\n%s",
                       time.monotonic() - since, fault["why"],
                       fault["diag"] or f"diag: {fault['detail']}; the stop came before the diag was taken")

    def _diag(self, live, detail: str, t0: float) -> str:
        """生成第二行结构化诊断信息（零外部子进程、零 WMI 查询），供排查与上机核对 #59 使用。"""
        if live:
            last = f"{t0 - live['last']:.1f} s before" if live["last"] is not None else "-"
            sub = f"subscription up {t0 - live['at']:.1f} s, {live['events']} events, last {last}"
        else:
            sub = "subscription not made"
        return (f"diag: {detail}; {sub}; relay up {t0 - _STARTED:.0f} s; "
                f"machine up {_uptime()}; backend: winproc-snapshot")

    def _left(self, t0: float) -> "tuple[float, str]":
        """按故障发生时刻计算剩余退避等待秒数与白话时间描述。"""
        left = max(0.0, self.delay - (time.monotonic() - t0))
        return left, (f"{left:.0f} 秒后" if left >= 1 else "马上")

    def _release_if_cancelled(self) -> bool:
        """若先前归因于中继自发关机的掉线遇到关机被取消，则重新按普通掉线计时和告警。"""
        from ark_relay.features import errwatch  # noqa: PLC0415
        fault = self.fault
        if fault is None or not fault.get("held") or errwatch.relay_shutdown_issued():
            return False
        fault["held"] = False
        self.alarmed = False
        self.log.info("中继自己的关机没有进行下去，系统的程序启动通知还没重新订上，按普通断开处理")
        return True

    def _failed(self, failure: "tuple[str, str]") -> float:
        """处理一次监听失败：把 alive['ok'] 降级为 False、唤醒主循环切保底巡检并按时长决定日志级别。"""
        t0 = time.monotonic()
        live, self.sub = self.sub, None
        if self._release_if_cancelled():
            self.down_since = None
        first = self.down_since is None
        if first:
            self.down_since = t0
        self.alive["ok"] = False
        _signal_event(self.evt)   # 立即唤醒主循环切到 AUTOMAS_CHECK_SECONDS 降级巡检
        why, detail = failure
        long_outage = not self.alarmed and t0 - self.down_since >= OUTAGE_ALARM_SECONDS
        if not (first or long_outage):
            self.log.info("系统的程序启动通知还没重新订上（%s），%.0f 秒后再试", why, self.delay)
            return self.delay
        if first:
            self.fault = {"why": why, "detail": detail, "live": live, "t0": t0, "diag": ""}
        if _going_down_soon():
            self.alarmed = True
            self.fault["held"] = True
            self.log.info("%s，系统的程序启动通知此时断开，按关机处理，不算故障\n%s",
                          _down_reason(), self._diag(live, detail, t0))
            return self._left(t0)[0]
        diag = self._diag(live, detail, t0)
        left, when = self._left(t0)
        if long_outage:
            self.alarmed = True
            self.log.error("系统的程序启动通知已经 %.0f 分钟没重新订上（%s），这段时间每 %d 秒查一次 "
                           "AUTO-MAS 在不在，中继还在继续试\n%s",
                           (t0 - self.down_since) / 60, why, AUTOMAS_CHECK_SECONDS, diag)
            return left
        self.fault["diag"] = diag
        minutes = OUTAGE_ALARM_SECONDS // 60
        if live:
            self.log.info("系统的程序启动通知断了（%s），先改为每 %d 秒查一次 AUTO-MAS 在不在，"
                          "%s重新订阅；订回来了报到群里（断开的原因还没查清），%d 分钟还没订回来也报到群里\n%s",
                          why, AUTOMAS_CHECK_SECONDS, when, minutes, diag)
        else:
            self.log.info("系统的程序启动通知订不上（%s），先改为每 %d 秒查一次 AUTO-MAS 在不在，"
                          "%s再试；订上了报到群里（订不上的原因还没查清），%d 分钟还没订上也报到群里\n%s",
                          why, AUTOMAS_CHECK_SECONDS, when, minutes, diag)
        return left


def _start_process_watch(evt, alive: dict, log, *, snapshot_fn=None,
                         interval: float = POLL_INTERVAL_SECONDS) -> bool:
    """启动基于 winproc.snapshot() 差量对比的纯 Win32/psutil 进程监听线程（零 WMI / 零 COM）。

    启动前同步做一次快照探活：若连初始进程表都读不到（UNKNOWN）直接返回 False，
    让主循环立刻走 AUTOMAS_CHECK_SECONDS 兜底巡检，不假装监听已建立。
    """
    snap = snapshot_fn or winproc.snapshot
    try:
        state, _rows = snap()
    except Exception:  # noqa: BLE001 - 启动探活失败走降级
        return False
    if state is winproc.ProcState.UNKNOWN:
        return False

    # 外层整线程停机事件：仅在 stopping() 时通过 wake 置位；单轮 _SnapshotSource.cancel() 绝不触碰它，
    # 防止遇到 1 次瞬态 UNKNOWN 后误置位停机事件导致重连假恢复并永久退出监听线程。
    outer_stop = threading.Event()
    watch = _ProcessWatch(
        evt, alive, log,
        lambda: _SnapshotSource(outer_stop, snapshot_fn=snap, interval=interval),
        wake=outer_stop.set,
    )
    alive["watch"] = watch      # automas_keeper.stopping() 通过这里取消监听并回收线程

    def run() -> None:
        try:
            watch.run()
        finally:
            watch.ended.set()

    threading.Thread(target=run, name="proc-watch", daemon=True).start()
    return True


_PENDING_EXT_TTL_S = 2 * 3600.0


def _make_evt_callback(q):
    """Build an EvtSubscribe callback capturing only the SimpleQueue (no reference cycle)."""
    import win32evtlog  # noqa: PLC0415

    def _cb(action, _ctx, event) -> None:
        if action != win32evtlog.EvtSubscribeActionDeliver:
            return
        try:
            xml = win32evtlog.EvtRender(event, win32evtlog.EvtRenderEventXml)
        except Exception:  # noqa: BLE001 - pywintypes.error is not an OSError
            return
        if xml:
            q.put(("xml", str(xml)))

    return _cb


class ShutdownGuardWatch:
    """Live System-log subscriber (1074/1075) that aborts external shutdowns while alarm_hold is active."""

    def __init__(self, state_dir, eng, notifier, log_obj=None) -> None:
        import queue  # noqa: PLC0415
        self._state_dir = state_dir
        self._eng = eng
        self._notifier = notifier
        self._log = log_obj or logging.getLogger("ark.procwatch")
        self._q: "queue.SimpleQueue" = queue.SimpleQueue()
        self._sub = None
        self._thread: threading.Thread | None = None
        self._pending_ext_1074: "tuple[dict, float] | None" = None

    def start(self, *, subscribe: bool = True) -> bool:
        from ark_relay.features import shutdown  # noqa: PLC0415
        if subscribe:
            try:
                import win32evtlog  # noqa: PLC0415
                cb = _make_evt_callback(self._q)
                self._sub = win32evtlog.EvtSubscribe(
                    "System",
                    win32evtlog.EvtSubscribeToFutureEvents,
                    Query="*[System[(EventID=1074 or EventID=1075)]]",
                    Callback=cb,
                )
            except Exception:  # noqa: BLE001 - pywintypes.error is not an OSError
                self._log.warning("未能启动外部关机事件订阅", exc_info=True)
                self._sub = None
        shutdown.register_guard_queue(self._q)
        self._thread = threading.Thread(target=self._run, name="shutdown-guard", daemon=True)
        self._thread.start()
        return self._sub is not None

    def stop(self) -> None:
        from ark_relay.features import shutdown  # noqa: PLC0415
        shutdown.register_guard_queue(None)
        sub, self._sub = self._sub, None
        if sub is not None:
            try:
                if hasattr(sub, "Close"):
                    sub.Close()
            except Exception:  # noqa: BLE001 - closing Win32 handle on teardown
                pass
        self._q.put(None)
        t = self._thread
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=2.0)

    def _run(self) -> None:
        while True:
            item = self._q.get()
            if item is None:
                return
            kind, payload = item
            try:
                if kind == "alarm_hold":
                    self._handle_alarm_hold()
                elif kind == "xml":
                    self._handle_xml(payload)
            except Exception:  # noqa: BLE001 - guard thread must survive bad events
                self._log.warning("处理外部关机防护事件时异常", exc_info=True)

    def _handle_xml(self, xml: str) -> None:
        import xml.etree.ElementTree as ET  # noqa: PLC0415
        try:
            ev = ET.fromstring(xml)
        except ET.ParseError:
            return
        eid = (ev.findtext(f"{_EVT_NS}System/{_EVT_NS}EventID") or "").strip()
        if eid == "1075":
            self._pending_ext_1074 = None
            return
        if eid == "1074":
            self._handle_1074(xml)

    def _handle_1074(self, xml: str) -> None:
        from ark_relay.core import texts  # noqa: PLC0415
        from ark_relay.features import errwatch, modes, shutdown  # noqa: PLC0415
        if errwatch.relay_shutdown_issued():
            return
        asked = shutdown_requested([xml])
        if not asked:
            return
        if shutdown.poweroff_in_progress(asked.get("at")) or farm_poweroff_planned(asked):
            return
        hold = modes.alarm_hold_info(self._state_dir)
        if hold is None:
            self._pending_ext_1074 = (asked, time.monotonic() + _PENDING_EXT_TTL_S)
            return
        rc = self._eng._abort_power_off()
        body = texts.alarm_shutdown_aborted_body(
            rc == 0, rc,
            str(asked.get("user") or ""),
            str(asked.get("process") or ""),
            str(asked.get("comment") or ""),
        )
        self._log.info("故障留机期间收到外部 1074，尝试取消关机（rc=%s，%s）", rc, asked.get("process"))
        self._notifier.send(texts.ALARM_SHUTDOWN_ABORTED, body, alert=True)

    def _handle_alarm_hold(self) -> None:
        from ark_relay.core import texts  # noqa: PLC0415
        from ark_relay.features import errwatch, shutdown  # noqa: PLC0415
        if errwatch.relay_shutdown_issued():
            return
        pending = self._pending_ext_1074
        if pending is None:
            return
        asked, exp = pending
        if time.monotonic() > exp:
            self._pending_ext_1074 = None
            return
        rc = self._eng._abort_power_off()
        if rc in (0, shutdown.NO_SHUTDOWN_IN_PROGRESS):
            self._pending_ext_1074 = None
        if rc == shutdown.NO_SHUTDOWN_IN_PROGRESS:
            return
        body = texts.alarm_shutdown_aborted_body(
            rc == 0, rc,
            str(asked.get("user") or ""),
            str(asked.get("process") or ""),
            str(asked.get("comment") or ""),
        )
        self._log.info("挂起故障留机锁后尝试取消先前外部 1074（rc=%s，%s）", rc, asked.get("process"))
        self._notifier.send(texts.ALARM_SHUTDOWN_ABORTED, body, alert=True)


def start_shutdown_guard(cfg, eng, notifier, log_obj=None) -> "ShutdownGuardWatch | None":
    from ark_relay.core import config  # noqa: PLC0415
    if (not config.IS_WINDOWS
            or not getattr(cfg, "state_dir", None)
            or eng is None
            or not hasattr(eng, "_abort_power_off")
            or notifier is None):
        return None
    w = ShutdownGuardWatch(cfg.state_dir, eng, notifier, log_obj)
    w.start(subscribe=True)
    return w
