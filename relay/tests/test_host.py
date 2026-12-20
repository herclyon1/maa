"""Host process table, WMI/Win32 process watcher, launchers, and Windows service watchdog."""
from __future__ import annotations

# ruff: noqa: E402, PLC0415
import ast, contextlib, gc, http.client, importlib.util, io, json, logging, os, re, socket
import subprocess, sys, tempfile, threading, time, types, urllib.request as _ur, weakref
from datetime import datetime, timedelta, timezone
from pathlib import Path, PureWindowsPath

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _fakes import Grab, Pushes, _module, _Resp, _Stub, _stub_win32
from _parts import check, fx_dir, require, run_parts, tmpdir

RELAY = Path(__file__).resolve().parents[1]
ROOT = RELAY.parent
EF, EF_DONE = (Path("Endfield.exe"), Path("Launcher.exe")), "终末地 客户端已通过启动器更新"
_SVC_STUBS = ("win32serviceutil", "win32service", "win32event", "win32api", "win32con", "win32file",
              "servicemanager", "win32process", "win32security", "win32ts", "win32profile", "wmi", "pythoncom")


class _Records(logging.Handler):
    def __init__(self): super().__init__(logging.DEBUG); self.records = []
    def emit(self, record): self.records.append(record)
    def at(self, level): return [r for r in self.records if r.levelno == level]
    def msgs(self, level): return [r.getMessage() for r in self.at(level)]
    def loud(self): return [r for r in self.records if r.levelno >= logging.WARNING]


class _VClock:
    def __init__(self, now=1000.0): self.now, self.due = now, []
    def monotonic(self): return self.now
    def time(self): return self.now
    def at(self, delay, fn): self.due.append((self.now + delay, fn))
    def sleep(self, s):
        self.now += max(0.0, s)
        for item in [d for d in self.due if d[0] <= self.now]:
            self.due.remove(item); item[1]()


def _test_logger(name, *handlers):
    lg = logging.getLogger(name); lg.propagate = False; lg.setLevel(logging.DEBUG)
    for h in handlers: lg.addHandler(h)
    return lg

def _procwatch_rig(**fakes):
    for name in ("win32file", "win32security", "win32ts", "win32profile", "win32api", "win32con", "win32process", "win32event"):
        fakes.setdefault(name, _Stub(name))
    sys.path.insert(0, str(RELAY)); sys.modules.update(fakes); sys.modules.pop("app_main", None)
    import app_main
    from ark_relay.features import automas_keeper, errwatch, procwatch
    return app_main, procwatch, errwatch, (lambda t: [setattr(m, "time", t) for m in (app_main, procwatch, automas_keeper)])

def _watchdog_win32(metrics=lambda i: 0):
    _module("pywintypes", error=type("_PyError", (Exception,), {}))
    _module("servicemanager", LogMsg=lambda *a: None, EVENTLOG_INFORMATION_TYPE=4, PYS_SERVICE_STARTED=1)
    _module("win32api", GetSystemMetrics=metrics, CloseHandle=lambda h: None)
    _module("win32event", CreateEvent=lambda *a: None, SetEvent=lambda e: None, WaitForSingleObject=lambda *a: 0, WAIT_TIMEOUT=258)
    _module("win32service", SERVICE_ACCEPT_PRESHUTDOWN=0x100, SERVICE_CONTROL_PRESHUTDOWN=0xF, SERVICE_STOP_PENDING=3, SERVICE_AUTO_START=2)
    _module("win32serviceutil", ServiceFramework=object); _module("win32ts")
    sys.path.insert(0, str(ROOT / "packaging" / "watchdog"))

def _ok_ocr(*words, log_lines=None):
    return {"ok": True, "clicked": [], "log": list(log_lines or []), "ocr": [{"text": w, "x": 100, "y": 100 + 30 * i, "w": 80, "h": 20} for i, w in enumerate(words)]}
def _ok_click(word, clicked=None, log_lines=None):
    return {"ok": True, "clicked": [word] if clicked is None else clicked, "ocr": [], "log": list(log_lines or [])}
def _make_desk(dk, responses):
    q = list(responses)
    def spawn(e, c, a):
        ans = q.pop(0) if len(q) > 1 else q[0]
        if ans is None: return False
        Path(a[-1]).write_text(json.dumps(ans, ensure_ascii=False), encoding="utf-8"); return True
    return dk.Desktop(tmpdir() / "state", spawn=spawn, timeout=5)


def _part_apphost_covers_service():
    """app_main.AppHost has every attribute the code it runs reads off it."""
    MODULES = {"app_main": "app_main.py", "boot_stages": "boot_stages.py",
               "automas_keeper": "ark_relay/features/automas_keeper.py", "phone_channel": "ark_relay/features/phone.py"}
    def cls(tree, name): return next(n for n in ast.walk(tree) if isinstance(n, ast.ClassDef) and n.name == name)
    def _is(node, name): return isinstance(node, ast.Name) and node.id == name
    def parse(): return {m: ast.parse((RELAY / f).read_text(encoding="utf-8")) for m, f in MODULES.items()}

    def walk_host(trees):
        funcs = {m: {n.name: n for n in t.body if isinstance(n, ast.FunctionDef)} for m, t in trees.items()}
        home = {id(f): m for m, fs in funcs.items() for f in fs.values()}
        for m, t in trees.items():
            for n in ast.walk(t):
                if isinstance(n, ast.ImportFrom) and (n.module or "").rsplit(".", 1)[-1] in trees:
                    src = n.module.rsplit(".", 1)[-1]
                    funcs[m].update({a.asname or a.name: funcs[src][a.name] for a in n.names if a.name in funcs[src]})
        methods = {n.name: n for n in cls(trees["app_main"], "AppHost").body if isinstance(n, ast.FunctionDef)}
        used, stored, seen = {}, set(), set()

        def callee(mod, ref):
            if isinstance(ref, ast.Name) and ref.id in funcs[mod]: return home[id(funcs[mod][ref.id])], funcs[mod][ref.id]
            if isinstance(ref, ast.Attribute) and isinstance(ref.value, ast.Name) and ref.value.id in funcs and ref.attr in funcs[ref.value.id]:
                return ref.value.id, funcs[ref.value.id][ref.attr]
            return None
        def visit_args(cmod, cfn, args_list, param, prefix):
            names = [a.arg for a in cfn.args.posonlyargs + cfn.args.args]
            for i, a in enumerate(args_list):
                if _is(a, param) and i < len(names): visit(cmod, cfn, names[i], f"{prefix}{cmod}.{cfn.name}")
        def visit(mod, fn, param, path):
            if (mod, fn.name, param) in seen: return
            seen.add((mod, fn.name, param))
            for n in ast.walk(fn):
                if isinstance(n, ast.Attribute) and _is(n.value, param):
                    (stored.add(n.attr) if isinstance(n.ctx, ast.Store) else used.setdefault(n.attr, path))
                elif isinstance(n, ast.Call):
                    if isinstance(n.func, ast.Attribute) and _is(n.func.value, param) and n.func.attr in methods:
                        visit("app_main", methods[n.func.attr], "self", f"{path} > {n.func.attr}")
                    hit = callee(mod, n.func)
                    if hit:
                        visit_args(*hit, n.args, param, f"{path} > ")
                        for kw in n.keywords:
                            if _is(kw.value, param) and kw.arg: visit(hit[0], hit[1], kw.arg, f"{path} > {hit[0]}.{hit[1].name}")
                    kws = {kw.arg: kw.value for kw in n.keywords}; tgt = callee(mod, kws.get("target"))
                    if tgt and isinstance(kws.get("args"), ast.Tuple): visit_args(*tgt, kws["args"].elts, param, f"{path} > thread ")
        for name, mnode in sorted(methods.items()): visit("app_main", mnode, "self", f"AppHost.{name}")
        for fn in funcs["app_main"].values():
            if any(isinstance(n, ast.Assign) and any(_is(t, "host") for t in n.targets) for n in ast.walk(fn)): visit("app_main", fn, "host", f"app_main.{fn.name}")
        return used, stored, {f"{m}.{f}" for m, f, _ in seen}

    def missing(trees):
        host = cls(trees["app_main"], "AppHost")
        has = ({t.id for n in host.body if isinstance(n, ast.Assign) for t in n.targets if isinstance(t, ast.Name)}
               | {n.name for n in host.body if isinstance(n, ast.FunctionDef)}
               | {n.attr for n in ast.walk(host) if isinstance(n, ast.Attribute) and isinstance(n.ctx, ast.Store) and _is(n.value, "self")})
        used, stored, _ = walk_host(trees)
        return {a: p for a, p in used.items() if a not in has and a not in stored}

    trees = parse(); _, _, reached = walk_host(trees)
    for fn in ("app_main.main", "automas_keeper._loop", "boot_stages._stage_inbox_and_phone",
               "phone_channel._start_phone_channel", "app_main._end_session_window", "app_main._stop_requests"):
        require(f"walk reaches {fn}", fn in reached)
    gaps = missing(trees)
    require("AppHost lacks nothing", not gaps, "; ".join(f"{a} (via {p})" for a, p in sorted(gaps.items())))
    require("retired service.py is removed", not (RELAY / "service.py").exists())
    for mod, fn, param in (("automas_keeper", "_loop", "svc"), ("phone_channel", "_start_phone_channel", "svc"),
                           ("app_main", "_stop_requests", "host"), ("app_main", "main", "self")):
        pl = parse()
        next(n for n in ast.walk(pl[mod]) if isinstance(n, ast.FunctionDef) and n.name == fn).body.insert(
            0, ast.Expr(ast.Attribute(ast.Name(param, ast.Load()), "_not_on_host", ast.Load())))
        got = missing(pl); require(f"{mod}.{fn}: {param}._not_on_host", "_not_on_host" in got, got.get("_not_on_host", ""))
    t = parse(); host = cls(t["app_main"], "AppHost")
    host.body = [n for n in host.body if not (isinstance(n, ast.FunctionDef) and n.name == "_stop_in_boot")]
    got = missing(t); require("_stop_in_boot reported", "_stop_in_boot" in got, got.get("_stop_in_boot", ""))


def _part_estop_and_procnames():  # noqa: C901
    """Red button verification, estop windows, proc names pin, and unknown process-list guard."""
    sys.path.insert(0, str(RELAY))
    from ark_relay.core import config as C, engine as _engine, winproc as _wp
    from ark_relay.features import commands, okww_overlay as _ov, redbutton, snapshot as _snap

    check("ESTOP_EXES齐全", all(e in redbutton._ESTOP_EXES for e in (
        "Wuthering Waves.exe", "Client-Win64-Shipping.exe", "KRSDKExternal.exe", "ok-ww.exe",
        "MAA.exe", "MaaEnd.exe", "Endfield.exe", "dnplayer.exe", "Games.exe")), True)

    class Rig:
        def __init__(self, alive, tasks=()): self.alive, self.tasks, self.kills, self.stops, self.state = list(alive), list(tasks), 0, 0, tmpdir()
        def install(self):
            redbutton._estop_stop_via_mas = lambda: (setattr(self, "stops", self.stops + 1), ["早班"])[1]
            redbutton._estop_kill = lambda: setattr(self, "kills", self.kills + 1)
            redbutton._estop_alive = lambda: self.alive.pop(0) if self.alive else []
            redbutton._estop_live_tasks = lambda: self.tasks.pop(0) if self.tasks else []
            return self
        def run(self): return commands.estop(sleep=lambda n: None, state_dir=self.state)

    real = (redbutton._estop_stop_via_mas, redbutton._estop_kill, redbutton._estop_alive, redbutton._estop_live_tasks, redbutton._mas)
    for label, alive, tasks, want_ok, stops, starts, has, lacks in [
        ("一轮干净", [[]], (), True, 1, None, ["确认没了"], []), ("二次清完", [["MAA.exe"], []], (), True, 2, None, [], []),
        ("两轮仍活鸣潮", [["Client-Win64-Shipping.exe"]] * 2, (), False, None, None, ["鸣潮", "紧急停止", "整队重跑"], ["已停一切", "Client-Win64-Shipping"]),
        ("进程表读不到", [["进程表读不到"]] * 2, (), False, None, None, ["进程表读不到"], []),
        ("任务残留二次清", [[], []], [[("t-2", "MaaEnd")], []], True, 2, None, ["AUTO-MAS 也没有在跑的任务了"], []),
        ("任务两轮仍在", [[], []], [[("t-2", "早班")], [("t-3", "早班")]], False, None, "没停干净：", ["AUTO-MAS 还记着有任务在跑：早班", "紧急停止", "整队重跑"], ["已停一切"]),
        ("进程任务都在", [["MaaEnd.exe"]] * 2, [[("t", "早班")]] * 2, False, None, None, ["终末地的脚本", "早班"], ["MaaEnd.exe"]),
        ("任务列表读不到", [[], []], [None, None], False, 2, "没停干净：", ["问不到 AUTO-MAS 还有没有任务在跑"], [])]:
        r = Rig(alive, tasks).install(); ok, msg = r.run()
        check(label, (ok, r.stops if stops is not None else stops, True if not starts else msg.startswith(starts), all(w in msg for w in has), any(w in msg for w in lacks)), (want_ok, stops, True, True, False))

    r = Rig([[]]).install(); r.run(); rows = json.loads((r.state / commands.ESTOP_WINDOWS_FILE).read_text(encoding="utf-8")); wins = commands.estop_windows(r.state)
    d = tmpdir(); (d / commands.ESTOP_WINDOWS_FILE).write_text(json.dumps([{"start": "2026-09-30T09:46:40+08:00"}, {"start": "2026-09-30T20:00:00+08:00", "end": "2026-09-30T20:01:00+08:00"}]), encoding="utf-8")
    w = commands.estop_windows(d)
    def T(*hms, tz=commands.SERVER_TZ): return datetime(2026, 9, 30, *hms, tzinfo=tz)
    W = [(T(9, 46, 28), T(9, 47, 22))]
    labels_got = [commands.estop_label(ws, s, e) for ws, s, e in ((w, T(9, 40), T(9, 47)), (w, T(9, 40), T(9, 55)), (W, T(9, 38), T(9, 46, 58)), (W, T(9, 46, 58), T(9, 47, 10)), (W, T(9, 40), T(10, 5)), (W, T(9, 30), T(9, 46)), (W, T(9, 38, tz=None), T(9, 47, tz=None)))]
    (d / commands.ESTOP_WINDOWS_FILE).write_text("{坏", encoding="utf-8"); d2 = tmpdir()
    for _ in range(25): Rig([[]]).install(); commands.estop(sleep=lambda n: None, state_dir=d2)
    check("急停窗口/保守窗/label/上限20",
          ((len(rows), sorted(rows[0]), len(wins), wins[0][0] <= wins[0][1], wins[0][0].utcoffset().total_seconds()),
           [x[0].strftime("%H:%M") for x in w], labels_got, commands.estop_windows(tmpdir()), commands.estop_windows(d),
           len(json.loads((d2 / commands.ESTOP_WINDOWS_FILE).read_text(encoding="utf-8")))),
          ((1, ["end", "start"], 1, True, 8 * 3600), ["09:46", "20:00"], ["09:46 停一切", "", "09:46 停一切", "09:46 停一切", "", "", "09:46 停一切"], [], [], 20))
    (redbutton._estop_stop_via_mas, redbutton._estop_kill, redbutton._estop_alive, redbutton._estop_live_tasks, redbutton._mas) = real

    calls, TWO = [], [("dispatch-abc", "MaaEnd"), ("dispatch-def", "早班")]
    redbutton._mas = lambda p, b=None, timeout=20: (calls.append((p, b)), {"code": 200})[1]
    redbutton._estop_live_tasks = lambda: TWO
    s1 = redbutton._estop_stop_via_mas(); c1 = list(calls); calls.clear()
    redbutton._estop_live_tasks = lambda: None; s2 = redbutton._estop_stop_via_mas(); c2 = [b for p, b in calls if p == "/api/dispatch/stop"]
    redbutton._mas = lambda p, b=None, timeout=20: {"code": 500, "message": "KeyError"} if b == {"taskId": "dispatch-abc"} else {"code": 200}
    redbutton._estop_live_tasks = lambda: TWO; s3 = redbutton._estop_stop_via_mas()
    redbutton._mas, redbutton._estop_live_tasks = real[4], real[3]
    check("_estop_stop_via_mas按taskId/读不到不乱停/500不算停",
          (s1, c1, any(p in ("/api/scripts/get", "/api/queue/get") for p, _ in c1), s2, c2, s3),
          (["MaaEnd", "早班"], [("/api/dispatch/stop", {"taskId": "dispatch-abc"}), ("/api/dispatch/stop", {"taskId": "dispatch-def"})], False, [], [], ["早班"]))

    real_urlopen, seen_req = _ur.urlopen, []
    SNAP = {"tasks": [
        {"taskId": "done-1", "mode": "AutoProxy", "task": {"scripts": {"order": [{"uid": "s0"}], "data": {"s0": {"info": {"name": "OK-WW", "status": "完成"}}}}}},
        {"taskId": "live-2", "mode": "AutoProxy", "task": {"scripts": {"order": [{"uid": "s0"}, {"uid": "s1"}],
         "data": {"s0": {"info": {"name": "OK-WW", "status": "完成"}}, "s1": {"info": {"name": "MaaEnd", "status": "运行"}}}}}},
        {"taskId": "fresh-3", "mode": "早班", "task": {"scripts": {"order": [], "data": {}}}}]}
    _ur.urlopen = lambda req, timeout=None: (seen_req.append(req), _Resp(SNAP))[1]
    live = redbutton._estop_live_tasks()
    _ur.urlopen = lambda *a, **k: (_ for _ in ()).throw(OSError("连不上"))
    live_err = redbutton._estop_live_tasks(); _ur.urlopen = real_urlopen
    check("runtime-snapshot与报错None",
          ([t for t, _ in live], live[0][1], live[1][1], isinstance(seen_req[0], str),
           seen_req[0].endswith("/api/dispatch/runtime-snapshot"), bool(live), live_err),
          (["live-2", "fresh-3"], "OK-WW、MaaEnd", "早班", True, True, _engine._judge_snapshot(SNAP), None))

    real_okww_running = _ov.okww_running; C.IS_WINDOWS = True
    def _rows(*names): return _wp.ProcState.ALIVE, [_wp.ProcInfo(i + 1, n, "", (), 1.0) for i, n in enumerate(names)]
    _ov.okww_running = lambda: False; _wp.snapshot = lambda: _rows("MAA.exe", "client-win64-shipping.exe")
    a1 = set(redbutton._estop_alive()); _wp.snapshot = lambda: _rows("explorer.exe"); a2 = redbutton._estop_alive()
    _wp.snapshot = lambda: _rows("pythonw.exe")
    ww_lens = []
    for v in (True, None, False):
        _ov.okww_running = lambda v=v: v; ww_lens.append(len(redbutton._estop_alive()))
    _ov.okww_running = lambda: True; ww_lbl = [redbutton._ESTOP_LABELS.get(a) for a in redbutton._estop_alive()]
    _wp.snapshot = lambda: _rows("AUTO-MAS.exe", "pythonw.exe"); rt_ww = []
    for v in (True, None, False):
        _ov.okww_running = lambda v=v: v; _snap._okww_alive.update(at=None); o = {}; _snap._runtime(o); rt_ww.append(o.get("程序", {}).get("ok-ww"))
    _ov.okww_running = real_okww_running; _wp.snapshot = lambda: (_wp.ProcState.UNKNOWN, [])
    check("_estop_alive大小写/okww/runtime/UNKNOWN",
          (a1, a2, ww_lens, ww_lbl, rt_ww, redbutton._estop_alive()),
          ({"MAA.exe", "Client-Win64-Shipping.exe"}, [], [1, 1, 0], ["鸣潮的脚本"], [True, True, False], ["读不到正在运行的程序列表"]))

    check("BUSY_PROCS与OKWW命令行", (all(n in C.BUSY_PROCS for n in ("Endfield.exe", "Client-Win64-Shipping.exe", "dnplayer.exe", "MAA.exe", "MaaEnd.exe", "ok-ww.exe")), C.OKWW_CMDLINE, "pythonw.exe" in C.PYTHON_HOSTS), (True, "ok-ww", True))
    for rel, no_mumu, words in (("relay/ark_relay/core/config.py", True, ()), ("scripts/mac/watch-run.sh", True, ("launch.py", "busy", "--games")),
                                ("scripts/mac/estop.sh", True, ("dnplayer", "ok-ww", "CommandLine")), ("relay/ark_relay/features/snapshot.py", False, ("BUSY_PROCS",)),
                                ("scripts/windows/dispatch_guard.py", False, ("GAME_PROCS", "SCRIPT_PROCS", "relay_busy.reasons"))):
        body = (ROOT / rel).read_text(encoding="utf-8")
        check(f"pin:{rel}", (False if not no_mumu else ('"MuMuPlayer' in body or "'MuMuPlayer" in body), all(w in body for w in words)), (False, True))

    _stub_win32(*_SVC_STUBS); import boot_stages; from ark_relay.features import automas_keeper
    inst = [(setattr(_wp, "snapshot", lambda s=snap: s), automas_keeper._installer_running())[1]
            for snap in ((_wp.ProcState.UNKNOWN, []), (_wp.ProcState.ALIVE, [_wp.ProcInfo(1, "AUTO-MAS-Setup.exe", "", (), 1.0)]),
                         (_wp.ProcState.ALIVE, [_wp.ProcInfo(4, "explorer.exe", "", (), 1.0)]))]
    rows_log: list = []
    lg = types.SimpleNamespace(info=lambda m, *a, **k: rows_log.append(("INFO", m % a if a else m)), warning=lambda m, *a, **k: rows_log.append(("WARNING", m % a if a else m)), exception=lambda m, *a, **k: rows_log.append(("ERROR", m % a if a else m)))
    k = automas_keeper._AutomasKeeper.__new__(automas_keeper._AutomasKeeper)
    vars(k).update(log=lg, notifier=types.SimpleNamespace(send=lambda *a, **k: []), revive_failures=0, revive_alerted=False, shell_only_since=None, shell_grace_noted=False, gone=None)
    revived = []; automas_keeper._installer_running, automas_keeper._automas_shell_running, boot_stages._revive_automas = (lambda: None), (lambda: False), (lambda: revived.append(1))
    k._revive(1000.0); said = " ".join(m for _, m in rows_log)
    check("未知进程表防护", (inst, revived, "安装程序正在运行" in said, "读不到" in said, any(lv == "WARNING" for lv, _ in rows_log)), ([None, True, False], [], False, True, True))


def _part_farm_and_quoting():
    """Echo-farm windowless launcher + PowerShell scheduled-task quoting."""
    sys.path.insert(0, str(RELAY))
    from ark_relay.features import echofarm, preupdate as C

    root = tmpdir(); py = root / "data" / "apps" / "ok-ww" / "python" / "pythonw.exe"
    main = root.joinpath(*echofarm._WORKING, "main.py")
    py.parent.mkdir(parents=True); main.parent.mkdir(parents=True); py.write_text("", encoding="utf-8"); main.write_text("", encoding="utf-8")
    bat = tmpdir() / "farm.bat"; echofarm.BAT, os.environ["ARK_OKWW_DIR"] = str(bat), str(root)
    ran, real_run, real_u = [], subprocess.run, os.environ.get("ARK_DESKTOP_USER")
    subprocess.run = lambda *a, **k: (ran.append(list(a[0]) if a else []), types.SimpleNamespace(returncode=0, stderr=b""))[1]
    os.environ["ARK_DESKTOP_USER"] = "player1"
    try:
        ok, why = echofarm._launch()
    finally:
        subprocess.run = real_run
        os.environ.pop("ARK_DESKTOP_USER") if real_u is None else os.environ.__setitem__("ARK_DESKTOP_USER", real_u)
    text = bat.read_text(encoding="utf-8"); py.unlink(); ok2, why2 = echofarm._launch()
    check("farm启动/schtasks/缺exe",
          (ok, why, all(p in text for p in ('start ""', "pythonw.exe", "cd /d", f"-t {echofarm.OKWW_TASK_INDEX}")),
           any("schtasks" in c and "/create" in c for c in ran), any("schtasks" in c and "/run" in c for c in ran),
           any("/it" in c for c in ran), ok2, "找不到" in why2,
           [c[c.index("/ru") + 1] for c in ran if "/ru" in c]),
          (True, "", True, True, True, True, False, True, ["player1"]))

    def ps_statements(script):
        out, cur = [], []
        for m in re.finditer(r"'(?:''|[^'])*'|\"(?:`.|\"\"|[^\"])*\"|;|[^ \t;]+", script):
            t = m.group(0)
            if t == ";": out.append(cur); cur = []
            elif t.startswith("'"): cur.append(t[1:-1].replace("''", "'"))
            elif t.startswith('"'): cur.append(re.sub(r"`(.)|\"\"", lambda x: x.group(1) or '"', t[1:-1]))
            else: cur.append(t)
        return out + ([cur] if cur else [])

    def win_argv(line):
        args, cur, inq, have, i = [], "", False, False, 0
        while i < len(line):
            c = line[i]
            if c == "\\":
                j = i
                while j < len(line) and line[j] == "\\": j += 1
                k = j - i
                if j < len(line) and line[j] == '"': cur += "\\" * (k // 2) + ('"' if k % 2 else ""); i = j + (k % 2)
                else: cur += "\\" * k; i = j
                have = True
            elif c == '"': inq, have, i = not inq, True, i + 1
            elif c in " \t" and not inq:
                if have: args.append(cur)
                cur, have, i = "", False, i + 1
            else: cur, have, i = cur + c, True, i + 1
        return args + ([cur] if have else [])

    def action_params(script):
        stmt = next(s for s in ps_statements(script) if any("New-ScheduledTaskAction" in t for t in s))
        toks = stmt[stmt.index(next(t for t in stmt if t.endswith("New-ScheduledTaskAction"))) + 1:]
        got, loose, i = {}, [], 0
        while i < len(toks):
            if toks[i] in ("-Execute", "-Argument", "-WorkingDirectory") and i + 1 < len(toks): got[toks[i]] = toks[i + 1]; i += 2
            else: loose.append(toks[i]); i += 1
        got["loose"] = loose; return got

    work, odd, ps1 = tmpdir() / "desktop", tmpdir() / "it's here", r"C:\ProgramData\ark-relay\state\okww-shot.ps1"
    for label, exe, cwd, args in [
        ("Program Files+参数", PureWindowsPath(str(C._PWSH7)), work, ("-NoProfile", "-ExecutionPolicy", "Bypass", "-File", ps1)),
        ("无空格路径", PureWindowsPath(r"C:\Tools\pwsh\pwsh.exe"), work, ("-File", "agent.ps1")),
        ("含空格和单引号目录", PureWindowsPath(str(C._PWSH7)), odd, ("-File", str(odd / "a.ps1"))),
    ]:
        seen = []
        C.subprocess.run = lambda argv, **kw: (seen.append(argv), subprocess.CompletedProcess(argv, 0, b"", b""))[1]
        C._pwsh = lambda: str(C._PWSH7)
        ok_s = C._spawn_via_task(exe, cwd, args)
        got = action_params(seen[0][seen[0].index("-Command") + 1])
        check(label, (ok_s, got["loose"], got.get("-Execute"), got.get("-WorkingDirectory"), win_argv(got.get("-Argument", "")),
                      True if not label.startswith("Program") else got.get("-Argument") == subprocess.list2cmdline(list(args))),
              (True, [], str(exe), str(cwd), list(args), True))
    old = ('$a=New-ScheduledTaskAction -Execute "C:\\py\\pythonw.exe" -Argument "-I C:\\w\\l.py '
           '"C:\\Program Files\\PowerShell\\7\\pwsh.exe" -File a.ps1" -WorkingDirectory "C:\\w";')
    got_old = action_params(old)
    check("tokenizer复现10-11旧命令截断", (got_old.get("-Argument"), len(got_old["loose"]) > 0), ("-I C:\\w\\l.py ", True))


def _part_launcher_states():
    """Endfield launcher state machine, confirm dialog, missed-click retries, and quiet missing-window."""
    sys.path.insert(0, str(RELAY))
    from ark_relay.core import desktop as dk
    from ark_relay.core.desktop import Line, Screen
    from ark_relay.features import gameupdate as gug

    clock, slept, events = {"t": 0.0}, [], []
    def fake_sleep(s): slept.append(s); clock["t"] += s
    gug.time = types.SimpleNamespace(monotonic=lambda: clock["t"], sleep=fake_sleep)
    gug.kill = lambda *names: events.append(("kill",) + names)
    gug._spawn = lambda exe, cwd=None: events.append(("spawn", exe.name)) or True

    class FakeDesk:
        def __init__(self, screens, click_ok=True): self.screens, self.click_ok, self.clicks = list(screens), click_ok, []
        def read(self, focus=None, settle_ms=0):
            spec = self.screens.pop(0) if len(self.screens) > 1 else self.screens[0]
            if isinstance(spec, tuple) and spec[0] == "error":
                events.append(("read", focus, ("<error>",))); return Screen([], Path("shot-x.png"), error=spec[1])
            missing = isinstance(spec, tuple) and spec[0] == "missing"
            txts = spec[1] if missing else spec
            scr = Screen([Line(t, 100, 100 + 30 * i, 80, 20) for i, t in enumerate(txts)], Path("shot-x.png"))
            scr.focus_missing = missing; events.append(("read", focus, tuple(txts))); return scr
        def _ok(self, what):
            ok = self.click_ok(what) if callable(self.click_ok) else self.click_ok
            self.clicks.append(what); events.append(("click", what, ok)); return ok
        def click_text(self, text, focus=None): return self._ok(text)
        def click(self, x, y, focus=None): return self._ok((x, y))

    def run(d, **kw):
        events.clear(); slept.clear(); clock["t"] = 0.0; probs = []
        return d, gug.update_endfield(d, *EF, problems=probs, sleep=fake_sleep, **kw), probs
    def games_killed(early=False):
        src = [e for i, e in enumerate(events) if not early or not any(x[0] == "click" for x in events[:i + 1])]
        return [e for e in src if e[0] == "kill" and "Games.exe" in e]

    d, out, probs = run(FakeDesk([["更新游戏"], ["开始游戏"]]), budget_s=3)
    check("预算不足启动耗时，不杀不拉", (out, bool(probs), events, slept), ("", True, [], []))
    d, out, probs = run(FakeDesk([("missing", ["开始游戏"])]))
    check("缺启动器窗", (out, any("没找到启动器窗口" in p and "Games" in p and "shot-x.png" in p for p in probs), d.clicks, games_killed()), ("", True, [], []))
    d, out, probs = run(FakeDesk([["鹰角启动器", "正在下载 45%", "开始游戏"], ["安装中"], ["开始游戏"], ["点击任意位置继续"]]), poll_s=30)
    check("已在下载等完", (games_killed(True), "更新游戏" in d.clicks, [p for p in probs if "没读到按钮" in p], out), ([], False, [], EF_DONE))
    d, out, probs = run(FakeDesk([["-以％36．。6．78678967", "么"]]))
    check("乱码报问题不杀", (out, any("没读到按钮" in p and "shot-x.png" in p for p in probs), games_killed()), ("", True, []))
    d, out, probs = run(FakeDesk([["更新游戏"], ["开始游戏"]], click_ok=lambda w: w != "开始游戏"))
    check("开始游戏没点上", ("没点上" in out, 90 in slept, [e for e in events if e[0] == "read" and e[1] == "Endfield"]), (True, False, []))
    d, out, probs = run(FakeDesk([["更新游戏"], ["开始游戏"], ["资源初始化更新完成，请重启游戏", "确认"], ["点击任意位置继续"]], click_ok=lambda w: w != "确认"))
    check("确认没点上经启动器重开", (d.clicks.count("开始游戏"), ("spawn", "Endfield.exe") in events, out), (2, False, EF_DONE))
    for last, why in (("客户端版本已过时", "客户端已过时"), ("正在编译着色器", "15 分钟")):
        _, out, probs = run(FakeDesk([["更新游戏"], ["开始游戏"], [last]]))
        check(f"{last}不报更新", (out, any(why in p for p in probs)), ("", True))
    d, out, probs = run(FakeDesk([("error", "超时")]))
    check("桌面助手超时", (out, any("读屏失败" in p and "超时" in p for p in probs), any("没读到按钮" in p for p in probs), d.clicks, games_killed()), ("", True, False, [], []))

    SPACE_DIALOG = [Line(*x) for x in (
        ("控]面板", 90, 61, 48, 11), ("Clashfor", 163, 61, 52, 10), ("Windows", 163, 78, 53, 10),
        ("-所需空间：", 749, 475, 77, 12), ("-剩余空间：", 749, 501, 77, 12), ("-补丁&72G", 760, 540, 68, 11),
        ("1&99G（包衤卜丁：872G）", 840, 477, 178, 13), ("1409G", 840, 503, 56, 11), ("系统提示", 929, 416, 64, 16),
        ("-所需空间：18．99G（包台补丁：872G)", 749, 474, 269, 15), ("剩空间：140．59G", 766, 500, 131, 13), ("-补丁&72G", 760, 539, 68, 11))]
    CONFIRM_BOX = (968, 587, 1170, 626)

    class DialogLauncher:
        def __init__(self, dialog_first=False, button_works=True): self.state, self.button_works, self.clicks, self.dl = "dialog" if dialog_first else "update", button_works, [], 0
        def read(self, focus=None, settle_ms=0):
            if focus == "Endfield": lines = [Line("点击任意位置继续", 900, 900, 160, 20)]
            elif self.state == "update": lines = [Line("更新游戏", 1380, 790, 90, 20)]
            elif self.state == "dialog": lines = list(SPACE_DIALOG)
            elif self.state == "downloading" and self.dl < 2: self.dl += 1; lines = [Line("正在下载 45%", 700, 790, 120, 20)]
            else: lines = [Line("开始游戏", 1380, 790, 90, 20)]
            events.append(("read", focus, tuple(ln.text for ln in lines))); return Screen(lines, Path("shot-x.png"))
        def click_text(self, text, focus=None):
            ok = (text == "更新游戏" and self.state == "update") or (text == "开始游戏" and self.state == "downloading")
            if text == "更新游戏" and ok: self.state = "dialog"
            self.clicks.append(text); events.append(("click", text, ok)); return ok
        def click(self, x, y, focus=None):
            self.clicks.append((x, y)); events.append(("click", (x, y), True))
            if CONFIRM_BOX[0] <= x <= CONFIRM_BOX[2] and CONFIRM_BOX[1] <= y <= CONFIRM_BOX[3] and self.button_works and self.state == "dialog": self.state = "downloading"
            return True

    def hits(d): return [c for c in d.clicks if isinstance(c, tuple) and CONFIRM_BOX[0] <= c[0] <= CONFIRM_BOX[2] and CONFIRM_BOX[1] <= c[1] <= CONFIRM_BOX[3]]
    d1, o1, p1 = run(DialogLauncher(), poll_s=30); d2, o2, p2 = run(DialogLauncher(dialog_first=True), poll_s=30)
    d3, o3, p3 = run(DialogLauncher(button_works=False), poll_s=30); sl3, gk3 = sum(slept), games_killed()
    d4, o4, p4 = run(FakeDesk([["鹰角启动器", "校验中"], ["开始游戏"], ["点击任意位置继续"]]), poll_s=30); gone = ("missing", [])
    d5, o5, p5 = run(FakeDesk([["更新游戏"], ["开始游戏"], gone, gone, ["开始游戏"], ["点击任意位置继续"]]), poll_s=30)
    class StuckStart(FakeDesk):
        def read(self, focus=None, settle_ms=0): return Screen([], Path("shot-x.png"), focus_missing=True) if focus == "Endfield" else super().read(focus=focus, settle_ms=settle_ms)
    d6, o6, p6 = run(StuckStart([["更新游戏"], ["开始游戏"]]), poll_s=30)
    check("系统提示/校验/点偏/3次收口",
          ((len(hits(d1)), [p for p in p1 if "没等到" in p], o1), (len(hits(d2)), [p for p in p2 if "没读到按钮" in p], "更新游戏" in d2.clicks, o2),
           (o3, len(hits(d3)), any("系统提示" in p and "shot-x.png" in p for p in p3), sl3 < 2400, gk3),
           (o4, p4), (o5, d5.clicks.count("开始游戏"), p5),
           (o6, d6.clicks.count("开始游戏"), any("点了 3 次" in p and "没等到游戏窗口" in p for p in p6), sum(slept) < 900)),
          ((1, [], EF_DONE), (1, [], False, EF_DONE), ("", 3, True, True, []), (EF_DONE, []), (EF_DONE, 2, []), ("", 3, True, True)))

    spawns = []; gug.kill, gug._spawn = (lambda *n: True), (lambda exe, cwd=None: spawns.append(exe.name) or True)
    MISS = {"ok": True, "focus_missing": True, "clicked": [], "ocr": [], "log": ["focus: 没有 Games 的窗口", "skip click: focus missing"]}
    def _ocr(*w): return _ok_ocr(*w, log_lines=["focus: Games 「Launcher」"])
    def _clk(w): return _ok_click(w, clicked=[[140, 110]], log_lines=[f"click_text: 点了「{w}」"])
    UPDATE = [_ocr("更新游戏"), _clk("更新游戏")]
    RESTART = UPDATE + [_ocr("开始游戏"), _clk("开始游戏"), _ocr("资源初始化更新完成，请重启游戏", "确认"), _clk("确认")]
    START = [_ocr("开始游戏"), _clk("开始游戏"), _ocr("点击任意位置继续")]
    grab = Grab(); dk.log.addHandler(grab)
    for label, answers, budget, want, n_spawns, n_warns, want_p in [
        ("重启首探缺窗静默拉回", RESTART + [MISS, _clk("开始游戏"), _ocr("点击任意位置继续")], None, EF_DONE, 2, 0, []),
        ("重启二次缺窗1WARN", RESTART + [MISS, MISS, _ocr("点击任意位置继续")], None, EF_DONE, None, 1, None),
        ("下载连2帧缺窗拉回", UPDATE + [MISS, MISS, _ocr("正在下载 50%")] + START, None, EF_DONE, 2, 0, []),
        ("下载1帧缺窗不拉回", UPDATE + [MISS, _ocr("正在下载 80%")] + START, None, EF_DONE, 1, 0, None),
        ("下载持续缺窗达上限", UPDATE + [MISS], 600, "", 1 + gug._EF_RESPAWN_TRIES, 0, "没等到「开始游戏」"),
    ]:
        clock["t"] = 0.0; spawns.clear(); grab.lines.clear(); probs = []
        out = gug.update_endfield(_make_desk(dk, answers), *EF, poll_s=30, problems=probs, sleep=fake_sleep, **({"budget_s": budget} if budget else {}))
        p_ok = True if want_p is None else (any(want_p in p for p in probs) if isinstance(want_p, str) else probs == want_p)
        check(label, (out, len(spawns) if n_spawns is not None else n_spawns, len(grab.lines), p_ok), (want, n_spawns, n_warns, True))


def _part_wait_network_and_relaunch():
    """Cold-boot DNS wait, launch.relaunch, pkg_layout.restart_soon, and rollback stop-failed."""
    sys.path.insert(0, str(RELAY)); sys.path.insert(0, str(ROOT / "packaging"))
    import app_main, launch, pkg_layout

    class NetClock:
        def __init__(self): self.now, self.slept, self.gaps, self._since = 1000.0, [], [], 0.0
        def monotonic(self): return self.now
        def sleep(self, s): self.slept.append(s); self._since += s; self.now += s
        def lookup(self):
            if self._since: self.gaps.append(self._since)
            self._since = 0.0
        def end(self): self.lookup(); return self.gaps

    def run_wait(clk, lookup_fn, timeout, stopping=lambda: False):
        lines = []; lg = types.SimpleNamespace(info=lambda m, *a: lines.append(("info", m % a if a else m)), warning=lambda m, *a: lines.append(("warn", m % a if a else m)))
        sv = (socket.getaddrinfo, app_main.time, sys.modules.get("boot_stages"))
        socket.getaddrinfo, app_main.time = lookup_fn, types.SimpleNamespace(monotonic=clk.monotonic, sleep=clk.sleep)
        sys.modules["boot_stages"] = types.SimpleNamespace(_stop_requested=stopping)
        try: return app_main._wait_for_network(lg, timeout=timeout), lines
        finally:
            socket.getaddrinfo, app_main.time = sv[0], sv[1]
            if sv[2] is None: sys.modules.pop("boot_stages", None)
            else: sys.modules["boot_stages"] = sv[2]

    FAKE_OK, probed, clk = [(2, 1, 6, "", ("119.29.29.29", 443))], [], NetClock()
    ok1, l1 = run_wait(clk, lambda h, p, *a, **k: (probed.append((h, p)), FAKE_OK)[1], 5)
    calls, clk2 = [], NetClock()
    def flaky(h, p, *a, **k):
        clk2.lookup(); calls.append(h)
        if len(calls) < 3: raise OSError(11001, "getaddrinfo failed")
        return FAKE_OK
    ok2, l2 = run_wait(clk2, flaky, 30)
    clk3 = NetClock()
    ok3, l3 = run_wait(clk3, lambda *a, **k: (clk3.lookup(), (_ for _ in ()).throw(OSError(11001, "fail"))), 6)
    w3 = [m for lv, m in l3 if lv == "warn"]
    clk4 = NetClock(); stop_at = clk4.now + 3.0
    ok4, l4 = run_wait(clk4, lambda *a, **k: (clk4.lookup(), (_ for _ in ()).throw(OSError(11001, "fail"))), 90, stopping=lambda: clk4.now >= stop_at)
    check("wait_network四场景",
          ((ok1, clk.slept, l1, bool(probed) and all("github" not in h.lower() for h, _ in probed)),
           (ok2, len(calls), len(set(calls)) >= 2 and all("github" not in h.lower() for h in calls), clk2.end(),
            any("DNS 还没起来" in m for _, m in l2), any("网络已就绪" in m for _, m in l2)),
           (ok3, sum(clk3.slept) <= 6.0, clk3.end(), len(w3), any("跳过取件" in m for m in w3), any("照样试一次取件" in m for m in w3)),
           (ok4, clk4.now - stop_at <= 1.0, [lv for lv, _ in l4 if lv == "warn"])),
          ((True, [], [], True), (True, 3, True, [2.0, 4.0], True, True), (False, True, [2.0, 4.0], 1, False, True), (False, True, [])))

    class Machine:
        def __init__(self, exits_after, ignored_runs=0, alive_now=True, watchdog=None):
            self.t, self.watchdog, self.wd_queries, self.polls = 0.0, list(watchdog or [False]), 0, 0
            self.exits_after, self.ignored, self.alive, self.runs, self.alive_at_run = exits_after, ignored_runs, alive_now, [], []
        def clock(self): return self.t
        def sleep(self, s): self.t += s
        def running(self):
            self.polls += 1
            if self.alive and self.exits_after is not None and self.polls > self.exits_after: self.alive = False
            return self.alive
        def watchdog_stopping(self):
            self.wd_queries += 1; return self.watchdog.pop(0) if len(self.watchdog) > 1 else self.watchdog[0]
        def run_task(self):
            self.runs.append(self.t); self.alive_at_run.append(self.alive)
            if self.alive: return
            if self.ignored: self.ignored -= 1; return
            self.alive, self.exits_after = True, None

    def wd_first(m):
        real_run = m.run_task
        def run(): m.alive, m.exits_after = True, None; real_run()
        m.run_task = run

    for label, kw, code, runs, extra in [
        ("6s后退出跑1次", {"exits_after": 12}, 0, 1, lambda m: (m.alive_at_run == [False], m.runs[0] <= 6.5)),
        ("首次无响应重试", {"exits_after": 4, "ignored_runs": 1}, 0, 2, lambda m: (m.runs[1] - m.runs[0] <= launch.TASK_UP_S + 0.5,)),
        ("已退出立刻跑", {"exits_after": 0}, 0, None, lambda m: (m.runs == [0.0],)), ("永不退出exit1", {"exits_after": None}, 1, 0, lambda m: (launch.EXIT_WAIT_S <= m.t <= launch.EXIT_WAIT_S + 1,)),
        ("都起不来exit2", {"exits_after": 0, "ignored_runs": 99}, 2, launch.TASK_TRIES, lambda m: (m.wd_queries == 1 + launch.TASK_TRIES,)),
        ("watchdog先拉起", {"exits_after": 2, "setup": wd_first}, 0, None, None), ("停止中exit3", {"exits_after": 12, "watchdog": [False, False, False, True]}, 3, 0, None),
        ("退完后停止exit3", {"exits_after": 0, "watchdog": [False, True]}, 3, 0, None), ("首跑失败后停止exit3", {"exits_after": 0, "ignored_runs": 1, "watchdog": [False, False, True]}, 3, 1, None),
        ("启动前已停照常重启", {"exits_after": 4, "watchdog": [True]}, 0, 1, None), ("未装watchdog照常重启", {"exits_after": 4, "watchdog": [None]}, 0, 1, None)]:
        setup = kw.pop("setup", None); m = Machine(**kw)
        if setup: setup(m)
        rc = launch.relaunch(running=m.running, run_task=m.run_task, sleep=m.sleep, clock=m.clock, watchdog_stopping=m.watchdog_stopping)
        check(f"relaunch:{label}", (rc, len(m.runs) if runs is not None else runs, True if not extra else all(extra(m))), (code, runs, True))

    wd_src = (ROOT / "packaging" / "watchdog" / "ark_watchdog.py").read_text(encoding="utf-8")
    app, pcalls = Path("C:/Program Files/ArkRelay"), []
    pkg_layout.restart_soon(app, popen=lambda cmd, creationflags=0: pcalls.append((cmd, creationflags)))
    cmd, flags = pcalls[0]; pcalls2 = []
    def popen_no_bk(cmd, creationflags=0):
        pcalls2.append(creationflags)
        if len(pcalls2) == 1 and sys.platform == "win32": raise PermissionError(5, "denied")
    pkg_layout.restart_soon(app, popen=popen_no_bk)
    check("常量+restart_soon+breakaway",
          ((launch.WATCHDOG, launch.MUTEX, launch.MAIN_TASK), len(pcalls), cmd,
           any("timeout" in c or c.lower().startswith("cmd") for c in cmd),
           (bool(flags & subprocess.DETACHED_PROCESS), bool(flags & subprocess.CREATE_NEW_PROCESS_GROUP), len(pcalls2),
            bool(pcalls2[1] & subprocess.CREATE_BREAKAWAY_FROM_JOB)) if sys.platform == "win32" else len(pcalls2)),
          ((re.search(r'^NAME = "(.+)"$', wd_src, re.M).group(1), app_main.MUTEX, pkg_layout.MAIN_TASK), 1,
           [str(app / "runtime" / "python" / "pythonw.exe"), str(app / "launch.py"), "relaunch"], False,
           (True, True, 2, False) if sys.platform == "win32" else 1))

    for stop_rc, want_rc, has_sw, has_fail, n_rst in ((0, 0, True, False, 1), (1, 1, False, True, 0)):
        restarts = []
        pkg_layout.app_root, pkg_layout.rollback = (lambda _: Path("/app")), (lambda _: "100")
        pkg_layout.restart_soon, app_main.stop = restarts.append, (lambda rc=stop_rc: rc)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf): rc = app_main.rollback()
        txt = buf.getvalue()
        check(f"rollback({stop_rc})", (rc, "current -> 100" in txt, "did not stop" in txt, True if not has_fail else "next restart" in txt, len(restarts)),
              (want_rc, has_sw, has_fail, True, n_rst))


def _part_procwatch_and_procs():  # noqa: C901
    """python_processes retries + _ProcessWatch cancel/drop/shutdown-XML + real errwatch integration."""
    w32event, set_events = _Stub("win32event"), []
    w32event.SetEvent = set_events.append
    _, procwatch, errwatch, set_time = _procwatch_rig(win32event=w32event)
    from ark_relay.core import desktop as procs, texts, winproc
    from ark_relay.core.config import SERVER_TZ

    # 1. procs.python_processes (zero WMI/COM)
    plan, slept, p_logs = [], [], _Records()
    def fake_find(hosts, *, cmdline_sub=None, exe_under=None):
        step = plan.pop(0) if plan else "ok"
        if step == "unknown": return winproc.ProcState.UNKNOWN, []
        if step == "exc": raise OSError("enum failed")
        return winproc.ProcState.ALIVE, [
            winproc.ProcInfo(5088, "python.exe", r"D:\ark\automas\runtime\environment\venv\Scripts\python.exe",
                             (r"D:\ark\automas\runtime\environment\venv\Scripts\python.exe", "main.py"), 1.0),
            winproc.ProcInfo(2076, "python.exe", r"C:\Program Files\Python314\python.exe",
                             (r"C:\Program Files\Python314\python.exe", "x.py"), 1.0)]
    orig_find, orig_sleep = winproc.find_by_name, procs._sleep
    procs._log_procs.addHandler(p_logs); procs._log_procs.setLevel(logging.DEBUG)
    procs._sleep, winproc.find_by_name = slept.append, fake_find; procs._state.update(warned=False, why="")
    try:
        r_ok, l_ok = procs.python_processes(), p_logs.loud()
        plan[:] = ["unknown", "ok"]; p_logs.records.clear(); slept.clear()
        r_tr = (len(procs.python_processes() or []), list(slept), p_logs.loud(), any("UNKNOWN" in m for m in p_logs.msgs(logging.INFO)))
        plan[:] = ["unknown"] * 6; p_logs.records.clear(); slept.clear()
        r_f1, s_f1, w_f1, why_f1 = procs.python_processes(), list(slept), len(p_logs.loud()), "UNKNOWN" in procs.last_failure()
        r_f2, w_f2 = procs.python_processes(), len(p_logs.loud())
        procs._state["warned"] = False; plan[:] = ["exc"] * 6; p_logs.records.clear()
        r_q = (procs.python_processes(warn=False), p_logs.loud(), procs.python_processes(), p_logs.loud())
        check("python_processes正常/瞬态/持续/静默",
              ((r_ok, l_ok), r_tr, (r_f1, s_f1, w_f1, why_f1, r_f2, w_f2), r_q),
              (([(5088, r"D:\ark\automas\runtime\environment\venv\Scripts\python.exe main.py"),
                 (2076, r"C:\Program Files\Python314\python.exe x.py")], []),
               (2, [procs.PAUSE_SECONDS], [], True), (None, [procs.PAUSE_SECONDS] * 2, 1, True, None, 1), (None, [], None, [])))
    finally:
        winproc.find_by_name, procs._sleep = orig_find, orig_sleep; procs._log_procs.removeHandler(p_logs)

    # 2. _ProcessWatch cancel / reconnect / backoff / hang
    orig_time, orig_cancel_s = procwatch.time, procwatch.CANCEL_WAIT_SECONDS
    procwatch._uptime, errwatch.system_shutting_down, procwatch.win32event = (lambda: "1:00:00"), (lambda: False), w32event
    class FastTime:
        def __init__(self): self.skipped, self.slept, self.gate = 0.0, [], None
        def monotonic(self): return time.monotonic() + self.skipped
        def time(self): return time.time() + self.skipped
        def sleep(self, s):
            self.slept.append(s)
            if self.gate is not None: self.gate.wait(5)
            self.skipped += max(0.0, s)
    def thread_alive(): return any(t.name == "proc-watch" and t.is_alive() for t in threading.enumerate())
    def wait_for(pred, secs=3.0):
        end = time.time() + secs
        while time.time() < end and not pred(): time.sleep(0.01)
        return pred()
    def make_log(name): rec = _Records(); return _test_logger(f"ark.test.pw.{name}", rec), rec

    EXPLORER = winproc.ProcInfo(100, "explorer.exe", "", (), 1.0); set_time(FastTime()); snap_lock, snap_rows = threading.Lock(), [EXPLORER]
    def snap_fn():
        with snap_lock: return winproc.ProcState.ALIVE, list(snap_rows)
    lg, rec = make_log("stop"); alive, evt = {"ok": True}, object()
    ok_st = procwatch._start_process_watch(evt, alive, lg, snapshot_fn=snap_fn, interval=0.02); up_ok = wait_for(lambda: alive["watch"].sub is not None); wakes = []
    for n, (pid, exe, sc, t) in enumerate(((5088, "python.exe", "main.py", 10.0), (5099, "pythonw.exe", "ok.py", 20.0)), 1):
        with snap_lock: snap_rows.append(winproc.ProcInfo(pid, exe, "", (exe, sc), t))
        wakes.append(wait_for(lambda n=n: set_events.count(evt) >= n))
    ev_cnt = wait_for(lambda: alive["watch"].sub["events"] >= 2); alive["watch"].stopping(); alive["watch"].stopping()
    init_u = procwatch._start_process_watch(object(), {"ok": True}, make_log("init_u")[0], snapshot_fn=lambda: (winproc.ProcState.UNKNOWN, []))
    phase = {"c": 0}
    lg_f, rec_f = make_log("drop"); alive_f = {"ok": True}
    procwatch._start_process_watch(object(), alive_f, lg_f, snapshot_fn=lambda: (phase.__setitem__("c", phase["c"] + 1), (winproc.ProcState.UNKNOWN, []) if phase["c"] == 3 else (winproc.ProcState.ALIVE, [EXPLORER]))[1], interval=0.02)
    got_w = wait_for(lambda: len(rec_f.at(logging.WARNING)) == 1); wm = rec_f.msgs(logging.WARNING)[0]; alive_f["watch"].stopping(); fl_alive = thread_alive()
    clock = FastTime(); clock.gate = threading.Event(); set_time(clock); sub_n = {"n": 0}
    class _FailOnce:
        def __init__(self): sub_n["n"] += 1
        def wait(self): return "done", ("读取系统程序列表失败", "winproc.snapshot returned ProcState.UNKNOWN")
        def cancel(self): pass
    w_b = procwatch._ProcessWatch(object(), {"ok": True}, make_log("backoff")[0], _FailOnce)
    threading.Thread(target=lambda: (w_b.run(), w_b.ended.set()), name="proc-watch", daemon=True).start()
    wait_for(lambda: len(clock.slept) >= 1); t0 = time.time(); w_b.stopping(); dt_b = time.time() - t0; clock.gate.set(); b_done = wait_for(lambda: not thread_alive())
    procwatch.CANCEL_WAIT_SECONDS = 0.2; cancel_gate, wake_gate = threading.Event(), threading.Event()
    class _HangCancel:
        def wait(self): wake_gate.wait(5); return "stop"
        def cancel(self): cancel_gate.wait(5)
    lg_h, rec_h = make_log("hang"); w_h = procwatch._ProcessWatch(object(), {"ok": True}, lg_h, _HangCancel, wake=wake_gate.set)
    threading.Thread(target=lambda: (w_h.run(), w_h.ended.set()), name="proc-watch", daemon=True).start()
    wait_for(lambda: w_h.sub is not None); t0 = time.time(); w_h.stopping(); dt_h = time.time() - t0
    wh = rec_h.msgs(logging.WARNING); cancel_gate.set(); wait_for(lambda: not thread_alive()); procwatch.CANCEL_WAIT_SECONDS = orig_cancel_s
    check("cancel/UNKNOWN/backoff/hang",
          ((ok_st, up_ok, wakes, ev_cnt, any("已取消" in m for m in rec.msgs(logging.INFO)), rec.loud(), init_u),
           (got_w, texts.plain(wm.splitlines()[0]), "backend: winproc-snapshot" in wm, alive_f["ok"], fl_alive),
           (dt_b < 1.0, b_done, sub_n["n"]), (dt_h < 1.5, len(wh), rec_h.msgs(logging.ERROR), bool(wh) and texts.plain(wh[0].splitlines()[0]) == [])),
          ((True, True, [True, True], True, True, [], False), (True, [], True, True, False), (True, True, 1), (True, 1, [], True)))

    # 3. _ProcessWatch fault vs shutdown classification
    class _Stop(BaseException): pass
    SNAP_FAIL = ("读取系统程序列表失败", "winproc.snapshot returned ProcState.UNKNOWN")
    class Source:
        made: list = []
        def __init__(self, events, then, on_raise=None):
            self.left, self.then, self.on_raise = events, then, on_raise; Source.made.append(weakref.ref(self))
        def wait(self):
            if self.left: self.left -= 1; return "event"
            if self.on_raise: self.on_raise()
            if isinstance(self.then, tuple): return "done", self.then
            raise self.then()
        def cancel(self): pass

    sc_seq = [0]
    def scenario(script, before=None):
        sc_seq[0] += 1; rec_s, seen, queue = _Records(), [], list(script); Source.made.clear()
        lg_s = _test_logger(f"ark.test.pw.sc.{sc_seq[0]}", rec_s)
        def subscribe():
            gc.collect(); seen.append(sum(1 for r in Source.made if r() is not None)); step = queue.pop(0)
            if isinstance(step, type) and issubclass(step, BaseException): raise step()
            if isinstance(step, BaseException): raise step
            return step()
        vt = _VClock(); scenario.vt = vt; set_time(vt)
        if before: before(vt)
        al = {"ok": True}; w = procwatch._ProcessWatch(object(), al, lg_s, subscribe); al["watch"] = w
        try: w.run()
        except _Stop: pass
        finally: w.ended.set(); set_time(orig_time); errwatch._stopping.clear(); errwatch._relay_poweroff[0] = lambda: False
        return rec_s, al, seen

    def stop_on_clock(al):
        set_time(scenario.vt)
        try: al["watch"].stopping()
        finally: set_time(orig_time)
    def relay_poweroff(): errwatch._relay_poweroff[0] = lambda: True
    def first(r): return r.getMessage().splitlines()[0]
    def drop_then(fn): return [lambda: Source(2, SNAP_FAIL, on_raise=lambda: procwatch.time.at(0.3, fn)), _Stop]
    def down_for(n, then=_Stop): return [lambda: Source(0, SNAP_FAIL)] + [OSError("snap")] * n + [then]
    def cancel_after(s): return lambda vt: (relay_poweroff(), vt.at(s, lambda: errwatch._relay_poweroff.__setitem__(0, lambda: False)))

    r_po, _, _ = scenario(drop_then(relay_poweroff))
    r_ms, al_ms, _ = scenario(drop_then(errwatch.mark_stopping)); al_ms["watch"].stopping()
    REAL_0427 = (fx_dir(Path(__file__), "fixtures") / "system-1010-0427-manual-shutdown.xml").read_text(encoding="utf-8").splitlines()
    orig_xml = procwatch._shutdown_event_xml
    def shutdown_with(xml):
        procwatch._shutdown_event_xml = lambda *a: xml
        r, al2, _ = scenario(drop_then(lambda: (errwatch.mark_os_shutdown(), errwatch.mark_stopping())))
        errwatch.mark_os_shutdown(); stop_on_clock(al2); return r
    try:
        r_x1 = shutdown_with(REAL_0427)
        later = (datetime.now(tz=timezone.utc) + timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%S.0000000Z")
        r_x2 = shutdown_with([REAL_0427[0].replace("2026-10-09T20:27:24.6019833Z", later)])
        r_x3 = shutdown_with(None)
    finally:
        procwatch._shutdown_event_xml = orig_xml; errwatch._os_shutdown.clear()
    check("关机/手动停/XML甄别",
          ((r_po.loud(), any("不算故障" in m and "中继自己发出了关机命令" in m for m in r_po.msgs(logging.INFO))),
           ([("到中继停下时还没重新订上" in first(r)) for r in r_ms.at(logging.ERROR)], any("不算故障" in r.getMessage() for r in r_ms.records)),
           (r_x1.at(logging.ERROR), any("不算故障" in m and "04:27:24" in m and "INS\\Administrator" in m for m in r_x1.msgs(logging.INFO))),
           [("到中继停下时还没重新订上" in first(x)) for x in r_x2.at(logging.ERROR)], len(r_x3.at(logging.ERROR))),
          (([], True), ([True], False), ([], True), [True], 1))

    r_cs, al_cs, _ = scenario(down_for(2), before=lambda vt: relay_poweroff()); stop_on_clock(al_cs)
    r_nc, al_nc, _ = scenario(down_for(2), before=lambda vt: relay_poweroff()); relay_poweroff()
    try: stop_on_clock(al_nc)
    finally: errwatch._relay_poweroff[0] = lambda: False
    check("关机取消四场景",
          (scenario(down_for(15), before=lambda vt: relay_poweroff())[0].loud(),
           len(scenario(down_for(20), before=cancel_after(30))[0].at(logging.ERROR)),
           len(r_cs.loud()), r_nc.loud(),
           len(scenario([lambda: Source(0, SNAP_FAIL), lambda: Source(0, _Stop)], before=cancel_after(3))[0].loud())),
          ([], 1, 1, [], 1))

    rec, al, seen = scenario([lambda: Source(2, SNAP_FAIL), OSError("snap"), OSError("snap"), lambda: Source(0, _Stop)])
    errs = rec.loud(); msg = errs[0].getMessage() if errs else ""
    r_lg, _, _ = scenario(down_for(15, lambda: Source(0, _Stop)))
    r_py, _, _ = scenario([RuntimeError("snap"), lambda: Source(0, lambda: AttributeError("bad")), lambda: Source(0, _Stop)])
    e_py = r_py.loud()
    check("瞬断/长断/Python异常",
          ((len(errs), "120 秒" in first(errs[0]) and "AUTO-MAS" in first(errs[0]), texts.plain(first(errs[0])),
            all(w in msg for w in ("subscription up", "2 events", "relay up", "machine up", "backend: winproc-snapshot")),
            bool(errs[0].exc_info and errs[0].exc_info[0]), sum("还没重新订上" in m for m in rec.msgs(logging.INFO)),
            any("已经自己重新订上" in m and "断过" in m for m in rec.msgs(logging.INFO)), seen[1:], al["ok"]),
           (len(r_lg.at(logging.ERROR)), any("分钟没重新订上" in first(r) for r in r_lg.at(logging.ERROR)),
            [texts.plain(first(r)) for r in r_lg.at(logging.ERROR)],
            any("期间报过群" in first(r) for r in r_lg.at(logging.INFO)), len(r_lg.at(logging.WARNING))),
           (len(e_py), "订不上" in first(e_py[0]), "AttributeError" in e_py[1].getMessage())),
          ((1, True, [], True, False, 2, True, [0, 0, 0], True), (1, True, [[]], True, 1), (2, True, True)))

    # 4. Real errwatch integration
    vt = _VClock(9000.0); set_time(vt)
    def setup_ew(name, age=60):
        sd = tmpdir("pw-ew-"); rec_e, pushes = _Records(), Pushes()
        h = errwatch.ErrorKindAlert(pushes, state_dir=sd, known={}, pace=0, retry=(0.05,))
        w = procwatch._ProcessWatch(object(), {"ok": True}, _test_logger(f"ark.test.ew.{name}", rec_e, h), subscribe=lambda: None)
        if age is not None: w.sub = {"at": vt.now - age, "events": 3, "last": None}
        return w, rec_e, pushes, h, sd
    def settle(h, pushes, want):
        end = time.time() + 3.0
        while time.time() < end and (h.pending() or len(pushes.sent) < want): time.sleep(0.02)
        time.sleep(0.1)
    def daily(sd): return errwatch.daily_section(sd, datetime.now(tz=SERVER_TZ).strftime("%Y-%m-%d"))

    w, rec, pushes, h, sd = setup_ew("rec", age=120); w._failed(SNAP_FAIL); vt.sleep(25); w._subscribed(); settle(h, pushes, 1); sec = daily(sd); warns = rec.msgs(logging.WARNING); h.close()
    wl, recl, pushl, hl, _ = setup_ew("long"); wl._failed(SNAP_FAIL); vt.sleep(procwatch.OUTAGE_ALARM_SECONDS + 1); wl._failed(SNAP_FAIL); settle(hl, pushl, 2)
    vt.sleep(100); wl._failed(SNAP_FAIL); wl._subscribed(); settle(hl, pushl, 2); hl.close()
    ws, recs, pushs, hs, _ = setup_ew("stopped"); ws._failed(SNAP_FAIL); vt.sleep(30); ws.stopping(); settle(hs, pushs, 2); ws.stopping(); hs.close()
    w2, rec2, _, h2, _ = setup_ew("stop-wait"); vt.at(2.0, w2.stopping); w2._failed(SNAP_FAIL); h2.close()
    w3, rec3, _, h3, _ = setup_ew("never", age=None); w3._failed(SNAP_FAIL); lv_never = [r.levelno for r in rec3.records if "订不上" in r.getMessage()]; w3._subscribed(); h3.close()
    errwatch._relay_poweroff[0] = lambda: True; w4, rec4, p4, h4, sd4 = setup_ew("po")
    w4._failed(SNAP_FAIL); w4.stopping(); errwatch._relay_poweroff[0] = lambda: False; settle(h4, p4, 0); h4.close()
    threads, real_th = [], procwatch.threading.Thread; procwatch.threading.Thread = lambda target, name, daemon: types.SimpleNamespace(start=lambda: threads.append(name)); al = {"ok": True}
    try: ok_sw = procwatch._start_process_watch(object(), al, logging.getLogger("ark.test_host").getChild("start"), snapshot_fn=lambda: (winproc.ProcState.ALIVE, [EXPLORER]))
    finally: procwatch.threading.Thread = real_th
    check("errwatch联调全场景",
          ((len(warns), "\ndiag: winproc.snapshot" in warns[0] and "backend: winproc-snapshot" in warns[0], any("断过" in m and "秒" in m for m in rec.msgs(logging.INFO)),
            [("系统的程序启动通知断了" in b) for _, b in pushes.sent], "系统的程序启动通知断了" in sec and "自己好了，只进日报" not in sec, (w.down_since, w.fault, w.alive["ok"])),
           (len(recl.at(logging.ERROR)), any("分钟没重新订上" in m for m in recl.msgs(logging.ERROR)), len(pushl.sent), len(recl.at(logging.WARNING)), any("期间报过群" in m for m in recl.msgs(logging.INFO))),
           (len(recs.at(logging.ERROR)), any("到中继停下时还没重新订上" in m and "\ndiag: winproc.snapshot" in m for m in recs.msgs(logging.ERROR)), len(pushs.sent)),
           [("到中继停下时" in m, "\ndiag: " in m) for m in rec2.msgs(logging.ERROR)],
           (lv_never, len(rec3.at(logging.WARNING))), (rec4.loud(), any("不算故障" in m for m in rec4.msgs(logging.INFO)), p4.sent, daily(sd4)),
           (ok_sw, threads, isinstance(al.get("watch"), procwatch._ProcessWatch))),
          ((1, True, True, [True], True, (None, None, True)), (1, True, 2, 1, True), (1, True, 2), [(True, True)], ([logging.WARNING], 1), ([], True, [], ""), (True, ["proc-watch"], True)))


def _part_watchdog_core():  # noqa: C901
    """Watchdog plain-Chinese copy gate, crash-loop alarms, push delivery backoff, and GH watchdog."""
    sys.path.insert(0, str(RELAY)); sys.path.insert(0, str(ROOT / "packaging"))
    from ark_relay.core.texts import plain
    import app_main as G

    src = (ROOT / "packaging" / "watchdog" / "ark_watchdog.py").read_text(encoding="utf-8")
    wd_texts = {t.id: ast.literal_eval(n.value) for n in ast.parse(src).body
                if isinstance(n, ast.Assign) for t in n.targets if isinstance(t, ast.Name) and t.id.startswith(("ALERT_", "REASON_HEAD", "REASON_NONE"))}
    doc = (ROOT / "docs" / "NOTIFICATIONS.md").read_text(encoding="utf-8")
    g_alerts = {k: v for k, v in vars(G).items() if k.startswith("ALERT_")}
    g_zh = [c.value for c in ast.walk(ast.parse("#" + (RELAY / "app_main.py").read_text(encoding="utf-8").split("# --- 看门服务双向守护", 1)[1]))
            if isinstance(c, ast.Constant) and isinstance(c.value, str) and "\n" not in c.value and any("一" <= ch <= "鿿" for ch in c.value)]
    check("文案白话与NOTIFICATIONS登记",
          (sorted(wd_texts), all(plain(t.format(n=3, s=30, m=30)) == [] for t in wd_texts.values()),
           all(f"| {t.format(n=3, s=30, m=30).split(chr(10), 1)[0]} | group |" in doc for k, t in wd_texts.items() if not k.startswith("REASON_")),
           sorted(g_alerts), [plain(t % (3, "开到一半自己停了")) for t in g_alerts.values()],
           bool(g_zh) and all(plain(t.replace("%d", "3").replace("%s", "原因").replace("{START_WAIT_S}", "45")) == [] for t in g_zh)),
          (["ALERT_BROKEN", "ALERT_CRASHLOOP", "ALERT_DOWN", "ALERT_NOBODY", "REASON_HEAD", "REASON_NONE"],
           True, True, ["ALERT_CANNOT_LOOK", "ALERT_GAVE_UP"], [[], []], True))

    DATA = tmpdir(); os.environ["ARK_HOME"] = str(DATA)
    (DATA / ".env").write_text("WECOM_BOT_URL=https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=test\n", encoding="utf-8")
    SHUTTING = {"on": 0}; _watchdog_win32(metrics=lambda i: SHUTTING["on"])
    import ark_watchdog as W, launch

    code = tmpdir() / "versions" / "20261011120000"; code.mkdir(parents=True)
    real_folder, real_argv = launch._code_folder, sys.argv; launch._code_folder = lambda: code
    def run_launch(body, *cmd, expect):
        (code / "app_main.py").write_text(body, encoding="utf-8"); sys.argv = ["launch.py", *cmd]
        try: launch.main()
        except expect as exc: return exc
        finally: sys.argv = real_argv
        return None
    raised = run_launch("import ark_relay_module_that_is_not_there\n", expect=ModuleNotFoundError)
    rec = (DATA / launch.START_ERROR).read_text(encoding="utf-8"); (DATA / launch.START_ERROR).unlink()
    run_launch("raise SystemExit(1)\n", "stop", expect=SystemExit); sys_ex = (DATA / launch.START_ERROR).exists()
    cmd_rec = []
    for cmd in (["stop"], ["stop-push"], ["rollback"], [], ["run"]):
        run_launch("raise RuntimeError('boom')\n", *cmd, expect=RuntimeError)
        there = (DATA / launch.START_ERROR).exists(); cmd_rec.append(there)
        if there: (DATA / launch.START_ERROR).unlink()
    launch._code_folder = real_folder
    for i in range(400):
        launch.record_start_error(["run"], code, f"Traceback (most recent call last):\nboom number {i}\n" + "x" * 200)
    rec400 = (DATA / launch.START_ERROR).read_text(encoding="utf-8")
    check("launch.py错误记录与封顶",
          ((W.START_ERROR.name, W.DATA, launch.DATA), type(raised).__name__,
           "No module named 'ark_relay_module_that_is_not_there'" in rec and str(code) in rec and "launch.py run" in rec and "Traceback" in rec,
           sys_ex, cmd_rec, len(rec400) <= launch.START_ERROR_MAX and rec400.rstrip().endswith("x" * 200) and "boom number 399" in rec400),
          ((launch.START_ERROR, DATA, DATA), "ModuleNotFoundError", True, False, [False, False, False, True, True], True))

    real_push, pushed, started, running = W.push, [], [], {"on": False}
    W.main_running, W.someone_logged_on, W.start_main = (lambda: running["on"]), (lambda: True), (lambda: started.append(1) or True)
    W.push, W._log, NOW = (lambda text: pushed.append(text) or True), (lambda line: None), time.time()
    def tick(w, m, up=False): running["on"] = up; w.tick(m * 60.0, wall=NOW + m * 60.0)
    def never_up():
        pushed.clear(); w = W.Watch()
        for m in (0, 0.5, 1): tick(w, m)
        return w
    def crashes(w, ks, every=5):
        for k in ks: tick(w, every * k, up=True); tick(w, every * k + 0.5)

    (DATA / launch.START_ERROR).unlink()
    launch.record_start_error(["run"], code, 'Traceback (most recent call last):\n  File "app_main.py", line 1\nModuleNotFoundError: No module named \'win32event\'')
    os.utime(DATA / launch.START_ERROR, (NOW + 30, NOW + 30)); w = never_up()
    for m in (1.5, 2, 2.5, 3): tick(w, m)
    p_down = list(pushed)
    os.utime(DATA / launch.START_ERROR, (NOW - 3600, NOW - 3600)); never_up(); p_old = list(pushed)
    pushed.clear(); w = W.Watch(); crashes(w, range(4)); c4 = len(pushed); crashes(w, [4]); p_c5 = list(pushed)
    crashes(w, range(5, 16)); c15 = len(pushed); crashes(w, [16]); c16 = len(pushed)
    pushed.clear(); crashes(W.Watch(), range(6), every=10); c_sp = len(pushed)
    pushed.clear(); started.clear(); w = W.Watch(); SHUTTING["on"] = 1
    for k in range(6): tick(w, k)
    SHUTTING["on"] = 0; sh_cnt = (len(started), len(pushed))
    W.SESSION_ENDING.write_text("x", encoding="utf-8")
    for k in range(6): tick(w, k)
    W.SESSION_ENDING.unlink(); se_cnt = (len(started), len(pushed), len(w.starts))
    launch.record_start_error(["run"], code, "Traceback (most recent call last):\n" + "\n".join("RuntimeError: " + "读不了配置文件" * 30 for _ in range(8)))
    os.utime(DATA / launch.START_ERROR, (NOW + 30, NOW + 30)); never_up(); zh_ok = len(pushed[0].encode("utf-8")) < 2048
    pushed.clear(); w = W.Watch(); os.utime(DATA / launch.START_ERROR, (NOW + 600, NOW + 600)); crashes(w, range(5))
    check("Watch停机/crashloop/静默/字节截断",
          ((len(p_down), p_down[0].startswith("🔌 中继停了"), W.REASON_HEAD in p_down[0], p_down[0].rstrip().endswith("No module named 'win32event'"), len(p_down[0].encode("utf-8")) < 2048),
           (W.REASON_HEAD in p_old[0], W.REASON_NONE in p_old[0]),
           (c4, len(p_c5), p_c5[0].startswith("🔌 中继反复崩溃重开"), "30 分钟内重开了 5 次" in p_c5[0], W.REASON_NONE in p_c5[0], c15, c16, c_sp),
           sh_cnt, se_cnt, zh_ok, (len(pushed), W.REASON_HEAD in pushed[-1])),
          ((1, True, True, True, True), (False, True), (0, 1, True, True, True, 1, 2, 0), (0, 0), (0, 0, 0), True, (1, True)))

    # Push delivery + exponential backoff
    W.push, W.START_ERROR = real_push, DATA / "no-start-error.txt"
    answers, posts, logged, logon = [], [], [], {"on": True}
    W._log, W.someone_logged_on = logged.append, (lambda: logon["on"])
    class _R:
        def __init__(self, status, obj): self.status, self._raw = status, io.BytesIO(json.dumps(obj).encode("utf-8"))
        def read(self): return self._raw.read()
        def __enter__(self): return self
        def __exit__(self, *a): return False
    def fake_urlopen(req, timeout=None):
        posts.append(json.loads(req.data.decode("utf-8"))["text"]["content"])
        a = answers.pop(0) if answers else _R(200, {"errcode": 0, "errmsg": "ok"})
        if isinstance(a, BaseException): raise a
        return a
    W.urllib.request.urlopen = fake_urlopen
    def refused(): return _R(200, {"errcode": 45009, "errmsg": "api freq out of limit"})
    def dropped(): return http.client.BadStatusLine("")
    p_res = []
    for ans in (_R(200, {"errcode": 0, "errmsg": "ok"}), refused(), dropped(), OSError(10051, "unreachable"), _R(200, "not a dict")):
        answers[:] = [ans]; p_res.append(W.push("x"))
    log_45 = any(x.startswith("进群失败") for x in logged)
    CAP = W.PUSH_TRIES
    posts.clear(); w = W.Watch(); answers[:] = [refused()]
    for t in (0, 30, 60): w.tick(t, wall=1_000_000.0 + t)
    s_ref = (len(posts), w.alerted); w.tick(90, wall=1_000_090.0); w.tick(120, wall=1_000_120.0); s_ok = (len(posts), w.alerted)
    posts.clear(); logged.clear(); w = W.Watch(); answers[:] = [refused()] * 10
    for k in range(10): w.tick(30 * k, wall=1_000_000.0 + 30 * k)
    s_bo = (len(posts), w.alerted, any("后再试" in x for x in logged))
    answers[:] = [_R(200, {"errcode": 0, "errmsg": "ok"})]; w.tick(300, wall=1_000_300.0); s_rec = (len(posts), w.alerted)
    running["on"] = True; w.tick(2900, wall=1_002_900.0); running["on"] = False; answers[:] = [refused()]
    for k in range(100, 103): w.tick(30 * k, wall=1_000_000.0 + 30 * k)
    s_new = len(posts)
    posts.clear(); w = W.Watch(); answers[:] = [dropped()] * 20
    for k in range(20): w.tick(30 * k, wall=1_000_000.0 + 30 * k)
    s_drop = len(posts)
    posts.clear(); logon["on"] = False; w = W.Watch(); answers[:] = [dropped(), refused()]
    for t in range(0, W.NOBODY_LIMIT_S + 150, 30): w.tick(float(t), wall=1_000_000.0 + t)
    s_nob = (len(posts), w.nobody_alerted); logon["on"] = True
    posts.clear(); w = W.Watch(); answers[:] = [refused()]
    for k in range(6):
        running["on"] = True; w.tick(300.0 * k, wall=1_000_000.0 + 300 * k)
        running["on"] = False; w.tick(300.0 * k + 30, wall=1_000_030.0 + 300 * k)
    check("push投递/指数退避/HTTPException/无人登录/crashloop重试",
          (p_res, log_45, s_ref, s_ok, s_bo, s_rec, s_new, s_drop, s_nob, (len(posts), w.loop_alerted_at)),
          ([True, False, False, False, False], True, (1, False), (2, True), (CAP + 1, False, True),
           (CAP + 2, True), CAP + 3, 6, (3, True), (2, 1530.0)))

    # GH Actions boot watchdog
    spec = importlib.util.spec_from_file_location("gh_watchdog", ROOT / "scripts" / "watchdog.py")
    wd = importlib.util.module_from_spec(spec); spec.loader.exec_module(wd)
    def srv(d, hh, mm): return datetime(2026, 11, d, hh, mm, tzinfo=wd.SERVER_TZ)
    t_got = [wd.today_at(a, n) for a, n in (("23:10", srv(9, 0, 30)), ("23:10", srv(8, 10, 0)), ("08:40", srv(8, 10, 0)),
                                             ("23:10", datetime(2026, 11, 8, 2, 0, tzinfo=wd.timezone.utc)))]
    rc_day = wd.run_check("shutdown", {"label": "晚上收工", "boot_since": "21:15", "min_off": "21:50", "off_by": "22:35"},
                          srv(8, 9, 50), srv(8, 10, 0).astimezone(wd.timezone.utc))
    cfg = tmpdir() / "watchdog.json"
    cfg.write_text(json.dumps({"enabled": True, "pause_until": "2000-01-01", "device": "ins",
                               "checks": {"20 1 * * *": {"kind": "boot", "label": "早上开机", "since": "08:40"}}}), encoding="utf-8")
    sent = []; wd.CONFIG, wd.alert = cfg, (lambda t, b: sent.append((t, b)) or True)
    wd.tailscale_last_seen = lambda dev: (_ for _ in ()).throw(RuntimeError("缺 TS_OAUTH_CLIENT_ID / TS_OAUTH_SECRET secrets"))
    wd.os.environ["CHECK_CRON"] = "20 1 * * *"
    r_cron = (wd.main(), [t for t, _ in sent], "TS_OAUTH" in sent[0][1]); sent.clear(); wd.os.environ.pop("CHECK_CRON")
    check("GH watchdog", (t_got, rc_day, r_cron, (wd.main(), sent)),
          ([srv(8, 23, 10), srv(8, 23, 10), srv(8, 8, 40), srv(8, 23, 10)], None, (1, ["🔌 开机监督自身异常"], True), (1, [])))


def _part_watchdog_guard():
    """watchdog_guard.py state machine, real _start verification, marker wiring, and missing alerts."""
    sys.path.insert(0, str(RELAY)); sys.path.insert(0, str(ROOT / "packaging"))
    import app_main as G

    class Logs:
        levels = ("info", "error")
        def __enter__(self):
            self.lines, self.real = [], {lv: getattr(G._wg_log, lv) for lv in self.levels}
            for lv in self.levels: setattr(G._wg_log, lv, lambda msg, *a, _lv=lv.upper(), **k: self.lines.append((_lv, msg % a)))
            return self
        def __exit__(self, *exc):
            for lv, fn in self.real.items(): setattr(G._wg_log, lv, fn)
    class WarnLogs(Logs): levels = ("info", "warning", "error")

    def guard(states, res=(), marker=False):
        st, rs, started = list(states), list(res), []
        def start(): started.append(1); return rs.pop(0) if rs else ""
        return G.Guard(lambda: st.pop(0) if len(st) > 1 else st[0], start, lambda: marker), started

    tick_res = []
    for state, marker, want in ((("RUNNING", "AUTO"), False, "running"), (("PENDING", "AUTO"), False, "pending"), (("MISSING", "OTHER"), False, "missing"),
                                (("STOPPED", "DISABLED"), False, "disabled"), (("STOPPED", "OTHER"), False, "disabled"),
                                (("STOPPED", "AUTO"), True, "stopped on purpose"), (("STOPPED", "AUTO"), False, "started")):
        g, started = guard([state], marker=marker)
        with Logs(): tick_res.append((g.tick(), len(started)) == (want, 1 if want == "started" else 0))
    check("7态tick", all(tick_res), True)

    g, _ = guard([("STOPPED", "AUTO")] * 6 + [("RUNNING", "AUTO")] + [("STOPPED", "AUTO")] * 3, ["1053 timeout"] * 9)
    with Logs() as logs:
        for _ in range(10): g.tick()
    errs = [m for lv, m in logs.lines if lv == "ERROR"]; g2 = G.Guard(lambda: ("STOPPED", "AUTO"), lambda: "", lambda: False)
    with Logs() as l2:
        for _ in range(3): g2.failed("OSError()", looked=False)
    w_cases = []
    for states, res, n_t, w_t, w_l, word in (
        ([("STOPPED", "AUTO"), ("RUNNING", "AUTO")], (), 2, ["started", "running"], ["WARNING"], "重新打开"),
        ([("STOPPED", "AUTO")] * 2 + [("RUNNING", "AUTO")], ["1053 timeout", ""], 3, ["start failed", "started", "running"], ["WARNING"], "1053 timeout"),
        ([("STOPPED", "AUTO")] * 3, ["1053 timeout"] * 3, 3, None, ["WARNING", "WARNING", "ERROR"], None)):
        g, _ = guard(states, res)
        with WarnLogs() as lw: got = [g.tick() for _ in range(n_t)]
        loud = [(lv, m) for lv, m in lw.lines if lv != "INFO"]
        w_cases.append((got if w_t else None, [lv for lv, _ in loud], True if not word else word in loud[0][1]) == (w_t, w_l, True))
    lf_cases = []
    for n_f, w_l in ((1, ["WARNING"]), (3, ["WARNING", "WARNING", "ERROR"])):
        g, _ = guard([("RUNNING", "AUTO")])
        with WarnLogs() as lw:
            for _ in range(n_f): g.failed("OSError()", looked=False)
            g.tick()
        lf_cases.append(([lv for lv, _ in lw.lines if lv != "INFO"], True if n_f > 1 else any(lv == "INFO" and "查不了" in m for lv, m in lw.lines)) == (w_l, True))
    with tempfile.TemporaryDirectory() as d:
        m = Path(d) / G.MARKER; r0 = G.marker_this_boot(m, time.time() - 100); m.write_text("x")
        r1 = G.marker_this_boot(m, time.time() - 100); old = time.time() - 3600; os.utime(m, (old, old)); r2 = G.marker_this_boot(m, time.time() - 100)
    check("guard告警升级与marker",
          ((len(errs), "1053 timeout" in errs[0], "已交给我们这边" in errs[0], "看一眼" in errs[0], [lv for lv, m in logs.lines if "又在跑了" in m], [lv for lv, _ in logs.lines][:4]),
           ([lv for lv, _ in l2.lines].count("ERROR"), "查不了" in l2.lines[-1][1] and "看门服务停了" not in l2.lines[-1][1]), w_cases, lf_cases, (r0, r1, r2)),
          ((2, True, True, False, ["INFO"], ["INFO", "INFO", "ERROR", "INFO"]), (1, True), [True] * 3, [True] * 2, (False, True, False)))

    pywintypes = _module("pywintypes", error=type("error", (Exception,), {}))
    _module("win32service", SERVICE_STOPPED=1, SERVICE_RUNNING=4); win32serviceutil = _module("win32serviceutil")
    import switch
    estop = (ROOT / "scripts" / "mac" / "estop.sh").read_text(encoding="utf-8")
    stop_ps, start_ps = estop[estop.index('PS_PKG_STOP="'):estop.index('PS_PKG_START="')], estop[estop.index('PS_PKG_START="'):]
    mps = r"'C:\\ProgramData\\ark-relay\\" + G.MARKER + "'"
    with tempfile.TemporaryDirectory() as d:
        switch.WATCHDOG_MARKER = Path(d) / G.MARKER; steps, states = [], [4, 1]
        rr, rs = switch.run, switch.time.sleep
        switch.run = lambda *c: (steps.append(("marker" if switch.WATCHDOG_MARKER.exists() else "no marker",) + tuple(map(str, c))), 0)[1]
        switch.time.sleep = lambda s: None
        win32serviceutil.QueryServiceStatus = lambda n: (0, states.pop(0) if len(states) > 1 else states[0])
        try:
            switch.stop_watchdog(); s_stop = ([s[0] for s in steps], [s[1:3] for s in steps]); steps.clear()
            win32serviceutil.QueryServiceStatus = lambda n: (0, 4); s_start = (switch.start_watchdog(), steps[0][:3])
        finally: switch.run, switch.time.sleep = rr, rs
    app = (RELAY / "app_main.py").read_text(encoding="utf-8")
    body = app[app.index("if pkg_layout.app_root(HERE) is not None:"):app.index("threading.Thread(target=_end_session_window")]
    check("marker/estop/switch/app_main接线",
          ((switch.WATCHDOG_MARKER.name, f"Set-Content -Path {mps}" in stop_ps,
            stop_ps.find("Set-Content -Path") < stop_ps.find("sc.exe stop ArkRelayWatchdog"),
            0 <= start_ps.find(f"Remove-Item -Path {mps}") < start_ps.find("sc.exe start ArkRelayWatchdog")),
           s_stop, s_start, "留不住" in G.ALERT_GAVE_UP and "发现它停了" in G.ALERT_GAVE_UP,
           re.findall(r'run\("sc\.exe", "start", WATCHDOG\)', (ROOT / "packaging" / "switch.py").read_text(encoding="utf-8")),
           "target=watchdog_guard_run, args=(host.stop_event, DATA)" in body, G._wg_log.name.startswith("ark.")),
          ((G.MARKER, True, True, True), (["marker", "marker"], [("sc.exe", "stop")] * 2),
           (0, ("no marker", "sc.exe", "start")), True, ['run("sc.exe", "start", WATCHDOG)'], True, True))

    class Clock:
        def __init__(self): self.t = 0.0
        def now(self): return self.t
        def wait(self, s): self.t += s; return False
    def fake_svc(states, err=None):
        st = list(states)
        def start_service(name):
            if err is not None:
                e = pywintypes.error(); e.winerror, e.strerror = err, {1056: "already running"}.get(err, "disabled"); raise e
        win32serviceutil.StartService = start_service
        win32serviceutil.QueryServiceStatus = lambda name: (0, st.pop(0) if len(st) > 1 else st[0])
    def real_start(states, err=None):
        clk = Clock(); fake_svc(states, err); return G._start(clk.wait, clk.now), clk.t

    for states, err, want, chk_w in (
        ([2, 2, 1], None, "开到一半自己停了", None), ([2, 4], None, "", lambda w: w >= G.STEADY_S),
        ([2, 4, 4, 1], None, "刚跑起来就又停了", None), ([2], None, f"开了 {G.START_WAIT_S} 秒还没跑起来", lambda w: w >= G.START_WAIT_S),
        ([2, 1], 1056, "开到一半自己停了", None), ([1], 1058, "1058 disabled", None)):
        got, waited = real_start(states, err)
        check(f"_start:{want or 'ok'}", (got, True if not chk_w else chk_w(waited)), (want, True))
    fake_svc([2]); check("_start停服None", G._start(lambda s: True, Clock().now), None)

    def guard_real(looks, svc_states):
        lks, clk = list(looks), Clock()
        return G.Guard(lambda: lks.pop(0) if len(lks) > 1 else lks[0], lambda: (fake_svc(svc_states), G._start(clk.wait, clk.now))[1], lambda: False)
    g1 = guard_real([("STOPPED", "AUTO")], [2, 2, 1])
    with Logs() as lg1: r1 = [g1.tick() for _ in range(3)]
    g2 = guard_real([("STOPPED", "AUTO")], [2, 4])
    with Logs() as lg2: r2 = [g2.tick() for _ in range(4)]
    g3 = guard_real([("STOPPED", "AUTO"), ("RUNNING", "AUTO"), ("STOPPED", "AUTO")], [2, 4])
    with Logs(): r3 = ([g3.tick() for _ in range(3)], g3.fails)
    marks = [False, True, False]; g4 = guard_real([("STOPPED", "AUTO")] * 3, [2, 4]); g4.marker_this_boot = lambda: marks.pop(0)
    with Logs(): r4 = ([g4.tick() for _ in range(3)], g4.fails)
    e1 = [m for lv, m in lg1.lines if lv == "ERROR"]
    check("guard+real_start四场景",
          ((r1, len(e1) == 1 and "开到一半自己停了" in e1[0]), (r2, [lv for lv, _ in lg2.lines].count("ERROR")), r3, r4),
          ((["start failed"] * 3, True), (["started", "started again", "started again", "started again"], 1),
           (["started", "running", "started"], 0), (["started", "stopped on purpose", "started"], 0)))

    R, M, S = ("RUNNING", "AUTO"), ("MISSING", "OTHER"), ("STOPPED", "AUTO")
    for states, marker, want, loud, says in (
        ([M, M, M], False, ["missing"] * 3, ["WARNING"], False),
        ([R, M, M, M], False, ["running", "missing", "missing", "missing"], ["WARNING"], True),
        ([S, M], False, None, ["WARNING", "WARNING"], False), ([R, M, R, M], False, None, ["WARNING", "WARNING"], False),
        ([R, M, M], True, None, [], False)):
        g = G.Guard(lambda left=list(states): left.pop(0), lambda: "", lambda m=marker: m)
        with WarnLogs() as logs: got = [g.tick() for _ in states]
        check(f"missing:{len(states)}:{marker}", (got if want else None, [lv for lv, _ in logs.lines if lv != "INFO"],
                                                  True if not says else [("不见了" in m and "已交给我们这边" in m) for lv, m in logs.lines if lv == "WARNING"] == [True]),
              (want, loud, True))


def _part_polling_spam_cure():
    """R-05: real-entrypoint replay of polling WARNING storms (Desktop, Endfield, MaaEnd, ledger, stagegate)."""
    sys.path.insert(0, str(RELAY))
    from ark_relay.core import desktop as dk, ledger as ledger_mod, mastercfg, watch as watch_mod
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.core.statestore import StateStore
    from ark_relay.features import gameupdate as gug, stagegate

    h = Grab(); warns = h.lines
    for lg in (dk.log, gug.log, mastercfg.log, ledger_mod.log, watch_mod.log, stagegate.log): lg.addHandler(h)

    d_fail = dk.Desktop(tmpdir() / "state", spawn=lambda exe, cwd, args: False, timeout=1)
    warns.clear(); scr = d_fail.read(focus="Games"); w_r = len(warns)
    warns.clear(); res_f = d_fail.read_file(Path("fake.png"), timeout=1); w_rf = len(warns)
    check("Desktop单次失败各1WARN", (scr.error, w_r, res_f, w_rf), ("没能起来", 1, None, 1))

    clock, saved_gug = {"t": 0.0}, (gug.time.monotonic, gug._spawn, gug.kill)
    gug.time.monotonic, gug._spawn, gug.kill = (lambda: clock["t"]), (lambda e, cwd=None: True), (lambda *n: True)
    def err_read(msg): return {"ok": False, "clicked": [], "log": [msg], "ocr": []}
    UPDATE, TIMEOUT, CRASH = [_ok_ocr("更新游戏"), _ok_click("更新游戏")], err_read("超时"), err_read("ERR OCR崩溃")
    try:
        for t0, answers, budget, want, n_w, w_p in (
            (0.0, UPDATE + [TIMEOUT], 600, "", 1, "没等到「开始游戏」"),
            (1000.0, UPDATE + [TIMEOUT, TIMEOUT, CRASH, CRASH, _ok_ocr("正在下载 50%"), TIMEOUT, TIMEOUT,
                               _ok_ocr("开始游戏"), _ok_click("开始游戏"), _ok_ocr("点击任意位置继续")], 600, EF_DONE, 3, []),
            (2000.0, UPDATE + [TIMEOUT], 90, None, 1, None)):
            warns.clear(); clock["t"] = t0; probs: list[str] = []
            out = gug.update_endfield(_make_desk(dk, answers), *EF, budget_s=budget, poll_s=30, problems=probs,
                                      sleep=lambda s: clock.__setitem__("t", clock["t"] + s))
            p_ok = True if w_p is None else (any(w_p in p for p in probs) if isinstance(w_p, str) else probs == w_p)
            check(f"endfield-storm@{int(t0)}", (out if want is not None else None, len(warns), p_ok), (want, n_w, True))
    finally: gug.time.monotonic, gug._spawn, gug.kill = saved_gug

    root = tmpdir(); automas, maaend = root / "automas", root / "maaend"
    master = automas / "data" / "sid" / "Default" / "ConfigFile" / "mxu-MaaEnd.json"
    master.parent.mkdir(parents=True); (maaend / "tasks").mkdir(parents=True); (maaend / "locales" / "interface").mkdir(parents=True)
    (maaend / "locales" / "interface" / "zh_cn.json").write_text(json.dumps({"task.AutoCollect.label": "自动采集"}, ensure_ascii=False), encoding="utf-8")
    (maaend / "interface.json").write_text('{"import": ["tasks/AutoCollect.json"]}', encoding="utf-8")
    (maaend / "tasks" / "AutoCollect.json").write_text(json.dumps({"task": [{"name": "AutoCollect", "label": "$task.AutoCollect.label", "option": []}], "option": {}}), encoding="utf-8")
    renamed = ("AutoCollectValleyIVRareItems", "AutoCollectValleyIVCommonItems", "AutoCollectWulingRareItems", "AutoCollectWulingCommonItems")
    def write_m(extra=None):
        opts = {k: {"type": "checkbox", "caseNames": ["x"]} for k in renamed}; opts.update(extra or {})
        master.write_text(json.dumps({"instances": [{"id": "automas", "tasks": [{"taskName": "AutoCollect", "enabled": True, "optionValues": opts}]}]}), encoding="utf-8")
    write_m(); mastercfg._said.clear(); warns.clear()
    for _ in range(3): mastercfg.read_maaend(automas, maaend)
    m_res = (len(warns), all(k in warns[0] for k in renamed), any("没有可选值" in m for m in warns))
    write_m({"AutoCollectSchedule": {"type": "select", "caseName": "EveryDay"}}); mastercfg.read_maaend(automas, maaend); m_after = len(warns)

    st = ledger_mod.State(tmpdir() / "lstate"); lp = st.ledger_path("2026-11-26"); lp.parent.mkdir(parents=True, exist_ok=True)
    lp.write_text('{"script": "MAA"}\n{"run_id": "r1", "script": "MAA", "user": "u", "ok": true, "started": "bad", "finished": "bad"}\n{torn json\n', encoding="utf-8")
    ledger_mod._LEDGER_TORN_SAID.clear(); warns.clear()
    for _ in range(5): st.read_ledger("2026-11-26")
    l1 = len(warns)
    with lp.open("a", encoding="utf-8") as fh: fh.write('{"script": "OK-WW"}\n')
    st.read_ledger("2026-11-26"); l2 = len(warns)

    sg_state = tmpdir() / "sg"; sg_cfg = types.SimpleNamespace(state_dir=sg_state, automas_dir=tmpdir(), maa_dir=tmpdir())
    StateStore(sg_state).set("updates", "stagegate_skips", [{"queue": "早班", "due": "2026-11-26 09:00", "item": "x"}])
    t_base, err_msg = datetime(2026, 11, 26, 12, 0, tzinfo=SERVER_TZ), ["API timeout"]; warns.clear()
    for mins in (0, 20, 40):
        stagegate._put_back(sg_cfg, t_base + timedelta(minutes=mins), busy=lambda: False, restorer=lambda _r: (_ for _ in ()).throw(RuntimeError(err_msg[0])))
    s1 = len(warns); err_msg[0] = "Queue renamed"
    stagegate._put_back(sg_cfg, t_base + timedelta(minutes=60), busy=lambda: False, restorer=lambda _r: (_ for _ in ()).throw(RuntimeError(err_msg[0])))
    check("MaaEnd/Ledger/StageGate风暴抑制", (m_res, m_after, (l1, l2), (s1, len(warns))), ((1, True, False), 2, (3, 4), (1, 2)))


if __name__ == "__main__":
    sys.exit(run_parts([
        _part_apphost_covers_service, _part_estop_and_procnames, _part_farm_and_quoting,
        _part_launcher_states, _part_wait_network_and_relaunch, _part_procwatch_and_procs,
        _part_watchdog_core, _part_watchdog_guard, _part_polling_spam_cure]))
