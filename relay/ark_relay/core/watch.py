"""Wake on directory changes instead of asking "anything new yet?".

The deployed Windows service already gets this through pywin32
(FindFirstChangeNotification); this module gives the plain `local` mode
the same behaviour with no dependency at all:

    Windows        FindFirstChangeNotificationW via ctypes
    macOS / BSD    kqueue on the directory descriptor (stdlib select)
    anything else  start() returns False and the caller keeps its
                   alarm-clock cap - degrade into lateness, never into
                   a watcher that pretends to work.

One deliberate asymmetry against the pywin32 path: kqueue watches the
directory entry itself, so a file created inside a nested subdirectory
does not fire it. Acceptable for what kqueue is here - the dev harness
on a Mac - and the caller's interval backstop still exists.
"""
from __future__ import annotations

import atexit
import ctypes
import logging
import os
import select
import threading
import time

from ark_relay.core import config

_monotonic = time.monotonic

log = logging.getLogger("ark.watch")

_WATCHDOG_CHECK_S = 1.0
_WATCHDOG_REBUILD_DELAY_S = 5.0
_ACTIVE_LOCK = threading.Lock()
_ACTIVE_WATCHERS: list["_WatchHandle"] = []


def _dir_identity(path: str) -> "tuple[int, int] | None":
    """返回目录的 (st_dev, st_ino) 标识；目录不存在或不是目录时返回 None。"""
    try:
        st = os.stat(path)
    except OSError:
        return None
    if not os.path.isdir(path):
        return None
    return (st.st_dev, st.st_ino) if st.st_ino else (0, 0)


def _close_observer(obs, timeout: float = 2.0) -> None:
    """安全停止并回收单个 watchdog Observer，释放后台线程与 OS 目录监听句柄。"""
    if obs is None:
        return
    try:
        obs.stop()
    except Exception:  # noqa: BLE001 - 退出/重建清理阶段绝不因停表失败抛异常
        pass
    try:
        if obs.is_alive() and threading.current_thread() is not obs:
            obs.join(timeout=timeout)
    except Exception:  # noqa: BLE001
        pass


class _WatchHandle:
    """追踪单个 watchdog 目录监听器的 Observer 与重建守护线程，支持显式关闭与 atexit 自动清理。"""

    def __init__(self, path: str, wake: threading.Event, stop_event: threading.Event, observer) -> None:
        self.path = path
        self.wake = wake
        self.stop_event = stop_event
        self._lock = threading.Lock()
        self.observer = observer
        self.monitor: threading.Thread | None = None

    def swap_observer(self, new_obs, timeout: float = 2.0) -> None:
        with self._lock:
            old, self.observer = self.observer, new_obs
        _close_observer(old, timeout=timeout)

    def stop(self, timeout: float = 2.0) -> None:
        self.stop_event.set()
        self.swap_observer(None, timeout=timeout)
        mon = self.monitor
        if mon is not None and mon.is_alive() and threading.current_thread() is not mon:
            mon.join(timeout=timeout)
        with _ACTIVE_LOCK:
            if self in _ACTIVE_WATCHERS:
                _ACTIVE_WATCHERS.remove(self)


def active_count() -> int:
    """当前存活的 watchdog 目录监听器数量（供诊断与单测核验零泄漏）。"""
    with _ACTIVE_LOCK:
        return len(_ACTIVE_WATCHERS)


def stop(target=None, *, timeout: float = 2.0) -> int:
    """显式停止匹配的 watchdog 目录监听器（target 可为路径、wake Event 或 None 表示全部），返回停止个数。"""
    with _ACTIVE_LOCK:
        if target is None:
            matched = list(_ACTIVE_WATCHERS)
        else:
            t_str = os.fspath(target) if isinstance(target, (str, os.PathLike)) else None
            matched = [
                h for h in _ACTIVE_WATCHERS
                if (t_str is not None and h.path == t_str) or h.wake is target or h.stop_event is target
            ]
    for h in matched:
        h.stop(timeout=timeout)
    return len(matched)


def stop_all(timeout: float = 2.0) -> None:
    """停止并回收全部活跃 watchdog 监听器与线程（已挂 atexit，进程退出自动清理）。"""
    stop(None, timeout=timeout)


atexit.register(stop_all)


def _watchdog(path: str, wake: threading.Event, *, stop_event: "threading.Event | None" = None) -> bool:
    """使用 watchdog.observers.Observer 跨平台递归监听目录变更（Windows ReadDirectoryChangesW / macOS FSEvents）。

    保存 Observer 句柄供显式 stop()/stop_all()/atexit 彻底回收（零线程与 OS 句柄泄漏），
    并在目录被删除重建或 Observer 意外掉线时自动重建重挂（对齐 _windows/_kqueue 语义）。
    """
    if not os.path.isdir(path):
        return False
    from watchdog.events import FileSystemEventHandler  # noqa: PLC0415
    from watchdog.observers import Observer  # noqa: PLC0415

    class _WakeHandler(FileSystemEventHandler):
        def __init__(self, ev: threading.Event) -> None:
            self._wake = ev

        def on_any_event(self, _event) -> None:
            self._wake.set()

    def _open_observer():
        if not os.path.isdir(path):
            raise FileNotFoundError(path)
        obs = Observer()
        obs.daemon = True
        try:
            obs.schedule(_WakeHandler(wake), path, recursive=True)
            obs.start()
        except Exception:
            _close_observer(obs, timeout=1.0)
            raise
        return obs

    obs = _open_observer()
    ident = _dir_identity(path)
    ev_stop = stop_event if stop_event is not None else threading.Event()
    handle = _WatchHandle(path, wake, ev_stop, obs)

    def _monitor() -> None:
        nonlocal ident
        delay = float(_WATCHDOG_REBUILD_DELAY_S)
        drop_at: float | None = None
        warned_drop_at: float | None = None
        try:
            while not ev_stop.is_set():
                cur_obs = handle.observer
                cur_ident = _dir_identity(path)
                healthy = (
                    cur_obs is not None
                    and cur_obs.is_alive()
                    and cur_ident is not None
                    and (ident is None or cur_ident == ident)
                )
                if healthy:
                    ev_stop.wait(max(0.02, float(_WATCHDOG_CHECK_S)))
                    continue

                # 监听掉了或目录被删/被替换：先关闭旧 Observer 释放句柄，再唤醒调用方做一次兜底扫描
                handle.swap_observer(None, timeout=2.0)
                wake.set()
                if ev_stop.is_set():
                    break

                # 若目录此刻已重建（如删后立刻重建、新 inode），先立即尝试重挂一次
                if os.path.isdir(path):
                    try:
                        rebuilt = _open_observer()
                    except Exception:  # noqa: BLE001
                        rebuilt = None
                    if rebuilt is not None:
                        handle.swap_observer(rebuilt, timeout=1.0)
                        ident = _dir_identity(path)
                        log.info("目录监听已重建")
                        delay = float(_WATCHDOG_REBUILD_DELAY_S)
                        drop_at = None
                        warned_drop_at = None
                        wake.set()
                        continue

                if drop_at is None:
                    drop_at = _monotonic()
                # 同一次断线只打 1 条 WARNING，其余重试仅记 INFO（对齐 _windows/_kqueue）
                if warned_drop_at != drop_at:
                    warned_drop_at = drop_at
                    log.warning("目录监听掉了，%.0f 秒后重建；期间靠定时兜底", delay)
                else:
                    log.info("目录监听仍未重建，%.0f 秒后再试；期间靠定时兜底", delay)
                if ev_stop.wait(delay):
                    break
                try:
                    rebuilt = _open_observer()
                except Exception:  # noqa: BLE001
                    rebuilt = None
                if rebuilt is not None:
                    handle.swap_observer(rebuilt, timeout=1.0)
                    ident = _dir_identity(path)
                    log.info("目录监听已重建")
                    delay = float(_WATCHDOG_REBUILD_DELAY_S)
                    drop_at = None
                    warned_drop_at = None
                    wake.set()
                else:
                    delay = min(delay * 2, 60.0)
        finally:
            handle.swap_observer(None, timeout=2.0)
            with _ACTIVE_LOCK:
                if handle in _ACTIVE_WATCHERS:
                    _ACTIVE_WATCHERS.remove(handle)

    mon = threading.Thread(target=_monitor, name="dir-watch-wd", daemon=True)
    handle.monitor = mon
    with _ACTIVE_LOCK:
        _ACTIVE_WATCHERS.append(handle)
    mon.start()
    return True


def start(path, wake: threading.Event, *, stop_event: "threading.Event | None" = None) -> bool:
    """Set `wake` whenever `path` changes. True when a watcher is live."""
    target = str(path)
    if not os.path.isdir(target):
        return False
    try:
        if _watchdog(target, wake, stop_event=stop_event):
            return True
    except ImportError:
        pass
    except Exception:
        log.debug("watchdog 目录监听启动失败，退回原生目录监听", exc_info=True)
    try:
        if config.IS_WINDOWS:
            return _windows(target, wake)
        if hasattr(select, "kqueue"):
            return _kqueue(target, wake)
    except Exception:
        log.exception("目录监听启动失败，退回定时扫描")
    return False


def _windows(path: str, wake: threading.Event) -> bool:
    k = ctypes.windll.kernel32
    # Explicit signatures: the default int return truncates a 64-bit HANDLE.
    k.FindFirstChangeNotificationW.restype = ctypes.c_void_p
    k.FindFirstChangeNotificationW.argtypes = [
        ctypes.c_wchar_p, ctypes.c_int, ctypes.c_uint32]
    k.WaitForSingleObject.restype = ctypes.c_uint32
    k.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    k.FindNextChangeNotification.restype = ctypes.c_int
    k.FindNextChangeNotification.argtypes = [ctypes.c_void_p]
    k.FindCloseChangeNotification.restype = ctypes.c_int
    k.FindCloseChangeNotification.argtypes = [ctypes.c_void_p]

    file_name, last_write = 0x01, 0x10

    def _open():
        h = k.FindFirstChangeNotificationW(path, True, file_name | last_write)
        return None if not h or h == ctypes.c_void_p(-1).value else h

    handle = _open()
    if handle is None:
        return False

    def run() -> None:
        # Rebuild the handle when it drops; otherwise only the interval backstop
        # would be left for the rest of the process.
        nonlocal handle
        infinite = 0xFFFFFFFF
        delay = 5.0
        drop_at: float | None = None
        warned_drop_at: float | None = None
        while True:
            while handle is not None:
                if k.WaitForSingleObject(handle, infinite) != 0:
                    break
                wake.set()
                if not k.FindNextChangeNotification(handle):
                    break
            if handle is not None:
                k.FindCloseChangeNotification(handle)
            handle = None
            wake.set()          # Make the caller run one backstop scan right away
            if drop_at is None:
                drop_at = _monotonic()
            # one fault, one push: one directory watcher outage starting at drop_at
            if warned_drop_at != drop_at:
                warned_drop_at = drop_at
                log.warning("目录监听掉了，%.0f 秒后重建；期间靠定时兜底", delay)
            else:
                log.info("目录监听仍未重建，%.0f 秒后再试；期间靠定时兜底", delay)
            time.sleep(delay)
            handle = _open()
            if handle is not None:
                log.info("目录监听已重建")
                delay = 5.0
                drop_at = None
                warned_drop_at = None
            else:
                delay = min(delay * 2, 60.0)

    threading.Thread(target=run, name="dir-watch", daemon=True).start()
    return True


def _kqueue(path: str, wake: threading.Event) -> bool:
    def _open():
        new_fd = os.open(path, os.O_RDONLY)
        new_kq = None
        try:
            new_kq = select.kqueue()
            ev = select.kevent(
                new_fd, filter=select.KQ_FILTER_VNODE,
                flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR,
                fflags=select.KQ_NOTE_WRITE | select.KQ_NOTE_EXTEND)
            new_kq.control([ev], 0, 0)
        except Exception:
            if new_kq is not None:
                try:
                    new_kq.close()
                except OSError:
                    pass
            try:
                os.close(new_fd)
            except OSError:
                pass
            raise
        return new_fd, new_kq

    fd: int | None
    fd, kq = _open()

    def _close() -> None:
        nonlocal fd, kq
        cur_kq, kq = kq, None
        cur_fd, fd = fd, None
        if cur_kq is not None:
            try:
                cur_kq.close()
            except OSError:
                pass
        if cur_fd is not None:
            try:
                os.close(cur_fd)
            except OSError:
                pass

    def run() -> None:
        # Same as above: rebuild when it drops, do not just return.
        nonlocal fd, kq
        delay = 5.0
        drop_at: float | None = None
        warned_drop_at: float | None = None
        while True:
            if kq is not None:
                try:
                    while True:
                        if kq.control(None, 1, None):
                            wake.set()
                except OSError:
                    pass
                _close()
            wake.set()
            if drop_at is None:
                drop_at = _monotonic()
            # one fault, one push: one directory watcher outage starting at drop_at
            if warned_drop_at != drop_at:
                warned_drop_at = drop_at
                log.warning("目录监听掉了，%.0f 秒后重建；期间靠定时兜底", delay)
            else:
                log.info("目录监听仍未重建，%.0f 秒后再试；期间靠定时兜底", delay)
            time.sleep(delay)
            try:
                fd, kq = _open()
                log.info("目录监听已重建")
                delay = 5.0
                drop_at = None
                warned_drop_at = None
            except OSError:
                delay = min(delay * 2, 60.0)

    threading.Thread(target=run, name="dir-watch", daemon=True).start()
    return True
