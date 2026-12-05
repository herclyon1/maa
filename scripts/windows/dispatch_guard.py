"""派发闸门——手动跑任务的唯一入口。杜绝 2026-09-01 上午那种乱象。

那天的连锁：我派了**整条队列** → 队列成员被 taskkill → AUTO-MAS 判失败
**整队从头重试** → 我再手动派发 → 两个指挥官打架 → MAA 重复吃药、
三个游戏同时在线、用户被迫拔电重启。

三条铁规，全部由这个工具强制：
1. 只派单脚本。派队列必须显式 --queue，且会打印整队重试的警告。
2. 派发前查忙闲：有任何脚本/游戏在跑就拒绝派发，先 stop 或等完。
3. stop 走正确顺序：先 API 停（队列+脚本都停）→ 等收干净 → 还有残留
   才 taskkill → 最后**复查有没有被 AUTO-MAS 重新拉起**，拉起就再停一轮。
   （直接 taskkill 正是连锁的导火索。）

用法（经 winrun --py 在游戏机上跑）：
    dispatch_guard.py status
    dispatch_guard.py start MAA|MaaEnd|OK-WW
    dispatch_guard.py start-queue 早班        # 明知故犯才用
    dispatch_guard.py stop                      # 停干净所有
"""
import json
import os
import re
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
import urllib.error
import urllib.request

# winrun.sh --py ships scripts/mac/lib/relay_code.py and arklog.py next to this script
# (imports at column 0); relay_code finds the installed relay's code for debug mode.
# Run from the repo (tests), they are found in scripts/mac/lib.
sys.path.append(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "mac", "lib"))
import arklog
import relay_code

API = "http://127.0.0.1:36163"
# 游戏进程留给 AUTO-MAS/脚本自己关；这里只认「脚本在不在跑」
SCRIPT_EXES = ("MAA.exe", "MaaEnd.exe")
GAME_EXES = ("dnplayer.exe", "Client-Win64-Shipping.exe", "Endfield.exe", "Wuthering Waves.exe")
OKWW_PY_HOSTS = ("pythonw.exe", "python.exe")
OKWW_CMD_SUB = "\\ok-ww\\"
TZ_BJ = timezone(timedelta(hours=8))
TZ_AUTOMAS = timezone(timedelta(hours=4))
HISTORY_DIR = r"D:\ark\automas\history"
RELAY_LOG = arklog.RELAY_LOG
SCRIPT_LOGS = (
    ("ok-ww", "ok-script.log", arklog.OKWW_LOG),
    ("MAA", "asst.log", r"D:\ark\maa\debug\asst.log"),
    ("MAA", "gui.log", arklog.MAA_GUI_LOG),
    ("MaaEnd", "maafw.log", r"D:\ark\maaend\debug\maafw.log"),
)
_HEARTBEAT_RE = re.compile(r"下一个闹钟\s+\d{2}:\d{2}\s+在跑巡查")
_TAIL_BYTES = 65536
_RECENT_LOG_SECS = 900


# AUTO-MAS's /api/dispatch/start body since its update of 2026-11-16 21:21 (Beijing): the old
# {"taskId", "mode"} gets 422. The relay builds the same bodies (ark_relay/features/commands.py
# dispatch_body, where the upstream sources are named); relay/tests/test_schedule.py checks the two
# agree. Kept here as well: this script runs on its own over winrun.
def start_body(*, script_id="", queue_id=""):
    node = {"uid": queue_id} if queue_id else {"uid": "-", "children": {"0": {"uid": script_id}}}
    return {"mode": "AutoProxy", "tasks": {"0": node}}


def _said(r) -> str:
    """The start's answer in words: a 422 is AUTO-MAS not taking the body's shape."""
    if r.get("HTTP") == 422:
        return "调度程序不认这次派发的写法（它回 422），它升级后改过派发的格式，这个脚本要跟着改：" + str(r.get("msg", ""))
    return f"{r.get('status')} {r.get('message', '')}"


def post(path, body=None):
    req = urllib.request.Request(API + path, data=json.dumps(body or {}).encode(),
                                 headers={"Content-Type": "application/json"},
                                 method="POST")
    try:
        return json.loads(urllib.request.urlopen(req, timeout=25).read().decode())
    except urllib.error.HTTPError as e:
        return {"HTTP": e.code, "msg": e.read().decode()[:120]}


def _is_okww_cmdline(cmdline: str) -> bool:
    """判断命令行是否属于 OK-WW 安装目录（带路径分隔符，杜绝把 dispatch_guard start OK-WW 自己算成在跑）。"""
    return OKWW_CMD_SUB in str(cmdline or "").replace("/", "\\").lower()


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
    k32.GetProcessTimes.argtypes = [
        wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
    ]
    k32.GetProcessTimes.restype = wintypes.BOOL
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


def _ctypes_list_procs() -> "list[tuple[int, str, str, float, int]] | None":
    """标准库 Win32 ctypes 兜底：裸系统 Python 无 psutil 时枚举 (pid, name, cmdline, create_time, ppid)。"""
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

    class _FILETIME(ctypes.Structure):
        _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]

    try:
        k32 = ctypes.windll.kernel32
        ntdll = ctypes.windll.ntdll
        _bind_win32_proc_apis(k32, ntdll)
        snap = k32.CreateToolhelp32Snapshot(0x00000002, 0)
        if not snap or snap == wintypes.HANDLE(-1).value:
            return None
        rows: list[tuple[int, str, str, float, int]] = []
        try:
            pe = _PROCESSENTRY32W()
            pe.dwSize = ctypes.sizeof(pe)
            if not k32.Process32FirstW(snap, ctypes.byref(pe)):
                return None
            while True:
                pid = int(pe.th32ProcessID)
                ppid = int(pe.th32ParentProcessID)
                name = str(pe.szExeFile or "")
                cmdline = ""
                ctime = 0.0
                h = k32.OpenProcess(0x1000, False, pid)
                if h:
                    try:
                        ct, et, kt, ut = _FILETIME(), _FILETIME(), _FILETIME(), _FILETIME()
                        if k32.GetProcessTimes(h, ctypes.byref(ct), ctypes.byref(et), ctypes.byref(kt), ctypes.byref(ut)):
                            ft100 = (ct.dwHighDateTime << 32) | ct.dwLowDateTime
                            # FILETIME (1601-01-01 起百纳秒) 转 Unix 秒
                            ctime = max(0.0, (ft100 - 116444736000000000) / 10_000_000.0)
                        if name.lower() in OKWW_PY_HOSTS:
                            ret_len = wintypes.ULONG(0)
                            ntdll.NtQueryInformationProcess(h, 60, None, 0, ctypes.byref(ret_len))
                            if ret_len.value > 0:
                                buf = ctypes.create_string_buffer(ret_len.value)
                                if ntdll.NtQueryInformationProcess(h, 60, buf, ret_len.value, ctypes.byref(ret_len)) == 0:
                                    us = _UNICODE_STRING.from_buffer(buf)
                                    if us.Buffer and us.Length:
                                        cmdline = ctypes.wstring_at(us.Buffer, us.Length // 2)
                    finally:
                        k32.CloseHandle(h)
                rows.append((pid, name, cmdline, ctime, ppid))
                if not k32.Process32NextW(snap, ctypes.byref(pe)):
                    break
        finally:
            k32.CloseHandle(snap)
        return rows
    except Exception:  # noqa: BLE001 - Win32 枚举异常时返回 None（fail-closed）
        return None


def _list_procs() -> "list[tuple[int, str, str, float]] | None":
    """枚举当前全部进程 (pid, name, cmdline, create_time)；优先 psutil，无 psutil 回退标准库 ctypes。"""
    try:
        import psutil  # noqa: PLC0415
    except ImportError:
        raw = _ctypes_list_procs()
        return None if raw is None else [(pid, name, cmd, ct) for pid, name, cmd, ct, _ in raw]

    rows: list[tuple[int, str, str, float]] = []
    try:
        for proc in psutil.process_iter(attrs=("pid", "name", "cmdline", "create_time")):
            try:
                info = proc.info
                pid = int(info.get("pid") or 0)
                name = str(info.get("name") or "")
                cmdline = " ".join(str(x) for x in (info.get("cmdline") or ()))
                ctime = float(info.get("create_time") or 0.0)
                rows.append((pid, name, cmdline, ctime))
            except (psutil.NoSuchProcess, psutil.ZombieProcess, TypeError, ValueError):
                continue
    except Exception:  # noqa: BLE001 - 枚举异常时返回 None（fail-closed）
        return None
    return rows


def _ctypes_kill_tree(root_pids: "list[int]") -> None:
    """标准库 Win32 ctypes 兜底：按父子关系收集进程树并逐个 TerminateProcess。"""
    if os.name != "nt" or not root_pids:
        return
    import ctypes  # noqa: PLC0415
    raw = _ctypes_list_procs() or []
    children: dict[int, list[int]] = {}
    for pid, _name, _cmd, _ct, ppid in raw:
        children.setdefault(ppid, []).append(pid)
    order: list[int] = []
    seen: set[int] = set()
    stack = list(root_pids)
    while stack:
        cur = stack.pop()
        if cur in seen:
            continue
        seen.add(cur)
        for ch in children.get(cur, ()):
            stack.append(ch)
        order.append(cur)
    k32 = ctypes.windll.kernel32
    _bind_win32_proc_apis(k32)
    # 先子后父结束
    for pid in reversed(order):
        h = k32.OpenProcess(0x0001 | 0x00100000, False, int(pid))
        if not h:
            continue
        try:
            if k32.TerminateProcess(h, 1):
                k32.WaitForSingleObject(h, 3000)
        finally:
            k32.CloseHandle(h)


def _kill_pids(pids: "list[int]") -> None:
    """按 PID 列表连带子进程树强制终止（优先 psutil，无 psutil 回退标准库 ctypes）。"""
    clean = [int(p) for p in pids if int(p) > 0]
    if not clean:
        return
    try:
        import psutil  # noqa: PLC0415
    except ImportError:
        _ctypes_kill_tree(clean)
        return

    targets = []
    seen: set[int] = set()
    for pid in clean:
        try:
            proc = psutil.Process(pid)
            for ch in proc.children(recursive=True):
                if ch.pid not in seen:
                    seen.add(ch.pid)
                    targets.append(ch)
            if proc.pid not in seen:
                seen.add(proc.pid)
                targets.append(proc)
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue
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


def _kill_by_name(exe: str) -> None:
    """按进程名（大小写不敏感）连带子进程树强制终止。"""
    procs = _list_procs()
    if not procs:
        return
    want = exe.lower()
    _kill_pids([pid for pid, name, _cmd, _ct in procs if name.lower() == want])


def okww_pids() -> "list[str]":
    """返回所有属于 OK-WW 安装目录的 pythonw.exe / python.exe 的 PID 字符串列表（零 PowerShell）。"""
    procs = _list_procs()
    if not procs:
        return []
    return [
        str(pid) for pid, name, cmd, _ct in procs
        if name.lower() in OKWW_PY_HOSTS and _is_okww_cmdline(cmd)
    ]


def running():
    """查询当前在跑的脚本与游戏名列表（fail-closed：进程表不可读时不判为空闲）。"""
    procs = _list_procs()
    if procs is None:
        return ["进程表不可读"], []
    live = {name.lower() for _pid, name, _cmd, _ct in procs if name}
    busy = [e[:-4] for e in SCRIPT_EXES if e.lower() in live]
    if okww_pids():
        busy.append("ok-ww")
    games = [e[:-4] for e in GAME_EXES if e.lower() in live]
    return busy, games


def _table(path: str, what: str):
    """{name: id} from an AUTO-MAS list endpoint; None (said why) when the answer is not a list.
    post() turns an HTTP error into {"HTTP": code, ...}: indexing ["data"] crashed on it (KeyError)."""
    r = post(path)
    data = r.get("data") if isinstance(r, dict) else None
    if not isinstance(data, dict):
        print(f"❌ 问不到 AUTO-MAS 的{what}表（{path} 回的是：{str(r)[:160]}）")
        return None
    return {(v.get("Info") or {}).get("Name", ""): k for k, v in data.items() if isinstance(v, dict)}


def ids():
    return _table("/api/scripts/get", "脚本")


def qids():
    return _table("/api/queue/get", "队列")


def _proc_start_times() -> list[str]:
    """用一次原生进程枚举返回所有在跑脚本/游戏的 ['名称(pid X, HH:MM:SS 起)', ...]（零 PowerShell）。"""
    procs = _list_procs()
    if not procs:
        return []
    want = {e.lower(): e[:-4] for e in SCRIPT_EXES + GAME_EXES}
    rows: list[str] = []
    for pid, name, cmd, ctime in procs:
        low = name.lower()
        if low in want:
            label = want[low]
        elif low in OKWW_PY_HOSTS and _is_okww_cmdline(cmd):
            label = "ok-ww"
        else:
            continue
        st = datetime.fromtimestamp(ctime, TZ_BJ).strftime("%H:%M:%S") if ctime > 0 else "?"
        rows.append(f"{label}(pid {pid}, {st} 起)")
    return rows


def _tail_ts_lines(path: str | Path, *, limit: int = 5, skip_re=None) -> tuple[str | None, list[str]]:
    """Read last 64KB of a log file (never whole multi-MB log) and return (mtime_str, last timestamped lines)."""
    p = Path(path)
    if not p.is_file():
        return None, []
    st = p.stat()
    mt = datetime.fromtimestamp(st.st_mtime, TZ_BJ).strftime("%m-%d %H:%M:%S")
    with p.open("rb") as fh:
        fh.seek(0, os.SEEK_END)
        sz = fh.tell()
        fh.seek(max(0, sz - _TAIL_BYTES))
        raw = fh.read().decode("utf-8", errors="replace")
    kept: list[str] = []
    for line in raw.splitlines():
        s = line.strip()
        if not s:
            continue
        if skip_re is not None and skip_re.search(s):
            continue
        if arklog.parse_ts(s) is None:
            continue
        kept.append(s[:140])
    return mt, kept[-limit:]


def _recent_history_db(history_root: Path, day: str, limit: int) -> list[str]:
    """Read latest AUTO-MAS v5.8.0-beta.2+ rows from data/history.db (read-only)."""
    db = history_root.parent / "data" / "history.db"
    if not db.is_file():
        return []
    con = None
    try:
        con = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True, timeout=2)
        rows = con.execute(
            "SELECT time, script_name, message FROM records ORDER BY timestamp DESC LIMIT 30"
        ).fetchall()
    except (sqlite3.Error, OSError):
        return []
    finally:
        if con is not None:
            con.close()
    picked: list[str] = []
    for time_s, script_name, message in rows:
        try:
            at = datetime.fromisoformat(str(time_s))
        except ValueError:
            continue
        if at.tzinfo is None:
            at = at.replace(tzinfo=TZ_AUTOMAS)
        at_bj = at.astimezone(TZ_BJ)
        if at_bj.strftime("%Y-%m-%d") != day:
            continue
        msg = str(message or "?").replace("\n", " ").strip() or "?"
        picked.append(f"{at_bj:%H:%M:%S} | {script_name or '?'} | {msg[:80]}")
        if len(picked) >= limit:
            break
    picked.reverse()
    return picked


def _parse_json_stem_bj(date_str: str, stem: str) -> datetime | None:
    """Parse legacy AUTO-MAS '<script>-HH-MM-SS' or 'HH-MM-SS' stem on UTC+4 into Beijing time."""
    parts = stem.rsplit("-", 3)[-3:]
    stem_time = "-".join(parts) if len(parts) == 3 else stem
    try:
        dt = datetime.strptime(f"{date_str} {stem_time}", "%Y-%m-%d %H-%M-%S")
    except ValueError:
        return None
    return dt.replace(tzinfo=TZ_AUTOMAS).astimezone(TZ_BJ)


def _recent_history_today(limit: int = 3, *, today_str: str | None = None) -> list[str]:
    """Latest AUTO-MAS history records for today (Beijing date), zero rglob/os.walk.

    Tries live SQLite data/history.db first (AUTO-MAS v5.8.0-beta.2+); falls back to
    legacy JSON files sorted by mtime (scanning yesterday's UTC+4 folder for Beijing
    00:00-03:59 runs) and skips corrupt JSON without consuming limit slots."""
    history_root = Path(HISTORY_DIR)
    day = today_str or datetime.now(TZ_BJ).strftime("%Y-%m-%d")
    db_rows = _recent_history_db(history_root, day, limit)
    if db_rows:
        return db_rows

    try:
        prev_day = (datetime.strptime(day, "%Y-%m-%d") - timedelta(days=1)).strftime("%Y-%m-%d")
    except ValueError:
        prev_day = ""

    candidates: list[tuple[float, float, Path]] = []
    for d_str in (prev_day, day):
        if not d_str:
            continue
        day_dir = history_root / d_str
        if not day_dir.is_dir():
            continue
        for sub in day_dir.iterdir():
            if not sub.is_dir():
                continue
            for jf in sub.iterdir():
                if not (jf.is_file() and jf.suffix.lower() == ".json"):
                    continue
                try:
                    mtime = jf.stat().st_mtime
                except OSError:
                    continue
                at_bj = _parse_json_stem_bj(d_str, jf.stem)
                if d_str == prev_day:
                    bj_day = (at_bj or datetime.fromtimestamp(mtime, TZ_BJ)).strftime("%Y-%m-%d")
                    if bj_day != day:
                        continue
                parsed_ts = at_bj.timestamp() if at_bj is not None else 0.0
                candidates.append((mtime, parsed_ts, jf))

    candidates.sort(key=lambda item: (item[0], item[1], item[2].name))
    out: list[str] = []
    for _, _, jf in reversed(candidates):
        try:
            with jf.open(encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        if "maa_result" in data:
            kind, res = "MAA", str(data.get("maa_result") or "?")
        elif "maaend_result" in data:
            kind, res = "MaaEnd", str(data.get("maaend_result") or "?")
        elif "general_result" in data:
            kind, res = "OK-WW", str(data.get("general_result") or "?")
        else:
            kind, res = "?", "?"
        res = res.replace("\n", " ").strip() or "?"
        out.append(f"{jf.stem} | {kind} | {res[:80]}")
        if len(out) >= limit:
            break
    out.reverse()
    return out


def _status_details(busy, games, *, now_epoch: float | None = None, today_str: str | None = None):
    """Best-effort atomic live context for `status`: start times, AUTO-MAS live tasks,
    today's latest history, heartbeat-filtered relay.log tail, and active/recent script logs.
    Every block is isolated so missing files or unreachable APIs never break `status`."""
    if busy or games:
        try:
            starts = _proc_start_times()
            if starts:
                print("进程启动:", "；".join(starts))
        except (OSError, ValueError, RuntimeError) as e:
            print(f"进程启动: 查询出错（{type(e).__name__}: {e}）")
    try:
        live = live_tasks(timeout=3, quiet=True)
        if live is None:
            print("AUTO-MAS 在跑: 连不上")
        elif live:
            print("AUTO-MAS 在跑:", "；".join(f"{lbl}({tid[:8]})" for tid, lbl in live))
        else:
            print("AUTO-MAS 在跑: 无")
    except (OSError, ValueError, urllib.error.URLError) as e:
        print(f"AUTO-MAS 在跑: 查询出错（{type(e).__name__}: {e}）")
    try:
        hist = _recent_history_today(limit=3, today_str=today_str)
        if hist:
            print("今日最近记录:")
            for row in hist:
                print(" ", row)
    except (OSError, ValueError, sqlite3.Error) as e:
        print(f"今日最近记录: 查询出错（{type(e).__name__}: {e}）")
    try:
        mt, lines = _tail_ts_lines(RELAY_LOG, limit=5, skip_re=_HEARTBEAT_RE)
        if mt is not None:
            print(f"relay.log（写入 {mt}，已过滤心跳）:")
            if lines:
                for ln in lines:
                    print(" ", ln)
            else:
                print("  (最近 64KB 无非心跳记录)")
    except (OSError, ValueError) as e:
        print(f"relay.log: 读不了 {RELAY_LOG}（{type(e).__name__}: {e}）")
    now_ts = now_epoch if now_epoch is not None else time.time()
    busy_set = set(busy or ())
    for script_name, label, log_path in SCRIPT_LOGS:
        try:
            p = Path(log_path)
            if not p.is_file():
                continue
            age = now_ts - p.stat().st_mtime
            if script_name not in busy_set and age > _RECENT_LOG_SECS:
                continue
            mt, lines = _tail_ts_lines(p, limit=5)
            if mt is not None and lines:
                tag = "活跃" if script_name in busy_set else f"{max(0, int(age))}秒前更新"
                print(f"{script_name}/{label}（写入 {mt}，{tag}）:")
                for ln in lines:
                    print(" ", ln)
        except (OSError, ValueError) as e:
            print(f"{script_name}/{label}: 读不了日志 {log_path}（{type(e).__name__}: {e}）")


def status(detail: bool = False):
    """What runs: the scripts, and the games too - a game left open is not idle (a dispatch on top
    of it is two games online). Returns busy + games."""
    busy, games = running()
    print("脚本在跑:", busy or "无", "｜游戏在跑:", games or "无")
    if detail:
        _status_details(busy, games)
    return busy + games


def live_tasks(timeout: int = 10, quiet: bool = False):
    """AUTO-MAS's running dispatch tasks: [(taskId, label)]. The taskId here is
    what /api/dispatch/stop wants - a dispatch id, not a script or queue id.

    None when AUTO-MAS cannot be asked (unreachable, timed out, not JSON). That
    is not [] = "nothing running": until 2026-10-10 it was, and stop went
    straight to taskkill on an unknown state."""
    try:
        d = json.loads(urllib.request.urlopen(API + "/api/dispatch/runtime-snapshot",
                                              timeout=timeout).read().decode())
    except (urllib.error.URLError, OSError, ValueError) as e:
        if not quiet:
            print(f"  ❌ 问不到 AUTO-MAS 在跑什么（{e}）")
        return None
    out = []
    for t in d.get("tasks") or []:
        scripts = (t.get("task") or {}).get("scripts") or {}
        data = scripts.get("data") or {}
        order = [r.get("uid") for r in (scripts.get("order") or []) if isinstance(r, dict)]
        uids = [u for u in order if u in data] + [u for u in data if u not in order]
        items = [(data[u] or {}).get("info") or {} for u in uids if isinstance(data[u], dict)]
        names = [i.get("name", "") for i in items if isinstance(i, dict) and i.get("name")]
        out.append((t.get("taskId", ""), "、".join(names) or t.get("mode", "?")))
    return out


def _api_stop():
    # The running task's own id is the one to send: AUTO-MAS answers 操作成功 to the script and queue
    # ids and stops nothing. Returns False when AUTO-MAS could not be asked, True otherwise.
    live = live_tasks()
    if live is None:
        return False
    if not live:
        print("  AUTO-MAS 没有在跑的任务")
    for tid, label in live:
        r = post("/api/dispatch/stop", {"taskId": tid})
        print(f"  API 停「{label}」({tid[:8]}): {r.get('message', r)}")
    return True


# Longest stop_all waits for processes to exit after a stop (hard caps, not sleeps: the wait ends
# the moment the last one is gone).
STOP_WAIT_API_S = 12
STOP_WAIT_S = 8


def _target_pids(*, scripts_only: bool) -> "list[int] | None":
    """PIDs of the scripts (and, unless scripts_only, the games) that stop_all stops; None when the
    process table cannot be read."""
    procs = _list_procs()
    if procs is None:
        return None
    exes = {e.lower() for e in (SCRIPT_EXES if scripts_only else SCRIPT_EXES + GAME_EXES)}
    return [pid for pid, name, cmd, _ct in procs
            if name.lower() in exes or (name.lower() in OKWW_PY_HOSTS and _is_okww_cmdline(cmd))]


def _ctypes_wait_gone(pids: "list[int]", timeout: float) -> bool:
    """标准库 Win32 ctypes 兜底：对进程句柄 WaitForMultipleObjects（进程一退内核即刻通知），带硬超时。"""
    if os.name != "nt":
        return False
    import ctypes  # noqa: PLC0415
    from ctypes import wintypes  # noqa: PLC0415
    k32 = ctypes.windll.kernel32
    _bind_win32_proc_apis(k32)
    k32.WaitForMultipleObjects.argtypes = [wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE), wintypes.BOOL,
                                           wintypes.DWORD]
    k32.WaitForMultipleObjects.restype = wintypes.DWORD
    handles = []
    try:
        for pid in pids:
            h = k32.OpenProcess(0x00100000, False, int(pid))  # SYNCHRONIZE: 只为等它退出
            if h:
                handles.append(h)
        deadline = time.monotonic() + timeout
        for i in range(0, len(handles), 64):  # 一次最多等 64 个句柄
            chunk = handles[i:i + 64]
            left_ms = max(0, int((deadline - time.monotonic()) * 1000))
            if k32.WaitForMultipleObjects(len(chunk), (wintypes.HANDLE * len(chunk))(*chunk), True,
                                          left_ms) == 0x102:  # WAIT_TIMEOUT
                return False
        return True
    finally:
        for h in handles:
            k32.CloseHandle(h)


def _wait_gone(pids, timeout: float) -> bool:
    """Wait until every one of `pids` has exited, at most `timeout` seconds; True when all are gone.

    Ends the moment the last one exits (psutil waits on each process handle; the ctypes fallback is
    WaitForMultipleObjects) - stop_all used to sleep a fixed 12 + 8 + 8 + 8 s whether or not anything
    was still running."""
    pids = [int(p) for p in (pids or ()) if int(p) > 0]
    if not pids:
        return True
    try:
        import psutil  # noqa: PLC0415
    except ImportError:
        return _ctypes_wait_gone(pids, timeout)
    procs = []
    for pid in pids:
        try:
            procs.append(psutil.Process(pid))
        except (psutil.NoSuchProcess, psutil.ZombieProcess):
            continue
    if not procs:
        return True
    _gone, alive = psutil.wait_procs(procs, timeout=timeout)
    return not alive


def stop_all():
    # ① 全部经 API 停——AUTO-MAS 才不会视作异常去重试
    api_ok = _api_stop()
    if api_ok:
        # 等脚本进程真退出（最多 STOP_WAIT_API_S 秒，一退就往下走），再问 AUTO-MAS 还在不在跑
        _wait_gone(_target_pids(scripts_only=True), STOP_WAIT_API_S)
        again = live_tasks()
        if again is None:
            api_ok = False
        elif again:
            print("  ⚠️ API 停了、脚本也等过了，AUTO-MAS 还说在跑，再停一次")
            api_ok = _api_stop()
            _wait_gone(_target_pids(scripts_only=True), STOP_WAIT_S)
    # ② 还有残留才动刀。A game left open counts as residue: the relay's
    # _scripts_running() sees Endfield.exe and holds every retry and the
    # shutdown, so 「停干净」 with the game still up (2026-09-12 02:17) was a lie.
    busy, games = running()
    if (busy or games) and not api_ok:
        # Without AUTO-MAS's answer a kill may hit a task it is still running, which it
        # reads as a crash and retries: the 2026-09-01 chain. Refuse and say so.
        print("  残留:", busy + games, "→ 问不到 AUTO-MAS，不 taskkill：直接杀会被它当成崩溃、"
              "整队重试（2026-09-01 那条连锁）。等 AUTO-MAS 接口能连上再 stop")
    elif busy or games:
        print("  残留:", busy + games, "→ 原生进程树终止")
        doomed = _target_pids(scripts_only=False)
        for exe in SCRIPT_EXES + GAME_EXES:
            _kill_by_name(exe)
        _kill_pids([int(pid) for pid in okww_pids() if str(pid).isdigit()])
        _wait_gone(doomed, STOP_WAIT_S)
    # ③ 复查有没有被重新拉起——拉起就再停一轮，并且出声
    busy, games = running()
    if busy and api_ok:
        print("  ⚠️ 被 AUTO-MAS 重新拉起:", busy, "→ 再停一轮")
        _api_stop()
        _wait_gone(_target_pids(scripts_only=True), STOP_WAIT_S)
        busy, games = running()
    left = busy + games
    print("停干净:" if not left else "❌ 还没停干净:", left or "是")
    return not left


# A test dispatch is marked as such, on purpose, by the person dispatching it -
# never inferred. Everything not inside a marked window is real work (a rerun
# after a game update, a run started from the phone) and belongs in the daily
# report as a normal row. The user, 2026-09-14: 「手动趟不进日报的话，如果有一天版本
# 更新了，必须要手动重跑一次，你不进日报怎么办？」
TEST_WINDOWS = r"C:\ProgramData\ark-relay\state\test-windows.json"


def _windows():
    # Only a missing file means "no window ever opened". An unreadable or corrupt one
    # must not read as "closed" (test-status would say 没开) or be overwritten by
    # test_on, which would erase the window history.
    try:
        with open(TEST_WINDOWS, encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as e:
        print(f"  ❌ 读不了测试窗口记录 {TEST_WINDOWS}（{e}）——不当成「没开」，也不覆盖它；先看一眼这个文件")
        raise SystemExit(5) from e


def _save_windows(w):
    os.makedirs(os.path.dirname(TEST_WINDOWS), exist_ok=True)
    tmp = TEST_WINDOWS + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(w, fh, ensure_ascii=False)
    os.replace(tmp, TEST_WINDOWS)


def _now_iso():
    return datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="seconds")


# The relay's state folder: debug mode lives in its state.db (modes.debug_until), read and written
# only through the relay's own modes module below.
STATE_DIR = os.path.dirname(TEST_WINDOWS)


def _modes():
    """The installed relay's modes module (relay_code picks the code the relay runs).

    A test run is maintenance: the house rule is 「临时跑不改排班；维护先开调试模式」.
    2026-10-13 11:05 a `run-one.sh OK-WW --test` ran after the morning shift had spent
    the one-shot 「下次跑完不关机」 mark, and at 11:13:55 the relay powered the machine
    off (「本轮已处理完毕，60 秒后关机」) - a powered-off machine cannot be started
    remotely. So the test dispatch turns debug mode on itself, before dispatching."""
    relay_code.use_relay_code()
    from ark_relay.features import modes  # noqa: PLC0415 - the machine's relay code
    return modes


def _debug_for_test():
    """Debug mode on before a test dispatch: (ok, debug_until this window wrote or '', line)."""
    try:
        m = _modes()
        sd = Path(STATE_DIR)
        if m.debug_active(sd):
            return True, "", f"  调试模式本来就开着（到 {m.debug_until(sd)}），这趟测试不动它，test-off 也不关它"
        ok, msg = m.set_debug(sd, 1)
        until = m.debug_until(sd)
        if not ok or not m.debug_active(sd):
            return False, "", f"写了但读回来不是开着（{msg}；debug_until={until!r}）"
        return True, until, f"  {msg}（测试窗口开的，test-off 时关）"
    except Exception as e:  # noqa: BLE001 - any failure refuses the dispatch below
        return False, "", f"{type(e).__name__}: {e}"


def test_on(what, debug_set="") -> bool:
    """Open a test window (True), or count this run into the one already open (False)."""
    w = _windows()
    if w and w[-1].get("until") is None:
        if debug_set:
            w[-1]["debug_set"] = debug_set
            _save_windows(w)
        print(f"  测试窗口已经开着（{w[-1]['since']} 起），这趟算在里面")
        return False
    entry = {"since": _now_iso(), "until": None, "what": what}
    if debug_set:
        # This window turned debug mode on (the debug_until it wrote): test-off turns
        # it off again, and only while that is still the value.
        entry["debug_set"] = debug_set
    w.append(entry)
    _save_windows(w)
    print(f"  测试窗口已开（{w[-1]['since']}）——这之后落盘的记录日报只记一句，不成行。跑完记得 run-one.sh test-off")
    return True


def test_off() -> int:
    w = _windows()
    if not w or w[-1].get("until") is not None:
        print("  没有开着的测试窗口")
        return 0
    w[-1]["until"] = _now_iso()
    _save_windows(w)
    print(f"  测试窗口已关（{w[-1]['since']} → {w[-1]['until']}）")
    mine = w[-1].get("debug_set")
    if not mine:
        print("  调试模式不是这个测试窗口开的，不动它")
        return 0
    try:
        m = _modes()
        sd = Path(STATE_DIR)
        now = m.debug_until(sd)
        if now != mine:
            # Someone changed it during the window (turned it off, or extended it from
            # the phone): theirs now, left alone.
            print(f"  调试模式测试期间被改过（现在是 {now or '关着'}，测试开的是 {mine}），不动它")
            return 0
        ok, msg = m.set_debug(sd, off=True)
    except Exception as e:  # noqa: BLE001
        ok, msg = False, f"{type(e).__name__}: {e}"
    if not ok:
        print(f"  ❌ 调试模式没关掉（{msg}）——机器跑完不会关机，手机页或 order.sh 关调试模式")
        return 7
    print(f"  测试窗口开的调试模式已关：{msg}")
    return 0


def test_status() -> int:
    w = _windows()
    if w and w[-1].get("until") is None:
        mine = w[-1].get("debug_set")
        debug = (f"调试模式是这个窗口开的（到 {mine}），test-off 时关" if mine
                 else "调试模式不是这个窗口开的")
        print(f"  ⚠️ 测试窗口开着：{w[-1]['since']} 起（{w[-1].get('what', '')}）——这期间的记录不进日报正文；{debug}")
        return 1
    print("  测试窗口：没开")
    return 0


def start(name, test=False) -> int:
    """派发一个脚本。返回退出码：0 成功，非 0 被拒。

    **拒绝必须是非零退出。** 2026-09-08 之前这里只 print 一行 ❌ 然后 return，
    退出码还是 0——调用方（run-one.sh、以及以后任何自动化）分辨不出「拒绝了」
    和「派发成功了」，闸门等于只对人生效。
    """
    busy = status()
    if busy:
        _status_details(busy, [])
        print(f"❌ 拒绝派发：{busy} 还在跑。先 stop 或等它完——"
              "带病派发就是上午三个游戏同时在线的起点。")
        return 2
    table = ids()
    if table is None:
        return 4
    if name not in table:
        print(f"❌ 没有叫「{name}」的脚本。有：{'、'.join(table)}")
        return 3
    opened = False
    if test:
        # Read the window file first: a corrupt one exits here (SystemExit 5). Read
        # after debug mode was switched on, it left debug on with no window holding
        # debug_set, so test-off never turned it off again.
        _windows()
        ok, debug_set, line = _debug_for_test()
        if not ok:
            print(f"❌ 拒绝测试派发：调试模式开不了（{line}）。不开它，跑完中继会照常关机，"
                  "关了的机器远程开不回来")
            return 6
        print(line)
        opened = test_on(name, debug_set)
    r = post("/api/dispatch/start", start_body(script_id=table[name]))
    print(f"派发「{name}」:", _said(r))
    if str(r.get("status", "")).lower() == "success":
        return 0
    if opened:
        # Nothing was dispatched: the window this call opened (and the debug mode it turned on)
        # must not stay behind, holding the shutdown and keeping later real runs out of the report.
        print("  派发没成，撤掉这次开的测试窗口和调试模式：")
        test_off()
    return 4


def start_queue(name) -> int:
    print("⚠️ 你在派**整条队列**。队列成员失败时 AUTO-MAS 会整队从头重试，"
          "中途 taskkill 任何成员都会引发连锁——2026-09-01 上午就是这么乱的。")
    busy = status()
    if busy:
        _status_details(busy, [])
        print(f"❌ 拒绝：{busy} 在跑。")
        return 2
    table = qids()
    if table is None:
        return 4
    if name not in table:
        print(f"❌ 没有叫「{name}」的队列。有：{'、'.join(table)}")
        return 3
    r = post("/api/dispatch/start", start_body(queue_id=table[name]))
    print(f"派发队列「{name}」:", _said(r))
    return 0 if str(r.get("status", "")).lower() == "success" else 4


if __name__ == "__main__":
    a = sys.argv[1:] or ["status"]
    if a[0] == "status":
        status(detail=True)
    elif a[0] == "idle":
        # Exit 0 only when no script and no game runs: run-one.sh wait-idle loops on the
        # exit code, not on the wording of the status line (2026-10-24 a hand-written wait
        # grepped 「脚本在跑: []」 while the line says 「脚本在跑: 无」 and waited past the end).
        sys.exit(0 if not any(running()) else 3)
    elif a[0] == "start" and len(a) > 1:
        sys.exit(start(a[1], test="--test" in a[2:]))
    elif a[0] == "test-off":
        sys.exit(test_off())
    elif a[0] == "test-status":
        sys.exit(test_status())
    elif a[0] == "start-queue" and len(a) > 1:
        sys.exit(start_queue(a[1]) or 0)
    elif a[0] == "stop":
        # Failing to stop cleanly has to exit non-zero, for the same reason start
        # does: on 2026-09-08 start got its exit code and stop was overlooked, so
        # 「停干净了」 and 「AUTO-MAS 又把它拉起来了」 reached the caller as the
        # same 0 - and that is the one answer run-one.sh acts on.
        sys.exit(0 if stop_all() else 1)
    else:
        print(__doc__)
        sys.exit(64)
