"""Where the packaged relay keeps its code and its data, and how it moves between versions.

Packaged install (packaging/ark-relay.iss):

    {app}\\runtime\\python\\       embedded Python 3.14 + Pillow + pywin32; only the installer changes it
                                 (a deploy refuses when it is not what the repo builds)
    {app}\\versions\\<n>\\         one complete copy of relay/ per code version (n = manifest version)
    {app}\\current.txt            the name of the version folder in use
    {app}\\launch.py              reads current.txt and starts that folder's app_main.py
    {app}\\switch.py, legacy.py, handover\\
                                 the installer's steps; launch.py and these: the installer,
                                 and a deploy when they changed (scripts/mac/lib/pkg_appfiles.py)
    {app}\\watchdog\\              the watchdog service; the installer changes it, and a deploy
                                 does when packaging/watchdog/ark_watchdog.py changed
                                 (scripts/windows/pkg_deploy.py watchdog); never an update
    C:\\ProgramData\\ark-relay\\    data: .env, state\\, relay.log - shared by every version

Each version folder's `state` is a directory junction to the data folder's `state`, so
the code that keeps its bookkeeping under `<code root>/state` (selfupdate's applied
version and announcement, boot_stages' release notes) keeps reading and writing the
one real state folder, exactly as when code and data shared C:\\ProgramData\\ark-relay.

An update never touches the folder in use: it copies it, lets selfupdate.check bring
the copy up to the deployed manifest (only changed files are downloaded, as before),
and switches current.txt to the copy only when check reports changed files. Going
back is switching current.txt to the previous folder; the last KEEP_VERSIONS stay.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

log = logging.getLogger("ark.pkg")

DATA_DEFAULT = Path(r"C:\ProgramData\ark-relay")
KEEP_VERSIONS = 3
MAIN_TASK = r"\ArkRelay\main"
STAGING = ".staging"


def app_root(here: Path) -> "Path | None":
    """The install folder when `here` is a version folder of a packaged install, else None."""
    if here.parent.name == "versions" and (here.parent.parent / "current.txt").is_file():
        return here.parent.parent
    return None


def data_root() -> Path:
    """The data folder (.env, state, relay.log): ARK_HOME, else C:\\ProgramData\\ark-relay."""
    return Path(os.environ.get("ARK_HOME") or DATA_DEFAULT)


def current(app: Path) -> str:
    return (app / "current.txt").read_text(encoding="ascii").strip()


def _write_whole(path: Path, text: str) -> None:
    """同目录唯一临时文件 + fsync + os.replace 原子落盘：防止并发写撞固定 .tmp 名与断电截断。

    本地独立实现，不依赖 ark_relay.core.config（scripts/windows/pkg_deploy.py 会脱离包直接加载本模块）。
    """
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    tmp = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="ascii") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        for attempt in range(6):
            try:
                os.replace(tmp, path)
                break
            except PermissionError:
                if os.name != "nt" or attempt == 5:
                    raise
                time.sleep(0.01)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise


def _flush_tree(folder: Path) -> None:
    """fsync every file of a version folder, and each of its folders where the OS
    allows it, so current.txt (fsynced) can never name a folder whose files a power cut
    lost (audit s24 F2: copytree and check's writes were not flushed). The `state`
    junction and __pycache__ at the top are skipped: the data folder is not code.

    Files are opened "r+b": Windows' FlushFileBuffers needs write access; a file that
    cannot be opened so is skipped with an INFO line. Folders are fsynced off Windows
    only: os.open cannot open a folder there."""
    for top, dirs, files in os.walk(folder):
        if Path(top) == folder:
            dirs[:] = [d for d in dirs if d not in ("state", "__pycache__")]
        for name in files:
            path = os.path.join(top, name)
            try:
                with open(path, "r+b") as f:
                    os.fsync(f.fileno())
            except OSError as exc:
                # Best effort: a file held by a scanner for a moment must not turn a
                # good update into a failed one retried every boot; the copy itself
                # succeeded, only its flush to disk is skipped.
                log.info("新版本文件夹里 %s 没能刷到磁盘（%s），照常切换", path, exc)
        _fsync_dir(Path(top))


def _fsync_dir(folder: Path) -> None:
    """fsync a folder's entries (POSIX); a no-op on Windows (see _flush_tree)."""
    if os.name == "nt":
        return
    fd = os.open(folder, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _set_current(app: Path, name: str) -> None:
    _write_whole(app / "current.txt", name + "\n")


def version_key(name: str) -> tuple[int, int]:
    """'1234' -> (1234, 0); '1234-2' (a re-deploy of 1234) -> (1234, 2); else (0, 0)."""
    head, _, tail = name.partition("-")
    try:
        return int(head), int(tail or 0)
    except ValueError:
        return 0, 0


def versions(app: Path) -> list[str]:
    """Version folders, oldest first (names are manifest versions, compared as numbers)."""
    names = [p.name for p in (app / "versions").iterdir()
             if p.is_dir() and not p.name.startswith(".")]
    return sorted(names, key=version_key)


def record_running_version(here: Path) -> None:
    """Make selfupdate's recorded version the version of the folder that is running.

The record lives in the shared state folder, the code in per-version folders, and
    the two can part: a switch that failed after check recorded the new version, a
    rollback, or an install over the old relay whose record is newer than the installed
    code. selfupdate.check trusts the record, so each start sets it from the folder.
    """
    from ark_relay.features import selfupdate  # noqa: PLC0415
    running = version_key(here.name)[0]
    if running and selfupdate._applied_version(here) != running:
        log.info("记录的代码版本改成 %s（正在用的文件夹 %s）", running, here.name)
        selfupdate._remember_version(here, running)
    note = _read_note(selfupdate._announce_path(here))
    if running and note is not None and int(note.get("version") or 0) > running:
        log.info("丢掉 v%s 的更新通知：正在用的文件夹是 %s，那一版没换上",
                 note.get("version"), here.name)
        selfupdate.take_announcement(here)


def _read_note(path: Path) -> "dict | None":
    """A JSON note's object without consuming it; None when missing or unreadable."""
    try:
        note = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        log.debug("读取更新通知文件 %s 失败（%s: %s）", path, type(exc).__name__, exc)
        log.warning("读取更新通知文件失败", exc_info=True)
        return None
    return note if isinstance(note, dict) else None


# A file of its own, not a state.json field: StateStore only writes registered fields
# (docs/STATE-MODEL.md), and this one belongs to the packaged layout alone.
PIN_FILE = "rolled-back-from.txt"
# 损坏回滚标记时的 fail-closed 锁顶版本，阻止自更新盲目重装刚回滚的坏版
_CORRUPT_PIN_SENTINEL = 99999999999999


def _pinned(code: Path) -> int:
    p = code / "state" / PIN_FILE
    try:
        raw = p.read_text(encoding="ascii").strip()
    except FileNotFoundError:
        return 0
    except OSError as exc:
        log.debug("回滚锁定文件 %s 不可读（%s: %s），保守锁停自更新防重装坏版", p, type(exc).__name__, exc)
        log.error("回滚锁定文件不可读，保守锁停自更新防重装坏版", exc_info=True)
        return _CORRUPT_PIN_SENTINEL
    if not raw:
        return 0
    try:
        return int(raw)
    except ValueError as exc:
        log.debug("回滚锁定文件 %s 内容损坏（%r：%s: %s），保守锁停自更新防重装坏版",
                  p, raw[:40], type(exc).__name__, exc)
        log.error("回滚锁定文件内容损坏，保守锁停自更新防重装坏版", exc_info=True)
        return _CORRUPT_PIN_SENTINEL


def _pin(code: Path, version: int) -> None:
    f = code / "state" / PIN_FILE
    if version:
        _write_whole(f, f"{version}\n")
    else:
        f.unlink(missing_ok=True)


def _is_link(p: Path) -> bool:
    return p.is_symlink() or getattr(os.path, "isjunction", lambda _: False)(p)


def _dotenv_value(env_file: Path, key: str) -> str:
    """按与 ark_relay.__main__ 一致的 Windows 安全规则读取 .env 同名首条非空值。"""
    try:
        text = env_file.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return ""
    except OSError as exc:
        log.debug("读取 %s 失败（%s: %s），退回默认状态目录", env_file, type(exc).__name__, exc)
        log.warning("读取环境配置文件失败，退回默认状态目录", exc_info=True)
        return ""
    try:
        from ark_relay.__main__ import _parse_dotenv_text  # noqa: PLC0415
        return _parse_dotenv_text(text).get(key, "")
    except ImportError:
        pass
    for raw_line in text.removeprefix("\ufeff").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, raw_val = line.partition("=")
        k = k.strip()
        if k != key or any(ch.isspace() for ch in k):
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
    return ""


def state_dir(data: Path) -> Path:
    """The relay's state folder as the relay resolves it: ARK_STATE_DIR from the
    environment (app_main has loaded <data>/.env into it), else from <data>/.env, else
    <data>/state. A relative one is under <data>, where app_main runs (os.chdir(DATA)).

    Every version folder's `state` junction points here, so selfupdate's versions.code
    and the boot's read of cfg.state_dir are one state.json whatever .env says."""
    raw = os.environ.get("ARK_STATE_DIR") or _dotenv_value(data / ".env", "ARK_STATE_DIR")
    p = Path(raw) if raw else data / "state"
    return p if p.is_absolute() else data / p


def _same_dir(a: Path, b: Path) -> bool:
    return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))


def link_state(code: Path, target: Path) -> None:
    """Make `code/state` a directory junction to `target` (state_dir(), created when
    missing). A junction to another folder - .env's ARK_STATE_DIR changed since it was
    made - is made again; only the junction goes, never the data behind it."""
    link = code / "state"
    target.mkdir(parents=True, exist_ok=True)
    if _is_link(link):
        if _same_dir(link, target):
            return
        log.info("版本文件夹的 state 连接改指 %s（ARK_STATE_DIR 变了）", target)
        if os.name == "nt":
            os.rmdir(link)          # a junction: removes the link only
        else:
            link.unlink()
    if link.exists():
        # A real folder here holds selfupdate bookkeeping written before the link
        # existed; move what the data folder does not have yet, then replace it.
        for p in link.iterdir():
            if not (target / p.name).exists():
                shutil.move(str(p), str(target / p.name))
        shutil.rmtree(link)
    if os.name != "nt":
        os.symlink(target, link, target_is_directory=True)   # the tests, off Windows
        return
    subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)],
                   check=True, capture_output=True, timeout=30,
                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def _drop(folder: Path) -> None:
    """Delete a version folder without following its state junction into the data folder."""
    link = folder / "state"
    if _is_link(link):
        if os.name == "nt":
            os.rmdir(link)      # removes the junction only
        else:
            link.unlink()       # the tests' symlink, off Windows
    try:
        shutil.rmtree(folder)
    except FileNotFoundError:
        pass
    except OSError as exc:
        log.debug("清理旧版本目录 %s 失败（%s: %s）", folder, type(exc).__name__, exc)
        log.warning("清理旧版本目录失败", exc_info=True)


def _drop_stale_packages(code: Path) -> list[str]:
    """Remove what a package that became a module left behind in a copied tree.

    The copy starts from the folder in use, so `features/phone/` (once a package) is
    still there after the update wrote `features/phone.py` beside it, and Python
    imports the directory first: the new folder would run the old code. selfupdate
    prunes by the manifest (_unlisted); this needs no manifest and is the second
    layer: under ark_relay, a directory with a `<name>.py` beside it goes, and so
    does a directory left with no file in it (copytree skipped its __pycache__).
    Returns what was removed, relative to `code`.
    """
    top = code / "ark_relay"
    gone: list[str] = []
    if not top.is_dir():
        return gone
    for folder, dirs, _names in os.walk(top):
        for name in sorted(dirs):
            full = Path(folder) / name
            if _is_link(full) or full.is_symlink():
                dirs.remove(name)
                continue
            if name == "__pycache__":
                continue
            shadows = full.with_name(name + ".py").is_file()
            hollow = not any(f for _d, _s, fs in os.walk(full) for f in fs if not f.endswith(".pyc"))
            if shadows or hollow:
                dirs.remove(name)
                shutil.rmtree(full)
                gone.append(full.relative_to(code).as_posix() + "/")
    return gone


def update(here: Path, check) -> list[str]:
    """Bring a copy of the folder in use up to the deployed manifest and switch to it.

    `check` is selfupdate.check. Returns its lines; [] means nothing changed (or the
    round failed and was recorded by check) and the folder in use is untouched.
    """
    app = app_root(here)
    if app is None:
        raise RuntimeError(f"{here} is not a version folder of a packaged install")
    staging = app / "versions" / STAGING
    if staging.exists():
        _drop(staging)
    def skip(folder: str, names: list[str]) -> set[str]:
        top = Path(folder) == here
        return {n for n in names if n == "__pycache__" or (top and n == "state")}

    shutil.copytree(here, staging, ignore=skip)
    link_state(staging, state_dir(data_root()))
    try:
        changed = check(staging)
    except Exception:
        _drop(staging)
        raise
    if not changed:
        _drop(staging)
        # check may have recorded the manifest's version even though nothing needed
        # changing; no switch happened, so the record goes back to the folder in use.
        record_running_version(here)
        return []
    from ark_relay.features import selfupdate  # noqa: PLC0415
    version = "0"
    try:
        if gone := _drop_stale_packages(staging):
            log.info("新版本里清掉改成单文件后留下的旧文件夹: %s", "、".join(gone))
        version = str(selfupdate._applied_version(staging) or 0)
        name, n = version, 0
        while (app / "versions" / name).exists():
            # The same version number came again (a re-deploy): keep another copy.
            n += 1
            name = f"{version}-{n}"
        _flush_tree(staging)
        os.replace(staging, app / "versions" / name)
        _fsync_dir(app / "versions")            # the rename itself
        _set_current(app, name)
        if _pinned(here):
            _pin(here, 0)            # a newer version than the one rolled away from
    except Exception:
        record_running_version(here)
        selfupdate._record_failure(
            here, "新版本的文件已经下载好，换到新版本文件夹那一步出错了（原因见日志）",
            int(version), version_key(here.name)[0], changed)
        if staging.exists():
            _drop(staging)
        raise
    log.info("新版本放进 %s，下次启动用它（原来是 %s）", name, here.name)
    _prune(app, keep={name, here.name})
    return changed


def _prune(app: Path, keep: set[str]) -> None:
    names = versions(app)
    for old in names[:-KEEP_VERSIONS]:
        if old not in keep:
            _drop(app / "versions" / old)


def rollback(app: Path) -> "str | None":
    """Switch current.txt to the version before the one in use. The new name, or None."""
    names = versions(app)
    cur = current(app)
    if cur not in names or names.index(cur) == 0:
        return None
    prev = names[names.index(cur) - 1]
    # Keep the next start from updating straight back into `cur` (record_running_version).
    _pin(app / "versions" / cur, max(version_key(cur)[0], _pinned(app / "versions" / cur)))
    _set_current(app, prev)
    log.warning("退回上一版：%s → %s", cur, prev)
    return prev


def restart_soon(app: Path, popen=subprocess.Popen) -> None:
    """Start the relay again once this process has exited: `launch.py relaunch`, detached,
    waits for the relay's mutex to go and then runs the task (a `schtasks /run` while
    this process lives is ignored).
    """
    cmd = [str(app / "runtime" / "python" / "pythonw.exe"), str(app / "launch.py"), "relaunch"]
    flags = (getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
             | getattr(subprocess, "DETACHED_PROCESS", 0))
    # Out of the task's job object where it allows that, so the end of the task's
    # process cannot take the helper with it.
    try:
        popen(cmd, creationflags=flags | getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0))
    except OSError:
        popen(cmd, creationflags=flags)
