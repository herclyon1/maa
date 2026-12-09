"""ArkRelayWatchdog: a Windows service that keeps the relay's main program running.

The relay runs in the logged-on user's session (relay/app_main.py, started at logon by
the scheduled task \\ArkRelay\\main). This service only:
  1. looks every CHECK_S seconds for the mutex the relay holds while it runs;
  2. when it is gone and someone is logged on, runs the scheduled task again
     (the task, not CreateProcessAsUser: a program started that way read 0 lines of
     OCR where the scheduled task read 45, commit 1737aede);
  3. after FAIL_LIMIT failed starts in a row, pushes one line to the WeCom group
     bot itself - the relay that normally pushes is the thing that is down (08-15);
     and when it had to start the relay LOOP_STARTS times within LOOP_WINDOW_S although
     the relay came up in between (it keeps dying a while after each start), pushes
     that once per LOOP_QUIET_S: such a relay never reaches FAIL_LIMIT, because every
     look that finds it running resets the count (2026-10-10 16:28: 15 restarts, no
     alarm). Both carry the last lines of launch.py's START_ERROR when a start failed
     with a Python error in that time. An alarm counts as sent only when the bot
     answered errcode 0; one it did not take is tried again on the next looks, at most
     PUSH_TRIES times (s26 audit, 2026-10-13: a refused or dropped push was lost);
  4. when Windows shuts down, sends the relay's last 「停止前」 state to the phone page
     unless the relay's own push already got out (last_push, below).
It passes no business messages of its own and runs the relay's code only through
launch.py, so it needs no version handshake. Windows restarts it if it dies (failure
actions set by the installer).

Why the shutdown push is here. The relay is a program in the user's session; it hears
of a shutdown through WM_ENDSESSION and pushes then, but programs in the user's session
are shut down before services are (learn.microsoft.com, LPHANDLER_FUNCTION_EX remarks:
the applications' shutdown notification "occurs before services are shut down"), and a
forced shutdown - `shutdown /r /t 5`, where /t above 0 implies /f (learn.microsoft.com,
windows-commands/shutdown) - ends them without waiting: 2026-10-11 14:25:10 the relay
logged its stop notice and nothing after it. A service that accepts
SERVICE_ACCEPT_PRESHUTDOWN is told after that, before SERVICE_CONTROL_SHUTDOWN, and the
SCM waits until it stops or its preshutdown time-out runs out (default 10 s since build
15063; install() sets PRESHUTDOWN_MS). pywin32's ServiceFramework advertises only STOP,
PAUSE_CONTINUE and SHUTDOWN (GetAcceptedControls) and hands any other control to
SvcOtherEx, so both are overridden below.

    python.exe ark_watchdog.py install   register (auto start); the installer runs it
    python.exe ark_watchdog.py remove    unregister; the uninstaller runs it
"""
from __future__ import annotations

import http.client
import json
import os
import re
import subprocess
import sys
import time
import traceback
import urllib.request
from pathlib import Path

import pywintypes
import servicemanager
import win32api
import win32event
import win32service
import win32serviceutil
import win32ts

NAME = "ArkRelayWatchdog"
MAIN_TASK = r"\ArkRelay\main"
MUTEX = "Global\\ArkRelayMain"
SYNCHRONIZE = 0x00100000
SM_SHUTTINGDOWN = 0x2000
CHECK_S = 30
FAIL_LIMIT = 3
NOBODY_LIMIT_S = 15 * 60
DATA = Path(os.environ.get("ARK_HOME") or r"C:\ProgramData\ark-relay")
# The two group-bot messages, both rows of docs/NOTIFICATIONS.md's route table (group:
# a person has to act). Plain words only: relay/tests/test_watchdog.py runs them
# through texts.plain(), the check every relay push passes.
ALERT_DOWN = ("🔌 中继停了，自己重开没成功\n"
              "游戏机上的中继没在跑，重开了 {n} 次（每次隔 {s} 秒）都没起来，要人到机器上看一眼。")
ALERT_NOBODY = ("🔌 游戏机开着，没人登录\n"
                "游戏机开着已经 15 分钟，桌面没有人登录，中继要登录以后才会跑。要人登录一下。")
ALERT_BROKEN = ("🔌 看门服务没能正常检查\n"
                "游戏机上的看门服务连着 {n} 次都没能把检查做完，中继停了它也不会重开、不会报，要人到机器上看一眼。")
ALERT_CRASHLOOP = ("🔌 中继反复崩溃重开\n"
                   "游戏机上的中继起来不久又停，看门服务 {m} 分钟内重开了 {n} 次，这段时间中继基本没在干活"
                   "（不跑任务、不推送、不关机），要人到机器上看一眼。")
# Appended to ALERT_DOWN / ALERT_CRASHLOOP: the record launch.py leaves when a start dies
# with a Python error, or the line saying there is none for this stretch.
REASON_HEAD = "最后一次起不来时留下的记录（最后几行）："
REASON_NONE = "这段时间没有留下起不来的记录（计划任务没跑起来，或者中继是起来以后才停的），原因要到机器上看中继日志。"
REASON_LINES = 8
REASON_BYTES = 1200                 # UTF-8; the group bot cuts a message at 2048 bytes
LOOP_STARTS = 5
LOOP_WINDOW_S = 30 * 60
LOOP_QUIET_S = 60 * 60
# An alarm push the group bot did not take (transport error, HTTP error, or errcode != 0
# inside HTTP 200, the way relay/ark_relay/core/notify.py reads it) is tried again on the
# next looks, at most PUSH_TRIES times per stretch, then given up in watchdog.log. 3 is
# notify.py's _RETRIES (b4651189), from 企业微信's error-code page: retry at most 3 times
# (developer.work.weixin.qq.com/document/path/90313). A rate limit (errcode 45009) that
# lasts would otherwise be hit again every CHECK_S.
PUSH_TRIES = 3
# Past PUSH_TRIES an alarm is not given up (a 90 s network drop would otherwise lose the
# whole outage's alarm): it is tried again after CHECK_S * 2, 4, 8 ... seconds, at most
# PUSH_BACKOFF_MAX_S apart, until it gets through or the stretch ends.
PUSH_BACKOFF_MAX_S = 30 * 60
# SvcDoRun: this many looks in a row ending in an exception push ALERT_BROKEN (once per run
# of them); each one's traceback goes to watchdog.log.
TICK_ERROR_LIMIT = 3
LOG = DATA / "watchdog.log"
# watchdog.log is moved to watchdog.log.1 (one older copy) once it passes this size.
LOG_MAX_BYTES = 1024 * 1024
APP = Path(__file__).resolve().parents[1]      # {app}: watchdog\ark_watchdog.py, launch.py
# relay/app_main.py SESSION_ENDING: the relay writes it when its session ends (logoff or
# shutdown) and deletes it when it starts. Programs in that session are going away, so a
# relay started then would only be cut off again - and a shutdown push it took over
# would be lost. Held at most ENDING_HOLD_S: a logoff with nobody logging on again is
# then an ordinary "nobody logged on".
SESSION_ENDING = DATA / "session-ending.txt"
START_ERROR = DATA / "start-error.txt"         # packaging/launch.py START_ERROR
ENDING_HOLD_S = 10 * 60
# Shutdown push budget, all inside the preshutdown time-out install() registers: wait up
# to ALIVE_WAIT_S for a relay still running to finish its own push, then give
# `launch.py stop-push` (relay/app_main.py STOP_PUSH_WAIT_S = 35 s for the send itself)
# PUSH_TIMEOUT_S including the Python start. The SCM moves on at PRESHUTDOWN_MS anyway.
PRESHUTDOWN_MS = 60_000
ALIVE_WAIT_S = 5
PUSH_TIMEOUT_S = 45


def _log(line: str) -> None:
    try:
        DATA.mkdir(parents=True, exist_ok=True)
        try:
            if LOG.stat().st_size >= LOG_MAX_BYTES:
                os.replace(LOG, LOG.with_name(LOG.name + ".1"))
        except FileNotFoundError:
            pass
        with LOG.open("a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {line}\n")
    except OSError:
        pass


def main_running() -> bool:
    try:
        h = win32event.OpenMutex(SYNCHRONIZE, False, MUTEX)
    except pywintypes.error as exc:
        # Access denied: it exists, held by an elevated process (the phone page's rule).
        return exc.winerror == 5
    win32api.CloseHandle(h)
    return True


def someone_logged_on() -> "bool | None":
    """Whether a user is logged on at the console. None = could not be asked (the session
    query failed): not the same as nobody, so the caller neither alerts 「没人登录」 nor
    stops starting the relay on it."""
    sid = win32ts.WTSGetActiveConsoleSessionId()
    if sid == 0xFFFFFFFF:
        return False                # no session attached to the console
    try:
        user = win32ts.WTSQuerySessionInformation(win32ts.WTS_CURRENT_SERVER_HANDLE, sid, win32ts.WTSUserName)
    except pywintypes.error as exc:
        _log(f"桌面会话查不出来（{exc!r}），这次按有人登录处理")
        return None
    return bool(user)


def session_ending(now: float) -> bool:
    """The relay's session is ending (SESSION_ENDING written within ENDING_HOLD_S)."""
    try:
        return now - SESSION_ENDING.stat().st_mtime < ENDING_HOLD_S
    except OSError:
        return False


def run_stop_push(timeout: float) -> str:
    """`launch.py stop-push` (relay/app_main.py stop_push) with the install's python.exe
    (runtime\\python, packaging/build.py): the code of the version folder current.txt
    names, its log lines in relay.log."""
    py = APP / "runtime" / "python" / "python.exe"
    try:
        r = subprocess.run([str(py), str(APP / "launch.py"), "stop-push"], capture_output=True,
                           timeout=timeout, creationflags=subprocess.CREATE_NO_WINDOW)
    except subprocess.TimeoutExpired:
        return f"{timeout:.0f} 秒没结束，不再等"
    except OSError as exc:
        return f"起不来（{exc}）"
    return {0: "送到了", 1: "没送到（原因在 relay.log）", 2: "不用发"}.get(r.returncode, f"退出码 {r.returncode}")


def last_push(relay_running=None, push=run_stop_push, sleep=time.sleep, clock=time.monotonic) -> str:
    """Windows is shutting down: send the relay's 「停止前」 state if the relay could not.

    A relay still running is given ALIVE_WAIT_S to finish its own push and exit (the
    docs put the user's programs first, so normally it is gone already). Then
    `stop-push` runs once; it sends nothing when the relay's own push got out (the
    relay's marker, phone.STOP_PUSHED_FILE), so the phone gets one state, not two."""
    relay_running = relay_running or main_running
    deadline = clock() + ALIVE_WAIT_S
    while relay_running() and clock() < deadline:
        sleep(0.5)
    return push(PUSH_TIMEOUT_S)


def start_error_tail(since: float, path: "Path | None" = None) -> str:
    """The last lines of launch.py's START_ERROR when it was written at or after `since`
    (wall clock), '' otherwise: an older record is about another stretch."""
    path = path or START_ERROR
    try:
        if path.stat().st_mtime < since:
            return ""
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    tail = "\n".join(lines[-REASON_LINES:]).encode("utf-8")[-REASON_BYTES:]
    return tail.decode("utf-8", "ignore")


def with_reason(text: str, since: float) -> str:
    tail = start_error_tail(since)
    return f"{text}\n{REASON_HEAD}\n{tail}" if tail else f"{text}\n{REASON_NONE}"


def start_main() -> bool:
    """触发主计划任务重启中继（带 30 秒超时保护，绝不让看门狗主循环挂死）。"""
    try:
        r = subprocess.run(["schtasks", "/run", "/tn", MAIN_TASK], capture_output=True,
                           timeout=30, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError):
        return False
    return r.returncode == 0


def _env(name: str) -> str:
    """按与中继主入口一致的 Windows 安全规则实时读取 .env 同名首条非空值（改完即生效，无需重启）。"""
    try:
        text = (DATA / ".env").read_text(encoding="utf-8-sig").removeprefix("\ufeff")
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, raw_val = line.partition("=")
            key = key.strip()
            if key != name or any(ch.isspace() for ch in key):
                continue
            v = raw_val.strip()
            if v[:1] in ('"', "'"):
                val = v[1:end] if (end := v.find(v[0], 1)) > 0 else v.strip('"').strip("'")
            elif v.startswith("#"):
                val = ""
            else:
                val = re.split(r"\s#", v, maxsplit=1)[0].strip()
            if val:
                return val
    except OSError:
        pass
    return os.environ.get(name, "")


def _bot_url() -> str:
    """WECOM_BOT_URL from the relay's .env (the same group bot the relay pushes to)."""
    return _env("WECOM_BOT_URL")


def _test_no_logon() -> bool:
    """CI only (scripts/ci/package_smoke.py): the runner has no logged-on session, so
    the test runs the task without one and sets this to skip the logon check below."""
    return _env("ARK_WATCHDOG_TEST_NO_LOGON") == "1"


def _mac_alert_url() -> str:
    """ARK_ALERT_PUSH_URL from the relay's .env (Mac alertdaemon :8931)."""
    return _env("ARK_ALERT_PUSH_URL")


def _push_mac_alert(text: str) -> bool:
    """把看门狗故障告警直送 Mac :8931 唤醒 AI 接手排查（12-09 10:22 红线：所有群报警必须接 AI）。"""
    url = _mac_alert_url()
    if not url:
        return False
    first_line = (text.splitlines()[0] if text else "中继看门狗告警").strip()[:120]
    row = {
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
        "game": "游戏机看门狗",
        "title": first_line,
        "text": text,
        "class": "fault",
        "hold": True,
        "fault_id": "watchdog",
    }
    body = json.dumps(row, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, body, {"Content-Type": "application/json; charset=utf-8"})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            ok = 200 <= int(resp.status) < 300
            if ok:
                _log(f"已直送 Mac 唤醒 AI：{first_line}")
            else:
                _log(f"直送 Mac 唤醒 AI 失败（HTTP {resp.status}）：{first_line}")
            return ok
    except (OSError, http.client.HTTPException) as exc:
        _log(f"直送 Mac 唤醒 AI 失败（{exc!r}）：{first_line}")
        return False


def push(text: str) -> bool:
    """Send one alarm to Mac AI (:8931) and the group bot. True when either accepted it."""
    mac_ok = _push_mac_alert(text)
    url = _bot_url()
    if not url:
        _log("想进群但没有 WECOM_BOT_URL：" + text)
        return mac_ok
    body = json.dumps({"msgtype": "text", "text": {"content": text}}).encode("utf-8")
    req = urllib.request.Request(url, body, {"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            status, raw = resp.status, resp.read()
    except (OSError, http.client.HTTPException) as exc:   # HTTPError and timeouts are OSErrors
        _log(f"进群失败（{exc!r}）：{text}")
        return mac_ok
    try:
        reply = json.loads(raw.decode("utf-8"))
    except ValueError:
        reply = None
    errcode = reply.get("errcode") if isinstance(reply, dict) else None
    if status == 200 and errcode == 0:
        _log(f"进群：{text}")
        return True
    errmsg = reply.get("errmsg", "") if isinstance(reply, dict) else raw[:200]
    _log(f"进群失败（HTTP {status}，errcode {errcode} {errmsg}）：{text}")
    return mac_ok


class Watch:
    """The decisions, apart from the service plumbing."""

    def __init__(self) -> None:
        self.fails = 0
        self.alerted = False            # 「中继停了」 delivered, or given up (deliver)
        self.nobody_since: "float | None" = None
        self.nobody_alerted = False
        self.tries: dict = {}           # alarm -> pushes not delivered in this stretch
        self.next_try: dict = {}        # alarm -> monotonic time before which it is not pushed again
        self.tick_errors = 0            # looks in a row that ended in an exception (SvcDoRun)
        self.broken_alerted = False
        self.shutting_down = False      # set on SERVICE_CONTROL_PRESHUTDOWN
        self.streak_wall = 0.0          # wall time of the first start of the current streak
        self.starts: list = []          # (monotonic, wall) of each start within LOOP_WINDOW_S
        self.loop_alerted_at: "float | None" = None

    def deliver(self, alarm: str, text: str, now: "float | None" = None) -> bool:
        """Push `text`; True only once it is delivered. False: tried again on a later look -
        the next ones while fewer than PUSH_TRIES failed, then backing off (CHECK_S * 2,
        4, 8 ... up to PUSH_BACKOFF_MAX_S), never given up for the stretch."""
        now = time.monotonic() if now is None else now
        if now < self.next_try.get(alarm, 0.0):
            return False
        if push(text):
            self.tries.pop(alarm, None)
            self.next_try.pop(alarm, None)
            return True
        n = self.tries[alarm] = self.tries.get(alarm, 0) + 1
        if n >= PUSH_TRIES:
            wait = min(CHECK_S * 2 ** (n - PUSH_TRIES + 1), PUSH_BACKOFF_MAX_S)
            self.next_try[alarm] = now + wait
            _log(f"进群第 {n} 次没送到，{wait // 60} 分 {wait % 60} 秒后再试：{text}")
        return False

    def _clear(self, *alarms: str) -> None:
        for alarm in alarms:
            self.tries.pop(alarm, None)
            self.next_try.pop(alarm, None)

    def tick_failed(self, now: float, exc: BaseException) -> None:
        """A look ended in `exc` (SvcDoRun): its traceback to watchdog.log; TICK_ERROR_LIMIT
        in a row push ALERT_BROKEN until it is delivered (once per run of them)."""
        self.tick_errors += 1
        _log(f"检查出错（连续第 {self.tick_errors} 次）：{exc!r}\n"
             + "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)).rstrip())
        if self.tick_errors >= TICK_ERROR_LIMIT and not self.broken_alerted:
            self.broken_alerted = self.deliver("broken", ALERT_BROKEN.format(n=self.tick_errors), now)

    def tick_ok(self) -> None:
        """A look ended normally: the run of failed looks is over."""
        if self.tick_errors and self.broken_alerted:
            _log("看门服务的检查又正常了")
        self.tick_errors, self.broken_alerted = 0, False
        self._clear("broken")

    def tick(self, now: float, wall: "float | None" = None) -> None:
        wall = time.time() if wall is None else wall
        # SM_SHUTTINGDOWN asks about this service's own session 0, which is not the one
        # that ends first; the preshutdown flag and the relay's marker cover the rest.
        # Returning here also keeps starts at a shutdown or logoff out of the loop count.
        if self.shutting_down or win32api.GetSystemMetrics(SM_SHUTTINGDOWN) or session_ending(wall):
            return
        if main_running():
            if self.alerted:
                _log("主程序又跑起来了")     # the group hears only what needs a person (CLAUDE.md)
            self.fails, self.alerted = 0, False
            self.nobody_since, self.nobody_alerted = None, False
            # A crash-loop push keeps its count: that stretch has the relay up in between.
            self._clear("down", "nobody")
            return
        # None = the session could not be asked: not "nobody" (no 「没人登录」, and the relay
        # is still started; a start that keeps failing then says so as 「中继停了」).
        if someone_logged_on() is False and not _test_no_logon():
            self.nobody_since = self.nobody_since or now
            if now - self.nobody_since >= NOBODY_LIMIT_S and not self.nobody_alerted:
                self.nobody_alerted = self.deliver("nobody", ALERT_NOBODY, now)
            return
        self.nobody_since = None
        self._clear("nobody")
        ok = start_main()
        if self.fails == 0:
            self.streak_wall = wall
        self.fails += 1
        self.starts = [st for st in self.starts if now - st[0] < LOOP_WINDOW_S] + [(now, wall)]
        if len(self.starts) < LOOP_STARTS:
            self._clear("loop")             # that crash loop is over
        _log(f"主程序不在，跑了一次计划任务（{'成功' if ok else '失败'}），连续第 {self.fails} 次，"
             f"{LOOP_WINDOW_S // 60} 分钟内第 {len(self.starts)} 次")
        # The relay may have died up to CHECK_S before the look that found it gone.
        if self.fails >= FAIL_LIMIT and not self.alerted:
            self.alerted = self.deliver(
                "down", with_reason(ALERT_DOWN.format(n=self.fails, s=CHECK_S), self.streak_wall - CHECK_S), now)
        elif (not self.alerted and len(self.starts) >= LOOP_STARTS
              and (self.loop_alerted_at is None or now - self.loop_alerted_at >= LOOP_QUIET_S)):
            if self.deliver("loop", with_reason(ALERT_CRASHLOOP.format(n=len(self.starts), m=LOOP_WINDOW_S // 60),
                                                self.starts[0][1] - CHECK_S), now):
                self.loop_alerted_at = now


class WatchdogService(win32serviceutil.ServiceFramework):
    _svc_name_ = NAME
    _svc_display_name_ = "Ark Relay watchdog"
    _svc_description_ = "Starts the Ark Relay main program again when it is not running."

    def __init__(self, args) -> None:
        super().__init__(args)
        self.stop_event = win32event.CreateEvent(None, 1, 0, None)
        self.watch = Watch()

    def GetAcceptedControls(self) -> int:  # noqa: N802 - pywin32 hook
        """STOP and SHUTDOWN as pywin32 works them out, plus PRESHUTDOWN (module docstring)."""
        return super().GetAcceptedControls() | win32service.SERVICE_ACCEPT_PRESHUTDOWN

    def SvcOtherEx(self, control, event_type, data):  # noqa: N802 - pywin32 hook
        if control != win32service.SERVICE_CONTROL_PRESHUTDOWN:
            return super().SvcOtherEx(control, event_type, data)
        # A control handler returns at once (learn.microsoft.com, "Service Control
        # Handler Function"): the push runs in SvcDoRun's thread once the loop ends.
        self.watch.shutting_down = True
        self.ReportServiceStatus(win32service.SERVICE_STOP_PENDING, waitHint=PRESHUTDOWN_MS)
        win32event.SetEvent(self.stop_event)
        return None

    def SvcStop(self) -> None:  # noqa: N802 - name required by the framework
        self.ReportServiceStatus(win32service.SERVICE_STOP_PENDING)
        win32event.SetEvent(self.stop_event)

    def SvcShutdown(self) -> None:  # noqa: N802 - Windows is going down: just stop
        self.SvcStop()

    def SvcDoRun(self) -> None:  # noqa: N802
        servicemanager.LogMsg(servicemanager.EVENTLOG_INFORMATION_TYPE,
                              servicemanager.PYS_SERVICE_STARTED, (self._svc_name_, ""))
        _log("看门服务启动")
        while win32event.WaitForSingleObject(self.stop_event, CHECK_S * 1000) == win32event.WAIT_TIMEOUT:
            now = time.monotonic()
            try:
                self.watch.tick(now)
            except Exception as exc:  # noqa: BLE001 - the watchdog itself must keep going
                try:
                    self.watch.tick_failed(now, exc)
                except Exception as exc2:  # noqa: BLE001 - nor stop on its own report
                    _log(f"检查出错，报的时候又出错：{exc!r} / {exc2!r}")
            else:
                self.watch.tick_ok()
        if self.watch.shutting_down:
            try:
                _log(f"Windows 关机，停止前那份状态：{last_push()}")
            except Exception as exc:  # noqa: BLE001 - shutdown goes on regardless
                _log(f"Windows 关机，停止前那份状态出错：{exc!r}")
        _log("看门服务停止")


def install() -> None:
    """Register with pythonservice.exe next to this Python (packaging/build.py puts it there)."""
    exe = Path(sys.executable).with_name("pythonservice.exe")
    args = (win32serviceutil.GetServiceClassString(WatchdogService), NAME)
    kwargs = dict(startType=win32service.SERVICE_AUTO_START, exeName=str(exe),
                  displayName=WatchdogService._svc_display_name_,
                  description=WatchdogService._svc_description_)
    try:
        win32serviceutil.InstallService(*args, **kwargs)
    except pywintypes.error as exc:
        if exc.winerror != 1073:        # ERROR_SERVICE_EXISTS: an upgrade, update it
            raise
        win32serviceutil.ChangeServiceConfig(*args, **kwargs)
    try:
        set_preshutdown_timeout()
    except Exception as exc:  # noqa: BLE001 - the default 10 s still sends most pushes: never fail the install
        print("preshutdown timeout not set:", exc)


def set_preshutdown_timeout(ms: int = PRESHUTDOWN_MS) -> None:
    """Give the shutdown push its time: SERVICE_CONFIG_PRESHUTDOWN_INFO (ChangeServiceConfig2;
    learn.microsoft.com, SERVICE_PRESHUTDOWN_INFO - the SCM waits for the service to stop
    or this much, whichever comes first, so a stuck push never holds shutdown longer)."""
    scm = win32service.OpenSCManager(None, None, win32service.SC_MANAGER_CONNECT)
    try:
        svc = win32service.OpenService(scm, NAME, win32service.SERVICE_CHANGE_CONFIG)
        try:
            win32service.ChangeServiceConfig2(svc, win32service.SERVICE_CONFIG_PRESHUTDOWN_INFO, ms)
        finally:
            win32service.CloseServiceHandle(svc)
    finally:
        win32service.CloseServiceHandle(scm)


if __name__ == "__main__":
    if len(sys.argv) == 1:
        servicemanager.Initialize()
        servicemanager.PrepareToHostSingle(WatchdogService)
        servicemanager.StartServiceCtrlDispatcher()
    elif sys.argv[1] == "install":
        install()
    else:
        win32serviceutil.HandleCommandLine(WatchdogService)
