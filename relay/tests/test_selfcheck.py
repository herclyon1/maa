"""Boot self-check and offline collector replay."""
from __future__ import annotations

# ruff: noqa: PLC0415
import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from _fakes import Grab2 as Lines, _LogGrab, _Notifier, _Stub
from _parts import check, fx_dir, run_parts, tmpdir


def _part_mc_system_fixes():
    """What writing the machine checks of the relay's machinery found broken, fixed (each red on the old code).
    """
    import logging
    import os
    import threading
    import time
    import types

    class ServiceFramework:
        def __init__(self, args):
            self.args = args

        def ReportServiceStatus(self, status):  # noqa: N802
            pass

    for name in ("win32event", "win32api", "win32con", "win32file", "win32process", "pythoncom"):
        sys.modules.setdefault(name, _Stub(name))

    import app_main
    from ark_relay.features import procwatch

    print("[1. Windows 关机：SvcShutdown → SvcStop 说是关机；主线程等停止前那份状态推完再结束进程]")
    svc = app_main.AppHost()
    events, entered = [], threading.Event()

    def slow_push(why):
        entered.set()
        time.sleep(0.4)
        events.append(("pushed", why))
        return True

    svc._push_state = slow_push
    h = Lines()
    app_main.log.addHandler(h)
    app_main.log.setLevel(logging.INFO)
    t = threading.Thread(target=svc.SvcShutdown)
    t.start()
    entered.wait(10)         # SvcStop is inside its push, as on the machine (a fixed 0.1 s lost to a cold import)
    svc._wait_stop_push()
    events.append(("exit", 0))
    t.join(2)
    # Disarm the real 15 s hard exit SvcStop armed.
    for timer in threading.enumerate():
        if isinstance(timer, threading.Timer) and timer.function is app_main._force_exit:
            timer.cancel()
    check("停止前那份推完了才结束进程", [e[0] for e in events], ["pushed", "exit"])
    check("SvcStop 说了是 Windows 关机", [m for _, m in h.recs if m.startswith("收到停止通知")], ["收到停止通知（Windows 关机）"])

    print("[1b. 清单-1108 A-07：第二次停止（关机消息和停止请求两个线程都来了）不再推一遍、不再挂第二个强退]")
    h2 = Lines()
    app_main.log.addHandler(h2)
    timers = []
    with mock.patch.object(app_main.threading, "Timer",
                           lambda *a, **k: timers.append(a) or types.SimpleNamespace(daemon=True, start=lambda: None)):
        svc.SvcStop()
        check("第二次：没再推、没再挂强退，只记一行",
              ([e for e in events if e[0] == "pushed"], timers, [m for _, m in h2.recs if m.startswith("又收到一次停止")]),
              ([("pushed", "停止前")], [], ["又收到一次停止（Windows 关机），第一次的停止还在做"]))
        fresh = app_main.AppHost()
        fresh._push_state = lambda why: (_ for _ in ()).throw(AssertionError("the hard exit must be armed before this"))
        fresh.SvcStop()
    check("强退在停止前那份推送之前就挂上了", [t[0] for t in timers], [15])

    print("\n[2. 纯 Win32 进程监听异常：diag 行标明 winproc-snapshot 后端且零 WMI/tasklist/wevtutil]")
    watch = procwatch._ProcessWatch(object(), {"ok": True}, app_main.log, lambda: None)
    diag = watch._diag(None, "winproc.snapshot returned ProcState.UNKNOWN", time.monotonic())
    check("diag 包含错误细节与 winproc-snapshot 后端标记",
          ("winproc.snapshot returned ProcState.UNKNOWN" in diag and "backend: winproc-snapshot" in diag), True)
    live_diag = watch._diag({"at": time.monotonic() - 12.0, "events": 3, "last": time.monotonic() - 2.0},
                            "snap error", time.monotonic())
    check("有订阅历史时 diag 记录事件数与订阅时长",
          ("3 events" in live_diag and "backend: winproc-snapshot" in live_diag), True)

    print("\n[4. 看门狗：结束命令说成功了，下一眼 MaaEnd 还在 → 说出来（WARNING）]")
    from ark_relay.features import maaend_watchdog as wd
    debug = tmpdir() / "debug"
    debug.mkdir()
    (debug / "go-service.stderr.log").write_text("", encoding="utf-8")
    clock = [1000.0]
    sent = []
    dog = wd.Watchdog(types.SimpleNamespace(send=lambda t, b="", **k: sent.append(t) or []), debug,
                      clock=lambda: clock[0], snapshot=lambda: {"tasks": [{"task": {"scripts": {"order": [{"uid": "s0"}], "data": {"s0": {"info": {"name": "MaaEnd", "status": "运行"}}}}}}]},
                      processes=lambda: [("MaaEnd.exe", 30000)], kill=lambda pid, image: (True, ""),
                      plugin_paths=lambda: {}, active=True)
    h = Lines()
    wd.log.addHandler(h)
    dog.tick(1, 1, "")
    (debug / "go-service.stderr.log").write_text("Exception 0xc0000005 0x0 0x0 0x0\n", encoding="utf-8")
    clock[0] += 31
    dog.tick(2, 2, "")
    clock[0] += 31
    dog.tick(3, 3, "")
    check("结束过一次", len(sent) >= 1, True)
    check("说了它还在", [lvl for lvl, m in h.recs if "命令说成功了" in m and "还在" in m], [logging.WARNING])

    print("\n[5. 桌面操作：click_text 点之前记下点的是哪一整行]")
    from ark_relay.core import desktop as dk
    res_ct = dk._run_local([{"act": "click_text", "text": "开始游戏"}], None, tmpdir() / "s.png",
                           grab_fn=lambda p: p.write_bytes(b""), wake_fn=lambda: None,
                           ocr_fn=lambda _p: [{"text": "开始游戏", "x": 10, "y": 20, "w": 40, "h": 10}],
                           click_fn=lambda _x, _y: None)
    check("日志记下了命中的整行文字", "click_text: 点了「开始游戏」" in res_ct["log"], True)


def _part_selfcheck_main():
    """Boot self-check: every broken assumption is named and pushed to the group at
once; the daily report gets the two relay lines a person used to run by hand.
    """
    import copy
    import logging
    import os
    import tempfile
    import types

    from ark_relay.features import selfcheck
    from ark_relay.core import mastercfg as mascontract, texts
    from ark_relay.core.notify import route_of
    from ark_relay.features import commands, errwatch

    MACHINE_SCRIPTS = {
        "754d129e-d587-435b-b75f-a0b91aac7020": {
            "Info": {"Name": "MAA", "Path": "D:\\ark\\maa"},
            "Run": {"IfCheckGameUpdate": True, "IfAutoInstallGameApk": True, "HardTimeLimit": 120},
        },
        "59da8762-8fa7-4260-8aee-10f9ca00097a": {
            "Info": {"Name": "MaaEnd", "Path": "D:\\ark\\maaend"},
            "Update": {"TakeoverEnabled": True, "Channel": "beta"},
        },
        "c5e96ddc-aae9-4a73-b6fe-1312a417382d": {
            "Info": {"Name": "OK-WW", "RootPath": "D:\\ark\\okww"},
            "Game": {"Enabled": True, "Type": "Client", "Path": "D:\\Wuthering Waves\\launcher.exe",
                     "IfAutoUpdate": True},
        },
    }
    mas_scripts = {"data": MACHINE_SCRIPTS}

    def _fake_mas(path, body=None, timeout=20):
        if path != "/api/scripts/get":
            raise AssertionError(f"endpoint not prepared by this test: {path}")
        if isinstance(mas_scripts, Exception):
            raise mas_scripts
        return {"code": 200, **mas_scripts}

    commands._mas = _fake_mas
    launchers = {"D:\\Wuthering Waves\\launcher.exe"}      # the files that exist on the fake machine
    selfcheck._is_file = lambda p: p in launchers

    with tempfile.TemporaryDirectory() as td:
        os.environ["ARK_LOG_FILE"] = str(Path(td) / "log" / "relay.log")
        cfg = types.SimpleNamespace(automas_dir=td, state_dir=Path(td) / "state", history_dir=td,
                                    phone_topic="ark-x", phone_pin="1234")
        good = dict(procs=lambda: [(1, r"D:\ark\automas\repo\main.py")], mas_up=lambda: True,
                    schedule=lambda: [{"name": "早班", "times": ["09:00"]}], channels=lambda: ["群"],
                    run_ok=lambda cmd: (True, ""), proc_probe=lambda: (True, ""), has_module=lambda m: True,
                    # The AUTO-MAS settings check reads config files; test_mas.py covers it.
                    contract=lambda automas_dir: mascontract.Result([], [], 1),
                    virt=lambda: "VBS=0 HV=False")

        def bad_names(**over) -> list[str]:
            """The checks that do not hold (ok is False) on the good machine with `over` in place."""
            return [c.name for c in selfcheck.run(cfg, **dict(good, **over)) if c.ok is False]

        print("[一切正常：全部成立、不报警]")
        cs = selfcheck.run(cfg, **good)
        check("15 项", len(cs), 15)
        check("全部成立", [c.name for c in cs if not c.ok], [])
        check("每一项的名字都是人话", [texts.plain(c.name) for c in cs if texts.plain(c.name)], [])

        print("\n[09-17 那种机器：进程表读不到、调度程序没应答、任务计划没了]")
        bad = dict(good, procs=lambda: None, mas_up=lambda: False,
                   run_ok=lambda cmd: (False, "退出码 1") if cmd[0] == "schtasks" else (True, ""))
        cs = selfcheck.run(cfg, **bad)
        names = [c.name for c in cs if c.ok is False]
        check("点名进程表", any("怎么启动" in n for n in names))
        check("点名调度程序没应答", "调度程序有应答" in names)
        check("点名任务计划", "调度程序的开机任务计划还在" in names)
        check("别的项照常成立", len(names), 3)
        dep = [c for c in cs if c.name == "调度程序的后台程序在跑"][0]
        check("后台程序那项判不了，不算不成立", dep.ok, None)
        check("进程表那项说明后台程序判不了", any("判不了" in c.detail for c in cs if c.ok is False))
        for label, rows, want in (
                ("读得到进程表、后台不在才算不成立", [(1, "python.exe other.py")], ["调度程序的后台程序在跑"]),
                # OK-WW's script is a main.py too (preupdate_okww.py); it is not the AUTO-MAS backend.
                ("OK-WW's main.py is not taken for the backend",
                 [(7, r"D:\ark\okww\data\apps\ok-ww\python\python.exe D:\ark\okww\data\apps\ok-ww\working\main.py -t 2 -e")],
                 ["调度程序的后台程序在跑"]),
                ("the machine's backend line (10-10) still counts",       # test_procs.py
                 [(5088, r"D:\ark\automas\runtime\environment\venv\Scripts\python.exe main.py")], []),
                ("/ and case do not matter", [(9, "d:/ARK/AutoMAS/repo/MAIN.PY")], [])):
            check(label, bad_names(procs=lambda rows=rows: rows), want)

        print("\n[10-01..10-05 那种机器：没装 Pillow，读长图每次都 ModuleNotFoundError]")
        cs = selfcheck.run(cfg, **dict(good, has_module=lambda m: m != "PIL"))
        miss = [c for c in cs if not c.ok]
        check("只点名读图组件", [c.name for c in miss], ["中继装了读图组件（读官方长图（卡池几点几分）、压缩报警截图）"])
        check("说怎么补", miss and "pip install Pillow" in miss[0].detail)
        check("真查：本机查得到标准库、查不到不存在的包",
              (selfcheck._has_module("json"), selfcheck._has_module("no_such_pkg_ark")), (True, False))

        print("\n[11-04 21:25 那种机器：系统自己打开了「基于虚拟化的安全」，雷电落到慢路]")
        cs = selfcheck.run(cfg, **dict(good, virt=lambda: "VBS=2 HV=True"))
        miss = [c for c in cs if not c.ok]
        check("VBS on: only this line fails", [(c.name, c.ok) for c in miss], [(selfcheck.VIRT_NAME, False)])
        check("VBS on: the detail says what it costs", bool(miss) and "70 多秒" in miss[0].detail)
        check("VBS on: the detail is plain words", [texts.plain(c.detail) for c in miss if texts.plain(c.detail)], [])
        cs = selfcheck.run(cfg, **dict(good, virt=lambda: "VBS=0 HV=True"))
        miss = [c for c in cs if not c.ok]
        check("another hypervisor holds VT-x: fails too", [(c.name, c.ok) for c in miss], [(selfcheck.VIRT_NAME, False)])
        check("that detail is plain words too", [texts.plain(c.detail) for c in miss if texts.plain(c.detail)], [])
        check("configured but not running (needs a reboot): holds",
              [c.name for c in selfcheck.run(cfg, **dict(good, virt=lambda: "VBS=1 HV=False")) if not c.ok], [])

        def _no_pwsh():
            raise FileNotFoundError(2, "pwsh")
        for label, reader in (("the query cannot start", _no_pwsh), ("an empty answer", lambda: ""),
                              ("an answer it cannot read", lambda: "Get-CimInstance : 拒绝访问")):
            cs = selfcheck.run(cfg, **dict(good, virt=reader))
            check(f"{label}: not judged (None), never an alarm",
                  [(c.name, c.ok) for c in cs if not c.ok], [(selfcheck.VIRT_NAME, None)])

        print("\n[AUTO-MAS 还管着两个游戏客户端的更新（交接 10a、10b）：被改掉了就点名]")
        UPD = "调度程序还管着两个游戏客户端的更新（明日方舟、鸣潮）"
        cs = selfcheck.run(cfg, **good)
        check("the machine's values: the line holds", [(c.name, c.ok) for c in cs if c.name == UPD], [(UPD, True)])
        for script, field, value in (("MAA", ("Run", "IfCheckGameUpdate"), False),
                                     ("MAA", ("Run", "IfAutoInstallGameApk"), False),
                                     ("OK-WW", ("Game", "Enabled"), False),
                                     ("OK-WW", ("Game", "IfAutoUpdate"), False),
                                     ("OK-WW", ("Game", "Path"), ""),
                                     ("OK-WW", ("Game", "Path"), "D:\\Wuthering Waves Game\\Wuthering Waves.exe"),
                                     ("OK-WW", ("Game", "Path"), "D:\\Gone\\launcher.exe")):
            changed = copy.deepcopy(MACHINE_SCRIPTS)
            sc = next(v for v in changed.values() if v["Info"]["Name"] == script)
            sc[field[0]][field[1]] = value
            mas_scripts = {"data": changed}
            cs = selfcheck.run(cfg, **good)
            bad_lines = [c for c in cs if c.ok is False]
            check(f"{script} {'.'.join(field)} = {value!r}: only this line fails",
                  [c.name for c in bad_lines], [UPD])
            check(f"{script} {'.'.join(field)} = {value!r}: the detail is plain words",
                  [texts.plain(c.detail) for c in bad_lines if texts.plain(c.detail)], [])
        changed = copy.deepcopy(MACHINE_SCRIPTS)
        del next(v for v in changed.values() if v["Info"]["Name"] == "OK-WW")["Game"]["IfAutoUpdate"]
        mas_scripts = {"data": changed}
        check("a setting missing from the answer fails too", bad_names(), [UPD])
        mas_scripts = {"data": {k: v for k, v in MACHINE_SCRIPTS.items() if v["Info"]["Name"] != "OK-WW"}}
        check("no OK-WW script: fails", bad_names(), [UPD])
        mas_scripts = ConnectionRefusedError(61, "Connection refused")
        cs = selfcheck.run(cfg, **dict(good, mas_up=lambda: False))
        check("AUTO-MAS not answering: one failure (its own line), this one cannot be judged",
              ([c.name for c in cs if c.ok is False], [c.ok for c in cs if c.name == UPD]), (["调度程序有应答"], [None]))
        mas_scripts = TimeoutError("timed out")
        check("answers the probe but not this read: fails", bad_names(), [UPD])
        mas_scripts = {"data": MACHINE_SCRIPTS}

        print("\n[report：不成立就群报一条，全成立不报]")
        rec = _LogGrab()
        selfcheck.log.addHandler(rec)
        selfcheck.log.setLevel(logging.INFO)
        n = _Notifier()
        selfcheck.run = (lambda _run: lambda cfg, **kw: _run(cfg, **dict(bad, channels=kw.get("channels"))))(selfcheck.run)
        selfcheck.report(cfg, n)
        check("报了一条", len(n.sent), 1)
        check("标题", n.sent and n.sent[0][0] == texts.SELFCHECK_FAILED)
        check("是报警", n.sent and n.sent[0][2] is True)
        check("正文列出不成立的项", n.sent and "任务计划" in n.sent[0][1] and "3 项不成立" in n.sent[0][1])
        check("正文是人话", n.sent and texts.plain(n.sent[0][1]), [])
        check("走群", route_of(texts.SELFCHECK_FAILED, alert=True), "group")
        # Each ✗ line repeats that one alarm: errwatch must not push it again.
        crosses = [r for r in rec.records if "✗" in r.getMessage()]
        check("✗ 行有 3 条", len(crosses), 3)
        check("✗ 行都标了「已进群」，不再单独推", all(getattr(r, errwatch.PUSHED, False) for r in crosses))
        check("判不了那项记成 ？、按警告记录",
              [(r.levelno, "？" in r.getMessage()) for r in rec.records if "后台程序在跑" in r.getMessage()],
              [(logging.WARNING, True)])
        n2 = _Notifier()
        n2.send = lambda *a, **k: ["企业微信机器人：超时"]
        rec.records.clear()
        selfcheck.report(cfg, n2)
        check("没发出去就不标，照常由报错转发推",
              [getattr(r, errwatch.PUSHED, False) for r in rec.records if "✗" in r.getMessage()], [False] * 3)

    print("\n[进程表读取：winproc 返回 UNKNOWN 时返回「读不到」(None)，不假装活着]")
    from ark_relay.core import desktop as procs, winproc as _wp
    _wp.find_by_name = lambda names, *, cmdline_sub=None, exe_under=None: (_wp.ProcState.UNKNOWN, [])
    procs._sleep = lambda _s: None
    check("进程表不可读返回 None", procs.python_processes(warn=False), None)

    print("\n[日报两行：从当天 relay.log 来]")
    log = """09-17 08:45:28 WARNING ark.service  AUTO-MAS 接口不在，拉起它
09-17 08:46:46 INFO    ark.service  AUTO-MAS 已拉起（24 秒）
09-17 10:48:40 ERROR   ark.service  进程启动事件监听中断，改用 120 秒活性检查，5 秒后重订阅
09-17 21:20:39 WARNING ark.service  AUTO-MAS 接口不在，拉起它
09-17 21:21:28 ERROR   ark.service  AUTO-MAS 拉起后 45 秒内接口仍不通
09-16 21:21:00 ERROR   ark.service  昨天的，不算
09-18 08:45:50 INFO    ark.service  AUTO-MAS 自己起来了（等了 21 秒）
"""
    lines = selfcheck.daily_lines("2026-09-17", log)
    check("两行", len(lines), 2)
    check("错误计数 2、第一条 10:48、出在主程序", "报错 2 条" in lines[0] and "10:48" in lines[0] and "主程序" in lines[0])
    check("报错原因直接翻译成人话（不再吞进盲盒「还不认识/见中继日志」）",
          ("程序启动事件监测中断" in lines[0], "还不认识" not in lines[0], "见中继日志" not in lines[0]),
          (True, True, True))
    check("开机两次：重开后起来了 24 秒；重开后还是没应答", "24 秒" in lines[1] and "还是没应答" in lines[1])
    lines2 = selfcheck.daily_lines("2026-09-18", log)
    check("没报错就说没报错", lines2[0], "· 中继今天没有报错")
    check("自己起来了 21 秒", "自己起来了（等了 21 秒）" in lines2[1])
    check("两行都是人话", [texts.plain(x) for x in lines + lines2 if texts.plain(x)], [])
    # relay.log unreadable: the section says so instead of vanishing (audit row selfcheck.py:207).
    missing = selfcheck.daily_section("2026-09-18", "/nonexistent/relay.log")
    check("missing log -> the section says it is missing", missing, "中继体检\n· 中继日志读不到（文件不在）")
    with mock.patch("ark_relay.core.statestore.tail_bytes", side_effect=PermissionError(13, "locked")):
        check("locked log -> the section says it cannot be opened",
              selfcheck.daily_section("2026-09-18", "/locked/relay.log"),
              "中继体检\n· 中继日志读不到（被占用或没有权限）")
    check("the unreadable line is plain words", texts.plain(missing), [])

    print("\n[a start that died before the self-check is not 「开机时已经在」 (real 10-10 16:28-17:22)]")
    crash = (fx_dir(Path(__file__), "fixtures") / "relay-1010-crashloop-boots.log").read_text(encoding="utf-8")
    boots = selfcheck.daily_lines("2026-10-10", crash)[1].removeprefix("· 调度程序开机：").split("；")
    check("22 starts", len(boots), 22)
    check("the 15 crash-loop starts read as stopped before the AUTO-MAS step",
          [b for b in boots[:15] if not b.endswith("中继刚启动就停了，还没看调度程序在不在")], [])
    check("16:32:46, 16:33, 16:59:30, 17:02:25 and 17:21 reached the self-check: already up",
          [b for b in boots if b.endswith("开机时已经在")],
          ["16:32 开机时已经在", "16:33 开机时已经在", "16:59 开机时已经在", "17:02 开机时已经在", "17:21 开机时已经在"])
    check("the line is plain words", texts.plain("；".join(boots)), [])

    print("\n[a self-update restart is not a crash (real 10-05 21:20, 10-07 08:45 / 21:20, 10-08 20:05)]")
    # Each of these starts fetched a new version and restarted before the boot
    # self-check; the restarted start that follows reached it.
    upd = (fx_dir(Path(__file__), "fixtures") / "relay-selfupdate-restart-boots.log").read_text(encoding="utf-8")
    got = {d: selfcheck.daily_lines(d, upd)[1] for d in ("2026-10-05", "2026-10-07", "2026-10-08")}
    check("10-05", got["2026-10-05"], "· 调度程序开机：21:20 装新版后自己重启了；21:20 开机时已经在")
    check("10-07", got["2026-10-07"], "· 调度程序开机：08:45 装新版后自己重启了；08:45 自己起来了（等了 19 秒）；"
          "21:20 装新版后自己重启了；21:20 自己起来了（等了 13 秒）")
    check("10-08", got["2026-10-08"], "· 调度程序开机：20:05 装新版后自己重启了；20:06 自己起来了（等了 3 秒）")
    check("the 10-10 crash loop still reads as a crash",
          [b for b in boots[:15] if not b.endswith("中继刚启动就停了，还没看调度程序在不在")], [])
    # A stop mid-boot (service._stop_in_boot) - not in the real log yet; the line is the one service.py writes.
    stop = ("10-10 22:30:11 INFO    ark.service  服务模式启动，监视 D:\\ark\\automas\\history（变更即处理，兜底 30 秒）\n"
            "10-10 22:30:12 INFO    ark.service  开机还没走完就收到停止，后面几步不做了，直接退出\n")
    check("a stop mid-boot", selfcheck.daily_lines("2026-10-10", stop)[1], "· 调度程序开机：22:30 开机还没走完就被叫停了")
    check("the new words are plain", texts.plain("；".join(got.values()) + "开机还没走完就被叫停了"), [])


def _part_selfcheck_one_push():
    """A failing boot self-check reaches the group once, through the real errwatch handler."""
    import logging
    import tempfile

    from ark_relay.core import texts
    from ark_relay.features import errwatch
    from ark_relay.features import selfcheck

    class _Notifier:
        channels = ["企业微信机器人"]

        def __init__(self, errs=()):
            self.sent, self._errs = [], list(errs)

        def send(self, title, body, *, alert=False, daily=False, **_kw):
            self.sent.append(title)
            return self._errs

    CHECKS = [selfcheck.Check("看得到机器上在跑哪些程序", True),
              selfcheck.Check("调度程序的后台程序在跑", False, "没找到 AUTO-MAS 的后台进程"),
              selfcheck.Check("状态目录能写", True)]
    selfcheck.run = lambda cfg, **kw: list(CHECKS)

    def pushes(notifier):
        """(what the self-check sent itself, what errwatch took) for one report()."""
        with tempfile.TemporaryDirectory() as td:
            h = errwatch.ErrorKindAlert(_Notifier(), state_dir=Path(td) / "state", known={})
            taken = []
            h._take = taken.append
            ark = logging.getLogger(errwatch.ARK)
            ark.addHandler(h)
            try:
                selfcheck.report(None, notifier)
            finally:
                ark.removeHandler(h)
        return notifier.sent, [r.getMessage() for r in taken]

    print("[one failing check, the alarm went out: one push in all]")
    sent, taken = pushes(_Notifier())
    check("the self-check sent its alarm once", sent, [texts.SELFCHECK_FAILED])
    check("errwatch takes nothing more (the ✗ line is marked as delivered)", taken, [])

    print("[the self-check's own send failed: errwatch carries the ✗ line instead]")
    sent, taken = pushes(_Notifier(errs=["企业微信机器人：超时"]))
    check("the send was tried once", sent, [texts.SELFCHECK_FAILED])
    check("errwatch takes the one ✗ line", [m.split("：")[0] for m in taken], ["开机自检 ✗ 调度程序的后台程序在跑"])

    print("[all checks pass: nothing at all]")
    CHECKS[1] = selfcheck.Check("调度程序的后台程序在跑", True)
    check("no push", pushes(_Notifier()), ([], []))


def _part_official_progress():
    from datetime import datetime, timedelta
    from types import SimpleNamespace
    from ark_relay.core import plan, skland
    from ark_relay.core.statestore import StateStore
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features import activity, errwatch, resources as res, selfcheck as sc, shutdown

    due = datetime(2026, 12, 20, 9, tzinfo=SERVER_TZ)
    t = int(due.timestamp())
    later = due + timedelta(minutes=20)
    before = dict(role="a", saved=t-200, at=t-120, energy=110, cap=210, daily=3, total=10)
    after = dict(before, saved=t+1200, at=t+1210)
    row = dict(script="MAA", ok=True, started=due.isoformat(), finished=later.isoformat(), duration_known=True,
               raw=dict(sanity_spent=60, fight_state="fought"))
    def judge(new=after, old=before, **raw):
        return sc._compare_progress("MAA", old, new, [dict(row, raw={**row["raw"], **raw})]).ok
    check("有消耗或日常增长可证进展，满额回体也抵不掉 60 理智时揭穿空跑",
          [judge(dict(after, energy=52)), judge(dict(after, daily=4)), judge()], [True, True, False])
    check("缺快照、时间过期、换角色、跨日、吃药、关闭刷理智、可能自然回满均不能下结论",
          [judge({}), judge(dict(after, saved=t)), judge(dict(after, role="b")), judge(old=dict(before, saved=t-86400)),
           judge(medicine_used=1), judge(fight_state=""), judge(sanity_spent=3)], [None]*7)
    check("日常自称满分但官服没有进展，与理智药、备用体力区分",
          [sc._compare_progress(g, dict(before, total=100), dict(after, total=100), [dict(row, script=g, raw=raw)]).ok for g, raw in (
              ("OK-WW", {"okww_daily_points": 100}), ("OK-WW", {"okww_backup_spent": 20, "okww_stamina_spent": 40}),
              ("MaaEnd", {"maaend_sanity_spent": 40, "maaend_medicine": 1}), ("MaaEnd", {"maaend_sanity_spent": 40}))],
          [False, None, None, False])
    cfg = SimpleNamespace(automas_dir=tmpdir(), skland_token="mock", kurobbs_token="mock", kurobbs_did="did")
    with (mock.patch.object(res, "skland_session", return_value=dict(uid="a", efRole="b", efServer="s", token="t", cred="c", dId="d")),
          mock.patch.object(skland, "get", return_value={"code": 0, "data": {
              "status": {"uid": "a", "ap": {"current": 2, "max": 210, "lastApAddTime": 1797728802}, "storeTs": 1797739911},
              "routine": {"daily": {"current": 10, "total": 10}}}}),
          mock.patch.object(skland, "endfield_card", return_value={"detail": {
              "base": {"roleId": "b", "saveTime": "1797732144"}, "dailyMission": {"dailyActivation": 100, "maxDailyActivation": 100},
              "dungeon": {"curStamina": "131", "maxTs": "1797854410", "maxStamina": "360"}}}),
          mock.patch.object(activity, "fetch_wuwa_widget", return_value=dict(role_id="z", server_id="s", refreshed=True,
                            server_time=1797755470000, waveplates=70, waveplates_max=240, activity=80, activity_max=100)),
          mock.patch.object(res.time, "time", return_value=1797755470)):
        got = res.shift_readings(cfg, sc._GAMES)
        check("实测官服字段：方舟按回体时钟推算，终末地取存档不取回满时间，鸣潮兼容毫秒",
              [(got[g]["energy"], got[g]["saved"], got[g]["daily"]) for g in sc._GAMES],
              [(76, 1797739911, 10), (131, 1797732144, 100), (70, 1797755470, 80)])
    with mock.patch.object(res, "_read_game", side_effect=TimeoutError):
        check("网络故障不伪造数值", res.shift_readings(cfg, ["MAA"]), {})
    q = {"name": "早班", "due": due, "kinds": ["MAA"]}
    eng = SimpleNamespace(cfg=cfg, state=SimpleNamespace(store=StateStore(tmpdir())), _recent_entries=lambda n: [row])
    with (mock.patch.object(plan, "recent_due_queues", side_effect=[[q], [q], [], []]),
          mock.patch.object(res, "shift_readings", side_effect=[{"MAA": before}, {"MAA": after}]) as fetch,
          mock.patch.object(sc, "finished_shift", return_value=q), mock.patch.object(sc, "read", return_value=[]),
          mock.patch.object(shutdown, "_off_shift", return_value=set()), mock.patch.object(sc, "_log_shiftcheck") as logs):
        sc._before_shift(eng, due-sc.LEAD)
        del eng._official_due
        sc._before_shift(eng, due-sc.LEAD)
        actual = sc.maybe_run(eng, later)
        dup = sc.maybe_run(eng, later)
        check("重启复用班前值，同班只比一次，矛盾送既有报警入口",
              (actual[0].ok, dup, fetch.call_count, logs.error.call_count, errwatch.ALARM in logs.error.call_args.kwargs["extra"]),
              (False, None, 2, 1, True))


def _part_replay():
    import fnmatch
    import json
    import os
    import shutil
    import tempfile

    from ark_relay.core import collector

    REPLAY = fx_dir(Path(__file__), "replay")
    FLOOR = 40          # minimum corpus size
    FIELDS = ("okww_steps", "okww_unreachable", "okww_error", "okww_farm", "okww_runs",
              "okww_stamina_spent", "okww_stamina_left", "maaend_name_mismatch", "tasks_failed",
              "tasks_done", "okww_exit_race", "maaend_unreachable", "maaend_unreachable_shape")

    def judge(js: Path, day_root: Path):
        """What the collector makes of one record, as compared with expected.json."""
        rec = collector.parse_record(js, day_root)
        if not rec:
            return None
        out = {"script": rec.script, "ok": rec.ok, "failed_tasks": rec.failed_tasks,
               "duration_known": rec.duration_known}
        out.update((k, rec.raw[k]) for k in FIELDS if k in rec.raw)
        return out

    def verdict_judge(js: Path, day_root: Path, spec: dict) -> dict:
        """What the outcome check makes of one record, with its sidecar files where the relay reads them."""
        from ark_relay.core.ledger import State
        from ark_relay.features import handle, outcome
        rec = collector.parse_record(js, day_root)
        with tempfile.TemporaryDirectory() as tmp:
            maaend = Path(tmp) / "maaend"
            (maaend / "debug").mkdir(parents=True)
            for name in spec.get("maaend_debug") or []:
                if not fnmatch.fnmatch(name, "20??-??-??-*.log"):
                    raise ValueError(f"{js.parent / 'verdict.json'}: {name!r} is not named the way MaaEnd "
                                     "names its app log (2026-10-10-3.log), the relay would not read it")
                dst = maaend / "debug" / name
                shutil.copy(js.parent / name, dst)
                # MaaEnd writes its log during the run: dated at the run's end, not at the copy
                os.utime(dst, (rec.finished.timestamp(), rec.finished.timestamp()))
            eng = type("Eng", (), {})()
            eng.cfg = type("Cfg", (), {"maaend_dir": str(maaend), "history_dir": None, "automas_dir": None,
                                       "maa_dir": None, "state_dir": None})()
            eng.state = State(Path(tmp) / "state")
            eng.state.append_ledger(rec)
            handle._ship_evidence = lambda eng, rec: None      # never upload from a test
            says = outcome.text(handle._verify_outcome(eng, rec))
        return {"says": says.splitlines()[0] if says else None,
                "maaend_no_self_exit": "maaend_no_self_exit" in rec.raw}

    fails = []
    n = 0
    # (label, record json, day root, expected) for every record expected.json names
    for exp_file in sorted(REPLAY.glob("*/*/expected.json")):
        for stem, want in json.loads(exp_file.read_text(encoding="utf-8")).items():
            n += 1
            label = f"{exp_file.parent.relative_to(REPLAY)}/{stem}"
            got = judge(exp_file.parent / f"{stem}.json", exp_file.parents[2])
            if got != want:
                fails.append(label)
                print(f"  ✗ {label}")
                for k in sorted(set(want or {}) | set(got or {})):
                    if (got or {}).get(k) != (want or {}).get(k):
                        print(f"      {k}: 期望 {(want or {}).get(k)!r} 实际 {(got or {}).get(k)!r}")
            else:
                print(f"  ✓ {label}")
    # (label, record json, day root, sidecar, expected) for every record a verdict.json names
    for vf in sorted(REPLAY.glob("*/*/verdict.json")):
        for stem, spec in json.loads(vf.read_text(encoding="utf-8")).items():
            label, want = f"{vf.parent.relative_to(REPLAY)}/{stem} (verdict)", spec.get("want") or {}
            got = verdict_judge(vf.parent / f"{stem}.json", vf.parents[2], spec)
            if got != want:
                fails.append(label)
                print(f"  ✗ {label}: 期望 {want!r} 实际 {got!r}")
            else:
                print(f"  ✓ {label}")
    if n < FLOOR:
        fails.append(f"回放样本只找到 {n} 条（至少要有 {FLOOR} 条）"
                     "——语料库丢了、被 .gitignore 挡了，或者目录层级变了")
        print(f"  ✗ 语料库只找到 {n} 条，期望至少 {FLOOR} 条")
    print(f"\n回放 {n} 条，" + (f"FAILED: {len(fails)}" if fails else "all checks passed"))
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    sys.exit(run_parts([_part_mc_system_fixes, _part_selfcheck_main, _part_selfcheck_one_push, _part_official_progress, _part_replay]))
