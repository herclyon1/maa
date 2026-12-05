"""Desktop window interaction, display wake, and relay self-update."""
from __future__ import annotations

# ruff: noqa: PLC0415
import io
import json
import logging
import sys
import time
import zipfile
from pathlib import Path, PureWindowsPath

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _parts import check, fails, fx_dir, require, run_parts, tmpdir

_SHARED = (check, fails, fx_dir, require, tmpdir)
RELAY = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(RELAY))      # every part imports ark_relay from here (run_parts keeps it)
_OK = {"ok": True, "log": [], "ocr": [], "clicked": []}
PNG = b"\x89PNG fake"


def _agent(result=None, png=None, x2=False, calls=None, tag=None):
    """A fake interactive desktop session doing what agent.ps1 does: reads the request
    (kept in .seen; (tag, exe name, request) also go to `calls`), drops `png` (and its
    -x2 OCR copy) where the request's shot points, writes `result` as the answer."""
    seen = []

    def spawn(exe, cwd, args=()):
        r = json.loads(Path(args[-2]).read_text(encoding="utf-8"))
        seen.append(r)
        if calls is not None:
            calls.append((tag, PureWindowsPath(exe).name, r))
        if png and r.get("shot"):
            shot = Path(r["shot"])
            shot.write_bytes(png)
            if x2:
                shot.with_name(shot.stem + "-x2.png").write_bytes(png)
        Path(args[-1]).write_text(json.dumps(_OK if result is None else result, ensure_ascii=False),
                                  encoding="utf-8")
        return True
    spawn.seen = seen
    return spawn


def _workdir(StateStore, files, code_version=""):
    """一台机器：root 下摆好现有文件，state 里记好本机代码版本。"""
    root = tmpdir()
    (root / "state").mkdir()
    for rel, body in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(body)
    if code_version:
        StateStore(root / "state").set("versions", "code", str(code_version))
    return root


def _bundle(files: dict) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for rel, body in files.items():
            z.writestr(rel, body)
    return buf.getvalue()


def _objs(man: dict, bodies: dict) -> dict:
    """What COS holds for one release: latest.json, the manifest, the bundle of `bodies`."""
    ver = int(man.get("version") or 0)
    return {"latest.json": json.dumps({"version": ver}).encode(),
            f"{ver}/manifest.json": json.dumps(man).encode(),
            f"{ver}/bundle.zip": _bundle(bodies)}


def _serve(su, objs):
    """selfupdate reads from a fake COS holding `objs` (None: no COS configured); keys read go to .got."""
    from _fakes import FakeCos
    cos = FakeCos(objs) if objs is not None else None
    su._cos = lambda: cos
    su._cos_get = lambda c, key, timeout=20: (c.got.append(key), c.objects.get(key))[1]
    return cos


def _part_desktop_focus():
    """Desktop focus and short-word matching. No Windows here: the spawn is faked to
write the result JSON the way agent.ps1 does.
    """
    from _fakes import Grab
    from ark_relay.core import desktop as dk
    from ark_relay.core.desktop import Desktop, Line, Screen

    OTHER_WINDOW = [{"text": "版本更新公告", "x": 10, "y": 10, "w": 100, "h": 20},
                    {"text": "已是最新版本", "x": 10, "y": 40, "w": 100, "h": 20},
                    {"text": "开始游戏", "x": 10, "y": 70, "w": 100, "h": 20}]
    desk = lambda sp: Desktop(tmpdir() / "state", spawn=sp, timeout=5)  # noqa: E731

    for title, res, focus, missing, lines in (
            ("focus 窗口没找到（结果里 focus_missing）：读屏给空屏、标记 focus_missing，截图路径照留",
             {"ok": True, "focus_missing": True, "clicked": [], "ocr": OTHER_WINDOW,
              "log": ["focus: 没有 Games 的窗口", "ocr 3 行（窗口增强 0 行）"]}, "Games", True, []),
            ("只有日志行「focus: 没有 …」（旧版 agent.ps1 没有 focus_missing 字段）：同样当没找到",
             {"ok": True, "clicked": [], "ocr": OTHER_WINDOW,
              "log": ["focus: 没有 title:鸣潮 的窗口", "ocr 3 行（窗口增强 0 行）"]}, "title:鸣潮", True, []),
            ("找到了窗口：行原样回来，focus_missing 为 False",
             {"ok": True, "clicked": [], "ocr": OTHER_WINDOW[2:],
              "log": ["focus: Games 「Hypergryph Launcher」", "ocr 1 行（窗口增强 0 行）"]}, "Games", False, ["开始游戏"])):
        print(f"\n[{title}]")
        sp = _agent(res)
        scr = desk(sp).read(focus=focus)
        check("请求带了 focus", sp.seen[0]["focus"], focus)
        check("focus_missing", getattr(scr, "focus_missing", None), missing)
        check("行（别的窗口的字不算数）", [ln.text for ln in scr.lines], lines)
        if missing:
            check("「开始游戏」读不到", scr.has("开始游戏"), False)
            check("截图路径照留", scr.shot is not None and scr.shot.name.startswith("shot-"), True)

    print("\n[窗口没找到时点击一律不算：click_text 返回 False，即使结果里有 clicked]")
    missing = {"ok": True, "focus_missing": True, "clicked": [[60, 80]], "ocr": OTHER_WINDOW,
               "log": ["focus: 没有 Endfield 的窗口", "click 60,80"]}
    log_only = {k: v for k, v in missing.items() if k != "focus_missing"}
    found = {"ok": True, "clicked": [[60, 80]], "ocr": [], "log": ["focus: Endfield 「Endfield」", "click 60,80"]}
    for label, res, want in (("click_text 返回 False", missing, False),
                             ("只有日志行：click_text 返回 False", log_only, False),
                             ("找到窗口：click_text 照常 True", found, True)):
        check(label, desk(_agent(res)).click_text("确认", focus="Endfield"), want)

    print("\n[Screen 构造：focus_missing 关键字；旧的 (lines, shot) 位置参数照常]")
    try:
        check("关键字构造", Screen([], Path("x.png"), focus_missing=True).focus_missing, True)
    except TypeError as e:
        check("关键字构造", repr(e), "no TypeError")
    s = Screen([Line("开始游戏", 0, 0, 10, 10)], Path("x.png"))
    check("位置参数构造默认 False", getattr(s, "focus_missing", None), False)

    print("\n[桌面助手自己失败（ok 为 false）：读屏给空屏、带 error，部分行不算数]")
    scr = desk(_agent({"ok": False, "clicked": [], "ocr": OTHER_WINDOW,
                       "log": ["focus: Games 「Hypergryph Launcher」", "ERR 读屏出错"]})).read(focus="Games")
    check("error 带日志", "ERR 读屏出错" in getattr(scr, "error", ""), True)
    check("部分行不算数", [ln.text for ln in scr.lines], [])
    check("不是 focus_missing", getattr(scr, "focus_missing", None), False)
    check("助手没起来：error", getattr(desk(lambda exe, cwd, args: False).read(focus="Games"), "error", ""), "没能起来")
    check("读成功：error 为空", getattr(desk(_agent({"ok": True, "clicked": [], "ocr": OTHER_WINDOW[2:], "log": []}))
                                       .read(focus="Games"), "error", None), "")

    print("\n[两字以下的词要整行相等，不当子串；三字及以上照旧：子串命中；四字以上容 1 个字]")
    news = Screen([Line("版本更新公告", 0, 0, 100, 20), Line("确认更新内容", 0, 30, 100, 20)])
    one = lambda text: Screen([Line(text, 0, 0, 10, 10)])  # noqa: E731
    for label, scr, word, want in (("「更新」不命中「版本更新公告」", news, "更新", False),
                                   ("「确认」不命中「确认更新内容」", news, "确认", False),
                                   ("「确认」整行命中", one("确认"), "确认", True),
                                   ("两字不容错", one("确人"), "确认", False),
                                   ("「更新游戏」在长行里命中", one("@更新游戏 v1.2"), "更新游戏", True),
                                   ("「开始游戏」认成「丹始游戏」照样命中", one("@丹始游戏"), "开始游戏", True)):
        check(label, scr.find(word) is not None, want)
    check("has 同理", news.has("更新", "确认"), False)
    hit = Screen([Line("版本更新公告", 0, 0, 100, 20), Line("更 新", 50, 300, 40, 20)]).find("更新")
    check("按钮「更 新」整行命中（空格不算）", (hit.text, hit.y) if hit else None, ("更 新", 300))
    check("「请重启游戏」在长句里命中", one("资源初始化更新完成，请重启游戏").has("请重启游戏"), True)

    print("\n[agent.ps1（AGENT_PS）与 ocr_helper.py（OCR_HELPER_PY）脚本文本与旋转纠偏核验]")
    ps = dk.AGENT_PS
    ocr_py = dk.OCR_HELPER_PY
    check("focus 没找到时写 focus_missing", "$out.focus_missing = $true" in ps, True)
    check("focus 没找到时跳过点击", ps.count('[void]$log.Add("skip click: focus missing")'), 2)
    check("click_text 两字以下要整行相等", "if ($want.Length -le 2) { $t -eq $want }" in ps, True)
    check("旧的纯子串匹配没了", "Where-Object { ($_.text -replace '\\s', '') -like \"*$want*\" }" in ps, False)
    check("AGENT_PS 已移除 PowerShell 5.1 ContentType=WindowsRuntime", "ContentType=WindowsRuntime" not in ps, True)
    check("AGENT_PS 委派 OCR 到 Python WinRT helper", "ocr_helper.py" in ps and "ConvertFrom-Json" in ps, True)
    ocr_fn_blk = ps.split("function Ocr([string]$path)", 1)[1].split("function OcrWindow", 1)[0]
    check("AGENT_PS Ocr() 分离 stderr 不合并 2>&1 污染 JSON", "2>&1" not in ocr_fn_blk and "2>$errFile" in ocr_fn_blk, True)
    check("OCR_HELPER_PY 使用 Python WinRT 并按 text_angle 旋回原图",
          "winrt.windows.media.ocr" in ocr_py and "text_angle" in ocr_py and "math.cos" in ocr_py, True)
    # 实测 _deskew_rect 旋转纠偏：0 度保持不变，非零倾角把坐标旋回原图
    check("_deskew_rect 0 度保持原坐标", dk._deskew_rect(100, 200, 260, 240, 0.0, 1920, 1080), (100, 200, 160, 40))
    rx, ry, rw, rh = dk._deskew_rect(1400, 800, 1600, 850, -5.6, 1920, 1080)
    check("_deskew_rect -5.6 度纠偏后 y 坐标向上回调（避免点偏到下方按钮）", ry < 775 and rw > 0 and rh > 0, True)
    check("AGENT_PS 定义 InWin 过滤聚焦窗口外文字", "function InWin($e)" in ps and "$mx -ge $win.L" in ps, True)
    for branch, blk in (("ocr", ps.split("'ocr' {", 1)[1].split("'ocrfile' {", 1)[0]),
                        ("click_text", ps.split("'click_text' {", 1)[1].split("default {", 1)[0])):
        check(f"{branch} 分支窗口增强排在整屏前面", blk.index("OcrWindow") < blk.index("Ocr $shot"), True)
        check(f"{branch} 分支整屏行按 InWin 过滤", "if (InWin $e)" in blk, True)

    print("\n[等待窗口时 warn_missing=False：照样返回 focus_missing 和 trace，但不刷 WARNING]")
    warns = Grab()
    dk.log.addHandler(warns)
    d_q = desk(_agent({"ok": True, "focus_missing": True, "clicked": [], "ocr": OTHER_WINDOW,
                       "log": ["focus: 没有 Endfield 的窗口"]}))
    scr_q = d_q.read(focus="Endfield", warn_missing=False)
    check("warn_missing=False 仍返回 focus_missing", scr_q.focus_missing, True)
    check("warn_missing=False 仍空行", scr_q.lines, [])
    check("warn_missing=False trace 仍记 focus_missing", d_q.trace[-1].get("focus_missing"), True)
    check("warn_missing=False 不发 WARNING", warns.lines, [])
    d_q.read(focus="Endfield")
    check("默认 warn_missing=True 照常发 1 条 WARNING", len(warns.lines), 1)
    warns.lines.clear()
    check("click_text warn_missing=False 返回 False",
          d_q.click_text("开始游戏", focus="Games", warn_missing=False), False)
    check("click_text warn_missing=False trace 仍记 focus_missing", d_q.trace[-1].get("focus_missing"), True)
    check("click_text warn_missing=False 不发 WARNING", warns.lines, [])
    check("click_text 默认 warn_missing=True 返回 False 且发 1 条 WARNING",
          (d_q.click_text("开始游戏", focus="Games"), len(warns.lines)), (False, 1))


def _part_desktop_kill():
    """desktop.kill 经 winproc.terminate_by_name 结束程序：成功/已退出返回 True，拒绝访问或异常返回 False 并记 WARNING。"""
    from _fakes import Grab
    from ark_relay.core import desktop, winproc

    results = {}

    def fake_term(names, *, tree=False, timeout=10.0):
        res = results.get(list(names)[0], (True, ""))
        if isinstance(res, BaseException):
            raise res
        return res

    g = Grab()
    desktop.log.addHandler(g)
    winproc.terminate_by_name = fake_term
    denied = (False, "拒绝访问（PID 200）")
    # 2026-11-25 10:05:19：进程刚退出时 NoSuchProcess 竞态 → 算好不警告；混有拒绝访问仍算失败
    for label, upd, names, want, n_warn, said in (
            ("结束了、本来就不在：都算好", {"Games.exe": (True, ""), "Endfield.exe": (True, "")},
             ("Endfield.exe", "Games.exe"), True, 0, ()),
            ("拒绝访问：返回失败，警告里有程序名和原因", {"Games.exe": denied},
             ("Endfield.exe", "Games.exe"), False, 1, ("Games.exe", "拒绝访问")),
            ("底层抛异常：也算失败", {"Games.exe": OSError("proc enum failed")}, ("Games.exe",), False, 1, ()),
            ("竞态已退出", {"Endfield.exe": (True, ""), "x.exe": denied}, ("Endfield.exe",), True, 0, ()),
            ("混有拒绝访问仍算失败", {}, ("x.exe",), False, 1, ())):
        g.lines.clear()
        results.update(upd)
        check(f"{label}：返回", desktop.kill(*names), want)
        check(f"{label}：警告条数", len(g.lines), n_warn)
        if said:
            check("警告写了是哪个程序和原因", bool(g.lines) and all(s in g.lines[0] for s in said), True)


def _part_desktop_no_window():
    """A desktop picture never puts a window on the screen."""
    import ast

    from ark_relay.core.desktop import PWSH, Desktop
    from ark_relay.features import handle
    from ark_relay.features import preupdate as C

    print("[the task-end picture and a plain read take the windowless route]")
    calls = []
    d = Desktop(tmpdir() / "state", spawn=_agent(png=PNG, calls=calls, tag="window"),
                spawn_hidden=_agent(png=PNG, calls=calls, tag="hidden"), timeout=5)
    check("screenshot() got a file", d.screenshot() is not None, True)
    d.read()
    d.read_file(tmpdir() / "x.png")
    check("screenshot, read and read_file all went windowless", [c[0] for c in calls], ["hidden"] * 3)
    check("由 pwsh 7 运行桌面助手（彻底脱离 PowerShell 5.1）", {c[1].lower() for c in calls}, {"pwsh.exe"})

    print("\n[a run that brings a window to the front keeps the measured route]")
    calls.clear()
    d.read(focus="Games")
    check("focus -> the console-window route", [c[0] for c in calls], ["window"])

    print("\n[a test that passes only spawn gets it for both]")
    calls.clear()
    Desktop(tmpdir() / "state", spawn=_agent(png=PNG, calls=calls, tag="only"), timeout=5).screenshot()
    check("spawn used", [c[0] for c in calls], ["only"])

    print("\n[the real default: no injected spawn uses the windowless launcher]")
    d0 = Desktop(tmpdir() / "state")
    check("hidden default is _spawn_hidden_default", d0._spawn_hidden, Desktop._spawn_hidden_default)
    check("focus default is _spawn_default", d0._spawn, Desktop._spawn_default)

    print("\n[the plan the scheduled task runs]")
    cwd = tmpdir() / "desktop"
    pyw = PureWindowsPath(r"C:\Program Files\ArkRelay\runtime\python\pythonw.exe")
    PS = PureWindowsPath(PWSH)   # Windows path semantics for .stem / .name on any host
    prog, args, task = C.hidden_plan(PS, cwd, ("-File", "agent.ps1"), pyw)
    check("the task starts pythonw.exe (a GUI program, no console)", prog.name, "pythonw.exe")
    check("isolated mode, then the launcher, then pwsh 7 and its arguments",
          args, ("-I", str(cwd / C.HIDDEN_LAUNCHER_NAME), str(PWSH), "-File", "agent.ps1"))
    check("its own task name, apart from the focus route's",
          (task, task != C._task_name(PS.stem)), ("ark-preupdate-launch-pwsh-hidden", True))

    print("\n[the launcher starts its child with CREATE_NO_WINDOW and waits for it]")
    calls_ast = [n for n in ast.walk(ast.parse(C.HIDDEN_LAUNCHER)) if isinstance(n, ast.Call)
                 and isinstance(n.func, ast.Attribute) and n.func.attr == "call"]
    flags = [kw.value.value for c in calls_ast for kw in c.keywords
             if kw.arg == "creationflags" and isinstance(kw.value, ast.Constant)]
    check("subprocess.call (waits), creationflags 0x08000000", flags, [0x08000000])

    print("\n[_spawn_hidden_via_task writes the launcher and hands the plan to the task route]")
    seen = []
    C._spawn_via_task = lambda exe, cwd, args=(), **kw: seen.append((PureWindowsPath(exe).name, args, kw)) or True
    C._pythonw = lambda: pyw
    work = tmpdir() / "work"
    check("launched", C._spawn_hidden_via_task(PS, work, ("-File", "a.ps1")), True)
    check("launcher written next to the script", (work / C.HIDDEN_LAUNCHER_NAME).read_text(encoding="utf-8"),
          C.HIDDEN_LAUNCHER)
    check("task route got pythonw.exe and the hidden task name",
          (seen[0][0], seen[0][2]["task"].endswith("-hidden")), ("pythonw.exe", True))

    print("\n[no pythonw.exe: falls back to the plain route instead of not taking the picture]")
    seen.clear()
    C._pythonw = lambda: None
    C._spawn_hidden_via_task(PS, work, ("-File", "a.ps1"))
    check("plain route with pwsh 7 itself", (seen[0][0], seen[0][2]), ("pwsh.exe", {}))

    print("\n[the OK-WW failure screenshot goes windowless too]")
    used = []
    C._spawn_hidden_via_task = _agent(png=b"\x89PNG" + b"0" * 20_000, calls=used, tag="hidden")
    C._spawn_via_task = lambda *a, **k: used.append(("plain",)) or True
    check("screenshot saved", handle._screenshot_to(tmpdir() / "screen.png", state_dir=tmpdir() / "state"), True)
    check("only the windowless route was used", [c[:2] for c in used], [("hidden", "pwsh.exe")])


def _part_desktop_screenshot():
    """Desktop.screenshot(): one picture of the real desktop through the interactive
agent, None when the agent does not come back with a file. No Windows here:
the spawn is faked to behave like the agent (write the result JSON, drop the
png the request names).
    """
    import threading

    from ark_relay.core.desktop import Desktop

    desk = lambda sp, timeout=5: Desktop(tmpdir() / "state", spawn=sp, timeout=timeout)  # noqa: E731
    shot_res = {"ok": True, "log": ["shot"], "ocr": [], "clicked": []}

    print("[能截到：返回 png 路径，请求里只有一个 shot 动作、不做 OCR]")
    sp = _agent(shot_res, png=PNG)
    shot = desk(sp).screenshot()
    check("拿到文件", shot is not None and shot.is_file(), True)
    check("文件名是 shot-<id>.png", shot.name.startswith("shot-") and shot.suffix == ".png", True)
    check("请求只有 shot 一个动作", sp.seen[0]["actions"], [{"act": "shot"}])
    check("请求不带 focus（不抢前台）", sp.seen[0]["focus"], None)

    for label, sp in (("助手回来了但没写图", _agent(shot_res)),
                      ("助手说失败，即使有图", _agent(dict(shot_res, ok=False), png=PNG)),
                      ("助手起不来，不抛", lambda *a: False)):
        print(f"\n[{label}：None]")
        check("None", desk(sp).screenshot(), None)

    print("\n[读图文件：请求只有 ocrfile 一个动作，行原样回来；失败 None]")
    sp = _agent({"ok": True, "log": ["ocrfile 1 行"], "clicked": [],
                 "ocr": [{"text": "10.22~11.11", "x": 609, "y": 172, "w": 91, "h": 22}]})
    img = tmpdir() / "img.png"
    got = desk(sp).read_file(img)
    check("请求", sp.seen[0]["actions"], [{"act": "ocrfile", "path": str(img)}])
    check("行", [(x.text, x.x, x.y) for x in got or []], [("10.22~11.11", 609, 172)])
    check("助手起不来：None", desk(lambda *a: False).read_file(img), None)

    print("\n[two threads (task pictures and a launcher OCR): one agent at a time]")
    live, peak = [0], [0]

    def slow_spawn(exe, cwd, args):
        live[0] += 1
        peak[0] = max(peak[0], live[0])
        time.sleep(0.3)
        live[0] -= 1
        return False          # the agent "did not come back"; only the overlap matters here

    ts = [threading.Thread(target=desk(slow_spawn, timeout=2).screenshot) for _ in range(2)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(10)
    check("never two agents at once", peak[0], 1)


def _part_desktop_workfiles():
    """The desktop agent's working files do not pile up in state/desktop/ (review 2026-10-13, s5 #7).
    """
    import os

    from ark_relay.core.desktop import Desktop

    # Behaves like the agent: a screenshot (and its 2x copy for OCR), then the result.
    agent = _agent({"ok": True, "log": [], "ocr": [{"text": "开始游戏"}], "clicked": ["开始游戏"]}, png=PNG, x2=True)
    state = tmpdir() / "state"
    d = Desktop(state, spawn=agent, timeout=5)
    work = state / "desktop"
    work.mkdir(parents=True, exist_ok=True)
    week_ago = time.time() - 8 * 24 * 3600
    stale = [work / f"{n}-0000aaaa{x}" for n, x in (("req", ".json"), ("res", ".json"), ("shot", ".png"),
                                                     ("shot", "-x2.png"))]
    others = [work / "image-ocr.json", work / "poster.png"]       # error_evidence, wuwa_posters
    for f in stale + others:
        f.write_bytes(b"old" if f in stale else b"keep")
        os.utime(f, (week_ago, week_ago))

    print("[一次读屏、一次点字之后]")
    scr = d.read()
    check("读到了字", scr.has("开始游戏"), True)
    check("点到了", d.click_text("开始游戏"), True)
    check("没有留下请求文件", sorted(p.name for p in work.glob("req-*.json")), [])
    check("没有留下结果文件", sorted(p.name for p in work.glob("res-*.json")), [])
    check("这次的截图还在（问题记录里引着它的路径）", scr.shot is not None and Path(scr.shot).is_file(), True)
    check("一周前的截图和请求、结果都清掉了", [f.name for f in stale if f.exists()], [])
    check("同一个文件夹里别的功能的文件没动", [f.name for f in others if f.exists()], [f.name for f in others])

    print("\n[助手没起来：请求文件也不留]")
    Desktop(state, spawn=lambda *a: False, timeout=5).read()
    check("没有留下请求文件", sorted(p.name for p in work.glob("req-*.json")), [])


def _part_spawn_direct():
    """The installed relay starts programs itself; each scheduled-task launch has a name of its own
(audit 11-08 A-21; dispatch relay-opt-round4-1108 R4-02; preupdate_common._spawn_here).
    """
    import subprocess
    from types import SimpleNamespace

    from _fakes import Grab2
    from ark_relay.features import preupdate as C

    SI = lambda: SimpleNamespace(dwFlags=0, wShowWindow=0)  # noqa: E731 - subprocess.STARTUPINFO (Windows only)
    popens, tasks = [], []
    answer = [None]          # an OSError to raise from Popen, or None

    def fake_popen(argv, **kw):
        popens.append((list(argv), kw))
        if answer[0] is not None:
            raise answer[0]
        return SimpleNamespace(pid=4242)

    here = [True]
    saved = (subprocess.Popen, getattr(subprocess, "STARTUPINFO", None), C._here_in_console, C._logon_env,
             C._spawn_via_task, C._direct_refused[0])
    subprocess.Popen, subprocess.STARTUPINFO = fake_popen, SI
    C._here_in_console = lambda: here[0]
    C._logon_env = lambda: {"USERPROFILE": "C:\\Users\\Administrator", "PATH": "C:\\Windows"}
    C._spawn_via_task = lambda exe, cwd, args=(), **kw: tasks.append((Path(exe).name, tuple(args))) or True
    EXE = Path("D:/ark/okww/ok-ww.exe")
    PS = Path("C:/Program Files/PowerShell/7/pwsh.exe")
    work = tmpdir()
    try:
        print("[中继就在桌面会话里：直接启动，不走 PowerShell 计划任务]")
        check("启动成功", C._spawn_interactive(EXE, work, ("-t", "1"), require_console=True, minimized=True), True)
        argv, kw = popens[-1]
        check("命令行原样", argv, [str(EXE), "-t", "1"])
        check("脱离中继计划任务的作业（中继重启不连带）", bool(kw["creationflags"] & C._CREATE_BREAKAWAY_FROM_JOB), True)
        check("带自己的控制台（和计划任务那条路一样）", bool(kw["creationflags"] & C._CREATE_NEW_CONSOLE), True)
        check("用登录用户的环境变量，不是中继的", kw["env"].get("USERPROFILE"), "C:\\Users\\Administrator")
        check("最小化、不抢前台", (kw["startupinfo"].dwFlags & C._STARTF_USESHOWWINDOW, kw["startupinfo"].wShowWindow),
              (C._STARTF_USESHOWWINDOW, C._SW_SHOWMINNOACTIVE))
        check("工作目录", kw["cwd"], str(work))
        check("没建计划任务", tasks, [])

        print("\n[无窗口那条路：CREATE_NO_WINDOW，不写 pythonw 启动器]")
        check("启动成功", C._spawn_hidden_via_task(PS, work, ("-File", "a.ps1")), True)
        argv, kw = popens[-1]
        check("没有窗口", bool(kw["creationflags"] & C._CREATE_NO_WINDOW), True)
        check("……也不另开控制台", bool(kw["creationflags"] & C._CREATE_NEW_CONSOLE), False)
        check("……照样脱离作业", bool(kw["creationflags"] & C._CREATE_BREAKAWAY_FROM_JOB), True)
        check("没写无窗口启动器", (work / C.HIDDEN_LAUNCHER_NAME).exists(), False)
        check("没建计划任务", tasks, [])

        print("\n[启动失败（不是不许脱离）：这一次走计划任务，下次照旧先直接启动]")
        answer[0] = FileNotFoundError(2, "not found")
        check("走计划任务启动成功", C._spawn_interactive(EXE, work, require_console=True), True)
        check("计划任务启动的是它", tasks[-1][0], "ok-ww.exe")
        answer[0] = None
        n = len(tasks)
        C._spawn_interactive(EXE, work, require_console=True)
        check("下一次又直接启动了", len(tasks), n)

        print("\n[作业不许脱离（拒绝访问）：这次和以后都走计划任务]")
        denied = OSError(13, "Access is denied")
        denied.winerror = C._ERROR_ACCESS_DENIED
        answer[0] = denied
        n_pop, n = len(popens), len(tasks)
        check("走计划任务启动成功", C._spawn_interactive(EXE, work, require_console=True), True)
        answer[0] = None
        C._spawn_interactive(EXE, work, require_console=True)
        check("之后不再试直接启动", (len(popens) - n_pop, len(tasks) - n), (1, 2))
        C._direct_refused[0] = False

        print("\n[不在桌面会话 / 不是管理员 / 取不到环境：照旧走计划任务]")
        here[0] = False
        n_pop = len(popens)
        C._spawn_hidden_via_task(PS, work, ())
        check("不在桌面会话：没直接启动", len(popens), n_pop)
        here[0] = True
        C._logon_env = lambda: None
        C._spawn_interactive(EXE, work, require_console=True)
        check("取不到登录用户的环境：没直接启动", len(popens), n_pop)
    finally:
        (subprocess.Popen, _si, C._here_in_console, C._logon_env, C._spawn_via_task, C._direct_refused[0]) = saved
        if _si is None:
            del subprocess.STARTUPINFO
        else:
            subprocess.STARTUPINFO = _si

    print("[走不了直接启动的原因：每个原因在日志里说一次（INFO），部署后看得见]")
    h = Grab2()
    C.log.addHandler(h)
    C.log.setLevel(logging.DEBUG)
    C._not_here_said[0] = ""
    C._here_in_console()            # this Mac: no pywin32
    C._here_in_console()
    check("说了一次、是 INFO、说了原因",
          [(lv, "看不出中继是不是在桌面会话里" in m) for lv, m in h.recs], [(logging.INFO, True)])

    print("\n[计划任务那条路：每次一个新任务名]")
    scripts = []
    subprocess.run = lambda argv, **kw: scripts.append(argv[-1]) or SimpleNamespace(returncode=0, stderr=b"")
    C._spawn_via_task(PS, work, ("-File", "a.ps1"))
    C._spawn_via_task(PS, work, ("-File", "a.ps1"))
    C._spawn_via_task(PS, work, (), task="ark-efstart")
    names = [s.split('Register-ScheduledTask -TaskName "', 1)[1].split('"', 1)[0] for s in scripts]
    check("两次启动同一个程序：任务名不同", names[0] != names[1], True)
    check("……都以程序名开头", all(n.startswith(C._task_name(PS.stem) + "-") for n in names[:2]), True)
    check("……一个脚本里注册、启动、注销的是同一个名字", all(s.count(f'"{n}"') == 4 for s, n in zip(scripts, names, strict=True)), True)
    check("指定了任务名的也加后缀", names[2].startswith("ark-efstart-") and len(names[2]) == len("ark-efstart-") + 8, True)


def _part_display_wake():
    """display_wake: the display is woken while AUTO-MAS starts Endfield through its launcher."""
    import threading
    from datetime import datetime, timedelta
    from types import SimpleNamespace

    from _fakes import Grab2
    from ark_relay.core import config, desktop, watch
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features import display_wake as dw

    FIX = fx_dir(Path(__file__), "fixtures") / "display-wake-2026-10-16" / "app.log"
    LINES = FIX.read_text(encoding="utf-8").splitlines()

    def at(hms: str) -> datetime:
        return datetime.fromisoformat(f"2026-10-16 {hms}").replace(tzinfo=SERVER_TZ)

    class _ClockTail:
        """app.log as the thread sees it at `now`: every line written by then, once."""

        def __init__(self, lines):
            self.lines, self.i, self.now = lines, 0, None

        def read(self):
            out = []
            while (self.i < len(self.lines)
                   and datetime.fromisoformat(self.lines[self.i][:23]).replace(tzinfo=SERVER_TZ) <= self.now):
                out.append(self.lines[self.i])
                self.i += 1
            return out

    def replay(lines, start: str, end: str, every: float = dw.POLL_SECONDS):
        """Run the thread's step on a fake clock that looks every `every` seconds (the
    backstop alone, no change notification). Returns the moments a wake was issued."""
        waker, tail, wakes = dw.Waker(), _ClockTail(lines), []
        now, stop = at(start), at(end)
        while now <= stop:
            tail.now = now
            dw.step(waker, tail, lambda: wakes.append(tail.now) or True, now)
            now += timedelta(seconds=every)
        return wakes

    def step_at(times, wake):
        """dw.step on a fresh Waker over the lone hand-off line, at each of `times`."""
        waker, tail = dw.Waker(), _ClockTail(only)
        for hms in times:
            tail.now = at(hms)
            dw.step(waker, tail, lambda: wake(tail.now), at(hms))

    print("[attempt 1, 13:21: the display is woken right after AUTO-MAS hands off to the launcher]")
    HANDOFF1, TIMEOUT1 = at("13:21:28.423"), at("13:23:36.444")
    wakes = replay(LINES, "13:21:00", "13:27:00")
    first = wakes[0] if wakes else None
    check("a wake is issued for attempt 1", first is not None)
    if first:
        check(f"first wake {first:%H:%M:%S} within one backstop look of the hand-off line",
              HANDOFF1 <= first <= HANDOFF1 + timedelta(seconds=dw.POLL_SECONDS))
        check("well inside AUTO-MAS's 120 s launcher wait", first < HANDOFF1 + timedelta(seconds=120))
    att1 = [w for w in wakes if w < TIMEOUT1]
    check("re-woken at most every REWAKE_SECONDS during attempt 1",
          all((b - a).total_seconds() >= dw.REWAKE_SECONDS for a, b in zip(att1, att1[1:], strict=False)))
    HANDOFF2, UP2 = at("13:23:36.799"), at("13:26:14.036")
    att2 = [w for w in wakes if w >= TIMEOUT1]
    check("attempt 2 (retry) re-arms and wakes at once",
          bool(att2) and att2[0] <= HANDOFF2 + timedelta(seconds=dw.POLL_SECONDS))
    check("no wake after AUTO-MAS logs 运行脚本任务 (game up, 13:26:14)", [w for w in wakes if w > UP2], [])
    print(f"    wakes: {', '.join(f'{w:%H:%M:%S}' for w in wakes)}")

    print("\n[a change notification: the wake follows the hand-off line within a second or two]")
    wakes = replay(LINES, "13:21:27", "13:21:40", every=1.0)
    check("woken by 13:21:30", bool(wakes) and wakes[0] <= at("13:21:30"))

    print("\n[attempt 3, 13:53: woken, then left alone once the game is up]")
    wakes = replay(LINES, "13:52:50", "14:05:00")
    check("one wake right after 13:53:33.918",
          bool(wakes) and at("13:53:33.918") <= wakes[0] <= at("13:53:44"))
    check("none after 13:54:52 (运行脚本任务)", [w for w in wakes if w > at("13:54:52.502")], [])

    print("\n[no MaaEnd launch, no wake: OK-WW finishing and MaaEnd refused at its config check, 09:33-09:34]")
    check("no wake 09:33:50-09:40:00", replay(LINES, "09:33:50", "09:40:00"), [])

    print("\n[bounded: a hand-off with no end line wakes for WINDOW_SECONDS at most]")
    only = [ln for ln in LINES if ln.startswith("2026-10-16 13:21:28.423")]
    wakes = replay(only, "13:21:00", "13:45:00")
    check("hand-off line alone gives wakes", bool(wakes))
    check(f"at most {dw.WINDOW_SECONDS // dw.REWAKE_SECONDS} wakes ({len(wakes)})",
          len(wakes) <= dw.WINDOW_SECONDS // dw.REWAKE_SECONDS)
    check("none later than WINDOW_SECONDS after the hand-off",
          all(w < HANDOFF1 + timedelta(seconds=dw.WINDOW_SECONDS) for w in wakes))

    print("\n[an old hand-off line read again (app.log re-read from its start) wakes nothing]")
    waker = dw.Waker()
    waker.feed(only)
    check("not due 10 minutes later", waker.due(at("13:31:30")), False)

    print("\n[a failed wake is retried after REWAKE_SECONDS]")
    calls = []
    step_at(("13:21:29", "13:21:59", "13:22:29", "13:22:30"), lambda now: calls.append(now) or False)
    check("tried at 13:21:29 and again at 13:22:29", calls, [at("13:21:29"), at("13:22:29")])

    print("\n[AUTO-MAS v5.7.0-beta.5: the bare mode line arms it, for 「MaaEnd 启动」 too (10-17)]")
    B5 = "2026-10-16 15:00:03.832 | INFO     | MaaEnd 自动代理 | "
    B5_UP = "2026-10-16 15:01:30.100 | INFO     | MaaEnd 自动代理 | 运行脚本任务: D:\\ark\\maaend\\MaaEnd.exe"
    for mode in ("MaaEnd 启动", "启动器启动"):
        wakes = replay([B5 + f"启动方式为「{mode}」", B5_UP], "15:00:00", "15:10:00")
        check(f"「{mode}」 alone: woken within one backstop look",
              bool(wakes) and wakes[0] <= at("15:00:03.832") + timedelta(seconds=dw.POLL_SECONDS))
        check(f"「{mode}」: none after 运行脚本任务", [w for w in wakes if w > at("15:01:30.100")], [])
    check("「MAS 启动」 (Endfield.exe started directly, no launcher window): no wake",
          replay([B5 + "启动方式为「MAS 启动」"], "15:00:00", "15:10:00"), [])
    check("the scheduler's own mode line (MaaEnd 调度器, before the hand-off): no wake",
          replay([ln for ln in LINES if "MaaEnd 调度器 | 启动方式为" in ln], "13:21:00", "13:30:00"), [])

    lv = Grab2()
    dw.log.addHandler(lv)
    _old_level = dw.log.level
    dw.log.setLevel(logging.DEBUG)

    def _boom(_now):
        raise OSError("no agent")

    step_at(("13:21:29", "13:22:29", "13:23:29"), _boom)
    dw.log.removeHandler(lv)
    dw.log.setLevel(_old_level)
    check("a failing wake goes to the group (WARNING) once per attempt, then only to the log",
          [lvl for lvl, _m in lv.recs], [logging.WARNING, logging.INFO, logging.INFO])

    print("\n[Tail: starts at the end of app.log, follows AUTO-MAS's rotation]")
    f = tmpdir() / "app.log"
    f.write_text("\n".join(LINES[:40]) + "\n", encoding="utf-8")
    t = dw.Tail(f)
    check("lines from before the start are not read", t.read(), [])
    with f.open("a", encoding="utf-8") as fh:
        fh.write(LINES[57] + "\n" + LINES[58][:30])
    check("an appended line is read, a half line is held", t.read(), [LINES[57]])
    f.write_text(LINES[58] + "\n", encoding="utf-8")
    check("after rotation the new file is read from its start", t.read(), [LINES[58]])

    print("\n[Desktop.wake: one windowless agent run with the wake act; the agent wakes the display]")
    calls = []
    dk = desktop.Desktop(tmpdir() / "state", spawn=_agent({"ok": True, "log": ["wake"], "ocr": [], "clicked": []},
                                                          calls=calls, tag="window"),
                         spawn_hidden=_agent({"ok": True, "log": ["wake"], "ocr": [], "clicked": []},
                                             calls=calls, tag="hidden"), timeout=5)
    check("wake() reports success", dk.wake(), True)
    check("windowless route, the single wake act", [(c[0], c[2]["actions"]) for c in calls],
          [("hidden", [{"act": "wake"}])])
    check("the agent's wake act calls WakeDisplay", "'wake' { WakeDisplay;" in desktop.AGENT_PS)

    print("\n[start(): the thread reads a live app.log and wakes (Windows switched on, the agent faked)]")
    woken = threading.Event()
    real_windows, real_wake, real_poll = config.IS_WINDOWS, desktop.Desktop.wake, dw.POLL_SECONDS
    real_watch = watch.start
    try:
        config.IS_WINDOWS = True
        watch.start = lambda path, ev: False      # no change notification: the backstop alone
        desktop.Desktop.wake = lambda self: woken.set() or True
        dw.POLL_SECONDS = 0.3
        root = tmpdir()
        (root / "debug").mkdir()
        applog = root / "debug" / "app.log"
        applog.write_text(LINES[0] + "\n", encoding="utf-8")
        check("start() arms the thread", dw.start(SimpleNamespace(automas_dir=str(root), state_dir=str(tmpdir()))), True)
        now = datetime.now(tz=SERVER_TZ).strftime("%Y-%m-%d %H:%M:%S")
        with applog.open("a", encoding="utf-8") as fh:
            fh.write(f"{now}.423 | INFO     | MaaEnd 自动代理 | 启动方式为「启动器启动」，将由 MAS 经终末地官方启动器拉起游戏\n")
        check("woken within 3 s of the hand-off line landing", woken.wait(3.0))
    finally:
        config.IS_WINDOWS, desktop.Desktop.wake, watch.start = real_windows, real_wake, real_watch
        time.sleep(dw.POLL_SECONDS)
        dw.POLL_SECONDS = real_poll

    config.IS_WINDOWS = True
    check("no AUTO-MAS folder: start() returns False",
          dw.start(SimpleNamespace(automas_dir=None, state_dir=str(tmpdir()))), False)
    config.IS_WINDOWS = real_windows


def _part_selfupdate_atomic_sha256():
    """Self-update lands all files or none via domestic COS only, and checks them by SHA-256."""
    import hashlib
    import os
    import shutil
    import subprocess
    import tempfile

    from ark_relay.core.statestore import StateStore
    from ark_relay.features import selfupdate as su

    sha1 = lambda b: hashlib.sha1(b).hexdigest()  # noqa: E731
    sha256 = lambda b: hashlib.sha256(b).hexdigest()  # noqa: E731
    OLD_A, OLD_B = b"print('a old')\n", b"print('b old')\n"
    NEW_A, NEW_B = b"print('a new')\n", b"print('b new')\n"
    NEW = {"version": 20261007000000,
           "files": {"a.py": sha1(NEW_A), "b.py": sha1(NEW_B)},
           "sha256": {"a.py": sha256(NEW_A), "b.py": sha256(NEW_B)}}
    BODIES = {"a.py": NEW_A, "b.py": NEW_B}
    ver = lambda root: StateStore(root / "state").get("versions", "code")  # noqa: E731
    ab = lambda root: ((root / "a.py").read_bytes(), (root / "b.py").read_bytes())  # noqa: E731

    def machine(man=NEW, a=OLD_A, b=OLD_B):
        root = _workdir(StateStore, {"a.py": a, "b.py": b}, "20261001000000")
        _serve(su, _objs(man, BODIES))
        return root

    def leftovers(root: Path) -> list:
        return sorted(p.relative_to(root).as_posix() for p in root.rglob("*")
                      if p.name not in ("a.py", "b.py") and not p.relative_to(root).as_posix().startswith("state"))

    def fail_nth(real, n, exc):
        """`real`, except that its n-th call raises `exc`."""
        seen = [0]

        def fn(*a):
            seen[0] += 1
            if seen[0] == n:
                raise exc
            return real(*a)
        return fn

    for title, label, name, fake in (
            ("写到第二个文件时磁盘出错：两个原文件都不许动", "写入失败", "_atomic_write",
             fail_nth(su._atomic_write, 2, OSError(28, "No space left on device"))),
            ("换到第二个文件时出错（文件被占用）：已换上的那个要改回原样", "替换失败", "_swap_in",
             fail_nth(os.replace, 2, PermissionError(32, "being used by another process")))):
        print(f"\n[{title}]")
        root = machine()
        real = getattr(su, name, None)
        setattr(su, name, fake)
        try:
            check(f"{label}：返回空", su.check(root), [])
            check(f"{label}：a.py、b.py 还是原来的", ab(root), (OLD_A, OLD_B))
            check(f"{label}：版本号没前进", ver(root), "20261001000000")
            check(f"{label}：没留下「已更新」的播报", su.take_announcement(root), None)
            check(f"{label}：失败记下了（下次开机重来、会报出来）", bool(su.take_failure(root)), True)
            check(f"{label}：没留下暂存文件", leftovers(root), [])
        finally:
            if real is None:
                delattr(su, name)
            else:
                setattr(su, name, real)

    for title, man in (("一切正常：两个都换上，版本号前进，没有暂存残留", NEW),
                       ("旧格式清单（只有 SHA-1）：照旧能更新——兼容这一版之前做的清单",
                        {k: v for k, v in NEW.items() if k != "sha256"})):
        print(f"\n[{title}]")
        root = machine(man)
        check("两个都更新了", su.check(root), ["a.py", "b.py"])
        check("a.py、b.py 是新的", ab(root), (NEW_A, NEW_B))
        check("版本号前进", ver(root), "20261007000000")
        check("没留下暂存文件", leftovers(root), [])

    for title, s256 in (("SHA-256 对不上（SHA-1 却对得上）：按 SHA-256 判，不更新",
                         {"a.py": sha256(b"something else"), "b.py": sha256(NEW_B)}),
                        ("SHA-256 表缺一个文件：这份清单不可信，整轮不更新", {"a.py": sha256(NEW_A)})):
        print(f"\n[{title}]")
        root = machine(dict(NEW, sha256=s256))
        check("不更新", su.check(root), [])
        check("a.py 原封不动、b.py 也没动（整轮放弃）", ab(root), (OLD_A, OLD_B))

    print("\n[本机已是新的：按 SHA-256 判出不用动]")
    root = machine(a=NEW_A, b=NEW_B)
    check("没有要改的", su.check(root), [])
    check("版本号记下", ver(root), "20261007000000")

    print("\n[make-manifest.py：files 仍是 SHA-1（给旧机器），另有一张一一对应的 sha256 表]")
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / "relay"
        shutil.copytree(RELAY, copy, ignore=shutil.ignore_patterns("tests", "state", "__pycache__"))
        out = subprocess.run([sys.executable, "make-manifest.py"], cwd=copy, capture_output=True, text=True)
        check("生成器跑得起来", out.returncode, 0)
        man = json.loads((copy / "manifest.json").read_text(encoding="utf-8"))
        files, s256 = man.get("files") or {}, man.get("sha256") or {}
        check("有 sha256 表", bool(s256), True)
        check("两张表文件一样", sorted(s256) == sorted(files), True)
        check("files 每一项都是那个文件的 SHA-1",
              [f for f, h in files.items() if h != sha1((copy / f).read_bytes())], [])
        check("sha256 每一项都是那个文件的 SHA-256",
              [f for f, h in s256.items() if h != sha256((copy / f).read_bytes())], [])


def _part_selfupdate_cos():
    """selfupdate.py uses Tencent COS exclusively (no overseas GitHub/jsDelivr fallback)."""
    import hashlib

    from ark_relay.core.statestore import StateStore
    from ark_relay.features import selfupdate as su

    sha = lambda b: hashlib.sha1(b).hexdigest()  # noqa: E731
    OLD_A, NEW_A, NEW_B = b"a v1\n", b"a v2\n", b"b v2\n"
    FILES_V2 = {"ark_relay/a.py": sha(NEW_A), "ark_relay/b.py": sha(NEW_B)}
    MAN_V2 = json.dumps({"version": 20260918020000, "files": FILES_V2}).encode()
    LATEST = b'{"version": 20260918020000}'

    def v2(a=NEW_A, latest=LATEST):
        return {"latest.json": latest, "20260918020000/manifest.json": MAN_V2,
                "20260918020000/bundle.zip": _bundle({"ark_relay/a.py": a, "ark_relay/b.py": NEW_B})}

    def setup(objs):
        """COS holding `objs`; this machine on 20260917000000 with a v1 and b v1."""
        return _serve(su, objs), _workdir(StateStore, {"ark_relay/a.py": OLD_A, "ark_relay/b.py": b"b v1\n"},
                                          20260917000000)

    a_of = lambda root: (root / "ark_relay/a.py").read_bytes()  # noqa: E731

    print("[已彻底移除 GitHub/jsDelivr 海外回退符号]")
    for dead_sym in ("DEFAULT_BASE", "GITHUB_FALLBACK_ENV", "_alternates", "_best_manifest", "_get_with_retry"):
        check(f"不再存在 {dead_sym}", hasattr(su, dead_sym), False)

    print("[COS 上是新版：只碰 COS，文件全部来自 bundle]")
    cos, root = setup(v2(latest=b'{"version": 20260918020000, "uploaded": "2026-09-18T02:00:00+00:00"}'))
    check("两个文件都更新了", sorted(su.check(root)), ["ark_relay/a.py", "ark_relay/b.py"])
    check("落盘内容对", a_of(root), NEW_A)
    check("COS 请求顺序：latest → manifest → bundle", cos.got, ["latest.json", "20260918020000/manifest.json", "20260918020000/bundle.zip"])
    check("版本号记下了", StateStore(root / "state").get("versions", "code"), "20260918020000")

    print("\n[COS 上不比本机新：只读一次 latest.json，到此为止]")
    cos, root = setup({"latest.json": b'{"version": 20260917000000}'})
    su._record_failure(root, "上次的失败", 1, 1, [])
    updated = su.check(root)
    check("COS 只碰了 latest.json", cos.got, ["latest.json"])
    check("不更新", updated, [])
    check("磁盘没动", a_of(root), OLD_A)
    check("已是最新 = 没有未完成的事，旧的失败报告清掉", su.take_failure(root), None)

    print("\n[COS 清单拿不到 → 记失败、磁盘不动]")
    cos, root = setup({"latest.json": LATEST})
    check("不更新", su.check(root), [])
    check("磁盘没动", a_of(root), OLD_A)
    fail = su.take_failure(root)
    check("失败记下了、开机会报", bool(fail), True)
    check("失败记录里本机版本对", fail and fail["local"], 20260917000000)

    print("\n[bundle 哈希不对 → 记失败，全有或全无]")
    cos, root = setup(v2(a=b"tampered\n"))
    check("不更新", su.check(root), [])
    check("b.py 虽然在包里是对的也不落盘（全有或全无）", (root / "ark_relay/b.py").read_bytes(), b"b v1\n")
    fail = su.take_failure(root)
    check("失败记下了，带着本来要更新的文件", fail and sorted(fail["files"]), ["ark_relay/a.py", "ark_relay/b.py"])

    print("\n[没配 COS → 失败记录，不更新]")
    cos, root = setup(None)
    check("不更新", su.check(root), [])
    check("失败记下了", bool(su.take_failure(root)), True)

    print("\n[latest.json 和 manifest 版本对不上：不信 COS]")
    cos, root = setup({"latest.json": LATEST, "20260918020000/manifest.json":
                       json.dumps({"version": 20260918010000, "files": FILES_V2}).encode()})
    check("拒绝不一致清单", su.check(root), [])
    check("bundle 没有被请求", "20260918020000/bundle.zip" not in cos.got, True)

    print("\n[清单里已经没有的旧包文件夹：check 这一轮把它清掉]")
    cos, root = setup(v2())
    old = root / "ark_relay" / "old"
    (old / "__pycache__").mkdir(parents=True)
    (old / "__init__.py").write_bytes(b"OLD = 1\n")
    (old / "__pycache__" / "__init__.cpython-314.pyc").write_bytes(b"pyc")
    check("旧文件夹算进这一轮的改动", sorted(su.check(root)),
          ["ark_relay/a.py", "ark_relay/b.py", "ark_relay/old/"])
    check("旧文件夹连同里面的字节码整个没了", old.exists(), False)


def _part_selfupdate_doors():
    """selfupdate.py 的版本单调防降级、路径越界拦截、新源码创建与非源码拒创、以及全有或全无。"""
    from ark_relay.core.statestore import StateStore
    from ark_relay.features import selfupdate as su

    def serve(ver: int, files: dict, bodies: dict):
        _serve(su, _objs({"version": ver, "files": files}, bodies))

    def workdir(files, code_version=""):
        return _workdir(StateStore, files, code_version)

    ver = lambda root: StateStore(root / "state").get("versions", "code")  # noqa: E731
    old = b"print('old')\n"
    body = b"print('new')\n"
    sha = su._sha1(body)

    print("\n[比本机旧的清单必须拒绝（2026-08-21 静默降级就是这一格）；_manifest_version：读不出来算 0]")
    for label, got, want in (
            ("没有版本号的旧清单也要拦（remote=0，本机有版本）", su._is_downgrade(0, 20260821110000), True),
            ("确实更旧", su._is_downgrade(20260820, 20260821), True),
            ("一样新就不算降级", su._is_downgrade(20260821, 20260821), False),
            ("更新的当然放行", su._is_downgrade(20260822, 20260821), False),
            ("本机没有版本号时不拦（全新机器要能装上）", su._is_downgrade(0, 0), False),
            ("本机没有版本号、清单有", su._is_downgrade(20260821, 0), False),
            ("正常", su._manifest_version({"version": 20260821}), 20260821),
            ("字符串数字也认", su._manifest_version({"version": "20260821"}), 20260821),
            ("没有这个字段", su._manifest_version({}), 0),
            ("不是数字", su._manifest_version({"version": "v2"}), 0)):
        check(label, got, want)

    print("\n[清单更旧：整轮拒绝，磁盘上一个字节都不动]")
    root = workdir({"a.py": old}, code_version=20260908090000)
    serve(20260821110000, {"a.py": sha}, {"a.py": body})
    check("不更新", su.check(root), [])
    check("文件原封不动", (root / "a.py").read_bytes(), old)
    check("本机版本号没被改回去", ver(root), "20260908090000")

    print("\n[一切正常：文件落盘、版本号记下、留下给下一个进程播报的记号]")
    root = workdir({"a.py": old}, code_version=20260821110000)
    serve(20260908090000, {"a.py": sha}, {"a.py": body})
    check("更新了 a.py", su.check(root), ["a.py"])
    check("内容是新的", (root / "a.py").read_bytes(), body)
    check("版本号记下了", ver(root), "20260908090000")
    note = su.take_announcement(root)
    check("留了播报记号", note and note["files"], ["a.py"])

    print("\n[两个文件只取到一个：两个都不许写——半个更新比不更新更危险]")
    root = workdir({"a.py": old, "b.py": old}, code_version=20260821110000)
    serve(20260908090000, {"a.py": sha, "b.py": su._sha1(b"print('b new')\n")}, {"a.py": body})
    check("整轮放弃", su.check(root), [])
    check("取到的那个也不许落盘", (root / "a.py").read_bytes(), old)
    check("另一个当然也没动", (root / "b.py").read_bytes(), old)
    check("失败报告列出了这一轮本来要改的两个文件",
          sorted((su.take_failure(root) or {}).get("files") or []), ["a.py", "b.py"])

    print("\n[本机已经是新的：清掉旧失败报告并记版本号]")
    root = workdir({"a.py": body}, code_version=20260821110000)
    su._record_failure(root, "上一轮没成", 1, 2, ["a.py"])
    serve(20260908090000, {"a.py": sha}, {"a.py": body})
    check("没有文件要改", su.check(root), [])
    check("旧的失败报告清掉了", su.take_failure(root), None)
    check("版本号照样记", ver(root), "20260908090000")

    print("\n[越界路径拦截]")
    root = tmpdir()
    for bad in ("../evil.py", "a/../../evil.py", "/etc/passwd", "\\windows\\system32\\x"):
        check(f"拦下 {bad}", su._safe_target(root, bad), None)
    check("正常路径落在 root 里面",
          su._safe_target(root, "ark_relay/core/engine.py"),
          (root / "ark_relay" / "core" / "engine.py").resolve())

    root = workdir({"a.py": old}, code_version=20260821110000)
    serve(20260908090000, {"../evil.py": sha, "a.py": sha}, {"a.py": body, "../evil.py": body})
    check("正常那个还是更新了", su.check(root), ["a.py"])
    check("root 外面什么都没写出来", (root.parent / "evil.py").exists(), False)

    print("\n[新源码文件一起创建；非源码新文件整轮放弃]")
    root = workdir({"a.py": body}, code_version=20260821110000)
    serve(20260908090000, {"a.py": sha, "brand_new.py": sha, "pkg/deep.py": sha},
          {"brand_new.py": body, "pkg/deep.py": body})
    check("新文件算进这一轮", su.check(root), ["brand_new.py", "pkg/deep.py"])
    check("新文件造出来了，内容对哈希", (root / "brand_new.py").read_bytes(), body)
    check("新目录也建了", (root / "pkg" / "deep.py").read_bytes(), body)

    root = workdir({"a.py": old}, code_version=20260821110000)
    serve(20260908090000, {"a.py": sha, "tool.exe": sha}, {"a.py": body, "tool.exe": body})
    check("整轮放弃", su.check(root), [])
    check("a.py 也没动", (root / "a.py").read_bytes(), old)
    check("没有造出 exe", (root / "tool.exe").exists(), False)

    print("\n[_wanted_files & _stage_files 非源码拒绝]")
    root = workdir({"same.py": body, "diff.py": old})
    for label, files, want in (("哈希一样的不算", {"same.py": sha}, []),
                               ("哈希不一样的才算", {"diff.py": sha, "same.py": sha}, ["diff.py"]),
                               ("本机没有的源码文件算", {"nope.py": sha}, ["nope.py"]),
                               ("本机没有的非源码文件不算", {"nope.exe": sha}, [])):
        check(label, su._wanted_files(root, files), want)

    root = workdir({"old.py": b"x = 1\n"})
    got, _wanted = su._stage_files(root, {"old.py": su._sha1(b"x = 2\n"), "a_tool.exe": su._sha1(b"y = 1\n")}, 7, 6, None)
    check("有非源码新文件时整轮放弃", got, None)
    check("一个字节都没落盘", (root / "old.py").read_bytes(), b"x = 1\n")
    check("那个文件也没被创建", (root / "a_tool.exe").exists(), False)
    reason = (su.take_failure(root) or {}).get("reason", "")
    check("留了话说清要人工部署", "部署脚本" in reason, True)
    check("话里点名了是哪个文件", "a_tool.exe" in reason, True)


def _part_selfupdate_exit():
    """A self-update restart must stop the old process before the boot stages run."""
    import ast
    import types

    from _fakes import Log as _Log, _stub_win32

    _stub_win32("win32serviceutil", "win32service", "win32event", "win32api",
                "win32con", "win32file", "servicemanager", "win32process",
                "win32security", "win32ts", "win32profile", "wmi", "pythoncom",
                "win32com", "win32com.client")
    import boot_stages
    import pkg_layout
    from ark_relay.features import preupdate, selfupdate

    print("自更新拉到新代码：返回 True，让 service.py 立刻退出")
    restarted = []
    selfupdate.check = lambda here: ["ark_relay/features/report.py"]
    pkg_layout.app_root = lambda here: Path("/fake/app")
    pkg_layout.restart_soon = lambda app: restarted.append(app)
    check("有更新时返回", boot_stages._stage_selfupdate(_Log()), True)
    check("起了重启器", len(restarted), 1)
    selfupdate.check = lambda here: []
    check("没更新时返回", boot_stages._stage_selfupdate(_Log()), False)

    print("声明返回 bool 的函数里没有裸 return（None 会被当成 False）")
    bad = []
    for p in sorted(RELAY.rglob("*.py")):
        if "tests" in p.parts:
            continue
        for f in ast.walk(ast.parse(p.read_text(encoding="utf-8"))):
            if (isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and isinstance(f.returns, ast.Name) and f.returns.id == "bool"):
                bad += [f"{p.relative_to(RELAY)}:{n.lineno} {f.name}"
                        for n in ast.walk(f)
                        if isinstance(n, ast.Return) and n.value is None]
    check("裸 return", bad, [])

    print("服务正在停止：不做预更新，不起任何程序")
    asked = []
    boot_stages._stop_requested = lambda: True
    preupdate.wanted_today = lambda *a, **k: asked.append(1) or False
    boot_stages._stage_preupdate(types.SimpleNamespace(automas_dir=None), None, _Log())
    check("停止时连「今天要不要做」都不问", asked, [])

    print("清单-1108 A-07：今天只剩 MAA / MaaEnd 的队列：AUTO-MAS 的更新照查，OK-WW 不动")
    ran = []
    boot_stages._stop_requested = lambda: False
    boot_stages.await_backend = lambda log, why, cfg: (True, 0)
    boot_stages._once_more = lambda cfg, log, what, budget, problems, fn: ran.append(what) or None
    boot_stages._preupdate_okww = lambda *a: ran.append("OK-WW")
    preupdate.wanted_today = lambda d, now=None, kind="OK-WW": kind == "MAA"
    preupdate.should_run = lambda *a: True
    preupdate.mark_run = lambda *a, **k: ran.append("marked")
    boot_stages._stage_preupdate(types.SimpleNamespace(automas_dir=None, state_dir=None), None, _Log())
    check("AUTO-MAS 查了、OK-WW 没动、今天记为做过", ran, ["AUTO-MAS", "marked"])


def _part_c2_desktop_lock():
    """C2 专项验收：Global\\ArkRelayDesktopLock 跨线程与 Win32 跨进程排他锁。"""
    import threading

    from ark_relay.core import desktop as D

    print("[1. Global\\ArkRelayDesktopLock：跨线程严格串行、超时抛 TimeoutError、同线程可重入]")
    check("全局桌面排他锁名符合约定且无禁用词", D.DESKTOP_LOCK_NAME, r"Global\ArkRelayDesktopLock")

    events: list[str] = []
    entered_a = threading.Event()
    release_a = threading.Event()
    timeout_hit = [False]

    def worker_a():
        with D.acquire_desktop_lock(timeout=5.0):
            events.append("A_in")
            entered_a.set()
            with D.acquire_desktop_lock(timeout=0.1):      # 同线程重入不得死锁
                events.append("A_reenter")
            release_a.wait(timeout=2.0)
            events.append("A_out")

    def worker_b():
        entered_a.wait(timeout=2.0)
        with D.acquire_desktop_lock(timeout=5.0):
            events.extend(("B_in", "B_out"))

    def worker_c():         # 线程 A 持锁期间，另一个线程短超时必须立刻报 TimeoutError
        try:
            with D.acquire_desktop_lock(timeout=0.05):
                pass
        except TimeoutError:
            timeout_hit[0] = True

    ta, tb, tc = (threading.Thread(target=w) for w in (worker_a, worker_b, worker_c))
    ta.start()
    tb.start()
    entered_a.wait(timeout=2.0)
    tc.start()
    tc.join(timeout=2.0)
    release_a.set()
    ta.join(timeout=2.0)
    tb.join(timeout=2.0)
    check("短超时竞争线程触发 TimeoutError", timeout_hit[0], True)
    check("跨线程严格串行零重叠（A_out 早于 B_in）", events, ["A_in", "A_reenter", "A_out", "B_in", "B_out"])

    # 验证 Windows Win32 跨进程排他锁协议与 ERROR_ACCESS_DENIED / WAIT_ABANDONED 接管
    win_ops: list = []

    class _FakeKernel32:   # CreateMutexW refused (last_error 5 = ERROR_ACCESS_DENIED), the wait WAIT_ABANDONED
        last_error = 5
        def CreateMutexW(self, sec, initial, name): return win_ops.append(("Create", name)) or 0  # noqa: N802
        def OpenMutexW(self, access, inherit, name): return win_ops.append(("Open", name)) or 202  # noqa: N802
        def WaitForSingleObject(self, handle, ms): return win_ops.append(("Wait", handle, ms)) or D._WAIT_ABANDONED  # noqa: N802
        def ReleaseMutex(self, handle): return win_ops.append(("Release", handle)) or True  # noqa: N802
        def CloseHandle(self, handle): return win_ops.append(("Close", handle)) or True  # noqa: N802

    D._WIN_LOCK_BACKEND = _FakeKernel32()
    with D.acquire_desktop_lock(timeout=2.0):
        with D.acquire_desktop_lock(timeout=2.0):
            pass
    check("Windows 排他锁：ERROR_ACCESS_DENIED 自动 OpenMutexW、WAIT_ABANDONED 安全接管且仅加解锁一次",
          [(op[0], op[1]) for op in win_ops],
          [("Create", r"Global\ArkRelayDesktopLock"),
           ("Open", r"Global\ArkRelayDesktopLock"),
           ("Wait", 202),
           ("Release", 202),
           ("Close", 202)])


def _part_c2_uia():
    """C2 专项验收：uiautomation 控件树点击（严格防按钮子串误触、国产浏览器排除与 COM 异常隔离）。"""
    from types import SimpleNamespace

    from ark_relay.core import desktop as D
    from ark_relay.core import winproc

    print("\n[2. uiautomation 控件树点击：防按钮子串误点、国产浏览器排除与 COM 异常隔离]")
    invoked: list[str] = []
    clicked: list[tuple[str, bool]] = []

    class _Ctrl:
        def __init__(self, name, ctype, children=(), *, invoke=False, click=True,
                     pname="", pid=0, enabled=True, cname=""):
            self.Name, self.ControlTypeName, self._children = name, ctype, list(children)
            self._invoke, self._click, self.ProcessName, self.ProcessId = invoke, click, pname, pid
            self.IsEnabled, self.ClassName = enabled, cname
            self.BoundingRectangle = SimpleNamespace(width=lambda: 100, height=lambda: 30)

        def GetChildren(self):  # noqa: N802
            return list(self._children)

        def IsInvokePatternAvailable(self):  # noqa: N802
            return self._invoke

        def GetInvokePattern(self):  # noqa: N802
            return SimpleNamespace(Invoke=lambda: invoked.append(self.Name)) if self._invoke else None

        def Click(self, simulateMove=False):  # noqa: N802
            if not self._click:
                raise RuntimeError("no click")
            clicked.append((self.Name, simulateMove))

    class _BrokenWin(_Ctrl):
        def __getattribute__(self, item):
            if item == "ProcessId":
                raise RuntimeError("COM 窗口已关闭")
            return super().__getattribute__(item)

    win_games = _Ctrl("鹰角启动器", "WindowControl", pname="Games", pid=4101, children=[
        _Ctrl("版本更新公告", "TextControl", click=True),
        _Ctrl("查看开始游戏说明", "HyperlinkControl", invoke=True),
        _Ctrl("确认", "TextControl", invoke=True),
        _Ctrl("DirectX 11 启动", "ButtonControl", invoke=True),
        _Ctrl("开始游戏", "ButtonControl", invoke=True),
        _Ctrl("确认", "ButtonControl", invoke=False, click=True),
        _Ctrl("禁用按钮", "ButtonControl", invoke=True, enabled=False),
    ])
    win_other = _Ctrl("记事本", "WindowControl", pname="notepad", pid=4102, children=[
        _Ctrl("确认", "ButtonControl", invoke=True)])
    win_chrome_endfield = _Ctrl("明日方舟：终末地 Endfield 攻略 - 哔哩哔哩 - Google Chrome",
                                "WindowControl", pname="chrome", pid=4201,
                                children=[_Ctrl("确认", "ButtonControl", invoke=True)])
    win_edge_plain = _Ctrl("鹰角官网公告", "WindowControl", pid=4202,
                           children=[_Ctrl("确定", "ButtonControl", invoke=True)])
    win_firefox_title = _Ctrl("鹰角网络 — Mozilla Firefox", "WindowControl",
                              children=[_Ctrl("确定", "ButtonControl", invoke=True)])
    win_broken = _BrokenWin("正在关闭的窗口", "WindowControl")

    def uia_of(*wins):
        return type("_Uia", (), {"GetRootControl": staticmethod(
            lambda: _Ctrl("Desktop", "PaneControl", children=list(wins)))})

    _FakeUia = uia_of(win_broken, win_other, win_chrome_endfield, win_edge_plain, win_firefox_title, win_games)

    # 模拟真实 winproc：仅 Games.exe(4101)、chrome.exe(4201)、msedge.exe(4202) 在跑；Endfield.exe 未运行
    fake_procs = {
        "games.exe": [winproc.ProcInfo(4101, "Games.exe", "D:\\Games.exe", (), 1.0)],
        "chrome.exe": [winproc.ProcInfo(4201, "chrome.exe", "C:\\chrome.exe", (), 1.0)],
        "msedge.exe": [winproc.ProcInfo(4202, "msedge.exe", "C:\\msedge.exe", (), 1.0)],
    }

    def fake_find_by_name(names, **_kw):
        hit = [p for n in names for p in fake_procs.get(str(n).lower(), [])]
        return (winproc.ProcState.ALIVE, hit) if hit else (winproc.ProcState.GONE, [])

    winproc.find_by_name = fake_find_by_name
    winproc.snapshot = lambda: (winproc.ProcState.ALIVE, [p for plist in fake_procs.values() for p in plist])
    desk = D.Desktop(tmpdir("c2-uia-"))
    click = lambda word, focus: desk.click_uia(word, focus=focus, uia=_FakeUia)  # noqa: E731
    check("单窗口 COM 读 ProcessId 抛错不影响找到后续真 Games(PID 4101) 并点击「开始游戏」",
          (click("开始游戏", "Games"), invoked, clicked), (True, ["开始游戏"], []))
    check("两字短词「更新」严格整名相等，绝不误点「版本更新公告」", click("更新", "Games"), False)
    check("无 InvokePattern 的「确认」退回 Click(simulateMove=False) 命中 Games 窗口而非记事本或 Chrome",
          (click("确认", "Games"), invoked, clicked), (True, ["开始游戏"], [("确认", False)]))
    for label, word, focus in (
            ("硬伤 3 回归：Endfield 未运行时严格 fail-closed，绝不越窗点标题含 Endfield 的 Chrome", "确认", "Endfield"),
            ("找不到目标进程时拒绝点击其他窗口", "确认", "NoSuchApp"),
            ("仅允许 ButtonControl，绝不点 HyperlinkControl（即使子串或整名匹配）", "查看开始游戏", "Games"),
            ("不点禁用 ButtonControl", "禁用按钮", "Games")):
        check(label, click(word, focus), False)
    check("title: 匹配按浏览器 PID(msedge) 与标题后缀(Firefox)双排除，绝不点浏览器",
          (click("确定", "title:鹰角官网"), click("确定", "title:鹰角网络")), (False, False))

    # 中等隐患 1/2（按钮防子串误触 + 9 款国产浏览器排除）与 UNKNOWN fail-closed
    def ok_window(title="鹰角活动页", **kw):
        """A desktop with one window `title` holding an invokable 确定 button."""
        return uia_of(_Ctrl(title, "WindowControl", children=[_Ctrl("确定", "ButtonControl", invoke=True)], **kw))

    def clicked_in(cases, focus):
        return [name for name, uia in cases
                if desk.click_uia("确定", focus=focus(name) if callable(focus) else focus, uia=uia)]

    trap_uia = uia_of(_Ctrl("启动器", "WindowControl", pid=4101, children=[
        _Ctrl("开始游戏", "ButtonControl", invoke=True, enabled=False),
        _Ctrl("开始游戏说明", "ButtonControl", invoke=True),
        _Ctrl("取消更新游戏", "ButtonControl", invoke=True),
    ]))
    check("中等隐患 1：拒绝点击「开始游戏说明」与「取消更新游戏」",
          (desk.click_uia("开始游戏", focus="Games", uia=trap_uia),
           desk.click_uia("更新游戏", focus="Games", uia=trap_uia)),
          (False, False))

    prefix_uia = uia_of(_Ctrl("启动器", "WindowControl", pid=4101, children=[
        _Ctrl("立即更新游戏", "ButtonControl", invoke=True)]))
    invoked.clear()
    check("正向安全前缀「立即更新游戏」可命中「更新游戏」",
          (desk.click_uia("更新游戏", focus="Games", uia=prefix_uia), invoked),
          (True, ["立即更新游戏"]))

    # 中等隐患 2 / 三振重建回归：进程表 UNKNOWN 时，结构化窗口类、进程形态与严格标题后缀全覆盖且零误杀游戏标题
    winproc.find_by_name = lambda *_a, **_k: (winproc.ProcState.UNKNOWN, [])
    winproc.snapshot = lambda: (winproc.ProcState.UNKNOWN, [])
    cn_browser_titles = [f"鹰角网络 - {b}" for b in (
        "360安全浏览器 15.0", "360极速浏览器X", "QQ浏览器", "搜狗高速浏览器", "夸克", "百度浏览器", "2345加速浏览器",
        "UC浏览器", "猎豹浏览器", "傲游浏览器", "Maxthon", "世界之窗浏览器", "联想浏览器", "华为浏览器",
        "Cent Browser", "Google Chrome", "Microsoft Edge")] + ["鹰角网络 — Mozilla Firefox"]
    check("三振重建：18 款国内外浏览器在 title: 模式下 0 次误点",
          clicked_in([(t, ok_window(t, pid=777)) for t in cn_browser_titles], "title:鹰角网络"), [])
    # 结构化窗口类守卫：即便标题完全不含浏览器字样、进程表不可读，通用引擎窗类仍直接拦截
    check("结构化 OS 窗口类守卫拦截 Chromium/Gecko/Trident/TheWorld 窗类",
          clicked_in([(c, ok_window(cname=c)) for c in ("Chrome_WidgetWin_1", "Chrome_WidgetWin_0",
                                                        "MozillaWindowClass", "IEFrame", "TheWorld_MainFrame")],
                     "title:鹰角活动页"), [])
    # 结构化进程名守卫：常见国内外浏览器可执行名一律拦截
    check("结构化进程形态守卫拦截 13 类国内外浏览器进程名",
          clicked_in([(p, ok_window(pname=p)) for p in (
              "360se", "qqbrowser.exe", "sogouexplorer", "quark", "baidubrowser", "2345explorer", "ucbrowser",
              "liebao", "maxthon", "theworld", "lenovobrowser", "huaweibrowser", "centbrowser.exe")],
              "title:鹰角活动页"), [])
    # 零误杀校验：「终末地 - Edge of Dawn」「终末地 - Edge of Dawn 活动」「Browser 游戏中心」绝不误判为浏览器
    games = ["终末地 - Edge of Dawn", "终末地 - Edge of Dawn 活动", "Browser 游戏中心"]
    check("游戏/启动器标题（Edge of Dawn / Browser 游戏中心）不被误判为浏览器",
          clicked_in([(g, ok_window(g)) for g in games], lambda g: f"title:{g[:4]}"), games)
    check("进程表 UNKNOWN 时按进程名查找严格 fail-closed 不点击", click("开始游戏", "Games"), False)


def _part_c2_wakepy_and_taskshots():
    """C2 专项验收：display_wake.py wakepy 原生防息屏（退化回原周期兜底）+ task_shots.py 排他锁串行化。"""
    import threading
    from datetime import datetime, timedelta

    from ark_relay.core import desktop as D
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features import display_wake as dw, task_shots as ts

    print("[1. display_wake.py wakepy 原生防息屏 + 激活失败退回周期兜底]")
    mode_log: list[str] = []

    class _FakeMode:
        def __init__(self, active=True):
            self.active, self.active_method = active, ("SetThreadExecutionState" if active else None)

        def __enter__(self):
            return mode_log.append(f"enter:{self.active}") or self

        def __exit__(self, *a):
            return mode_log.append("exit") or False

    def setup(hms, active):
        """An app.log holding one launcher hand-off at 09:`hms`, a Waker, and a guard whose wakepy mode is (in)active."""
        log_f = tmpdir("c2-wake-") / "app.log"
        log_f.write_text(f"2026-11-29 09:{hms}.100 | INFO | MaaEnd 自动代理 | 启动方式为「启动器启动」\n", encoding="utf-8")
        return (log_f, dw.Waker(), dw.Tail(log_f, from_end=False),
                dw.KeepAwakeGuard(mode_factory=lambda: _FakeMode(active=active)), [0])

    log_f, waker, tail, guard, wakes = setup("00:00", True)
    t0 = datetime(2026, 11, 29, 9, 0, 0, tzinfo=SERVER_TZ)
    step = lambda s: dw.step(waker, tail, lambda: wakes.__setitem__(0, wakes[0] + 1) or True,  # noqa: E731
                             t0 + timedelta(seconds=s), guard=guard)
    check("进窗口首次触发：激活 wakepy 并做 1 次物理亮屏", (step(1), guard.active, wakes[0]), (True, True, 1))
    check("窗口内 65s/130s 后 wakepy 持续生效，不再冷启 pwsh（wakes 保持 1）",
          (step(65), step(130), wakes[0]), (False, False, 1))
    with log_f.open("a", encoding="utf-8") as fh:
        fh.write("2026-11-29 09:02:30.000 | INFO | MaaEnd 自动代理 | 运行脚本任务: MaaEnd.exe\n")
    check("游戏拉起后立即释放 wakepy 锁", (step(151), guard.active, mode_log), (False, False, ["enter:True", "exit"]))

    # wakepy 未激活时无缝退回每 60s 周期叫醒兜底
    _log_f, waker, tail, guard, wakes = setup("10:00", False)
    t0 = datetime(2026, 11, 29, 9, 10, 0, tzinfo=SERVER_TZ)
    step(1)
    step(65)
    check("wakepy 未激活时无缝退回每 60s 周期叫醒兜底（wakes == 2）", (guard.active, wakes[0]), (False, 2))

    print("\n[2. task_shots.py 持全局桌面排他锁串行化截图]")
    shot_order: list[str] = []
    hold_ev = threading.Event()
    go_ev = threading.Event()

    def hold_desktop():
        with D.acquire_desktop_lock(timeout=5.0):
            shot_order.append("desk_start")
            hold_ev.set()
            go_ev.wait(timeout=2.0)
            shot_order.append("desk_end")

    s_dir = tmpdir("c2-shots-")
    shooter = ts.Shooter(s_dir, shot=lambda d, n: shot_order.append(f"shot:{n}") or (d / f"{n}.png"))
    shooter.queue.put((s_dir, "after_task"))
    th_d = threading.Thread(target=hold_desktop)
    th_s = threading.Thread(target=shooter.drain)
    th_d.start()
    hold_ev.wait(timeout=2.0)
    th_s.start()
    time.sleep(0.05)
    go_ev.set()
    th_d.join(timeout=2.0)
    th_s.join(timeout=2.0)
    check("task_shots 等待全局桌面排他锁释放后才执行截图",
          shot_order, ["desk_start", "desk_end", "shot:after_task"])


if __name__ == "__main__":
    sys.exit(run_parts([_part_desktop_focus, _part_desktop_kill, _part_desktop_no_window, _part_desktop_screenshot,
                        _part_desktop_workfiles, _part_spawn_direct, _part_display_wake, _part_selfupdate_atomic_sha256,
                        _part_selfupdate_cos, _part_selfupdate_doors, _part_selfupdate_exit, _part_c2_desktop_lock,
                        _part_c2_uia, _part_c2_wakepy_and_taskshots]))
