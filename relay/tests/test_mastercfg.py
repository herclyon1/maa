"""Master configuration convergence, MaaEnd schema/watchdog, booster switches, and essence filler."""
from __future__ import annotations

# ruff: noqa: PLC0415, E731
import json
import logging
import os
import re
import shutil
import sqlite3
import sys
import threading
import time
import types
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _parts import check, fx_dir, mas_queue, mas_script, require, run_parts, tmpdir, write_mas_yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from _fakes import Log, Notes2, _stub_win32

HERE = Path(__file__).resolve().parent
_NO, _DEFAULT, _PID = object(), object(), 21260
_HAN = re.compile(r"[一-鿿]")
_NO_PUSH = dict(SERVERCHAN_KEY="", WECOM_CORPID="", WECOM_SECRET="", WECOM_BOT_URL="", ARK_PHONE_TOPIC="")
_WIN32 = ("win32serviceutil", "win32service", "win32event", "win32api", "win32con", "win32file",
          "servicemanager", "win32process", "win32security", "win32ts", "win32profile", "wmi", "pythoncom")
_MORNING = ("早班", ["09:00"], ["MAA", "MaaEnd", "OK-WW"])
_CRASH = "Exception 0xc0000005 0x0 0xffffffffffffffff 0x7ffc630b5456"
_ALL_UP = [("System", 4), ("Endfield.exe", 18800), ("MaaEnd.exe", _PID), ("go-service.exe", 21932), ("cpp-algo.exe", 21940), ("python.exe", 9000)]

_fix = lambda sub="": fx_dir(HERE, "fixtures") / sub
_replay = lambda sub="": fx_dir(HERE, "replay") / sub
_relay_env = lambda **dirs: os.environ.update(_NO_PUSH, **{k: str(v) for k, v in dirs.items()})
_cfg_dir = lambda am, sid="sid": am / "data" / sid / "Default" / "ConfigFile"
_master_file = lambda am, sid="sid": _cfg_dir(am, sid) / "mxu-MaaEnd.json"
_read_master = lambda am, sid="sid": json.loads(_master_file(am, sid).read_text(encoding="utf-8"))
_task_of = lambda doc, nm: next(t for t in doc["instances"][0]["tasks"] if t.get("taskName") == nm)
_bare_lf = lambda b: b.count(b"\n") - b.count(b"\r\n")
_sw, _sel = lambda v: {"type": "switch", "value": v}, lambda c: {"type": "select", "caseName": c}
_cb, _inp = lambda *c: {"type": "checkbox", "caseNames": list(c)}, lambda k, v: {"type": "input", "values": {k: v}}
_scripts_snap = lambda *rows: {"tasks": [{"task": {"scripts": {
    "order": [{"uid": f"s{i}"} for i in range(len(rows))],
    "data": {f"s{i}": {"info": {"name": n, "status": s}} for i, (n, s) in enumerate(rows)}}}}]}
_WD_RUNNING = _scripts_snap(("MAA", "完成"), ("OK-WW", "异常"), ("MaaEnd", "运行"))


def _put_master(doc: dict, am: Path | None = None, sid: str = "sid", indent=None) -> Path:
    am = am or tmpdir() / "automas"; f = _master_file(am, sid); f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(doc, ensure_ascii=False, indent=indent), encoding="utf-8"); return am


def _reserve_master(val: str = "240000") -> Path:
    return _put_master({"instances": [{"id": "automas", "tasks": [
        {"taskName": "AutoStockStaple", "enabled": True, "optionValues": {"AutoStockReserveWuling": _inp("ReserveWuling", val)}}]}]})


def _writes(write, read, rows) -> None:
    for lbl, path, val, want in rows:
        ok, msg = write(path, val)
        if want is _NO: require(lbl, not ok, msg); continue
        now = read().get(path)
        good = (isinstance(now, dict) and all(now.get(k) == v for k, v in want.items()) if isinstance(want, dict) else now == want and type(now) is type(want))
        require(lbl, ok and good, f"{msg} / read back {now!r}")


class _Recs(logging.Handler):
    def __init__(self, level=logging.DEBUG): super().__init__(level); self.recs: list[logging.LogRecord] = []
    def emit(self, r): self.recs.append(r)
    def msgs(self, level=0) -> list[str]: return [r.getMessage() for r in self.recs if r.levelno >= level]


@contextmanager
def _caught(logger, level=logging.DEBUG):
    h = _Recs(level); logger.addHandler(h)
    try: yield h
    finally: logger.removeHandler(h)


class _Notes:
    def __init__(self): self.sent = []
    def send(self, t, b="", **kw): self.sent.append((t, b, bool(kw.get("alert", False)))); return []
    def send_group(self, t, b="", **_kw): self.sent.append((t, b, True)); return []


def _quiet_handle():
    from ark_relay.features import handle
    handle._ship_evidence, handle._weekly_gates = lambda e, r: "", lambda e, r: None
    return handle


def _engine(notifier=None, *, state_dir=None, automas=None, maaend=None, undone=None, alert_key=True):
    from ark_relay.core import engine as eng_mod
    from ark_relay.core.config import Config
    from ark_relay.core.ledger import State
    from ark_relay.features import handle
    cfg = Config(); cfg.state_dir = state_dir or tmpdir()
    if automas is not None: cfg.automas_dir = automas
    if maaend is not None: cfg.maaend_dir = maaend
    e = eng_mod.Engine(cfg, source=types.SimpleNamespace(fetch=lambda seen: []), state=State(cfg.state_dir), notifier=notifier or _Notes())
    e._scripts_running, e._script_running, e._verify_outcome, e._archive_maaend_evidence = lambda: False, lambda n: False, lambda r: undone, lambda r: None
    if alert_key: e._alert_key = lambda r: handle._alert_key(e, r)
    return e


def _shifts_automas(queues) -> Path:
    root = tmpdir()
    kinds = {"MAA": ("MaaConfig", r"D:\ark\MAA"), "MaaEnd": ("MaaEndConfig", r"D:\ark\MaaEnd"), "OK-WW": ("OkwwConfig", r"D:\ark\okww")}
    write_mas_yaml(root, scripts=[mas_script(f"s-{k}", typ, {"Info": {"Name": k, "Path": p}}) for k, (typ, p) in kinds.items()],
                   queues=[mas_queue(f"q{n}", {"Name": nm, "TimeEnabled": True}, times=[(f"t{i}", {"Enabled": True, "Time": t}) for i, t in enumerate(ts)],
                                     items=[(f"i{i}", {"ScriptId": f"s-{k}"}) for i, k in enumerate(ks)]) for n, (nm, ts, ks) in enumerate(queues)])
    return root


def _t(day, hh, mm, ss=0, month=10):
    from ark_relay.core.config import SERVER_TZ
    return datetime(2026, month, day, hh, mm, ss, tzinfo=SERVER_TZ)


def _mxu_install(me: Path, at: datetime, ver: str) -> None:
    f = me / "debug" / f"{at:%Y-%m-%d}-1.log"; old = f.read_text(encoding="utf-8") if f.exists() else ""; s = at.strftime("%Y-%m-%d %H:%M:%S")
    f.write_text(old + f"{s} INFO  [App] 检测到待安装更新: {ver}\n{s} INFO  [App] 开始安装更新: x.zip -> D:\\ark\\maaend\n"
                 f"{s} INFO  [App] 更新安装完成\n{s} INFO  [App] 已清除待安装更新信息\n", encoding="utf-8")


def _run_rec(day, run, start, ok, mins=0, secs=0, failed=(), raw=None):
    from ark_relay.core.config import RunRecord
    return RunRecord(run_id=f"2026-10-{day:02d}/endfield/MaaEnd-{run}", script="MaaEnd", user="endfield",
                     started=start, finished=start + timedelta(minutes=mins, seconds=secs), ok=ok, failed_tasks=list(failed), raw=dict(raw or {}))


_success = lambda d, r, st, m: _run_rec(d, r, st, True, mins=m, raw={"maaend_result": "Success!"})
_restart = lambda d, r, st, raw=None: _run_rec(d, r, st, False, secs=30, failed=["赠送干员礼物", "据点交易", "日常奖励领取"],
                                               raw=dict(raw or {}, maaend_result="MaaEnd 部分任务执行失败: 🎁赠送干员礼物"))


class _Rig:
    def __init__(self, notes=None, *, snap=_DEFAULT, procs=_ALL_UP, kill_ok=True, active=True, paths=None, state_dir=None, drop_killed=False):
        from ark_relay.features import maaend_watchdog
        self.t, self.lines, self.done, self.stamp = 1000.0, 0, 0, "2026-10-01 15:20:00"
        self.snap, self.procs, self.kill_ok, self.drop_killed = _WD_RUNNING if snap is _DEFAULT else snap, list(procs), kill_ok, drop_killed
        self.killed, self.images, self.notes = [], [], notes or Notes2()
        self.debug = tmpdir() / "debug"; self.debug.mkdir(); self.stderr = self.debug / "go-service.stderr.log"; self.stderr.write_text("", encoding="utf-8")
        ag = str(self.debug.parent / "agent")
        self.paths = {21932: os.path.join(ag, "go-service.exe"), 21940: os.path.join(ag, "cpp-algo.exe")} if paths is None else paths
        self.dog = maaend_watchdog.Watchdog(self.notes, self.debug, clock=lambda: self.t, snapshot=lambda: self.snap,
                                            processes=lambda: list(self.procs), kill=self._kill, plugin_paths=lambda: self.paths, active=active, state_dir=state_dir)

    def _kill(self, pid, img):
        self.killed.append(pid); self.images.append(img)
        if not self.kill_ok: return False, "退出码 128"
        if self.drop_killed: self.procs = [p for p in self.procs if p[1] != pid]
        return True, ""

    def step(self, sec, *, new_lines=0, stamp=None, new_steps=None):
        # 不指定时读到的行都算做成了步骤，stamp 是最后一次做成的时刻；new_steps=0 是日志在写、步骤没做成
        self.t, self.lines, self.stamp = self.t + sec, self.lines + new_lines, stamp or self.stamp
        self.done += new_lines if new_steps is None else new_steps
        return self.dog.tick(self.lines, self.done, self.stamp if self.done else "")

    def run_for(self, sec, every=60, **kw): return [r for _ in range(int(sec // every)) if (r := self.step(every, **kw))]
    def crash(self, lines=40, then=60, dump=_CRASH + "\n"):
        self.run_for(240, new_lines=lines); self.stderr.write_text(dump, encoding="utf-8")
        if then: self.step(then)


def _set_scripts_offline(am: Path):
    from ark_relay.features import commands
    os.environ["ARK_AUTOMAS_DIR"] = str(am); commands._backend_scripts, commands._stage_refusal = lambda: (None, ""), lambda _s: ""
    return commands


def _part_mastercfg_read_write_and_jsonc():
    """MaaEnd & OK-WW master read/write, JSONC stripping/caching, read-back verify, and ProtocolSpace."""
    from ark_relay.core import mastercfg

    # 1. MaaEnd & OK-WW read/write + corrupt OK-WW warning dedup
    am = _put_master({"instances": [{"tasks": [
        {"taskName": "AutoEssence", "enabled": True, "optionValues": {
            "AutoEssenceDoOverride": _sw(True), "AutoEssenceObtainMode": _sel("ObtainScaling1"),
            "AutoEssenceChooseLocation": _cb("VFTheHub"), "AutoEssenceRepeatCount": _inp("AutoEssenceRepeatCountValue", "5")}},
        {"taskName": "AutoCollect", "enabled": False, "optionValues": {}}]}]})
    cd = _cfg_dir(am)
    (cd / "DailyTask.json").write_text('{"Which to Farm":"Simulation Challenge","Material Selection":"Shell Credit","Which Forgery Challenge to Farm":1,"Which Tacet Suppression to Farm":1}', encoding="utf-8")
    (cd / "NightmareNestTask.json").write_text('{"Only Farm These Nests":"落渊南丘"}', encoding="utf-8")
    me = am.parent / "maaend"; (me / "tasks").mkdir(parents=True); (me / "locales" / "interface").mkdir(parents=True)
    (me / "tasks" / "AutoEssence.json").write_text(
        '{ // comment\n"task":[{"name":"AutoEssence","label":"$t.ae","option":["AutoEssenceDoOverride","AutoEssenceObtainMode","AutoEssenceChooseLocation","AutoEssenceRepeatCount"]}],'
        '"option":{"AutoEssenceDoOverride":{"type":"switch","label":"$ov"},"AutoEssenceObtainMode":{"type":"select","label":"$om","cases":[{"name":"Discard","label":"$a"},{"name":"ObtainScaling1","label":"$b"},{"name":"ObtainScaling2","label":"$c"}]},'
        '"AutoEssenceChooseLocation":{"type":"checkbox","label":"$loc","cases":[{"name":"VFTheHub","label":"$global.region.TheHub"},{"name":"WLQingboStockade","label":"$global.region.QingboStockade"}]},"AutoEssenceRepeatCount":{"type":"input","label":"$cnt"}}}', encoding="utf-8")
    (me / "locales" / "interface" / "zh_cn.json").write_text(json.dumps({
        "t.ae": "🎱基质刷取", "ov": "使用刻写券", "om": "领取方式", "a": "不领取（仅刷素材）", "b": "单倍领取", "c": "双倍领取",
        "loc": "地区选择", "cnt": "循环执行", "global.region.TheHub": "枢纽区", "global.region.QingboStockade": "清波寨"}, ensure_ascii=False), encoding="utf-8")
    ae, got = "AutoEssence/AutoEssence", mastercfg.read_maaend(am, me)
    require("read_maaend", all((v := got[t].get(k)) == w and type(v) is type(w) for t, k, w in (
        ("values", ae + "DoOverride", True), ("labels", ae + "DoOverride", "使用刻写券"),
        ("options", ae + "ObtainMode", [["不领取（仅刷素材）", "Discard"], ["单倍领取", "ObtainScaling1"], ["双倍领取", "ObtainScaling2"]]),
        ("values", ae + "ChooseLocation", ["VFTheHub"]), ("options", ae + "ChooseLocation", [["枢纽区", "VFTheHub"], ["清波寨", "WLQingboStockade"]]),
        ("values", ae + "RepeatCount", "5"), ("values", "AutoCollect/@enabled", False))))
    _writes(lambda p, v: mastercfg.write_maaend(am, me, p, v), lambda: mastercfg.read_maaend(am, me)["values"], (
        ("off", ae + "DoOverride", False, False), ("x2", ae + "ObtainMode", "ObtainScaling2", "ObtainScaling2"),
        ("cnt", ae + "RepeatCount", 9, "9"), ("on", "AutoCollect/@enabled", True, True),
        ("no task", "NoSuchTask/@enabled", True, _NO), ("no opt", "AutoEssence/NoSuchOption", 1, _NO),
        ("bad sel", ae + "ObtainMode", "ObtainScaling9", _NO), ("empty cb", ae + "ChooseLocation", [], _NO), ("bad cb", ae + "ChooseLocation", ["VFNowhere"], _NO)))

    okww = am.parent / "okww"; src = okww / "data" / "apps" / "ok-ww" / "working" / "src" / "task"; src.mkdir(parents=True)
    (src / "DailyTask.py").write_text("self.support_tasks = ['Tacet Suppression', 'Forgery Challenge', 'Simulation Challenge']\n", encoding="utf-8")
    (src / "TacetTask.py").write_text("self.structure = [4, 5, 5, 7]\n", encoding="utf-8")
    (src / "ForgeryTask.py").write_text("self.structure = [5, 5, 5, 5]\n", encoding="utf-8")
    wf, fc, ts = "DailyTask.json/Which to Farm", "DailyTask.json/Which Forgery Challenge to Farm", "DailyTask.json/Which Tacet Suppression to Farm"
    gww = mastercfg.read_okww(am, None)
    require("okww read", gww["values"].get(wf) == "Simulation Challenge" and gww["readonly"].get("NightmareNestTask.json/Only Farm These Nests") == "落渊南丘")
    _writes(lambda p, v: mastercfg.write_okww(am, p, v, okww), lambda: mastercfg.read_okww(am, None)["values"], (
        ("ro", "NightmareNestTask.json/Only Farm These Nests", "全部", _NO), ("nk", "DailyTask.json/Not A Key", 1, _NO),
        ("fc=3", fc, 3, 3), ("typo", wf, "Tacet Supression", _NO), ("fc", wf, "Forgery Challenge", "Forgery Challenge"),
        ("sim", wf, "Simulation Challenge", "Simulation Challenge"), *((f"{k}={v}", k, v, v) for k, gs in ((ts, (1, 21)), (fc, (1, 20))) for v in gs)))
    require("okww bounds", all((not (r := mastercfg.write_okww(am, k, v, okww))[0]) and "已拒绝" in r[1] for k, bs in ((ts, (0, 22)), (fc, (0, 21))) for v in bs))
    (src / "ForgeryTask.py").write_text("self.structure = [5, 5, 5, 5, 5]\n", encoding="utf-8")
    ok_ns, msg_ns = mastercfg.write_okww(am, fc, 3)
    require("okww 5th & no-src", mastercfg.write_okww(am, fc, 25, okww)[0] and (not ok_ns) and "读不到 OK-WW 自己的列表" in msg_ns)
    mastercfg.write_okww(am, fc, 3, okww); getattr(mastercfg, "_last_error", {}).clear()
    daily, nest = mastercfg.okww_file(am, "DailyTask.json"), mastercfg.okww_file(am, "NightmareNestTask.json")
    gf = {daily: daily.read_text(encoding="utf-8"), nest: nest.read_text(encoding="utf-8")}
    with _caught(mastercfg.log, logging.WARNING) as g:
        nest.write_text("{broken", encoding="utf-8"); got = mastercfg.read_okww(am, None)
        ok_c = got["values"].get(wf) is not None and "NightmareNestTask.json/Only Farm These Nests" not in got["readonly"] and len(g.recs) == 1 and "NightmareNestTask.json" in g.msgs()[0]
        for brk, mnd, n, nm in (((), (), 1, None), ((daily,), (), 2, "DailyTask.json"), ((), (daily, nest), 2, None), ((nest,), (), 3, None)):
            for f in brk: f.write_text("{broken", encoding="utf-8")
            for f in mnd: f.write_text(gf[f], encoding="utf-8")
            mastercfg.read_okww(am, None); ok_c = ok_c and len(g.recs) == n and (nm is None or nm in g.msgs()[-1])
        nest.write_text(gf[nest], encoding="utf-8"); require("corrupt okww dedup", ok_c)

    # 2. JSONC strip, verify, cache, read-back verify
    fx_st = _fix("maaend-v2.32-autostock")
    p_jc = json.loads(mastercfg._strip_jsonc('{"a": "x,}", "b": "\\\\d{6,}", "c": [1, 2, ], // note\n "d": {"e": 1, },}'))
    rule, am_r = mastercfg._maaend_defs(fx_st)[0]["AutoStockReserveWuling"]["inputs"][0]["verify"], _reserve_master()
    okr, msgr = mastercfg.write_maaend(am_r, fx_st, "AutoStockStaple/AutoStockReserveWuling", "12000000")
    require("JSONC strip & verify", p_jc == {"a": "x,}", "b": "\\d{6,}", "c": [1, 2], "d": {"e": 1}} and rule.endswith("\\d{6,})$") and bool(re.fullmatch(rule, "12000000")) and okr
            and _read_master(am_r)["instances"][0]["tasks"][0]["optionValues"]["AutoStockReserveWuling"]["values"]["ReserveWuling"] == "12000000"
            and not mastercfg.write_maaend(am_r, fx_st, "AutoStockStaple/AutoStockReserveWuling", "1000")[0], msgr)
    walked, rstrip = [], mastercfg._strip_jsonc; mastercfg._strip_jsonc = lambda t: (walked.append(t), rstrip(t))[1]
    try:
        d5 = tmpdir(); pl, jc = d5 / "p.json", d5 / "j.json"
        pl.write_text('{"url": "https://x/a,]", "re": "\\\\d{6,}", "n": [1, 2]}', encoding="utf-8")
        jc.write_text('{"a": false // 不购买\n, "b": [1, /* x */ 2, ], }', encoding="utf-8")
        gp, n0, gj = mastercfg.jsonc(pl), len(walked), mastercfg.jsonc(jc); gj["b"].append(99); gc, n1 = mastercfg.jsonc(jc), len(walked)
        jc.write_text('{"a": true, // 已改盘\n "b": [3, 4, ], }', encoding="utf-8"); gu, n2 = mastercfg.jsonc(jc), len(walked)
        fls = sorted(fx_st.rglob("*.json"))
        require("JSONC cache & invalidation", n0 == 0 and gp == {"url": "https://x/a,]", "re": "\\d{6,}", "n": [1, 2]} and n1 == 1 and gc == {"a": False, "b": [1, 2]}
                and n2 == 2 and gu == {"a": True, "b": [3, 4]} and len(fls) > 0 and all(mastercfg.jsonc(f) == json.loads(rstrip(f.read_text(encoding="utf-8"))) for f in fls))
    finally: mastercfg._strip_jsonc = rstrip
    for path, val, mg, wok, sfx in (
            ("AutoStockStaple/AutoStockReserveWuling", "240001", None, True, "'240000' → '240001'"),
            ("AutoStockStaple/AutoStockReserveWuling", "240001", ('"240001"', '"240000"'), False, ""),
            ("AutoStockStaple/@enabled", False, None, True, "True → False"),
            ("AutoStockStaple/@enabled", False, ('"enabled": false', '"enabled": true'), False, "")):
        rw = mastercfg.atomic_write_text
        if mg: mastercfg.atomic_write_text = lambda p, tx, **k: Path(p).write_text(tx.replace(*mg), encoding="utf-8")
        try: ok, msg = mastercfg.write_maaend(_reserve_master(), fx_st, path, val)
        finally: mastercfg.atomic_write_text = rw
        require(f"rb {path} {wok}", ok is wok and (not sfx or msg.endswith(sfx)), msg)

    # 3. ProtocolSpace (v2.30.0-rc.1)
    dps = _fix("maaend-protocolspace-v2.30.0-rc.1")
    days = [f"ProtocolSpaceSchedule{d}" for d in ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")]
    amps = _put_master({"instances": [{"tasks": [{"taskName": "ProtocolSpace", "enabled": False, "optionValues": {
        "ProtocolSpaceSchedule": _cb(*days), **{k: _sel(v) for k, v in (
            ("ProtocolSpaceTeamChoose", "ProtocolSpaceTeamChooseDefault"), ("ProtocolSpaceMode", "ByCount"),
            ("ProtocolSpaceSuccessCount", "ProtocolSpaceSuccessCountUnlimited"), ("ProtocolSpaceFailedCount", "ProtocolSpaceFailedCount3"),
            ("ProtocolSpaceTab", "OperatorProgression"), ("OperatorProgression", "OperatorEXP"), ("OperatorEXPRewardsSetOption", "CognitiveCarriers"),
            ("ProtocolSpaceLevel", "ProtocolSpaceLevel05"), ("SkillUpRewardsSetOption", "Protohedron"), ("PromotionsRewardsSetOption", "Protoset"),
            ("WeaponProgression", "WeaponEXP"), ("CrisisDrills", "AdvancedProgression1"))}}}]}]})
    meps = amps.parent / "maaend"; shutil.copytree(dps, meps)
    shw = list(mastercfg.jsonc(dps / "tasks" / "ProtocolSpace.json")["option"]); gps = mastercfg.read_maaend(amps, meps)
    v, o, lb, kids = gps["values"], gps["options"], gps["labels"], gps["children"]
    ops = {vl: nm for nm, vl in o.get("ProtocolSpace/OperatorProgression") or []}
    sp, bxs = v.get("ProtocolSpace/SupplyPlanLimits") or {}, {nm: la for la, nm in gps["inputs"].get("ProtocolSpace/SupplyPlanLimits") or []}
    require("ProtocolSpace read", not [k for k in shw if f"ProtocolSpace/{k}" not in v] and not [k for k in gps["untranslated"] if k.startswith("ProtocolSpace/")]
            and v.get("ProtocolSpace/@enabled") is False and lb.get("ProtocolSpace/@enabled") == "⚔️协议空间" and "T-Creds" in ops and ops["T-Creds"] != "T-Creds"
            and [x for _, x in o.get("ProtocolSpace/ProtocolSpaceTab") or []] == ["OperatorProgression", "WeaponProgression", "CrisisDrills"]
            and [x for _, x in o.get("ProtocolSpace/WeaponTuneRewardsSetOption") or []] == ["CastDie", "HeavyCastDie"]
            and all(f"ProtocolSpace/{k}" in v for k in ("ProtocolSpaceFailedCount", "ProtocolSpaceObtainModeClaim", "SupplyPlanLimits", "ProtocolSpaceSpMedicationExpireWithinDays", "ProtocolSpaceTeamChoose"))
            and len(sp) == 15 and sp.get("SupplyPlanLimit_T_CREDS") == "3580000" and bxs.get("SupplyPlanLimit_T_CREDS") == "折金票" and not any("![" in x for x in bxs.values())
            and kids.get("ProtocolSpace/ProtocolSpaceMode", {}).get("TargetInventory") == ["ProtocolSpace/ProtocolSpaceObtainModeClaim", "ProtocolSpace/SupplyPlanLimits"]
            and "true" in kids.get("ProtocolSpace/AutoFightSetting", {})
            and gps["roots"].get("ProtocolSpace") == ["ProtocolSpace/ProtocolSpaceSchedule", "ProtocolSpace/AutoFightSetting", "ProtocolSpace/ProtocolSpaceTeamChoose", "ProtocolSpace/ProtocolSpaceMode"])
    p = "ProtocolSpace/"
    _writes(lambda pt, vl: mastercfg.write_maaend(amps, meps, pt, vl), lambda: mastercfg.read_maaend(amps, meps)["values"], (
        ("T-Creds", p + "OperatorProgression", "T-Creds", "T-Creds"), ("on", p + "@enabled", True, True),
        ("create", p + "ProtocolSpaceObtainMode", "ObtainScaling1", "ObtainScaling1"), ("no-def", p + "WeaponTuneRewardsSetOption", "HeavyCastDie", "HeavyCastDie"),
        ("bad1", p + "CrisisDrills", "AdvancedProgression9", _NO), ("bad2", p + "OperatorProgression", "Gold", _NO),
        ("sp-part", p + "SupplyPlanLimits", {"SupplyPlanLimit_T_CREDS": "5000000"}, {"SupplyPlanLimit_T_CREDS": "5000000", "SupplyPlanLimit_CAST_DIE": "45"}),
        ("sp-re", p + "SupplyPlanLimits", {"SupplyPlanLimit_T_CREDS": "lots"}, _NO), ("sp-unk", p + "SupplyPlanLimits", {"SupplyPlanLimit_GOLD": "1"}, _NO),
        ("sw-str", p + "AutoFightSetting", "false", False), ("sw-bad", p + "AutoFightSetting", "maybe", _NO)))
    require("PS disk T-Creds", _read_master(amps)["instances"][0]["tasks"][0]["optionValues"]["OperatorProgression"] == _sel("T-Creds"))


def _part_maaend_defs_migration_and_cache():
    """Controller enabledByController cache, v2.28 defs & orphan pruning, option/stock migrations, unread defs."""
    from ark_relay.core import mastercfg
    from ark_relay.core import texts as _tx
    from ark_relay.features import makeup, masterhold, sanity_plan

    # 1. enabledByController cache parity across write_maaend / sanity_plan / makeup
    cp = lambda ca, ct, on: ({**(ca if isinstance(ca, dict) else {}), ct: on} if ct else ca)
    def mxu_sv(doc):
        out = json.loads(json.dumps(doc))
        for inst in out.get("instances") or []:
            for t in inst.get("tasks") or []:
                c = cp(t.get("enabledByController"), inst.get("controllerName"), t.get("enabled"))
                t.pop("enabledByController", None) if c is None else t.__setitem__("enabledByController", c)
        return out
    flgs = lambda d: [(t.get("taskName"), t.get("enabled"), t.get("enabledByController")) for i in d.get("instances") or [] for t in i.get("tasks") or []]
    fxe, ctrl = _fix("maaend-v2.33-essence"), "Win32-Front"; m16 = json.loads((fxe / "master-1016.json").read_text(encoding="utf-8"))
    def chkw(lbl, rt, tch, unt):
        doc = _read_master(rt); sv = mxu_sv(doc)
        require(lbl, all(isinstance((c := (t := _task_of(doc, nm)).get("enabledByController")), dict) and c.get(ctrl) is t.get("enabled")
                         and ((st := _task_of(sv, nm)).get("enabled"), st.get("enabledByController")) == (t.get("enabled"), c) for nm in tch)
                and all(_task_of(doc, nm) == w for nm, w in unt.items()))
    require("fixture/port/108 shapes",
            (_task_of(m16, "ProtocolSpace")["enabled"], _task_of(m16, "ProtocolSpace")["enabledByController"]) == (False, {ctrl: True})
            and _task_of(m16, "AutoEssence")["enabledByController"] is True
            and [n for (n, *a), b in zip(flgs(m16), flgs(mxu_sv(m16)), strict=True) if tuple(a) != b[1:]] == ["ProtocolSpace", "AutoEssence"]
            and cp(True, ctrl, False) == {ctrl: False} and cp(None, ctrl, True) == {ctrl: True}
            and cp({"ADB": False, ctrl: True}, ctrl, False) == {"ADB": False, ctrl: False} and cp(True, None, False) is True and cp(None, "", True) is None
            and all((t := {"taskName": "X", "enabled": w, **({} if ca == "<absent>" else {"enabledByController": json.loads(json.dumps(ca))})},
                     bef := json.loads(json.dumps(t)), ch := mastercfg.set_maaend_enabled(t, on, cn), wc := cp(bef.get("enabledByController"), cn, on),
                     t == {"taskName": "X", "enabled": on, **({"enabledByController": wc} if wc is not None or "enabledByController" in bef else {})} and ch == (t != bef))[-1]
                    for ca in ("<absent>", None, True, False, {}, {ctrl: True}, {ctrl: False}, {"ADB": True}, {"ADB": False, ctrl: True})
                    for cn in (ctrl, None, "") for on in (True, False) for w in (True, False)))
    rwm, kwm = _put_master(m16, tmpdir(), indent=2), {n: _task_of(m16, n) for n in ("AutoEssence", "DailyRewards")}
    for nm, on, unt in (("ProtocolSpace", True, kwm), ("ProtocolSpace", False, kwm), ("AutoEssence", False, {"DailyRewards": kwm["DailyRewards"]})):
        require(f"wm {nm}={on}", mastercfg.write_maaend(rwm, fxe, f"{nm}/@enabled", on)[0]); chkw(f"wm {nm}", rwm, [nm], unt)
    rsp = _put_master(m16, tmpdir(), indent=2); bsp = _master_file(rsp).read_bytes()
    require("sanity_plan", sanity_plan.set_plan(rsp, "Essence")[0] and _master_file(rsp).read_bytes() == bsp
            and sanity_plan.set_plan(rsp, "OperatorProgression", "T-Creds")[0]
            and (_task_of(_read_master(rsp), "ProtocolSpace")["enabled"], _task_of(_read_master(rsp), "AutoEssence")["enabled"]) == (True, False))
    chkw("sp PS", rsp, ["ProtocolSpace", "AutoEssence"], {"DailyRewards": kwm["DailyRewards"]})
    require("sp back", sanity_plan.set_plan(rsp, "Essence")[0]); chkw("sp Ess", rsp, ["ProtocolSpace", "AutoEssence"], {"DailyRewards": kwm["DailyRewards"]})
    def srun(run, en, ca, fst=True):
        doc = json.loads(json.dumps(m16))
        doc["instances"][0]["tasks"].insert(0 if fst else len(doc["instances"][0]["tasks"]), {"taskName": makeup.STASH, "enabled": en, "enabledByController": ca, "optionValues": {}})
        rt = _put_master(doc, tmpdir(), indent=2); cfg = types.SimpleNamespace(automas_dir=rt, state_dir=tmpdir(), maaend_dir=fxe); bf = _master_file(rt).read_bytes()
        ch, w = makeup.stash_first(cfg, run, makeup.datetime(2026, 10, 17, 4, 0, tzinfo=makeup.SERVER_TZ)); return doc, rt, cfg, bf, ch, w
    d1, r1, c1, _, ch1, w1 = srun("r1", False, True, False); kmk = {n: _task_of(d1, n) for n in ("ProtocolSpace", "AutoEssence", "DailyRewards")}
    require("mk1", ch1 and w1 == ""); chkw("mk1c", r1, [makeup.STASH], kmk); masterhold.restore(c1); require("mk restore", flgs(_read_master(r1)) == flgs(d1))
    for run, ca in (("r2", {"ADB": False, ctrl: True}), ("r3", True)):
        _, rn, _, bn, ch, w = srun(run, True, ca); require(f"mk noop {run}", not ch and w == "" and _master_file(rn).read_bytes() == bn)
    _, r4, _, _, ch4, w4 = srun("r4", True, {"ADB": True, ctrl: False})
    require("mk4", ch4 and w4 == "" and _task_of(_read_master(r4), makeup.STASH)["enabledByController"] == {"ADB": True, ctrl: True}); chkw("mk4c", r4, [makeup.STASH], kmk)

    # 2. v2.28 defs + orphan pruning
    fx2, r228 = _fix("maaend228"), tmpdir(); am2 = r228 / "AUTO-MAS"; os.environ["ARK_STATE_DIR"] = str(r228 / "state")
    put2 = lambda ts: _put_master({"instances": [{"tasks": ts}]}, am2, sid="x")
    put2([{"taskName": "AutoEssence", "enabled": True, "optionValues": {"AutoEssenceDoOverride": _sw(False), "AutoEssenceObtainMode": _sel("ObtainScaling1"),
            "AutoEssenceRepeatCount": _inp("AutoEssenceRepeatCountValue", "99"), "AutoEssenceChooseLocation": _cb("WLSwordVaultDale"), "EssenceFilterAfterBattle": _sw(True)}},
          {"taskName": "AutoUseSpMedication", "enabled": True, "optionValues": {"AutoUseSpMedicationExpireWithinDays": _sel("Days3")}},
          {"taskName": "AutoCollect", "enabled": True, "optionValues": {"AutoCollectRoutes": _cb("Route1"), "AutoCollectSchedule": _cb("AutoCollectScheduleMonday")}}])
    rd2, ksp = mastercfg.read_maaend(am2, fx2), "AutoEssence/AutoEssenceSpMedicationExpireWithinDays"
    check("228 read", ({k: v for k, v in rd2["labels"].items() if not _HAN.search(v or "")}, rd2.get("untranslated"),
                       all(bool(rd2["options"].get(k)) for k in ("AutoEssence/AutoEssenceObtainMode", "AutoEssence/AutoUseSpMedication", ksp, "AutoCollect/AutoCollectSchedule")),
                       [v for _, v in rd2["options"].get(ksp, [])], all(_HAN.search(lb) for lb, _ in rd2["options"].get(ksp, [])),
                       rd2["values"].get(ksp), rd2.get("orphans"), any(k.startswith("AutoUseSpMedication/") for k in rd2["values"])),
          ({}, [], True, ["All", "Days10", "Days7", "Days3", "Days1"], True, "Days3", ["AutoUseSpMedication"], False))
    _writes(lambda p, v: mastercfg.write_maaend(am2, fx2, p, v), lambda: mastercfg.read_maaend(am2, fx2)["values"], (
        ("bad", ksp, "Days99", _NO), ("All", ksp, "All", "All"), ("unk", "AutoEssence/不存在的项", "x", _NO)))
    def prn(fx):
        with _caught(mastercfg.log) as g: rem, nt = mastercfg.prune_maaend_orphans(am2, fx)
        return rem, nt, [(x.levelno, x.getMessage()) for x in g.recs], [(getattr(x, "ark_alarm", None) or (None,))[0] for x in g.recs]
    rem, nt, recs, tis = prn(fx2); put2([{"taskName": "CreditShoppingN2", "enabled": True, "optionValues": {}}, {"taskName": "__MXU_WEBHOOK__", "enabled": True, "optionValues": {}}])
    live_safe = (mastercfg.read_maaend(am2, fx2).get("orphans"), mastercfg.prune_maaend_orphans(am2, fx2)[0])
    orp = {"taskName": "AutoUseSpMedication", "enabled": False, "optionValues": {}}; put2([dict(orp)]); rd_o, _, rco, _ = prn(fx2)
    fxc = lambda: (lambda d: (shutil.copytree(fx2, d), d)[1])(tmpdir() / "me")
    fxb = fxc(); (fxb / "tasks" / "CreditShopping.json").write_text('{ "task": [ {"name": "AutoUseSpMedication"} ] <<< not json', encoding="utf-8")
    put2([dict(orp, enabled=True)]); rb, nb, rcb, _ = prn(fxb); keep_b = _read_master(am2, "x")["instances"][0]["tasks"]
    unr_r = []
    for mut, fn in ((lambda fx: (fx / "interface.json").write_text("{ broken", encoding="utf-8"), "interface.json"),
                    (lambda fx: ((fx / "tasks" / "PuzzleSolver.json").unlink(), (fx / "tasks" / "PuzzleSolver.json").mkdir()), "PuzzleSolver.json")):
        fxm = fxc(); mut(fxm); put2([dict(orp, enabled=True)]); rm_, nm_ = mastercfg.prune_maaend_orphans(am2, fxm); unr_r.append((rm_, fn in nm_))
    check("228 prune & safety", (
        rem, [lv for lv, m in recs if "AutoUseSpMedication（开着）" in m and "删掉" in m], _tx.MAAEND_PRUNED in tis,
        "AutoUseSpMedication" in nt and "-orphans.bak" in nt, bool(list((r228 / "state" / "backups" / "mxu-MaaEnd.json").glob("mxu-MaaEnd.json.*-orphans.bak"))),
        sorted(p.name for p in _cfg_dir(am2, "x").glob("*.bak*")), live_safe, rd_o,
        [lv for lv, m in rco if "AutoUseSpMedication（关着）" in m and "删掉" in m], rb,
        [lv for lv, m in rcb if "没有删" in m and "CreditShopping.json" in m], "CreditShopping.json" in nb and "AutoUseSpMedication" in nb,
        keep_b == [dict(orp, enabled=True)], unr_r),
        (["AutoUseSpMedication"], [logging.WARNING], True, True, True, [], ([], []), ["AutoUseSpMedication"], [logging.WARNING], [], [logging.WARNING], True, True, [([], True)] * 2))

    # 3. Option migration (09-10) + beta.5 phone page + stock switch migration (10-10) + unread defs
    fx9, dm = _fix("maaend-2026-09-10"), tmpdir(); mem, amm = dm / "maaend", dm / "automas"; (mem / "tasks" / "AutoEssence").mkdir(parents=True)
    shutil.copy(fx9 / "tasks" / "AutoCollect.json", mem / "tasks" / "AutoCollect.json"); shutil.copy(fx9 / "tasks" / "AutoEssence" / "AutoEssence.json", mem / "tasks" / "AutoEssence" / "AutoEssence.json")
    ifc = json.loads((fx9 / "interface.json").read_text(encoding="utf-8")); ifc["import"] = ["tasks/AutoCollect.json", "tasks/AutoEssence/AutoEssence.json"]
    (mem / "interface.json").write_text(json.dumps(ifc), encoding="utf-8")
    mfm = _master_file(amm, "59da8762"); mfm.parent.mkdir(parents=True); shutil.copy(fx9 / "master-before.json", mfm); os.environ["ARK_STATE_DIR"] = str(dm / "state")
    bm = json.loads(mfm.read_text(encoding="utf-8")); old_r = set(_task_of(bm, "AutoCollect")["optionValues"]["AutoCollectRoutes"]["caseNames"])
    mastercfg._last_error.pop("migrate_ask", None)
    with _caught(mastercfg.log, logging.WARNING) as gm: chm, ntm = mastercfg.migrate_maaend_options(amm, mem)
    wm, am_d = gm.msgs(), json.loads(mfm.read_text(encoding="utf-8")); ac, aem = _task_of(am_d, "AutoCollect")["optionValues"], _task_of(am_d, "AutoEssence")["optionValues"]
    val, wul = set(ac["AutoCollectValleyIVRareRoutes"]["caseNames"]), set(ac["AutoCollectWulingRareRoutes"]["caseNames"])
    in_h = lambda doc, pr: any(pr(t) for e in doc.get("recentlyClosed") or [] for t in e.get("tasks") or [])
    amb5 = tmpdir() / "AUTO-MAS"; _master_file(amb5, "x").parent.mkdir(parents=True); _master_file(amb5, "x").write_text((fx9 / "master-before.json").read_text(encoding="utf-8"), encoding="utf-8")
    mastercfg.migrate_maaend_options(amb5, fx9); rb5, ap, vr = mastercfg.read_maaend(amb5, fx9), "AutoCollect/", ["Route4", "Route5", "Route6", "Route13", "Route14"]
    ob5 = ("AutoCollectSchedule", "AutoCollectMode", "AutoCollectValleyIV", "AutoCollectValleyIVRareRoutes", "AutoCollectValleyIVCommonRoutes", "AutoCollectWuling", "AutoCollectWulingRareRoutes", "AutoCollectWulingCommonRoutes")
    check("09-10 migrate & beta5 page", (
        bool(chm), "AutoCollectRoutes" not in ac and "AutoCollectCommonRoutes" not in ac, val, wul, val | wul, ac["AutoCollectValleyIVCommonRoutes"]["caseNames"],
        bool(ac["AutoCollectValleyIV"]["value"] and ac["AutoCollectWuling"]["value"]), ac["AutoCollectValleyIVRareRoutes"]["type"],
        "AutoCollectMode" not in ac and any("中继不替你挑" in w and "AutoCollectMode" in w for w in wm), aem["AutoEssenceChooseLocation"]["caseNames"],
        "AutoEssenceMenu" not in aem and "AutoUseSpMedication" not in aem and any("AutoEssenceMenu" in w and "AutoUseSpMedication" in w for w in wm),
        "EssenceFilterAfterBattleSelectInputLanguage" not in aem, aem["AutoEssenceRepeatCount"]["values"]["AutoEssenceRepeatCountValue"],
        _task_of(am_d, "CreditShoppingN2")["optionValues"] == _task_of(bm, "CreditShoppingN2")["optionValues"],
        [t for t in am_d["instances"][0]["tasks"] if t["taskName"].startswith("__")] == [t for t in bm["instances"][0]["tasks"] if t["taskName"].startswith("__")],
        len(am_d["instances"][0]["tasks"]) == len(bm["instances"][0]["tasks"]), bool(list((dm / "state" / "backups" / "mxu-MaaEnd.json").glob("mxu-MaaEnd.json.*-migrate.bak"))),
        sorted(p.name for p in mfm.parent.glob("*.bak*")), "备份" in ntm and "按原意改写" in ntm and "最近关闭" in ntm,
        in_h(bm, lambda t: "AutoCollectRoutes" in (t.get("optionValues") or {})),
        any(in_h(am_d, lambda t, k=k: k in (t.get("optionValues") or {})) for k in ("AutoCollectRoutes", "AutoEssenceChallengeMode")),
        in_h(am_d, lambda t: t.get("taskName") == "SellProduct"), mastercfg.migrate_maaend_options(amm, mem),
        all(ap + k in rb5["values"] and bool(_HAN.search(rb5["labels"].get(ap + k) or "")) for k in ob5),
        [k for k in rb5.get("untranslated") or [] if k.startswith(ap)], ap + "AutoCollectRoutes" in rb5["values"],
        [v for _, v in rb5["options"][ap + "AutoCollectValleyIVRareRoutes"]], [v for _, v in rb5["options"][ap + "AutoCollectWulingRareRoutes"]],
        all("：" in lb for lb, _ in rb5["options"][ap + "AutoCollectWulingRareRoutes"]), [v for _, v in rb5["options"][ap + "AutoCollectMode"]],
        rb5["values"][ap + "AutoCollectValleyIVRareRoutes"], rb5["values"][ap + "AutoCollectWulingCommonRoutes"], rb5["values"][ap + "AutoCollectWuling"], rb5["values"][ap + "AutoCollectMode"]),
        (True, True, set(vr), {f"Route{i}" for i in (1, 2, 3, 7, 8, 9, 10, 11, 12, 15, 16, 17)}, old_r, [], True, "checkbox", True,
         ["WLSwordVaultDale", "WLQingboStockade"], True, True, "99", True, True, True, True, [], True, True, False, True, ([], ""),
         True, [], False, vr, [f"Route{i}" for i in (1, 2, 3, 7, 8, 9, 10, 11, 12, 15, 16, 17)], True, ["Always", "TargetInventory"], vr, [], True, "Always"))
    _writes(lambda p, v: mastercfg.write_maaend(amb5, fx9, p, v), lambda: mastercfg.read_maaend(amb5, fx9)["values"], (
        ("common", ap + "AutoCollectWulingCommonRoutes", ["CommonRoute3"], ["CommonRoute3"]), ("mode", ap + "AutoCollectMode", "TargetInventory", "TargetInventory"),
        ("off", ap + "AutoCollectValleyIV", False, False), ("bad", ap + "AutoCollectWulingRareRoutes", ["Route99"], _NO)))

    fx10 = _fix("maaend-2026-10-10"); skeys = tuple(f"AutoStockBuy{g}{r}" for r in ("ValleyIV", "Wuling") for g in ("DailyGoods", "StockFactoryGoods", "CulturalGoods"))
    sov = lambda d: _task_of(d, "AutoStockStaple")["optionValues"]
    def st_st(doc):
        d = tmpdir(); me = d / "me"; (me / "tasks").mkdir(parents=True); (me / "locales" / "interface").mkdir(parents=True)
        shutil.copy(fx10 / "AutoStockStaple.json", me / "tasks" / "AutoStockStaple.json"); (me / "interface.json").write_text('{"import":["tasks/AutoStockStaple.json"]}', encoding="utf-8")
        shutil.copy(fx10 / "zh_cn-AutoStockStaple.json", me / "locales" / "interface" / "zh_cn.json"); am = _put_master(doc, d / "am", sid="59da8762")
        os.environ["ARK_STATE_DIR"] = str(d / "state"); return am, me, _master_file(am, "59da8762"), d
    bs = json.loads((fx10 / "master-before.json").read_text(encoding="utf-8")); picks = {k: sov(bs)[k]["caseNames"] for k in skeys}
    ams, mes, mfs, ds = st_st(bs); chs, nts = mastercfg.migrate_maaend_options(ams, mes); afs = json.loads(mfs.read_text(encoding="utf-8")); ovs = sov(afs)
    odd = json.loads(json.dumps(bs)); sov(odd)["AutoStockBuyDailyGoodsValleyIV"]["caseNames"] = ["JakubsLegacy", "NoSuchItem"]
    amo, meo, mfo, _ = st_st(odd); cho, _ = mastercfg.migrate_maaend_options(amo, meo)
    def run_u(st_tx, iface='{"import":["tasks/AutoCollect.json","tasks/StashBackpack.json"]}'):
        am = _put_master({"instances": [{"id": "automas", "tasks": [{"taskName": "AutoCollect", "enabled": True, "optionValues": {"AutoCollectMode": _sel("Always"), "StashBackpackMode": _sel("Deposit"), "OldDeadKey": _sw(True)}}]}]})
        me = am.parent / "me"; (me / "tasks").mkdir(parents=True); (me / "interface.json").write_text(iface, encoding="utf-8")
        (me / "tasks" / "AutoCollect.json").write_text('{"task":[{"name":"AutoCollect","option":["AutoCollectMode","StashBackpackMode"]}],"option":{"AutoCollectMode":{"type":"select","cases":[{"name":"Always"}]}}}', encoding="utf-8")
        (me / "tasks" / "StashBackpack.json").write_text(st_tx, encoding="utf-8"); ch, nt = mastercfg.migrate_maaend_options(am, me)
        return ch, nt, _read_master(am)["instances"][0]["tasks"][0]["optionValues"]
    gs = '{"option":{"StashBackpackMode":{"type":"select","cases":[{"name":"Deposit"}]}}}'
    _, _, vok = run_u(gs); cb_r, nb_r, vb = run_u(gs[:-1] + " oops"); ci_r, ni_r, vi = run_u(gs, "{broken")
    check("10-10 stock switch & unread defs", (
        all(sov(bs)[k]["type"] == "checkbox" for k in skeys), len(chs), all(ovs[k] == _sw(bool(picks[k])) and ovs[k + "Items"] == _cb(*picks[k]) for k in skeys),
        ovs["AutoStockBuyStockFactoryGoodsValleyIV"]["value"], ovs["AutoStockBuyDailyGoodsValleyIVItems"]["caseNames"],
        {k: v for k, v in ovs.items() if k.endswith("Limit")} == {k: v for k, v in sov(bs).items() if k.endswith("Limit")},
        {k: ovs[k] for k in ("AutoStockStapleValleyIV", "AutoStockStapleWuling", "AutoStockStapleSchedule")} == {k: sov(bs)[k] for k in ("AutoStockStapleValleyIV", "AutoStockStapleWuling", "AutoStockStapleSchedule")},
        afs["instances"][0]["tasks"][1] == bs["instances"][0]["tasks"][1],
        [json.loads(p.read_text(encoding="utf-8")) for p in (ds / "state" / "backups" / "mxu-MaaEnd.json").glob("mxu-MaaEnd.json.*-migrate.bak")],
        sorted(p.name for p in mfs.parent.glob("*.bak*")),
        "备份" in nts and "改成了开关" in nts and "四号谷地稳定物资购买 · 工业货品：改成了开关，设为关（原来一样都没勾）" in nts and "AutoStockBuy" not in nts,
        mastercfg.migrate_maaend_options(ams, mes), sov(json.loads(mfo.read_text(encoding="utf-8")))["AutoStockBuyDailyGoodsValleyIV"], len(cho),
        "OldDeadKey" not in vok and "StashBackpackMode" in vok and not cb_r and "StashBackpack.json" in nb_r and "StashBackpackMode" in vb and "OldDeadKey" in vb and not ci_r and "interface.json" in ni_r and "OldDeadKey" in vi,
        (mastercfg._maaend_task({"instances": [{"id": "o", "tasks": [{"taskName": "T", "x": 1}]}, {"id": "automas", "tasks": [{"taskName": "T", "x": 2}]}]}, "T") or {}).get("x"),
        (mastercfg._maaend_task({"instances": [{"tasks": [{"taskName": "T", "x": 3}]}]}, "T") or {}).get("x")),
        (True, 6, True, False, ["JakubsLegacy"], True, True, True, [bs], [], True, ([], ""), _cb("JakubsLegacy", "NoSuchItem"), 5, True, 2, 3))


def _part_maaend_log_parsing_and_sanity():
    """Name mismatch, weekday skip & report, essence met & stamina out, sanity rules/fit/anchor, round upper bound."""
    from ark_relay.core import collector, ledger, texts
    from ark_relay.core.config import RunRecord
    from ark_relay.features import collector_maaend, handle, outcome
    from ark_relay.features.collector_maaend import parse_maaend_log

    tmp = tmpdir(); os.environ.update(ARK_STATE_DIR=str(tmp), ARK_HISTORY_DIR=str(tmp))

    # 1. Name mismatch (09-06 / 09-18) + refresh_raw
    r96 = fx_dir(HERE, "gamesim") / "corpus" / "maaend" / "v3-0906-automas-misjudged" / "automas" / "history" / "2026-09-06" / "endfield" / "MaaEnd-05-40-21"
    r918, rmm = _fix("maaend-2026-09-18") / "MaaEnd-05-26-03", tmpdir()
    l96t = r96.with_suffix(".log").read_text(encoding="utf-8"); l96l = l96t.splitlines(keepends=True)
    cut = next(i for i, ln in enumerate(l96l) if "任务开始: 🛒据点交易" in ln) + 1
    cls = "[2026-09-06 09:59:50] 任务开始: ❌关闭游戏（PC）\n[2026-09-06 09:59:55] 任务完成: ❌关闭游戏（PC）\n"
    def mk_r(day, st, res, lg):
        d = rmm / day / "endfield"; d.mkdir(parents=True, exist_ok=True)
        shutil.copy2(res, d / f"{st}.json") if isinstance(res, Path) else (d / f"{st}.json").write_text(json.dumps({"maaend_result": res}, ensure_ascii=False), encoding="utf-8")
        shutil.copy2(lg, d / f"{st}.log") if isinstance(lg, Path) else (d / f"{st}.log").write_text(lg, encoding="utf-8")
        return collector.parse_record(d / f"{st}.json", rmm)
    j96, l96, vd = r96.with_suffix(".json"), r96.with_suffix(".log"), lambda r: (r.ok, r.failed_tasks)
    rc_closed = mk_r("2026-09-06", "MaaEnd-05-40-22", j96, l96t + cls)
    rdc = rmm / "2026-09-06" / "rid-closed"; rdc.mkdir(parents=True, exist_ok=True); (rdc / "0.log").write_text(l96t + cls, encoding="utf-8")
    fr = collector.refresh_raw({"run_id": "2026-09-06/endfield/MaaEnd-05-40-22", "script": "MaaEnd", "ok": False, "failed_tasks": ["SellProduct"],
                                "raw": {"automas_record_id": "rid-closed", "maaend_result": "MaaEnd 部分任务执行失败: SellProduct"}}, rmm)
    check("name mismatch & refresh_raw", (
        vd(mk_r("2026-09-06", "MaaEnd-05-40-21", j96, l96)), vd(rc_closed), rc_closed.raw.get("maaend_name_mismatch"),
        mk_r("2026-09-06", "MaaEnd-06-14-25", "MaaEnd 部分任务执行失败: SellProduct", "".join(l96l[:cut])).ok,
        vd(mk_r("2026-09-06", "MaaEnd-06-20-00", "MaaEnd 部分任务执行失败: ⚔️协议空间", l96)),
        vd(mk_r("2026-09-18", "MaaEnd-05-26-03", r918.with_suffix(".json"), r918.with_suffix(".log"))),
        (lambda r: (r.transitional, r.failed_tasks))(mk_r("2026-09-06", "MaaEnd-06-51-56", "[自动采集] 模拟器启动失败", "模拟器启动失败, 无日志记录\n")),
        fr.get("ok"), fr.get("failed_tasks"),
        bool(collector.refresh_raw({"run_id": "2026-09-18/endfield/MaaEnd-05-26-03", "script": "MaaEnd", "ok": False, "failed_tasks": ["基质刷取"], "raw": {}}, rmm).get("ok"))),
        ((False, ["SellProduct"]), (True, []), ["SellProduct"], False, (False, ["协议空间"]), (False, ["基质刷取"]), (True, ["模拟器启动失败"]), True, [], False))

    # 2. Schedule skip & report + essence met & stamina out
    r05 = parse_maaend_log(_replay("2026-09-05/endfield/MaaEnd-05-27-42.log")); psk = tmp / "sk.log"
    psk.write_text("[2026-09-06 09:41:39.529] 任务开始: 🎁赠送干员礼物\n[2026-09-06 09:44:06.485] 任务完成: 🎁赠送干员礼物\n[2026-09-06 09:51:43.971] 任务开始: 🛒据点交易\n[2026-09-06 09:53:39.232] 任务完成: 🛒据点交易\n"
                   "[2026-09-06 09:53:40.071] 任务开始: ⚔️协议空间\n[2026-09-06 09:53:40.154] 现在游戏时间是周二，根据执行周期跳过任务\n[2026-09-06 09:53:40.221] 任务完成: ⚔️协议空间\n[2026-09-06 09:53:41.000] 任务开始: 📅日常奖励领取\n[2026-09-06 09:55:00.000] 任务完成: 📅日常奖励领取\n", encoding="utf-8")
    rsk, f27 = parse_maaend_log(psk), parse_maaend_log(_fix("maaend-farm-drops/2026-09-27.log"))
    ent = lambda raw, inc="": {"run_id": "2026-09-06/endfield/MaaEnd-05-40-21", "script": "MaaEnd", "user": "u", "ok": True,
                               "started": _t(6, 9, 41, month=9).isoformat(), "finished": _t(6, 9, 55, month=9).isoformat(),
                               "incomplete": inc, "duration_known": True, "transitional": False, "failed_tasks": [], "raw": raw, "drops": {}, "recruits": {}, "sanity": None, "sanity_full_at": ""}
    esk = ent(dict(rsk, tasks_shot=["赠送干员礼物", "据点交易", "日常奖励领取"]))
    _, bsk = ledger.format_daily("2026-09-06", [esk]); ft, (_, b05) = ledger.daily_footnote([esk]), ledger.format_daily("2026-09-05", [ent(r05)])
    n05 = ledger._block_maaend({"ok": True, "raw": r05, "started": "2026-09-05T09:00:00+08:00"}, r05, _t(5, 9, 55, month=9))[4]
    rec16 = _replay("2026-10-16/endfield"); h16, a16 = (rec16 / "MaaEnd-09-53-33.log").read_text(encoding="utf-8"), "\n" + (rec16 / "2026-10-16-3.log").read_text(encoding="utf-8")
    met_l, bad = "勾选武器的基质均已满足", lambda cs: {c.label: c.detail for c in cs if not c.ok}
    c16 = outcome.maaend_checks(h16 + a16, [], own_log=True); msg16 = outcome.summarize(c16, "MaaEnd")
    lns2 = (outcome.summarize(outcome.maaend_checks(h16 + "[2026-10-16 14:12:00.000] 任务开始: ⚔️协议空间\n[2026-10-16 14:12:20.000] 任务完成: ⚔️协议空间\n" + a16, [], own_log=True), "MaaEnd") or "").splitlines()
    gen16 = "\n".join(x for x in h16.splitlines() if met_l not in x) + "\n"; raw16 = parse_maaend_log(rec16 / "MaaEnd-09-53-33.log")
    _, b16 = ledger.format_daily("2026-10-16", [ent(raw16, msg16)]); (tmp / "gen.log").write_text(gen16, encoding="utf-8"); graw16 = parse_maaend_log(tmp / "gen.log")
    mid_l = "[2026-11-26 21:00:00.000] 任务开始: 🪨基质刷取\n[2026-11-26 21:00:10.000] 当前理智: 240/240\n[2026-11-26 21:01:20.000] ✅已完成一次基质刷取\n[2026-11-26 21:01:25.000] 🎯目标模式：勾选武器的基质均已满足，结束任务\n[2026-11-26 21:01:26.000] 🎉目标模式：基质目标已满足或任务结束\n[2026-11-26 21:01:27.000] 任务完成: 🪨基质刷取\n[2026-11-26 21:01:30.000] 自动执行任务完成\n"
    (tmp / "mid.log").write_text(mid_l, encoding="utf-8"); mraw = parse_maaend_log(tmp / "mid.log"); _, mb = ledger.format_daily("2026-11-26", [ent(mraw)])
    lp19 = _fix("maaend-2026-10-19/MaaEnd-07-14-29.log"); log19 = lp19.read_text(encoding="utf-8"); st19 = "😴**体力不足，任务结束**"
    str19 = "\n".join(ln for ln in log19.splitlines() if "体力不足" not in ln and "如需继续刷取" not in ln); prx = {n: rx for n, rx, _ in outcome._MAAEND_WORK}["协议空间"]
    require("skip / essence met / stamina out",
            "自动采集" not in (r05.get("tasks_done") or []) and (r05.get("maaend_tasks_skipped") or {}).get("自动采集") == "周六"
            and r05.get("maaend_collect_skipped") == "周六" and "maaend_collect_total" not in r05 and "协议空间" not in (rsk.get("tasks_done") or [])
            and rsk.get("maaend_tasks_skipped") == {"协议空间": "周二"} and not rsk.get("maaend_farm") and f27.get("maaend_farm") == "协议空间"
            and "协议空间" in (f27.get("tasks_done") or []) and not f27.get("maaend_tasks_skipped")
            and "按排班跳过、没有做：协议空间（今天周二）" in bsk and "做了 赠送干员礼物、据点交易、日常奖励领取" in bsk and "刷 协议空间" not in bsk
            and "协议空间" not in ft and "据点交易" in ft and "自动采集 今天周六不是采集日" in b05 and "按排班跳过、没有做：自动采集" not in b05
            and any("周六不是采集日" in n and "按排班跳过" in n for n in n05) and not any("自动采集" in n and "做了" in n for n in n05)
            and met_l in h16 and not any(k.startswith("基质刷取") for k in bad(c16)) and msg16 is None
            and texts.OUTCOME_ESSENCE_MET_HEAD + "基质刷取" in lns2 and not any(ln.startswith("干成的") and "基质刷取" in ln for ln in lns2)
            and "180 秒" in bad(outcome.maaend_checks(gen16 + a16, [], own_log=True)).get("基质刷取 真的刷了", "")
            and raw16.get("maaend_essence_met") is True and "maaend_farm" not in raw16 and texts.ESSENCE_TARGET_MET in b16 and "刷 基质刷取" not in b16 and "没干完" not in b16
            and "maaend_essence_met" not in graw16 and graw16.get("maaend_farm") == "基质刷取"
            and mraw.get("maaend_essence_met") is True and mraw.get("maaend_farm") == "基质刷取" and mraw.get("maaend_farm_runs") == 1
            and bad(outcome.maaend_checks(mid_l, [], own_log=True)) == {} and texts.ESSENCE_TARGET_MET_AFTER_FARM in mb and texts.ESSENCE_TARGET_MET not in mb
            and all(texts.plain(t) == [] for t in (texts.ESSENCE_TARGET_MET, texts.ESSENCE_TARGET_MET_AFTER_FARM, texts.OUTCOME_ESSENCE_MET_HEAD,
                                                   texts.ESSENCE_FILLER_SWITCHED, texts.essence_filler_friend_body(["玉中身", "唤月"]), texts.essence_filler_friend_body([])))
            and st19 in log19 and "基质刷取 真的刷了" not in bad(outcome.maaend_checks(log19, []))
            and "76 秒" in bad(outcome.maaend_checks(str19, [])).get("基质刷取 真的刷了", "")
            and parse_maaend_log(lp19).get("sanity_exhausted") is True and bool(prx.search(st19)) and bool(prx.search("理智不足")))

    # 3. Sanity parsing, overflow, collect retry, full-at anchor, fit, one-formula, round upper bound
    ptxt = lambda tx: ((tmp / "x.log").write_text(tx, encoding="utf-8"), collector.parse_maaend_log(tmp / "x.log"))[1]
    lns = lambda d, rs: "".join(f"[2026-08-{d} {t}] {m}\n" for t, m in rs)
    g1 = ptxt(lns(24, (("09:36:31.345", "当前理智 201/360"), ("09:36:32.000", "进入协议空间成功"), ("09:37:24.957", "当前理智 201/360"), ("09:37:25.648", "尝试使用理智消耗许可"), ("09:37:26.000", "确认领取奖励"), ("09:37:31.284", "理智不足，结束任务"))))
    g2 = ptxt(lns(25, (("09:38:08.067", "当前理智 241/360"), ("09:38:25.358", "进入协议空间成功"), ("09:39:21.584", "当前理智 241/360"), ("09:39:22.286", "尝试使用理智消耗许可"), ("09:39:31.507", "进入协议空间成功"), ("09:40:21.032", "当前理智 81/360"), ("09:40:21.767", "尝试使用理智消耗许可"), ("09:40:22.006", "理智不足，尝试不使用理智消耗许可"), ("09:40:28.560", "理智不足，结束任务"))))
    g3 = ptxt(lns(25, (("10:00:00.000", "当前理智 120/360"), ("10:00:01.000", "尝试使用理智消耗许可"), ("10:01:00.000", "当前理智 80/360"), ("10:01:01.000", "尝试使用理智消耗许可"), ("10:01:02.000", "确认领取奖励"))))
    gov = ptxt("".join(f"[2026-09-03 {t}] 当前理智 {v}/360\n[2026-09-03 {t[:-4]}.999] 尝试使用理智消耗许可\n" for t, v in (("11:52:57.875", 979), ("11:55:09.730", 899), ("11:57:10.293", 819), ("11:59:36.505", 739), ("12:01:29.861", 659))))
    r1, r2, c11, dsan = _t(25, 9, 42, month=8), _t(25, 13, 19, month=8), collector.parse_maaend_log(_fix("collect-retry-2026-09-11/automas-MaaEnd-06-17-17.log")), _fix("maaend-sanity-1013")
    ra, rz = {}, {"sanity": 0, "sanity_exhausted": True, "sanity_cap": 360}
    collector._enrich_record(ra, "MaaEnd", dsan / "2026-10-12_MaaEnd-06-04-00.log", True, [], _t(12, 10, 58, 40))
    collector._enrich_record(rz, "MaaEnd", Path("/nonexistent/MaaEnd.log"), True, [], _t(12, 10, 58, 40))
    src13, anc = (dsan / "2026-10-13_MaaEnd-05-36-57.log").read_text(encoding="utf-8"), []
    for fst in (160, 60):
        p13 = tmpdir() / "M.log"; p13.write_text(src13.replace("当前理智 198/360", f"当前理智 {fst}/360"), encoding="utf-8")
        r13 = {}; collector._enrich_record(r13, "MaaEnd", p13, True, [], _t(13, 9, 54)); anc.append((r13.get("sanity"), r13.get("sanity_full_at") or ""))
    log08 = dsan / "2026-10-08_MaaEnd-05-29-15.log"; crow = lambda o, fin=_t(8, 9, 57): ledger._block_maaend({"ok": True, "raw": o, "sanity": o.get("sanity")}, o, fin)[1]
    r08 = parse_maaend_log(log08); l08 = log08.read_text(encoding="utf-8").splitlines(keepends=True); i08 = next(i for i, x in enumerate(l08) if "补充理智" in x)
    b08 = tmpdir() / log08.name; b08.write_text("".join(l08[:i08] + l08[i08 + 1:]), encoding="utf-8"); ob08, o13 = parse_maaend_log(b08), parse_maaend_log(dsan / "2026-10-13_MaaEnd-05-36-57.log")
    st1, en1 = _t(1, 15, 24, 12), _t(1, 15, 29, 59); un1 = en1 + timedelta(minutes=5)
    ls, os_ = "2026.10.01-16.44.46.960___MapNavigatorObstacleDevice_InteractPost.png", "2026.10.01-15.27.03.000___Own.png"
    rub = tmpdir(); oe = rub / "debug" / "on_error"; oe.mkdir(parents=True)
    for p, w, tx in ((oe / ls, _t(1, 16, 44, 46), None), (oe / os_, _t(1, 15, 27, 3), None),
                     (rub / "debug" / "2026-10-01-3.log", _t(1, 16, 58, 20), "2026-10-01 15:24:20 INFO [App] 开始任务: 🛍️信用点购物\n2026-10-01 15:29:50 INFO [App] 任务完成: 🛍️信用点购物\n2026-10-01 16:12:20 INFO [App] 开始任务: 🛍️信用点购物\n  cont\n2026-10-01 16:58:20 INFO [App] 任务失败: 🛍️信用点购物\n")):
        p.write_text(tx, encoding="utf-8") if tx is not None else p.write_bytes(b"png"); os.utime(p, (w.timestamp(),) * 2)
    atx, hub = handle._maaend_app_log(rub, st1, un1), rub / "MaaEnd-11-23-07.log"
    hub.write_text("[2026-10-01 15:24:20.000] 任务开始: 🛍️信用点购物\n[2026-10-01 15:29:40.000] 任务完成: 🛍️信用点购物\n", encoding="utf-8")
    mub = handle._verify_outcome(types.SimpleNamespace(cfg=types.SimpleNamespace(maaend_dir=rub, state_dir=rub)), RunRecord(run_id="2026-10-01/endfield/MaaEnd-11-23-07", script="MaaEnd", user="endfield", started=st1, finished=en1, ok=True, log_path=hub))
    mub = outcome.text(mub)
    check("sanity / anchor / fit / one-formula / upper-bound", (
        g1.get("sanity"), g1.get("sanity_cap"), g2.get("sanity"), g2.get("protocol_runs"), g2.get("sanity_exhausted"), g3.get("sanity"),
        "sanity" in ptxt("[2026-08-25 09:00:00.000] 任务完成: 🎁基建任务\n"), collector._END_SANITY_SEC_PER_POINT, collector._OKWW_SEC_PER_POINT,
        collector._full_at_sentence(81, 360, 432, r1), collector._full_at_sentence(42, 240, 360, r2), collector._full_at_sentence(240, 240, 360, r2), collector._full_at_sentence(400, 360, 432, r1),
        (gov.get("sanity"), gov.get("sanity_cap")), ledger._block_maaend({"sanity": 579, "sanity_full_at": ""}, {"sanity_cap": 360}, _t(3, 12, 5, month=9))[3],
        c11.get("maaend_collect_done"), c11.get("maaend_collect_total"), c11.get("maaend_collect_failed"), c11.get("maaend_collect_failed_ids"),
        ra.get("sanity_full_at"), rz.get("sanity_full_at") or "", anc,
        r08.get("maaend_sanity_spent") == 720 and not r08.get("maaend_sanity_unfit") and crow(r08) == ["理智 720，加强剂 14"],
        ob08.get("maaend_sanity_spent") is None and ob08.get("maaend_sanity_runs_only") is None and crow(ob08) == ["加强剂 13"],
        [tuple(parse_maaend_log(dsan / nm).get(k) for k in ("maaend_farm_runs", "maaend_sanity_spent", "sanity", "maaend_medicine"))
         for nm in ("2026-10-13_MaaEnd-05-36-57.log", "2026-10-07_MaaEnd-05-29-05.log", "2026-10-08_MaaEnd-05-29-15.log", "2026-10-08_MaaEnd-06-34-21.log")],
        [ledger._block_maaend({"ok": True, "raw": raw, **en}, raw, _t(13, 9, 54))[1] for raw, en in (
            ({"maaend_farm": "协议空间", "maaend_farm_runs": 1, "sanity_exhausted": True, "maaend_farm_drops": {"折金票": 68000}}, {}),
            ({"maaend_farm": "协议空间", "sanity_exhausted": True}, {}), (o13, {"sanity": o13["sanity"]}))],
        handle._maaend_new_shots(rub, st1, un1), handle._maaend_new_shots(rub, st1),
        "15:29:50" in atx and not any(x in atx for x in ("16:12:20", "cont", "16:58:20")), handle._in_window("no stamp\nhere", st1, un1), ls in mub, os_ in mub),
        (201 - collector_maaend._END_PS_COST, 360, 81, 2, True, 40, False, 432, 360, "理智将在 2026-08-26 19:10 回满。", "理智将在 2026-08-26 09:07 回满。", "", "",
         (579, 360), ["理智 579/360（已超上限，理智在溢出）"], 15, 17, ["路线15：红矛叶", "路线16：协议纹石"], ["Route15", "Route16"],
         "理智将在 2026-10-13 19:45 回满。", "", [(0, "理智将在 2026-10-15 05:05 回满。"), (0, "")], True, True,
         [(1, 160, 38, None), (2, 240, 37, None), (5, 720, 78, 14), (1, 80, 5, None)], [[], ["理智不足，一次没开成"], ["理智 160，加强剂 0"]],
         [os_], sorted([ls, os_]), True, "no stamp\nhere", False, True))


def _part_maaend_watchdog():
    """Watchdog: crash, agreement/logout dialogs, 10m stall, missing plugins, taskkill, blind, one-push, rotation."""
    from ark_relay.core import texts, winproc
    from ark_relay.core import watch as _watch
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.core.notify import route_of
    from ark_relay.core.statestore import StateStore
    from ark_relay.features import errwatch, maaend_watchdog, maaend_watchdog as collect_watch

    _relay_env(ARK_STATE_DIR=tmpdir() / "state"); drops = _Recs(logging.WARNING); _watch.log.addHandler(drops)
    waiting, done = _scripts_snap(("MAA", "运行"), ("MaaEnd", "等待")), _scripts_snap(("MaaEnd", "完成"))
    no_go, all_k = [p for p in _ALL_UP if p[0] != "go-service.exe"], [_PID, 21932, 21940]

    # 1. Crash + agreement/logout dialogs (#187) + 11-20 replay
    rc = _Rig(); rc.crash(then=0, dump=_CRASH + "\nPC=0x7ffc630b5456\n\ngoroutine 1 [syscall, 5 minutes]:\n")
    k0, n0 = list(rc.killed), list(rc.notes.sent); rc.step(60); t0, b0, a0 = rc.notes.sent[0]; rc.run_for(600)
    class Agree(_Rig):
        def __init__(self, **kw): super().__init__(**kw); self.seen = self.lo = 0
        def step(self, sec, *, new_lines=40, stamp=None, seen=0, lo=0):
            self.t, self.lines, self.seen, self.lo = self.t + sec, self.lines + new_lines, self.seen + seen, self.lo + lo
            return self.dog.tick(self.lines, self.lines, self.stamp, self.seen, self.lo)
        def steps(self, *pl):
            g = None
            for s, sn in pl: g = self.step(s, seen=sn)
            return g
    new_pid = lambda r: setattr(r, "procs", [(n, p + 100 if n.lower() == "maaend.exe" else p) for n, p in r.procs])
    ra = Agree(); ra.steps((60, 0), (30, 1), (30, 0)); ka1 = list(ra.killed); ra.run_for(240); ka2 = list(ra.killed); gag = ra.step(30, seen=1); _, bag, aag = ra.notes.sent[0]
    ra2 = Agree(); ra2.steps((60, 1), (30, 0), (40, 1)); ra3 = Agree(); ra3.steps((60, 1), (20, 1)); ra3.run_for(600)
    ra4 = Agree(); ra4.steps((60, 1), (70, 1)); new_pid(ra4); ra4.steps((30, 0), (30, 1), (70, 1))
    ra5 = Agree(); ra5.step(60, seen=1); ra5.snap = {"tasks": []}; ra5.step(30); ra5.snap = _WD_RUNNING; ra5.step(40, seen=1); ra5.run_for(300)
    ra6 = Agree(); ra6.steps((30, 0), (1, 1)); new_pid(ra6); ra6.step(63, seen=1)
    ra7 = Agree(); ra7.step(30, seen=1); sp7 = list(ra7.procs); ra7.procs = [x for x in sp7 if x[0].lower() != "maaend.exe"]; ra7.step(30); ra7.procs = sp7; ra7.step(65, seen=1)
    ro = Agree(); ro.step(60, lo=1); ro.step(70, lo=1); or_, ar_ = texts.maaend_logged_out_reason(), texts.maaend_agreement_reason()
    real20 = _fix("maaend-2026-11-20/maafw-0932-1013-events-and-dialog.log").read_text(encoding="utf-8").splitlines()
    tsof = lambda s: datetime.strptime(s, "%Y-%m-%d %H:%M:%S.%f").replace(tzinfo=SERVER_TZ).timestamp()
    rr = _Rig(); rr.t = tsof(real20[0][1:24]) - collect_watch.TICK_SECONDS; rr.dog._progress_at = rr.dog._step_at = rr.dog._pid_seen_at = rr.dog._dialog_since = rr.t
    wr = collect_watch.Watcher(types.SimpleNamespace(maaend_dir="", state_dir=str(tmpdir())), rr.notes); kat, tks = None, 0
    for ln in real20:
        st, lt = ln[1:24], tsof(ln[1:24])
        while rr.t + collect_watch.TICK_SECONDS < lt:
            rr.t += collect_watch.TICK_SECONDS; rr.lines += 100; tks += 1
            if rr.dog.tick(rr.lines, wr.steps_seen, wr.last_step, wr.agreement_seen, wr.logout_seen) and kat is None: kat = datetime.fromtimestamp(rr.t, tz=SERVER_TZ).strftime("%H:%M:%S")
        rr.t = lt; wr.feed(ln); rr.lines += 1; tks += 1
        if rr.dog.tick(rr.lines, wr.steps_seen, wr.last_step, wr.agreement_seen, wr.logout_seen) and kat is None: kat = st[11:19]
    check("crash / dialogs / 11-20 replay", (
        k0, n0, rc.killed, len(rc.notes.sent), t0, a0, route_of(t0, alert=True), "0xc0000005" in b0 and "已结束 MaaEnd" in b0, texts.plain(b0),
        ka1, ka2, gag, ra.killed[:1], len(ra.notes.sent), aag, "协议更新" in bag and "点「同意」" in bag, texts.plain(bag),
        ra2.killed[:1], ra3.killed, [p for p in ra4.killed if p in (_PID, _PID + 100)], len(ra4.notes.sent), ra5.killed, ra6.killed, ra7.killed,
        ro.killed[:1], "登录认证已失效" in ro.notes.sent[0][1], texts.plain(ro.notes.sent[0][1]), "不做无效补跑" in or_ or "重新登录" in or_, "不做补跑" in ar_,
        tks < 200, wr.agreement_seen, kat is not None and "09:40:03" <= kat <= "09:41:03"),
        ([], [], all_k, 1, texts.MAAEND_STUCK_KILLED, True, "group", True, [], [], [], texts.MAAEND_STUCK_KILLED, [_PID], 1, True, True, [],
         [_PID], [], [_PID, _PID + 100], 2, [], [], [], [_PID], True, [], False, True, True, 7, True))

    # 2. Stall, non-running, missing plugin, new PID, kill-fail, plugin filter, left=, _taskkill, blind
    rs = _Rig(); rs.run_for(300, new_lines=50, stamp="2026-10-01 15:30:03"); rs.run_for(540); ks9 = list(rs.killed); rs.step(60)
    rn = _Rig(); rn.run_for(65 * 40, every=65, new_lines=1)
    nrk = [(rx := _Rig(**kw), rx.stderr.write_text(_CRASH + "\n", encoding="utf-8"), rx.run_for(1800), (rx.killed, rx.notes.sent))[-1]
           for kw in ({"snap": waiting}, {"snap": done}, {"snap": None}, {"active": False}, {"procs": [p for p in _ALL_UP if p[0] != "MaaEnd.exe"]})]
    rw = _Rig(snap=waiting); rw.run_for(1800); rw.snap = _WD_RUNNING; rw.run_for(120, new_lines=5); rw.run_for(540); kw9 = list(rw.killed); rw.step(60)
    rm = _Rig(); rm.run_for(240, new_lines=20); rm.procs = no_go; rm.run_for(300, new_lines=5); km0 = list(rm.killed)
    sqm = [(setattr(rm, "procs", pr), rm.step(sc, new_lines=ln), list(rm.killed))[-1] for pr, sc, ln in ((no_go, 60, 0), (_ALL_UP, 60, 5), (no_go, 60, 0), (no_go, 30, 0), (no_go, 30, 0))]
    re1 = _Rig(procs=[p for p in no_go if p[0] != "cpp-algo.exe"]); re1.run_for(120); ke1 = list(re1.killed); re1.run_for(180)
    rp = _Rig(); rp.run_for(240, new_lines=20); rp.procs = [("MaaEnd.exe", 30000)]; rp.stderr.write_text(_CRASH + "\n", encoding="utf-8")
    rp.step(60); kp0 = list(rp.killed); rp.stderr.write_text("", encoding="utf-8"); rp.step(60, new_lines=5); rp.stderr.write_text(_CRASH + "\n", encoding="utf-8"); rp.step(60, new_lines=5)
    rkf = _Rig(kill_ok=False); rkf.crash(lines=20); tkf, bkf, akf = rkf.notes.sent[0]; rkf.run_for(600)
    rim = _Rig(); rim.crash(); roth = _Rig(paths={21932: "C:\\other\\go-service.exe", 21940: str(Path(tmpdir()) / "agent" / "cpp-algo.exe")}); roth.crash()
    rag2 = _Rig(); rag2.paths = {21932: str(rag2.debug.parent / "agent2" / "go-service.exe"), 21940: str(rag2.debug.parent / "agent" / "cpp-algo.exe")}; rag2.crash()
    remp = _Rig(paths={}); remp.crash(); rbd, bcls = texts.maaend_stuck_body, []; texts.maaend_stuck_body = lambda *a, **kw: bcls.append(kw.get("left", [])) or "正文"
    try:
        for fn in (lambda: _Rig(paths={21932: "C:\\other\\go-service.exe"}).crash(),
                   lambda: (lambda r: (setattr(r.dog, "kill", lambda p, i: (r.killed.append(p), (True, "") if i == "MaaEnd.exe" else (False, "e"))[1]), r.crash()))(_Rig()),
                   lambda: _Rig().crash(),
                   lambda: (lambda r: (setattr(r, "paths", {21932: str(r.debug.parent / "agent" / "go-service.exe")}),
                                       setattr(r.dog, "kill", lambda p, i, ok=r._kill: (setattr(r, "procs", [x for x in r.procs if x[1] != 21940]) if i == "MaaEnd.exe" else None, ok(p, i))[1]), r.crash()))(_Rig())):
            fn()
    finally: texts.maaend_stuck_body = rbd
    rtp, rsn, rtl, rsl, tkc = winproc.terminate_pid, winproc.snapshot, maaend_watchdog._tasklist, maaend_watchdog.time.sleep, []
    mkp = lambda res: (lambda p, *, expected_name=None, tree=False, timeout=10.0: (tkc.append((p, expected_name, tree)), res)[1])
    try:
        maaend_watchdog.time.sleep = lambda _s: None
        with _caught(maaend_watchdog.log, logging.WARNING) as tk:
            winproc.terminate_pid = mkp((False, "拒绝访问（PID 3224）")); maaend_watchdog._tasklist = lambda: [("System", 4)]
            r1, m1 = maaend_watchdog._taskkill(3224, "cpp-algo.exe"), list(tk.msgs())
            maaend_watchdog._tasklist = lambda: [("System", 4), ("cpp-algo.exe", 3224)]
            r2, n2 = maaend_watchdog._taskkill(3224, "cpp-algo.exe")[0], len(tk.recs); tk.recs.clear()
            winproc.terminate_pid = mkp((True, "")); r3, m3 = maaend_watchdog._taskkill(3224, "cpp-algo.exe"), list(tk.msgs())
        maaend_watchdog._tasklist = rtl; winproc.snapshot = lambda: (winproc.ProcState.UNKNOWN, []); tlu = maaend_watchdog._tasklist()
        winproc.snapshot = rsn; maaend_watchdog._tasklist = lambda: [("MaaEnd.exe", _PID)]
        lvr = [(setattr(winproc, "terminate_pid", mkp(res)), maaend_watchdog._taskkill(_PID, "MaaEnd.exe") == res)[1]
               for res in ((False, f"PID {_PID} 程序名不匹配（实际 notepad.exe，期望 MaaEnd.exe）"), (False, f"拒绝访问（PID {_PID}）"))]
    finally: winproc.terminate_pid, winproc.snapshot, maaend_watchdog._tasklist, maaend_watchdog.time.sleep = rtp, rsn, rtl, rsl
    with _caught(maaend_watchdog.log, logging.WARNING) as warns: rb = _Rig(); rb.run_for(1200)
    bt1 = [t for t, _, _ in rb.notes.sent]; rb.procs = [p for p in _ALL_UP if p[0] != "MaaEnd.exe"]; rb.step(60); rb.procs = _ALL_UP; rb.run_for(1200)
    rb2 = _Rig(); rb2.run_for(120, new_lines=5); rb2.run_for(660)
    check("stall / plugin / filter / taskkill / blind", (
        ks9, rs.killed[:1], "10 分钟" in rs.notes.sent[0][1] and "15:30:03" in rs.notes.sent[0][1] and not texts.plain(rs.notes.sent[0][1]),
        rn.killed, nrk, kw9, rw.killed[:1], km0, [sqm[0], sqm[2], sqm[3], sqm[4]], "go-service.exe 已经不在了" in rm.notes.sent[0][1],
        ke1, re1.killed[:1], kp0, rp.killed[:1], rkf.killed, tkf, akf, route_of(tkf, alert=True), "结束 MaaEnd 没成功" in bkf and "退出码 128" in bkf, len(rkf.notes.sent),
        rim.images, roth.killed, rag2.killed, remp.killed, bcls, r1, tkc[0][2], m1, r2, n2, r3, m3, tkc[2], tlu, lvr,
        rb.killed, bt1, route_of(texts.MAAEND_WATCH_BLIND, alert=True), [bool(getattr(x, errwatch.PUSHED, False)) for x in warns.recs if "读不到 maafw.log" in x.getMessage()],
        [t for t, _, _ in rb.notes.sent], rb2.killed),
        ([], [_PID], True, [], [([], [])] * 5, [], [_PID], [], [[], [], [], [_PID, 21940]], True, [], [_PID], [], [30000],
         [_PID], texts.MAAEND_STUCK_KILL_FAILED, True, "group", True, 1, ["MaaEnd.exe", "go-service.exe", "cpp-algo.exe"], [_PID], [_PID, 21940], [_PID],
         [["C:\\other\\go-service.exe", "agent\\cpp-algo.exe"], ["agent\\go-service.exe", "agent\\cpp-algo.exe"], [], []],
         (True, ""), False, [], False, 1, (True, ""), [], (3224, "cpp-algo.exe", False), None, [True, True],
         [], [texts.MAAEND_WATCH_BLIND], "group", [True], [texts.MAAEND_WATCH_BLIND] * 2, all_k))

    # 3. One-push + no forged alert mark on kill + rotation (lines and steps) + collect_watch thread
    ark_lg, pnp = logging.getLogger(errwatch.ARK), [p for p in _ALL_UP if p[0] != "python.exe"]
    class OneN:
        def __init__(self, ref=False, fb=False): self.sent, self.ref, self.fb = [], ref, fb
        def send(self, t, b="", **k): self.sent.append(t); return ["企业微信机器人：拒收", "Server酱：拒收"] if self.ref else []
        went_to_group = lambda self: not self.fb
    ref_n = types.SimpleNamespace(send_group=lambda t, b: ["企业微信机器人：拒收"], send=lambda t, b, **k: ["拒收"])
    @contextmanager
    def onep(notes=None, **kw):
        rig = _Rig(notes or OneN(), snap=_scripts_snap(("MaaEnd", "运行")), procs=pnp, drop_killed=True, **kw)
        h = errwatch.ErrorKindAlert(ref_n, state_dir=tmpdir() / "ew", known={}, retry=(3600.0,), fallback_after=1e9); ark_lg.addHandler(h)
        rig.grp = lambda: list(rig.notes.sent) + [str(x.get("line"))[:40] for x in h.pending()]
        try: yield rig
        finally: ark_lg.removeHandler(h); h.close()
    with onep() as x: x.crash(); x.run_for(600); op1 = (x.killed, x.grp())
    with onep() as x: x.run_for(300, new_lines=50, stamp="2026-10-01 15:30:03"); x.run_for(600); op2 = (x.killed[:1], x.grp())
    with onep() as x: x.run_for(240, new_lines=20); x.procs = [p for p in pnp if p[0] != "go-service.exe"]; x.step(60); x.step(60); op3 = (x.killed, x.grp())
    with onep(kill_ok=False, state_dir=tmpdir() / "rs") as x: x.crash(); op4 = [t[:12] for t in x.grp()]
    op5 = []
    for na in (OneN(ref=True), OneN(fb=True)):
        with onep(na) as x: x.crash(); op5.append([z[:9] for z in x.grp()[1:]])
    op6 = []
    for kok in (True, False):
        sd = tmpdir() / "rsm"
        with onep(kill_ok=kok, state_dir=sd) as x:
            x.crash(); x.run_for(600)
            op6.append(StateStore(sd).get("marks", f"alerted:{datetime.now(tz=SERVER_TZ):%Y-%m-%d}"))
    cfgw = types.SimpleNamespace(maaend_dir=str(tmpdir()), state_dir=tmpdir()); (Path(cfgw.maaend_dir) / "debug").mkdir()
    done_ln = lambda ts: f"[{ts}][INF][Px15896][Tx28665][Utils/EventDispatcher.hpp][L65][MaaNS::EventDispatcher::notify] !!!OnEventNotify!!! [handle=true] [msg=Node.PipelineNode.Succeeded] [details={{}}]\n"
    lp = Path(cfgw.maaend_dir) / "debug" / "maafw.log"; lp.write_text("[2026-10-01 15:29:00.000][INF] a\n" * 49 + done_ln("2026-10-01 15:29:00.000"), encoding="utf-8")
    w = collect_watch.Watcher(cfgw, Notes2()); w.poll(); p1 = (w.lines_seen, w.steps_seen, w.last_step)
    with lp.open("a", encoding="utf-8") as fh: fh.write(done_ln("2026-10-01 15:30:03.511"))
    lp.rename(lp.parent / "maafw.bak.2026.10.01-15.30.04.000.log"); lp.write_text("", encoding="utf-8"); w.poll(); w.poll()
    tbg, fd = [], type("_FD", (), {"__init__": lambda s, *a, **k: None, "tick": lambda s, l, n, st, ag=0, lo=0: tbg.append(l)})
    rdog, rtk = maaend_watchdog.Watchdog, collect_watch.TICK_SECONDS; maaend_watchdog.Watchdog, collect_watch.TICK_SECONDS = fd, 0.1
    try:
        stok = collect_watch.start(cfgw, Notes2()); dl = time.monotonic() + 5
        while time.monotonic() < dl and len(tbg) < 3: time.sleep(0.05)
        alv = any(t.name == "collect-watch" for t in threading.enumerate())
    finally: maaend_watchdog.Watchdog, collect_watch.TICK_SECONDS = rdog, rtk
    check("one-push / rotation / thread", (op1, op2, op3, op4, op5, op6, p1, (w.lines_seen, w.steps_seen, w.last_step), stok, len(tbg) >= 3, alv, drops.msgs()),
          ((all_k, [texts.MAAEND_STUCK_KILLED]), ([_PID], [texts.MAAEND_STUCK_KILLED]), ([_PID, 21940], [texts.MAAEND_STUCK_KILLED]),
           [texts.MAAEND_STUCK_KILL_FAILED[:12]], [["MaaEnd 卡死"], ["MaaEnd 卡死"]], [None, None],
           (50, 1, "2026-10-01 15:29:00"), (51, 2, "2026-10-01 15:30:03"), True, True, True, []))


def _part_maaend_update_and_no_d3d11():
    """No D3D11 alarm, update-after-done/never-final, history.db update records/prefixes, 10-01 restart & no-self-exit."""
    tmp = tmpdir(); me, hist, am = tmp / "maaend", tmp / "history", tmp / "AUTO-MAS"
    (me / "debug").mkdir(parents=True); hist.mkdir(); write_mas_yaml(am, queues=[], scripts=[])
    _relay_env(ARK_HISTORY_DIR=hist, ARK_AUTOMAS_DIR=am, ARK_MAAEND_DIR=me, ARK_STATE_DIR=tmp / "state")
    import boot_stages
    from ark_relay.core import collector
    from ark_relay.core import ledger as core
    from ark_relay.core import statestore as techlog
    from ark_relay.core.config import SERVER_TZ, Config, RunRecord
    from ark_relay.features import efstart, errwatch, outcome
    from ark_relay.features.collector_maaend import update_restart_version
    handle = _quiet_handle()

    # 1. No D3D11 alarm
    pl = tmp / "Administrator" / "Player.log"; pl.parent.mkdir(); pl.write_text("a\nb\nc\nd\ne\nForcing GfxDevice: Direct3D 12\nDirect3D:\n", encoding="utf-8")
    efstart._player_logs = lambda: [str(pl)]
    with _caught(logging.getLogger(), logging.WARNING) as w:
        efstart._log_efstart_setup.warning("probe"); prb = [f"{r.name}: {r.getMessage()}" for r in w.recs]; w.recs.clear()
        ed3 = _engine(state_dir=tmpdir() / "state", automas=_shifts_automas([_MORNING]), maaend=me)
        handle._handle(ed3, _success(16, "09-26-00", _t(16, 13, 26), 30)); ed3._flush_pending(); w1 = list(w.msgs())
        os.utime(pl, (pl.stat().st_mtime + 60,) * 2); boot_stages._endfield_launch = lambda c, l, wh: None
        boot_stages._stage_endfield_start(Config(), _Notes(), efstart._log_efstart_setup)
        check("no D3D11 alarm", (prb, w1, [s for s in ed3.notifier.sent if s[2]], w.msgs()), (["ark.efstart_setup: probe"], [], [], []))

    # 2. Update after done / never final / edge cases + history.db update records & prefixes
    mach, both = _shifts_automas([_MORNING, ("晚班", ["21:30"], ["MAA"])]), _shifts_automas([_MORNING, ("晚班", ["21:30"], ["MAA", "MaaEnd"])])
    for at, ver in ((_t(4, 9, 50, 53), "v2.32.0-beta.1"), (_t(4, 21, 50, 53), "v2.32.0-beta.9"), (_t(5, 11, 30, 14), "v2.32.0-beta.2"), (_t(12, 10, 58, 11), "v2.33.0-beta.2")):
        _mxu_install(me, at, ver)
    s4, r4 = _success(4, "05-26-41", _t(4, 9, 26, 41), 23), _restart(4, "05-50-53", _t(4, 9, 50, 53))
    s5, r5 = _success(5, "06-39-48", _t(5, 10, 39, 48), 49), _restart(5, "07-30-14", _t(5, 11, 30, 14))
    r12, s12 = _restart(12, "06-58-11", _t(12, 10, 58, 11)), _success(12, "06-58-38", _t(12, 10, 58, 38), 30)
    drp, und_m = "前面那趟已经做完", "MaaEnd 这一轮有 1 项没干成：\n· 据点交易：没做"
    ark_lg = logging.getLogger(errwatch.ARK); ark_lg.setLevel(logging.DEBUG)
    with _caught(ark_lg, logging.DEBUG) as arec:
        def drv(recs, *, am_=mach, und=None, fl=2, ak=True):
            e = _engine(_Notes(), state_dir=tmpdir() / "state", automas=am_, maaend=me, undone=und, alert_key=ak); arec.recs.clear()
            for r in recs: handle._handle(e, r)
            for _ in range(fl): e._flush_pending()
            return e, [(ti, b) for ti, b, a in e.notifier.sent if a]
        said = lambda fr: any(fr in m for m in arec.msgs())
        reds = lambda e, fr: [x for f in sorted(techlog.tech_dir(e.cfg.state_dir).glob("*.md")) for _, x in techlog.unhandled(f.read_text(encoding="utf-8")) if fr in x]
        first = None
        for recs, rc, sc, ver, day, nev, mins in (([s4, r4], r4, s4, "v2.32.0-beta.1", "2026-10-04", ("先压着看后面的重试", "最终失败", "只进日报"), 23),
                                                  ([r4, s4], r4, s4, None, "2026-10-04", ("重试后成功",), 23),
                                                  ([s5, r5], r5, s5, "v2.32.0-beta.2", "2026-10-05", ("最终失败",), 49),
                                                  ([r5, s5], r5, s5, None, "2026-10-05", ("最终失败",), 49)):
            e, got = drv(recs, ak=False); first = first or e; lw = arec.msgs(logging.WARNING); li = arec.msgs(logging.INFO)
            check(f"{day} upd-after-done", (got, e.notifier.sent, dict(e._pending), hasattr(e, "_recovered"),
                                            said(f"{rc.run_id} {drp}（{sc.run_id}）" + (f"，这趟是装新版 {ver} 重启" if ver else "")),
                                            [f for f in nev if said(f)], core.episode_kinds(e.state.read_ledger(day)).get(rc.run_id),
                                            (lw, any(drp in m for m in li)), said(f"✅ MaaEnd {sc.run_id}（{mins} 分钟）静默记账")),
                  ([], [], {}, False, True, [], "update", ([], True), True))
        l4, tech4 = {x["run_id"]: x for x in first.state.read_ledger("2026-10-04")}, []
        t4, b4 = core.format_daily("2026-10-04", first.state.read_ledger("2026-10-04"), tech=tech4); first._flush_pending(); handle._handle(first, r4)
        rdn, cls = handle.done_in_shift, []
        handle.done_in_shift = lambda e, r: (cls.append(r.run_id), (_ for _ in ()).throw(OSError("busy")) if len(cls) == 1 else rdn(e, r))[1]
        try: ef, _ = drv([s4, r4], fl=0, ak=False); p0 = list(ef._pending); ef._flush_pending(); ef._flush_pending()
        finally: handle.done_in_shift = rdn
        runr = _restart(4, "05-50-53", _t(4, 9, 50, 53), raw={"maaend_unreachable_shape": True}); _, gu = drv([s4, runr], ak=False)
        late = _restart(4, "17-50-53", _t(4, 21, 50, 53)); ec1, gc1 = drv([s4, late], am_=both); ec2, _ = drv([late, s4], am_=both)
        eu1, _ = drv([s4, r4], und=und_m, fl=0); eu2, _ = drv([r4, s4], und=und_m, fl=0)
        ems = _engine(state_dir=tmpdir() / "state", automas=mach, maaend=me); ems.state.append_ledger(s4)
        ems.state.mark_raw("2026-10-04", s4.run_id, "manual_stop", "停一切"); d_st = handle.done_in_shift(ems, r4)
        ems.state.mark_raw("2026-10-04", s4.run_id, "manual_stop", ""); ens, _ = drv([r4], fl=0); sns = said("先压着看后面的重试")
        e12c = _engine(state_dir=tmpdir() / "state", automas=mach, maaend=me); e12c.state.append_ledger(s12)
        r12r = [(lambda e, g: (said(drp), g, dict(e._pending), reds(e, r12.run_id), core.episode_kinds(e.state.read_ledger("2026-10-12")).get(r12.run_id)))(*drv(rc)) for rc in ([s12, r12], [r12, s12])]
        f12 = _run_rec(12, "06-04-00", _t(12, 10, 4), False, mins=36, failed=["协议空间"], raw={"maaend_result": "MaaEnd 部分任务执行失败: 协议空间"})
        ef12, _ = drv([f12, r12], fl=0); hids = [r.run_id for r in ef12._pending.values()]; handle._handle(ef12, s12); ef12._flush_pending()
        check("update-after-done edge cases", (
            (l4[r4.run_id].get("raw") or {}).get("maaend_update_restart"), l4[s4.run_id].get("ok"), "终末地失败" in t4 or "不算失败" in b4 or "v2.32.0-beta.1" in b4,
            any("MaaEnd 装新版 v2.32.0-beta.1" in t for t in tech4), first.notifier.sent, p0, dict(ef._pending), [ti for ti, _, a in ef.notifier.sent if a],
            ({x["run_id"]: x for x in ef.state.read_ledger("2026-10-04")}[r4.run_id].get("raw") or {}).get("maaend_update_after_done"), gu, runr.raw.get("maaend_unreachable_shape"),
            (handle.where(ec1, s4)[1], handle.where(ec1, late)[1], len(gc1), bool(gc1) and "晚班" in gc1[0][0], core.episode_kinds(ec2.state.read_ledger("2026-10-04")).get(late.run_id)),
            list(eu1._pending), list(eu2._pending), d_st, handle.done_in_shift(ems, r4), list(ens._pending), sns, handle.done_in_shift(e12c, r12), r12r,
            hids, [x[0] for x in ef12.notifier.sent if x[2]], ["协议空间" in x for x in reds(ef12, f12.run_id)]),
            ("v2.32.0-beta.1", True, False, True, [], [("MaaEnd", "endfield")], {}, [], s4.run_id, [], None, ("早班", "晚班", 1, True, None),
             [("MaaEnd", "endfield")], [], "", s4.run_id, [("MaaEnd", "endfield")], True, "", [(False, [], {}, [], "update")] * 2, [f12.run_id], ["⚠️ MaaEnd 中途失败过，重试后成功"], [True]))

        seq = [0]
        def wdb(st, res, lns, mt, day="2026-10-12"):
            seq[0] += 1; rid = f"rid-{seq[0]}-{st}"; rel = f"{day}/{rid}/0.log"; lf = hist / rel; lf.parent.mkdir(parents=True, exist_ok=True)
            lf.write_text("".join(x + "\n" for x in lns), encoding="utf-8"); os.utime(lf, (datetime(int(day[:4]), int(day[5:7]), int(day[8:10]), *mt, tzinfo=SERVER_TZ).timestamp(),) * 2)
            db = tmp / "data" / "history.db"; db.parent.mkdir(parents=True, exist_ok=True)
            with sqlite3.connect(db) as con:
                con.execute("CREATE TABLE IF NOT EXISTS records (id TEXT, time TEXT, date TEXT, username TEXT, script_name TEXT, message TEXT, data TEXT, log_path TEXT, timestamp REAL)")
                con.execute("INSERT INTO records VALUES (?,?,?,?,?,?,?,?,?)", (rid, f"{day}T{st.split('-', 1)[1].replace('-', ':')}", day, "endfield", "MaaEnd", res, "{}", rel, float(seq[0])))
        att = lambda h, ts: [f"[2026-10-12 {h}] 窗口连接成功: Endfield"] + [ln for s, e, n, hw in ts for ln in (f"[2026-10-12 {s}] 任务开始: {n}", f"[2026-10-12 {e}] 任务{hw}: {n}")]
        wdb("MaaEnd-06-04-00", "MaaEnd 部分任务执行失败: ⚔️协议空间", att("10:04:05.000", (("10:05:19.000", "10:07:43.000", "🎁赠送干员礼物", "完成"), ("10:08:02.100", "10:57:50.000", "⚔️协议空间", "失败"), ("10:57:50.100", "10:57:53.000", "❌关闭游戏（PC）", "完成"))), (11, 38, 13))
        wdb("MaaEnd-06-58-11", "[更新] Success!", ["MaaEnd 已更新到 v2.33.0-beta.2"], (11, 38, 13))
        wdb("MaaEnd-06-58-38", "Success!", att("10:58:40.000", (("10:59:55.000", "11:01:43.000", "🎁赠送干员礼物", "完成"), ("11:01:59.000", "11:30:00.000", "⚔️协议空间", "完成"), ("11:38:05.000", "11:38:08.000", "❌关闭游戏（PC）", "完成"))), (11, 38, 13))
        arec.recs.clear(); cl = lambda lv: [r.getMessage() for r in arec.recs if r.name == "ark.collector" and r.levelno == lv]
        gdb = collector.scan(hist, set(), me); u1 = len([m for m in cl(logging.INFO) if "[更新] Success!" in m])
        collector.scan(hist, {r.run_id for r in gdb}, me); u2, wdbw = len([m for m in cl(logging.INFO) if "[更新] Success!" in m]), cl(logging.WARNING)
        arec.recs.clear(); edb = _engine()
        for r in gdb: handle._handle(edb, r)
        edb._flush_pending(); ldb = edb.state.read_ledger("2026-10-12"); hld = [m for m in arec.msgs() if "重试后通过" in m]
        def jrec(st, res, lns=("[2026-10-13 12:00:00.000] 窗口连接成功: Endfield",)):
            d = hist / "2026-10-13" / "endfield"; d.mkdir(parents=True, exist_ok=True); (d / f"{st}.json").write_text(json.dumps({"maaend_result": res}, ensure_ascii=False), encoding="utf-8")
            (d / f"{st}.log").write_text("".join(x + "\n" for x in lns), encoding="utf-8"); return collector.parse_record(d / f"{st}.json", hist, me)
        uf = "MaaEnd 更新失败，已停止后续任务: MXU 日志报告安装失败，已停止后续任务"; arec.recs.clear()
        rsk = jrec("MaaEnd-01-00-03", "[更新] 跳过更新"); ski = any("MaaEnd-01-00-03" in m for m in cl(logging.INFO))
        ruf = jrec("MaaEnd-06-58-11", f"[更新] {uf}", [uf]); ruf.started = _t(12, 10, 58, 11); handle._mark_update_restart(_engine(), ruf)
        rua = jrec("MaaEnd-01-00-05", "[更新] MaaEnd 更新被中止"); wdb("MaaEnd-06-58-11", f"[更新] {uf}", [uf], (11, 0, 0), day="2026-10-14")
        (me / "debug" / "2026-10-14-1.log").write_text("2026-10-14 10:58:12 INFO [App] 检测到待安装更新: v9.9.9\n2026-10-14 10:58:14 INFO [App] 更新安装完成\n", encoding="utf-8")
        e14 = _engine()
        for rec in collector.scan(hist, {r.run_id for r in gdb}, me):
            if rec.run_id.startswith("2026-10-14/"): handle._handle(e14, rec)
        r14 = {x["run_id"]: x for x in e14.state.read_ledger("2026-10-14")}["2026-10-14/endfield/MaaEnd-06-58-11"]
        arec.recs.clear(); runk = jrec("MaaEnd-01-00-06", "[新阶段] Success!"); jrec("MaaEnd-01-00-06", "[新阶段] Success!")
        check("history.db & prefixes", (
            [r.run_id.rsplit("/", 1)[1] for r in gdb], [(r.ok, r.failed_tasks) for r in gdb], u1, u2, wdbw,
            handle._attempts(edb, gdb[-1], "2026-10-12"), len(hld) == 1 and "跑了 2 次" in hld[0],
            any("重试被用掉" in t for x in ldb for t in x.get("failed_tasks") or []), [t for t, b, _ in edb.notifier.sent if "更新" in t + b],
            (jrec("MaaEnd-01-00-00", "[日常] Success!").ok, jrec("MaaEnd-01-00-01", "[自动采集] MaaEnd 部分任务执行失败: 🧺自动采集").failed_tasks, jrec("MaaEnd-01-00-02", "[送货] 未捕获到日志").transitional),
            rsk, ski, (ruf.ok, ruf.failed_tasks, ruf.transitional, ruf.raw.get("maaend_update_restart")), (rua.ok, rua.failed_tasks),
            (r14.get("ok"), r14.get("failed_tasks"), (r14.get("raw") or {}).get("maaend_update_restart"), r14.get("transitional")),
            (runk.ok, runk.failed_tasks, len([m for m in cl(logging.INFO) if "[新阶段]" in m]), cl(logging.WARNING))),
            (["MaaEnd-06-04-00", "MaaEnd-06-58-38"], [(False, ["协议空间"]), (True, [])], 1, 1, [], 2, True, False, [],
             (True, ["自动采集"], True), None, True, (False, [uf], False, None), (False, ["MaaEnd 更新被中止"]), (False, [uf], None, False), (False, ["[新阶段] Success!"], 1, [])))

    # 3. 10-01 update restart replay + no-self-exit + last-attempt-eaten
    mlog = lambda nm, ls: (me / "debug" / nm).write_text("\n".join(ls) + "\n", encoding="utf-8")
    mlog("2026-10-01-3.log", ["2026-10-01 15:24:11 INFO [App] 检查更新: MaaEnd", "2026-10-01 15:24:14 INFO [App] 已保存待安装更新信息: v2.31.0-beta.6"])
    mlog("2026-10-01-4.log", ["2026-10-01 16:11:06 INFO [App] 检测到待安装更新: v2.31.0-beta.6", "2026-10-01 16:11:07 INFO [App] 更新安装完成"])
    mlog("2026-10-02-1.log", ["2026-10-02 10:00:50 INFO [App] 检测到待安装更新: v9.9.9", "2026-10-02 10:00:51 INFO [App] 更新安装完成"])
    urv = [update_restart_version(d, s) for d, s in ((me, _t(1, 16, 11, 6)), (me, _t(1, 15, 24, 12)), (None, _t(1, 16, 11, 6)), (me, _t(2, 9, 20)), (me, _t(2, 10, 0, 50)), (me, _t(2, 10, 0, 0)))]
    mid_id, cr_id = "2026-10-01/endfield/MaaEnd-12-10-02", "2026-10-01/endfield/MaaEnd-11-23-07"
    def r01(ok=True):
        out = [RunRecord(run_id=cr_id, script="MaaEnd", user="endfield", started=_t(1, 15, 24, 12), finished=_t(1, 16, 10), ok=False, failed_tasks=["MaaEnd 进程超时"], raw={"maaend_result": "MaaEnd 进程超时"}),
               RunRecord(run_id=mid_id, script="MaaEnd", user="endfield", started=_t(1, 16, 11, 6), finished=_t(1, 16, 11, 6), ok=False, failed_tasks=[f"任务{i}" for i in range(15)], raw={"maaend_result": "MaaEnd 部分任务执行失败: 🎁赠送干员礼物"})]
        if ok: out.append(RunRecord(run_id="2026-10-01/endfield/MaaEnd-12-11-12", script="MaaEnd", user="endfield", started=_t(1, 16, 12, 15), finished=_t(1, 16, 58, 22), ok=True, failed_tasks=[], raw={"maaend_result": "Success!", "tasks_done": ["日常奖励领取"], "tasks_evidence": {"日常奖励领取": "获得 通行证经验 ×2000"}}))
        return out
    rp01 = lambda ok=True: (lambda e: ([handle._handle(e, r) for r in r01(ok)], e)[1])(_engine())
    row01 = lambda e, rid: {x["run_id"]: x for x in e.state.read_ledger("2026-10-01")}[rid]
    e01 = rp01(); e01._flush_pending(); mid, ents01, t01 = row01(e01, mid_id), e01.state.read_ledger("2026-10-01"), []
    _, b01 = core.format_daily("2026-10-01", ents01, tech=t01)
    ok3 = [{"run_id": f"o{i}", "script": "OK-WW", "user": "wuwa", "started": _t(1, h, 0).isoformat(), "finished": _t(1, h + 2, 0).isoformat(), "ok": False, "failed_tasks": ["OK-WW 运行超时"], "raw": {}} for i, h in enumerate((9, 11, 13))]
    mx = [dict(ents01[0], failed_tasks=["MaaEnd 进程超时", "据点交易"]), dict(ents01[-1], raw=dict(ents01[-1]["raw"], tasks_done=["赠送干员礼物"]))]
    rb0 = core.retried_notes(mx); mx[1]["raw"]["tasks_done"].append("据点交易")
    ol_ = "2026-10-01 16:12:28 INFO  [Task] 实例 AUTO-MAS: 开始执行任务, 数量: 2\n"
    hl = ol_ + "[2026-10-01 16:12:29] 任务开始: 🎁赠送干员礼物\n[2026-10-01 16:14:10] 任务完成: 🎁赠送干员礼物\n[2026-10-01 16:58:19] 任务开始: ❌关闭游戏（PC）\n[2026-10-01 16:58:22] 任务完成: ❌关闭游戏（PC）\n"
    ho, cl_ = hl.replace(ol_, ""), hl.replace("数量: 2", "数量: 16")
    unfin = lambda l, o: "MaaEnd 跑完" in [c.label for c in outcome.maaend_checks(l, [], own_log=o) if not c.ok]
    he = dict(ents01[-1], raw=dict(ents01[-1]["raw"], maaend_no_self_exit=29)); he.pop("incomplete", None); htech = []
    th, bh = core.format_daily("2026-10-01", ok3 + ents01[:-1] + [he], tech=htech)
    (tmp / "debug").mkdir(exist_ok=True); (tmp / "debug" / "app.log").write_text("2026-10-01 17:27:43.100 | INFO | MaaEnd 自动代理 | MaaEnd 任务结果: Success!, 日志锁已释放\n", encoding="utf-8")
    e9 = _engine(); l01 = r01()[-1]; e9.state.append_ledger(l01); handle._mark_no_self_exit(e9, l01)
    ef_ = rp01(False); ef_._flush_pending(); gf = [(t, b) for t, b, a in ef_.notifier.sent if a]; ef_._flush_pending()
    mlog("2026-10-01-4.log", ["2026-10-01 16:11:06 INFO [App] 启动"]); mpl = row01(rp01(False), mid_id)
    check("10-01 replay & no_self_exit", (
        urv,
        (mid.get("raw") or {}).get("maaend_update_restart"), mid.get("transitional"), mid.get("failed_tasks"), [(t, a) for t, _, a in e01.notifier.sent], dict(e01._pending),
        core.episode_kinds(ents01).get(mid_id), core.episode_kinds(ents01).get(cr_id), core.retried_notes(ents01).get(cr_id),
        any(ln.startswith(("↻ 终末地", "↪️ 终末地")) for ln in b01.splitlines()) or "不算失败" in b01 or "v2.31.0-beta.6" in b01,
        any("MaaEnd 装新版 v2.31.0-beta.6 后自己重启" in t for t in t01), core.format_daily("2026-10-01", ok3 + ents01[:-1] + [dict(ents01[-1], incomplete="x")])[0],
        rb0, bool(core.retried_notes(mx)), outcome.maaend_no_self_exit(hl, own_log=True), outcome.summarize(outcome.maaend_checks(hl, [], own_log=True), "MaaEnd"),
        outcome.summarize(outcome.maaend_checks(hl, ["2026.10.01-16.44.46.960___MapNavigatorObstacleDevice_InteractPost.png"], own_log=True), "MaaEnd"),
        outcome.maaend_no_self_exit(hl + "[2026-10-01 16:59:00] 任务失败: 🧺自动采集\n", own_log=True), outcome.maaend_no_self_exit(ho, own_log=False), unfin(ho, False),
        outcome.maaend_no_self_exit(cl_, own_log=True), unfin(cl_, True), th, "没干完" in th + bh or "没自己退出" in bh,
        any("终末地任务全完成，但跑完没自己退出（空等 29 分钟）" in t for t in htech), (row01(e9, l01.run_id).get("raw") or {}).get("maaend_no_self_exit"),
        len(gf), len([1 for *_, a in ef_.notifier.sent if a]), bool(gf) and gf[0][0].startswith("❌ 终末地") and "没补跑：没等到补跑就过了零点" in gf[0][1],
        handle._attempts(ef_, r01(False)[-1], "2026-10-01"), (mpl.get("raw") or {}).get("maaend_update_restart"), len(mpl.get("failed_tasks") or [])),
        (["v2.31.0-beta.6", "", "", "", "v9.9.9", ""], "v2.31.0-beta.6", True, ["MaaEnd 装新版 v2.31.0-beta.6 后自己重启，这一次重试被用掉"],
         [("⚠️ MaaEnd 中途失败过，重试后成功", True)], {}, "update", None, "MaaEnd 进程超时　后来在 16:12（东京 17:12）开始的那趟重试里做成了", False, True,
         "📋 10-01 · 今日日报", {}, True, True, None, None, False, False, True, False, True, "📋 10-01 · 今日日报", False, True, 29, 1, 1, True, 2, None, 15))


def _part_spmed_shapes_and_boot():
    """Booster confirm node recognition (v2.32, v2.33.0-rc.1, v2.36.0) and boot stage alarms."""
    _stub_win32(*_WIN32)
    import boot_stages
    from ark_relay.core import mastercfg, notify, texts
    from ark_relay.features import gameupdate as gu

    def mkn(nds):
        d = tmpdir(); (d / "resource" / "pipeline").mkdir(parents=True)
        (d / "resource" / "pipeline" / "nodes.json").write_text(json.dumps(nds, ensure_ascii=False), encoding="utf-8"); return d
    mastercfg.prune_maaend_orphans, mastercfg.migrate_maaend_options = lambda *a: ([], ""), lambda *a: ([], "")
    def sh_al(d):
        n = _Notes(); boot_stages._stage_reenable_maaend(types.SimpleNamespace(maaend_dir=str(d), automas_dir=None, state_dir=str(tmpdir())), n, Log())
        return gu.spmed_shape(d), len([t for t, _, a in n.sent if t == texts.SPMED_UNRECOGNISED and a])

    b4 = _fix("maaend-v2.30.0-beta.4-spmed"); nd = json.loads((b4 / "resource" / "pipeline" / "nodes.json").read_text(encoding="utf-8"))
    for k in ("AutoUseSpMedicationQuickUse", "__AutoUseSpMedicationUseEmergencySpBooster"): nd.pop(k, None)
    meu = mkn(nd); shutil.copy(b4 / "interface.json", meu / "interface.json")
    doc = json.loads(_fix("maaend-2026-09-10/master-before.json").read_text(encoding="utf-8"))
    doc["instances"][0]["tasks"].append({"taskName": "AutoUseSpMedication", "enabled": True, "enabledByController": {"Win32-Front": True}})
    am = _put_master(doc, indent=2); (am.parent / "state").mkdir(); bef = _master_file(am).read_bytes()
    cfg = types.SimpleNamespace(automas_dir=am, maaend_dir=meu, state_dir=am.parent / "state"); boots = []
    for _ in range(3): n = _Notes(); boot_stages._stage_reenable_maaend(cfg, n, Log()); boots.append([(t, a) for t, _, a in n.sent])
    rc, gu.spmed_check = gu.spmed_check, lambda c: (_ for _ in ()).throw(OSError("磁盘读不了"))
    lge, ne = type("L", (), {"ls": [], "__getattr__": lambda s, lv: lambda *a, **k: s.ls.append(lv)})(), _Notes()
    try: boot_stages._stage_reenable_maaend(cfg, ne, lge)
    finally: gu.spmed_check = rc
    d32, d33 = tmpdir() / "m32", tmpdir() / "m33"; shutil.copytree(_fix("maaend-v2.32-spmed"), d32); shutil.copytree(_fix("maaend-v2.33.0-rc.1-spmed"), d33)
    bi, nm1 = {"param": {"expected": ["使用"]}, "type": "OCR"}, "__AutoUseSpMedicationUseEmergencySpBooster"
    rc1 = json.loads((_fix("maaend-v2.33.0-rc.1-spmed") / "resource" / "pipeline" / "nodes.json").read_text(encoding="utf-8"))[nm1]
    var = lambda ed, nm=nm1: (lambda x: (ed(x), mkn({nm: x}))[1])(json.loads(json.dumps(rc1)))
    pm = lambda **kw: lambda x: x["recognition"]["param"].update(**kw)
    negs = (lambda x: x["recognition"]["param"].pop("roi"), pm(roi=[860, 465, 300]), pm(expected=[]), lambda x: x.pop("action"),
            lambda x: x["recognition"].update(type="TemplateMatch"), pm(expected=["领取"]), pm(expected=[".*"]),
            lambda x: x["recognition"]["param"]["expected"].append("领取"), pm(expected=["(?i)Confirm"]), pm(roi=[0, 0, 1280, 720]),
            pm(roi=[0, 0, 0, 0]), pm(roi=[0, 0, 10, 10]), pm(roi=[860, 465, 300, 100]), pm(roi=[860.0, 465, 300, 90]),
            pm(roi="SomeNode"), pm(expected="确认"), lambda x: x.update(inverse=True), lambda x: x.update(enabled=False),
            lambda x: x.update(target=[100, 100, 10, 10]), lambda x: x.update(target_offset=[0, 300, 0, 0]), pm(all_of=["X"]),
            lambda x: x.update(recognition={"type": "OCR", "roi": [860, 465, 300, 90], "expected": ["确认"]}), lambda x: x.update(action={"type": "Click"}), None)
    check("spmed boot & all shapes", (
        boots, _master_file(am).read_bytes() == bef, notify.route_of(texts.SPMED_UNRECOGNISED, alert=True),
        texts.plain(n.sent[-1][1]), "一直开着，中继不会关它" in n.sent[-1][1], "没能确认" in n.sent[-1][0], [x for x in lge.ls if x == "exception"], ne.sent,
        sh_al(d32), sh_al(d33), sh_al(mkn({"X": {}})),
        [sh_al(mkn({nm: {"recognition": {"param": {"all_of": ["YellowConfirmButtonType2", bi]}, "type": "And"}}})) for nm in ("AutoUseSpMedicationQuickUse", nm1)],
        sh_al(mkn({"AutoUseSpMedicationQuickUse": {"action": "Click", "recognition": {"param": {"all_of": ["YellowConfirmButtonType2", {"recognition": {"param": {"expected": ["使用"]}, "type": "OCR"}}]}, "type": "And"}}})),
        [sh_al(mkn({nm1: {"recognition": {"param": {"all_of": ao}, "type": "And"}}})) for ao in ([], ["YellowConfirmButtonType2", 3])],
        [gu.spmed_shape(var(lambda x: None, "AutoUseSpMedicationQuickUse") if e is None else var(e)) for e in negs],
        [gu.spmed_shape(var(e)) for e in (lambda x: x.update(inverse=False), lambda x: x.update(enabled=True), pm(roi=[860, 465, 390, 120]))]),
        ([[(texts.SPMED_UNRECOGNISED, True)]] * 3, True, "group", [], True, False, ["exception"], [], ("fixed", 0), ("ocr", 0), ("missing", 1),
         [("broken", 1)] * 2, ("fixed", 0), [("unknown", 1)] * 2, ["unknown"] * 24, ["ocr"] * 3))
    # v3.7.0-beta.1: flat And referencing named OCR confirm-button node (with real pre_delay/post_delay/anchor/focus)
    ref_nm = "__AutoUseSpMedicationConfirmButtonText"
    v37_ref = {"desc": "确认按钮", "expected": ["确认", "確定", "(?i)Confirm", "확인"], "recognition": "OCR", "roi": [860, 465, 390, 120]}
    v37_node = {
        "action": "Click",
        "all_of": [ref_nm],
        "anchor": {"SceneNoticeRewardsConfirmNextAnchor": "__AutoUseSpMedicationUseEmergencySpBoosterFinish"},
        "focus": {"Node.Action.Starting": "$task.AutoUseSpMedication.focus.restore_sanity"},
        "next": ["SceneNoticeRewardsConfirmWithAnchor"],
        "post_delay": 0,
        "pre_delay": 0,
        "recognition": "And",
    }
    def mk37(nd_ed=None, ref_ed=None, drop_ref=False):
        n0, r0 = json.loads(json.dumps(v37_node)), json.loads(json.dumps(v37_ref))
        if nd_ed: nd_ed(n0)
        if ref_ed: ref_ed(r0)
        return mkn({nm1: n0} if drop_ref else {nm1: n0, ref_nm: r0})
    def chain(ref, **root):
        return gu.spmed_shape(mkn({nm1: dict(v37_node, **root), ref_nm: ref, "button": v37_ref}))
    both = {"type": "And", "param": {"all_of": ["button"]}}
    check("命名、嵌套确认按钮同验，缺引用/环/多义/失效/改向/坏结构均不放行", (
        chain({"recognition": both}),
        chain({"recognition": "And", "all_of": [{"recognition": rc1["recognition"]}]}),
        chain({"recognition": "And", "all_of": [nm1]}),
        chain({"recognition": "And", "all_of": ["button", "button"]}),
        chain({"recognition": both, "target": [0, 0]}),
        chain({"recognition": both, "enabled": False}),
        chain({"recognition": both}, action="DoNothing"),
        *[gu.spmed_shape(mkn({nm1: {"action": "Click", "recognition": {"type": "And", "param": x}}}))
          for x in (["bad"], {"all_of": ["missing"]}, {"all_of": [nm1]}, {"all_of": ["YellowConfirmButtonType2"], "box_index": 1})]
    ), ("ocr", "ocr", *(["unknown"] * 9)))
    check("spmed v3.7.0-beta.1 named-ref And OCR shape & guards", (
        sh_al(mk37()),
        gu.spmed_shape(mk37(drop_ref=True)),
        gu.spmed_shape(mk37(nd_ed=lambda x: x.update(box_index=1))),
        gu.spmed_shape(mk37(nd_ed=lambda x: x.update(all_of=[ref_nm, "Other"]))),
        gu.spmed_shape(mk37(nd_ed=lambda x: x.update(target=[1, 2, 3, 4]))),
        gu.spmed_shape(mk37(ref_ed=lambda r: r.update(roi=[0, 0, 1280, 720]))),
        gu.spmed_shape(mk37(ref_ed=lambda r: r["expected"].append("领取"))),
        gu.spmed_shape(mk37(ref_ed=lambda r: r.update(inverse=True))),
        gu.spmed_shape(mk37(ref_ed=lambda r: r.update(only_rec=True))),
    ), (("ocr", 0), "unknown", "unknown", "unknown", "unknown", "unknown", "unknown", "unknown", "unknown"))


def _part_essence_filler():
    """基质刷取: pick_weapons, auto-switch to filler on target-met, FriendEvent, retry on lock, and phone state push."""
    tmp = tmpdir(); am = tmp / "AUTO-MAS"; write_mas_yaml(am, queues=[], scripts=[]); (am / "debug").mkdir()
    mf = _master_file(am, "59da8762-8fa7-4260-8aee-10f9ca00097a"); mf.parent.mkdir(parents=True); (tmp / "history").mkdir(); (tmp / "state").mkdir()
    _relay_env(ARK_HISTORY_DIR=tmp / "history", ARK_AUTOMAS_DIR=am, ARK_STATE_DIR=tmp / "state")
    from ark_relay.core import ledger as core
    from ark_relay.core import texts
    from ark_relay.core.config import SERVER_TZ, RunRecord
    from ark_relay.features import errwatch, essence, friend_events
    from ark_relay.features.collector_maaend import parse_maaend_log
    _quiet_handle()
    fix, hlog, day = _fix("maaend-v2.33-essence"), _replay("2026-10-16/endfield/MaaEnd-09-53-33.log").read_text(encoding="utf-8"), "2026-10-16"
    pk, ark_lg = (essence.SECTION, essence.PENDING), logging.getLogger(errwatch.ARK); ark_lg.setLevel(logging.INFO)
    bld = lambda md=fix: _engine(state_dir=tmp / "state", automas=am, maaend=md)
    rd, ov = lambda: json.loads(mf.read_text(encoding="utf-8")), lambda d: _task_of(d, "AutoEssence")["optionValues"]
    oth = lambda d: [t for t in d["instances"][0]["tasks"] if t["taskName"] != "AutoEssence"]
    baks = lambda tag: sorted((tmp / "state" / "backups" / "mxu-MaaEnd.json").glob(f"mxu-MaaEnd.json.*-essence-{tag}.bak"))
    put = lambda d: mf.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
    lraw = lambda e, rec: next((x for x in e.state.read_ledger(day) if x["run_id"] == rec.run_id), {}).get("raw") or {}
    def mrec(st, tx=hlog):
        rid = f"{day}/endfield/MaaEnd-{st}"; f = tmp / f"{rid.replace('/', '_')}.log"; f.write_text(tx, encoding="utf-8")
        return RunRecord(run_id=rid, script="MaaEnd", user="endfield", started=datetime(2026, 10, 16, 13, 54, 57, tzinfo=SERVER_TZ),
                         finished=datetime(2026, 10, 16, 14, 11, 39, tzinfo=SERVER_TZ), ok=True, raw=parse_maaend_log(f))
    shutil.copyfile(fix / "master-1016.json", mf); real, cfg = rd(), bld().cfg
    all_reg = [c["name"] for c in json.loads((fix / "tasks/AutoEssence/Location/ChooseLocation.json").read_text(encoding="utf-8"))["option"]["AutoEssenceChooseLocation"]["cases"]]
    res = essence.apply(cfg, essence.pick_weapons, "pick", ["wpn_claym_0018", "wpn_sword_0025"]); aft = rd(); a, r0 = ov(aft), ov(real)
    lfb = tmp / "lfb"; (lfb / "locales" / "interface").mkdir(parents=True); (lfb / "locales" / "interface" / "zh_cn.json").write_text('{"weapon.wpn_lance_0017":"★6 甜美交易"}', encoding="utf-8")
    ag = essence.apply(cfg, essence.pick_weapons, "pick", ["wpn_claym_0018", "wpn_sword_0025"]); chg = {"AutoEssenceWeaponTypeSword", "AutoEssenceWeaponsSword"}
    require("pick_weapons & busy", essence.busy(cfg, lambda: True) == "AUTO-MAS 还有任务在跑" and essence.busy(cfg, lambda: False) == ""
            and res.changed and len(baks("pick")) == 1 and baks("pick")[0].read_bytes() == (fix / "master-1016.json").read_bytes()
            and a["AutoEssenceWeaponTypeSword"] == _sw(True) and a["AutoEssenceWeaponsSword"] == _cb("wpn_sword_0025")
            and a["AutoEssenceWeaponTypeClaymore"]["value"] is True and a["AutoEssenceWeaponsClaymore"]["caseNames"] == ["wpn_claym_0018"]
            and all(a[f"AutoEssenceWeaponType{t}"] == _sw(False) for t in ("Pistol", "Wand", "Lance"))
            and {k: v for k, v in a.items() if k not in chg} == {k: v for k, v in r0.items() if k not in chg} and oth(aft) == oth(real)
            and essence.weapon_names(fix, ["wpn_claym_0018", "wpn_sword_0025"]) == ["玉中身", "唤月"] and essence.weapon_names(lfb, ["wpn_lance_0017"]) == ["甜美交易"] and not ag.changed and len(baks("pick")) == 1)

    picked = rd()
    with _caught(ark_lg, logging.INFO) as cat:
        als = lambda: [getattr(r, errwatch.ALARM) for r in cat.recs if r.levelno >= logging.WARNING and hasattr(r, errwatch.ALARM)]
        e = bld(); e._handle(mrec("gen", "\n".join(x for x in hlog.splitlines() if "勾选武器的基质均已满足" not in x) + "\n")); e._essence_filler()
        g_noop = rd() == picked and not baks("filler") and e.state.store.get(*pk) is None
        rec = mrec("09-53-33"); e._handle(rec); e._scripts_running = lambda: True; e._essence_filler()
        b_ok = rd() == picked and not baks("filler") and (e.state.store.get(*pk) or {}).get("run_id") == rec.run_id
        e._scripts_running = lambda: False; e._essence_filler(); f = ov(rd()); swk = {"AutoEssenceMenu", "AutoEssenceDoOverride", "AutoEssenceChooseLocation"}
        qf = friend_events.FriendEventQueue(e.cfg.state_dir); ev = qf.pending()[0] if qf.pending() else {}; swr = lraw(e, rec).get(essence.RAW_KEY) or {}
        _, bdy = core.format_daily(day, [next(x for x in e.state.read_ledger(day) if x["run_id"] == rec.run_id)]); wl = texts.essence_filler_on(swr.get("weapons") or [])
        e._handle(rec); flr = rd(); r2 = mrec("later"); e._handle(r2); e._essence_filler()
        re_ok = e.state.store.get(*pk) is None and rd() == flr and len(baks("filler")) == 1 and essence.RAW_KEY not in lraw(e, r2) and len(qf.pending()) == 1
        put(picked)
        for _ in range(3): e._essence_filler()
        st_ok = rd() == picked; r3 = mrec("next"); e._handle(r3); e._essence_filler()
        try: essence.apply(cfg, essence.pick_weapons, "pick", ["wpn_sword_0025"]); rf_ok = False
        except essence.Refused as exc: rf_ok = "不是「目标选择」" in str(exc)
        put(picked); emp = tmp / "no-me"; emp.mkdir(); e2 = bld(emp); e2._handle(mrec("nodefs")); e2._essence_filler(); e2._essence_filler()
        nd_ok = rd() == picked and [t for t, _ in als()] == [texts.ESSENCE_FILLER_FAILED] and len(qf.pending()) == 2 and all("MaaEnd-nodefs" not in x["event_id"] for x in qf.pending())
        put(picked); cat.recs.clear(); e3 = bld(); e3._handle(mrec("locked")); rao, held = essence.apply, [1]
        essence.apply = lambda *a, **k: ((_ for _ in ()).throw(PermissionError(13, "busy")) if (held[0] and not held.__setitem__(0, held[0] - 1)) else rao(*a, **k))
        try:
            e3._essence_filler(); lk1 = e3.state.store.get(*pk) is not None and rd() == picked and als() == []
            e3._essence_filler(); hl = [r for r in cat.recs if r.levelno == logging.INFO and "读写母本没成，这次成了" in r.getMessage()]
            lk2 = ov(rd())["AutoEssenceMenu"]["caseName"] == "Random" and len(hl) == 1 and als() == [] and not [r for r in cat.recs if r.name == "ark.essence" and r.levelno >= logging.WARNING]
            put(picked); cat.recs.clear(); e3._handle(mrec("locked-2")); held[0] = essence.OS_ATTEMPTS
            for _ in range(essence.OS_ATTEMPTS): e3._essence_filler()
            lk3 = (e3.state.store.get(*pk), [t for t, _ in als()]) == (None, [texts.ESSENCE_FILLER_FAILED])
        finally: essence.apply = rao
        require("filler lifecycle / lock / error", g_noop and b_ok and re_ok and st_ok and rf_ok and nd_ok and lk1 and lk2 and lk3
                and f["AutoEssenceMenu"] == _sel("Random") and f["AutoEssenceDoOverride"] == _sw(False) and f["AutoEssenceChooseLocation"]["caseNames"] == all_reg and len(all_reg) == 12
                and {k: v for k, v in f.items() if k not in swk} == {k: v for k, v in ov(picked).items() if k not in swk} and oth(rd()) == oth(real)
                and json.loads(baks("filler")[0].read_text(encoding="utf-8")) == picked and e.state.store.get("shutdown", "alarm_hold") is None
                and {k: ev.get(k) for k in ("category", "game", "days_left", "recipient_wechat_id", "event_id", "title")} == {"category": friend_events.CATEGORY_ENDFIELD_ESSENCE_FILLER, "game": "终末地", "days_left": None, "recipient_wechat_id": "No1Urgot", "event_id": f"endfield_essence_filler:{rec.run_id}", "title": texts.ESSENCE_FILLER_SWITCHED}
                and "玉中身" in ev.get("text", "") and "唤月" in ev.get("text", "") and sorted(swr.get("weapons") or []) == sorted(["玉中身", "唤月"])
                and bdy.count(wl) == 1 and texts.ESSENCE_TARGET_MET not in bdy and not texts.plain(wl) and not texts.plain(texts.ESSENCE_FILLER_FAILED)
                and qf.pending()[1]["event_id"] == f"endfield_essence_filler:{r3.run_id}")

    pushed, stm = [], {pk: {"run_id": "r1", "day": "2026-11-08"}}
    sto = types.SimpleNamespace(get=lambda s, k: stm.get((s, k)), set=lambda s, k, v: stm.__setitem__((s, k), v), pop=lambda s, k: stm.pop((s, k), None))
    orig = (essence._store, essence.busy, essence.apply, essence.weapon_names)
    essence._store, essence.busy, essence.weapon_names, essence.apply = lambda e: sto, lambda c, r: "", lambda d, n: [], lambda c, fn, lb: types.SimpleNamespace(changed=True, names=[], before="a", after="b", note="")
    try: essence.step(types.SimpleNamespace(cfg=types.SimpleNamespace(maaend_dir=None), _scripts_running=lambda: False, state=types.SimpleNamespace(mark_raw=lambda *a: None), _push_state=pushed.append))
    finally: essence._store, essence.busy, essence.apply, essence.weapon_names = orig
    check("push_state after filler", pushed, ["基质切刷垫子"])


def _part_scriptconfig_race_v510_and_yaml_roundtrip():
    """ScriptConfig race guard, AUTO-MAS v5.10 users:/UserData/info_view schema, CRLF & ruamel lossless roundtrip."""
    from ark_relay.core import engine as eng_mod
    from ark_relay.core import mastercfg, plan
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features import annihilation, commands, runwatch, sanity_plan, snapshot, stagegate

    # 1. ScriptConfig race guard & controller cache sync
    rsc = tmpdir("r09-"); ams, sts = rsc / "automas", rsc / "state"
    (ams / "debug").mkdir(parents=True); (ams / "config").mkdir(parents=True)
    wsc = lambda ctl=True: _put_master({"instances": [{"id": "automas", "name": "AUTO-MAS", "controllerName": "Win32", "tasks": [
        {"taskName": "ProtocolSpace", "enabled": True, "enabledByController": {"Win32": ctl}, "optionValues": {"ProtocolSpaceTab": _sel("OperatorProgression"), "OperatorProgression": _sel("T-Creds")}},
        {"taskName": "AutoEssence", "enabled": False, "enabledByController": {"Win32": False}, "optionValues": {"AutoEssenceMenu": _sel("Random"), "AutoEssenceChooseLocation": _cb("Hub")}}]}]}, ams, indent=2)
    now = datetime.now(tz=SERVER_TZ).replace(microsecond=0)
    # 「设置脚本」开着：AUTO-MAS 运行快照里列着一个 ScriptConfig 任务（它 11-16 更新后的写法）
    sc_open = {"tasks": [{"taskId": "ac990001-0000-1111-2222-333344445555", "mode": "ScriptConfig", "trigger": "manual",
                          "task": {"info": {"status": "running"}}}]}
    sn = eng_mod._automas_snapshot
    os.environ.update(ARK_AUTOMAS_DIR=str(ams), ARK_STATE_DIR=str(sts))
    try:
        eng_mod._automas_snapshot = lambda: sc_open; wsc(); bsc = _master_file(ams).read_text(encoding="utf-8")
        okm, mm = commands._set_master({"game": "MaaEnd", "path": "ProtocolSpace/@enabled", "value": False}); okp, mp = sanity_plan.set_plan(ams, "Essence")
        b1 = (eng_mod._automas_busy(), eng_mod.script_config_open(), okm, "设置脚本" in mm, okp, "设置脚本" in mp, _master_file(ams).read_text(encoding="utf-8") == bsc)
        eng_mod._automas_snapshot = lambda: {"tasks": []}; b2 = (eng_mod._automas_busy(), eng_mod.script_config_open())
        syncs = [(wsc(False), ok := fn()[0], ps := mastercfg._maaend_task(_read_master(ams), "ProtocolSpace"), (ok, ps["enabled"], ps["enabledByController"]["Win32"]))[-1]
                 for fn in (lambda: sanity_plan.set_plan(ams, "OperatorProgression", "T-Creds"), lambda: mastercfg.write_maaend(ams, None, "ProtocolSpace/@enabled", True))]
        check("ScriptConfig race & sync", (b1, b2, syncs), ((True, True, False, True, False, True, True), (False, False), [(True, True, True)] * 2))
    finally: eng_mod._automas_snapshot = sn

    # 2. AUTO-MAS v5.10 users: schema, readers, CRLF, type key guard, lowercase info_view
    mu, uu, eu, ou = "754d129e-d587-435b-b75f-a0b91aac7020", "12eaa794-6946-4b07-8d6c-22b01d8160bc", "59da8762-8fa7-4260-8aee-10f9ca00097a", "c5e96ddc-aae9-4a73-b6fe-1312a417382d"
    d7 = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
    root = tmpdir(); cfg = write_mas_yaml(
        root,
        scripts=[
            mas_script(mu, "MaaConfig", {"game": {"unavailable_reason": "", "game_id": "g1", "device_id": "d1"}, "info": {}, "Info": {"Name": "MAA", "Path": r"D:\ark\maa"},
                                         "Run": {"IfAutoInstallGameApk": True, "IfCheckGameUpdate": True}, "Update": {"TakeoverEnabled": True, "Channel": "beta"}},
                       users=[(uu, {"info": {"mode": "脚本", "if_quick_config": True, "proxy_status": "", "last_result": "", "plan_id": "-"},
                                    "Data": {"AnnihilationCompletedWeek": "2026-W48", "LastProxyDate": "2026-11-28T01:00:46.223205Z",
                                             "StaminaPipelineBackup": '{"Stage": {"MedicineNumb": 999, "Stage": "YW-4", "StageMode": "Fixed"}}', "StaminaPipelineVersion": 1},
                                    "Info": {"Base": "shared", "IfQuickConfig": True, "Name": "arknights", "Notes": "无", "RemainedDay": -1, "Server": "Official", "Status": True},
                                    "Stage": {"MedicineNumb": 999, "SeriesNumb": "0", "Stage": "OS-4", "StageMode": "Fixed", "Stage_1": "-", "Stage_2": "-", "Stage_3": "-"},
                                    "Task": {"ActivityMedicineNumb": 0, "ActivityStageIndex": 1, "Annihilation": "Annihilation", "AnnihilationStartWeekday": "Monday", "IfActivityFirst": False, "IfFight": True, "InfrastMode": "Normal"},
                                    "custom_webhooks": {"order": [], "data": {}}, "Notify_CustomWebhooks": {"order": [], "data": {}}})]),
            mas_script(eu, "MaaEndConfig", {"Game": {"LaunchMode": "MaaEnd", "CloseOnFinish": True, "ControllerType": "Win32-Front", "LauncherPath": None,
                                                     "Path": r"D:\endfield\Endfield.exe", "RestoreDisplayType": "Fullscreen", "RestoreResolution": "1920x1080", "SetResolution": True, "WaitTime": 60},
                                            "Info": {"Name": "MaaEnd", "Path": r"D:\ark\maaend"}, "Update": {"TakeoverEnabled": True, "Channel": "beta"}},
                       users=[("cb329eaf-c4c0-4e12-9dd4-961e5b2cc7f1", {"Info": {"Name": "endfield", "RemainedDay": -1, "Status": True},
                                                                        "Task": {"AutoEssenceSpecifiedLocation": "VFTheHub", "IfAutoEssence": True, "IfAutoUseSpMedication": True, "IfProtocolSpace": False, "SanityTaskType": "OperatorProgression"}})]),
            mas_script(ou, "OkwwConfig", {"Game": {"Enabled": True, "IfAutoUpdate": True, "Path": r"D:\Wuthering Waves\launcher.exe"}, "Info": {"Name": "OK-WW", "RootPath": r"D:\ark\okww"}},
                       users=[("50ca12aa-0288-4592-982e-60f0bd6dc74e", {"Info": {"IfQuickConfig": False, "Name": "wuwa", "RemainedDay": -1, "Status": True},
                                                                        "Task": {"AdditionalTasks": [], "FarmNightmareNestForDailyEcho": True, "MaterialSelection": "Shell Credit", "WhichForgeryChallengeToFarm": 1, "WhichTacetSuppressionToFarm": 1, "WhichToFarm": "Simulation Challenge"}})])],
        queues=[mas_queue("q-evening", {"AfterAccomplish": "NoAction", "CycleEnabled": False, "Name": "晚班", "StartUpMode": "Never", "TimeEnabled": True},
                          times=[("ts-1", {"Days": d7, "Enabled": True, "Time": "2000-01-01T13:30:00Z"})], items=[("qi-1", {"Info": {"ScriptId": mu}, "Schedule": {"Days": d7}})])],
        plans=[("p-1", "MaaPlanConfig", {"Info": {"Mode": "ALL", "Name": "新 MAA 计划表"}, "ALL": {"MedicineNumb": 0, "Stage": "-", "Stage_1": "-", "Stage_2": "-", "Stage_3": "-"}})])
    mcfg = _cfg_dir(root, mu); mcfg.mkdir(parents=True)
    (mcfg / "gui.new.json").write_text('{"Current":"Default","Configurations":{"Default":{"TaskQueue":[{"TaskType":"Infrast","Name":"基建换班","UsesOfDrones":"Money"},{"TaskType":"Award","Name":"领取奖励","Award":true,"Mail":true,"FreeGacha":false}]}}}', encoding="utf-8")
    mdir = root / "maa"; (mdir / "resource" / "tasks").mkdir(parents=True); (mdir / "resource" / "tasks" / "activities.json").write_text('{"OS-4":{"next":[]}}', encoding="utf-8")
    mu_of = lambda p: next(mastercfg.script_users(e, n)[uu] for e, n in mastercfg.iter_nodes(mastercfg.read(p)) if e.get("uid") == mu)
    maa_blk = lambda tx: tx.split(f"  {mu}:")[1].split(f"  {ou}:")[0]
    doc = mastercfg.read(cfg / "scripts.yaml"); me, mn = next((e, n) for e, n in mastercfg.iter_nodes(doc) if e.get("uid") == mu)
    rc, rm, ms = mastercfg.check(root, version="v5.10.0"), mastercfg.read_maa(root), plan._scripts(cfg)[mu]
    plan._last_error.clear(); plan._annihilation_done_tomorrow, plan.maintenance_lines, plan._asar_value_labels = lambda _d: False, lambda _d: [], lambda _a, _s: {"Annihilation": "当前委托"}
    with _caught(plan.log, logging.WARNING) as pw: ptxt = plan.next_plan(root)
    al = list(annihilation._maa_users(doc)); snp = snapshot.maa_from_files(root)
    sgv = stagegate.run_verdict(root, mdir, datetime(2026, 11, 29, 9, 0, tzinfo=SERVER_TZ), mas_get=lambda _p, _b=None: (_ for _ in ()).throw(ConnectionRefusedError()))
    cmds = _set_scripts_offline(root); oks, msgs = cmds._set_stage("1-7"); okm_, msgm = cmds._set_medicine(5)
    mb_a = maa_blk((cfg / "scripts.yaml").read_text(encoding="utf-8")); ua = mu_of(cfg / "scripts.yaml")

    cr = tmpdir(); (cr / "config").mkdir(); cy = cr / "config" / "scripts.yaml"
    csrc = (cfg / "scripts.yaml").read_text(encoding="utf-8").replace("          Stage:\n", "          Stage:   \n", 1).replace("\n", "\r\n")
    cy.write_bytes(csrc.encode("utf-8")); nc = csrc.count("\r\n"); cmds = _set_scripts_offline(cr)
    crlf_r = []
    for fn, w in ((lambda: cmds._set_stage("CE-6"), "CE-6"), (lambda: cmds._set_medicine(12), "12"), (lambda: cmds._set_wait_time(120), "120")):
        ok, m = fn(); b = cy.read_bytes(); crlf_r.append((ok, w in m, b.count(b"\r\n") == nc, _bare_lf(b)))
    cu = mu_of(cy); coll = lambda u, k, nm: {"order": [{"uid": u, "type": k}], "data": {u: {"Info": {"Name": nm}}}}
    typed = {"order": [{"uid": "m", "type": "MaaConfig"}, {"uid": "e", "type": "MaaEndConfig"}, {"uid": "o", "type": "OkwwConfig"}, {"uid": "x", "type": "OkwwConfig"}],
             "data": {"m": {"Info": {"Name": "MAA"}, "UserData": coll("u-st", "MaaUserConfig", "s"), "users": coll("u-ac", "MaaUserConfig", "r")},
                      "e": {"Info": {"Name": "MaaEnd"}, "UserData": coll("u-en", "MaaEndUserConfig", "e")},
                      "o": {"Info": {"Name": "OK-WW"}, "users": coll("u-ww", "OkwwUserConfig", "w")},
                      "x": {"Info": {"Name": "OK-WW"}, "accounts": coll("u-bad", "OkwwUserConfig", "b")}}}
    mastercfg._users_key_said.clear()
    with _caught(mastercfg.log) as su:
        gu = {str(e["uid"]): sorted(mastercfg.script_users(e, n)) for e, n in mastercfg.iter_nodes(typed)}
        for e, n in mastercfg.iter_nodes(typed): mastercfg.script_users(e, n)
    lr = tmpdir()
    write_mas_yaml(lr, scripts=[mas_script("okww-low-1", "OkwwConfig", {"Info": {"Name": "OK-WW", "RootPath": r"D:\ark\okww"}},
                                           users=[("u-low-1", {"info": {"name": "wuwa-lower", "enabled": True, "if_quick_config": True}, "Task": {"WhichToFarm": "Forgery Challenge", "WhichForgeryChallengeToFarm": 2}})])])
    lw = lambda nm, tk: {"info": {"name": nm, "enabled": True, "if_quick_config": True}, "Task": tk}
    ans = {"/api/scripts/get": {"s-e": {"Info": {"Name": "MaaEnd"}}, "s-o": {"Info": {"Name": "OK-WW"}}},
           ("/api/scripts/user/get", "s-e"): {"u1": lw("ef", {"SanityTaskType": "AutoEssence", "IfAutoEssence": True})},
           ("/api/scripts/user/get", "s-o"): {"u2": lw("ww", {"WhichToFarm": "Simulation Challenge"})}}
    snapshot._post = lambda p, b=None, timeout=5: {"data": ans.get(p) or ans.get((p, (b or {}).get("scriptId"))) or {}}; so: dict = {}; snapshot._mas(so)
    check("v5.10 users / CRLF / key guard / info_view", (
        uu in mastercfg.script_users(me, mn) and "UserData" not in mn, rc.missing, rc.unreadable, rc.judged >= 40,
        rm["values"].get(mastercfg.MAA_DRONES_PATH), rm["values"].get("Award/Award"),
        (ms.get("fight"), ms.get("stage_mode"), (ms.get("stage_info") or {}).get("Stage"), (ms.get("stage_info") or {}).get("MedicineNumb"), ms.get("annihilation")),
        "OS-4" in ptxt and "剿灭 当前委托" in ptxt, pw.msgs(), (len(al), mastercfg.get(al[0], "Annihilation"), (al[0].get("Data") or {}).get("AnnihilationCompletedWeek")),
        runwatch._script_of(root, mu), (sgv[0], sgv[1], "没有用户" in sgv[2]), tuple(snp.get(k) for k in ("关卡", "关卡模式", "理智药", "剿灭", "作战开关")),
        oks and "OS-4" in msgs and "1-7" in msgs, okm_ and "999" in msgm and "5" in msgm, "\n    users:\n" in mb_a and "\n    UserData:\n" not in mb_a,
        ua["Stage"]["Stage"], ua["Stage"]["MedicineNumb"], '"Stage": "YW-4"' in ua["Data"]["StaminaPipelineBackup"], crlf_r,
        cu["Stage"]["Stage"], cu["Stage"]["MedicineNumb"], mastercfg.read(cy)["data"][eu]["Game"]["WaitTime"],
        '"Stage": "YW-4"' in cu["Data"]["StaminaPipelineBackup"], "\r\n    users:\r\n" in maa_blk(cy.read_bytes().decode("utf-8")),
        gu["m"], gu["e"], gu["o"], gu["x"], su.msgs(logging.WARNING), plan._okww_quick_overrides(lr), runwatch._script_of(lr, "okww-low-1"),
        so.get("MaaEnd", {}).get("这些设置生效吗"), so.get("OK-WW(MAS侧)", {}).get("这些设置生效吗")),
        (True, [], [], True, "Money", True, (True, "Fixed", "OS-4", 999, "Annihilation"), True, [], (1, "Annihilation", "2026-W48"),
         ("MAA", "arknights"), (stagegate.YES, "OS-4", False), ("OS-4", "Fixed", 999, "Annihilation", True), True, True, True, "1-7", 5, True, [(True, True, True, 0)] * 3,
         "CE-6", 12, 120, True, True, ["u-ac"], ["u-en"], ["u-ww"], [], ["调度程序的脚本账号结构变了，中继读不到它的账号"],
         {"Which to Farm": "Forgery Challenge", "Which Forgery Challenge to Farm": 2}, ("OK-WW", "wuwa-lower"), "生效", "生效"))

    # 3. ruamel YAML single-line lossless roundtrip + BOM + dup key + edge cases
    v510 = ("# AUTO-MAS v5.10 scripts config (preserve comment)\r\norder:\r\n- uid: maa-1\r\n  type: MaaConfig\r\n- uid: end-1\r\n  type: MaaEndConfig\r\n"
            "data:\r\n  maa-1:\r\n    Info:\r\n      Name: MAA\r\n      Path: D:\\ark\\maa\r\n    users:\r\n      order:\r\n      - uid: u-maa\r\n        type: MaaUserConfig\r\n"
            "      data:\r\n        u-maa:\r\n          Info:\r\n            Name: arknights\r\n            Status: true\r\n          Stage:\r\n"
            "            Stage: 1-7  # 当前刷取关卡\r\n            StageMode: Fixed\r\n            MedicineNumb: 0\r\n          Data:\r\n"
            '            StaminaPipelineBackup: \'{"Stage":"OF-1","MedicineNumb":99,"WaitTime":90}\'\r\n  end-1:\r\n    Info:\r\n      Name: MaaEnd\r\n    Game:\r\n      LauncherPath: null\r\n      WaitTime: 120\r\n')
    rrt = tmpdir("c2-"); (rrt / "config").mkdir(); sp = rrt / "config" / "scripts.yaml"; sp.write_bytes(v510.encode("utf-8")); cmds = _set_scripts_offline(rrt)
    diffs = lambda a, b: [(i + 1, x, y) for i, (x, y) in enumerate(zip(a.splitlines(keepends=True), b.splitlines(keepends=True), strict=True)) if x != y]
    for fn, old, new, also in (
            (lambda: cmds._set_stage("TO-5"), "Stage: 1-7  # 当前刷取关卡", "Stage: TO-5  # 当前刷取关卡", ("# AUTO-MAS v5.10 scripts config (preserve comment)\r\n", "    users:\r\n", "      LauncherPath: null\r\n", 'StaminaPipelineBackup: \'{"Stage":"OF-1","MedicineNumb":99,"WaitTime":90}\'\r\n')),
            (lambda: cmds._set_medicine(3), "MedicineNumb: 0", "MedicineNumb: 3", ('"MedicineNumb":99',)),
            (lambda: cmds._set_wait_time(180), "WaitTime: 120", "WaitTime: 180", ('"WaitTime":90',))):
        bef = sp.read_bytes().decode("utf-8"); ok, _ = fn(); aft = sp.read_bytes().decode("utf-8"); d = diffs(bef, aft)
        check(f"single-line {new}", (ok, len(d), d[0][1].strip() if d else "", d[0][2].strip() if d else "", _bare_lf(aft.encode()), all(t in aft for t in also)), (True, 1, old, new, 0, True))
    dup = aft.replace("- uid: end-1\r\n", "- uid: maa-2\r\n  type: MaaConfig\r\n- uid: end-1\r\n", 1) + "  maa-2:\r\n    Stage:\r\n      Stage: CE-6\r\n"
    sp.write_bytes(dup.encode("utf-8")); okd, md = cmds._set_stage("LS-6"); dup_same = sp.read_bytes().decode("utf-8") == dup
    mixed = '\ufeff# 顶部注释\r\nusers:\r\n  甲:\r\n    Info:\r\n      Stage: "1-7"   # 关卡\r\n      Note: ~\r\n      Empty:\r\n      Tag: null\r\n    StaminaPipelineBackup: \'{"Stage": "CE-6", "x": [1, 2]}\'\r\n  乙:\r\n    Plan:\r\n      - a\r\n      - b\r\n'
    om = mastercfg.set_scalar(mixed, ("users", "甲", "Info", "Stage"), "TO-5"); dmx = diffs(mixed, om)
    sp.write_bytes(("\ufeff" + v510).encode("utf-8")); okb, _ = cmds._set_stage("CE-6"); ab = sp.read_bytes().decode("utf-8")
    try: mastercfg.set_scalar("a:\n  Stage: 1-7\n  Stage: CE-6\n", ("a", "Stage"), "TO-5"); drej = False
    except Exception: drej = True  # noqa: BLE001
    check("dup/BOM/null/edge scalars", (
        okd, "预期恰好 1 个" in md, dup_same, om.startswith("\ufeff"), len(dmx), dmx[0][2] if dmx else "",
        all(s in om for s in ("      Note: ~\r\n", "      Empty:\r\n", "      Tag: null\r\n", "      - a\r\n      - b\r\n")),
        "\n" not in om.replace("\r\n", ""), okb, ab.startswith("\ufeff"), len(diffs("\ufeff" + v510, ab)), "Stage: CE-6" in ab, drej,
        [mastercfg.set_scalar(tx, pt, vl) for tx, pt, vl in (("a:\n  Stage: 1\n  L:\n  -\n  O: {x: , y: ~}\n", ("a", "Stage"), "2"),
         ("a:\n  Stage: |\n    1-7\n  L:\n  -\n  O: {x: , y: ~}\n", ("a", "Stage"), "TO-5"), ("a:\n  Stage: >\n    1-7\n  L:\n  -\n  O: {x: , y: ~}\n", ("a", "Stage"), "TO-5"),
         ("a:\n  O: {Stage: 1, x: }\n", ("a", "O", "Stage"), "2"), ("a:\n  Stage:\n  L:\n  -\n", ("a", "Stage"), "TO-5"))]),
        (False, True, True, True, 1, '      Stage: "TO-5"   # 关卡\r\n', True, True, True, True, 1, True, True,
         ["a:\n  Stage: '2'\n  L:\n  -\n  O: {x: , y: ~}\n", "a:\n  Stage: TO-5\n  L:\n  -\n  O: {x: , y: ~}\n",
          "a:\n  Stage: TO-5\n  L:\n  -\n  O: {x: , y: ~}\n", "a:\n  O: {Stage: '2', x: }\n", "a:\n  Stage: TO-5\n  L:\n  -\n"]))


if __name__ == "__main__":
    sys.exit(run_parts([_part_mastercfg_read_write_and_jsonc, _part_maaend_defs_migration_and_cache, _part_maaend_log_parsing_and_sanity,
                        _part_maaend_watchdog, _part_maaend_update_and_no_d3d11, _part_spmed_shapes_and_boot,
                        _part_essence_filler, _part_scriptconfig_race_v510_and_yaml_roundtrip]))
