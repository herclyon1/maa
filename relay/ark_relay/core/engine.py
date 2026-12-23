"""The relay loop, shared by local mode and server mode.

Given a Source of run records, this decides what to say and when to say it:

    failure       push immediately
    success       book it silently, no push
    end of day    push one daily report (日报)

Judgment happens here in plain Python. The model is asked for wording only,
after the verdict is already fixed.
"""
from __future__ import annotations

import logging
import subprocess
import threading
import time
from datetime import datetime, timedelta
from functools import partial
import types

from ark_relay.core import config, texts, winproc
from ark_relay.features import handle, handle as missed
from ark_relay.features import modes
from ark_relay.features import selfcheck as tape
from ark_relay.core import plan
from ark_relay.features import report, runwatch, trigger
from ark_relay.features import shutdown
from ark_relay.core.config import SERVER_TZ, Config, RunRecord
from ark_relay.core.ledger import State
from ark_relay.core.statestore import StateCorruptError
from ark_relay.features.handle import MISSED_GRACE_MIN
from ark_relay.core.notify import Notifier
from ark_relay.core.collector import Source

log = logging.getLogger("ark.engine")

# Engine steps not taken while hard-locked (features/hardlock.py): each starts a run or
# writes into AUTO-MAS, the games or COS.
LOCKED_STEPS = frozenset({
    "明日方舟活动提醒", "需求表", "关卡门", "重试上限", "补跑", "补活跃", "基质刷垫子", "队列后更新", "周常门",
})
# Short-lived cache for `_scripts_running`; see the comment on that method.
_SCRIPTS_CACHE: dict = {"at": -1e9, "val": False, "gen": 0}
_SCRIPTS_CACHE_LOCK = threading.Lock()
_SCRIPTS_TTL = 3.0
# An OK-WW process whose log is older than this is hung and no longer counts as running
# (_okww_up); the number is in runwatch's one table of stall limits.
OKWW_QUIET_MIN = runwatch.stall_min("OK-WW", "开着、日志不动")


def forget_scripts_cache() -> None:
    """Drop the cached `_scripts_running` answer, so the next ask goes to AUTO-MAS.

    For whoever has just started something (a queued phone order applied, a
    make-up dispatched): within the same tick the shutdown decision or the
    make-up step would otherwise reuse the 「nothing runs」 read before it, and
    power off or dispatch on top of the run that has just been started.
    """
    with _SCRIPTS_CACHE_LOCK:
        _SCRIPTS_CACHE["at"] = -1e9
        _SCRIPTS_CACHE["val"] = False
        _SCRIPTS_CACHE["gen"] = _SCRIPTS_CACHE.get("gen", 0) + 1

_RUNTIME_PATH = "/api/dispatch/runtime-snapshot"   # the only confirmed GET endpoint
_SNAPSHOT_DONE = {"完成", "异常", "失败", "跳过", "中止", "取消"}
# 队列里尚未轮到的脚本处于等待态：与 _SNAPSHOT_DONE 不同（仍属未完成），但此刻并未在跑、未锁配置
_SNAPSHOT_WAITING = {"等待", "未开始"}
_TASK_DONE = {"success", "error", "cancelled"}
# Consecutive runtime-snapshot timeouts count as "busy" only up to this cap (covers
# transient event-loop blocks like MaaEnd's 10 s startup setup on 2026-11-23 without
# letting a permanently deadlocked AUTO-MAS hold missed-run checks and shutdown forever).
_SNAP_TIMEOUT_CAP_S = 180.0
_SNAP_TIMEOUT: dict = {"since": None, "capped_logged": False, "garbled_said": False}
_SNAP_TIMEOUT_LOCK = threading.Lock()
# Engine._gu_rerun_at: written by the game-update thread, read by the tick.
_GU_LOCK = threading.Lock()
_SNAP_STATE = threading.local()


def _task_items(task) -> list[dict]:
    """Per-script status dicts ({name, status, ...}) of one runtime-snapshot task:
    task["task"]["scripts"] (order + data[uid]["info"]), where AUTO-MAS v5.9 and later
    keep them. Returns [] when a task was just dispatched and has no script items yet.
    """
    tree = task.get("task") if isinstance(task, dict) else None
    scripts = tree.get("scripts") if isinstance(tree, dict) else None
    data = scripts.get("data") if isinstance(scripts, dict) else None
    if not isinstance(data, dict):
        return []
    out: list[dict] = []
    seen: set[str] = set()
    # The items in their queue order first, then any item the order leaves out.
    order = [uid for ref in scripts.get("order") or [] if isinstance(ref, dict) and (uid := ref.get("uid"))]
    for uid in (*order, *data):
        if uid in data and uid not in seen:
            seen.add(uid)
            if isinstance(info := data[uid].get("info") if isinstance(data[uid], dict) else None, dict):
                out.append(info)
    return out


def _task_unfinished(task) -> bool:
    """Is this one runtime-snapshot task still unfinished?

    The one criterion shared by `_judge_snapshot` and the red button
    (redbutton._estop_live_tasks), so the two can never disagree about what
    "still running" means.
    """
    info = _task_items(task)
    if not info:
        top = ((task or {}).get("task") or {}).get("info") if isinstance(task, dict) else None
        status = str((top or {}).get("status") or "") if isinstance(top, dict) else ""
        return status not in _TASK_DONE   # just dispatched, no status of any kind yet
    return any(str(item.get("status") or "") not in _SNAPSHOT_DONE for item in info)


def _judge_snapshot(snap) -> bool:
    """Does runtime-snapshot still hold an unfinished task? (Sample shape in the tests.)"""
    return any(_task_unfinished(task) for task in (snap or {}).get("tasks") or [])


def _script_unfinished(snap, name: str) -> bool:
    """Is the script `name` (MAA / OK-WW / MaaEnd) still unfinished in this snapshot?

    Narrower than `_judge_snapshot` on purpose: a held failure of one script only
    has to wait for that script's own retries, not for the rest of the queue.
    """
    for task in (snap or {}).get("tasks") or []:
        if str((task or {}).get("mode") or "") == "ScriptConfig":
            continue    # 打开「设置脚本」窗不是脚本在跑，不阻其他游戏失败结算
        info = _task_items(task)
        if not info:
            if _task_unfinished(task):
                return True      # just dispatched, cannot tell which script yet
            continue
        if any(str(item.get("name") or "") == name
               and str(item.get("status") or "") not in _SNAPSHOT_DONE for item in info):
            return True
    return False


def _item_matches_script(item: dict, target: str) -> bool:
    """判断 runtime-snapshot 的单个脚本项是否对应规范脚本名 `target`（MAA / OK-WW / MaaEnd）。"""
    for field in ("name", "script_type"):
        raw = str(item.get(field) or "").strip()
        if not raw:
            continue
        if (config.canon_script(raw) or raw).lower() == target.lower():
            return True
    return False


def _script_actively_running(snap, name: str) -> bool:
    """判断单款脚本 `name` 此刻是否正在执行（或正开着对应脚本的「设置脚本」）。

    与 `_script_unfinished` 的核心区别：队列里还没轮到的「等待」脚本不算正在执行，
    AUTO-MAS 尚未锁定它的配置也尚未拷贝它的母本，允许立即落盘改配并在本趟轮到时直接生效。
    """
    target = config.canon_script(name) or (name or "").strip()
    if not target:
        return _judge_snapshot(snap)
    for task in (snap or {}).get("tasks") or []:
        if not _task_unfinished(task):
            continue
        info = _task_items(task)
        if not info:
            # 刚派发还没填出脚本列表，或未附脚本列表的设置会话：保守按在跑算
            return True
        if str((task or {}).get("mode") or "") == "ScriptConfig":
            if any(_item_matches_script(item, target) for item in info):
                return True
            continue
        for item in info:
            if not _item_matches_script(item, target):
                continue
            status = str(item.get("status") or "").strip()
            if status not in _SNAPSHOT_DONE and status not in _SNAPSHOT_WAITING:
                return True
    return False


def _queue_actively_running(snap, queue_name: str) -> bool:
    """判断指定调度队列（如「早班」「晚班」）此刻是否在 AUTO-MAS 里未结束。"""
    want = config.canonical(queue_name)
    for task in (snap or {}).get("tasks") or []:
        if not _task_unfinished(task):
            continue
        top = ((task or {}).get("task") or {}).get("info") if isinstance(task, dict) else None
        tname = config.canonical(str((top or {}).get("name") or ""))
        if not tname or tname == want:
            return True
    return False


def _script_proc_running(name: str) -> bool:
    """按单款脚本检查其本机进程是否在跑（进程表读不到保守返 True；OK-WW 另核 python 命令行）。"""
    target = config.canon_script(name)
    procs = config.SCRIPT_PROC_EVIDENCE.get(target)
    if procs is None:
        return Engine._scripts_running()
    state, _matched = winproc.any_running(procs)
    if state is winproc.ProcState.UNKNOWN or state is winproc.ProcState.ALIVE:
        return True
    return _okww_up() if target == "OK-WW" else False


def _automas_snapshot():
    """AUTO-MAS's runtime-snapshot, parsed; None when it cannot be asked."""
    import json  # noqa: PLC0415
    import urllib.request  # noqa: PLC0415
    from ark_relay.core.config import mas_base  # noqa: PLC0415
    _SNAP_STATE.timed_out = False
    try:
        with urllib.request.urlopen(mas_base() + _RUNTIME_PATH, timeout=3) as r:
            raw = r.read()
    except Exception as exc:  # noqa: BLE001 - no endpoint -> fall back to the process check
        log_capped = False
        with _SNAP_TIMEOUT_LOCK:
            if isinstance(exc, TimeoutError) or isinstance(getattr(exc, "reason", None), TimeoutError):
                now_m = time.monotonic()
                if (since := _SNAP_TIMEOUT["since"]) is None:
                    since = _SNAP_TIMEOUT["since"] = now_m
                    _SNAP_TIMEOUT["capped_logged"] = False
                if now_m - since <= _SNAP_TIMEOUT_CAP_S:
                    _SNAP_STATE.timed_out = True
                elif not _SNAP_TIMEOUT["capped_logged"]:
                    _SNAP_TIMEOUT["capped_logged"] = log_capped = True
            else:
                _SNAP_TIMEOUT.update(since=None, capped_logged=False)
        if log_capped:
            log.info("调度程序运行快照已连续超时超过 %d 秒，改回查程序列表", int(_SNAP_TIMEOUT_CAP_S))
        tape.answer("mas", _RUNTIME_PATH, error=exc)
        return None
    with _SNAP_TIMEOUT_LOCK:
        _SNAP_TIMEOUT.update(since=None, capped_logged=False)
    tape.answer("mas", _RUNTIME_PATH, body=raw, resp=r)
    try:
        got = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        # No answer (the process check decides), but said: once per streak of unreadable answers.
        with _SNAP_TIMEOUT_LOCK:
            first, _SNAP_TIMEOUT["garbled_said"] = not _SNAP_TIMEOUT["garbled_said"], True
        if first:
            log.debug("AUTO-MAS 运行快照回答读不懂（%s）：%r", type(exc).__name__, raw[:120])
            log.info("调度程序运行快照的回答读不懂，改查程序列表", exc_info=True)
        return None
    with _SNAP_TIMEOUT_LOCK:
        _SNAP_TIMEOUT["garbled_said"] = False
    return got


def script_config_open() -> bool:
    """True while AUTO-MAS has an open 「设置脚本」 (ScriptConfig) session: master-config writers
    must not race AUTO-MAS's close-session copy-back (R-09). runtime-snapshot lists those
    sessions (its update of 2026-11-16 hides only the old update-maintenance tasks); the
    app.log fallback read 「创建任务」 lines AUTO-MAS has not written since then, and went."""
    snap = _automas_snapshot()
    return isinstance(snap, dict) and any(
        str((task or {}).get("mode") or "") == "ScriptConfig" and _task_unfinished(task) for task in snap.get("tasks") or [])


def _automas_busy():
    """Ask AUTO-MAS whether a task is running. True/False; None when it cannot be asked.

    A timeout means AUTO-MAS's listener is up while its event loop is blocked
    (e.g. MaaEnd's 10 s launch setup on 2026-11-23 10:24:53-10:25:03): treat as
    busy rather than falling through to tasklist before the game process exists.
    """
    _SNAP_STATE.timed_out = False
    snap = _automas_snapshot()
    if snap is None:
        if getattr(_SNAP_STATE, "timed_out", False):
            log.info("AUTO-MAS 运行快照超时，暂按有脚本在跑处理")
            return True
        return None
    return _judge_snapshot(snap)


def _okww_up() -> bool:
    """Is an OK-WW process up, however it was started (okww_overlay.okww_running is True)?

    AUTO-MAS answers busy only for its own dispatches, and the process fallback knew
    MAA, MaaEnd and Endfield only, so OK-WW started outside AUTO-MAS (okww-task.sh, the
    echo farm's scheduled task) was 「nothing running」: 10-27 a make-up nest run had to
    be held with debug mode or the morning shift's shutdown would have landed mid-run.
    OK-WW exits when its task ends (main.py -e), so its process is the sign; the game
    client can outlive it. An unreadable process list (None) adds nothing.

    A process whose log has been quiet for OKWW_QUIET_MIN is hung, not working: it must
    not keep the machine on all day. The longest quiet stretch of a working run is a
    wait_until of 120 s (10-27 09:23:04-09:25:04, the nest travel); combat logs every
    few seconds. A log that cannot be read leaves the process counted.

    A process with no log file at all is counted for OKWW_QUIET_MIN from when that was
    first seen (it may have just started), then no longer: an empty or missing log
    folder must not hold the shutdown all day.
    """
    from ark_relay.features.okww_overlay import okww_running  # noqa: PLC0415 - import cycle
    if okww_running() is not True:
        _OKWW_NOLOG["since"] = None
        return False
    logs = config.okww_root() / "data" / "apps" / "ok-ww" / "working" / "logs"
    try:
        stamps = [f.stat().st_mtime for f in logs.glob("*.log")]
    except OSError as exc:
        if not _OKWW_NOLOG["unread_said"]:
            _OKWW_NOLOG["unread_said"] = True
            log.debug("OK-WW 日志目录读不了：%s", exc)
            log.info("鸣潮脚本在跑，但它的日志目录读不了，先按在忙算", exc_info=True)
        return True
    _OKWW_NOLOG["unread_said"] = False
    now = time.time()
    if not stamps:
        since = _OKWW_NOLOG["since"] = _OKWW_NOLOG["since"] or now
        if now - since < OKWW_QUIET_MIN * 60:
            return True
        if not _OKWW_NOLOG["gone_said"]:
            _OKWW_NOLOG["gone_said"] = True
            log.debug("OK-WW 进程在，但 %d 分钟里日志目录 %s 一个日志都没有", OKWW_QUIET_MIN, logs)
            log.info("鸣潮脚本还在，但 %d 分钟里日志目录一个日志都没有，不再按在跑算", OKWW_QUIET_MIN)
        return False
    _OKWW_NOLOG.update(since=None, gone_said=False)
    return now - max(stamps) < OKWW_QUIET_MIN * 60


# _okww_up's memory of a log folder with no log in it (since when) and what it already said.
_OKWW_NOLOG: dict = {"since": None, "gone_said": False, "unread_said": False}


HANDLE_TRIES = 3
# A given-up record (queues.given_up) is dropped from that list after this many days.
GIVEN_UP_KEEP_DAYS = 30


# A skip of a queue (跳过模式, skip_today) that did not take effect, or whose restore
# failed: a failure, so it goes to the group every time it is said. texts.SKIP_MODE,
# which notify routes to the log only, is for the acknowledgements.
SKIP_FAILED = texts.SKIP_FAILED


def skip_failed(state_dir, msg: str) -> bool:
    """Whether a message of modes.process_skip is a failure: modes writes every failed
    engage or restore as a red receipt (ok false) with the same words, for the phone
    page; an acknowledgement is a green receipt or none.

    若 phone-receipts.json 损坏或读不出，modes._skip_receipt 会把失败回执暂存于内存 _UNWRITTEN；
    这里经由 modes.receipts_with_fallback 查询，确保磁盘损坏时仍能认出失败并推进群报警。
    """
    text = str(msg)[:200]
    return any(r.get("ok") is False and r.get("text") == text
               for r in modes.receipts_with_fallback(state_dir))


class _Forward:
    """动态转发到拆分模块函数（保持测试对目标模块属性的 monkeypatch 生效）。"""
    __slots__ = ("_mod", "_attr")

    def __init__(self, mod, fn):
        self._mod, self._attr = mod, fn.__name__

    def __get__(self, obj, objtype=None):
        fn = getattr(self._mod, self._attr)
        if obj is None:
            return fn
        return types.MethodType(fn, obj) if isinstance(fn, types.FunctionType) else partial(fn, obj)


class Engine:
    def __init__(self, cfg: Config, source: Source, state: State, notifier: Notifier):
        self.cfg, self.source, self.state, self.notifier = cfg, source, state, notifier
        # Hook for the last pull of pending orders before powering off, wired up by
        # service (see _maybe_shutdown). None when running tests standalone, and then
        # nothing is pulled.
        self._before_shutdown = None
        # Hook for sending the phone page a fresh state snapshot, wired up by
        # boot_stages._start_phone_channel. Called after a skip step says
        # something, so its receipt shows without waiting for the next refresh.
        self._push_state = None
        # Hook to COS heartbeat for instant running-script progress sync, wired up by phone._start_phone_channel.
        self._hb = None
        self._last_live_script = ""
        self._last_live_hb_at = 0.0
        # Hook that applies the phone orders queued while a script ran
        # (boot_stages._make_phone_cmd drain). None in standalone tests.
        self._phone_drain = None
        # runwatch: AUTO-MAS's app.log, read incrementally, and the first-timeout
        # alarms that could not be sent yet (the log line is read only once).
        self._applog = None
        self._unsent_timeouts: list = []
        self._unsent_skips: list = []
        # 「没干完」 alarms (unresolved.py) whose push failed: (day, kind, run_id, title,
        # body), tried again at the top of every _flush_pending; kept on disk with
        # _pending (_persist_pending).
        self._unsent_unresolved: list = []
        # Populated by the HTTP layer in server mode, where the log tail
        # arrives with the payload instead of being read off local disk.
        self.log_tails: dict[str, str] = {}
        # 暂存本轮运行中尚未决定最终告警的失败记录（等待脚本自身重试/补跑结果）；
        # 彻底废除旧版 _recovered 自愈压报警旁路：更新重启后成功仅记 info，真失败一律推企微群、绝不进日报。
        self._pending: dict[tuple[str, str], RunRecord] = {}
        self._pending_restored = self._fetch_owed = False
        self._restore_pending()
        self._missed_alerted: set[str] = set()
        self._missed_recheck_at: datetime | None = None
        # run_id -> how many ticks _handle raised on it (tick, HANDLE_TRIES).
        self._handle_fails: dict[str, int] = {}
        self._started_at = datetime.now(tz=SERVER_TZ)
        self._handled_any = False   # nothing ran this session -> nothing to shut down for
        self._shutdown_issued = False  # a countdown is already running; never twice
        self._last_wait_note = ""  # so the guard does not repeat itself every poll
        self._mode_notified: set[str] = set()  # skip-mode messages already pushed
        self._debug_last: bool | None = None  # log mode transitions, not every tick
        from ark_relay.features.annihilation import GardenGate, WeeklyGate  # noqa: PLC0415 - optional feature
        self._annihilation = WeeklyGate(state.dir, cfg.automas_dir)
        # The weekly garden and annihilation are the same shape of problem: something
        # that only needs doing once a week should not be visited every day. The only
        # difference is which switch gets turned off - annihilation's is MAA's, this
        # one's is OK-WW's "Check Weekly Garden" additional task.
        # Writes the OK-WW master copy directly, not through the MAS API (that path
        # needs quick-config on, and quick-config is off).
        self._garden = GardenGate(state.dir, cfg.automas_dir)
        from ark_relay.features.weeklyboss import WeeklyBossGate  # noqa: PLC0415 - avoid import cycle
        self._weeklyboss = WeeklyBossGate(state.dir, cfg.automas_dir)

    # ---------- operator modes ----------

    def _observe_modes(self) -> None:
        """Advance skip-mode and make debug-mode transitions visible.

        Runs at the top of every tick: the skip flag must engage before the
        queue it targets comes due, and a mode change should announce itself
        once in the log rather than being discovered from what did not happen.
        """
        # 仅拦住当前正在跑的那个队列（例如早班在跑时不改早班，但允许立刻跳过/恢复晚班）；
        # 调试模式到期只改中继 state.json，从不受任何脚本运行阻塞。
        skip_allowed = config.IS_WINDOWS or not self._scripts_running()
        fresh = False
        if skip_allowed:
            try:
                q_busy = (lambda q: self.target_busy(("queue", q))) if config.IS_WINDOWS else None
                for msg in modes.process_skip(self.state.dir, self.cfg.automas_dir, queue_busy=q_busy):
                    log.info("⏭️ %s", msg)
                    # A persistent failure (queue renamed while a restore marker is
                    # pending) returns the identical message on every tick: one push
                    # per message per process.
                    if msg not in self._mode_notified:
                        self._mode_notified.add(msg)
                        fresh = True
                        if not skip_failed(self.state.dir, msg):
                            self.notifier.send(texts.SKIP_MODE, msg)     # an acknowledgement: log route
                        elif errs := self.notifier.send(SKIP_FAILED, msg, alert=True):
                            # Not out: errwatch pushes this line (kept on disk until the
                            # group takes it), and a failure said again next tick is pushed again.
                            self._mode_notified.discard(msg)
                            log.warning("%s：%s（报警没推出去：%s）", SKIP_FAILED, msg, "；".join(errs))
            except StateCorruptError as exc:
                log.error("跳过模式读取状态库失败（%s），本轮暂不改动队列", exc)
            except Exception:
                log.exception("跳过模式处理出错")
            if fresh and self._push_state is not None:
                try:
                    self._push_state("跳过队列")
                except Exception:
                    log.exception("跳过队列后状态没能上报到手机")
        try:
            if expired_until := modes.expire_debug_if_due(self.state.dir):
                log.info("🔧 调试模式（至 %s）已到期，释放被吞的关机机会，本轮重新判关机", expired_until)
        except StateCorruptError as exc:
            log.error("检查调试模式到期失败（%s），保守按未到期处理", exc)
        if (active := modes.debug_active(self.state.dir)) != self._debug_last:
            if active:
                try:
                    until_s = modes.debug_until(self.state.dir) or "未知"
                except StateCorruptError as exc:
                    log.error("读取调试模式截止时刻失败（%s），保守按调试模式生效记录", exc)
                    until_s = "状态记录暂时读不出"
                log.info("🔧 调试模式生效（至 %s）：这一轮跑完不关机", until_s)
            elif self._debug_last is not None:
                log.info("🔧 调试模式已结束，恢复正常判定")
            self._debug_last = active

    # ---------- survive restarts ----------

    # Steps skipped while state.json has never been read since boot (D-1017 boot
    # read-lock): running them on an unread empty state would misread marks/holds.
    _UNREAD_SKIP_STEPS = frozenset({
        "推送积压告警", "周常门", "月卡提醒", "明日方舟活动提醒", "需求表", "漏跑检查", "补跑",
        "补活跃", "基质刷垫子", "临时查看", "队列后更新", "收工体检", "日报", "关机",
    })

    def _restore_pending(self) -> bool:
        """Reload alerts that were queued but never delivered.

        Returns False when state.json could not be read on boot (e.g. Windows lock):
        the in-memory buckets stay unread and _persist_pending refuses to overwrite
        state.json until a later tick reads it back."""
        if getattr(self, "_pending_restored", False):
            return True
        from ark_relay.core.collector import payload_to_record  # noqa: PLC0415 - avoid cycle
        try:
            data = self.state.load_pending(fresh=True)
        except (StateCorruptError, OSError) as exc:
            why = f"{type(exc).__name__}: {exc}"
            if getattr(self, "_restore_err_said", "") != why:
                # ERROR (the group hears it) once per reason; the next ticks try again quietly.
                self._restore_err_said = why
                log.debug("开机读不出状态库（%s）", why)
                log.error("开机读不出状态库：未送达的告警暂不恢复、不覆盖状态库；读回来之前这些步骤先不跑：%s",
                          "、".join(sorted(self._UNREAD_SKIP_STEPS)), exc_info=True)
            return False
        if getattr(self, "_restore_err_said", ""):
            log.info("状态库读回来了，暂停的步骤恢复")
            self._restore_err_said = ""
        dropped = []
        for item in data.get("pending", []):
            try:
                rec = payload_to_record(item)
            except (KeyError, ValueError, TypeError):
                # 开机恢复阶段：无法反序列化的待推告警必须直接告警，绝不静默丢弃
                got = item if isinstance(item, dict) else {}
                dropped.append(" ".join(str(got.get(k) or "") for k in ("script", "run_id")).strip() or "（认不出是哪条）")
                continue
            slot = handle._pending_key(self, rec, (rec.script, rec.user))
            self._pending[slot] = rec
            if tail := item.get("log_tail"):
                self.log_tails[rec.run_id] = str(tail)
        for item in data.get("unsent", []):
            if isinstance(item, list) and len(item) == 5 and all(isinstance(x, str) for x in item):
                self._unsent_unresolved.append(tuple(item))
            else:
                dropped.append(str(item)[:80])
        if dropped:
            log.warning("磁盘上有 %d 条未送达的告警恢复不出来，已丢弃：%s", len(dropped), "；".join(dropped))
        if self._pending or self._unsent_unresolved:
            log.info("从磁盘恢复了 %d 条未送达的告警", len(self._pending) + len(self._unsent_unresolved))
        self._pending_restored = True
        return True

    def _persist_pending(self) -> None:
        if not getattr(self, "_pending_restored", True) and not self._restore_pending():
            raise PermissionError("state.json 开机还没读回来，拒绝把未送达告警覆盖成空的")
        from ark_relay.core.collector import record_to_payload  # noqa: PLC0415 - avoid cycle
        pending = []
        for r in self._pending.values():
            p = record_to_payload(r)
            # 从磁盘恢复的记录本地可能无日志，需保留随记录保存的日志尾部
            if not p.get("log_tail") and self.log_tails.get(r.run_id):
                p["log_tail"] = self.log_tails[r.run_id]
            pending.append(p)
        self.state.save_pending({"pending": pending, "unsent": [list(x) for x in self._unsent_unresolved]})

    # ---------- first ever start ----------

    def bootstrap(self) -> int:
        """Adopt whatever history already exists as already-handled.

        A fresh install must not replay past runs as new alerts. Those records
        describe problems that were either already dealt with or are simply
        old news; pushing them looks like a flood of failures that just
        happened. Only runs produced after the relay starts are news.
        """
        if self.state.seen_path.exists():
            return 0
        adopted = 0
        for rec in self.source.fetch(set()):
            self.state.mark_seen(rec.run_id)
            adopted += 1
        # Touch the file even when there is nothing, so the next start is not
        # treated as a first start.
        self.state.seen_path.touch(exist_ok=True)
        if adopted:
            log.info("首次启动：已把 %d 条历史记录标记为已处理，不会重复告警", adopted)
        return adopted

    # ---------- one pass ----------

    def tick(self) -> int:
        """Process whatever is new. Returns how many records were handled."""
        # Every step is caught on its own, so one broken step cannot take the
        # rest of the tick (and the daily report and shutdown at its end) with it.
        # Phone orders that waited for the run to end go first: a queued skip is
        # then engaged by _observe_modes below, and a queued 「现在跑」 or setting
        # is in place before this tick's shutdown decision.
        if self._phone_drain is not None:
            try:
                self._phone_drain()
            except Exception:
                log.exception("排队的手机指令没执行完，下一轮再试")
        try:
            self._observe_modes()
        except Exception:
            log.exception("读模式开关出错，本轮按「没开任何模式」继续")
        if not getattr(self, "_pending_restored", True) and not self._restore_pending():
            self._fetch_owed, records, landed = True, [], False
        else:
            self._fetch_owed = False
            given_up: dict = {}
            try:
                raw_gu = self.state.store.get("queues", "given_up") or {}
            except Exception:
                log.warning("读不出放弃过的运行记录，本轮按没有处理", exc_info=True)
                raw_gu = {}
            cut = datetime.now(tz=SERVER_TZ) - timedelta(days=GIVEN_UP_KEEP_DAYS)
            for rid, v in raw_gu.items() if isinstance(raw_gu, dict) else ():
                try:
                    if isinstance(v, dict) and datetime.fromisoformat(str(v.get("at"))) >= cut:
                        given_up[str(rid)] = v
                except ValueError:
                    continue
            try:
                code = str(self.state.store.get("versions", "code") or "")
            except Exception:  # noqa: BLE001 - no version only means no retry after a deploy
                code = ""
            try:
                # A given-up record stays out until the code changes: a deploy (the fix
                # for the alarm below) gets one more round of HANDLE_TRIES at it.
                records = self.source.fetch(
                    self.state.seen | {k for k, v in given_up.items() if v.get("code") == code})
            except Exception:
                log.exception("读取运行记录失败，本轮按没有新记录处理")
                records = []
            landed = False
            for rec in records:
                save_gu = False
                try:
                    self._handle(rec)
                except Exception:
                    n = self._handle_fails[rec.run_id] = self._handle_fails.get(rec.run_id, 0) + 1
                    if n < HANDLE_TRIES:
                        # The first crash is an ERROR (the group hears it); the retries before
                        # the last one are INFO, and giving up is an ERROR again.
                        (log.error if n == 1 else log.info)(
                            "处理运行记录出错（第 %d 次，下一轮再试）: %s %s", n, rec.script, rec.run_id,
                            exc_info=True)
                        continue
                    log.exception("运行记录连续 %d 次处理失败，不再重试，这一趟先不记进账，"
                                  "等修好部署后再补记一次: %s %s", n, rec.script, rec.run_id)
                    self._handle_fails.pop(rec.run_id, None)
                    given_up[rec.run_id] = {"code": code, "at": datetime.now(tz=SERVER_TZ).isoformat()}
                    # Not booked, so not 「handled」: a run nobody judged must not count
                    # towards the shutdown (shutdown.note_handled).
                    save_gu = True
                else:
                    self._handle_fails.pop(rec.run_id, None)
                    self.state.mark_seen(rec.run_id)
                    if given_up.pop(rec.run_id, None) is not None:
                        log.info("之前放弃的运行记录这次记进账了: %s", rec.run_id)
                        save_gu = True
                    self._handled_any = landed = True
                if save_gu:
                    try:
                        (self.state.store.set("queues", "given_up", dict(given_up)) if given_up
                         else self.state.store.pop("queues", "given_up"))
                    except Exception:
                        log.warning("放弃过的运行记录没能存盘", exc_info=True)
        if landed:
            self._missed_recheck_at = None
            # On disk too: a restart on the same boot (a deploy) still knows it saw them land.
            shutdown.note_handled(self, datetime.now(tz=SERVER_TZ))
        # Every step is caught on its own; a broken one must not take the rest with
        # it. Shutdown and the daily report are last.
        # Hard-locked (features/hardlock.py): the steps that start a run or write into
        # AUTO-MAS / the games / COS are not taken; watching, alarms, reports and the
        # power-off still are.
        from ark_relay.features import hardlock  # noqa: PLC0415
        locked = hardlock.active(self.cfg.state_dir)
        if locked:
            try:
                from ark_relay.features import commands  # noqa: PLC0415
                hardlock.timers_off(commands._mas)
            except Exception:  # AUTO-MAS down or busy: the next tick tries again
                log.info("硬锁中：这一轮没能核对调度程序定时（下一轮再核）", exc_info=True)
        skip_unread = not getattr(self, "_pending_restored", True)
        for what, step in (
            ("刷声骸到点收工", self._echo_farm_deadline),
            ("在跑巡查", self._run_watch),
            ("推送积压告警", self._flush_pending),
            ("周常门", self._weekly_gates),
            ("月卡提醒", self._monthcard_notice),
            ("明日方舟活动提醒", "ak_activity"),
            ("需求表", self._need_table),
            # Before the missed-run check and the shutdown decision: both read what
            # the stage gate pulled (stagegate.excused / recent_pulled).
            ("关卡门", self._stage_gate),
            ("复核未完成账本", self._recheck_incomplete),
            ("漏跑检查", self._check_missed_runs),
            # Before both reports and the shutdown decision: a held MAA / MaaEnd
            # failure gets its one make-up run first (makeup.py), and the reports
            # wait for it instead of describing the day without it.
            # Before the make-up: it must not be dispatched under a retry limit someone
            # put back to 3 (run_limit.py).
            ("重试上限", self._run_limit_guard),
            ("补跑", self._maybe_makeup),
            # The evening top-up of a waveplate-short daily activity (activity.py), after
            # the queue and before the reports and the shutdown decision, which wait for it.
            ("补活跃", "activity"),
            # After the make-up (it may hold a temporary change in the master) and
            # before the reports (the switch is one line in the daily report).
            ("基质刷垫子", self._essence_filler),
            ("临时查看", self._maybe_interim_report),
            ("队列后更新", self._maybe_deferred_update),
            # Before the report (it quotes the line) and the shutdown step (which
            # spends the 「下次跑完不关机」 mark the check reads).
            ("收工体检", "shiftcheck"),
            ("日报", self._maybe_daily_report),
            ("留机锁到期", "alarm_hold"),
            ("关机", self._maybe_shutdown),
        ):
            if locked and what in LOCKED_STEPS:
                continue
            if skip_unread and what in self._UNREAD_SKIP_STEPS:
                # 即使状态库开机未读回/已损坏，也必须放行：
                # 1) 已发出关机的事件 1075 取消群报收尾；
                # 2) 08:25-08:40 断电前硬锁软关机窗（GO_CUT），防止 08:40 智能插座硬断电。
                if not (what == "关机" and (self._shutdown_issued or (locked and hardlock.before_power_cut(datetime.now(tz=SERVER_TZ))))):
                    continue
            try:
                if callable(step):
                    step()
                elif step == "ak_activity":
                    from ark_relay.features import ak_activity  # noqa: PLC0415
                    ak_activity.step(self)
                elif step == "activity":
                    from ark_relay.features import activity  # noqa: PLC0415
                    activity.maybe_run(self, None)
                elif step == "shiftcheck":
                    tape.maybe_run(self, datetime.now(tz=SERVER_TZ))
                elif step == "alarm_hold":
                    old, in_window = modes.expire_alarm_hold_if_due(self.cfg.state_dir, datetime.now(tz=SERVER_TZ))
                    if old:
                        reason, boot = str(old.get("reason") or ""), str(old.get("boot") or old.get("until") or "")
                        body = texts.alarm_hold_expired_body(reason, boot, in_window)
                        errs = self.notifier.send(texts.ALARM_HOLD_EXPIRED, body, alert=True)
                        from ark_relay.features import errwatch  # noqa: PLC0415
                        log.warning("⏰ 故障留机锁到期释放（预定开机 %s，窗内=%s，原原因：%s）", boot, in_window, reason,
                                    extra=errwatch.alarm(texts.ALARM_HOLD_EXPIRED, body) if errs
                                    else errwatch.group_pushed(texts.ALARM_HOLD_EXPIRED, errs, self.notifier))
            except Exception:
                log.exception("本轮「%s」这一段出错，跳过它继续", what)
        return len(records)

    def _echo_farm_deadline(self) -> None:
        """End a 「farm until HH:MM」 run when its moment arrives."""
        from ark_relay.features import echofarm  # noqa: PLC0415
        try:
            note, failed = echofarm.tick_result(self.cfg)
        except StateCorruptError as exc:
            log.error("刷声骸到点检查读取状态库失败（%s），本轮跳过", exc)
            return
        if not note:
            return
        log.info("刷声骸：%s", note)
        echofarm.push_wrapup(self.notifier, note, failed)

    def _run_limit_guard(self) -> None:
        """Endfield's failure retry limit in AUTO-MAS checked once per boot (queues.step, the
        user's 11-05 decision: 1). Done once it reads 1 or was written back; the next tick
        tries again only while AUTO-MAS could not answer or the script was running."""
        if getattr(self, "_run_limit_done", False):
            return
        from ark_relay.features import queues  # noqa: PLC0415
        self._run_limit_done = queues.step(self)

    def _recheck_incomplete(self) -> None:
        """启动后复核一次今日账本里带 incomplete 的已成功记录（如热更新修完误报后放行关机）。"""
        if getattr(self, "_incomplete_rechecked", False):
            return
        handle.recheck_incomplete_entries(self, datetime.now(tz=SERVER_TZ))
        self._incomplete_rechecked = True

    def _monthcard_notice(self) -> None:
        """From five days before a monthly card's last claim day, one Server酱 line a day."""
        from ark_relay.features import friend_events, hardlock, phone as monthcard  # noqa: PLC0415
        if hardlock.active(self.state.dir, "wechat"):
            return
        items, due = monthcard.due_items(self.state.dir), monthcard.due_notice(self.state.dir)
        if due and not self.notifier.send(*due):
            monthcard.mark_sent(self.state.dir)
            try:
                for it in items:
                    friend_events.emit_monthcard_expiring(
                        self.cfg, game=it["game"], days_left=it["days_left"], last_date=it["last"], text=it["line"])
            except Exception:
                log.warning("月卡到期好友提醒入队失败", exc_info=True)

    def _need_table(self) -> None:
        """Once a server day, on a thread of its own: the App's need table rebuilt and put on COS (needtable.py)."""
        from ark_relay.features import needtable  # noqa: PLC0415
        needtable.step(self.cfg)

    def _stage_gate(self, now: datetime | None = None, lead_min: int | None = None) -> None:
        """Before each MAA due: pull MAA from that queue run when its stage cannot be
        navigated to; put it back afterwards (stagegate.py). Local files only.
        lead_min: the boot pass looks further ahead (stagegate.BOOT_LEAD_MIN)."""
        maa_busy = lambda: self.target_busy(("script", "MAA"))  # noqa: E731
        if getattr(self.cfg, "automas_dir", None) and not maa_busy() and not script_config_open():
            try:
                from ark_relay.features import modes  # noqa: PLC0415
                modes.maybe_restore_maa_fight(self.cfg, now=now)
            except Exception:
                log.exception("恢复明日方舟临时关闭的理智作战开关时出错")
            try:
                from ark_relay.features import ak_activity  # noqa: PLC0415
                ak_activity.fallback_expired_stage(self.cfg, self.notifier, now=now)
            except Exception:
                log.exception("检查并自动切回过期明日方舟活动关卡时出错")
            try:
                from ark_relay.features import chip_guard  # noqa: PLC0415
                chip_guard.enforce(self.cfg, self.notifier, now=now)
            except Exception:
                log.exception("检查并切换明日方舟芯片第一优先级保底关卡时出错")
        from ark_relay.features import stagegate  # noqa: PLC0415
        stagegate.step(self.cfg, self.notifier, now, busy=maa_busy,
                       lead_min=lead_min or stagegate.LEAD_MIN)

    def _weekly_gates(self) -> None:
        try:
            self._garden.enforce()
            self._weeklyboss.enforce()
        except Exception:
            log.warning("周常乐园开关没能落盘，下轮再试", exc_info=True)

    # ---------- update the game clients only after the queue is done ----------

    def _deferred_update_busy(self) -> bool:
        t = getattr(self, "_gu_thread", None)
        return bool(t is not None and t.is_alive())

    def _maybe_deferred_update(self) -> None:
        """Registered + queues finished + nothing running -> update in a background
        thread, then re-run.

        Other games finish first; then the game updates on its own and re-runs on
        its own. _maybe_shutdown will not power off while the thread is alive; the
        re-run is a script dispatched by AUTO-MAS, so once it starts
        _scripts_running blocks shutdown as usual. At most once a day.
        """
        from ark_relay.features import gameupdate, hardlock, makeup as makeup_marker, modes  # noqa: PLC0415
        if self._deferred_update_busy():
            return
        pending_games = gameupdate.pending(self.state.dir)
        if not pending_games:
            return
        now = datetime.now(tz=SERVER_TZ)
        day = now.strftime("%Y-%m-%d")
        done_today = getattr(self, "_gu_done_games", {}).get(day, set())
        # 按游戏粒度记当天是否已尝试过队列后更新，不再因某一款游戏更新过就整天封杀另外两款
        todo_games = [g for g in pending_games if g not in done_today]
        if not todo_games:
            return
        # The make-up step runs just before this one in the same tick, and
        # _scripts_running's answer is cached for _SCRIPTS_TTL, so a make-up
        # dispatched a moment ago does not show as running yet. Started now,
        # the re-run (needs_rerun) would read the failure the make-up is for
        # (e.g. a never-started MAA, maa_unreachable) and dispatch the same
        # script a second time; the make-up's record decides instead.
        # 同时检查即将开跑的班次（避免 08:48 抢在 09:00 早班前起等开服线程把后续补跑堵住）
        # 以及 makeup.waiting（让其他游戏的非维护补跑优先跑完，不被长维护等待堵死，#284）。
        has_shift_activity = (
            bool(self.state.read_ledger(day))
            or bool(gameupdate.skips(self.state.dir))
            or bool(gameupdate.windows(self.state.dir))
        )
        soon = [
            q for q in plan.recent_due_queues(
                self.cfg.automas_dir,
                now + timedelta(minutes=shutdown.SHIFT_AHEAD_MIN),
                window_minutes=shutdown.SHIFT_AHEAD_MIN,
            )
            if q["due"] > now and shutdown._missing_kinds(self, q, [])
        ]
        why = (
            "调试模式开着" if modes.debug_active(self.cfg.state_dir, now=now)
            else "快到断电时刻" if hardlock.before_power_cut(now)
            else "有脚本在跑" if self._scripts_running()
            else f"排期 {min(q['due'] for q in soon):%H:%M} 那趟还没开始" if soon
            else f"补跑还没跑完：{'、'.join(waiting_mu)}" if (waiting_mu := makeup_marker.waiting(self, now))
            else "今天还没有任何运行记录" if not has_shift_activity
            else f"队列没跑完：{'；'.join(unfinished)}" if (unfinished := self._unfinished_queues(now, self._recent_entries(now)))
            else ""
        )
        if why:
            # One line only when the reason changes, not every 30 s.
            if why != getattr(self, "_gu_wait_note", ""):
                self._gu_wait_note = why
                log.info("游戏更新：有登记但先不动（%s）", why)
            return
        self._gu_wait_note = ""
        done_map = self.__dict__.setdefault("_gu_done_games", {})
        done_map.setdefault(day, set()).update(todo_games)

        def work() -> None:
            from ark_relay.features import commands, errwatch  # noqa: PLC0415
            try:
                def _dispatch(name: str):
                    with _GU_LOCK:      # read by the tick thread (shutdown._last_round_manual)
                        self._gu_rerun_at = datetime.now(tz=SERVER_TZ)
                    try:
                        return commands.run_script(name)
                    finally:
                        # The thread ends right after this; the shutdown decision of
                        # the next tick must ask AUTO-MAS, not reuse a 「nothing runs」
                        # read cached before the re-run was dispatched (清单-1108 A-14).
                        forget_scripts_cache()
                notes, problems, reran = gameupdate.run_deferred(self.cfg, now=now, dispatch=_dispatch)
                # A refused info push is already an ERROR in Notifier.send; a refused alarm
                # goes to errwatch, which keeps trying.
                for n in notes:
                    self.notifier.send(texts.GAME_UPDATE, n)
                if reran:
                    self.notifier.send(texts.RERUN_AFTER_UPDATE, "、".join(reran) + " 已单独开跑")
                if problems:
                    # A group alarm, each time.
                    title, body = texts.unconfirmed("游戏更新", len(problems)), "\n".join(f"· {x}" for x in problems)
                    errs = self.notifier.send(title, body, alert=True)
                    log.warning("游戏更新（队列后）有 %d 项没能确认", len(problems),
                                extra=errwatch.alarm(title, body) if errs else errwatch.group_pushed(title, errs, self.notifier))
            except Exception:
                log.exception("游戏更新（队列后）出错")

        self._gu_thread = threading.Thread(target=work, name="game-update", daemon=True)
        self._gu_thread.start()
        log.info("游戏更新：队列已跑完，后台开始更新 %s", "、".join(gameupdate.pending(self.state.dir)))

    # ---------- decide held-back failures ----------

    def scripts_running(self) -> bool:
        """Public view of the same check the shutdown path uses."""
        return self._scripts_running()

    def target_busy(self, scope: "tuple[str, str] | None" = None) -> bool:
        """按单游戏/单队列粒度判断目标此刻是否正在执行（替代整班一刀切拦配置）。

        - `("script", "MAA"|"OK-WW"|"MaaEnd")`: 仅在目标脚本正在运行、开着设置脚本、或其进程在跑时返 True；
          队列里尚未轮到的「等待」状态返 False，让手机改配立刻落盘并在本趟轮到时生效。
        - `("queue", "早班"|"晚班")`: 仅在该队列此刻未结束时返 True。
        - `("all", "")` / `None` / 未知目标: 保守退回 `scripts_running()`。
        """
        if not scope or scope[0] == "all" or not scope[1]:
            return self.scripts_running()
        if not config.IS_WINDOWS:
            return self.scripts_running()
        kind, name = scope[0], scope[1]
        if kind == "script":
            target = config.canon_script(name)
            if not target or target not in config.SCRIPT_PROC_EVIDENCE:
                return self.scripts_running()
            _SNAP_STATE.timed_out = False
            snap = _automas_snapshot()
            if snap is None:
                if getattr(_SNAP_STATE, "timed_out", False):
                    log.info("AUTO-MAS 运行快照超时，暂按 %s 还在跑处理", target)
                    return True
                return _script_proc_running(target)
            return _script_actively_running(snap, target) or _script_proc_running(target)
        if kind == "queue":
            _SNAP_STATE.timed_out = False
            snap = _automas_snapshot()
            if snap is None:
                if getattr(_SNAP_STATE, "timed_out", False):
                    log.info("AUTO-MAS 运行快照超时，暂按队列「%s」还在跑处理", name)
                    return True
                return self.scripts_running()
            return _queue_actively_running(snap, name)
        return self.scripts_running()

    def _script_running(self, name: str) -> bool:
        """Is this one script still running or waiting its turn in AUTO-MAS?

        Asks runtime-snapshot for that script alone. When AUTO-MAS timed out
        (alive and busy), waits at once without paying a second timeout; when
        AUTO-MAS cannot be reached at all, falls back to `_scripts_running`.
        """
        if not config.IS_WINDOWS:
            return False
        with _SCRIPTS_CACHE_LOCK:
            gen = _SCRIPTS_CACHE.get("gen", 0)
        _SNAP_STATE.timed_out = False
        snap = _automas_snapshot()
        if snap is None:
            if getattr(_SNAP_STATE, "timed_out", False):
                log.info("AUTO-MAS 运行快照超时，暂按 %s 还在跑处理", name)
                with _SCRIPTS_CACHE_LOCK:
                    if _SCRIPTS_CACHE.get("gen", 0) == gen:
                        _SCRIPTS_CACHE.update(at=time.monotonic(), val=True, gen=gen + 1)
                return True
            return self._scripts_running()
        return _script_unfinished(snap, name)

    @staticmethod
    def _scripts_running() -> bool:
        """True while AUTO-MAS says a task is in progress, or a game process is alive.

        Asks AUTO-MAS first (/api/dispatch/runtime-snapshot: the state of every script
        in the queue) and falls back to the process list only when it cannot be
        reached. Processes alone miss a script between rounds of its retries, and
        AUTO-MAS writes a record only once the whole script ends. A failure is
        reported only once nothing is still trying.
        """
        if not config.IS_WINDOWS:
            return False
        # One tick asks this many times (skip mode, held-back alerts, missed runs,
        # reports, shutdown); an answer less than _SCRIPTS_TTL seconds old is reused.
        with _SCRIPTS_CACHE_LOCK:
            now = time.monotonic()
            if now - _SCRIPTS_CACHE["at"] < _SCRIPTS_TTL:
                return _SCRIPTS_CACHE["val"]
            gen = _SCRIPTS_CACHE.get("gen", 0)
        if _automas_busy():
            val = True
        else:
            # 走 Win32 原生 fail-closed 进程查询（零 tasklist 子进程与 25 字符截断）：
            # - 进程表读不到（UNKNOWN）一律保守按在跑算（禁误关机、禁双开）；
            # - 认哪些进程只看 config.SCRIPT_EVIDENCE 一处（含替 MaaEnd 作证的 Endfield.exe，
            #   来龙去脉见 docs/CODE-HISTORY.md「engine.py:_scripts_running」）。
            state, _matched = winproc.any_running(config.SCRIPT_EVIDENCE)
            val = True if state is winproc.ProcState.UNKNOWN else ((state is winproc.ProcState.ALIVE) or _okww_up())
        with _SCRIPTS_CACHE_LOCK:
            if _SCRIPTS_CACHE.get("gen", 0) == gen:
                _SCRIPTS_CACHE.update(at=now, val=val, gen=gen + 1)
        return val

    # ---------- daily wrap-up ----------

    def _reread_moments(self, now: datetime) -> list[tuple[datetime, str]]:
        """Reads the last tick put off that no file event will bring back: state.json
        refusing reads (statestore.refused_since), a record waiting for its log or a
        history.db read that failed (collector.next_moment), the need table's same-day
        second try (needtable.next_moment). Each waited for the hour backstop before
        (dispatch relay-audit-round2-1108 N-02 / N-05)."""
        from ark_relay.core import collector, statestore  # noqa: PLC0415
        from ark_relay.features import needtable  # noqa: PLC0415
        out = []
        state_file = getattr(getattr(self.state, "store", None), "path", None)
        if state_file is not None and (
                statestore.refused_since(state_file) is not None
                or not getattr(self, "_pending_restored", True)
                or getattr(self, "_fetch_owed", False)):
            out.append((now + timedelta(seconds=statestore.UNREAD_RETRY_S), "重读 state.json"))
        for moment in (collector.next_moment(now), needtable.next_moment(self.cfg.state_dir, now)):
            if moment is not None:
                out.append(moment)
        recheck = getattr(self, "_missed_recheck_at", None)
        if recheck is not None:
            if recheck > now:
                out.append((recheck, "复查刚写好的运行记录"))
            else:
                self._missed_recheck_at = None
        return out

    def _missed_moments(self, now: datetime) -> list[tuple[datetime, str]]:
        """Missed-run check moments for scheduled queues (today & tomorrow)."""
        out: list[tuple[datetime, str]] = []
        for q in plan.schedule(self.cfg.automas_dir):
            for hhmm in q.get("times", []):
                try:
                    hh, mm = (int(x) for x in hhmm.split(":"))
                except ValueError:
                    continue
                due0 = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
                for due in (due0, due0 + timedelta(days=1)):
                    if not plan.runs_at(q, hhmm, due):
                        continue        # that time runs nothing that day: nothing to miss
                    key = f"{due:%Y-%m-%d}/{q['name']}/{hhmm}"
                    if (getattr(self.cfg, "skland_token", "") or getattr(self.cfg, "kurobbs_token", "")) and due - tape.LEAD > now:
                        out.append((due - tape.LEAD, "开班前读取游戏进度"))
                    moment = due + timedelta(minutes=MISSED_GRACE_MIN)
                    if moment > now and key not in self._missed_alerted:
                        out.append((moment, f"核对队列「{q['name']}」{hhmm} 是否漏跑"))
        return out

    def next_deadline(self, now: datetime | None = None) -> tuple[datetime, str] | None:
        """The next moment any purely time-based decision can change.

        Event-driven work wakes the loop by itself (a record landing on disk, the
        backend dying, the service being stopped). The clock work left has exact
        next moments, and the loop sleeps until the earliest:

          - a queue that produced nothing becomes reportable at due+grace
          - the daily report becomes due at the cutoff
          - a wake-up checkpoint is asked once, shortly past its time
          - the echo farm's deadline, and a look at whether its task is alive
          - runwatch's moments, the shutdown uptime floor, make-up retries
        """
        now = (now or datetime.now(tz=SERVER_TZ)).astimezone(SERVER_TZ)
        if self._shutdown_issued:
            from ark_relay.features.shutdown import ISSUED_STUCK_MIN  # noqa: PLC0415
            at = getattr(self, "_shutdown_issued_at", None)
            if at is not None and (check := at + timedelta(minutes=ISSUED_STUCK_MIN)) > now:
                return (check, "核对关机有没有关下去")
            return None
        from ark_relay.features import activity, echofarm, essence, hardlock, makeup  # noqa: PLC0415
        cands: list[tuple[datetime, str]] = []
        # Hard-locked (features/hardlock.py): wake every minute to put AUTO-MAS's timers back to
        # off and to judge the power-off again (debug mode's end and the 08:25 pre-cut window
        # have no deadline of their own).
        if hardlock.active(self.cfg.state_dir):
            cands.append((now + timedelta(seconds=hardlock.TIMERS_EVERY_S), "硬锁：核一次调度程序定时，再判一次关机"))
        try:
            cands.extend(self._reread_moments(now))
        except Exception:
            log.exception("算重读的时刻出错，跳过")
        # An echo farm: its deadline, and a look every RESTART_QUIET_MINUTES while
        # it runs to notice the task has died.
        try:
            farm_rec = echofarm.current(self.cfg.state_dir)
        except StateCorruptError as exc:
            log.error("计算刷声骸收工时刻读取状态库失败（%s），跳过该项", exc)
            farm_rec = None
        if farm_rec:
            if until := echofarm.deadline_of(farm_rec):
                cands.append((until, "刷声骸到点收工"))
            cands.append((now + timedelta(minutes=echofarm.RESTART_QUIET_MINUTES), "看一眼刷声骸还活着没"))
        cands.extend(self._missed_moments(now))
        try:
            entries = self._recent_entries(now)
            for q in plan.recent_due_queues(self.cfg.automas_dir, now, window_minutes=self.cfg.partial_window):
                moment = missed._partial_deadline(q["due"], self.cfg.partial_grace, missed._matched_runs(entries, q, q["due"]))
                day, hhmm = q["due"].strftime("%Y-%m-%d"), q["due"].strftime("%H:%M")
                if moment > now and any(not missed._settled(self, day, f"{day}/{q['name']}/{hhmm}/{k}")
                                        for k in shutdown._missing_kinds(self, q, entries)):
                    cands.append((moment, f"核对队列「{q['name']}」{hhmm} 有没有缺项"))
        except Exception:
            log.exception("算缺项核对的时刻出错，跳过")
        # A running queue is only visible through AUTO-MAS's own log and snapshot,
        # neither of which wakes the loop (runwatch.next_moments).
        # A shift still lacking a record passes the shift cap (runwatch.check_overrun):
        # with no script running and AUTO-MAS silent, nothing else wakes the loop then.
        # A make-up dispatch that did not take is tried again after a gap, and one
        # that never produced a record is closed out after a while; both are
        # moments nothing else wakes the loop for.
        for label, probe in (
            ("算在跑巡查的时刻出错，跳过", lambda: runwatch.next_moments(self, now, self._scripts_running())),
            ("算班次超时的时刻出错，跳过", lambda: runwatch.overdue_moments(self, now)),
            ("算补跑的时刻出错，跳过", lambda: [m for f in (makeup, activity, essence) if (m := f.next_moment(self.cfg.state_dir, now))]),
        ):
            try:
                cands.extend(probe())
            except Exception:
                log.exception(label)
        # The shutdown floor (shutdown.py: 「开机不够久」 until _started_at +
        # shutdown_min_uptime): re-judge shutdown when it passes.
        if self.cfg.shutdown_after_run and (floor := self._started_at + timedelta(seconds=self.cfg.shutdown_min_uptime)) > now:
            cands.append((floor, "开机满下限，重新判一次关机"))
        try:
            report_done = self.state.report_sent(now.strftime("%Y-%m-%d"))
        except StateCorruptError as exc:
            # Unknown whether it went: keep its wake-up (the report step itself decides).
            log.debug("计算日报截止时刻读取状态库失败：%s", exc)
            log.error("计算日报截止时刻读取状态库失败，按日报还没发保留唤醒", exc_info=True)
            report_done = False
        if not report_done and (cutoff := self._report_cutoff(now)) > now:
            cands.append((cutoff, "日报截止"))
        cands.extend(self._debug_deadline(now))
        cands.extend(self._alarm_hold_deadline(now))
        return min(cands) if cands else None

    def _mode_deadline(self, what: str, label: str, now: datetime, *, is_hold: bool = False) -> list[tuple[datetime, str]]:
        """Say (WARNING, once per reason) that `what`'s record cannot be read, so its wake-up
        is not scheduled; said again as INFO once it reads."""
        said = self.__dict__.setdefault("_deadline_said", {})
        try:
            if is_hold:
                hold = modes.alarm_hold_raw(self.cfg.state_dir)
                dt = modes._parse_bj(hold["until"]) if isinstance(hold, dict) and hold.get("until") else None
            else:
                dt = modes.debug_end(self.cfg.state_dir)
        except (OSError, ValueError, TypeError, StateCorruptError) as exc:
            why = f"{type(exc).__name__}: {exc}"
            if said.get(what) != why:
                said[what] = why
                log.debug("%s的记录读不出：%s", what, why)
                log.warning("%s的记录读不出，它的到期唤醒排不上：状态库或时间格式坏了", what, exc_info=True)
            return []
        if said.pop(what, None) is not None:
            log.info("%s的记录又读得出了，到期唤醒恢复", what)
        return [(dt, label)] if dt is not None and dt > now else []

    def _debug_deadline(self, now: datetime) -> list[tuple[datetime, str]]:
        return self._mode_deadline("调试模式", "调试模式到期，重新判一次关机", now)

    def _alarm_hold_deadline(self, now: datetime) -> list[tuple[datetime, str]]:
        return self._mode_deadline("故障留机锁", "故障留机锁到期释放", now, is_hold=True)

    # ---------- bookkeeping and alerts (handle.py) ----------
    _handle = _Forward(handle, handle._handle)
    _verify_outcome = _Forward(handle, handle._verify_outcome)
    _archive_maaend_evidence = _Forward(handle, handle._archive_maaend_evidence)
    _warn_if_evidence_stale = _Forward(handle, handle._warn_if_evidence_stale)
    _maintenance_today = _Forward(handle, handle._maintenance_today)
    _alert_key = _Forward(handle, handle._alert_key)
    _already_alerted = _Forward(handle, handle._already_alerted)
    _mark_alerted = _Forward(handle, handle._mark_alerted)

    def _flush_pending(self) -> None:
        unsent = len(self._unsent_unresolved)
        try:
            return handle._flush_pending(self)
        finally:
            # A retried 「没干完」 alarm that went out leaves the copy on disk too.
            if len(self._unsent_unresolved) != unsent:
                self._persist_pending()
            try:
                from ark_relay.features import friend_events  # noqa: PLC0415
                friend_events.flush_pending(self.cfg, async_flush=True)
            except Exception:
                log.warning("排空好友微信待发队列失败", exc_info=True)

    def _essence_filler(self, now: datetime | None = None) -> None:
        """A target-met essence run switches 基质刷取 to filler mode (features/essence)."""
        from ark_relay.features import essence  # noqa: PLC0415
        essence.step(self, now)

    def _maybe_makeup(self, now: datetime | None = None) -> bool:
        from ark_relay.features import makeup  # noqa: PLC0415
        return makeup.maybe_run(self, now)

    def _run_watch(self, now: datetime | None = None) -> None:
        """Every timeout of each script, a script AUTO-MAS refused at its config check, and a
        shift stuck, past a hard cap or without a result (runwatch)."""
        now = (now or datetime.now(tz=SERVER_TZ)).astimezone(SERVER_TZ)
        if self._applog is None:
            self._applog = runwatch.AppLog(runwatch.applog_path(self.cfg.automas_dir))
        self._unsent_timeouts = runwatch.check_timeouts(self, self._unsent_timeouts + self._applog.poll(), now)
        self._unsent_skips = runwatch.check_config_skips(self, self._unsent_skips + self._applog.take_skips(), now)
        snap = _automas_snapshot() if config.IS_WINDOWS else None
        trigger.remember(self.cfg.state_dir, snap, now)     # 谁开的这一趟：只有运行快照里有（trigger.py）
        # 问不到 AUTO-MAS（snap 为 None）也要查：一班过了整班硬上限还没结果照样报
        runwatch.check_overrun(self, now, snap)
        self._sync_live_hb(snap)

    def _sync_live_hb(self, snap=None) -> None:
        """脚本启停切换或持续运行时把最新进度同步写进 COS 心跳（零 ntfy 额度，App 冷启动即见实时进度）。"""
        hb = getattr(self, "_hb", None)
        if hb is None or not hasattr(hb, "cos_beat"):
            return
        from ark_relay.features import snapshot  # noqa: PLC0415
        live = snapshot.live_run_progress(self.cfg, self.cfg.state_dir, automas_snap=snap)
        sc = str((live or {}).get("script") or "")
        now_m = time.monotonic()
        changed = sc != getattr(self, "_last_live_script", "")
        if changed or (sc and now_m - getattr(self, "_last_live_hb_at", 0.0) >= 15.0):
            self._last_live_script = sc
            self._last_live_hb_at = now_m
            hb.cos_beat()

    # ---------- missed runs and missing items (missed.py) ----------
    def _check_missed_runs(self, now: datetime | None = None,
                           grace_min: int = MISSED_GRACE_MIN) -> None:
        return missed._check_missed_runs(self, now, grace_min)

    _check_partial_queues = _Forward(missed, missed._check_partial_queues)

    # ---------- daily report and interim view (report.py) ----------
    _report_cutoff = _Forward(report, report._report_cutoff)
    _compose_daily = _Forward(report, report._compose_daily)
    _announce_banners = _Forward(report, report._announce_banners)

    def _maybe_interim_report(self, now: datetime | None = None) -> None:
        return report._maybe_interim_report(self, now)

    def _maybe_daily_report(self, now: datetime | None = None) -> None:
        return report._maybe_daily_report(self, now)

    def send_daily_now(self, mark: bool = True, label: str = "临时查看") -> bool:
        return report.send_daily_now(self, mark, label)

    # ---------- shutdown decision (shutdown.py) ----------
    def _boot_time(self, now: datetime | None = None) -> datetime | None:
        return shutdown._boot_time(self, now)

    _recent_entries = _Forward(shutdown, shutdown._recent_entries)
    _unfinished_queues = _Forward(shutdown, shutdown._unfinished_queues)
    _round_is_manual = _Forward(shutdown, shutdown._round_is_manual)
    _last_round_manual = _Forward(shutdown, shutdown._last_round_manual)
    _shutdown_key = _Forward(shutdown, shutdown._shutdown_key)

    def _maybe_shutdown(self, now: datetime | None = None) -> bool:
        return shutdown.execute_tick(self, now)

    def _power_off(self) -> bool:
        """Issue the actual shutdown command. It lives here so tests can swap out subprocess.

        True only when Windows accepted the command (exit code 0). A refusal (1190
        "a shutdown is already scheduled", no privilege) returns False, which sends
        the caller (shutdown.execute_tick / ShutdownExecutionFSM) back to deciding on the next tick; the
        ERROR line is the alarm (errwatch). The 「60 秒后关机」 line is written only
        after the command was accepted.
        """
        # /d p:4:1 records the power-off as planned ("Application: Maintenance
        # (Planned)"); without /d, "If p or u aren't specified, the restart or
        # shutdown is unplanned."
        # https://learn.microsoft.com/windows-server/administration/windows-commands/shutdown
        try:
            r = subprocess.run(["shutdown", "/s", "/t", "60", "/d", "p:4:1", "/c", "ark-relay: run complete"],
                               capture_output=True, timeout=20, check=False)
        except (OSError, subprocess.SubprocessError):
            log.exception("关机命令执行失败")
            return False
        if r.returncode != 0:
            # shutdown.exe prints in the console codepage (GBK on the machine).
            said = b" ".join(x for x in (r.stderr or b"", r.stdout or b"") if x.strip())
            log.error("关机命令被 Windows 拒绝（退出码 %s）：%s，这次没关机，下一轮再判",
                      r.returncode, said.decode("gbk", errors="replace").strip() or "没有输出")
            return False
        log.info("本轮已处理完毕，60 秒后关机")
        return True

    def _abort_power_off(self) -> int:
        """Run `shutdown /a` and return its exit code (-1 when it could not run).

        0 = the countdown _power_off started was cancelled; 1116
        (ERROR_NO_SHUTDOWN_IN_PROGRESS) = there was no countdown to cancel.
        """
        try:
            r = subprocess.run(["shutdown", "/a"], capture_output=True, timeout=20, check=False)
        except (OSError, subprocess.SubprocessError):
            log.exception("取消关机命令执行失败")
            return -1
        return r.returncode
