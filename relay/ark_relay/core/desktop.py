"""桌面交互、本地 WinRT OCR 与进程查询/终止（进程层统一走 Win32 原生 winproc，零 WMI COM / 零裸 taskkill）。"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError
from contextlib import contextmanager
import asyncio
import hashlib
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
from pathlib import Path
from ark_relay.core import config as _config, winproc
from ark_relay.core.config import atomic_write_text, atomic_write_bytes

_log_procs = logging.getLogger("ark.procs")

# 进程枚举失败时的重试次数与间隔；同一次不可读故障期间只发 1 条 WARNING，恢复时复原状态。
ATTEMPTS = 3
PAUSE_SECONDS = 3.0
_sleep = time.sleep
_state = {"warned": False, "why": ""}   # 每次不可读故障最多推 1 条群告警


def _query_python_once(hosts: "tuple[str, ...]") -> "tuple[list[tuple[int, str]] | None, str]":
    """通过 winproc.find_by_name 查一次指定 Python 宿主进程：成功返回 ([(pid, cmdline)], '')，失败返回 (None, 原因)。"""
    try:
        state, infos = winproc.find_by_name(hosts)
    except Exception as exc:  # noqa: BLE001 - 任何系统层异常转成纯文本原因，保证不抛崩溃
        return None, f"{type(exc).__name__}: {exc}"
    if state is winproc.ProcState.UNKNOWN:
        return None, "进程表不可读（UNKNOWN）"
    rows = [(p.pid, " ".join(p.cmdline) if p.cmdline else p.exe) for p in infos]
    return rows, ""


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
    host_tuple = tuple(hosts)
    whys = []
    for i in range(ATTEMPTS):
        rows, why = _query_python_once(host_tuple)
        if rows is not None:
            if whys:
                # 瞬态查进程表重试成功：记 info（不进日报、不刷群）；全部尝试失败时在下方打 warning 直推企微群。
                _log_procs.info("程序列表第 %d 次读到了（之前：%s）", i + 1, "、".join(whys))
            _state["warned"] = False
            _state["why"] = ""
            return rows
        whys.append(why)
        _log_procs.info("程序列表这次没读到（第 %d 次，%s）", i + 1, why)
        if i + 1 < ATTEMPTS:
            _sleep(PAUSE_SECONDS)
    _state["why"] = f"试了 {len(whys)} 次都失败（{'、'.join(whys)}）"
    if not warn:
        _state["warned"] = True
    elif not _state["warned"]:
        _state["warned"] = True
        _log_procs.warning("程序列表读不到：试了 %d 次都失败（%s）", len(whys), "、".join(whys))
    return None


log = logging.getLogger("ark.desktop")

# PowerShell 7 默认安装路径（零 PowerShell 5.1 回退；Windows 侧优先从注册表动态取最高版本）
PWSH = Path(r"C:\Program Files\PowerShell\7\pwsh.exe")
# Windows 全局跨进程桌面排他锁名：统一串行化桌面读屏/点击/截图/启动器/亮屏，防止多进程互相抢前台焦点
DESKTOP_LOCK_NAME = r"Global\ArkRelayDesktopLock"
_WAIT_OBJECT_0 = 0x00000000
_WAIT_ABANDONED = 0x00000080
_WAIT_TIMEOUT = 0x00000102
_ERROR_ACCESS_DENIED = 5
_MUTEX_MODIFY_STATE = 0x00000001
_SYNCHRONIZE = 0x00100000
_RUN_LOCK = threading.Lock()
_DESKTOP_LOCK_TL = threading.local()
# 测试可替换此钩子模拟 Windows kernel32 跨进程排他锁行为
_WIN_LOCK_BACKEND = None
_OCR_POOL_LOCK = threading.Lock()
_OCR_POOL: ThreadPoolExecutor | None = None
_OCR_HUNG_WORKERS = 0
_OCR_MAX_HUNG_WORKERS = 2


def _win_kernel32():
    """返回绑定好原型声明的 kernel32 句柄（支持单测注入桩后端）。"""
    if _WIN_LOCK_BACKEND is not None:
        return _WIN_LOCK_BACKEND
    import ctypes  # noqa: PLC0415
    from ctypes import wintypes  # noqa: PLC0415

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
    k32.CreateMutexW.restype = wintypes.HANDLE
    k32.OpenMutexW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    k32.OpenMutexW.restype = wintypes.HANDLE
    k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    k32.WaitForSingleObject.restype = wintypes.DWORD
    k32.ReleaseMutex.argtypes = [wintypes.HANDLE]
    k32.ReleaseMutex.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL
    return k32


def _win_lock_acquire(name: str, timeout: float) -> int:
    """在 Windows 上创建或打开跨进程桌面排他锁并等待持有，超时抛 TimeoutError。"""
    import ctypes  # noqa: PLC0415

    k32 = _win_kernel32()
    handle = k32.CreateMutexW(None, False, name)
    if not handle:
        err = ctypes.get_last_error() if _WIN_LOCK_BACKEND is None else getattr(k32, "last_error", 0)
        if err == _ERROR_ACCESS_DENIED:
            handle = k32.OpenMutexW(_SYNCHRONIZE | _MUTEX_MODIFY_STATE, False, name)
        if not handle:
            log.debug("无法创建或打开桌面排他锁 %s（错误码 %s）", name, err)
            raise OSError("无法打开桌面操作排他锁")
    ms = int(max(0.0, float(timeout)) * 1000)
    res = k32.WaitForSingleObject(handle, ms)
    if res in (_WAIT_OBJECT_0, _WAIT_ABANDONED):
        if res == _WAIT_ABANDONED:
            log.info("桌面操作排他锁：上次持有方异常退出，已安全接管")
        return handle
    k32.CloseHandle(handle)
    if res == _WAIT_TIMEOUT:
        log.debug("等待桌面排他锁 %s 超时（%.1f 秒）", name, timeout)
        raise TimeoutError("桌面操作排他锁等待超时")
    log.debug("等待桌面排他锁 %s 失败（返回值 0x%X）", name, res)
    raise OSError("等待桌面操作排他锁失败")


def _win_lock_release(handle: int) -> None:
    """释放并关闭 Windows 跨进程桌面排他锁句柄（即使 ReleaseMutex 失败也确保 CloseHandle）。"""
    if not handle:
        return
    try:
        k32 = _win_kernel32()
        try:
            k32.ReleaseMutex(handle)
        finally:
            k32.CloseHandle(handle)
    except Exception:
        log.debug("释放桌面操作排他锁句柄失败", exc_info=True)


@contextmanager
def acquire_desktop_lock(timeout: float = 90.0, *, name: str = DESKTOP_LOCK_NAME):
    """全局跨进程桌面排他锁（同线程可重入，跨线程与跨进程严格串行）。

    - Windows 生产环境：先取进程内锁，再持 Win32 命名排他锁 Global\\ArkRelayDesktopLock；
    - 非 Windows（macOS/Linux 单测环境）：自动降级为进程内锁并严格支持 timeout 超时。
    """
    depth = getattr(_DESKTOP_LOCK_TL, "depth", 0)
    if depth > 0:
        _DESKTOP_LOCK_TL.depth = depth + 1
        try:
            yield
        finally:
            _DESKTOP_LOCK_TL.depth = depth
        return

    deadline = time.monotonic() + max(0.0, float(timeout))
    if not _RUN_LOCK.acquire(timeout=max(0.0, float(timeout))):
        log.debug("进程内桌面排他锁等待超时（%.1f 秒）", timeout)
        raise TimeoutError("桌面操作排他锁等待超时")
    win_handle = 0
    try:
        if (_config.IS_WINDOWS and sys.platform == "win32") or _WIN_LOCK_BACKEND is not None:
            left = max(0.0, deadline - time.monotonic())
            win_handle = _win_lock_acquire(name, left)
        _DESKTOP_LOCK_TL.depth = 1
        try:
            yield
        finally:
            _DESKTOP_LOCK_TL.depth = 0
    finally:
        if win_handle:
            _win_lock_release(win_handle)
        _RUN_LOCK.release()


def _semver_key(raw: str) -> tuple[int, ...]:
    """把语义版本号字符串（如 '7.6.10'）拆成整数元组用于降序比对，不写死任何具体版本号。"""
    nums = [int(x) for x in re.findall(r"\d+", str(raw or ""))]
    return tuple(nums) if nums else (0,)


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
                        ver_k = _semver_key(str(ver_s))
                        if best is None or ver_k > best[0]:
                            best = (ver_k, cand)
            if best is not None:
                return best[1]
        except FileNotFoundError:
            pass
        except OSError as exc:
            log.debug("读取注册表里的 PowerShell 7 安装路径失败：%s", exc)
            log.warning("读取注册表里的脚本运行程序安装路径失败，改按默认位置查找", exc_info=True)
    for candidate in (PWSH,):
        if candidate.is_file():
            return candidate
    found = shutil.which("pwsh")
    if found:
        return Path(found)
    if _config.IS_WINDOWS:
        log.debug("未找到 pwsh.exe，退回默认路径 %s", PWSH)
        log.warning("未找到已安装的脚本运行程序，改按默认位置查找")
    return PWSH


def _console_python() -> str:
    """返回与当前运行环境对应的控制台 python.exe（避免 pythonw.exe 无 stdout 管道导致读不到 OCR JSON）。"""
    exe = Path(sys.executable)
    if exe.name.lower() == "pythonw.exe":
        return str(exe.with_name("python.exe"))
    return str(exe)


def _deskew_rect(x1: float, y1: float, x2: float, y2: float,
                 angle_deg: float, width: int, height: int) -> tuple[int, int, int, int]:
    """当 Windows.Media.Ocr 返回非零 TextAngle 时，把纠偏坐标系下的文字框旋回原图像素坐标。

    背景：2026-11-25 终末地 v1.7 启动器背景图倾斜（TextAngle=-5.6 度），若不旋回原图坐标，
    「开始游戏」按钮会被向下偏移约 40 像素误点到「DirectX 11 启动」。
    """
    if abs(angle_deg) > 0.01 and x2 > x1:
        rad = math.radians(angle_deg)
        cos_a, sin_a = math.cos(rad), math.sin(rad)
        cx, cy = width / 2.0, height / 2.0
        rx1 = ry1 = 1e9
        rx2 = ry2 = -1e9
        for px, py in ((x1, y1), (x2, y1), (x1, y2), (x2, y2)):
            dx, dy = px - cx, py - cy
            nx = cx + dx * cos_a - dy * sin_a
            ny = cy + dx * sin_a + dy * cos_a
            if nx < rx1:
                rx1 = nx
            if ny < ry1:
                ry1 = ny
            if nx > rx2:
                rx2 = nx
            if ny > ry2:
                ry2 = ny
        x1, y1, x2, y2 = rx1, ry1, rx2, ry2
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
        dec = await BitmapDecoder.create_async(stream)
        bmp = await dec.get_software_bitmap_async()
        lang = Language("zh-Hans-CN")
        engine = OcrEngine.try_create_from_language(lang)
        if engine is None:
            raise RuntimeError("OCR 引擎建不起来（zh-Hans-CN）")
        res = await engine.recognize_async(bmp)
        ang = float(res.text_angle) if res.text_angle is not None else 0.0
        w_px, h_px = int(bmp.pixel_width), int(bmp.pixel_height)
        lines: list[dict] = []
        for line in res.lines:
            x1 = y1 = 1e9
            x2 = y2 = 0.0
            parts: list[str] = []
            for word in line.words:
                rc = word.bounding_rect
                if rc.x < x1:
                    x1 = rc.x
                if rc.y < y1:
                    y1 = rc.y
                if rc.x + rc.width > x2:
                    x2 = rc.x + rc.width
                if rc.y + rc.height > y2:
                    y2 = rc.y + rc.height
                parts.append(word.text)
            if not parts:
                continue
            bx, by, bw, bh = _deskew_rect(x1, y1, x2, y2, ang, w_px, h_px)
            lines.append({"text": "".join(parts), "x": bx, "y": by, "w": bw, "h": bh})
        return lines
    finally:
        stream.close()


def _winrt_ocr_lines(path: Path) -> list[dict]:
    """同步封装 WinRT OCR 识别，返回 [{'text','x','y','w','h'}, ...]。"""
    return asyncio.run(_winrt_ocr_lines_async(path))


# 嵌入在 desktop.py 里的独立 OCR 子脚本：由交互桌面中的 pwsh 7 agent.ps1 调用中继 Python 执行，
# 彻底摆脱 PowerShell 5.1 的 ContentType=WindowsRuntime 依赖，并与调用方保持永久同版本。
OCR_HELPER_PY = r'''"""由桌面助手（pwsh 7）调用的 Python 原生 WinRT OCR 辅助脚本。"""
import asyncio
import json
import math
import sys
from pathlib import Path

from winrt.windows.globalization import Language
from winrt.windows.graphics.imaging import BitmapDecoder
from winrt.windows.media.ocr import OcrEngine
from winrt.windows.storage import FileAccessMode, StorageFile


def deskew_rect(x1, y1, x2, y2, angle_deg, width, height):
    if abs(angle_deg) > 0.01 and x2 > x1:
        rad = math.radians(angle_deg)
        cos_a, sin_a = math.cos(rad), math.sin(rad)
        cx, cy = width / 2.0, height / 2.0
        rx1 = ry1 = 1e9
        rx2 = ry2 = -1e9
        for px, py in ((x1, y1), (x2, y1), (x1, y2), (x2, y2)):
            dx, dy = px - cx, py - cy
            nx = cx + dx * cos_a - dy * sin_a
            ny = cy + dx * sin_a + dy * cos_a
            if nx < rx1:
                rx1 = nx
            if ny < ry1:
                ry1 = ny
            if nx > rx2:
                rx2 = nx
            if ny > ry2:
                ry2 = ny
        x1, y1, x2, y2 = rx1, ry1, rx2, ry2
    return int(x1), int(y1), int(x2 - x1), int(y2 - y1)


async def run(img_path: str):
    f = await StorageFile.get_file_from_path_async(str(Path(img_path).resolve()))
    stream = await f.open_async(FileAccessMode.READ)
    try:
        dec = await BitmapDecoder.create_async(stream)
        bmp = await dec.get_software_bitmap_async()
        engine = OcrEngine.try_create_from_language(Language("zh-Hans-CN"))
        if engine is None:
            raise RuntimeError("OCR 引擎建不起来（zh-Hans-CN）")
        res = await engine.recognize_async(bmp)
        ang = float(res.text_angle) if res.text_angle is not None else 0.0
        w_px, h_px = int(bmp.pixel_width), int(bmp.pixel_height)
        lines = []
        for line in res.lines:
            x1 = y1 = 1e9
            x2 = y2 = 0.0
            parts = []
            for word in line.words:
                rc = word.bounding_rect
                if rc.x < x1:
                    x1 = rc.x
                if rc.y < y1:
                    y1 = rc.y
                if rc.x + rc.width > x2:
                    x2 = rc.x + rc.width
                if rc.y + rc.height > y2:
                    y2 = rc.y + rc.height
                parts.append(word.text)
            if not parts:
                continue
            bx, by, bw, bh = deskew_rect(x1, y1, x2, y2, ang, w_px, h_px)
            lines.append({"text": "".join(parts), "x": bx, "y": by, "w": bw, "h": bh})
        return lines
    finally:
        stream.close()


if __name__ == "__main__":
    out = asyncio.run(run(sys.argv[1]))
    sys.stdout.write(json.dumps(out, ensure_ascii=False))
'''

# 交互桌面助手脚本（由 pwsh 7 在 Session 1 执行，负责置前台、唤醒屏幕、截屏、点击；
# 文字识别委派给同目录下的 ocr_helper.py 走 Python 原生 WinRT OCR）。
# 整段内嵌在 desktop.py 里而不是单独放 .ps1，确保部署清单（仅扫 ark_relay/*.py）永远同版本下发。
AGENT_PS = r'''
param([string]$req, [string]$res)
$ErrorActionPreference = 'Stop'
$log = New-Object System.Collections.ArrayList
$out = @{ ok = $false; log = $log; ocr = @(); clicked = @() }
function Save {
  $json = $out | ConvertTo-Json -Depth 6
  $tmp = "$res.tmp"
  [IO.File]::WriteAllText($tmp, $json, [Text.Encoding]::UTF8)
  Move-Item -LiteralPath $tmp -Destination $res -Force
}
try {
  Add-Type -AssemblyName System.Windows.Forms, System.Drawing
  Add-Type @"
using System; using System.Runtime.InteropServices;
public class ArkD {
  [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr h);
  [DllImport("user32.dll")] public static extern bool ShowWindow(IntPtr h, int c);
  [DllImport("user32.dll")] public static extern bool SetCursorPos(int x, int y);
  [DllImport("user32.dll")] public static extern void mouse_event(uint f, uint dx, uint dy, uint d, UIntPtr e);
  [StructLayout(LayoutKind.Sequential)] public struct RECT { public int L, T, R, B; }
  [DllImport("user32.dll")] public static extern bool GetWindowRect(IntPtr h, out RECT r);
  public delegate bool EnumProc(IntPtr h, IntPtr l);
  [DllImport("user32.dll")] public static extern bool EnumWindows(EnumProc cb, IntPtr l);
  [DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr h);
  [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr h, out uint pid);
  [DllImport("user32.dll", CharSet=CharSet.Unicode)] public static extern int GetWindowText(IntPtr h, System.Text.StringBuilder s, int n);
  public static bool IsBrowserName(string procName) {
    if (string.IsNullOrEmpty(procName)) return false;
    var s = procName.Trim().ToLowerInvariant();
    if (s.EndsWith(".exe")) s = s.Substring(0, s.Length - 4);
    if (s == "explorer") return false;
    if (s == "chrome" || s == "chromium" || s == "msedge" || s == "firefox" || s == "iexplore" ||
        s == "brave" || s == "opera" || s == "vivaldi" || s == "maxthon" || s == "theworld" ||
        s == "quark" || s == "liebao") return true;
    return s.Contains("browser") || s.EndsWith("explorer") || s.StartsWith("360se") || s.StartsWith("360chrome");
  }
  public static IntPtr FindByTitle(string part) {
    IntPtr found = IntPtr.Zero;
    EnumWindows((h, l) => {
      if (!IsWindowVisible(h)) return true;
      var sb = new System.Text.StringBuilder(512); GetWindowText(h, sb, 512);
      if (sb.ToString().Contains(part)) {
        uint pid = 0; GetWindowThreadProcessId(h, out pid);
        if (pid != 0) {
          try {
            var pr = System.Diagnostics.Process.GetProcessById((int)pid);
            if (IsBrowserName(pr.ProcessName)) return true;
          } catch {}
        }
        found = h; return false;
      }
      return true;
    }, IntPtr.Zero);
    return found;
  }
}
"@
  $win = $null
  $r = [IO.File]::ReadAllText($req, [Text.Encoding]::UTF8) | ConvertFrom-Json

  # 置前台：按进程名，或 title:窗口标题。同名多进程时按标题定位更稳。
  # 找不到目标窗口时标 focus_missing 并拒绝点击，避免把别的窗口文字误认成启动器。
  $focusMissing = $false
  if ($r.focus) {
    $f = [string]$r.focus
    if ($f -like 'title:*') {
      $want = $f.Substring(6)
      $p = Get-Process -ErrorAction SilentlyContinue |
           Where-Object { $_.MainWindowHandle -ne 0 -and $_.MainWindowTitle -like "*$want*" -and -not [ArkD]::IsBrowserName($_.ProcessName) } |
           Select-Object -First 1
    } else {
      $p = Get-Process -Name $f -ErrorAction SilentlyContinue |
           Where-Object { $_.MainWindowHandle -ne 0 } | Select-Object -First 1
    }
    if ($null -eq $p -and $f -like 'title:*') {
      # Get-Process 的 MainWindowTitle 看不到雷电这类窗口（09-03 实测），
      # 退回枚举所有可见顶层窗口按标题子串找。
      $h2 = [ArkD]::FindByTitle($f.Substring(6))
      if ($h2 -ne [IntPtr]::Zero) {
        [ArkD]::ShowWindow($h2, 9) | Out-Null
        [ArkD]::SetForegroundWindow($h2) | Out-Null
        [void]$log.Add("focus(enum): $f")
        Start-Sleep -Milliseconds 800
        $rc = New-Object ArkD+RECT
        if ([ArkD]::GetWindowRect($h2, [ref]$rc)) { $win = $rc }
        $p = 'enum'
      }
    }
    if ($null -eq $p) {
      [void]$log.Add("focus: 没有 $f 的窗口")
      $focusMissing = $true
      $out.focus_missing = $true
    }
    elseif ($p -eq 'enum') { }
    else {
      [ArkD]::ShowWindow($p.MainWindowHandle, 9) | Out-Null
      [ArkD]::SetForegroundWindow($p.MainWindowHandle) | Out-Null
      [void]$log.Add("focus: $($p.ProcessName) 「$($p.MainWindowTitle)」")
      Start-Sleep -Milliseconds 800
      $rc = New-Object ArkD+RECT
      if ([ArkD]::GetWindowRect($p.MainWindowHandle, [ref]$rc)) { $win = $rc }
    }
  }

  # 屏幕熄灭 5 分钟后 CopyFromScreen 会吐出熄屏前的旧帧，零位移相对鼠标移动可无副作用唤醒屏幕。
  $script:ArkWoke = $false
  function WakeDisplay() {
    if ($script:ArkWoke) { return }
    $script:ArkWoke = $true
    [ArkD]::mouse_event(0x0001, 0, 0, 0, [UIntPtr]::Zero)
    Start-Sleep -Milliseconds 700
  }

  function Shot([string]$path) {
    WakeDisplay
    $b = [Windows.Forms.Screen]::PrimaryScreen.Bounds
    $bmp = New-Object Drawing.Bitmap $b.Width, $b.Height
    $g = [Drawing.Graphics]::FromImage($bmp)
    $g.CopyFromScreen($b.Location, [Drawing.Point]::Empty, $b.Size)
    $g.Dispose()
    $bmp.Save($path, [Drawing.Imaging.ImageFormat]::Png)
    $bmp.Dispose()
  }

  # 文字识别统一委派给中继自带 Python 原生 WinRT OCR（ocr_helper.py），
  # 彻底不再依赖 PowerShell 5.1 的 WindowsRuntime 类型加速器。
  function Ocr([string]$path) {
    $pyExe = if ($r.python) { [string]$r.python } else { 'C:\Program Files\ArkRelay\runtime\python\python.exe' }
    if ($pyExe -match 'pythonw\.exe$') { $pyExe = $pyExe -replace 'pythonw\.exe$', 'python.exe' }
    $helper = if ($r.ocr_helper) { [string]$r.ocr_helper } else { Join-Path $PSScriptRoot 'ocr_helper.py' }
    $errFile = [IO.Path]::GetTempFileName()
    $oldEnc = [Console]::OutputEncoding
    $oldEap = $ErrorActionPreference
    [Console]::OutputEncoding = [Text.Encoding]::UTF8
    $ErrorActionPreference = 'Continue'
    try {
      # 拆分 stderr 到临时文件，防止外部 Warning 污染 stdout JSON；仅非零退出时带出错误详情
      $raw = (& $pyExe -X utf8 $helper $path 2>$errFile)
      $code = $LASTEXITCODE
      $errText = if (Test-Path -LiteralPath $errFile) { ([IO.File]::ReadAllText($errFile, [Text.Encoding]::UTF8)).Trim() } else { '' }
    } finally {
      $ErrorActionPreference = $oldEap
      [Console]::OutputEncoding = $oldEnc
      Remove-Item -LiteralPath $errFile -Force -ErrorAction SilentlyContinue
    }
    if ($code -ne 0) {
      $detail = (@($errText, ($raw | Out-String).Trim()) | Where-Object { $_ }) -join ' | '
      throw ("Python WinRT OCR 失败（退出码 $code）：" + $detail)
    }
    $text = ($raw | Out-String).Trim()
    $lines = New-Object System.Collections.ArrayList
    if (-not $text) { return $lines }
    $parsed = $text | ConvertFrom-Json
    foreach ($item in @($parsed)) {
      if ($null -ne $item) {
        [void]$lines.Add(@{ text = [string]$item.text; x = [int]$item.x; y = [int]$item.y; w = [int]$item.w; h = [int]$item.h })
      }
    }
    return $lines
  }
  # 第二遍识别：黑字配亮黄底的按钮（鹰角启动器「开始游戏」）整屏 OCR 会漏掉。
  # 把聚焦窗口裁出来，灰度 + 高对比（黄底变白、字仍黑），放大两倍再认，
  # 坐标映射回屏幕。2026-09-02 实测整屏那遍读到 15 行就是没有按钮。
  function OcrWindow([string]$shotPath, [string]$outPath) {
    if ($null -eq $win -or $win.R -le $win.L -or $win.B -le $win.T) { return @() }
    $src = $null; $dst = $null; $g = $null; $ia = $null
    try {
      $src = [Drawing.Image]::FromFile($shotPath)
      $w = [Math]::Max(1, $win.R - $win.L); $h = [Math]::Max(1, $win.B - $win.T)
      $dst = New-Object Drawing.Bitmap ($w * 2), ($h * 2)
      $g = [Drawing.Graphics]::FromImage($dst)
      $g.InterpolationMode = [Drawing.Drawing2D.InterpolationMode]::HighQualityBicubic
      $cm = New-Object Drawing.Imaging.ColorMatrix
      # 灰度（Rec.601 权重）再乘 3 拉对比，偏移 -1.0 把中灰以上推成白
      $k = 3.0
      $cm.Matrix00 = 0.299*$k; $cm.Matrix01 = 0.299*$k; $cm.Matrix02 = 0.299*$k
      $cm.Matrix10 = 0.587*$k; $cm.Matrix11 = 0.587*$k; $cm.Matrix12 = 0.587*$k
      $cm.Matrix20 = 0.114*$k; $cm.Matrix21 = 0.114*$k; $cm.Matrix22 = 0.114*$k
      $cm.Matrix40 = -1.0; $cm.Matrix41 = -1.0; $cm.Matrix42 = -1.0
      $cm.Matrix33 = 1.0; $cm.Matrix44 = 1.0
      $ia = New-Object Drawing.Imaging.ImageAttributes
      $ia.SetColorMatrix($cm)
      $rect = New-Object Drawing.Rectangle 0, 0, ($w * 2), ($h * 2)
      $g.DrawImage($src, $rect, $win.L, $win.T, $w, $h, [Drawing.GraphicsUnit]::Pixel, $ia)
      $dst.Save($outPath, [Drawing.Imaging.ImageFormat]::Png)
    } finally {
      if ($null -ne $ia) { $ia.Dispose() }
      if ($null -ne $g) { $g.Dispose() }
      if ($null -ne $src) { $src.Dispose() }
      if ($null -ne $dst) { $dst.Dispose() }
    }
    $found = Ocr $outPath
    $mapped = New-Object System.Collections.ArrayList
    foreach ($ln in $found) {
      [void]$mapped.Add(@{ text = $ln.text; x = [int]($win.L + $ln.x / 2); y = [int]($win.T + $ln.y / 2);
                           w = [int]($ln.w / 2); h = [int]($ln.h / 2) })
    }
    return $mapped
  }
  function InWin($e) {
    if ($null -eq $e) { return $false }
    if ($null -eq $win -or $win.R -le $win.L -or $win.B -le $win.T) { return $true }
    $mx = $e.x + $e.w / 2.0; $my = $e.y + $e.h / 2.0
    return ($mx -ge $win.L -and $mx -le $win.R -and $my -ge $win.T -and $my -le $win.B)
  }
  function Click([int]$x, [int]$y) {
    [ArkD]::SetCursorPos($x, $y) | Out-Null
    Start-Sleep -Milliseconds 250
    [ArkD]::mouse_event(0x0002, 0, 0, 0, [UIntPtr]::Zero)
    Start-Sleep -Milliseconds 60
    [ArkD]::mouse_event(0x0004, 0, 0, 0, [UIntPtr]::Zero)
    $out.clicked += ,@($x, $y)
    [void]$log.Add("click $x,$y")
    Start-Sleep -Milliseconds 1200
  }

  $shot = [string]$r.shot
  $lines = $null
  foreach ($a in @($r.actions)) {
    switch ([string]$a.act) {
      'wait' { Start-Sleep -Milliseconds ([int]$a.ms); [void]$log.Add("wait $($a.ms)") }
      'shot' { Shot $shot; [void]$log.Add("shot $shot") }
      # 仅唤醒屏幕不截屏：供 display_wake.py 在 AUTO-MAS 拉起终末地启动器时使用
      'wake' { WakeDisplay; [void]$log.Add("wake") }
      'ocr' {
        if ($focusMissing) {
          [void]$log.Add("skip ocr: focus missing")
        } else {
          Shot $shot
          # 函数返回的 ArrayList 会被 PowerShell 展开成定长数组，重新装一遍才能 Add
          # 聚焦窗口拿到边界时：窗口增强排在前面，整屏结果只保留中心点落在 $win 内的行，
          # 避免桌面图标或后台其他窗口的同名文字混入或抢先命中。
          $lines = New-Object System.Collections.ArrayList
          $extra = @(OcrWindow $shot ($shot -replace '\.png$', '-x2.png'))
          foreach ($e in $extra) { [void]$lines.Add($e) }
          foreach ($e in @(Ocr $shot)) { if (InWin $e) { [void]$lines.Add($e) } }
          $out.ocr = @($lines)
          [void]$log.Add("ocr $($lines.Count) 行（窗口增强 $($extra.Count) 行）")
        }
      }
      'ocrfile' {
        # 识别已下载的本地图片文件（如鸣潮版本活动日历长图），不截屏
        $lines = New-Object System.Collections.ArrayList
        foreach ($e in @(Ocr ([string]$a.path))) { [void]$lines.Add($e) }
        $out.ocr = @($lines)
        [void]$log.Add("ocrfile $($lines.Count) 行")
      }
      'click' {
        if ($focusMissing) { [void]$log.Add("skip click: focus missing") }
        else { Click ([int]$a.x) ([int]$a.y) }
      }
      'click_text' {
        if ($focusMissing) { [void]$log.Add("skip click: focus missing") }
        else {
          if ($null -eq $lines) {
            Shot $shot
            $lines = New-Object System.Collections.ArrayList
            foreach ($e in @(OcrWindow $shot ($shot -replace '\.png$', '-x2.png'))) { [void]$lines.Add($e) }
            foreach ($e in @(Ocr $shot)) { if (InWin $e) { [void]$lines.Add($e) } }
            $out.ocr = @($lines)
          }
          $want = ([string]$a.text) -replace '\s', ''
          # 两字及以内的按钮词（如「确认」「更新」）必须整行完全相等，防止误点新闻标题「版本更新公告」。
          $hit = $lines | Where-Object {
            $t = ($_.text -replace '\s', '')
            if ($want.Length -le 2) { $t -eq $want } else { $t -like "*$want*" }
          } | Select-Object -First 1
          if ($null -eq $hit -and $want.Length -ge 4) {
            # 四字及以上容忍 1 个字的 OCR 误差（如「开始游戏」被认成「丹始游戏」）
            $hit = $lines | Where-Object {
              $t = ($_.text -replace '\s', ''); $ok = $false
              for ($i = 0; $i -le $t.Length - $want.Length; $i++) {
                $miss = 0
                for ($j = 0; $j -lt $want.Length; $j++) { if ($t[$i + $j] -ne $want[$j]) { $miss++ } }
                if ($miss -le 1) { $ok = $true; break }
              }
              $ok
            } | Select-Object -First 1
          }
          if ($null -eq $hit) { [void]$log.Add("click_text: 屏幕上没有「$want」") }
          else {
            # 记录命中的完整 OCR 行，供上线核对确认两字短词不会误点长标题。
            [void]$log.Add("click_text: 点了「$($hit.text)」")
            Click ([int]($hit.x + $hit.w / 2)) ([int]($hit.y + $hit.h / 2))
          }
        }
      }
      default {
        [void]$log.Add("不认识的动作 $($a.act)")
        throw "不认识的动作 $($a.act)"
      }
    }
  }
  $out.ok = $true
} catch {
  [void]$log.Add("ERR " + $_.Exception.Message)
}
Save
'''


def _fuzzy_in(want: str, hay: str, max_miss: int = 1) -> bool:
    n = len(want)
    if n == 0 or len(hay) < n:
        return False
    for i in range(len(hay) - n + 1):
        miss = sum(1 for a, b in zip(want, hay[i:i + n], strict=True) if a != b)
        if miss <= max_miss:
            return True
    return False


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
    """Dispatch actions into the desktop session. Every method returns an empty
    result on failure and never raises."""

    def __init__(self, state_dir: Path, spawn=None, timeout: float = 90, spawn_hidden=None):
        self.dir = Path(state_dir) / "desktop"
        self.agent = self.dir / "agent.ps1"
        self.ocr_helper = self.dir / "ocr_helper.py"
        self.timeout = timeout
        # `spawn` 用于需要置前台的交互任务（Session 1 保留 SetForegroundWindow 权限）；
        # `spawn_hidden` 用于截屏/纯读屏等无窗口后台任务，绝不抢前台焦点。
        self._spawn = spawn or self._spawn_default
        self._spawn_hidden = spawn_hidden or spawn or self._spawn_hidden_default
        # 记录每次桌面助手调用的问答明细。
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

    # -- 派发与落盘 --
    def _ensure_agent(self) -> None:
        """把内嵌的 agent.ps1（pwsh 7）与 ocr_helper.py（Python WinRT）按 SHA-256 原子同步落盘。"""
        self.dir.mkdir(parents=True, exist_ok=True)
        want = hashlib.sha256(AGENT_PS.encode("utf-8")).hexdigest()
        stamp = self.dir / "agent.sha256"
        if not (self.agent.exists() and stamp.exists() and stamp.read_text().strip() == want):
            atomic_write_bytes(self.agent, b"\xef\xbb\xbf" + AGENT_PS.encode("utf-8"))
            atomic_write_text(stamp, want)
        want_ocr = hashlib.sha256(OCR_HELPER_PY.encode("utf-8")).hexdigest()
        stamp_ocr = self.dir / "ocr_helper.sha256"
        if not (self.ocr_helper.exists() and stamp_ocr.exists() and stamp_ocr.read_text().strip() == want_ocr):
            atomic_write_text(self.ocr_helper, OCR_HELPER_PY)
            atomic_write_text(stamp_ocr, want_ocr)

    @staticmethod
    def _spawn_default(exe: Path, cwd: Path, args: tuple[str, ...]) -> bool:
        from ark_relay.features.preupdate import _spawn_via_task  # noqa: PLC0415 - avoids a circular import
        return _spawn_via_task(exe, cwd, args)

    @staticmethod
    def _spawn_hidden_default(exe: Path, cwd: Path, args: tuple[str, ...]) -> bool:
        from ark_relay.features.preupdate import _spawn_hidden_via_task  # noqa: PLC0415 - avoids a circular import
        return _spawn_hidden_via_task(exe, cwd, args)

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

    def _prune_work(self) -> None:
        cutoff = time.time() - self.WORK_KEEP_SECONDS
        for pattern in self._WORK_GLOBS:
            for f in self.dir.glob(pattern):
                try:
                    old = f.stat().st_mtime < cutoff
                except OSError:
                    continue
                if old:
                    _drop(f)

    def _run(self, actions: list[dict], focus: str | None, timeout: float | None, *,
             warn_error: bool = True) -> dict:
        self._ensure_agent()
        self._prune_work()
        rid = uuid.uuid4().hex[:8]
        req = self.dir / f"req-{rid}.json"
        res = self.dir / f"res-{rid}.json"
        shot = self.dir / f"shot-{rid}.png"
        atomic_write_text(req, json.dumps(
            {"focus": focus, "actions": actions, "shot": str(shot),
             "python": _console_python(), "ocr_helper": str(self.ocr_helper)},
            ensure_ascii=False))
        # 需要置前台（focus）时保留交互会话路由以确保 SetForegroundWindow 权限；
        # 纯截屏/读图/唤醒走无窗口路由。外壳统一使用动态解析的最新版 pwsh 7，零 5.1 回退。
        spawn = self._spawn if focus else self._spawn_hidden
        ok = spawn(resolve_pwsh(), self.dir,
                   ("-NoProfile", "-WindowStyle", "Hidden", "-ExecutionPolicy", "Bypass", "-File",
                    str(self.agent), str(req), str(res)))
        if not ok:
            (log.warning if warn_error else log.info)("桌面助手没能在交互会话里起来")
            _drop(req)
            return {"ok": False, "log": ["没能起来"], "ocr": [], "shot": str(shot)}
        def _try_read_res() -> "dict | None":
            if not res.exists():
                return None
            try:
                data = json.loads(res.read_text(encoding="utf-8-sig"))
                if not isinstance(data, dict):
                    return None
                data["shot"] = str(shot)
                return data
            except (OSError, ValueError):
                return None

        # 先检查同步返回的结果（如测试替身或极快完成），无需额外建目录监听
        data = _try_read_res()
        if data is not None:
            _drop(req, res)
            return data

        from ark_relay.core import watch as _dir_watch  # noqa: PLC0415

        wake = threading.Event()
        stop_watch = threading.Event()
        watching = False
        try:
            watching = _dir_watch.start(self.dir, wake, stop_event=stop_watch)
        except Exception:  # noqa: BLE001 - 监听建不起时仍靠有限超时退避兜底
            watching = False
        deadline = time.monotonic() + (timeout or self.timeout)
        try:
            while True:
                data = _try_read_res()
                if data is not None:
                    # The answer is in `data` now; the request and the result file are
                    # not read again. The screenshot stays (WORK_KEEP_SECONDS).
                    _drop(req, res)
                    return data
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                wake.clear()
                # 再查一次防止结果在 wake.clear() 前瞬间落盘
                data = _try_read_res()
                if data is not None:
                    _drop(req, res)
                    return data
                # 有原生目录监听时事件驱动唤醒（上限 5s 兜底）；无监听时退避等待
                wait_cap = 5.0 if watching else 0.5
                wake.wait(timeout=min(left, wait_cap))
        finally:
            if watching:
                stop_watch.set()
                _dir_watch.stop(stop_watch, timeout=1.0)
        (log.warning if warn_error else log.info)("桌面助手 %s 超时没有结果", rid)
        # 超时后主动清理遗留请求文件并回收对应孤儿 pwsh 进程
        _drop(req, self.dir / f"res-{rid}.json.tmp")
        if _config.IS_WINDOWS:
            try:
                st, orphan = winproc.find_by_name(("pwsh.exe",), cmdline_sub=req.name)
                if st is winproc.ProcState.ALIVE:
                    for proc in orphan:
                        winproc.terminate_pid(proc.pid, expected_name="pwsh.exe", tree=True, timeout=3.0)
            except Exception:  # noqa: BLE001
                log.debug("桌面助手 %s 超时回收孤儿进程失败", rid, exc_info=True)
        return {"ok": False, "log": ["超时"], "ocr": [], "shot": str(shot)}

    # -- common combinations --
    def read(self, focus: str | None = None, settle_ms: int = 0, *,
             warn_missing: bool = True, warn_error: bool = True) -> Screen:
        acts = ([{"act": "wait", "ms": settle_ms}] if settle_ms else []) + [{"act": "ocr"}]
        data = self.run(acts, focus=focus, warn_error=False)
        lines = [Line(str(o.get("text") or ""), int(o.get("x") or 0), int(o.get("y") or 0),
                      int(o.get("w") or 0), int(o.get("h") or 0))
                 for o in (data.get("ocr") or [])]
        if focus and _focus_missing(data):
            # What was read is whatever window happened to be in front - another
            # program's text must never pass for the launcher's. Polling loops waiting
            # for a newly-launched game window pass warn_missing=False so each poll
            # does not fire a separate group alarm before the loop retries or reports.
            (log.warning if warn_missing else log.info)(
                "桌面读屏：没找到 %s 的窗口，读到的不算数（截图 %s）", focus, data.get("shot"))
            return Screen([], Path(data.get("shot") or ""), focus_missing=True)
        if not data.get("ok"):
            # The agent failed part-way (did not start, timed out, threw): whatever
            # lines came back are not a full read of the screen, so none count.
            why = "；".join(map(str, data.get("log") or [])) or "桌面助手没给结果"
            (log.warning if warn_error else log.info)("桌面读屏失败：%s", why)
            return Screen([], Path(data.get("shot") or ""), error=why)
        return Screen(lines, Path(data.get("shot") or ""))

    def read_file(self, path: Path, timeout: float = 90) -> "list[Line] | None":
        """OCR one image file (not the screen); None when the agent failed."""
        data = self.run([{"act": "ocrfile", "path": str(path)}], timeout=timeout, warn_error=False)
        if not data.get("ok"):
            log.warning("桌面助手读图失败：%s", "；".join(map(str, data.get("log") or [])))
            return None
        return [Line(str(o.get("text") or ""), int(o.get("x") or 0), int(o.get("y") or 0),
                     int(o.get("w") or 0), int(o.get("h") or 0))
                for o in (data.get("ocr") or [])]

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
    "chrome", "chromium", "msedge", "firefox", "iexplore",
    "brave", "opera", "vivaldi", "maxthon", "theworld", "quark", "liebao",
})
_BROWSER_DIR_NAMES = frozenset({
    "chrome", "chromium", "edge", "firefox", "brave-browser", "opera", "vivaldi",
    "maxthon", "theworld", "quark", "liebao", "sogouexplorer", "2345explorer", "360se6", "360chrome",
})
_BROWSER_TITLE_SUFFIX_RE = re.compile(
    r"(?:"
    r"浏览器"
    r"|\bbrowser(?:\s+v?[\d.]+)?$"
    r"|(?:[-—–|]\s*|^)(?:"
    r"google\s+chrome|chrome|chromium"
    r"|microsoft\s*\u200b?\s*edge(?:\s*[-—–|]\s*\S+)*|edge"
    r"|mozilla\s+firefox|firefox"
    r"|brave|opera|vivaldi|maxthon|cent(?:\s+browser)?|theworld"
    r"|傲游|世界之窗|夸克"
    r")(?:\s*(?:v?[\d.]+|[（(][^）)]*[）)]))?$"
    r")",
    re.I,
)
_UIA_PUNCT_RE = re.compile(r"[\s\u3000·•.,，。!！?？:：;；…()（）\[\]【】「」『』<>《》\"'`]+")
_UIA_SAFE_PREFIXES = ("立即",)
_UIA_REJECT_TOKENS = (
    "取消", "不要", "关闭", "跳过", "拒绝", "说明", "详情", "帮助", "退出", "暂不", "以后", "稍后",
)


def _uia_pid_map() -> dict[int, winproc.ProcInfo]:
    """通过 winproc.snapshot() 抓取当前活跃进程 PID -> ProcInfo 映射，供结构化浏览器身份核验。"""
    try:
        state, infos = winproc.snapshot()
        if state is winproc.ProcState.ALIVE:
            return {int(p.pid): p for p in infos if int(p.pid) > 0}
    except Exception:  # noqa: BLE001 - 进程表暂不可读时仍保留窗口类/进程名/标题判定
        pass
    return {}


def _uia_win_pid(win) -> int:
    """安全读取单个 UIA 顶层窗口的 ProcessId；COM 报错（如关闭中的窗口）隔离返回 0。"""
    try:
        return int(getattr(win, "ProcessId", 0) or 0)
    except Exception:  # noqa: BLE001 - 单个即将关闭窗口的 COM 异常不得中断其他窗口遍历
        return 0


def _uia_win_str(win, attr: str) -> str:
    """安全读取单个 UIA 窗口字符串属性，隔离单窗口 COM 异常。"""
    try:
        return str(getattr(win, attr, "") or "").strip()
    except Exception:  # noqa: BLE001
        return ""


def _is_browser_stem(stem: str) -> bool:
    """按内核可执行名与通用命名形态判定进程主干是否属于浏览器（覆盖任意 *browser / *explorer / 360*）。"""
    if not stem or stem == "explorer":
        return False
    return (
        stem in _BROWSER_ENGINE_STEMS
        or "browser" in stem
        or stem.endswith("explorer")
        or stem.startswith(("360se", "360chrome"))
    )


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
    if _is_browser_stem(stem):
        return True
    if exe_path:
        dir_parts = [seg.lower() for seg in exe_path.replace("/", "\\").split("\\")[:-1] if seg]
        if any("browser" in seg or seg in _BROWSER_DIR_NAMES for seg in dir_parts):
            return True
    return False


def _is_browser_window(win, pid_map: dict[int, winproc.ProcInfo]) -> bool:
    """[3STRIKE-REBUILD] 结构化浏览器窗口守卫：先查 OS 窗口类与实时进程身份，缺省窗口类时再查标题后缀。"""
    cls_name = _uia_win_str(win, "ClassName").lower()
    if cls_name and (
        cls_name in _BROWSER_CLASS_EXACT
        or any(cls_name.startswith(pref) for pref in _BROWSER_CLASS_PREFIXES)
    ):
        return True

    pid = _uia_win_pid(win)
    info = pid_map.get(pid) if pid > 0 else None
    pname = _uia_win_str(win, "ProcessName")
    exe_path = info.exe if info is not None else ""
    if info is not None and not pname:
        pname = info.name
    if _is_browser_exe(pname, exe_path):
        return True

    if not cls_name:
        wname = _uia_win_str(win, "Name")
        return bool(wname and _BROWSER_TITLE_SUFFIX_RE.search(wname))
    return False


def _uia_find_window(uia, focus: str | None):
    """在 UIA 顶层窗口里按 focus（'title:标题子串' 或进程名）定位目标窗口，找不到严格返回 None。

    安全红线（fail-closed）：
    1. 显式 `title:` 匹配经结构化浏览器守卫（OS 窗口类 + 实时进程 exe 身份 + 严格标题后缀）跳过浏览器，绝不点进网页标签页；
    2. 按进程名定位时严格通过原生 winproc 查询真实在跑 PID：目标进程未运行或拿不到 PID 一律返回 None，
       绝不退回宽泛窗口标题子串去误点标题恰好含进程名的浏览器窗口；
    3. 单个损坏/关闭中窗口读取 COM 属性失败只跳过该窗口，绝不中断后续真窗口查找。
    """
    root = uia.GetRootControl()
    if not focus:
        get_fg = getattr(uia, "GetForegroundControl", None)
        return get_fg() if callable(get_fg) else root
    children = list(root.GetChildren() or [])
    if focus.startswith("title:"):
        want = focus[6:]
        if not want:
            return None
        pid_map = _uia_pid_map()
        for w in children:
            if _is_browser_window(w, pid_map):
                continue
            if want in _uia_win_str(w, "Name"):
                return w
        return None
    # 按进程名定位：先用 Batch 3A 原生 winproc 拿真实在跑 PID 集合，拿不到一律 fail-closed 拒点
    exe_name = focus if focus.lower().endswith(".exe") else f"{focus}.exe"
    try:
        state, infos = winproc.find_by_name((exe_name,))
    except Exception:  # noqa: BLE001 - 进程枚举失败按保守策略返回 None
        return None
    if state is not winproc.ProcState.ALIVE:
        return None
    pids = {int(p.pid) for p in infos if int(p.pid) > 0}
    if not pids:
        return None
    for w in children:
        wpid = _uia_win_pid(w)
        if wpid in pids:
            return w
    return None


def _uia_match_rank(ctrl_name: str, ctrl_type: str, wants: list[str]) -> "tuple[int, int] | None":
    """评估控件与目标按钮文案的匹配优先级（越小越优）；非 ButtonControl 或不匹配返回 None。

    严格防误触规则：
    1. 严格仅允许点击 ButtonControl（绝不点 HyperlinkControl / TextControl 等）；
    2. 规范化去除空白与标点后要求整名相等，严禁任意子串匹配；
    3. 仅对 >=3 字目标额外放行正向安全前缀（如「立即更新游戏」匹配「更新游戏」）；
    4. 显式拒绝含「取消 / 不要 / 关闭 / 跳过 / 拒绝 / 说明 / 详情 / 帮助」等否定或说明词的按钮，
       杜绝把「开始游戏说明」当「开始游戏」、把「取消更新游戏」当「更新游戏」。
    """
    if ctrl_type != "ButtonControl":
        return None
    got = _UIA_PUNCT_RE.sub("", ctrl_name)
    if not got:
        return None
    for idx, raw_want in enumerate(wants):
        want = _UIA_PUNCT_RE.sub("", raw_want)
        if not want:
            continue
        if any(bad in got and bad not in want for bad in _UIA_REJECT_TOKENS):
            continue
        if got == want:
            return (0, idx)
        if len(want) >= 3 and any(got == prefix + want for prefix in _UIA_SAFE_PREFIXES):
            return (1, idx)
    return None


def _uia_node_info(node) -> "tuple[bool, str, str] | None":
    """安全读取单个 UIA 控件的 IsEnabled / Name / ControlTypeName，隔离 COM 属性异常。"""
    try:
        enabled = getattr(node, "IsEnabled", True)
        if enabled is False:
            return False, "", ""
        cname = str(getattr(node, "Name", "") or "")
        ctype = str(getattr(node, "ControlTypeName", "") or "")
        return True, cname, ctype
    except Exception:  # noqa: BLE001 - 单控件读属性抛错时不点击且不中止整棵树遍历
        return None


def _uia_node_children(node) -> list:
    """安全展开单个 UIA 控件子节点，隔离 COM 枚举异常。"""
    get_children = getattr(node, "GetChildren", None)
    if not callable(get_children):
        return []
    try:
        return list(get_children() or [])
    except Exception:  # noqa: BLE001
        return []


def _uia_invoke_or_click(win, ctrl) -> str:
    """触发 UIA 目标控件：优先无光标偏移的 InvokePattern，不可用时再调 Click(simulateMove=False)。"""
    for fn_name in ("SetActive", "SetFocus"):
        fn = getattr(win, fn_name, None)
        if callable(fn):
            try:
                fn()
                break
            except Exception:  # noqa: BLE001
                pass
    inv_avail = getattr(ctrl, "IsInvokePatternAvailable", None)
    get_inv = getattr(ctrl, "GetInvokePattern", None)
    if callable(get_inv):
        try:
            can_invoke = bool(inv_avail()) if callable(inv_avail) else True
            if can_invoke:
                pat = get_inv()
                if pat is not None and callable(getattr(pat, "Invoke", None)):
                    pat.Invoke()
                    return "InvokePattern"
        except Exception:  # noqa: BLE001 - InvokePattern 失败时继续尝试 Click
            pass
    rect = getattr(ctrl, "BoundingRectangle", None)
    if rect is not None:
        w = getattr(rect, "width", None)
        h = getattr(rect, "height", None)
        rw = w() if callable(w) else (getattr(rect, "right", 0) - getattr(rect, "left", 0))
        rh = h() if callable(h) else (getattr(rect, "bottom", 0) - getattr(rect, "top", 0))
        if rw <= 0 or rh <= 0:
            raise ValueError("控件无可见边界，拒绝点击")
    click_fn = getattr(ctrl, "Click", None)
    if not callable(click_fn):
        raise RuntimeError("控件既不支持 InvokePattern 也无 Click 方法")
    try:
        click_fn(simulateMove=False)
    except TypeError:
        click_fn()
    return "Click"


@contextmanager
def _uia_com_scope(uia):
    """在 Windows 后台线程初始化 UIA COM 环境（兼容无 UIAutomationInitializerInThread 的离线替身）。"""
    init_cls = getattr(uia, "UIAutomationInitializerInThread", None)
    if callable(init_cls):
        with init_cls():
            yield
        return
    yield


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
    try:
        with _uia_com_scope(uia):
            try:
                win = _uia_find_window(uia, focus)
            except Exception as exc:  # noqa: BLE001
                return False, f"枚举 UIA 窗口失败：{type(exc).__name__}: {exc}"
            if win is None:
                return False, f"UIA 没找到 {focus} 的窗口"

            # 广度优先遍历目标窗口内的控件树（上限 500 节点 + 超时截断），仅匹配可用 ButtonControl
            best: tuple[tuple[int, int], object, str, str] | None = None
            queue: list = [win]
            visited = 0
            while queue and visited < _UIA_MAX_NODES and time.monotonic() < deadline:
                node = queue.pop(0)
                visited += 1
                info = _uia_node_info(node)
                if info is None or not info[0]:
                    continue
                _enabled, cname, ctype = info
                rank = _uia_match_rank(cname, ctype, wants)
                if rank is not None and (best is None or rank < best[0]):
                    best = (rank, node, cname, ctype)
                    if rank == (0, 0):  # 精确命中的首个目标 ButtonControl 直接锁定
                        break
                queue.extend(_uia_node_children(node))

            if best is None:
                return False, f"窗口内扫描 {visited} 个控件未找到「{'/'.join(wants)}」"
            _rank, target, cname, ctype = best
            try:
                how = _uia_invoke_or_click(win, target)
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
                log.warning("本地读图跳过：已有 %d 个读图任务卡死，停止继续新开", _OCR_HUNG_WORKERS)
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
        log.warning("本地读图超时（超过 %.0f 秒）", timeout)
        return None
    except Exception as exc:  # noqa: BLE001 - WinRT 依赖缺失或图片损坏时记录并安全返回 None
        log.debug("本地读图失败（%s）：%s", target.name, exc)
        log.warning("本地读图失败", exc_info=True)
        return None
    return "\n".join(str(ln.get("text") or "") for ln in lines).strip()


def kill(*names: str) -> bool:
    """按进程名列表通过 Win32 原生 winproc 强制结束目标程序（程序本就不在或竞态已退出均不算错）。"""
    ok = True
    for name in names:
        try:
            done, why = winproc.terminate_by_name((name,), tree=False, timeout=30.0)
        except Exception as exc:  # noqa: BLE001 - 防测试替身或底层异常中断其余进程关闭
            log.warning("结束 %s 没成功：%s", name, exc)
            ok = False
            continue
        if not done:
            log.warning("结束 %s 没成功：%s", name, why)
            ok = False
    return ok
