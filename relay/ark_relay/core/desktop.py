"""桌面交互、本地 WinRT OCR 与进程查询/终止（进程层统一走 Win32 原生 winproc，零 WMI COM / 零裸 taskkill）。"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError
from contextlib import contextmanager, nullcontext
import asyncio
import json
import logging
import math
import re
import shutil
import sys
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from ark_relay.core import config as _config, winproc
from ark_relay.core.config import SERVER_TZ, atomic_write_text

_log_procs = logging.getLogger("ark.procs")

# 进程枚举失败时的重试次数与间隔；同一次不可读故障期间只发 1 条 WARNING，恢复时复原状态。
ATTEMPTS = 3
PAUSE_SECONDS = 3.0
_sleep = time.sleep
_state = {"warned": False, "why": ""}   # 每次不可读故障最多推 1 条群告警


def last_failure() -> str:
    """最近一次 python_processes 返回 None 的白话原因；上次成功后清空为 ''。"""
    return _state["why"]


def python_processes(*, warn: bool = True,
                     hosts: "tuple[str, ...]" = ("python.exe",)) -> "list[tuple[int, str]] | None":
    """返回所有指定 Python 宿主进程的 (pid, 完整命令行) 列表；全部尝试都读不到时返回 None。

    - hosts 默认仅查 python.exe；传入 config.PYTHON_HOSTS 时同时涵盖 pythonw.exe（OK-WW 宿主）；
    - 底层直接走 Win32 原生 winproc（psutil），不再初始化 COM 或查询 winmgmts，彻底杜绝 COM 崩溃；
    - warn=False 留给开机自检等自行汇总报警的调用方，同样计入本次故障已报，避免后续重复刷群。
    """
    host_tuple, whys = tuple(hosts), []
    for i in range(ATTEMPTS):
        try:
            state, infos = winproc.find_by_name(host_tuple)
            if state is winproc.ProcState.UNKNOWN:
                rows, why = None, "进程表不可读（UNKNOWN）"
            else:
                rows, why = [(p.pid, " ".join(p.cmdline) if p.cmdline else p.exe) for p in infos], ""
        except Exception as exc:  # noqa: BLE001 - 任何系统层异常转成纯文本原因，保证不抛崩溃
            rows, why = None, f"{type(exc).__name__}: {exc}"
        if rows is not None:
            if whys:
                # 瞬态查进程表重试成功：记 info（不进日报、不刷群）；全部尝试失败时在下方打 warning 直推企微群。
                _log_procs.info("程序列表第 %d 次读到了（之前：%s）", i + 1, "、".join(whys))
            _state.update(warned=False, why="")
            return rows
        whys.append(why)
        _log_procs.info("程序列表这次没读到（第 %d 次，%s）", i + 1, why)
        if i + 1 < ATTEMPTS:
            _sleep(PAUSE_SECONDS)
    _state["why"] = f"试了 {len(whys)} 次都失败（{'、'.join(whys)}）"
    already, _state["warned"] = _state["warned"], True
    if warn and not already:
        _log_procs.warning("程序列表读不到：试了 %d 次都失败（%s）", len(whys), "、".join(whys))
    return None


log = logging.getLogger("ark.desktop")

# PowerShell 7 默认安装路径（零 PowerShell 5.1 回退；Windows 侧优先从注册表动态取最高版本）
PWSH = Path(r"C:\Program Files\PowerShell\7\pwsh.exe")
# Windows 全局跨进程桌面排他锁名：统一串行化桌面读屏/点击/截图/启动器/亮屏，防止多进程互相抢前台焦点
DESKTOP_LOCK_NAME = r"Global\ArkRelayDesktopLock"
_WAIT_ABANDONED = 0x00000080
_ERROR_ACCESS_DENIED = 5
_SYNCHRONIZE = 0x00100000
_RUN_LOCK = threading.Lock()
_DESKTOP_LOCK_TL = threading.local()
# 测试可替换此钩子模拟 Windows kernel32 跨进程排他锁行为
_WIN_LOCK_BACKEND = None
_OCR_POOL_LOCK = threading.Lock()
_OCR_POOL: ThreadPoolExecutor | None = None
_OCR_HUNG_WORKERS = 0
_OCR_MAX_HUNG_WORKERS = 2


@contextmanager
def acquire_desktop_lock(timeout: float = 90.0, *, name: str = DESKTOP_LOCK_NAME):
    """全局跨进程桌面排他锁（同线程可重入，跨线程与跨进程严格串行）。

    - Windows 生产环境：先取进程内锁，再持 Win32 命名排他锁 Global\\ArkRelayDesktopLock；
    - 非 Windows（macOS/Linux 单测环境）：自动降级为进程内锁并严格支持 timeout 超时。
    """
    if (depth := getattr(_DESKTOP_LOCK_TL, "depth", 0)) > 0:
        _DESKTOP_LOCK_TL.depth = depth + 1
        try:
            yield
        finally:
            _DESKTOP_LOCK_TL.depth = depth
        return

    wait_s = max(0.0, float(timeout))
    deadline = time.monotonic() + wait_s
    if not _RUN_LOCK.acquire(timeout=wait_s):
        log.debug("进程内桌面排他锁等待超时（%.1f 秒）", timeout)
        raise TimeoutError("桌面操作排他锁等待超时")
    win_handle, k32 = 0, None
    try:
        if (_config.IS_WINDOWS and sys.platform == "win32") or _WIN_LOCK_BACKEND is not None:
            import ctypes  # noqa: PLC0415
            if _WIN_LOCK_BACKEND is not None:
                k32 = _WIN_LOCK_BACKEND
            else:
                from ctypes import wintypes as wt  # noqa: PLC0415
                k32 = ctypes.WinDLL("kernel32", use_last_error=True)
                for fn_name, args, res_t in (
                    ("CreateMutexW", [wt.LPVOID, wt.BOOL, wt.LPCWSTR], wt.HANDLE),
                    ("OpenMutexW", [wt.DWORD, wt.BOOL, wt.LPCWSTR], wt.HANDLE),
                    ("WaitForSingleObject", [wt.HANDLE, wt.DWORD], wt.DWORD),
                    ("ReleaseMutex", [wt.HANDLE], wt.BOOL),
                    ("CloseHandle", [wt.HANDLE], wt.BOOL),
                ):
                    fn = getattr(k32, fn_name)
                    fn.argtypes, fn.restype = args, res_t
            left = max(0.0, deadline - time.monotonic())
            handle = k32.CreateMutexW(None, False, name)
            if not handle:
                err = ctypes.get_last_error() if _WIN_LOCK_BACKEND is None else getattr(k32, "last_error", 0)
                if err == _ERROR_ACCESS_DENIED:
                    handle = k32.OpenMutexW(_SYNCHRONIZE | 0x00000001, False, name)
                if not handle:
                    log.debug("无法创建或打开桌面排他锁 %s（错误码 %s）", name, err)
                    raise OSError("无法打开桌面操作排他锁")
            res = k32.WaitForSingleObject(handle, int(left * 1000))
            if res in (0x00000000, _WAIT_ABANDONED):
                if res == _WAIT_ABANDONED:
                    log.info("桌面操作排他锁：上次持有方异常退出，已安全接管")
                win_handle = handle
            else:
                k32.CloseHandle(handle)
                if res == 0x00000102:
                    log.debug("等待桌面排他锁 %s 超时（%.1f 秒）", name, left)
                    raise TimeoutError("桌面操作排他锁等待超时")
                log.debug("等待桌面排他锁 %s 失败（返回值 0x%X）", name, res)
                raise OSError("等待桌面操作排他锁失败")
        _DESKTOP_LOCK_TL.depth = 1
        try:
            yield
        finally:
            _DESKTOP_LOCK_TL.depth = 0
    finally:
        if win_handle and k32 is not None:
            try:
                try:
                    k32.ReleaseMutex(win_handle)
                finally:
                    k32.CloseHandle(win_handle)
            except Exception:
                log.debug("释放桌面操作排他锁句柄失败", exc_info=True)
        _RUN_LOCK.release()


def resolve_pwsh() -> Path:
    """动态解析游戏机上已安装的最新版 PowerShell 7（pwsh.exe），严禁回退 PowerShell 5.1。

    查找顺序：
    1. Windows 注册表 HKLM\\SOFTWARE\\Microsoft\\PowerShellCore\\InstalledVersions\\* 中语义版本最高的 InstallDir\\pwsh.exe；
    2. 滚动安装路径 C:\\Program Files\\PowerShell\\7\\pwsh.exe；
    3. PATH 中的 pwsh / pwsh.exe。
    """
    if _config.IS_WINDOWS:
        try:
            import winreg  # noqa: PLC0415 - 仅在 Windows 上存在

            best: tuple[tuple[int, ...], Path] | None = None
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\PowerShellCore\InstalledVersions") as key:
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
                            cand = Path(str(winreg.QueryValueEx(sk, "InstallDir")[0])) / "pwsh.exe"
                    except OSError:
                        continue
                    if cand.is_file():
                        ver_k = tuple(int(x) for x in re.findall(r"\d+", str(ver_s or ""))) or (0,)
                        if best is None or ver_k > best[0]:
                            best = (ver_k, cand)
            if best is not None:
                return best[1]
        except FileNotFoundError:
            pass
        except OSError as exc:
            log.debug("读取注册表里的 PowerShell 7 安装路径失败：%s", exc)
            log.info("读取注册表里的脚本运行程序安装路径失败，改按默认位置查找", exc_info=True)
    if PWSH.is_file():
        return PWSH
    if found := shutil.which("pwsh"):
        return Path(found)
    if _config.IS_WINDOWS:
        log.debug("未找到 pwsh.exe，退回默认路径 %s", PWSH)
        log.info("未找到已安装的脚本运行程序，改按默认位置查找")
    return PWSH


def _deskew_rect(x1: float, y1: float, x2: float, y2: float,
                 angle_deg: float, width: int, height: int) -> tuple[int, int, int, int]:
    """当 Windows.Media.Ocr 返回非零 TextAngle 时，把纠偏坐标系下的文字框旋回原图像素坐标。

    不旋回时，倾斜的启动器背景（TextAngle=-5.6 度）会让「开始游戏」偏下约 40 像素误点到「DirectX 11 启动」。
    """
    if abs(angle_deg) > 0.01 and x2 > x1:
        rad = math.radians(angle_deg)
        cos_a, sin_a = math.cos(rad), math.sin(rad)
        cx, cy = width / 2.0, height / 2.0
        pts = [(cx + (px - cx) * cos_a - (py - cy) * sin_a, cy + (px - cx) * sin_a + (py - cy) * cos_a)
               for px, py in ((x1, y1), (x2, y1), (x1, y2), (x2, y2))]
        x1, y1 = min(p[0] for p in pts), min(p[1] for p in pts)
        x2, y2 = max(p[0] for p in pts), max(p[1] for p in pts)
    return int(x1), int(y1), int(x2 - x1), int(y2 - y1)


async def _winrt_ocr_lines_async(path: Path) -> list[dict]:
    """使用 Python 原生 WinRT（Windows.Media.Ocr）异步识别一张本地图片并返回带像素坐标的行列表。"""
    from winrt.windows.globalization import Language  # noqa: PLC0415 - Windows 专用依赖
    from winrt.windows.graphics.imaging import BitmapDecoder  # noqa: PLC0415
    from winrt.windows.media.ocr import OcrEngine  # noqa: PLC0415
    from winrt.windows.storage import FileAccessMode, StorageFile  # noqa: PLC0415

    storage_file = await StorageFile.get_file_from_path_async(str(Path(path).resolve()))
    stream = await storage_file.open_async(FileAccessMode.READ)
    try:
        bmp = await (await BitmapDecoder.create_async(stream)).get_software_bitmap_async()
        engine = OcrEngine.try_create_from_language(Language("zh-Hans-CN"))
        if engine is None:
            raise RuntimeError("OCR 引擎建不起来（zh-Hans-CN）")
        res = await engine.recognize_async(bmp)
        ang = float(res.text_angle) if res.text_angle is not None else 0.0
        w_px, h_px = int(bmp.pixel_width), int(bmp.pixel_height)
        lines: list[dict] = []
        for line in res.lines:
            if not (words := list(line.words)):
                continue
            rects = [w.bounding_rect for w in words]
            bx, by, bw, bh = _deskew_rect(
                min(r.x for r in rects), min(r.y for r in rects),
                max(r.x + r.width for r in rects), max(r.y + r.height for r in rects),
                ang, w_px, h_px,
            )
            lines.append({"text": "".join(w.text for w in words), "x": bx, "y": by, "w": bw, "h": bh})
        return lines
    finally:
        stream.close()


def _winrt_ocr_lines(path: Path) -> list[dict]:
    """同步封装 WinRT OCR 识别，返回 [{'text','x','y','w','h'}, ...]。"""
    return asyncio.run(_winrt_ocr_lines_async(path))


_CONTRAST_LUT = [min(255, max(0, int(v * 3.0 - 255))) for v in range(256)]


def _focus_window(focus: str) -> "tuple[bool, tuple[int, int, int, int] | None, str]":
    """在当前交互桌面（Session 1）按进程名或 title:子串定位并置前台目标窗口。"""
    import win32gui  # noqa: PLC0415 - Windows only
    import win32process  # noqa: PLC0415

    hwnd, desc = 0, ""
    by_title = focus.startswith("title:")
    want = focus[6:] if by_title else ""
    pid_map = _uia_pid_map() if by_title else {}
    pids: set[int] = set()
    if not by_title:
        exe_name = focus if focus.lower().endswith(".exe") else f"{focus}.exe"
        state, infos = winproc.find_by_name((exe_name,))
        pids = {int(p.pid) for p in infos if int(p.pid) > 0} if state is winproc.ProcState.ALIVE else set()

    if by_title or pids:
        def _enum(h, _extra):
            nonlocal hwnd, desc
            if hwnd or not win32gui.IsWindowVisible(h):
                return True
            title = win32gui.GetWindowText(h) or ""
            if by_title and want not in title:
                return True
            try:
                pid = int(win32process.GetWindowThreadProcessId(h)[1])
            except Exception:  # noqa: BLE001
                pid = 0
            if by_title:
                info = pid_map.get(pid) if pid else None
                if info is not None and _is_browser_exe(info.name, info.exe):
                    return True
                hwnd, desc = h, f"focus(enum): {focus}"
                return False
            if pid in pids:
                hwnd, desc = h, f"focus: {focus} 「{title}」"
                return False
            return True

        try:
            win32gui.EnumWindows(_enum, None)
        except Exception:  # noqa: BLE001 - EnumWindows returns False -> pywintypes.error(0)
            pass
    if not hwnd:
        return False, None, f"focus: 没有 {focus} 的窗口"
    win32gui.ShowWindow(hwnd, 9)  # SW_RESTORE
    try:
        win32gui.SetForegroundWindow(hwnd)
    except Exception:  # noqa: BLE001
        log.debug("SetForegroundWindow 失败（%s）", focus, exc_info=True)
    time.sleep(0.8)
    try:
        l_px, t_px, r_px, b_px = win32gui.GetWindowRect(hwnd)
        if r_px > l_px and b_px > t_px:
            return True, (int(l_px), int(t_px), int(r_px), int(b_px)), desc
    except Exception:  # noqa: BLE001
        pass
    return True, None, desc


def _in_win(entry: dict, win: "tuple[int, int, int, int] | None") -> bool:
    """判断一条 OCR 结果的中心点是否落在聚焦窗口边界内（避免桌面或后台窗口文字混入）。"""
    if not isinstance(entry, dict):
        return False
    if not win or win[2] <= win[0] or win[3] <= win[1]:
        return True
    mx = float(entry.get("x") or 0) + float(entry.get("w") or 0) / 2.0
    my = float(entry.get("y") or 0) + float(entry.get("h") or 0) / 2.0
    return win[0] <= mx <= win[2] and win[1] <= my <= win[3]


def _ocr_window_2x(shot_path: Path, win: "tuple[int, int, int, int] | None",
                   ocr_fn=None) -> list[dict]:
    """第二遍识别：裁出聚焦窗口做灰度高对比（黄底变白、黑字清晰）+ 2 倍放大后再 OCR，坐标映回屏幕。"""
    if not win or win[2] <= win[0] or win[3] <= win[1]:
        return []
    from PIL import Image  # noqa: PLC0415
    ocr = ocr_fn or _winrt_ocr_lines
    out_path = shot_path.with_name(shot_path.stem + "-x2.png")
    with Image.open(shot_path) as src:
        box = (max(0, win[0]), max(0, win[1]), min(src.width, win[2]), min(src.height, win[3]))
        if box[2] <= box[0] or box[3] <= box[1]:
            return []
        crop = src.crop(box).convert("L").point(_CONTRAST_LUT)
        crop.resize((crop.width * 2, crop.height * 2), Image.Resampling.BICUBIC).save(out_path, "PNG")
    return [
        {"text": str(ln.get("text") or ""),
         "x": int(box[0] + int(ln.get("x") or 0) / 2), "y": int(box[1] + int(ln.get("y") or 0) / 2),
         "w": int(int(ln.get("w") or 0) / 2), "h": int(int(ln.get("h") or 0) / 2)}
        for ln in ocr(out_path)
    ]


def _to_lines(items) -> list[Line]:
    return [Line(str(o.get("text") or ""), int(o.get("x") or 0), int(o.get("y") or 0),
                 int(o.get("w") or 0), int(o.get("h") or 0)) for o in (items or [])]


def _run_local(actions: list[dict], focus: str | None, shot: Path, *,
               focus_fn=None, grab_fn=None, ocr_fn=None, click_fn=None, wake_fn=None) -> dict:
    """在当前 Session 1 交互桌面进程内直接执行置前台/亮屏/截屏/OCR/点击（零 pwsh、零 agent.ps1）。"""
    out: dict = {"ok": False, "log": [], "ocr": [], "clicked": [], "shot": str(shot)}
    logs: list[str] = out["log"]
    woke = False

    def _capture(grab: bool = True) -> None:
        nonlocal woke
        if not woke:
            woke = True
            if wake_fn is not None:
                wake_fn()
            else:
                import ctypes  # noqa: PLC0415
                # 零位移相对鼠标移动：无副作用唤醒熄屏显示器，防止截屏拿到熄屏前旧帧
                ctypes.windll.user32.mouse_event(0x0001, 0, 0, 0, 0)
                time.sleep(0.7)
        if grab:
            if grab_fn is not None:
                grab_fn(shot)
            else:
                from PIL import ImageGrab  # noqa: PLC0415
                ImageGrab.grab().save(shot, "PNG")

    try:
        win_rect: tuple[int, int, int, int] | None = None
        focus_missing = False
        if focus:
            found, win_rect, desc = (focus_fn or _focus_window)(focus)
            logs.append(desc)
            if not found:
                focus_missing = out["focus_missing"] = True
        lines: list[dict] | None = None
        ocr = ocr_fn or _winrt_ocr_lines
        for a in actions:
            act = str(a.get("act") or "")
            if focus_missing and act in ("ocr", "click", "click_text"):
                logs.append(f"skip {'ocr' if act == 'ocr' else 'click'}: focus missing")
                continue
            if act == "wait":
                ms = int(a.get("ms") or 0)
                time.sleep(ms / 1000.0)
                logs.append(f"wait {ms}")
            elif act == "shot":
                _capture(True)
                logs.append(f"shot {shot}")
            elif act == "wake":
                _capture(False)
                logs.append("wake")
            elif act == "ocrfile":
                lines = list(ocr(Path(str(a.get("path") or ""))))
                out["ocr"] = lines
                logs.append(f"ocrfile {len(lines)} 行")
            elif act in ("ocr", "click", "click_text"):
                if act == "ocr" or (act == "click_text" and lines is None):
                    _capture(True)
                    extra = _ocr_window_2x(shot, win_rect, ocr_fn=ocr)
                    lines = extra + [e for e in ocr(shot) if _in_win(e, win_rect)]
                    out["ocr"] = lines
                    logs.append(f"ocr {len(lines)} 行（窗口增强 {len(extra)} 行）")
                    if act == "ocr":
                        continue
                pt: tuple[int, int] | None
                if act == "click":
                    pt = (int(a.get("x") or 0), int(a.get("y") or 0))
                else:
                    want = str(a.get("text") or "")
                    if (hit := Screen(_to_lines(lines)).find(want)) is None:
                        logs.append(f"click_text: 屏幕上没有「{want.replace(' ', '')}」")
                        continue
                    logs.append(f"click_text: 点了「{hit.text}」")
                    pt = hit.center
                x, y = pt
                if click_fn is not None:
                    click_fn(x, y)
                else:
                    import ctypes  # noqa: PLC0415
                    u32 = ctypes.windll.user32
                    u32.SetCursorPos(x, y)
                    time.sleep(0.25)
                    u32.mouse_event(0x0002, 0, 0, 0, 0)
                    time.sleep(0.06)
                    u32.mouse_event(0x0004, 0, 0, 0, 0)
                    time.sleep(1.2)
                out["clicked"].append([x, y])
                logs.append(f"click {x},{y}")
            else:
                logs.append(f"不认识的动作 {act}")
                raise ValueError(f"不认识的动作 {act}")
        out["ok"] = True
    except Exception as exc:  # noqa: BLE001
        logs.append(f"ERR {exc}")
    return out


def _fuzzy_in(want: str, hay: str, max_miss: int = 1) -> bool:
    n = len(want)
    return bool(n) and any(
        sum(a != b for a, b in zip(want, hay[i:i + n], strict=True)) <= max_miss
        for i in range(len(hay) - n + 1)
    )


def _subseq_miss(seq: str, full: str, max_miss: int) -> bool:
    """`seq` as a subsequence of `full`, skipping at most `max_miss` of `full`'s
    characters. For the banner-name matcher: the OCR line dropped that many of the
    name's characters, so the read text sits inside the true name with gaps."""
    i = skipped = 0
    for ch in seq:
        while i < len(full) and full[i] != ch:
            i += 1
            skipped += 1
            if skipped > max_miss:
                return False
        if i == len(full):
            return False
        i += 1
    return True


def _name_in(want: str, hay: str, max_miss: int = 1) -> bool:
    """`want` appears in the OCR line `hay` allowing at most `max_miss` OCR errors:
    a wrong character (substitution, `_fuzzy_in`) or dropped characters
    (`_subseq_miss`). Windows OCR read 「余心所向九死未悔」 as 「余心所向九悔」 on
    2026-10-06 (two dropped); a same-length substitution match cannot see that.
    With `max_miss` 0 this is an exact substring match."""
    if want in hay or _fuzzy_in(want, hay, max_miss):
        return True
    return len(hay) >= len(want) - max_miss and _subseq_miss(hay, want, max_miss)


@dataclass
class Line:
    text: str
    x: int
    y: int
    w: int
    h: int

    @property
    def center(self) -> tuple[int, int]:
        return (self.x + self.w // 2, self.y + self.h // 2)


class Screen:
    """The result of one OCR pass. Queries like `has("更新游戏")` ignore whitespace.

    focus_missing: the window the read asked for was not found, so nothing was
    read (lines is empty) - the screen in front belongs to some other program.
    error: the agent itself failed (did not start, timed out, threw), so nothing
    was read either. Both are "unknown", not "a screen without the button".
    """

    def __init__(self, lines: list[Line], shot: Path | None = None,
                 focus_missing: bool = False, error: str = ""):
        self.lines = [] if (focus_missing or error) else lines
        self.shot = shot
        self.focus_missing = focus_missing
        self.error = error

    def find(self, text: str) -> Line | None:
        """Exact match first, then tolerate one wrong character (only for >=4 chars)."""
        want = text.replace(" ", "")
        short = len(want) <= 2
        for ln in self.lines:
            got = ln.text.replace(" ", "")
            if (got == want) if short else (want in got):
                return ln
        if len(want) >= 4:
            for ln in self.lines:
                if _fuzzy_in(want, ln.text.replace(" ", "")):
                    return ln
        return None

    def has(self, *texts: str) -> bool:
        return any(self.find(t) is not None for t in texts)

    def dump(self, limit: int = 40) -> str:
        return " / ".join(ln.text for ln in self.lines[:limit])


def _drop(*files: Path) -> None:
    """Delete the agent's working files; one held open or already gone is left for the next prune."""
    for f in files:
        try:
            f.unlink(missing_ok=True)
        except OSError:
            pass


def _focus_missing(data: dict) -> bool:
    """The agent could not bring the requested window to the front."""
    return bool(data.get("focus_missing")) or any(
        str(x).startswith("focus: 没有") for x in (data.get("log") or []))


class Desktop:
    """Session 1 进程内桌面操作（置前台/亮屏/截屏/OCR/点击），失败返回空结果不抛错。"""

    def __init__(self, state_dir: Path, spawn=None, timeout: float = 90, runner=None):
        self.dir = Path(state_dir) / "desktop"
        self.timeout = timeout
        self._spawn = spawn
        self._runner = runner
        # 记录每次桌面操作的问答明细。
        self.trace: list[dict] = []

    TRACE_KEEP = 300

    def note(self, **entry) -> None:
        """Add one entry to the trace (a flow's own reading of a screen)."""
        self.trace.append(entry)
        del self.trace[:-self.TRACE_KEEP]

    def _remember(self, actions: list[dict], focus: str | None, data: dict) -> None:
        acts = [str(a.get("act") or "") for a in actions]
        self.note(what="agent", focus=focus, acts=acts,
                  text=next((str(a.get("text") or "") for a in actions if a.get("act") == "click_text"), ""),
                  clicks=any(a in ("click", "click_text") for a in acts), ok=bool(data.get("ok")),
                  focus_missing=bool(data.get("focus_missing")),
                  log=[str(x) for x in (data.get("log") or [])][:30],
                  clicked=list(data.get("clicked") or []), shot=str(data.get("shot") or ""),
                  lines=[str(o.get("text") or "") for o in (data.get("ocr") or []) if isinstance(o, dict)][:40])

    def run(self, actions: list[dict], focus: str | None = None,
            timeout: float | None = None, *, warn_error: bool = True) -> dict:
        wait_s = float(timeout or self.timeout)
        try:
            with acquire_desktop_lock(timeout=wait_s):
                data = self._run(actions, focus, timeout, warn_error=warn_error)
        except TimeoutError as exc:
            log.debug("桌面操作排他锁等待超时详情：%s", exc)
            (log.warning if warn_error else log.info)("桌面操作排他锁等待超时，本次跳过操作")
            data = {"ok": False, "log": ["桌面操作排他锁等待超时，本次跳过操作"], "ocr": [], "shot": ""}
        try:
            self._remember(actions, focus, data)
        except Exception:  # the trace is evidence only; never breaks a run
            log.debug("桌面助手这一次没记进核对用的记录", exc_info=True)
        return data

    WORK_KEEP_SECONDS = 7 * 24 * 3600
    _WORK_GLOBS = ("req-*.json", "res-*.json", "shot-*.png")

    def _run(self, actions: list[dict], focus: str | None, timeout: float | None, *,
             warn_error: bool = True) -> dict:
        self.dir.mkdir(parents=True, exist_ok=True)
        cutoff = time.time() - self.WORK_KEEP_SECONDS
        for pattern in self._WORK_GLOBS:
            for f in self.dir.glob(pattern):
                try:
                    if f.stat().st_mtime < cutoff:
                        _drop(f)
                except OSError:
                    pass
        shot = self.dir / f"shot-{uuid.uuid4().hex[:8]}.png"
        if self._runner is not None:
            data = self._runner(actions, focus, shot)
            data.setdefault("shot", str(shot))
            return data
        if self._spawn is not None:
            rid = uuid.uuid4().hex[:8]
            req, res = self.dir / f"req-{rid}.json", self.dir / f"res-{rid}.json"
            atomic_write_text(req, json.dumps({"focus": focus, "actions": actions, "shot": str(shot)}, ensure_ascii=False))
            if not self._spawn(resolve_pwsh(), self.dir, ("-File", "agent.ps1", str(req), str(res))):
                (log.warning if warn_error else log.info)("桌面助手没能在交互会话里起来")
                _drop(req)
                return {"ok": False, "log": ["没能起来"], "ocr": [], "shot": str(shot)}
            try:
                data = json.loads(res.read_text(encoding="utf-8-sig")) if res.exists() else None
            except (OSError, ValueError):
                data = None
            _drop(req, res)
            if not isinstance(data, dict):
                (log.warning if warn_error else log.info)("桌面助手 %s 超时没有结果", rid)
                return {"ok": False, "log": ["超时"], "ocr": [], "shot": str(shot)}
            data["shot"] = str(shot)
            return data
        return _run_local(actions, focus, shot)

    # -- common combinations --
    def read(self, focus: str | None = None, settle_ms: int = 0, *,
             warn_missing: bool = True, warn_error: bool = True) -> Screen:
        acts = ([{"act": "wait", "ms": settle_ms}] if settle_ms else []) + [{"act": "ocr"}]
        data = self.run(acts, focus=focus, warn_error=False)
        shot = Path(data.get("shot") or "")
        if focus and _focus_missing(data):
            # What was read is whatever window happened to be in front - another
            # program's text must never pass for the launcher's. Polling loops waiting
            # for a newly-launched game window pass warn_missing=False so each poll
            # does not fire a separate group alarm before the loop retries or reports.
            (log.warning if warn_missing else log.info)(
                "桌面读屏：没找到 %s 的窗口，读到的不算数（截图 %s）", focus, data.get("shot"))
            return Screen([], shot, focus_missing=True)
        if not data.get("ok"):
            # The agent failed part-way (did not start, timed out, threw): whatever
            # lines came back are not a full read of the screen, so none count.
            why = "；".join(map(str, data.get("log") or [])) or "桌面助手没给结果"
            (log.warning if warn_error else log.info)("桌面读屏失败：%s", why)
            return Screen([], shot, error=why)
        return Screen(_to_lines(data.get("ocr")), shot)

    def read_file(self, path: Path, timeout: float = 90) -> "list[Line] | None":
        """OCR one image file (not the screen); None when the agent failed."""
        data = self.run([{"act": "ocrfile", "path": str(path)}], timeout=timeout, warn_error=False)
        if not data.get("ok"):
            log.warning("桌面助手读图失败：%s", "；".join(map(str, data.get("log") or [])))
            return None
        return _to_lines(data.get("ocr"))

    def screenshot(self, timeout: float = 45) -> "Path | None":
        """One picture of the real desktop, no OCR; None when it could not be taken.
        Used for evidence: a log that stops mid-run says nothing about what the
        game was showing (OK-WW, 2026-09-19 09:34-11:35)."""
        data = self.run([{"act": "shot"}], timeout=timeout)
        shot = Path(data.get("shot") or "")
        return shot if data.get("ok") and shot.is_file() else None

    def wake(self, timeout: float = 30) -> bool:
        """Wake the display (WakeDisplay: a zero-distance mouse move), no picture, no
        window brought to the front. For display_wake.py: the Hypergryph launcher
        keeps its window hidden while the display is off."""
        data = self.run([{"act": "wake"}], timeout=timeout)
        return bool(data.get("ok")) and "wake" in [str(x) for x in (data.get("log") or [])]

    def click_text(self, text: str, focus: str | None = None, *,
                   warn_missing: bool = True) -> bool:
        data = self.run([{"act": "click_text", "text": text}], focus=focus)
        if focus and _focus_missing(data):
            (log.warning if warn_missing else log.info)(
                "桌面点击：没找到 %s 的窗口，不点「%s」", focus, text)
            return False
        return bool(data.get("ok")) and bool(data.get("clicked"))

    def click(self, x: int, y: int, focus: str | None = None) -> bool:
        """Click one screen point: for a button the OCR cannot read, placed from a
        line it did read (the Hypergryph launcher's 「确认」, gameupdate_games)."""
        data = self.run([{"act": "click", "x": int(x), "y": int(y)}], focus=focus)
        if focus and _focus_missing(data):
            log.warning("桌面点击：没找到 %s 的窗口，不点 (%d, %d)", focus, x, y)
            return False
        return bool(data.get("ok")) and bool(data.get("clicked"))

    def click_uia(self, text: "str | tuple[str, ...] | list[str]",
                  focus: str | None = None, *, timeout: float = 5.0,
                  uia=None) -> bool:
        """优先通过 Windows UIAutomation 控件树查找并点击目标按钮，找不到时安全返回 False 交由 OCR 兜底。

        全程持全局桌面排他锁 Global\\ArkRelayDesktopLock；绝不越窗误点，按钮文案严格防误触。
        """
        wants = [text] if isinstance(text, str) else list(text)
        label = " / ".join(str(w) for w in wants)
        try:
            with acquire_desktop_lock(timeout=max(float(timeout), 15.0)):
                ok, detail = uia_click_button(focus, wants, timeout=timeout, uia=uia)
        except TimeoutError as exc:
            log.debug("桌面 UIA 等待排他锁超时详情：%s", exc)
            ok, detail = False, "桌面操作排他锁等待超时，本次跳过操作"
        except Exception as exc:  # noqa: BLE001 - UIA 异常绝不中断流程，安全回退 OCR
            ok, detail = False, f"UIA 异常：{type(exc).__name__}: {exc}"
        try:
            self.note(what="uia", focus=focus, text=label, ok=ok, detail=detail)
        except Exception:
            log.debug("桌面 UIA 这一次没记进核对记录", exc_info=True)
        if ok:
            log.info("桌面 UIA 点击成功（窗口 %s，目标「%s」）：%s", focus or "前台", label, detail)
        else:
            log.info("桌面 UIA 未命中（窗口 %s，目标「%s」）：%s，将回退 OCR", focus or "前台", label, detail)
        return ok


_UIA_MAX_NODES = 500
# [3STRIKE-REBUILD] 结构化浏览器识别规则：
# 1) 优先按 Windows 通用浏览器引擎窗口类（Chromium/Gecko/Trident 及主流壳窗类）判定；
# 2) 其次按进程可执行路径/内核 DLL/通用命名形态判定；
# 3) 仅在缺失 ClassName（如合成替身）时按严格浏览器后缀标题规则兜底，绝不误伤游戏标题。
_BROWSER_CLASS_EXACT = frozenset({
    "mozillawindowclass",  # Gecko / Firefox 通用顶层窗口类
    "ieframe",             # Trident / IE 通用顶层窗口类
})
_BROWSER_CLASS_PREFIXES = (
    "chrome_widgetwin_",     # Chromium/Blink 通用窗口类（覆盖 Chrome/Edge/360/QQ/搜狗/夸克/百度/2345/UC/猎豹/傲游/联想/华为/Cent/Brave/Opera/Vivaldi）
    "qqbrowser_widgetwin_",  # QQ 浏览器定制 Chromium 窗口类
    "360se",                 # 360 安全浏览器壳窗口类（如 360se6_Frame）
    "se_sogouexplorer",      # 搜狗高速浏览器壳窗口类
    "maxthon",               # 傲游壳窗口类
    "theworld",              # 世界之窗壳窗口类
)
_BROWSER_ENGINE_DLLS = ("chrome_elf.dll", "msedge_elf.dll", "xul.dll")
_BROWSER_ENGINE_STEMS = frozenset({
    "chrome", "chromium", "msedge", "firefox", "iexplore", "brave", "opera", "vivaldi", "maxthon", "theworld", "quark", "liebao",
})
_BROWSER_DIR_NAMES = frozenset({
    "chrome", "chromium", "edge", "firefox", "brave-browser", "opera", "vivaldi",
    "maxthon", "theworld", "quark", "liebao", "sogouexplorer", "2345explorer", "360se6", "360chrome",
})
_BROWSER_TITLE_SUFFIX_RE = re.compile(
    r"(?:浏览器|\bbrowser(?:\s+v?[\d.]+)?$|(?:[-—–|]\s*|^)(?:google\s+chrome|chrome|chromium"
    r"|microsoft\s*\u200b?\s*edge(?:\s*[-—–|]\s*\S+)*|edge|mozilla\s+firefox|firefox"
    r"|brave|opera|vivaldi|maxthon|cent(?:\s+browser)?|theworld|傲游|世界之窗|夸克)"
    r"(?:\s*(?:v?[\d.]+|[（(][^）)]*[）)]))?$)",
    re.I,
)
_UIA_PUNCT_RE = re.compile(r"[\s\u3000·•.,，。!！?？:：;；…()（）\[\]【】「」『』<>《》\"'`]+")
_UIA_SAFE_PREFIXES = ("立即",)
_UIA_REJECT_TOKENS = ("取消", "不要", "关闭", "跳过", "拒绝", "说明", "详情", "帮助", "退出", "暂不", "以后", "稍后")


def _uia_pid_map() -> dict[int, winproc.ProcInfo]:
    """通过 winproc.snapshot() 抓取当前活跃进程 PID -> ProcInfo 映射，供结构化浏览器身份核验。"""
    try:
        state, infos = winproc.snapshot()
        if state is winproc.ProcState.ALIVE:
            return {int(p.pid): p for p in infos if int(p.pid) > 0}
    except Exception:  # noqa: BLE001 - 进程表暂不可读时仍保留窗口类/进程名/标题判定
        pass
    return {}


def _uia_attr(win, attr: str, default=""):
    """安全读取单个 UIA 顶层窗口属性（字符串或整型 ProcessId），隔离单窗口 COM 异常。"""
    try:
        val = getattr(win, attr, default)
        return int(val or 0) if type(default) is int else str(val or "").strip()
    except Exception:  # noqa: BLE001 - 单个即将关闭窗口的 COM 异常不得中断其他窗口遍历
        return default


def _is_browser_exe(proc_name: str, exe_path: str = "") -> bool:
    """按进程可执行名、安装目录结构与同目录浏览器引擎库综合识别浏览器进程。"""
    if exe_path:
        try:
            parent = Path(exe_path).parent
            if parent.is_dir() and any((parent / dll).is_file() for dll in _BROWSER_ENGINE_DLLS):
                return True
        except OSError:
            pass
    stem = proc_name.strip().lower().removesuffix(".exe")
    if not stem and exe_path:
        stem = exe_path.replace("/", "\\").rsplit("\\", 1)[-1].lower().removesuffix(".exe")
    is_stem = bool(stem and stem != "explorer") and (
        stem in _BROWSER_ENGINE_STEMS or "browser" in stem
        or stem.endswith("explorer") or stem.startswith(("360se", "360chrome"))
    )
    return is_stem or any(
        "browser" in seg or seg in _BROWSER_DIR_NAMES
        for seg in (s.lower() for s in exe_path.replace("/", "\\").split("\\")[:-1] if s))


def uia_click_button(focus: str | None, texts: "str | tuple[str, ...] | list[str]", *,
                     timeout: float = 5.0, uia=None) -> tuple[bool, str]:
    """基于 uiautomation 控件树在指定窗口内查找并点击按钮，彻底告别斜图 40px OCR 偏移误点。

    返回 (是否成功, 白话详情)；非 Windows、未装 uiautomation、找不到目标窗口或找不到按钮均安全返回 False。
    """
    raw_list = [texts] if isinstance(texts, str) else list(texts)
    wants = [str(t).replace(" ", "") for t in raw_list if str(t).strip()]
    if not wants:
        return False, "未指定目标按钮文字"
    if uia is None:
        if not _config.IS_WINDOWS:
            return False, "非 Windows 环境跳过 UIA"
        try:
            import uiautomation as uia  # noqa: PLC0415 - Windows 专用可选依赖
        except ImportError:
            return False, "本机未安装 uiautomation"

    deadline = time.monotonic() + max(0.2, float(timeout))
    init_cls = getattr(uia, "UIAutomationInitializerInThread", None)
    try:
        with (init_cls() if callable(init_cls) else nullcontext()):
            try:
                root = uia.GetRootControl()
                if not focus:
                    get_fg = getattr(uia, "GetForegroundControl", None)
                    win = get_fg() if callable(get_fg) else root
                else:
                    children = list(root.GetChildren() or [])
                    win = None
                    if focus.startswith("title:"):
                        if want := focus[6:]:
                            pid_map = _uia_pid_map()
                            for w in children:
                                cls_name = _uia_attr(w, "ClassName").lower()
                                if cls_name and (cls_name in _BROWSER_CLASS_EXACT or any(cls_name.startswith(p) for p in _BROWSER_CLASS_PREFIXES)):
                                    continue
                                pid = _uia_attr(w, "ProcessId", 0)
                                info = pid_map.get(pid) if pid > 0 else None
                                pname = _uia_attr(w, "ProcessName") or (info.name if info is not None else "")
                                if _is_browser_exe(pname, info.exe if info is not None else ""):
                                    continue
                                wname = _uia_attr(w, "Name")
                                if not cls_name and wname and _BROWSER_TITLE_SUFFIX_RE.search(wname):
                                    continue
                                if want in wname:
                                    win = w
                                    break
                    else:
                        # 按进程名定位：先用 Batch 3A 原生 winproc 拿真实在跑 PID 集合，拿不到一律 fail-closed 拒点
                        exe_name = focus if focus.lower().endswith(".exe") else f"{focus}.exe"
                        try:
                            state, infos = winproc.find_by_name((exe_name,))
                        except Exception:  # noqa: BLE001 - 进程枚举失败按保守策略返回 None
                            state, infos = None, ()
                        pids = {int(p.pid) for p in infos if int(p.pid) > 0} if state is winproc.ProcState.ALIVE else set()
                        if pids:
                            win = next((w for w in children if _uia_attr(w, "ProcessId", 0) in pids), None)
            except Exception as exc:  # noqa: BLE001
                return False, f"枚举 UIA 窗口失败：{type(exc).__name__}: {exc}"
            if win is None:
                return False, f"UIA 没找到 {focus} 的窗口"

            # 广度优先遍历目标窗口内的控件树（上限 500 节点 + 超时截断），仅匹配可用 ButtonControl
            norm_wants = [_UIA_PUNCT_RE.sub("", w) for w in wants]
            best: tuple[tuple[int, int], object, str, str] | None = None
            queue, visited = [win], 0
            while queue and visited < _UIA_MAX_NODES and time.monotonic() < deadline:
                node = queue.pop(0)
                visited += 1
                try:
                    if getattr(node, "IsEnabled", True) is False:
                        continue
                    cname = str(getattr(node, "Name", "") or "")
                    ctype = str(getattr(node, "ControlTypeName", "") or "")
                except Exception:  # noqa: BLE001 - 单控件读属性抛错时不点击且不中止整棵树遍历
                    continue
                if ctype == "ButtonControl" and (got := _UIA_PUNCT_RE.sub("", cname)):
                    for idx, want in enumerate(norm_wants):
                        if not want or any(bad in got and bad not in want for bad in _UIA_REJECT_TOKENS):
                            continue
                        rank = ((0, idx) if got == want else
                                ((1, idx) if len(want) >= 3 and any(got == p + want for p in _UIA_SAFE_PREFIXES) else None))
                        if rank is not None:
                            if best is None or rank < best[0]:
                                best = (rank, node, cname, ctype)
                            break
                    if best is not None and best[0] == (0, 0):  # 精确命中的首个目标 ButtonControl 直接锁定
                        break
                if callable(get_ch := getattr(node, "GetChildren", None)):
                    try:
                        queue.extend(get_ch() or [])
                    except Exception:  # noqa: BLE001
                        pass

            if best is None:
                return False, f"窗口内扫描 {visited} 个控件未找到「{'/'.join(wants)}」"
            _rank, target, cname, ctype = best
            try:
                for fn_name in ("SetActive", "SetFocus"):
                    if callable(fn := getattr(win, fn_name, None)):
                        try:
                            fn()
                            break
                        except Exception:  # noqa: BLE001
                            pass
                how = ""
                if callable(get_inv := getattr(target, "GetInvokePattern", None)):
                    try:
                        inv_avail = getattr(target, "IsInvokePatternAvailable", None)
                        if (bool(inv_avail()) if callable(inv_avail) else True) and (pat := get_inv()) is not None and callable(getattr(pat, "Invoke", None)):
                            pat.Invoke()
                            how = "InvokePattern"
                    except Exception:  # noqa: BLE001 - InvokePattern 失败时继续尝试 Click
                        pass
                if not how:
                    if (rect := getattr(target, "BoundingRectangle", None)) is not None:
                        w, h = getattr(rect, "width", None), getattr(rect, "height", None)
                        rw = w() if callable(w) else (getattr(rect, "right", 0) - getattr(rect, "left", 0))
                        rh = h() if callable(h) else (getattr(rect, "bottom", 0) - getattr(rect, "top", 0))
                        if rw <= 0 or rh <= 0:
                            raise ValueError("控件无可见边界，拒绝点击")
                    if not callable(click_fn := getattr(target, "Click", None)):
                        raise RuntimeError("控件既不支持 InvokePattern 也无 Click 方法")
                    try:
                        click_fn(simulateMove=False)
                    except TypeError:
                        click_fn()
                    how = "Click"
            except Exception as exc:  # noqa: BLE001
                return False, f"命中「{cname}」({ctype}) 但触发失败：{type(exc).__name__}: {exc}"
            return True, f"命中「{cname}」({ctype}，方式 {how})"
    except Exception as exc:  # noqa: BLE001 - 后台线程 COM 初始化失败时安全返回 False 回退 OCR
        return False, f"初始化 UIA COM 环境失败：{type(exc).__name__}: {exc}"


def ocr_image_file(path: Path, timeout: float = 15.0) -> "str | None":
    """直接使用 Python 原生 WinRT（Windows.Media.Ocr）识别一张本地图片，不碰桌面、不闪黑框、不调 PowerShell 5.1。

    复用模块级有界工作线程防止超时泄漏 COM 线程；超时与失败均记 WARNING。
    成功返回按行拼接的文本（可能为空串）；非 Windows、文件缺失、超时或 OCR 出错时返回 None。
    """
    global _OCR_POOL, _OCR_HUNG_WORKERS  # noqa: PLW0603
    if not _config.IS_WINDOWS or not Path(path).is_file():
        return None
    target = Path(path).resolve()
    with _OCR_POOL_LOCK:
        if _OCR_POOL is None:
            if _OCR_HUNG_WORKERS >= _OCR_MAX_HUNG_WORKERS:
                log.debug("本地读图跳过（%s）：已有 %d 个 WinRT OCR 线程挂死", target.name, _OCR_HUNG_WORKERS)
                log.info("本地读图跳过：已有 %d 个读图任务卡死，停止继续新开", _OCR_HUNG_WORKERS)
                return None
            _OCR_POOL = ThreadPoolExecutor(max_workers=1, thread_name_prefix="winrt-ocr")
        pool = _OCR_POOL
    done_ev = threading.Event()
    hung_counted = False

    def _run_ocr():
        global _OCR_HUNG_WORKERS  # noqa: PLW0603
        try:
            return _winrt_ocr_lines(target)
        finally:
            with _OCR_POOL_LOCK:
                if hung_counted:
                    _OCR_HUNG_WORKERS = max(0, _OCR_HUNG_WORKERS - 1)
                done_ev.set()

    fut = pool.submit(_run_ocr)
    try:
        lines = fut.result(timeout=timeout)
    except FutureTimeoutError:
        with _OCR_POOL_LOCK:
            if not done_ev.is_set():
                hung_counted = True
                _OCR_HUNG_WORKERS += 1
            if _OCR_POOL is pool:
                _OCR_POOL = None
        pool.shutdown(wait=False, cancel_futures=True)
        log.debug("本地读图超时（%s，超过 %.1f 秒）", target.name, timeout)
        log.info("本地读图超时（超过 %.0f 秒）", timeout)
        return None
    except Exception as exc:  # noqa: BLE001 - WinRT 依赖缺失或图片损坏时记录并安全返回 None
        log.debug("本地读图失败（%s）：%s", target.name, exc)
        log.info("本地读图失败", exc_info=True)
        return None
    return "\n".join(str(ln.get("text") or "") for ln in lines).strip()


def kill(*names: str) -> bool:
    """按进程名列表通过 Win32 原生 winproc 强制结束目标程序（程序本就不在或竞态已退出均不算错）。"""
    ok = True
    for name in names:
        try:
            done, why = winproc.terminate_by_name((name,), tree=False, timeout=30.0)
        except Exception as exc:  # noqa: BLE001 - 防测试替身或底层异常中断其余进程关闭
            done, why = False, exc
        if not done:
            log.warning("结束 %s 没成功：%s", name, why)
            ok = False
    return ok


# ---------------------------------------------------------------- display wake (Endfield launcher)

_dw_log = logging.getLogger("ark.display_wake")
REWAKE_SECONDS = 60
WINDOW_SECONDS = 300
# Measured: the launcher checks the display 3 s after the hand-off (games.log
# 13:21:31.616 「display off」); a missed notification costs at most this much.
POLL_SECONDS = 10.0
COALESCE_SECONDS = 0.5
_DW_STAMP = r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)\.\d+ \|[^|]*\| MaaEnd 自动代理 \| "
_DW_HANDOFF = re.compile(_DW_STAMP + r"启动方式为「(?:启动器启动|MaaEnd 启动)」")
_DW_GAME_UP = re.compile(_DW_STAMP + r"运行脚本任务")
_DW_LAUNCH_FAILED = re.compile(_DW_STAMP + r".*游戏启动失败")


class Waker:
    """Decides when to wake the display from app.log lines. File-free and clock-free for tests."""

    def __init__(self):
        self.until: datetime | None = None      # end of the current window; None when idle
        self.last_wake: datetime | None = None
        self.warned = False                     # a failed wake already went to the group this attempt

    def feed(self, lines) -> None:
        for line in lines:
            if "MaaEnd 自动代理" not in line:
                continue
            if m := _DW_HANDOFF.match(line):
                self.until = datetime.fromisoformat(m.group(1)).replace(tzinfo=SERVER_TZ) + timedelta(seconds=WINDOW_SECONDS)
                self.last_wake, self.warned = None, False    # a new attempt: wake at once
            elif self.until is not None and (_DW_GAME_UP.match(line) or _DW_LAUNCH_FAILED.match(line)):
                self.until = None

    def due(self, now: datetime) -> bool:
        """True when a wake should be issued now; the caller then sets last_wake."""
        if self.until is None or now >= self.until:
            self.until = None
            return False
        return self.last_wake is None or (now - self.last_wake).total_seconds() >= REWAKE_SECONDS


class Tail:
    """What app.log gained since the last read; follows AUTO-MAS's rotation at its start."""

    def __init__(self, path: Path, from_end: bool = True):
        self.path, self._offset, self._tail, self._read_err_warned = path, 0, "", False
        if from_end:
            try:
                self._offset = path.stat().st_size   # from now, not the lines of an earlier run
            except FileNotFoundError:
                pass
            except OSError:
                _dw_log.debug("初始化读取调度程序日志大小失败（%s）", path, exc_info=True)
                _dw_log.info("初始化读取调度程序日志大小失败", exc_info=True)

    def read(self) -> list[str]:
        try:
            if self.path.stat().st_size < self._offset:
                self._offset, self._tail = 0, ""
            with self.path.open("rb") as fh:
                fh.seek(self._offset)
                data = fh.read()
        except FileNotFoundError:
            return []
        except OSError:
            if not self._read_err_warned:
                self._read_err_warned = True
                _dw_log.debug("读取调度程序日志失败（%s）", self.path, exc_info=True)
                _dw_log.info("读取调度程序日志失败，终末地亮屏监测暂时失明", exc_info=True)
            return []
        self._read_err_warned = False
        if not data:
            return []
        self._offset += len(data)
        text, _, self._tail = (self._tail + data.decode("utf-8", "replace")).rpartition("\n")
        return text.splitlines()


class KeepAwakeGuard:
    """基于 wakepy 的原生防息屏守卫：窗口期内原生持锁防息屏，摆脱每 60 秒冷启 pwsh；
    若本机无法激活 wakepy 则安全退回旧版周期叫醒兜底。"""

    def __init__(self, mode_factory=None):
        self._factory = mode_factory
        self._mode = None

    @property
    def active(self) -> bool:
        return self._mode is not None and bool(getattr(self._mode, "active", False))

    def hold(self) -> bool:
        """进入防息屏状态；激活成功返回 True，未激活或异常返回 False（由上层走周期兜底）。"""
        if self.active:
            return True
        self.release()
        try:
            if self._factory is not None:
                mode = self._factory()
            else:
                from wakepy import keep  # noqa: PLC0415 - 仅在启用防息屏时按需导入
                mode = keep.presenting(on_fail="pass")
            entered = mode.__enter__()
            target = entered if entered is not None else mode
            if getattr(target, "active", False):
                self._mode = target
                _dw_log.info("终末地开游戏：已开启 wakepy 原生防息屏（%s），窗口期内不再每 %d 秒冷启 pwsh",
                             getattr(target, "active_method", "") or "native", REWAKE_SECONDS)
                return True
            try:
                mode.__exit__(None, None, None)
            except Exception:  # noqa: BLE001
                pass
            _dw_log.info("终末地开游戏：wakepy 防息屏未激活，退回每 %d 秒叫醒屏幕兜底", REWAKE_SECONDS)
            return False
        except Exception as exc:  # noqa: BLE001 - 任何环境缺失或后端异常都安全退回原唤醒逻辑
            _dw_log.info("终末地开游戏：wakepy 防息屏不可用（%s: %s），退回原唤醒兜底", type(exc).__name__, exc)
            return False

    def release(self) -> None:
        """离开启动窗口后立即释放 wakepy 锁，不长期占用电源计划。"""
        mode, self._mode = self._mode, None
        if mode is None:
            return
        try:
            mode.__exit__(None, None, None)
            _dw_log.info("终末地开游戏：已释放 wakepy 原生防息屏，恢复系统电源计划")
        except Exception:
            _dw_log.debug("释放 wakepy 防息屏失败", exc_info=True)


def step(waker: Waker, tail: Tail, wake, now: datetime, *,
         guard: "KeepAwakeGuard | None" = None) -> bool:
    """读取 app.log 增量并按需保持屏幕点亮；返回本轮是否触发了叫醒动作。

    接入 wakepy 守卫（guard）后：
    - 刚进启动窗口（last_wake is None）：开启 wakepy 原生防息屏并执行 1 次物理亮屏；
    - 窗口持续期内若 wakepy 已激活：不再每 60 秒冷启 pwsh；若未激活则照旧走周期兜底；
    - 窗口关闭（游戏拉起/失败/超时）：立即释放 wakepy 锁。
    """
    waker.feed(tail.read())
    if waker.until is None or now >= waker.until:
        waker.until = None
        if guard is not None:
            guard.release()
        return False
    if guard is not None:
        if waker.last_wake is None:
            guard.hold()
        elif guard.active:
            return False
    if not waker.due(now):
        return False
    waker.last_wake = now
    # Every WARNING goes to the group (errwatch): once per attempt, the retries
    # inside the same attempt only to the log.
    level = logging.INFO if waker.warned else logging.WARNING
    why = ("终末地经官方启动器开游戏：叫醒屏幕没成功，%d 秒后再试；屏幕关着时启动器不显示窗口，"
           "调度程序等不到就会算开游戏失败")
    try:
        ok = bool(wake())
    except Exception:
        waker.warned = True
        _dw_log.log(level, why, REWAKE_SECONDS, exc_info=True)
        return True
    if ok:
        _dw_log.info("终末地经官方启动器开游戏：已叫醒屏幕（屏幕关着时启动器不显示窗口）")
    else:
        waker.warned = True
        _dw_log.log(level, why, REWAKE_SECONDS)
    return True


def start(cfg) -> bool:
    """Arm the thread. False (and a log line) off Windows or without an AUTO-MAS log to read."""
    from ark_relay.core import watch  # noqa: PLC0415
    if not _config.IS_WINDOWS:
        return False
    if not cfg.automas_dir:
        _dw_log.info("没配调度程序目录，终末地开游戏时不叫醒屏幕")
        return False
    debug = Path(cfg.automas_dir) / "debug"
    if not debug.is_dir():
        _dw_log.info("调度程序的 debug 目录不存在（%s），终末地开游戏时不叫醒屏幕", debug)
        return False
    desk, waker, tail, guard = Desktop(Path(cfg.state_dir)), Waker(), Tail(debug / "app.log"), KeepAwakeGuard()
    changed, coalesce = threading.Event(), threading.Event()
    watching = watch.start(debug, changed)
    if not watching:
        _dw_log.debug("挂不上调度程序 debug 目录变更通知（%s），退回每 %.0f 秒检查一次", debug, POLL_SECONDS)
        _dw_log.info("挂不上调度程序日志目录变更通知，终末地亮屏监测退回每 %.0f 秒检查一次", POLL_SECONDS)

    def run() -> None:
        try:
            while True:
                if watching and waker.until is None:
                    wait_s = None
                elif waker.until is not None:
                    wait_s = min(POLL_SECONDS, max(0.5, (waker.until - datetime.now(tz=SERVER_TZ)).total_seconds()))
                else:
                    wait_s = POLL_SECONDS
                if changed.wait(timeout=wait_s):
                    changed.clear()
                    coalesce.wait(COALESCE_SECONDS)
                try:
                    def _wake():
                        with acquire_desktop_lock(timeout=30.0):
                            return desk.wake()
                    step(waker, tail, _wake, datetime.now(tz=SERVER_TZ), guard=guard)
                except Exception:
                    _dw_log.exception("盯调度程序日志（叫醒屏幕）出错，继续")
        finally:
            guard.release()

    threading.Thread(target=run, name="display-wake", daemon=True).start()
    _dw_log.info("已挂上调度程序日志监听：终末地经官方启动器开游戏时优先 wakepy 防息屏并叫醒屏幕%s",
                 "" if watching else f"（没有目录变更通知，每 {POLL_SECONDS:.0f} 秒看一次）")
    return True
