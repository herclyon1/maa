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

# 兼容旧单测保留的模块属性名（事件驱动监控不再做 1s os.stat 轮询）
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
    """追踪单个目录监听器（watchdog / Win32 / kqueue）的句柄与线程，支持显式关闭与 atexit 自动清理。"""

    def __init__(self, path: str, wake: threading.Event, stop_event: threading.Event, observer=None,
                 *, parent_observer=None, recheck: "threading.Event | None" = None,
                 on_stop=None) -> None:
        self.path = path
        self.wake = wake
        self.stop_event = stop_event
        self._lock = threading.Lock()
        self.observer = observer
        self.parent_observer = parent_observer
        self.recheck = recheck
        self._on_stop = on_stop
        self.monitor: threading.Thread | None = None

    def swap_observer(self, new_obs, timeout: float = 2.0) -> None:
        with self._lock:
            old, self.observer = self.observer, new_obs
        _close_observer(old, timeout=timeout)

    def stop(self, timeout: float = 2.0) -> None:
        self.stop_event.set()
        if self.recheck is not None:
            self.recheck.set()
        if self._on_stop is not None:
            try:
                self._on_stop()
            except Exception:  # noqa: BLE001
                pass
        self.swap_observer(None, timeout=timeout)
        with self._lock:
            p_obs, self.parent_observer = self.parent_observer, None
        _close_observer(p_obs, timeout=timeout)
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

    纯事件驱动（无 1 秒 os.stat 轮询）：通过父目录事件与 Observer 生命周期事件感知目录被删/重建或
    Observer 掉线，并在 stop()/stop_all()/atexit 时彻底回收全部线程与句柄。
    """
    if not os.path.isdir(path):
        return False
    from watchdog.events import FileSystemEventHandler  # noqa: PLC0415
    from watchdog.observers import Observer  # noqa: PLC0415

    abs_target = os.path.abspath(path)
    norm_target = os.path.normcase(abs_target)
    parent_dir = os.path.dirname(abs_target)
    ev_stop = stop_event if stop_event is not None else threading.Event()
    recheck = threading.Event()

    class _WakeHandler(FileSystemEventHandler):
        def __init__(self, ev: threading.Event) -> None:
            self._wake = ev

        def on_any_event(self, _event) -> None:
            self._wake.set()

        def on_deleted(self, event) -> None:
            src = os.path.normcase(os.path.abspath(str(getattr(event, "src_path", "") or "")))
            if src == norm_target or not os.path.isdir(abs_target):
                recheck.set()

        def on_moved(self, event) -> None:
            src = os.path.normcase(os.path.abspath(str(getattr(event, "src_path", "") or "")))
            if src == norm_target or not os.path.isdir(abs_target):
                recheck.set()

    class _ParentHandler(FileSystemEventHandler):
        """监听父目录（非递归）：仅在目标目录自身被删除、移走或新建时唤醒重建，零定时轮询。"""

        def _hit(self, event) -> bool:
            src = os.path.normcase(os.path.abspath(str(getattr(event, "src_path", "") or "")))
            dst = os.path.normcase(os.path.abspath(str(getattr(event, "dest_path", "") or ""))) if getattr(event, "dest_path", None) else ""
            return src == norm_target or dst == norm_target

        def on_deleted(self, event) -> None:
            if self._hit(event):
                recheck.set()

        def on_moved(self, event) -> None:
            if self._hit(event):
                recheck.set()

        def on_created(self, event) -> None:
            if self._hit(event):
                recheck.set()

    def _open_observer():
        if not os.path.isdir(abs_target):
            raise FileNotFoundError(abs_target)
        obs = Observer()
        obs.daemon = True
        try:
            obs.schedule(_WakeHandler(wake), abs_target, recursive=True)
            obs.start()
        except Exception:
            _close_observer(obs, timeout=1.0)
            raise
        return obs

    def _open_parent_observer():
        if not parent_dir or parent_dir == abs_target or not os.path.isdir(parent_dir):
            return None
        p_obs = Observer()
        p_obs.daemon = True
        try:
            p_obs.schedule(_ParentHandler(), parent_dir, recursive=False)
            p_obs.start()
            return p_obs
        except Exception:
            log.debug("父目录监听启动失败：%s", parent_dir)
            log.info("上级目录变动通知没挂上，仅保留当前目录通知", exc_info=True)
            _close_observer(p_obs, timeout=1.0)
            return None

    obs = _open_observer()
    parent_obs = _open_parent_observer()
    ident = _dir_identity(abs_target)
    handle = _WatchHandle(path, wake, ev_stop, obs, parent_observer=parent_obs, recheck=recheck)

    def _watch_obs_exit(cur_obs) -> None:
        """零轮询等待 Observer 线程自然/异常退出后立刻唤醒监控线程重挂。"""
        def _joiner() -> None:
            try:
                cur_obs.join()
            except Exception:  # noqa: BLE001
                pass
            recheck.set()
        threading.Thread(target=_joiner, name="dir-watch-join", daemon=True).start()

    _watch_obs_exit(obs)

    def _monitor() -> None:
        nonlocal ident
        delay = float(_WATCHDOG_REBUILD_DELAY_S)
        drop_at: float | None = None
        warned_drop_at: float | None = None
        try:
            while not ev_stop.is_set():
                cur_obs = handle.observer
                cur_ident = _dir_identity(abs_target)
                healthy = (
                    cur_obs is not None
                    and cur_obs.is_alive()
                    and cur_ident is not None
                    and (ident is None or cur_ident == ident)
                )
                if healthy:
                    # 纯事件阻塞等待（目录事件 / Observer 退出 / stop_event 任一即唤醒），绝不每秒 stat 轮询
                    recheck.wait()
                    recheck.clear()
                    continue

                # 监听掉了或目录被删/被替换：先关闭旧 Observer 释放句柄，再唤醒调用方做一次兜底扫描
                handle.swap_observer(None, timeout=2.0)
                wake.set()
                if ev_stop.is_set():
                    break

                # 若目录此刻已重建（如删后立刻重建、新 inode），先立即尝试重挂一次
                if os.path.isdir(abs_target):
                    try:
                        rebuilt = _open_observer()
                    except Exception:
                        log.debug("目录监听即时重建失败：%s", abs_target)
                        log.info("目录变动通知即时重建失败", exc_info=True)
                        rebuilt = None
                    if rebuilt is not None:
                        handle.swap_observer(rebuilt, timeout=1.0)
                        _watch_obs_exit(rebuilt)
                        ident = _dir_identity(abs_target)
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
                # 等待期间若目录被重新建出来（父目录 on_created）或收到 stop，立刻提前唤醒
                recheck.wait(timeout=delay)
                recheck.clear()
                if ev_stop.is_set():
                    break
                try:
                    rebuilt = _open_observer()
                except Exception:
                    log.debug("目录监听重试重建失败：%s", abs_target)
                    log.info("目录变动通知重试重建失败", exc_info=True)
                    rebuilt = None
                if rebuilt is not None:
                    handle.swap_observer(rebuilt, timeout=1.0)
                    _watch_obs_exit(rebuilt)
                    ident = _dir_identity(abs_target)
                    log.info("目录监听已重建")
                    delay = float(_WATCHDOG_REBUILD_DELAY_S)
                    drop_at = None
                    warned_drop_at = None
                    wake.set()
                else:
                    delay = min(delay * 2, 60.0)
        finally:
            handle.swap_observer(None, timeout=2.0)
            with handle._lock:
                p_obs, handle.parent_observer = handle.parent_observer, None
            _close_observer(p_obs, timeout=2.0)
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
        log.info("目录变动通知组件启动失败，改用系统自带通知", exc_info=True)
    try:
        if config.IS_WINDOWS:
            return _windows(target, wake, stop_event=stop_event)
        if hasattr(select, "kqueue"):
            return _kqueue(target, wake, stop_event=stop_event)
    except Exception:
        log.exception("目录监听启动失败，退回定时扫描")
    return False


def _windows(path: str, wake: threading.Event, *, stop_event: "threading.Event | None" = None) -> bool:
    k = ctypes.windll.kernel32
    # Explicit signatures: the default int return truncates a 64-bit HANDLE.
    k.FindFirstChangeNotificationW.restype = ctypes.c_void_p
    k.FindFirstChangeNotificationW.argtypes = [
        ctypes.c_wchar_p, ctypes.c_int, ctypes.c_uint32]
    k.FindNextChangeNotification.restype = ctypes.c_int
    k.FindNextChangeNotification.argtypes = [ctypes.c_void_p]
    k.FindCloseChangeNotification.restype = ctypes.c_int
    k.FindCloseChangeNotification.argtypes = [ctypes.c_void_p]

    has_multi = (
        hasattr(ctypes, "POINTER")
        and all(hasattr(k, fn) for fn in ("WaitForMultipleObjects", "CreateEventW", "SetEvent", "CloseHandle"))
    )
    if has_multi:
        k.WaitForMultipleObjects.restype = ctypes.c_uint32
        k.WaitForMultipleObjects.argtypes = [
            ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p), ctypes.c_int, ctypes.c_uint32]
        k.CreateEventW.restype = ctypes.c_void_p
        k.CreateEventW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_wchar_p]
        k.SetEvent.restype = ctypes.c_int
        k.SetEvent.argtypes = [ctypes.c_void_p]
        k.CloseHandle.restype = ctypes.c_int
        k.CloseHandle.argtypes = [ctypes.c_void_p]
    else:
        k.WaitForSingleObject.restype = ctypes.c_uint32
        k.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]

    file_name, dir_name, last_write = 0x01, 0x02, 0x10

    def _open():
        h = k.FindFirstChangeNotificationW(path, True, file_name | dir_name | last_write)
        return None if not h or h == ctypes.c_void_p(-1).value else h

    handle = _open()
    if handle is None:
        return False
    stop_h = None
    if has_multi:
        stop_h = k.CreateEventW(None, 1, 0, None)
        if not stop_h:
            k.FindCloseChangeNotification(handle)
            return False

    ev_stop = stop_event if stop_event is not None else threading.Event()
    stop_h_lock = threading.Lock()
    stop_h_closed = False
    if stop_h and ev_stop.is_set():
        k.SetEvent(stop_h)

    def _signal_stop() -> None:
        with stop_h_lock:
            if stop_h and not stop_h_closed:
                k.SetEvent(stop_h)

    def _close_stop_h() -> None:
        nonlocal stop_h_closed
        with stop_h_lock:
            if stop_h and not stop_h_closed:
                stop_h_closed = True
                k.CloseHandle(stop_h)

    watch_handle = _WatchHandle(path, wake, ev_stop, on_stop=_signal_stop if stop_h else None)

    def run() -> None:
        # Rebuild the handle when it drops; exit cleanly when stop_event is set.
        nonlocal handle
        infinite = 0xFFFFFFFF
        delay = 5.0
        drop_at: float | None = None
        warned_drop_at: float | None = None
        try:
            while not ev_stop.is_set():
                while handle is not None and not ev_stop.is_set():
                    if stop_h:
                        arr = (ctypes.c_void_p * 2)(stop_h, handle)
                        res = k.WaitForMultipleObjects(2, arr, 0, infinite)
                        if res == 0:
                            ev_stop.set()
                            break
                        if res != 1:
                            break
                    else:
                        if k.WaitForSingleObject(handle, infinite) != 0:
                            break
                    wake.set()
                    if not k.FindNextChangeNotification(handle):
                        break
                if handle is not None:
                    k.FindCloseChangeNotification(handle)
                handle = None
                if ev_stop.is_set():
                    break
                wake.set()          # Make the caller run one backstop scan right away
                if drop_at is None:
                    drop_at = _monotonic()
                if warned_drop_at != drop_at:
                    warned_drop_at = drop_at
                    from ark_relay.features import errwatch  # noqa: PLC0415
                    log.warning("目录监听掉了，%.0f 秒后重建；期间靠定时兜底", delay, extra=errwatch.no_hold())
                else:
                    log.info("目录监听仍未重建，%.0f 秒后再试；期间靠定时兜底", delay)
                if stop_event is not None:
                    if ev_stop.wait(delay):
                        break
                else:
                    time.sleep(delay)
                handle = _open()
                if handle is not None:
                    log.info("目录监听已重建")
                    delay = 5.0
                    drop_at = None
                    warned_drop_at = None
                else:
                    delay = min(delay * 2, 60.0)
        finally:
            if handle is not None:
                k.FindCloseChangeNotification(handle)
                handle = None
            _close_stop_h()
            with _ACTIVE_LOCK:
                if watch_handle in _ACTIVE_WATCHERS:
                    _ACTIVE_WATCHERS.remove(watch_handle)

    t = threading.Thread(target=run, name="dir-watch", daemon=True)
    watch_handle.monitor = t
    with _ACTIVE_LOCK:
        _ACTIVE_WATCHERS.append(watch_handle)
    t.start()
    return True


def _kqueue(path: str, wake: threading.Event, *, stop_event: "threading.Event | None" = None) -> bool:
    use_pipe = stop_event is not None and hasattr(select, "KQ_FILTER_READ")
    pipe_r = pipe_w = -1
    pipe_closed = threading.Event()
    pipe_lock = threading.Lock()
    if use_pipe:
        pipe_r, pipe_w = os.pipe()
        os.set_blocking(pipe_r, False)
        os.set_blocking(pipe_w, False)

    def _wake_pipe() -> None:
        if use_pipe:
            with pipe_lock:
                if not pipe_closed.is_set():
                    try:
                        os.write(pipe_w, b"x")
                    except OSError:
                        pass

    def _close_pipes() -> None:
        if use_pipe:
            with pipe_lock:
                if not pipe_closed.is_set():
                    pipe_closed.set()
                    for pfd in (pipe_r, pipe_w):
                        try:
                            os.close(pfd)
                        except OSError:
                            pass

    note_gone = getattr(select, "KQ_NOTE_DELETE", 0) | getattr(select, "KQ_NOTE_RENAME", 0)

    def _open():
        new_fd = os.open(path, os.O_RDONLY)
        new_kq = None
        try:
            new_kq = select.kqueue()
            evs = [
                select.kevent(
                    new_fd, filter=select.KQ_FILTER_VNODE,
                    flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR,
                    fflags=(select.KQ_NOTE_WRITE | select.KQ_NOTE_EXTEND | note_gone)),
            ]
            if use_pipe:
                evs.append(
                    select.kevent(
                        pipe_r, filter=select.KQ_FILTER_READ,
                        flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR)
                )
            new_kq.control(evs, 0, 0)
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
    try:
        fd, kq = _open()
    except Exception:
        _close_pipes()
        raise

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

    ev_stop = stop_event if stop_event is not None else threading.Event()
    watch_handle = _WatchHandle(path, wake, ev_stop, on_stop=_wake_pipe if use_pipe else None)

    def run() -> None:
        # Same as above: rebuild when it drops; exit cleanly when stop_event is set.
        nonlocal fd, kq
        delay = 5.0
        drop_at: float | None = None
        warned_drop_at: float | None = None
        try:
            while not ev_stop.is_set():
                drop_exc: BaseException | None = None
                if kq is not None:
                    try:
                        while not ev_stop.is_set():
                            ready = kq.control(None, 2 if use_pipe else 1, None)
                            stopped = False
                            for ev in ready:
                                if use_pipe and getattr(ev, "ident", None) == pipe_r:
                                    stopped = True
                                else:
                                    wake.set()
                                    if note_gone and (getattr(ev, "fflags", 0) & note_gone):
                                        raise OSError("目标目录已删除或改名")
                            if stopped:
                                ev_stop.set()
                                break
                    except OSError as exc:
                        drop_exc = exc
                    _close()
                if ev_stop.is_set():
                    break
                wake.set()
                if drop_at is None:
                    drop_at = _monotonic()
                if warned_drop_at != drop_at:
                    warned_drop_at = drop_at
                    from ark_relay.features import errwatch  # noqa: PLC0415
                    log.warning("目录监听掉了，%.0f 秒后重建；期间靠定时兜底", delay, exc_info=drop_exc, extra=errwatch.no_hold())
                else:
                    log.info("目录监听仍未重建，%.0f 秒后再试；期间靠定时兜底", delay, exc_info=drop_exc)
                if stop_event is not None:
                    if ev_stop.wait(delay):
                        break
                else:
                    time.sleep(delay)
                try:
                    fd, kq = _open()
                    log.info("目录监听已重建")
                    delay = 5.0
                    drop_at = None
                    warned_drop_at = None
                except OSError:
                    log.info("目录监听仍未重建（%s），下次退避再试", path, exc_info=True)
                    delay = min(delay * 2, 60.0)
        finally:
            _close()
            _close_pipes()
            with _ACTIVE_LOCK:
                if watch_handle in _ACTIVE_WATCHERS:
                    _ACTIVE_WATCHERS.remove(watch_handle)

    t = threading.Thread(target=run, name="dir-watch", daemon=True)
    watch_handle.monitor = t
    with _ACTIVE_LOCK:
        _ACTIVE_WATCHERS.append(watch_handle)
    t.start()
    return True
