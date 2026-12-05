"""Win32 原生 fail-closed 进程模块（winproc.py）、无 WMI 进程监听与 64 位 ctypes 兜底单元测试。

覆盖：
1. 三态（ALIVE / GONE / UNKNOWN）与全链路 fail-closed 异常注入；
2. 超过 25 字符的长进程名、大小写混排、防子串误匹配、cmdline_sub 与 exe_under 目录边界过滤；
3. terminate_pid（含 PID 复用防误杀、AccessDenied、进程树递归终止 + 真子进程树实测）与 terminate_by_name；
4. proc_io_bytes 读写字节汇总与不可读 fail-closed；
5. procwatch._SnapshotSource 与 _start_process_watch 无 WMI 唤醒与干净取消；
6. T18 回归：_start_process_watch 经历瞬态 UNKNOWN 恢复后线程存活且继续捕获新进程；
7. T19 回归：dispatch_guard / pkg_deploy / switch / winrun 64 位 Win32 ctypes 原型声明与 fail-closed；
8. B07/B08 回归：scripts/mac/watch-run.sh 经 stdin 探测（cmd.exe /c 严格 2 双引号 + 空进程表 fail-closed）。
"""
from __future__ import annotations

import ast
import contextlib
import ctypes
from ctypes import wintypes
import importlib.util
import io
import logging
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
import time
import types
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _parts import check, require, run_parts

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "relay"))

from ark_relay.core import winproc  # noqa: E402
from ark_relay.features import procwatch  # noqa: E402


def _fake_proc_entry(pid: int, name: str, exe: str = "", cmdline: tuple[str, ...] = (), ctime: float = 100.0):
    """构造可供 psutil.process_iter 模拟返回的轻量进程项。"""
    return types.SimpleNamespace(info={
        "pid": pid,
        "name": name,
        "exe": exe,
        "cmdline": list(cmdline),
        "create_time": ctime,
    })


def _part_winproc_states_and_fail_closed():
    """验证 ProcState 三态与异常注入时的 fail-closed 行为。"""
    require("psutil 已在测试环境真实安装且可用", winproc.psutil is not None)
    psutil = winproc.psutil

    # 1. 真机当前进程 PID 必须为 ALIVE，非法 PID 必须为 GONE
    check("当前进程 PID -> ALIVE", winproc.pid_state(os.getpid()), winproc.ProcState.ALIVE)
    check("PID 0 -> GONE", winproc.pid_state(0), winproc.ProcState.GONE)
    check("负 PID -> GONE", winproc.pid_state(-9), winproc.ProcState.GONE)
    check("bool PID -> GONE", winproc.pid_state(True), winproc.ProcState.GONE)

    # 2. pid_state: NoSuchProcess / Zombie -> GONE；AccessDenied -> ALIVE；未知异常 -> UNKNOWN
    with mock.patch.object(psutil, "Process", side_effect=psutil.NoSuchProcess(99999)):
        check("NoSuchProcess -> GONE", winproc.pid_state(99999), winproc.ProcState.GONE)
    with mock.patch.object(psutil, "Process", side_effect=psutil.ZombieProcess(99998)):
        check("ZombieProcess -> GONE", winproc.pid_state(99998), winproc.ProcState.GONE)
    zombie_p = mock.Mock()
    zombie_p.status.return_value = psutil.STATUS_ZOMBIE
    with mock.patch.object(psutil, "Process", return_value=zombie_p):
        check("STATUS_ZOMBIE -> GONE", winproc.pid_state(99997), winproc.ProcState.GONE)
    with mock.patch.object(psutil, "Process", side_effect=psutil.AccessDenied(4)):
        check("AccessDenied -> ALIVE（高权限进程真实活着）", winproc.pid_state(4), winproc.ProcState.ALIVE)
    with mock.patch.object(psutil, "Process", side_effect=RuntimeError("boom")):
        check("未知系统异常 -> UNKNOWN（fail-closed）", winproc.pid_state(1234), winproc.ProcState.UNKNOWN)

    # 3. snapshot() 异常注入：全链路严格 fail-closed 返回 UNKNOWN / False
    with mock.patch.object(psutil, "process_iter", side_effect=OSError("CreateToolhelp32Snapshot failed")):
        check("snapshot 异常 -> (UNKNOWN, [])", winproc.snapshot(), (winproc.ProcState.UNKNOWN, []))
        check("any_running 继承 UNKNOWN", winproc.any_running(["MAA.exe"]), (winproc.ProcState.UNKNOWN, set()))
        check("find_by_name 继承 UNKNOWN", winproc.find_by_name(["python.exe"]), (winproc.ProcState.UNKNOWN, []))
        ok_t, msg_t = winproc.terminate_by_name(["MAA.exe"])
        check("terminate_by_name 遇 UNKNOWN 拒绝报成功", (ok_t, bool(msg_t)), (False, True))
        check("proc_io_bytes 继承 UNKNOWN", winproc.proc_io_bytes(["dnplayer.exe"]), (winproc.ProcState.UNKNOWN, 0))

    # 4. 枚举过程中单个刚退出的进程抛 NoSuchProcess：跳过该条，其余快照照常返回 ALIVE
    class _VanishedEntry:
        @property
        def info(self):
            raise psutil.NoSuchProcess(888)

    with mock.patch.object(
        psutil, "process_iter",
        return_value=[_VanishedEntry(), _fake_proc_entry(101, "MAA.exe", r"D:\ark\maa\MAA.exe")],
    ):
        st, rows = winproc.snapshot()
        check("单进程退出竞态不破坏整体快照", (st, len(rows), rows[0].name), (winproc.ProcState.ALIVE, 1, "MAA.exe"))

    # 5. psutil 不可用（裸环境降级）：全部返回 UNKNOWN / False，绝不崩 ImportError
    with mock.patch.object(winproc, "psutil", None):
        check("无 psutil: snapshot -> UNKNOWN", winproc.snapshot(), (winproc.ProcState.UNKNOWN, []))
        check("无 psutil: pid_state -> UNKNOWN", winproc.pid_state(os.getpid()), winproc.ProcState.UNKNOWN)
        check("无 psutil: terminate_pid -> False", winproc.terminate_pid(os.getpid())[0], False)
        check("无 psutil: terminate_by_name -> False", winproc.terminate_by_name(["MAA.exe"])[0], False)
        check("无 psutil: proc_io_bytes -> UNKNOWN", winproc.proc_io_bytes(["MAA.exe"]), (winproc.ProcState.UNKNOWN, 0))


def _part_winproc_matching_long_names_and_filters():
    """验证 >25 字符进程名完整匹配、大小写不敏感、防子串误匹配与路径/命令行边界过滤。"""
    long_game = "VeryLongGameProcessNameOver25Chars.exe"
    long_launcher = "HypergryphLauncherHelperRuntime32Chars.exe"
    sample = [
        winproc.ProcInfo(10, "Client-Win64-Shipping.exe", r"D:\Wuthering Waves\Client-Win64-Shipping.exe",
                         (r"D:\Wuthering Waves\Client-Win64-Shipping.exe",), 10.0),
        winproc.ProcInfo(20, long_game, r"D:\Games\Long\VeryLongGameProcessNameOver25Chars.exe",
                         (long_game, "--mode=auto"), 20.0),
        winproc.ProcInfo(30, "EpicGames.exe", r"D:\Epic\EpicGames.exe", ("EpicGames.exe",), 30.0),
        winproc.ProcInfo(40, "pythonw.exe", r"D:\ark\okww\pythonw.exe",
                         (r"D:\ark\okww\pythonw.exe", r"D:/ark/okww/ok-ww/main.py"), 40.0),
        winproc.ProcInfo(50, "go-service.exe", r"D:\ark\maaend\agent\go-service.exe",
                         ("go-service.exe",), 50.0),
        winproc.ProcInfo(60, "go-service.exe", r"D:\ark\maaend\agent2\go-service.exe",
                         ("go-service.exe",), 60.0),
    ]

    with mock.patch.object(winproc, "snapshot", return_value=(winproc.ProcState.ALIVE, sample)):
        # 超过 25 字符的进程名必须完整匹配，不截断、不误配前缀相近名
        st_l, hit_l = winproc.any_running([long_game.upper(), long_launcher])
        check(">25 字符长进程名大小写不敏感精确命中", (st_l, hit_l), (winproc.ProcState.ALIVE, {long_game.upper()}))

        # 完整名匹配：Games.exe 绝不能误匹配 EpicGames.exe
        st_g, hit_g = winproc.any_running(["Games.exe"])
        check("Games.exe 不误匹配 EpicGames.exe", (st_g, hit_g), (winproc.ProcState.GONE, set()))

        # 25 字符鸣潮本体精确命中且保留调用方原大小写
        st_w, hit_w = winproc.any_running(["client-win64-shipping.exe", ""])
        check("鸣潮 25 字符进程名精确命中", (st_w, hit_w), (winproc.ProcState.ALIVE, {"client-win64-shipping.exe"}))

        # find_by_name: cmdline_sub 自动统一正反斜杠与大小写
        st_c, rows_c = winproc.find_by_name(["PYTHONW.EXE"], cmdline_sub=r"d:\ark\okww\ok-ww")
        check("cmdline_sub 跨斜杠与大小写命中 OK-WW", (st_c, [p.pid for p in rows_c]), (winproc.ProcState.ALIVE, [40]))

        # find_by_name: exe_under 自动补齐目录边界，不把 agent2 算成 agent
        st_e, rows_e = winproc.find_by_name(["go-service.exe"], exe_under=r"D:/ark/maaend/agent")
        check("exe_under 严格守住目录边界（排除 agent2）", (st_e, [p.pid for p in rows_e]), (winproc.ProcState.ALIVE, [50]))

        # names 为空时允许纯按 cmdline_sub 检索
        st_any, rows_any = winproc.find_by_name((), cmdline_sub="--mode=auto")
        check("空 names 按 cmdline_sub 检索", (st_any, [p.pid for p in rows_any]), (winproc.ProcState.ALIVE, [20]))


def _part_winproc_terminate_and_tree():
    """验证 PID 复用防误杀、AccessDenied、子进程树终止（含真实子进程树实测）与 terminate_by_name。"""
    psutil = winproc.psutil
    require("psutil 可用", psutil is not None)

    # 1. PID 复用防误杀：expected_name 与实际进程名不一致时必须拒绝终止，且返回纯中文（过 texts.plain 门禁）
    from ark_relay.core import texts  # noqa: PLC0415
    fake_proc = mock.Mock(pid=4242)
    fake_proc.name.return_value = "notepad.exe"
    with mock.patch.object(psutil, "Process", return_value=fake_proc):
        ok, msg = winproc.terminate_pid(4242, expected_name="MaaEnd.exe", tree=False, timeout=2.0)
        check("PID 复用进程名不匹配 -> 拒绝误杀且纯中文", (ok, "不匹配" in msg, texts.plain(msg)), (False, True, []))
        check("拒绝误杀时未调用 terminate/kill", (fake_proc.terminate.called, fake_proc.kill.called), (False, False))

    # 2. 目标已退出（NoSuchProcess）-> 视为已结束返回 True
    with mock.patch.object(psutil, "Process", side_effect=psutil.NoSuchProcess(4243)):
        check("NoSuchProcess -> (True, '')", winproc.terminate_pid(4243, expected_name="MAA.exe"), (True, ""))

    # 3. AccessDenied -> 返回 False 且纯中文说明拒绝访问
    with mock.patch.object(psutil, "Process", side_effect=psutil.AccessDenied(4244)):
        ok_d, msg_d = winproc.terminate_pid(4244, expected_name="MAA.exe")
        check("AccessDenied -> (False, 含拒绝访问且纯中文)", (ok_d, "拒绝访问" in msg_d, texts.plain(msg_d)), (False, True, []))

    # 4. tree=True 顺序验证：先 terminate 子进程，再 terminate 父进程，并经 wait_procs 核实退出
    order: list[int] = []
    child = mock.Mock(pid=7002)
    child.terminate.side_effect = lambda: order.append(7002)
    parent = mock.Mock(pid=7001)
    parent.name.return_value = "ok-ww.exe"
    parent.children.return_value = [child]
    parent.terminate.side_effect = lambda: order.append(7001)
    with mock.patch.object(psutil, "Process", return_value=parent), \
         mock.patch.object(psutil, "wait_procs", return_value=([child, parent], [])) as wait_mock:
        ok_tree, msg_tree = winproc.terminate_pid(7001, expected_name="OK-WW.EXE", tree=True, timeout=3.0)
        check("tree=True 终止成功", (ok_tree, msg_tree), (True, ""))
        check("先子进程后父进程终止顺序", order, [7002, 7001])
        check("调用 wait_procs 核实真正退出", wait_mock.called, True)

    # 5. terminate_by_name: 空列表 / 无目标返回 True；AccessDenied 返回 False
    check("terminate_by_name 空名单 -> (True, '')", winproc.terminate_by_name([]), (True, ""))
    with mock.patch.object(winproc, "find_by_name", return_value=(winproc.ProcState.GONE, [])):
        check("terminate_by_name 无匹配 -> (True, '')", winproc.terminate_by_name(["NoSuchApp.exe"]), (True, ""))
    hit_info = [winproc.ProcInfo(8001, "MAA.exe", "", (), 1.0)]
    with mock.patch.object(winproc, "find_by_name", return_value=(winproc.ProcState.ALIVE, hit_info)), \
         mock.patch.object(psutil, "Process", side_effect=psutil.AccessDenied(8001)):
        ok_bn, msg_bn = winproc.terminate_by_name(["MAA.exe"], tree=True)
        check("terminate_by_name 遇 AccessDenied 返回 False", (ok_bn, "拒绝访问" in msg_bn), (False, True))

    # 6. 真实 OS 子进程树实测：拉起真实父+孙两级 Python 进程，用 winproc.terminate_pid(tree=True) 一次收干净
    code = (
        "import subprocess, sys, time\n"
        "c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        "print(c.pid, flush=True)\n"
        "time.sleep(60)\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", code],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    grandchild_pid = 0
    try:
        line = proc.stdout.readline().strip() if proc.stdout else ""
        require("真实父进程输出了孙进程 PID", line.isdigit(), repr(line))
        grandchild_pid = int(line)
        actual_name = psutil.Process(proc.pid).name()
        check("终止前父/孙进程均 ALIVE",
              (winproc.pid_state(proc.pid), winproc.pid_state(grandchild_pid)),
              (winproc.ProcState.ALIVE, winproc.ProcState.ALIVE))
        ok_real, msg_real = winproc.terminate_pid(proc.pid, expected_name=actual_name, tree=True, timeout=5.0)
        proc.wait(timeout=5)
        # 给内核极短时间回收孤儿孙进程（macOS/Windows 均在数毫秒内完成）
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and winproc.pid_state(grandchild_pid) is not winproc.ProcState.GONE:
            time.sleep(0.05)
        check("真实子进程树 terminate_pid(tree=True) 成功", (ok_real, msg_real), (True, ""))
        check("终止后父/孙进程全部 GONE",
              (winproc.pid_state(proc.pid), winproc.pid_state(grandchild_pid)),
              (winproc.ProcState.GONE, winproc.ProcState.GONE))
    finally:
        for pid in (grandchild_pid, proc.pid):
            if pid > 0 and winproc.pid_state(pid) is winproc.ProcState.ALIVE:
                winproc.terminate_pid(pid, tree=True, timeout=2.0)
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=2)
        if proc.stdout:
            proc.stdout.close()
        if proc.stderr:
            proc.stderr.close()


def _part_winproc_io_bytes():
    """验证 proc_io_bytes 汇总多进程读写字节数与全不可读 fail-closed 行为。"""
    psutil = winproc.psutil
    require("psutil 可用", psutil is not None)

    matched = [
        winproc.ProcInfo(101, "dnplayer.exe", "", (), 1.0),
        winproc.ProcInfo(102, "Ld9BoxHeadless.exe", "", (), 2.0),
    ]
    io_map = {
        101: types.SimpleNamespace(read_bytes=1024, write_bytes=2048),
        102: types.SimpleNamespace(read_bytes=4096, write_bytes=512),
    }

    def _mk_proc(pid):
        p = mock.Mock()
        p.io_counters.return_value = io_map[pid]
        return p

    with mock.patch.object(winproc, "find_by_name", return_value=(winproc.ProcState.ALIVE, matched)), \
         mock.patch.object(psutil, "Process", side_effect=_mk_proc):
        check("多进程读写字节准确汇总",
              winproc.proc_io_bytes(["dnplayer.exe", "Ld9BoxHeadless.exe"]),
              (winproc.ProcState.ALIVE, 1024 + 2048 + 4096 + 512))

    with mock.patch.object(winproc, "find_by_name", return_value=(winproc.ProcState.GONE, [])):
        check("无匹配进程 -> (GONE, 0)", winproc.proc_io_bytes(["dnplayer.exe"]), (winproc.ProcState.GONE, 0))

    with mock.patch.object(winproc, "find_by_name", return_value=(winproc.ProcState.ALIVE, matched)), \
         mock.patch.object(psutil, "Process", side_effect=psutil.AccessDenied(101)):
        check("全部进程 I/O 不可读 -> (UNKNOWN, 0)",
              winproc.proc_io_bytes(["dnplayer.exe"]), (winproc.ProcState.UNKNOWN, 0))

    with mock.patch.object(winproc, "find_by_name", return_value=(winproc.ProcState.ALIVE, matched)), \
         mock.patch.object(psutil, "Process", side_effect=psutil.NoSuchProcess(101)):
        check("读取瞬间进程全退出 -> (GONE, 0)",
              winproc.proc_io_bytes(["dnplayer.exe"]), (winproc.ProcState.GONE, 0))


def _part_procwatch_snapshot_no_wmi():
    """验证无 WMI COM 的 _SnapshotSource 差量唤醒、PID 复用识别、UNKNOWN 降级与干净取消。"""
    # 1. _SnapshotSource 差量对比：忽略基线、忽略无关进程、捕获新目标、识别同 PID 新 create_time、UNKNOWN fail-closed
    seq = [
        (winproc.ProcState.ALIVE, [winproc.ProcInfo(10, "python.exe", "", (), 1.0)]),
        (winproc.ProcState.ALIVE, [
            winproc.ProcInfo(10, "python.exe", "", (), 1.0),
            winproc.ProcInfo(20, "notepad.exe", "", (), 2.0),
        ]),
        (winproc.ProcState.ALIVE, [
            winproc.ProcInfo(10, "python.exe", "", (), 1.0),
            winproc.ProcInfo(30, "PYTHONW.EXE", "", (), 3.0),
        ]),
        (winproc.ProcState.ALIVE, [
            winproc.ProcInfo(10, "python.exe", "", (), 99.0),  # 同 PID 新 create_time（PID 复用）
            winproc.ProcInfo(30, "PYTHONW.EXE", "", (), 3.0),
        ]),
        (winproc.ProcState.UNKNOWN, []),
    ]
    idx = [0]

    def _snap():
        i = min(idx[0], len(seq) - 1)
        idx[0] += 1
        return seq[i]

    outer_stop = threading.Event()
    src = procwatch._SnapshotSource(outer_stop, snapshot_fn=_snap, interval=0.01)
    check("无关进程略过，新 pythonw.exe 触发 event", src.wait(), "event")
    check("同 PID 新 create_time 触发 event（不漏检 PID 复用）", src.wait(), "event")
    got_fail = src.wait()
    check("快照变 UNKNOWN 立即返回 done 故障元祖", (got_fail[0], "程序列表" in got_fail[1][0]), ("done", True))
    src.cancel()
    check("cancel 只置位本轮取消事件，绝不置位外层 outer_stop", outer_stop.is_set(), False)
    got_cancel = src.wait()
    check("本轮 cancel 后 wait 返回 done 退出本轮（不误返 stop 杀掉外层线程）", got_cancel[0], "done")
    outer_stop.set()
    check("外层 outer_stop 置位后 wait 立即返回 stop", src.wait(), "stop")

    # 2. _start_process_watch 端到端唤醒主循环事件并干净停线程（零 WMI / 零 COM）
    evt = threading.Event()
    alive: dict = {}
    calls = [0]

    def _live_snap():
        calls[0] += 1
        if calls[0] <= 1:
            return winproc.ProcState.ALIVE, []
        return winproc.ProcState.ALIVE, [winproc.ProcInfo(555, "python.exe", "", (), 12.0)]

    real_src = procwatch._SnapshotSource
    real_poll = procwatch.POLL_INTERVAL_SECONDS
    try:
        procwatch.POLL_INTERVAL_SECONDS = 0.01
        procwatch._SnapshotSource = lambda s, **_k: real_src(s, snapshot_fn=_live_snap, interval=0.01)
        test_log = logging.getLogger("ark.test_winproc")
        test_log.addHandler(logging.NullHandler())
        test_log.propagate = False
        started = procwatch._start_process_watch(evt, alive, test_log)
        check("_start_process_watch 正常启动返回 True", started, True)
        check("新 python.exe 出现后迅速唤醒主循环 evt", evt.wait(1.0), True)
        check("alive['ok'] 保持健康 True", alive.get("ok"), True)
        watch = alive.get("watch")
        require("alive['watch'] 已挂载", watch is not None)
        watch.stopping()
        check("stopping() 后监听线程 cleanly 结束", watch.ended.wait(1.0), True)
    finally:
        procwatch._SnapshotSource = real_src
        procwatch.POLL_INTERVAL_SECONDS = real_poll


def _part_t18_procwatch_transient_unknown_recovery():
    """T18 回归：真实 _start_process_watch 遇瞬态 UNKNOWN -> 重连恢复后线程仍存活且继续唤醒新进程。"""
    state_lock = threading.Lock()
    state = {"calls": 0, "spawn_after_recovery": False}
    warn_msgs: list[str] = []

    class _CapHandler(logging.Handler):
        def emit(self, record):
            if record.levelno >= logging.WARNING:
                warn_msgs.append(record.getMessage())

    def _flaky_snap():
        with state_lock:
            state["calls"] += 1
            n = state["calls"]
            spawn = state["spawn_after_recovery"]
        # 1: 启动探活 ALIVE；2: 第 1 轮基线 ALIVE；3: 第 1 轮轮询遇瞬态 UNKNOWN；>=4: 恢复 ALIVE
        if n == 3:
            return winproc.ProcState.UNKNOWN, []
        rows = [winproc.ProcInfo(100, "explorer.exe", "", (), 1.0)]
        if spawn:
            rows.append(winproc.ProcInfo(9527, "python.exe", "", ("python.exe", "main.py"), 42.0))
        return winproc.ProcState.ALIVE, rows

    test_log = logging.getLogger("ark.test_winproc")
    test_log.setLevel(logging.DEBUG)
    test_log.propagate = False
    cap = _CapHandler()
    test_log.addHandler(cap)

    evt = threading.Event()
    alive: dict = {"ok": True}
    real_sleep = time.sleep
    orig_settle = procwatch.GOING_DOWN_SETTLE_SECONDS
    orig_step = procwatch._SETTLE_STEP
    watch = None
    try:
        procwatch.GOING_DOWN_SETTLE_SECONDS = 0.01
        procwatch._SETTLE_STEP = 0.005
        # 仅压短退避等待上限（cycle 已改用 _stop.wait 替代裸 time.sleep），保留 100% 真实接线
        orig_failed = procwatch._ProcessWatch._failed
        with mock.patch.object(
            procwatch._ProcessWatch, "_failed",
            lambda self, failure: min(float(orig_failed(self, failure)), 0.01),
        ):
            started = procwatch._start_process_watch(evt, alive, test_log, snapshot_fn=_flaky_snap, interval=0.01)
            check("T18: _start_process_watch 启动返回 True", started, True)
            watch = alive.get("watch")
            require("T18: alive['watch'] 已挂载", watch is not None)

            # 等待第 1 轮 UNKNOWN 触发退避并重连恢复，再额外多跑几轮快照证明线程未暴毙
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                with state_lock:
                    c = state["calls"]
                if len(warn_msgs) >= 1 and alive.get("ok") is True and c >= 6:
                    break
                real_sleep(0.01)

            with state_lock:
                calls_after = state["calls"]
            thread_still_alive = any(
                t.name == "proc-watch" and t.is_alive() for t in threading.enumerate()
            )
            check("T18: 恢复后记 1 条 WARNING 且带 winproc-snapshot 诊断",
                  (len(warn_msgs) >= 1, any("backend: winproc-snapshot" in m for m in warn_msgs)),
                  (True, True))
            check("T18: 恢复后持续轮询且线程仍存活（绝不假恢复后静默暴毙）",
                  (calls_after >= 6, alive.get("ok"), thread_still_alive, watch.ended.is_set()),
                  (True, True, True, False))

            # 清空掉线期间唤醒的 evt，再注入新 python.exe，验证恢复后仍能真实唤醒主循环
            evt.clear()
            with state_lock:
                state["spawn_after_recovery"] = True
            check("T18: 恢复后新 python.exe 启动照常唤醒 evt", evt.wait(1.0), True)
            check("T18: 唤醒后 alive['ok'] 仍为 True 且事件计数累加",
                  (alive.get("ok"), bool(watch.sub and watch.sub["events"] >= 1)),
                  (True, True))

            watch.stopping()
            check("T18: stopping() 后监听线程干净退出", watch.ended.wait(1.0), True)
    finally:
        if watch is not None and not watch.ended.is_set():
            watch.stopping()
            watch.ended.wait(1.0)
        procwatch.GOING_DOWN_SETTLE_SECONDS = orig_settle
        procwatch._SETTLE_STEP = orig_step
        test_log.removeHandler(cap)

    # 同步核验 automas_keeper.py 启动日志已去除过时 WMI 文案
    keeper_src = (ROOT / "relay" / "ark_relay" / "features" / "automas_keeper.py").read_text(encoding="utf-8")
    check("T18: automas_keeper.py 使用 Win32 快照监听文案且无过时 WMI 内核 trace 文案",
          ("已启动 Win32 进程快照监听（无 WMI）" in keeper_src, "WMI 内核 trace" in keeper_src),
          (True, False))


def _load_standalone_module(mod_name: str, path: Path):
    """独立加载 scripts/windows 或 packaging 下的脚本模块。"""
    spec = importlib.util.spec_from_file_location(mod_name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法加载 {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _FakeWinFunc:
    """记录 Win32 ctypes 函数声明（argtypes/restype）与实际实参的桩对象。"""

    def __init__(self, impl):
        self._impl = impl
        self.argtypes = None
        self.restype = None
        self.calls: list[tuple] = []

    def __call__(self, *args):
        self.calls.append(args)
        return self._impl(*args)


def _make_fake_windll(
    *,
    snap_ret=None,
    first_ret: int = 0,
    open_ret=0x1_0000_0004,
    term_ret: int = 1,
    raise_on_snap: Exception | None = None,
):
    """构造 64 位 Windows kernel32/ntdll 桩，默认 CreateToolhelp32Snapshot 返回 64 位 INVALID_HANDLE_VALUE。"""
    invalid_handle = wintypes.HANDLE(-1).value
    actual_snap = invalid_handle if snap_ret is None else snap_ret

    def _snap(_flags, _pid):
        if raise_on_snap is not None:
            raise raise_on_snap
        return actual_snap

    k32 = types.SimpleNamespace(
        CreateToolhelp32Snapshot=_FakeWinFunc(_snap),
        Process32FirstW=_FakeWinFunc(lambda _s, _pe: first_ret),
        Process32NextW=_FakeWinFunc(lambda _s, _pe: 0),
        OpenProcess=_FakeWinFunc(lambda _acc, _inh, _pid: open_ret),
        GetProcessTimes=_FakeWinFunc(lambda *_a: 0),
        QueryFullProcessImageNameW=_FakeWinFunc(lambda *_a: 0),
        TerminateProcess=_FakeWinFunc(lambda _h, _code: term_ret),
        WaitForSingleObject=_FakeWinFunc(lambda _h, _ms: 0),
        CloseHandle=_FakeWinFunc(lambda _h: 1),
    )
    ntdll = types.SimpleNamespace(
        NtQueryInformationProcess=_FakeWinFunc(lambda *_a: -1),
    )
    return types.SimpleNamespace(kernel32=k32, ntdll=ntdll)


def _part_t19_win32_ctypes_64bit_and_fail_closed():
    """T19 回归：验证 3 处 Win32 ctypes 64 位原型声明、_UNICODE_STRING.Buffer=c_void_p 与 pkg_deploy/winrun fail-closed。"""
    # 1. AST 核验三处 _UNICODE_STRING.Buffer 全部使用 ctypes.c_void_p（禁止 wintypes.LPWSTR）
    three_paths = (
        ROOT / "scripts" / "windows" / "dispatch_guard.py",
        ROOT / "scripts" / "windows" / "pkg_deploy.py",
        ROOT / "packaging" / "switch.py",
    )
    for fp in three_paths:
        src = fp.read_text(encoding="utf-8")
        tree = ast.parse(src, filename=str(fp))
        us_nodes = [n for n in ast.walk(tree) if isinstance(n, ast.ClassDef) and n.name == "_UNICODE_STRING"]
        require(f"T19 AST: {fp.name} 存在 _UNICODE_STRING", len(us_nodes) == 1)
        seg = ast.get_source_segment(src, us_nodes[0]) or ""
        check(f"T19 AST: {fp.name} _UNICODE_STRING.Buffer 使用 c_void_p 而非 LPWSTR",
              ("c_void_p" in seg, "LPWSTR" in seg), (True, False))

    # 2. 运行时实测 dispatch_guard.py（64 位 HANDLE + INVALID_HANDLE_VALUE 返 None + kill 保留 64 位句柄）
    dg = _load_standalone_module("t19_dispatch_guard", three_paths[0])
    fake_dg = _make_fake_windll()
    with mock.patch.object(dg.os, "name", "nt"), \
         mock.patch.object(ctypes, "windll", fake_dg, create=True):
        check("T19 dispatch_guard: INVALID_HANDLE_VALUE -> None", dg._ctypes_list_procs(), None)
        check("T19 dispatch_guard: CreateToolhelp32Snapshot/OpenProcess restype == wintypes.HANDLE",
              (fake_dg.kernel32.CreateToolhelp32Snapshot.restype, fake_dg.kernel32.OpenProcess.restype),
              (wintypes.HANDLE, wintypes.HANDLE))
        check("T19 dispatch_guard: 全量 Win32 原型 argtypes/restype 非空",
              all(getattr(fake_dg.kernel32, nm).argtypes is not None and getattr(fake_dg.kernel32, nm).restype is not None
                  for nm in ("CreateToolhelp32Snapshot", "Process32FirstW", "Process32NextW", "OpenProcess",
                             "GetProcessTimes", "TerminateProcess", "WaitForSingleObject", "CloseHandle"))
              and fake_dg.ntdll.NtQueryInformationProcess.argtypes is not None
              and fake_dg.ntdll.NtQueryInformationProcess.restype is ctypes.c_long,
              True)
        dg._ctypes_kill_tree([1234])
        check("T19 dispatch_guard: _ctypes_kill_tree 完整透传 64 位句柄不截断",
              fake_dg.kernel32.TerminateProcess.calls[-1][0], 0x1_0000_0004)

    # 3. 运行时实测 pkg_deploy.py（64 位 HANDLE + 失败全返 None + holders() fail-closed + helpers 不崩）
    pd = _load_standalone_module("t19_pkg_deploy", three_paths[1])
    fake_pd_inv = _make_fake_windll()
    with mock.patch.object(pd.os, "name", "nt"), \
         mock.patch.object(ctypes, "windll", fake_pd_inv, create=True):
        check("T19 pkg_deploy: INVALID_HANDLE_VALUE -> None（绝不返 []）", pd._ctypes_list_procs(), None)
        check("T19 pkg_deploy: CreateToolhelp32Snapshot/OpenProcess restype == wintypes.HANDLE",
              (fake_pd_inv.kernel32.CreateToolhelp32Snapshot.restype, fake_pd_inv.kernel32.OpenProcess.restype),
              (wintypes.HANDLE, wintypes.HANDLE))
        check("T19 pkg_deploy: 全量 Win32 原型 argtypes/restype 非空",
              all(getattr(fake_pd_inv.kernel32, nm).argtypes is not None and getattr(fake_pd_inv.kernel32, nm).restype is not None
                  for nm in ("CreateToolhelp32Snapshot", "Process32FirstW", "Process32NextW", "OpenProcess",
                             "QueryFullProcessImageNameW", "TerminateProcess", "WaitForSingleObject", "CloseHandle"))
              and fake_pd_inv.ntdll.NtQueryInformationProcess.argtypes is not None
              and fake_pd_inv.ntdll.NtQueryInformationProcess.restype is ctypes.c_long,
              True)
        pd._ctypes_terminate_pid(5678)
        check("T19 pkg_deploy: _ctypes_terminate_pid 完整透传 64 位句柄",
              fake_pd_inv.kernel32.TerminateProcess.calls[-1][0], 0x1_0000_0004)

    fake_pd_first0 = _make_fake_windll(snap_ret=0x1_0000_0099, first_ret=0)
    with mock.patch.object(pd.os, "name", "nt"), \
         mock.patch.object(ctypes, "windll", fake_pd_first0, create=True):
        check("T19 pkg_deploy: Process32FirstW 失败 -> None 且关闭快照句柄",
              (pd._ctypes_list_procs(), fake_pd_first0.kernel32.CloseHandle.calls[-1][0]),
              (None, 0x1_0000_0099))

    fake_pd_exc = _make_fake_windll(raise_on_snap=OSError("boom"))
    with mock.patch.object(pd.os, "name", "nt"), \
         mock.patch.object(ctypes, "windll", fake_pd_exc, create=True):
        check("T19 pkg_deploy: 枚举抛异常 -> None", pd._ctypes_list_procs(), None)

    with mock.patch.dict(sys.modules, {"psutil": None}), \
         mock.patch.object(pd, "_ctypes_list_procs", return_value=None):
        rt = pd.WinRuntime(Path(r"C:\Program Files\ArkRelay"))
        check("T19 pkg_deploy: 无 psutil 且 ctypes 失败时 holders() 严格 fail-closed",
              rt.holders(), ["? process-list-unreadable"])
        pd._stop_relaunch_helpers()  # 遇到 None 不应抛 TypeError

    # 4. 运行时实测 packaging/switch.py（64 位 HANDLE + 失败返 None + terminate 透传 64 位句柄）
    sw = _load_standalone_module("t19_switch", three_paths[2])
    fake_sw = _make_fake_windll(open_ret=0x1_0000_0008)
    with mock.patch.object(sw.os, "name", "nt"), \
         mock.patch.object(ctypes, "windll", fake_sw, create=True):
        check("T19 switch: INVALID_HANDLE_VALUE -> None", sw._iter_relaunch_helpers_ctypes(), None)
        check("T19 switch: CreateToolhelp32Snapshot/OpenProcess restype == wintypes.HANDLE",
              (fake_sw.kernel32.CreateToolhelp32Snapshot.restype, fake_sw.kernel32.OpenProcess.restype),
              (wintypes.HANDLE, wintypes.HANDLE))
        check("T19 switch: 全量 Win32 原型 argtypes/restype 非空",
              all(getattr(fake_sw.kernel32, nm).argtypes is not None and getattr(fake_sw.kernel32, nm).restype is not None
                  for nm in ("CreateToolhelp32Snapshot", "Process32FirstW", "Process32NextW", "OpenProcess",
                             "TerminateProcess", "WaitForSingleObject", "CloseHandle"))
              and fake_sw.ntdll.NtQueryInformationProcess.argtypes is not None
              and fake_sw.ntdll.NtQueryInformationProcess.restype is ctypes.c_long,
              True)
        check("T19 switch: _terminate_pid_ctypes 成功且透传 64 位句柄",
              (sw._terminate_pid_ctypes(9001), fake_sw.kernel32.TerminateProcess.calls[-1][0]),
              (True, 0x1_0000_0008))

    with mock.patch.dict(sys.modules, {"psutil": None}), \
         mock.patch.object(sw, "_iter_relaunch_helpers_ctypes", return_value=None):
        check("T19 switch: 无 psutil 且 ctypes 枚举失败时 end_relaunch_helpers 返回 1",
              sw.end_relaunch_helpers(), 1)

    # 5. 实测 scripts/mac/winrun.sh 内嵌关机守卫：零 tasklist + 64 位 ctypes 兜底 + 枚举失败 fail-closed 禁关机
    winrun_txt = (ROOT / "scripts" / "mac" / "winrun.sh").read_text(encoding="utf-8")
    check("T19 winrun.sh: 零 tasklist 残留且声明 64 位 HANDLE restype",
          ("tasklist" in winrun_txt.lower(), "CreateToolhelp32Snapshot.restype = _wt.HANDLE" in winrun_txt),
          (False, True))
    start_tag = "cat >> \"$TMP.guard\" <<'PYGUARD'\n"
    idx0 = winrun_txt.index(start_tag) + len(start_tag)
    idx1 = winrun_txt.index("\nPYGUARD", idx0)
    guard_lines = [ln[4:] if ln.startswith("    ") else ln for ln in winrun_txt[idx0:idx1].splitlines()]
    # 截断到 runpy.run_path( 前，测试完整 _guard_list_names + fail-closed 判定逻辑
    cut = next(i for i, ln in enumerate(guard_lines) if "runpy.run_path(" in ln)
    guard_code = "\n".join(guard_lines[:cut] + ["    _ran = True"])

    # 5a. psutil.process_iter 抛异常 -> 必须 fail-closed 拒绝关机（_rc=5）
    ns_err = {"os": os, "_rc": 0, "_ran": False}
    with mock.patch.object(winproc.psutil, "process_iter", side_effect=OSError("snapshot failed")):
        exec(guard_code, ns_err)
    check("T19 winrun.sh: psutil 枚举抛异常时 fail-closed 拒绝关机",
          (ns_err["_rc"], ns_err["_ran"], bool(ns_err["_refuse"])),
          (5, False, True))

    # 5b. 无 psutil 且 64 位 ctypes 返回 INVALID_HANDLE_VALUE -> 必须 fail-closed 拒绝关机（_rc=5）
    fake_wr = _make_fake_windll()
    ns_ct = {"os": types.SimpleNamespace(name="nt", path=os.path), "_rc": 0, "_ran": False}
    with mock.patch.dict(sys.modules, {"psutil": None}), \
         mock.patch.object(ctypes, "windll", fake_wr, create=True):
        exec(guard_code, ns_ct)
    check("T19 winrun.sh: 无 psutil 且 INVALID_HANDLE_VALUE 时 fail-closed 拒绝关机",
          (ns_ct["_rc"], ns_ct["_ran"], fake_wr.kernel32.CreateToolhelp32Snapshot.restype),
          (5, False, wintypes.HANDLE))


def _run_watch_probe(probe_code: str, targets: list[str], *, iter_return=None, iter_exc=None):
    """在受控 psutil.process_iter 下执行 watch-run.sh 抽取出的 stdin 探测脚本，返回 (rc, stdout, exc_name)。"""
    buf = io.StringIO()
    patch_kw = {"side_effect": iter_exc} if iter_exc is not None else {"return_value": iter_return}
    rc = 0
    exc_name = ""
    with mock.patch.object(sys, "argv", ["-", *targets]), \
         mock.patch.object(winproc.psutil, "process_iter", **patch_kw), \
         contextlib.redirect_stdout(buf):
        try:
            exec(compile(probe_code, "watch-run.sh:probe_busy", "exec"), {"__name__": "__main__"})
        except SystemExit as e:
            rc = e.code if isinstance(e.code, int) else (1 if e.code else 0)
        except OSError as e:
            rc = 1
            exc_name = type(e).__name__
    return rc, buf.getvalue(), exc_name


def _part_b07_b08_watch_run_cmd_and_fail_closed():
    """B07/B08 回归：watch-run.sh 经 stdin 执行探测（cmd.exe /c 严格 2 双引号）且空进程表/异常严格 fail-closed。"""
    watch_path = ROOT / "scripts" / "mac" / "watch-run.sh"
    txt = watch_path.read_text(encoding="utf-8")
    check("B07 watch-run.sh: 零 tasklist 残留且走 stdin heredoc（非 -c 内联引号）",
          ("tasklist" in txt.lower(), " -c " in txt.split("probe_busy()", 1)[-1].split("\n}\n", 1)[0], "<<'PY'" in txt),
          (False, False, True))

    m_py = re.search(r"^PY_EXE='([^']+)'$", txt, re.M)
    require("B07 watch-run.sh: 解析到 PY_EXE 定义", m_py is not None)
    py_exe = m_py.group(1)

    m_probe = re.search(
        r"""remote_stdin\s+"(\\"\$PY_EXE\\"\s+-X\s+utf8\s+-\s+[^"]+)"\s+<<'PY'\n(.*?)\nPY\n""",
        txt,
        re.S,
    )
    require("B07 watch-run.sh: 解析到 probe_busy 的 remote_stdin 命令行与 <<'PY' 脚本体", m_probe is not None)
    raw_cmd_tpl = m_probe.group(1)
    probe_code = m_probe.group(2)
    expanded_cmd = raw_cmd_tpl.replace(r'\"', '"').replace("$PY_EXE", py_exe)

    # B07: 传给 Windows OpenSSH cmd.exe /c 的命令行必须严格只有 2 个双引号，且完整包住含空格的 PY_EXE
    check("B07 watch-run.sh: 远端 cmd.exe /c 命令行严格只有 2 个双引号",
          expanded_cmd.count('"'), 2)
    quoted_seg = expanded_cmd.split('"')[1]
    check("B07 watch-run.sh: 唯二双引号严密包住 PY_EXE 且不含 cmd 特殊符",
          (quoted_seg == py_exe, " " in quoted_seg, any(c in quoted_seg for c in "&<>()@^|")),
          (True, True, False))
    expected_targets = [
        "MAA.exe", "MaaEnd.exe", "Endfield.exe",
        "Client-Win64-Shipping.exe", "ok-ww.exe", "dnplayer.exe",
    ]
    tail_args = expanded_cmd.split(" -X utf8 - ", 1)[1].split()
    check("B07 watch-run.sh: 探测参数涵盖全部 6 个 BUSY_PROCS 目标名", tail_args, expected_targets)

    # 同步核验 bash（macOS 实测 /bin/bash 3.2）真实展开 probe_busy 传给 ssh 的命令行与 stdin
    bash_bin = "/bin/bash" if Path("/bin/bash").exists() else shutil.which("bash")
    if bash_bin:
        r_syn = subprocess.run([bash_bin, "-n", str(watch_path)], capture_output=True, text=True, timeout=10)
        check("B07 watch-run.sh: bash -n 语法检查通过", r_syn.returncode, 0)

        m_fn = re.search(r"^(PY_EXE=.*?)^if ! scp ", txt, re.M | re.S)
        require("B07 watch-run.sh: 抽取 PY_EXE + probe_busy 定义段", m_fn is not None)
        harness = (
            "set -uo pipefail\n"
            "USER_AT='Administrator@127.0.0.1'\n"
            "ssh() {\n"
            "  local last=''\n"
            "  for a in \"$@\"; do last=\"$a\"; done\n"
            "  printf 'CMD=%s\\n' \"$last\"\n"
            "  printf '===STDIN===\\n'\n"
            "  cat\n"
            "}\n"
            f"{m_fn.group(1)}\n"
            "probe_busy\n"
        )
        r_run = subprocess.run([bash_bin, "-c", harness], capture_output=True, text=True, timeout=10)
        require("B07 watch-run.sh: bash 实跑 probe_busy 成功", r_run.returncode == 0, r_run.stderr)
        cmd_part, stdin_part = r_run.stdout.split("===STDIN===\n", 1)
        real_cmd = cmd_part.removeprefix("CMD=").rstrip("\n")
        check("B07 watch-run.sh: bash 实跑传给 ssh 的远端命令严格 == 2 双引号且与预期一致",
              (real_cmd.count('"'), real_cmd),
              (2, expanded_cmd))
        check("B07 watch-run.sh: bash 实跑经 stdin 送出的 Python 脚本与源码一致",
              stdin_part.rstrip("\n"), probe_code)

    # B08: 实测探测脚本在空进程表 / 全空进程名 / 枚举异常下严格 fail-closed（空输出 + 非零退出，绝不判 IDLE）
    require("B08: psutil 在测试环境可用", winproc.psutil is not None)
    rc_empty, out_empty, _ = _run_watch_probe(probe_code, expected_targets, iter_return=[])
    check("B08 watch-run.sh: 空进程表 [] -> 非零退出且输出为空（绝不判 IDLE）",
          (rc_empty != 0, out_empty), (True, ""))

    rc_blank, out_blank, _ = _run_watch_probe(
        probe_code, expected_targets,
        iter_return=[_fake_proc_entry(1, ""), types.SimpleNamespace(info={"name": None})],
    )
    check("B08 watch-run.sh: 全空/None 进程名 -> 非零退出且输出为空（绝不判 IDLE）",
          (rc_blank != 0, out_blank), (True, ""))

    rc_err, out_err, exc_err = _run_watch_probe(
        probe_code, expected_targets, iter_exc=OSError("CreateToolhelp32Snapshot failed"),
    )
    check("B08 watch-run.sh: process_iter 抛 OSError -> 非零退出且输出为空（绝不判 IDLE）",
          (rc_err != 0, out_err, exc_err), (True, "", "OSError"))

    # 正常非空进程表：无命中（含子串干扰项）-> IDLE；命中 25 字符长进程名（混排大小写）-> RUN
    rc_idle, out_idle, _ = _run_watch_probe(
        probe_code, expected_targets,
        iter_return=[_fake_proc_entry(10, "explorer.exe"), _fake_proc_entry(20, "EpicMAA.exe")],
    )
    check("B08 watch-run.sh: 非空进程表且无目标命中 -> IDLE（不被子串误匹配）",
          (rc_idle, out_idle.strip()), (0, "IDLE"))

    rc_run, out_run, _ = _run_watch_probe(
        probe_code, expected_targets,
        iter_return=[_fake_proc_entry(10, "explorer.exe"), _fake_proc_entry(30, "client-win64-shipping.exe")],
    )
    check("B08 watch-run.sh: 命中 25 字符鸣潮进程名（大小写不敏感）-> RUN",
          (rc_run, out_run.strip()), (0, "RUN"))

    # 真实子进程 `python -X utf8 - <targets>` 经 stdin 执行端到端验证
    r_sub = subprocess.run(
        [sys.executable, "-X", "utf8", "-", *expected_targets],
        input=probe_code,
        capture_output=True,
        text=True,
        timeout=15,
    )
    check("B07/B08 watch-run.sh: 真实 python -X utf8 - stdin 端到端执行成功",
          (r_sub.returncode, r_sub.stdout.strip() in ("IDLE", "RUN")),
          (0, True))


if __name__ == "__main__":
    sys.exit(run_parts([
        _part_winproc_states_and_fail_closed,
        _part_winproc_matching_long_names_and_filters,
        _part_winproc_terminate_and_tree,
        _part_winproc_io_bytes,
        _part_procwatch_snapshot_no_wmi,
        _part_t18_procwatch_transient_unknown_recovery,
        _part_t19_win32_ctypes_64bit_and_fail_closed,
        _part_b07_b08_watch_run_cmd_and_fail_closed,
    ]))
