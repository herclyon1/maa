"""The machine side of deploy-relay.sh for the installed relay (packaging/ark-relay.iss).

The installed relay runs the version folder named in {app}\\current.txt
(relay/pkg_layout.py). A deploy never writes into the folder in use: the files go
into a new folder, which becomes current only once every hash matches, and going
back is pointing current.txt at the previous folder again. Run with the package's
own Python ({app}\\runtime\\python\\python.exe), the one the relay runs on.

    pkg_deploy.py info    <app> [<rel>...]   CUR=<folder in use>  STATEDIR=<relay state dir>
                                             CONSOLE=  WATCHDOG_SHA=  SHA <rel> <sha1> each
                                             RUNTIME_PY=<version>  RUNTIME_PKG <name>==<v> each
    pkg_deploy.py stage   <app>              INCOMING=<empty folder to extract into>
    pkg_deploy.py commit  <app>              hashes, then INCOMING -> versions\\<n>, current.txt
                                             -> it; NAME=<n> PREV=<old>; or MISMATCH ...
    pkg_deploy.py back    <app> <folder>     current.txt -> <folder>; CURRENT=<folder>
    pkg_deploy.py appfiles-stage <app>       APPFILES_IN=<empty folder to extract into>
    pkg_deploy.py appfiles <app> <rel>=<sha1>...
                                             the files in APPFILES_IN replace {app}\\<rel>
                                             (hash and compile checked first, the old ones
                                             kept); APPFILE <rel> each, APPFILES_OK <n>, or
                                             APPFILES_FAIL <why> with nothing changed
    pkg_deploy.py appfiles-back <app>        the files the last `appfiles` replaced put back
    pkg_deploy.py watchdog <app> <sha1> <file>
                                             <file> (packaging/watchdog/ark_watchdog.py, sent
                                             by the deploy) becomes {app}\\watchdog\\ark_watchdog.py
                                             and the service is restarted on it;
                                             WATCHDOG=unchanged / updated / disabled, or
                                             WATCHDOG_FAIL <why> (exit 1)
    pkg_deploy.py runtime-stage <app>        RUNTIME_IN=<empty folder to extract into>; drops
                                             what an earlier runtime change left
    pkg_deploy.py runtime-check <app> <py> <name==v>...
                                             RUNTIME_IN holds python\\ and files.sha1: every
                                             hash, no extra file, and its python.exe runs,
                                             imports PIL and pywin32 and is <py> with the
                                             pins; RUNTIME_READY=<its python.exe>, or
                                             RUNTIME_FAIL nothing changed: <why> (exit 1)
    pkg_deploy.py runtime <app> <py> <name==v>...
                                             run with RUNTIME_READY's python.exe, never with
                                             {app}\\runtime\\python's: the new one copied to
                                             python.next, watchdog and relay stopped,
                                             runtime\\python -> python.prev, python.next ->
                                             python, checked, the watchdog started on it;
                                             RUNTIME=swapped, or RUNTIME_FAIL <step>: <why>
                                             with the previous runtime back (exit 1)
    pkg_deploy.py runtime-back <app>         (same Python) python.prev back as runtime\\python;
                                             RUNTIME_BACK restored / nothing, or RUNTIME_BACK_FAIL
    pkg_deploy.py runtime-done <app>         drops RUNTIME_IN once the deploy passed

Everything it prints for the script is KEY=value on its own line.

The watchdog service lives outside the version folders ({app}\\watchdog), and until
2026-10-11 only the installer wrote it, so a watchdog fix (d0c0e12b, the shutdown push)
could ship only by running setup.exe again. `info` reports the installed file's sha1;
the deploy sends the file and runs `watchdog` only when that differs from the repo's.
The same holds for launch.py, switch.py, legacy.py and handover\\ (`appfiles`), and for
{app}\\runtime\\python (`runtime`): `info` reports its Python and packages, and when they
are not what packaging/build.py and relay/requirements.txt build, the deploy sends a
new runtime and swaps it. The runtime cannot be replaced from inside itself: the relay
(pythonw.exe) and the watchdog (pythonservice.exe) load its DLLs, Windows renames no
folder a running program was loaded from, and this script normally runs on it too. So
the swap runs on the new runtime's own python.exe, from RUNTIME_IN, with both stopped;
the new one is copied next to the old one first (RUNTIME_IN stays the swap's
interpreter, and runtime-back's), the swap itself is two renames, and python.prev is the
way back (the user's words of 10-11 16:37
are quoted in relay/tests/test_pkg.py).
"""
from __future__ import annotations

import fnmatch
import hashlib
import importlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

DATA = Path(r"C:\ProgramData\ark-relay")
INCOMING = ".incoming"
APPFILES_IN = ".appfiles-incoming"
APPFILES_PREV = ".appfiles-prev"       # what the last `appfiles` replaced, for appfiles-back
APPFILES_NEW = ".new-files"            # in APPFILES_PREV: rels that did not exist before
WATCHDOG = "ArkRelayWatchdog"
# packaging/switch.py WATCHDOG_MARKER, relay/watchdog_guard.py MARKER: written before a
# stop, so the relay's guard does not start the watchdog again meanwhile; deleted by
# every start. Not imported from {app}\switch.py: the installer writes that file, and
# the copy on the machine may predate the marker (added 10-11 09:12) - the same reason
# relay/watchdog_guard.py _start keeps its own copy of the start watch.
WATCHDOG_MARKER = DATA / "watchdog-stopped.txt"
WATCHDOG_STOP_S = 30
WATCHDOG_WAIT_S = 45       # switch.py WATCHDOG_WAIT_S: the SCM's start timeout is 30 s
WATCHDOG_STEADY_S = 5      # watchdog_guard.py STEADY_S: still RUNNING this long = it came up
RUNTIME_IN = ".incoming"               # in {app}\runtime: python\ and files.sha1, sent by the deploy
RUNTIME_LIST = "files.sha1"            # "<sha1> <path under python\, /-separated>" per file
RUNTIME_PREV = "python.prev"           # the runtime before the last swap: the way back
RUNTIME_NEXT = "python.next"           # the new runtime, copied next to python before the stops
RUNTIME_FAILED = "python.failed"       # a runtime that was swapped in and taken out again
RUNTIME_FREE_S = 30                    # after the stops, how long until nothing runs from it
RENAME_TRIES = 10                      # a folder rename right after the processes ended can
                                       # meet a handle not yet closed (antivirus, the loader)
HELPER_LIKE = "*launch.py*relaunch*"   # packaging/switch.py HELPER_LIKE
# 试跑探针：验证新运行环境能正常导入全部 17 项跨平台核心依赖 + sqlite3 + 11 项 Windows 原生依赖（pywin32 / WinRT OCR / UIA）。
PROBE = ("import json, platform, sqlite3, importlib.metadata as m\n"
         "import PIL.Image, filelock, httpx, json5, msgspec, packaging, polib, psutil, ruamel.yaml\n"
         "import selectolax, statemachine, structlog, tenacity, tree_sitter, tree_sitter_javascript, wakepy, watchdog.observers\n"
         "import comtypes, pythoncom, pywintypes, uiautomation\n"
         "import win32api, win32event, win32service, win32serviceutil, win32ts\n"
         "import winrt.windows.globalization, winrt.windows.graphics.imaging, winrt.windows.media.ocr, winrt.windows.storage\n"
         "print(json.dumps({'py': platform.python_version(),"
         " 'pkgs': {d.metadata['Name']: d.version for d in m.distributions()}}))\n")


def _evict_relay_modules(drop_path: Path | None = None) -> None:
    """清掉旧版本目录（尤其是已改名的 .incoming）在 sys.path/sys.modules 里的缓存。"""
    if drop_path is not None:
        drop_s = str(drop_path)
        sys.path[:] = [p for p in sys.path if p != drop_s]
    for name in list(sys.modules):
        if name == "pkg_layout" or name == "ark_relay" or name.startswith("ark_relay."):
            sys.modules.pop(name, None)
    importlib.invalidate_caches()


def _layout(code: Path):
    """relay/pkg_layout.py from the given version folder (and its ark_relay)."""
    _evict_relay_modules()
    code_s = str(code)
    sys.path[:] = [code_s, *(p for p in sys.path if p != code_s)]
    import pkg_layout  # noqa: PLC0415
    return pkg_layout


def _rmtree(folder: Path) -> str:
    """Remove `folder` (gone already is fine); "" or why it is still there. Not
    rmtree(ignore_errors=True): a folder left half-deleted then made the next rename or
    copy fail with a misleading error, or was silently reused (wave2 P0-13)."""
    try:
        shutil.rmtree(folder)
    except FileNotFoundError:
        pass
    except OSError as exc:
        return f"{folder.name} not removed: {exc}"
    return "" if not os.path.lexists(folder) else f"{folder.name} still there"


def _drop(folder: Path) -> str:
    """Remove a version folder; its state junction first (the link only, never the data
    behind it). "" or why not."""
    link = folder / "state"
    try:
        if link.is_symlink() or os.path.isjunction(link):
            os.rmdir(link)
    except OSError as exc:
        return f"{link} not removed: {exc}"
    return _rmtree(folder)


def _state_dir() -> Path:
    """按与中继主入口一致的 Windows 安全规则读取 .env 中的 ARK_STATE_DIR（否则退回 <data>\\state）。"""
    try:
        text = (DATA / ".env").read_text(encoding="utf-8-sig").removeprefix("\ufeff")
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, raw_val = line.partition("=")
            key = key.strip()
            if key != "ARK_STATE_DIR" or any(ch.isspace() for ch in key):
                continue
            v = raw_val.strip()
            if v[:1] in ('"', "'"):
                val = v[1:end] if (end := v.find(v[0], 1)) > 0 else v.strip('"').strip("'")
            elif v.startswith("#"):
                val = ""
            else:
                val = re.split(r"\s#", v, maxsplit=1)[0].strip()
            if val:
                p = Path(val)
                return p if p.is_absolute() else DATA / p   # pkg_layout.state_dir
    except OSError:
        pass
    return DATA / "state"


def _console_user() -> str:
    """Who is logged on at the console ('' = nobody). The relay runs only in that
    session, so with nobody there a new version cannot be started and judged."""
    try:
        import win32ts  # noqa: PLC0415 - the package's Python has pywin32
        sid = win32ts.WTSGetActiveConsoleSessionId()
        if sid == 0xFFFFFFFF:
            return ""
        return win32ts.WTSQuerySessionInformation(None, sid, win32ts.WTSUserName) or ""
    except Exception as e:  # noqa: BLE001
        print("console user unknown:", e)
        return "?"


def _sha1(p: Path) -> str:
    return hashlib.sha1(p.read_bytes()).hexdigest() if p.is_file() else "MISSING"


def _runtime() -> "tuple[str, list[tuple[str, str]]]":
    """This Python's version and its installed distributions: run with the package's
    python.exe, that is {app}\\runtime\\python and its Lib\\site-packages."""
    import importlib.metadata  # noqa: PLC0415
    import platform  # noqa: PLC0415
    pkgs = sorted({(d.metadata["Name"] or "?", d.version) for d in importlib.metadata.distributions()})
    return platform.python_version(), pkgs


def info(app: Path, rels: "list[str] | None" = None) -> int:
    print("CUR=" + (app / "current.txt").read_text(encoding="ascii").strip())
    print(f"STATEDIR={_state_dir()}")
    print(f"CONSOLE={_console_user()}")
    print(f"WATCHDOG_SHA={_sha1(app / 'watchdog' / 'ark_watchdog.py')}")
    for rel in rels or []:
        print(f"SHA {rel} {_sha1(app / rel)}")
    py, pkgs = _runtime()
    print(f"RUNTIME_PY={py}")
    for name, version in pkgs:
        print(f"RUNTIME_PKG {name}=={version}")
    return 0


def appfiles_stage(app: Path) -> int:
    """An empty APPFILES_IN; also drops an earlier deploy's APPFILES_PREV, so an
    appfiles-back in this deploy can only put back what this deploy replaced."""
    inc = app / APPFILES_IN
    why = _rmtree(inc) or _rmtree(app / APPFILES_PREV)
    if why:
        print(f"APPFILES_FAIL stage: {why}")
        return 1
    inc.mkdir(parents=True)
    print(f"APPFILES_IN={inc}")
    return 0


def _loads(p: Path) -> str:
    """'' when the file is fit to be used: a .py compiles with this Python (the one that
    runs it), a .json parses; else why not."""
    try:
        if p.suffix == ".py":
            compile(p.read_bytes(), str(p), "exec")
        elif p.suffix == ".json":
            json.loads(p.read_text(encoding="utf-8"))
    except (SyntaxError, ValueError) as exc:
        return f"{p.name}: {exc}"
    return ""


def appfiles(app: Path, pairs: "list[str]") -> int:
    """Replace {app}\\<rel> with APPFILES_IN\\<rel> for each <rel>=<sha1>. Nothing changes
    unless every file sent has its sha1 and loads; each replace is a rename over the old
    file (never half-written), the old one kept in APPFILES_PREV; any failure puts back
    what was already replaced. The files are not in use at that moment: launch.py is read
    when a process starts, the others only by the installer's steps."""
    inc, prev = app / APPFILES_IN, app / APPFILES_PREV
    want = dict(pair.split("=", 1) for pair in pairs)
    bad = [f"{rel}: {_sha1(inc / rel)[:8]} != {sha[:8]}" for rel, sha in want.items() if _sha1(inc / rel) != sha]
    if not bad:
        bad = [why for why in (_loads(inc / rel) for rel in want) if why]
    if bad:
        print("APPFILES_FAIL nothing changed: " + "; ".join(bad))
        _note_left(_rmtree(inc))
        return 1
    why = _rmtree(prev)
    if why:
        print(f"APPFILES_FAIL nothing changed: {why}")
        _note_left(_rmtree(inc))
        return 1
    prev.mkdir()
    new = []
    try:
        for rel, sha in want.items():
            dst = app / rel
            if dst.is_file():
                (prev / rel).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(dst, prev / rel)
            else:
                new.append(rel)
                (prev / APPFILES_NEW).write_text("\n".join(new) + "\n", encoding="utf-8")
            dst.parent.mkdir(parents=True, exist_ok=True)
            tmp = dst.with_name(dst.name + ".new")
            shutil.copy2(inc / rel, tmp)
            os.replace(tmp, dst)
            if _sha1(dst) != sha:
                raise OSError(f"{rel} reads back as {_sha1(dst)[:8]}, not {sha[:8]}")
            print(f"APPFILE {rel}")
    except OSError as exc:
        print(f"APPFILES_FAIL {exc}")
        if appfiles_back(app) != 0:
            print("APPFILES_FAIL and the files replaced so far are NOT all back (APPFILES_BACK_FAIL above)")
        return 1
    finally:
        _note_left(_rmtree(inc))
    print(f"APPFILES_OK {len(want)}")
    return 0


def _note_left(why: str) -> None:
    """A leftover that changes nothing (the next stage clears it, or refuses): said."""
    if why:
        print(f"NOTE left behind: {why}")


def appfiles_back(app: Path) -> int:
    """Put back what the last `appfiles` replaced and remove what it added."""
    prev = app / APPFILES_PREV
    if not prev.is_dir():
        print("APPFILES_BACK 0")
        return 0
    n, bad = 0, []
    for p in sorted(prev.rglob("*")):
        rel = p.relative_to(prev).as_posix()
        if p.is_file() and rel != APPFILES_NEW:
            try:
                os.replace(p, app / rel)
                n += 1
            except OSError as exc:
                bad.append(f"{rel}: {exc}")
    try:
        added = (prev / APPFILES_NEW).read_text(encoding="utf-8").split()
    except FileNotFoundError:
        added = []                          # this appfiles added no file
    except OSError as exc:
        added = []
        bad.append(f"{APPFILES_NEW} unreadable, files it added not removed: {exc}")
    for rel in added:
        try:
            (app / rel).unlink(missing_ok=True)
            n += 1
        except OSError as exc:
            bad.append(f"{rel} (added) not removed: {exc}")
    if bad:
        # APPFILES_PREV stays: what is still in it is the way back by hand.
        print(f"APPFILES_BACK_FAIL {n} back, not: " + "; ".join(bad))
        return 1
    _note_left(_rmtree(prev))
    print(f"APPFILES_BACK {n}")
    return 0


def stage(app: Path) -> int:
    inc = app / "versions" / INCOMING
    if inc.exists():
        why = _drop(inc)
        if why:
            print(f"STAGE_FAIL {why}")
            return 1
    inc.mkdir(parents=True)
    print(f"INCOMING={inc}")
    return 0


def commit(app: Path) -> int:
    inc = app / "versions" / INCOMING
    manifest = json.loads((inc / "manifest.json").read_text(encoding="utf-8"))
    # Both hashes the manifest carries, for every file either lists: before 12-05 only
    # sha1 was compared and manifest["sha256"] never looked at (wave2 P0-13).
    sha1s, sha256s = manifest.get("files") or {}, manifest.get("sha256") or {}
    bad = []
    for rel in sorted(set(sha1s) | set(sha256s)):
        p = inc / rel
        data = p.read_bytes() if p.is_file() else None
        for kind, want, fn in (("sha1", sha1s.get(rel), hashlib.sha1), ("sha256", sha256s.get(rel), hashlib.sha256)):
            got = fn(data).hexdigest() if data is not None else "MISSING"
            if want is None:
                bad.append(f"{rel}: no {kind} in manifest.json")
            elif got != want:
                bad.append(f"{rel}: {kind} {got[:8]} != {want[:8]}")
    if not sha1s:
        bad.append("manifest.json lists no files")
    if bad:
        print("MISMATCH " + "; ".join(bad))
        return 1
    print(f"HASH-OK {len(sha1s)}")
    pl = _layout(inc)
    prev = pl.current(app)
    pl.link_state(inc, pl.state_dir(DATA))
    version = str(manifest["version"])
    name, n = version, 0
    while (app / "versions" / name).exists():
        n += 1                              # the same version again: another copy, as an update does
        name = f"{version}-{n}"
    new = app / "versions" / name
    os.replace(inc, new)
    # _layout 之前把 .incoming 放进了 sys.path 且可能缓存了 pkg_layout/ark_relay.*，
    # 改名后清掉旧目录与模块缓存再从新版本目录重新加载（避免沿用失效的 .incoming.__path__）。
    _evict_relay_modules(inc)
    pl = _layout(new)
    from ark_relay.features import selfupdate  # noqa: PLC0415 - from the folder just committed
    selfupdate._remember_version(new, int(version))   # else self-update would undo the deploy
    pl._pin(new, 0)                     # a deployed version ends a rollback's hold
    pl._set_current(app, name)
    pl._prune(app, keep={name, prev})
    print(f"NAME={name}")
    print(f"PREV={prev}")
    return 0


def back(app: Path, folder: str) -> int:
    if not (app / "versions" / folder / "app_main.py").is_file():
        print(f"NO-FOLDER {folder}")
        return 1
    pl = _layout(app / "versions" / folder)
    pl._set_current(app, folder)
    print("CURRENT=" + pl.current(app))
    return 0


class WinService:
    """The service side of update_watchdog on Windows (the package's Python has pywin32).
    Each call returns "" when it worked, else why not."""

    def __init__(self, app: Path) -> None:
        self.py = app / "runtime" / "python" / "python.exe"

    def start_type(self) -> str:
        """"AUTO" / "DISABLED" / "OTHER", or "MISSING" when it is not installed."""
        import pywintypes  # noqa: PLC0415
        import win32service  # noqa: PLC0415
        scm = win32service.OpenSCManager(None, None, win32service.SC_MANAGER_CONNECT)
        try:
            try:
                svc = win32service.OpenService(scm, WATCHDOG, win32service.SERVICE_QUERY_CONFIG)
            except pywintypes.error as exc:
                if exc.winerror == 1060:             # ERROR_SERVICE_DOES_NOT_EXIST
                    return "MISSING"
                raise
            try:
                t = win32service.QueryServiceConfig(svc)[1]
            finally:
                win32service.CloseServiceHandle(svc)
        finally:
            win32service.CloseServiceHandle(scm)
        return {win32service.SERVICE_AUTO_START: "AUTO",
                win32service.SERVICE_DISABLED: "DISABLED"}.get(t, "OTHER")

    def install(self, script: Path) -> str:
        """运行 ark_watchdog.py install 注册/更新看门狗服务（带 60 秒超时防护）。"""
        try:
            r = subprocess.run([str(self.py), str(script), "install"], capture_output=True, text=True,
                               encoding="utf-8", errors="replace", timeout=60,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except subprocess.TimeoutExpired:
            return "ark_watchdog.py install timed out (60s)"
        except OSError as exc:
            return f"ark_watchdog.py install failed: {exc}"
        out = " ".join((r.stdout + " " + r.stderr).split())
        if out:
            print("install:", out[-300:])
        return "" if r.returncode == 0 else f"ark_watchdog.py install exit {r.returncode}"

    def _state(self) -> int:
        import win32serviceutil  # noqa: PLC0415
        return win32serviceutil.QueryServiceStatus(WATCHDOG)[1]

    def stop(self) -> str:
        """Marker first, then stop, waited for (switch.py stop_watchdog)."""
        import pywintypes  # noqa: PLC0415
        import win32service  # noqa: PLC0415
        import win32serviceutil  # noqa: PLC0415
        try:
            WATCHDOG_MARKER.write_text(time.strftime("%Y-%m-%d %H:%M:%S pkg_deploy.py\n"), encoding="utf-8")
        except OSError as exc:
            return f"stop marker not written: {exc}"
        for _ in range(WATCHDOG_STOP_S):
            try:
                state = self._state()
                if state == win32service.SERVICE_STOPPED:
                    return ""
                if state == win32service.SERVICE_RUNNING:
                    win32serviceutil.StopService(WATCHDOG)
            except pywintypes.error as exc:
                if exc.winerror != 1062:             # ERROR_SERVICE_NOT_ACTIVE: stopped meanwhile
                    return f"stop: {exc.winerror} {exc.strerror}"
            time.sleep(1)
        return f"still not stopped after {WATCHDOG_STOP_S} s"

    def start(self) -> str:
        """Marker gone, then start and watch it come up (switch.py start_watchdog,
        watchdog_guard.py _start): RUNNING and still RUNNING WATCHDOG_STEADY_S later."""
        import pywintypes  # noqa: PLC0415
        import win32service  # noqa: PLC0415
        import win32serviceutil  # noqa: PLC0415
        try:
            WATCHDOG_MARKER.unlink(missing_ok=True)
        except OSError as exc:
            print("stop marker not deleted:", exc)
        try:
            win32serviceutil.StartService(WATCHDOG)
        except pywintypes.error as exc:
            if exc.winerror != 1056:                 # ERROR_SERVICE_ALREADY_RUNNING
                return f"start: {exc.winerror} {exc.strerror}"
        deadline = time.monotonic() + WATCHDOG_WAIT_S
        since = None
        while time.monotonic() < deadline:
            try:
                state = self._state()
            except pywintypes.error as exc:
                return f"state unknown after start: {exc.winerror} {exc.strerror}"
            if state == win32service.SERVICE_RUNNING:
                since = since or time.monotonic()
                if time.monotonic() - since >= WATCHDOG_STEADY_S:
                    return ""
            elif state == win32service.SERVICE_STOPPED:
                return "stopped again during its start"
            else:
                since = None
            time.sleep(1)
        return f"not running {WATCHDOG_WAIT_S} s after the start"

    def running(self) -> bool:
        import win32service  # noqa: PLC0415
        return self._state() == win32service.SERVICE_RUNNING


def update_watchdog(app: Path, want: str, staged: Path, svc) -> int:
    """Make {app}\\watchdog\\ark_watchdog.py the file `staged` (sha1 `want`) and the service
    run it: copy -> install -> restart (stop, start) -> verify RUNNING.

    The same file already there: nothing at all. Disabled (switch.py revert switched the
    new relay off on purpose) or not installed: nothing either, said so. A step that fails
    puts the previous file back and starts the service on it, so the machine is never left
    without a watchdog; the deploy reports the failure (the relay itself is live by then).
    The stop marker is gone after every start, so even a start that failed here is tried
    again by the relay's guard at its next look (relay/watchdog_guard.py)."""
    dst = app / "watchdog" / "ark_watchdog.py"
    got = _sha1(staged)
    if got != want:
        print(f"WATCHDOG_FAIL the file sent is {got[:8]}, not {want[:8]}: nothing changed")
        return 1
    if _sha1(dst) == want:
        print("WATCHDOG=unchanged")
        return 0
    why = _loads(staged)
    if why:
        print(f"WATCHDOG_FAIL the file sent does not compile ({why}): nothing changed")
        return 1
    kind = svc.start_type()
    if kind == "DISABLED":
        print("WATCHDOG=disabled")                   # off on purpose: not switched back on
        return 0
    if kind == "MISSING":
        print(f"WATCHDOG_FAIL service {WATCHDOG} is not installed: nothing changed")
        return 1
    prev = dst.with_name(dst.name + ".prev")
    had = dst.is_file()
    if had:
        shutil.copy2(dst, prev)
    tmp = dst.with_name(dst.name + ".new")
    shutil.copy2(staged, tmp)
    os.replace(tmp, dst)                             # no half-written file for a restart to load
    print("WATCHDOG_STEP copy")
    for step, call in (("install", lambda: svc.install(dst)), ("stop", svc.stop), ("start", svc.start)):
        why = call()
        if why:
            break
        print(f"WATCHDOG_STEP {step}")
    else:
        if svc.running():
            print("WATCHDOG_STEP verify")
            if had:
                try:
                    prev.unlink(missing_ok=True)
                except OSError as exc:
                    print(f"NOTE left behind: {prev.name}: {exc}")
            print("WATCHDOG=updated")
            return 0
        step, why = "verify", "not RUNNING after the start"
    print(f"WATCHDOG_FAIL {step}: {why}")
    # The way back, each step checked and each tried whatever the one before did (a
    # watchdog running on something beats none): the previous file, registered again
    # (the install above may have changed the service), stopped, started on it.
    back = []
    restored = not had
    if had:
        try:
            os.replace(prev, dst)
            restored = True
        except OSError as exc:
            back.append(f"previous file not put back: {exc}")
    steps = ((("install", lambda: svc.install(dst)),) if restored else ()) + (("stop", svc.stop), ("start", svc.start))
    for name, call in steps:
        why = call()
        if why:
            back.append(f"{name}: {why}")
    print("WATCHDOG_RESTORED " + ("running on the previous file" if not back else "NOT back: " + "; ".join(back)))
    return 1


def _norm(name: str) -> str:
    """PEP 503, as scripts/mac/lib/pkg_appfiles.py compares names."""
    return re.sub(r"[-_.]+", "-", name).lower()


def runtime_gaps(got: "tuple[str, dict[str, str]]", want_py: str, pins: "list[str]") -> "list[str]":
    """What differs between a probed runtime (version, {name: version}) and the wanted one."""
    py, pkgs = got
    have = {_norm(k): v for k, v in pkgs.items()}
    gaps = [] if py == want_py else [f"Python {py} != {want_py}"]
    for pin in pins:
        name, _, ver = pin.partition("==")
        if have.get(_norm(name)) != ver:
            gaps.append(f"{name} {have.get(_norm(name), 'missing')} != {ver}")
    return gaps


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
    k32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD),
    ]
    k32.QueryFullProcessImageNameW.restype = wintypes.BOOL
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


def _ctypes_list_procs() -> "list[tuple[int, str, str, str]] | None":
    """标准库 Win32 ctypes 兜底：无 psutil 时枚举全部进程的 (pid, name, exe, cmdline)；枚举失败返回 None（fail-closed）。"""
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
        rows: list[tuple[int, str, str, str]] = []
        try:
            pe = _PROCESSENTRY32W()
            pe.dwSize = ctypes.sizeof(pe)
            if not k32.Process32FirstW(snap, ctypes.byref(pe)):
                return None
            while True:
                pid = int(pe.th32ProcessID)
                name = str(pe.szExeFile or "")
                exe, cmdline = "", ""
                h = k32.OpenProcess(0x1000, False, pid)
                if h:
                    try:
                        sz = wintypes.DWORD(1024)
                        ebuf = ctypes.create_unicode_buffer(1024)
                        if k32.QueryFullProcessImageNameW(h, 0, ebuf, ctypes.byref(sz)):
                            exe = ebuf.value
                        ret_len = wintypes.ULONG(0)
                        ntdll.NtQueryInformationProcess(h, 60, None, 0, ctypes.byref(ret_len))
                        if ret_len.value > 0:
                            cbuf = ctypes.create_string_buffer(ret_len.value)
                            if ntdll.NtQueryInformationProcess(h, 60, cbuf, ret_len.value, ctypes.byref(ret_len)) == 0:
                                us = _UNICODE_STRING.from_buffer(cbuf)
                                if us.Buffer and us.Length:
                                    cmdline = ctypes.wstring_at(us.Buffer, us.Length // 2)
                    finally:
                        k32.CloseHandle(h)
                rows.append((pid, name, exe, cmdline))
                if not k32.Process32NextW(snap, ctypes.byref(pe)):
                    break
        finally:
            k32.CloseHandle(snap)
        return rows
    except Exception:  # noqa: BLE001 - Win32 枚举异常时返回 None（fail-closed）
        return None


def _ctypes_terminate_pid(pid: int) -> None:
    """标准库 Win32 ctypes 兜底：无 psutil 时按 PID 直接终止进程。"""
    if os.name != "nt":
        return
    import ctypes  # noqa: PLC0415
    k32 = ctypes.windll.kernel32
    _bind_win32_proc_apis(k32)
    h = k32.OpenProcess(0x0001 | 0x00100000, False, int(pid))
    if not h:
        return
    try:
        if k32.TerminateProcess(h, 1):
            k32.WaitForSingleObject(h, 5000)
    finally:
        k32.CloseHandle(h)


def _stop_relaunch_helpers() -> str:
    """结束所有残留的 pythonw.exe launch.py relaunch 助手（优先 psutil，无 psutil 回退标准库 ctypes）。
    返回 "" 或没能查/没能停的原因（进程列表读不出不再当成「没有助手」）。"""
    pattern = HELPER_LIKE.lower()
    try:
        import psutil  # noqa: PLC0415
    except ImportError:
        raw = _ctypes_list_procs()
        if raw is None:
            return "relaunch helpers: process list unreadable"
        for pid, name, _exe, cmdline in raw:
            if name.lower() == "pythonw.exe" and fnmatch.fnmatchcase(cmdline.lower(), pattern):
                _ctypes_terminate_pid(pid)
        return ""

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
        return f"relaunch helpers: process list unreadable: {type(exc).__name__}: {exc}"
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
            _gone, alive = psutil.wait_procs(alive, timeout=2.0)
        if alive:
            return "relaunch helpers still running: " + ", ".join(str(p.pid) for p in alive)
    return ""


class WinRuntime:
    """The machine side of `runtime` on Windows. Each call returns "" when it worked,
    else why not (probe raises)."""

    def __init__(self, app: Path) -> None:
        self.app = app
        self.svc = WinService(app)

    def start_type(self) -> str:
        return self.svc.start_type()

    def stop_watchdog(self) -> str:
        return self.svc.stop()

    def start_watchdog(self) -> str:
        return self.svc.start()

    def stop_relay(self) -> str:
        """先清掉残留的更新重启助手，再用当前解释器调 launch.py stop 等待中继彻底退出（零 PowerShell）。"""
        helpers = _stop_relaunch_helpers()
        r = subprocess.run([sys.executable, str(self.app / "launch.py"), "stop"],
                           capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=60, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        why = [helpers] if helpers else []
        if r.returncode != 0:
            why.append(f"launch.py stop exit {r.returncode}")
        return "; ".join(why)

    def holders(self) -> "list[str]":
        """查询仍从 {app}\\runtime\\python 启动的残留进程（优先 psutil，无 psutil 回退标准库 ctypes，零 PowerShell）。"""
        prefix = str(self.app / "runtime" / "python").replace("/", "\\").rstrip("\\").lower() + "\\"
        found: list[str] = []
        try:
            import psutil  # noqa: PLC0415
        except ImportError:
            raw = _ctypes_list_procs()
            if raw is None:
                # 兜底枚举失败严格 fail-closed，与 psutil 分支保持一致，防止强行重命名占用目录
                return ["? process-list-unreadable"]
            for pid, name, exe, _cmd in raw:
                if exe.replace("/", "\\").lower().startswith(prefix):
                    found.append(f"{pid} {name}")
            return found

        try:
            for proc in psutil.process_iter(attrs=("pid", "name", "exe")):
                try:
                    info = proc.info
                    exe = str(info.get("exe") or "").replace("/", "\\").lower()
                    if exe.startswith(prefix):
                        found.append(f"{info.get('pid')} {info.get('name') or ''}".strip())
                except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                    continue
        except Exception:  # noqa: BLE001
            # 枚举异常时保守返回占位，避免在未知状态下强行重命名正在占用的目录
            return ["? process-list-unreadable"]
        return found

    def probe(self, exe: Path) -> "tuple[str, dict[str, str]]":
        r = subprocess.run([str(exe), "-c", PROBE], capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=120, cwd=str(exe.parent),
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if r.returncode != 0:
            raise OSError(f"{exe} exit {r.returncode}: {' '.join(r.stderr.split())[-300:]}")
        d = json.loads(r.stdout.strip().splitlines()[-1])
        return d["py"], d["pkgs"]

    def sleep(self, s: float) -> None:
        time.sleep(s)


def _rename(src: Path, dst: Path, sleep=time.sleep) -> None:
    """os.rename, tried RENAME_TRIES times a second apart; raises the last OSError."""
    for n in range(RENAME_TRIES):
        try:
            os.rename(src, dst)
            return
        except OSError:
            if n == RENAME_TRIES - 1:
                raise
            sleep(1)


def runtime_stage(app: Path) -> int:
    """An empty {app}\\runtime\\.incoming. Also drops an earlier change's python.prev and
    python.failed, so a runtime-back in this deploy can only put back what this deploy
    swapped out."""
    rt = app / "runtime"
    for name in (RUNTIME_IN, RUNTIME_PREV, RUNTIME_NEXT, RUNTIME_FAILED):
        why = _rmtree(rt / name)
        if why:
            print(f"RUNTIME_FAIL stage: {why}")
            return 1
    (rt / RUNTIME_IN).mkdir(parents=True)
    print(f"RUNTIME_IN={rt / RUNTIME_IN}")
    return 0


def runtime_check(app: Path, want_py: str, pins: "list[str]", ops) -> int:
    """The runtime sent is complete and is the one wanted: every file of files.sha1 there
    with its sha1, nothing else, and its python.exe runs PROBE and reports want_py and
    the pins. Nothing on the machine is changed by this."""
    inc = app / "runtime" / RUNTIME_IN
    py = inc / "python"
    try:
        listed = {}
        for line in (inc / RUNTIME_LIST).read_text(encoding="utf-8").splitlines():
            sha, _, rel = line.partition(" ")
            if rel:
                listed[rel] = sha
    except OSError as exc:
        print(f"RUNTIME_FAIL nothing changed: no {RUNTIME_LIST}: {exc}")
        return 1
    there = {p.relative_to(py).as_posix() for p in py.rglob("*") if p.is_file()} if py.is_dir() else set()
    bad = [f"{rel}: {_sha1(py / rel)[:8]} != {sha[:8]}" for rel, sha in sorted(listed.items())
           if _sha1(py / rel) != sha]
    bad += [f"not listed: {rel}" for rel in sorted(there - listed.keys())]
    if not listed:
        bad.append(f"{RUNTIME_LIST} lists nothing")
    if bad:
        print(f"RUNTIME_FAIL nothing changed: {len(bad)} file(s) wrong: " + "; ".join(bad[:5]))
        return 1
    try:
        got = ops.probe(py / "python.exe")
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        print(f"RUNTIME_FAIL nothing changed: the new runtime does not run: {exc}")
        return 1
    gaps = runtime_gaps(got, want_py, pins)
    if gaps:
        print("RUNTIME_FAIL nothing changed: the new runtime is not the one wanted: " + "; ".join(gaps))
        return 1
    print(f"RUNTIME_FILES {len(listed)}")
    print(f"RUNTIME_READY={py / 'python.exe'}")
    return 0


def _stop_all(app: Path, ops, kind: str) -> str:
    """Watchdog (marker first), then the relay, then wait until nothing runs from
    {app}\\runtime\\python; "" or why not."""
    if kind not in ("MISSING", "DISABLED"):
        why = ops.stop_watchdog()
        if why:
            return f"watchdog: {why}"
    try:
        why = ops.stop_relay()
    except (OSError, subprocess.SubprocessError) as exc:
        why = str(exc) or type(exc).__name__
    if why:
        print("RUNTIME_NOTE relay stop:", why)      # the wait below decides
    for _ in range(RUNTIME_FREE_S):
        left = ops.holders()
        if not left:
            return ""
        ops.sleep(1)
    return f"still running from runtime\\python after {RUNTIME_FREE_S} s: {', '.join(left)}"


def _start_watchdog(ops, kind: str) -> str:
    """A watchdog a revert disabled stays off; a missing one cannot be started."""
    return "" if kind in ("MISSING", "DISABLED") else ops.start_watchdog()


def runtime_swap(app: Path, want_py: str, pins: "list[str]", ops) -> int:
    """{app}\\runtime\\python becomes the checked runtime in RUNTIME_IN.

    Run on RUNTIME_IN's python.exe. Order: RUNTIME_IN\\python copied to python.next while
    everything still runs -> watchdog and relay stopped and nothing left running from the
    runtime -> python renamed python.prev, python.next renamed python (back to back, so
    there is no runtime\\python for milliseconds, not for a copy) -> python.exe there
    probed (want_py, the pins) -> the watchdog started on it (its pythonservice.exe loads
    the new pywin32). The relay is left to the deploy's restart (deploy-pkg.sh step 5),
    which also watches it. A failed step before the first rename changes nothing; after
    it, the new runtime goes to python.failed and python.prev comes back, and the
    watchdog is started on that."""
    rt = app / "runtime"
    cur, prev, nxt, inc = rt / "python", rt / RUNTIME_PREV, rt / RUNTIME_NEXT, rt / RUNTIME_IN / "python"
    if not (inc / "python.exe").is_file():
        print("RUNTIME_FAIL check: nothing staged (runtime-stage, runtime-check first); nothing changed")
        return 1
    why = _rmtree(nxt)
    if why:
        print(f"RUNTIME_FAIL copy: {why}; nothing changed")
        return 1
    try:
        shutil.copytree(inc, nxt)
    except OSError as exc:
        _note_left(_rmtree(nxt))
        print(f"RUNTIME_FAIL copy: {exc}; nothing changed")
        return 1
    print("RUNTIME_STEP copy")
    kind = ops.start_type()
    why = _stop_all(app, ops, kind)
    if why:
        print(f"RUNTIME_FAIL stop: {why}; nothing changed")
        back = _start_watchdog(ops, kind)
        print("RUNTIME_RESTORED " + ("nothing was changed" if not back else f"nothing was changed, but watchdog: {back}"))
        return 1
    print("RUNTIME_STEP stop")
    try:
        why = _rmtree(prev)
        if why:
            raise OSError(why)
        _rename(cur, prev, ops.sleep)
    except OSError as exc:
        print(f"RUNTIME_FAIL rename: {exc}; nothing changed")
        back = _start_watchdog(ops, kind)
        print("RUNTIME_RESTORED " + ("nothing was changed" if not back else f"nothing was changed, but watchdog: {back}"))
        return 1
    step, why = "rename", ""
    try:
        _rename(nxt, cur, ops.sleep)
        print("RUNTIME_STEP rename")
        step = "verify"
        gaps = runtime_gaps(ops.probe(cur / "python.exe"), want_py, pins)
        if not (cur / "pythonservice.exe").is_file():
            gaps.append("no pythonservice.exe")
        if gaps:
            why = "; ".join(gaps)
        else:
            print("RUNTIME_STEP verify")
            step = "watchdog"
            why = _start_watchdog(ops, kind)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        why = str(exc) or type(exc).__name__
    if not why:
        print("RUNTIME_STEP watchdog")
        print(f"RUNTIME=swapped {want_py} {' '.join(pins)}")
        return 0
    print(f"RUNTIME_FAIL {step}: {why}")
    back = _restore(app, ops, kind)
    print("RUNTIME_RESTORED " + ("the previous runtime is back" if not back else f"NOT back: {back}"))
    return 1


def _restore(app: Path, ops, kind: str) -> str:
    """python.prev back as runtime\\python (what is there now -> python.failed), the
    watchdog started on it; "" or why not."""
    rt = app / "runtime"
    cur, prev, failed = rt / "python", rt / RUNTIME_PREV, rt / RUNTIME_FAILED
    why = _stop_all(app, ops, kind)
    if why:
        return why
    try:
        if cur.exists():
            why = _rmtree(failed)
            if why:
                return f"rename: {why}"
            _rename(cur, failed, ops.sleep)
        _rename(prev, cur, ops.sleep)
    except OSError as exc:
        return f"rename: {exc}"
    why = _start_watchdog(ops, kind)
    return f"back, but watchdog: {why}" if why else ""


def runtime_back(app: Path, ops) -> int:
    """After a swap this deploy made (python.prev there): the previous runtime back.
    Without python.prev there is nothing to put back; the watchdog is started anyway,
    since a swap whose answer was lost may have stopped it."""
    kind = ops.start_type()
    if not (app / "runtime" / RUNTIME_PREV).is_dir():
        why = _start_watchdog(ops, kind)
        if why:
            # Nothing to put back, but the watchdog is not running: not a success.
            print(f"RUNTIME_BACK_FAIL nothing to put back, but watchdog: {why}")
            return 1
        print("RUNTIME_BACK nothing")
        return 0
    why = _restore(app, ops, kind)
    if why:
        print(f"RUNTIME_BACK_FAIL {why}")
        return 1
    print("RUNTIME_BACK restored")
    return 0


def runtime_done(app: Path) -> int:
    """The deploy passed on the new runtime: RUNTIME_IN is not needed any more (python.prev
    stays, the way back by hand, until the next runtime change). 1 when it could not be
    removed (the next runtime-stage refuses then, so it is said now)."""
    why = _rmtree(app / "runtime" / RUNTIME_IN)
    if why:
        print(f"RUNTIME_DONE_FAIL {why}")
        return 1
    print("RUNTIME_DONE")
    return 0


def main(argv: list[str]) -> int:
    cmd, app = argv[1], Path(argv[2])
    if cmd == "info":
        return info(app, argv[3:])
    if cmd == "appfiles-stage":
        return appfiles_stage(app)
    if cmd == "appfiles":
        return appfiles(app, argv[3:])
    if cmd == "appfiles-back":
        return appfiles_back(app)
    if cmd == "stage":
        return stage(app)
    if cmd == "commit":
        return commit(app)
    if cmd == "back":
        return back(app, argv[3])
    if cmd == "watchdog":
        return update_watchdog(app, argv[3], Path(argv[4]), WinService(app))
    if cmd == "runtime-stage":
        return runtime_stage(app)
    if cmd == "runtime-check":
        return runtime_check(app, argv[3], argv[4:], WinRuntime(app))
    if cmd == "runtime":
        return runtime_swap(app, argv[3], argv[4:], WinRuntime(app))
    if cmd == "runtime-back":
        return runtime_back(app, WinRuntime(app))
    if cmd == "runtime-done":
        return runtime_done(app)
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
