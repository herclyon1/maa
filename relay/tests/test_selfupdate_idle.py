"""在线空闲自更新（selfupdate_idle）、新版起不来时 launch.py 自动退回、清单 requires 对不上不自更新。"""
from __future__ import annotations

# ruff: noqa: E402, PLC0415
import hashlib, json, logging, sys
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _parts import check, run_parts, tmpdir

RELAY = Path(__file__).resolve().parents[1]
ROOT = RELAY.parent
sys.path.insert(0, str(RELAY))
sys.path.insert(0, str(ROOT / "packaging"))

from ark_relay.core.config import SERVER_TZ
from ark_relay.core.statestore import StateStore
from ark_relay.features import busy, errwatch, hardlock, modes, selfupdate, selfupdate_idle as si, shutdown
from ark_relay.core import plan

NOW = datetime(2026, 12, 8, 14, 0, tzinfo=SERVER_TZ)


class _Logs(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.records = []

    def emit(self, record):
        self.records.append(record)

    def at(self, level):
        return [r.getMessage() for r in self.records if r.levelno == level]


def _eng(sd, **kw):
    return SimpleNamespace(cfg=SimpleNamespace(state_dir=sd, automas_dir=None), _scripts_running=lambda: False,
                           _shutdown_issued=False, state=SimpleNamespace(store=StateStore(sd)), **kw)


def _quiet(**over):
    """why_not_now 用到的每个判断都按「闲」打桩；over 改其中一个。"""
    base = {"reasons": lambda *a, **k: [], "going_down": lambda: False, "active": lambda sd: False,
            "debug_active": lambda sd, now=None: False, "before_power_cut": lambda now: False,
            "schedule": lambda d: []}
    base.update(over)
    return [mock.patch.object(busy, "reasons", base["reasons"]), mock.patch.object(errwatch, "going_down", base["going_down"]),
            mock.patch.object(hardlock, "active", base["active"]), mock.patch.object(modes, "debug_active", base["debug_active"]),
            mock.patch.object(hardlock, "before_power_cut", base["before_power_cut"]),
            mock.patch.object(plan, "schedule", base["schedule"])]


def _with(patches, fn):
    for p in patches:
        p.start()
    try:
        return fn()
    finally:
        for p in reversed(patches):
            p.stop()


def _part_gate_reasons():
    """闲不闲：busy 的原因、关机倒计时、中继在停、硬锁 / 调试、断电前、离下一个队列不到 30 分钟。"""
    sd = tmpdir()
    eng = _eng(sd)
    check("全闲 → 可以换", _with(_quiet(), lambda: si.why_not_now(eng, NOW)), "")
    check("busy 有原因 → 用 busy 的头一条",
          _with(_quiet(reasons=lambda *a, **k: ["调度程序有任务在跑", "正在刷声骸"]), lambda: si.why_not_now(eng, NOW)),
          "调度程序有任务在跑")
    seen = {}
    _with(_quiet(reasons=lambda sd, now, **k: seen.update(k) or []), lambda: si.why_not_now(eng, NOW))
    check("busy 带上留机锁一起问", (seen.get("holds"), seen.get("scripts_running") is eng._scripts_running), (True, True))
    counting = SimpleNamespace(**{**vars(eng), "_shutdown_issued": True})
    check("关机倒计时在走", _with(_quiet(), lambda: si.why_not_now(counting, NOW)), "关机倒计时在走")
    check("中继在停", _with(_quiet(going_down=lambda: True), lambda: si.why_not_now(eng, NOW)), "中继正在停")
    check("硬锁", _with(_quiet(active=lambda sd: True), lambda: si.why_not_now(eng, NOW)), "硬锁或调试模式开着")
    check("调试模式", _with(_quiet(debug_active=lambda sd, now=None: True), lambda: si.why_not_now(eng, NOW)), "硬锁或调试模式开着")
    check("断电前", _with(_quiet(before_power_cut=lambda now: True), lambda: si.why_not_now(eng, NOW)), "快到断电时刻")
    q = [{"name": "早班", "times": ["14:20"], "items": ["MAA"]}]
    check("20 分钟后有队列", _with(_quiet(schedule=lambda d: q), lambda: si.why_not_now(eng, NOW)), "早班 14:20 就要跑")
    check("40 分钟后有队列不挡", _with(_quiet(schedule=lambda d: [{**q[0], "times": ["14:40"]}]), lambda: si.why_not_now(eng, NOW)), "")
    late = NOW.replace(hour=23, minute=50)
    check("跨零点：00:10 的队列也算", _with(_quiet(schedule=lambda d: [{**q[0], "times": ["00:10"]}]), lambda: si.why_not_now(eng, late)),
          "早班 00:10 就要跑")
    q_off = [{"name": "早班", "times": ["14:20"], "items": ["MAA"], "days": {"14:20": ["周日"]}}]
    check("那一班今天不跑不挡", _with(_quiet(schedule=lambda d: q_off), lambda: si.why_not_now(eng, NOW)), "")


def _part_edge_only():
    """只在「从忙变闲」那一下问 COS；进程起来后第一次闲着算一下；忙时不问；判不出按忙、只报一次。"""
    sd = tmpdir()
    asked = []
    eng = _eng(sd, _apply_update=lambda: asked.append(1) or False)
    state = {"busy": []}
    si._was_busy[0] = True
    si._deferred.clear()

    def tick():
        return _with(_quiet(reasons=lambda *a, **k: list(state["busy"])), lambda: si.maybe(eng, NOW))

    got = [tick(), tick()]
    check("刚起来第一次闲：问一次；接着闲：不再问", (got, len(asked)), ([False, False], 1))
    state["busy"] = ["调度程序有任务在跑"]
    tick(); tick()
    check("忙的时候不问", len(asked), 1)
    state["busy"] = []
    tick()
    check("忙完变闲那一下再问", len(asked), 2)
    eng._apply_update = lambda: True
    state["busy"] = ["x"]; tick(); state["busy"] = []
    check("换上了新版 → True（主循环该退）", tick(), True)
    del eng._apply_update
    state["busy"] = ["x"]; tick(); state["busy"] = []
    check("没装 _apply_update（非安装版）→ 不换", tick(), False)

    logs = _Logs(); si.log.addHandler(logs)
    try:
        def boom(*a, **k):
            raise RuntimeError("AUTO-MAS 问不通")
        si._was_busy[0] = False
        eng._apply_update = lambda: asked.append(1) or False
        n = len(asked)
        r = [_with(_quiet(reasons=boom), lambda: si.maybe(eng, NOW)) for _ in range(3)]
        check("判不出：按忙、不问、只报头一次", (r, len(asked) - n, len(logs.at(logging.WARNING))), ([False] * 3, 0, 1))
        check("判不出之后变闲那一下照样问", (tick(), len(asked) - n), (False, 1))
    finally:
        si.log.removeHandler(logs)


def _part_deferred_stages():
    """再起来时赶上在忙挪后的开机步骤：闲下来那一下按挪进来的顺序补做，一步出错不挡后面；忙时不做。"""
    sd = tmpdir()
    eng = _eng(sd)
    ran = []
    si._was_busy[0] = True
    si._deferred.clear()
    si.defer("OK-WW 补丁", lambda: ran.append("okww"))
    si.defer("开机关卡门", lambda: (_ for _ in ()).throw(RuntimeError("关卡门炸了")))
    si.defer("预更新", lambda: ran.append("preupdate"))
    _with(_quiet(reasons=lambda *a, **k: ["调度程序有任务在跑"]), lambda: si.maybe(eng, NOW))
    check("忙：一步都不做", (ran, len(si._deferred)), ([], 3))
    _with(_quiet(), lambda: si.maybe(eng, NOW))
    check("闲：照顺序补做，出错那步不挡后面，做完清空", (ran, len(si._deferred)), (["okww", "preupdate"], 0))


def _part_restart_reason():
    """note_restart 写换版原因；mark_ready：换上的新版起到主循环记 ready；退回来的旧版报一声（只一次）。"""
    sd = tmpdir()
    si.note_restart(sd, "20261207000001", "20261208000002")
    r = json.loads((sd / si.REASON).read_text(encoding="utf-8"))
    check("note_restart", (r["why"], r["from"], r["to"], r["starts"], r["ready"]),
          ("selfupdate", "20261207000001", "20261208000002", 0, False))
    logs = _Logs(); si.log.addHandler(logs)
    try:
        si.mark_ready(sd, "20261207000001")
        check("跑的不是新版（还没换过去）→ 不记", json.loads((sd / si.REASON).read_text())["ready"], False)
        si.mark_ready(sd, "20261208000002")
        check("新版起到主循环 → ready", json.loads((sd / si.REASON).read_text())["ready"], True)
        (sd / si.REASON).write_text(json.dumps({"why": "rolled_back", "from": "1", "to": "2", "starts": 3}), encoding="utf-8")
        si.mark_ready(sd, "1"); si.mark_ready(sd, "1")
        warn = logs.at(logging.WARNING)
        check("退回来的旧版起来报一声（WARNING 进群），只报一次", (len(warn), "已自动退回 1" in warn[0]), (1, True))
        (sd / si.REASON).write_text("{坏的", encoding="utf-8")
        si.mark_ready(sd, "1")
        check("读不了就删", (sd / si.REASON).exists(), False)
        si.mark_ready(None, "1")
        check("没有状态目录不出错", True, True)
    finally:
        si.log.removeHandler(logs)


def _part_started_before():
    """同一次开机里中继起来过没有：开机时刻差 BOOT_SLACK_S 以内算同一次；读不出开机时刻按头一回。"""
    sd = tmpdir()
    eng = _eng(sd)
    boot = NOW - timedelta(hours=3)
    with mock.patch.object(shutdown, "_boot_time", lambda e, now=None: boot):
        first = si.started_before(eng, NOW)
    with mock.patch.object(shutdown, "_boot_time", lambda e, now=None: boot + timedelta(seconds=40)):
        again = si.started_before(eng, NOW)
    with mock.patch.object(shutdown, "_boot_time", lambda e, now=None: boot + timedelta(hours=10)):
        new_boot = si.started_before(eng, NOW)
    with mock.patch.object(shutdown, "_boot_time", lambda e, now=None: None):
        unknown = si.started_before(eng, NOW)
    with mock.patch.object(shutdown, "_boot_time", lambda e, now=None: boot):
        no_store = si.started_before(SimpleNamespace(), NOW)
    check("头一回 / 同一次再起来 / 新开机 / 读不出开机时刻 / 状态库用不了",
          (first, again, new_boot, unknown, no_store), (False, True, False, False, False))


def _app(*names):
    """临时安装目录：versions/<name>/app_main.py、共享的 state（launch.py 从 <cur>/state 读）。"""
    app = tmpdir()
    shared = app / "data-state"
    shared.mkdir()
    for n in names:
        d = app / "versions" / n
        d.mkdir(parents=True)
        (d / "app_main.py").write_text("", encoding="utf-8")
        (d / "state").symlink_to(shared, target_is_directory=True)
    (app / "current.txt").write_text(names[-1] + "\n", encoding="ascii")
    return app, shared


def _part_launch_rollback():
    """launch.py：自更新换上的新版连着 MAX_STARTS 次没起到主循环，第三次起退回原来那版、给坏版记回滚下限。"""
    import launch
    old, new = "20261207000001", "20261208000002"
    app, shared = _app(old, new)
    si.note_restart(shared, old, new)
    cur = app / "versions" / new
    with mock.patch.object(launch, "APP", app):
        got = [launch.after_selfupdate(cur, running=lambda: False).name for _ in range(launch.MAX_STARTS)]
        r = json.loads((shared / si.REASON).read_text())
        check("前 MAX_STARTS 次照起新版、记次数", (got, r["starts"], r["why"]), ([new] * launch.MAX_STARTS, launch.MAX_STARTS, "selfupdate"))
        check("中继已在跑（互斥量在）不算一次", (launch.after_selfupdate(cur, running=lambda: True).name,
              json.loads((shared / si.REASON).read_text())["starts"]), (new, launch.MAX_STARTS))
        back = launch.after_selfupdate(cur, running=lambda: False)
        r = json.loads((shared / si.REASON).read_text())
        check("再起一次：退回原来那版", (back.name, (app / "current.txt").read_text().strip(), r["why"], r["starts"]),
              (old, old, "rolled_back", launch.MAX_STARTS + 1))
        check("坏版记了回滚下限（自更新的 _rollback_floor 读得到）",
              selfupdate._rollback_floor(app / "versions" / old), int(new))
        check("退回后再起不再数", launch.after_selfupdate(app / "versions" / old, running=lambda: False).name, old)

    app, shared = _app(old, new)
    (shared / "rolled-back-from.txt").write_text("20261209000000\n", encoding="ascii")
    (shared / si.REASON).write_text(json.dumps({"why": "selfupdate", "from": old, "to": new, "starts": launch.MAX_STARTS}), encoding="utf-8")
    with mock.patch.object(launch, "APP", app):
        launch.after_selfupdate(app / "versions" / new, running=lambda: False)
    check("回滚下限只升不降", (shared / "rolled-back-from.txt").read_text().strip(), "20261209000000")

    for label, reason, want in (
            ("已 ready", {"why": "selfupdate", "from": old, "to": new, "starts": 5, "ready": True}, new),
            ("跑的不是换上的那版（部署换了别的）", {"why": "selfupdate", "from": old, "to": "999", "starts": 5}, new),
            ("原来那版已经没了", {"why": "selfupdate", "from": "123", "to": new, "starts": 5}, new)):
        app, shared = _app(old, new)
        (shared / si.REASON).write_text(json.dumps(reason), encoding="utf-8")
        with mock.patch.object(launch, "APP", app):
            got = launch.after_selfupdate(app / "versions" / new, running=lambda: False).name
        check(f"不退回：{label}", (got, (app / "current.txt").read_text().strip()), (want, new))
    app, _shared = _app(old, new)
    with mock.patch.object(launch, "APP", app):
        check("没有原因文件照常起", launch.after_selfupdate(app / "versions" / new, running=lambda: False).name, new)


def _part_requires_gap():
    """清单 requires：Python、依赖包、版本目录外的文件对不上就不自更新，记失败等 Mac 整套部署。"""
    import importlib.metadata, platform
    py, have = platform.python_version(), importlib.metadata.version("psutil")
    app, _ = _app("1")
    root = app / "versions" / "1"
    (app / "launch.py").write_text("NEW\n", encoding="utf-8")
    sha = hashlib.sha1(b"NEW\n").hexdigest()
    ok = {"python": py, "packages": {"psutil": have}, "appfiles": {"launch.py": sha}}
    check("全对上", selfupdate._requires_gap(root, {"requires": ok}), [])
    check("旧清单没有 requires", selfupdate._requires_gap(root, {}), [])
    gaps = selfupdate._requires_gap(root, {"requires": {"python": "9.9.9", "packages": {"psutil": "0.0.1", "no-such-pkg-x": "1"},
                                                        "appfiles": {"launch.py": "0" * 40, "switch.py": sha}}})
    check("每样对不上都列出来", gaps, [f"Python {py} → 9.9.9", f"psutil {have} → 0.0.1", "no-such-pkg-x 没装 → 1",
                                     "launch.py 不是这一版要的", "switch.py 不是这一版要的"])
    check("不是安装版不查版本目录外的文件", selfupdate._requires_gap(tmpdir(), {"requires": {"appfiles": {"launch.py": "0"}}}), [])

    sys.path.insert(0, str(ROOT / "scripts" / "mac" / "lib"))
    import pkg_appfiles
    m = json.loads((RELAY / "manifest.json").read_text(encoding="utf-8"))
    check("manifest.json 的 requires 就是部署脚本的 Python / 依赖 / 版本外文件",
          (m["requires"]["python"], m["requires"]["packages"], sorted(m["requires"]["appfiles"])),
          (pkg_appfiles.py_version((ROOT / "packaging" / "build.py").read_text(encoding="utf-8")),
           pkg_appfiles.pins_of_repo()[0], sorted(pkg_appfiles.app_files())))

    # check() 走到「有新版」就先问 requires：对不上不下载、记失败
    on_cos = {selfupdate.COS_LATEST: json.dumps({"version": 5}).encode(),
              f"5/{selfupdate.MANIFEST}": json.dumps({"version": 5, "files": {}, "requires": {"python": "9.9.9"}}).encode()}
    root = tmpdir(); (root / "state").mkdir()
    staged = []
    with mock.patch.multiple(selfupdate, _cos=lambda: object(), _cos_get=lambda _c, key, timeout=20: on_cos.get(key),
                             _stage_files=lambda *a, **k: staged.append(1) or (None, None)):
        got = selfupdate.check(root)
    fail = selfupdate.take_failure(root) or {}
    check("check：对不上不更新、不下载、记失败", (got, staged, "Mac 整套部署" in fail.get("reason", ""), fail.get("remote")),
          ([], [], True, 5))


_WIN32 = ("win32serviceutil", "win32service", "win32event", "win32api", "win32con", "win32file", "servicemanager",
          "win32process", "win32security", "win32ts", "win32profile", "wmi", "pythoncom")
_BOOT = ("flush_copies", "patch_okww", "automas_jobfix", "backfill_manual_stops", "announce_update", "evidence_sources",
         "inbox_and_phone", "stagegate", "endfield_start", "selfcheck", "preupdate", "reenable_maaend", "collect_watch",
         "display_wake", "maa_start_watch", "gameupdate", "annihilation")
_TOUCH = ["patch_okww", "stagegate", "endfield_start", "preupdate"]


def _part_boot_wiring():
    """app_main：同一次开机再起来、赶上在忙，4 个动 AUTO-MAS 的开机步骤挪到闲下来（其它照做）；头一回起来、
    或再起来时闲着都照做；硬锁一步不做也不挪；起到主循环前记 ready；安装版才挂 _apply_update。"""
    from _fakes import _stub_win32
    _stub_win32(*_WIN32)
    import threading, types
    import app_main, boot_stages, pkg_layout
    from ark_relay.features import automas_keeper

    def boot(again, why, locked=False, packaged=False):
        ran, sd = [], tmpdir()
        si._deferred.clear()
        si.note_restart(sd, "old", app_main.HERE.name)
        svc = app_main.AppHost.__new__(app_main.AppHost)
        svc._stop_asked, svc._locked = threading.Event(), locked
        eng = types.SimpleNamespace()

        def step(name):
            return lambda *a, **k: ran.append(name) or ((None, None, None) if name == "inbox_and_phone" else None)
        patches = [mock.patch.object(boot_stages, f"_stage_{n}", step(n)) for n in _BOOT] + [
            mock.patch.object(automas_keeper, "_loop", lambda *a, **k: ran.append("loop")),
            mock.patch.object(si, "started_before", lambda e, now=None: again),
            mock.patch.object(si, "why_not_now", lambda e, now=None: why),
            mock.patch.object(pkg_layout, "app_root", lambda h: Path("/app") if packaged else None)]
        _with(patches, lambda: svc._main_after_selfupdate(types.SimpleNamespace(state_dir=sd), eng, None, logging.getLogger("ark.test")))
        ready = json.loads((sd / si.REASON).read_text())["ready"]
        return ran, [n for n, _ in si._deferred], ready, callable(getattr(eng, "_apply_update", None))

    every = list(_BOOT) + ["loop"]
    rest = [n for n in every if n not in _TOUCH]
    ran, deferred, ready, hooked = boot(True, "调度程序有任务在跑")
    check("再起来 + 在忙：4 步挪后，其它照做，照样进主循环、记 ready",
          (ran, deferred, ready, hooked), (rest, ["OK-WW 补丁", "开机关卡门", "终末地开游戏方式", "预更新"], True, False))
    check("再起来 + 闲着：全照做", boot(True, "")[:2], (every, []))
    check("头一回起来：不问忙闲全照做", boot(False, "调度程序有任务在跑")[:2], (every, []))
    ran, deferred, _r, _h = boot(True, "x", locked=True)
    check("硬锁：4 步不做也不挪（别的硬锁步骤照旧不做）", (ran, deferred),
          ([n for n in rest if n not in ("automas_jobfix", "reenable_maaend", "gameupdate", "annihilation")], []))
    check("安装版挂上 _apply_update", boot(False, "", packaged=True)[3], True)
    si._deferred.clear()


def _part_loop_exits_after_update():
    """主循环：tick 之后 maybe 说换上了新版，就收尾退出（不等停止信号）。"""
    from _fakes import _stub_win32
    _stub_win32(*_WIN32)
    import types
    from ark_relay.features import automas_keeper as ak
    order, said = [], iter([False, True])
    fake_evt = types.SimpleNamespace(WAIT_OBJECT_0=0, WaitForSingleObject=lambda h, ms: 258,
                                     WaitForMultipleObjects=lambda h, a, ms: 258)
    patches = [
        mock.patch.object(ak, "win32event", fake_evt),
        mock.patch.object(ak, "_AutomasKeeper", lambda *a: types.SimpleNamespace(
            proc_evt="p", handle=None, cap_wait=lambda w: w, stopping=lambda: order.append("keeper.stopping"), check=lambda *x: None)),
        mock.patch.object(ak, "_DayRoll", lambda *a: types.SimpleNamespace(cap_wait=lambda w: w, check=lambda: None)),
        mock.patch.object(ak, "_DirWatch", lambda *a: types.SimpleNamespace(
            handle=None, maybe_rebuild=lambda: None, cap_wait=lambda w: w,
            stopping=lambda: order.append("watch.stopping"), close=lambda: order.append("watch.close"))),
        mock.patch.object(si, "maybe", lambda eng, now=None: order.append("maybe") or next(said))]
    _with(patches, lambda: ak._loop(types.SimpleNamespace(stop_event="s"), types.SimpleNamespace(),
                                    types.SimpleNamespace(next_deadline=lambda: None, tick=lambda: order.append("tick")),
                                    None, types.SimpleNamespace(last_fetch_ok=True), lambda why: None, [False], logging.getLogger("ark.test")))
    check("每轮 tick 后问一次；换上了就收尾退出", order,
          ["tick", "maybe", "tick", "maybe", "keeper.stopping", "watch.stopping", "watch.close"])


if __name__ == "__main__":
    sys.exit(run_parts([_part_gate_reasons, _part_edge_only, _part_deferred_stages, _part_restart_reason,
                        _part_started_before, _part_launch_rollback, _part_requires_gap, _part_boot_wiring,
                        _part_loop_exits_after_update]))
