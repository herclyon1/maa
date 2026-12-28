#!/usr/bin/env python3
"""The boot sequence: one function per step, in the order `service.py` runs them.

Why this is a block of its own: the boot sequence is a list of steps that runs
top to bottom once and is then over, while the rest of `service.py` is
machinery that keeps running for as long as the machine is on - answering the
SCM, watching a directory, holding a handle on the AUTO-MAS backend. They are
read for different reasons and change for different reasons, and until now
reading either one meant scrolling through the other.
`ArkRelayService.main` stays behind as the order the steps run in, and that
order is the whole of what it says.

`_revive_automas` and `ensure_automas` live here too, although the
`_AutomasKeeper` in `ark_relay/features/automas_keeper.py` uses
`_revive_automas` as well: the boot steps call the pair five times between them,
and keeping them on the keeper's side would mean this module importing the keeper
while the keeper imports this one. The dependency runs one way only - `service.py`
and `automas_keeper.py` import this module, never the reverse - and the keeper
reaches in for the one name it needs.
"""
from __future__ import annotations

import logging
import os
import subprocess
import time
from datetime import datetime, timedelta
from pathlib import Path

from ark_relay.core import config, texts, winproc
from ark_relay.core.config import SERVER_TZ, both_clocks

# The module logger, so tests can capture it as <module>.log (scripts/mac/lib/loggernames.py).
log = logging.getLogger("ark.service")

# The directory this file and service.py share. Computed here rather than
# imported from service.py, so the import between the two stays one-way.
HERE = Path(__file__).resolve().parent

AUTOMAS_TASK = "AUTO-MAS_AutoStart"
_PROCESS_STARTED_AT = datetime.now(tz=SERVER_TZ)


def shell_running() -> bool:
    """判断 AUTO-MAS 的 Electron 外壳（AUTO-MAS.exe）是否在运行；进程表读不到（UNKNOWN）时保守返回 True，绝不误杀。"""
    state, _matched = winproc.any_running(("AUTO-MAS.exe",))
    return state is not winproc.ProcState.GONE


def _revive_automas() -> None:
    """通过 AUTO-MAS 计划任务在交互桌面（Session 1）重启 AUTO-MAS：

    三步缺一不可：
    1. 先用 winproc 连带子进程树（tree=True）清掉残留的 Electron 壳（AUTO-MAS.exe / auto-mas-runtime.exe）
       以及任何滞留占着 36163 端口的 AUTO-MAS 后台 python.exe；
    2. 再执行 schtasks /end 清除计划任务「运行中」状态（否则 /run 返回 0x41301 静默不启）；
    3. 实测确认旧壳和旧后端进程已退出后再执行 schtasks /run 重新拉起，未杀净则报 WARNING 绝不叠开第二份。
    """
    from ark_relay.features import automas_keeper as automas_procs  # noqa: PLC0415
    leftover_pids = [
        pid for pid, cmd in (automas_procs._python_processes() or [])
        if automas_procs.is_backend(cmd)
    ]
    kill_failed = False
    for name in ("AUTO-MAS.exe", "auto-mas-runtime.exe"):
        try:
            ok, detail = winproc.terminate_by_name((name,), tree=True, timeout=30.0)
            if not ok:
                kill_failed = True
                log.debug("重新打开 AUTO-MAS：结束旧进程 %s 未成功（%s）", name, detail)
                log.info("重新打开 AUTO-MAS：结束旧程序未成功")
        except Exception as exc:
            kill_failed = True
            log.debug("重新打开 AUTO-MAS：结束旧进程 %s 异常（%s: %s）", name, type(exc).__name__, exc)
            log.info("重新打开 AUTO-MAS：结束旧程序失败", exc_info=True)
    for pid in leftover_pids:
        try:
            ok, detail = winproc.terminate_pid(pid, expected_name="python.exe", tree=True, timeout=30.0)
            if not ok:
                kill_failed = True
                log.debug("重新打开 AUTO-MAS：结束残留后端 pid=%s 未成功（%s）", pid, detail)
                log.info("重新打开 AUTO-MAS：结束残留后端程序未成功")
        except Exception as exc:
            kill_failed = True
            log.debug("重新打开 AUTO-MAS：结束残留后端 pid=%s 异常（%s: %s）", pid, type(exc).__name__, exc)
            log.info("重新打开 AUTO-MAS：结束残留后端程序失败", exc_info=True)
    try:
        end_r = subprocess.run(["schtasks", "/end", "/tn", AUTOMAS_TASK], capture_output=True, timeout=30)
        if end_r.returncode:
            out = (end_r.stdout or b"").decode("gbk", "replace").strip()[:200]
            log.info("重新打开 AUTO-MAS：schtasks /end 返回 0x%X：%s", end_r.returncode & 0xFFFFFFFF, out)
    except (OSError, subprocess.SubprocessError) as exc:
        log.debug("重新打开 AUTO-MAS：schtasks /end 失败（%s: %s）", type(exc).__name__, exc)
        log.info("重新打开 AUTO-MAS：停止旧计划任务失败", exc_info=True)
    # 实测等待旧进程彻底退出（最多 10 秒），不再盲睡固定 4 秒或顶着活进程叠开第二份
    deadline = time.monotonic() + 10.0
    while True:
        if _stop_requested():
            log.info("服务正在停止，不再重启 AUTO-MAS")
            return
        shell_st, _ = winproc.any_running(("AUTO-MAS.exe", "auto-mas-runtime.exe"))
        alive_pids = [pid for pid in leftover_pids if winproc.pid_state(pid) is not winproc.ProcState.GONE]
        if shell_st is winproc.ProcState.GONE and not alive_pids:
            break
        if time.monotonic() >= deadline:
            log.debug("重新打开 AUTO-MAS：旧进程 10 秒后仍未退净（壳=%s，残留后端=%s），放弃重拉以防叠开",
                      shell_st.name, alive_pids)
            log.warning("重新打开 AUTO-MAS：旧程序 10 秒后仍未退净，放弃重开以防叠开")
            return
        time.sleep(0.5)
    if kill_failed:
        log.info("重新打开 AUTO-MAS：旧程序清理阶段曾报错，现已确认退出，继续启动计划任务")
    _clear_stale_backend_state()
    try:
        r = subprocess.run(["schtasks", "/run", "/tn", AUTOMAS_TASK],
                           capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        log.debug("重新打开 AUTO-MAS：计划任务没能启动（%s: %s）", type(exc).__name__, exc)
        log.warning("重新打开 AUTO-MAS：计划任务没能启动", exc_info=True)
        return
    if r.returncode:
        code = r.returncode & 0xFFFFFFFF
        out = (r.stdout or b"").decode("gbk", "replace").strip()[:200]
        log.debug("重新打开 AUTO-MAS：schtasks /run 返回 0x%X：%s", code, out)
        log.warning("重新打开 AUTO-MAS：启动计划任务失败，返回码 0x%X", code)


def _configured_automas_dir() -> "Path | None":
    """无副作用读取环境变量中的 AUTO-MAS 安装目录（避免构造 Config 触发脚本目录探测日志）。"""
    raw = os.environ.get("ARK_AUTOMAS_DIR", "").strip()
    return Path(raw) if raw else None


def _clear_stale_backend_state(automas_dir=None) -> bool:
    """在确认 AUTO-MAS 全部进程退净后，清理残留死 PID 的 runtime-state/backend.json，
    防止下次内部更新在 operation backup-quiescent 报 BACKEND_EXIT_UNCONFIRMED。"""
    import json  # noqa: PLC0415
    root = Path(automas_dir) if automas_dir else _configured_automas_dir()
    if not root:
        return False
    bj = Path(root) / "runtime-state" / "backend.json"
    if not bj.is_file():
        return False
    pid = None
    try:
        raw = json.loads(bj.read_text(encoding="utf-8", errors="replace"))
        if isinstance(raw, dict) and raw.get("pid") is not None:
            pid = int(raw["pid"])
    except Exception:  # noqa: BLE001
        pid = None
    if pid is not None and winproc.pid_state(pid) is not winproc.ProcState.GONE:
        return False
    try:
        bj.unlink(missing_ok=True)
    except OSError as exc:
        log.debug("重新打开 AUTO-MAS：清理残留 backend.json 失败（%s: %s）", type(exc).__name__, exc)
        return False
    log.debug("重新打开 AUTO-MAS：已清理残留死进程状态文件 %s（pid=%s）", bj, pid)
    log.info("重新打开 AUTO-MAS：已清理上次异常退出遗留的后端状态文件")
    return True


# AUTO-MAS runtime active.json 进入以下终态时表示内部更新已失败停住（等待人工点重试或清理重开），不再视为进行中。
_AUTOMAS_OP_TERMINAL = frozenset({"needs_repair", "failed", "aborted", "rolled_back"})


def _read_automas_op(automas_dir) -> "dict | None":
    """读取 runtime-state/operations/active.json：文件不存在返回 None；正在写入读不到 JSON 时保守返回空字典。"""
    import json  # noqa: PLC0415
    if not automas_dir:
        return None
    op_file = Path(automas_dir) / "runtime-state" / "operations" / "active.json"
    try:
        if not op_file.is_file():
            return None
        raw = op_file.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    try:
        doc = json.loads(raw)
        return doc if isinstance(doc, dict) else {}
    except ValueError:
        return {}


def _automas_op_needs_repair(automas_dir) -> "tuple[bool, str]":
    """判断 AUTO-MAS 内部更新是否已停在待修复/失败态（如 BACKEND_EXIT_UNCONFIRMED），返回 (是否停住, 原因摘要)。"""
    doc = _read_automas_op(automas_dir)
    if not doc:
        return False, ""
    status = str(doc.get("status") or "").strip().lower()
    failed_stage = str(doc.get("failedStage") or "").strip()
    if status in _AUTOMAS_OP_TERMINAL or failed_stage:
        detail = str(doc.get("code") or failed_stage or status).strip()
        return True, detail
    return False, ""


def _automas_op_active(automas_dir) -> bool:
    """AUTO-MAS 是否正处于进行中的 runtime 内部更新（存在 active.json 且未停在 needs_repair/failed 终态）。"""
    doc = _read_automas_op(automas_dir)
    if doc is None:
        return False
    status = str(doc.get("status") or "").strip().lower()
    if status in _AUTOMAS_OP_TERMINAL or bool(doc.get("failedStage")):
        return False
    return True


SHELL_STARTUP_GRACE = 150
# 冷开机遇到 AUTO-MAS 内部热更新/环境换入（baseline-digest -> workspace stage -> backup-quiescent -> swap）
# 常需 160~240 秒；150 秒到期若确认仍在跑内部更新，额外宽限最多 240 秒（合计 390 秒），严禁在 operation swap 中途硬杀。
SHELL_OP_EXTRA_GRACE = 240
# 内部更新状态文件刚撤掉后留给后端启动监听的收尾宽限（秒），不超过剩余额外宽限。
SHELL_OP_POST_SETTLE = 60


def _stop_requested() -> bool:
    """The service has been told to stop (SvcStop, or Windows going down)."""
    from ark_relay.features import errwatch  # noqa: PLC0415
    return errwatch.going_down()


def _wait_for_api(deadline: float) -> "float | None":
    """Poll the API until `deadline` (monotonic). Returns seconds waited on success,
    None on timeout - or at once, still None, when the service is stopping."""
    from ark_relay.features import commands  # noqa: PLC0415
    t0 = time.monotonic()
    while time.monotonic() < deadline:
        if _stop_requested():
            return None
        time.sleep(3)
        if commands.mas_up():
            return time.monotonic() - t0
    return None


def ensure_automas(timeout: float = 120, grace: float = SHELL_STARTUP_GRACE, notifier=None,
                   extra_op_grace: float = SHELL_OP_EXTRA_GRACE) -> bool:
    """Start AUTO-MAS if its API is not answering, then wait for it to come up."""
    import logging  # noqa: PLC0415
    from ark_relay.features import commands  # noqa: PLC0415
    log = logging.getLogger("ark.service")
    if commands.mas_up():
        return True
    why = "它没在运行"
    if shell_running():
        log.info("AUTO-MAS 窗口已在、接口还没开，先等它自己起来（最多 %.0f 秒）", grace)
        t_start = time.monotonic()
        waited = _wait_for_api(t_start + grace)
        if waited is not None:
            log.info("AUTO-MAS 自己起来了（等了 %.0f 秒）", waited)
            return True
        if _stop_requested():
            log.info("服务正在停止，不再等 AUTO-MAS，也不动它")
            return False
        total_grace = grace
        automas_dir = _configured_automas_dir()
        if extra_op_grace > 0 and _automas_op_active(automas_dir):
            log.info("AUTO-MAS 窗口已在但正执行内部更新，不打断，再多等最多 %.0f 秒", extra_op_grace)
            extra_deadline = time.monotonic() + extra_op_grace
            post_deadline: "float | None" = None
            while time.monotonic() < extra_deadline:
                if _stop_requested():
                    log.info("服务正在停止，不再等 AUTO-MAS，也不动它")
                    return False
                time.sleep(3)
                if commands.mas_up():
                    log.info("AUTO-MAS 自己起来了（等了 %.0f 秒，含内部更新）", time.monotonic() - t_start)
                    return True
                needs_rep, rep_code = _automas_op_needs_repair(automas_dir)
                if needs_rep:
                    log.debug("AUTO-MAS 内部更新进入待修复态（%s），提前结束等待并重开", rep_code)
                    log.info("AUTO-MAS 内部更新中途报错停住，不再空等，准备清理后重开")
                    break
                if not shell_running():
                    log.info("AUTO-MAS 窗口在内部更新期间退出了，改为立即重开")
                    break
                if not _automas_op_active(automas_dir):
                    # 内部更新文件刚撤掉，给新后端留出收尾监听时间
                    if post_deadline is None:
                        post_deadline = min(extra_deadline, time.monotonic() + SHELL_OP_POST_SETTLE)
                    elif time.monotonic() >= post_deadline:
                        break
            if _stop_requested():
                log.info("服务正在停止，不再等 AUTO-MAS，也不动它")
                return False
            total_grace = max(grace, time.monotonic() - t_start)
        log.info("AUTO-MAS 等了 %.0f 秒接口还是不通，杀掉重拉", total_grace)
        why = f"窗口开着、等了 {total_grace:.0f} 秒还没应答"
    if _stop_requested():
        log.info("服务正在停止，不拉 AUTO-MAS")
        return False
    log.info("AUTO-MAS 接口不在，拉起它；起来了报到群里（没应答的原因还没查清），%.0f 秒还不通也报到群里", timeout)
    _revive_automas()
    waited = _wait_for_api(time.monotonic() + timeout)
    from ark_relay.features import errwatch  # noqa: PLC0415
    if waited is not None:
        log.warning("AUTO-MAS 已由中继重新打开（%s，打开后等了 %.0f 秒）", why, waited)
        return True
    if _stop_requested():
        # Not seen to come back before the stop: not recovered, so pushed -
        # unless the stop is the relay's own power-off.
        if errwatch.relay_shutdown_issued():
            log.info("服务正在停止，不再等 AUTO-MAS 起来")
        else:
            log.warning("AUTO-MAS 没在运行（%s），中继打开它之后服务就停了，没等到它起来", why)
        return False
    # Down for this process: the boot steps after this do not wait for it again (await_backend).
    _backend_gave_up[0] = timeout
    pushed: dict = {}
    if notifier is not None:
        errs = notifier.send(texts.AUTOMAS_DOWN, texts.automas_boot_down_body(), alert=True)
        pushed = errwatch.group_pushed(texts.AUTOMAS_DOWN, errs, notifier)
    log.error("AUTO-MAS 拉起后 %.0f 秒内接口仍不通", timeout, extra=pushed)
    return False


BACKEND_WAIT_SECONDS = 180
BACKEND_POLL_SECONDS = 3
# The seconds of a wait that ran out, once one did: AUTO-MAS is down for this process,
# and the later steps ask it once instead of each waiting the full time again (the
# boot's other steps are not held up more than one wait); they report that wait. Tests
# reset it.
_backend_gave_up: "list[float | None]" = [None]


def await_backend(log, step: str, cfg=None) -> "tuple[bool, float]":
    """Right before boot step `step` uses the AUTO-MAS API: (answering, seconds waited).

    Answering at once is (True, 0.0) and logs nothing. Otherwise polls commands.mas_up()
    every BACKEND_POLL_SECONDS up to BACKEND_WAIT_SECONDS (less when the next queue of
    `cfg` is nearer), stopping early when the service is told to stop. Not answering
    after that is (False, waited): the step then says what it says when AUTO-MAS does
    not answer, with how long it waited; this function raises no alarm of its own.
    After one wait ran out, a step that finds no answer gets (False, that wait) at once,
    until AUTO-MAS answers again."""
    from ark_relay.features import commands  # noqa: PLC0415
    if commands.mas_up():
        _backend_gave_up[0] = None
        return True, 0.0
    if _backend_gave_up[0] is not None:
        return False, _backend_gave_up[0]
    limit = float(BACKEND_WAIT_SECONDS)
    if cfg is not None:
        try:
            limit = min(limit, _seconds_to_next_queue(cfg.automas_dir, datetime.now(tz=SERVER_TZ)))
        except Exception as exc:
            log.debug("%s前读取排班时刻表失败（%s: %s），改用默认等待上限 %.0f 秒",
                      step, type(exc).__name__, exc, limit)
            log.info("%s前读取排班时刻表失败，改用默认等待上限 %.0f 秒", step, limit, exc_info=True)
    log.info("%s前调度程序没应答，先等它（最多 %.0f 秒）", step, limit)
    t0 = time.monotonic()
    while time.monotonic() - t0 < limit:
        if _stop_requested():
            log.info("服务正在停止，不再等调度程序")
            return False, time.monotonic() - t0
        time.sleep(BACKEND_POLL_SECONDS)
        if commands.mas_up():
            waited = time.monotonic() - t0
            log.info("%s前等了 %.0f 秒，调度程序有应答了", step, waited)
            return True, waited
    waited = time.monotonic() - t0
    _backend_gave_up[0] = waited
    log.info("%s前等了 %.0f 秒，调度程序还是没应答", step, waited)
    return False, waited


def _boot_stamp(now: datetime) -> str:
    """Identifier for this boot: the power-on moment to the minute. Restarting the service for a deploy does not change it."""
    try:
        import ctypes  # noqa: PLC0415
        ctypes.windll.kernel32.GetTickCount64.restype = ctypes.c_ulonglong  # 64-bit; do not truncate
        up_ms = ctypes.windll.kernel32.GetTickCount64()
        return (now - timedelta(milliseconds=int(up_ms))).strftime("%Y%m%d%H%M")
    except Exception as exc:
        log.debug("读取开机运行时间失败（%s: %s），改用进程启动时刻作为本次开机标记", type(exc).__name__, exc)
        log.info("读取开机运行时间失败，改用本次服务启动时刻作为开机标记", exc_info=True)
        return _PROCESS_STARTED_AT.strftime("%Y%m%d%H%M")


QUEUE_MARGIN_S = 90.0
# The floor and the no-queue-left figure are derived, not measured: any floor below
# the smallest budget + 60 (preupdate.OKWW_BUDGET_SECONDS 240 -> 300) means "no
# second try", and any figure above the largest (preupdate.MAS_BUDGET_SECONDS 600 ->
# 660) means "time for one"; today has no queue left, so the next is hours away.
QUEUE_FLOOR_S = 120.0
NO_QUEUE_LEFT_S = 3600.0


def _seconds_to_next_queue(automas_dir, now: datetime) -> float:
    """Seconds until today's next queue, less QUEUE_MARGIN_S; when today has none left,
    NO_QUEUE_LEFT_S. A time that runs nothing today (its weekdays, or every item
    sitting the day out: plan.runs_at) is not a queue (232948ba missed this reader)."""
    from ark_relay.core import plan  # noqa: PLC0415
    best = None
    for q in plan.schedule(automas_dir):
        for hhmm in q.get("times", []):
            try:
                hh, mm = (int(x) for x in hhmm.split(":"))
            except ValueError:
                continue
            due = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
            if not plan.runs_at(q, hhmm, due):
                continue
            if due > now and (best is None or due < best):
                best = due
    if best is None:
        return NO_QUEUE_LEFT_S
    return max(QUEUE_FLOOR_S, (best - now).total_seconds() - QUEUE_MARGIN_S)


def _relay_poweroff_live(engine, now=None) -> bool:
    """The relay itself issued the machine power-off, less than ISSUED_STUCK_MIN ago.

    errwatch.relay_shutdown_issued() asks this. Past that window a power-off that did
    not take is shutdown.decide's 「not-down」 and pushed, so nothing is excused any more."""
    if not getattr(engine, "_shutdown_issued", False):
        return False
    at = getattr(engine, "_shutdown_issued_at", None)
    if at is None:
        return True
    from datetime import datetime as _dt, timedelta as _td  # noqa: PLC0415
    from ark_relay.features import shutdown as _sd  # noqa: PLC0415
    from ark_relay.core.config import SERVER_TZ  # noqa: PLC0415
    return (now or _dt.now(tz=SERVER_TZ)) - at < _td(minutes=_sd.ISSUED_STUCK_MIN)


BAD_CONFIG_PUSH_WAIT_S = 15.0


def _say_log_file_problem(log) -> None:
    """relay.log that _setup_logging could not create, said now that errwatch
    listens: the relay then runs on stderr only, and the evidence slices, the
    daily self-check and the machine checks have nothing to read."""
    from ark_relay.__main__ import log_file_error  # noqa: PLC0415
    if (exc := log_file_error()) is not None:
        log.warning("relay.log 建不起来（%s: %s），中继这次的日志只到控制台，证据和日报体检都读不到",
                    type(exc).__name__, exc)


def _stage_bootstrap():
    """First boot step: environment variables, logging, config, engine. Returns None when the config is unusable."""
    import logging  # noqa: PLC0415

    # The scheduled-task launcher used to set these before starting Python,
    # and .env never carried them - so a service, which does not go through
    # that launcher, ran fine but wrote its log nowhere. A service with no
    # log is a service you cannot debug, which defeats the point of making
    # the relay unkillable. Set them here, but let .env win if it says
    # otherwise.
    os.environ.setdefault("PYTHONUTF8", "1")
    os.environ.setdefault("PYTHONIOENCODING", "utf-8")
    os.environ.setdefault("ARK_LOG_FILE", str(HERE / "relay.log"))

    from ark_relay.__main__ import _force_utf8_console, _load_dotenv, _setup_logging  # noqa: PLC0415
    _force_utf8_console()
    # Absolute path: a service starts with an unrelated working directory,
    # and a silently empty config would disable every push channel.
    _load_dotenv(HERE / ".env")
    _setup_logging(verbose=False)

    from ark_relay.core.config import Config  # noqa: PLC0415
    from ark_relay.core import State  # noqa: PLC0415
    from ark_relay.core.engine import Engine  # noqa: PLC0415
    from ark_relay.core.notify import Notifier  # noqa: PLC0415
    from ark_relay.core.collector import LocalSource  # noqa: PLC0415

    log = logging.getLogger("ark.service")
    cfg = Config()
    # The day's tape of what AUTO-MAS, the System log and the information sources
    # answer (selfcheck/tape.py), for the day replay; it never stops or changes the relay.
    from ark_relay.features import selfcheck as tape  # noqa: PLC0415
    tape.install(cfg.state_dir, cfg.automas_dir)
    notifier = Notifier(cfg)
    from ark_relay.features import errwatch, modes  # noqa: PLC0415
    from ark_relay.core.statestore import StateStore  # noqa: PLC0415
    try:
        modes._BOOT_HOLD_SNAP = modes.alarm_hold_raw(cfg.state_dir) if getattr(cfg, "state_dir", None) else None
    except Exception as exc:  # noqa: BLE001 - 读失败≠内容损坏：保留读失败标记，审计时重读且绝不清锁
        modes._BOOT_HOLD_SNAP = {"_read_error": f"{type(exc).__name__}: {exc}"}
    built: list = []          # the engine, once there is one: the power-off probe reads it
    errwatch.install(notifier, lambda: bool(built) and _relay_poweroff_live(built[0]),
                     version=lambda: StateStore(cfg.state_dir).get("versions", "code"))
    _say_log_file_problem(log)
    # Each relay-error push uploads today's relay.log first, so the push ends with
    # 「日志：<链接>，出事时刻 HH:MM」 (error_evidence.py, fix bill L) - the bad-config
    # push below too, whose details are in that log.
    from ark_relay.features import evidence as error_evidence  # noqa: PLC0415
    errwatch.set_evidence_uploader(lambda: error_evidence.upload_daily_logs(cfg))
    if problems := cfg.validate():
        # One record, so one group message. Its first line is what the push quotes,
        # in plain words (texts.plain); the problems themselves name settings and go
        # to relay.log on the lines below. Then wait for the push: the caller exits
        # straight after (a push still queued goes out at the next start).
        log.error("中继的设置有 %d 处不对，中继没有启动，哪一处写在中继日志里：\n%s",
                  len(problems), "\n".join(f"· {p}" for p in problems))
        errwatch.drain(BAD_CONFIG_PUSH_WAIT_S)
        return

    engine = Engine(cfg, LocalSource(cfg), State(cfg.state_dir), notifier)
    built.append(engine)
    engine.bootstrap()
    log.info("服务模式启动，监视 %s（变更即处理，兜底 %d 秒）",
             cfg.history_dir, cfg.poll_seconds)
    log.info("中继代码版本 v%s", StateStore(cfg.state_dir).get("versions", "code") or "?")
    return log, cfg, notifier, engine


def _xml_event_info(xml: str) -> tuple[str, "datetime | None"]:
    """Return (EventID, TimeCreated in SERVER_TZ or None) from one Windows event XML."""
    import xml.etree.ElementTree as ET  # noqa: PLC0415
    from datetime import datetime, timezone  # noqa: PLC0415
    from ark_relay.core.config import SERVER_TZ  # noqa: PLC0415
    ns = "{http://schemas.microsoft.com/win/2004/08/events/event}"
    try:
        ev = ET.fromstring(xml)
    except ET.ParseError:
        return "", None
    eid = (ev.findtext(f"{ns}System/{ns}EventID") or "").strip()
    stamp = ev.find(f"{ns}System/{ns}TimeCreated")
    when = None
    if stamp is not None and stamp.get("SystemTime"):
        raw = stamp.get("SystemTime").rstrip("Z").split(".")[0]
        try:
            when = datetime.fromisoformat(raw).replace(tzinfo=timezone.utc).astimezone(SERVER_TZ)
        except ValueError:
            when = None
    return eid, when


def audit_boot_alarm_hold(cfg, notifier, log) -> None:
    """Audit whether the previous boot shut down early while an alarm_hold was active."""
    import re  # noqa: PLC0415
    import xml.etree.ElementTree as ET  # noqa: PLC0415
    from datetime import datetime, timedelta  # noqa: PLC0415
    from ark_relay.core import texts  # noqa: PLC0415
    from ark_relay.core.config import SERVER_TZ  # noqa: PLC0415
    from ark_relay.features import errwatch, modes, procwatch, shutdown  # noqa: PLC0415

    snap = modes._BOOT_HOLD_SNAP
    modes._BOOT_HOLD_SNAP = None
    if snap is None or not getattr(cfg, "state_dir", None) or notifier is None:
        return
    if isinstance(snap, dict) and ("_read_error" in snap or "_corrupt" in snap):
        first_err = snap.get("_read_error") or snap.get("_corrupt")
        try:
            snap = modes.alarm_hold_raw(cfg.state_dir)
        except Exception as exc:
            log.debug("开机核查重读故障留机锁仍失败（初次=%s；重读=%s: %s）", first_err, type(exc).__name__, exc)
            log.warning("开机核查重读故障留机锁失败，保留原锁状态不清理并告警", exc_info=True)
            body = "开机核查读取故障留机锁失败，已保留原锁未清理；已交由这边核查。"
            if notifier.send(texts.ALARM_EARLY_SHUTDOWN, body, alert=True):
                log.warning("故障留机锁读失败告警没推出去", extra=errwatch.alarm(texts.ALARM_EARLY_SHUTDOWN, body))
            return
        if snap is None:
            return
    parsed = modes._valid_alarm_hold(snap)
    if parsed is None:
        try:
            cleared, clear_msg = modes.clear_alarm_hold(cfg.state_dir, corrupt_only=True)
        except Exception as exc:
            log.debug("清理损坏的故障留机锁失败（%s: %s）", type(exc).__name__, exc)
            log.warning("清理损坏的故障留机锁失败", exc_info=True)
            body = "故障留机锁的保存内容损坏，且清理失败，已保留原锁未删；已交由这边核查。"
        else:
            if not cleared:
                log.info("开机快照曾见损坏留机锁，核查时盘上已更新（%s），保留现锁", clear_msg)
                return
            log.debug("开机核查发现故障留机锁内容损坏（%r），已清理并告警", snap)
            log.warning("开机核查发现故障留机锁内容损坏，已清理并告警")
            body = texts.ALARM_HOLD_CORRUPT
        if notifier.send(texts.ALARM_EARLY_SHUTDOWN, body, alert=True):
            log.warning("故障留机锁损坏告警没推出去", extra=errwatch.alarm(texts.ALARM_EARLY_SHUTDOWN, body))
        return

    end_dt, _boot_dt, created_dt, _at_dt = parsed
    now = datetime.now(tz=SERVER_TZ)
    boot_tick = shutdown._boot_time(None, now)
    xmls = shutdown.shutdown_event_xml(7 * 86400, (1074, 1075, 6005))

    t_boot, asked = boot_tick, None
    if xmls is not None:
        boots = [(idx, when) for idx, x in enumerate(xmls) if (ei := _xml_event_info(x))[0] == "6005" and (when := ei[1]) is not None]
        if boots and (boot_tick is None or abs((boots[0][1] - boot_tick).total_seconds()) <= 600):
            idx0, t_boot = boots[0]
            asked = procwatch.shutdown_requested(xmls[idx0 + 1:(boots[1][0] if len(boots) > 1 else len(xmls))])
        elif t_boot is not None:
            asked = procwatch.shutdown_requested([x for x in xmls if (_xml_event_info(x)[1] or t_boot) < t_boot])
            if asked and asked.get("at") is not None and snap.get("boot_at"):
                try:
                    if asked["at"].astimezone(SERVER_TZ) < modes._parse_bj(snap["boot_at"]) - timedelta(seconds=60):
                        asked = None
                except ValueError:
                    pass

    if t_boot is None or not (created_dt < t_boot):
        return

    modes.clear_alarm_hold(cfg.state_dir, expected_created_at=str(snap["created_at"]), expected_at=str(snap["at"]), now=now)

    if xmls is None:
        detail = texts.ALARM_EARLY_NO_LOG
    elif asked is None:
        t_cut = None
        ns = "{http://schemas.microsoft.com/win/2004/08/events/event}"
        for xml in shutdown.shutdown_event_xml(7 * 86400, (6008,)) or ():
            eid, created = _xml_event_info(xml)
            if eid != "6008" or created is None or abs((created - t_boot).total_seconds()) > 600:
                continue
            try:
                data = [(d.text or "").replace("\u200e", "").replace("\u200f", "").strip()
                        for d in ET.fromstring(xml).iter(f"{ns}Data")]
                if len(data) >= 2 and (m_t := re.fullmatch(r"(\d{1,2}):(\d{1,2}):(\d{1,2})", data[0])) and (m_d := re.fullmatch(r"(\d{4})[/-](\d{1,2})[/-](\d{1,2})", data[1])):
                    t_cut = datetime(*map(int, (*m_d.groups(), *m_t.groups())), tzinfo=SERVER_TZ)
                    break
            except (ET.ParseError, ValueError):
                continue
        if t_cut is not None and t_cut >= end_dt:
            log.info("上次异常断电发生在留机锁到期后（断电 %s，到期 %s）",
                     t_cut.strftime("%Y-%m-%d %H:%M:%S"), snap["until"])
            return
        detail = texts.ALARM_EARLY_NO_1074
    elif asked.get("at") is None:
        detail = "系统日志里有上次关机记录，但读不出具体时刻，无法确认发起时刻。"
    else:
        asked_at = asked["at"].astimezone(SERVER_TZ)
        if not (asked_at < t_boot and asked_at < end_dt) or procwatch.farm_poweroff_planned(asked):
            return
        parts = [f"{lbl}：{v}" for lbl, k in (("关机时刻", "clock"), ("发起账号", "user"), ("发起程序", "process"), ("说明", "comment")) if (v := asked.get(k))]
        detail = "；".join(parts) if parts else "系统日志里有上次关机记录，但没写发起方。"

    body = texts.alarm_early_shutdown_body(str(snap.get("reason") or ""), str(snap.get("until") or ""), detail)
    if notifier.send(texts.ALARM_EARLY_SHUTDOWN, body, alert=True):
        log.warning("上次提前关机告警没推出去", extra=errwatch.alarm(texts.ALARM_EARLY_SHUTDOWN, body))


def _stage_flush_copies(notifier, log) -> None:
    """Alarm copies a shutdown cut off before they reached COS go up now (alertlog.py),
    and the ones the Mac did not take are POSTed to it again (macpush.py).
    """
    try:
        notifier.alert_log().flush_async()
    except Exception:   # the copy never stops the boot
        log.warning("报警抄送补传没能开始", exc_info=True)
    try:
        notifier.mac_push().flush_async()
    except Exception:   # nor does the push to the Mac
        log.warning("报警直送 Mac 补发没能开始", exc_info=True)


_PATCH_EXTRA_TROUBLE = ("损坏", "读不出来")


def _is_patch_fault(line: str, base_trouble: tuple[str, ...]) -> bool:
    return any(k in line for k in base_trouble) or any(k in line for k in _PATCH_EXTRA_TROUBLE)


def _stage_patch_okww(cfg, notifier, log) -> None:
    """Install the OK-WW overrides once per startup (idempotent)."""
    # Idempotent: it writes nothing at all when they are already in place.
    # Here, not only in the boot pre-update block: after a deploy the machine
    # should already be in its final state, with no "takes effect next boot"
    # loose end.
    # 来龙去脉见 docs/CODE-HISTORY.md「service.py:_stage_patch_okww」
    try:
        okww_at_boot = cfg.okww_dir or (
            Path(cfg.automas_dir).parent / "okww" if cfg.automas_dir else None)
        notes: list[str] = []
        faults: list[str] = []
        from ark_relay.features import okww_overlay as _overlay  # noqa: PLC0415
        from ark_relay.features import preupdate as preupdate_okww  # noqa: PLC0415
        try:
            if line := preupdate_okww.restore_autostart_leftover(okww_at_boot, cfg.state_dir):
                log.info("启动：%s", line)
        except Exception:  # the overrides below must still be installed
            log.exception("启动：放回 OK-WW 自动开游戏开关时出错")
        # Each step on its own: one that cannot do its job raises OverlayTrouble,
        # which is a failure by construction (the ⚠️ title, the group), whatever its
        # words - and must not skip the steps after it or the push.
        for step, arg in ((_overlay.install, okww_at_boot),
                          (_overlay.write_master_pointer, cfg.automas_dir),
                          (_overlay.sync_only_nests, cfg.automas_dir)):
            try:
                if line := step(arg):
                    notes.append(line)
            except _overlay.OverlayTrouble as exc:
                notes.append(str(exc))
                faults.append(str(exc))
        for line in (_overlay.report_line(okww_at_boot), _overlay.drift_line(okww_at_boot, cfg.state_dir)):
            if line:
                notes.append(line)
                if _is_patch_fault(line, texts._PATCH_TROUBLE):
                    faults.append(line)
        for note in notes:
            log.info("启动：%s", note)
        if notes:
            title = texts.patches(len(notes), notes, faults)
            body = "\n".join(f"· {n}" for n in notes)
            if faults or title.startswith("⚠️"):
                notifier.send(title, body, alert=True)
            else:
                notifier.send(title, body, alert=False)
    except Exception:
        log.exception("启动时贴 OK-WW 补丁失败，服务照常继续")


def _stage_automas_jobfix(cfg, log) -> None:
    """Put AUTO-MAS's fallbacks (job object, LDPlayer ADB address) back in its venv when a file is
    missing or differs (features/host/automas_jobfix.py). Before the inbox step: a backend the relay starts from
    there on (ensure_automas) reads the .pth."""
    _automas_jobfix(cfg, log, "开机")


def _automas_jobfix(cfg, log, when: str) -> None:
    """automas_jobfix.heal, said in relay.log; a fallback it could not put in place is a
    WARNING (the group): without it AUTO-MAS's starts of MAA can fail again with
    「拒绝访问」 (2026-11-08 21:30), or MAA be handed a wrong ADB port (2026-11-09 09:01). Never raises."""
    automas_dir = getattr(cfg, "automas_dir", None)
    try:
        from ark_relay.features import automas_keeper as automas_jobfix  # noqa: PLC0415
        if put := automas_jobfix.heal(automas_dir):
            log.info("%s：AUTO-MAS 的兜底文件补回去了：%s（AUTO-MAS 后端下次启动时生效）", when, "、".join(put))
            if config.IS_WINDOWS and when == "开机":
                from ark_relay.core import engine as engine_mod  # noqa: PLC0415
                if _automas_op_active(automas_dir):
                    log.info("开机：调度程序正在执行内部更新，不打断，新补丁等它更新完重启时生效")
                elif shell_running() and not engine_mod.Engine._scripts_running():
                    log.info("开机：AUTO-MAS 已在运行且当前无任务在跑，重启一次让新补丁本轮立即生效")
                    _revive_automas()
                    _wait_for_api(time.monotonic() + 120)
        elif automas_dir and automas_jobfix.site_dir(automas_dir) is None:
            log.debug("%s：AUTO-MAS 自带的 Python 目录不在（%s），补丁文件没地方放", when,
                      Path(automas_dir).joinpath(*automas_jobfix.PYTHON_ROOT))
            log.warning("%s：AUTO-MAS 自带的运行环境目录不在，修复文件没地方放", when)
    except Exception as exc:  # noqa: BLE001 - the boot goes on; the WARNING says what is missing
        log.warning("%s：AUTO-MAS 的兜底文件没能放好（%s），AUTO-MAS 启动 MAA 时可能又报「拒绝访问」，"
                    "或交给 MAA 的模拟器端口不对、连不上", when, exc)


# 安装版由 app_main._packaged_selfupdate 接管自更新并经 pkg_layout.restart_soon 重启；
# 退役老 Windows 服务 ark-relay 已于 2026-10-11 清除，这里绝不再执行 net stop/start ark-relay。
def _stage_selfupdate(log) -> bool:
    """Pull new code; in packaged layout app_main swaps this hook. Returns True when updated."""
    try:
        from ark_relay.features import selfupdate  # noqa: PLC0415
        import pkg_layout  # noqa: PLC0415

        if changed := selfupdate.check(HERE):
            log.info("代码已更新，准备重启以立即生效: %s", "、".join(changed))
            app = pkg_layout.app_root(HERE)
            if app is not None:
                pkg_layout.restart_soon(app)
            else:
                log.info("非安装版目录自更新完成，需由宿主重启以加载新代码：%s", "、".join(changed))
            return True
    except Exception:
        log.exception("自更新出错，跳过")
    return False


def _stage_backfill_manual_stops(engine, log) -> None:
    """Book as manual stops the runs a recorded red-button press cut short but the ledger missed.

    Right after the self-update, so it runs in the new code, and before the main
    loop, whose ticks push held alarms and send the daily report. The engine has
    already loaded held alarms in its constructor; the backfill edits those in
    memory. Never fatal: a failure here only costs the ⏹ on those rows.
    """
    try:
        from ark_relay.features import handle  # noqa: PLC0415
        if n := handle.backfill_manual_stops(engine):
            log.info("⏹ 开机补记：%d 趟被停一切停掉的运行已记成手动停止", n)
    except Exception:
        log.exception("开机补记停一切出错（日报那几行会照原样显示）")


def _stage_evidence_sources(cfg, notifier, log) -> None:
    """开机清理超过 30 天的本地证据目录（已停用直连海外 cdn.jsdelivr.net 核对上游源码）。"""
    try:
        from ark_relay.features import evidence  # noqa: PLC0415
        n = evidence.prune(cfg.state_dir)
        if n:
            log.info("清掉 %d 个超过 30 天的本地证据目录", n)
    except Exception:  # a check must never stop the boot
        log.exception("清理过期本地证据目录失败")


def _stage_announce_update(notifier, log, state_dir: Path) -> None:
    """First thing once the new code is up: announce either the failed update or the applied one.

    `state_dir` is cfg.state_dir: until 11-08 this read HERE / "state", the code folder's
    link to it in the packaged install and no state folder at all where .env names
    another (audit 11-08 A-24)."""
    # We only reach here on a process that did NOT just apply an update -
    # which, after a self-restart, is the process running the new code. So
    # this is the first honest moment to say the update took effect, and
    # the operator asked to be told the moment it does.
    try:
        from ark_relay.features import selfupdate  # noqa: PLC0415 - see the block above

        # An update that was available and did not land must be as loud
        # as one that did. Otherwise the machine quietly runs old code
        # while everything upstream assumes the push took effect - the
        # same trap as an scp that returns 0 without transferring.
        if fail := selfupdate.take_failure(HERE):
            files = fail.get("files") or []
            more = max(0, int(fail.get("count") or 0) - len(files))
            body = "\n".join([
                f"原因：{fail.get('reason') or '未知'}",
                f"仓库 v{fail.get('remote') or '?'}，本机仍是 v{fail.get('local') or '?'}",
                "没更新的文件：" + "、".join(files) + (f" 等 {more} 个" if more else ""),
                "",
                "本机现在跑的是旧代码。下次开机会自动重试；",
                "要立刻生效请在控制端执行 scripts/mac/deploy-relay.sh。",
            ])
            if errors := notifier.send(texts.SELFUPDATE_FAILED, body, alert=True):
                log.error("更新失败通知没发出去: %s", "；".join(errors))
            else:
                log.info("已推送更新失败通知")

        if note := selfupdate.pending_announcement(HERE):
            files = note.get("files") or []
            title = (f"🔄 中继已更新（{len(files)} 个文件）" if files
                     else "🔄 中继已更新")
            applied = note.get("at") or ""
            try:
                when = both_clocks(datetime.fromisoformat(applied))
            except ValueError:
                when = applied
            lines = [f"{when} 生效" if when else "刚刚生效"]
            prev = note.get("previous")
            lines.append(f"版本 v{prev} → v{note.get('version') or '?'}"
                         if prev else f"版本 v{note.get('version') or '?'}")
            # Plain language first: take "which problem you hit did this fix"
            # from RELEASE-NOTES.md, and only fall back to listing file names
            # when there is no notes file.
            # 来龙去脉见 docs/CODE-HISTORY.md「service.py:_stage_announce_update」
            notes = ""
            try:
                nf = HERE / "RELEASE-NOTES.md"
                if nf.exists():
                    notes = nf.read_text(encoding="utf-8").strip()
            except OSError:
                notes = ""
            if notes:
                lines += ["", notes]
            else:
                # The file list only exists when the process that applied the
                # update was already running this code; the first update after
                # this shipped has no list, and saying so beats an empty line.
                lines.append("改动文件：" + "、".join(files) if files
                             else "（改动清单由上一版代码写入，本次没有）")
            lines += ["", "更新在开机后、队列开跑前落地，本轮直接使用新代码。"]
            body = "\n".join(lines)
            from ark_relay.core.statestore import StateStore  # noqa: PLC0415
            _st = StateStore(state_dir)
            _last = str(_st.get("versions", "announced_notes") or "")
            if notes and notes == _last:
                log.info("这次更新的说明和上一条一模一样，不再推一遍（v%s）",
                         note.get("version") or "?")
                selfupdate._remember_announced(HERE, int(note.get("version") or 0))
                return
            recorded = False
            if notes:
                try:
                    from ark_relay.features import report as _rp  # noqa: PLC0415
                    _rp.remember_change(state_dir, notes, str(note.get("version") or ""))
                    recorded = True
                except Exception:
                    log.exception("更新说明没记进当天的日报")
            # 🔄 is log-only (notify.route_of): this writes the 「不推送」 line and returns
            # no errors, so there is no failed-send branch to take any more.
            notifier.send(title, body)
            if recorded:
                log.info("更新说明已记入当天日报（v%s）", note.get("version") or "?")
            elif not notes:
                log.info("中继已更新到 v%s，这次没有更新说明，当天日报里不记", note.get("version") or "?")
            if notes:
                _st.set("versions", "announced_notes", notes)
    except Exception:
        log.exception("推送更新通知出错，跳过")


def _make_collect(inbox, engine, notifier, log, deferred_inbox):
    """Build the action that checks the todo mailbox once and pushes a message if anything new landed.

    A separate step because it is called at three moments - at boot, on every
    round of the loop, and before shutdown - and all three have to make the
    same decision. The most important part of that decision: nothing may land
    while a script is running, because config written then is clobbered by
    AUTO-MAS's in-memory copy. So it defers on the spot and records the
    outstanding check in deferred_inbox for the main loop to see.
    """

    def collect(reason: str) -> None:
        """Check for queued changes and push whatever landed.

        来龙去脉见 docs/CODE-HISTORY.md「service.py:collect」。
        """
        if engine.scripts_running():
            if not deferred_inbox[0]:
                log.info("待办检查（%s）推迟：脚本正在运行，"
                         "此时改配置会被 AUTO-MAS 冲掉", reason)
            deferred_inbox[0] = True
            return
        deferred_inbox[0] = False
        try:
            version, messages = inbox.poll()
        except Exception:
            log.exception("待办检查出错，跳过")
            return
        if messages:
            for m in messages:
                log.info("待办: %s", m)
            # A failed batch (inbox.receipt_failed: its title is texts.CONFIG_FAILED)
            # goes to the group like a failed phone order; one that went through is
            # log only by its title (notify._LOG_ONLY_PREFIXES).
            notifier.send(messages[0], "\n".join(messages[1:]).strip(),
                          alert=messages[0].startswith(texts.CONFIG_FAILED))
        else:
            log.debug("待办检查（%s）：无新配置（当前 v%s）", reason, version)

    return collect


def _stage_inbox_and_phone(svc, cfg, engine, notifier, log):
    """Todo mailbox plus phone channel. Returns (inbox, collect, deferred_inbox), which the main loop needs."""
    from ark_relay.features.phone import Inbox  # noqa: PLC0415
    from ark_relay.features import phone as phone_channel  # noqa: PLC0415 - it imports boot_stages

    inbox = Inbox(cfg.state_dir, cfg.inbox_url, automas_dir=cfg.automas_dir)

    # A config command that arrives while a queue is running waits here
    # until every script has stopped, then lands.
    deferred_inbox = [False]
    collect = _make_collect(inbox, engine, notifier, log, deferred_inbox)
    push_state = phone_channel._start_phone_channel(svc, cfg, engine, notifier, log)

    # One last todo fetch and state report before shutdown: someone may have
    # just pressed 「下次跑完不关机」 on their phone, and the state shown there has
    # to come to rest looking the way it did the moment the machine powered off.
    def before_shutdown() -> None:
        collect("关机前")
        push_state("关机前")

    engine._before_shutdown = before_shutdown
    collect("启动")
    return inbox, collect, deferred_inbox


def _once_more(cfg, log, name: str, budget_s: float, problems: list[str], step):
    """只合并最后一次尝试的未决项。停机或排班前不够再跑一轮时保留首轮结果。"""
    from ark_relay.features.preupdate import AttemptProblems  # noqa: PLC0415
    notes = AttemptProblems()
    out = step(notes)
    if not notes:
        return out
    if not _stop_requested():
        try:
            left = _seconds_to_next_queue(cfg.automas_dir, datetime.now(tz=SERVER_TZ))
        except Exception:
            log.info("预更新：%s 重试前读取排班时刻表失败，保守放弃重试", name, exc_info=True)
        else:
            if left >= budget_s + 60:
                first = "；".join(notes)
                log.info("预更新：%s 没给出结论（%s），再试一次", name, first)
                notes.clear()
                out = step(notes) or out
                if not notes and not _stop_requested():
                    log.info("预更新：%s 第一次没给出结论，再试一次给出了结论\n%s", name, first)
            else:
                log.info("预更新：%s 没给出结论，离下一个队列只有 %.0f 秒，不再试", name, left)
    problems.extend(notes)
    return out


def _preupdate_okww(cfg, notifier, log, problems) -> None:
    """The OK-WW slot of the pre-update: update first, then check the overrides still fit.

    A separate step because it differs from the other pre-updates - its update
    replaces the whole of src, so right after it the pinned copies in the overrides
    are compared with the new source (okww_overlay.drift_line).
    """
    from ark_relay.features import preupdate  # noqa: PLC0415

    # OK-WW last: it is the newest of the four and the only one whose
    # update comes from a CNB git mirror rather than MirrorChyan.
    okww = cfg.okww_dir or (Path(cfg.automas_dir).parent / "okww"
                            if cfg.automas_dir else None)
    # 来龙去脉见 docs/CODE-HISTORY.md「service.py:_stage_preupdate」
    if note := _once_more(cfg, log, "OK-WW", preupdate.OKWW_BUDGET_SECONDS, problems,
                          lambda problems: preupdate.run_okww(okww, problems=problems,
                                                              state_dir=cfg.state_dir)):
        log.info("预更新：%s", note)
        notifier.send(texts.PREUPDATE, note)
    if _stop_requested():
        # retry_pending writes OK-WW's files: nothing more in a stopping process.
        return
    patch_notes: list[str] = []
    patch_faults: list[str] = []
    # The pre-update closed OK-WW: put a skipped overlay in place now (a relay
    # restart mid-run left it pending; a WARNING when it still cannot be).
    from ark_relay.features import okww_overlay  # noqa: PLC0415
    okww_overlay.retry_pending("预更新后")
    if line := okww_overlay.drift_line(okww, cfg.state_dir):
        patch_notes.append(line)
        if _is_patch_fault(line, texts._PATCH_TROUBLE):
            patch_faults.append(line)
    for note in patch_notes:
        log.info("预更新：%s", note)
    if patch_notes:      # one combined push, not one per patch; the ⚠️ variant to the group
        title = texts.patches(len(patch_notes), patch_notes, patch_faults)
        body = "\n".join(f"· {n}" for n in patch_notes)
        if patch_faults or title.startswith("⚠️"):
            notifier.send(title, body, alert=True)
        else:
            notifier.send(title, body, alert=False)


def _stage_selfcheck(cfg, notifier, log) -> None:
    """Verify every assumption the relay stands on, once, and tell the group about any that fails (selfcheck.py)."""
    from ark_relay.features import selfcheck  # noqa: PLC0415
    # Before the process table is read too: a backend that is restarting has no process.
    up, waited = await_backend(log, "开机自检", cfg)
    if not up and _stop_requested():
        log.info("服务正在停止，开机自检这次不做")
        return
    selfcheck.report(cfg, notifier, log, mas_waited=waited)


def _contract_after_update(cfg, notifier, log, version: str) -> None:
    """A new AUTO-MAS just came up: are the settings the relay reads still where it looks?
    (selfcheck.report_contract; the boot self-check ran before this install.)"""
    from ark_relay.features import selfcheck  # noqa: PLC0415
    try:
        selfcheck.report_contract(cfg, notifier, version, log)
    finally:
        _endfield_launch(cfg, log, f"调度程序升级到 {version} 后")
        # A new AUTO-MAS can bring a rebuilt venv without the job-object fallback.
        _automas_jobfix(cfg, log, f"调度程序升级到 {version} 后")


def _stage_preupdate(cfg, notifier, log) -> None:
    """Do the program updates inside the boot window (once a day)."""
    # 来龙去脉见 docs/CODE-HISTORY.md「service.py:_stage_preupdate」
    if _stop_requested():
        # A stopping process must not start programs it will not live to close.
        log.info("服务正在停止，不做预更新")
        return
    try:
        from ark_relay.features import preupdate  # noqa: PLC0415

        _pre_now = datetime.now(tz=SERVER_TZ)
        okww_wanted = preupdate.wanted_today(cfg.automas_dir)
        if ((okww_wanted or any(preupdate.wanted_today(cfg.automas_dir, kind=k) for k in ("MAA", "MaaEnd")))
                and preupdate.should_run(cfg.state_dir, _pre_now)):
            # Every update that lands is pushed, per the standing order: when an
            # auto-update takes effect, say so at once.
            # Everything that could not be confirmed goes into this basket and
            # is then sent as an **alert**. A false "all fine" is worse than an
            # honest failure: nobody goes looking into something that was
            # reported as normal.
            # 来龙去脉见 docs/CODE-HISTORY.md「service.py:_stage_preupdate」
            problems: list[str] = []
            up, waited = await_backend(log, "预更新", cfg)
            # One record for both tries of the AUTO-MAS item: a first try whose install it
            # could not see land leaves it, a second try that finds it landed says so.
            carry: dict = {}
            if not up and _stop_requested():
                log.info("服务正在停止，不做预更新")
                return
            if not up:
                log.info("预更新：AUTO-MAS 没有应答，不再等它，它的更新这次不查")
                problems.append("AUTO-MAS 没有应答（开机时已经拉过它" + (
                    f"，又等了 {waited:.0f} 秒" if waited else "") + "），它的更新这次没查")
            elif note := _once_more(cfg, log, "AUTO-MAS", preupdate.MAS_BUDGET_SECONDS, problems,
                                    lambda problems: preupdate.run_automas(
                                        cfg.automas_dir, problems=problems, carry=carry,
                                        after_update=lambda version: _contract_after_update(
                                            cfg, notifier, log, version))):
                notifier.send(texts.PREUPDATE, note)
            if _stop_requested():
                log.info("服务正在停止，预更新停在 AUTO-MAS 之后，下次开机重做")
                return
            if okww_wanted:
                _preupdate_okww(cfg, notifier, log, problems)
            else:
                log.info("预更新：今天剩下的队列不跑 OK-WW，它的更新这次不查")
            if _stop_requested():
                log.info("服务正在停止，预更新没做完，下次开机重做")
                return
            preupdate.mark_run(cfg.state_dir, _pre_now,
                               clean=not problems)
            if problems:
                from ark_relay.features import errwatch  # noqa: PLC0415
                body = "\n".join(f"· {p}" for p in problems)
                title = texts.unconfirmed("预更新", len(problems))
                errs = notifier.send(title, body + texts.preupdate_unconfirmed_tail(), alert=True)
                log.warning("预更新有 %d 项没能确认：\n%s", len(problems), body,
                            extra=errwatch.group_pushed(title, errs, notifier))
    except Exception:
        log.exception("预更新出错，跳过（本轮照旧）")


def _stage_endfield_start(cfg, notifier, log) -> None:
    """Leave Endfield's start to AUTO-MAS's 「MaaEnd 启动」 (gameupdate/efstart_setup.py):
    Game.Path back on Endfield.exe, the window settings and LaunchMode MaaEnd when MaaEnd
    still declares its launcher pretask (else LaunchMode Launcher and a check that AUTO-MAS
    will find the official launcher), the relay's helper out of the MaaEnd master. Right after
    stagegate, where AUTO-MAS answers, and before the pre-update, which can hold the boot
    up to the queue time (and runs it again after installing a new AUTO-MAS:
    _contract_after_update). What could not be done is a WARNING (the group): without it
    every MaaEnd run of the day is skipped at AUTO-MAS's own pre-run check."""
    _endfield_launch(cfg, log, "开机")


def _endfield_launch(cfg, log, when: str) -> None:
    try:
        from ark_relay.features import efstart as efstart_setup  # noqa: PLC0415
        # install() reads and writes the MaaEnd script through the AUTO-MAS API (await_backend).
        up, waited = await_backend(log, f"{when}核对终末地开游戏方式", cfg)
        if not up and _stop_requested():
            log.info("%s：服务正在停止，终末地开游戏方式这次不核对", when)
            return
        ok, notes = efstart_setup.install(cfg)
        for n in notes:
            log.info("%s：终末地开游戏：%s", when, n)
        if not ok:
            log.warning("%s：终末地开游戏的设置没全对上%s：%s", when,
                        f"（先等调度程序应答等了 {waited:.0f} 秒）" if not up and waited else "",
                        "；".join(notes))
    except Exception:
        log.exception("%s核对终末地开游戏方式出错", when)


def _stage_reenable_maaend(cfg, notifier, log) -> None:
    """Check the sanity-booster step and prune master entries for tasks MaaEnd no
    longer has. (Switching back on tasks the relay once switched off went with
    the last such record, audit s18 F5.)"""
    try:
        from ark_relay.features import gameupdate as _gu3  # noqa: PLC0415
        if shape := _gu3.spmed_check(cfg):
            notifier.send(texts.SPMED_UNRECOGNISED, f"终末地 MaaEnd 里，{texts._SPMED_WHY.get(shape, texts._SPMED_WHY['unknown'])}，中继没法确认加强剂还能不能用上。应急理智加强剂一直开着，中继不会关它。已交给我们这边去认这种写法，并核对终末地下一次跑完有没有用掉加强剂；中继每次开机都会再查，认不出就再报。", alert=True)
        healed, h_note = _gu3.heal_essence_scaling_race(cfg.maaend_dir)
        if healed:
            log.info("开机：%s", h_note)
    except Exception:
        log.exception("检查应急理智加强剂那段出错")
    try:
        from ark_relay.core import mastercfg as _mc  # noqa: PLC0415
        removed, note = _mc.prune_maaend_orphans(cfg.automas_dir, cfg.maaend_dir)
        if removed:
            log.info("开机：%s", note)
        elif note:
            log.info("开机：MaaEnd 死条目清理没做（上面那条 WARNING 已报群）：%s", note)
    except Exception:
        log.exception("清理 MaaEnd 死条目出错")
    try:
        from ark_relay.core import mastercfg as _mc2  # noqa: PLC0415
        changed, note = _mc2.migrate_maaend_options(cfg.automas_dir, cfg.maaend_dir)
        if changed:
            log.info("开机：%s", note)
            notifier.send(texts.MAAEND_MIGRATED, note)
        elif note:
            log.warning("MaaEnd 设置格式迁移没做：%s", note)
    except Exception:
        log.exception("迁移 MaaEnd 设置格式出错")
    # 补跑与基质刷垫子临时改过的母本同样在开机时核查改回（若进程仍在跑则等记录出来再改回）。
    from ark_relay.features import essence as _es, makeup as _mk, masterhold as _mh  # noqa: PLC0415
    for owner, still_fn in ((_mh.MAKEUP, _mk.maaend_still_running), (_mh.ESSENCE, _es.filler_still_running)):
        label = _mh.LABEL[owner]
        try:
            if still_fn(cfg.state_dir):
                log.info("开机：终末地%s还在跑，母本等它的记录出来再改回", label)
            else:
                back, err = _mh.restore(cfg, owner, notifier)
                if back:
                    log.warning("开机：%s（上次关机前没改回，这次开机改回了）", back)
                elif err:
                    log.warning("开机：%s改过的母本没能改回（%s）", label, err)
        except Exception:
            log.exception("开机改回%s改过的母本出错", label)


def _stage_collect_watch(cfg, notifier, log) -> None:
    """Arm the live watch on MaaEnd's log: records failed gathering routes, puts back a narrowing left by old code."""
    try:
        from ark_relay.features import maaend_watchdog  # noqa: PLC0415
        maaend_watchdog.start(cfg, notifier)
    except Exception:
        log.exception("挂 MaaEnd 日志监听出错，采集路线失败记不下来")


def _stage_maa_start_watch(cfg, notifier, log) -> None:
    """Arm the watch on MAA's asst.log that ends a hung Arknights start so AUTO-MAS restarts it (#137)."""
    try:
        from ark_relay.features import maa_start_watchdog  # noqa: PLC0415
        maa_start_watchdog.start(cfg, notifier)
    except Exception:
        log.exception("挂明日方舟开游戏看门狗出错，开游戏卡住时要等 AUTO-MAS 自己的时限")


def _stage_gameupdate(cfg, notifier, log) -> None:
    """Major version update days: register the game clients that need updating."""
    try:
        from ark_relay.features import gameupdate  # noqa: PLC0415
        _gu_now = datetime.now(tz=SERVER_TZ)
        _boot_id = _boot_stamp(_gu_now)
        if gameupdate.should_run(cfg.state_dir, _gu_now, boot_id=_boot_id):
            # Taking a game off the queue for its update goes through the AUTO-MAS API.
            up, _waited = await_backend(log, "游戏更新检查", cfg)
            if _stop_requested():
                log.info("服务正在停止，游戏更新检查这次不做")
                return
            if not up:
                log.info("游戏更新检查前调度程序未应答，本次跳过检查")
                return
            budget = _seconds_to_next_queue(cfg.automas_dir, datetime.now(tz=SERVER_TZ))
            log.info("游戏更新：开始检查三家客户端（预算 %.0f 秒）", budget)
            notes, gproblems = gameupdate.boot_check(cfg, budget_s=budget, now=_gu_now)
            for n in notes:
                log.info("游戏更新：%s", n)
                notifier.send(texts.GAME_UPDATE, n)
            if gproblems:
                from ark_relay.features import errwatch  # noqa: PLC0415
                body = "\n".join(f"· {x}" for x in gproblems)
                title = texts.unconfirmed("游戏更新", len(gproblems))
                errs = notifier.send(title, body, alert=True)
                log.warning("游戏更新有 %d 项没能确认：\n%s", len(gproblems), body,
                            extra=errwatch.group_pushed(title, errs, notifier))
            gameupdate.mark_run(cfg.state_dir, _gu_now, boot_id=_boot_id)
    except Exception:
        log.exception("游戏更新出错，跳过（本轮照旧）")


def _stage_stagegate(engine, log) -> None:
    """The stage gate at boot: put back a pull left from an earlier day and check the
    MAA due coming up (within stagegate.BOOT_LEAD_MIN). Runs right after AUTO-MAS
    answers (the pull goes through its API) and before the pre-update, which may take
    the boot window up to 90 s before the queue (stagegate.py, "Where it runs")."""
    try:
        from ark_relay.features import stagegate  # noqa: PLC0415
        up, _waited = await_backend(log, "开机关卡门", getattr(engine, "cfg", None))
        if _stop_requested():
            log.info("服务正在停止，开机关卡门这次不做")
            return
        if not up:
            log.info("开机关卡门前调度程序未应答，本次跳过（循环里每一轮还会再查）")
            return
        engine._stage_gate(lead_min=stagegate.BOOT_LEAD_MIN)
    except Exception:
        log.exception("开机关卡门出错，跳过（循环里每一轮还会再查）")


def _stage_annihilation(engine, notifier, log) -> None:
    """Restore the once-a-week switches for a new week, and say the week's state once."""
    rolling = [("周常乐园", engine._garden), ("周本", engine._weeklyboss)]
    rolled: dict[str, str] = {}
    for name, gate in rolling:
        if gate is None:
            continue
        try:
            if line := gate.maybe_reopen():
                if hasattr(gate, "enforce"):
                    gate.enforce()      # really put it back first, then say it is restored
                rolled[name] = line
        except Exception:
            log.exception("%s 周期检查出错，跳过", name)
    if rolled:
        lines = []
        for name, gate in [("剿灭", getattr(engine, "_annihilation", None))] + rolling:
            if gate is None:
                continue
            try:
                lines.append(rolled.get(name) or gate.week_line())
            except Exception:
                log.exception("%s 状态读不出来", name)
                # said in the message too, not left out of it (2026-12-01 「信息严重缺失」)
                lines.append(f"{'明日方舟' if name == '剿灭' else '鸣潮'} · {name}：这周的状态没读出来")
        notifier.send(texts.NEW_WEEK, "\n".join(lines))
    if (gate := getattr(engine, "_annihilation", None)) is not None:
        try:
            line = gate.switch_off_line()
        except Exception:
            log.exception("剿灭开关读不出来")
        else:
            if line:
                from ark_relay.features import errwatch  # noqa: PLC0415
                errs = notifier.send(texts.ANNIHILATION_OFF, line, alert=True)
                log.warning("剿灭：%s", line, extra=errwatch.group_pushed(texts.ANNIHILATION_OFF, errs, notifier))


