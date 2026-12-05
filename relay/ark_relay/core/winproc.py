"""Win32 原生 fail-closed 进程管理模块（基于 psutil，彻底取代 tasklist / taskkill / WMI COM）。

设计目标（按文件把进程查询、终止与 I/O 监测收口到唯一真源）：
1. 零子进程开销与零编码陷阱：不拉起 tasklist / taskkill / pwsh，彻底消除 25 字符截断、
   GBK 控制台回显解析、进程竞态退出码误报以及 WMI COM 崩溃风险；
2. 明确三态 fail-closed（ProcState.ALIVE / GONE / UNKNOWN）：凡枚举或系统调用异常一律返回
   UNKNOWN，让调用方保守停手——绝不误杀、绝不双开、绝不误删活着的 relay.lock；
3. 防 PID 复用误杀：按 PID 终止前先复核当前进程名是否与期望一致，支持按需连带回收子进程树。
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from enum import Enum
import logging
from pathlib import Path
import time

try:
    import psutil
except ImportError:
    psutil = None  # type: ignore[assignment]

log = logging.getLogger("ark.winproc")


class ProcState(str, Enum):
    """进程查询三态结果。

    - ALIVE：已明确确认目标进程存在（或进程列表读取成功且命中）；
    - GONE：已明确确认目标进程不存在（或进程列表读取成功且未命中）；
    - UNKNOWN：系统调用或权限异常导致无法确认，调用方必须按保守策略（fail-closed）处理。
    """

    ALIVE = "alive"
    GONE = "gone"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class ProcInfo:
    """单个系统进程的只读快照信息（字段均已完成空值归一化，无 25 列截断）。"""

    pid: int
    name: str
    exe: str
    cmdline: tuple[str, ...]
    create_time: float
    exe_denied: bool = False
    cmdline_denied: bool = False


def _norm_path(raw: Path | str | None) -> str:
    """把路径或命令行片段统一成小写反斜杠形式，保证 Windows 与 macOS 测试口径一致。"""
    return str(raw or "").replace("/", "\\").lower()


def snapshot() -> tuple[ProcState, list[ProcInfo]]:
    """抓取当前机器全部进程的快照。

    - 枚举成功且读到进程 -> (ProcState.ALIVE, rows)
    - 枚举成功但列表为空 -> (ProcState.GONE, [])
    - 缺依赖或枚举抛异常 -> (ProcState.UNKNOWN, [])（fail-closed，绝不伪装成空列表）
    """
    if psutil is None:
        return ProcState.UNKNOWN, []
    rows: list[ProcInfo] = []
    try:
        for proc in psutil.process_iter(attrs=("pid", "name", "exe", "cmdline", "create_time")):
            try:
                info = proc.info
                pid = int(info.get("pid") or 0)
                name = str(info.get("name") or "")
                raw_exe = info.get("exe")
                exe_denied = ("exe" in info and raw_exe is None)
                exe = str(raw_exe or "")
                raw_cmd = info.get("cmdline")
                cmdline_denied = ("cmdline" in info and raw_cmd is None)
                cmdline = tuple(str(x) for x in raw_cmd) if raw_cmd else ()
                ctime = float(info.get("create_time") or 0.0)
            except (psutil.NoSuchProcess, psutil.ZombieProcess):
                # 枚举瞬间刚退出的进程直接略过，不算进程表读取失败
                continue
            except psutil.AccessDenied:
                try:
                    pid = int(getattr(proc, "pid", 0) or 0)
                    name = str(proc.name() or "")
                except Exception:  # noqa: BLE001
                    continue
                rows.append(ProcInfo(pid=pid, name=name, exe="", cmdline=(), create_time=0.0,
                                     exe_denied=True, cmdline_denied=True))
                continue
            except (TypeError, ValueError):
                continue
            rows.append(ProcInfo(pid=pid, name=name, exe=exe, cmdline=cmdline, create_time=ctime,
                                 exe_denied=exe_denied, cmdline_denied=cmdline_denied))
    except Exception as exc:  # noqa: BLE001 - 任何系统层枚举失败统一按 UNKNOWN 保守返回
        log.debug("抓取系统程序列表失败（%s: %s）", type(exc).__name__, exc)
        return ProcState.UNKNOWN, []
    return (ProcState.ALIVE if rows else ProcState.GONE), rows


def pid_state(pid: int) -> ProcState:
    """检查单个 PID 的三态存活情况。

    - pid <= 0 / NoSuchProcess / ZombieProcess -> GONE（确认已退出）
    - 存在且非僵尸 / AccessDenied               -> ALIVE（权限不足说明进程真实存在！）
    - 缺依赖或其他未知系统异常                  -> UNKNOWN（fail-closed，不误删锁文件）
    """
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return ProcState.GONE
    if psutil is None:
        return ProcState.UNKNOWN
    try:
        proc = psutil.Process(pid)
        if proc.status() == psutil.STATUS_ZOMBIE:
            return ProcState.GONE
        return ProcState.ALIVE if proc.is_running() else ProcState.GONE
    except (psutil.NoSuchProcess, psutil.ZombieProcess):
        return ProcState.GONE
    except psutil.AccessDenied:
        # 拒绝访问说明该 PID 对应的系统/高权限进程真实活着，绝不能当成已死
        return ProcState.ALIVE
    except Exception as exc:  # noqa: BLE001 - 未知异常一律保守返 UNKNOWN
        log.debug("检查编号 %s 状态失败（%s: %s）", pid, type(exc).__name__, exc)
        return ProcState.UNKNOWN


def any_running(names: Iterable[str]) -> tuple[ProcState, set[str]]:
    """大小写不敏感、完整进程名精确匹配（无 25 字符截断），返回 (状态, 命中的调用方原名集合)。"""
    want_map: dict[str, list[str]] = {}
    for raw in names:
        if not raw:
            continue
        want_map.setdefault(str(raw).lower(), []).append(str(raw))
    state, rows = snapshot()
    if state is ProcState.UNKNOWN:
        return ProcState.UNKNOWN, set()
    live_lower = {p.name.lower() for p in rows if p.name}
    matched = {orig for low, origs in want_map.items() if low in live_lower for orig in origs}
    return (ProcState.ALIVE, matched) if matched else (ProcState.GONE, set())


def find_by_name(
    names: Iterable[str],
    *,
    cmdline_sub: str | None = None,
    exe_under: Path | str | None = None,
) -> tuple[ProcState, list[ProcInfo]]:
    """按进程名（大小写不敏感、完整名）过滤进程，并可叠加命令行子串或安装目录前缀条件。

    - names 为空时允许仅靠 cmdline_sub 或 exe_under 过滤全部进程；
    - exe_under 会自动补齐目录尾分隔符，防止 D:\\ark\\agent 误匹配 D:\\ark\\agent2\\；
    - 进程表不可读时严格返回 (ProcState.UNKNOWN, [])。
    """
    state, rows = snapshot()
    if state is ProcState.UNKNOWN:
        return ProcState.UNKNOWN, []
    want = {str(n).lower() for n in names if n}
    sub = _norm_path(cmdline_sub) if cmdline_sub is not None else None
    under = (_norm_path(exe_under).rstrip("\\") + "\\") if exe_under is not None else None

    matched: list[ProcInfo] = []
    uncertain = False
    for info in rows:
        if want and info.name.lower() not in want:
            continue
        if sub is not None:
            if info.cmdline_denied:
                uncertain = True
                continue
            if sub not in _norm_path(" ".join(info.cmdline)):
                continue
        if under is not None:
            if info.exe_denied:
                uncertain = True
                continue
            if not _norm_path(info.exe).startswith(under):
                continue
        matched.append(info)
    if matched:
        return ProcState.ALIVE, matched
    if uncertain:
        return ProcState.UNKNOWN, []
    return ProcState.GONE, []


def _terminate_targets(
    targets: list[psutil.Process],
    *,
    timeout: float,
    pre_denied: list[str] | None = None,
) -> tuple[bool, str]:
    """对一组 psutil.Process 执行「温和终止 -> 等待 -> 强杀 -> 复核退出」的统一收口。"""
    # 按 PID 去重并保留传入顺序（先子进程、后父进程）
    uniq: list[psutil.Process] = []
    seen: set[int] = set()
    for proc in targets:
        if proc.pid not in seen:
            seen.add(proc.pid)
            uniq.append(proc)

    denied: list[str] = list(pre_denied or [])
    errors: list[str] = []
    active: list[psutil.Process] = []

    for proc in uniq:
        try:
            proc.terminate()
            active.append(proc)
        except (psutil.NoSuchProcess, psutil.ZombieProcess):
            # 发出终止前进程已自行退出，属正常竞态，不算失败
            continue
        except psutil.AccessDenied:
            log.debug("温和结束 PID %s 拒绝访问", proc.pid)
            denied.append(f"编号 {proc.pid}")
        except (psutil.Error, OSError) as exc:
            log.debug("温和结束 PID %s 失败：%s: %s", proc.pid, type(exc).__name__, exc)
            errors.append(f"结束编号 {proc.pid} 失败")

    budget = max(0.0, float(timeout))
    deadline = time.monotonic() + budget
    alive: list[psutil.Process] = []
    if active:
        first_wait = min(budget, 2.0) if budget > 0 else 0.0
        try:
            _gone, alive = psutil.wait_procs(active, timeout=first_wait)
        except (psutil.Error, OSError) as exc:
            log.debug("等待程序退出失败：%s: %s", type(exc).__name__, exc)
            errors.append("等待程序退出失败")
            alive = list(active)

    if alive:
        still_killable: list[psutil.Process] = []
        for proc in alive:
            try:
                proc.kill()
                still_killable.append(proc)
            except (psutil.NoSuchProcess, psutil.ZombieProcess):
                continue
            except psutil.AccessDenied:
                log.debug("强制结束 PID %s 拒绝访问", proc.pid)
                denied.append(f"编号 {proc.pid}")
            except (psutil.Error, OSError) as exc:
                log.debug("强制结束 PID %s 失败：%s: %s", proc.pid, type(exc).__name__, exc)
                errors.append(f"强制结束编号 {proc.pid} 失败")
        alive = []
        if still_killable:
            left = max(0.0, deadline - time.monotonic())
            try:
                _gone2, alive = psutil.wait_procs(still_killable, timeout=left)
            except (psutil.Error, OSError) as exc:
                log.debug("强制结束后等待退出失败：%s: %s", type(exc).__name__, exc)
                errors.append("强制结束后等待退出失败")
                alive = still_killable

    if denied:
        return False, "拒绝访问（" + "、".join(denied) + "）"
    if errors:
        return False, "；".join(errors)
    if alive:
        rem = "、".join(str(p.pid) for p in alive)
        return False, f"等待 {budget:.1f} 秒后仍未退出（残留编号：{rem}）"
    return True, ""


def terminate_pid(
    pid: int,
    *,
    expected_name: str | None = None,
    tree: bool = False,
    timeout: float = 10.0,
) -> tuple[bool, str]:
    """按 PID 终止单个进程（可选校验进程名防 PID 复用误杀、可选先收子进程树并等待真正退出）。"""
    if isinstance(pid, bool) or not isinstance(pid, int):
        return False, "无效编号"
    if pid <= 0:
        return False, f"无效编号：{pid}"
    if psutil is None:
        return False, "缺少系统程序管理组件"
    try:
        proc = psutil.Process(pid)
    except (psutil.NoSuchProcess, psutil.ZombieProcess):
        # 目标本来就已经不在，按已结束处理
        return True, ""
    except psutil.AccessDenied:
        log.debug("打开 PID %s 拒绝访问", pid)
        return False, f"拒绝访问（编号 {pid}）"
    except Exception as exc:  # noqa: BLE001
        log.debug("打开 PID %s 失败：%s: %s", pid, type(exc).__name__, exc)
        return False, f"打开编号 {pid} 失败"

    if expected_name is not None:
        try:
            actual_name = str(proc.name() or "")
        except (psutil.NoSuchProcess, psutil.ZombieProcess):
            return True, ""
        except psutil.AccessDenied:
            log.debug("拒绝访问，无法核验 PID %s 的程序名", pid)
            return False, f"拒绝访问，无法核验编号 {pid} 的程序名"
        except Exception as exc:  # noqa: BLE001
            log.debug("无法核验 PID %s 的程序名：%s: %s", pid, type(exc).__name__, exc)
            return False, f"无法核验编号 {pid} 的程序名"
        if actual_name.lower() != expected_name.lower():
            log.debug("PID %s 程序名不匹配（实际 %s，期望 %s），防复用拒绝误杀",
                      pid, actual_name, expected_name)
            return False, f"编号 {pid} 程序名不匹配，防复用拒绝误杀"

    targets: list[psutil.Process] = []
    pre_denied: list[str] = []
    if tree:
        try:
            targets.extend(proc.children(recursive=True))
        except (psutil.NoSuchProcess, psutil.ZombieProcess):
            pass
        except (psutil.AccessDenied, psutil.Error, OSError) as exc:
            log.debug("读取编号 %s 下级程序失败（%s: %s）", pid, type(exc).__name__, exc)
            log.warning("读取编号 %s 的下级程序失败，不能确认子程序树已清净", pid, exc_info=True)
            pre_denied.append(f"编号 {pid} 的下级程序")
    targets.append(proc)
    return _terminate_targets(targets, timeout=timeout, pre_denied=pre_denied)


def terminate_by_name(
    names: Iterable[str],
    *,
    tree: bool = False,
    timeout: float = 10.0,
) -> tuple[bool, str]:
    """按进程名集合批量终止所有匹配进程（进程本来就不在返回 True，进程表不可读返回 False）。"""
    name_list = [str(n) for n in names if n]
    if not name_list:
        return True, ""
    if psutil is None:
        return False, "缺少系统程序管理组件"
    state, matched = find_by_name(name_list)
    if state is ProcState.UNKNOWN:
        return False, "读不到程序列表，无法定位要结束的程序"
    if not matched:
        return True, ""

    want = {n.lower() for n in name_list}
    targets: list[psutil.Process] = []
    pre_denied: list[str] = []
    for info in matched:
        try:
            proc = psutil.Process(info.pid)
            # 再次核验进程名，避免 snapshot 与 terminate 之间极短窗口发生 PID 复用
            if str(proc.name() or "").lower() not in want:
                continue
            if tree:
                try:
                    targets.extend(proc.children(recursive=True))
                except (psutil.NoSuchProcess, psutil.ZombieProcess):
                    pass
                except (psutil.AccessDenied, psutil.Error, OSError) as exc:
                    log.debug("按名结束 %s（编号 %s）时读取下级程序失败（%s: %s）",
                              info.name, info.pid, type(exc).__name__, exc)
                    log.warning("按名结束程序（编号 %s）时读取下级程序失败", info.pid, exc_info=True)
                    pre_denied.append(f"编号 {info.pid} 的下级程序")
            targets.append(proc)
        except (psutil.NoSuchProcess, psutil.ZombieProcess):
            # 刚退出，直接视为已结束
            continue
        except psutil.AccessDenied:
            log.debug("按名结束时拒绝访问 PID %s (%s)", info.pid, info.name)
            pre_denied.append(f"编号 {info.pid}")
        except (psutil.Error, OSError) as exc:
            log.debug("按名结束时打开 PID %s (%s) 失败：%s: %s",
                      info.pid, info.name, type(exc).__name__, exc)
            pre_denied.append(f"编号 {info.pid}")

    if not targets and not pre_denied:
        return True, ""
    return _terminate_targets(targets, timeout=timeout, pre_denied=pre_denied)


def proc_io_bytes(names: Iterable[str]) -> tuple[ProcState, int]:
    """汇总指定进程集合的累计磁盘读写字节数（read_bytes + write_bytes），供热更新活跃度判断复用。

    - 进程表不可读 -> (ProcState.UNKNOWN, 0)
    - 无匹配进程   -> (ProcState.GONE, 0)
    - 至少一个进程读到 I/O 计数 -> (ProcState.ALIVE, total_bytes)
    - 有匹配进程但全部因权限/平台限制读不到 I/O -> (ProcState.UNKNOWN, 0)
    """
    if psutil is None:
        return ProcState.UNKNOWN, 0
    state, matched = find_by_name(names)
    if state is ProcState.UNKNOWN:
        return ProcState.UNKNOWN, 0
    if not matched:
        return ProcState.GONE, 0

    total = 0
    read_ok = 0
    unreadable = 0
    for info in matched:
        try:
            counters = psutil.Process(info.pid).io_counters()
            total += int(getattr(counters, "read_bytes", 0)) + int(getattr(counters, "write_bytes", 0))
            read_ok += 1
        except (psutil.NoSuchProcess, psutil.ZombieProcess):
            continue
        except (psutil.AccessDenied, AttributeError, NotImplementedError, psutil.Error, OSError):
            unreadable += 1

    if read_ok > 0:
        return ProcState.ALIVE, total
    if unreadable > 0:
        return ProcState.UNKNOWN, 0
    return ProcState.GONE, 0
