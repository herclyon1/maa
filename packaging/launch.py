"""Start the relay from the version folder named in current.txt (the packaged install).

The scheduled task \\ArkRelay\\main runs `runtime\\python\\pythonw.exe launch.py`. This file
sits outside the version folders, so an update or a rollback only has to rewrite
current.txt. The installer writes it, and so does a deploy when it changed
(scripts/mac/lib/deploy-pkg.sh 4.5p, before the restart); the self-update never does.
`launch.py stop` / `launch.py rollback` pass through to app_main.

`launch.py relaunch` (started by pkg_layout.restart_soon, detached) waits until the relay
that started it has exited - its mutex is gone - and runs the task again. It lives here,
not in a version folder, because the folder it would restart into may hold other code.
It gives up, without a start, once the watchdog service it saw running stops:
switch.py stop() (before an upgrade, uninstall and revert) and estop.sh stop the
watchdog first, and a start then would hold the files the installer replaces or leave
a relay running after an uninstall (review round 8 #23). deploy-pkg.sh stops the
watchdog only after its watch, when ark_watchdog.py changed (5.3); before that it
switches current.txt first, then `launch.py stop` and its own task run, so
a helper start there only races that run (the task ignores the second, the mutex lets
one relay through) and either one starts the folder just deployed (review round 9 #26).

A start after a self-update counts itself in the state folder's REASON file (written by the
relay before it switched, relay/ark_relay/features/selfupdate_idle.py): a new version that
has not reached the main loop after MAX_STARTS starts is rolled back here, before it runs
a third time - current.txt back to the version it came from, and the rollback floor
(relay/pkg_layout.py PIN_FILE) on the broken one so the self-update does not install it again.

A start (`launch.py` or `launch.py run`) that dies with a Python error (an import error, a
broken .env, anything before the relay's log is open) leaves its traceback in START_ERROR in the data folder: the task runs
pythonw.exe, which has no console, so the error was printed nowhere and the watchdog's
alarm after 3 failed starts (ALERT_DOWN) said nothing about why. It puts the file's last lines into
that alarm (packaging/watchdog/ark_watchdog.py START_ERROR).
"""
import json
import os
import runpy
import subprocess
import sys
import time
import traceback
from pathlib import Path

APP = Path(__file__).resolve().parent
MUTEX = "Global\\ArkRelayMain"          # relay/app_main.py
MAIN_TASK = "\\ArkRelay\\main"
WATCHDOG = "ArkRelayWatchdog"           # packaging/switch.py, watchdog/ark_watchdog.py
EXIT_WAIT_S = 120                      # app_main's own stop gives up after 15 s, then exits
TASK_UP_S = 10                         # after a /run, how long until the mutex must show
TASK_TRIES = 3
# relay/pkg_layout.py data_root(): the data folder, kept on uninstall.
DATA = Path(os.environ.get("ARK_HOME") or r"C:\ProgramData\ark-relay")
START_ERROR = "start-error.txt"         # packaging/watchdog/ark_watchdog.py reads its tail
START_ERROR_MAX = 32_000                 # characters kept: the newest failures
REASON = "restart-reason.json"          # relay/ark_relay/features/selfupdate_idle.py
PIN_FILE = "rolled-back-from.txt"       # relay/pkg_layout.py
MAX_STARTS = 2                          # a self-updated version gets this many starts to reach the main loop


def _key(name):
    head, _, tail = name.partition("-")
    return (int(head), int(tail or 0)) if (head + tail).isdigit() else (0, 0)


class CodeFolderError(RuntimeError):
    """current.txt does not name a complete version folder."""


def _current_folder():
    """current.txt's folder. Raises CodeFolderError when current.txt cannot be read, is
    empty, or names a folder without app_main.py."""
    try:
        name = (APP / "current.txt").read_text(encoding="ascii").strip()
    except (OSError, ValueError) as exc:
        raise CodeFolderError(f"current.txt 读不出来（{type(exc).__name__}: {exc}）") from exc
    if not name:
        raise CodeFolderError("current.txt 是空的")
    cur = APP / "versions" / name
    if not (cur / "app_main.py").is_file():
        raise CodeFolderError(f"current.txt 指的版本目录 {name} 不完整（没有 app_main.py）")
    return cur


def _code_folder(start: "bool | None" = None):
    """current.txt's folder. `start` defaults to whether this run is a start (no command,
    or `run`).

    A start never runs another folder in its place: CodeFolderError, recorded in
    START_ERROR, so the watchdog's alarm after 3 failed starts says why. Before 12-05 it
    quietly took the newest complete folder, which can be the version a rollback moved
    away from (wave2 P1-18). `stop` / `stop-push` / `rollback` (start=False) only talk
    to the running relay or switch current.txt, and are the way to fix this very state
    (the installer runs `switch.py stop`): they take the newest complete folder, and say
    so on stderr (switch.log for the installer's runs)."""
    if start is None:
        start = sys.argv[1:] in ([], ["run"])
    try:
        return _current_folder()
    except CodeFolderError as exc:
        if start:
            raise CodeFolderError(f"{exc}：不自己换别的版本目录启动，要人到机器上看") from exc
        ok = [p for p in (APP / "versions").iterdir()
              if not p.name.startswith(".") and (p / "app_main.py").is_file()]
        if not ok:
            raise CodeFolderError(f"{exc}，也没有任何完整的版本目录") from exc
        newest = max(ok, key=lambda p: _key(p.name))
        print(f"launch.py: {exc}；这次（不是启动）用最新的完整版本目录 {newest.name}", file=sys.stderr)
        return newest


def _write(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def after_selfupdate(cur: Path, running=None) -> Path:
    """The folder to start. A self-updated `cur` that has not reached the main loop (the
    relay marks REASON ready there) is counted; past MAX_STARTS, and with the folder it
    came from still complete, current.txt goes back to that folder and `cur` gets the
    rollback floor. A start while the relay already runs (the mutex) is not counted: it
    exits at once."""
    reason = cur / "state" / REASON
    try:
        r = json.loads(reason.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return cur
    if r.get("why") != "selfupdate" or r.get("ready") or r.get("to") != cur.name or (running or _main_running)():
        return cur
    r["starts"] = int(r.get("starts") or 0) + 1
    back = APP / "versions" / str(r.get("from") or "")
    if r["starts"] > MAX_STARTS and r.get("from") and (back / "app_main.py").is_file():
        pin = cur / "state" / PIN_FILE
        try:
            floor = int(pin.read_text(encoding="ascii").strip() or 0)
        except (OSError, ValueError):
            floor = 0
        _write(pin, f"{max(_key(cur.name)[0], floor)}\n")
        _write(APP / "current.txt", back.name + "\n")
        r["why"] = "rolled_back"
        cur = back
    _write(reason, json.dumps(r, ensure_ascii=False))
    return cur


def _main_running() -> bool:
    """The relay's mutex exists (access denied: it exists, held by the elevated relay)."""
    import pywintypes  # noqa: PLC0415 - the package's Python has pywin32
    import win32api  # noqa: PLC0415
    import win32event  # noqa: PLC0415
    try:
        win32api.CloseHandle(win32event.OpenMutex(0x00100000, False, MUTEX))  # SYNCHRONIZE
        return True
    except pywintypes.error as exc:
        return exc.winerror == 5


def _run_task() -> None:
    """触发主计划任务拉起中继（带 30 秒超时保护，超时或失败交由 relaunch 重试）。"""
    try:
        subprocess.run(["schtasks.exe", "/run", "/tn", MAIN_TASK], capture_output=True,
                       timeout=30, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError):
        pass


def _watchdog_stopping() -> "bool | None":
    """True: the watchdog is stopped or stopping; False: any other state; None: it is
    not installed (or cannot be asked), which counts as stopped."""
    import pywintypes  # noqa: PLC0415
    import win32service  # noqa: PLC0415
    import win32serviceutil  # noqa: PLC0415
    try:
        state = win32serviceutil.QueryServiceStatus(WATCHDOG)[1]
    except pywintypes.error:
        return None
    return state in (win32service.SERVICE_STOPPED, win32service.SERVICE_STOP_PENDING)


def relaunch(running=_main_running, run_task=_run_task, sleep=time.sleep,
             clock=time.monotonic, watchdog_stopping=_watchdog_stopping) -> int:
    """Wait for the relay to exit, then start it through the task. `schtasks /run` on a
    task whose process still runs is ignored (MultipleInstances IgnoreNew), so the start
    waits for the mutex to go, not for a fixed time, and is tried again if the relay
    does not show. 0 = running again, 1 = the old one never exited, 2 = no start took,
    3 = the watchdog was stopped meanwhile: someone is stopping the relay on purpose.

    Only a change counts: when the watchdog is already down as the helper starts (CI's
    package_smoke stage 4c, a machine in maintenance) the helper is the only thing that
    brings the relay back and it does. Known limits: a stop() that comes while the
    watchdog was already down is not seen; a watchdog that crashes reads as stopped for
    the moment before Windows restarts it, and then it starts the relay itself."""
    watched = watchdog_stopping() is False

    def stopped_since() -> bool:
        return watched and watchdog_stopping() is not False

    deadline = clock() + EXIT_WAIT_S
    while running():
        if stopped_since():
            return 3
        if clock() > deadline:
            return 1
        sleep(0.5)
    for _ in range(TASK_TRIES):
        if stopped_since():
            return 3
        run_task()
        up_by = clock() + TASK_UP_S
        while clock() < up_by:
            if running():
                return 0
            sleep(0.5)
    return 2


def record_start_error(args, folder, text: str, data: "Path | None" = None) -> None:
    """Append one failed start (time, command, version folder, traceback) to START_ERROR
    in `data` (DATA), keeping the last START_ERROR_MAX characters. Never raises: the
    error itself goes on."""
    data = data or DATA
    entry = (f"{time.strftime('%Y-%m-%d %H:%M:%S')} launch.py {' '.join(args) or 'run'} "
             f"({folder or 'no version folder'}):\n{text.rstrip()}\n")
    path = data / START_ERROR
    try:
        data.mkdir(parents=True, exist_ok=True)
        old = path.read_text(encoding="utf-8", errors="replace") if path.exists() else ""
        path.write_text((old + entry)[-START_ERROR_MAX:], encoding="utf-8")
    except OSError:
        pass


def main() -> None:
    if sys.argv[1:2] == ["relaunch"]:
        raise SystemExit(relaunch())
    args, code = sys.argv[1:], None
    try:
        code = _code_folder()
        if args in ([], ["run"]):
            try:
                code = after_selfupdate(code)
            except Exception:  # the way back must never be what stops a start
                record_start_error(args, code, traceback.format_exc())
        sys.path.insert(0, str(code))
        sys.argv[0] = str(code / "app_main.py")
        runpy.run_path(str(code / "app_main.py"), run_name="__main__")
    except Exception:
        # SystemExit (stop / rollback / stop-push return codes) is not an error. Only a
        # start is recorded: the watchdog quotes this file as the reason a start failed,
        # and a stop-push that died at shutdown is not one (s26 audit, 2026-10-13).
        if args in ([], ["run"]):
            record_start_error(args, code, traceback.format_exc())
        raise


if __name__ == "__main__":
    main()
