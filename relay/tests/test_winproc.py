"""Win32 原生 fail-closed 进程模块（winproc.py）与无 WMI 进程监听单元测试。

覆盖：
1. 三态（ALIVE / GONE / UNKNOWN）与全链路 fail-closed 异常注入；
2. 超过 25 字符的长进程名、大小写混排、防子串误匹配、cmdline_sub 与 exe_under 目录边界过滤；
3. terminate_pid（含 PID 复用防误杀、AccessDenied、进程树递归终止 + 真子进程树实测）与 terminate_by_name；
4. proc_io_bytes 读写字节汇总与不可读 fail-closed；
5. procwatch._SnapshotSource 与 _start_process_watch 无 WMI 唤醒与干净取消。
"""
from __future__ import annotations

import logging
import os
from pathlib import Path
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

    # 1. PID 复用防误杀：expected_name 与实际进程名不一致时必须拒绝终止
    fake_proc = mock.Mock(pid=4242)
    fake_proc.name.return_value = "notepad.exe"
    with mock.patch.object(psutil, "Process", return_value=fake_proc):
        ok, msg = winproc.terminate_pid(4242, expected_name="MaaEnd.exe", tree=False, timeout=2.0)
        check("PID 复用进程名不匹配 -> 拒绝误杀", (ok, "不匹配" in msg), (False, True))
        check("拒绝误杀时未调用 terminate/kill", (fake_proc.terminate.called, fake_proc.kill.called), (False, False))

    # 2. 目标已退出（NoSuchProcess）-> 视为已结束返回 True
    with mock.patch.object(psutil, "Process", side_effect=psutil.NoSuchProcess(4243)):
        check("NoSuchProcess -> (True, '')", winproc.terminate_pid(4243, expected_name="MAA.exe"), (True, ""))

    # 3. AccessDenied -> 返回 False 且说明拒绝访问
    with mock.patch.object(psutil, "Process", side_effect=psutil.AccessDenied(4244)):
        ok_d, msg_d = winproc.terminate_pid(4244, expected_name="MAA.exe")
        check("AccessDenied -> (False, 含拒绝访问)", (ok_d, "拒绝访问" in msg_d), (False, True))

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

    stop = threading.Event()
    src = procwatch._SnapshotSource(stop, snapshot_fn=_snap, interval=0.01)
    check("无关进程略过，新 pythonw.exe 触发 event", src.wait(), "event")
    check("同 PID 新 create_time 触发 event（不漏检 PID 复用）", src.wait(), "event")
    got_fail = src.wait()
    check("快照变 UNKNOWN 立即返回 done 故障元祖", (got_fail[0], "程序列表" in got_fail[1][0]), ("done", True))
    src.cancel()
    check("cancel 后再次 wait 立即返回 stop", src.wait(), "stop")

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


if __name__ == "__main__":
    sys.exit(run_parts([
        _part_winproc_states_and_fail_closed,
        _part_winproc_matching_long_names_and_filters,
        _part_winproc_terminate_and_tree,
        _part_winproc_io_bytes,
        _part_procwatch_snapshot_no_wmi,
    ]))
