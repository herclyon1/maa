"""OK-WW collector, outcome verdicts, overlay contracts/overrides, and echo-farm tests."""
# ruff: noqa: PLC0415
import ast
import contextlib
import importlib
import importlib.machinery
import inspect
import itertools
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import textwrap
import threading
import time
import types
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _parts import check, fails, fx_dir, require, run_parts, tmpdir

_SHARED = (check, fails, fx_dir, require, tmpdir)
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from _fakes import Notes2, WWOneTimeTask, _Any2 as _AnyMeta, _stub_win32


class _Cfg:
    def __init__(self, root):
        self.okww_dir = root
        self.state_dir = root / "state"
        self.state_dir.mkdir(parents=True, exist_ok=True)


class _Box:
    def __init__(self, name="", x=0, y=0, width=10, height=10):
        self.name, self.x, self.y, self.width, self.height = name, x, y, width, height

    def copy(self, x_offset=0, y_offset=0, width_offset=0, height_offset=0, name="copy"):
        return _Box(name, self.x + x_offset, self.y + y_offset,
                    self.width + width_offset, self.height + height_offset)

    def __str__(self):
        return f"Box(name='{self.name}', x={self.x}, y={self.y}, width={self.width}, height={self.height})"

    __repr__ = __str__


def _fake_module(name):
    m = types.ModuleType(name)
    m.__spec__ = importlib.machinery.ModuleSpec(name, None)
    return m


def _upstream(ver, name):
    """Text of an upstream OK-WW task file in gamesim fixtures (also imported by test_wave2_d_okww_and_core)."""
    return (fx_dir(Path(__file__), "gamesim") / "upstream" / f"okww-{ver}" / "src" / "task"
            / f"{name}.py.txt").read_text(encoding="utf-8")


def _overlay_ns(ns=None):
    from ark_relay.features import okww_overlay
    ns = {} if ns is None else ns
    exec(compile(okww_overlay.source_text(), "ark_overrides.py", "exec"), ns)
    return ns


def _restore_modules(saved):
    for k, v in saved.items():
        if v is None:
            sys.modules.pop(k, None)
        else:
            sys.modules[k] = v


@contextlib.contextmanager
def _with_modules(mods):
    saved = {k: sys.modules.get(k) for k in mods}
    sys.modules.update(mods)
    try:
        yield
    finally:
        _restore_modules(saved)


def _ns_mod(name, **attrs):
    m = _fake_module(name)
    m.__dict__.update(attrs)
    return m


def _ok_task_mods(*, disabled=None, revived=None, base_ww=None, farm_echo=None, daily=None,
                  tacet=None, forgery=None, simulation=None, nest=None, hwnd=None, start_ctrl=None):
    disabled = disabled or type("TaskDisabledException", (Exception,), {})
    revived = revived or type("CharRevivedException", (Exception,), {})
    logger = types.SimpleNamespace(get_logger=lambda _n: types.SimpleNamespace(
        info=lambda *a, **k: None, error=lambda *a, **k: None))
    mods = {
        "ok": _ns_mod("ok", TaskDisabledException=disabled, Logger=logger,
                      og=types.SimpleNamespace(executor=types.SimpleNamespace(onetime_tasks=[]))),
        "src": _fake_module("src"),
        "src.task": _fake_module("src.task"),
        "src.task.BaseCombatTask": _ns_mod("src.task.BaseCombatTask", CharRevivedException=revived),
        "src.task.BaseWWTask": _ns_mod("src.task.BaseWWTask", BaseWWTask=base_ww or _AnyMeta("BaseWWTask", (), {})),
        "src.task.FarmEchoTask": _ns_mod("src.task.FarmEchoTask", FarmEchoTask=farm_echo or _AnyMeta("FarmEchoTask", (), {})),
        "src.task.DailyTask": _ns_mod("src.task.DailyTask", DailyTask=daily or _AnyMeta("DailyTask", (), {})),
        "src.task.TacetTask": _ns_mod("src.task.TacetTask", TacetTask=tacet or _AnyMeta("TacetTask", (), {})),
        "src.task.ForgeryTask": _ns_mod("src.task.ForgeryTask", ForgeryTask=forgery or _AnyMeta("ForgeryTask", (), {})),
        "src.task.SimulationTask": _ns_mod("src.task.SimulationTask", SimulationTask=simulation or _AnyMeta("SimulationTask", (), {})),
    }
    if nest is not None:
        mods["src.task.NightmareNestTask"] = nest if isinstance(nest, types.ModuleType) else _ns_mod(
            "src.task.NightmareNestTask", NightmareNestTask=nest,
            NestTarget=lambda b, k: types.SimpleNamespace(box=b, cache_key=k))
    if start_ctrl is not None:
        mods["ok.core"] = _fake_module("ok.core")
        mods["ok.core.start_controller"] = _ns_mod("ok.core.start_controller", StartController=start_ctrl)
    if hwnd is not None:
        mods["ok.device"] = _fake_module("ok.device")
        mods["ok.device.capture_methods"] = _fake_module("ok.device.capture_methods")
        mods["ok.device.capture_methods.hwnd_window"] = _ns_mod("ok.device.capture_methods.hwnd_window", HwndWindow=hwnd)
    return mods, disabled, revived


def _nest_class(text):
    """Load upstream NightmareNestTask from real file so inspect.getsource works (shared with wave2 tests)."""
    ok = types.ModuleType("ok")
    ok.Logger = types.SimpleNamespace(get_logger=lambda _n: types.SimpleNamespace(info=lambda *a: None))
    ok.run_task = lambda *a, **kw: None
    combat = types.ModuleType("src.task.BaseCombatTask")
    combat.BaseCombatTask = type("BaseCombatTask", (), {
        m: (lambda self, *a, **k: None) for m in ("ocr", "width_of_screen", "sleep", "log_info", "log_error")})
    combat.CharRevivedException = type("CharRevivedException", (Exception,), {})
    onetime = types.ModuleType("src.task.WWOneTimeTask")
    onetime.WWOneTimeTask = WWOneTimeTask
    sys.modules.update({"ok": ok, "cv2": types.ModuleType("cv2"), "config": types.SimpleNamespace(config={}),
                        "src": _fake_module("src"), "src.task": _fake_module("src.task"),
                        "src.task.BaseCombatTask": combat, "src.task.WWOneTimeTask": onetime})
    path = tmpdir() / "NightmareNestTask.py"
    path.write_text(text, encoding="utf-8")
    mod = types.ModuleType("src.task.NightmareNestTask")
    mod.__file__ = str(path)
    exec(compile(text, str(path), "exec"), mod.__dict__)
    sys.modules["src.task.NightmareNestTask"] = mod
    return mod.NightmareNestTask


def _raises(exc, fn, *a, **kw):
    try:
        fn(*a, **kw)
    except exc:
        return True
    return False


def _caught(exc, fn, *a, default=None, **kw):
    try:
        fn(*a, **kw)
    except exc as e:
        return e
    return default


class _patched:
    def __init__(self, obj, **attrs):
        self.obj, self.attrs = obj, attrs

    def __enter__(self):
        self.old = {k: getattr(self.obj, k) for k in self.attrs}
        for k, v in self.attrs.items():
            setattr(self.obj, k, v)
        return self.obj

    def __exit__(self, *exc):
        for k, v in self.old.items():
            setattr(self.obj, k, v)


def _mk_upstream_tree(overrides=None, raw=None, *, crlf_nest=False):
    from ark_relay.features import okww_overlay as ov
    base_ww, farm, nest = (_upstream("v3.7.14-beta.2", n) for n in ("BaseWWTask", "FarmEchoTask", "NightmareNestTask"))
    daily = _upstream("v3.8.18", "DailyTask")
    root = tmpdir("okww-src-")
    src = root.joinpath(*ov._SRC, "task")
    src.mkdir(parents=True)
    files = {"BaseWWTask.py": base_ww, "FarmEchoTask.py": farm, "DailyTask.py": daily, "NightmareNestTask.py": nest}
    files.update(overrides or {})
    for name, content in files.items():
        if content is None:
            continue
        if crlf_nest and name == "NightmareNestTask.py":
            (src / name).write_bytes(content.replace("\n", "\r\n").encode("utf-8"))
        else:
            (src / name).write_text(content, encoding="utf-8")
    for name, data in (raw or {}).items():
        (src / name).write_bytes(data)
    return root


# =============================================================================
# 1. Process probes, quiesce order, plan bits, i18n normalization, landed check
# =============================================================================

def _part_process_plan_i18n():
    """OK-WW alive cache, python filter, quiesce order, plan bits, i18n catalogs, okww-landed."""
    from ark_relay.core import config, plan, winproc
    from ark_relay.features import okww_overlay, outcome, phone, preupdate as P, redbutton, snapshot

    # --- alive cache ---
    CACHE, TTL = snapshot._okww_alive, snapshot.OKWW_ALIVE_TTL
    asked = []
    class _Pub:
        last_error = ""
        _publish_lock = threading.RLock()
        quota = types.SimpleNamespace(total=lambda: 0)
        def publish(self, _p):
            return True
    cfg = types.SimpleNamespace(automas_dir=str(tmpdir()), maaend_dir=str(tmpdir()),
                                okww_dir=str(tmpdir()), state_dir=str(tmpdir()))
    saved_cache = dict(CACHE)
    try:
        with _patched(redbutton, _okww_python_alive=lambda: (asked.append(1), True)[1]), \
                _patched(subprocess, run=lambda *a, **k: types.SimpleNamespace(stdout="", stderr="", returncode=0)):
            CACHE.update(at=None, alive=None)
            a, b = snapshot.read_runtime(), snapshot.read_runtime()
            check("30s cache queries once", (len(asked), a["程序"].get("ok-ww"), b["程序"].get("ok-ww")), (1, True, True))
            asked.clear()
            CACHE["at"] = (CACHE["at"] or 0.0) - TTL - 1
            ok, payload, _ = phone.send_state(_Pub(), cfg, "停止前")
            check("stop push skips query & uses cached", (ok, len(asked), "ok-ww" in (payload.get("run") or {}).get("在跑的", [])), (True, 0, True))
            CACHE.update(at=None, alive=None)
            phone.send_state(_Pub(), cfg, "关机前")
            with snapshot.no_process_query():
                check("never queried -> 没查", (len(asked), snapshot.read_runtime().get("OK-WW python")), (0, "没查"))
            phone.send_state(_Pub(), cfg, "刷新")
            check("normal refresh queries", len(asked), 1)
    finally:
        CACHE.clear()
        CACHE.update(saved_cache)

    # --- python filter & pids ---
    for cmd, want in (
        (r'"D:\ark\okww\data\apps\ok-ww\python\pythonw.exe" D:\ark\okww\data\apps\ok-ww\working\main.py -t 2 -e', True),
        (r'"D:\ark\okww\data\apps\ok-ww\python\python.exe" -m ok run_task FarmEchoTask -e', True),
        (r'"C:\Python314\python.exe" C:\ark\scripts\dispatch_guard.py start OK-WW', False),
        (r'"C:\Python314\python.exe" C:\tools\note.py ok-ww', False),
        (r'"C:\ark-relay\python\pythonservice.exe" C:\ark-relay\service.py', False),
    ):
        check(f"_is_okww_python({cmd[:28]})", P._is_okww_python(cmd), want)
    estop = (Path(__file__).resolve().parents[2] / "scripts" / "mac" / "estop.sh").read_text(encoding="utf-8")
    check("estop python filter", re.findall(r'CommandLine -like "([^"]*)"', estop), [r"*\ok-ww\*"])
    for ans, want in (
        ((winproc.ProcState.GONE, []), []),
        ((winproc.ProcState.ALIVE, [winproc.ProcInfo(4242, "pythonw.exe", "", (), 1.0)]), [4242]),
        ((winproc.ProcState.ALIVE, [winproc.ProcInfo(1, "pythonw.exe", "", (), 1.0),
                                    winproc.ProcInfo(2, "python.exe", "", (), 1.0)]), [1, 2]),
        ((winproc.ProcState.UNKNOWN, []), None),
    ):
        with _patched(winproc, find_by_name=lambda names, *, cmdline_sub=None, exe_under=None, a=ans: a):
            check(f"okww_python_pids -> {want}", P.okww_python_pids(), want)

    # --- quiesce order & launcher filter ---
    events = []
    okww_p = winproc.ProcInfo(7001, "pythonw.exe", "", (r"D:\ark\okww\data\apps\ok-ww\python\pythonw.exe",), 1.0)
    launchers = [
        winproc.ProcInfo(4242, "launcher.exe", r"D:\Wuthering Waves\launcher.exe", (), 1.0),
        winproc.ProcInfo(5151, "launcher.exe", r"C:\Program Files\Other Game\launcher.exe", (), 1.0),
    ]
    def _ff(names, *, cmdline_sub=None, exe_under=None):
        nt = tuple(names)
        events.append(("find", nt, cmdline_sub))
        if cmdline_sub == P._OKWW_PY_SUB:
            return winproc.ProcState.ALIVE, [okww_p]
        if "launcher.exe" in nt:
            return winproc.ProcState.ALIVE, launchers
        return winproc.ProcState.GONE, []
    with _patched(winproc, find_by_name=_ff,
                  terminate_pid=lambda pid, *, expected_name=None, tree=False, timeout=10.0: (events.append(("pid", pid, timeout)), (True, ""))[1],
                  terminate_by_name=lambda names, *, tree=False, timeout=10.0: (events.append(("name", tuple(names))), (True, ""))[1]):
        P._okww_quiesce(sleep=lambda _s: None)
    s_i = next(i for i, e in enumerate(events) if e[0] == "pid" and e[1] == 7001)
    g_i = next(i for i, e in enumerate(events) if e[0] == "name" and "Client-Win64-Shipping.exe" in e[1])
    k_names = {n for e in events if e[0] == "name" for n in e[1]}
    k_pids = [e[1] for e in events if e[0] == "pid"]
    check("script killed before game & all game procs included",
          (s_i < g_i, all(x in k_names for x in ("ok-ww.exe", "Wuthering Waves.exe", "Client-Win64-Shipping.exe", "KRSDKExternal.exe")),
           4242 in k_pids, 5151 not in k_pids, "launcher.exe" not in k_names),
          (True, True, True, True, True))
    check("launcher path matcher",
          (P._is_wuwa_launcher("d:/wuthering waves/LAUNCHER.EXE"), P._is_wuwa_launcher(r"D:\Wuthering Waves Game\launcher.exe")),
          (True, False))
    with _patched(winproc, find_by_name=lambda *a, **k: (winproc.ProcState.UNKNOWN, [])):
        check("UNKNOWN stops nothing", P._stop_wuwa_launcher(), [])
    timeouts = []
    with _patched(winproc, find_by_name=_ff, terminate_by_name=lambda *a, **k: (True, ""),
                  terminate_pid=lambda pid, *, expected_name=None, tree=False, timeout=10.0: (timeouts.append(timeout), (True, ""))[1]):
        P._okww_quiesce(sleep=lambda _s: None, left=lambda: 3.0)
        t_budget = list(timeouts)
        timeouts.clear()
        P._okww_quiesce(sleep=lambda _s: None)
    check("quiesce budget reaches terminate_pid", (t_budget, timeouts), ([3.0, 3.0], [float(P.TASKKILL_GUARD_S)] * 2))

    # --- plan bits ---
    os.environ["ARK_STATE_DIR"] = str(tmpdir())
    os.environ.pop("ARK_OKWW_DIR", None)
    def _am(daily, *, farm=None, quick=None):
        root = tmpdir()
        d = root / "data" / "okww-sid" / "Default" / "ConfigFile"
        d.mkdir(parents=True)
        (d / "DailyTask.json").write_text(json.dumps(daily), encoding="utf-8")
        if farm is not None:
            (d / "FarmEchoTask.json").write_text(json.dumps(farm), encoding="utf-8")
        if quick is not None:
            (root / "config").mkdir()
            (root / "config" / "scripts.yaml").write_text(
                "order:\n  - uid: s9\n    type: OkwwConfig\ndata:\n  s9:\n    Info:\n      Name: OK-WW\n"
                "    UserData:\n      order:\n        - uid: u1\n          type: OkwwUserConfig\n"
                "      data:\n        u1:\n          Info:\n            IfQuickConfig: true\n          Task:\n"
                + "".join(f"            {k}: {json.dumps(v, ensure_ascii=False)}\n" for k, v in quick.items()),
                encoding="utf-8",
            )
        return root, d
    check("plan empty dirs", (plan._okww_plan_bits(None), plan._okww_plan_bits(tmpdir())), ([], []))
    r1, _ = _am({"Which to Farm": "Simulation Challenge", "Material Selection": "Shell Credit",
                 "Additional Tasks to Run After Daily Task": ["Auto Farm all Nightmare Nest"]})
    bits = plan._okww_plan_bits(r1)
    check("plan master bits", (bits[0], any("全部点位，刷到打满" in b for b in bits), any(b.startswith("附加") for b in bits)),
          ("体力刷 模拟领域·贝币", True, False))
    r2, _ = _am({"Which to Farm": "Simulation Challenge", "Material Selection": "Shell Credit",
                 "Additional Tasks to Run After Daily Task": []},
                quick={"WhichToFarm": "Simulation Challenge", "MaterialSelection": "Weapon EXP",
                       "WhichTacetSuppressionToFarm": 1, "WhichForgeryChallengeToFarm": 1,
                       "FarmNightmareNestForDailyEcho": False, "AdditionalTasks": []})
    check("quick config overrides master", plan._okww_plan_bits(r2)[0], "体力刷 模拟领域·武器经验")
    _, d1 = _am({}, farm={"Teleport to Boss": "Weekly Challenge", "Boss Level": "90", "Which Weekly Boss to Teleport": 2})
    with mock.patch.object(plan, "_weekly_boss_state", lambda: (False, "")):
        check("plan weekly not done", plan._okww_extra_bit(d1, ["Teleport and Farm 4C Echo"], {}),
              "附加 周本 战歌重奏第 2 个（90 级），明天会打")
    with mock.patch.object(plan, "_weekly_boss_state", lambda: (True, "鸣式·利维亚坦")):
        check("plan weekly full", plan._okww_extra_bit(d1, ["Teleport and Farm 4C Echo"], {}),
              "附加 周本 鸣式·利维亚坦（90 级），本周已打满，明天不打")
    _, d2 = _am({}, farm={"Teleport to Boss": "Normal"})
    check("plan extra formats", (
        plan._okww_extra_bit(d2, ["Teleport and Farm 4C Echo"], {"Teleport and Farm 4C Echo": "传送刷4C声骸"}),
        plan._okww_extra_bit(d2, ["A", "B", "C"], {}),
        plan._okww_extra_bit(d2, ["Auto Farm all Nightmare Nest"], {}),
        plan._okww_extra_bit(d2, [], {}),
    ), ("附加 传送刷4C声骸", "附加 A、B 等 3 项", "", ""))

    # --- i18n catalogs ---
    PO = (
        'msgid ""\nmsgstr ""\n"Language: zh_CN\\n"\n\n'
        'msgid "Daily Task Completed"\nmsgstr "每日任务已完成"\n\n'
        'msgid "enter combat "\nmsgstr "进入战斗，控物状态："\n\n'
        'msgid ""\n"teleport_to_boss "\n"prepared as {}"\nmsgstr "首领传送准备结果：{}"\n\n'
        'msgid "found {name} at {pos}"\nmsgstr "在{pos}找到{name}"\n\n'
        'msgid "skip %s of %s"\nmsgstr "跳过%s/%s"\n\n'
        'msgid "Start"\nmsgstr "开始"\n\nmsgid "Begin"\nmsgstr "开始"\n\n'
        'msgid "quote \\"x\\""\nmsgstr "引号「\\"x\\"」"\n\n'
        '#~ msgid "Old"\n#~ msgstr "旧"\n\n'
        'msgid "one"\nmsgid_plural "{} apples"\nmsgstr[0] "{}个"\n\nmsgid "Empty"\nmsgstr ""\n'
    )
    TS = ('<?xml version="1.0" encoding="utf-8"?><TS version="2.1" language="zh_CN"><context><name>app</name>'
          '<message><source>Selected capture method is not supported by the game or your system!</source>'
          '<translation>当前游戏或模拟器不支持选择的截图方式!</translation></message>'
          '<message><source>Game window is not connected, %1</source><translation>游戏窗口未连接，%1</translation></message>'
          '<message><source>Half</source><translation type="unfinished">半</translation></message></context></TS>')
    pairs = dict(outcome.po_pairs(PO))
    check("po parser", (pairs.get("teleport_to_boss prepared as {}"), pairs.get('quote "x"'),
                        "Old" in pairs, "one" in pairs, "Empty" in pairs, "" in pairs),
          ("首领传送准备结果：{}", '引号「"x"」', False, False, False, False))
    check("ts parser", (dict(outcome.ts_pairs(TS)).get("Selected capture method is not supported by the game or your system!"),
                        "Half" in dict(outcome.ts_pairs(TS)), outcome.ts_pairs("<TS><message>")),
          ("当前游戏或模拟器不支持选择的截图方式!", False, []))
    tmp_i = tmpdir("i18n-")
    def _r(po_t=None, ts_t=None, name="r"):
        rt = tmp_i / name
        rt.mkdir(parents=True, exist_ok=True)
        if po_t is not None:
            (rt / outcome.PO_REL).parent.mkdir(parents=True, exist_ok=True)
            (rt / outcome.PO_REL).write_text(po_t, encoding="utf-8")
        if ts_t is not None:
            (rt / outcome.TS_REL).parent.mkdir(parents=True, exist_ok=True)
            (rt / outcome.TS_REL).write_text(ts_t, encoding="utf-8")
        return rt
    t = outcome.tables(_r(PO, TS, "s"))
    check("table lookup modes", (
        t.message("每日任务已完成"), t.message("进入战斗，控物状态：True"), t.message("首领传送准备结果：True"),
        t.message("在(10, 20)找到残象"), t.message("跳过3/5"), t.message("游戏窗口未连接，请重开"),
        t.message("开始"), t.message("指定点位都已打满，跳过"),
    ), ("Daily Task Completed", "enter combat True", "teleport_to_boss prepared as True",
        "found 残象 at (10, 20)", "skip 3 of 5", "Game window is not connected, 请重开", None, None))
    ln = lambda msg, who="NightmareNestTask", lv="INFO": f"2026-11-05 09:21:32,123 {lv} TaskExecutor {who}:{msg}"
    ours = "\n".join([ln("nightmare nest: 只刷 ['落渊南丘']"), ln("每日任务已完成还有别的字")]) + "\n"
    R = tmp_i / "s"
    eng = ln("Daily Task Completed", "DailyTask") + "\n"
    mixed = ln("每日任务已完成", "DailyTask") + "\r\n" + ln("指定点位都已打满，跳过") + "\n"
    check("normalize whole messages & CRLF", (
        outcome.normalize(ours, R) == ours, outcome.normalize(eng, R) is eng,
        outcome.normalize(mixed, R) == ln("Daily Task Completed", "DailyTask") + "\r\n" + ln("指定点位都已打满，跳过") + "\n",
        outcome.normalize("每日任务已完成\n", R) == "每日任务已完成\n",
        outcome.normalize(mixed, tmp_i / "missing") == mixed,
    ), (True, True, True, True, True))
    real = tmp_i / "real"
    (real / outcome.PO_REL).parent.mkdir(parents=True)
    (real / outcome.TS_REL).parent.mkdir(parents=True)
    shutil.copy(fx_dir(Path(__file__), "fixtures") / "okww-i18n" / "ok-v3.7.19.po", real / outcome.PO_REL)
    shutil.copy(fx_dir(Path(__file__), "fixtures") / "okww-i18n" / "okscript-3.0.3-zh_CN.ts", real / outcome.TS_REL)
    check("real catalogs & single TS_REL", (
        len(outcome.tables(real).exact) > 1000,
        outcome.TS_REL.as_posix() == "data/apps/ok-ww/working/ok/ui/qt/i18n/zh_CN.ts",
        not hasattr(outcome, "TS_WORK_REL"),
        outcome.normalize(ln("当前游戏或模拟器不支持选择的截图方式!", "start_controller", "ERROR"), real)
        == ln("Selected capture method is not supported by the game or your system!", "start_controller", "ERROR"),
        outcome.normalize(ln("战斗中已吸收声骸，跳过搜索。"), real) == ln("Captured echo during combat, skipping search."),
    ), (True, True, True, True, True))
    os.environ["ARK_OKWW_DIR"] = str(real)
    check("normalize_okww_log catalog + hand fallback", (
        outcome.normalize_okww_log(ln("战斗中已吸收声骸，跳过搜索。")),
        outcome.normalize_okww_log(ln("等待游戏启动错误", "ok", "ERROR")),
    ), (ln("Captured echo during combat, skipping search."), ln("waiting for game to start error", "ok", "ERROR")))
    os.environ["ARK_OKWW_DIR"] = str(tmp_i / "none")
    check("no catalog hand fallback", outcome.normalize_okww_log(ln("战斗中已吸收声骸")), ln("Captured echo during combat"))
    R2 = _r('msgid "A1"\nmsgstr "一"\n', None, "chg")
    check("catalog reload on mtime", outcome.tables(R2).message("一"), "A1")
    (R2 / outcome.PO_REL).write_text('msgid "A2"\nmsgstr "一"\n', encoding="utf-8")
    os.utime(R2 / outcome.PO_REL, (time.time() + 5, time.time() + 5))
    check("catalog reloaded", outcome.tables(R2).message("一"), "A2")

    # --- scripts/windows/okww-landed.py ---
    script = Path(__file__).resolve().parents[2] / "scripts" / "windows" / "okww-landed.py"
    src = script.read_text(encoding="utf-8")
    tree = ast.parse(src)
    wanted = {"UPSTREAM_TASKS", "upstream_untouched", "overlay_problems"}
    nodes = [n for n in tree.body
             if (isinstance(n, ast.FunctionDef) and n.name in wanted)
             or (isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id in wanted for t in n.targets))]
    lns = {}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(script), "exec"), lns)
    good = {"applied": ["DailyTask.run"], "skipped": [], "error": None}
    check("okww-landed helpers & rules", (
        lns["UPSTREAM_TASKS"], lns["upstream_untouched"](0), lns["upstream_untouched"](1),
        lns["overlay_problems"]("X", "X", good),
        [len(lns["overlay_problems"](h, "X", r)) for h, r in (
            (None, good), ("old", good), ("X", {}), ("X", dict(good, error="e")),
            ("X", dict(good, skipped=[{"what": "x"}])), ("X", dict(good, applied=[])))],
        "no-stamina-farm.flag" in src,
        f'NO_STAMINA_FLAG = r"{config.NO_STAMINA_FARM_FLAG}"' in okww_overlay.source_text(),
    ), (("FarmEchoTask.py", "DailyTask.py", "NightmareNestTask.py"), True, False, [], [1] * 6, False, True))


# =============================================================================
# 2. Error attribution, exit races, screen dump stripping, #213 unwrapping
# =============================================================================

def _part_errors_and_exit_parsing():
    """OK-WW error extraction, kicked-off window, exit race, restart dialog, #213 traceback unwrapping."""
    from ark_relay.core import collector, texts
    from ark_relay.features import errwatch, okww_overlay, outcome as co

    # --- kicked-off attribution within KICKED_WINDOW_S ---
    KICK_RUN = (
        "2026-11-20 11:03:44,828 ERROR TaskExecutor DailyTask:补刷体力出错，照常领日常奖励:  Traceback (most recent call last):\n"
        "ok.task.exceptions.WaitFailedException\n{kicked}"
        "2026-11-20 11:03:45,359 INFO TaskExecutor DailyTask:info_set current task claim daily\n"
        "2026-11-20 11:03:57,492 INFO TaskExecutor DailyTask:info_set 错误 can't find gray_book_boss, make sure f2 is the hotkey for book\n"
        "2026-11-20 11:03:57,496 ERROR TaskExecutor TaskExecutor:📅 Daily Task exception stopped Traceback (most recent call last):\n"
        "Exception: can't find gray_book_boss, make sure f2 is the hotkey for book\n"
    )
    KLINE = f"2026-11-20 11:03:44,900 INFO TaskExecutor DailyTask:{co.KICKED_LINE}补刷体力出错时，屏幕上是「账号在别处登录」\n"
    KEYS = "日常清单：按 F2 打不开图鉴——先核对键位是不是游戏默认"
    check("kicked vs key-binding", (
        co._okww_error(KICK_RUN.format(kicked="")),
        co._okww_error(KICK_RUN.format(kicked=KLINE)),
        f'KICKED_LINE = "{co.KICKED_LINE}"' in okww_overlay.source_text(),
        texts.plain(co.KICKED_SAY),
    ), (KEYS, "日常清单：这个号在别处登录了，游戏被顶下线", True, []))
    FARM = "2026-11-20 11:00:53,549 INFO TaskExecutor DailyTask:上游这趟不刷体力（已用 180/180，活跃度满 True），按「刷到空」把剩下的体力刷掉\n"
    check("kicked in no_farm_reason", (
        co._no_farm_reason(FARM + KICK_RUN.format(kicked=KLINE)),
        co._no_farm_reason(FARM + KICK_RUN.format(kicked="")).startswith("上游这趟不刷体力（已用 180/180，活跃度满 True），中继按「刷到空」补刷时出错："),
    ), ("上游这趟不刷体力（已用 180/180，活跃度满 True），中继按「刷到空」补刷时这个号在别处登录了，游戏被顶下线", True))
    BOOK_ERR = ("{ts} INFO TaskExecutor DailyTask:info_set current task claim daily\n"
                "{ts} INFO TaskExecutor DailyTask:info_set 错误 can't find gray_book_boss, make sure f2 is the hotkey for book\n")
    OLD_KICK = f"2026-11-20 09:03:00,000 INFO TaskExecutor DailyTask:{co.KICKED_LINE}屏幕上读到：账号在别处登录\n"
    for text, want in (
        (OLD_KICK + "2026-11-20 09:10:00,000 INFO TaskExecutor DailyTask:Daily Task Completed\n"
         + "2026-11-20 15:00:00,000 INFO MainThread ok:pyappify app_version:v3.8.5\n"
         + BOOK_ERR.format(ts="2026-11-20 15:05:00,000"), KEYS),
        (KLINE + "2026-11-20 11:05:55,828 INFO MainThread ok:pyappify app_version:v3.8.5\n"
         + BOOK_ERR.format(ts="2026-11-20 11:06:30,000"), KEYS),
        (OLD_KICK + BOOK_ERR.format(ts="2026-11-20 09:13:00,000"), KEYS),
        (OLD_KICK + BOOK_ERR.format(ts="2026-11-20 09:03:13,000"), "日常清单：" + co.KICKED_SAY),
    ):
        check("kicked window", co._okww_error(text), want)
    check("kick after error ignored", co._kicked_before(BOOK_ERR.format(ts="2026-11-20 09:02:00,000") + OLD_KICK, 0), False)

    # --- event grouping, wait_before, no_challenge window, replay logs ---
    real0901 = (fx_dir(Path(__file__), "replay") / "2026-09-01" / "wuwa" / "OK-WW-06-35-43.log").read_text(encoding="utf-8", errors="replace")
    real0921 = (fx_dir(Path(__file__), "fixtures") / "m6-okww" / "0921-weekly.log").read_text(encoding="utf-8")
    e0901, e0921 = co._okww_error(real0901), co._okww_error(real0921)
    check("real replay logs", (
        e0901.startswith("周本：") and "等一个画面没等到" in e0901 and "10 秒" in e0901,
        e0921.endswith("（等了 10 秒）") and "选了等级后没等到「开启挑战」" in e0921,
    ), (True, True))
    STACK = "".join(f'  File "x{i}.py", line {i}, in f\n    g()\n' for i in range(600))
    head = lambda ts, who, msg: f"2026-09-01 {ts} ERROR TaskExecutor {who}:{msg} Traceback (most recent call last):\n"
    grouped = ("2026-09-01 10:50:13,335 INFO TaskExecutor TaskExecutor:wait_until timeout <f> 10 seconds\n"
               + head("10:50:13,348", "FarmEchoTask", "farm 4c error, try handle monthly card") + STACK + "ok.task.exceptions.WaitFailedException\n\n"
               + head("10:50:15,017", "TaskExecutor", "📅 Daily Task exception stopped") + STACK + "ok.task.exceptions.WaitFailedException\n")
    two = (head("10:40:00,000", "NightmareNestTask", "NightmareNestTask Failed") + "ok.task.exceptions.TaskDisabledException\n\n"
           + head("10:45:00,000", "TaskExecutor", "📅 Daily Task exception stopped") + "ok.task.exceptions.WaitFailedException\n")
    far_wait = "2026-09-01 10:50:13,335 INFO TaskExecutor TaskExecutor:wait_until timeout <f> 10 seconds\n" + STACK[:5000] + "\n" + head("10:50:13,900", "FarmEchoTask", "farm 4c error")
    stale_wait = "2026-09-01 10:49:00,000 INFO TaskExecutor TaskExecutor:wait_until timeout <f> 7 seconds\n" + head("10:50:13,900", "FarmEchoTask", "farm 4c error")
    NO_BTN = "2026-09-21 10:20:58,624 INFO TaskExecutor FarmEchoTask:找不到开启挑战，整屏读到: [失坠困咎之庭_1.00]\n"
    TAIL = "    raise RuntimeError('Teleport to boss failed') from e\nRuntimeError: Teleport to boss failed\n"
    check("grouping, wait_before, no_challenge window", (
        co._okww_error(grouped).startswith("周本："),
        [m.group(1) for m in co._last_event(two, list(co._OKWW_TB_HEAD.finditer(two)))],
        co._wait_before(far_wait, far_wait.rindex(" ERROR")),
        co._wait_before(stale_wait, stale_wait.rindex(" ERROR")),
        "选了等级后没等到「开启挑战」" in co._okww_error(NO_BTN + STACK[:5500] + "\n2026-09-21 10:20:58,644 ERROR TaskExecutor FarmEchoTask:farm 4c error Traceback (most recent call last):\n" + TAIL),
        "选了等级后没等到「开启挑战」" in co._okww_error(NO_BTN.replace("10:20:58,624", "10:19:50,000") + "2026-09-21 10:20:58,644 ERROR TaskExecutor FarmEchoTask:farm 4c error Traceback (most recent call last):\n" + TAIL),
    ), (True, ["TaskExecutor"], "10", "", True, False))
    REDEEM_LOG = (
        "2026-12-12 09:21:18,141 INFO TaskExecutor TaskExecutor:wait_until timeout <function RedeemCodeTask.redeem> 5 seconds\n"
        "2026-12-12 09:21:18,180 ERROR TaskExecutor RedeemCodeTask:Code redemption failed Traceback (most recent call last):\n"
        "  File \"src/task/RedeemCodeTask.py\", line 119, in redeem\n"
        "    raise Exception(self.tr('Redemption code dialog did not open'))\n"
        "Exception: Redemption code dialog did not open\n"
    )
    co._OKWW_UNTRANSLATED.clear()
    class _WarnGrab(logging.Handler):
        def __init__(self):
            super().__init__(logging.WARNING)
            self.msgs = []
        def emit(self, r):
            self.msgs.append(r.getMessage())
    redeem_warns = _WarnGrab()
    co._log_collector_okww.addHandler(redeem_warns)
    try:
        redeem_zh = co._okww_error(REDEEM_LOG)
    finally:
        co._log_collector_okww.removeHandler(redeem_warns)
    check("RedeemCodeTask translated with 0 collector warnings", (
        redeem_zh, texts.plain(redeem_zh), redeem_warns.msgs,
    ), ("兑换码：点完兑换按钮没等到输入框弹出来（等了 5 秒）", [], []))

    # RedeemCodeTask.redeem overlay guard: dismiss lingering popup via OCR, fallback y=0.7130, retry dialog_not_open once
    ns_rd = _overlay_ns({"__name__": "ark_overrides_redeem_test"})
    class _Box:
        def __init__(self, x, y):
            self._p = (x, y)
        def center(self):
            return self._p
    class _FakeRedeemTask:
        width, height = 1920, 1080
        def __init__(self):
            self.dlg, self.row, self.clicks, self.keys, self.logs, self.calls, self.ys = (
                [(False, True), (False, False), (False, False), (False, False), (False, True), (False, False)],
                [None, None, None, None, None, None], [], [], [], 0, [],
            )
        def tr(self, s): return s
        def log_info(self, s): self.logs.append(s)
        def sleep(self, s): pass
        def send_key(self, k, **kw): self.keys.append(k)
        def click(self, x, y, **kw): self.clicks.append((round(x, 4), round(y, 4)))
        def ocr(self, *a, **kw): return [_Box(1248, 678)]
        def dialog_buttons(self): return self.dlg.pop(0) if self.dlg else (False, False)
        def find_redeem_row(self): return self.row.pop(0) if self.row else None
        def find_redeem_button_y(self): return 0.7407
        def redeem(self, code):
            self.calls += 1
            self.ys.append(round(self.find_redeem_button_y(), 4))
            if self.calls == 1:
                raise Exception("Redemption code dialog did not open")
            return "success"
    fake_mod = types.ModuleType("src.task.RedeemCodeTask")
    fake_mod.RedeemCodeTask = _FakeRedeemTask
    fake_src, fake_task = types.ModuleType("src"), types.ModuleType("src.task")
    fake_src.task, fake_task.RedeemCodeTask = fake_task, fake_mod
    saved_mods = {k: sys.modules.get(k) for k in ("src", "src.task", "src.task.RedeemCodeTask")}
    sys.modules.update({"src": fake_src, "src.task": fake_task, "src.task.RedeemCodeTask": fake_mod})
    try:
        ns_rd["_applied"].clear(); ns_rd["_skipped"].clear()
        ns_rd["_install_redeem_code_guard"]()
        ft = _FakeRedeemTask()
        got_rd = ft.redeem("CHAPTEROFTHEYEAR")
    finally:
        for k, v in saved_mods.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v
    check("RedeemCodeTask overlay dismiss, fallback y=0.7130 & retry", (
        "RedeemCodeTask.redeem" in ns_rd["_applied"], ns_rd["_skipped"], got_rd, ft.calls, ft.ys,
        (0.65, 0.6278) in ft.clicks, "find_redeem_button_y" not in ft.__dict__,
    ), (True, [], "success", 2, [0.713, 0.713], True, True))

    # --- unreachable vs mid-run, ArkStopped, battle pass, screen dump stripping ---
    d = tmpdir("err-")
    TODAY = ("2026-09-07 09:20:14,057 ERROR ok.core.start_controller start_controller:waiting for game to start error 鸣潮 is not connected\n"
             "2026-09-07 09:20:29,575 INFO ok.core.start_controller start_controller:check_device_error: capturing frame (1920, 1080)\n"
             "2026-09-07 10:00:43,326 INFO TaskExecutor TaskExecutor:wait_until timeout <f> 10 seconds\n"
             "2026-09-07 10:00:43,366 ERROR TaskExecutor FarmEchoTask:farm 4c error, try handle monthly card Traceback (most recent call last):\n"
             "ok.task.exceptions.WaitFailedException\n")
    STUCK = "2026-09-02 09:18:58,791 ERROR ok.core.start_controller start_controller:waiting for game to start error 鸣潮 is not connected\n"
    (d / "today.log").write_text(TODAY, encoding="utf-8")
    (d / "stuck.log").write_text(STUCK, encoding="utf-8")
    t_p, s_p = collector.parse_okww_log(d / "today.log"), collector.parse_okww_log(d / "stuck.log")
    check("unreachable vs mid-run", (t_p.get("okww_unreachable"), t_p.get("okww_error"), s_p.get("okww_unreachable"), s_p.get("okww_error")),
          (None, "周本：等一个画面没等到（等了 10 秒）", True, None))
    h = d / "2026-09-07" / "wuwa"; h.mkdir(parents=True)
    (h / "OK-WW-05-19-17.json").write_text(json.dumps({"general_result": "OK-WW 流程产生错误，请检查游戏状态"}), encoding="utf-8")
    (h / "OK-WW-05-19-17.log").write_text(TODAY, encoding="utf-8")
    rec = collector.parse_record(h / "OK-WW-05-19-17.json", d)
    check("parse_record replaces generic fail", (rec.ok, rec.failed_tasks), (False, ["周本：等一个画面没等到（等了 10 秒）"]))
    check("ArkStopped, battle pass, zh_CN, garden->farm", (
        co._okww_say("FarmEchoTask", "这一趟按失败结束：周本：波片不够", "ArkStopped"),
        co._okww_say("DailyTask", "can not battle pass, maybe ended", ""),
        co._okww_say("BaseCombatTask", "combat check not in combat", ""),
        co._okww_say("TaskExecutor", "请在大世界并在队伍中开始!", ""),
        "日常清单整个停了" in co._okww_say("TaskExecutor", "📅 Daily Task exception stopped", "Exception"),
        co._okww_error(
            "2026-10-12 11:45:02,507 ERROR TaskExecutor FarmEchoTask:这一趟按失败结束：周本领奖：没等到结算页。整屏读到 [0_1.00] Traceback (most recent call last):\nark_relay.ArkStopped\n"
        ),
        co.without_screen_dump("周本：没进本"),
    ), ("周本：波片不够", f"日常清单：{texts.OKWW_BATTLE_PASS_UNCLAIMED}", "战斗：没有进入战斗",
        "任务执行：开跑时游戏不在大世界、或者没有出战队伍，OK-WW 不肯开工", True,
        "周本领奖：没等到结算页", "周本：没进本"))

    # --- exit race (JSON + DB + refresh_raw) ---
    er = tmpdir("race-")
    ed = er / "2026-09-06" / "wuwa"; ed.mkdir(parents=True)
    (ed / "OK-WW-05-20-17.json").write_text(json.dumps({"general_result": "OK-WW 在完成任务前退出"}, ensure_ascii=False), encoding="utf-8")
    (ed / "OK-WW-05-20-17.log").write_text("2026-09-06 09:36:18,776 INFO TaskExecutor DailyTask:Daily Task Completed\n", encoding="utf-8")
    (ed / "OK-WW-05-50-00.json").write_text(json.dumps({"general_result": "OK-WW 在完成任务前退出"}, ensure_ascii=False), encoding="utf-8")
    (ed / "OK-WW-05-50-00.log").write_text("2026-09-06 09:50:00,000 INFO TacetTask: start\n", encoding="utf-8")
    r_ok, r_fail = collector.parse_record(ed / "OK-WW-05-20-17.json", er), collector.parse_record(ed / "OK-WW-05-50-00.json", er)
    d1103 = er / "2026-11-03" / "5e401e6c"; d1103.mkdir(parents=True)
    (d1103 / "0.log").write_text("2026-11-03 09:44:27,058 INFO TaskExecutor TacetTask:体力已用尽\n2026-11-03 09:44:50,415 INFO TaskExecutor DailyTask:每日任务已完成\n", encoding="utf-8")
    rec3 = collector.parse_db_record(("5e401e6c", "2026-11-03T05:35:08", "2026-11-03", "wuwa", "OK-WW", "OK-WW 未连接游戏客户端", "{}", "2026-11-03/5e401e6c/0.log"), er)
    ref = collector.refresh_raw({"run_id": "2026-11-03/wuwa/OK-WW-05-35-08", "script": "OK-WW", "ok": False,
                                 "failed_tasks": ["OK-WW 未连接游戏客户端"],
                                 "raw": {"general_result": "OK-WW 未连接游戏客户端", "automas_record_id": "5e401e6c"}}, er, None)
    d1103f = er / "2026-11-03" / "160a2a9f"; d1103f.mkdir(parents=True)
    (d1103f / "0.log").write_text("2026-11-03 09:18:10,000 INFO TaskExecutor DailyTask:每日任务已完成，开始传送并刷取4C声骸\n"
                                  "2026-11-03 09:25:08,100 ERROR TaskExecutor TaskExecutor:📅 每日任务异常停止 Traceback (most recent call last):\nark_overrides.ArkStopped: x\n", encoding="utf-8")
    rec4 = collector.parse_db_record(("160a2a9f", "2026-11-03T05:17:16", "2026-11-03", "wuwa", "OK-WW", "OK-WW 未连接游戏客户端", "{}", "2026-11-03/160a2a9f/0.log"), er)
    check("exit race cases", (r_ok.ok and r_ok.raw.get("okww_exit_race"), r_fail.ok, rec3.ok, ref.get("ok"), rec4.ok),
          (True, False, True, True, False))

    # --- restart dialog client-file detection ---
    g = tmpdir("restart-")
    root = g / "Wuthering Waves Game"
    (root / "Client" / "Binaries" / "Win64" / "AntiCheatExpert").mkdir(parents=True)
    (root / "Client" / "Saved").mkdir(parents=True)
    (root / "Client" / "Content" / "Paks").mkdir(parents=True)
    exe = root / "Client" / "Binaries" / "Win64" / "Client-Win64-Shipping.exe"
    exe.write_text("x"); os.utime(exe, (0, 1_700_000_000))
    okd = g / "okww"; cfgd = okd / "data" / "apps" / "ok-ww" / "working" / "configs"; cfgd.mkdir(parents=True)
    (cfgd / "devices.json").write_text(json.dumps({"path": str(exe)}), encoding="utf-8")
    os.environ["ARK_OKWW_DIR"] = str(okd)
    try:
        now = time.time()
        rlog = g / "restart.log"
        rlog.write_text(f"{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(now - 120))},004 INFO MainThread ok:ok-script init\n"
                        f"{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(now + 60))},647 INFO TaskExecutor DailyTask:游戏更新成功, 游戏即将重启\n", encoding="utf-8")
        ace = root / "Client" / "Binaries" / "Win64" / "AntiCheatExpert" / "pld.dat"; ace.write_text("a")
        pak = root / "Client" / "Content" / "Paks" / "Paks.pak"
        c1 = co.parse_okww_log(rlog).get("okww_client_change")
        pak.write_text("p")
        c2 = co.parse_okww_log(rlog).get("okww_client_change")
        pak.unlink(); ace.unlink()
        c3 = co.parse_okww_log(rlog).get("okww_client_change")
        check("restart dialog classification", (co.wuwa_game_root(Path("x")), c1, c2, c3), (root, "anticheat", "patch", "none"))
    finally:
        os.environ.pop("ARK_OKWW_DIR", None)

    # --- #213 traceback unwrapping & pure-plain fallback ---
    REAL_FORG = (
        "2026-11-28 21:49:25,302 INFO TaskExecutor ForgeryTask:info_set Teleport to Forgery Challenge 1\n"
        "2026-11-28 21:53:59,147 INFO TaskExecutor DailyTask:info_set 错误 wait condition failed while walking\n"
        "2026-11-28 21:53:59,210 ERROR TaskExecutor TaskExecutor:📅 Daily Task exception stopped Traceback (most recent call last):\n"
        '  File "D:\\ark\\okww\\data\\apps\\ok-ww\\working\\src\\task\\ForgeryTask.py", line 48, in farm_forgery\n    x()\n'
        '  File "D:\\ark\\okww\\data\\apps\\ok-ww\\working\\src\\task\\BaseCombatTask.py", line 526, in wait_combat\n'
        "    raise Exception(self.tr('wait condition failed while walking'))\nException: wait condition failed while walking\n"
    )
    recs = []
    class _Cap(logging.Handler):
        def emit(self, r):
            recs.append(r)
    cap = _Cap(level=logging.WARNING)
    co._OKWW_UNTRANSLATED.clear()
    co._log_collector_okww.addHandler(cap)
    try:
        check("#213 Forgery & Simulation zero warnings", (
            co._okww_error(REAL_FORG),
            co._okww_error(REAL_FORG.replace("ForgeryTask", "SimulationTask").replace("farm_forgery", "farm_simulation")),
            co._okww_error("\n".join(ln for ln in REAL_FORG.splitlines() if "info_set 错误" not in ln) + "\n"),
            len(recs),
        ), ("凝素领域：进场走位时等不到进入战斗（超时）", "模拟领域：进场走位时等不到进入战斗（超时）",
            "凝素领域：进场走位时等不到进入战斗（超时）", 0))
        timed = REAL_FORG.replace("2026-11-28 21:53:59,147 INFO", "2026-11-28 21:53:59,100 INFO TaskExecutor TaskExecutor:wait_until timeout <f> 20.0 seconds\n2026-11-28 21:53:59,147 INFO")
        check("#213 timed wait kept", co._okww_error(timed), "凝素领域：进场走位时等不到进入战斗（超时）（等了 20 秒）")
        unseen = REAL_FORG.replace("wait condition failed while walking", "brand new sensor mismatch").replace("Exception: brand new sensor mismatch", "CustomDomainError: brand new sensor mismatch")
        ue = co._okww_error(unseen)
        ap = getattr(recs[0], errwatch.ALARM, None) if recs else None
        check("#213 unseen plain + alarm", (
            ue.startswith("凝素领域：") and "中继还不认识这条错" in ue and texts.plain(ue) == [],
            "brand new sensor mismatch" in recs[0].getMessage() and "CustomDomainError" in recs[0].getMessage(),
            ap is not None and ap[0] == texts.RELAY_ERROR and "凝素领域" in ap[1] and texts.plain(ap[1]) == [],
        ), (True, True, True))
        recs.clear(); co._OKWW_UNTRANSLATED.clear()
        eb = co._okww_error(REAL_FORG.replace("ForgeryTask", "EchoBossTask").replace("farm_forgery", "farm_echo_boss"))
        check("#213 unknown task keeps known Chinese reason",
              (eb.startswith("某个任务："), "进场走位时等不到进入战斗（超时）" in eb, texts.plain(eb), len(recs)),
              (True, True, [], 1))
        recs.clear(); co._OKWW_UNTRANSLATED.clear()
        rt = co._okww_error(("\n".join(ln for ln in REAL_FORG.splitlines() if "info_set 错误" not in ln) + "\n").replace(
            "Exception: wait condition failed while walking", "RuntimeError: brand new crash 42"))
        check("#213 missing info_set RuntimeError not swallowed",
              (rt.startswith("凝素领域："), "中继还不认识这条错" in rt, "日常清单整个停了" not in rt, texts.plain(rt), len(recs)),
              (True, True, True, [], 1))
        recs.clear(); co._OKWW_UNTRANSLATED.clear()
        bare = co._okww_error(("\n".join(ln for ln in REAL_FORG.replace("ForgeryTask", "EchoBossTask").splitlines() if "info_set 错误" not in ln) + "\n").replace(
            "Exception: wait condition failed while walking", "Exception"))
        check("#213 bare unknown task never None", (bare.startswith("某个任务："), "None" not in bare, texts.plain(bare)), (True, True, []))
    finally:
        co._log_collector_okww.removeHandler(cap)
        co._OKWW_UNTRANSLATED.clear()


# =============================================================================
# 3. Collector parsing, stamina/nest/weekly verdicts, spend & step rules
# =============================================================================

def _part_collector_verdicts_and_tables():
    """OK-WW log collector, wuwa tables, stamina/nest/weekly verdicts, and ledger spend."""
    from ark_relay.core import collector, ledger as ledger_rows
    from ark_relay.core.mastercfg import ONLY_NESTS
    from ark_relay.core.wuwa_tables import wuwa_forgery, wuwa_tacet
    from ark_relay.features import handle, outcome as co

    def _parse(text):
        p = tmpdir() / "OK-WW.log"
        p.write_text(text, encoding="utf-8")
        return collector.parse_okww_log(p)

    # --- stamina accumulation, refill, exact end, forgery/tacet names ---
    SAMPLE = (
        "2026-08-25 21:31:11 INFO DailyTask:info_set total daily points 100\n"
        "2026-08-25 21:31:30 INFO ForgeryTask:info_set current_stamina 240\n使用单倍体力\n"
        "2026-08-25 21:35:00 INFO ForgeryTask:info_set current_stamina 200\n使用单倍体力\n"
        "2026-08-25 21:37:00 INFO ForgeryTask:info_set current_stamina 160\n当前体力大于等于双倍, 160 >= 80\n"
        "2026-08-25 21:40:00 INFO ForgeryTask:info_set current_stamina 80\n使用单倍体力\n"
        "2026-08-25 21:42:00 INFO ForgeryTask:info_set current_stamina 40\n使用单倍体力\n"
        "2026-08-25 21:44:00 INFO ForgeryTask:info_set current_stamina 0\n"
        "2026-08-25 21:44:01 INFO DomainTask:used all stamina\nDaily Task Completed\n"
    )
    got = _parse(SAMPLE)
    check("collector basics", (got.get("okww_stamina_spent"), got.get("okww_runs"), "okww_daily" in got,
                               got.get("okww_points"), got.get("okww_stopped"), got.get("okww_stamina_left"), got.get("okww_steps")),
          (240, 5, False, "100/100（已满）", "体力不够再开一局", 0, ["凝素领域 ×5"]))
    check("refill drops only & shortage", (
        _parse("info_set current_stamina 100\ninfo_set current_stamina 60\ninfo_set current_stamina 240\ninfo_set current_stamina 200\n").get("okww_stamina_spent"),
        _parse("info_set current_stamina 18\nnot enough stamina\n").get("okww_stopped"),
    ), (80, "体力不够，一局都没开成"))
    end_log = "ForgeryTask:info_set current_stamina 80\nBaseWWTask:current stamina: 0 not enough to continue\n"
    check("exact vs inexact stamina end", (
        (_parse(end_log).get("okww_stamina_left"), _parse(end_log).get("okww_stamina_left_exact")),
        (_parse("ForgeryTask:info_set current_stamina 80\n").get("okww_stamina_left"),
         _parse("ForgeryTask:info_set current_stamina 80\n").get("okww_stamina_left_exact")),
        _parse("NightmareNestTask:nightmare nest: 指定点位都已打满，跳过\n").get("okww_nest_full"),
    ), ((0, True), (80, False), True))

    # --- wuwa_tacet / wuwa_forgery names ---
    raw_t = _parse("TacetTask: start\ninfo_set Teleport to Tacet Suppression 0\n使用双倍体力\n")
    raw_v403 = _parse(
        "2026-12-31 09:35:01 INFO TaskExecutor TacetTask:info_set Teleport to Tacet Suppression 1\n"
        "2026-12-31 09:35:03 INFO TaskExecutor TacetTask:无音区已核对名称和套装图标 01  无法地带无音区\n"
        "2026-12-31 09:38:30 INFO TaskExecutor TacetTask:使用双倍体力\n"
    )
    raw_v403_miss = _parse(
        "2026-12-31 09:35:01 INFO TaskExecutor TacetTask:info_set Teleport to Tacet Suppression 1\n"
        "2026-12-31 09:35:05 WARNING TaskExecutor TacetTask:未找到指定无音区 01  无法地带无音区\n"
    )
    check("tacet v4.0.3 1-based vs legacy 0-based", (
        raw_t.get("okww_info", {}).get("tacet_target"),
        raw_v403.get("okww_farm"),
        raw_v403.get("okww_info", {}).get("tacet_target"),
        raw_v403.get("okww_info", {}).get("Teleport to Tacet Suppression"),
        raw_v403_miss.get("okww_info", {}).get("tacet_target"),
    ), (1, "无音区·无法地带", 1, 1, 1))
    check("tacet & forgery labels", (
        "无法地带" in raw_t.get("okww_farm", "") and "心怀明日之誓" in raw_t.get("okww_farm_reward", ""),
        wuwa_tacet.label(1), wuwa_tacet.label(3), wuwa_tacet.label(5), "没登记" in wuwa_tacet.label(17),
        co._forgery_label("info_set Teleport to Forgery Challenge 0"),
        co._forgery_label("info_set Teleport to Forgery Challenge 9"),
        "没登记" in co._forgery_label("info_set Teleport to Forgery Challenge 98"),
        sorted(wuwa_forgery.FORGERY) == list(range(1, 21)),
        wuwa_forgery.label(16),
    ), (True, "无音区·无法地带", "无音区·烬心域", "无音区·玄幽东岳", True, "凝素领域·陨翼云渊（迅刀）", "凝素领域·余烬终课（佩枪）", True, True, "凝素领域·熔毁废都（迅刀）"))
    for start in (1, 6, 11, 16):
        rows = [wuwa_forgery.FORGERY[start + k] for k in range(5)]
        check(f"forgery region {start}", ([r[1] for r in rows], len({r[2] for r in rows})), (["迅刀", "音感仪", "长刃", "臂铠", "佩枪"], 1))

    # --- structured info_set & 强敌领奖 ---
    real0907 = (fx_dir(Path(__file__), "replay") / "2026-09-07" / "wuwa" / "OK-WW-07-27-50.log").read_text(encoding="utf-8", errors="replace")
    info = co.okww_info(real0907)
    check("okww_info fields", (info["fields"].get("Teleport to Tacet Suppression"), info["fields"].get("current_stamina"),
                               info["fields"].get("back_up_stamina"), info["fields"].get("Chars"), info["tasks"][:3]),
          (1, 75, 26, "千咲, 洛瑟菈, 绯雪", ["check weekly garden", "claim daily", "claim mail"]))
    L = "2026-11-13 09:20:0{} INFO TaskExecutor TacetTask:{}\n"
    boss = (L.format(1, "强敌领奖：莉莉的共鸣者突破材料 1/46") + L.format(2, "enter combat None")
            + L.format(3, "强敌领奖：领了一次，花 60 波片（领之前 1/46）")
            + L.format(4, "强敌领奖：莉莉的共鸣者突破材料 9/46"))
    def _stam(text):
        got_s = [c for c in co.okww_checks(text, expect_nest=False, expect_daily=False) if c.label == "刷体力"]
        return (got_s[0].ok, got_s[0].detail) if got_s else None
    check("强敌领奖 farm & verdicts", (
        co._okww_farm(boss),
        co._okww_farm(boss + L.format(5, "info_set Teleport to Tacet Suppression 0"))[0],
        _stam(boss + L.format(5, "强敌领奖：体力 8 + 备用 0 不够领一次的 60，这趟刷完")),
        _stam(L.format(1, "强敌领奖：莉莉的共鸣者突破材料 46/46") + L.format(2, "强敌领奖：莉莉的共鸣者突破材料已经够了（46/46），体力先留着不刷（无音区关着，等定下一个刷什么）"))[0],
        _stam(L.format(1, "强敌领奖：体力 30 + 备用 0 不够领一次的 60，这趟刷完")),
        _stam(boss + "2026-11-13 09:25:00 ERROR TaskExecutor TacetTask:强敌领奖：出错，剩下的体力不刷（无音区关着）: 没框。整屏读到 Box(x)\n")[0],
        _stam(L.format(1, "强敌领奖：培养目标不是莉莉，不刷强敌，体力这趟不刷。整屏读到 x"))[0],
    ), (("强敌·莉莉共鸣者突破材料（最后读到 9/46）", "共鸣者突破材料"),
        "强敌·莉莉共鸣者突破材料（最后读到 9/46），余下的刷了无音区",
        (True, ""), True, (True, "体力不足，本来就没得刷"), False, False))

    # --- stamina & nest verdicts + upstream no-farm + merge step ---
    ln = lambda t, who, msg: f"2026-10-13 10:{t},000 INFO TaskExecutor {who}:{msg}\n"
    weekly_only = ln("00:01", "FarmEchoTask", "enter combat None") + ln("02:00", "NightmareNestTask", "enter combat None")
    UNREAD = "体力读了 1 次都没有「数/数」，按没读到处理（-1），不当 0"
    for label, text, want_ok, sub in (
        ("weekly+nest != stamina", weekly_only, False, "既没进本"),
        ("tacet fight", weekly_only + ln("05:00", "TacetTask", "enter combat None"), True, ""),
        ("forgery shortage", weekly_only + ln("05:00", "ForgeryTask", "not enough stamina"), True, "体力不足"),
        ("flag file", weekly_only + ln("04:00", "TacetTask", "刷体力已禁用（标记文件在），这一趟不花波片"), False, "不刷体力的标记还在"),
        ("3x death give-up", ln("05:00", "TacetTask", "enter combat None") + ln("07:40", "TacetTask", "farm_tacet: exceeded recovery retries (3), stop farming"), False, "死了 3 次"),
        ("echo give-up ok", ln("05:00", "TacetTask", "enter combat None") + ln("07:40", "FarmEchoTask", "farm 4c: exceeded recovery retries (3), stop farming"), True, ""),
        ("tacet -1 unread", weekly_only + ln("05:00", "TacetTask", UNREAD) + ln("05:01", "TacetTask", "info_set current_stamina -1") + ln("05:03", "TacetTask", "used all stamina"), False, co.STAMINA_UNREAD_SAY),
        ("tacet -1 then 30", ln("05:00", "TacetTask", UNREAD) + ln("05:02", "TacetTask", "info_set current_stamina 30") + ln("05:03", "TacetTask", "used all stamina"), True, "体力不足"),
        ("180/180 leftover ok", ln("00:01", "DailyTask", "info_set current daily progress 180") + ln("00:02", "DailyTask", "上游这趟不刷体力（已用 180/180，活跃度满 False），按「刷到空」把剩下的体力刷掉") + ln("00:03", "TacetTask", "enter combat None"), True, ""),
        ("180/180 leftover err", ln("00:01", "DailyTask", "info_set current daily progress 180") + ln("00:02", "DailyTask", "上游这趟不刷体力（已用 180/180，活跃度满 False），按「刷到空」把剩下的体力刷掉") + "2026-10-13 10:00:03,000 ERROR TaskExecutor DailyTask:补刷体力出错，照常领日常奖励: Teleport failed\n", False, "补刷时出错"),
        ("180/180 no leftover", ln("00:01", "DailyTask", "info_set current daily progress 180") + ln("00:10", "DailyTask", "Daily Task Completed"), False, "补刷没有跑到"),
    ):
        ok, why = _stam(text)
        check(f"stamina({label})", (ok, sub in why), (want_ok, True))

    check("merge fail & incomplete garden", (
        any("五合一" in s for s in co._okww_steps("MergeEchoTask:check discarded echo\nERROR MergeEchoTask:MergeEchoTask Failed\n", 0)),
        co._okww_steps_split("INFO GardenTask:garden counter 2/3\n", 0),
    ), (False, ([], ["周常乐园（没读到做完，不算完成）"])))

    # --- all 9 nest_state samples & nest filter / expected / travel retry ---
    SAMPLES = {
        "filter_missing": ln("00:01", "NightmareNestTask", co._NEST_FILTER_MISSING),
        "not_found": ln("00:01", "NightmareNestTask", "nightmare nest: 列表里没找到指定的点位 ['落渊南丘']"),
        "count_unread": ln("00:01", "NightmareNestTask", "nightmare nest: " + co._NEST_COUNT_UNREAD),
        "full": ln("00:01", "NightmareNestTask", "nightmare nest: 指定点位都已打满，跳过"),
        "fought": ln("00:01", "NightmareNestTask", "enter combat None"),
        "partly": ln("00:01", "NightmareNestTask", "enter combat None") + ln("00:02", "NightmareNestTask", "nightmare nest: 传送两次都不过去，这一轮不打了 go_nest:48:18（梦枢天罗残象聚落）"),
        "unreachable": ln("00:01", "NightmareNestTask", "nightmare nest unreachable, skip this run"),
        "failed": ln("00:01", "NightmareNestTask", "opened gray_book_boss") + "2026-10-13 10:00:02,000 ERROR TaskExecutor DailyTask:NightmareNestTask Failed\n",
        "quit": ln("00:01", "NightmareNestTask", "opened gray_book_boss"),
    }
    for key, text in SAMPLES.items():
        v = [c for c in co.okww_checks(text, expect_nest=True, expect_daily=False, expect_stamina=False)
             if c.label.startswith("残象聚落") and not c.label.startswith(("残象聚落只刷", "残象聚落没进"))]
        step = co._nest_step(text)
        check(f"nest_state({key})", (co.nest_state(text), ("已刷满" in step or step in ("残象聚落", "梦魇巢穴")) == v[0].ok), (key, True))
    check("fought then full -> fought", co.nest_state(SAMPLES["fought"] + SAMPLES["full"]), "fought")
    real1027 = (fx_dir(Path(__file__), "fixtures") / "okww-1027-nest-unreachable.log").read_text(encoding="utf-8")
    check("10-27 travel retry", (
        co.nest_state(real1027),
        co.nest_state(real1027 + ln("09:26", "NightmareNestTask", "nightmare nest: 传送两次都不过去，这一轮不打了 go_nest:48:18（梦枢天罗残象聚落）")),
    ), ("fought", "partly"))
    def _nlines(*evs, only="落渊南丘"):
        out = [ln("00:00", "NightmareNestTask", f"nightmare nest: 只刷 {only.split(',')}")]
        for i, (k, v) in enumerate(evs, 1):
            out.append(ln(f"00:{i:02d}", "NightmareNestTask", f"left_click 已击败残象：0/{v} (1, 1)" if k == "click" else f"nightmare nest: nest name: {v}"))
        return "".join(out) + ln("00:59", "NightmareNestTask", "enter combat None")
    _scope = lambda txt, only: [c.ok for c in co.nest_filter_checks(txt, only) if c.label == "残象聚落没进别的点位"]
    check("nest name & cap filter", (
        _scope(_nlines(("name", "荒弃平原残象聚落"), ("click", 48), only=",".join(ONLY_NESTS)), ",".join(ONLY_NESTS)),
        _scope(_nlines(("name", "梦枢天罗残象聚落"), ("click", 48), ("name", "落渊南丘残象聚落"), ("click", 41), only="梦枢天罗,落渊南丘"), "梦枢天罗,落渊南丘"),
        _scope(_nlines(("name", "梦枢天罗残象聚落"), ("click", 48), ("name", "落渊南丘残象聚落"), ("click", 41), ("name", "落渊南丘残象聚落"), ("click", 48), only="梦枢天罗,落渊南丘"), "梦枢天罗,落渊南丘"),
        _scope(_nlines(("name", "落渊南丘残象聚落"), ("click", 41), ("name", "?"), ("click", 48)), "落渊南丘"),
        _scope(_nlines(("click", 48), ("click", 48)), "落渊南丘"),
        _scope(_nlines(("click", 48), ("click", 41)), "落渊南丘"),
    ), ([True], [True], [False], [False], [True], [False]))
    lib = Path(__file__).resolve().parents[2] / "scripts" / "mac" / "lib"
    lit = re.compile(r"nest_filter_checks\(\s*[^,()]+,\s*([\"'])[^\"']*\1\s*\)")
    for fn in ("okww_effective.py", "healthcheck.py"):
        s = (lib / fn).read_text(encoding="utf-8")
        check(f"{fn} passes configured nest names", ("nest_filter_checks(" in s, lit.findall(s)), (True, []))

    # --- _okww_nest_expected & _verify_outcome ---
    def _am_nest(daily=None, nest=None):
        rt = tmpdir(); d = rt / "data" / "id" / "Default" / "ConfigFile"; d.mkdir(parents=True)
        if daily is not None: (d / "DailyTask.json").write_text(json.dumps(daily), encoding="utf-8")
        if nest is not None: (d / "NightmareNestTask.json").write_text(json.dumps(nest), encoding="utf-8")
        return rt
    ADDS, ECHO, AUTO = "Additional Tasks to Run After Daily Task", "Farm Nightmare Nest for Daily Echo", "Auto Farm all Nightmare Nest"
    check("_okww_nest_expected matrix", [
        handle._okww_nest_expected(_am_nest({ADDS: [AUTO], ECHO: False})),
        handle._okww_nest_expected(_am_nest({ECHO: True, "Which to Farm": "Tacet Suppression", ADDS: []})),
        handle._okww_nest_expected(_am_nest({ECHO: True, "Which to Farm": "Forgery Challenge"})),
        handle._okww_nest_expected(_am_nest({ADDS: []})),
        handle._okww_nest_expected(_am_nest({"Which to Farm": "Simulation Challenge"})),
        handle._okww_nest_expected(None),
        handle._okww_nest_expected(_am_nest(None, {"Only Farm These Nests": "落渊南丘"})),
    ], [True, False, True, False, True, None, None])
    seen = {}
    lp = tmpdir() / "OK-WW.log"; lp.write_text("Daily Task Completed\n", encoding="utf-8")
    with _patched(handle, _judged=lambda rec, checks, *a, **k: seen.setdefault("c", checks)):
        handle._verify_outcome(types.SimpleNamespace(cfg=types.SimpleNamespace(automas_dir=_am_nest(None, {"x": 1}))),
                               types.SimpleNamespace(script="OK-WW", log_path=lp))
    det = next((c.detail for c in seen.get("c", []) if c.label == "能读到 OK-WW 生效中的配置"), "")
    check("unreadable config names DailyTask.json", ("DailyTask.json" in det, "NightmareNestTask.json" in det), (True, False))

    # --- weekly boss steps & spend ---
    H = "2026-09-07 11:28:57,378 INFO TaskExecutor FarmEchoTask:info_set Teleport to Boss Weekly Challenge 0\n"
    O = "2026-09-07 11:29:12,120 INFO TaskExecutor FarmEchoTask:周本本周剩余次数原文: [本周剩余可收取次数：{k}/3_0.99]\n"
    CL = "2026-09-07 10:00:32,309 INFO TaskExecutor FarmEchoTask:周本领奖：已点确认\n"
    BK = "2026-09-07 10:00:35,000 INFO TaskExecutor FarmEchoTask:周本领奖：回读确认领到，本周剩余 {k}/3→{n}/3\n"
    SM = "2026-09-07 10:00:35,000 INFO TaskExecutor FarmEchoTask:周本领奖：回读次数没变（{k}/3），这次多半没领到，照常接着打\n"
    UR = "2026-09-07 10:00:35,000 INFO TaskExecutor FarmEchoTask:周本领奖：回读没读到本周剩余次数\n"
    NW = "2026-09-01 11:01:39,518 INFO TaskExecutor FarmEchoTask:波片不足挡住开启挑战，点取消跳过本次周本\n"
    STP = "2026-09-07 10:02:00,000 ERROR TaskExecutor FarmEchoTask:这一趟按失败结束：周本领奖：停下\n"
    _se = lambda txt: (_parse(txt).get("okww_steps") or [], _parse(txt).get("okww_step_errors") or [])
    check("weekly boss steps", (
        _se(H + O.format(k=0)),
        _se(H + O.format(k=3) + CL + BK.format(k=3, n=2)),
        _se(H + O.format(k=3) + CL),
        _se(H + O.format(k=2) + CL + SM.format(k=2)),
        _se(H + O.format(k=2) + CL + UR),
        _se(H + O.format(k=1) + CL + BK.format(k=1, n=0) + STP),
        _se(H + O.format(k=3) + "2026-09-07 10:06:50 INFO FarmEchoTask:teleport_to_boss prepared as realm\n"),
        _se(H + O.format(k=1) + NW),
        _se("2026-09-14 10:02:12 INFO GardenTask:乐园任务完成, 已达到上限\n"),
    ), ((["周本（已完成，本周已领满）"], []), ([], ["周本（未领满：只领了 1 次，本周还剩 2 次）"]),
        ([], ["周本（点了确认 1 次、领完没再读次数，没核实领到）"]),
        ([], ["周本（领完再读次数没变 1 次，没领到）"]),
        ([], ["周本（领完再读没读到剩余次数 1 次，没核实领到）"]),
        ([], ["周本（领奖有异常：领了 1 次，本周已领满）"]),
        ([], ["周本（进了本，没打起来，没领到奖励）"]),
        ([], ["周本（奖励没领：结晶波片不足，这一趟没打）"]),
        (["周常乐园（本周已完成）"], [])))
    clm = lambda b: f"2026-10-12 11:5{b},000 INFO TaskExecutor FarmEchoTask:周本领奖：回读确认领到，本周剩余 {b}/3→{b - 1}/3\n"
    rd = lambda n, t="TacetTask": f"2026-10-12 11:40:00,000 INFO TaskExecutor {t}:info_set current_stamina {n}\n"
    TOPUP = "2026-10-12 15:29:47,649 INFO TaskExecutor FarmEchoTask:周本领奖：波片不够，动用备用体力\n"
    BAR = "2026-10-12 15:29:44,000 INFO TaskExecutor FarmEchoTask:周本领奖：顶栏读到波片 20/240，备用 100\n"
    raw_tu = _parse(clm(3) + TOPUP + clm(2) + TOPUP + clm(1))
    check("weekly stamina spend & topup", (
        _parse(clm(3) + clm(2) + clm(1)).get("okww_stamina_spent"),
        _parse(rd(240, "FarmEchoTask") + clm(3) + rd(180, "FarmEchoTask")).get("okww_stamina_spent"),
        _parse("2026-10-14 09:00:00,000 INFO TacetTask:info_set current_stamina 100\n"
               "2026-10-14 09:10:00,000 INFO FarmEchoTask:周本领奖：回读确认领到，本周剩余 3/3→2/3\n"
               "2026-10-14 09:12:00,000 INFO TacetTask:info_set current_stamina 42\n").get("okww_stamina_spent"),
        (_parse(BAR + TOPUP + clm(3)).get("okww_stamina_spent"), _parse(BAR + TOPUP + clm(3)).get("okww_backup_spent")),
        (raw_tu.get("okww_stamina_spent"), raw_tu.get("okww_weekly_topup_unread")),
        any("另有周本领奖 2 次用备用体力补足" in c for c in ledger_rows._block_okww(raw_tu, datetime(2026, 10, 12, 15, 33))[1]),
    ), (180, 60, 58, (20, 40), (60, 2), True))


# =============================================================================
# 4. Dynamic config constants & wuwa_tables resilience (bad JSON / superscript)
# =============================================================================

def _part_dynamic_tables_and_resilience():
    """Dynamic nest denominators / weeklyboss / wuwa_tables + corrupt JSON & superscript safety."""
    from ark_relay.core import texts, wuwa_tables
    from ark_relay.features import okww_overlay as ov, weeklyboss

    # --- dynamic nest denominators ---
    up = _upstream("v3.7.14-beta.2", "NightmareNestTask").replace("['24', '36', '48', '41']", "['24', '36', '48', '41', '52']")
    Nest52 = _nest_class(up)
    ns52 = _overlay_ns()
    ns52["_applied"].clear(); ns52["_skipped"].clear(); ns52["_install_nest"]()
    def _find(cfg, boxes):
        t = object.__new__(Nest52)
        t.config, t.count_re = dict(cfg), re.compile(r"(\d{1,2})/(\d{1,2})")
        t._unreachable_nests, t.queues, t._nest_tab_of_current_nest = set(), [], "go_nest"
        t.ocr = lambda x, y, tx, ty, match=None: [_Box(b.name, 800, b.y, 180, 30) for b in boxes if not match or match.search(b.name)]
        t.sleep = t.log_info = t.log_error = lambda *a, **k: None
        t.width_of_screen, t.height_of_screen = (lambda f: f * 1920), (lambda f: f * 1080)
        return Nest52.find_nest(t)
    g52 = _find({ns52["ONLY_NESTS"]: "新聚落"}, [_Box("新聚落残象聚落", 800, 300), _Box("已击败残象：10/52", 800, 370)])
    g60 = _find({ns52["ONLY_NESTS"]: "本地", ns52["KNOWN_DENOMINATORS_KEY"]: [24, 60]},
                [_Box("本地残象聚落", 800, 300), _Box("已击败残象：5/60", 800, 370)])
    check("dynamic nest denominators", (":52:" in g52.cache_key, ":60:" in g60.cache_key,
          ns52["_upstream_nest_denominators"](lambda: None) or ns52["_DEFAULT_DENOMINATORS"]),
          (True, True, ("24", "36", "48", "41")))

    # --- dynamic weeklyboss + wuwa_tables + JSON override ---
    fk = tmpdir("okww-dyn-")
    td = fk.joinpath(*wuwa_tables._TASK_REL); td.mkdir(parents=True)
    (td / "FarmEchoTask.py").write_text(
        "class FarmEchoTask:\n    def __init__(self):\n        self.total_weekly_number = 11\n"
        "        self.total_boss_number = 24\n"
        "        self.config_type['Boss Level'] = {'options': ['50', '²', '90', '100', True, '-1']}\n", encoding="utf-8")
    (td / "TacetTask.py").write_text("class TacetTask:\n    def __init__(self):\n        self.structure = [4, 5, 5, 9]\n", encoding="utf-8")
    (td / "ForgeryTask.py").write_text("class ForgeryTask:\n    def __init__(self):\n        self.structure = [5, 5, 5, 5, 5]\n", encoding="utf-8")
    os.environ["ARK_OKWW_DIR"] = str(fk)
    try:
        g = weeklyboss.WeeklyBossGate(tmpdir("wb-"), None)
        check("dynamic counts & levels", (
            weeklyboss.weekly_boss_count(), weeklyboss.max_boss_level(),
            wuwa_tables.read_okww_boss_levels(okww_dir=fk),
            g.configure(index=11)[0], g.configure(index=12)[0], g.settings()["难度等级"],
            wuwa_tables.wuwa_boss.total_boss_count(), wuwa_tables.wuwa_tacet.total_count(), wuwa_tables.wuwa_forgery.total_count(),
        ), (11, "100", ("50", "90", "100"), True, False, "100", 24, 23, 25))
        cfg_j = tmpdir("wt-") / "wuwa_tables.json"
        cfg_j.write_text(json.dumps({"bosses": {"5": ["新王", "新洲"], "²": ["怪", "x"]},
                                     "forgery": {"21": ["新殿", "迅刀", "新洲"]},
                                     "tacet": {"9": ["新域", ["甲", "乙"]]}}, ensure_ascii=False), encoding="utf-8")
        os.environ["ARK_WUWA_TABLES_FILE"] = str(cfg_j)
        check("JSON overrides & superscript safety", (
            wuwa_tables.wuwa_boss.label(5), wuwa_tables.wuwa_boss.label("²"), wuwa_tables.wuwa_boss.label("１"),
            wuwa_tables.wuwa_forgery.label(21), wuwa_tables.wuwa_tacet.sets(9), wuwa_tables.wuwa_tacet.label(1),
            wuwa_tables.wuwa_forgery.label("bad"), wuwa_tables.wuwa_tacet.sets(True),
        ), ("新王", "第 ² 个", "天傀劫煞", "凝素领域·新殿（迅刀）", ("甲", "乙"), "无音区·无法地带",
            "凝素领域（第 bad 个，对照表没登记）", None))
        for bad_idx in ("²", "½", "9" * 5000):
            ok_wb, msg_wb = g.configure(index=bad_idx)
            check(f"configure({bad_idx[:4]!r})", (ok_wb, "不像话" in msg_wb), (False, True))
        check("overlay superscript safety", (
            ns52["_parse_denominators"](["²", "½", "9" * 5000, "24", "36"]),
            ns52["_parse_stamina"](["²", "120/240"]),
            list(ns52["tier_labels"]([_Box("²", 10, 900, 20, 20), _Box("20", 100, 900, 20, 20)], 1080).keys()),
        ), (("24", "36"), (120, 0), [20]))
    finally:
        os.environ.pop("ARK_WUWA_TABLES_FILE", None)
        os.environ["ARK_OKWW_DIR"] = str(tmpdir("empty-"))
    check("fallback defaults", (weeklyboss.weekly_boss_count(), weeklyboss.max_boss_level(),
                                wuwa_tables.wuwa_tacet.total_count(), wuwa_tables.wuwa_forgery.total_count()),
          (9, "90", 21, 20))
    os.environ.pop("ARK_OKWW_DIR", None)

    # --- corrupt wuwa_tables JSON/encoding/list/OSError: pure-Chinese WARNING first ---
    logs = []
    class _Cap(logging.Handler):
        def emit(self, r):
            logs.append((r.levelno, r.getMessage()))
    cap = _Cap(); rlog = logging.getLogger(); old_lvl = rlog.level
    rlog.addHandler(cap); rlog.setLevel(logging.DEBUG)
    try:
        for label, writer in (
            ("bad-json", lambda p: p.write_text("{bad", encoding="utf-8")),
            ("bad-utf8", lambda p: p.write_bytes(b"\xff\xfe\x80")),
            ("list-root", lambda p: p.write_text("[1, 2]", encoding="utf-8")),
            ("oserror", lambda p: p.mkdir()),
        ):
            logs.clear()
            dw = tmpdir("wt-bad-"); pw = dw.joinpath(*wuwa_tables._CFG_REL); pw.parent.mkdir(parents=True)
            writer(pw)
            lb = wuwa_tables.wuwa_boss.label(1, okww_dir=dw)
            warns = [m for lv, m in logs if lv == logging.WARNING]
            check(f"wuwa_tables({label})", (lb, bool(warns) and logs[0][0] == logging.WARNING,
                  texts.plain(warns[0]) if warns else ["m"],
                  texts.plain(texts.relay_error_body("ark.wuwa_tables", warns[0], "09:00")) if warns else ["m"]),
                  ("天傀劫煞", True, [], []))
            if label == "bad-json":
                snap1 = list(logs)
                wuwa_tables.wuwa_boss.label(2, okww_dir=dw)
                check("bad json deduplicates warning", logs, snap1)
    finally:
        rlog.removeHandler(cap); rlog.setLevel(old_lvl)
    c1 = [Path(ov.__file__), Path(weeklyboss.__file__), Path(wuwa_tables.__file__), *sorted(ov._PARTS_DIR.glob("*.py.txt"))]
    check("zero .isdigit( in C1 scope", [p.name for p in c1 if ".isdigit(" in p.read_text(encoding="utf-8")], [])


# =============================================================================
# 5. Overlay lifecycle, drift/contract probes, install guards, atomic report, plain gate
# =============================================================================

def _part_overlay_lifecycle_and_gates():
    """Overlay install/pending/faults/sha/blocker04/atomic report, static & runtime contract probes, plain Chinese gate."""
    _stub_win32("win32serviceutil", "win32service", "win32event", "win32api", "win32con", "win32file",
                "servicemanager", "win32process", "win32security", "win32ts", "win32profile", "wmi",
                "pythoncom", "win32com", "win32com.client")
    import boot_stages
    from ark_relay.core import config as C, desktop as procs, texts, winproc
    from ark_relay.core.notify import route_of
    from ark_relay.features import commands, errwatch, okww_overlay as ov, outcome, preupdate

    # --- static drift & contract probes ---
    BASE_WW, FARM, NEST = (_upstream("v3.7.14-beta.2", n) for n in ("BaseWWTask", "FarmEchoTask", "NightmareNestTask"))
    DAILY = _upstream("v3.8.18", "DailyTask")
    V372 = (fx_dir(Path(__file__), "fixtures") / "okww-NightmareNestTask-v3.7.3.py.txt").read_text(encoding="utf-8").replace(
        "counts = self.ocr(0.35, 0.25, 1, 0.96, match=self.count_re)",
        "counts = self.ocr(0.35, 0.13, 1, 0.96, match=self.count_re)")
    contracts = ov.contracts()
    all_six = ("FarmEchoTask.click_team_challenge", "BaseWWTask.get_stamina", "DailyTask.get_total_daily_points",
               "DailyTask.claim_daily", "DailyTask.claim_battle_pass", "NightmareNestTask.find_nest")
    check("6 registered contracts", (len(contracts), all(k in contracts for k in all_six),
          contracts["NightmareNestTask.find_nest"]["adapt"], contracts["FarmEchoTask.click_team_challenge"]["adapt"]),
          (6, True, True, False))
    tweak_root = _mk_upstream_tree({
        "BaseWWTask.py": BASE_WW.replace("def get_stamina(self):\n", "def get_stamina(self):\n        # comment\n\n", 1),
        "DailyTask.py": DAILY.replace("def claim_daily(self):\n", "def claim_daily(self):\n        # comment\n", 1),
        "NightmareNestTask.py": NEST.replace("0.35, 0.25, 1, 0.96", "0.350, 0.25, 1.0, 0.960").replace("def find_nest(self):\n", "def find_nest(self):\n        # comment\n", 1),
    }, crlf_nest=True)
    check("harmless tweaks & CRLF: 0 drift", (ov.drift(tweak_root), ov.drift_line(tweak_root, tmpdir()),
          ov.drift(_mk_upstream_tree({"DailyTask.py": _upstream("v3.7.14-beta.2", "DailyTask")})),
          ov.drift(tmpdir()), ov.drift(None)), ([], "", [], [], []))
    st_ad = tmpdir("ad-")
    r372 = _mk_upstream_tree({"NightmareNestTask.py": V372})
    ad_line = ov.drift_line(r372, st_ad)
    check("adaptable top=0.13 once & plain", (
        ov.drift(r372)[0]["got"], "按新版适配" in ad_line, "对不上" in ad_line, texts.plain(ad_line),
        texts.patches(1, [ad_line]).startswith("🩹"), ov.drift_line(r372, st_ad),
    ), ("top=0.13", True, False, [], True, ""))
    # All drift failure classes -> non-empty & pure plain Chinese
    drift_cases = [
        ("class-missing", _mk_upstream_tree({"FarmEchoTask.py": None}), "class-missing"),
        ("decode-error", _mk_upstream_tree({"FarmEchoTask.py": None}, raw={"FarmEchoTask.py": "# 中文".encode("gbk")}), "decode-error"),
        ("syntax-error", _mk_upstream_tree({"NightmareNestTask.py": NEST + "\ndef broken(:\n"}), "syntax-error"),
        ("missing-method", _mk_upstream_tree({"DailyTask.py": DAILY.replace("def claim_daily(self):", "def claim_daily_v2(self):", 1)}), "missing"),
        ("sig-kw", _mk_upstream_tree({"DailyTask.py": DAILY.replace("def claim_battle_pass(self):", "def claim_battle_pass(self, **kw):", 1)}), "sig"),
        ("sig-star", _mk_upstream_tree({"BaseWWTask.py": BASE_WW.replace("def get_stamina(self):", "def get_stamina(self, *a):", 1)}), "sig"),
        ("missing-hook", _mk_upstream_tree({"BaseWWTask.py": BASE_WW.replace("def openF2Book(", "def openF2Book_x(", 1)}), "missing-hook:openF2Book"),
        ("conflict", _mk_upstream_tree({"NightmareNestTask.py": NEST.replace("counts = self.ocr(",
            "self.ocr(0.35, 0.39, 1, 0.96, match=self.count_re); counts = self.ocr(")}), "top=unread"),
        ("top-unread", _mk_upstream_tree({"NightmareNestTask.py": NEST.replace("0.35, 0.25", "0.1, 0.9")}), "top=unread"),
        ("extra-broken", _mk_upstream_tree({"OtherBroken.py": "def bad(:\n"}), "syntax-error"),
    ]
    for kind, rt, want_got in drift_cases:
        d_res = ov.drift(rt)
        dl = ov.drift_line(rt, tmpdir("dl-"))
        check(f"drift({kind})", (any(x["got"] == want_got for x in d_res), bool(dl), texts.plain(dl)), (True, True, []))
    # Non-adaptable drift repeats on every boot
    r_bad = _mk_upstream_tree({"FarmEchoTask.py": "class FarmEchoTask:\n    def click_team_challenge(self, extra):\n        pass\n"})
    st_rep = tmpdir("rep-")
    f1 = ov.drift_line(r_bad, st_rep)
    check("non-adaptable drift repeats", (ov.drift_line(r_bad, st_rep) == f1, "声骸刷图进挑战" in f1), (True, True))

    # --- runtime 6-contract probe + @override sig gate ---
    hooks = ("wait_click_feature", "wait_feature", "find_one", "ocr", "wait_ocr", "box_of_screen",
             "in_team_and_world", "info_set", "sleep", "screenshot", "openF2Book", "click", "click_relative",
             "ensure_main", "send_key_down", "send_key_up", "width_of_screen", "log_info", "log_error",
             "handle_claim_button", "incr_drop", "click_on_book_target", "teleport_to_configured_boss",
             "teleport_to_configured_boss_and_prepare", "run", "combat_once", "click_configured_boss_level",
             "click_solo_challenge", "use_stamina", "open_daily", "farm_tacet",
             "farm_forgery", "farm_simulation", "get_nest_to_go", "combat_nest", "_travel_to_nest_or_skip",
             "run_capture_mode", "_make_nest_cache_key", "walk_to_treasure", "find_f_with_text", "pick_f", "wait_login")
    def _rt_world(*, drop_on=None, sig_ov=None):
        drop_on, sig_ov = drop_on or {}, sig_ov or {}
        nsrc = ("class _NB:\n    def find_nest(self):\n        counts = self.ocr(0.35, 0.25, 1, 0.96, match=self.count_re)\n"
                "        if denominator in ['24', '36', '48', '41']: return counts\n")
        if "NightmareNestTask.find_nest" in sig_ov:
            nsrc = nsrc.replace("def find_nest(self):", sig_ov["NightmareNestTask.find_nest"], 1)
        fn = tmpdir("nsrc-") / "NestSrc.py"; fn.write_text(nsrc, encoding="utf-8")
        sc = {}; exec(compile(nsrc, str(fn), "exec"), sc)
        bd = {m: (lambda self, *a, **k: None) for m in hooks}
        for m in ("handle_claim_button", "teleport_to_configured_boss", "teleport_to_configured_boss_and_prepare",
                  "click_configured_boss_level", "click_solo_challenge", "open_daily",
                  "get_nest_to_go", "run_capture_mode", "run", "wait_login"):
            bd[m] = lambda self: None
        bd.update(incr_drop=lambda self, dropped: None, click_on_book_target=lambda self, serial_number, total_number, structure=None: None,
                  combat_nest=lambda self, nest: None, _travel_to_nest_or_skip=lambda self, nest: None,
                  combat_once=lambda self, wait_combat_time=200, raise_if_not_found=True, target=False: None,
                  use_stamina=lambda self, once, must_use=0: (True, 0),
                  farm_tacet=lambda self, daily=False, used_stamina=0, config=None: None,
                  farm_forgery=lambda self, daily=False, used_stamina=0, config=None: None,
                  farm_simulation=lambda self, daily=False, used_stamina=0, config=None: None,
                  walk_to_treasure=lambda self, send_f=True, raise_if_not_found=True: None,
                  find_f_with_text=lambda self, target_text=None: None, pick_f=lambda self, handle_claim=True: None,
                  get_stamina=sig_ov.get("BaseWWTask.get_stamina", lambda self: (120, 0, 120)),
                  click_team_challenge=sig_ov.get("FarmEchoTask.click_team_challenge", lambda self: None))
        for m in drop_on.get("BaseWWTask", ()):
            bd.pop(m, None)
        BaseWW = type("BaseWWTask", (), bd)
        _sub = lambda cn, ex: type(cn, (BaseWW,), {**ex, **{m: None for m in drop_on.get(cn, ())}})
        mods, _, _ = _ok_task_mods(
            base_ww=BaseWW,
            farm_echo=_sub("FarmEchoTask", {"run": lambda self, retries=3: None,
                                            "click_team_challenge": sig_ov.get("FarmEchoTask.click_team_challenge", BaseWW.click_team_challenge)}),
            daily=_sub("DailyTask", {k: sig_ov.get(f"DailyTask.{k}", lambda self: 100) for k in ("get_total_daily_points", "claim_daily", "claim_battle_pass")}),
            nest=_sub("NightmareNestTask", {"find_nest": sc["_NB"].find_nest}),
            tacet=_sub("TacetTask", {}), forgery=_sub("ForgeryTask", {}), simulation=_sub("SimulationTask", {}),
            hwnd=type("HwndWindow", (), {"do_update_window_size": lambda self: None}),
            start_ctrl=type("StartController", (), {}),
        )
        with _with_modules(mods):
            return _overlay_ns({"__name__": "ark_overrides_rt_probe"})
    missing = _rt_world(drop_on={"BaseWWTask": ("incr_drop", "use_stamina", "combat_once", "open_daily")})
    check("missing upstream method cannot abort unrelated hooks",
          (all(k in missing["_applied"] for k in all_six),
           {x["what"] for x in missing["_skipped"]} >= {"TacetTask.use_stamina", "DailyTask.open_daily", "FarmEchoTask.incr_drop"}),
          (True, True))
    ns_ok = _rt_world()
    check("runtime 6 contracts ok", (all(k in ns_ok["_applied"] for k in all_six), ns_ok["_skipped"], ns_ok["_adapted"]), (True, [], []))
    ns_sig = _rt_world(sig_ov={
        "FarmEchoTask.click_team_challenge": lambda self, mode: None,
        "BaseWWTask.get_stamina": lambda self, region: (0, 0, 0),
        "DailyTask.get_total_daily_points": lambda self, strict: 0,
        "DailyTask.claim_daily": lambda self, idx: None,
        "DailyTask.claim_battle_pass": lambda self, season: None,
        "NightmareNestTask.find_nest": "def find_nest(self, tab):",
    })
    check("runtime sig mismatch blocks all 6", all(k not in ns_sig["_applied"] and any(k in s["what"] for s in ns_sig["_skipped"]) for k in all_six), True)
    for key, dm in (
        ("FarmEchoTask.click_team_challenge", {"FarmEchoTask": ("wait_click_feature",)}),
        ("BaseWWTask.get_stamina", {"BaseWWTask": ("wait_ocr",)}),
        ("DailyTask.get_total_daily_points", {"DailyTask": ("ocr",)}),
        ("DailyTask.claim_daily", {"DailyTask": ("openF2Book",)}),
        ("DailyTask.claim_battle_pass", {"DailyTask": ("ensure_main",)}),
        ("NightmareNestTask.find_nest", {"NightmareNestTask": ("_make_nest_cache_key",)}),
    ):
        ns_h = _rt_world(drop_on=dm)
        check(f"missing hook blocks {key}", any(key in s["what"] and "缺少必调支撑方法" in s["why"] for s in ns_h["_skipped"]), True)

    # --- BLOCKER-04 single-file, parts AST, install guard, pending, sha freshness, atomic report ---
    parts_dir = Path(ov.__file__).with_name("okww_files") / "parts"
    for name in ov.PART_FILES:
        ast.parse((parts_dir / name).read_text(encoding="utf-8"), filename=name)
    root = tmpdir("inst-")
    with _patched(ov, okww_running=lambda: False):
        line = ov.install(root)
        dest = ov.target(root)
        check("single file install & idempotency", (
            sorted(p.name for p in parts_dir.parent.iterdir() if p.name != "__pycache__"),
            [p.name for p in dest.parent.rglob("*.py")],
            "ok_tasks" in line, dest.read_text(encoding="utf-8") == ov.source_text(), ov.install(root),
            any(isinstance(n, ast.ClassDef) and n.name == "_Marker" for n in ast.parse(dest.read_text(encoding="utf-8")).body),
        ), (["parts"], ["ark_overrides.py"], True, True, "", True))
        # CRLF rewrite + mtime skip + running/unknown defer
        dest.write_bytes(ov.source_text().encode("utf-8").replace(b"\n", b"\r\n"))
        check("CRLF rewritten", bool(ov.install(root)) and dest.read_bytes() == ov.source_text().encode("utf-8"), True)
        os.utime(dest, (1_000_000_000, 1_000_000_000))
        check("same bytes preserves mtime", (ov.install(root), int(dest.stat().st_mtime)), ("", 1_000_000_000))
    dest.write_bytes(b"# old\n")
    ov._pending.clear()
    with _patched(ov, okww_running=lambda: True):
        l_run = ov.install(root)
        check("running defers install", (dest.read_bytes(), "正在运行" in l_run, ov._pending.get("dir")), (b"# old\n", True, root))
        check("retry_pending while running warns", "旧" in ov.retry_pending("发车前"), True)
    with _patched(ov, okww_running=lambda: None):
        ov._pending.clear()
        l_unk = ov.install(root)
        check("unknown fails closed", (dest.read_bytes(), "程序列表读不到" in l_unk, ov._pending.get("dir")), (b"# old\n", True, root))
    with _patched(ov, okww_running=lambda: False):
        check("retry_pending succeeds when stopped", ("ok_tasks" in ov.retry_pending("预更新后"), dest.read_text(encoding="utf-8") == ov.source_text(), ov._pending), (True, True, {}))
    # dispatch & preupdate call retry_pending
    order = []
    def _mas(path, body=None):
        if path == "/api/scripts/get": return {"data": {"s1": {"Info": {"Name": "OK-WW"}}}}
        if path == "/api/queue/get": return {"data": {"q1": {"Info": {"Name": "早班"}}}}
        order.append("dispatch"); return {"status": "success"}
    with _patched(ov, retry_pending=lambda w: order.append("retry") or "", drift_line=lambda *a: ""), \
            _patched(errwatch, system_shutting_down=lambda: False), \
            _patched(commands, _note_dispatch=lambda w: None, _mas=_mas), \
            _patched(preupdate, run_okww=lambda *a, **k: order.append("preupdate") or ""):
        commands.run_script("OK-WW"); commands._run_now("早班")
        boot_stages._preupdate_okww(types.SimpleNamespace(okww_dir=root, automas_dir=None, state_dir=tmpdir()),
                                    types.SimpleNamespace(send=lambda *a, **k: []), boot_stages.log, [])
    check("retry order across script/queue/preupdate", order, ["retry", "dispatch", "retry", "dispatch", "preupdate", "retry"])

    # --- okww_running & python_processes ---
    with _patched(C, IS_WINDOWS=True), _patched(procs, python_processes=lambda **k: [(1, r"D:\ark\okww\data\apps\ok-ww\python\pythonw.exe main.py")]):
        check("okww_running True", ov.okww_running(), True)
    with _patched(C, IS_WINDOWS=True), _patched(procs, python_processes=lambda **k: [(1, r"D:\ark\automas\python.exe"), (2, r"C:\Program Files\ArkRelay\python.exe dispatch_guard.py start OK-WW")]):
        check("okww_running False", ov.okww_running(), False)
    with _patched(C, IS_WINDOWS=True), _patched(procs, python_processes=lambda **k: None):
        check("okww_running None", ov.okww_running(), None)
    qs = []
    with _patched(winproc, find_by_name=lambda names, **k: (qs.append(tuple(names)), (winproc.ProcState.GONE, []))[1]):
        procs.python_processes(hosts=C.PYTHON_HOSTS); procs.python_processes()
    check("python_processes hosts", ("pythonw.exe" in qs[0] and "python.exe" in qs[0], qs[1]), (True, ("python.exe",)))

    # --- boot_stages._stage_patch_okww failure routes + N6/N7 pre-compile plain Chinese ---
    parts_cp = tmpdir("parts-cp-") / "parts"; shutil.copytree(ov._PARTS_DIR, parts_cp)
    master = tmpdir("m-"); real_write = ov.atomic_write_text
    with _patched(ov, _PARTS_DIR=parts_cp, okww_running=lambda: False, REPORT=tmpdir() / "r.json",
                  MASTER_POINTER=tmpdir() / "ptr.txt", master_config_dir=lambda *a: master):
        notes = Notes2()
        boot_stages._stage_patch_okww(types.SimpleNamespace(okww_dir=tmpdir(), automas_dir=None, state_dir=tmpdir()), notes, boot_stages.log)
        check("healthy boot -> 🩹 log", (notes.sent[0][0].startswith("🩹"), route_of(notes.sent[0][0], alert=notes.sent[0][2])), (True, "log"))
        for bad_cfg, bad_w, bad_m in (
            (None, real_write, lambda *a: master),
            (tmpdir(), lambda p, t, newline=None: (_ for _ in ()).throw(OSError(13, "denied")), lambda *a: master),
            (tmpdir(), lambda p, t, newline=None: real_write(p, t + "x", newline), lambda *a: master),
            (tmpdir(), real_write, lambda *a: None),
        ):
            n2 = Notes2()
            with _patched(ov, atomic_write_text=bad_w, master_config_dir=bad_m, MASTER_POINTER=tmpdir() / "p.txt"):
                boot_stages._stage_patch_okww(types.SimpleNamespace(okww_dir=bad_cfg, automas_dir=None, state_dir=tmpdir()), n2, boot_stages.log)
            check("fault routes to group", (n2.sent[0][0].startswith("⚠️"), route_of(n2.sent[0][0], alert=n2.sent[0][2])), (True, "group"))
        tp = parts_cp / "echo_nest.py.txt"; bak = tp.read_bytes()
        for label, mutate in (("N6 syntax", lambda: tp.write_bytes(bak + b"\ndef bad(:\n")),
                              ("N7 utf8", lambda: tp.write_bytes(b"\xff\xfe" + bak)),
                              ("N7 missing", lambda: tp.unlink())):
            mutate()
            dst_d = tmpdir("bad-part-")
            msg = str(_caught(ov.OverlayTrouble, ov.install, dst_d, default=""))
            tp.write_bytes(bak)
            check(f"{label} blocked & plain", (bool(msg), ov.target(dst_d).exists(), texts.plain(msg)), (True, False, []))

    # --- overlay_sha freshness (#208) + atomic report write + report_line plain ---
    sha_r = tmpdir("sha-")
    with _patched(ov, okww_running=lambda: False, REPORT=tmpdir("rep-") / "ark-okww-overlay.json"):
        ov.install(sha_r)
        sdest = ov.target(sha_r); cur_sha = ov.file_sha(sdest); m0 = sdest.stat().st_mtime
        for payload, mt in (
            ({"applied": [], "skipped": [{"what": "DailyTask.get_total_daily_points", "why": "x"}], "overlay_sha": "0" * 16, "written_ts": m0}, m0),
            ({"applied": [], "skipped": [{"what": "DailyTask.get_total_daily_points", "why": "x"}], "overlay_sha": "0" * 16, "written_ts": m0}, m0 + 30),
            ({"applied": ["NightmareNestTask.find_nest"], "skipped": [{"what": "BaseWWTask.get_stamina", "why": "x"}]}, m0 + 30),
        ):
            ov.REPORT.write_text(json.dumps(payload), encoding="utf-8"); os.utime(ov.REPORT, (mt, mt))
            check("stale report ignored", (ov.report_line(sha_r), ov.nest_patch_present(sha_r)), ("", None))
        # Real _write_report produces matching sha + atomic retry/rollback
        rns = {"__name__": "ark_overrides_atomic", "__file__": str(sdest)}
        exec(compile(sdest.read_text(encoding="utf-8"), str(sdest), "exec"), rns)
        rns["REPORT"] = str(ov.REPORT); rns["_applied"][:] = ["NightmareNestTask.find_nest"]
        rns["_skipped"][:] = [{"what": "DailyTask.claim_daily", "why": "上游参数变了"}]
        calls = {"n": 0}
        def _flaky_replace(src_p, dst_p):
            calls["n"] += 1
            if calls["n"] == 1:
                raise PermissionError(13, "busy")
            os.replace(src_p, dst_p)
        rns["os"] = types.SimpleNamespace(name="nt", fdopen=os.fdopen, fsync=os.fsync, replace=_flaky_replace, unlink=os.unlink)
        rns["time"] = types.SimpleNamespace(sleep=lambda _s: None, time=time.time)
        rns["_write_report"]("")
        raw_rep = json.loads(ov.REPORT.read_text(encoding="utf-8"))
        os.utime(sdest, (time.time() + 60, time.time() + 60))
        check("matching sha survives touch & atomic retry", (
            raw_rep.get("overlay_sha"), calls["n"], list(ov.REPORT.parent.glob("*.tmp")),
            "每日活跃领奖" in ov.report_line(sha_r), ov.nest_patch_present(sha_r),
        ), (cur_sha, 2, [], True, True))
        # Permanent replace error keeps old report & cleans temp
        rns["os"] = types.SimpleNamespace(name="nt", fdopen=os.fdopen, fsync=os.fsync,
                                          replace=lambda *a: (_ for _ in ()).throw(PermissionError("locked")), unlink=os.unlink)
        rns["_write_report"]("ignored")
        check("permanent replace fail keeps old & cleans tmp", (json.loads(ov.REPORT.read_text(encoding="utf-8"))["overlay_sha"],
              list(ov.REPORT.parent.glob("*.tmp"))), (cur_sha, []))
        # All report_line payloads 100% plain Chinese
        for payload in (
            {"applied": [], "skipped": [{"what": "FarmEchoTask.click_team_challenge", "why": "TypeError: x"}]},
            {"applied": [], "skipped": [{"what": "UnknownTask.fn", "why": "raw"}]},
            {"applied": [], "skipped": [], "adapted": [{"what": "NightmareNestTask.find_nest", "why": "top=0.13"}]},
            {"applied": [], "skipped": [], "error": "Traceback:\nImportError: no ok"},
            {"applied": ["FarmEchoTask.handle_claim_button"], "skipped": [], "error": "KeyError: 'x'"},
        ):
            ov.REPORT.write_text(json.dumps(payload), encoding="utf-8")
            rl = ov.report_line()
            check("report_line plain", (bool(rl), texts.plain(rl)), (True, []))

    # --- 30 _TARGET_CN + PATCH_COVERAGE/BEHAVIOUR_TESTS parity + _parse_stamina/_confirm_solo/_read_stamina ---
    src_ov = ov.source_text()
    sites = [f"{c}.{m}" for c, m in ov._SITE.findall(src_ov)]
    check("30 mount sites all plain CN", (
        len(sites), [s for s in sites if s not in ov._TARGET_CN],
        {k: texts.plain(v) for k, v in ov._TARGET_CN.items() if texts.plain(v)},
    ), (30, [], {}))
    bound = {f"{c}.{m}" for c, m in re.findall(r'@override\((\w+), "(\w+)"', src_ov)}
    bound |= {f"{c}.{m}" for c, m in re.findall(r'_farm_hook\((\w+), "(\w+)"\)', src_ov)}
    labels = {lbl for lbl, *_ in outcome._PATCH_EFFECTS} | {"无音区改动在跑（结算页留图）"}
    tdir = Path(__file__).resolve().parent
    for key in sorted(bound):
        cov, tst = key in outcome.PATCH_COVERAGE, key in outcome.BEHAVIOUR_TESTS
        check(f"{key} covered or tested", cov or tst, True)
        if cov:
            check(f"{key} label exists", outcome.PATCH_COVERAGE[key] in labels, True)
        if tst:
            f = tdir / outcome.BEHAVIOUR_TESTS[key]
            check(f"{key} test file exists", f.is_file() and key.split(".")[1] in f.read_text(encoding="utf-8"), True)
    check("no stale coverage entries", sorted((set(outcome.PATCH_COVERAGE) | set(outcome.BEHAVIOUR_TESTS)) - bound), [])
    check("no execute override hook", bool(re.search(r"""start_controller\w*\s*\.\s*execute\b|override\([^)]*["']execute["']""",
                                                     src_ov.split("# The launch-argument hook")[0])), False)
    # _parse_stamina, _confirm_solo, _read_stamina, latest_okww_run_log
    ns = _overlay_ns()
    check("_parse_stamina", (ns["_parse_stamina"](["55", "240/240", "+"]), ns["_parse_stamina"](["55", "240", "/", "240"]),
                             ns["_parse_stamina"](["240", "55"]), ns["_parse_stamina"](["0/240"])),
          ((240, 55), (240, 55), None, (0, 0)))
    class _SoloT:
        def __init__(self, frames, start_after=None, strip=None):
            self.frames, self.start_after, self.strip = frames, start_after, list(strip or [])
            self.clicks, self.logs, self.shots, self.slept = [], [], [], 0
        def wait_feature(self, _n, **k): return self.start_after is not None and len(self.clicks) >= self.start_after
        def box_of_screen(self, *xy): return xy
        def ocr(self, box=None): return self.frames(box)
        def wait_ocr(self, *b, **k): return self.strip.pop(0) if self.strip else []
        def click_box(self, b, after_sleep=0): self.clicks.append((b.x + b.width // 2, b.y + b.height // 2))
        def screenshot(self, n): self.shots.append(n)
        def log_info(self, m): self.logs.append(m)
        def sleep(self, s): self.slept += s
    sb = _Box("单人挑战", 1474, 965, 124, 36)
    t1 = _SoloT(lambda b: [sb], start_after=1)
    t3 = _SoloT(lambda b: [sb])
    check("_confirm_solo", (
        (ns["_confirm_solo"](_SoloT(lambda b: [sb], start_after=0)),),
        (ns["_confirm_solo"](t1), t1.clicks, t1.shots),
        (ns["_confirm_solo"](t3), len(t3.clicks)),
        ns["_confirm_solo"](_SoloT(lambda b: [_Box("结晶波片不足，无法获取奖励")])),
    ), ((0,), (1, [(1536, 983)], ["solo_retry_1"]), (3, 3), 0))
    ts1 = _SoloT(None, strip=[[_Box("55", 1351), _Box("/240", 1600), _Box("240", 1551)]])
    ts2 = _SoloT(None, strip=[[_Box("240")], [_Box("55"), _Box("240/240", 5)]])
    ts3 = _SoloT(None, strip=[])
    check("_read_stamina", (ns["_read_stamina"](ts1, False), (ns["_read_stamina"](ts2, True), ts2.slept),
                            (ns["_read_stamina"](ts3, True), ts3.slept, ts3.shots)),
          ((240, 55), ((240, 55), 1), (None, 4, ["stamina_error"])))
    hist = tmpdir("hist-"); d1 = hist / "2026-09-12" / "wuwa"; d2 = hist / "2026-09-13" / "wuwa"
    d1.mkdir(parents=True); d2.mkdir(parents=True)
    (d1 / "OK-WW-05-20-09.log").write_text("old\n", encoding="utf-8")
    (d2 / "OK-WW-05-19-22.log").write_text("new\n", encoding="utf-8")
    os.utime(d1 / "OK-WW-05-20-09.log", (time.time() - 86400, time.time() - 86400))
    got_l = outcome.latest_okww_run_log(hist)
    check("latest_okww_run_log", (outcome.latest_okww_run_log(hist / "nope"), got_l[0].name, got_l[1]), (None, "OK-WW-05-19-22.log", "new\n"))


# =============================================================================
# 6. Signature compatibility mathematical fuzz gate (N1-N5, 80+ upstream, 5x5 matrix)
# =============================================================================

def _part_sig_compat_fuzz_gate():
    """Exhaustive 5-kind signature compatibility gate: AST vs runtime parity & true call equivalence."""
    from ark_relay.core import texts
    from ark_relay.features import okww_overlay as ov

    ns_rt = _overlay_ns({"__name__": "ark_overrides_sig_gate"})
    rt_compat = ns_rt["check_sig_compat"]

    def _dual(u_src, o_src):
        u_ast, o_ast = ast.parse(u_src).body[0], ast.parse(o_src).body[0]
        l1, l2 = {}, {}
        exec(u_src, {}, l1); exec(o_src, {}, l2)
        return ov._ast_sig_mismatch(u_ast, o_ast), ns_rt["_sig_mismatch"](l1["f"], l2["f"])

    for title, u_src, o_src, expect_ok in (
        ("N1 *args", "def f(self, *args): pass", "def f(self): pass", False),
        ("N2 **kw", "def f(self, **kw): pass", "def f(self): pass", False),
        ("N3 rename", "def f(self, tries): pass", "def f(self, retries): pass", False),
        ("N5-i pos-only", "def f(self, x, /): pass", "def f(self, y): pass", True),
        ("N5-ii kw-only->pk", "def f(self, *, x): pass", "def f(self, x): pass", True),
        ("ko->opt pk", "def f(self, a=1, *, x): pass", "def f(self, a=1, x=None): pass", True),
        ("pk shift", "def f(self, a=1, *, x): pass", "def f(self, x, a=1): pass", False),
        ("*a+**kw prefix", "def f(self, *a, **kw): pass", "def f(self, x=1, *a, **kw): pass", False),
        ("*a+**kw ko-opt", "def f(self, *a, **kw): pass", "def f(self, *a, x=1, **kw): pass", True),
        ("pk->po", "def f(self, x): pass", "def f(self, x, /, **kw): pass", False),
        ("pk->ko", "def f(self, x): pass", "def f(self, *, x): pass", False),
        ("index shift", "def f(self, a=1, b=2): pass", "def f(self, a=1, c=0, b=2): pass", False),
        ("po+**kw ok", "def f(self, a, /, **kw): pass", "def f(self, y, /, **kw): pass", True),
        ("po+**kw conflict", "def f(self, a, /, **kw): pass", "def f(self, y, **kw): pass", False),
    ):
        sw, rw = _dual(u_src, o_src)
        check(f"sig({title})", (sw == rw, (sw == "") == expect_ok, texts.plain(sw)), (True, True, []))

    inst_dir = fx_dir(Path(__file__), "gamesim") / "upstream" / "okww-v3.7.14-beta.2" / "src" / "task"
    pass_ast = ast.parse("def _wrap(self, *a, **kw): pass").body[0]
    pass_fn = lambda self, *a, **kw: None
    checked, bad = 0, []
    for fname in ("BaseWWTask", "FarmEchoTask", "NightmareNestTask", "DailyTask"):
        for cls_n in (n for n in ast.parse((inst_dir / f"{fname}.py.txt").read_text(encoding="utf-8")).body if isinstance(n, ast.ClassDef)):
            for fn_n in (f for f in cls_n.body if isinstance(f, ast.FunctionDef)):
                loc = {}
                try:
                    exec(f"def _f({ast.unparse(fn_n.args)}): pass", {}, loc)
                except Exception:
                    continue
                checked += 1
                s_r, r_r = ov._ast_sig_mismatch(fn_n, pass_ast), ns_rt["_sig_mismatch"](loc["_f"], pass_fn)
                if s_r or r_r:
                    bad.append((f"{cls_n.name}.{fn_n.name}", s_r, r_r))
    check(f"N4 {checked} real upstream methods x passthrough", (checked >= 80, bad), (True, []))

    P = inspect.Parameter
    PO, PK, VP, KO, VK = P.POSITIONAL_ONLY, P.POSITIONAL_OR_KEYWORD, P.VAR_POSITIONAL, P.KEYWORD_ONLY, P.VAR_KEYWORD
    pos_specs = [[]]
    for n in (1, 2):
        for names in itertools.permutations(("a", "b"), n):
            for kinds in itertools.product((PO, PK), repeat=n):
                if any(kinds[k] == PO and kinds[k - 1] == PK for k in range(1, n)):
                    continue
                for reqs in itertools.product((True, False), repeat=n):
                    if any(reqs[k] and not reqs[k - 1] for k in range(1, n)):
                        continue
                    pos_specs.append([P(nm, kd, default=(P.empty if rq else 0)) for nm, kd, rq in zip(names, kinds, reqs, strict=True)])
    items = []
    for pos in pos_specs:
        rem = [nm for nm in ("a", "b") if nm not in {p.name for p in pos}]
        ko_c = [[]] + [[P(nm, KO, default=(P.empty if rq else 0)) for nm, rq in zip(sub, reqs, strict=True)]
                       for r in range(1, len(rem) + 1) for sub in itertools.combinations(rem, r)
                       for reqs in itertools.product((True, False), repeat=r)]
        for hs in (False, True):
            for ko in ko_c:
                for hk in (False, True):
                    ps = list(pos) + ([P("args", VP)] if hs else []) + list(ko) + ([P("kw", VK)] if hk else [])
                    sig = inspect.Signature(ps)
                    src_f = f"def _f{sig}: pass"
                    loc = {}; exec(src_f, {}, loc)
                    items.append((sig, ov._ast_func_to_signature(ast.parse(src_f).body[0]), loc["_f"]))
    def _valid_calls(sig, fn_obj):
        ps = list(sig.parameters.values())
        max_n = 4 if any(p.kind == VP for p in ps) else sum(1 for p in ps if p.kind in (PO, PK))
        kw_pool = {p.name for p in ps if p.kind in (PK, KO)} | ({"a", "b", "c"} if any(p.kind == VK for p in ps) else set())
        kw_l, out = sorted(kw_pool), []
        for n in range(max_n + 1):
            pa = tuple(range(n))
            for r in range(len(kw_l) + 1):
                for ks in itertools.combinations(kw_l, r):
                    ka = {k: 100 + i for i, k in enumerate(ks)}
                    try:
                        fn_obj(*pa, **ka); out.append((pa, ka))
                    except TypeError:
                        pass
        return out
    calls_c = [_valid_calls(s, f) for s, _, f in items]
    pk_idx = [{p.name: i for i, p in enumerate(p for p in s.parameters.values() if p.kind in (PO, PK)) if p.kind == PK}
              for s, _, _ in items]
    step = max(1, len(items) // 84)
    idx = list(range(0, len(items), step))
    parity = truth = non_plain = total = 0
    for iu in idx:
        u_s, u_a, _ = items[iu]; u_c, u_pk = calls_c[iu], pk_idx[iu]
        for io in idx:
            o_s, o_a, o_f = items[io]; o_pk = pk_idx[io]
            total += 1
            sw, rw = ov.check_sig_compat(u_a, o_a), rt_compat(u_s, o_s)
            parity += (sw != rw)
            non_plain += bool(sw and texts.plain(sw))
            ok = not any(o_pk[nm] != i for nm, i in u_pk.items() if nm in o_pk)
            if ok:
                for pa, ka in u_c:
                    try:
                        o_f(*pa, **ka)
                    except TypeError:
                        ok = False; break
            truth += ((sw == "") != ok)
    check(f"5x5 fuzz ({total} pairs)", (total >= 4000, parity, truth, non_plain), (True, 0, 0, 0))


# =============================================================================
# 7. Daily activity chests (#181/#186) & Battle Pass retry/Alt-finally/closed-season
# =============================================================================

def _part_daily_chests_and_battle_pass():
    """Battle pass retry/Alt cleanup/closed season + daily activity chest OCR & tick verification."""
    import numpy as np
    from PIL import Image
    from ark_relay.core import texts
    from ark_relay.features import outcome

    HERE = Path(__file__).resolve().parent
    ns = _overlay_ns({"__name__": "ark_overrides_daily_bp"})

    # --- battle pass claim, retry, alt-finally, contract install, closed season ---
    UP_DAILY = _upstream("v3.7.14-beta.2", "DailyTask")
    def _bp_span(txt):
        cls = next(n for n in ast.parse(txt).body if isinstance(n, ast.ClassDef) and n.name == "DailyTask")
        fn = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == "claim_battle_pass")
        return fn.lineno - 1, fn.end_lineno
    def _up_bp(txt=UP_DAILY):
        s, e = _bp_span(txt)
        sc = {"re": re}
        exec(compile(textwrap.dedent("".join(txt.splitlines(keepends=True)[s:e])), "DailyTask.py", "exec"), sc)
        return sc["claim_battle_pass"]

    class _BPGame:
        def __init__(self, opens, level="37", icon=(0.86, 0.05)):
            self.opens, self.icon, self.level, self.page = list(opens), icon, level, False
            self.acts, self.logs, self.errors, self.shots = [], [], [], []
        def send_key_down(self, k): self.acts.append(("down", k))
        def send_key_up(self, k): self.acts.append(("up", k))
        def sleep(self, s): self.acts.append(("sleep", s))
        def click_relative(self, x, y, **kw):
            self.acts.append(("click_relative", x, y, tuple(sorted(kw.items()))))
            if (x, y) == self.icon:
                self.page = self.opens.pop(0) if self.opens else False
        def click(self, x, y, **kw): self.acts.append(("click", x, y, tuple(sorted(kw.items()))))
        def wait_ocr(self, x, y, tx, ty, match=None, post_action=None, **kw):
            self.acts.append(("wait_ocr", x, y, tx, ty, match.pattern if match else None, post_action is not None, tuple(sorted(kw.items()))))
            if post_action is not None and self.page:
                post_action()
            return [_Box(self.level)] if self.page else None
        def ocr(self, *a, **kw): return [_Box("先约电台" if self.page else "大世界")]
        def box_of_screen(self, *a): return a
        def screenshot(self, n): self.shots.append(n)
        def ensure_main(self, *a, **kw): self.page = False; self.acts.append(("ensure_main",))
        def log_info(self, m, **kw): self.logs.append(m)
        def log_error(self, m, *a, **kw): self.errors.append(m)
        def tr(self, m): return m

    as_log = lambda g: "\n".join(
        [f"2026-10-12 09:30:{i:02d},000 INFO TaskExecutor DailyTask:{m}" for i, m in enumerate(g.logs)]
        + [f"2026-10-12 09:31:{i:02d},000 ERROR TaskExecutor DailyTask:{m} " for i, m in enumerate(g.errors)]
    ) + "\n"
    up, ours = _BPGame([True]), _BPGame([True])
    _up_bp()(up); ok_first = ns["_claim_battle_pass_checked"](ours)
    check("bp open first try matches upstream", (
        ok_first,
        [a for a in ours.acts if a[0] != "sleep"] == [a for a in up.acts if a[0] != "sleep"],
        ours.shots, ours.errors, ours.logs[-1],
        [(x.label, x.ok, x.detail) for x in outcome.battle_pass_checks(as_log(ours))],
    ), (True, True, [], [], f"{ns['BATTLE_PASS_OK']}37）", [(texts.OKWW_BATTLE_PASS_LABEL, True, "")]))
    g_retry = _BPGame([False, True]); ok_retry = ns["_claim_battle_pass_checked"](g_retry)
    g_miss = _BPGame([False, False]); ok_miss = ns["_claim_battle_pass_checked"](g_miss)
    g_closed = _BPGame([False, False])
    g_closed.ocr = lambda *a, **kw: [_Box("提示"), _Box("当前先约电台各频道暂未开播，请于下期先约电台频道开启时间段内进入。")]
    ok_closed = ns["_claim_battle_pass_checked"](g_closed)
    check("bp retry, both-miss & closed-season (#279)", (
        ok_retry, ok_miss, ok_closed,
        len([a for a in g_retry.acts if a[:3] == ("click_relative", 0.86, 0.05)]), g_retry.shots, g_retry.errors,
        [(x.ok, x.detail) for x in outcome.battle_pass_checks(as_log(g_retry))],
        len([a for a in g_miss.acts if a[:3] == ("click_relative", 0.86, 0.05)]), g_miss.shots, g_miss.errors,
        [(x.ok, x.detail) for x in outcome.battle_pass_checks(as_log(g_miss))],
        len([a for a in g_closed.acts if a[:3] == ("click_relative", 0.86, 0.05)]), g_closed.shots, g_closed.errors,
        outcome.unregistered("OK-WW", as_log(g_closed)),
        [(x.label, x.ok, x.kind) for x in outcome.battle_pass_checks(as_log(g_closed))],
    ), (True, False, False, 2, ["battle_pass_unopened_1"], [], [(True, texts.OKWW_BATTLE_PASS_RETRIED)],
        2, ["battle_pass_unopened_1", "battle_pass_unopened_2"], ["can not battle pass, maybe ended"],
        [(False, texts.OKWW_BATTLE_PASS_FAILED)],
        1, [], [], [], [(texts.OKWW_BATTLE_PASS_CLOSED, True, outcome.SKIPPED)]))
    # v3.8.35 DailyTask.run logs Daily tasks finished... when claim_battle_pass returns False:
    # closed season stays clean (daily done + BP skipped), real miss still alarms on BP, upstream warning caught.
    no_bp_line = "2026-12-20 09:32:32,335 WARNING TaskExecutor DailyTask:Daily tasks finished. Battle Pass rewards skipped because the page was not detected.\n"
    closed_v3835 = (
        "2026-12-20 09:32:29,000 INFO TaskExecutor DailyTask:战令没领到：战令页开了两次都没读到等级数字（暂未开播）\n"
        + no_bp_line
    )
    miss_v3835 = as_log(g_miss) + no_bp_line
    up_warn_v3835 = (
        "2026-12-20 09:32:29,000 WARNING TaskExecutor DailyTask:Battle Pass page not detected. Skipping rewards.\n"
        + no_bp_line
    )
    zh_v3835 = (
        "2026-12-20 09:32:29,000 WARNING TaskExecutor DailyTask:未识别到先约电台页面，跳过奖励领取。\n"
        "2026-12-20 09:32:32,335 WARNING TaskExecutor DailyTask:每日任务已结束。未识别到先约电台页面，已跳过奖励领取。\n"
    )
    check("bp v3.8.35 daily-finished-without-bp handling", (
        outcome.summarize(outcome.okww_checks(closed_v3835, expect_nest=False, expect_stamina=False), "OK-WW"),
        [(c.label, c.ok) for c in outcome.okww_checks(miss_v3835, expect_nest=False, expect_stamina=False)],
        [(c.label, c.ok) for c in outcome.okww_checks(up_warn_v3835, expect_nest=False, expect_stamina=False)],
        [(c.label, c.ok) for c in outcome.okww_checks(zh_v3835, expect_nest=False, expect_stamina=False)],
    ), (None,
        [("每日任务跑完", True), (texts.OKWW_BATTLE_PASS_LABEL, False)],
        [("每日任务跑完", True), (texts.OKWW_BATTLE_PASS_LABEL, False)],
        [("每日任务跑完", True), (texts.OKWW_BATTLE_PASS_LABEL, False)]))
    # Alt key always released on exception
    class _AltCrash:
        def __init__(self): self.events = []
        def send_key_down(self, k): self.events.append(("down", k))
        def send_key_up(self, k): self.events.append(("up", k))
        def sleep(self, _s): pass
        def click_relative(self, *a, **k): self.events.append(("click",)); raise RuntimeError("window gone")
        def log_info(self, *a, **k): pass
        def tr(self, m): return m
    ac = _AltCrash()
    check("Alt released on click_relative crash", (_raises(RuntimeError, ns["_claim_battle_pass_checked"], ac), ac.events),
          (True, [("down", "alt"), ("click",), ("up", "alt")]))
    # Contract install & fallback to upstream
    def _inst_bp(txt, drop=()):
        attrs = {m: (lambda self, *a, **k: None) for m in ("send_key_down", "send_key_up", "click_relative", "click", "wait_ocr", "ensure_main") if m not in drop}
        D = type("DailyTask", (), attrs)
        s, e = _bp_span(txt)
        fp = tmpdir("bp-") / "daily.py"
        fp.write_text("import re\n\n\nclass DailyTask:\n" + "".join(txt.splitlines(keepends=True)[s:e]), encoding="utf-8")
        sc = {}; exec(compile(fp.read_text(encoding="utf-8"), str(fp), "exec"), sc)
        D.claim_battle_pass = sc["DailyTask"].claim_battle_pass
        mods, _, _ = _ok_task_mods(daily=D)
        with _with_modules(mods):
            n = _overlay_ns({"__name__": "ark_overrides_bp_inst"})
            n["_applied"].clear(); n["_skipped"].clear(); n["_install_battle_pass"]()
            return n, D
    n_ok, D_ok = _inst_bp(UP_DAILY.replace("    def claim_battle_pass(self):\n", "    def claim_battle_pass(self):\n        # c\n", 1))
    n_drop, D_drop = _inst_bp(UP_DAILY.replace("0.86, 0.05", "0.87, 0.05"), drop=("ensure_main",))
    n_sig, _ = _inst_bp(UP_DAILY.replace("def claim_battle_pass(self):", "def claim_battle_pass(self, season):"))
    gd = _BPGame([True], icon=(0.87, 0.05)); D_drop.claim_battle_pass(gd)
    check("bp install contract", (
        n_ok["_applied"], len(n_drop["_skipped"]),
        [(x.ok, x.detail) for x in outcome.battle_pass_checks(as_log(gd))],
        n_sig["_applied"], len(n_sig["_skipped"]),
    ), (["DailyTask.claim_battle_pass"], 1, [(False, texts.OKWW_BATTLE_PASS_UNCHECKED)], [], 1))
    # Closed season (11-11 fixture) vs real 09-29 miss & 10-06 clean log
    REAL_1111 = (fx_dir(HERE, "fixtures") / "okww-1111-battle-pass-closed.log").read_text(encoding="utf-8")
    OLD_1006 = (fx_dir(HERE, "fixtures") / "okww-1006-run.log").read_text(encoding="utf-8", errors="replace")
    from ark_relay.core import collector
    def verdicts(log):
        daily = outcome.okww_checks(log, expect_nest=False, expect_stamina=False)
        with _patched(collector, _log_text=lambda _: log):
            def judge(script):
                return collector._judge_result({"general_result": "在完成任务前退出"}, None, script + "-09-27-52")[2]
            return (next(c.ok for c in daily if c.label == "每日任务跑完"), judge("OK-WW"), judge("other"))
    changed = OLD_1006.replace("Daily Task Completed", "DailyTask finished")
    stamp = "2026-10-06 09:27:52,233 "
    for desc, log, ok in (
        ("10/06 renamed", changed, True), ("3.8.35", no_bp_line, True),
        ("other executor", changed.replace("TaskExecutor DailyTask:", "TaskExecutor OtherTask:"), False),
        ("truncated", changed.split("Successfully Executed Task,")[0], False),
        ("wrong order", changed.replace("claim mail", "claim other"), False),
        ("later launch", changed + "\n" + stamp + "INFO MainThread ok:pyappify 1", False),
        ("error", stamp + "ERROR TaskExecutor DailyTask:Daily Task Completed", False),
        ("stack", stamp + "ERROR TaskExecutor DailyTask:oops\nDaily Task Completed", False),
        ("ocr", stamp + "INFO TaskExecutor OCR:Daily Task Completed", False),
        ("changelog", stamp + "INFO MainThread ok:Daily Task Completed", False),
    ):
        check("daily and exit race / " + desc, verdicts(log), (ok, ok, False))
    c11 = outcome.battle_pass_checks(REAL_1111)
    ch11 = outcome.okww_checks(REAL_1111, expect_nest=False, expect_stamina=False)
    check("bp closed season & old log", (
        [(x.label, x.ok, x.kind) for x in c11],
        outcome.summarize(ch11, "OK-WW"),
        "按周期今天不跑：" + texts.OKWW_BATTLE_PASS_CLOSED in outcome.summarize(ch11 + [outcome.Check("他", False, "错")], "OK-WW"),
        outcome.battle_pass_checks(OLD_1006),
        {c.label: c.ok for c in outcome.patch_effect_checks(as_log(ours))}.get("战令改动在跑（没打开时同一趟再开一次）"),
    ), ([(texts.OKWW_BATTLE_PASS_CLOSED, True, outcome.SKIPPED)], None, True, [], True))

    # --- daily activity chests (real PNG fixtures + #181 + #186) ---
    ROW = np.array(Image.open(fx_dir(HERE, "fixtures") / "ww-daily-80-1010-row.png").convert("RGB"))
    ROW11 = np.array(Image.open(fx_dir(HERE, "fixtures") / "ww-daily-140-1011-row.png").convert("RGB"))
    H, W = ROW.shape[:2]
    pbox = lambda nm, x0, y0, x1, y1, pad=0: _Box(nm, x0 - pad, y0 - pad, x1 - x0 + 1 + 2 * pad, y1 - y0 + 1 + 2 * pad)
    GLYPHS = {20: (592, 93, 615, 112), 40: (884, 93, 907, 112), 60: (1177, 93, 1201, 112), 80: (1471, 93, 1493, 112), 100: (1749, 93, 1787, 112)}
    GLYPHS11 = {20: (683, 174, 711, 193), 40: (937, 174, 967, 193), 60: (1193, 174, 1222, 193), 80: (1449, 174, 1478, 193), 100: (1690, 174, 1734, 193)}
    LABELS = [pbox(str(t), *g, pad=4) for t, g in GLYPHS.items()]
    LABELS11 = [pbox(str(t), *g, pad=4) for t, g in GLYPHS11.items()]
    DECOYS = [pbox("80", 225, 15, 280, 65), pbox("20", 180, 2, 205, 14)]
    labels = ns["tier_labels"](LABELS + DECOYS, H)
    step = ns["tier_step"](labels)
    chest = {t: ns["chest_at"](labels, step, t) for t in labels}
    scores = ns["tier_scores"](ROW.mean(axis=2), labels, step)
    small = np.array(Image.fromarray(ROW).resize((W * 3 // 5, H * 3 // 5))).mean(axis=2)
    lab_s = {t: (x * 0.6, y * 0.6) for t, (x, y) in labels.items()}
    sc_s = ns["tier_scores"](small, lab_s, ns["tier_step"](lab_s))
    lab11 = ns["tier_labels"](LABELS11, ROW11.shape[0]); step11 = ns["tier_step"](lab11)
    ch11 = {t: ns["chest_at"](lab11, step11, t) for t in lab11}
    sc11 = ns["tier_scores"](ROW11.mean(axis=2), lab11, step11)
    check("real chest screenshots (1010, 0.6x scale, 1011 preview)", (
        sorted(labels), [scores[t] >= ns["_CHECKED_MIN"] for t in (20, 40, 60, 80, 100)],
        [sc_s[t] >= ns["_CHECKED_MIN"] for t in (20, 40, 60, 80, 100)],
        [sc11[t] >= ns["_CHECKED_MIN"] for t in (20, 40, 60, 80, 100)],
    ), ([20, 40, 60, 80, 100], [True, True, True, True, False], [True, True, True, True, False], [True] * 5))
    R = 46
    cx100, cy100 = (round(v) for v in chest[100])
    UNCLAIMED = ROW[cy100 - R:cy100 + R, cx100 - R:cx100 + R].copy()
    CLAIMED = {t: ROW[round(chest[t][1]) - R:round(chest[t][1]) + R, round(chest[t][0]) - R:round(chest[t][0]) + R].copy() for t in (20, 40, 60, 80)}
    def _morning():
        img = ROW.copy()
        for t in (20, 40, 60, 80):
            x, y = (round(v) for v in chest[t]); img[y - R:y + R, x - R:x + R] = UNCLAIMED
        return img
    class _ChestGame:
        def __init__(self, frame, points="80", takes=True, ocr_labels=None, chests=None, points_boxes=None, lost_after_click=False):
            self.frame, self.points, self.takes, self.points_boxes = frame, points, takes, points_boxes
            self.ocr_labels = LABELS + DECOYS if ocr_labels is None else ocr_labels
            self.chests, self.lost = chest if chests is None else chests, lost_after_click
            self.clicks, self.logs = [], []
        def next_frame(self): return self.frame
        def ocr(self, *a, match=None, **k):
            if match is not None and "100" in match.pattern:
                boxes = [] if (self.lost and self.clicks) else self.ocr_labels
            elif self.points_boxes is not None:
                boxes = self.points_boxes
            else:
                boxes = [pbox(self.points, 225, 15, 280, 65)] if self.points else []
            return [b for b in boxes if isinstance(b.name, str) and re.search(match, b.name)] if match is not None else boxes
        def click_relative(self, rx, ry, **k):
            x, y = rx * self.frame.shape[1], ry * self.frame.shape[0]
            for t, (cx, cy) in self.chests.items():
                if abs(x - cx) < 30 and abs(y - cy) < 30:
                    self.clicks.append(t)
                    if self.takes and t in CLAIMED:
                        ix, iy = round(cx), round(cy)
                        self.frame = self.frame.copy(); self.frame[iy - R:iy + R, ix - R:ix + R] = CLAIMED[t]
                    return
        def log_info(self, m, **k): self.logs.append(m)
        def screenshot(self, n): self.logs.append(f"[shot {n}]")
        def send_key(self, *a, **k): pass
        def openF2Book(self, *a, **k): pass
        def click(self, *a, **k): pass
    def _run_t(g): ns["_claim_tiers"](g); return g
    g1 = _run_t(_ChestGame(_morning()))
    g2 = _run_t(_ChestGame(_morning(), takes=False))
    g3 = _run_t(_ChestGame(ROW11.copy(), points="140", takes=False, ocr_labels=LABELS11, chests=ch11))
    g4 = _run_t(_ChestGame(_morning(), lost_after_click=True))
    g5 = _run_t(_ChestGame(_morning(), ocr_labels=[b for b in LABELS if b.name != "40"] + DECOYS))
    g6 = _run_t(_ChestGame(ROW.copy(), points="40"))
    check("chest claim scenarios", (
        g1.clicks, any(m.startswith("活跃奖励：领完核对通过") for m in g1.logs), "[shot daily_reward_short]" in g1.logs,
        sorted(g2.clicks) == sorted([20, 40, 60, 80] * 2) and "[shot daily_reward_unclaimed]" in g2.logs,
        g3.clicks == [] and any(m.startswith("活跃奖励：领完核对通过") for m in g3.logs),
        g4.clicks == [20] and "[shot daily_reward_row_lost]" in g4.logs,
        g5.clicks == [20, 60, 80] and any("40 档的数字没认出来，没点" in m for m in g5.logs),
        g6.clicks == [] and any("活跃度读成 40，可 60、80 档已显示领过" in m for m in g6.logs),
    ), ([20, 40, 60, 80], True, True, True, True, True, True, True))
    # #181 PP-OCRv6 scraps & #186 particle-decorated points + Flicker retry
    NOISE = [pbox("4", 195, 2, 210, 16), pbox("+40", 180, 2, 215, 14), pbox("20", 180, 4, 205, 16), pbox("140", 225, 15, 295, 65)]
    check("#181/#186 _read_points", [
        ns["_read_points"](_ChestGame(_morning(), points_boxes=bs)) for bs in (
            NOISE, NOISE[::-1], [pbox(".160", 225, 15, 295, 65)], [pbox(" ・160° ", 225, 15, 295, 65)],
            [pbox("0", 225, 15, 250, 65)], [pbox("00", 225, 15, 250, 65)], [pbox("1.60", 225, 15, 295, 65)],
            [pbox("+20", 180, 2, 215, 14)], [pbox("14", 225, 15, 260, 65)], [pbox("１６０", 225, 15, 295, 65)], [],
        )
    ], [140, 140, 160, 160, 0, None, None, None, None, None, None])
    class _Flicker(_ChestGame):
        def __init__(self, *a, later=None, **k):
            super().__init__(*a, **k); self.later, self.waited, self.seq = later, False, []
        def ocr(self, *a, match=None, **k):
            if match is None: self.seq.append("ocr")
            return super().ocr(*a, match=match, **k)
        def sleep(self, s): self.seq.append(f"sleep {s}"); self.waited = True
        def next_frame(self):
            self.seq.append("nf")
            if self.waited and self.later is not None: self.points_boxes = self.later
            return self.frame
    gf = _run_t(_Flicker(_morning(), points_boxes=[pbox(".1.6", 225, 15, 295, 65)], later=[pbox("140", 225, 15, 295, 65)]))
    gf2 = _run_t(_Flicker(_morning(), points_boxes=[pbox(".1.6", 225, 15, 295, 65)], later=[pbox("IOO", 225, 15, 295, 65)]))
    check("#186 flicker retry & unread outcome", (
        gf.seq[1:5], "活跃奖励：活跃度 140" in gf.logs, sorted(set(gf.clicks)),
        gf2.clicks, any("第 1 帧 「.1.6」，第 2 帧 「IOO」" in m for m in gf2.logs),
        [(c.label, c.ok) for c in outcome.daily_reward_checks("活跃奖励：活跃度 80\n活跃奖励：领完核对通过\n")],
        [(c.label, c.ok) for c in outcome.daily_reward_checks("活跃奖励：活跃度 100\n活跃奖励：领完核对通过\n")],
    ), (["ocr", "sleep 0.5", "nf", "ocr"], True, [20, 40, 60, 80, 100], [], True,
        [("每日活跃奖励领到了", True), ("每日活跃满 100", False)], [("每日活跃奖励领到了", True), ("每日活跃满 100", True)]))


# =============================================================================
# 8. NightmareNestTask overrides (v3.7.3+, capture mode, adapted top, travel retry)
# =============================================================================

def _part_nest_overrides():
    """NightmareNestTask run & run_capture_mode filter, count unread, adapted top, map close, travel retry."""
    from ark_relay.core import texts
    from ark_relay.features import okww_overlay, outcome

    UP = _upstream("v3.7.14-beta.2", "NightmareNestTask")
    def _ov(txt=UP):
        cls = _nest_class(txt)
        ns = _overlay_ns()
        for k in ("_applied", "_skipped", "_adapted"): ns[k].clear()
        ns["TaskDisabledException"] = type("TaskDisabledException", (Exception,), {})
        ns["_install_nest"]()
        return cls, ns

    def _fake(cls, pages, ns, only="落渊南丘", capture=False):
        t = object.__new__(cls)
        t.config, t.count_re = {ns["ONLY_NESTS"]: only, "Which to Farm": ["Tacet Discord Nest"]}, re.compile(r"(\d{1,2})/(\d{1,2})")
        t._unreachable_nests, t._nest_deaths, t.queues, t._nest_tab_of_current_nest = set(), {}, [], "go_nest"
        t._capture_mode = t._capture_success = False
        t.page, t.reads, t.tops, t.events, t.errors, t.infos, t.fought, t.shots = 0, 0, [], [], [], [], [], []
        def _ocr(x, y, tx, ty, match=None):
            t.tops.append(y)
            sc = pages[t.page]
            if sc and isinstance(sc[0], list):
                sc = sc[min(t.reads, len(sc) - 1)]
                if match: t.reads += 1
            return [_Box(b.name, 889, b.y, 198, b.height) for b in sc if not match or match.search(b.name)]
        t.ocr = _ocr
        t.open_boss_book = lambda _n: setattr(t, "page", 0)
        t.click = lambda *a, **k: setattr(t, "page", 1) if a and a[0] == 0.9730 else None
        t.openF2Book = lambda _n: t.events.append("book")
        t.ensure_main = (lambda *a, **k: None) if capture else (lambda time_out=0: t.events.append("main"))
        t.log_info = lambda m, notify=False: t.infos.append(m)
        t.log_error = lambda m, notify=False: t.errors.append((m, notify))
        t.screenshot = lambda n: t.shots.append(n)
        t.sleep = lambda _s: None
        t.width_of_screen, t.height_of_screen = (lambda f: f * 1920), (lambda f: f * 1080)
        def _combat(nest):
            t.fought.append(nest.cache_key); t._capture_success = capture
        t.combat_nest = _combat
        return t

    NAME_NEW, NAME_NQ = _Box("新区残象聚落", 889, 300, 198, 30), _Box("落渊南丘残象聚落", 889, 450, 198, 30)
    PAGE2 = [_Box("别的残象聚落", 889, 300, 198, 30), _Box("已击败残象：3/24", 889, 374, 198, 30)]
    page1 = lambda nq: [NAME_NEW, _Box("已击败残象：0/48", 889, 374, 198, 30), NAME_NQ, _Box(f"已击败残象：{nq}", 889, 524, 198, 30)]
    NQ_KEY = "go_nest:41:25"

    Nest = _nest_class(UP)
    ns = _overlay_ns()
    for k in ("_applied", "_skipped", "_adapted"): ns[k].clear()
    ns["TaskDisabledException"] = type("TaskDisabledException", (Exception,), {})
    top0 = ns["_upstream_nest_top"](Nest.find_nest)
    denoms0 = ns["_upstream_nest_denominators"](Nest.find_nest, Nest)
    ns["_install_nest"]()
    check("nest installed cleanly", (
        all(f"NightmareNestTask.{m}" in ns["_applied"] for m in ("run", "run_capture_mode", "find_nest", "combat_nest", "_travel_to_nest_or_skip")),
        ns["_skipped"], ns["_adapted"], top0, denoms0,
    ), (True, [], [], 0.25, ("24", "36", "48", "41")))

    # Both entries reset stale per-run state, filter to 落渊南丘, handle full/not-found
    for entry in ("run", "run_capture_mode"):
        cap = entry == "run_capture_mode"
        t = _fake(Nest, [page1("10/41"), PAGE2], ns, capture=cap)
        t._ark_nest_tried, t._ark_nest_progress = {f"{NQ_KEY}@10"}, {NQ_KEY: "10"}
        getattr(t, entry)()
        t_miss = _fake(Nest, [[NAME_NEW, _Box("已击败残象：0/48", 889, 374, 198, 30)], PAGE2], ns, capture=cap)
        getattr(t_miss, entry)()
        check(f"nest {entry} filter & not-found", (
            t.fought[:1], t.errors, t_miss.fought,
            [("列表里没找到指定的点位" in e[0], e[1]) for e in t_miss.errors],
        ), ([NQ_KEY], [], [], [(True, True)]))
    t_full = _fake(Nest, [page1("41/41"), PAGE2], ns); t_full.run()
    check("all full skips silently", (t_full.fought, any("指定点位都已打满" in m for m in t_full.infos), t_full.errors), ([], True, []))

    # Unread count stops & alarms (not full); late-rendered count succeeds on 2nd look
    t_bad = _fake(Nest, [[NAME_NEW, _Box("已击败残象：0/48", 889, 374, 198, 30), NAME_NQ, _Box("已击败残象：1O/41", 889, 524, 198, 30)], PAGE2], ns)
    t_bad.run()
    t_late = _fake(Nest, [[[NAME_NEW, _Box("已击败残象：0/48", 889, 374, 198, 30), NAME_NQ],
                           [NAME_NEW, _Box("已击败残象：0/48", 889, 374, 198, 30), NAME_NQ], page1("10/41")], PAGE2], ns)
    t_late.run()
    check("count unread & late render", (
        t_bad.fought, t_bad.shots, ns["NEST_COUNT_UNREAD"] in t_bad.errors[0][0] and "1O/41" in t_bad.errors[0][0],
        t_late.fought[:1], t_late.errors,
    ), ([], ["nest_count_unread"], True, [NQ_KEY], []))

    # Adapted top=0.3 installs & logs NEST_ADAPTED; unreadable top (0.7 / regex miss) refuses to farm & reports plain CN
    Nest2, ns2 = _ov(UP.replace("counts = self.ocr(0.35, 0.25, 1, 0.96, match=self.count_re)",
                                "counts = self.ocr(0.35, 0.3, 1, 0.96, match=self.count_re)"))
    t2 = _fake(Nest2, [page1("10/41"), PAGE2], ns2); t2.run()
    check("adapted top=0.3 works & logs", ([a["what"] for a in ns2["_adapted"]], set(t2.tops),
          any(ns2["NEST_ADAPTED"] in m for m in t2.infos), t2.fought[:1]),
          (["NightmareNestTask.find_nest"], {0.3}, True, [NQ_KEY]))
    for bad_txt in (UP.replace("    def find_nest(self):", "    def find_nest_x(self):"),
                    UP.replace("counts = self.ocr(0.35, 0.25, 1, 0.96, match=self.count_re)",
                               "counts = self.ocr(0.35, 0.7, 1, 0.96, match=self.count_re)")):
        N_b, ns_b = _ov(bad_txt)
        tb = _fake(N_b, [page1("10/41"), PAGE2], ns_b); tb.run()
        check("broken find_nest refuses to farm", ([s["what"] for s in ns_b["_skipped"]], tb.fought, any("这一轮不刷巢穴" in m for m in tb.infos)),
              (["NightmareNestTask.find_nest"], [], True))
    rep = tmpdir() / "r.json"
    real_os = ns_b["os"]; ns_b["os"], ns_b["REPORT"] = types.SimpleNamespace(name="nt"), str(rep)
    try:
        ns_b["_write_report"]()
    finally:
        ns_b["os"] = real_os
    with _patched(okww_overlay, REPORT=rep):
        rl = okww_overlay.report_line()
    check("unreadable top report plain CN", ("梦魇巢穴定位" in rl and "上沿" in rl, texts.plain(rl)), (True, []))

    # combat_nest nest_name logging (with & without filter) + map-close back + 10-27 travel retry once then give up
    for only_val, want_nm in (("落渊南丘", "落渊南丘残象聚落"), ("", "新区残象聚落")):
        tn = _fake(Nest, [page1("10/41"), PAGE2], ns, only=only_val); tn.run()
        key = tn.fought[0]; tn.wait_feature = lambda *a, **k: (_ for _ in ()).throw(Exception("to"))
        _caught(Exception, Nest.combat_nest, tn, types.SimpleNamespace(cache_key=key))
        check(f"nest name logged (only={only_val!r})", [m for m in tn.infos if m.startswith(ns["NEST_NAME_LINE"])],
              [ns["NEST_NAME_LINE"] + want_nm])
    # Map still open after unreachable nest under DailyTask no-op ensure_main -> one extra back before book
    tm = _fake(Nest, [page1("10/41"), PAGE2], ns); tm.ensure_main = lambda *a, **k: None; tm.world = False
    tm.in_team_and_world = lambda: tm.world
    def _back(after_sleep=0): tm.events.append("back"); tm.world = tm.events.count("back") >= 2
    tm.back = _back; tm.find_one = tm._find_travel_button = lambda *a, **k: None
    tm.wait_until = lambda c, **k: None if c == tm._find_travel_button else c()
    Nest._travel_to_nest_or_skip(tm, types.SimpleNamespace(cache_key="落渊南丘:41:450"))
    Nest.get_nest_to_go(tm)
    check("map close extra back before book", tm.events[:3], ["back", "back", "book"])
    # 10-27 travel retry: fail once then succeed vs fail twice -> give up & move to second nest
    NestTarget = sys.modules["src.task.NightmareNestTask"].NestTarget
    MS = [_Box("梦枢天罗残象聚落", 889, 300, 198, 30), _Box("已击败残象：0/48", 889, 374, 198, 30),
          _Box("落渊南丘残象聚落", 889, 450, 198, 30), _Box("已击败残象：10/41", 889, 524, 198, 30)]
    def _tfake(results):
        t = _fake(Nest, [MS, PAGE2], ns, only="梦枢天罗,落渊南丘")
        it = iter(results)
        t.in_team_and_world = t.wait_in_team_and_world = lambda *a, **k: True
        t.back = lambda *a, **k: None; t._find_first_feature = t.find_one = lambda *a, **k: None
        t.wait_until = lambda c, **k: (_Box("gray_teleport", 0, 1007) if next(it, True) else None) if c == t._find_travel_button else c()
        t.combat_nest = lambda n: t.fought.append(n.cache_key) if Nest._travel_to_nest_or_skip(t, n) else None
        return t
    tr1 = _tfake([False, True]); tr1.run()
    tr2 = _tfake([False, False, True]); tr2.run()
    check("travel retry 1x ok vs 2x give-up", (
        len(tr1.fought), any("马上再试一次" in m for m in tr1.infos),
        [k.split(":")[1] for k in tr2.fought],
        any(m.startswith(ns["NEST_GAVE_UP_LINE"]) and m.endswith("（梦枢天罗残象聚落）") for m in tr2.infos),
    ), (2, True, ["41"], True))
    tu = _tfake([False]); tu._unreachable_nests.add("go_nest:48:18")
    tu._ark_nest_progress, tu._ark_nest_tried, tu._ark_travel_retried = {"go_nest:48:18": "0"}, {"go_nest:48:18@0"}, set()
    Nest._travel_to_nest_or_skip(tu, NestTarget(_Box("x"), "go_nest:48:18"))
    check("first travel fail uncaches key & drops stamp", ("go_nest:48:18" in tu._unreachable_nests, tu._ark_nest_tried), (False, set()))
    # Outcome checks agree with overlay constants
    check("outcome constants match overlay", (ns["NEST_COUNT_UNREAD"], ns["NEST_ADAPTED"]), (outcome._NEST_COUNT_UNREAD, outcome._NEST_ADAPTED))
    # 4.0 新联邦「荒弃平原残像聚落」(48/48, 直接挑战) + 开机同步母本 sync_only_nests
    P40 = lambda hp: [
        _Box("荒弃平原残象聚落", 887, 304, 218, 34), _Box(f"已击败残象：{hp}", 890, 380, 195, 28),
        _Box("梦枢天罗残象聚落", 890, 525, 215, 33), _Box("已击败残象：0/48", 890, 600, 195, 28),
        _Box("落渊南丘残象聚落", 887, 678, 218, 31), _Box("已击败残象：0/41", 890, 753, 193, 26),
    ]
    t40 = _fake(Nest, [P40("0/48"), PAGE2], ns, only="荒弃平原")
    t40._init_queue()
    got40 = Nest.find_nest(t40)
    t40_full = _fake(Nest, [P40("48/48"), PAGE2], ns, only="荒弃平原"); t40_full.run()
    am40 = tmpdir("sync-nests-"); cfg40 = am40 / "data" / "s_ww" / "Default" / "ConfigFile"; cfg40.mkdir(parents=True)
    (cfg40 / "DailyTask.json").write_text("{}", encoding="utf-8")
    nf40 = cfg40 / "NightmareNestTask.json"
    nf40.write_text(json.dumps({"Which to Farm": ["Tacet Discord Nest"], "Only Farm These Nests": "梦枢天罗,落渊南丘"}, ensure_ascii=False), encoding="utf-8")
    from ark_relay.core import engine as _eng40
    with _patched(_eng40, script_config_open=lambda: False):
        note40 = okww_overlay.sync_only_nests(am40)
        again40 = okww_overlay.sync_only_nests(am40)
        doc40 = json.loads(nf40.read_text(encoding="utf-8"))
        nf40.write_text("{broken", encoding="utf-8")
        bad40 = _caught(okww_overlay.OverlayTrouble, okww_overlay.sync_only_nests, am40)
    check("4.0 荒弃平原定位与开机同步母本", (
        got40 is not None and got40.cache_key == "go_nest:48:18" and round(got40.box.x) == 1728 and 350 <= got40.box.y <= 360,
        t40_full.fought, any("指定点位都已打满" in m for m in t40_full.infos),
        "荒弃平原" in note40 and not texts.plain(note40), again40,
        doc40.get("Only Farm These Nests"), doc40.get("Which to Farm"),
        bad40 is not None and not texts.plain(str(bad40)),
    ), (True, [], True, True, "", "荒弃平原", ["Tacet Discord Nest"], True))


# =============================================================================
# 9. Weekly boss claim/readback, entry paths, revive/retry, scroll/overshoot (#223)
# =============================================================================

def _part_weekly_claim_entry_revive_scroll():
    """Weekly claim & readback, echo toast & badges, entry paths, revive/retry cap, #223 scroll/overshoot."""
    import numpy as np
    from PIL import Image

    # --- Shared BaseWWTask + FarmEchoTask harness for claim/entry/revive ---
    class BaseWWTask(metaclass=_AnyMeta):
        def handle_claim_button(self):
            while self.wait_until(self.has_claim, raise_if_not_found=False, time_out=1.5):
                self.sleep(0.5); self.send_key("esc"); self.sleep(0.5); return True
        def tr(self, message): return f"zh:{message}"
        def pick_f(self, handle_claim=True):
            if self.f_up:
                self.send_key("f", after_sleep=1)
                if not handle_claim or not self.handle_claim_button():
                    return True
        def click_on_book_target(self, serial_number, total_number, structure=None):
            self.events.append("book")
            if self.book == "team": return True
            raise Exception("wait_feature timeout")
        def click_team_challenge(self):
            self.wait_click_feature("team_start_challenge", raise_if_not_found=True, click_after_delay=0.5, after_sleep=1)
            self.wait_click_skip_dialog_confirm()

    class FarmEchoTask(BaseWWTask):
        def revive_action(self):
            if not self._in_realm:
                self.events.append("upstream-revive"); self.is_revived = True; return True
            self.events.append("cancel-popup"); return True
        def run(self, retries=3):
            self.retries_seen.append(retries)
            try:
                return self.do_run()
            except _DIS:
                pass
            except Exception:
                self.log_info("farm 4c error, try handle monthly card")
                if retries > 0 and (self.handle_claim_button() or self.handle_monthly_card()):
                    self.run(retries - 1)
                else:
                    raise
        def do_run(self):
            self.bodies += 1
            if self.bodies <= self.failures: raise RuntimeError("Teleport to boss failed")
            return "farmed"
        def handle_monthly_card(self): return False
        def teleport_to_configured_boss(self):
            self.entries += 1
            is_team = self.click_on_book_target(1, 9)
            self.events.append("after-book")
            if is_team and not self.arena:
                if self.config.get("Teleport to Boss", "No") == "Weekly Challenge":
                    self.click_configured_boss_level(); self.click_solo_challenge()
                self.click_team_challenge()
            elif not is_team:
                self.realm_entry_at_heal_point = False; self.events.append("travel")
            self.wait_in_team_and_world(time_out=120); self.sleep(2); return is_team
        def teleport_to_configured_boss_and_prepare(self):
            try:
                self.prepared = "realm" if self.teleport_to_configured_boss() else self.walk_after_boss_teleport()
            except Exception as e:
                raise RuntimeError("Teleport to boss failed") from e
        def walk_after_boss_teleport(self): self.events.append("walk"); return "realm"
        def click_configured_boss_level(self):
            if getattr(self, "level_missing", False): raise RuntimeError("Can not find boss level 80")
            self.events.append("level")
        def click_solo_challenge(self):
            self.click(0.880, 0.911, after_sleep=2); self.wait_click_skip_dialog_confirm(time_out=1)
        def combat_once(self, wait_combat_time=200, raise_if_not_found=True, target=False):
            if self.dies:
                if self.revive_action(): raise _REV("combat check not in combat")
                raise RuntimeError("revive failed")
            return True
        def incr_drop(self, dropped): self.events.append("incr")

    upstream_revive = FarmEchoTask.__dict__["revive_action"]
    mods, _DIS, _REV = _ok_task_mods(base_ww=BaseWWTask, farm_echo=FarmEchoTask)
    with _with_modules(mods):
        ns = _overlay_ns()
        if "FarmEchoTask.incr_drop" not in ns["_applied"]:
            ns["_install_claim"]()
    check("claim/entry/revive overrides bound & revive_action kept upstream", (
        all(x in ns["_applied"] for x in ("FarmEchoTask.handle_claim_button", "FarmEchoTask.incr_drop",
            "FarmEchoTask.click_configured_boss_level", "FarmEchoTask.click_team_challenge",
            "BaseWWTask.click_on_book_target", "FarmEchoTask.combat_once", "FarmEchoTask.run")),
        FarmEchoTask.__dict__["revive_action"] is upstream_revive,
    ), (True, True))

    NO_CLAIM_ABSENT = str(Path(__file__).resolve().parent / "no-such-no-claim-flag")
    ns["NO_CLAIM"] = NO_CLAIM_ABSENT
    PAGE = {k: [f"本周剩余可收取次数：{k}/3_1.00", "x60_0.79"] for k in (3, 2, 1, 0)}
    SETTLE = ["挑战成功", "退出副本", "重新挑战"]
    _at = lambda nm, x, y: _Box(nm, x, y, 40, 30)
    cscr = lambda w, s, cap="240": [_at(str(s), 1208, 50), _at(f"{w}/{cap}", 1480, 50),
                                    _at("领取奖励需消耗60点结晶波片，请确认是否领取？", 700, 500), _at("取消", 640, 700), _at("确认", 1280, 700)]
    tscr = lambda w, s: [_at(str(s), 1208, 50), _at(f"{w}/240", 1480, 50), _at("补充结晶波片", 960, 300),
                         _at("请选择补充方式", 960, 360), _at("取消", 640, 700), _at("确认", 1280, 700)]
    FULL, TOPUP, TOPUP_D, UNREAD_BAR = cscr(240, 0, "240+"), cscr(41, 24), tscr(41, 24), [_at("领取奖励需消耗60点结晶波片，请确认是否领取？", 700, 500)]
    DIALOG = [_Box("提前到达目标位置可能影响剧情体验，是否确认前往？", 600, 502, 693, 33)]
    LEVEL_PAGE = ("Box(name='定序诸理之律', x=102, y=52) Box(name='0/240+', x=1584, y=40) Box(name='推荐等级40', x=206, y=169)")
    LOADING, ARENA, WORLD = ("", False, False), ("Lv.90", True, True), ("终端", True, False)

    def _task(*, book="team", left=None, pages=(), screens=(), looks=(LOADING,), after=(), dialogs=(),
              gems=0, arena_at=None, crystal=True, walk_error=None, claim_up=True, boss="Weekly Challenge",
              start=True, late=None, in_realm=True):
        t = object.__new__(FarmEchoTask)
        t.events, t.logs, t.errors, t.shots, t.clicks, t.waits, t.retries_seen = [], [], [], [], [], [], []
        t.entries = t.reads_after = t.i = t.bodies = t.failures = 0
        t.arena = t.dies = t.is_revived = False
        t.book, t.pages, t.screens, t.looks, t.after, t.dialogs = book, list(pages), list(screens), list(looks), list(after), list(dialogs)
        t.gems, t.arena_at, t.crystal, t.walk_error, t.claim_up, t.f_up = gems, arena_at, crystal, walk_error, claim_up, True
        t.start, t.late, t._in_realm, t.config = start, late, in_realm, {"Teleport to Boss": boss}
        if left is not None: t._ark_weekly_left = left
        def _look(): return t.looks[min(max(t.i - 1, 0), len(t.looks) - 1)]
        def _ocr(box=None, **kw):
            if box == (0.25, 0.40): return DIALOG if t.book == "dialog" else [_Box("传送", 1, 1)]
            if box == (0.58, 0.80): return t.pages.pop(0) if t.pages else ["x60_0.79"]
            if box == (0.20, 0.35): t.reads_after += 1; return t.after.pop(0) if t.after else []
            if box == (0.0, 0.0):
                if t.screens: return t.screens.pop(0)
                t.i += 1; return [_look()[0]]
            return []
        t.ocr = _ocr; t.box_of_screen = lambda x, y, tx, ty: (x, y); t.height_of_screen = lambda r: r * 1080
        t.in_world = lambda: _look()[1] and not _look()[2]
        t.in_realm = lambda: _look()[2]
        t.in_team_and_world = lambda: (t.reads_after >= t.arena_at) if t.arena_at is not None else _look()[1]
        t.log_info = lambda m, notify=False: t.logs.append(m)
        t.log_error = lambda m, notify=False, **k: t.errors.append((m, notify))
        t.screenshot = lambda n: t.shots.append(n); t.sleep = lambda _s: None
        t.wait_until = lambda c, **k: c(); t.has_claim = lambda: t.claim_up
        t.find_treasure_icon = lambda: t.crystal
        def _walk():
            t.events.append("walk")
            if t.walk_error: raise t.walk_error
        t.walk_to_treasure = _walk
        t.click_dialog_right_button = lambda: (t.events.append("confirm"), "confirm-btn")[1]
        t.click_dialog_left_button = lambda: t.events.append("cancel")
        def _click(*a, **k): t.clicks.append(a); t.events.append("solo" if a[:2] == (0.880, 0.911) else f"click:{a[0]}")
        t.click = _click; t.click_relative = lambda x, y, **k: t.events.append(f"rel:{x},{y}")
        t.back = lambda **k: t.events.append("back"); t.send_key = lambda k, **kw: t.events.append(f"key:{k}")
        t.ensure_main = lambda **k: t.events.append("main"); t.wait_in_team_and_world = lambda **k: True
        def _wf(f, **k):
            if f == "gem_add_stamina":
                if t.gems > 0: t.gems -= 1; return "gem"
                return None
            return t.start if f == "team_start_challenge" else t.late
        t.wait_feature = _wf
        def _wco(match=None, **k):
            seen = t.screens.pop(0) if t.screens else ["某个没见过的画面"]
            hit = [b for b in seen if match.search(str(b))]
            if hit: t.events.append(f"click:{hit[0]}"); return hit
            return None
        t.wait_click_ocr = _wco
        t.wait_click_feature = lambda f, **k: t.events.append("start") if t.start else (_ for _ in ()).throw(Exception("no start"))
        t.wait_click_skip_dialog_confirm = lambda *a, **k: t.events.append("skip-confirm")
        t.find_one = lambda *a, **k: t.dialogs.pop(0) if t.dialogs else None
        return t

    def _lap(t):
        try: t.incr_drop(True); return "on"
        except _DIS: return "stop"
    def _enter(t):
        try: t.teleport_to_configured_boss_and_prepare(); return "in"
        except ns["_ArkStop"]: return f"fail:{t._ark_failed}" if getattr(t, "_ark_failed", None) else "skip"
        except _DIS: return "skip"
        except RuntimeError as e: return f"stop:{e}"

    # --- A. Weekly claim, backup topup, solute guard, readback, camera turn, pick_f retry, #135 ---
    t = _task(left=3, pages=[PAGE[2]], screens=[TOPUP, TOPUP_D, SETTLE], gems=1)
    check("claim with backup topup", (_lap(t), t.events[:t.events.index("click:退出副本") + 1], "key:esc" in t.events,
          "周本领奖：回读确认领到，本周剩余 3/3→2/3" in t.logs, t._ark_weekly_left),
          ("on", ["incr", "walk", "key:f", "confirm", "rel:0.7,0.71", "rel:0.7,0.71", "back", "click:confirm-btn", "click:退出副本"], False, True, 2))
    # 第一下点完补充框还在、备用已经是 0（框换成了结晶溶剂、星声那一页）：第二下不点，关框取消跳过
    t_2nd = _task(left=3, pages=[PAGE[2]], screens=[TOPUP, TOPUP_D, tscr(41, 0)], gems=2)
    check("backup top-up: dialog still up after the 1st click with backup 0 -> no 2nd click (solute / 星声 guard)",
          (_lap(t_2nd), [e for e in t_2nd.events if e.startswith("rel:") or e in ("back", "cancel")], "weekly_topup_no_backup" in t_2nd.shots),
          ("stop", ["rel:0.7,0.71", "back", "cancel"], True))
    t3 = _task(left=3, pages=[PAGE[2], PAGE[1], PAGE[0]], screens=[FULL, SETTLE] * 3)
    check("3/3->0/3 full run stops cleanly", ([_lap(t3), _lap(t3), _lap(t3)], t3.events.count("start"), t3.events[-1], t3.errors),
          (["on", "on", "stop"], 2, "main", []))
    t_sh = _task(left=3, screens=[cscr(17, 24)], gems=2)
    t_sol = _task(left=3, pages=[PAGE[2]], screens=[UNREAD_BAR] * 4 + [tscr(41, 0)], gems=2)
    t_sol2 = _task(left=3, pages=[PAGE[2]], screens=[FULL, tscr(41, 0)], gems=1)
    t_ub = _task(left=3, pages=[PAGE[2]], screens=[UNREAD_BAR] * 4 + [TOPUP_D], gems=2)
    check("shortage & backup-0 solute guard", (
        (_lap(t_sh), "confirm" in t_sh.events, "weekly_short_claim" in t_sh.shots),
        (_lap(t_sol), [e for e in t_sol.events if e.startswith("rel:")], "weekly_topup_no_backup" in t_sol.shots),
        (_lap(t_sol2), [e for e in t_sol2.events if e.startswith("rel:")]),
        (_lap(t_ub), getattr(t_ub, "_ark_failed", None)),
    ), (("stop", False, True), ("stop", [], True), ("stop", []), ("stop", None)))
    # Unchanged / unread / arena readback -> warn & keep going; no settlement / walk fail / no crystal -> stop & alarm
    t_uc = _task(left=2, pages=[PAGE[2]], screens=[FULL, SETTLE])
    t_ur = _task(left=3, pages=[["x60_0.79"]] * 4, screens=[FULL, SETTLE])
    t_ns = _task(left=3, screens=[FULL])
    t_wf = _task(left=3, walk_error=RuntimeError("walk boom"))
    check("readback warns vs hard stops", (
        (_lap(t_uc), "weekly_claim_unchanged" in t_uc.shots, t_uc.errors),
        (_lap(t_ur), "weekly_readback_unread" in t_ur.shots, t_ur.errors),
        (_lap(t_ns), "weekly_no_settlement" in t_ns.shots, bool(t_ns.errors)),
        (_lap(t_wf), t_wf.shots, bool(t_wf.errors)),
    ), (("on", True, []), ("on", True, []), ("stop", True, True), ("stop", ["weekly_walk_failed"], True)))
    # #192/#193 camera turn finds crystal vs 360° none; 11-23 pick_f miss retry once vs 2x stop
    t_cam = _task(left=1, pages=[PAGE[0]], screens=[FULL, SETTLE], crystal=False)
    turns = {"n": 0}
    def _cc():
        turns["n"] += 1; t_cam.events.append("center")
        if turns["n"] >= 2: t_cam.crystal = True
    t_cam.center_camera = _cc
    t_cam0 = _task(left=1, crystal=False); t_cam0.center_camera = lambda: t_cam0.events.append("center")
    t_pf = _task(left=1, pages=[PAGE[0]], screens=[FULL, SETTLE], crystal=True)
    pm = {"n": 0}; opf = t_pf.pick_f
    t_pf.pick_f = lambda: (pm.__setitem__("n", pm["n"] + 1), None)[1] if pm["n"] == 0 else opf()
    t_pf2 = _task(left=1, crystal=True); t_pf2.pick_f = lambda: t_pf2.events.append("f-miss")
    check("camera turn & pick_f retry", (
        (_lap(t_cam), t_cam.events.count("center"), t_cam.errors),
        (_lap(t_cam0), t_cam0.events.count("center"), t_cam0.shots),
        (_lap(t_pf), t_pf.logs.count("周本领奖：打完了，去结晶按 F"), t_pf.errors),
        (_lap(t_pf2), t_pf2.shots, bool(t_pf2.errors)),
    ), (("stop", 2, []), ("stop", 4, ["weekly_no_crystal"]), ("stop", 1, []), ("stop", ["weekly_claim_not_opened"], True)))
    # Non-claim dialog & Boss Challenge -> upstream ESC; challenge dialog 3x cancel; #135 _in_combat resume & cap; BaseWWTask.tr
    t_nc = _task(screens=[["是否退出副本？", "取消", "确认"]]); t_bc = _task(boss="Boss Challenge", screens=[FULL])
    t_ch3 = _task(dialogs=["btn"] * 18)
    t_135 = _task(left=3, pages=[PAGE[2]], screens=[FULL, SETTLE]); t_135._in_combat = True
    t_135.combat_once = lambda **k: (t_135.events.append("resume"), setattr(t_135, "_in_combat", False))
    t_135.pick_echo = lambda: False; t_135.walk_find_echo = lambda: True; t_135.incr_drop(False)
    t_cap = _task(left=3, pages=[PAGE[2]], screens=[FULL, SETTLE]); t_cap._in_combat = True
    t_cap.combat_once = lambda **k: t_cap.events.append("resume"); t_cap.pick_echo = lambda: False
    t_cap.walk_find_echo = lambda: (setattr(t_cap, "_in_combat", True), False)[1]; t_cap.incr_drop(False)
    check("ESC passthrough, 3x dialog, #135 resume/cap, tr", (
        t_nc.handle_claim_button() and "key:esc" in t_nc.events,
        t_bc.handle_claim_button() and "key:esc" in t_bc.events,
        _raises(_DIS, t_ch3.click_team_challenge) and t_ch3.events.count("cancel") == 2 and "challenge_dialog_unknown" in t_ch3.shots,
        ("resume" in t_135.events, t_135._ark_weekly_left, t_135.tr("Daily Task Completed")),
        (t_cap.events.count("resume"), t_cap._in_combat),
    ), (True, True, True, (True, 2, "Daily Task Completed"), (ns["_WEEKLY_COMBAT_RESUME_MAX"], False)))

    # --- B. Echo farm pickup toast stat & 9 real badge PNGs ---
    check("echo_stat", (ns["echo_stat"]("X治疗效果加成"), ns["echo_stat"]("暴击伤害"), ns["echo_stat"]("暴击"),
                        ns["echo_stat"]("治疗效果"), ns["echo_stat"]("生命 攻击")),
          ("治疗效果加成", "暴击伤害", "暴击", None, None))
    flag = tmpdir() / "farm.no-claim"; flag.write_text("")
    ns["NO_CLAIM"] = str(flag)
    fx_b = Path(__file__).resolve().parent / "fixtures" / "echo_badges"
    bnames = {6: "羽落空尘之歌", 11: "茜染怀想之花"}
    def _bframe(png, w=1920, h=1080):
        f = np.zeros((1080, 1920, 3), dtype=np.uint8)
        crop = np.asarray(Image.open(png).convert("RGB"))[..., ::-1]
        f[589 - 6:589 - 6 + crop.shape[0], 125 - 6:125 - 6 + crop.shape[1]] = crop
        return np.asarray(Image.fromarray(f).resize((w, h), Image.NEAREST)) if (w, h) != (1920, 1080) else f
    cases = sorted(fx_b.glob("drop_*_set*.png"))
    check("9 real echo badges", len(cases), 9)
    for png in cases:
        want = bnames[int(png.stem.split("set")[1])]
        g19, s19, l19 = ns["echo_set"](_bframe(png))
        g12, _, _ = ns["echo_set"](_bframe(png, 1280, 720))
        check(f"badge {png.stem}", (g19, s19 >= 0.85, l19 >= 0.3, g12 in (want, None)), (want, True, True, True))
    tt = _task(); tt.toast = [[], [_Box("4千傀重楼", 181, 534, 90, 14), _Box("治疗效果加成", 181, 565, 90, 14), _Box("攻击", 181, 590, 90, 14)]]
    tt.frame = _bframe(fx_b / "drop_01_set11.png"); tt.next_frame = lambda: None
    tt.ocr = lambda box=None, **k: (tt.toast.pop(0) if tt.toast else []) if box == ns["ECHO_CARD_BOX"][:2] else []
    tt.incr_drop(True)
    dlines = [m for m in tt.logs if m.startswith("刷声骸掉落：")]
    check("toast logs stat & set", (len(dlines), "stat=治疗效果加成" in dlines[0], "set=茜染怀想之花" in dlines[0]), (1, True, True))
    ns["NO_CLAIM"] = NO_CLAIM_ABSENT

    # --- C. Weekly entry paths & v3.7.4 solo reminder & Boss Challenge level pick ---
    t_lv = _task(book="dialog", looks=[LOADING, (LEVEL_PAGE, False, False)], pages=[PAGE[1]])
    t_ar = _task(book="dialog", looks=[LOADING, ARENA])
    t_sl = _task(book="slow", late=types.SimpleNamespace(name="team_close"), pages=[PAGE[2]])
    t_mp = _task(book="dialog", late=types.SimpleNamespace(name="fast_travel_custom"), boss="Boss Challenge")
    t_wm = _task(book="dialog", late=types.SimpleNamespace(name="fast_travel_custom"))
    t_wo = _task(book="dialog", looks=[LOADING, WORLD, WORLD, WORLD])
    t_0 = _task(book="dialog", looks=[LOADING, (LEVEL_PAGE, False, False)], pages=[PAGE[0]])
    check("entry paths matrix", (
        (_enter(t_lv), "early_open_team" in t_lv.shots, t_lv._ark_weekly_left),
        (_enter(t_ar), "early_open_landed" in t_ar.shots, "level" in t_ar.events),
        (_enter(t_sl), any("多等 15 秒等到了" in m for m in t_sl.logs)),
        (_enter(t_mp), "early_open_map" in t_mp.shots and "walk" in t_mp.events),
        (_enter(t_wm).startswith("stop:"), "weekly_entry_unknown" in t_wm.shots),
        (_enter(t_wo).startswith("stop:"), "walk" in t_wo.events),
        (_enter(t_0), "start" in t_0.events),
    ), (("in", True, 1), ("in", True, False), ("in", True), ("in", True), (True, True), (True, False), ("skip", False)))
    # v3.7.4 solo reminder (short, contradict >=60, unknown dialog, unread bar) -> always 取消 + skip
    for w, sp, txt, shot in (
        (17, 24, "结晶波片不足，无法获取奖励，请确认是否继续进入？", "nowave_dialog"),
        (41, 24, "结晶波片不足，无法获取奖励，请确认是否继续进入？", "nowave_dialog"),
        (41, 24, "某个没见过的对话框", "solo_dialog_unknown"),
        (None, None, "结晶波片不足，无法获取奖励，请确认是否继续进入？", "nowave_dialog"),
    ):
        ts = _task(book="team", pages=[PAGE[2]]); ts.dialog_up = False
        bar = ([_at(str(sp), 1208, 50)] if sp is not None else []) + ([_at(f"{w}/240", 1480, 50)] if w is not None else [])
        scr = bar + [_at(txt, 700, 500), _at("取消", 640, 700), _at("确认", 1280, 700)]
        bocr, bclk = ts.ocr, ts.click
        ts.ocr = lambda box=None, _b=bocr, _s=scr, _t=ts, **k: list(_s) if (box == (0.0, 0.0) and _t.dialog_up) else _b(box=box, **k)
        ts.click = lambda *a, _c=bclk, _t=ts, **k: (_c(*a, **k), setattr(_t, "dialog_up", True) if a[:2] == (0.880, 0.911) else None)
        ts.find_one = lambda *a, _t=ts, **k: "btn" if _t.dialog_up else None
        ts.click_dialog_left_button = lambda _t=ts: (_t.events.append("cancel"), setattr(_t, "dialog_up", False))
        check(f"solo reminder ({w},{sp},{shot})", (_enter(ts), "cancel" in ts.events, "start" in ts.events, shot in ts.shots),
              ("skip", True, False, True))

    # --- D. Revive & retry cap (3 failures -> ArkStopped, _skip_short -> returned, v3.7.4 retries-1) ---
    tr_d = _task(in_realm=True); tr_d.dies = True
    tr_ow = _task(in_realm=False); tr_ow.dies = True
    tr_3 = _task(); tr_3.failures = 99
    tr_1 = _task(); tr_1.failures = 1
    tr_ok = _task(); tr_ok.do_run = lambda: ns["_skip_short"](tr_ok)
    tr_st = _task(); tr_st.do_run = lambda: ns["_stop"](tr_st, "s", "周本领奖：回读次数没变")
    check("revive & retry cap", (
        _raises(_REV, tr_d.combat_once),
        (tr_ow.combat_once(), tr_ow.is_revived),
        (type(_caught(Exception, tr_3.run)).__name__, tr_3.bodies, tr_3._ark_depth),
        (tr_1.run(), tr_1.bodies, tr_1.retries_seen),
        (_caught(Exception, tr_ok.run, default="ret"), any(m.startswith(ns["FAILED_MARK"]) for m in tr_ok.logs)),
        (type(_caught(Exception, tr_st.run)).__name__, tr_st._ark_depth),
    ), (True, (None, True), ("ArkStopped", 3, 0), (None, 2, [3, 2]), ("ret", False), ("ArkStopped", 0)))

    # --- E. #223 claim scroll row-2 (-1 then +1) & walk_to_treasure no-overshoot & pick_f retry ---
    class _ScrollWW(metaclass=_AnyMeta):
        def find_f_with_text(self, target_text=None): return _Box("f", 1222, 548, 20, 20) if self.f_present else None
        def find_f_with_claim_text(self): return self.find_f_with_text(target_text=[re.compile("领取|領取|Claim", re.I)])
        def walk_to_treasure(self, send_f=True, raise_if_not_found=True): self.up_w += 1; return "up"
        def pick_f(self, handle_claim=True):
            self.picks.append(handle_claim)
            if self.dlg_seq:
                op = self.dlg_seq.pop(0); self.in_world, self.confirm_open = not op, op
            return "picked"
    smods, _, _ = _ok_task_mods(base_ww=_ScrollWW)
    with _with_modules(smods):
        _overlay_ns()
    def _stask():
        t = object.__new__(_ScrollWW)
        t.f_present, t.in_world, t.confirm_open, t.up_w = True, True, False, 0
        t.scrolls, t.walks_u, t.walks_b, t.picks, t.dlg_seq, t.logs, t.ocr_seq = [], [], [], [], [], [], []
        t.frame, t.executor = "f", types.SimpleNamespace(_last_frame="f")
        t.screenshot = t.sleep = lambda *a, **k: None; t.tr = lambda s: s
        t.log_info = lambda m, **k: t.logs.append(str(m))
        t.find_one = lambda b=None, **k: _Box() if (t.confirm_open and isinstance(b, list)) else None
        t.in_team_and_world = lambda: t.in_world; t.find_treasure_icon = lambda: _Box()
        t.ocr = lambda box=None, match=None: t.ocr_seq.pop(0) if t.ocr_seq else []
        t.scroll_relative = lambda x, y, d: t.scrolls.append(d)
        t.walk_to_box = lambda fn, end_condition=None, time_out=30: (t.walks_b.append(time_out), end_condition() if callable(end_condition) else None, True)[2]
        t.walk_until_f = lambda direction="w", time_out=1, raise_if_not_found=True, backward_time=0, target_text=None, **k: (
            t.walks_u.append(backward_time), setattr(t, "f_present", True), True)[2]
        return t
    s1 = _stask(); s1.ocr_seq = [[_Box("c", 1260, 580, 80, 20)], [_Box("c", 1260, 545, 80, 20)]]
    s1b = _stask(); s1b.ocr_seq = [[_Box("c", 1260, 580, 80, 20)], [_Box("c", 1260, 580, 80, 20)], [_Box("c", 1260, 545, 80, 20)]]
    s2 = _stask(); s2.ocr_seq = [[_Box("c", 1260, 545, 80, 20)], [_Box("c", 1260, 545, 80, 20)]]; s2.walk_to_treasure()
    s3 = _stask(); s3.ocr_seq = [[_Box("c", 1260, 545, 80, 20)]]
    _s3f = s3.find_f_with_text
    s3.find_f_with_text = lambda target_text=None: (setattr(s3, "f_present", False) if len(s3.walks_b) == 1 and not s3.walks_u and not s3.ocr_seq else None, _s3f(target_text=target_text))[1]
    s3.walk_to_treasure()
    s4 = _stask(); s4.ocr_seq = [[_Box("c", 1260, 545, 80, 20)]] * 3 + [[_Box("c", 1260, 580, 80, 20)], [_Box("c", 1260, 545, 80, 20)]]
    s4.dlg_seq = [False, True]; s4.walk_to_treasure(); s4.pick_f(handle_claim=False)
    s5 = _stask(); s5.dlg_seq = [False]; s5.pick_f(handle_claim=True)
    # #249: 首次 walk_until_f 未命中时必须按宝箱图标 re-home，且绝不把 backward_time>0 与 raise_if_not_found=True 混传给上游
    s6 = _stask(); s6.f_present = False; s6.wu_args = []
    def _s6_wu(direction="w", time_out=1, raise_if_not_found=True, backward_time=0, target_text=None, **k):
        s6.wu_args.append((backward_time, raise_if_not_found))
        assert not (backward_time > 0 and raise_if_not_found), f"would raise on backward leg: {(backward_time, raise_if_not_found)}"
        return False
    s6.walk_until_f = _s6_wu
    s6.walk_to_box = lambda fn, end_condition=None, time_out=30: (
        s6.walks_b.append(time_out),
        setattr(s6, "f_present", len(s6.walks_b) >= 2),
        True,
    )[2]
    s6.ocr_seq = [[_Box("c", 1260, 545, 80, 20)]] * 4
    s6.walk_to_treasure()
    check("#223/#249 scroll/overshoot/rehome/pick_f", (
        (bool(s1.find_f_with_claim_text()), s1.scrolls),
        (bool(s1b.find_f_with_claim_text()), s1b.scrolls),
        s2.walks_u, s3.walks_u[:1],
        (len(s4.picks), s4.scrolls, not s4.in_world),
        (s5.picks, s5.walks_b),
        (s6.walks_b, s6.wu_args),
    ), ((True, [-1]), (True, [-1, 1]), [], [0.8], (2, [-1], True), ([True], []), ([30, 12], [(0.8, False)])))


# =============================================================================
# 10. DailyTask farm hook, leftover farm, kicked-off, stamina read, 强敌领奖
# =============================================================================

def _part_farm_hook_and_boss_material():
    """DailyTask ordering, leftover farm, kicked-off detection, no-stamina flag, use_stamina, 强敌领奖."""
    EV = []
    num_re, sta_re = re.compile(r"^(\d+)$"), re.compile(r"^(\d+)/(\d+)$")

    class BaseWWTask(metaclass=_AnyMeta):
        def get_stamina(self):
            boxes = self.wait_ocr(0.49, 0.0, 0.92, 0.10, raise_if_not_found=False, match=[num_re, sta_re])
            if not boxes: self.screenshot("stamina_error"); return -1, -1, -1
            cur = bk = 0
            for b in boxes:
                if m := sta_re.search(b.name): cur = int(m.group(1))
                elif m := num_re.search(b.name): bk = int(m.group(1))
            self.info_set("current_stamina", cur); self.info_set("back_up_stamina", bk)
            return cur, bk, cur + bk
    class TacetTask(BaseWWTask):
        def farm_tacet(self, daily=False, used_stamina=0, config=None, max_recovery_retries=3):
            EV.append(("farm_tacet", 180 - used_stamina if daily else 0, config))
            if self.farm_error: raise self.farm_error
            return 60
        def use_stamina(self, once, must_use=0):
            self.read = self.get_stamina(); return self.result
    class ForgeryTask(BaseWWTask):
        def farm_forgery(self, daily=False, used_stamina=0, config=None):
            EV.append(("farm_forgery", 180 - used_stamina if daily else 0, config))
    class SimulationTask(BaseWWTask):
        def farm_simulation(self, daily=False, used_stamina=0, config=None):
            EV.append(("farm_simulation", 180 - used_stamina if daily else 0, config))
    class FarmEchoTask(BaseWWTask):
        def run(self, retries=3):
            return self._body(retries)
        def combat_once(self): pass
        def click_configured_boss_level(self, *a, **kw): pass
        def click_solo_challenge(self, *a, **kw): pass
        def click_team_challenge(self, *a, **kw): pass
    class DailyTask(BaseWWTask):
        def run(self):
            used, ready = self.open_daily()
            if not ready and used < 180:
                tgt = self.config.get("Which to Farm", self.support_tasks[0])
                if tgt == self.support_tasks[0]:
                    spent = self.get_task_by_class(TacetTask).farm_tacet(daily=True, used_stamina=used, config=self.config)
                    self.claim_tacet = spent > 0
                elif tgt == self.support_tasks[1]: self.get_task_by_class(ForgeryTask).farm_forgery(daily=True, used_stamina=used, config=self.config)
                else: self.get_task_by_class(SimulationTask).farm_simulation(daily=True, used_stamina=used, config=self.config)
                self.sleep(4)
            self.claim_daily(); self.claim_mail(); self.sleep(1); self.claim_battle_pass(); self.run_additional_tasks()
            self.log_info("Daily Task Completed", notify=True)
        def open_daily(self): EV.append("open_daily"); return self.used, self.points >= 100
        def run_additional_tasks(self):
            EV.append("additional")
            if hasattr(self, "run_task_by_class"):
                self.run_task_by_class(FarmEchoTask)
        def claim_daily(self): EV.append("claim_daily")
        def claim_mail(self): EV.append("claim_mail")
        def claim_battle_pass(self): EV.append("claim_battle_pass")

    # Attach real v3.8.18 get_total_daily_points from file so inspect.getsource works
    up_d = _upstream("v3.8.18", "DailyTask")
    ucls = next(c for c in ast.parse(up_d).body if isinstance(c, ast.ClassDef) and c.name == "DailyTask")
    ulns = up_d.splitlines(keepends=True)
    udefs = "".join("".join(ulns[x.lineno - 1:x.end_lineno]) for x in ucls.body if isinstance(x, ast.FunctionDef) and x.name in ("get_total_daily_points", "_read_daily_points"))
    uf = tmpdir("udp-") / "up.py"; uf.write_text("import re\n\n\nclass DailyTask:\n" + udefs, encoding="utf-8")
    usc = {}; exec(compile(uf.read_text(encoding="utf-8"), str(uf), "exec"), usc)
    DailyTask.get_total_daily_points, DailyTask._read_daily_points = usc["DailyTask"].get_total_daily_points, usc["DailyTask"]._read_daily_points

    mods, _DIS, _ = _ok_task_mods(base_ww=BaseWWTask, farm_echo=FarmEchoTask, daily=DailyTask, tacet=TacetTask, forgery=ForgeryTask, simulation=SimulationTask)
    with _with_modules(mods):
        ns = _overlay_ns()
    real_claim = ns["_claim_daily_checked"]
    ns["_claim_daily_checked"] = lambda self: EV.append("claim_daily")
    check("daily & farm hooks bound", all(b in ns["_applied"] for b in (
        "DailyTask.run", "DailyTask.open_daily", "DailyTask.claim_daily",
        "TacetTask.farm_tacet", "ForgeryTask.farm_forgery", "SimulationTask.farm_simulation",
        "TacetTask.use_stamina", "BaseWWTask.get_stamina", "DailyTask.get_total_daily_points")), True)

    # get_total_daily_points (#181/#186)
    pt = lambda bs: types.SimpleNamespace(info={}, info_set=lambda k, v: None, log_info=lambda *a, **k: None, ocr=lambda *a, **k: bs)
    for bs, want in (([_Box("4", 195, 2, 16, 15), _Box("+40", 180, 2, 36, 13), _Box("140", 225, 15, 71, 51)], 140),
                     ([_Box(".160", 225, 15, 71, 51)], 160), ([], 0)):
        t = pt(bs); t.info_set = lambda k, v, _t=t: _t.info.__setitem__(k, v)
        check(f"get_total_daily_points -> {want}", (DailyTask.get_total_daily_points(t), t.info.get("total daily points")), (want, want))

    SUPPORT = ["Tacet Suppression", "Forgery Challenge", "Simulation Challenge"]
    def _wire(t):
        t.logs, t.shots, t.sleeps, t.info = [], [], [], {}
        t.log_info = lambda m, **k: t.logs.append(m); t.log_error = lambda m, **k: t.logs.append(m)
        t.screenshot = lambda n: t.shots.append(n); t.sleep = lambda s: t.sleeps.append(s)
        t.info_set = lambda k, v: t.info.__setitem__(k, v); t.ensure_main = lambda **k: EV.append("ensure_main")
        return t
    def _daily(used, points=60, target=SUPPORT[0], farm_err=None):
        EV.clear()
        farms = {c: _wire(object.__new__(c)) for c in (TacetTask, ForgeryTask, SimulationTask)}
        farms[TacetTask].farm_error = farm_err
        d = _wire(object.__new__(DailyTask))
        d.used, d.points, d.config, d.support_tasks = used, points, {"Which to Farm": target}, SUPPORT
        d.get_task_by_class = lambda cls: farms[cls]; d.farms = farms
        return d

    no_farm = str(tmpdir("fh-") / "no-stamina.flag"); ns["NO_STAMINA_FLAG"] = no_farm
    d = _daily(120); d._ark_kicked = True; d.run()
    check("upstream daily order, must_use=0, state reset & open_daily record", (
        EV, d._ark_kicked, d._ark_daily_read, any("上游这趟不刷体力" in m for m in d.logs),
    ), (["open_daily", ("farm_tacet", 0, d.config), "claim_daily", "claim_mail", "claim_battle_pass", "additional"], False, (120, False), False))
    d_180 = _daily(180); d_180.run()
    d_100 = _daily(0, points=100); d_100.run()
    check("180/100 leftover farm & open_daily read logged", (
        [e for e in EV if isinstance(e, tuple)],
        any("上游这趟不刷体力（已用 180/180，活跃度满 False）" in m for m in d_180.logs),
        any("上游这趟不刷体力（已用 0/180，活跃度满 True）" in m for m in d_100.logs),
    ), ([("farm_tacet", 0, d_100.config)], True, True))
    for tgt, nm in ((SUPPORT[1], "farm_forgery"), (SUPPORT[2], "farm_simulation")):
        d2 = _daily(180, target=tgt); d2.run()
        check(f"leftover {nm}", [e for e in EV if isinstance(e, tuple)], [(nm, 0, d2.config)])

    # Kicked-off detection (leftover farm + claim_daily + next_frame + split OCR)
    KBOX = [_Box("连接已断开"), _Box("账号在别处登录"), _Box("确认")]
    dk = _daily(180, farm_err=RuntimeError("WaitFailed")); dk.box_of_screen = lambda *a: None; dk.ocr = lambda *a, **k: list(KBOX)
    dk.run()
    check("kicked detected in leftover farm & claim_daily still runs",
          (any(m.startswith(ns["KICKED_LINE"]) for m in dk.logs), "claim_daily" in EV), (True, True))
    tc = _wire(object.__new__(DailyTask)); tc.box_of_screen = lambda *a: None; tc.ocr = lambda *a, **k: list(KBOX)
    tc.openF2Book = lambda f="": (_ for _ in ()).throw(Exception("can't find gray_book_boss"))
    check("kicked in claim_daily logged & reraises",
          (_raises(Exception, real_claim, tc), any(m.startswith(ns["KICKED_LINE"]) for m in tc.logs)), (True, True))
    for names, want in ((["账号在别处", "登录"], True), (["账号在别处登陆"], True), (["您的账号已在其他设备登录"], True), (["连接已断开", "网络异常"], False)):
        ts = _wire(object.__new__(DailyTask)); ts.box_of_screen = lambda *a: None; ts.next_frame = lambda: None
        ts.ocr = lambda *a, _n=names, **k: [_Box(x) for x in _n]
        check(f"kicked OCR {names}", ns["_say_if_kicked"](ts, "x，"), want)

    # No-stamina flag blocks all 3 farm tasks; use_stamina settlement shot & 5x reward-dialog retry
    Path(no_farm).write_text("")
    d_nf = _daily(180); d_nf.run()
    check("no-stamina flag blocks farm", ([e for e in EV if isinstance(e, tuple)], sum("刷体力已禁用" in m for m in d_nf.farms[TacetTask].logs)), ([], 1))
    disabled = _daily(120); disabled.run()
    os.remove(no_farm)
    boss_path = Path(no_farm).with_suffix(".boss"); boss_path.touch()
    no_tacet_path = Path(no_farm).with_suffix(".notacet"); no_tacet_path.touch()
    old_boss = ns["BOSS_MATERIAL_FILE"], ns["_boss_material"], ns["NO_TACET_FLAG"]
    try:
        ns["BOSS_MATERIAL_FILE"], ns["_boss_material"] = str(boss_path), lambda t: 60
        boss = _daily(120); boss.run()
        ns["BOSS_MATERIAL_FILE"] = str(boss_path) + ".gone"
        ns["NO_TACET_FLAG"] = str(no_tacet_path)
        tacet_off = _daily(120); tacet_off.run()
    finally:
        ns["BOSS_MATERIAL_FILE"], ns["_boss_material"], ns["NO_TACET_FLAG"] = old_boss
    check("TacetTask returns spent only for actual tacet runs & no-tacet flag blocks old tacet",
          (d.claim_tacet, disabled.claim_tacet, boss.claim_tacet, tacet_off.claim_tacet,
           any("无音区刷取已关闭" in m for m in tacet_off.farms[TacetTask].logs)),
          (True, False, False, False, True))

    # 周本优先铁律：本周周本未结清时必先打周本再刷日常体力，末尾不重复；周本未完成（失败或跳过）严禁刷日常体力与补刷体力
    def _daily_weekly(used=0, points=0, weekly_mode="ok"):
        EV.clear()
        farms = {c: _wire(object.__new__(c)) for c in (TacetTask, ForgeryTask, SimulationTask, FarmEchoTask)}
        fe = farms[FarmEchoTask]
        fe.config = {"Teleport to Boss": "Weekly Challenge"}
        def _fe_body(retries=3):
            EV.append("weekly_boss_first")
            if weekly_mode == "short":
                ns["_skip_short"](fe)
            elif weekly_mode == "err":
                raise RuntimeError("boss_crash")
            elif weekly_mode == "already_done":
                fe._ark_weekly_done = True
                raise ns["TaskDisabledException"]()
            elif weekly_mode == "left":
                fe._ark_weekly_left = 1         # 正常返回，但最后一次回读还剩 1 次
            return None
        fe._body = _fe_body
        d = _wire(object.__new__(DailyTask))
        d.used, d.points, d.support_tasks = used, points, SUPPORT
        d.config = {
            "Which to Farm": SUPPORT[1],
            "Additional Tasks to Run After Daily Task": ["Auto Farm all Nightmare Nest", "Check Weekly Garden", "Teleport and Farm 4C Echo"],
        }
        d.get_task_by_class = lambda cls: farms[cls]
        d.run_task_by_class = lambda cls: farms[cls].run() if cls is FarmEchoTask else None
        d.farms = farms
        return d

    dw_ok = _daily_weekly(used=0, weekly_mode="ok")
    dw_ok.run()
    check("weekly boss runs BEFORE daily stamina, dedups trailing run, and allows leftover farm", (
        EV[0], EV.count("weekly_boss_first"),
        any("末尾附加阶段不再重复" in m for m in dw_ok.farms[FarmEchoTask].logs),
        any(isinstance(e, tuple) and e[0] == "farm_forgery" for e in EV),
        EV.index("weekly_boss_first") < EV.index("open_daily"),
    ), ("weekly_boss_first", 1, True, True, True))

    dw_done = _daily_weekly(used=180, weekly_mode="already_done")
    dw_done.run()
    check("weekly boss 0/3 already done allows daily leftover farm", (
        EV[0], EV.count("weekly_boss_first"), any(isinstance(e, tuple) and e[0] == "farm_forgery" for e in EV),
    ), ("weekly_boss_first", 1, True))

    dw_block = _daily_weekly(used=0, weekly_mode="short")
    dw_block.config["Which to Farm"] = SUPPORT[0]; dw_block.run()
    check("weekly block returns numeric zero to DailyTask", dw_block.claim_tacet, False)
    dw_short = _daily_weekly(used=0, weekly_mode="short")
    dw_short.run()
    dw_err = _daily_weekly(used=180, weekly_mode="err")
    dw_err.run()
    check("weekly boss incomplete/failed BLOCKS both daily stamina and #14 leftover farm", (
        any(isinstance(e, tuple) for e in EV),
        any("禁止刷日常体力" in m for m in dw_short.farms[ForgeryTask].logs),
        any("跳过日常刷体力" in m for m in dw_err.logs),
    ), (False, True, True))
    dw_left = _daily_weekly(used=180, weekly_mode="left")
    dw_left.run()
    check("weekly boss returned normally but its last read-back says 1 left: stamina blocked too", (
        any(isinstance(e, tuple) for e in EV), any("本周还剩 1 次没领" in m for m in dw_left.logs)), (False, True))
    tu = _wire(object.__new__(TacetTask)); tu.wait_ocr = lambda *a, **k: [_Box("26", 1), _Box("75/240", 2)]; tu.result = (False, 60)
    check("use_stamina tacet_drops & read", (tu.use_stamina(60), tu.shots, tu.read), ((False, 60), ["tacet_drops"], (75, 26, 101)))
    tu2 = _wire(object.__new__(TacetTask)); tu2.wait_ocr = lambda *a, **k: [_Box("挑战成功", 1)]; tu2.result = (True, 60); tu2.use_stamina(60)
    check("reward dialog 5x unread -> -1", (tu2.read, tu2.sleeps, "stamina_error" in tu2.shots), ((-1, -1, -1), [1, 1, 1, 1], True))

    # --- 强敌领奖 (_boss_material) ---
    bf = str(tmpdir("bm-") / "ark-okww-boss-material.json"); ns["BOSS_MATERIAL_FILE"] = bf
    real_boss = ns["_boss_material"]
    Path(bf).write_text('{"target": "莉莉"}', encoding="utf-8")
    check("_boss_material_want", ns["_boss_material_want"](), {"target": "莉莉", "row": "共鸣者突破材料"})
    PAGE = [_Box("培养目标", 288, 155, 120, 33), _Box("莉莉", 288, 190, 120, 33), _Box("所需材料", 940, 155, 120, 33),
            _Box("讨伐强敌", 342, 528, 120, 33), _Box("产出共鸣者突破材料", 392, 564, 120, 33),
            _Box("共鸣者突破材料", 765, 420, 120, 33), _Box("1/46", 1430, 455, 50, 20), _Box("直接挑战", 1650, 420, 120, 33),
            _Box("156", 1100, 50, 60, 20), _Box("152/240", 1340, 50, 80, 20)]
    check("_boss_row", ns["_boss_row"](PAGE, "共鸣者突破材料")[:2], (1, 46))
    def _btask(owned=44, wave=152, spare=156, target="莉莉", topup=0, settle=True, cdlg=True):
        t = _wire(object.__new__(TacetTask))
        t.st = {"owned": owned, "wave": wave, "spare": spare, "sc": "world", "tu": topup}; t.steps = []
        t.openF2Book = lambda f="": (t.steps.append("book"), t.st.__setitem__("sc", "page"))
        t.click_relative = lambda x, y, **k: t.steps.append(("click", x, y))
        t.box_of_screen = lambda *a, **k: None; t.height_of_screen = lambda f: int(1080 * f)
        def _ocr(box=None, **k):
            sc = t.st["sc"]
            if sc == "page":
                return [b for b in PAGE if b.name not in ("1/46", "莉莉")] + [_Box(target, 288, 190, 120, 33), _Box(f"{t.st['owned']}/46", 1430, 455, 50, 20)]
            if sc == "dialog":
                return [_Box(str(t.st["spare"]), 1186, 48), _Box(f"{t.st['wave']}/240", 1410, 44), _Box("领取奖励", 450, 350),
                        _Box("领取奖励需消耗60点结晶波片，请确认是否领取？", 630, 520), _Box("取消", 640, 678), _Box("确认", 1260, 678)]
            if sc == "topup":
                return [_Box(str(t.st["spare"]), 1186, 48), _Box(f"{t.st['wave']}/240", 1410, 44), _Box("补充结晶波片", 960, 300),
                        _Box("请选择补充方式", 960, 360), _Box("取消", 640, 678), _Box("确认", 1260, 678)]
            return []
        t.ocr = _ocr; t.get_stamina = lambda: (t.st["wave"], t.st["spare"], t.st["wave"] + t.st["spare"])
        t.back = lambda **k: t.steps.append("back"); t.click_box = lambda b, **k: t.steps.append(("box", b.name, b.y))
        t.click_team_challenge = lambda: t.steps.append("challenge"); t.wait_in_team_and_world = lambda **k: None
        t.combat_once = lambda **k: t.steps.append("fight"); t.walk_to_treasure = lambda: t.steps.append("walk")
        t.pick_f = lambda handle_claim=True: (t.steps.append(("f", handle_claim)), t.st.__setitem__("sc", "dialog") if cdlg else None)
        t.info_incr = lambda k, v: t.info.__setitem__(k, t.info.get(k, 0) + v)
        t.wait_until = lambda c, **k: c()
        t.click_dialog_left_button = lambda: (t.steps.append("cancel"), t.st.__setitem__("sc", "world"))
        def _take(): t.st["owned"] += 4; t.st["wave"] -= 60; t.st["sc"] = "settle" if settle else "world"
        def _right():
            t.steps.append("confirm")
            if t.st["tu"] > 0 or t.st["wave"] < 60: t.st["sc"] = "topup"; return "btn"
            _take(); return "btn"
        t.click_dialog_right_button = _right; t.wait_feature = lambda n, **k: t.st["sc"] == "topup"
        def _clk(btn, **k):
            t.steps.append(("again", btn)); t.st["tu"] = 0; t.st["wave"] += t.st["spare"]; t.st["spare"] = 0
            if t.st["wave"] >= 60: _take()
            else: t.st["sc"] = "topup"
        t.click = _clk
        t.wait_click_ocr = lambda match=None, **k: (t.steps.append("exit"), t.st.__setitem__("sc", "world"), True)[2] if t.st["sc"] == "settle" and match.search("退出副本") else None
        return t
    bt1 = _btask(); bt2 = _btask(owned=10); bt3 = _btask(target="锁暝"); bt4 = _btask(wave=152, spare=0, topup=1)
    bt5 = _btask(cdlg=False); bt6 = _btask(settle=False)
    bt_gone = _btask(owned=44)
    _o3 = bt_gone.ocr
    bt_gone.ocr = lambda box=None, **k: [b for b in _o3(box=box, **k) if not (bt_gone.st["sc"] == "page" and bt_gone.st["owned"] >= 46 and (b.name in ("共鸣者突破材料", f"{bt_gone.st['owned']}/46") or (b.name == "直接挑战" and b.y == 420)))]
    bt_no_tab = _btask(owned=44); bt_no_tab.ocr = lambda box=None, **k: [_Box("素材获取", 102, 50), _Box("模拟领域", 342, 190)] if bt_no_tab.st["sc"] == "page" else []
    bt_flaky = _btask(owned=40); fl = [1]
    def _fl_fight(**k):
        bt_flaky.steps.append("fight")
        if fl[0]: fl[0] -= 1; raise RuntimeError("not in combat")
    bt_flaky.combat_once = _fl_fight; bt_flaky.teleport_to_heal = lambda: bt_flaky.steps.append("heal")

    # 4.0 根治回归：整屏 OCR 漏掉小号角标（.:）时，自动切 4 参数局部行带高分裁剪读出 14/46，兼容提前开放「单人挑战」详情页与详情弹窗「拥有」兜底
    bt_crop = _btask(owned=44)
    _orig_crop_ocr = bt_crop.ocr
    def _ocr_crop_full(*args, box=None, **k):
        sc = bt_crop.st["sc"]
        if sc == "page":
            if len(args) == 4:
                x1, _y1, x2, _y2 = args
                if x1 >= 0.45 and x2 <= 0.85:
                    return [_Box(f"{bt_crop.st['owned']}/46", 220, 40, 68, 22)]
                if x1 >= 0.78:
                    return [_Box("直接挑战", 60, 28, 120, 33)]
            return [b for b in PAGE if b.name not in ("1/46", "莉莉")] + [_Box("莉莉", 288, 190, 120, 33), _Box(".:", 1430, 455, 20, 20)]
        if sc == "solo_detail":
            return [_Box("单人挑战", 1620, 960, 140, 38)]
        return _orig_crop_ocr(box=box, **k)
    bt_crop.ocr = _ocr_crop_full
    solo_state = [False]
    early_dlg_state = [True]
    def _ocr_crop_with_early(*args, box=None, **k):
        if bt_crop.st["sc"] == "early_dlg":
            if len(args) == 4 and args[0] <= 0.25 and args[2] >= 0.75:
                return [_Box("目标区域限时提前开放，提前到达可能影响剧情体验，是否确认前往？", 500, 480, 620, 40)]
            return []
        return _ocr_crop_full(*args, box=box, **k)
    bt_crop.ocr = _ocr_crop_with_early
    bt_crop.find_one = lambda feat: solo_state[0] if feat == "team_start_challenge" else None
    _orig_cbox = bt_crop.click_box
    _orig_right = bt_crop.click_dialog_right_button
    def _right_with_early():
        if bt_crop.st["sc"] == "early_dlg":
            bt_crop.steps.append("early_confirm")
            early_dlg_state[0] = False
            bt_crop.st["sc"] = "solo_detail"
            return "btn"
        return _orig_right()
    bt_crop.click_dialog_right_button = _right_with_early
    def _cbox_solo(b, **k):
        _orig_cbox(b, **k)
        if b.name == "直接挑战":
            bt_crop.st["sc"] = "early_dlg" if early_dlg_state[0] else "solo_detail"
        elif b.name == "单人挑战":
            solo_state[0] = True
            bt_crop.st["sc"] = "world"
    bt_crop.click_box = _cbox_solo

    # #293 1-to-N 全覆盖动态 AST 门禁：自动解析 okww_files/parts/*.py.txt 全部中文 log_error / raise RuntimeError，0 条允许落入 _OKWW_UNTRANSLATED
    import ast as _ast
    from ark_relay.features import outcome as _out_mod
    _part_consts = {"BOSS_LINE": "强敌领奖：", "FAILED_MARK": ns.get("FAILED_MARK", "【ARK_FAIL】"), "NEST_COUNT_UNREAD": "指定点位的名字读到了，计数没读到"}
    def _render_err_ast(node):
        if isinstance(node, _ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, _ast.JoinedStr):
            out_s = []
            for v in node.values:
                if isinstance(v, _ast.Constant) and isinstance(v.value, str):
                    out_s.append(v.value)
                elif isinstance(v, _ast.FormattedValue):
                    nm = v.value.id if isinstance(v.value, _ast.Name) else ""
                    out_s.append(_part_consts.get(nm, "测试"))
            return "".join(out_s)
        return ""
    unreg_before = len(_out_mod._OKWW_UNTRANSLATED)
    said_boss_err = _out_mod._okww_say("TacetTask", "强敌领奖：出错，剩下的体力不刷（无音区关着）: 培养目标页异常。整屏读到 a | b", "RuntimeError")
    scanned_overlay_errs = 0
    for _pf in sorted((Path(__file__).resolve().parents[1] / "ark_relay" / "features" / "okww_files" / "parts").glob("*.py.txt")):
        _ptree = _ast.parse(_pf.read_text(encoding="utf-8"))
        _def_task = "NightmareNestTask" if "nest" in _pf.name else "FarmEchoTask" if "weekly" in _pf.name else "TacetTask" if "boss" in _pf.name else "DailyTask"
        for _n in _ast.walk(_ptree):
            _arg = None
            if isinstance(_n, _ast.Raise) and isinstance(_n.exc, _ast.Call) and getattr(_n.exc.func, "id", "") == "RuntimeError" and _n.exc.args:
                _arg = _n.exc.args[0]
            elif isinstance(_n, _ast.Call) and isinstance(_n.func, _ast.Attribute) and _n.func.attr == "log_error" and _n.args:
                _arg = _n.args[0]
            if _arg is not None:
                _rendered = _render_err_ast(_arg)
                if _rendered and re.search(r"[\u4e00-\u9fff]", _rendered):
                    scanned_overlay_errs += 1
                    _out_mod._okww_say(_def_task, _rendered, "RuntimeError")
    assert scanned_overlay_errs >= 18, f"expected >=18 overlay Chinese errors scanned, got {scanned_overlay_errs}"
    unreg_after = len(_out_mod._OKWW_UNTRANSLATED)

    check("强敌领奖 scenarios", (
        (real_boss(bt1), bt1.info.get("used stamina"), ("f", False) in bt1.steps),
        (real_boss(bt2), bt2.info.get("used stamina")),
        (real_boss(bt3), "fight" in bt3.steps, "boss_material_target" in bt3.shots),
        (real_boss(bt4), [s for s in bt4.steps if isinstance(s, tuple) and s[0] == "click"], "boss_material_topup_no_backup" in bt4.shots),
        "没出「领取奖励」框" in str(_caught(RuntimeError, real_boss, bt5)),
        "没等到结算页的「退出副本」" in str(_caught(RuntimeError, real_boss, bt6)),
        real_boss(bt_gone),
        (real_boss(bt_no_tab), "fight" in bt_no_tab.steps),
        (real_boss(bt_flaky), bt_flaky.steps.count("heal")),
        (real_boss(bt_crop), bt_crop.info.get("used stamina"), "early_confirm" in bt_crop.steps, any(s[0] == "box" and s[1] == "单人挑战" for s in bt_crop.steps if isinstance(s, tuple))),
        (said_boss_err.startswith("培养目标强敌："), "整屏读到" not in said_boss_err, unreg_after == unreg_before),
    ), (("complete", 60, True), ("short", 300), ("off", False, True), ("short", [], True),
        True, True, "complete", ("complete", False), ("complete", 1),
        ("complete", 60, True, True), (True, True, True)))
    os.remove(bf)


# =============================================================================
# 11. StartController._do_start (-t 1 -e) & Hotfix restart guard (#228)
# =============================================================================

def _part_param_start_and_hotfix_guard():
    """StartController._do_start CLI launch fix + #228 hotfix restart Exit-App suppression."""
    from ark_relay.core import texts
    from ark_relay.features import okww_overlay

    # --- StartController._do_start (v3.7.20-beta.3 fixture) ---
    FIX = (fx_dir(Path(__file__), "fixtures") / "okww-v3.7.20-beta.3-start_controller.py.txt").read_text(encoding="utf-8")
    CANCELLED = "was cancelled while the game was starting"
    class _Sig:
        def emit(self, *a): pass
    class _Task:
        def __init__(self, name, ex): self.name, self.executor, self._enabled, self.paused, self.exit_after_task = name, ex, False, False, False
        @property
        def enabled(self): return self._enabled
        def info_clear(self): pass
    class _Exec:
        def __init__(self): self.onetime_tasks, self.current_task, self.paused, self.queued, self.started = [_Task("DailyTask", self), _Task("Other", self)], None, False, [], 0
        def get_all_tasks(self): return list(self.onetime_tasks)
        def enqueue_onetime_task(self, t): self.queued.append(t)
        def start(self): self.started += 1
    def _sc_world(txt, *, install=True, start_exe=False, dev_ok=True):
        lines = []
        og = types.SimpleNamespace(executor=_Exec(), app=None, device_manager=types.SimpleNamespace(do_refresh=lambda *a: None))
        ok = types.ModuleType("ok"); ok.og = og
        ok.Handler = type("Handler", (), {"__init__": lambda self, *a: None, "post": lambda self, fn: fn()})
        lg = types.SimpleNamespace(info=lambda m, *a: lines.append(str(m)), error=lambda m, *a: lines.append(str(m)),
                                   warning=lambda m, *a: lines.append(str(m)), debug=lambda m, *a: lines.append(str(m)))
        ok.Logger = type("Logger", (), {"get_logger": staticmethod(lambda _n: lg)})
        mods = {"ok": ok}
        for name, attrs in (("ok.device", {}), ("ok.core", {}), ("ok.util", {}),
                            ("ok.device.capture", {"BaseWindowsCaptureMethod": object, "BrowserCaptureMethod": object}),
                            ("ok.core.events", {"communicate": types.SimpleNamespace(starting_emulator=_Sig(), task=_Sig())}),
                            ("ok.core.notifications", {"alert_error": lambda *a, **k: None, "alert_info": lambda *a, **k: None}),
                            ("ok.util.process", {"is_admin": lambda: True, "execute": lambda *a, **k: None, "WINDOWS_START_METHOD_START": "start"})):
            m = types.ModuleType(name); m.__dict__.update(attrs); mods[name] = m
        sc = types.ModuleType("ok.core.start_controller"); mods["ok.core.start_controller"] = sc
        with _with_modules(mods):
            exec(compile(txt, "start_controller.py", "exec"), sc.__dict__)
            ns = _overlay_ns({"__name__": "ark_ov_sc"}) if install else None
            sub = type("C", (sc.StartController,), {"check_auto_hdr": lambda self: None, "check_gpu_driver_post_processing": lambda self: None,
                                                    "start_device": lambda self, initial_refresh_done=False: dev_ok})
            return sub({"windows": {"start_exe": start_exe}}, threading.Event()), og, lines, ns
    c0, og0, l0, _ = _sc_world(FIX, install=False); c0.do_start(0, True)
    c1, og1, l1, ns1 = _sc_world(FIX); r1 = c1.do_start(0, True)
    c2, og2, _, _ = _sc_world(FIX, start_exe=True, dev_ok=False); r2 = c2.do_start(0, True)
    _, _, _, ns_old = _sc_world(FIX.replace("    def _pending(self):", "    def _pending_gone(self):"))
    _, _, _, ns_sig = _sc_world(FIX.replace("def _do_start(self, task=None, exit_after=False):", "def _do_start(self, task=None, exit_after=False, *, reason):"))
    check("StartController._do_start", (
        (any(CANCELLED in x for x in l0), og0.executor.onetime_tasks[0].enabled),
        ("StartController._do_start" in ns1["_applied"], r1, og1.executor.onetime_tasks[0].enabled,
         og1.executor.onetime_tasks[0].exit_after_task, og1.executor.started, c1._pending[1]),
        (r2, c2._pending[1], og2.executor.onetime_tasks[0].enabled),
        ("StartController._do_start" in ns_old["_applied"], [x for x in ns_old["_skipped"] if "StartController" in x["what"]]),
        ("StartController._do_start" in ns_sig["_applied"], len([x for x in ns_sig["_skipped"] if "StartController" in x["what"]])),
    ), ((True, False), (True, True, True, True, 1, []), (False, [], False), (False, []), (False, 1)))
    other = og1.executor.onetime_tasks[1]; c1._add_pending(other)
    check("upstream cancel preserved", (c1.cancel_task(other), c1.do_start(other, False, from_queue=True), other.enabled), (True, False, False))

    # --- #228 hotfix restart guard ---
    for k in ("HwndWindow.do_update_window_size", "BaseWWTask.wait_login"):
        check(f"_TARGET_CN[{k}] plain", (bool(okww_overlay._TARGET_CN.get(k)), texts.plain(okww_overlay._TARGET_CN.get(k, ""))), (True, []))
    def _hf_env(*, hw_extra=False, drop_login=False):
        quits, opts = [], {"Exit App when Game Exits": True}
        class _GC:
            def __init__(self): self.writes = []
            def get_config(self, k): return opts if k == "Basic Options" else {}
            def __setitem__(self, k, v): self.writes.append((k, v))
        class _HW:
            def __init__(self, seq):
                self.seq, self.global_config = list(seq), _GC()
                self.device_manager = types.SimpleNamespace(executor=types.SimpleNamespace(paused=False, pause=lambda: True))
            def _u(self):
                if self.seq.pop(0) if self.seq else False: return "alive"
                if self.global_config.get_config("Basic Options").get("Exit App when Game Exits"):
                    quits.append("quit"); return "exited"
                return "notified"
        _HW.do_update_window_size = (lambda self, extra: self._u()) if hw_extra else (lambda self: self._u())
        class _BWW(metaclass=_AnyMeta):
            def __init__(self, hw, scen="log+sleep"): self.hw, self.scen, self.started = hw, scen, 0
            def log_info(self, m, *a, **k): pass
            def tr(self, s): return s
            def click(self, t, *a, after_sleep=0, **k):
                if after_sleep >= 30: self.hw_mid = self.hw.do_update_window_size()
            def start_device(self): self.started += 1; return True
            def sleep(self, _s): pass
        if not drop_login:
            def _wl(self):
                self.log_info("Game update completed; the game will restart" if self.scen == "log+sleep" else "未知文案")
                self.click("ok", after_sleep=60); self.start_device(); self.sleep(30); return False
            _BWW.wait_login = _wl
        mods, _, _ = _ok_task_mods(base_ww=_BWW, hwnd=_HW, start_ctrl=type("StartController", (), {}))
        with _with_modules(mods):
            return _overlay_ns({"__name__": "ark_ov_hf"}), _HW, _BWW, quits, opts
    n1, Hw1, B1, q1, o1 = _hf_env()
    h1 = Hw1([False]); r_norm = h1.do_update_window_size(); q1.clear()
    h2 = Hw1([False, False]); t2 = B1(h2, "log+sleep"); t2.wait_login()
    mid2, after2 = list(q1), h2.do_update_window_size()
    q1.clear()
    h3 = Hw1([False, False]); t3 = B1(h3, "sleep_only"); t3.wait_login()
    mid3, after3 = list(q1), h3.do_update_window_size()
    n4, _, _, _, _ = _hf_env(hw_extra=True, drop_login=True)
    sk4 = {x["what"] for x in n4["_skipped"]}
    check("#228 hotfix guard", (
        r_norm, (t2.hw_mid, mid2, t2.started, o1["Exit App when Game Exits"], h2.global_config.writes, after2),
        (t3.hw_mid, mid3, after3),
        ("HwndWindow.do_update_window_size" in sk4, "BaseWWTask.wait_login" in sk4),
    ), ("exited", ("notified", [], 1, True, [], "exited"), ("notified", [], "exited"), (True, True)))


# =============================================================================
# 12. Echo farm lifecycle, stat/set targets, stall/restarts, backlog & stop bounds
# =============================================================================

def _part_echo_farm_lifecycle():
    """Echo farm start/retime/tick/finish, stat/set targets & ETA, stall cap, backlog, redbutton, schtasks."""
    import gzip
    from ark_relay.core import texts, winproc
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.core.engine import Engine
    from ark_relay.core.notify import route_of
    from ark_relay.features import commands, echofarm, okww_overlay, preupdate, redbutton, weeklyboss

    ORIG = {"Teleport to Boss": "Weekly Challenge", "Boss Level": "90", "Which Boss Challenge to Teleport": 1,
            "Which Weekly Boss to Teleport": 1, "Repeat Farm Count": 3, "Echo Pickup Method": "Walk"}
    NOW = datetime(2026, 9, 9, 4, 0, tzinfo=SERVER_TZ)
    def _fresh():
        rt = tmpdir("ef-")
        d = rt.joinpath(*echofarm._WORKING, "configs"); d.mkdir(parents=True)
        (d / "FarmEchoTask.json").write_text(json.dumps(ORIG, ensure_ascii=False), encoding="utf-8")
        c = _Cfg(rt); c.automas_dir = rt / "automas"
        md = c.automas_dir / "data" / "sid" / "Default" / "ConfigFile"; md.mkdir(parents=True)
        (md / "DailyTask.json").write_text("{}", encoding="utf-8")
        (md / "FarmEchoTask.json").write_text(json.dumps(ORIG, ensure_ascii=False), encoding="utf-8")
        return c
    cfg_now = lambda c: json.loads(echofarm._cfg_path(c.okww_dir).read_text(encoding="utf-8"))

    launched = []
    real_stop_script = echofarm.stop_okww_script
    with _patched(echofarm, _launch=lambda: (launched.append(1), (True, ""))[1],
                  stop_okww=lambda: (launched.append("stop"), "")[1],
                  stop_okww_script=lambda: (launched.append("script"), "")[1],
                  NO_CLAIM=str(tmpdir() / "no-claim")):
        # resolve_until, start, duplicate guard, retime, tick finish, master restore, rollback
        check("resolve_until", (echofarm.resolve_until("08:30", NOW).strftime("%m-%d %H:%M"),
                                echofarm.resolve_until("03:00", NOW).strftime("%m-%d %H:%M"),
                                echofarm.resolve_until("25:00", NOW)), ("09-09 08:30", "09-10 03:00", None))
        c = _fresh()
        ok, msg = echofarm.start(c, 1, "08:30", "天傀劫煞", now=NOW)
        af = cfg_now(c)
        ok_dup, _ = echofarm.start(c, 2, "09:00", "别的")
        ok_rt, msg_rt = echofarm.retime(c, "21:00", now=NOW)
        note = echofarm.tick(c, datetime(2026, 9, 9, 21, 0, tzinfo=SERVER_TZ))
        check("start -> retime -> tick finish", (
            ok and "天傀劫煞" in msg and "09:30" in msg, af["Teleport to Boss"], af["Boss Level"], af["Repeat Farm Count"],
            ok_dup, ok_rt and "22:00" in msg_rt, "到点了" in note, cfg_now(c) == ORIG, echofarm.current(c.state_dir), echofarm.no_claim_on(),
        ), (True, "Boss Challenge", "80", echofarm.BIG_COUNT, False, True, True, True, {}, False))
        # Master truth changed mid-farm + launch fail rollback + index validation + weekly mode
        cm = _fresh(); echofarm.start(cm, 3, "08:30", "第 3 个", now=NOW)
        with _patched(echofarm, _truth=lambda cfg, w: dict(ORIG, **{"Which Weekly Boss to Teleport": 7})):
            echofarm.finish(cm, "手动停止")
        check("master truth wins on restore", cfg_now(cm)["Which Weekly Boss to Teleport"], 7)
        cf = _fresh()
        with _patched(echofarm, _launch=lambda: (False, "fail")):
            okf, msgf = echofarm.start(cf, 1, "08:30", "天傀劫煞", now=NOW)
        check("launch fail rolls back config & no-claim", (okf, "已还原" in msgf, cfg_now(cf) == ORIG, echofarm.no_claim_on()), (False, True, True, False))
        for bad in (0, 31, "一", None):
            check(f"bad boss idx {bad!r}", echofarm.start(_fresh(), bad, "08:30", now=NOW)[0], False)
        cw = _fresh(); okw, _ = echofarm.start(cw, 2, "08:30", "周本", now=NOW, weekly=True)
        check("weekly farm mode & bounds", (
            okw, cfg_now(cw)["Teleport to Boss"], cfg_now(cw)["Which Weekly Boss to Teleport"], cfg_now(cw)["Boss Level"],
            echofarm.start(_fresh(), 10, "08:30", weekly=True, now=NOW)[0],
        ), (True, "Weekly Challenge", 2, "80", False))
        echofarm.finish(cw, "收尾")

        # Stat & set targets, seconds boundary, midnight rotation, ETA, wrap-up routing & level shown
        ovns = _overlay_ns()
        check("echo constants match overlay", (echofarm.ECHO_STATS, echofarm.DROP_LINE, echofarm.ECHO_SETS),
              (ovns["ECHO_STATS"], ovns["ECHO_DROP_LINE"], tuple(ovns["ECHO_SET_BADGES"])))
        for bad in (True, 3.9, -1, 0, 501, "三十", "²"):
            check(f"bad target_count {bad!r}", echofarm.start(_fresh(), 2, "08:30", now=NOW, weekly=True, target_stat="生命", target_count=bad)[0], False)
        dl = tmpdir("ef-log-") / "ok-script.log"
        drop2 = lambda hhmm, st, sn="unknown": f"2026-09-09 {hhmm}:00,000 INFO TaskExecutor FarmEchoTask:刷声骸掉落：stat={st} set={sn} looks=1 raw='{st}'\n"
        with _patched(weeklyboss, _okww_log=lambda: dl), _patched(echofarm, quiet_minutes=lambda now=None, since=None: 0.0):
            cset = _fresh()
            oks, msgs = echofarm.start(cset, 2, "08:30", "千傀重楼", now=NOW, weekly=True, target_stat="治疗效果加成", target_count=2, target_set="茜染怀想之花")
            dl.write_text(drop2("03:50", "治疗效果加成", "茜染怀想之花") + drop2("04:05", "治疗效果加成", "羽落空尘之歌")
                          + drop2("04:06", "治疗效果加成", "unknown") + drop2("04:08", "治疗效果加成", "茜染怀想之花"), encoding="utf-8")
            n_mid, _ = echofarm.tick_result(cset, datetime(2026, 9, 9, 4, 10, tzinfo=SERVER_TZ))
            eta_mid = echofarm.current(cset.state_dir).get("参考剩余分钟")
            dl.write_text(dl.read_text(encoding="utf-8") + drop2("04:12", "治疗效果加成", "茜染怀想之花"), encoding="utf-8")
            n_done, f_done = echofarm.tick_result(cset, datetime(2026, 9, 9, 4, 13, tzinfo=SERVER_TZ))
            check("target set counting & completion", (oks, n_mid, eta_mid is not None, "刷满了" in n_done and "已出 2/2" in n_done, f_done),
                  (True, "", True, True, False))
            # Seconds precision & midnight log rotation
            csec = _fresh()
            echofarm.start(csec, 2, "08:30", now=datetime(2026, 9, 9, 4, 10, 40, tzinfo=SERVER_TZ), weekly=True, target_stat="生命", target_count=1)
            dl.write_text("2026-09-09 04:10:05,000 INFO TaskExecutor FarmEchoTask:刷声骸掉落：stat=生命 set=unknown looks=1 raw='生命'\n", encoding="utf-8")
            check("same-minute earlier drop excluded", echofarm.tick_result(csec, datetime(2026, 9, 9, 4, 11, tzinfo=SERVER_TZ))[0], "")
            old_l = dl.parent / "ok-script.2026-09-08.log"
            old_l.write_text("2026-09-08 23:55:00,000 INFO TaskExecutor FarmEchoTask:刷声骸掉落：stat=生命 set=unknown looks=1 raw='生命'\n", encoding="utf-8")
            ts_old = datetime(2026, 9, 8, 23, 59, 59, tzinfo=SERVER_TZ).timestamp(); os.utime(old_l, (ts_old, ts_old))
            dl.write_text("2026-09-09 00:02:00,000 INFO TaskExecutor FarmEchoTask:刷声骸掉落：stat=生命 set=unknown looks=1 raw='生命'\n", encoding="utf-8")
            check("midnight rotated drops counted once", echofarm.drops_since(echofarm._started_at({"started_s": "2026-09-08 23:52:00"}))["总捡"], 2)
            old_l.unlink()
            # Wrap-up level shown & engine route (clean -> info, zero progress -> group)
            dl.write_text("2026-09-09 04:01:30,000 INFO TaskExecutor FarmEchoTask:boss_string is [Lv.90.天傀劫煞_0.97]\n"
                          "2026-09-09 04:02:00,000 INFO TaskExecutor FarmEchoTask:farm echo on the face\n", encoding="utf-8")
            clv = _fresh(); echofarm.start(clv, 1, "08:30", "天傀劫煞", now=NOW)
            eng = types.SimpleNamespace(cfg=clv, notifier=Notes2()); Engine._echo_farm_deadline(eng)
            check("clean wrap-up routes info & names Lv.90", (route_of(eng.notifier.sent[0][0], alert=eng.notifier.sent[0][2]),
                  "游戏里 Lv.90" in eng.notifier.sent[0][1]), ("info", True))
            dl.write_text("2026-09-09 04:05:00,000 INFO hwnd_window changed\n", encoding="utf-8")
            cz = _fresh(); echofarm.start(cz, 1, "08:30", "天傀劫煞", now=NOW)
            eng2 = types.SimpleNamespace(cfg=cz, notifier=Notes2()); Engine._echo_farm_deadline(eng2)
            check("zero progress wrap-up routes group", route_of(eng2.notifier.sent[0][0], alert=eng2.notifier.sent[0][2]), "group")

        # quiet_minutes: real 10-12 fixture, midnight rotation (#185), stall 30-min cap & reset
        day1012 = tmpdir("q-") / "ok-script.2026-10-12.log"
        day1012.write_bytes(gzip.decompress((fx_dir(Path(__file__), "fixtures") / "ok-script-2026-10-12-cut-152532.log.gz").read_bytes()))
        with _patched(weeklyboss, _okww_log=lambda: day1012):
            check("earlier session ignored in quiet_minutes",
                  round(echofarm.quiet_minutes(datetime(2026, 10, 12, 15, 33, 30, tzinfo=SERVER_TZ), datetime(2026, 10, 12, 15, 28, tzinfo=SERVER_TZ)), 1), 5.5)
        rot = tmpdir("rot-"); r_old, r_new = rot / "ok-script.2026-11-19.log", rot / "ok-script.log"
        r_old.write_text("2026-11-19 23:58:54,223 INFO TaskExecutor FarmEchoTask:enter combat\n", encoding="utf-8")
        ts1 = datetime(2026, 11, 19, 23, 59, 59, tzinfo=SERVER_TZ).timestamp(); os.utime(r_old, (ts1, ts1))
        r_new.write_text("2026-11-20 00:00:01,000 INFO TaskExecutor wait_until timeout\n", encoding="utf-8")
        ts2 = datetime(2026, 11, 20, 0, 0, 1, tzinfo=SERVER_TZ).timestamp(); os.utime(r_new, (ts2, ts2))
        with _patched(weeklyboss, _okww_log=lambda: r_new):
            check("#185 midnight rotation quiet_minutes", round(echofarm.quiet_minutes(datetime(2026, 11, 20, 0, 0, 2, tzinfo=SERVER_TZ), datetime(2026, 11, 19, 22, 57, tzinfo=SERVER_TZ)), 1), 1.1)
        # 30-min cumulative stall cap & reset on progress
        cs = _fresh(); echofarm.start(cs, 1, "23:59", "天傀劫煞", now=NOW)
        sl = tmpdir("stall-") / "ok.log"; sl.write_text("2026-09-09 04:01:00,000 INFO TaskExecutor FarmEchoTask:enter combat\n", encoding="utf-8")
        with _patched(weeklyboss, _okww_log=lambda: sl):
            ended = ""
            for m in range(7, 45, 6):
                ended = echofarm.tick(cs, NOW + timedelta(minutes=m))
                if ended: break
            check("30-min stall cap stops farm", ("天傀劫煞" in ended and "重开" in ended, echofarm.current(cs.state_dir)), (True, {}))

        # Backlog stale command, dispatch fields, redbutton 停止一切
        c_bl = _fresh()
        ok_stale, msg_stale = echofarm.start(c_bl, 1, "08:30", "天傀劫煞", now=datetime(2026, 9, 10, 8, 45, tzinfo=SERVER_TZ), sent=datetime(2026, 9, 9, 22, 0, tzinfo=SERVER_TZ))
        ok_fresh, _ = echofarm.start(c_bl, 1, "08:30", "天傀劫煞", now=datetime(2026, 9, 10, 8, 0, tzinfo=SERVER_TZ), sent=datetime(2026, 9, 9, 22, 0, tzinfo=SERVER_TZ))
        check("backlog stale vs valid", (ok_stale, "已经过了" in msg_stale, ok_fresh, echofarm.current(c_bl.state_dir)["until"]),
              (False, True, True, "2026-09-10 08:30"))
        echofarm.finish(c_bl, "收尾")
        seen_s = []
        with _patched(echofarm, start=lambda cfg, idx, until, name="", **kw: (seen_s.append((idx, until, name, kw)), (True, "ok"))[1]):
            commands.apply_for_cfg(c_bl, {"action": "echo_farm", "boss": 2, "until": "08:30", "weekly": True, "target_stat": "生命", "target_count": 3, "confirmed": True})
        check("dispatch passes weekly & targets", (seen_s[0][0], seen_s[0][3].get("weekly"), seen_s[0][3].get("target_stat"), seen_s[0][3].get("target_count")),
              (2, True, "生命", 3))
        cr = _fresh(); echofarm.start(cr, 1, "08:30", "天傀劫煞", now=NOW)
        with _patched(redbutton, _estop_stop_via_mas=lambda: [], _estop_kill=lambda: None,
                      _estop_alive=lambda: [], _estop_live_tasks=lambda: []):
            ok_rb, msg_rb = redbutton.estop(sleep=lambda _s: None, state_dir=cr.state_dir, cfg=cr)
        check("redbutton stops echo farm", (ok_rb, echofarm.current(cr.state_dir)), (True, {}))

    # --- Real stop_okww_script / stop_okww bounds + winproc UNKNOWN + schtasks timeout/GBK ---
    clk = {"t": 1000.0}
    def _stop_script_run(answers):
        it, naps = iter(answers), []
        with _patched(preupdate, _stop_okww_python=lambda timeout=None: clk.__setitem__("t", clk["t"] + 0.5),
                      okww_python_pids=lambda timeout=None: (clk.__setitem__("t", clk["t"] + 0.5), next(it))[1]):
            return real_stop_script(sleep=lambda n: (naps.append(n), clk.__setitem__("t", clk["t"] + n)), clock=lambda: clk["t"]), naps
    check("stop_okww_script outcomes", (_stop_script_run([[4242], []]), _stop_script_run([[4242]] * 60)[0], _stop_script_run([None, None])[0]),
          (("", [1]), "running", "unreadable"))
    mod = importlib.reload(sys.modules["ark_relay.features.echofarm"])
    mod.STOP_BAT = str(tmpdir() / "ark-okww-stop.bat")
    with _patched(winproc, any_running=lambda names: (winproc.ProcState.UNKNOWN, set())):
        check("winproc UNKNOWN never clean", bool(mod.game_alive()) and not any(x in mod.GAME_PROCS for x in mod.game_alive()), True)
    with _patched(winproc, any_running=lambda names: (winproc.ProcState.GONE, set())), \
            _patched(preupdate, okww_python_pids=lambda timeout=None: [777]), \
            _patched(subprocess, run=lambda *a, **k: types.SimpleNamespace(returncode=0, stdout=b"", stderr=b"")), \
            _patched(preupdate, _okww_quiesce=lambda *a, **k: None):
        note_py = mod.stop_okww(sleep=lambda _s: None)
        check("live pythonw reported & desktop kill written",
              ("OK-WW 脚本" in note_py and "777" not in note_py, "taskkill /F /PID 777" in Path(mod.STOP_BAT).read_text(encoding="utf-8")), (True, True))
    # schtasks timeout + GBK stderr decode
    seen_st = []
    with _patched(subprocess, run=lambda cmd, **k: (seen_st.append((cmd, k.get("timeout"))),
                  types.SimpleNamespace(returncode=1, stdout=b"", stderr="错误: 拒绝访问。\r\n".encode("gbk")))[1]):
        step_l, err_l, _ = mod._run_once_task(mod.TASK_NAME, str(tmpdir() / "a.bat"), "del %s")
    check("schtasks timeout & GBK decode", (bool(step_l), "拒绝访问" in err_l, seen_st[-1][1]), (True, True, mod.SCHTASKS_TIMEOUT))


if __name__ == "__main__":
    sys.exit(run_parts([
        _part_process_plan_i18n,
        _part_errors_and_exit_parsing,
        _part_collector_verdicts_and_tables,
        _part_dynamic_tables_and_resilience,
        _part_overlay_lifecycle_and_gates,
        _part_sig_compat_fuzz_gate,
        _part_daily_chests_and_battle_pass,
        _part_nest_overrides,
        _part_weekly_claim_entry_revive_scroll,
        _part_farm_hook_and_boss_material,
        _part_param_start_and_hotfix_guard,
        _part_echo_farm_lifecycle,
    ]))
