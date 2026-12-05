"""The steps the installer and the uninstaller run, in order, in one readable place.

    python.exe switch.py install [--skip-handover]   from the installer, after the files
    python.exe switch.py uninstall                   from the uninstaller, before the files go
    python.exe switch.py stop                        from the installer, before it replaces files;
                                                     by hand, to keep the relay down (docs/OPERATIONS.md)
    python.exe switch.py start                       by hand: the way back after `stop` (watchdog, task)
    python.exe switch.py revert                      by hand: says the way back is `launch.py
                                                     rollback` (exit 6); changes nothing
    python.exe switch.py resume [--current=<name>]   from the installer, when it ends between
                                                     `stop` and `install` (cancelled, a file
                                                     that could not be copied)

The rule for all of them: whichever step fails, the machine is left with a relay that
runs.

install: hand AUTO-MAS its jobs
(relay/handover/automas_handover.py: plan must pass, then apply) -> register the logon task -> register and start the watchdog
-> start the relay (with someone at the console: running within 60 s and still 15 s
later, else a failure; nobody there: the watchdog starts it at logon). If any step
fails, the same new relay is switched back on as it is (watchdog and
task enabled and started; the watchdog keeps retrying it and alerts), AUTO-MAS's
settings stay handed over, and the way back to the version before is `launch.py
rollback`. Exit code 1, and the installer exits non-zero too and says so (since
e1033fb1; before, this switched the old relay back on).
--skip-handover is for a machine without AUTO-MAS (the cloud test).

The old relay (service ark-relay) was retired on 2026-10-11 (by the one-off retire_legacy.py,
removed from the repository 2026-11-17; git show 1c8b5828:scripts/windows/retire_legacy.py;
BOARD DECISIONS 【现状 10-12】), so nothing here switches it on or off or checks for it
any more (its service checked gone on the machine 2026-12-05).

revert: there is no old relay to go back to: nothing changes, exit 6, and it says the way
back is the previous version folder (`launch.py rollback`).

resume: an upgrade ran `stop` and then ended before `install` - he pressed Cancel, or a
file could not be replaced and Setup rolled back. Nothing else would start the relay
before his next logon, so the version that ran before is started again: current.txt goes
back to --current (the name the installer read before `stop`) when it names something
else and that folder is complete, then the watchdog and the task start as at the end of
an install.

uninstall: removes everything - the new relay and what the old relay left
(legacy.py remove, relay/handover/legacy-items.json); only his data
(C:\\ProgramData\\ark-relay: .env, state, logs) and his settings backups stay.
First the watchdog and the relay stop and AUTO-MAS's settings are put back - with the old
relay retired, all but the jobs it did (handover steps 13, 10a, 10b), which then stay with
AUTO-MAS (_handover_rollback). If that cannot be done (AUTO-MAS busy or not answering), nothing is removed: the relay is started
again, exit code 3, and the uninstaller stops before deleting anything and says why.
If the watchdog or the relay does not stop, nothing is removed either: exit code 4, and the
uninstaller starts the relay again and stops before deleting anything.
After that point each removal step runs on its own: one that fails (or raises) does not
stop the rest. Exit 7 = everything else removed; the steps that failed are in switch.log
and in UNINSTALL_LEFT, which the uninstaller shows, then it goes on deleting the files.

Every step's exit code is checked (2026-12-05 wave2 P0-9): stop, start, resume and the
switch back on after a failed install say 0 only when each of their steps did; a step
that failed is named in switch.log and the code is non-zero.
"""
from __future__ import annotations

import fnmatch
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

# The embedded runtime has a ._pth file, which turns on isolated mode
# (docs.python.org/3/library/sys_path_init.html); -I implies -P, "don't prepend the
# script's directory" (docs.python.org/3/using/cmdline.html). legacy.py sits next to
# this file. Cloud run 38090475340 exited 1 here before writing a log.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import legacy

APP = Path(__file__).resolve().parent
PY = APP / "runtime" / "python" / "python.exe"
PYW = APP / "runtime" / "python" / "pythonw.exe"
TASK_PATH, TASK_NAME = "\\ArkRelay\\", "main"
WATCHDOG = "ArkRelayWatchdog"
HANDOVER = APP / "handover" / "automas_handover.py"
STATE = legacy.DATA / "state"
MUTEX = "Global\\ArkRelayMain"     # held by relay/app_main.py while it runs
START_WAIT_S = 60
STEADY_S = 15        # still running this long after its mutex showed = it stayed up
# The watchdog has to reach RUNNING; each start is given this long (the SCM's own start
# timeout is 30 s by default) and is tried this many times.
WATCHDOG_WAIT_S = 45
WATCHDOG_TRIES = 3
# "Stopped on purpose": the relay starts a stopped watchdog again (relay/watchdog_guard.py
# MARKER) unless this file was written since the last boot. Written before every stop
# here, deleted by every start.
WATCHDOG_MARKER = legacy.DATA / "watchdog-stopped.txt"
# An update's restart helper (pkg_layout.restart_soon: pythonw.exe launch.py relaunch);
# the same match as scripts/mac/estop.sh, in PowerShell -like wildcards.
HELPER_LIKE = "*launch.py*relaunch*"
# The removal steps of an uninstall that failed, one per line (UTF-8), for the
# uninstaller's message box (ark-relay.iss reads it after exit 7).
UNINSTALL_LEFT = legacy.DATA / "uninstall-left.txt"
UNINSTALL_PARTIAL = 7
UNINSTALL_NOT_STOPPED = 4


def run(*cmd: "str | Path", timeout: float = 60.0) -> int:
    """运行子命令并打印退出码与输出（补齐 timeout 防挂死；Windows 控制台输出用 oem 解码）。"""
    argv = [str(c) for c in cmd]
    try:
        r = subprocess.run(argv, capture_output=True, text=True,
                           encoding="oem", errors="replace", timeout=timeout,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired:
        print(" ".join(argv), f"-> TIMEOUT ({timeout:.0f}s)")
        return 124
    except OSError as exc:
        print(" ".join(argv), f"-> OSERROR ({exc})")
        return 1
    print(" ".join(argv), "->", r.returncode)
    for out in (r.stdout, r.stderr):
        if out.strip():
            print(out.rstrip())
    return r.returncode


def _console_session_user() -> str:
    """The user logged on at the console, '' when nobody is."""
    import win32ts  # noqa: PLC0415
    sid = win32ts.WTSGetActiveConsoleSessionId()
    if sid == 0xFFFFFFFF:
        return ""
    name = win32ts.WTSQuerySessionInformation(None, sid, win32ts.WTSUserName)
    if not name:
        return ""
    domain = win32ts.WTSQuerySessionInformation(None, sid, win32ts.WTSDomainName)
    return f"{domain}\\{name}" if domain else name


def main_running() -> bool:
    """The relay's mutex exists. Access denied means it exists, held by the elevated
    relay (the phone page's and the watchdog's rule)."""
    import pywintypes  # noqa: PLC0415
    import win32api  # noqa: PLC0415
    import win32event  # noqa: PLC0415
    try:
        win32api.CloseHandle(win32event.OpenMutex(0x00100000, False, MUTEX))  # SYNCHRONIZE
        return True
    except pywintypes.error as exc:
        return exc.winerror == 5


def console_user(setup_user: str) -> str:
    """Whoever is logged on at the machine's console; else the user who ran Setup.

    {username} in the installer is the account Setup runs as, which is a different
    admin when Setup was elevated with someone else's credentials; the relay has to
    start in the session at the screen, where the games are."""
    try:
        user = _console_session_user()
        if user:
            return user
    except Exception as e:  # noqa: BLE001 - no console session is a normal case
        print("console user unknown:", e)
    return setup_user


# PowerShell 7 默认安装路径（零 PowerShell 5.1 回退）
_PWSH7_DEFAULT = Path(r"C:\Program Files\PowerShell\7\pwsh.exe")


def _resolve_pwsh() -> str:
    """动态从 Windows 注册表解析本机已装最高版本 PowerShell 7（pwsh.exe），严禁回退 PowerShell 5.1。"""
    if sys.platform == "win32":
        try:
            import winreg  # noqa: PLC0415 - 仅在 Windows 上存在

            best: tuple[tuple[int, ...], str] | None = None
            root = r"SOFTWARE\Microsoft\PowerShellCore\InstalledVersions"
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, root) as key:
                idx = 0
                while True:
                    try:
                        sub = winreg.EnumKey(key, idx)
                    except OSError:
                        break
                    idx += 1
                    try:
                        with winreg.OpenKey(key, sub) as sk:
                            ver_s, _ = winreg.QueryValueEx(sk, "SemanticVersion")
                            inst, _ = winreg.QueryValueEx(sk, "InstallDir")
                    except OSError:
                        continue
                    cand = Path(str(inst)) / "pwsh.exe"
                    if cand.is_file():
                        nums = tuple(int(x) for x in re.findall(r"\d+", str(ver_s))) or (0,)
                        if best is None or nums > best[0]:
                            best = (nums, str(cand))
            if best is not None:
                return best[1]
        except OSError:
            pass
    if _PWSH7_DEFAULT.is_file():
        return str(_PWSH7_DEFAULT)
    found = shutil.which("pwsh")
    return found or str(_PWSH7_DEFAULT)


def register_task(user: str) -> int:
    """注册开机登录后以最高权限在交互会话启动中继的计划任务（仅调动态最新 pwsh 7，禁 5.1）。"""
    ps = (f"$a=New-ScheduledTaskAction -Execute '{PYW}' -Argument '\"{APP / 'launch.py'}\"';"
          f"$t=New-ScheduledTaskTrigger -AtLogOn -User '{user}';"
          f"$p=New-ScheduledTaskPrincipal -UserId '{user}' -LogonType Interactive -RunLevel Highest;"
          "$s=New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) "
          "-AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew "
          "-Priority 4;"
          f"Register-ScheduledTask -TaskPath '{TASK_PATH}' -TaskName '{TASK_NAME}' "
          "-Action $a -Trigger $t -Principal $p -Settings $s -Force | Out-Null")
    return run(_resolve_pwsh(), "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps)


def _mark_watchdog_stopped(on: bool) -> int:
    """Write (on) or delete the watchdog stop marker. 0 = done, 1 = not (said why)."""
    try:
        if on:
            WATCHDOG_MARKER.parent.mkdir(parents=True, exist_ok=True)
            WATCHDOG_MARKER.write_text(time.strftime("%Y-%m-%d %H:%M:%S switch.py\n"), encoding="utf-8")
        else:
            WATCHDOG_MARKER.unlink(missing_ok=True)
    except OSError as exc:
        print("watchdog marker not", "written:" if on else "deleted:", exc)
        return 1
    return 0


# QueryServiceStatus's error for a service that is not installed (ERROR_SERVICE_DOES_NOT_EXIST).
_NO_SUCH_SERVICE = 1060


def stop_watchdog() -> int:
    """`sc stop` returns at once; wait until the service has really stopped, so its
    pythonservice.exe no longer holds the runtime's DLLs the installer is replacing.
    The marker goes first, so the relay (still running until launch.py stop) does not
    start the watchdog again meanwhile; should it be running again anyway, stop it again.

    0 = stopped (or not installed). 1 = still not stopped after 30 s, its state could not
    be read (any error but not-installed), or the marker could not be written (the relay
    could start the watchdog again)."""
    import pywintypes  # noqa: PLC0415
    import win32service  # noqa: PLC0415
    import win32serviceutil  # noqa: PLC0415
    marker_rc = _mark_watchdog_stopped(True)
    run("sc.exe", "stop", WATCHDOG)
    for _ in range(30):
        try:
            state = win32serviceutil.QueryServiceStatus(WATCHDOG)[1]
        except pywintypes.error as exc:
            if getattr(exc, "winerror", None) == _NO_SUCH_SERVICE:
                return marker_rc     # not installed
            print(f"watchdog state unknown ({exc}): not counted as stopped")
            return 1
        if state == win32service.SERVICE_STOPPED:
            return marker_rc
        if state == win32service.SERVICE_RUNNING:
            run("sc.exe", "stop", WATCHDOG)
        time.sleep(1)
    print("watchdog still not stopped after 30 s")
    return 1


def start_watchdog() -> int:
    """Start the watchdog and wait until it is RUNNING; 0 = it is.

    `sc start` returns while the service is still START_PENDING, and one that ends during
    its start is not brought back by its failure actions: cloud run 38095391114, first
    switch-over, START_PENDING, then STOPPED without its 「看门服务启动」 line, still
    stopped 30 s later (the next two installs started it at once). So each start is
    watched, and a start that ends stopped is tried again."""
    import pywintypes  # noqa: PLC0415
    import win32service  # noqa: PLC0415
    import win32serviceutil  # noqa: PLC0415
    state = None
    _mark_watchdog_stopped(False)
    for attempt in range(1, WATCHDOG_TRIES + 1):
        run("sc.exe", "start", WATCHDOG)      # 1056: already started or starting
        deadline = time.monotonic() + WATCHDOG_WAIT_S
        while time.monotonic() < deadline:
            try:
                state = win32serviceutil.QueryServiceStatus(WATCHDOG)[1]
            except pywintypes.error as exc:
                print("watchdog status unknown:", exc)
                return 1
            if state == win32service.SERVICE_RUNNING:
                if attempt > 1:
                    print(f"watchdog running (start attempt {attempt})")
                return 0
            if state == win32service.SERVICE_STOPPED:
                break
            time.sleep(1)
        print(f"watchdog not running after start attempt {attempt} (state {state})")
    return 1


def _bind_win32_proc_apis(k32, ntdll=None) -> None:
    """显式声明 64 位安全 Win32 ctypes 原型（防止默认 32 位 c_int 截断 HANDLE 或漏判 INVALID_HANDLE_VALUE）。"""
    import ctypes  # noqa: PLC0415
    from ctypes import wintypes  # noqa: PLC0415

    k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    k32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
    k32.Process32FirstW.restype = wintypes.BOOL
    k32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
    k32.Process32NextW.restype = wintypes.BOOL
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    k32.TerminateProcess.restype = wintypes.BOOL
    k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    k32.WaitForSingleObject.restype = wintypes.DWORD
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL
    if ntdll is not None:
        ntdll.NtQueryInformationProcess.argtypes = [
            wintypes.HANDLE, wintypes.ULONG, ctypes.c_void_p, wintypes.ULONG, ctypes.POINTER(wintypes.ULONG),
        ]
        ntdll.NtQueryInformationProcess.restype = ctypes.c_long


def _iter_relaunch_helpers_ctypes() -> "list[int] | None":
    """标准库 Win32 ctypes 兜底：无 psutil 时通过 Toolhelp32 + NtQueryInformationProcess 查 pythonw.exe 助手 PID；失败返回 None。"""
    if os.name != "nt":
        return []
    import ctypes  # noqa: PLC0415
    from ctypes import wintypes  # noqa: PLC0415

    class _PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_void_p),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    class _UNICODE_STRING(ctypes.Structure):
        _fields_ = [
            ("Length", wintypes.USHORT),
            ("MaximumLength", wintypes.USHORT),
            ("Buffer", ctypes.c_void_p),
        ]

    try:
        k32 = ctypes.windll.kernel32
        ntdll = ctypes.windll.ntdll
        _bind_win32_proc_apis(k32, ntdll)
        snap = k32.CreateToolhelp32Snapshot(0x00000002, 0)
        if not snap or snap == wintypes.HANDLE(-1).value:
            return None
        found: list[int] = []
        try:
            pe = _PROCESSENTRY32W()
            pe.dwSize = ctypes.sizeof(pe)
            if not k32.Process32FirstW(snap, ctypes.byref(pe)):
                return None
            while True:
                if pe.szExeFile.lower() == "pythonw.exe":
                    pid = int(pe.th32ProcessID)
                    h = k32.OpenProcess(0x1000, False, pid)
                    if h:
                        try:
                            ret_len = wintypes.ULONG(0)
                            ntdll.NtQueryInformationProcess(h, 60, None, 0, ctypes.byref(ret_len))
                            if ret_len.value > 0:
                                buf = ctypes.create_string_buffer(ret_len.value)
                                if ntdll.NtQueryInformationProcess(h, 60, buf, ret_len.value, ctypes.byref(ret_len)) == 0:
                                    us = _UNICODE_STRING.from_buffer(buf)
                                    cmdline = ctypes.wstring_at(us.Buffer, us.Length // 2) if us.Buffer and us.Length else ""
                                    if fnmatch.fnmatchcase(cmdline.lower(), HELPER_LIKE.lower()):
                                        found.append(pid)
                        finally:
                            k32.CloseHandle(h)
                if not k32.Process32NextW(snap, ctypes.byref(pe)):
                    break
        finally:
            k32.CloseHandle(snap)
        return found
    except Exception:  # noqa: BLE001 - Win32 枚举异常返回 None
        return None


def _terminate_pid_ctypes(pid: int) -> bool:
    """标准库 Win32 ctypes 兜底：无 psutil 时按 PID 直接调用 TerminateProcess。"""
    if os.name != "nt":
        return False
    import ctypes  # noqa: PLC0415
    k32 = ctypes.windll.kernel32
    _bind_win32_proc_apis(k32)
    h = k32.OpenProcess(0x0001 | 0x00100000, False, int(pid))
    if not h:
        return False
    try:
        if not k32.TerminateProcess(h, 1):
            return False
        k32.WaitForSingleObject(h, 5000)
        return True
    finally:
        k32.CloseHandle(h)


def end_relaunch_helpers() -> int:
    """结束所有残留的更新重启助手（pythonw.exe launch.py relaunch），优先走 psutil，无 psutil 时回退标准库 ctypes。"""
    pattern = HELPER_LIKE.lower()
    try:
        import psutil  # noqa: PLC0415
    except ImportError:
        pids = _iter_relaunch_helpers_ctypes()
        if pids is None:
            print("end_relaunch_helpers ctypes scan error")
            return 1
        for pid in pids:
            if _terminate_pid_ctypes(pid):
                print(f"helper ended: {pid}")
        return 0

    targets = []
    try:
        for proc in psutil.process_iter(attrs=("pid", "name", "cmdline")):
            try:
                info = proc.info
                if str(info.get("name") or "").lower() != "pythonw.exe":
                    continue
                cmdline = " ".join(str(x) for x in (info.get("cmdline") or ()))
                if fnmatch.fnmatchcase(cmdline.lower(), pattern):
                    targets.append(proc)
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                continue
    except Exception as exc:  # noqa: BLE001
        print(f"end_relaunch_helpers scan error: {exc}")
        return 1

    for proc in targets:
        try:
            proc.terminate()
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue
    if targets:
        _gone, alive = psutil.wait_procs(targets, timeout=3.0)
        for proc in alive:
            try:
                proc.kill()
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                continue
        if alive:
            psutil.wait_procs(alive, timeout=2.0)
        for proc in targets:
            print(f"helper ended: {proc.pid}")
    return 0


def _failed(rcs: "dict[str, int]") -> "list[str]":
    """The names of the steps in `rcs` ({name: exit code}) that did not give 0."""
    return [f"{name} (exit {rc})" for name, rc in rcs.items() if rc != 0]


def stop() -> int:
    """Watchdog first (it would start the relay again), then any update restart helper
    (likewise), then the relay; all waited for. Each is tried whatever the one before did.
    0 = all three stopped; else the relay's own code when it did not stop, or 1."""
    rcs = {"watchdog": stop_watchdog(), "update helpers": end_relaunch_helpers()}
    rcs["relay"] = run(PY, APP / "launch.py", "stop")
    bad = _failed(rcs)
    if not bad:
        return 0
    print("stop: not stopped:", ", ".join(bad))
    return rcs["relay"] or 1


def start() -> int:
    """Start the watchdog (which deletes the stop marker) and run the logon task: the way
    back after `stop` when no switch-over follows. The task runs even when the watchdog
    did not come up: the relay's guard starts it then (relay/watchdog_guard.py), the
    marker being gone. 0 = the watchdog is running and the task was run."""
    rcs = {"watchdog": start_watchdog(),
           "logon task": run("schtasks.exe", "/run", "/tn", TASK_PATH + TASK_NAME)}
    bad = _failed(rcs)
    if bad:
        print("start: not started:", ", ".join(bad))
        return 1
    return 0


def _restore_current(name: str) -> int:
    """current.txt back to `name`, the version folder in use before the upgrade.

    Setup's rollback deletes only the files that did not exist before; a file it had
    already replaced keeps the new content (Inno Setup, Setup.UninstallLog.pas: rollback
    skips utDeleteFile records flagged utDeleteFile_ExistedBeforeInstall, and nothing
    restores them). So a cancel after current.txt was copied leaves it naming the new
    version, whose folder the rollback may have removed. Written as
    relay/pkg_layout._set_current does (that module lives in the version folders).

    0 = current.txt names `name` (or there is no name to go back to). 1 = it could not be
    put back: the previous folder is not complete, or current.txt could not be written."""
    path = APP / "current.txt"
    try:
        now = path.read_text(encoding="ascii").strip()
    except FileNotFoundError:
        now = ""
    except (OSError, ValueError) as exc:
        print(f"current.txt unreadable ({type(exc).__name__}: {exc}): written again")
        now = "(unreadable)"
    if not name or now == name:
        print(f"current.txt: {now or '(none)'}, unchanged")
        return 0
    if not (APP / "versions" / name / "app_main.py").is_file():
        print(f"current.txt left on {now or '(none)'}: the previous version {name} is not complete")
        return 1
    try:
        tmp = APP / "current.txt.tmp"
        tmp.write_text(name + "\n", encoding="ascii")
        os.replace(tmp, path)
    except OSError as exc:
        print("current.txt not written:", exc)
        return 1
    print(f"current.txt: {now or '(none)'} -> {name} (in use before the upgrade)")
    return 0


def resume(current: str) -> int:
    """After `stop`, Setup ended without `install`: start the version that ran before.
    Started even when current.txt could not be put back (a relay that runs, whichever
    version, beats none until his next logon), and then the code says so.
    0 = current.txt put back and its watchdog and task started."""
    rc_current = _restore_current(current)
    rc_start = start()
    if rc_current:
        print("resume: current.txt not put back on", current, "- started what it names")
    return 1 if (rc_current or rc_start) else 0


def _handover_rollback() -> int:
    """Put back the AUTO-MAS settings the handover changed. 0 = done or nothing to do.
    With the old relay retired, the jobs it did (handover steps 13, 10a, 10b) stay with
    AUTO-MAS: nobody else would run annihilation or update the clients (uninstall is the
    one caller that gets here then; revert and a failed install stop earlier)."""
    if not (STATE / "automas-handover.json").exists():
        return 0
    rc = run(PY, HANDOVER, "rollback", "--state-dir", STATE, "--old-relay-gone")
    if rc != 0:
        print("AUTO-MAS settings NOT put back (exit %d): state/automas-handover.json still "
              "holds the old values; run `switch.py uninstall` again once AUTO-MAS is idle" % rc)
    return rc


def _switch_on_new() -> int:
    """Switch the new relay on as it is: each step tried whatever the one before did.
    0 = all four did."""
    rcs = {"watchdog auto start": run("sc.exe", "config", WATCHDOG, "start=", "auto"),
           "logon task enable": run("schtasks.exe", "/change", "/tn", TASK_PATH + TASK_NAME, "/enable"),
           "watchdog start": start_watchdog(),
           "logon task run": run("schtasks.exe", "/run", "/tn", TASK_PATH + TASK_NAME)}
    bad = _failed(rcs)
    if bad:
        print("switching the relay back on: not done:", ", ".join(bad))
        return 1
    return 0


def revert() -> int:
    """By hand. Once it switched back to the old relay; that relay is retired, so nothing
    changes: 6, and the way back named is the previous version folder."""
    print("没有退回：老中继已经撤掉了，没有老中继可以退。新中继照常在跑，什么都没改。"
          "要退回请用新版的上一个版本："
          f'"{PY}" "{APP / "launch.py"}" rollback')
    return 6


def _switch_back_on_after_failed_install() -> int:
    """The switch-over failed part way: there is no old relay to switch on, so the new
    one is switched on again as it is (the watchdog retries it and alerts), AUTO-MAS's
    settings stay handed over, and the way back is the previous version folder.
    0 = switched back on (the install still failed: its caller returns 1)."""
    print("no old relay to go back to (retired): the new relay is switched on again as it "
          f'is; the way back to the version before is "{PY}" "{APP / "launch.py"}" rollback')
    return _switch_on_new()


def install(user: str, skip_handover: bool) -> int:
    user = console_user(user)
    print("task user:", user)
    # An upgrade over an earlier install: the handover is done and its backup holds the
    # settings from before the first one; doing it again could only change more.
    if (STATE / "automas-handover.json").exists():
        print("AUTO-MAS handover already done (state/automas-handover.json): skipped")
        skip_handover = True
    if not skip_handover:
        if run(PY, HANDOVER, "plan", "--state-dir", STATE) != 0 or \
                run(PY, HANDOVER, "apply", "--state-dir", STATE) != 0:
            print("AUTO-MAS handover failed: the new relay is switched on again as it is")
            _switch_back_on_after_failed_install()
            return 1
    steps = [
        lambda: register_task(user),
        lambda: run(PY, APP / "watchdog" / "ark_watchdog.py", "install"),
        lambda: run("sc.exe", "config", WATCHDOG, "start=", "auto"),
        lambda: run("sc.exe", "failure", WATCHDOG, "reset=", "60",
                    "actions=", "restart/3000/restart/3000/restart/3000"),
        start_watchdog,
    ]
    for step in steps:
        if step() != 0:
            print("switch-over failed after the handover: the new relay is switched on again as it is")
            _switch_back_on_after_failed_install()
            return 1
    # The task runs only in the user's logon session. Nobody at the console yet (Setup
    # over RDP, a fresh boot, the cloud test) is a normal state: the watchdog runs the
    # task once someone logs on. With someone there, the new relay must really come
    # up (its mutex), or the installer says so - a machine without a working relay
    # would otherwise wait for the watchdog's third failed start to say so.
    try:
        at_console = _console_session_user()
    except Exception as e:  # noqa: BLE001
        print("console user unknown:", e)
        at_console = ""
    started = run("schtasks.exe", "/run", "/tn", TASK_PATH + TASK_NAME) == 0
    if not at_console:
        print("nobody logged on at the console: the watchdog starts the relay at logon")
        return 0
    # A relay that dies during its boot holds the mutex for a moment too, so it has to be
    # there again STEADY_S later. Gone by then is not final at once: a first boot that
    # updates itself exits and comes back through the task (pkg_layout.restart_soon).
    deadline = time.monotonic() + START_WAIT_S
    while time.monotonic() < deadline:
        if main_running():
            time.sleep(STEADY_S)
            if main_running():
                print(f"relay running, still up {STEADY_S} s later")
                return 0
            print(f"relay came up and was gone again within {STEADY_S} s")
        time.sleep(2)
    print(f"relay not running steadily {START_WAIT_S} s after the start (schtasks /run "
          f"{'ok' if started else 'failed'}, {at_console} at the console): switched on "
          "again as it is; the way back to the version before is launch.py rollback")
    _switch_back_on_after_failed_install()
    return 1


def _remove_state_links() -> "list[str]":
    """The version folders' state junctions; the link only, never the data it points to."""
    failed = []
    for v in (APP / "versions").iterdir() if (APP / "versions").is_dir() else []:
        link = v / "state"
        try:
            if os.path.isjunction(link) or link.is_symlink():
                os.rmdir(link)
        except OSError as exc:
            failed.append(f"{link}: {exc}")
    return failed


def uninstall() -> int:
    """0 = everything removed; 3 = AUTO-MAS not put back, nothing removed, the relay
    started again; 4 = the watchdog or the relay did not stop, nothing removed (the
    uninstaller starts it again); 7 = removed except the steps listed in UNINSTALL_LEFT."""
    try:
        UNINSTALL_LEFT.unlink(missing_ok=True)
    except OSError as exc:
        print("uninstall-left.txt:", exc)
    if (rc := stop()) != 0:
        # Deleting files under a running watchdog or relay half-removes them (locked
        # files) and the watchdog starts what is left: remove nothing.
        print(f"uninstall: the relay did not stop (exit {rc}): nothing removed")
        return UNINSTALL_NOT_STOPPED
    if _handover_rollback() != 0:
        # Removing now would leave AUTO-MAS with the handover's settings and nobody
        # holding the old ones: keep everything, start the relay again, say so.
        start()
        return 3
    # From here the relay is down for good and AUTO-MAS is as before: every step is
    # tried, whatever an earlier one did.
    left: "list[str]" = []

    def step(name: str, fn) -> None:
        try:
            out = fn()
        except Exception as exc:  # noqa: BLE001 - one failed step must not stop the rest
            left.append(f"{name}: {type(exc).__name__}: {exc}")
            return
        if isinstance(out, list):
            left.extend(f"{name}: {x}" for x in out)
        elif out is False:
            left.append(f"{name}: not done")
        elif isinstance(out, int) and not isinstance(out, bool) and out != 0:
            left.append(f"{name}: exit {out}")

    step("state links", _remove_state_links)
    step("watchdog service ArkRelayWatchdog", lambda: run(PY, APP / "watchdog" / "ark_watchdog.py", "remove"))
    step("watchdog stop marker", lambda: _mark_watchdog_stopped(False))   # no watchdog left to keep down
    step(f"task {TASK_PATH}{TASK_NAME}",
         lambda: run("schtasks.exe", "/delete", "/tn", TASK_PATH + TASK_NAME, "/f"))
    step("task folder", delete_task_folder)          # False = still there: listed
    step("old relay leftovers", legacy.remove)
    if not left:
        return 0
    print(f"uninstall: {len(left)} step(s) not done, everything else removed:")
    for line in left:
        print("  not removed:", line)
    try:
        UNINSTALL_LEFT.parent.mkdir(parents=True, exist_ok=True)
        UNINSTALL_LEFT.write_text("\n".join(left) + "\n", encoding="utf-8")
    except OSError as exc:
        print("uninstall-left.txt not written:", exc)
    return UNINSTALL_PARTIAL


def delete_task_folder(connect=None) -> bool:
    """Remove the now empty \\ArkRelay\\ folder in Task Scheduler: `schtasks /delete`
    removes the task and leaves its folder, and schtasks has no verb for folders. The Task
    Scheduler COM API has one (ITaskFolder::DeleteFolder, flags 0; it fails while the
    folder still holds a task, which then stays visible). False = not deleted: listed in
    UNINSTALL_LEFT (exit 7), the other steps still run.
    `connect` returns a connected Schedule.Service (tests pass a fake)."""
    name = TASK_PATH.strip("\\")
    try:
        if connect is None:
            import win32com.client  # noqa: PLC0415 - pywin32 is in the package's runtime

            def connect():
                svc = win32com.client.Dispatch("Schedule.Service")
                svc.Connect()
                return svc
        connect().GetFolder("\\").DeleteFolder(name, 0)
    except Exception as e:  # noqa: BLE001
        print(f"task folder \\{name} not deleted:", e)
        return False
    print(f"task folder \\{name} deleted")
    return True


class _Tee:
    """Everything this script prints also goes to <data>\\switch.log: the installer's
    Exec keeps only the exit code, and the data folder survives an uninstall."""

    def __init__(self, *streams) -> None:
        self.streams = [s for s in streams if s is not None]

    def write(self, text: str) -> int:
        for s in self.streams:
            s.write(text)
            s.flush()
        return len(text)

    def flush(self) -> None:
        for s in self.streams:
            s.flush()


if __name__ == "__main__":
    args = sys.argv[1:]
    try:
        legacy.DATA.mkdir(parents=True, exist_ok=True)
        _log = open(legacy.DATA / "switch.log", "a", encoding="utf-8")
        _log.write(f"\n== {time.strftime('%Y-%m-%d %H:%M:%S')} switch.py {' '.join(args)}\n")
        sys.stdout = _Tee(sys.stdout, _log)
        sys.stderr = _Tee(sys.stderr, _log)
    except OSError:
        pass
    if args[:1] == ["install"]:
        user = next((a.split("=", 1)[1] for a in args if a.startswith("--user=")), "")
        raise SystemExit(install(user, "--skip-handover" in args))
    if args[:1] == ["stop"]:
        raise SystemExit(stop())
    if args[:1] == ["start"]:
        raise SystemExit(start())
    if args[:1] == ["uninstall"]:
        raise SystemExit(uninstall())
    if args[:1] == ["revert"]:
        raise SystemExit(revert())
    if args[:1] == ["resume"]:
        raise SystemExit(resume(next((a.split("=", 1)[1] for a in args
                                      if a.startswith("--current=")), "")))
    print(__doc__)
    raise SystemExit(2)
