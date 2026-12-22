"""Queues, run plans, shift windows, stage gates, dispatch, runwatch, and missed runs."""
from __future__ import annotations

# ruff: noqa: PLC0415, E731
import contextlib
import copy
import datetime as _dt
import importlib.util
import inspect
import io
import json
import logging
import os
import runpy
import shutil
import sqlite3
import subprocess
import sys
import time
import types
import urllib.error
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

RELAY = Path(__file__).resolve().parents[1]
ROOT = RELAY.parent
sys.path.insert(0, str(RELAY / "tests"))
sys.path.insert(0, str(RELAY))
from _fakes import Grab, _NoSource, _Stub
from _parts import (
    check, copy_automas_yaml, dump_yaml, fx_dir, mas_queue, mas_script, require,
    run_parts, stagegate_fx, tmpdir, write_mas_yaml,
)

GUARD = ROOT / "scripts" / "windows" / "dispatch_guard.py"
ALL_DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
MORNING_UID, EVENING_UID = "cc32e55a-55d0-408d-980d-642e66d111ae", "6f09a385-b0ae-4ff6-9890-50339bdaddeb"
MAAEND_ITEM = "572b030a-6eb2-4122-954e-07b3010c8d88"
QUIET_ENV = dict(SERVERCHAN_KEY="", WECOM_CORPID="", WECOM_SECRET="", WECOM_BOT_URL="", ARK_PHONE_TOPIC="")
_FX_YAML: dict[str, Path] = {}

_without = lambda day: [d for d in ALL_DAYS if d != day]
_timeset = lambda doc, q: (ts := doc["data"][q]["TimeSet"])["data"][ts["order"][0]["uid"]]["Info"]


def _stub_pywin32():
    for n in ("win32serviceutil", "win32service", "win32event", "win32api", "win32con", "win32file",
              "servicemanager", "win32process", "win32security", "win32ts", "win32profile", "wmi", "pythoncom"):
        sys.modules.setdefault(n, _Stub(n))


class _Notes:
    def __init__(self): self.sent, self.fail = [], False
    def send(self, title, body, *, alert=False, daily=False, **_kw):
        if self.fail: return ["群机器人发送失败"]
        self.sent.append((title, body, alert)); return []
    def titles(self, part=""): return [t for t, _, _ in self.sent if part in t]


def _fast_yaml():
    from ark_relay.core import mastercfg
    real, memo = mastercfg.loads, {}
    mastercfg.loads = lambda text: copy.deepcopy(memo[text] if text in memo else memo.setdefault(text, real(text)))


def _relay_env(automas=None, **extra) -> Path:
    tmp = tmpdir()
    for sub in ("state", "history"): (tmp / sub).mkdir()
    os.environ.update(ARK_HISTORY_DIR=str(tmp / "history"), ARK_STATE_DIR=str(tmp / "state"),
                      ARK_AUTOMAS_DIR=str(automas or tmp / "AUTO-MAS"), **QUIET_ENV, **extra)
    return tmp


def _fixture_automas(dst=None) -> Path:
    if "base" not in _FX_YAML:
        _FX_YAML["base"] = copy_automas_yaml(fx_dir(Path(__file__), "fixtures") / "automas-config-2026-10-11")
    return copy_automas_yaml(_FX_YAML["base"], dst)


def _edit_yaml(path, fn) -> None:
    from ark_relay.core import mastercfg
    doc = mastercfg.read(path); fn(doc); Path(path).write_text(dump_yaml(doc), encoding="utf-8")


def _engine(notifier=None, state_dir=None, source=None, **attrs):
    from ark_relay.core.config import Config
    from ark_relay.core.engine import Engine
    from ark_relay.core.ledger import State
    cfg = Config()
    if state_dir is not None: cfg.state_dir = state_dir
    e = Engine(cfg, source=source, state=State(cfg.state_dir), notifier=_Notes() if notifier is None else notifier)
    for k, v in attrs.items(): setattr(e, k, v)
    return e


def _queue_backend(all_days, okww=True):
    class Backend:
        def __init__(self, extra=None, fail_get_after_update=0, fail_update=0, up=True):
            self.scripts = {"s-maa": {"Info": {"Name": "MAA"}}, "s-end": {"Info": {"Name": "MaaEnd"}}}
            self.queues = {"q1": {"Info": {"Name": "早班"}}}
            self.items = {"i1": {"Info": {"ScriptId": "s-maa"}, "Schedule": {"Days": list(all_days)}},
                          "i2": {"Info": {"ScriptId": "s-end"}, "Schedule": {"Days": list(all_days)}}}
            if okww:
                self.scripts["s-ww"] = {"Info": {"Name": "OK-WW"}}
                self.items["i3"] = {"Info": {"ScriptId": "s-ww"}, "Schedule": {"Days": list(all_days)}}
            self.items.update(extra or {})
            self.updates, self.up, self.calls, self.fail_get, self.fail_update = 0, up, [], fail_get_after_update, fail_update

        def __call__(self, path, body=None, timeout=20):
            self.calls.append(path)
            if not self.up: raise ConnectionRefusedError(61, "Connection refused")
            if path == "/api/queue/get": return {"data": self.queues}
            if path == "/api/scripts/get": return {"data": self.scripts}
            if path == "/api/queue/item/get":
                if self.fail_get and self.updates == self.fail_get: self.fail_get = 0; raise TimeoutError("timed out")
                return {"index": [{"uid": u} for u in self.items], "data": json.loads(json.dumps(self.items))}
            if path == "/api/queue/item/update":
                for sec, val in body["data"].items(): self.items[body["queueItemId"]].setdefault(sec, {}).update(val)
                self.updates += 1
                if self.fail_update and self.updates == self.fail_update: raise ConnectionResetError("reply lost")
                return {"status": "success"}
            raise AssertionError(path)

        days = lambda self, uid: self.items[uid]["Schedule"]["Days"]
    return Backend


def _skip_world(okww=True):
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features import commands, queues
    clock = type("Clock", (datetime,), {"at": None, "now": classmethod(lambda cls, tz=None: cls.at)})
    commands.datetime = queues.datetime = clock
    real, d0 = commands._mas, datetime(2026, 10, 12, 10, 0, tzinfo=SERVER_TZ)
    def run(be, fn, at=d0):
        commands._mas, clock.at = be, at
        try: return fn()
        finally: commands._mas = real
    return commands, queues, _queue_backend(ALL_DAYS, okww), run, d0


def _doc_editor(pristine, path):
    from ark_relay.core import mastercfg
    def edit(fn):
        doc = mastercfg.loads(pristine); fn(doc); path.write_text(dump_yaml(doc), encoding="utf-8")
    return edit


def _write_ledger(state, day, rows):
    state.ledger_path(day.strftime("%Y-%m-%d")).write_text(
        "\n".join(json.dumps({"run_id": f"r{i}", "script": s, "started": a.isoformat(), "finished": b.isoformat(), "ok": True})
                  for i, (s, a, b) in enumerate(rows)) + "\n", encoding="utf-8")


def _out(fn, *a, **k):
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf): got = fn(*a, **k)
    except SystemExit as e:
        got = ("exit", e.code)
    return got, buf.getvalue()


def _guard(fresh=False):
    sys.path.insert(0, str(GUARD.parent))
    if not fresh:
        import dispatch_guard
        return dispatch_guard
    spec = importlib.util.spec_from_file_location(f"dispatch_guard_{id(object())}", GUARD)
    mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod); return mod


def _part_stagegate():
    """Stage gate: check(), run_verdict (single/multi-user), step (pull on/off, weekdays), setters, and shutdown/missed hooks."""
    _stub_pywin32()
    from ark_relay.core import texts
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.core.engine import Engine
    from ark_relay.core.mastercfg import MOVED
    from ark_relay.features import commands, phone, shutdown
    from ark_relay.features import stagegate as sg
    _fast_yaml()
    fx = stagegate_fx(); os.environ.update(SERVERCHAN_KEY="")
    at = lambda d, hh, mm: datetime(2026, 10, d, hh, mm, tzinfo=SERVER_TZ)
    broken = lambda tx: (lambda d: ((d / "resource" / "tasks" / "Stages" / "ZZ.json").write_text(tx, encoding="utf-8"), d)[1])(fx.maa_dir(tmpdir()))

    # 1. sg.check() & run_verdict()
    m, a, nc = fx.maa_dir(tmpdir()), fx.maa_dir(tmpdir(), yw=fx.YW_AFTERNOON), fx.maa_dir(tmpdir())
    (nc / "cache" / "resource" / "tasks" / "tasks.json").unlink()
    v, why = sg.check("YW-4", m)
    Y, N, U = sg.YES, sg.NO, sg.UNKNOWN
    chk_cases = (("YW-4", a, Y), ("YW-6", m, Y), ("", m, Y), ("1-7", m, Y), ("9-3", m, N), ("H12-3", m, Y),
                 ("SSReopen-YW", a, Y), ("SSReopen-YW", m, N), ("SSReopen-OR", m, Y), ("SSReopen-ORX", m, N),
                 ("12-17-Hard", m, Y), ("12-17-hard", m, Y), ("12-17-Tough", m, N), ("5-3-Hard", m, N),
                 ("15-2-Hard", m, Y), ("15-2-Normal", m, N), ("15-2", m, Y), ("HotFix-1", m, Y),
                 ("Sami@Roguelike@Begin", m, Y), ("YW-9@SideStoryStage", m, U), ("１-7", m, N),
                 ("YW-4", None, U), ("YW-4", tmpdir(), U), ("YW-4", broken("{ not json"), U), ("YW-4", nc, N))
    sat9, uid, blk = at(10, 9, 0), "6a2c3a4e-0000-4000-8000-000000000001", {k: "-" for k in ("Stage", "Stage_1", "Stage_2", "Stage_3")}
    p_all = {"instances": [{"uid": uid, "type": "MaaPlanConfig"}], uid: {"Info": {"Name": "p", "Mode": "ALL"}, "ALL": dict(blk, Stage="YW-4")}}
    p_wk = {"instances": [{"uid": uid}], uid: {"Info": {"Name": "p", "Mode": "Weekly"}, "ALL": dict(blk, Stage="1-7"), "Saturday": dict(blk, Stage="YW-4")}}
    vd_cases = (({}, m, sat9, (N, "YW-4")), ({"fight": False}, m, sat9, Y), ({"stage": "*"}, m, sat9, Y), ({"stage": "-"}, m, sat9, Y),
                ({}, a, sat9, Y), ({"mode": uid, "plan": p_all}, m, sat9, (N, "YW-4")), ({"mode": uid, "plan": p_wk}, m, sat9, N),
                ({"mode": uid, "plan": p_wk}, m, at(9, 21, 30), Y), ({"mode": uid, "plan": p_wk}, m, at(10, 3, 30), U),
                ({"mode": uid, "plan": {"instances": []}}, m, sat9, U))
    check("sg.check & run_verdict", (
        (v, "YW-4" in why and "resource/tasks" in why), [sg.check(s, d)[0] for s, d, _ in chk_cases],
        [sg.run_verdict(fx.automas_dir(tmpdir(), **kw), d, nw)[:2 if isinstance(w, tuple) else 1] for kw, d, nw, w in vd_cases],
        sg.run_verdict(fx.automas_dir(tmpdir(), stage_1="1-7"), m, sat9)[0], sg.run_verdict(tmpdir(), m, sat9)[0],
        getattr(sg, "PULL_FROM_QUEUE", None)),
        ((N, True), [w for _, _, w in chk_cases], [w if isinstance(w, tuple) else (w,) for *_, w in vd_cases], U, U, False))

    # 2. sg.step pull-on & pull-off lifecycle
    skp, rst = [], []
    wld = lambda maa=None, **kw: types.SimpleNamespace(state_dir=tmpdir(), automas_dir=fx.automas_dir(tmpdir(), **kw), maa_dir=maa or fx.maa_dir(tmpdir()))
    mk_sk = lambda out, day="2026-10-10", qid=None: (lambda q, s: (out.append((q, s)), {"queue": q, "queueId": qid or ("Q-" + q), "script": s, "scriptId": "S-MAA", "position": 0, "day": day})[1])
    step = lambda c, n, nw, busy=False, skip=None, **kw: sg.step(c, n, nw, busy=lambda: busy, skipper=skip or mk_sk(skp), restorer=lambda r: (rst.append((r["queue"], r["script"])), True)[1], **kw)
    boot = {"lead_min": sg.BOOT_LEAD_MIN}

    sg.PULL_FROM_QUEUE = True
    cfg, n = wld(), _Notes()
    step(cfg, n, at(10, 8, 45)); pre = (list(skp), list(n.sent))
    for tm, nn in ((at(10, 8, 52), n), (at(10, 8, 53), n), (at(10, 8, 56), _Notes()), (at(10, 9, 3), n)): step(cfg, nn, tm)
    step(cfg, n, at(10, 9, 20), busy=True); r_mid = list(rst); step(cfg, n, at(10, 9, 41))
    sk_clr, tl = sg.skips(cfg.state_dir), sg.tech_report_line(cfg.state_dir, "2026-10-10")
    exc_ev0 = sg.excused(cfg.state_dir, "晚班", at(10, 21, 30))
    step(cfg, n, at(10, 21, 22))
    check("pull-on lifecycle", (
        pre, skp, [(t, a_) for t, _, a_ in n.sent], "YW-4" in n.sent[0][1] and "resource/tasks" in n.sent[0][1],
        sg.excused(cfg.state_dir, "早班", at(10, 9, 0)), exc_ev0, sg.settled_alone(cfg.state_dir, "早班", at(10, 9, 0)),
        r_mid, rst, sk_clr, sg.report_line(cfg.state_dir, "2026-10-10"), "早班" in tl and "YW-4" in tl,
        sg.settled_alone(cfg.state_dir, "晚班", at(10, 21, 30)), [q["name"] for q in sg.recent_pulled(cfg.state_dir, at(10, 21, 40))]),
        (([], []), [("早班", "MAA"), ("晚班", "MAA")], [(texts.stage_gate("早班"), True), (texts.stage_gate("晚班"), True)],
         True, True, False, False, [], [("早班", "MAA")], [], "", True, True, ["晚班"]))

    skp.clear(); rst.clear(); cfg, n = wld(), _Notes(); step(cfg, n, at(10, 8, 52))
    fx.set_yw(cfg.maa_dir, fx.YW_AFTERNOON); yw = cfg.maa_dir / "resource" / "tasks" / "Stages" / "YW.json"
    os.utime(yw, ns=(yw.stat().st_atime_ns, yw.stat().st_mtime_ns + 10**9)); step(cfg, n, at(10, 8, 55)); mid_r = (list(rst), len(n.sent))
    rst.clear(); cy = wld(); step(cy, _Notes(), at(10, 21, 22)); step(cy, _Notes(), at(11, 7, 0)); yst_r = list(rst)
    skp.clear(); noop_r = [(step(w, nn := _Notes(), at(10, 8, 52)), (list(skp), nn.sent))[1]
                           for w in (wld(maa=fx.maa_dir(tmpdir(), yw=fx.YW_AFTERNOON)), wld(maa=broken("{")), wld(fight=False))]
    cb, nb = wld(), _Notes(); step(cb, nb, at(10, 8, 46), **boot); step(cb, nb, at(10, 8, 52)); b_r1 = (list(skp), len(nb.sent))
    skp.clear(); cb2 = wld(stage="1-7"); step(cb2, _Notes(), at(10, 8, 46), **boot); fx.automas_dir(cb2.automas_dir, stage="YW-4"); step(cb2, _Notes(), at(10, 8, 52)); b_r2 = list(skp)
    skp.clear(); step(wld(), _Notes(), at(10, 9, 1), **boot); b_r3 = list(skp)
    err_r = []
    for fn, ph in ((lambda q, s: None, "本来就没有 MAA"), (lambda q, s: (_ for _ in ()).throw(RuntimeError("down")), "没能")):
        ce, ne = wld(), _Notes(); step(ce, ne, at(10, 8, 52), skip=fn); err_r.append((ne.titles(), ph in ne.sent[0][1], sg.skips(ce.state_dir)))
    sg.PULL_FROM_QUEUE = False; skp.clear(); co, no = wld(), _Notes()
    for tm, nn in ((at(10, 8, 52), no), (at(10, 8, 55), no), (at(10, 8, 57), _Notes()), (at(10, 21, 22), no)): step(co, nn, tm)
    co2, no2 = wld(), _Notes(); step(co2, no2, at(10, 8, 46), **boot); step(co2, no2, at(10, 8, 52))
    gr = Grab(); sg.log.addHandler(gr); cu, nu = wld(maa=broken("{")), _Notes()
    for tm, nn in ((at(10, 8, 46), nu), (at(10, 8, 51), nu), (at(10, 8, 55), _Notes()), (at(10, 21, 22), nu)): step(cu, nn, tm, **(boot if tm.minute == 46 else {}))
    sg.log.removeHandler(gr)
    check("step mid-fix / boot / pull-off / broken-warn", (
        mid_r, yst_r, noop_r, b_r1, b_r2, b_r3, err_r, skp, [(t, a_) for t, _, a_ in no.sent],
        "YW-4" in no.sent[0][1] and "MAA 照跑" in no.sent[0][1], sg.skips(co.state_dir),
        sg.excused(co.state_dir, "早班", at(10, 9, 0)), sg.settled_alone(co.state_dir, "早班", at(10, 9, 0)),
        sg.recent_pulled(co.state_dir, at(10, 9, 10)), sg.report_line(co.state_dir, "2026-10-10"), len(no2.sent),
        len(gr.lines), "ZZ.json" in gr.lines[0], nu.sent),
        (([("早班", "MAA")], 1), [("晚班", "MAA")], [([], [])] * 3, ([("早班", "MAA")], 1), [("早班", "MAA")], [],
         [([texts.stage_gate("早班")], True, [])] * 2, [], [(texts.stage_gate_warn("早班"), True), (texts.stage_gate_warn("晚班"), True)],
         True, [], False, False, [], "", 1, 2, True, []))

    # 3. Multi-user & weekdays
    def two_u(stg2="1-7", fi=None):
        d = fx.automas_dir(tmpdir())
        _edit_yaml(d / "config" / "scripts.yaml", lambda data: (
            [data["data"]["S-MAA"]["users"]["data"]["U1"].setdefault(MOVED.get(k, "Info"), {}).__setitem__(k, vl) for k, vl in (fi or {}).items()],
            data["data"]["S-MAA"]["users"]["order"].append({"uid": "U3", "type": "MaaUserConfig"}),
            data["data"]["S-MAA"]["users"]["data"].__setitem__("U3", {"Info": {"Name": "小号"}, "Stage": {"Stage": stg2, "Stage_1": "-", "Stage_2": "-", "Stage_3": "-", "StageMode": "Fixed", "MedicineNumb": 0}, "Task": {"IfFight": True}})))
        return d
    ev_u = []; v2, s2, w2 = sg.run_verdict(two_u(), m, sat9, [], ev_u)
    one_off = fx.automas_dir(tmpdir()); _edit_yaml(one_off / "config" / "scripts.yaml", lambda d: d["data"]["S-MAA"]["users"]["data"]["U1"]["Info"].update(Status=False))
    pulled, nmu = [], _Notes(); sg.PULL_FROM_QUEUE = True
    sg.step(types.SimpleNamespace(state_dir=tmpdir(), automas_dir=two_u(), maa_dir=m), nmu, at(10, 8, 52), busy=lambda: False, skipper=mk_sk(pulled), restorer=lambda r: True)
    no_sun, sat_w, sun_w = _without("Sunday"), at(10, 8, 52), at(11, 8, 52)
    def mk_wk(*, td=ALL_DAYS, md=ALL_DAYS, ed=ALL_DAYS):
        am = fx.automas_dir(tmpdir(), beta3=True)
        _edit_yaml(am / "config" / "queues.yaml", lambda qc: (qc["data"]["Q0"]["TimeSet"]["data"]["T1"]["Info"].__setitem__("Days", list(td)),
                                                              qc["data"]["Q0"]["QueueItem"]["data"]["I0"]["Schedule"].__setitem__("Days", list(md)),
                                                              qc["data"]["Q0"]["QueueItem"]["data"]["I1"]["Schedule"].__setitem__("Days", list(ed))))
        return types.SimpleNamespace(state_dir=tmpdir(), automas_dir=am, maa_dir=fx.maa_dir(tmpdir())), _Notes(), []
    wk_r = []
    for p_on in (False, True):
        sg.PULL_FROM_QUEUE = p_on; c, nw, pw = mk_wk(td=no_sun); sw = mk_sk(pw, "2026-10-11", "Q0")
        sg.step(c, nw, sun_w.replace(minute=46), busy=lambda: False, skipper=sw, restorer=lambda r: True, **boot)
        sg.step(c, nw, sun_w, busy=lambda: False, skipper=sw, restorer=lambda r: True)
        sr = (list(nw.sent), list(pw), dict(sg._dues(c.state_dir)))
        sg.step(c, nw, sat_w, busy=lambda: False, skipper=sw, restorer=lambda r: True)
        wk_r.append((sr, nw.titles(), pw))
    sg.PULL_FROM_QUEUE = True; cm, nm, pm = mk_wk(md=no_sun); ce, ne, pe = mk_wk(ed=no_sun)
    sg.step(cm, nm, sun_w, busy=lambda: False, skipper=mk_sk(pm, "2026-10-11", "Q0"), restorer=lambda r: True); sm = (list(nm.sent), list(pm))
    sg.step(cm, nm, sat_w, busy=lambda: False, skipper=mk_sk(pm, "2026-10-11", "Q0"), restorer=lambda r: True)
    for tm in (sun_w, sat_w): sg.step(ce, ne, tm, busy=lambda: False, skipper=mk_sk(pe, "2026-10-11", "Q0"), restorer=lambda r: True)
    sg.PULL_FROM_QUEUE = False
    check("multi-user & weekdays", (
        (v2, s2, w2.startswith("用户「arknights」："), [x[0] for x in ev_u]),
        [sg.run_verdict(d, m, sat9)[0] for d in (two_u("YW-4"), two_u("1-7", {"Stage": "1-7"}), two_u(fi={"Status": False}), two_u(fi={"RemainedDay": 0}), two_u(fi={"RemainedDay": 3}))],
        sg.run_verdict(one_off, m, sat9), (pulled, nmu.titles(), "arknights" in nmu.sent[0][1]), wk_r,
        sm, len(nm.sent), pm, sg.settled_alone(ce.state_dir, "早班", at(11, 9, 0)), sg.settled_alone(ce.state_dir, "早班", at(10, 9, 0))),
        ((N, "YW-4", True, [N, Y]), [N, Y, Y, Y, N], (Y, "", "MAA 没有用户"), ([], [texts.stage_gate_warn("早班")], True),
         [(([], [], {}), [texts.stage_gate_warn("早班")], []), (([], [], {}), [texts.stage_gate("早班")], [("早班", "MAA")])],
         ([], []), 1, [("早班", "MAA")], True, False))

    # 4. Stage setters refused + missed/shutdown/Engine._stage_gate hooks
    ts = tmpdir(); ams = fx.automas_dir(ts / "AUTO-MAS", stage="1-7"); _relay_env(ams, ARK_MAA_DIR=str(m))
    ph, wr = "MAA 走不到，修改失败", []
    commands._backend_scripts = lambda: ({"stub": {}}, "")
    commands._user_item_report = lambda s, p, vl: (wr.append((s, p, vl)), (True, f"{p}：→ {vl}"))[1]
    commands._user_item_via_api = lambda s, p, vl: (wr.append((s, p, vl)), ("", "1-7", vl))[1]
    def cph(body):
        wr.clear(); np, rcs = _Notes(), []
        phone._phone_execute(commands.apply_command, np, logging.getLogger("ark.test_schedule"), lambda *a, **k: None,
                             lambda a_, s, ok, msg, **k: rcs.append((ok, msg)), dict(body, confirmed=True), body["action"], None, True)
        return rcs[0], np.sent
    (ok0, msg0), s0 = cph({"action": "set_stage", "value": "YW-4"})
    sc_ref = [((r := cph({"action": "set_config", "script": "MAA", "path": p, "value": "YW-4"})[0])[0], ph in r[1], list(wr)) for p in ("Info.Stage", "Info.Stage_1", "Info.Stage_3")]
    ok17, w17 = cph({"action": "set_config", "script": "MAA", "path": "Info.Stage", "value": "1-7"})[0][0], list(wr)
    ok_mn, w_mn = commands._set_config({"script": "MAA", "path": "Info.MedicineNumb", "value": 3})[0], wr[-1]
    ok_da, w_da = commands._set_config({"script": "MAA", "path": "Info.Stage_1", "value": "-"})[0], wr[-1]
    sp = ams / "config" / "scripts.yaml"; _edit_yaml(sp, lambda d: d["data"]["S-MAA"]["Info"].update(Name="maa明日方舟"))
    ok_rn, msg_rn = cph({"action": "set_config", "script": "maa明日方舟", "path": "Info.Stage", "value": "YW-4"})[0]
    _edit_yaml(sp, lambda d: d["data"]["S-MAA"]["Info"].update(Name="MAA")); wr.clear()
    ib = phone.Inbox(ts / "state", automas_dir=ams)._apply([{"action": "set_stage", "value": "YW-4"}])
    commands._backend_scripts = lambda: (None, ""); bsp = sp.read_text(encoding="utf-8")
    ok_of, msg_of = commands.apply_command({"action": "set_stage", "value": "YW-4", "confirmed": True})
    commands._backend_scripts = lambda: ({"stub": {}}, ""); os.environ["ARK_MAA_DIR"] = str(a)
    ok_af, w_af = cph({"action": "set_stage", "value": "YW-4"})[0][0], list(wr)
    os.environ["ARK_MAA_DIR"] = str(ts / "no-such-maa"); ok_fc, msg_fc = cph({"action": "set_stage", "value": "YW-4"})[0]
    check("setters refused & pass", (
        (ok0, ph in msg0 and "YW-4" in msg0 and "resource/tasks" in msg0, [(t, a_, ph in b) for t, b, a_ in s0]), sc_ref,
        (ok17, w17, ok_mn, w_mn, ok_da, w_da, commands._set_stage("yw-4")[0]),
        (ok_rn, ph in msg_rn), (ib[0].startswith("✗"), ph in ib[0]), (ok_of, ph in msg_of, sp.read_text(encoding="utf-8") == bsp),
        (ok_af, w_af), (ok_fc, ph in msg_fc and "读不了" in msg_fc, wr)),
        ((False, True, [(texts.CONFIG_FAILED, True, True)]), [(False, True, [])] * 3,
         (True, [("MAA", "Info.Stage", "1-7")], True, ("MAA", "Info.MedicineNumb", 3), True, ("MAA", "Info.Stage_1", "-"), False),
         (False, True), (True, True), (False, True, True), (True, [("MAA", "Stage.Stage", "YW-4"), ("MAA", "Stage.MedicineNumb", 999)]), (False, True, [])))

    amh = fx.automas_dir(tmpdir()); _relay_env(amh, ARK_MAA_DIR=str(m)); nh = _Notes()
    eh = _engine(nh, _boot_time=lambda nw: at(10, 8, 40), _started_at=at(10, 8, 41), _scripts_running=lambda: False, _script_running=lambda k: False)
    pl_r = lambda q, due, oth: sg.note_pull(eh.cfg.state_dir, {"queue": q, "queueId": "Q", "script": "MAA", "scriptId": "S-MAA", "position": 0, "day": due.strftime("%Y-%m-%d")}, due=due, stage="YW-4", why="x", others=oth)
    _write_ledger(eh.state, at(10, 0, 0), [("MaaEnd", at(10, 9, 1), at(10, 9, 30))]); pl_r("早班", at(10, 9, 0), ["MaaEnd"])
    eh._check_missed_runs(at(10, 10, 30)); h_m = (nh.titles("早班"), eh._unfinished_queues(at(10, 10, 30), eh._recent_entries(at(10, 10, 30))))
    nh.sent.clear(); eh._missed_alerted.clear(); eh._boot_time, eh._started_at = lambda nw: at(10, 21, 10), at(10, 21, 11)
    fx.automas_dir(amh, queues={"早班": ("09:00", ["MAA", "MaaEnd"]), "晚班": ("21:30", [])}); pl_r("晚班", at(10, 21, 30), [])
    eh._check_missed_runs(at(10, 22, 0)); sh = shutdown._shift_queues(eh, at(10, 21, 45), at(10, 21, 10))
    h_e = (nh.titles("晚班"), [q["name"] for q in sh], shutdown._missing_scripts(eh, sh, eh._recent_entries(at(10, 21, 45))))
    nh.sent.clear(); e2 = _engine(nh, state_dir=tmpdir(), _boot_time=lambda nw: at(10, 21, 10), _started_at=at(10, 21, 11), _scripts_running=lambda: False)
    fx.automas_dir(amh); e2._check_missed_runs(at(10, 22, 0))
    tsrc, seen_sg, rstep = inspect.getsource(Engine.tick), [], sg.step
    sg.step = lambda c, n_, now_=None, **kw: seen_sg.append((kw["busy"], kw.get("lead_min")))
    eh._stage_gate(); eh._stage_gate(lead_min=sg.BOOT_LEAD_MIN); sg.step = rstep
    seen_sg_busy = seen_sg[0][0]()
    check("missed/shutdown/tick hooks", (
        h_m, h_e, bool(nh.titles("晚班")), bool(shutdown._missing_scripts(e2, shutdown._shift_queues(e2, at(10, 21, 45), at(10, 21, 10)), e2._recent_entries(at(10, 21, 45)))),
        0 < tsrc.find("self._stage_gate") < tsrc.find("self._check_missed_runs") < tsrc.find("self._maybe_shutdown"),
        callable(seen_sg[0][0]) and seen_sg_busy is False, seen_sg[1][1]),
        (([], []), ([], ["晚班"], []), True, True, True, True, sg.BOOT_LEAD_MIN))


def _part_plan():
    """next_plan safe imports, AfterAccomplish, master collect days, queue weekdays, stage modes, StartUpMode, and silent warnings."""
    from ark_relay.core import mastercfg, plan
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features import shutdown
    _fast_yaml()
    os.environ["ARK_STATE_DIR"] = str(tmpdir()); os.environ.pop("ARK_OKWW_DIR", None)
    rmaint = plan.maintenance_lines; plan.maintenance_lines = lambda day: []

    # 1. Empty calls, AfterAccomplish, gathering days from master
    d0 = tmpdir()
    def plines(after):
        am = _fixture_automas()
        if after is not None: _edit_yaml(am / "config" / "queues.yaml", lambda d: [n["Info"].update(AfterAccomplish=after) for _, n in mastercfg.iter_nodes(d)])
        return [ln for ln in plan.next_plan(am).splitlines() if ln.startswith("⏻")]
    fix_ac = fx_dir(Path(__file__), "fixtures") / "maaend-2026-09-10" / "tasks" / "AutoCollect.json"
    def mk_col(md, od):
        r = tmpdir(); am, me = r / "automas", r / "maaend"
        doc = lambda s: {"instances": [{"id": "automas", "tasks": [{"taskName": "AutoCollect", "enabled": True, "optionValues": {} if s is None else {"AutoCollectSchedule": {"type": "checkbox", "caseNames": s}}}]}]}
        (am / "data" / "sid" / "Default" / "ConfigFile").mkdir(parents=True); (am / "data" / "sid" / "Default" / "ConfigFile" / "mxu-MaaEnd.json").write_text(json.dumps(doc(md)), encoding="utf-8")
        (me / "config").mkdir(parents=True); (me / "tasks").mkdir(); (me / "config" / "mxu-MaaEnd.json").write_text(json.dumps(doc(od)), encoding="utf-8")
        (me / "interface.json").write_text('{"import": ["tasks/AutoCollect.json"]}', encoding="utf-8"); shutil.copy(fix_ac, me / "tasks" / "AutoCollect.json")
        _fixture_automas(am); _edit_yaml(am / "config" / "scripts.yaml", lambda d: [n["Info"].__setitem__("Path", str(me)) for _, n in mastercfg.iter_nodes(d) if "maaend" in str(n["Info"].get("Path", "")).lower()])
        return am
    def acl(am, day):
        with mock.patch.object(plan, "_tomorrow", lambda: datetime(2026, 10, day, 12, tzinfo=SERVER_TZ)):
            return [ln.strip() for ln in plan.next_plan(am).splitlines() if "自动采集" in ln]
    amac = mk_col(["AutoCollectScheduleMonday", "AutoCollectScheduleThursday"], ["AutoCollectScheduleTuesday"])
    check("empty / AfterAccomplish / collect days", (
        isinstance(plan.next_plan(d0), str) and isinstance(plan.next_plan(None), str), plan._asar_value_labels(None, d0), plan._asar_value_labels(d0, d0),
        plines(None), [plines(v) for v in ("Shutdown", "ShutdownForce", "Hibernate", "Reboot", "Sleep", "KillSelf", "Logoff")],
        acl(amac, 13), acl(amac, 15)[0].startswith("⏳ 先跑自动采集"), acl(mk_col(None, None), 13)[0].startswith("⏳ 先跑自动采集")),
        (True, {}, {}, [], [[f"⏻ 跑完自动{z}"] * 2 for z in ("关机", "强制关机", "休眠", "重启", "睡眠", "退出 AUTO-MAS", "注销")],
         ["自动采集仅 周一、四 跑"], True, True))

    # 2. Queue weekdays, stage modes, StartUpMode
    amq = _fixture_automas(tmpdir() / "AUTO-MAS"); _relay_env(amq); qc = amq / "config" / "queues.yaml"
    eq_ = _doc_editor(qc.read_text(encoding="utf-8"), qc); at = lambda d, h, m: datetime(2026, 10, d, h, m, tzinfo=SERVER_TZ)
    dq = lambda nw, w=120: {q["name"]: q["kinds"] for q in plan.recent_due_queues(amq, nw, window_minutes=w)}
    eq_(lambda d: None); r_a = dq(at(12, 9, 30))
    eq_(lambda d: d["data"][MORNING_UID]["QueueItem"]["data"][MAAEND_ITEM]["Schedule"].update(Days=_without("Monday")))
    r_m, r_t = dq(at(12, 9, 30)), dq(at(13, 9, 30))
    nq = _Notes(); eq = _engine(nq, _boot_time=lambda nw: at(12, 8, 45), _started_at=at(12, 8, 46))
    _write_ledger(eq.state, at(12, 0, 0), [("MAA", at(12, 9, 1), at(12, 9, 21)), ("OK-WW", at(12, 9, 25), at(12, 9, 45))])
    entq = eq.state.read_ledger("2026-10-12"); eq._check_partial_queues(at(12, 11, 0), "2026-10-12", entq)
    ufq = shutdown._unfinished_queues(eq, at(12, 10, 0), entq)
    eq_(lambda d: _timeset(d, MORNING_UID).update(Days=_without("Monday"))); tm_, tt_ = "早班" in dq(at(12, 9, 30)), "早班" in dq(at(13, 9, 30))
    eq_(lambda d: _timeset(d, EVENING_UID).update(Days=["Monday"])); m_tu, m_mo = dq(at(13, 0, 10), 180), dq(at(12, 0, 10), 180)
    eq_(lambda d: d["data"][MORNING_UID]["Info"].update(CycleEnabled=True)); cyc = [q["name"] for q in plan.schedule(amq)]
    eq_(lambda d: (d["data"][MORNING_UID]["QueueItem"]["order"].append({"uid": "e", "type": "QueueItem"}),
                   d["data"][MORNING_UID]["QueueItem"]["data"].__setitem__("e", {"Info": {"ScriptId": "-"}, "Schedule": {"Days": ALL_DAYS}})))
    puid = "c88cfe9e-6617-4fb8-9225-183ca571e3ae"
    def mblk(ei=None, ep=None):
        am = _fixture_automas()
        _edit_yaml(am / "config" / "scripts.yaml", lambda d: [u.setdefault(mastercfg.MOVED.get(k, "Info"), {}).__setitem__(k, v)
                   for e, n in mastercfg.iter_nodes(d) if e.get("type") == "MaaConfig" for u in mastercfg.script_users(e, n).values() for k, v in (ei or {}).items()])
        if ep: _edit_yaml(am / "config" / "plans.yaml", lambda d: ep(d["data"][puid]))
        ls = plan.next_plan(am).splitlines(); out = []
        for ln in ls[ls.index("▸ 明日方舟") + 1:]:
            if not ln.startswith("　"): break
            out.append(ln.strip())
        return out
    gd, gda = mblk(), mblk({"Stage": "-"})
    wg = Grab(); plan.log.addHandler(wg); plan._last_error.clear(); gbd = mblk({"StageMode": "", "Annihilation": ""}); plan.log.removeHandler(wg)
    gst = mblk({"Stage": "*", "Stage_1": "1-7", "Stage_2": "-", "Stage_3": "CE-6"})
    gwk = mblk({"StageMode": puid}, lambda n: (n["Info"].__setitem__("Mode", "Weekly"), [n[d].update({"Stage": f"S-{d[:3]}", "MedicineNumb": 2}) for d in ALL_DAYS]))
    ram = _fixture_automas(); rsu = plan.queue_rows(ram); wt = {q["name"]: q["times"] for q in plan._queues(ram / "config")}
    amsu = _fixture_automas(); _edit_yaml(amsu / "config" / "queues.yaml", lambda d: (d["data"][d["order"][0]["uid"]]["Info"].__setitem__("StartUpMode", "Always"), d["data"][d["order"][1]["uid"]]["Info"].__setitem__("StartUpMode", "DailyFirst")))
    amof = _fixture_automas(); _edit_yaml(amof / "config" / "queues.yaml", lambda d: d["data"][d["order"][0]["uid"]]["Info"].update(TimeEnabled=False)); rof = plan.queue_rows(amof)
    check("weekdays / stage modes / StartUpMode", (
        r_a, r_m, r_t, nq.sent, ufq, tm_, tt_, m_tu, m_mo, cyc, "-" in next(q for q in plan.schedule(amq) if q["name"] == "早班")["items"],
        "理智 YW-4（固定）" in gd and "理智药最多 999 个" in gd, "理智 没设关卡（固定）" in gda and not any(b.startswith("理智 -") for b in gda),
        gbd, any("明日方舟关卡设置读不到" in m for m in wg.lines), "理智 当前/上次关卡（固定），打不了依次换 1-7、CE-6" in gst,
        f"理智 S-{plan._tomorrow().strftime('%A')[:3]}（计划表「新 MAA 计划表」）" in gwk and not any(puid in b for b in gwk) and "理智药最多 2 个" in gwk,
        [r["开机跑"] for r in rsu], all(r.get("时刻") == wt[r["名"]] and r.get("时刻") for r in rsu),
        [r["开机跑"] for r in plan.queue_rows(amsu)], rof[0]["定时"], rof[0].get("时刻") == rsu[0].get("时刻")),
        ({"早班": ["MAA", "OK-WW", "MaaEnd"]}, {"早班": ["MAA", "OK-WW"]}, {"早班": ["MAA", "OK-WW", "MaaEnd"]}, [], [], False, True,
         {"晚班": ["MAA"]}, {}, ["晚班"], False, True, True, [], True, True, True, [False, False], True, [True, True], False, True))

    # 3. Silent-failure WARNING dedup cycles
    plan.maintenance_lines = rmaint; recs = []
    h = type("H", (logging.Handler,), {"emit": lambda s, r: recs.append(r)})(); plan.log.addHandler(h)
    take = lambda: [r for r in recs if r.levelno >= logging.WARNING] + (recs.clear() or [])
    def cyc_w(row, brk, good, want_ok, tb=False):
        getattr(plan, "_last_error", {}).clear(); recs.clear()
        g = brk(); w1 = take(); brk(); w2 = take(); go = good(); w3 = take(); brk(); w4 = take()
        check(f"silent {row}", (len(w1), bool(w1 and w1[0].exc_info) if tb else True, len(w2), go if want_ok is not None else None, len(w3), len(w4)), (1, True, 0, want_ok, 0, 1))
        return g
    fd = lambda tx: (lambda d: ((d / "FarmEchoTask.json").write_text(tx, encoding="utf-8") if tx is not None else None, d)[1])(tmpdir())
    echo = ["Teleport and Farm 4C Echo"]
    gfe = cyc_w("FarmEcho", lambda: plan._okww_extra_bit(fd("{bad"), echo, {echo[0]: "传送刷4C声骸"}),
                lambda: plan._okww_extra_bit(fd('{"Teleport to Boss":"Normal"}'), echo, {echo[0]: "传送刷4C声骸"}), "附加 传送刷4C声骸")
    check("FarmEcho missing", (gfe, plan._okww_extra_bit(fd(None), echo, {}), len(take())), ("", "附加 Teleport and Farm 4C Echo", 0))
    wkd = fd('{"Teleport to Boss":"Weekly Challenge","Boss Level":"90","Which Weekly Boss to Teleport":2}')
    def mk_sc(tx):
        r = tmpdir(); (r / "data" / "o" / "Default" / "ConfigFile").mkdir(parents=True); (r / "config").mkdir()
        (r / "data" / "o" / "Default" / "ConfigFile" / "DailyTask.json").write_text('{"Which to Farm":"Simulation Challenge","Material Selection":"Shell Credit","Additional Tasks to Run After Daily Task":["Some Master Task"]}', encoding="utf-8")
        (r / "config" / "scripts.yaml").write_text(tx, encoding="utf-8"); return r
    exb = lambda rt: [b for b in plan._okww_plan_bits(rt) if b.startswith("附加")]
    check("scripts.yaml", cyc_w("scripts", lambda: exb(mk_sc(":\n - [bad")), lambda: exb(mk_sc("order: []\ndata: {}\n")), ["附加 Some Master Task"]), [])
    for row, tgt, exc, ok_rv, call, ok_chk, want_brk, want_ok, tb in (
            ("WeeklyBoss", "ark_relay.features.weeklyboss.WeeklyBossGate.settings", OSError("l"), {"本周已打": False, "名字": ""}, lambda: plan._okww_extra_bit(wkd, echo, {}), lambda x: x.endswith("明天会打"), "", True, False),
            ("annihilation", "ark_relay.features.annihilation.WeeklyGate.settings", RuntimeError("g"), {"本周已完成": False, "当前": ""}, lambda: plan._annihilation_done_tomorrow(None), lambda x: x, None, None, True),
            ("maintenance", "ark_relay.features.maintenance.today", KeyError("w"), {}, lambda: plan.maintenance_lines(_dt.date(2026, 10, 11)), lambda x: x, [], None, True)):
        with mock.patch(tgt) as mp:
            def _b(mp=mp, exc=exc, call=call): mp.side_effect, mp.return_value = exc, None; return call()
            def _g(mp=mp, ok_rv=ok_rv, call=call, ok_chk=ok_chk): mp.side_effect, mp.return_value = None, ok_rv; return ok_chk(call())
            check(f"{row} brk val", cyc_w(row, _b, _g, want_ok, tb), want_brk)
    plan.log.removeHandler(h)


def _part_queues_and_skips():
    """Queue canonical names, backend/file apply, today-only skips (multi-holder, partial failure), and midnight _DayRoll."""
    _stub_pywin32()
    from ark_relay.core import config as names
    from ark_relay.core import mastercfg
    from ark_relay.core import plan as _plan
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.core.statestore import StateStore
    from ark_relay.features import automas_keeper as day_roll
    from ark_relay.features import commands, gameupdate, modes, queues
    from ark_relay.features import evidence as error_evidence

    # 1. Canonical names & skip_today
    stn = tmpdir(); os.environ["ARK_STATE_DIR"] = str(stn)
    mks = lambda: {k: v for k, v in StateStore(stn).section("queues").items() if k.startswith("skip_day:")}
    oks, msgs = commands._skip_today("Evening-MAA"); m1 = list(mks().values())
    for k in mks(): StateStore(stn).pop("queues", k)
    commands.apply_command({"action": "skip_today"})
    check("canonical & skip_today", (
        [names.canonical(x) for x in ("新队列", "Evening-MAA", "早班", " 新队列 ", "别的", "")],
        oks, m1, "「晚班」" in msgs, any(v in (["早班"], "早班") for v in mks().values())),
        (["早班", "晚班", "早班", "早班", "别的", ""], True, [["晚班"]], True, True))

    # 2. queues.apply backend vs file + process_skip + _run_now
    def mk_am():
        d = tmpdir()
        write_mas_yaml(d, queues=[mas_queue("q1", {"Name": "早班", "TimeEnabled": True}, times=[("t1", {"Enabled": True, "Time": "09:00"})], items=[("i1", {"ScriptId": "s1"})]),
                                  mas_queue("q2", {"Name": "晚班", "TimeEnabled": True})],
                       scripts=[mas_script("s1", "MaaConfig", {"Info": {"Name": "MAA", "Path": r"D:\ark\maa"}})])
        return d
    fon = lambda d, qid: mastercfg.read(d / "config" / "queues.yaml")["data"][qid]["Info"]["TimeEnabled"]
    class QBe:
        def __init__(self, sticks=True):
            self.sticks, self.calls = sticks, []
            self.mem = {"q1": {"Info": {"Name": "早班", "TimeEnabled": True}}, "q2": {"Info": {"Name": "晚班", "TimeEnabled": True}}}
        def __call__(self, path, body=None, timeout=20):
            self.calls.append((path, body))
            if path == "/api/queue/get": return {"code": 200, "data": json.loads(json.dumps(self.mem))}
            if path == "/api/queue/update":
                if self.sticks: self.mem[body["queueId"]]["Info"].update(body["data"]["Info"])
                return {"code": 200}
            if path == "/api/dispatch/start": return {"status": "success"}
            raise AssertionError(path)
        updates = lambda self: sum(c[0] == "/api/queue/update" for c in self.calls)
    def qap(mas, *a, d=None, **k): commands._mas = mas; d = d or mk_am(); return (*queues.apply(d, *a, **k), d)
    rs_ = lambda e: (lambda p, b=None, timeout=20: (_ for _ in ()).throw(e))
    ref = urllib.error.URLError(ConnectionRefusedError(61, "Connection refused"))
    be = QBe(); ok1, mg1, d1 = qap(be, "早班", enabled=False); ok2, _, _ = qap(be, "早班", d=d1, enabled=False)
    ok3, _, _ = qap(be, "新队列", d=d1, enabled=True); ok4, mg4, _ = qap(be, "不存在", d=d1, enabled=False)
    ok5, _, _ = qap(be, "早班", d=d1, enabled="false"); ok6, mg6, _ = qap(QBe(False), "早班", enabled=False)
    ok7, _, d7 = qap(rs_(ConnectionRefusedError("down")), "晚班", enabled=False)
    ok8, _, d8 = qap(rs_(ref), "早班", enabled=False); ok9, mg9, _ = qap(rs_(ref), "新队列", d=d8, enabled=True); ok10, mg10, _ = qap(rs_(ref), "不存在", d=d8, enabled=True)
    live_err = [(qap(rs_(e), "早班", enabled=False)) for e in (TimeoutError("t"), urllib.error.HTTPError("http://x", 500, "e", {}, None))]
    oko, _, d_o = qap(lambda p, b=None, timeout=20: {"code": 200, "data": ["x"]}, "早班", enabled=False)
    ssk, dsk = tmpdir() / "st", mk_am(); ssk.mkdir(); commands._mas = bsk = QBe(False); t0 = datetime(2026, 9, 30, 8, 51, tzinfo=SERVER_TZ); day0 = t0.strftime("%Y-%m-%d")
    with mock.patch.object(_plan, "schedule", lambda _d: [{"name": "早班", "times": ["09:00"]}, {"name": "晚班", "times": ["21:30"]}]):
        modes.add_day_queue(ssk, day0, "早班"); ms1 = modes.process_skip(ssk, dsk, t0)
        stb = (StateStore(ssk).get("queues", f"skip_day:{day0}"), StateStore(ssk).get("queues", "skip_restore"))
        bsk.sticks = True; modes.add_day_queue(ssk, day0, "早班"); ms2 = modes.process_skip(ssk, dsk, t0); offm = bsk.mem["q1"]["Info"]["TimeEnabled"]
        modes.process_skip(ssk, dsk, datetime(2026, 9, 30, 9, 31, tzinfo=SERVER_TZ))
    commands._mas = brn = QBe(); okr1, mgr1 = commands._run_now("Evening-MAA"); okr2, mgr2 = commands._run_now("没有的队列")
    check("queues.apply / process_skip / _run_now", (
        ok1, "调度程序已确认" in mg1, ("/api/queue/update", {"queueId": "q1", "data": {"Info": {"TimeEnabled": False}}}) in be.calls, fon(d1, "q1"),
        ok2, ok3, be.mem["q1"]["Info"]["TimeEnabled"], ok4, "早班" in mg4 and "晚班" in mg4, ok5, be.updates(), ok6, "没生效" in mg6 and "仍是开启" in mg6,
        ok7, fon(d7, "q2"), ok8, ok9, "早班" in mg9 and fon(d8, "q1"), ok10, "早班" in mg10,
        [(o, "调度程序没应答" in m, fon(dd, "q1")) for o, m, dd in live_err], (oko, fon(d_o, "q1")),
        any("跳过「早班」失败" in m for m in ms1), any("已临时停用" in m for m in ms1), stb, any("已临时停用" in m for m in ms2), offm,
        bsk.mem["q1"]["Info"]["TimeEnabled"], StateStore(ssk).get("queues", "skip_restore"),
        okr1, "晚班" in mgr1, ("/api/dispatch/start", {"mode": "AutoProxy", "tasks": {"0": {"uid": "q2"}}}) in brn.calls, okr2, "早班" in mgr2 and "晚班" in mgr2),
        (True, True, True, True, True, True, True, False, True, False, 2, False, True, True, False, True, True, True, False, True,
         [(False, True, True)] * 2, (False, True), True, False, (None, None), True, False, True, None, True, True, True, False, True))

    # 3. Today-only skips (basic, multi-holder, duplicate items, partial failure)
    cmds, qs, Be, run, dmon = _skip_world()
    d1t, d2t, wd, amt, ds = dmon + timedelta(days=1), dmon + timedelta(days=2), cmds.WEEKDAYS, tmpdir(), lambda t: t.strftime("%Y-%m-%d")
    keep = lambda b, s, sc, at=dmon: run(b, lambda: qs.apply(amt, "早班", scripts=sc, state_dir=s), at)
    nows = datetime.now(tz=SERVER_TZ); nt = _without(wd[nows.weekday()]); sts, bes = tmpdir(), Be()
    ok, msg = run(bes, lambda: qs.apply(amt, "早班", scripts=["maa"], state_dir=sts), nows)
    ok_re, msg_re = run(bes, lambda: qs.apply(amt, "早班", scripts=["MAA", "MaaEnd"], state_dir=sts), nows)
    dm_s = {u: bes.days(u) for u in bes.items}
    done_tm = run(bes, lambda: gameupdate.restore_skips(sts, before_day=ds(nows + timedelta(days=1))), nows)
    check("scripts skip & restore", (
        ok, "今天跳过 MaaEnd" in msg and "今天跳过 OK-WW" in msg, [c for c in bes.calls if c.endswith(("delete", "add", "order"))],
        list(amt.glob("**/removed-*.json")), ok_re, "恢复 MaaEnd" in msg_re, dm_s, done_tm, bes.days("i3"), gameupdate.skips(sts),
        run(bes, lambda: qs.apply(amt, "早班", scripts=["MAA", "MaaEnd", "OK-WW"], state_dir=sts), nows),
        [run(b, lambda sc=sc, q=q, sd=sd: qs.apply(amt, q, scripts=sc, state_dir=sd), nows)[0]
         for b, q, sc, sd in ((bes, "早班", ["Nope"], sts), (bes, "晚班", ["MAA"], sts), (Be(up=False), "早班", ["MAA"], sts), (bes, "早班", ["MAA"], None))]),
        (True, True, [], [], True, True, {"i1": ALL_DAYS, "i2": ALL_DAYS, "i3": nt}, ["OK-WW→「早班」"], ALL_DAYS, [],
         (True, "已经是这个状态，无需改动"), [False] * 4))

    st1, b1 = tmpdir(), Be(); keep(b1, st1, ["MAA"]); okrp, _ = keep(b1, st1, ["MAA"], d1t.replace(hour=8))
    rrp = next(r for r in gameupdate.skips(st1) if r["script"] == "MaaEnd")
    dd1 = run(b1, lambda: gameupdate.restore_skips(st1, before_day=ds(d1t), manual_too=False) + gameupdate.restore_skips(st1, before_day=ds(d1t)), d1t.replace(hour=8))
    ind1 = wd[d1t.weekday()] in b1.days("i2"); run(b1, lambda: gameupdate.restore_skips(st1, before_day=ds(d2t)), d2t.replace(hour=8))
    st2, b2 = tmpdir(), Be(); rm = run(b2, lambda: cmds.skip_script_in_queue("早班", "MaaEnd")); rm["why"] = "维护"; gameupdate._add_skip(st2, rm)
    okm, mgm = keep(b2, st2, ["MAA", "MaaEnd"])
    st3, b3 = tmpdir(), Be(); gameupdate._add_skip(st3, run(b3, lambda: cmds.skip_script_in_queue("早班", "OK-WW"))); okd, mgd = keep(b3, st3, ["MAA", "MaaEnd"])
    sb, nrd = [gameupdate._sources(r) for r in gameupdate.skips(st3)], gameupdate.needs_rerun(st3, dmon, "OK-WW")
    du = run(b3, lambda: gameupdate.restore_skips(st3, manual_too=False)); sl = [gameupdate._sources(r) for r in gameupdate.skips(st3)]
    dn = run(b3, lambda: gameupdate.restore_skips(st3, before_day=ds(d1t)), d1t)
    tw = lambda: {"i4": {"Info": {"ScriptId": "s-end"}, "Schedule": {"Days": list(ALL_DAYS)}}}
    st4, b4 = tmpdir(), Be(tw()); ok2, mg2 = keep(b4, st4, ["MAA", "OK-WW"]); i2s = sorted(r["queueItemId"] for r in gameupdate.skips(st4))
    d2s = run(b4, lambda: gameupdate.restore_skips(st4, before_day=ds(d1t)), d1t); r2s = run(Be(tw()), lambda: gameupdate._skip_default("早班", "MaaEnd"))
    check("multi-holder & duplicate items", (
        okrp, rrp["day"], rrp["days"], dd1, ind1, b1.days("i2"), b1.days("i3"), gameupdate.skips(st1),
        okm, wd[dmon.weekday()] in b2.days("i2"), [gameupdate._sources(r) for r in gameupdate.skips(st2) if r["script"] == "MaaEnd"],
        "恢复 MaaEnd" in mgm, "MaaEnd 今天为游戏更新先跳过" in mgm,
        okd, "今天跳过 OK-WW" in mgd, sb, nrd, du, sl, dn, b3.days("i3"),
        ok2, mg2.count("今天跳过 MaaEnd"), i2s, len(d2s), b4.days("i2"), b4.days("i4"), sorted(r["queueItemId"] for r in r2s)),
        (True, ds(d1t), ALL_DAYS, [], False, ALL_DAYS, ALL_DAYS, [], True, False, [{"update"}], False, True,
         True, True, [{"queue", "update"}], False, [], [{"queue"}], ["OK-WW→「早班」"], ALL_DAYS,
         True, 1, ["i2", "i4"], 2, ALL_DAYS, ALL_DAYS, ["i2", "i4"]))

    c2, q2, B2, r2, dp = _skip_world(okww=False); mw, d1p = c2.WEEKDAYS[dp.weekday()], dp + timedelta(days=1)
    s2m = lambda: {"i3": {"Info": {"ScriptId": "s-end"}, "Schedule": {"Days": list(ALL_DAYS)}}}
    def ce_(fn):
        try: fn()
        except Exception as exc: return exc  # noqa: BLE001
        return None
    bp1, bp2 = B2(fail_get_after_update=1), B2(s2m(), fail_update=2)
    ex1, ex2 = r2(bp1, lambda: ce_(lambda: c2.skip_script_in_queue("早班", "MaaEnd"))), r2(bp2, lambda: ce_(lambda: c2.skip_script_all_items("早班", "MaaEnd")))
    sp3, bp3 = tmpdir(), B2(s2m(), fail_get_after_update=2); okp3, mgp3 = r2(bp3, lambda: q2.apply(amt, "早班", scripts=["MAA"], state_dir=sp3))
    skp3 = sorted((r["queueItemId"], r["days"], tuple(gameupdate._sources(r))) for r in gameupdate.skips(sp3))
    r2(bp3, lambda: gameupdate.restore_skips(sp3, before_day=ds(d1p)), d1p)
    sp4, bp4 = tmpdir(), B2(fail_get_after_update=1)
    with mock.patch.object(_plan, "schedule", lambda _d: [{"name": "早班", "times": ["11:00"], "items": ["s1"]}]):
        _, pbp4 = r2(bp4, lambda: gameupdate.boot_check(types.SimpleNamespace(state_dir=sp4, automas_dir=sp4, maa_dir=None, maaend_dir=None, okww_dir=None),
                                                        budget_s=0, now=dp, maint_sources={"终末地": lambda n: (dp.replace(hour=10), dp.replace(hour=12), "官方公告")}, hint=lambda n: ""))
    class Fl(_queue_backend(ALL_DAYS)):
        fail_item = ""
        def __call__(self, path, body=None, timeout=20):
            if path == "/api/queue/item/update" and body["queueItemId"] == self.fail_item: raise ConnectionResetError("调度程序没应答")
            return super().__call__(path, body, timeout)
    sf1, bf1 = tmpdir(), Fl(); run(bf1, lambda: qs.apply(amt, "早班", scripts=["MAA", "OK-WW"], state_dir=sf1)); bf1.fail_item = "i3"
    okf1, mgf1 = run(bf1, lambda: qs.apply(amt, "早班", scripts=["MAA", "MaaEnd"], state_dir=sf1))
    sf2, bf2 = tmpdir(), Fl(); bf2.fail_item = "i2"; okf2, mgf2 = run(bf2, lambda: qs.apply(amt, "早班", scripts=["MAA"], state_dir=sf2))
    check("partial-failure undo & messages", (
        mw in bp1.days("i2"), [(r["queueItemId"], r["days"]) for r in getattr(ex1, "recs", [])], sorted(r["queueItemId"] for r in getattr(ex2, "recs", [])),
        okp3, "失败" in mgp3, skp3, bp3.days("i2"), bp3.days("i3"), any("跳过 MaaEnd 失败" in p for p in pbp4),
        [(r["queueItemId"], r["days"], r.get("why")) for r in gameupdate.skips(sp4)],
        okf1, mw in bf1.days("i2"), "跳过 OK-WW 失败" in mgf1, "这之前已经改了：恢复 MaaEnd" in mgf1, okf2, "这之前已经改了" in mgf2),
        (False, [("i2", ALL_DAYS)], ["i2", "i3"], False, True, [("i2", ALL_DAYS, ("queue",)), ("i3", ALL_DAYS, ("queue",))],
         ALL_DAYS, ALL_DAYS, True, [("i2", ALL_DAYS, "官方公告")], False, True, True, True, False, False))

    # 4. Midnight _DayRoll
    ddr, stdr = datetime(2026, 10, 12, 23, 0, tzinfo=SERVER_TZ), tmpdir()
    mkr = lambda sc, it, **kw: dict({"queue": "早班", "queueId": "q1", "queueItemId": it, "script": sc, "scriptId": "s-" + it, "position": 0, "day": "2026-10-12", "days": ["Monday"]}, **kw)
    for sc, it, kw in (("MaaEnd", "i2", {"source": "queue"}), ("OK-WW", "i3", {"why": "维护"}), ("MAA", "i1", {"why": "维护"}), ("MAA", "i1", {"source": "queue"})):
        gameupdate._add_skip(stdr, mkr(sc, it, **kw))
    put, okr = [], [False]; commands.restore_script_in_queue = lambda r: (put.append(r["script"]), okr[0])[1]
    lgl = []; lg = types.SimpleNamespace(info=lambda m, *a, **k: lgl.append(m % a), warning=lambda *a, **k: None, exception=lambda *a, **k: lgl.append("exc"))
    cdr = types.SimpleNamespace(state_dir=stdr); roll = day_roll._DayRoll(cdr, lg, now=ddr)
    c1 = (roll.cap_wait(3600, ddr.replace(minute=59, second=30)), roll.cap_wait(10, ddr.replace(minute=59, second=30)),
          roll.check(ddr.replace(minute=59, second=59)), list(put), roll.pending)
    fr = day_roll._DayRoll(cdr, lg, now=ddr + timedelta(hours=1)); okr[0] = True; cfr = fr.check(ddr + timedelta(hours=1))
    gameupdate._add_skip(stdr, mkr("MaaEnd", "i2", source="queue")); okr[0] = False; put.clear()
    for r in gameupdate.skips(stdr):
        if r["script"] == "MAA": gameupdate._add_skip(stdr, dict(r, source="queue", sources=["queue"]))
    n1 = ddr + timedelta(hours=1, seconds=1); cfl = (roll.check(n1), list(put), roll.pending, roll.cap_wait(3600, n1))
    okr[0] = True; put.clear(); cok = (roll.check(n1 + timedelta(minutes=5)), list(put), any("过了零点" in ln for ln in lgl))
    bfc, rbf = [], error_evidence.backfill_step; error_evidence.backfill_step = lambda c, now=None, **kw: bfc.append((c is cdr, now)) or True
    try:
        at2 = ddr + timedelta(hours=2); roll.check(at2); roll.check(at2 + timedelta(minutes=1))
        error_evidence.backfill_step = lambda c, now=None, **kw: (_ for _ in ()).throw(RuntimeError("boom"))
        s0 = lgl.count("exc"); bfe = roll.check(at2 + timedelta(minutes=2)); exd = lgl.count("exc") - s0
    finally:
        error_evidence.backfill_step = rbf; error_evidence._backfill.update(day=None, thread=None)
    put.clear()
    check("_DayRoll midnight & backfill", (
        c1, cfr, cfl, cok, bfc, bfe, exd, sorted((r["script"], tuple(sorted(gameupdate._sources(r)))) for r in gameupdate.skips(stdr)),
        roll.check(n1 + timedelta(hours=3)), put, roll.pending, roll.cap_wait(3600, n1 + timedelta(hours=3))),
        ((31.0, 10, [], [], False), ["MaaEnd→「早班」"], ([], ["MaaEnd"], True, day_roll._DayRoll.RETRY_S),
         (["MaaEnd→「早班」"], ["MaaEnd"], True), [(True, ddr + timedelta(hours=2)), (True, ddr + timedelta(hours=2, minutes=1))],
         [], 1, [("MAA", ("update",)), ("OK-WW", ("update",))], [], [], False, 3600))


def _part_due_weekdays_and_deadlines():
    """Weekday rules across all callers, boot_stages._seconds_to_next_queue, Engine.next_deadline, and debug window."""
    _stub_pywin32()
    am = _fixture_automas(tmpdir() / "AUTO-MAS"); _relay_env(am)
    import boot_stages
    from ark_relay.core import plan
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.core.statestore import StateStore
    from ark_relay.features import commands, echofarm, gameupdate, modes, preupdate, runwatch, shutdown
    from ark_relay.features.handle import MISSED_GRACE_MIN
    from ark_relay.features.shutdown import ISSUED_STUCK_MIN
    _fast_yaml(); plan.maintenance_lines = lambda day: []

    qc = am / "config" / "queues.yaml"; edit = _doc_editor(qc.read_text(encoding="utf-8"), qc)
    at10 = lambda d, h, m: datetime(2026, 10, d, h, m, tzinfo=SERVER_TZ); e = _engine()
    edit(lambda d: _timeset(d, EVENING_UID).update(Days=["Monday"])); tms = shutdown._schedule_times(e)
    as_is, mon_off = lambda d: None, lambda d: _timeset(d, MORNING_UID).update(Days=_without("Monday"))
    tue_me = lambda d: d["data"][MORNING_UID]["QueueItem"]["data"][MAAEND_ITEM]["Schedule"].update(Days=_without("Tuesday"))
    tue_off = lambda d: _timeset(d, MORNING_UID).update(Days=_without("Tuesday"))
    dues_t = lambda nw: {q["name"]: [x.strftime("%H:%M") for x in q["dues"]] for q in gameupdate._queues_today(am, nw)}
    wtd = lambda nw: [(q["name"], hhmm) for q, hhmm, _ in runwatch._latest_runs(e, nw)]
    pts = {"": contextlib.nullcontext, "rw": contextlib.nullcontext,
           "tm": lambda: mock.patch.object(plan, "_tomorrow", lambda: at10(13, 12, 0))}
    wk_got = []
    for pt, fn, get in (
            ("", as_is, lambda: "早班" in (e.next_deadline(at10(12, 8, 59)) or (None, ""))[1]),
            ("", mon_off, lambda: "早班" in (e.next_deadline(at10(12, 8, 59)) or (None, ""))[1]),
            ("rw", as_is, lambda: ("早班", "09:00") in wtd(at10(12, 22, 0))),
            ("rw", mon_off, lambda: (("早班", "09:00") in wtd(at10(12, 22, 0)), ("晚班", "21:30") in wtd(at10(12, 22, 0)))),
            ("", as_is, lambda: preupdate.wanted_today(am, at10(12, 8, 0))), ("", mon_off, lambda: preupdate.wanted_today(am, at10(12, 8, 0))),
            ("", as_is, lambda: dues_t(at10(12, 8, 0)).get("早班")), ("", mon_off, lambda: (dues_t(at10(12, 8, 0)).get("早班"), dues_t(at10(12, 8, 0)).get("晚班"))),
            ("tm", as_is, lambda: "▸ 终末地" in plan.next_plan(am)),
            ("tm", tue_me, lambda: ("▸ 终末地" in (t := plan.next_plan(am)), "🕘 09:00" in t, "▸ 鸣潮" in t)),
            ("tm", tue_off, lambda: ("🕘 09:00" in (t := plan.next_plan(am)), "🕘 21:30" in t))):
        edit(fn)
        with pts[pt](): wk_got.append(get())
    ev_q = {"name": "晚班", "times": ["21:30"], "items": ["maa2"]}
    sat_m = [{"name": "早班", "times": ["09:00"], "items": ["maa"], "days": {"09:00": ["Saturday"]}}, ev_q]
    it_tu = [{"name": "早班", "times": ["09:00"], "items": ["maaend"], "entries": [("maaend", _without("Tuesday"))]}, ev_q]
    to_ev = (at10(13, 21, 30) - at10(13, 8, 40)).total_seconds() - 90
    snq = []
    for sch, nw in ((sat_m, at10(13, 8, 40)), (sat_m, at10(17, 8, 40)), (it_tu, at10(13, 8, 40)), (it_tu, at10(14, 8, 40)), (sat_m, at10(13, 21, 29)), (sat_m, at10(13, 22, 0))):
        with mock.patch.object(plan, "schedule", lambda _d, s=sch: s): snq.append(boot_stages._seconds_to_next_queue(None, nw))
    check("weekdays everywhere & _seconds_to_next_queue", (
        shutdown._near_due(at10(12, 21, 35), tms), shutdown._near_due(at10(13, 21, 35), tms), wk_got, snq),
        (True, False, [True, False, True, (False, True), True, False, ["09:00"], ([], ["21:30"]), True, (False, True, True), (False, True)],
         [to_ev, 1110.0, to_ev, 1110.0, 120.0, 3600.0]))

    # next_deadline + debug window
    tnd = _relay_env(); and_ = tnd / "AUTO-MAS"
    wq = lambda m: write_mas_yaml(and_, scripts=[], queues=[mas_queue(f"q{i}", {"Name": nm, "TimeEnabled": True}, times=[(str(n), {"Enabled": True, "Time": t}) for n, t in enumerate(ts)], items=[("0", {"ScriptId": "s0"})]) for i, (nm, ts) in enumerate(m.items())])
    wq({"早班": ["09:00"], "晚班": ["21:30"]})
    bld = lambda: _engine(state_dir=tmpdir(), source=_NoSource(), _scripts_running=lambda: False)
    at9 = lambda h, m, d=8: datetime(2026, 9, d, h, m, tzinfo=SERVER_TZ)
    e1 = bld(); w1, r1 = e1.next_deadline(at9(8, 0)); w1b = e1.next_deadline(at9(9, 10))[0]; e1._missed_alerted.add("2026-09-08/早班/09:00"); w1c = e1.next_deadline(at9(9, 10))[0]
    e2 = bld(); d2a = e2.next_deadline(at9(21, 0)); e2.state.mark_report_sent("2026-09-08"); d2b = e2.next_deadline(at9(21, 0))
    e3 = bld(); bad144 = [f"{h}:{m}" for h in range(24) for m in (0, 1, 29, 30, 31, 59) if (g := e3.next_deadline(at9(h, m))) is None or g[0] <= at9(h, m)]
    e4 = bld(); e4._shutdown_issued = True; sdn = e4.next_deadline(at9(9, 0)); e4._shutdown_issued_at = at9(9, 0)
    sd1, sd2 = e4.next_deadline(at9(9, 1)), e4.next_deadline(at9(9, 0) + timedelta(minutes=ISSUED_STUCK_MIN))
    wq({"早班": ["07:15"], "晚班": ["21:30"]}); wmv, rmv = bld().next_deadline(at9(6, 0))
    wq({"早班": ["坏掉的时刻"], "晚班": ["21:30"]}); wbd = bld().next_deadline(at9(6, 0))
    wq({"早班": ["09:00"], "晚班": ["21:30"]}); e7 = bld(); st7 = echofarm._store(e7.cfg.state_dir)
    st7.set("queues", "echo_farm", {"boss": 1, "name": "天傀劫煞", "until": at9(8, 30).strftime("%Y-%m-%d %H:%M"), "started": at9(6, 2).strftime("%Y-%m-%d %H:%M"), "saved": {}})
    we1, re1 = e7.next_deadline(at9(7, 0)); we2, re2 = e7.next_deadline(at9(8, 29)); st7.pop("queues", "echo_farm")
    ats = lambda s: datetime.strptime(s, "%Y-%m-%d %H:%M").replace(tzinfo=SERVER_TZ); td = tmpdir(); sd = StateStore(td)
    okd, _ = modes.set_debug(td, 1, now=ats("2026-08-22 21:00")); u1 = modes.debug_until(td)
    acts = [modes.debug_active(td, ats(s)) for s in ("2026-08-22 23:30", "2026-08-23 00:10", "2026-08-23 08:29", "2026-08-23 08:31")]
    modes.set_debug(td, 1, now=ats("2026-08-23 10:00")); u2 = modes.debug_until(td); modes.set_debug(td, 2, now=ats("2026-08-22 21:00")); u3 = modes.debug_until(td)
    fc = [(sd.set("modes", "debug_until", v), modes.debug_active(td, ats(w)))[1] for v, w in (("2026-08-22", "2026-08-23 00:01"), ("???", "2026-08-23 12:00"))]
    modes.set_debug(td, off=True); offa = modes.debug_active(td, ats("2026-08-22 22:00"))
    sd.set("modes", "shutdown_skipped", "2026-10-14:3"); modes.set_debug(td, off=True); skk = sd.get("modes", "shutdown_skipped")
    modes.set_debug(td, off=True, release_skip=True); skr = sd.get("modes", "shutdown_skipped")
    sd.set("modes", "shutdown_skipped", "2026-10-14:3|debug"); modes.set_debug(td, off=True); skd = sd.get("modes", "shutdown_skipped")
    os.environ["ARK_STATE_DIR"] = str(td); sd.set("modes", "shutdown_skipped", "2026-10-14:3"); okc, _ = commands.apply_command({"action": "debug_mode", "off": True, "confirmed": True})
    check("next_deadline & debug_window", (
        w1, "早班" in r1 and "检查点" not in r1, w1b, w1c.hour >= 21, d2a, d2b[0] is not None and d2b[1] != "日报截止",
        bad144, e3.next_deadline(at9(23, 59))[0].date(), sdn, sd1 and sd1[0], sd2, wmv, "07:15" in rmv, wbd is not None,
        "刷声骸" in re1, (we1 - at9(7, 0)).total_seconds() / 60.0, "收工" in re2, we2.strftime("%H:%M"), "刷声骸" in bld().next_deadline(at9(7, 0))[1],
        okd, u1, acts, u2, u3, fc, offa, skk, skr, skd, okc, sd.get("modes", "shutdown_skipped")),
        (at9(9, 0) + timedelta(minutes=MISSED_GRACE_MIN), True, at9(9, 0) + timedelta(minutes=MISSED_GRACE_MIN), True,
         (at9(21, 30), "日报截止"), True, [], at9(0, 0, d=9).date(), None, at9(9, 0) + timedelta(minutes=ISSUED_STUCK_MIN), None,
         at9(7, 15) + timedelta(minutes=MISSED_GRACE_MIN), True, True, True, float(echofarm.RESTART_QUIET_MINUTES), True, "08:30", False,
         True, "2026-08-23 08:30", [True, True, True, False], "2026-08-23 21:10", "2026-08-23 21:10", [True, True], False, "2026-10-14:3", None, None, True, None))


def _part_runwatch_and_limits():
    """Timeout alerts, the one timeout table, attempt start, overrun replay (stall / per-script cap / shift cap / late / terminal), run_limit, run-probe."""
    tmp = _relay_env(); am = tmp / "AUTO-MAS"; (am / "debug").mkdir(parents=True)
    write_mas_yaml(am, scripts=[], queues=[mas_queue(u, {"Name": n, "TimeEnabled": True}, times=[("0", {"Enabled": True, "Time": t})], items=[("0", {"ScriptId": "s0"})])
                                           for u, n, t in ((MORNING_UID, "早班", "09:00"), (EVENING_UID, "晚班", "21:30"))])
    from ark_relay.core import collector, texts
    from ark_relay.core import engine as eng
    from ark_relay.core import plan as _plan
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.core.notify import route_of
    from ark_relay.features import commands, errwatch, runwatch, trigger
    from ark_relay.features import queues as qmod
    _fast_yaml()

    applog = am / "debug" / "app.log"
    lns = [
        "2026-10-01 09:18:20.376 | INFO | OK-WW 自动代理 | 用户 wuwa - 尝试次数: 1/3",
        "2026-10-01 09:18:20.701 | INFO | OK-WW 自动代理 | 启动 OK-WW 进程: ok-ww.exe",
        "2026-10-01 11:20:12.246 | INFO | OK-WW 自动代理 | OK-WW 任务结果: OK-WW 运行超时, 日志锁已释放",
        "2026-10-01 11:20:12.255 | WARNING | OK-WW 自动代理 | 用户 wuwa - OK-WW 代理异常: OK-WW 运行超时",
        "2026-10-01 11:20:22.291 | INFO | OK-WW 自动代理 | 用户 wuwa - 尝试次数: 2/3",
        "2026-10-01 13:21:12.400 | INFO | OK-WW 自动代理 | OK-WW 任务结果: OK-WW 运行超时, 日志锁已释放",
        "2026-10-01 13:21:22.468 | INFO | OK-WW 自动代理 | 用户 wuwa - 尝试次数: 3/3",
        "2026-10-01 15:23:06.615 | INFO | OK-WW 自动代理 | OK-WW 任务结果: OK-WW 运行超时, 日志锁已释放",
        "2026-10-01 15:23:07.031 | INFO | MaaEnd 自动代理 | 用户 endfield - 原配置阶段尝试次数: 1/3",
        "2026-10-01 16:10:00.012 | INFO | MaaEnd 自动代理 | MaaEnd 任务结果: MaaEnd 进程超时, 日志锁已释放",
        "2026-10-01 16:10:02.996 | INFO | MaaEnd 自动代理 | 用户 endfield - 原配置阶段尝试次数: 2/3"]
    at = lambda h, m, d=1, mo=10: datetime(2026, mo, d, h, m, tzinfo=SERVER_TZ)
    wlog = lambda up, fr=0, md="w": applog.open(md, encoding="utf-8").write("".join(x + "\n" for x in lns[fr:up]))
    bld = lambda: _engine(state_dir=tmpdir(), source=_NoSource(), _scripts_running=lambda: False)
    als = lambda e: [(t, b) for t, b, a in e.notifier.sent if a]

    # 1. Timeout push / stale / notifier fail / gave-up WARNING / rotation
    wlog(4); e = bld(); e._run_watch(at(11, 21)); g1 = als(e)
    wlog(8, 4, "a"); e._run_watch(at(13, 22)); e._run_watch(at(15, 24)); e._run_watch(at(15, 25)); g3 = als(e)
    wlog(11, 8, "a"); e._run_watch(at(16, 11)); g4 = als(e)
    e2 = bld(); e2._run_watch(at(17, 30)); wlog(4); e3 = bld(); e3.notifier.fail = True; e3._run_watch(at(11, 21)); af = als(e3)
    e3.notifier.fail = False; e3._run_watch(at(11, 22))
    said = []; hrw = type("H", (logging.Handler,), {"emit": lambda s, r: said.append((r.levelno, r.getMessage()))})(); runwatch.log.addHandler(hrw)
    e3b = bld(); e3b.notifier.fail = True; e3b._run_watch(at(11, 21)); said.clear(); e3b._run_watch(at(12, 0))
    gu = [m for lv, m in said if lv == logging.WARNING and "不再重试" in m]; said.clear(); e3b._run_watch(at(12, 1))
    str_ = runwatch.check_timeouts(e3b, [runwatch.Timeout(at(9, 0), "MAA", "进程超时")], at(12, 0)); gu2 = [m for lv, m in said if "不再重试" in m]
    runwatch.log.removeHandler(hrw); wlog(0); e4 = bld(); e4._run_watch(at(11, 0)); wlog(4); e4._run_watch(at(11, 21))
    check("timeout watch", (
        len(g1), "鸣潮（OK-WW）" in g1[0][0] and "第 1/3 次跑超时：09:18 开跑，11:20" in g1[0][1] and "再试 2 次" in g1[0][1],
        len(g3), "第 2/3 次跑超时：11:20 开跑，13:21" in g3[1][1], "第 3/3 次跑超时" in g3[2][1] and "这已是最后一次" in g3[2][1],
        any("不重复报" in b for _, b in g3), len(g4), "终末地（MaaEnd）" in g4[3][0] and "第 1/3 次跑超时：15:23 开跑，16:10" in g4[3][1],
        als(e2), af, len(als(e3)), len(gu) == 1 and "OK-WW 11:20" in gu[0], str_, gu2, len(als(e4))),
        (1, True, 3, True, True, False, 4, True, [], [], 1, True, [], [], 1))

    # 2. 一张阈值表、_timed_out、这一次尝试从哪算（AUTO-MAS 重试时重新算，#138）、轮到谁（_since_others，#176 真时刻）
    t11 = lambda h, m, s=0, d=5: datetime(2026, 11, d, h, m, s, tzinfo=SERVER_TZ)
    tbl = (runwatch.stall_min("MAA", "开游戏"), runwatch.stall_min("MaaEnd", "运行"), runwatch.stall_min("OK-WW", "开着、日志不动"),
           runwatch.stall_min("MAA"), runwatch.stall_min("新脚本"), runwatch.task_hard_cap("MaaEnd"), runwatch.task_hard_cap("新脚本"), runwatch.SHIFT_HARD_CAP_MIN)
    to_ = (runwatch._timed_out({"ok": True, "raw": {"maaend_result": "MaaEnd 进程超时", "maaend_done_then_hung": True}}),
           runwatch._timed_out({"ok": True, "raw": {"maa_result": "MAA 进程超时"}}), runwatch._timed_out({"ok": True, "raw": {"maaend_result": "Success!"}}),
           runwatch._timed_out({"ok": False, "failed_tasks": ["OK-WW 运行超时"]}), runwatch._timed_out({"ok": False, "failed_tasks": ["没进游戏"]}))
    ap = runwatch.AppLog(None); ea = types.SimpleNamespace(_applog=ap)
    ap.feed(["2026-11-05 09:00:50.100 | INFO | MAA 自动代理 | 用户 arknights - 尝试次数: 1/3",
             "2026-11-05 09:48:12.200 | INFO | MAA 自动代理 | 用户 arknights - 尝试次数: 2/3"])
    att = (runwatch._attempt_start(ea, "MAA", t11(9, 0)), runwatch._attempt_start(ea, "MAA", t11(21, 30)),
           runwatch._attempt_start(ea, "MaaEnd", t11(9, 0)), runwatch._attempt_start(types.SimpleNamespace(), "MAA", t11(9, 0)))
    hm16 = lambda h, m, s=0: datetime(2026, 11, 16, h, m, s, tzinfo=SERVER_TZ); m16 = hm16(9, 0)
    r16 = lambda *rs: [{"script": s, "started": a.isoformat(), "finished": b.isoformat(), "ok": True} for s, a, b in rs]
    a1035 = r16(("MAA", hm16(9, 0, 30), hm16(9, 17)), ("OK-WW", hm16(9, 19), hm16(10, 12, 48)))
    bh = r16(("MAA", hm16(9, 0, 30), hm16(9, 17))) + [{"script": "OK-WW", "started": hm16(9, 20).isoformat(), "finished": hm16(9, 40).isoformat(), "ok": True, "raw": {"hand_started": True}}]
    so = (runwatch._since_others(a1035, m16, m16, "MaaEnd"), runwatch._since_others(a1035, m16, m16, "OK-WW"), runwatch._since_others([], m16, m16, "MAA"),
          runwatch._since_others(bh, m16, m16, "MaaEnd"), runwatch._since_others(r16(("MAA", hm16(8, 0), hm16(8, 30))), m16, m16, "MaaEnd"))
    # 真账本（10-05/10-08/10-12 三个早班）：每一次尝试都没到它的硬上限，整班也没到整班上限，新规则下都不会报
    fch = fx_dir(RELAY, "fixtures") / "runwatch-chain-1005-1012"; real = []
    for d in (5, 8, 12):
        rs = [json.loads(x) for x in (fch / f"ledger-2026-10-{d:02d}-morning.jsonl").read_text(encoding="utf-8").splitlines() if x.strip()]
        mins = lambda a, b: (runwatch._parse(b) - runwatch._parse(a)).total_seconds() / 60
        real.append((all(mins(r["started"], r["finished"]) < runwatch.task_hard_cap(r["script"]) for r in rs),
                     round(mins(datetime(2026, 10, d, 9, 0, tzinfo=SERVER_TZ).isoformat(), max(r["finished"] for r in rs)))))
    check("one timeout table, _timed_out, attempt start (#138), whose turn (#176), real mornings under the caps", (tbl, to_, att, so, real),
          ((5, 10, 15, 20, 20, 120, 180, 300), (True, True, False, True, False), (t11(9, 48, 12), t11(21, 30), t11(9, 0), t11(9, 0)),
           (hm16(10, 12, 48), hm16(9, 17), m16, hm16(9, 17), m16), [(True, 151), (True, 133), (True, 169)]))

    # 3. 卡住/硬上限按真事件时刻重放：#176、#155 慢周一不报，#138 重试重新算，10-01 OK-WW 三次超时撞整班上限，
    #    日志不动 20 分钟算卡住，#151 晚开跑从它自己建起算，人手动开的不算这一班，终末任务排在前面也找对
    trig = {"v": "timed"}               # 这些任务在运行快照里的触发原因（mkl 按要测的改）
    mk_t = lambda tid, sr, q=MORNING_UID, inf=None, lg=None: {"taskId": tid, "mode": "AutoProxy", "trigger": trig["v"], **({"queueId": q} if q else {}), **({"log": lg} if lg else {}),
                                                              "task": {**({"info": inf} if inf else {}), "scripts": {"order": [{"uid": f"s{i}"} for i in range(len(sr))], "data": {f"s{i}": {"info": {"name": k, "status": v}} for i, (k, v) in enumerate(sr)}}}}
    snp = lambda ow, me, q=MORNING_UID: {"tasks": [mk_t("8f47a684", [("MAA", "完成"), ("OK-WW", ow), ("MaaEnd", me)], q, lg="正在启动游戏...")]}
    step = [0]
    def prog(sr, q=MORNING_UID):        # 日志每问一次就多一行：一直在推进
        def f(): step[0] += 1; return {"tasks": [mk_t("8f47a684", sr, q, lg=f"第 {step[0]} 步")]}
        return f
    ov_t = lambda e: [b for t, b, a in e.notifier.sent if a and t.startswith("⏰")]
    rwin, rsnp = eng.config.IS_WINDOWS, eng._automas_snapshot; eng.config.IS_WINDOWS = True; wlog(0)
    try:
        replay = {}
        for name, day0, rows, sr, moments, app in (
                ("#176", hm16(0, 0), [("MAA", hm16(9, 0, 30), hm16(9, 17)), ("OK-WW", hm16(9, 19), hm16(10, 12, 48))],
                 [("MAA", "完成"), ("OK-WW", "完成"), ("MaaEnd", "运行")], [hm16(10, 35), hm16(11, 19), hm16(12, 12), hm16(12, 13), hm16(12, 14)], []),
                ("#155", t11(0, 0, d=9), [("MAA", t11(9, 0, 30, d=9), t11(9, 9, d=9)), ("OK-WW", t11(9, 10, d=9), t11(10, 1, d=9))],
                 [("MAA", "完成"), ("OK-WW", "完成"), ("MaaEnd", "运行")], [t11(10, 51, d=9), t11(11, 2, d=9)], []),
                ("#138", t11(0, 0), [], [("MAA", "运行"), ("OK-WW", "等待"), ("MaaEnd", "等待")], [t11(9, 50), t11(10, 31), t11(10, 57), t11(11, 18), t11(11, 19)],
                 ["2026-11-05 09:00:50.100 | INFO | MAA 自动代理 | 用户 arknights - 尝试次数: 1/3",
                  "2026-11-05 09:48:12.200 | INFO | MAA 自动代理 | 用户 arknights - 尝试次数: 2/3"]),
                ("10-01", at(0, 0), [("MAA", at(9, 0), at(9, 18))], [("MAA", "完成"), ("OK-WW", "运行"), ("MaaEnd", "等待")], [at(13, 30), at(13, 59), at(14, 0)], lns[:7])):
            applog.write_text("".join(x + "\n" for x in app), encoding="utf-8")
            er = bld(); _write_ledger(er.state, day0, rows) if rows else None; eng._automas_snapshot = prog(sr); got = []
            for n in moments: er._run_watch(n); got.append(len(ov_t(er)))
            replay[name] = (got, ov_t(er)[-1] if ov_t(er) else "")
        wlog(0); es = bld(); eng._automas_snapshot = lambda: snp("等待", "等待", EVENING_UID)
        stall = [(es._run_watch(n), len(ov_t(es)))[1] for n in (at(22, 18), at(22, 37), at(22, 38))]
        e6 = bld()
        for fn in (lambda: snp("异常", "完成"), lambda: snp("运行", "等待", "other"), lambda: None): eng._automas_snapshot = fn; e6._run_watch(at(13, 30)); e6._run_watch(at(15, 0))
        lat = datetime(2026, 10, 2, 0, 52, 21, tzinfo=SERVER_TZ); lt = lambda h, m, s=0: datetime(2026, 10, 2, h, m, s, tzinfo=SERVER_TZ)
        def mkl(nd=lat, cr=lat, sr="manual", extra=""):
            el = bld(); _write_ledger(el.state, at(0, 0), [("MAA", at(21, 30), at(21, 31))]); trig["v"] = sr
            applog.write_text(extra, encoding="utf-8")
            trigger.note_dispatch(el.cfg.state_dir, "run_now 晚班", now=nd)
            trigger.remember(el.cfg.state_dir, {"tasks": [mk_t("8f47a684", [])]}, cr + timedelta(seconds=1)); return el   # 建好下一跳就看见
        eng._automas_snapshot = prog([("MAA", "完成"), ("OK-WW", "运行"), ("MaaEnd", "等待")], EVENING_UID)
        el0 = mkl(); late = []
        for n in (lt(0, 52, 28), lt(1, 42), lt(3, 22), lt(3, 23)): el0._run_watch(n); late.append(len(ov_t(el0)))
        el2 = mkl(extra="2026-10-02 01:10:00.000 | INFO | OK-WW 自动代理 | 用户 wuwa - 尝试次数: 2/3\n"); retry = []
        for n in (lt(1, 11), lt(3, 23), lt(3, 39), lt(3, 40)): el2._run_watch(n); retry.append(len(ov_t(el2)))
        el3 = mkl(cr=datetime(2026, 10, 1, 21, 30, 0, 780000, tzinfo=SERVER_TZ), sr="timed"); el3._run_watch(lt(0, 0)); el3._run_watch(lt(0, 1))
        el4 = mkl(nd=lat - timedelta(hours=2)); el4._run_watch(lt(3, 23)); el4._run_watch(lt(5, 0)); wlog(0)
        trig["v"] = "timed"
        o58, l58 = mk_t("o58", [("MAA", "完成"), ("OK-WW", "异常"), ("MaaEnd", "完成")]), mk_t("l58", [("MAA", "完成"), ("OK-WW", "运行"), ("MaaEnd", "等待")])
        o59, c59, l59 = mk_t("o59", [("MAA", "完成"), ("MaaEnd", "完成")], None, {"name": "早班", "mode": "AutoProxy", "status": "success"}), mk_t("c59", [], None, {"name": "早班", "mode": "AutoProxy", "status": "cancelled"}), mk_t("l59", [("MAA", "完成"), ("MaaEnd", "运行")], None, {"name": "早班", "mode": "AutoProxy", "status": "running"})
        qt = (runwatch._queue_task({"tasks": [o58, l58]}, MORNING_UID, "早班") is l58, runwatch._queue_task({"tasks": [o59, c59, l59]}, MORNING_UID, "早班") is l59,
              runwatch._queue_task({"tasks": [o58]}, MORNING_UID, "早班") is o58, runwatch._queue_task({"tasks": [mk_t("x", [("MAA", "运行")], "oth", {"name": "早班", "status": "running"})]}, MORNING_UID, "早班"))
        ovt = []
        for ts_, ws in (([o58, l58], "OK-WW 运行"), ([o59, c59, l59], "MaaEnd 运行"), ([o58, o59, c59], None)):
            et = bld(); eng._automas_snapshot = lambda ts_=ts_: {"tasks": ts_}; et._run_watch(at(12, 30)); gt = als(et)
            ovt.append(([t for t, _ in gt], ws is None or (bool(gt) and ws in gt[0][1])))
    finally:
        eng.config.IS_WINDOWS, eng._automas_snapshot = rwin, rsnp
    e8 = bld(); e8._scripts_running = lambda: True; dr = e8.next_deadline(at(10, 0)); e8._scripts_running = lambda: False; di = e8.next_deadline(at(10, 0))
    odd = tmp / "odd"; write_mas_yaml(odd, queues=[mas_queue("q1", {"Name": "早班", "TimeEnabled": True}, times=[("0", {"Enabled": True, "Time": "09:00:00"}), ("1", {"Enabled": True, "Time": "nine"})], items=[("0", {"ScriptId": "s0"})])])
    wg = Grab(); _plan.log.addHandler(wg); getattr(_plan, "_last_error", {}).clear()
    omo = [(h, du.strftime("%H:%M")) for _, h, du in runwatch._latest_runs(types.SimpleNamespace(cfg=types.SimpleNamespace(automas_dir=odd)), at(12, 0, 10))]
    list(runwatch._latest_runs(types.SimpleNamespace(cfg=types.SimpleNamespace(automas_dir=odd)), at(12, 0, 10)))
    _plan.log.removeHandler(wg)
    b176, b138, b01 = replay["#176"][1], replay["#138"][1], replay["10-01"][1]
    check("overrun replay: #176/#155 quiet, #138 retry, 10-01 shift cap, stall, late #151, hand-started, terminal, 1m wake, odd time", (
        [replay[k][0] for k in ("#176", "#155", "#138", "10-01")],
        "MaaEnd 这一次已跑 120 分钟，过了它一次最多给的 120 分钟" in b176 and "早班 09:00 开跑" in b176 and "MaaEnd 运行" in b176,
        "MAA 这一次已跑 91 分钟，过了它一次最多给的 90 分钟" in b138, "整班已跑 300 分钟，过了一班最多给的 300 分钟" in b01 and "OK-WW 运行" in b01,
        stall, "OK-WW 日志和任务状态已经 20 分钟没推进" in ov_t(es)[0] and "AUTO-MAS 最后一句：正在启动游戏..." in ov_t(es)[0],
        als(e6), late, "晚班排的是 21:30，这趟 00:52 才开跑，到现在 03:23 还没跑完，已跑 150 分钟" in ov_t(el0)[0] and "OK-WW 这一次已跑" in ov_t(el0)[0],
        retry, len(ov_t(el3)), "晚班 21:30 开跑" in ov_t(el3)[0] and "才开跑" not in ov_t(el3)[0], ov_t(el4), qt, ovt,
        dr and dr[0] == at(10, 0) + timedelta(seconds=60), bool(di) and di[0] == at(10, 0) + timedelta(seconds=60), omo, sum("nine" in w for w in wg.lines)),
        ([[0, 0, 0, 1, 1], [0, 0], [0, 0, 0, 0, 1], [0, 0, 1]], True, True, True, [0, 0, 1], True, [], [0, 0, 0, 1], True,
         [0, 0, 0, 1], 1, True, [], (True, True, True, None), [(["⏰ 早班超时还没跑完"], True), (["⏰ 早班超时还没跑完"], True), ([], True)],
         True, False, [("09:00", "09:00")], 1))

    # 4. run_limit guard + run-probe.py
    st = {"limit": 1, "up": True, "ref": "", "w": 0, "r": 0, "dupe": False, "nokey": False}
    def fbe():
        st["r"] += 1
        if not st["up"]: return None, ""
        d = {"se": {"Info": {"Name": "MaaEnd"}, "Run": {} if st["nokey"] else {"RunTimesLimit": st["limit"]}}, "sa": {"Info": {"Name": "MAA"}, "Run": {"RunTimesLimit": 3}}}
        if st["dupe"]: d["se2"] = {"Info": {"Name": "maaend"}, "Run": {"RunTimesLimit": 3}}
        return {"data": d}, ""
    def fwr(rp, sc, pt, vl):
        st["w"] += 1; require("run_limit target", (sc, pt, vl) == ("MaaEnd", "Run.RunTimesLimit", 1))
        if st["ref"]: return False, "调度程序没有接受这次修改：" + st["ref"]
        st["limit"] = vl; return True, "失败重试上限 3 → 1（调度程序已确认）"
    rrs = []; hrl = type("H", (logging.Handler,), {"emit": lambda s, r: rrs.append(r)})()
    qmod.log.addHandler(hrl); qmod.log.setLevel(logging.DEBUG)
    commands._backend_scripts, commands._script_item_via_api = fbe, fwr
    e_ok = types.SimpleNamespace(notifier=_Notes()); r1 = (qmod.SCRIPT, qmod.PATH, qmod.LIMIT, qmod.step(e_ok), st["w"], e_ok.notifier.sent)
    st["limit"] = 3; rrs.clear(); r2 = (qmod.step(e_ok), st["w"], st["limit"], e_ok.notifier.sent, [(r.levelname, "改回 1" in r.getMessage()) for r in rrs])
    eb = types.SimpleNamespace(notifier=_Notes()); st.update(limit=3, ref="正在运行，无法更新配置项", w=0); b1 = (qmod.step(eb), eb.notifier.sent)
    st["ref"] = ""; b2 = (qmod.step(eb), st["limit"], eb.notifier.sent)
    eer = types.SimpleNamespace(notifier=_Notes()); st.update(limit=3, ref="写入失败: 连接被拒绝", w=0); rrs.clear()
    er1 = (qmod.step(eer), [(t, a) for t, _, a in eer.notifier.sent], route_of(texts.RUN_LIMIT_STUCK, alert=True), "连接被拒绝" in eer.notifier.sent[0][1], [(r.levelname, getattr(r, errwatch.PUSHED, False)) for r in rrs])
    enf = types.SimpleNamespace(notifier=_Notes()); enf.notifier.fail = True; rrs.clear(); qmod.step(enf); nfa = [getattr(r, errwatch.ALARM, (None,))[0] for r in rrs]
    st.update(ref="", limit=3, up=False, w=0); edn = types.SimpleNamespace(notifier=_Notes()); dn1 = (qmod.step(edn), st["w"], edn.notifier.sent); st["up"] = True
    kdr = []
    for k, w in (("nokey", "没有「失败重试上限」"), ("dupe", "有 2 个")):
        ek = types.SimpleNamespace(notifier=_Notes()); st.update(limit=3, w=0, **{k: True})
        kdr.append((qmod.step(ek), st["w"], [(t, a, w in b) for t, b, a in ek.notifier.sent])); st[k] = False
    eg1, eg2 = eng.Engine.__new__(eng.Engine), eng.Engine.__new__(eng.Engine); eg1.notifier, eg2.notifier = _Notes(), _Notes()
    st.update(limit=1, r=0)
    for _ in range(5): eg1._run_limit_guard()
    rd1 = st["r"]; st.update(limit=3, ref="正在运行，无法更新配置项", r=0); eg2._run_limit_guard(); eg2._run_limit_guard(); st["ref"] = ""; eg2._run_limit_guard(); eg2._run_limit_guard()
    qmod.log.removeHandler(hrl); bt = texts.run_limit_stuck_body("终末地", 3, 1, "x")
    spec = importlib.util.spec_from_file_location("run_probe", ROOT / "scripts" / "windows" / "run-probe.py")
    prb = importlib.util.module_from_spec(spec); spec.loader.exec_module(prb); prb.HISTORY = str(fx_dir(Path(__file__), "fixtures") / "automas-runprobe"); sys.argv = ["run-probe.py", "2026-10-13"]
    rpr = {s: (t, k, o, json.loads(r)) for t, s, k, o, r in (ln.split("|", 4) for ln in _out(prb.main)[1].splitlines())}
    check("run_limit & run-probe", (
        r1, r2, b1, b2, er1, nfa, dn1, kdr, rd1, st["r"], "RunTimesLimit" in bt or "3 次" in bt,
        rpr.get("MaaEnd-05-59-12"), rpr.get("MaaEnd-05-13-19"), rpr.get("MaaEnd-05-29-15", ("",) * 4)[:3], rpr.get("MAA-05-00-23", ("",) * 4)[:3],
        [prb.judge("MaaEnd", x) for x in ("[更新] 跳过更新", "[更新] MaaEnd 更新失败，已停止后续任务: x", "[日常] Success!", "[新阶段] Success!")],
        (prb.STAGE_LABELS, prb.UPDATE_LABEL, prb.UPDATE_FINE)),
        (("MaaEnd", "Run.RunTimesLimit", 1, True, 0, []), (True, 1, 1, [], [("INFO", True)]), (False, []), (True, 1, []),
         (True, [(texts.RUN_LIMIT_STUCK, True)], "group", True, [("WARNING", True)]), [texts.RUN_LIMIT_STUCK], (False, 0, []),
         [(True, 0, [(texts.RUN_LIMIT_STUCK, True, True)])] * 2, 1, 3, False, ("UPD", "MaaEnd", "1", "[更新] Success!"),
         ("REC", "MaaEnd", "1", "Success!"), ("REC", "MaaEnd", "0"), ("REC", "MAA", "1"),
         [("UPD", "1"), ("REC", "0"), ("REC", "1"), ("REC", "0")], (collector._STAGE_LABELS, collector._UPDATE_LABEL, collector._UPDATE_FINE)))


def _part_shiftcheck_and_missed_runs():
    """shiftcheck judge/summary/maybe_run/daily_lines/split_test, missed runs, weekdays, handover grace, midnight dedup."""
    from ark_relay.core import ledger, texts
    from ark_relay.core import plan as _plan
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.core.engine import Engine
    from ark_relay.core.statestore import StateStore
    from ark_relay.features import handle, modes, selfcheck, shutdown
    _fast_yaml()

    # 1. shiftcheck
    bn = lambda cs, nm: next(c for c in cs if c.name == nm)
    gr = selfcheck.judge("", False, False, "", [])
    rd = selfcheck.judge(texts.annihilation_off_body("明日方舟 · 剿灭"), True, True, "2026-10-11 20:50",
                         [{"since": "2026-10-11 09:12:00", "until": "2026-10-11 09:40:00"}, {"since": "2026-10-11 10:00:00", "until": None}])
    rl, un, tks = selfcheck.summary("早班", rd), selfcheck.judge(None, False, False, "", []), inspect.getsource(Engine.tick)
    srecs = []; hs = type("H", (logging.Handler,), {"emit": lambda s, r: srecs.append(r)})()
    selfcheck._log_shiftcheck.addHandler(hs); selfcheck._log_shiftcheck.setLevel(logging.DEBUG)
    td = tmpdir(); (td / "automas" / "config").mkdir(parents=True); d1 = datetime(2026, 10, 11, 21, 30, tzinfo=SERVER_TZ); st = StateStore(td)
    gt = lambda s: types.SimpleNamespace(switch_off_line=lambda now=None: s)
    es = types.SimpleNamespace(cfg=types.SimpleNamespace(state_dir=td, automas_dir=td / "automas"), state=types.SimpleNamespace(store=st, dir=td),
                               _annihilation=gt(""), _handled_any=True, _last_round_manual=lambda nw, en: False)
    def ssh(nm, da, ks, ran=None):
        shutdown._shift_queues = lambda e, n, b: [{"name": nm, "due": da, "kinds": ks}]; es._boot_time = lambda nw: da - timedelta(minutes=15)
        es._recent_entries = lambda nw: [{"script": k, "started": (da + timedelta(minutes=1)).isoformat()} for k in (ran or ["MAA"])]
    rsq = shutdown._shift_queues
    try:
        ssh("晚班", d1, ["MAA"]); gok, gdup = selfcheck.maybe_run(es, d1 + timedelta(hours=1)), selfcheck.maybe_run(es, d1 + timedelta(hours=1, minutes=1))
        s1, mk1 = [(r.levelno, r.getMessage()) for r in srecs], StateStore(td).get("marks", selfcheck.MARK)
        d2 = datetime(2026, 10, 12, 5, 0, tzinfo=SERVER_TZ); ssh("早班", d2, ["MAA"]); es._annihilation = gt(texts.annihilation_off_body("明日方舟 · 剿灭"))
        st.set("modes", "skip_next_shutdown", True); st.set("modes", "debug_until", "2099-01-01 00:00")
        (td / "test-windows.json").write_text('[{"since":"2026-10-12 04:50:00","until":null}]', encoding="utf-8"); srecs.clear()
        gred = selfcheck.maybe_run(es, d2 + timedelta(hours=2)); s2 = [(r.levelno, r.getMessage().startswith("收工体检（早班）4 项里 2 项不对")) for r in srecs]
        d3 = d2 + timedelta(hours=16, minutes=30); lat = d3 + timedelta(hours=1); ssh("晚班", d3, ["MAA", "OK-WW"]); ginc = selfcheck.maybe_run(es, lat)
        srecs.clear(); ssh("晚班", d3, ["MAA", "OK-WW"], ["MAA", "OK-WW"]); es._last_round_manual = lambda nw, e: True
        gman = selfcheck.maybe_run(es, lat); selfcheck.maybe_run(es, lat + timedelta(minutes=1)); sman = [(r.levelno, r.getMessage()) for r in srecs]
        dlm = selfcheck.daily_lines("2026-10-12", "10-12 22:31:05 INFO    ark.shiftcheck  " + srecs[0].getMessage() + "\n")[2:]
        es._last_round_manual, es._handled_any = lambda nw, e: False, False; gnh = selfcheck.maybe_run(es, lat)
        es._handled_any, es._boot_time = True, lambda nw: None; gnb = selfcheck.maybe_run(es, lat)
        es._boot_time, shutdown._shift_queues = lambda nw: d3 - timedelta(minutes=15), lambda e, n, b: []; gnq = selfcheck.maybe_run(es, lat)
        d4 = d3 + timedelta(hours=8); ssh("?", d4, ["MAA"]); srecs.clear(); selfcheck.maybe_run(es, d4 + timedelta(hours=1)); uok = bool(srecs) and srecs[0].getMessage().startswith("收工体检（早班）")
        ssh("晚班", d3, ["MAA", "OK-WW"], ["MAA", "OK-WW"]); rrd, selfcheck.read = selfcheck.read, lambda e, n: 1 / 0; srecs.clear()
        try: gcr = selfcheck.maybe_run(es, lat)
        finally: selfcheck.read = rrd
        scr = [(r.levelno, r.getMessage(), bool(r.exc_info)) for r in srecs]; gret, gret2 = selfcheck.maybe_run(es, lat + timedelta(minutes=1)), selfcheck.maybe_run(es, lat + timedelta(minutes=2))
    finally:
        shutdown._shift_queues = rsq; selfcheck._log_shiftcheck.removeHandler(hs)
    slog = "10-11 21:20:00 INFO    ark.service  服务模式启动\n10-11 21:21:00 INFO    ark.service  AUTO-MAS 自己起来了（等了 21 秒）\n10-11 22:31:05 INFO    ark.shiftcheck  收工体检（晚班）4 项里 1 项不对、0 项判不了：调试模式：开着\n10-10 22:31:05 INFO    ark.shiftcheck  收工体检（晚班）4 项都对\n10-11 06:40:00 INFO    ark.shiftcheck  收工体检（早班）4 项都对\n"
    dls = selfcheck.daily_lines("2026-10-11", slog)
    rr, tr = ledger.split_test([{"run_id": "t", "started": "2026-10-12T05:10:00+08:00"}, {"run_id": "s", "started": "2026-10-12T09:00:00+08:00"}], [{"since": "2026-10-12T04:50:00+08:00", "until": None}])
    check("shiftcheck full", (
        [c.ok for c in gr], [c.detail for c in gr], selfcheck.summary("晚班", gr), [c.name for c in gr if "活动关" in c.name or "作战" in c.name],
        (bn(rd, texts.SHIFTCHECK_ANNIHILATION).ok, bn(rd, texts.SHIFTCHECK_SKIP).ok, "2026-10-11 20:50" in bn(rd, texts.SHIFTCHECK_DEBUG).detail, bn(rd, texts.SHIFTCHECK_TEST_WINDOW).ok, "10:00:00" in bn(rd, texts.SHIFTCHECK_TEST_WINDOW).detail),
        bn(selfcheck.judge("", False, False, "", [{"since": "a", "until": "b"}]), texts.SHIFTCHECK_TEST_WINDOW).ok,
        rl.startswith("收工体检（早班）4 项里 2 项不对、0 项判不了："), rl.split("；你自己开着的：")[1:],
        selfcheck.summary("早班", selfcheck.judge("", True, False, "", [])), texts.plain(rl), "\n" in rl,
        bn(un, texts.SHIFTCHECK_ANNIHILATION).ok, "1 项判不了" in selfcheck.summary("晚班", un),
        0 < tks.index('"收工体检"') < tks.index('"日报"') < tks.index('"关机"'),
        [c.ok for c in gok], gdup, s1, mk1, [c.ok for c in gred], [bool(c.detail) for c in gred][1:3], s2,
        (ginc, gman, sman, dlm, gnh, gnb, gnq, uok, gcr, scr, bool(gret) and len(gret) == 4, gret2),
        dls[1], len(dls[2:]), len(selfcheck.daily_lines("2026-10-09", slog)), [x["run_id"] for x in rr], [x["run_id"] for x in tr]),
        ([True] * 4, [""] * 4, "收工体检（晚班）4 项都对", [], (False, True, True, False, True), True, True,
         [f"{texts.SHIFTCHECK_SKIP}：{texts.SHIFTCHECK_SKIP_ON}；{texts.SHIFTCHECK_DEBUG}：{texts.shiftcheck_debug_on('2026-10-11 20:50')}"],
         f"收工体检（早班）4 项都对；你自己开着的：{texts.SHIFTCHECK_SKIP}：{texts.SHIFTCHECK_SKIP_ON}", [], False, None, True, True,
         [True] * 4, None, [(logging.INFO, "收工体检（晚班）4 项都对")], d1.isoformat(), [False, True, True, False], [True, True], [(logging.WARNING, True)],
         (None, None, [(logging.INFO, "收工体检（晚班）这班没查：最近一轮是手动触发的")], ["· 收工体检（晚班）这班没查：最近一轮是手动触发的"],
          None, None, None, True, [], [(logging.ERROR, texts.shiftcheck_broken("晚班"), True)], True, None),
         "· 调度程序开机：21:21 自己起来了（等了 21 秒）", 2, 2, ["s"], ["t"]))

    # 2. Missed runs, partial queues, #190 handover grace, weekdays, midnight dedup
    tm = _relay_env()
    write_mas_yaml(tm / "AUTO-MAS", queues=[mas_queue("q1", {"Name": "Evening-MAA", "TimeEnabled": True}, times=[("t1", {"Enabled": True, "Time": "21:30"})], items=[("i1", {"ScriptId": "s1"})])],
                   scripts=[mas_script("s1", "MaaConfig", {"Info": {"Name": "arknights", "Path": r"D:\MAA-v5.1.0"}}, users=[("u1", {"Info": {"Name": "arknights"}})])])
    lm, nm, bv = tm / "state" / "ledger-2026-08-21.jsonl", _Notes(), [None]; em = _engine(nm, _boot_time=lambda nw: bv[0])
    odue, at8 = _plan.recent_due_queues, lambda h, m, s=0: datetime(2026, 8, 21, h, m, s, tzinfo=SERVER_TZ)
    def rst(*bs):
        nm.sent.clear(); em._missed_alerted.clear(); em.state.store.pop("marks", "alerted:2026-08-21")
        if bs: bv[0], em._started_at = bs
    ran = lambda *rs: _write_ledger(em.state, at8(0, 0), rs)
    sdue = lambda n, w, k: setattr(_plan, "recent_due_queues", lambda d, nw, window_minutes=120: [{"name": n, "due": w, "kinds": k}])
    try:
        m5 = [(rst(b, s), em._check_missed_runs(nw), len(nm.sent))[2] for b, s, nw in (
            (at8(21, 20), at8(21, 33), at8(22, 0)), (at8(22, 40), at8(22, 42), at8(23, 10)),
            (at8(21, 20), at8(21, 22), at8(21, 50)), (at8(21, 20), at8(21, 22), at8(21, 56)), (None, at8(21, 33), at8(22, 0)))]
        rst(at8(21, 20), at8(21, 22)); ran(("MAA", at8(21, 31), at8(22, 15))); em._check_missed_runs(at8(22, 30)); cr = len(nm.sent)
        lm.unlink(); rst(at8(21, 20), at8(21, 22))
        for _ in range(5): em._check_missed_runs(at8(22, 0))
        co = len(nm.sent); rst(at8(21, 20), at8(21, 40)); ran(("MAA", at8(21, 31), at8(21, 55))); sdue("Evening-MAA", at8(21, 30), ["MAA", "MaaEnd"])
        em._check_partial_queues(at8(23, 0), "2026-08-21", em.state.read_ledger("2026-08-21")); cp1 = len(nm.sent)
        rst(at8(23, 0), at8(21, 40)); em._check_partial_queues(at8(23, 30), "2026-08-21", em.state.read_ledger("2026-08-21")); cp0 = len(nm.sent)
        lm.unlink(); rst(at8(21, 20), at8(21, 20)); sdue("Evening-MAA", at8(21, 30), ["MAA"]); em._check_missed_runs(at8(22, 0)); af = [a for _, _, a in nm.sent]
        _plan.recent_due_queues = odue; rst()
        with mock.patch.object(modes, "debug_active", lambda *a, **k: True): em._check_missed_runs(at8(22, 0))
        cdbg = len(nm.sent); rst(at8(21, 20), at8(21, 22)); em._check_missed_runs(at8(21, 56))
        em2 = _engine(nm, _boot_time=lambda nw: at8(21, 20), _started_at=at8(22, 57), _scripts_running=lambda: False); em2._check_missed_runs(at8(23, 0)); cr1 = len(nm.sent)
        rst(); ran(("MAA", at8(21, 31), at8(21, 55))); sdue("Evening-MAA", at8(21, 30), ["MAA", "MaaEnd"])
        for ex in (em, em2): ex._script_running = lambda k: False; ex._check_partial_queues(at8(23, 0), "2026-08-21", ex.state.read_ledger("2026-08-21"))
        cr2 = len(nm.sent); _plan.recent_due_queues = odue; lm.unlink(); rrec = em._recent_entries
        rst(at8(21, 20), at8(21, 0)); em._recent_entries = lambda nw: [{"run_id": "x", "script": "OK-WW", "started": at8(21, 40).isoformat(), "ok": True, "raw": {"hand_started": "手动"}}]; em._check_missed_runs(at8(22, 0)); chs = len(nm.sent)
        rst(at8(21, 20), at8(21, 0)); em._recent_entries = lambda nw: [{"run_id": "x", "script": "MAA", "started": at8(21, 31).isoformat(), "ok": True, "raw": {"manual_stop": "停一切"}}]; em._check_missed_runs(at8(22, 0)); cms = len(nm.sent)
        em._recent_entries = rrec; rst(at8(8, 45), at8(8, 45)); ran(("MAA", at8(9, 0, 31), at8(9, 18, 54)), ("OK-WW", at8(9, 21, 11), at8(10, 24, 40)))
        sdue("早班", at8(9, 0), ["MAA", "OK-WW", "MaaEnd"]); em._script_running = lambda k: False; eh_ = em.state.read_ledger("2026-08-21")
        em._check_partial_queues(at8(10, 25, 2), "2026-08-21", eh_); ch0, ndh = len(nm.sent), em.next_deadline(at8(10, 25, 2))
        em._script_running = lambda k: k == "MaaEnd"; em._check_partial_queues(at8(10, 29, 45), "2026-08-21", eh_); ch1 = len(nm.sent)
        em._script_running = lambda k: False; em._check_partial_queues(at8(10, 29, 45), "2026-08-21", eh_); ch2 = len(nm.sent)
    finally:
        _plan.recent_due_queues = odue
    amw = _fixture_automas(tmpdir() / "AUTO-MAS"); _relay_env(amw); qcw = amw / "config" / "queues.yaml"; edw = _doc_editor(qcw.read_text(encoding="utf-8"), qcw)
    nw_ = _Notes(); ew_ = _engine(nw_, _boot_time=lambda nw: datetime(2026, 10, 13, 20, 0, tzinfo=SERVER_TZ), _started_at=datetime(2026, 10, 13, 20, 1, tzinfo=SERVER_TZ), _scripts_running=lambda: False)
    mwk = []
    for fn in (lambda d: None, lambda d: _timeset(d, EVENING_UID).update(Days=["Monday"]),
               lambda d: [d["data"][EVENING_UID]["QueueItem"]["data"][i["uid"]].setdefault("Schedule", {}).__setitem__("Days", _without("Tuesday")) for i in d["data"][EVENING_UID]["QueueItem"]["order"]]):
        edw(fn); nw_.sent.clear(); ew_._missed_alerted.clear(); ew_._check_missed_runs(datetime(2026, 10, 13, 22, 10, tzinfo=SERVER_TZ)); mwk.append(len(nw_.titles(texts.not_run("晚班"))))
    yd, td_ = "2026-11-25", "2026-11-26"; t11 = lambda d, h, m: datetime(2026, 11, d, h, m, tzinfo=SERVER_TZ); bmd, kmd = t11(25, 21, 20), "漏跑|2026-11-25/Evening-MAA/21:30/MaaEnd"
    def mkmd(sd, n):
        e = _engine(n, state_dir=sd, _boot_time=lambda nw: bmd, _started_at=bmd, _script_running=lambda k: False)
        e.cfg.automas_dir, e.cfg.partial_grace, e.cfg.partial_window = None, 60, 240; return e
    def mmd(e, du): _write_ledger(e.state, du, [("MAA", du + timedelta(minutes=1), du + timedelta(minutes=20))]); sdue("Evening-MAA", du, ["MAA", "MaaEnd"])
    try:
        sd1, n1 = tmpdir(), _Notes(); e1 = mkmd(sd1, n1); mmd(e1, t11(25, 21, 30)); en1 = e1.state.read_ledger(yd)
        e1._check_partial_queues(t11(25, 23, 30), yd, en1); e1._check_partial_queues(t11(26, 0, 1), td_, en1); mkmd(sd1, n1)._check_partial_queues(t11(26, 0, 5), td_, en1)
        sd2, n2 = tmpdir(), _Notes(); e2 = mkmd(sd2, n2); mmd(e2, t11(25, 21, 30)); en2 = e2.state.read_ledger(yd)
        e2._check_partial_queues(t11(26, 0, 5), td_, en2); e2._check_partial_queues(t11(26, 0, 10), td_, en2); c2m = (len(n2.sent), handle._already_alerted(e2, yd, kmd))
        mmd(e2, t11(26, 21, 30)); e2._check_partial_queues(t11(26, 23, 30), td_, e2.state.read_ledger(yd) + e2.state.read_ledger(td_))
        sd3, n3 = tmpdir(), _Notes(); e3 = mkmd(sd3, n3); mmd(e3, t11(25, 21, 30)); handle._settle(e3, yd, f"{yd}/Evening-MAA/21:30/MaaEnd"); mkmd(sd3, n3)._check_partial_queues(t11(26, 0, 10), td_, e3.state.read_ledger(yd))
    finally:
        _plan.recent_due_queues = odue
    check("missed / partial / #190 / weekdays / midnight dedup", (
        m5, cr, co, cp1, cp0, af, cdbg, cr1, cr2, chs, cms, ch0, ndh and ndh[0], ch1, ch2, mwk,
        len(n1.sent), handle._already_alerted(e1, yd, kmd), c2m, len(n2.sent), len(n3.sent)),
        ([1, 0, 0, 1, 0], 0, 1, 1, 0, [True], 1, 1, 1, 1, 0, 0, at8(10, 29, 40), 0, 1, [1, 0, 0], 1, True, (1, True), 2, 0))

    # #280: intra-tick history.db commit / post-stop flush race must not fire false 「没有运行」
    from ark_relay.core import collector as _col
    from ark_relay.core.config import RunRecord
    from ark_relay.features import runwatch as _rw
    t21 = lambda h, m, s=0: datetime(2026, 12, 21, h, m, s, tzinfo=SERVER_TZ)
    d21 = "2026-12-21"
    class _FreshSrc:
        def __init__(self, recs): self.recs = list(recs)
        def fetch(self, seen): return [r for r in self.recs if r.run_id not in seen]
    rec_me = RunRecord("2026-12-21/endfield/MaaEnd-06-27-14", "MaaEnd", "endfield", t21(10, 27, 55), t21(11, 32, 38), False, ["基质刷取"], {}, None)
    rec_hand = RunRecord("2026-12-21/arknights/MAA-17-40-00", "MAA", "arknights", t21(21, 40), t21(21, 50), True, [], {"hand_started": "手动"}, None)
    rec_maa = RunRecord("2026-12-21/arknights/MAA-17-31-00", "MAA", "arknights", t21(21, 31), t21(21, 56), True, [], {}, None)
    try:
        # 1) Unbooked record already on disk after tick()'s initial fetch -> hold off + 5s recheck
        sd_a, n_a = tmpdir(), _Notes()
        src_a = _FreshSrc([rec_me])
        e_a = _engine(n_a, state_dir=sd_a, source=src_a, _boot_time=lambda nw: t21(8, 45), _started_at=t21(8, 45), _script_running=lambda k: False)
        e_a.cfg.automas_dir, e_a.cfg.partial_grace, e_a.cfg.partial_window = None, 60, 240
        _write_ledger(e_a.state, t21(9, 0), [("MAA", t21(9, 0, 31), t21(9, 19, 54)), ("OK-WW", t21(9, 20), t21(10, 26, 40))])
        sdue("早班", t21(9, 0), ["MAA", "OK-WW", "MaaEnd"])
        en_a = e_a.state.read_ledger(d21)
        e_a._check_partial_queues(t21(11, 32, 52), d21, en_a)
        hold_disk = (len(n_a.sent), e_a._missed_recheck_at, e_a.next_deadline(t21(11, 32, 52)))
        src_a.recs.clear()
        e_a._check_partial_queues(t21(11, 32, 58), d21, en_a)
        fire_empty = len(n_a.sent)

        # 2) Post-stop flush lag (_watch_running / _watch_stopped): defer until STOPPED_RECHECK_S elapses, then alarm if still empty
        sd_b, n_b = tmpdir(), _Notes()
        e_b = _engine(n_b, state_dir=sd_b, source=_NoSource(), _boot_time=lambda nw: t21(8, 45), _started_at=t21(8, 45), _script_running=lambda k: False)
        e_b.cfg.automas_dir, e_b.cfg.partial_grace, e_b.cfg.partial_window = None, 60, 240
        _write_ledger(e_b.state, t21(9, 0), [("MAA", t21(9, 0, 31), t21(9, 19, 54)), ("OK-WW", t21(9, 20), t21(10, 26, 40))])
        en_b = e_b.state.read_ledger(d21)
        _rw.next_moments(e_b, t21(11, 31, 49), True)
        e_b._check_partial_queues(t21(11, 32, 52), d21, en_b); b_running = len(n_b.sent)
        _rw.next_moments(e_b, t21(11, 32, 53), False)
        e_b._check_partial_queues(t21(11, 32, 58), d21, en_b); b_grace = len(n_b.sent)
        e_b._check_partial_queues(t21(11, 33, 4), d21, en_b); b_after = len(n_b.sent)

        # 3) LocalSource with collector._put_off (waiting on 0.log) holds off without alarming
        sd_c, n_c = tmpdir(), _Notes()
        e_c = _engine(n_c, state_dir=sd_c, source=_col.LocalSource(e_a.cfg), _boot_time=lambda nw: t21(8, 45), _started_at=t21(8, 45), _script_running=lambda k: False)
        e_c.cfg.automas_dir, e_c.cfg.partial_grace, e_c.cfg.partial_window = None, 60, 240
        _write_ledger(e_c.state, t21(9, 0), [("MAA", t21(9, 0, 31), t21(9, 19, 54)), ("OK-WW", t21(9, 20), t21(10, 26, 40))])
        saved_po = list(_col._put_off)
        try:
            _col._put_off[:] = [(t21(11, 34, 0)).timestamp()]
            e_c._check_partial_queues(t21(11, 32, 52), d21, e_c.state.read_ledger(d21))
            c_putoff = len(n_c.sent)
        finally:
            _col._put_off[:] = saved_po

        # 4) Whole-queue _check_missed_runs also holds off for unbooked scheduled record, not hand_started
        _plan.recent_due_queues = odue
        sd_d, n_d = tmpdir(), _Notes()
        src_d = _FreshSrc([rec_maa])
        e_d = _engine(n_d, state_dir=sd_d, source=src_d, _boot_time=lambda nw: t21(21, 20), _started_at=t21(21, 20), _scripts_running=lambda: False)
        e_d.cfg.automas_dir = amw
        e_d._check_missed_runs(t21(21, 56)); d_hold = len(n_d.sent)
        src_d.recs[:] = [rec_hand]
        e_d._check_missed_runs(t21(21, 56)); d_hand = len(n_d.sent)
    finally:
        _plan.recent_due_queues = odue
    check("#280 missed/partial unbooked & post-stop flush guard", (
        hold_disk[0], hold_disk[1], hold_disk[2] and hold_disk[2][0], fire_empty,
        (b_running, b_grace, b_after), c_putoff, (d_hold, d_hand)),
        (0, t21(11, 32, 57), t21(11, 32, 57), 1, (0, 0, 1), 0, (0, 1)))

    # #284: maintenance-window script restored into queue on relay restart must NOT deadlock
    # _missing_kinds / _unfinished_queues / makeup / gameupdate or trigger false partial/missed alarm
    from ark_relay.features import gameupdate as _gu, shutdown as _sd
    t22 = lambda h, m=0, s=0: datetime(2026, 12, 22, h, m, s, tzinfo=SERVER_TZ)  # noqa: E731
    d22 = "2026-12-22"
    sd_m, n_m = tmpdir(), _Notes()
    _gu.save_windows(sd_m, {"鸣潮": (t22(4, 0), t22(11, 0), "官方公告：4.0维护 04:00–11:00")})
    e_m = _engine(n_m, state_dir=sd_m, source=_NoSource(), _boot_time=lambda nw: t22(8, 45), _started_at=t22(9, 53), _script_running=lambda k: False)
    e_m.cfg.automas_dir, e_m.cfg.partial_grace, e_m.cfg.partial_window = None, 75, 240
    _write_ledger(e_m.state, t22(9, 0), [("MAA", t22(9, 0, 56), t22(9, 21, 24)), ("MaaEnd", t22(9, 22, 51), t22(9, 43, 13))])
    en_m = e_m.state.read_ledger(d22)
    q_m = {"name": "早班", "due": t22(9, 0), "kinds": ["MAA", "MaaEnd", "OK-WW"]}
    try:
        _plan.recent_due_queues = lambda a, n, window_minutes=120: [q_m]
        miss_maint = _sd._missing_kinds(e_m, q_m, en_m)
        unf_maint = e_m._unfinished_queues(t22(9, 54), en_m)
        e_m._check_partial_queues(t22(10, 15, 1), d22, en_m)
        sent_maint = len(n_m.sent)
        # Whole-queue missed check when only script in queue is in maintenance
        sd_m2, n_m2 = tmpdir(), _Notes()
        _gu.save_windows(sd_m2, {"鸣潮": (t22(4, 0), t22(11, 0), "维护")})
        e_m2 = _engine(n_m2, state_dir=sd_m2, source=_NoSource(), _boot_time=lambda nw: t22(8, 45), _started_at=t22(8, 45), _scripts_running=lambda: False)
        osched = _plan.schedule
        try:
            _plan.schedule = lambda _a: [{"name": "鸣潮班", "times": ["09:00"], "kinds": ["OK-WW"]}]
            e_m2._check_missed_runs(t22(9, 30))
            sent_whole_maint = len(n_m2.sent)
        finally:
            _plan.schedule = osched
        # Negative control: without maintenance window, OK-WW missing STILL blocks & alarms
        sd_nm, n_nm = tmpdir(), _Notes()
        e_nm = _engine(n_nm, state_dir=sd_nm, source=_NoSource(), _boot_time=lambda nw: t22(8, 45), _started_at=t22(9, 53), _script_running=lambda k: False)
        e_nm.cfg.automas_dir, e_nm.cfg.partial_grace, e_nm.cfg.partial_window = None, 75, 240
        _write_ledger(e_nm.state, t22(9, 0), [("MAA", t22(9, 0, 56), t22(9, 21, 24)), ("MaaEnd", t22(9, 22, 51), t22(9, 43, 13))])
        en_nm = e_nm.state.read_ledger(d22)
        miss_nomaint = _sd._missing_kinds(e_nm, q_m, en_nm)
        e_nm._check_partial_queues(t22(10, 15, 1), d22, en_nm)
        sent_nomaint = len(n_nm.sent)
    finally:
        _plan.recent_due_queues = odue
    check("#284 maintenance-window script excused in _missing_kinds / partial / missed",
          (miss_maint, unf_maint, sent_maint, sent_whole_maint, miss_nomaint, sent_nomaint),
          ([], [], 0, 0, ["OK-WW"], 1))


def _part_dispatch_guard():
    """dispatch_guard.py: idle exit, OK-WW cmdline, live_tasks/stop_all/_wait_gone, test debug, note timing, status details."""
    import psutil
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features import commands, modes, trigger
    from ark_relay.features import okww_overlay as ov

    # 1. idle exit & _is_okww_cmdline
    def idle_ex(procs):
        ri, av = psutil.process_iter, sys.argv
        psutil.process_iter = lambda attrs=None: [types.SimpleNamespace(info={"pid": p, "name": n, "cmdline": c, "create_time": 1.0}) for p, n, c in procs]
        sys.argv = [str(GUARD), "idle"]
        try: runpy.run_path(str(GUARD), run_name="__main__")
        except SystemExit as e: return int(e.code or 0)
        finally: psutil.process_iter, sys.argv = ri, av
        return 0
    g0 = _guard(fresh=True); ro = (ROOT / "scripts" / "mac" / "run-one.sh").read_text(encoding="utf-8")
    check("idle & OKWW_CMD_SUB", (
        [idle_ex(p) for p in ([(0, "System Idle Process", []), (1234, "explorer.exe", [])], [(4321, "MaaEnd.exe", [])], [(5555, "Endfield.exe", [])], [(7996, "pythonw.exe", [r"D:\ark\okww\data\apps\ok-ww\working\main.py"])])],
        '--py "$G" idle' in ro and "grep" not in ro, bool(g0.OKWW_CMD_SUB) and "\\" in g0.OKWW_CMD_SUB,
        [g0._is_okww_cmdline(c) for c in (r"D:\ark\okww\data\apps\ok-ww\python\pythonw.exe main.py", r"D:\ark\okww\data\apps\ok-ww\python\python.exe main.py",
                                          r"C:\Py\python.exe winrun-123.py OK-WW", r"C:\Py\python.exe x.py --script ok-ww", r"C:\Py\pythonservice.exe")]),
        ([0, 3, 3, 3], True, True, [True, True, False, False, False]))

    # 1b. 机上还是没有 busy 模块的旧中继（本分支首次部署前）：只看进程，不炸
    import ark_relay.features as feats
    had = feats.__dict__.pop("busy", None)
    try:
        with mock.patch.dict(sys.modules, {"ark_relay.features.busy": None}):
            check("旧中继没有 busy：_relay_busy 回空、status 照常", (g0._relay_busy(), _out(g0.status)[0]), ([], []))
    finally:
        if had is not None:
            feats.busy = had

    # 2. live_tasks, stop_all, _wait_gone, corrupt test-windows
    g1 = _guard(fresh=True)
    def snps(*ans):
        lf = list(ans)
        def uo(*a, **k):
            it = lf.pop(0) if len(lf) > 1 else lf[0]
            if isinstance(it, BaseException): raise it
            return types.SimpleNamespace(read=lambda: it)
        return uo
    ref = urllib.error.URLError(ConnectionRefusedError(61, "refused"))
    se, sm = b'{"tasks": []}', b'{"tasks": [{"taskId": "t1", "task": {"scripts": {"order": [{"uid": "s0"}], "data": {"s0": {"info": {"name": "MAA"}}}}}}]}'
    s59 = b'{"tasks": [{"taskId": "t-v59", "mode": "AutoProxy", "task": {"scripts": {"order": [{"uid": "a"}, {"uid": "b"}], "data": {"a": {"info": {"name": "MAA"}}, "b": {"info": {"name": "MaaEnd"}}}}}}]}'
    ltg = [(setattr(g1.urllib.request, "urlopen", snps(a)), _out(g1.live_tasks)[0])[1] for a in (ref, TimeoutError("t"), b"<html>", se, s59)]
    slp, wts = [], []
    def sw(uo, rsq):
        kl, rs = [], list(rsq); g1.urllib.request.urlopen, g1.running = uo, lambda: rs.pop(0) if len(rs) > 1 else rs[0]
        g1.post, g1._kill_by_name, g1._kill_pids, g1.okww_pids = lambda *a, **k: {"message": "操作成功"}, lambda x: kl.append(("n", x)), lambda ps: kl.extend(("p", p) for p in ps), lambda: []
        rl = (g1.time.sleep, g1._target_pids, g1._wait_gone); g1.time.sleep, g1._target_pids, g1._wait_gone = slp.append, lambda **k: [4242], lambda ps, to: wts.append((tuple(ps), to)) or True
        slp.clear(); wts.clear()
        try: ok, out = _out(g1.stop_all)
        finally: g1.time.sleep, g1._target_pids, g1._wait_gone = rl
        return ok, out, kl
    o1, out1, k1 = sw(snps(ref), [(["MAA"], [])]); o2, _, k2 = sw(snps(sm, ref), [(["MAA"], [])])
    o3, _, k3 = sw(snps(se), [([], ["Endfield"]), ([], [])]); sw3 = (list(slp), list(wts)); o4, _, k4 = sw(snps(ref), [([], [])])
    pl = subprocess.Popen([sys.executable, "-I", "-S", "-c", "import time; time.sleep(60)"])
    ps = subprocess.Popen([sys.executable, "-I", "-S", "-c", "import time; time.sleep(0.1)"])
    try:
        t0 = time.monotonic(); gsh, dsh = g1._wait_gone([ps.pid], 10), time.monotonic() - t0
        t0 = time.monotonic(); glg, dlg = g1._wait_gone([pl.pid], 0.3), time.monotonic() - t0
    finally: pl.kill(); pl.wait(); ps.wait()
    g1.TEST_WINDOWS = str(tmpdir() / "tw.json"); okm = _out(g1.test_status)[0]
    Path(g1.TEST_WINDOWS).write_text('[{"since":"x","until":nu', encoding="utf-8"); btw = Path(g1.TEST_WINDOWS).read_bytes()
    tsb, tso = _out(g1.test_status); nz = lambda r: isinstance(r, tuple) and r[1] not in (0, None)
    check("live_tasks / stop_all / _wait_gone / corrupt tw", (
        ltg, (o1, k1, "没有在跑的任务" in out1, "不 taskkill" in out1), (o2, k2), (o3, len(k3) > 0, sw3), (o4, k4),
        gsh and dsh < 5, (not glg) and 0.25 < dlg < 5, g1._wait_gone([], 5), g1._wait_gone(None, 5),
        okm, nz(tsb), "测试窗口：没开" in tso, nz(_out(g1.test_on, "MAA")[0]), nz(_out(g1.test_off)[0]), Path(g1.TEST_WINDOWS).read_bytes() == btw),
        ([None, None, None, [], [("t-v59", "MAA、MaaEnd")]], (False, [], False, True), (False, []),
         (True, True, ([], [((4242,), g1.STOP_WAIT_API_S), ((4242,), g1.STOP_WAIT_S)])), (True, []),
         True, True, True, True, 0, True, False, True, True, True))

    # 3. Test dispatch & debug mode + note timing
    g2, dsp = _guard(fresh=True), []; g2.status, g2.ids, g2._modes = lambda: [], lambda: {"OK-WW": "sid-okww"}, lambda: modes
    pok = g2.post = lambda p, b=None: dsp.append(b["tasks"]["0"]["children"]["0"]["uid"]) or {"status": "success"}
    def sd_():
        s = tmpdir(); g2.STATE_DIR, g2.TEST_WINDOWS = str(s), str(s / "tw.json"); dsp.clear(); return s
    ws = lambda: json.loads(Path(g2.TEST_WINDOWS).read_text(encoding="utf-8"))
    st = sd_(); rc1, _ = _out(g2.start, "OK-WW", test=True); sq = []
    g2.post, g2.qids = lambda p, b=None: sq.append((p, b)) or {"HTTP": 422, "msg": "U"}, lambda: {"早班": "qid-m"}
    rc422, o422 = _out(g2.start_queue, "早班"); g2.post = pok
    d1 = (modes.debug_active(st), ws()[-1].get("debug_set") == modes.debug_until(st), "调试模式是这个窗口开的" in _out(g2.test_status)[1])
    rco, _ = _out(g2.test_off); d1o = (ws()[-1]["until"] is not None, rco, modes.debug_active(st))
    sk = sd_(); modes.mark_shutdown_skipped(sk, "2026-10-13:3"); _out(g2.start, "OK-WW", test=True); _out(g2.test_off); ksk = (modes.debug_active(sk), modes.shutdown_skipped(sk))
    s_d = sd_(); _out(g2.start, "OK-WW", test=True); modes.mark_shutdown_skipped(s_d, "2026-10-13:4", by_debug=True); _out(g2.test_off); csk = modes.shutdown_skipped(s_d)
    son = sd_(); modes.set_debug(son, 2); bon = modes.debug_until(son); _out(g2.start, "OK-WW", test=True); hds = "debug_set" in ws()[-1]; _out(g2.test_off); aon = modes.debug_until(son)
    sex = sd_(); _out(g2.start, "OK-WW", test=True); modes.set_debug(sex, 3); exu = modes.debug_until(sex); _out(g2.test_off); aex = modes.debug_until(sex)
    sd_(); g2._modes = lambda: type("B", (), {"debug_active": staticmethod(lambda s: False), "debug_until": staticmethod(lambda s: ""), "set_debug": staticmethod(lambda s, cycles=1, off=False: (_ for _ in ()).throw(OSError(13, "Access is denied")))})
    rcb, ob = _out(g2.start, "OK-WW", test=True); brs = (rcb, list(dsp), "调试模式开不了" in ob and "Access is denied" in ob, Path(g2.TEST_WINDOWS).exists())
    stw = sd_(); g2._modes = lambda: modes; Path(g2.TEST_WINDOWS).write_text("{bad", encoding="utf-8"); rctw, _ = _out(g2.start, "OK-WW", test=True)
    twr = (rctw[1] if isinstance(rctw, tuple) else rctw, modes.debug_active(stw), list(dsp), Path(g2.TEST_WINDOWS).read_text(encoding="utf-8"))
    sr1 = sd_(); g2.post = lambda p, b=None: {"HTTP": 500, "msg": "boom"}; rcr1, or1 = _out(g2.start, "OK-WW", test=True)
    r1r = (rcr1, "撤掉这次开的测试窗口和调试模式" in or1, ws()[-1]["until"] is not None, modes.debug_active(sr1)); g2.post = pok
    sr2 = sd_(); _out(g2.start, "OK-WW", test=True); g2.post = lambda p, b=None: {"status": "failed", "message": "busy"}; rcr2, _ = _out(g2.start, "OK-WW", test=True); g2.post = pok
    r2r = (rcr2, ws()[-1]["until"], modes.debug_active(sr2)); _out(g2.test_off)
    g3 = _guard(fresh=True); g3.running, g3.post = lambda: ([], []), lambda p, b=None: {"HTTP": 502, "msg": "Bad Gateway"}
    r5a, o5a = _out(g3.start, "OK-WW"); r5b, o5b = _out(g3.start_queue, "早班")
    g3.running, g3._status_details = lambda: ([], ["Endfield"]), lambda *a, **k: None
    rg1, og1 = _out(g3.start, "OK-WW"); rg2, og2 = _out(g3.start_queue, "早班"); snt = sd_(); rnt, _ = _out(g2.start, "OK-WW")
    tnt = _relay_env(); clk = {"t": datetime(2026, 10, 13, 8, 0, tzinfo=SERVER_TZ)}; crtd = []
    ov.retry_pending = lambda w: (clk.__setitem__("t", clk["t"] + timedelta(seconds=120)), "")[1]
    def mas_nt(p, b=None):
        if p == "/api/scripts/get": return {"data": {"s1": {"Info": {"Name": "OK-WW"}}}}
        if p == "/api/queue/get": return {"data": {"q1": {"Info": {"Name": "早班"}}}}
        top = b["tasks"]["0"]; crtd.append(trigger.Task(id=top["children"]["0"]["uid"] if top["uid"] == "-" else top["uid"], mode="AutoProxy", source=trigger.MANUAL, created=clk["t"] + timedelta(seconds=2))); return {"status": "success", "taskId": crtd[-1].id}
    rn_ = trigger.note_dispatch; commands._mas = mas_nt; trigger.note_dispatch = lambda sd, wh, now=None, task_id="": rn_(sd, wh, now=clk["t"], task_id=task_id)
    okns = commands.run_script("OK-WW")[0]; hs1 = trigger.hand_started_task(crtd[-1], tnt / "state"); clk["t"] += timedelta(hours=1)
    oknq = commands._run_now("早班")[0]; hs2 = trigger.hand_started_task(crtd[-1], tnt / "state")
    check("test debug & note timing", (
        rc1, g2.start_body(script_id="sid-okww") == commands.dispatch_body(script_id="sid-okww"),
        g2.start_body(queue_id="qid-m") == commands.dispatch_body(queue_id="qid-m"), sq, rc422, "不认这次派发的写法" in o422,
        d1, d1o, ksk, csk, (hds, aon == bon), aex == exu, brs, twr, r1r, r2r,
        (r5a, "问不到 AUTO-MAS 的脚本表" in o5a), (r5b, "问不到 AUTO-MAS 的队列表" in o5b),
        (rg1, "Endfield" in og1 and "拒绝派发" in og1), (rg2, "Endfield" in og2), "Wuthering Waves.exe" in g3.GAME_EXES,
        (rnt, modes.debug_active(snt)), (okns, hs1, oknq, hs2)),
        (0, True, True, [("/api/dispatch/start", commands.dispatch_body(queue_id="qid-m"))], 4, True, (True, True, True),
         (True, 0, False), (False, "2026-10-13:3"), "", (False, True), True, (6, [], True, False), (5, False, [], "{bad"),
         (4, True, True, False), (4, None, True), (4, True), (4, True), (2, True), (2, True), True, (0, False), (True, False, True, False)))

    # 3b. 进程都没了，中继还在忙（这里拿「补跑临时改过的母本还没改回」真跑 busy）：照样拒绝派发
    g5 = _guard(fresh=True); g5.running, g5._status_details, g5.ids = lambda: ([], []), lambda *a, **k: None, lambda: None
    sn = tmpdir(); (sn / "essence").mkdir(); (sn / "essence" / "narrow.json").write_text("{}", encoding="utf-8"); g5.STATE_DIR = str(sn)
    rn5, on5 = _out(g5.start, "OK-WW"); g5.STATE_DIR = str(tmpdir()); rn6 = _out(g5.start, "OK-WW")
    check("no process but the relay busy: dispatch refused with its reason; relay idle: goes on to AUTO-MAS's script table",
          (rn5, "中继在忙" in on5 and "母本还没改回" in on5, rn6[0], "拒绝派发" in rn6[1]), (2, True, 4, False))

    # 4. status_details
    g4 = _guard(fresh=True); d, day, now_ts = tmpdir(), "2026-11-20", time.time()
    def put(p, tx, age): p.parent.mkdir(parents=True, exist_ok=True); p.write_text(tx, encoding="utf-8"); os.utime(p, (now_ts - age,) * 2)
    hi, pv = d / "history" / day / "u1", d / "history" / "2026-11-19" / "u1"
    for p, tx, ag in ((pv / "MAA-10-00-00.json", '{"maa_result":"Y"}', 70000), (pv / "MaaEnd-22-10-00.json", '{"maaend_result":"E"}', 40000),
                      (hi / "OK-WW-07-04-09.json", '{"general_result":"kicked"}', 3600), (hi / "MAA-21-25-00.json", '{"maa_result":"Success!"}', 120), (hi / "ZZZ-23-59-59.json", "{bad", 10)):
        put(p, tx, ag)
    rl = d / "relay.log"; rl.write_text("\n".join(["11-20 11:03:58 INFO ark.relay OK-WW-07-04-09 失败", "11-20 11:05:10 INFO ark.relay AUTO-MAS 自动重试 OK-WW-07-04-09"]
                                                  + [f"11-20 11:{10 + i:02d}:00 INFO ark.service 下一个闹钟 11:{11 + i:02d} 在跑巡查：读 AUTO-MAS 日志" for i in range(10)]) + "\n", encoding="utf-8")
    okl = d / "ok.log"; put(okl, ("2026-11-20 08:00:00 INFO old_padding " + "x" * 100 + "\n") * 8000
                            + "".join(f"2026-11-20 11:0{i}:00 INFO TaskExecutor line{i}\n" for i in range(5, 9))
                            + "2026-11-20 11:09:31,200 INFO TaskExecutor 活跃奖励：领完核对通过\n", 60)
    g4.HISTORY_DIR, g4.RELAY_LOG, g4.SCRIPT_LOGS = str(d / "history"), str(rl), (("ok-ww", "ok.log", str(okl)), ("MAA", "asst.log", str(d / "no.log")))
    g4.running, g4._proc_start_times, g4.live_tasks = lambda: (["ok-ww"], ["Client-Win64-Shipping"]), lambda: ["ok-ww(pid 9001, 11:05:12 起)"], lambda timeout=10, quiet=False: [("t99999999", "OK-WW")]
    o_act = _out(g4.status, detail=True)[1]
    g4.running, g4.live_tasks = lambda: ([], []), lambda timeout=10, quiet=False: []
    o_idl = _out(g4._status_details, [], [], now_epoch=now_ts, today_str=day)[1]
    (d / "data").mkdir(); dbp = d / "data" / "history.db"
    with sqlite3.connect(dbp) as con:
        con.execute("CREATE TABLE records (id TEXT, timestamp REAL, time TEXT, date TEXT, username TEXT, script_name TEXT, message TEXT, data TEXT, log_path TEXT)")
        con.executemany("INSERT INTO records VALUES (?,?,?,?,?,?,?,?,?)", [(f"r{i}", 100.0 * (i + 1), t, t[:10], "u", s, m, "{}", f"{t[:10]}/r{i}/0.log") for i, (t, s, m) in enumerate((
            ("2026-11-19T10:00:00", "MAA", "Yesterday"), ("2026-11-19T22:30:00", "MAA", "NightOldest"),
            ("2026-11-20T06:58:00", "OK-WW", "Kicked1"), ("2026-11-20T07:09:31", "OK-WW", "Daily Task Completed"), ("2026-11-20T08:21:00", "MaaEnd", "All Done")))])
    hb = d / "hb.log"; hb.write_text("11-20 12:00:00 INFO ark.service 下一个闹钟 12:01 在跑巡查：读 AUTO-MAS 日志\n", encoding="utf-8"); g4.RELAY_LOG = str(hb)
    o_db = _out(g4._status_details, [], [], now_epoch=now_ts, today_str=day)[1]
    i2, i3, i4 = (o_db.find(x) for x in ("10:58:00 | OK-WW | Kicked1", "11:09:31 | OK-WW | Daily Task Completed", "12:21:00 | MaaEnd | All Done"))
    dbp.write_bytes(b"corrupt!"); o_bdb = _out(g4._status_details, [], [], now_epoch=now_ts, today_str=day)[1]
    g4.HISTORY_DIR, g4.RELAY_LOG, g4.SCRIPT_LOGS, g4.live_tasks = str(d / "no" / "h"), str(d / "no.log"), (("ok-ww", "ok.log", str(d / "no2.log")),), lambda timeout=10, quiet=False: None
    r_off, o_off = _out(g4.status, detail=True)
    bm = lambda *a, **k: (_ for _ in ()).throw(OSError("拒绝访问")); g4.running, g4._proc_start_times, g4.live_tasks, g4.RELAY_LOG = lambda: (["MAA"], []), bm, bm, str(d)
    o_err = _out(g4.status, detail=True)[1]
    check("status_details full", (
        all(s in o_act for s in ("脚本在跑: ['ok-ww'] ｜游戏在跑: ['Client-Win64-Shipping']", "ok-ww(pid 9001, 11:05:12 起)",
                                 "AUTO-MAS 在跑: OK-WW(t9999999)", "AUTO-MAS 自动重试 OK-WW-07-04-09", "活跃奖励：领完核对通过")),
        "下一个闹钟" not in o_act and "old_padding" not in o_act, "活跃奖励：领完核对通过" in o_idl,
        "NightOldest" not in o_db and -1 < i2 < i3 < i4 and "(最近 64KB 无非心跳记录)" in o_db,
        "今日最近记录:" not in o_bdb, r_off == [] and "脚本在跑: 无 ｜游戏在跑: 无" in o_off and "AUTO-MAS 在跑: 连不上" in o_off,
        "进程启动: 查询出错（OSError: 拒绝访问）" in o_err and "AUTO-MAS 在跑: 查询出错（OSError: 拒绝访问）" in o_err), (True,) * 7)


if __name__ == "__main__":
    sys.exit(run_parts([
        _part_stagegate, _part_plan, _part_queues_and_skips, _part_due_weekdays_and_deadlines,
        _part_runwatch_and_limits, _part_shiftcheck_and_missed_runs, _part_dispatch_guard]))
