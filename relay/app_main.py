#!/usr/bin/env python3
"""The relay as a program in the logged-on user's session (the packaged install).

Same boot sequence and main loop as the Windows service (service.ArkRelayService.main
and service._loop); only the host differs. The service ran in session 0, which has no
desktop, so every screenshot, OCR read and click went through a scheduled task in the
user's session and a result file. Here the relay itself runs in that session, started
at logon by the scheduled task \\ArkRelay\\main (highest privileges: MAA runs as
administrator and a lower-privileged program cannot send input to it). The watchdog
service (packaging/watchdog/ark_watchdog.py) starts that task again when this process
is gone, and this process starts the watchdog again when it is not running and nobody
stopped it on purpose (watchdog_guard.py).

    pythonw.exe app_main.py          run (what the scheduled task does)
    python.exe  app_main.py stop     ask the running relay to stop, wait until it has
    python.exe  app_main.py rollback switch to the previous version folder and stop
    python.exe  app_main.py stop-push the last state at a Windows shutdown (the watchdog runs it)

How a stop reaches it, in place of the SCM's stop / shutdown controls:
- Windows shutting down or the user logging off: WM_ENDSESSION to a hidden top-level
  window this process owns (a message-only window does not get it).
- `app_main.py stop` (the uninstaller, the installer before replacing files): the
  named event STOP_REQUEST.
Both run the service's own SvcStop / SvcShutdown, so the last state push, closing the
phone channel and the 15-second hard exit are the same code as before.
"""
from __future__ import annotations

import logging
import os
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import pkg_layout  # noqa: E402

DATA = pkg_layout.data_root()

MUTEX = "Global\\ArkRelayMain"              # held while the relay runs; the watchdog looks for it
STOP_REQUEST = "Global\\ArkRelayStopRequest"
STOP_WAIT_S = 40                            # SvcStop's own hard exit is at 15 s
SYNCHRONIZE = 0x00100000
EVENT_MODIFY_STATE = 0x0002
ENDSESSION_LOGOFF = 0x80000000
# Written in the data folder when WM_ENDSESSION arrives, deleted when the relay starts:
# the watchdog (packaging/watchdog/ark_watchdog.py SESSION_ENDING) does not start the
# relay again while the session it ran in is going away.
SESSION_ENDING = "session-ending.txt"
# `stop-push`: how long the watchdog's last state may take. The watchdog gives the whole
# command STOP_PUSH_WAIT_S + its own margin, inside the preshutdown time it registers.
STOP_PUSH_WAIT_S = 35
# The self-update's line in relay.log: a session that logged it ended in a restart, not a stop.
SELF_UPDATE_LINE = "代码已更新，切到新版本文件夹并重启"


def _no_console_windows() -> None:
    """Started by pythonw.exe, this process has no console, so every console program the
    relay runs (tasklist, schtasks, sc, pwsh, ...) would get a new visible console window
    on his desktop (learn.microsoft.com, "Creation of a Console"), over the games while
    they take input. In session 0 nobody saw them. Make CREATE_NO_WINDOW the default for
    every subprocess; a call that already asks for a console or detaches keeps its own."""
    import subprocess  # noqa: PLC0415
    if os.name != "nt" or sys.stdout is not None:
        return                       # a console is there (python.exe): nothing would pop up
    own = subprocess.CREATE_NEW_CONSOLE | subprocess.DETACHED_PROCESS | subprocess.CREATE_NO_WINDOW
    init = subprocess.Popen.__init__

    def popen_init(self, *args, creationflags=0, **kwargs):
        if not creationflags & own:
            creationflags |= subprocess.CREATE_NO_WINDOW
        init(self, *args, creationflags=creationflags, **kwargs)

    subprocess.Popen.__init__ = popen_init


def state_default(data: Path) -> Path:
    """The relay's state folder when .env names none (pkg_layout.state_dir)."""
    return data / "state"


def _prepare_env() -> None:
    """Data lives outside the version folder: point the relay at it before anything loads,
    then link this version folder's `state` to the one state folder."""
    state = _relay_env()
    if pkg_layout.app_root(HERE) is not None:
        pkg_layout.link_state(HERE, state)
        pkg_layout.record_running_version(HERE)


def _relay_env() -> Path:
    """The environment part of _prepare_env, also what `stop-push` (run by the watchdog
    service, which must not relink folders or rewrite the recorded version) needs.

    boot_stages reads .env from the code folder and defaults the log there; .env is
    loaded here first from the data folder (the loader never overrides a set variable,
    so the later load from the code folder finds nothing new)."""
    os.environ.setdefault("ARK_HOME", str(DATA))
    os.environ.setdefault("ARK_LOG_FILE", str(DATA / "relay.log"))
    from ark_relay.__main__ import _load_dotenv  # noqa: PLC0415
    _load_dotenv(DATA / ".env")
    os.environ.setdefault("ARK_STATE_DIR", str(state_default(DATA)))
    state = pkg_layout.state_dir(DATA)
    os.environ["ARK_STATE_DIR"] = str(state)
    return state


def _packaged_selfupdate(log) -> bool:
    """boot_stages._stage_selfupdate for the packaged install: update a copy of the
    version folder, switch to it, restart through the scheduled task. True = exit now."""
    try:
        from ark_relay.features import selfupdate  # noqa: PLC0415
        changed = pkg_layout.update(HERE, selfupdate.check)
    except Exception:
        log.exception("自更新出错，跳过")
        return False
    if not changed:
        return False
    from ark_relay.features import errwatch  # noqa: PLC0415
    if errwatch.going_down():
        log.info("代码已更新，已切到新版本文件夹；中继正在停止，不重启，下次启动就是新版本：%s", "、".join(changed))
        return True
    log.info("%s: %s", SELF_UPDATE_LINE, "、".join(changed))
    try:
        pkg_layout.restart_soon(pkg_layout.app_root(HERE))
    except Exception:
        log.exception("自更新后没能排上重启，退出后由看门服务拉起新版本")
    return True


# The relay's own host logger (machine checks and tests read ark.service).
log = logging.getLogger("ark.service")
# How long the main thread waits for SvcStop's last state push before os._exit.
_HOST_STOP_PUSH_WAIT_S = 10.0
# The first words of the line SvcStop logs.
STOP_NOTICE = "收到停止通知"


def _wait_for_network(log, timeout: float = 90.0) -> bool:
    """开机后阻塞等待国内 DNS 就绪（最多等 timeout 秒），收到停止请求则立刻退出。

    游戏机在中国国内连不上海外代码托管，因此探针只查询国内稳定可达的腾讯云 COS 与国产游戏官服域名，
    绝不再探测海外托管域名。任一域名解析成功即视作网络已通。
    """
    import socket  # noqa: PLC0415 - 仅开机探网路径需要
    import boot_stages  # noqa: PLC0415

    probe_hosts = ("cos.ap-shanghai.myqcloud.com", "ak.hypergryph.com")
    deadline = time.monotonic() + timeout
    delay, waited, attempt = 2.0, False, 0
    while True:
        host = probe_hosts[attempt % len(probe_hosts)]
        attempt += 1
        try:
            socket.getaddrinfo(host, 443)
            if waited:
                log.info("网络已就绪（等了 %.0f 秒，探针 %s）",
                         timeout - (deadline - time.monotonic()), host)
            return True
        except OSError as exc:
            left = deadline - time.monotonic()
            if left <= 0:
                log.warning("等了 %.0f 秒 DNS 仍不通（%s），照样试一次取件，取不到就下次开机再取",
                            timeout, exc)
                return False
            if not waited:
                log.info("刚开机，DNS 还没起来，最多等 %.0f 秒", timeout)
                waited = True
            until = time.monotonic() + min(delay, left)
            while (rest := until - time.monotonic()) > 0:
                if boot_stages._stop_requested():
                    log.info("服务正在停止，不再等网络")
                    return False
                time.sleep(min(1.0, rest))
            delay = min(delay * 2, 15.0)


def _force_exit() -> None:
    """SvcStop's hard exit: dump stuck threads after 15 seconds and terminate immediately."""
    import traceback  # noqa: PLC0415
    names = {t.ident: t.name for t in threading.enumerate()}
    dump = [
        f"[{names.get(ident, ident)}]\n" + "".join(traceback.format_stack(frame)[-4:])
        for ident, frame in sys._current_frames().items()
        if ident != threading.get_ident()
    ]
    logging.getLogger("ark.service").warning(
        "停止 15 秒后进程仍未退出，硬保险强制退出。各线程卡在：\n%s", "\n".join(dump))
    try:
        from ark_relay.features import errwatch  # noqa: PLC0415
        errwatch.drain(3.0)
    except Exception:  # noqa: BLE001 - hard exit must never hang on drain
        pass
    logging.shutdown()
    os._exit(2)


class AppHost:
    """The packaged relay's host in the user's Session 1: owns boot order, stop push, and main loop."""

    _svc_name_ = "ark-relay"

    def __init__(self) -> None:
        import win32event  # noqa: PLC0415
        # Manual reset (second arg = 1): three threads wait on stop_event.
        self.stop_event = win32event.CreateEvent(None, 1, 0, None)
        self.wake_event = win32event.CreateEvent(None, 0, 0, None)
        self._shutdown_watch = None
        self._stop_how = "停止中继"
        self._stop_asked = threading.Event()
        self._stop_pushed = threading.Event()
        self._stop_once = threading.Lock()      # SvcStop runs once per process

    def SvcStop(self) -> None:  # noqa: N802 - shared stop entry for WM_ENDSESSION and stop event
        import win32event  # noqa: PLC0415
        from ark_relay.features import errwatch  # noqa: PLC0415
        if not self._stop_once.acquire(blocking=False):
            logging.getLogger("ark.service").info("又收到一次停止（%s），第一次的停止还在做", self._stop_how)
            return
        errwatch.mark_stopping()
        self._stop_asked.set()
        killer = threading.Timer(15, _force_exit)
        killer.daemon = True
        killer.start()
        logging.getLogger("ark.service").info("%s（%s）", STOP_NOTICE, self._stop_how)
        win32event.SetEvent(self.stop_event)
        push = getattr(self, "_push_state", None)
        try:
            if push is not None:
                push("停止前")
        except Exception:  # stopping must never hang on this
            logging.getLogger("ark.service").warning("停止前上报状态失败", exc_info=True)
        finally:
            self._stop_pushed.set()
        box = getattr(self, "_mailbox", None)
        if box is not None:
            box.close()

    def SvcShutdown(self) -> None:  # noqa: N802
        """Windows is shutting down: mark OS shutdown and run SvcStop."""
        self._stop_how = "Windows 关机"
        from ark_relay.features import errwatch  # noqa: PLC0415
        errwatch.mark_os_shutdown()
        self.SvcStop()

    def _wait_stop_push(self) -> None:
        """Let SvcStop's last state push finish (_HOST_STOP_PUSH_WAIT_S max) before os._exit."""
        if not self._stop_asked.is_set() or self._stop_pushed.wait(_HOST_STOP_PUSH_WAIT_S):
            return
        logging.getLogger("ark.service").info(
            "停止前那份状态 %.0f 秒还没发完，中继不再等，手机上可能还是上一份状态", _HOST_STOP_PUSH_WAIT_S)

    def wake(self) -> None:
        """Wake the main loop immediately (e.g. after clearing alarm_hold)."""
        evt = getattr(self, "wake_event", None)
        if evt is not None:
            try:
                import win32event  # noqa: PLC0415
                win32event.SetEvent(evt)
            except Exception:  # noqa: BLE001 - wake must never raise into phone thread
                logging.getLogger("ark.service").info("唤醒主循环事件失败", exc_info=True)

    def _stop_in_boot(self, log) -> bool:
        """A stop has arrived while the boot sequence is still running: skip the rest."""
        asked = getattr(self, "_stop_asked", None)
        if asked is None or not asked.is_set():
            return False
        log.info("开机还没走完就收到停止，后面几步不做了，直接退出")
        return True

    def main(self) -> None:
        """The boot sequence. One function per step, in exactly the order written here."""
        import boot_stages  # noqa: PLC0415
        booted = boot_stages._stage_bootstrap()
        if booted is None:
            return
        log, cfg, notifier, engine = booted
        _wait_for_network(log)
        from ark_relay.features import hardlock, procwatch  # noqa: PLC0415
        self._locked = hardlock.active(cfg.state_dir)
        if self._locked:
            log.info("🔒 硬锁中：这次开机不自更新、不预更新、不开游戏、不改调度程序；没东西在跑就按设计关机")
        if self._stop_in_boot(log) or (not self._locked and boot_stages._stage_selfupdate(log)):
            return
        if self._stop_in_boot(log):
            return
        boot_stages.audit_boot_alarm_hold(cfg, notifier, log)
        self._shutdown_watch = procwatch.start_shutdown_guard(cfg, engine, notifier, log)
        try:
            self._main_after_selfupdate(cfg, engine, notifier, log)
        finally:
            w = getattr(self, "_shutdown_watch", None)
            if w is not None:
                w.stop()

    def _main_after_selfupdate(self, cfg, engine, notifier, log) -> None:
        import boot_stages  # noqa: PLC0415
        from ark_relay.features.automas_keeper import _loop  # noqa: PLC0415
        locked = getattr(self, "_locked", False)
        boot_stages._stage_flush_copies(notifier, log)
        if not locked:
            boot_stages._stage_patch_okww(cfg, notifier, log)
        if self._stop_in_boot(log):
            return
        if not locked:
            boot_stages._stage_automas_jobfix(cfg, log)
        if self._stop_in_boot(log):
            return
        boot_stages._stage_backfill_manual_stops(engine, log)
        if self._stop_in_boot(log):
            return
        boot_stages._stage_announce_update(notifier, log, cfg.state_dir)
        if self._stop_in_boot(log):
            return
        boot_stages._stage_evidence_sources(cfg, notifier, log)
        if self._stop_in_boot(log):
            return
        inbox, collect, deferred = boot_stages._stage_inbox_and_phone(self, cfg, engine, notifier, log)
        if self._stop_in_boot(log):
            return
        # AUTO-MAS answers from here on; before the pre-update, which can take the
        # boot window up to the queue time (stagegate.py, "Where it runs").
        if not locked:
            boot_stages._stage_stagegate(engine, log)
        if self._stop_in_boot(log):
            return
        if not locked:
            boot_stages._stage_endfield_start(cfg, notifier, log)
        if self._stop_in_boot(log):
            return
        boot_stages._stage_selfcheck(cfg, notifier, log)
        if self._stop_in_boot(log):
            return
        if not locked:
            boot_stages._stage_preupdate(cfg, notifier, log)
        if self._stop_in_boot(log):
            return
        if not locked:
            boot_stages._stage_reenable_maaend(cfg, notifier, log)
        if self._stop_in_boot(log):
            return
        boot_stages._stage_collect_watch(cfg, notifier, log)
        if self._stop_in_boot(log):
            return
        boot_stages._stage_display_wake(cfg, notifier, log)
        if self._stop_in_boot(log):
            return
        boot_stages._stage_maa_start_watch(cfg, notifier, log)
        if self._stop_in_boot(log):
            return
        if not locked:
            boot_stages._stage_gameupdate(cfg, notifier, log)
        if self._stop_in_boot(log):
            return
        if not locked:
            boot_stages._stage_annihilation(engine, notifier, log)
        if self._stop_in_boot(log):
            return
        _loop(self, cfg, engine, notifier, inbox, collect, deferred, log)


def _end_session_window(host) -> None:
    """A hidden top-level window: WM_ENDSESSION is how a windowed program learns that
    Windows is shutting down or the user is logging off."""
    import win32api  # noqa: PLC0415
    import win32con  # noqa: PLC0415
    import win32gui  # noqa: PLC0415

    def proc(hwnd, msg, wparam, lparam):
        if msg == win32con.WM_QUERYENDSESSION:
            return True
        if msg == win32con.WM_ENDSESSION and wparam:
            _mark_session_ending()
            # lParam carries ENDSESSION_LOGOFF on a logoff (learn.microsoft.com,
            # WM_ENDSESSION): that is a stop, not a power-off.
            if lparam & ENDSESSION_LOGOFF:
                host.SvcStop()
            else:
                host.SvcShutdown()
            # Returning lets Windows end the process; give SvcStop's push its time.
            host._stop_pushed.wait(10)
            return 0
        return win32gui.DefWindowProc(hwnd, msg, wparam, lparam)

    wc = win32gui.WNDCLASS()
    wc.lpszClassName = "ArkRelayEndSession"
    wc.lpfnWndProc = proc
    wc.hInstance = win32api.GetModuleHandle(None)
    win32gui.RegisterClass(wc)
    win32gui.CreateWindow(wc.lpszClassName, "ArkRelay", 0, 0, 0, 0, 0, 0, 0, wc.hInstance, None)
    win32gui.PumpMessages()


def _mark_session_ending() -> None:
    """会话退出时原子写入 session-ending.txt，防止断电产生半截标记文件。"""
    try:
        from ark_relay.core.config import atomic_write_text  # noqa: PLC0415
        DATA.mkdir(parents=True, exist_ok=True)
        atomic_write_text(DATA / SESSION_ENDING, time.strftime("%Y-%m-%d %H:%M:%S\n"))
    except OSError:
        pass                         # the watchdog's own shutdown flag still holds it back


def _stop_requests(host, evt) -> None:
    import win32event  # noqa: PLC0415
    win32event.WaitForSingleObject(evt, win32event.INFINITE)
    logging.getLogger("ark.app").info("收到停止请求（app_main.py stop）")
    host.SvcStop()


def run() -> int:
    import win32api  # noqa: PLC0415
    import win32event  # noqa: PLC0415
    import winerror  # noqa: PLC0415

    # Mutex and stop event first, before any setup work: a second copy leaves at once,
    # and a stop asked for while this one is still starting is not lost (stop() waits
    # for the event to appear). Both handles stay open until the process ends, so
    # "mutex gone" means the process and its loaded files are gone.
    mutex = win32event.CreateMutex(None, False, MUTEX)
    if win32api.GetLastError() == winerror.ERROR_ALREADY_EXISTS:
        return 0                     # already running: the scheduled task or the watchdog raced
    stop_evt = win32event.CreateEvent(None, 1, 0, STOP_REQUEST)
    try:
        (DATA / SESSION_ENDING).unlink(missing_ok=True)   # a session this relay runs in
    except OSError:
        pass
    _no_console_windows()
    _prepare_env()
    host = AppHost()
    os.chdir(DATA)
    if pkg_layout.app_root(HERE) is not None:
        import boot_stages  # noqa: PLC0415
        import watchdog_guard  # noqa: PLC0415
        boot_stages._stage_selfupdate = _packaged_selfupdate
        # The watchdog starts this program again; this starts the watchdog again.
        threading.Thread(target=watchdog_guard.run, args=(host.stop_event, DATA), daemon=True,
                         name="watchdog-guard").start()
    threading.Thread(target=_end_session_window, args=(host,), daemon=True, name="end-session").start()
    threading.Thread(target=_stop_requests, args=(host, stop_evt), daemon=True, name="stop-request").start()
    log = logging.getLogger("ark.app")
    code = 0
    try:
        host.main()
    except Exception:
        log.exception("中继主流程出错退出")
        import traceback  # noqa: PLC0415
        _record_crash(traceback.format_exc())
        code = 1
    # As SvcDoRun after main returns: let the last push finish, then a hard exit
    # (threads stuck in C calls would hold up interpreter shutdown).
    host._wait_stop_push()
    for t in threading.enumerate():
        if t.name == "phone-heartbeat":
            t.join(3)
    from ark_relay.features import errwatch  # noqa: PLC0415
    errwatch.drain(2.0)
    logging.shutdown()
    _ = (mutex, stop_evt)            # held to the end; the system closes them at exit
    os._exit(code)


# packaging/launch.py's file and size for a start that failed; a crash of the running
# relay is appended the same way (packaging/watchdog/ark_watchdog.py reads its tail).
START_ERROR = "start-error.txt"
START_ERROR_MAX = 32_000


def _record_crash(text: str, data: "Path | None" = None) -> None:
    """追加记录主流程崩溃堆栈到 START_ERROR（走 atomic_write_text 原子落盘，保留最新 START_ERROR_MAX 字符，不抛错）。"""
    from ark_relay.core.config import atomic_write_text  # noqa: PLC0415
    data = data or DATA
    entry = f"{time.strftime('%Y-%m-%d %H:%M:%S')} app_main.py run ({HERE.name}):\n{text.rstrip()}\n"
    path = data / START_ERROR
    try:
        old = path.read_text(encoding="utf-8", errors="replace") if path.exists() else ""
        atomic_write_text(path, (old + entry)[-START_ERROR_MAX:])
    except OSError:
        pass


MAIN_TASK = pkg_layout.MAIN_TASK
ERROR_FILE_NOT_FOUND = 2
ERROR_ACCESS_DENIED = 5


def _stop(running, ask, end_task, sleep=time.sleep, clock=time.monotonic,
          note=lambda _msg: None) -> int:
    """stop()'s loop with the Windows calls passed in (relay/tests/test_stop.py)."""
    deadline = clock() + STOP_WAIT_S
    asked = ended = False
    while clock() < deadline:
        if not running():
            sleep(1)                 # the process is ending; let it unload its files
            return 0
        if not asked and not ended:
            got = ask()
            if got == "asked":
                asked = True
            elif got == "denied":
                print(f"stop event {STOP_REQUEST}: access denied (the relay runs as another "
                      f"account); ending the task {MAIN_TASK} instead", flush=True)
                note(f"停止请求被拒（中继以别的账号运行）：{_caller()} 硬结束计划任务 {MAIN_TASK}，"
                     "这次没有最后一次推送")
                end_task()
                ended = True
        sleep(1)
    return 1


def stop() -> int:
    """Ask the running relay to stop and wait until it is gone. 0 = stopped or not running."""
    import subprocess  # noqa: PLC0415
    import pywintypes  # noqa: PLC0415
    import win32api  # noqa: PLC0415
    import win32event  # noqa: PLC0415

    def running() -> bool:
        try:
            win32api.CloseHandle(win32event.OpenMutex(SYNCHRONIZE, False, MUTEX))
            return True
        except pywintypes.error as exc:
            return exc.winerror == ERROR_ACCESS_DENIED   # still there, held elevated

    def ask() -> str:
        try:
            evt = win32event.OpenEvent(EVENT_MODIFY_STATE, False, STOP_REQUEST)
        except pywintypes.error as exc:
            if exc.winerror == ERROR_ACCESS_DENIED:
                return "denied"
            return "not yet"         # ERROR_FILE_NOT_FOUND: mutex there, event not yet
        try:
            win32event.SetEvent(evt)
        finally:
            win32api.CloseHandle(evt)
        return "asked"

    def end_task() -> None:
        try:
            r = subprocess.run(["schtasks.exe", "/end", "/tn", MAIN_TASK], capture_output=True,
                               text=True, errors="replace", timeout=30)
        except (OSError, subprocess.SubprocessError) as exc:
            print(f"schtasks /end failed: {exc}", flush=True)
            return
        print(f"schtasks /end exit {r.returncode}: {(r.stdout + r.stderr).strip()}", flush=True)

    return _stop(running, ask, end_task, note=_log_line)


def _caller() -> str:
    """Who is stopping: account, process id, command line."""
    import getpass  # noqa: PLC0415
    try:
        user = getpass.getuser()
    except Exception:  # noqa: BLE001
        user = "?"
    return f"账号 {user}、程序号 {os.getpid()}（{' '.join(sys.argv)}）"


def _log_line(msg: str) -> None:
    """One line in the relay's log from this separate process (`app_main.py stop`), in
    the relay's own format (ark_relay/__main__.py), through its rotation-safe handler."""
    try:
        from ark_relay.core.statestore import RelayLogHandler  # noqa: PLC0415
        path = os.environ.get("ARK_LOG_FILE") or str(DATA / "relay.log")
        h = RelayLogHandler(path)
        h.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(name)s  %(message)s",
                                         datefmt="%Y-%m-%d %H:%M:%S"))
        lg = logging.getLogger("ark.app.stop")
        lg.propagate = False
        lg.addHandler(h)
        try:
            lg.warning(msg)
        finally:
            lg.removeHandler(h)
            h.close()
    except Exception as exc:  # noqa: BLE001 - the stop must go on without its log line
        print(f"could not write the relay log: {exc}", flush=True)


# The words of `stop-push` in relay.log. The push's own line is phone.send_state's,
# the one machine check #11 reads (「已上报状态到手机（停止前」 / 「状态没能上报到手机（停止前」).
STOP_PUSH_START = "Windows 正在关机，中继停止前那份状态没送出去，看门服务代发"
STOP_PUSH_SKIP = "Windows 正在关机，中继停止前那份状态自己已经送到手机，看门服务不再代发"
# stop-push's own per-step limits (seconds per socket operation, one try each), set on
# this process only: the ntfy notice after the state is on COS, each Skland call of the
# fresh session the state carries, each official-site read for tomorrow's plan.
STOP_PUSH_NOTICE_S = 5
STOP_PUSH_SKLAND_S = 4
STOP_PUSH_SITE_S = 4


def stop_push(wait_s: float = STOP_PUSH_WAIT_S) -> int:
    """`app_main.py stop-push`: the last 「停止前」 state at a Windows shutdown, sent from
    the watchdog service (packaging/watchdog/ark_watchdog.py, SERVICE_CONTROL_PRESHUTDOWN).
    """
    state = _relay_env()
    from ark_relay.__main__ import _setup_logging  # noqa: PLC0415
    _setup_logging(verbose=False)
    from ark_relay.core.config import Config  # noqa: PLC0415
    from ark_relay.features import errwatch  # noqa: PLC0415
    cfg = Config()
    errwatch.mark_os_shutdown()
    _stop_push_errwatch(cfg)
    try:
        return _stop_push_send(state, cfg, wait_s)
    finally:
        # A WARNING still going out gets errwatch.drain's own default moment, inside
        # the watchdog's PUSH_TIMEOUT_S - STOP_PUSH_WAIT_S margin; one that does not
        # get out stays in the queue file and goes out at the next boot.
        errwatch.drain()


def _stop_push_errwatch(cfg) -> None:
    """errwatch on this process, as the relay installs it (boot_stages._stage_bootstrap):
    stop-push is a process of its own, so without it its WARNINGs (「状态没能上报到手机
    （停止前）」 and the snapshot's) reached relay.log only and never the group (relay.log
    10-12 32131 / 32165 / 32200; audit 2026-10-13 s5).

    With the relay's power-off probe, read from state.json (shutdown.relay_poweroff_recorded):
    the engine that knows it lives in the relay's process, and without it
    errwatch.relay_shutdown_issued() was always false here: code that asks it to keep
    quiet at the relay's own nightly power-off would push from this process. (Today's
    callers reached from here also ask errwatch.os_shutdown(), which _stop_push_limits
    sets; a WARNING about the push itself failing is a real failure and still goes.)"""
    try:
        from ark_relay.core.notify import Notifier  # noqa: PLC0415
        from ark_relay.core.statestore import StateStore  # noqa: PLC0415
        from ark_relay.features import errwatch  # noqa: PLC0415
        from ark_relay.features import shutdown  # noqa: PLC0415
        if errwatch._handler[0] is not None:
            return          # one handler per process: a second one would push each line twice
        errwatch.install(Notifier(cfg), lambda: shutdown.relay_poweroff_recorded(cfg.state_dir),
                         state_dir=cfg.state_dir,
                         version=lambda: StateStore(cfg.state_dir).get("versions", "code"))
    except Exception:  # the push goes on; relay.log keeps the reason
        logging.getLogger("ark.app.stop_push").exception("看门服务代发时报错转群没装上")


def _stop_push_send(state, cfg, wait_s: float) -> int:
    """stop_push's send (its docstring); errwatch is installed around it."""
    log = logging.getLogger("ark.app.stop_push")
    from ark_relay.features import phone  # noqa: PLC0415
    if phone.stop_pushed(state):
        log.info(STOP_PUSH_SKIP)
        return 2
    box = phone.Mailbox(cfg.phone_topic, cfg.phone_pin, cfg.state_dir, cos=phone.state_cos(cfg))
    if not box.enabled:
        return 2
    log.info(STOP_PUSH_START)
    _stop_push_limits(box)
    marks = _time_phases(box)
    sent: list = []
    worker = threading.Thread(target=lambda: sent.append(phone.send_state(box, cfg, phone.STOP_WHY, log)),
                              daemon=True, name="stop-push")
    worker.start()
    worker.join(wait_s)
    log.info("看门服务代发用时：%s", _phases(marks))
    if not sent:
        log.warning("状态没能上报到手机（%s）：看门服务等了 %.0f 秒还没发完，Windows 要关机了不再等；"
                    "手机上留着上一份状态", phone.STOP_WHY, wait_s)
        return 1
    return 0 if sent[0][0] else 1


def _stop_push_limits(box) -> None:
    """stop-push's per-step limits (stop_push docstring), on this process only."""
    from ark_relay.core import skland  # noqa: PLC0415
    from ark_relay.features import errwatch  # noqa: PLC0415
    from ark_relay.features import maintenance  # noqa: PLC0415
    errwatch.mark_stopping()
    errwatch.mark_os_shutdown()
    box.POST_TIMEOUT, box.ATTEMPTS = STOP_PUSH_NOTICE_S, 1
    skland._TIMEOUT, skland._ATTEMPTS = STOP_PUSH_SKLAND_S, 1
    maintenance.GET_TIMEOUT, maintenance.GET_ATTEMPTS = STOP_PUSH_SITE_S, 1


def _time_phases(box) -> dict:
    """When the state was built, stored on COS and sent on, for the timing line: the
    next real shutdown says where the time went instead of leaving a silent gap."""
    marks = {"start": time.monotonic()}
    publish, cos_put = box.publish, getattr(box, "_cos_put", None)

    def timed_publish(body, *a, **k):
        marks["payload"] = time.monotonic()
        try:
            return publish(body, *a, **k)
        finally:
            marks["publish"] = time.monotonic()

    def timed_cos(data):
        try:
            return cos_put(data)
        finally:
            marks["cos"] = time.monotonic()

    box.publish = timed_publish
    if cos_put is not None:
        box._cos_put = timed_cos
    return marks


def _phases(marks: dict) -> str:
    now, t0 = time.monotonic(), marks["start"]
    parts = [f"状态拼好 {marks['payload'] - t0:.1f} 秒" if "payload" in marks else "状态没拼完"]
    if "cos" in marks:
        parts.append(f"存腾讯云到 {marks['cos'] - t0:.1f} 秒")
    parts.append(f"发完到 {marks['publish'] - t0:.1f} 秒" if "publish" in marks else f"到 {now - t0:.1f} 秒还没发完")
    return "，".join(parts)


def _stop_push_exit() -> int:
    """stop_push, then a hard exit: a send still stuck in a socket read must not hold the
    process (the watchdog waits for it) in interpreter shutdown."""
    try:
        code = stop_push()
    except Exception:  # logged where the relay's errors go
        logging.getLogger("ark.app.stop_push").exception("看门服务代发停止前那份状态出错")
        code = 1
    logging.shutdown()
    os._exit(code)


def rollback() -> int:
    app = pkg_layout.app_root(HERE)
    if app is None:
        print("not a packaged install")
        return 2
    prev = pkg_layout.rollback(app)
    if prev is None:
        print("no earlier version folder")
        return 1
    if stop():
        print(f"current.txt -> {prev}, but the relay did not stop: it still runs the "
              f"version rolled away from; {prev} starts at the next restart")
        return 1
    print(f"current -> {prev}")
    pkg_layout.restart_soon(app)
    return 0


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "run"
    raise SystemExit({"run": run, "stop": stop, "rollback": rollback,
                      "stop-push": _stop_push_exit}[cmd]())
