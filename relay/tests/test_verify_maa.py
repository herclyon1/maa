"""MAA collector, login reachability, cross-game outcome verification, and game-log error checks."""
from __future__ import annotations

# ruff: noqa: PLC0415
import ast, gzip, hashlib, json, logging, os, re, shutil, sqlite3, sys, tempfile, threading, time, types, urllib.error, urllib.request
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
RELAY = HERE.parent
sys.path[:0] = [str(HERE), str(RELAY)]
from _fakes import Grab2, Notes3, _LogGrab, _NoSource, _Resp2, _Stub  # noqa: E402
from _parts import check, fails, fx_dir, mas_queue, mas_script, require, run_parts, tmpdir, write_mas_yaml  # noqa: E402

_SHARED = (check, fails, fx_dir, require, tmpdir)
_fx = lambda *p: fx_dir(HERE, "fixtures").joinpath(*p)


def _write(p: Path, text: str) -> Path:
    p.parent.mkdir(parents=True, exist_ok=True); p.write_text(text, encoding="utf-8"); return p

@contextmanager
def _swap(obj, **attrs):
    old = {k: getattr(obj, k) for k in attrs}
    for k, v in attrs.items(): setattr(obj, k, v)
    try: yield obj
    finally:
        for k, v in old.items(): setattr(obj, k, v)

@contextmanager
def _cap_log(logger, level=logging.WARNING):
    h = _LogGrab(level); logger.addHandler(h)
    try: yield h
    finally: logger.removeHandler(h)

@contextmanager
def _tz_shanghai():
    old = os.environ.get("TZ")
    if hasattr(time, "tzset"): os.environ["TZ"] = "Asia/Shanghai"; time.tzset()
    try: yield
    finally:
        if hasattr(time, "tzset"): os.environ.pop("TZ", None) if old is None else os.environ.__setitem__("TZ", old); time.tzset()

def _stub_pywin32():
    for nm in ("win32serviceutil", "win32service", "win32event", "win32api", "win32con", "win32file", "servicemanager", "win32process", "win32security", "win32ts", "win32profile", "wmi", "pythoncom"):
        sys.modules.setdefault(nm, _Stub(nm))

class _Notes:
    def __init__(self, answer=None): self.sent, self._answer = [], answer
    def send(self, title, body="", **kw): self.sent.append((title, body, kw.get("alert", False))); return [] if self._answer is None else self._answer

def _relay_env(automas: bool = True) -> tuple[Path, Path]:
    tmp = tmpdir(); am = tmp / ("AUTO-MAS" if automas else "nowhere")
    if automas:
        for nm in ("QueueConfig.json", "ScriptConfig.json"): _write(am / "config" / nm, '{"instances": []}')
    (tmp / "history").mkdir()
    os.environ.update(ARK_HISTORY_DIR=str(tmp / "history"), ARK_AUTOMAS_DIR=str(am), ARK_STATE_DIR=str(tmp / "state"),
                      SERVERCHAN_KEY="", WECOM_CORPID="", WECOM_SECRET="", WECOM_BOT_URL="", ARK_PHONE_TOPIC="")
    return tmp, am

def _history_db(base: Path, rows: list[tuple]) -> Path:
    (base / "data").mkdir(parents=True, exist_ok=True); (base / "history").mkdir(parents=True, exist_ok=True)
    db = base / "data" / "history.db"; db.unlink(missing_ok=True); con = sqlite3.connect(db)
    con.execute("CREATE TABLE records (id TEXT PRIMARY KEY, time TEXT NOT NULL, timestamp REAL NOT NULL, date TEXT NOT NULL, username TEXT NOT NULL, script_name TEXT NOT NULL, status TEXT NOT NULL, message TEXT NOT NULL, data TEXT NOT NULL, log_path TEXT, log_text_fallback TEXT, storage_errors TEXT NOT NULL)")
    con.executemany("INSERT INTO records VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", rows); con.commit(); con.close(); return base / "history"

def _snap_of(items: list[tuple[str, str, str]]) -> dict:
    return {"tasks": [{"taskId": "8f47a684", "mode": "AutoProxy", "stopping": False, "task": {"scripts": {"order": [{"uid": f"s{i}"} for i in range(len(items))], "data": {f"s{i}": {"info": {"name": n, "status": st, "userList": [{"name": u, "status": st}]}} for i, (n, u, st) in enumerate(items)}}}}], "scheduledScripts": []}

def _mk_eng(*recs, automas=None, maa=None, notifier=None, idle=True):
    from ark_relay.core import engine as em
    from ark_relay.core.config import Config
    from ark_relay.core.ledger import State
    cfg = Config(); cfg.state_dir, cfg.automas_dir = tmpdir(), automas
    if maa is not None: cfg.maa_dir = maa
    e = em.Engine(cfg, source=_NoSource(), state=State(cfg.state_dir), notifier=notifier or _Notes()); e._scripts_running = lambda: False
    if idle: e._script_running = lambda n: False; e._unfinished_queues = lambda n, es: []; e._deferred_update_busy = lambda: False
    for r in recs: e.state.append_ledger(r)
    return e

_fe = lambda msg, ts="2026-10-05 10:03:00,000", lv="INFO", cls="FarmEchoTask": f"{ts} {lv} TaskExecutor {cls}:{msg}\n"


def _part_maa_verify_and_drops():
    """MAA drops, M6 counts, TaskChain/overlap/CloseDown checks, and zero-fight/stage-skip alarms."""
    from ark_relay.core import collector, ledger as ledger_mod, plan, texts
    from ark_relay.core.config import SERVER_TZ, Config, RunRecord
    from ark_relay.core.engine import Engine
    from ark_relay.core.ledger import State
    from ark_relay.features import annihilation, collector_maa, collector_maaend, handle, outcome

    ts, drop = (lambda h, r: f"[2026-08-15 {h}.091][INF][TaskQueueViewModel]     <2> {r}"), (lambda h, st, *ls: [ts(h, f"{st} 掉落统计: "), *ls])
    DONE = ts("09:11:00", "完成任务: 理智作战")
    for nm, ls, want in (
        ("real drop", [ts("09:04:12", "开始行动 1~6 次, -72理智"), *drop("09:06:29", "TO-5", "龙门币 : 864 (+864)"), ts("09:06:58", "完成任务: 理智作战")], {"stages": ["TO-5"], "drop_statistics": {"龙门币": 864}, "sanity_spent": 72}),
        ("1 stage 2 batches", [ts("09:04:12", "开始行动 1~10 次, -120理智"), *drop("09:25:00", "TO-5", "龙门币 : 1440 (+1440)", "技巧概要·卷2 : 2 (+2)", "当前次数 : 10"), ts("09:26:00", "开始行动 11~17 次, -84理智"), *drop("09:45:00", "TO-5", "龙门币 : 2448 (+1008)", "技巧概要·卷2 : 4 (+2)", "当前次数 : 7"), DONE], {"drop_statistics": {"龙门币": 2448, "技巧概要·卷2": 4}, "run_times": 17, "stages": ["TO-5"], "sanity_spent": 204}),
        ("2 stages", [*drop("21:32:00", "剿灭作战", "龙门币 : 500 (+500)", "当前次数 : 1"), ts("21:34:00", "完成任务: 剿灭作战"), *drop("22:10:00", "1-7", "龙门币 : 2448 (+2448)", "当前次数 : 17"), DONE], {"drop_statistics": {"龙门币": 2948}, "stages": ["剿灭作战", "1-7"], "run_times": 18}),
        ("2 stages x2", [*drop("09:00:00", "剿灭作战", "龙门币 : 300 (+300)"), *drop("09:05:00", "剿灭作战", "龙门币 : 500 (+200)"), *drop("09:10:00", "1-7", "龙门币 : 1000 (+1000)"), *drop("09:20:00", "1-7", "龙门币 : 2448 (+1448)"), DONE], {"drop_statistics": {"龙门币": 2948}}),
        ("ts closes", [*drop("09:10:00", "1-7", "龙门币 : 1000 (+1000)"), DONE, "龙门币 : 9999 (+8999)"], {"drop_statistics": {"龙门币": 1000}}),
        ("medicine", [ts("09:04:03", "已使用理智药 1(+1)"), *drop("09:10:00", "1-7", "龙门币 : 1000 (+1000)"), DONE], {"medicine_used": 1}),
        ("no drops", [ts("21:30:00", "开始任务"), ts("21:31:00", "任务完成")], {"drop_statistics": "absent"}),
    ):
        out = collector.parse_maa_log(_write(tmpdir() / "run.log", "\n".join(ls))); check(nm, {k: out.get(k, "absent") for k in want}, want)
    real = fx_dir(HERE, "replay").joinpath("2026-09-07", "arknights", "MAA-05-03-55.log").read_text(encoding="utf-8", errors="replace"); body = max(real.splitlines(), key=len)
    check("long Request body & fast scans", (len(body) > 9000 and "Request body:" in body, [((t0 := time.perf_counter()), (g := collector_maa._maa_scan_lines(txt)), (g[:len(w)], time.perf_counter() - t0 < lim))[2]
          for txt, lim, w in ((body, 0.1, ({}, [], 0, 0, 0)), (real, 1.0, ({"SR-5": {"龙门币": 720, "旧磁带": 60, "糖": 4, "装置": 2, "倒吊人": 1}}, ["SR-5"], 60, 0, 5)),
                              (body + "\n" + ts("09:06:29", "TO-5 掉落统计: ") + "\n龙门币 : 864 (+864)\n" + ts("09:06:58", "完成任务: 理智作战"), 0.1, ({"TO-5": {"龙门币": 864}}, ["TO-5"])))]),
          (True, [(({}, [], 0, 0, 0), True), (({"SR-5": {"龙门币": 720, "旧磁带": 60, "糖": 4, "装置": 2, "倒吊人": 1}}, ["SR-5"], 60, 0, 5), True), (({"TO-5": {"龙门币": 864}}, ["TO-5"]), True)]))

    # M6 counts
    m6_maa = "\n".join([
        "[2026-09-20 09:02:43.459][INF][TaskQueueViewModel] <2> 开始行动 1~10 次, -60理智", "理智: 117/210",
        "[2026-09-20 09:04:10.692][INF][TaskQueueViewModel] <2> 1-7 掉落统计:", "龙门币 : 720 (+720)", "固源岩 : 14 (+14)", "酯原料 : 2 (+2)", "当前次数 : 10",
        "[2026-09-20 09:04:26.536][INF][TaskQueueViewModel] <2> 开始行动 11~19 次, -54理智", "理智: 57/210",
        "[2026-09-20 09:05:53.031][INF][TaskQueueViewModel] <2> 1-7 掉落统计:", "龙门币 : 1368 (+648)", "固源岩 : 23 (+9)", "酯原料 : 2", "当前次数 : 9",
        "[2026-09-20 09:06:15.563][INF][TaskQueueViewModel] <2> 完成任务: 理智作战", ""])
    mf = _write(tmpdir() / "maa.log", m6_maa); r = collector_maa.parse_maa_log(mf)
    mf.write_text(m6_maa + "[2026-09-20 21:36:28.217][INF][TaskQueueViewModel] <2> 开始行动 20~21 次, -12理智\n", encoding="utf-8")
    end_log = "\n".join(["[2026-09-22 09:47:29.620] 任务开始: 🎱基质刷取", *[f"[2026-09-22 09:4{i}:00.000] 当前理智 {v}/360" for i, v in enumerate([237, 158, 78, 38, 38, 39])],
                         *["[2026-09-22 09:50:42.245] ✅已完成一次基质刷取"] * 5, "[2026-09-22 09:58:39.769] 任务完成: 🎱基质刷取"])
    ov = {"AutoCollectValleyIV": {"type": "switch", "value": True}, "AutoCollectValleyIVRareRoutes": {"caseNames": ["Route4", "Route5", "Route6", "Route13", "Route14"]},
          "AutoCollectValleyIVCommonRoutes": {"caseNames": []}, "AutoCollectWuling": {"type": "switch", "value": True},
          "AutoCollectWulingRareRoutes": {"caseNames": [f"Route{i}" for i in (1, 2, 3, 7, 8, 9, 10, 11, 12, 15, 16, 17)]}}
    n_both = plan._collect_route_count(ov); ov["AutoCollectWuling"]["value"] = False
    # 10-29 起按采集物勾选：路线数按 MaaEnd 定义里打开的「…Start」起点去重（血菇和武陵石同走一条线）；
    # 旧 *Routes 键残留但已不在装好的定义里，不再计数。
    _ac = json.loads(_fx("maaend-2026-10-29/tasks/AutoCollect.json").read_text(encoding="utf-8"))["option"]
    _wr = [c["name"] for c in _ac["AutoCollectWulingRareItems"]["cases"]]
    ov_it = {"AutoCollectWuling": {"type": "switch", "value": True}, "AutoCollectWulingRareItems": {"caseNames": _wr},
             "AutoCollectWulingRareRoutes": {"caseNames": [f"Route{i}" for i in range(1, 13)]}}
    n_items = (plan._collect_route_count(ov_it, _ac), len(_wr))
    sun = datetime(2026, 9, 20, 21, 0, tzinfo=SERVER_TZ)
    with mock.patch.object(annihilation, "_maa_user", lambda d: {"Info": {"Annihilation": "Annihilation"}, "Data": {"AnnihilationCompletedWeek": annihilation.week_key(sun)}}):
        ann_res = [mock.patch.object(plan, "_tomorrow", lambda t=t: t).__enter__() and plan._annihilation_done_tomorrow(Path("am")) for t in (sun + timedelta(days=1), sun - timedelta(days=2))]
        mock.patch.stopall()
    check("M6 counts/routes/annihilation",
          ((r.get("run_times"), r.get("sanity_spent"), r.get("drop_statistics", {}).get("酯原料"), r.get("drop_statistics", {}).get("龙门币")),
           collector_maa.parse_maa_log(mf).get("run_times"), collector_maaend._maaend_farm(end_log).get("maaend_sanity_spent"),
           (n_both, plan._collect_route_count(ov), plan._collect_route_count({"AutoCollectRoutes": {"caseNames": ["a", "b"]}})), ann_res, n_items),
          ((19, 114, 2, 1368), 21, 400, (17, 5, 0), [False, True], (12, 13)))

    # TaskChain checks, _maa_app_log, CloseDown, overlap
    def mk_asst(chains=("StartUp", "Fight", "Infrast", "Recruit", "Mall", "Award", "CloseDown"), *, drop_end=(), error=(), stopped=(), extra=""):
        out = []
        for c in chains:
            out.append(f'[2026-08-30 09:00:00][INF] TaskChainStart {{"taskchain":"{c}","taskid":1}}')
            end = "Error" if c in error else "Stopped" if c in stopped else None if c in drop_end else "Completed"
            if end: out.append(f'[2026-08-30 09:10:00][INF] TaskChain{end} {{"taskchain":"{c}","taskid":1}}')
        return "\n".join(out) + extra
    noisy = mk_asst(extra="\n[2026-08-30 09:05:00][ERR] skill has no recognition result" * 21 + "\n[2026-08-30 09:05:00][ERR] Unknown task: FightSeries-OldMethodFlag" * 10 + "\n[2026-08-30 09:06:00][TRC] asst::InfrastAbstractTask::on_run_fails | enter")
    late = mk_asst(extra='\n[2026-09-22 21:47:11][INF] TaskChainStopped {"taskchain":"CloseDown","taskid":7}')
    g_hang = outcome.maa_checks(mk_asst(drop_end=("Infrast",)))
    d = tmpdir(); _write(d / "debug" / "asst.log", "[2026-08-29 21:42:19][TRC] 上一趟\n  上一趟的续行\n[2026-08-30 09:09:41][INF] 本趟\n  本趟的续行\n[2026-08-30 23:00:00][INF] 下一趟\n")
    got3 = handle._maa_app_log(d, datetime(2026, 8, 30, 9, 0), datetime(2026, 8, 30, 10, 0))
    # 12-21 #278 回归：MAA 在 asst.log 满 64 MiB 时轮转成 asst.bak.log；同班早一趟（全在 bak）与跨轮转的一趟（bak+cur）都必须读到
    d_rot = tmpdir()
    _write(d_rot / "debug" / "asst.bak.log", "[2026-12-21 09:00:59][INF] 剿灭起始\n[2026-12-21 09:03:42][INF] 剿灭收尾\n[2026-12-21 09:04:00][INF] 日常前半\n")
    _write(d_rot / "debug" / "asst.log", "[2026-12-21 09:13:31][INF] 日常后半\n[2026-12-21 09:19:53][INF] 日常收尾\n")
    rot_first = handle._maa_app_log(d_rot, datetime(2026, 12, 21, 9, 0, 48), datetime(2026, 12, 21, 9, 8, 42))
    rot_span = handle._maa_app_log(d_rot, datetime(2026, 12, 21, 9, 3, 42), datetime(2026, 12, 21, 9, 24, 54))
    rot_only_cur = handle._maa_app_log(d_rot, datetime(2026, 12, 21, 9, 13, 31), datetime(2026, 12, 21, 9, 24, 54))
    assert rot_first and "剿灭起始" in rot_first and "剿灭收尾" in rot_first and "日常后半" not in rot_first, rot_first
    assert rot_span and "日常前半" in rot_span and "日常后半" in rot_span and rot_span.index("日常前半") < rot_span.index("日常后半"), rot_span
    assert rot_only_cur and "日常后半" in rot_only_cur and "剿灭起始" not in rot_only_cur, rot_only_cur
    assert handle._maa_app_log(d_rot, datetime(2026, 12, 21, 10, 0), datetime(2026, 12, 21, 10, 5)) is None
    cd_log = _fx("maa-2026-10-21", "asst-callbacks.log").read_text(encoding="utf-8"); cd_lns = cd_log.splitlines()
    cd_bad = lambda t: {c.label: c.detail for c in outcome.maa_checks(t) if not c.ok}
    aw_i = next(i for i, ln in enumerate(cd_lns) if 'TaskChainStart {"taskchain":"Award"' in ln)
    ev = lambda *es: "\n".join(f'[2026-08-31 {t}][INF][Px][Tx] TaskChain{k} {{"taskchain":"{c}","uuid":"x"}}' for t, k, c in es)
    ovl = ev(("21:31:10", "Start", "StartUp"), ("21:32:10", "Completed", "StartUp"), ("21:32:11", "Start", "Fight"), ("21:33:30", "Completed", "Fight"),
             ("21:33:31", "Start", "CloseDown"), ("21:33:35", "Completed", "CloseDown"), ("21:33:50", "Start", "StartUp"), ("21:34:40", "Completed", "StartUp"),
             ("21:34:41", "Start", "Fight"), ("21:35:20", "Completed", "Fight"), ("21:35:21", "Start", "Infrast"))
    rh = [c for c in outcome.maa_checks(ev(("21:31:10", "Start", "StartUp"), ("21:32:10", "Completed", "StartUp"), ("21:32:11", "Start", "Infrast"))) if not c.ok]
    check("TaskChain / app_log / CloseDown / overlap",
          ([outcome.summarize(outcome.maa_checks(t), "MAA") for t in (mk_asst(), noisy, late)],
           any(c.label == "每一项都做到了结尾" and not c.ok and "Infrast" in c.detail for c in g_hang),
           [any(not c.ok for c in outcome.maa_checks(t)) for t in (mk_asst(error=("Fight",)), mk_asst(stopped=("Mall",)), "no TaskChain")],
           outcome.summarize(outcome.maa_checks(""), "MAA") is not None,
           tuple(w in got3 for w in ("上一趟", "上一趟的续行", "本趟", "本趟的续行", "下一趟")),
           ("下一趟" in handle._maa_app_log(d, datetime(2026, 8, 30, 9, 0)), handle._maa_app_log(None, datetime(2026, 1, 1)), handle._maa_app_log(d, datetime(2030, 1, 1))),
           ('TaskChainStart {"taskchain":"CloseDown"' in cd_lns[-1], "每一项都做到了结尾" not in cd_bad(cd_log),
            "CloseDown" in cd_bad("\n".join(ln for ln in cd_lns if "AllTasksCompleted" not in ln)).get("每一项都做到了结尾", ""),
            "Award" in cd_bad("\n".join(ln for i, ln in enumerate(cd_lns) if not (i > aw_i and '"taskchain":"Award"' in ln and "Start" not in ln))).get("每一项都做到了结尾", "")),
           ([c.name for c in outcome.maa_checks(ovl) if not c.ok], bool(rh) and any("Infrast" in (c.detail or "") for c in rh),
            [c.name for c in outcome.maa_checks(ev(("21:33:50", "Start", "StartUp"), ("21:34:40", "Completed", "StartUp"), ("21:35:21", "Start", "Infrast"), ("21:43:20", "Completed", "Infrast"))) if not c.ok])),
          ([None, None, None], True, [True, True, True], True, (False, False, True, True, False), (True, None, None), (True, True, True, True), ([], True, [])))

    # Zero-fight, sanity short, GUI stage skip (12-03/12-04)
    ab = "\n".join(f'[2026-12-02 {t}][INF] Assistant::append_callback | TaskChain{k} {{"taskchain":"{n}","taskid":{i}}}'
                   for t, k, n, i in (("21:32:05", "Start", "StartUp", 1), ("21:33:00", "Completed", "StartUp", 1), ("21:33:01", "Start", "Fight", 2),
                                      ("21:33:05", "Completed", "Fight", 2), ("21:33:06", "Start", "Infrast", 3), ("21:40:00", "Completed", "Infrast", 3),
                                      ("21:40:01", "Start", "CloseDown", 4), ("21:40:05", "Completed", "CloseDown", 4)))
    nf = "\n".join(ln for ln in ab.splitlines() if "Fight" not in ln)
    said = lambda lg, rw, ex, st: outcome.summarize(outcome.maa_checks(lg, raw=rw, expect_fight=ex, stage=st), "MAA")
    m0 = said(ab, {"fight_count": 0}, True, "OS-4")
    root = tmpdir("maa-zero-fight-"); am, md, sd = root / "AUTO-MAS", root / "MAA", root / "state"; sd.mkdir(parents=True)
    _write(am / "config" / "ScriptConfig.json", json.dumps({"instances": [{"uid": "m1", "type": "MaaConfig"}], "m1": {"Info": {"Name": "MAA", "Path": str(md)},
        "UserData": {"u1": {"Info": {"Name": "ark", "Status": True, "RemainedDay": 10}, "Stage": {"StageMode": "Fixed", "Stage": "1-7", "MedicineNumb": 0}, "Task": {"IfFight": True}}}}}))
    _write(md / "debug" / "asst.log", '[2026-12-03 09:00:00][INF] Assistant::append_callback | TaskChainStart {"taskchain":"StartUp"}\n[2026-12-03 09:01:00][INF] Assistant::append_callback | TaskChainCompleted {"taskchain":"StartUp"}\n[2026-12-03 09:01:05][INF] Assistant::append_callback | TaskChainStart {"taskchain":"Fight"}\n[2026-12-03 09:01:10][INF] analyze_sanity_remain Current Sanity: 3 , Max Sanity: 135\n[2026-12-03 09:01:11][INF] SubTaskExtraInfo {"details":{"sanity_cost":6,"series":1,"times_finished":0}}\n[2026-12-03 09:01:15][INF] Assistant::append_callback | TaskChainCompleted {"taskchain":"Fight"}\n')
    nts = _Notes(); eng = Engine(Config(history_dir=root, automas_dir=am, maa_dir=md, state_dir=sd), _NoSource(), State(sd), nts)
    rec = RunRecord("2026-12-03/arknights/MAA-01-00-00", "MAA", "ark", datetime(2026, 12, 3, 9, 0, tzinfo=SERVER_TZ), datetime(2026, 12, 3, 9, 2, tzinfo=SERVER_TZ), True, [], raw={"fight_count": 0})
    r_sk = collector_maa.parse_maa_log(_write(root / "gui_skip.log", '\n'.join([
        '[2026-12-04 00:15:16.970][INF][TaskQueueViewModel] <2> Index 0, Type "StartUp", Name 开始唤醒, IsEnable true',
        '[2026-12-04 00:15:16.972][INF][TaskQueueViewModel] <2> Index 1, Type "Fight", Name 理智任务, IsEnable true',
        '[2026-12-04 00:15:16.973][INF][FightSettingsUserControlModel] <2> GetFightStage: from ["DS-2"], selected null',
        '[2026-12-04 00:15:16.974][WRN][TaskQueueViewModel] <2> 关卡计划内没有当日开放的关卡',
        '[2026-12-04 00:15:16.974][INF][TaskQueueViewModel] <2> 理智任务 任务跳过'])))
    st_s, sn_s = said(nf, r_sk, True, "DS-2"), said(nf, r_sk, None, "")
    check("zero-fight / sanity-short / GUI stage-skip",
          ((bool(m0) and "OS-4" in m0 and "0 理智" in m0, texts.plain(said(ab, {"fight_count": 0}, True, "1-7") or ""), said(nf, {}, True, "OS-4") is not None),
           [said(lg, rw, ex, st) for lg, rw, ex, st in ((nf, {"fight_count": 0}, False, "1-7"), (ab, {"annihilation": True, "fight_count": 0}, True, "OS-4"), (ab, {"sanity_spent": 72, "fight_count": 6, "stages": ["1-7"]}, True, "1-7"))],
           (handle._verify_outcome(eng, rec), rec.raw.get("maa_sanity_short"), len(nts.sent), nts.sent[0][0] if nts.sent else "", "剿灭" not in (nts.sent[0][1] if nts.sent else "")),
           (r_sk.get("maa_config_rejected", ""), r_sk.get("fight_unopen"), [outcome.fight_state(nf, r_sk, x) for x in (True, None, False)],
            rec.raw.get("fight_state"), bool(st_s) and "DS-2" in st_s and "关卡计划内没有当日开放的关卡" in st_s, bool(sn_s) and "DS-2" in sn_s,
            texts.plain((st_s or "").replace("DS-2", "1-7")), texts.plain((sn_s or "").replace("DS-2", "1-7")), said(nf, r_sk, False, "DS-2"))),
          ((True, [], True), [None, None, None], (None, {"have": 3, "cost": 6}, 1, texts.MAA_SANITY_SHORT, True),
           ("", "DS-2", ["no_open_stage", "no_open_stage", ""], "sanity_short", True, True, [], [], None)))


def _part_maa_config_unreachable_and_master():
    """Config rejected, unreachable corpus & rerun, master-only writes, unread sanity, and attempt streaks."""
    tmp, AUTOMAS = _relay_env(); HIST = tmp / "history"
    from ark_relay.core import collector, ledger as core, mastercfg, notify, texts
    from ark_relay.core.config import SERVER_TZ, RunRecord
    from ark_relay.core.ledger import State
    from ark_relay.features import collector_maa, gameupdate, handle, makeup

    # 1. Config rejected (maa-2026-10-10)
    FX, REJ = _fx("maa-2026-10-10"), "MAA 不接受这份配置（理智作战 序列化失败，关卡 YW-4），原样补跑还是一样"
    bad, good = collector_maa.parse_maa_log(FX / "MAA-05-02-18.log"), collector_maa.parse_maa_log(FX / "MAA-08-05-07.log")
    day = datetime.now(tz=SERVER_TZ).strftime("%Y-%m-%d"); H = HIST / day / "arknights"; H.mkdir(parents=True)
    for f in FX.iterdir():
        _write(H / f.name, f.read_text(encoding="utf-8").replace("2026-10-10", day)) if f.suffix == ".log" else shutil.copy(f, H / f.name)
    parsed = lambda st: collector.parse_record(H / f"{st}.json", HIST)
    r_bad, r_first, r_good = parsed("MAA-05-02-18"), parsed("MAA-05-00-01"), parsed("MAA-08-05-07")
    _, fb = core.format_failure(r_bad); rej = bad.get("maa_config_rejected") or ""
    check("config rejected parse & format_failure",
          ((bool(rej) and all(w in rej for w in ("理智作战", "序列化失败", "YW-4")), "maa_config_rejected" in good, bad.get("fight_count"), good.get("fight_count"), good.get("run_times")),
           ("fight_count" in (r_first.raw or {}), (r_bad.sanity, r_bad.raw.get("sanity_unread")), (r_good.sanity, r_good.raw.get("sanity_unread"))),
           (texts.SANITY_UNREAD in fb, "剩余理智 0" in fb, all(w in fb for w in ("不接受这份配置", "理智作战", "YW-4", "一仗都没打")), "一仗都没打" in core.format_failure(r_first)[1])),
          ((True, False, 0, 14, 14), (False, (None, True), (2, None)), (True, False, True, False)))

    dispatched = []
    with _swap(handle, _ship_evidence=lambda e, r: ""), _swap(makeup, _dispatch=lambda s: (dispatched.append(s), (True, "ok"))[1], _kill_game=lambda: None):
        plain = parsed("MAA-05-02-18"); plain.raw.pop("maa_config_rejected", None)
        w0 = makeup.maa_work_done(_mk_eng(plain, automas=AUTOMAS), plain)
        check("work_done rejected/0-fight/unread",
              (makeup.maa_work_done(_mk_eng(r_bad, automas=AUTOMAS), r_bad), "一仗都没打" in w0 and "拿不准" not in w0,
               "拿不准" in makeup.maa_work_done(_mk_eng(parsed("MAA-05-00-01"), automas=AUTOMAS), parsed("MAA-05-00-01"))), (REJ, True, True))
        for order in (("MAA-05-00-01", "MAA-05-02-18"), ("MAA-05-02-18", "MAA-05-00-01")):
            e = _mk_eng(automas=AUTOMAS)
            for st in order: e._handle(parsed(st))
            e._flush_pending(); grp = [(t, b) for t, b, a in e.notifier.sent if a]; b = grp[-1][1]
            check(f"order {order[0]}", ([t for t, _ in grp], dict(e._pending), "没补跑：" + REJ in b, "拿不准" in b, "一仗都没打" in b,
                                        texts.SANITY_UNREAD in b, "剩余理智 0" in b, "重试 2 次" in b),
                  ([texts.unresolved("明日方舟", "早班")], {}, True, False, True, True, False, True))
            if order[0] == "MAA-05-00-01":
                makeup.maybe_run(e); mk = makeup.read_marker(e.cfg.state_dir, day).get("MAA") or {}
                check("no makeup", (dispatched, mk.get("result"), "不接受这份配置" in str(mk.get("note"))), ([], makeup.GAVE_UP, True))

    # 2. Unreachable corpus & rerun & deferred update
    CORPUS = fx_dir(HERE, "gamesim") / "corpus" / "maa" / "history"
    def booked(cd: str, st: str):
        r = tmpdir(); d = r / cd / "arknights"; d.mkdir(parents=True)
        shutil.copyfile(CORPUS / cd / f"{st}.json", d / f"{st}.json")
        (d / f"{st}.log").write_bytes(gzip.decompress((CORPUS / cd / f"{st}.log.gz").read_bytes()))
        return collector.parse_record(d / f"{st}.json", r)
    c_eng = lambda: _mk_eng(maa=tmpdir(), notifier=Notes3())
    def alone(r): e = c_eng(); d = makeup.maa_work_done(e, r); e.state.append_ledger(r); return d, gameupdate.needs_rerun(e.cfg.state_dir, r.started, "MAA")
    ru, rf, rok = booked("2026-09-23", "MAA-05-00-01"), booked("2026-08-26", "MAA-11-03-30"), booked("2026-09-23", "MAA-05-03-07")
    ec, seen, bad_ag = c_eng(), 0, []
    for js in sorted(CORPUS.glob("*/*.json")):
        if js.name == "expected.json" or not js.with_suffix(".log.gz").exists(): continue
        r = booked(js.parent.name, js.stem)
        if r and not r.ok and r.script == "MAA" and r.failed_tasks:
            seen += 1
            if bool(r.raw.get("maa_unreachable")) != (makeup.maa_work_done(ec, r) == ""): bad_ag.append(r.run_id)
    check("corpus consistency",
          ((ru.script, ru.ok, ru.failed_tasks, ru.raw.get("maa_unreachable"), alone(ru)),
           (rf.ok, bool(rf.raw.get("drop_statistics") or rf.raw.get("stages")), "maa_unreachable" in rf.raw, alone(rf)[0] != "", alone(rf)[1]),
           (rok.ok, "maa_unreachable" in rok.raw), (seen >= 20, bad_ag)),
          (("MAA", False, ["MAA 未能正确登录 PRTS"], True, ("", True)), (False, True, False, True, False), (True, False), (True, [])))

    def t_round(*picks, maint=False, starts=None):
        now, e, last = datetime.now(tz=SERVER_TZ), c_eng(), None
        for i, (cd, st) in enumerate(picks):
            r = booked(cd, st); s0 = starts[i] if starts else now.replace(hour=5 + i, minute=0, second=1, microsecond=0)
            r.run_id, r.started, r.finished = f"{s0:%Y-%m-%d}/arknights/{st}", s0, s0 + timedelta(minutes=8)
            if i == len(picks) - 1 and maint: r.raw.pop("maa_unreachable", None); r.raw["maintenance"] = "05:00-10:00"
            e.state.append_ledger(r); last = r
        return e.cfg.state_dir, e, last

    A, B, OK = ("2026-08-26", "MAA-05-16-47"), ("2026-09-23", "MAA-05-00-01"), ("2026-09-23", "MAA-05-03-07")
    a, t0 = booked(*A), datetime.now(tz=SERVER_TZ).replace(hour=0, minute=0, second=0, microsecond=0)
    sd_ab, e_ab, b_ab = t_round(A, B); sd_m, _, b_m = t_round(A, B, maint=True)
    sd_mid, _, b_mid = t_round(A, B, starts=[t0 - timedelta(minutes=10), t0 + timedelta(minutes=5)])
    sd_b, _, b_b = t_round(B); sd_aob, e_aob, b_aob = t_round(A, OK, B); sd_bm, _, b_bm = t_round(B, maint=True)
    m_res = []
    for keep_fc in (True, False):
        sd0, b0 = tmpdir(), booked(*B); b0.run_id = f"{day}/arknights/MAA-05-00-01"
        b0.started = b0.finished = datetime.now(tz=SERVER_TZ).replace(hour=5, minute=0, second=1, microsecond=0)
        b0.failed_tasks = ["MAA 在完成任务前中止"]; b0.raw.pop("maa_unreachable", None); b0.raw.pop("in_game", None); b0.raw["maintenance"] = "05:00-10:00"
        if not keep_fc: b0.raw.pop("fight_count", None)
        State(sd0).append_ledger(b0); m_res.append(gameupdate.needs_rerun(sd0, b0.started, "MAA"))
    check("multi-attempt rounds & maintenance",
          ((a.ok, bool(a.raw.get("medicine_used")), "maa_unreachable" in a.raw),
           (b_ab.raw.get("maa_unreachable"), makeup.maa_work_done(e_ab, b_ab) != "", gameupdate.needs_rerun(sd_ab, b_ab.started, "MAA")),
           gameupdate.needs_rerun(sd_m, b_m.started, "MAA"), gameupdate.needs_rerun(sd_mid, b_mid.started, "MAA"),
           gameupdate.needs_rerun(sd_b, b_b.started, "MAA"), (gameupdate.needs_rerun(sd_aob, b_aob.started, "MAA"), makeup.maa_work_done(e_aob, b_aob)),
           gameupdate.needs_rerun(sd_bm, b_bm.started, "MAA"), m_res),
          ((False, True, False), (True, True, False), False, False, True, (True, ""), True, [True, False]))

    for maint in (False, True):
        sd, e, b = t_round(A, B, maint=maint); nts_, rr_, pr_, snt_ = [], [], [], []
        gameupdate._rerun_script(types.SimpleNamespace(state_dir=sd), b.started, lambda s: snt_.append(s) or (True, "ok"), "MAA", rr_, pr_, nts_)
        why = makeup.maa_round_work_done(State(sd).read_ledger, e.state.read_ledger(f"{b.started:%Y-%m-%d}")[-1], downtime=maint)
        check(f"_rerun_script skip maint={maint}",
              (snt_, rr_, pr_, nts_, [texts.plain(n) for n in nts_], "这一轮已经开始干活" in why and "吃过理智药" in why and "拿不准" not in why),
              ([], [], [], [f"MAA：客户端更新好了，这一轮不再整轮补跑：{why}"], [[]], True))
    nts_, rr_, snt_ = [], [], []
    gameupdate._rerun_script(types.SimpleNamespace(state_dir=sd_b), b_b.started, lambda s: snt_.append(s) or (True, "ok"), "MAA", rr_, [], nts_)
    check("_rerun_script B alone", (snt_, rr_, nts_), (["MAA"], ["MAA"], []))

    def run_def(e, fn):
        with _swap(gameupdate, pending=lambda sd: {"明日方舟": "今天官方维护"}, run_deferred=fn):
            e._maybe_deferred_update()
            if (t := getattr(e, "_gu_thread", None)) is not None: t.join(10)
    run_def(e_ab, lambda cfg, now=None, dispatch=None, **k: ((o := []), gameupdate._rerun_script(cfg, now, lambda s: (True, "ok"), "MAA", [], [], o), (o, [], []))[2])
    now = datetime.now(tz=SERVER_TZ); rm = booked(*B); rm.run_id = f"{day}/arknights/MAA-05-00-01"; rm.started = rm.finished = now.replace(hour=0, minute=0, second=1); ed, ran = c_eng(), []; ed.state.append_ledger(rm)
    for res, ex in ((makeup.DISPATCHED, {}), (makeup.OK, {"record": rm.run_id})):
        makeup._write_marker(ed.cfg.state_dir, day, {"MAA": dict({"result": res, "dispatched_at": now.isoformat(), "run_id": rm.run_id, "tries": 1}, **ex)})
        run_def(ed, lambda cfg, now=None, dispatch=None, **k: (ran.append(gameupdate.needs_rerun(ed.cfg.state_dir, now, "MAA")), ([], [], []))[1])
        if res == makeup.DISPATCHED: check("in-flight holds update", (ran, [x for x in ed.notifier.sent if x[2]]), ([], []))
    DOC = {"Current": "Default", "Configurations": {"Default": {"TaskQueue": [{"Type": "StartUp"}, {"Type": "Infrast", "UsesOfDrones": "Money"}]}}}
    dr = lambda f: mastercfg._maa_infrast(json.loads(f.read_text(encoding="utf-8")))["UsesOfDrones"]
    def wm(mdoc=DOC):
        r = tmpdir(); am, maa = r / "AUTO-MAS", r / "MAA"; write_mas_yaml(am, scripts=[mas_script("abc123", "MaaConfig", {"Info": {"Name": "MAA", "Path": str(maa)}})])
        mf = am / "data" / "abc123" / "Default" / "ConfigFile" / "gui.new.json"; mf.parent.mkdir(parents=True)
        if mdoc is not None: mf.write_text(mdoc if isinstance(mdoc, str) else json.dumps(mdoc), encoding="utf-8")
        return (*mastercfg.write_maa(am, "Infrast/UsesOfDrones", "PureGold"), mf, _write(maa / "config" / "gui.new.json", json.dumps(DOC)))
    ok1, _, mf1, own1 = wm(); ok2, msg2, _, own2 = wm(None); ok4, _, mf4, _ = wm("{broken")
    g_aw = mastercfg._write_maa_copies.__globals__; real_aw = g_aw["atomic_write_text"]; g_aw["atomic_write_text"] = lambda p, t: (_ for _ in ()).throw(PermissionError("locked"))
    try: ok5, msg5, mf5, _ = wm()
    finally: g_aw["atomic_write_text"] = real_aw
    D_u = _fx("refresh-unread-1009"); out_u = collector.refresh_raw(json.loads((D_u / "ledger.jsonl").read_text(encoding="utf-8")), D_u)
    rrs = [json.loads(ln) for ln in _fx("ledger-2026-10-10-maa.jsonl").read_text(encoding="utf-8").splitlines()]
    ef = dict(rrs[4], ok=False, failed_tasks=["MAA 在完成任务前中止"]); ag = dict(ef, run_id="2026-10-10/arknights/MAA-18-10-00", started="2026-10-10T22:10:00+08:00", finished="2026-10-10T22:11:00+08:00"); hl = dict(rrs[2], run_id="2026-10-10/arknights/MAA-05-10-00", ok=True, failed_tasks=[], started="2026-10-10T09:10:00+08:00", finished="2026-10-10T09:30:00+08:00")
    with tempfile.TemporaryDirectory() as td:
        streaks = [handle._attempts(types.SimpleNamespace(cfg=types.SimpleNamespace(automas_dir=None, state_dir=td), state=types.SimpleNamespace(read_ledger=lambda d, rs=rs: rs)),
                   RunRecord(r0["run_id"], r0["script"], r0["user"], datetime.fromisoformat(r0["started"]), datetime.fromisoformat(r0["finished"]), r0["ok"], list(r0["failed_tasks"]), dict(r0["raw"]), transitional=r0["transitional"]), "2026-10-10")
                   for rs, r0 in ((rrs, rrs[2]), (rrs[:4] + [ef], ef), (rrs + [ag], ag), (rrs, rrs[0]), (rrs[:3] + [hl] + rrs[3:], rrs[0]))]
    check("deferred / write_maa / refresh_raw / streaks",
          (([notify.route_of(t, alert=al) for t, bd, al in e_ab.notifier.sent if "不再整轮补跑" in bd], notify._ORDERS["info"], len(ran)),
           ((ok1, dr(mf1), dr(own1)), (ok2, "母本" in msg2, dr(own2)), wm({"Current": "Default", "Configurations": {"Default": {"TaskQueue": []}}})[0], (ok4, mf4.read_text(encoding="utf-8")), (ok5, "写的时候出错" in msg5, dr(mf5))),
           (out_u.get("sanity"), out_u["raw"].get("sanity"), out_u["raw"].get("sanity_unread")), streaks),
          ((["info"], ("Server酱",), 1), ((True, "PureGold", "Money"), (False, True, "Money"), False, (False, "{broken"), (False, True, "Money")), (None, None, True), [3, 1, 1, 3, 4]))


def _part_maa_start_watchdog():
    """Hung Arknights start watchdog (#137): timer, download progress, blind guards, rotations, and no forged marks."""
    from ark_relay.core import texts
    from ark_relay.core.notify import route_of
    from ark_relay.core.statestore import StateStore
    from ark_relay.features import maa_start_watchdog as W
    TMP, T0, PID, KILLED = tmpdir(), datetime(2026, 11, 5, 9, 3, 23), 16328, texts.MAA_START_STUCK_KILLED
    plus = lambda m=0, s=0: T0 + timedelta(minutes=m, seconds=s)
    ln = lambda at, rest, pid=PID: f"[{at:%Y-%m-%d %H:%M:%S}.760][INF][Px{pid}][Tx43461] {rest}\n"
    ch = lambda k, n="StartUp": f'Assistant::append_callback | {k} {{"taskchain":"{n}","taskid":1,"uuid":"d912769d7cb0ae0a"}}'
    sub = lambda task, n=1, name="StartUp", kind="SubTaskStart": (
        f'Assistant::append_callback | {kind} {{"class":"asst::ProcessTask","details":{{"action":"ClickSelf","algorithm":"MatchTemplate","exec_times":{n},"max_times":2147483647,'
        f'"result":{{"rect":[611,652,58,58],"score":0.808239,"template":"GameStart.png"}},"task":"{task}"}},"pre_task":"StartUpBegin","subtask":"ProcessTask","taskchain":"{name}","taskid":0,"uuid":"d912769d7cb0ae0a"}}')
    CUR = '{"class":"asst::ProcessTask","cur_task":"StartUp@GameStart","details":{"cur_retry":0,"retry_times":50}}'
    ban = lambda at, pid=PID: "".join(ln(at, b, pid) for b in ("-----------------------------", "MaaCore Process Start", "Version v6.21.4"))

    class World:
        def __init__(self, nm, state=False):
            self.dir, self.clock = TMP / nm, T0
            self.log = _write(self.dir / "debug" / "asst.log", "")
            self.snap, self.procs = _snap_of([("MAA", "ark", "运行"), ("MaaEnd", "ef", "等待")]), [("System", 4), ("MAA.exe", PID), ("dnplayer.exe", 9000)]
            self.kills, self.sent, self.kill_result = [], [], (True, "")
            self.dog = W.Watchdog(self, self.dir, now=lambda: self.clock, snapshot=lambda: self.snap, processes=lambda: self.procs,
                                  kill=lambda p, im: (self.kills.append((p, im)), self.kill_result)[1], active=True, emu_io=None)
            if state: self.dog.state_dir = self.dir / "state"; self.dog.state_dir.mkdir()
        def send(self, t, b, alert=False, **_kw): self.sent.append((t, b, alert)); return []
        def write(self, txt):
            with self.log.open("ab") as fh: fh.write(txt.encode("utf-8"))
        def at(self, t): self.clock = t; return self.dog.tick()
        def closed_at(self, t): return self.at(t), self.dog.start

    def hang_until(w, end, start=T0, pid=PID, every=4.4):
        buf = [ln(start, ch("TaskChainStart"), pid), ln(start + timedelta(seconds=3), sub("StartUpBegin"), pid), ln(start + timedelta(seconds=22), sub("GameStartCheckResourceOCR"), pid)]
        t, n = start + timedelta(seconds=29), 0
        while t <= end:
            n += 1; buf.append(ln(t, sub("GameStart", n), pid) + ln(t + timedelta(seconds=3), sub("GameStart", n, kind="SubTaskCompleted"), pid) + ln(t + timedelta(seconds=4), CUR, pid))
            t += timedelta(seconds=every)
        w.write("".join(buf)); return n
    hung = lambda nm, m=10, **k: ((w := World(nm, **k)), hang_until(w, plus(m)), w)[2]

    w, chk = World("hang"), plus(0, 22); prs = hang_until(w, chk + timedelta(seconds=299))
    r459 = (w.at(chk + timedelta(seconds=299)), list(w.kills))
    w.write(ln(chk + timedelta(seconds=299.5), sub("GameStart", prs + 1))); prs += 1
    r500 = (w.at(chk + timedelta(seconds=300)), list(w.kills), [(t, a) for t, _, a in w.sent])
    b = w.sent[0][1]
    check("11-05 hang 4:59/5:00/body/no-dup",
          (r459, r500, all(s in b for s in ("MAA 09:03 开始开明日方舟，5 分钟了还没进到游戏里", f"「开始唤醒」点了 {prs} 次画面都没变", "最近 5 分钟没在下载更新，也没在校验资源")),
           w.at(chk + timedelta(seconds=400)), len(w.kills), len(w.sent)),
          ((None, []), (KILLED, [(PID, "MAA.exe")], [(KILLED, True)]), True, None, 1, 1))

    wn = World("normal"); wn.write(ln(T0, ch("TaskChainStart")) + ln(plus(0, 29), sub("GameStart")) + ln(plus(0, 66), ch("TaskChainCompleted")) + ln(plus(0, 67), ch("TaskChainStart", "Fight")))
    wd = World("download"); wd.write(ln(T0, ch("TaskChainStart")) + "".join(ln(plus(0, s), sub("GameStartUpdateOCR")) for s in range(30, 1200, 6)))
    dl_ok = (wd.at(plus(20)), wd.dog.start.progress > plus(19)); wd.write(ln(plus(20, 10), sub("GameStart")))
    check("normal & download", (wn.closed_at(plus(30)), dl_ok, wd.at(plus(24)), wd.at(plus(25)), "25 分钟了还没进到游戏里" in wd.sent[0][1]),
          ((None, None), (None, True), None, KILLED, True))

    for i, (attr, val) in enumerate((("snap", None), ("snap", _snap_of([("MAA", "ark", "完成")])), ("procs", None), ("procs", [("MAA.exe", 19236)]), ("procs", [("svchost.exe", PID)]))):
        wb = hung(f"blind-{i}"); setattr(wb, attr, val); check(f"blind #{i}", (wb.at(plus(10)), wb.kills, wb.sent), (None, [], []))

    wg = hung("gone"); wg.procs = [("System", 4)]; wg.at(plus(10))
    wr = hung("retry"); wr.write(ban(plus(10, 5), 19236)); rc1 = wr.closed_at(plus(11))
    wr.procs = [("MAA.exe", 19236)]; hang_until(wr, plus(17), start=plus(11), pid=19236)
    ws = hung("same"); ws.write(ban(plus(10, 5)))
    woc = World("other-chain"); woc.write(ln(T0, ch("TaskChainStart")) + ln(plus(0, 40), sub("GameStart", name="Fight")) + ln(plus(0, 41), ch("TaskChainCompleted", "Fight"))); woc.at(plus(1))
    wp = World("partial"); whole = ln(T0, ch("TaskChainStart")); wp.write(whole[:40]); p1 = wp.closed_at(plus(0, 1))[1]; wp.write(whole[40:]); wp.at(plus(0, 2))
    wrot = World("rot"); hang_until(wrot, plus(2)); wrot.at(plus(2)); wrot.log.write_bytes((ban(plus(3, 1), 19236) + ln(plus(4), ch("TaskChainStart"), 19236)).encode()); wrot.at(plus(4, 10))
    wmw = World("midway"); fl = ln(T0 - timedelta(hours=1), "x" * 300); wmw.write(fl * (W.BACKLOG_BYTES // len(fl) + 50)); hang_until(wmw, plus(6))
    wo = World("old"); wo.write(ln(T0 - timedelta(hours=12), ch("TaskChainStart"), 777))
    woff = World("off"); woff.dog.active = False; hang_until(woff, plus(10))
    check("lifecycle/banner/partial/rot/midway/off",
          (wg.dog.start, rc1, (wr.at(plus(11, 321)), wr.at(plus(11, 322)), wr.kills), ws.closed_at(plus(11)),
           [((w_ := hung("cl-" + k)), w_.write(ln(plus(10, 1), ch(k))), w_.closed_at(plus(11)))[2] for k in ("TaskChainError", "TaskChainStopped")],
           (woc.dog.start.presses, woc.dog.start.at), (p1, wp.dog.start.at), (wrot.dog.start.pid, wrot.dog.start.at),
           wmw.at(plus(6)), (wo.at(T0), wo.kills), (woff.at(plus(10)), woff.kills)),
          (None, (None, None), (None, KILLED, [(19236, "MAA.exe")]), (None, None), [(None, None), (None, None)],
           (0, T0), (None, T0), (19236, plus(4)), KILLED, (None, []), (None, [])))

    wkf = World("kill-fails"); wkf.kill_result = (False, "退出码 128"); hang_until(wkf, plus(6))
    wmk = hung("mark", 6, state=True); wmk.at(plus(6)); st_m = StateStore(wmk.dog.state_dir)
    wmf = World("mark-fail", state=True); wmf.kill_result = (False, "退出码 128"); hang_until(wmf, plus(6)); wmf.at(plus(6))
    wb1 = World("rot-bak"); wb1.write(ln(T0, ch("TaskChainStart")) + ln(plus(0, 30), sub("StartUpBegin"))); wb1.at(plus(0, 31))
    wb1.write(ln(plus(0, 60), ch("TaskChainCompleted"))); wb1.log.rename(wb1.log.with_name("asst.bak.log")); wb1.log.write_bytes(ln(plus(0, 70), sub("FightBegin", name="Fight")).encode())
    wb2 = World("rot-lost"); wb2.write(ln(T0, ch("TaskChainStart")) + ln(plus(0, 30), sub("StartUpBegin"))); wb2.at(plus(0, 31)); wb2.log.write_bytes(ln(plus(0, 70), ch("TaskChainStart", "Fight")).encode())
    wb3 = World("other-pid"); wb3.write(ln(T0, ch("TaskChainStart")) + ln(plus(0, 5), ch("TaskChainStart", "Fight"), pid=999)); wb3.at(plus(0, 6))
    # 结束卡住的 MAA 后不再写伪造的「超时|MAA|…」告警键：AUTO-MAS 重试自己会写「尝试次数」那一行，runwatch 从那一行重新算
    check("kill-fail / no forged marks / B-05 rotations",
          ((wkf.at(plus(6)), "结束 MAA 没成功（退出码 128）" in wkf.sent[0][1], wkf.at(plus(7)), len(wkf.sent)),
           [route_of(t, alert=True) for t in (KILLED, texts.MAA_START_STUCK_KILL_FAILED)],
           [texts.plain(texts.maa_start_stuck_body(*a)) for a in (("09:03", 5, 69, True, "", 5), ("09:03", 25, 0, True, "", 5), ("09:03", 5, 69, False, "结束命令 30 秒没返回", 5))],
           st_m.get("marks", "alerted:2026-11-05"),
           StateStore(wmf.dog.state_dir).get("marks", "alerted:2026-11-05"),
           wb1.closed_at(plus(0, 75))[1], (wb2.closed_at(plus(0, 75))[1], wb2.at(plus(10)), wb2.kills), wb3.dog.start and wb3.dog.start.pid),
          ((texts.MAA_START_STUCK_KILL_FAILED, True, None, 1), ["group", "group"], [[], [], []],
           None, None, None, (None, None, []), PID))


def _part_collector_and_episodes():
    """Collector scan/skip/transitional/db-order/oserror, episodes, and gathering route-node failures."""
    from ark_relay.core import collector, ledger as core, texts
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features import collect_retry as cr, maaend_watchdog as collect_watch, collector_maaend as cm, handle as pushes, maintenance as efstatus, makeup

    # 1. scan skips seen + transitional + DB tie-break/stat-error/corrupt-JSON/malformed-sanity
    db_row = lambda rid, iso, ts, u="arknights", sc="MAA", data="{}": (rid, iso, ts, iso[:10], u, sc, "ok", "Success!", data, f"{iso[:10]}/{rid}/0.log", "", "[]")
    rs = _history_db(tmpdir(), [db_row("id-old", "2026-08-25T05:00:00+04:00", 1787619600.0), db_row("id-new", "2026-09-07T05:00:00+04:00", 1788742800.0)])
    for d, i in (("2026-08-25", "id-old"), ("2026-09-07", "id-new")): _write(rs / d / i / "0.log", "x\n")
    calls, opdb = [], collector.parse_db_record
    with _swap(collector, parse_db_record=lambda row, r, *a, **k: calls.append(row[0]) or opdb(row, r, *a, **k)):
        os_ = collector.scan(rs, {"2026-08-25/arknights/MAA-05-00-00"})
    tr = tmpdir(); p_tr = lambda st, res: collector.parse_record(_write(tr / "2026-08-28" / "wuwa" / f"{st}.json", json.dumps({"general_result": res}, ensure_ascii=False)), tr)
    r1, r2, r3 = p_tr("OK-WW-05-32-24", "游戏更新成功，即将重启任务"), p_tr("OK-WW-05-40-00", "OK-WW 流程产生错误，请检查游戏状态"), p_tr("OK-WW-05-50-00", "Success!")
    pl = collector.record_to_payload(r1)
    check("scan skip & transitional",
          (([r.run_id for r in os_], len(calls)), (r1.ok, r1.transitional, r1.failed_tasks), (r2.ok, r2.transitional, bool(r2.failed_tasks)),
           (r3.ok, r3.transitional), (pl.get("transitional"), pl.get("log_tail"), collector.payload_to_record(pl).transitional,
                                      collector.payload_to_record({k: v for k, v in pl.items() if k != "transitional"}).transitional)),
          ((["2026-09-07/arknights/MAA-05-00-00"], 1), (False, True, ["游戏更新成功，即将重启任务"]), (False, False, True), (True, False), (True, "", True, False)))

    ts, iso, lo, hi = 1793149260.5, "2026-10-28T05:01:00.500000+04:00", "0000aaaa-1111-2222-3333-444455556666", "ffffbbbb-1111-2222-3333-444455556666"
    ra = tmpdir() / "db_o"; ha = _history_db(ra, [db_row(hi, iso, ts), db_row(lo, iso, ts)])
    for i in (lo, hi): _write(ha / "2026-10-28" / i / "0.log", "[2026-10-28 09:01:00.000] 开始任务\n[2026-10-28 09:05:00.000] 任务完成\n")
    ids_a = [r.run_id for r in collector.scan(ha, set())]
    _history_db(ra, [db_row(lo, iso, ts), db_row(hi, iso, ts)])
    dbf, real_st = ra / "data" / "history.db", Path.stat
    deny = lambda p, why: (lambda s, *a, **k: (_ for _ in ()).throw(PermissionError(13, why)) if s == p else real_st(s, *a, **k))
    saved_st = collector._db_fail_streak[0]; collector._db_fail_streak[0] = 0
    with _cap_log(collector.log) as w_db, _swap(Path, stat=deny(dbf, "locked")):
        lk = [collector._db_rows(ha) for _ in range(4)]; now = datetime(2026, 11, 26, 10, 0, tzinfo=SERVER_TZ)
        st_lk = (collector._db_fail_streak[0], collector.next_moment(now), len([r for r in w_db.records if "历史记录库读不了" in r.getMessage()]))
    er = tmpdir() / "no_db" / "history"; er.mkdir(parents=True)
    ul = (len(collector._db_rows(ha)), collector._db_fail_streak[0], collector._db_rows(er), collector._db_fail_streak[0])
    collector._db_fail_streak[0] = saved_st
    hr = tmpdir() / "hb"; dd = hr / "2026-11-26" / "arknights"; dd.mkdir(parents=True)
    bj, gj = dd / "MAA-05-00-01.json", _write(dd / "MAA-05-05-00.json", json.dumps({"maa_result": "Success!"}))
    bj.write_bytes(b'{"maa_result": "\xe4\xb8'); _write(dd / "MAA-05-05-00.log", "[2026-11-26 09:05:00.000] 开始\n[2026-11-26 09:10:00.000] 完成\n")
    for f in (bj, gj): os.utime(f, (time.time() - 600,) * 2)
    nlj = _write(dd / "MAA-05-06-00.json", json.dumps({"maa_result": "Success!"}))
    with _swap(Path, stat=deny(nlj, "stat")): rnl = collector.parse_record(nlj, hr)
    hb = _history_db(tmpdir() / "db_m", [db_row("11112222-3333-4444-5555-666677778888", "2026-10-28T06:00:00+04:00", 1793152800.0, "endfield", "MaaEnd", json.dumps({"sanity": {"kind": "snapshot", "value": "x"}}))])
    _write(hb / "2026-10-28" / "11112222-3333-4444-5555-666677778888" / "0.log", "[2026-10-28 10:00:00.000] 开始\n[2026-10-28 10:01:00.000] 结束\n")
    check("db tie-break / lock / corrupt JSON / malformed sanity",
          (([r[0] for r in collector._db_rows(ha)], ids_a, collector.scan(ha, set(ids_a))), (lk, st_lk, ul),
           (collector.parse_record(bj, hr), collector.parse_record(gj, hr).run_id, rnl.run_id, rnl.finished == rnl.started),
           [(r.run_id, r.ok) for r in collector.scan(hb, set())]),
          (([lo, hi], ["2026-10-28/arknights/MAA-05-01-00", f"2026-10-28/arknights/MAA-05-01-00-{hi[:8]}"], []),
           ([[], [], [], []], (4, (now + timedelta(seconds=45), "重读 AUTO-MAS 的 history.db"), 1), (2, 0, [], 0)),
           (None, "2026-11-26/arknights/MAA-05-05-00", "2026-11-26/arknights/MAA-05-06-00", True), [("2026-10-28/endfield/MaaEnd-06-00-00", True)]))

    # 2. Episodes (09-02)
    def mlog(gap=20, done=None, n=4, close="⛔ 结束进程", close_ok=False):
        t, out = datetime(2026, 9, 2, 9, 56, 23), []
        for i, nm in enumerate(["🎁赠送干员礼物", "🔧装备制造", "🤝拜访好友", "🎁基建任务", "🛍️信用点购物"][:n]):
            out.append(f"[{t:%Y-%m-%d %H:%M:%S}.249] 任务开始: {nm}"); t += timedelta(seconds=gap)
            out.append(f"[{t:%Y-%m-%d %H:%M:%S}.717] 任务{'完成' if done == i else '失败'}: {nm}")
        return "\n".join(out + [f"[{t:%Y-%m-%d %H:%M:%S}.145] 任务开始: {close}", f"[{t:%Y-%m-%d %H:%M:%S}.595] 任务{'完成' if close_ok else '失败'}: {close}"])
    ru = collector.parse_maaend_log(_write(tmpdir() / "MaaEnd-09-56-23.log", mlog()))
    ent = lambda rid, sc, h, m, d, ok, tr=False, rw=None, fl=None: {"run_id": rid, "script": sc, "user": "u", "ok": ok,
        "started": (s := datetime(2026, 9, 2, h, m, tzinfo=SERVER_TZ)).isoformat(), "finished": (s + timedelta(minutes=d)).isoformat(),
        "duration_known": True, "transitional": tr, "failed_tasks": fl or ([] if ok else ["x"]), "raw": rw or {}}
    unr = {"maaend_unreachable": True}
    tdy = [ent("maa", "MAA", 9, 0, 17, True), ent("ww1", "OK-WW", 9, 18, 1, False, True), ent("ww2", "OK-WW", 9, 20, 7, False, fl=["OK-WW 流程产生错误，请检查游戏状态"]),
           ent("ww3", "OK-WW", 9, 28, 13, True), ent("ef1", "MaaEnd", 9, 42, 6, False, rw=unr), ent("ef2", "MaaEnd", 9, 49, 6, False, rw=unr), ent("ef3", "MaaEnd", 9, 56, 5, False, rw=unr)]
    k, (t0, b0) = core.episode_kinds(tdy), core.format_daily("2026-09-02", tdy)
    dlgs = []
    for chg, fls in (("anticheat", ["AntiCheatExpert\\pld.dat"]), ("none", []), ("patch", ["Content\\Paks\\pakchunk0.pak"]), ("unknown", [])):
        tc = []; _, ba = core.format_daily("2026-09-12", [ent("w1", "OK-WW", 9, 20, 1, False, True, {"okww_restart_dialog": True, "okww_client_change": chg, "okww_client_files": fls}), ent("w2", "OK-WW", 9, 22, 15, True)], tech=tc)
        dlgs.append((all(f in " ".join(tc) for f in fls), any(f in ba for f in fls), all(w not in ba for w in ("不算失败", "没查到", "多半"))))
    soft = [ent("m", "MAA", 9, 0, 17, True), ent("s", "MaaEnd", 9, 28, 50, False, fl=["应急理智加强剂", "自动采集"], rw={"maaend_collect_done": 13, "maaend_collect_total": 15, "maaend_collect_failed": ["路线15：红矛叶", "路线16：协议纹石"]})]
    ts_l = []; t_s, b_s = core.format_daily("2026-09-03", soft, tech=ts_l)
    md, rf = [ent("u", "MAA", 9, 0, 17, False, fl=["开始唤醒"], rw={"maintenance_day": True})], [ent("a", "OK-WW", 9, 18, 7, False), ent("b", "OK-WW", 9, 28, 13, True)]
    bul = json.loads(_fx("ef_bulletin_2026-09-02.json").read_text(encoding="utf-8"))
    check("episodes & daily & bulletin",
          ([collector.maaend_unreachable(mlog(**kw)) for kw in ({}, {"done": 1}, {"gap": 300}, {"n": 2}, {"close": "❌关闭游戏（PC）", "close_ok": True})], (ru.get("maaend_unreachable_shape"), "maaend_unreachable" in ru),
           [k.get(x) for x in ("ww1", "ww2", "ww3", "ef1", "ef2", "ef3")], t0, "维护日跳过，其余全绿 ✅" in core.format_daily("2026-09-02", [x for x in tdy if x["run_id"] != "ww2"])[0],
           ("❌" in b0, b0.count("↪️ 鸣潮"), b0.count("⏸ 终末地"), "不算失败" in b0, "维护" in b0), dlgs,
           (core.episode_kinds(soft).get("s"), t_s, all(w not in b_s for w in ("❌", "失败于", "没走通", "不算失败", "上游问题")), any("路线15：红矛叶" in x for x in ts_l)),
           (core.episode_kinds(md), core.format_daily("2026-09-03", md)[0], core.episode_kinds(rf), core.episode_kinds([ent("a", "OK-WW", 9, 18, 1, False, True), ent("b", "OK-WW", 9, 20, 7, False)])),
           (efstatus.update_hint(datetime(2026, 9, 2, 10, 30, tzinfo=SERVER_TZ), fetch=lambda: bul), efstatus.update_hint(datetime(2026, 9, 3, 10, 30, tzinfo=SERVER_TZ), fetch=lambda: bul), efstatus.update_hint(fetch=lambda: (_ for _ in ()).throw(OSError())))),
          ([True, False, False, False, True], (True, False), ["update", None, None, "maintenance", "maintenance", "maintenance"], "📋 09-02 · 今日日报", True, (False, 0, 3, False, True), [(True, False, True)] * 4,
           (None, "📋 09-03 · 今日日报", True, True), ({}, "📋 09-03 · 今日日报", {}, {}), ("官方公告：今天 09:00 「雪凇幽梦」版本更新", "", "")))

    # 3. Gathering route node failed (11-05)
    cln = lambda t, nd: f"[2026-11-05 {t}.737] 2026-11-05T{t}+08:00 ERR github.com/MaaXYZ/MaaEnd/agent/go-service/common/failurecollector/action.go:60 > FailureCollector subtask failed task={nd}"
    GLOG = "\n".join(["[2026-11-05 11:39:04.400] 任务开始: 🧺自动采集", "[2026-11-05 11:39:40.100] 采集纯晶多齿叶", "[2026-11-05 11:41:30.200] 采集轻黯石",
                      "[2026-11-05 11:43:08.300] 采集轻红柱状菌", cln("11:43:56", "AutoCollectValleyIVPinkBolete1Start"), "[2026-11-05 11:43:56.884] 采集中黯石",
                      cln("11:50:06", "AutoCollectValleyIVAuronyx1Start"), "[2026-11-05 11:53:34.367] 采集协议纹石（路线2）", cln("11:53:54", "AutoCollectWulingProtocolith2Start"),
                      "[2026-11-05 11:54:57.226] 任务失败: 🧺自动采集", "[2026-11-05 11:54:57.394] 任务开始: 📅日常奖励领取"]) + "\n"
    IDS, NAMES = ["AutoCollectValleyIVPinkBolete1", "AutoCollectValleyIVAuronyx1", "AutoCollectWulingProtocolith2"], ["采集轻红柱状菌", "采集中黯石", "采集协议纹石（路线2）"]
    CH, KA, gd = "AutoCollectValleyIVChrysodendra1", "AutoCollectValleyIVKalkonyx1", tmpdir()
    me = gd / "maaend"; (me / "locales" / "interface").mkdir(parents=True)
    (me / "locales" / "interface" / "zh_cn.json").write_bytes(_fx("maaend-2026-10-29", "locales", "interface", "zh_cn.json").read_bytes())
    gp, pp = _write(gd / "0.log", GLOG), _write(gd / "1.log", "\n".join(ln for ln in GLOG.splitlines() if "FailureCollector" not in ln) + "\n")
    go, go1 = cm.parse_maaend_log(gp, me), cm.parse_maaend_log(pp, me)
    zh = cr._locale(me); lbls, by_l = cr.failed_labels_from_locale(zh), cr.route_ids_by_label(zh)
    wl = GLOG.replace("[2026-11-05 11:41:30.200] 采集轻黯石", "[2026-11-05 11:41:30.200] 采集轻黯石\n[2026-11-05 11:42:00.000] 轻黯石采集失败")
    sm = "[2026-11-05 11:00:00.000] 采集轻黯石\n[2026-11-05 11:05:00.000] 采集纯晶多齿叶\n[2026-11-05 11:06:00.000] 轻黯石采集失败\n[2026-11-05 11:06:01.000] 任务失败: 🧺自动采集\n"
    hist = gd / "history"; _write(hist / "r1.log", "\n".join(GLOG.splitlines()[:3] + ["[2026-11-05 10:50:00.000] 采集轻红柱状菌", "[2026-11-05 11:00:00.000] 任务完成: 🧺自动采集"])); _write(hist / "r2.log", GLOG)
    N = "[INF][Px1][Tx1][EventDispatcher.cpp][L1][MaaNS::EventDispatcher::notify] !!!OnEventNotify!!! [handle=true] "
    FW = "\n".join([f'[2026-11-05 13:01:10.100]{N}[msg=Node.Action.Starting] [details={{"action_id":1,"name":"{CH}End","task_id":2}}]',
                    f'[2026-11-05 13:02:20.702]{N}[msg=Node.PipelineNode.Failed] [details={{"focus":null,"name":"{IDS[2]}Goto","node_id":3}}]',
                    f'[2026-11-05 13:03:00.000]{N}[msg=Node.PipelineNode.Failed] [details={{"focus":null,"name":"AutoCollectAfterStashBackpack","node_id":4}}]'])
    wtc = lambda ln: ((m := collect_watch._ROUTE_FAILED.search(ln)) and (m.group(1) or m.group(2)))
    rh_ = _fx("maaend-2026-11-05", "history-MaaEnd-07-24-54-gathering.log").read_text(encoding="utf-8"); ro_ = cm.parse_maaend_log(_write(tmpdir() / "0.log", rh_), None)
    rfw = _fx("maaend-2026-11-05", "maafw-route-node-failed.log").read_text(encoding="utf-8")
    mkr = lambda rid, st, res, **kw: dict({"script": "MaaEnd", "user": "endfield", "run_id": rid, "started": st, "ok": False, "raw": {"maaend_result": res}}, **kw)
    ROWS = [mkr("MaaEnd-06-22-52", "2026-11-05T10:24:37+08:00", "MaaEnd 部分任务执行失败: 🧺自动采集"),
            mkr("MaaEnd-07-24-54", "2026-11-05T11:26:30+08:00", "MaaEnd 部分任务执行失败: 🧺自动采集、📅日常奖励领取"),
            mkr("MaaEnd-08-01-16", "2026-11-05T12:02:51+08:00", "运行超过 120 分钟，已终止")]
    only = lambda rs, h=ROWS[2]: makeup.maaend_round_only_gathering(lambda d: list(rs), h)
    why = only(ROWS); phr = pushes._gave_up_phrase("不补跑：" + texts.makeup_only_gathering("10:24"))
    tu, hu = pushes._unresolved_title_head("终末地", "早班", phr, "自动采集", "https://example.test/x")
    check("11-05 gathering routes / fw / only-gathering",
          ((cm.collector_failed_routes(GLOG), cm.route_items(me).get(IDS[0]), (go.get("maaend_collect_failed"), go.get("maaend_collect_done"), go.get("maaend_collect_total"), go.get("maaend_collect_failed_ids")),
            cm.parse_maaend_log(gp, None).get("maaend_collect_failed"), (go1.get("maaend_collect_failed"), go1.get("maaend_collect_done"), go1.get("maaend_collect_total"))),
           (cr.failed_routes(GLOG, lbls), cr.failed_routes(wl, lbls)[:2], cr.walked_routes(GLOG, by_l, lbls), cr.walked_routes("\n".join(GLOG.splitlines()[:3]) + "\n", by_l),
            cr.walked_routes(sm, by_l, lbls), cr.walked_today([{"script": "MaaEnd", "run_id": "r1"}, {"script": "MaaEnd", "run_id": "r2"}], hist, by_l, None, zh), cr.route_label(IDS[0], zh), cr.route_label(IDS[2], zh)),
           (len(cm.collector_failed_routes(rh_)), ro_.get("maaend_collect_done"), ro_.get("maaend_collect_total"), (ro_.get("maaend_collect_failed") or [""])[0],
            cr.judge(rfw, [IDS[2], IDS[0]], "11:00:00"), [wtc(x) for x in rfw.splitlines()], cr.judge(FW, [CH, IDS[2], IDS[1]], "13:00:00"),
            "AutoCollectWulingProtocolith2Goto" in cr.node_lines(FW, [IDS[2]], "13:00:00").get(IDS[2], ""),
            [wtc(x) for x in (FW.splitlines()[1], '[msg=Node.Action.Starting] [details={"name":"AutoCollectRoute10Failed"}]', '[msg=Node.Action.Starting] [details={"name":"__AutoCollectValleyIVChrysodendra1Failed"}]', FW.splitlines()[2], '[msg=Node.Action.Starting] [details={"name":"AutoCollectResetFailures"}]')]),
           (why, texts.plain(why), only(ROWS[1:]), only([dict(ROWS[0], ok=True)] + ROWS[1:]), only([dict(ROWS[0], user="s")] + ROWS[1:]),
            makeup.maaend_round_only_gathering(lambda d: (_ for _ in ()).throw(OSError("x")), ROWS[2]), only(ROWS[:1], ROWS[0]),
            (tu, hu.splitlines()[0], hu.splitlines()[1]), texts.plain(tu + hu.replace("https://example.test/x", "")),
            pushes._unresolved_title_head("终末地", "早班", "补跑也没成", "自动采集", ""))),
          ((IDS, "轻红柱状菌", (NAMES, 2, 5, IDS), NAMES, (None, 5, 5)),
           (IDS, [KA, IDS[0]], {CH, KA}, {CH}, {CH}, {CH, KA, IDS[0]}, "采集轻红柱状菌", IDS[2]),
           (15, 2, 17, "采集轻红柱状菌", {IDS[2]: False, IDS[0]: False}, ["WulingProtocolith2", None, "ValleyIVPinkBolete1", None], {CH: True, IDS[2]: False, IDS[1]: None}, True, ["WulingProtocolith2", "Route10", "ValleyIVChrysodendra1", None, None]),
           (texts.makeup_only_gathering("10:24"), [], "", "", "", "账本读不出来，拿不准前面几次是不是只差自动采集", texts.makeup_only_gathering("10:24"),
            ("⚠️ 终末地早班没干完", "终末地早班跑完了但没干完：自动采集，这一类不整轮补跑（证据包 https://example.test/x）", "没补跑：10:24 那一遍除了自动采集，别的都干完了，整轮再跑只会把干完的再做一遍；没走通的采集路线关机前单独补"), [],
            (texts.unresolved("终末地", "早班"), texts.unresolved_head("终末地", "早班", "补跑也没成", "自动采集", "")))))


def _part_activity_and_okww_weekly():
    """Activity evening top-up, NO_CLAIM 4c echo gate, weekly 3-claim overlay & verification, and boss-full farm."""
    import ark_relay.core.engine as _engine
    from ark_relay.core import collector, texts
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features import activity, echofarm, makeup, okww_overlay, outcome, weeklyboss

    # 1. Activity evening top-up + slice L cooldown
    MORNING = (_fe("当前体力大于等于双倍, 99 >= 80", "2026-10-23 09:28:35,899", cls="BaseWWTask") + _fe("current stamina: 19 not enough to continue", "2026-10-23 09:28:40,123", cls="BaseWWTask")
               + _fe("used all stamina", "2026-10-23 09:28:44,124", cls="ForgeryTask") + _fe("活跃奖励：活跃度 80", "2026-10-23 09:29:13,332", cls="DailyTask")
               + _fe("活跃奖励：领完核对通过（活跃度 80，已领 20、40、60、80，各档对勾分 20:0.97，40:0.93，60:0.98，80:0.96，100:0.49）", "2026-10-23 09:29:22,684", cls="DailyTask"))
    at = lambda h, m, d=23, mo=10, s=0: datetime(2026, mo, d, h, m, s, tzinfo=SERVER_TZ)
    def setup():
        r, grp = tmpdir(), []
        write_mas_yaml(r, queues=[mas_queue(q, {"Name": nm, "TimeEnabled": True}, times=[("t" + q, {"Enabled": True, "Time": t})], items=[("i" + q, {"ScriptId": sid})]) for q, nm, t, sid in (("q1", "早班", "2000-01-01T01:00:00Z", "okww"), ("q2", "晚班", "2000-01-01T13:30:00Z", "maa"))])
        return types.SimpleNamespace(cfg=types.SimpleNamespace(state_dir=tmpdir(), automas_dir=r), notifier=types.SimpleNamespace(send_group=lambda t, b: (grp.append((t, b)), [])[1], send=lambda t, b, alert=False: (grp.append(("ALARM " + t if alert else t, b)), [])[1])), grp
    rec, oks = (lambda rid, s=(9, 18), e=(9, 30): types.SimpleNamespace(script="OK-WW", run_id=rid, started=at(*s), finished=at(*e))), (lambda cs: [c.ok for c in cs if c.key == outcome.DAILY_ACTIVITY_KEY])
    morn, alrm = (lambda e, r, t=MORNING, l=MORNING: ((cs := outcome.daily_reward_checks(l)), activity.morning(e, r, t, cs), cs)[2]), (lambda g: [b for t, b in g if t.startswith("ALARM")])
    eng, grp = setup(); cs = outcome.daily_reward_checks(MORNING); pre_ok = oks(cs); activity.morning(eng, rec("OK-WW-05-16-50"), MORNING, cs); it = next(c for c in cs if c.key == outcome.DAILY_ACTIVITY_KEY); cs2 = morn(eng, rec("OK-WW-05-16-50"))
    e_ns, g_ns = setup(); r_ns = (oks(morn(e_ns, rec("r2"), "活跃奖励：活跃度 80", _fe("活跃奖励：活跃度 80", "2026-10-23 09:29:13,332", cls="DailyTask"))), g_ns)
    e_ev, g_ev = setup(); r_ev = (oks(morn(e_ev, rec("r3", (21, 30), (21, 45)))), g_ev)
    check("activity morning book/replay/guards", (pre_ok, it.ok, "早班 80 分" in it.detail and "21:30" in it.detail, outcome.summarize(cs, "OK-WW"), [t for t, _ in grp], all(w in grp[0][1] for w in ("80 分", "21:30", "晚班还没满会再报")), activity.read(eng.cfg.state_dir, "2026-10-23").get("due", "")[11:16], len(grp), oks(cs2), r_ns, r_ev),
          ([False], True, True, None, ["🔁 鸣潮早班活跃没满，晚班补"], True, "21:30", 1, [False], ([False], []), ([False], [])))
    sent, blk, WAIT = [], {"why": ""}, "鸣潮活跃晚班补还没完"
    with _swap(makeup, _dispatch=lambda s: (sent.append(s), (True, "ok"))[1], _blocked=lambda e, n: blk["why"]), _swap(_engine, forget_scripts_cache=lambda: None):
        b_due = (activity.maybe_run(eng, at(12, 0)), activity.holding(eng, at(12, 0)), activity.next_moment(eng.cfg.state_dir, at(12, 0))[0])
        blk["why"] = "队列「晚班」还差 MAA"; b_bsy = (activity.holding(eng, at(21, 31)), activity.maybe_run(eng, at(21, 31)), list(sent))
        blk["why"] = ""; b_go = (activity.maybe_run(eng, at(21, 50)), list(sent), activity.maybe_run(eng, at(22, 0)), activity.holding(eng, at(22, 0)))
        tr = rec("OK-WW-13-50-00", (21, 50), (21, 52)); tr.transitional = True; activity.on_record(eng, tr); h_tr = activity.holding(eng, at(21, 53))
        activity.on_record(eng, rec("OK-WW-13-50-12", (21, 50), (22, 5))); b_done = (activity.holding(eng, at(22, 6)), oks(morn(eng, rec("OK-WW-13-50-12", (21, 50), (22, 5)))), len(grp))
        e4, g4 = setup(); morn(e4, rec("r4")); makeup._dispatch = lambda s: (False, "调度程序没回应"); t, r4 = at(21, 40), []
        for _ in range(3): activity.maybe_run(e4, t); r4.append(activity.read(e4.cfg.state_dir, "2026-10-23").get("result")); t += timedelta(seconds=activity.RETRY_GAP_S + 1)
        a4 = [b for tt, b in g4 if tt.startswith("ALARM ⚠️ 这一轮没干完")]; activity.maybe_run(e4, t + timedelta(minutes=30))
        e5, g5 = setup(); morn(e5, rec("r5")); makeup._dispatch = lambda s: (True, "ok"); activity.maybe_run(e5, at(21, 40))
        late = at(21, 40) + activity.STALE + timedelta(minutes=1); h5 = activity.holding(e5, late); activity.maybe_run(e5, late)
        e6, g6 = setup(); morn(e6, rec("r6")); activity.maybe_run(e6, at(9, 0, 24))
        sl = tmpdir(); activity._write(sl, "2026-11-26", {"booked": at(9, 30, 26, 11).isoformat(), "run_id": "OK-WW-09-18-00", "points": 80, "due": at(21, 30, 26, 11).isoformat(), "tries": 1, "result": "couldnt_run", "dispatched_at": at(21, 40, 26, 11).isoformat(), "note": "调度程序没回应"})
        rm = (at(21, 45, 26, 11), "鸣潮活跃晚班补再派一次"); blk["why"] = "正在刷声骸"; el = types.SimpleNamespace(cfg=types.SimpleNamespace(state_dir=sl), notifier=types.SimpleNamespace(send=lambda *a, **k: []))
        check("activity dispatch / fail / stale / next-day / slice-L",
              (b_due, b_bsy, b_go, h_tr, b_done, (r4, activity.holding(e4, t), len(a4), "80 分" in a4[0] and "没派下去" in a4[0], len(alrm(g4))), (h5, ["还没有这一趟的记录" in b for b in alrm(g5)]), ["晚班没补上" in b for b in alrm(g6)],
               (activity.next_moment(sl, at(21, 41, 26, 11)), activity.next_moment(sl, at(21, 45, 26, 11)), activity.maybe_run(el, at(21, 46, 26, 11)), activity.next_moment(sl, at(21, 46, 26, 11)), activity.next_moment(sl, at(21, 41, 26, 11).astimezone(timezone.utc)))),
              ((False, "", at(21, 30)), (WAIT, False, []), (True, ["OK-WW"], False, WAIT), WAIT, ("", [False], 1), (["couldnt_run", "couldnt_run", "gave_up"], "", 1, True, 1), ("", [True]), [True], (rm, None, False, None, rm)))
        # 跨零点：昨天 23:50 派出去的晚班补还没出结果，关机和日报都要等（同一个 holding）。
        xm = tmpdir(); ex = types.SimpleNamespace(cfg=types.SimpleNamespace(state_dir=xm))
        activity._write(xm, "2026-10-23", {"due": at(21, 30).isoformat(), "result": "dispatched", "dispatched_at": at(23, 50).isoformat()})
        x_wait = activity.holding(ex, at(0, 10, 24)); x_stale = activity.holding(ex, at(23, 50) + activity.STALE + timedelta(minutes=1))
        activity._write(xm, "2026-10-23", {"due": at(21, 30).isoformat(), "result": "dispatched", "dispatched_at": at(23, 50).isoformat(), "alarmed": True})
        check("activity holding across midnight", (x_wait, x_stale, activity.holding(ex, at(0, 10, 24))), (WAIT, "", ""))

    # 2. NO_CLAIM 4c echo gate
    class FarmEchoTask:
        def incr_drop(self, dropped): self.events.append("upstream-incr")
        def handle_claim_button(self): self.events.append("upstream-esc"); return True
    mods = {"src": types.ModuleType("src"), "src.task": types.ModuleType("src.task"), "src.task.FarmEchoTask": types.SimpleNamespace(FarmEchoTask=FarmEchoTask)}
    sv = {k: sys.modules.get(k) for k in mods}; sys.modules.update(mods)
    ov_src = okww_overlay.source_text(); ns = {}; exec(compile(ov_src, "ark_overrides.py", "exec"), ns); ns["_install_claim"]()
    for k, v in sv.items(): sys.modules.pop(k, None) if v is None else sys.modules.__setitem__(k, v)
    class GateTask(FarmEchoTask):
        def __init__(self, boss="Weekly Challenge"):
            self.events, self._in_realm, self.config = [], True, {"Teleport to Boss": boss}
            for nm in ("walk_to_treasure", "pick_f", "click_dialog_right_button", "ocr", "send_key", "back", "click", "teleport_to_configured_boss_and_prepare"):
                setattr(self, nm, (lambda n: lambda *a, **k: self.events.append(n))(nm))
            self.in_world, self.wait_until, self.find_treasure_icon, self.log_info = (lambda: False), (lambda c, **k: c()), (lambda: True), (lambda m: self.events.append(f"log:{m}"))
    flag = tmpdir() / "ark-okww-farm.no-claim"; ns["NO_CLAIM"] = str(flag)
    def flagged(call):
        flag.write_text("x\n", encoding="utf-8")
        try: t = GateTask(); getattr(t, call)(*(() if call == "handle_claim_button" else (True,))); return t
        finally: flag.unlink()
    tf, acts = flagged("incr_drop"), lambda t: [e for e in t.events if not e.startswith("log:")]
    tu = GateTask(); tu.ocr = lambda *a, **k: []; tu.box_of_screen = lambda *a: None; tu.sleep = lambda s: None
    tu.screenshot = lambda n: tu.events.append(f"shot:{n}"); tu.log_error = lambda m, notify=False: tu.events.append(f"err:{m}")
    stop_nc = False
    try: tu.incr_drop(True)
    except ns["_ArkStop"]: stop_nc = True
    check("NO_CLAIM gate & Boss Challenge",
          ((any(e.startswith("log:刷声骸掉落：") for e in tf.events), acts(tf), flagged("handle_claim_button").events),
           (acts(tu)[1:3], stop_nc, "shot:weekly_claim_not_opened" in tu.events, any(e.startswith("err:周本领奖：") for e in tu.events), "teleport_to_configured_boss_and_prepare" in tu.events),
           Path(ov_src.split('NO_CLAIM = "')[1].split('"')[0]).name,
           [(getattr(t := GateTask("Boss Challenge"), c)(*(() if c == "handle_claim_button" else (True,))), t.events)[1] for c in ("incr_drop", "handle_claim_button")]),
          ((True, ["upstream-incr"], ["upstream-esc"]), (["walk_to_treasure", "pick_f"], True, True, True, False),
           Path(echofarm.NO_CLAIM.replace("\\", "/")).name, [["upstream-incr"], ["upstream-esc"]]))

    # 3. Weekly 3-claims overlay + readback + 11-23 + slice L mixed + boss-full
    RP = fx_dir(HERE, "replay") / "2026-09-07" / "wuwa"
    f_r, r_r = (RP / "OK-WW-06-00-55.log").read_text(encoding="utf-8", errors="replace"), (RP / "OK-WW-06-08-44.log").read_text(encoding="utf-8", errors="replace")
    class Skip(Exception): pass
    ns2 = {}; exec(compile(ov_src, "ark_overrides.py", "exec"), ns2); ns2["TaskDisabledException"], ns2["_ArkStop"] = Skip, type("ArkStop", (Skip,), {})
    left_of, after, rbk = ns2["_weekly_left"], ns2["_after_claim"], ns2["_readback"]
    PG = {k: f"本周剩余可收取次数：{k}/3_{'0.99' if k == 0 else '1.00'}" for k in (2, 1, 0)}
    class WTask:
        def __init__(self, left, reads=(), fail=None):
            self._ark_weekly_left, self.fail, self.reads, self.entries, self.logs, self.errors, self.shots = left, fail, list(reads), 0, [], [], []
        def log_info(self, m): self.logs.append(m)
        def log_error(self, m, notify=False): self.errors.append((m, notify))
        def screenshot(self, n): self.shots.append(n)
        def teleport_to_configured_boss_and_prepare(self):
            self.entries += 1
            if self.fail: raise self.fail
            raw = self.reads.pop(0); now = left_of(raw); bef, self._ark_claim_before = self._ark_claim_before, None
            if bef is not None: rbk(self, bef, now, raw)
            self._ark_weekly_left = now
            if now == 0: raise Skip()
    def run_w(st, rds):
        t, c = WTask(st, rds), 0
        try:
            while c < 5: c += 1; after(t)
        except Skip: pass
        return c, t.entries, t
    def st_w(t):
        try: after(t); return False
        except Skip: return True
    c3, e3, t3 = run_w(3, [PG[2], PG[1], PG[0]]); c1, e1, t1 = run_w(1, [PG[0]])
    tu2, trn, tms, tn0, tsk, ter = WTask(2, [PG[2]]), WTask(3, ["[x60_0.79]"] * 4), WTask(3, [PG[1]]), WTask(None, [PG[2]]), WTask(3, fail=Skip()), WTask(3, fail=RuntimeError("Teleport to boss failed"))
    check("weekly overlay 09-07 / 3-2-1 / readback edges",
          ((f_r.count("周本领奖：已点确认"), "farm 4c error" in f_r, weeklyboss.left_after_claims(r_r.split("周本领奖")[0]), weeklyboss.left_after_claims(f_r), weeklyboss.left_after_claims(r_r)),
           (left_of("[本周剩余可收取次数：2/3_1.00, x60_0.79]"), left_of("本周剩余可收取次数：3／3"), left_of("[x60_0.79]")),
           ((c3, e3), [m for m in t3.logs if "回读确认" in m], t3.errors, getattr(t3, "_ark_failed", None), run_w(2, [PG[1], PG[0]])[:2], (c1, e1, t1.logs[0])),
           ((st_w(tu2), tu2.shots, any("回读次数没变（2/3）" in m for m in tu2.logs)), (st_w(trn), trn.errors, any("x60_0.79" in m for m in trn.logs)),
            (st_w(tms), tms.shots), (st_w(tn0), tn0.entries, any("核对不了，照常重新进本" in m for m in tn0.logs)), (st_w(tsk), getattr(tsk, "_ark_claim_before", None)),
            (st_w(ter), ter.entries, any("Teleport to boss failed" in m for m in ter.logs), any(m.startswith("这一趟跳过：") for m in ter.logs), ter.errors, ter._ark_claim_before))),
          ((1, True, 1, 2, 1), (2, 3, None), ((3, 3), [f"周本领奖：回读确认领到，本周剩余 {k}/3→{k - 1}/3" for k in (3, 2, 1)], [], None, (2, 2), (1, 1, "周本领奖：本周三次已领满，回选等级页读一眼次数核对（读到 0/3 就不进本）")),
           ((False, ["weekly_claim_unchanged"], True), (False, [], True), (False, ["weekly_readback_mismatch"]), (False, 1, True), (True, None), (True, 2, True, True, [], None))))

    # 中继认回读行用的正则，拿覆盖层自己当场写出来的句子核（82745ae9 改了后半句措辞，旧正则从此一条也认不到）
    wc_of = lambda t: {k: v for k, v in outcome.weekly_claims("\n".join(t.logs)).items() if v}
    check("relay reads the overlay's own read-back lines", (wc_of(t3), wc_of(tu2)),
          ({"verified": 3, "attempted": 3}, {"unchanged": 1, "attempted": 1}))
    wd = tmpdir(); wp = lambda t: collector.parse_okww_log(_write(wd / "x.log", t))
    ws = lambda t: (wp(t).get("okww_steps") or [], wp(t).get("okww_step_errors") or [])
    wc = lambda t, l="周本领到了奖励": [c for c in outcome.okww_checks(t, expect_nest=False, expect_daily=False, expect_stamina=False) if (c.label == l if l else "周本" in c.label)]
    HD, OCR, CLM = _fe("info_set Teleport to Boss Weekly Challenge 0"), _fe("周本本周剩余次数原文: [本周剩余可收取次数：{k}/3_0.99, x60_0.79]"), _fe("周本领奖：已点确认")
    BK, SM, SH = _fe("周本领奖：回读确认领到，本周剩余 {k}/3→{n}/3"), _fe("周本领奖：回读次数没变（{k}/3），这次多半没领到，照常接着打"), _fe("结晶波片不足，取消并跳过本次周本")
    NW = _fe("波片不足挡住开启挑战，点取消跳过本次周本") + _fe("这一趟按失败结束：周本：结晶波片不够领奖（游戏提示「结晶波片不足，无法获取奖励」），点了取消，这一趟没打", lv="ERROR")
    cl = lambda k: CLM + BK.format(k=k, n=k - 1); three = HD + OCR.format(k=3) + cl(3) + OCR.format(k=2) + cl(2) + OCR.format(k=1) + cl(1)
    GO, TC, UF = _fe(outcome.WEEKLY_GO_CLAIM), _fe("enter combat None", cls="TacetTask"), ([], ["无音区（未进本）", "周本（未领满：只领了 2 次，本周还剩 1 次）"])
    dl, sa = HD + OCR.format(k=3) + GO + cl(3) + OCR.format(k=2) + GO + cl(2) + OCR.format(k=1) + GO + TC, HD + OCR.format(k=3) + cl(3) + OCR.format(k=2) + cl(2) + TC
    em, ck3, ONE = HD + OCR.format(k=3) + cl(3) + _fe("farm 4c error", lv="ERROR"), HD + OCR.format(k=3) + CLM + OCR.format(k=2) + CLM + OCR.format(k=1) + CLM, HD + OCR.format(k=3) + cl(3)
    mix = ONE + OCR.format(k=2) + CLM + SH; rsn = outcome.weekly_incomplete_reason(mix); ds = lambda t: any("已完成" in s for s in outcome._okww_steps(t, 0))
    from ark_relay.features import handle
    booked = []
    gate_eng = types.SimpleNamespace(_weeklyboss=types.SimpleNamespace(on_success=lambda fin, since=None: booked.append(fin) or ""), _garden=None)
    for t in (three, ck3, ONE + CLM + NW):
        handle._weekly_gates(gate_eng, types.SimpleNamespace(raw=wp(t), finished=t[:5], started=None))
    check("weekly boss booked from okww_done (the step's key), not from 「已完成」 in its wording",
          ([wp(t).get("okww_done") for t in (three, ck3, ONE + CLM + NW)], booked), ([["weekly_boss"], None, None], [three[:5]]))
    check("weekly steps / 11-23 / slice-L mixed",
          ([(wp(t).get("okww_steps") or [], weeklyboss.left_after_claims(t) if wl is not None else None) for t, wl in (
              (three, 0), (three + OCR.format(k=0) + _fe("本周周本次数已领满（0/3），不进本，跳过"), 0), (HD + OCR.format(k=3) + cl(3) + OCR.format(k=2) + cl(2), None),
              (HD + OCR.format(k=3) + cl(3), None), (HD + OCR.format(k=1) + cl(1), None))],
           (outcome.WEEKLY_GO_CLAIM in ov_src, [(c.ok, "3 圈" in c.detail and "2 次" in c.detail, texts.plain(c.detail)) for c in wc(dl)], ws(dl),
            [(c.ok, "后续又刷了体力" in c.detail, texts.plain(c.detail)) for c in wc(sa)], ws(sa), [(c.ok, texts.plain(c.detail)) for c in wc(em)], ws(em),
            [(c.ok, texts.plain(c.detail)) for c in wc(three + CLM)], ws(three + CLM), [c.detail for c in wc(HD + OCR.format(k=3) + GO + cl(3) + OCR.format(k=2) + GO + SH, None)],
            ws(ck3), weeklyboss.left_after_claims(ck3), weeklyboss.left_after_claims(HD + OCR.format(k=2) + CLM + SM.format(k=2)),
            weeklyboss.left_after_claims(HD + OCR.format(k=2) + CLM + _fe("周本领奖：回读没读到本周剩余次数")), weeklyboss.left_after_claims(HD + CLM)),
           ("没核实领到" in rsn, texts.plain(rsn), outcome._okww_steps_split(mix, 0),
            [(c.ok, outcome.WEEKLY_SHORT_SAY in c.detail, "没核实领到" in c.detail, texts.plain(c.label), texts.plain(c.detail)) for c in wc(mix, None)],
            bool(outcome.weekly_incomplete_reason(ONE + CLM + NW)), ds(ONE + CLM + NW), "次数没变" in outcome.weekly_incomplete_reason(ONE + CLM + SM.format(k=2) + SH), ds(ONE + CLM + SM.format(k=2) + SH),
            outcome._okww_steps_split(HD + OCR.format(k=1) + cl(1) + CLM + SH, 0), (outcome.weekly_incomplete_reason(ONE + NW), *outcome._okww_steps_split(ONE + NW, 0)))),
          ([([f"周本（已完成，{s}）"] if s else [], wl) for s, wl in (("领了 3 次，本周已领满", 0), ("领了 3 次，本周已领满", 0), ("", None), ("", None), ("领了 1 次，本周已领满", None))],
           (True, [(False, True, [])], UF, [(False, True, [])], UF, [(False, [])], ([], ["周本（领了 1 次，之后出错，原因见失败于）"]), [(False, [])],
            ([], ["周本（领奖有异常：领了 3 次，本周已领满；另有点了确认 1 次、领完没再读次数，没核实领到）"]), [outcome.WEEKLY_SHORT_SAY],
            ([], ["周本（点了确认 3 次、领完没再读次数，没核实领到）"]), 1, 2, 2, None),
           (True, [], ([], ["周本（未领满：只领了 1 次，本周还剩 2 次；另有点了确认 1 次、领完没再读次数，没核实领到；剩下的奖励没领：结晶波片不足）"]),
            [(False, True, True, [], [])], True, False, True, False, ([], ["周本（领奖有异常：领了 1 次，本周已领满；另有点了确认 1 次、领完没再读次数，没核实领到；剩下的奖励没领：结晶波片不足）"]),
            ("", [], ["周本（未领满：只领了 1 次，本周还剩 2 次；剩下的奖励没领：结晶波片不足）"]))))

    KP, FULL = "体力先留着不刷（无音区关着，等定下一个刷什么）", "强敌·莉莉共鸣者突破材料（已满，未刷）"
    bf = _fe("强敌领奖：莉莉的共鸣者突破材料 46/46", cls="TacetTask") + _fe(f"强敌领奖：莉莉的共鸣者突破材料已经够了（46/46），{KP}", cls="TacetTask")
    pf = collector.parse_okww_log(_write(tmpdir() / "bf.log", bf))
    check("boss full farm",
          ([(*outcome._okww_farm(s), texts.plain(outcome._okww_farm(s)[0])) for s in (
              bf, _fe(f"强敌领奖：莉莉的共鸣者突破材料已经够了（培养目标页上不再列这一行），{KP}", cls="TacetTask"),
              _fe(f"强敌领奖：莉莉的共鸣者突破材料已经够了（素材获取左栏没有「培养目标」这一格，莉莉练满了或培养目标已取消），{KP}", cls="TacetTask"))],
           pf.get("okww_farm"), "okww_farm_reward" in pf,
           outcome._okww_farm(bf + _fe("info_set Teleport to Tacet Suppression 1", cls="TacetTask"))[0].startswith("无音区·"),
           outcome._okww_farm(_fe("强敌领奖：莉莉的共鸣者突破材料 9/46", cls="TacetTask") + _fe("强敌领奖：体力 30 + 备用 0 不够领一次的 60，这趟刷完", cls="TacetTask"))),
          ([(FULL, "", [])] * 3, FULL, False, True, ("", "")))


def _part_okww_outcome_nest_and_m6():
    """OK-WW/MaaEnd outcome checks, patch-effect traces, sanity short, nest wording, backstops, and M6 slices."""
    from ark_relay.core import mastercfg
    from ark_relay.features import outcome
    from ark_relay.features.outcome import maa_sanity_short, maaend_checks, okww_checks, patch_effect_checks, summarize

    bad = lambda cs: sorted(c.label for c in cs if not c.ok)
    okb, pe, DONE = (lambda t, **k: bad(okww_checks(t, expect_nest=False, **k))), (lambda t, **k: bad(patch_effect_checks(t, **k))), "DailyTask:Daily Task Completed\n"
    g1 = okww_checks("NightmareNestTask:opened gray_book_boss\nNightmareNestTask:open_boss_book canxiang\n" + DONE + "ForgeryTask:not enough stamina\n", expect_nest=True)
    g2 = okww_checks("NightmareNestTask:nightmare nest: 列表里没找到指定的点位 ['落渊南丘']\n" + DONE + "ForgeryTask:enter combat None\n", expect_nest=True)
    g3 = okww_checks("NightmareNestTask:open_boss_book canxiang\nBox(name='已击败残象：0/41', x=890, y=373) is not complete\nNightmareNestTask:enter combat None\n" + DONE + "ForgeryTask:enter combat None\n", expect_nest=True)
    mt = "2026-08-27 09:51:24 INFO [App] 自动执行任务完成，关闭自身\n"
    mg = maaend_checks(mt, ["2026.08.27-09.44.59.746_SceneAnyEnterWorld.png", "2026.08.27-09.51.23.972_SceneAnyEnterWorld.png"])
    t110 = "DailyTask:info_set current daily progress 0\nDailyTask:info_set total daily points 110\nDailyTask:info_set current task claim daily\n" + DONE
    g6 = okww_checks(t110, expect_nest=True, expect_stamina=False)
    check("nest / MaaEnd on_error / daily>=100",
          (("残象聚落" in bad(g1), "每日任务跑完" not in bad(g1), "刷体力" not in bad(g1), "残象聚落" in bad(g2), any("核对配置里的名字" in c.detail and "多半" not in c.detail for c in g2 if not c.ok),
            bad(g3), summarize(g3, "OK-WW"), bad(okww_checks("NightmareNestTask:nightmare nest: 指定点位都已打满，跳过\n" + DONE + "ForgeryTask:used all stamina\n", expect_nest=True)), okb(DONE + "ForgeryTask:enter combat None\n")),
           ("界面没卡住" in bad(mg), "MaaEnd 跑完" not in bad(mg), "SceneAnyEnterWorld" in (summarize(mg, "MaaEnd") or ""), summarize(maaend_checks(mt, []), "MaaEnd")),
           ([c.label for c in okww_checks(t110, expect_nest=True)], summarize(g6, "OK-WW"), [c.label for c in g6], summarize(okww_checks("DailyTask:info_set total daily points 110\n", expect_nest=True), "OK-WW") is not None,
            any(c.label == "残象聚落" and not c.ok for c in okww_checks("DailyTask:info_set total daily points 90\nNightmareNestTask:open_boss_book canxiang\n" + DONE + "ForgeryTask:not enough stamina\n", expect_nest=True)))),
          ((True, True, True, True, True, [], None, [], []), (True, True, True, None), (["今日日常此前已完成，本轮仅领奖", "刷体力"], None, ["今日日常此前已完成，本轮仅领奖"], True, True)))

    wk = _fe("left_click boss_proceed (1824, 416) after_sleep 1") + _fe("周本本周剩余次数原文: [本周剩余可收取次数：2/3_1.00, x60_0.79]")
    dl = _fe("opened gray_book_boss", cls="NightmareNestTask") + _fe("nightmare nest: 只刷 ['落渊南丘']（设置来自母本）", cls="NightmareNestTask") + _fe("info_set current_stamina 239", cls="TacetTask")
    df = dl + _fe("体力读字原文（第 1 次）: ['55', '239/240', '+']", cls="TacetTask")
    sh = '[2026-09-14 09:02:17.941][INF][Px14564][Tx21613] asst::FightTimesTaskPlugin::analyze_sanity_remain Current Sanity: 17 , Max Sanity: 210\n[2026-09-14 09:02:17.941][INF][Px14564][Tx21613] Assistant::append_callback | SubTaskExtraInfo {"class":"asst::FightTimesTaskPlugin","details":{"sanity_cost":25,"series":1,"times_finished":0},"subtask":"FightTimesTask","taskchain":"Fight","taskid":2}\n'
    nc = "[2026-11-09 09:01:43.100][INF][Px12844][Tx3] -----------------------------\n[2026-11-09 09:01:57.063][INF][Px12844][Tx11] connect return: false\n"
    nx = "[2026-11-09 09:03:19.000][INF][Px2236][Tx5] -----------------------------\n" + sh.replace("2026-09-14 09:02:17", "2026-11-09 09:04:43").replace("Px14564", "Px2236").replace("Current Sanity: 17", "Current Sanity: 20")
    check("patch_effect & maa_sanity_short",
          ((pe(wk), "周本改动在跑（进本前读剩余次数）" in pe(wk.splitlines()[0] + "\n"), patch_effect_checks(DONE), "周本改动在跑（进本前读剩余次数）" in pe(wk.replace("[本周剩余可收取次数：2/3_1.00, x60_0.79]", "[]")),
            pe(dl, tacet_shot_today=True), pe(df, tacet_shot_today=True), "无音区改动在跑（结算页留图）" in pe(df, tacet_shot_today=False),
            "巢穴改动在跑（只刷指定点位）" in pe(df.replace("nightmare nest: 只刷 ['落渊南丘']（设置来自母本）", "left_click 已击败残象：0/48"))),
           [maa_sanity_short(t) for t in (sh, sh.replace('"times_finished":0', '"times_finished":1'), sh.replace("Current Sanity: 17", "Current Sanity: 90"), "TaskChainStart Fight\n", nc + nx, nx)]),
          (([], True, [], True, ["体力读数改动在跑（读字原文进日志）"], [], True, True), [{"have": 17, "cost": 25}, None, None, None, None, {"have": 20, "cost": 25}]))

    WB, CR, SL = "周本领到了奖励", "周本领奖改动在跑（打完按 F 领奖）", "周本（结晶波片不足，奖励没领）"
    wb = _fe("info_set Teleport to Boss Weekly Challenge 0") + _fe("周本本周剩余次数原文: [本周剩余可收取次数：3/3_1.00, x60_0.79]") + _fe("teleport_to_boss prepared as realm") + _fe("enter combat None") + _fe("left_click claim_cancel_button_hcenter_vcenter (538, 675) after_sleep 0") + DONE + "ForgeryTask:used all stamina\n"
    nwb = "".join(ln for ln in wb.splitlines(keepends=True) if "teleport_to_boss prepared" not in ln and "enter combat" not in ln)
    clk, wbok = _fe("周本领奖：已点确认"), wb + _fe("周本领奖：已点确认") + _fe("周本领奖：回读确认领到，本周剩余 3/3→2/3")
    wbd = lambda t: [c.detail for c in okww_checks(t, expect_nest=False) if c.label == WB]
    sh_o = wb + _fe("结晶波片不足，取消并跳过本次周本"); sh_n = sh_o + _fe("这一趟按失败结束：周本：结晶波片不够领奖（游戏提示「结晶波片不足，无法获取奖励」）", lv="ERROR")
    r_sh = _fe("info_set Teleport to Boss Weekly Challenge 0") + _fe("周本本周剩余次数原文: [本周剩余可收取次数：3/3_0.99, x60_0.79]") + _fe("波片不足挡住开启挑战，点取消跳过本次周本") + _fe("这一趟按失败结束：周本：结晶波片不够领奖（游戏提示「结晶波片不足，无法获取奖励」），点了取消，这一趟没打", lv="ERROR")
    oct5 = _fe("info_set Teleport to Boss Weekly Challenge 0") + _fe("teleport_to_boss prepared as realm") + _fe("start wait in combat") + _fe("周本领奖：打完了，去结晶按 F") + _fe("周本领奖：这一步没做成 WaitFailedException()") + _fe("enter combat None", cls="TacetTask")
    wf = okww_checks(_fx("okww-1006-weekly-full.log").read_text(encoding="utf-8"), expect_nest=False, expect_daily=False, expect_stamina=False)
    check("weekly claims / shortages / 10-05",
          ((WB in okb(wb), okb(nwb).count("周本"), CR in pe(wb)), (WB not in okb(wbok), pe(wbok)), (WB in okb(wb + clk), wbd(wb + clk), CR in pe(wb + clk)),
           wbd(wb + clk + _fe("周本领奖：回读次数没变（3/3），这次多半没领到，照常接着打")), WB in okb(wb + clk + _fe("周本领奖：回读没读到本周剩余次数")),
           [CR in pe(wb + _fe(fl)) for fl in ("周本领奖：这一步没做成 WaitFailedException()", "周本领奖：没认出领奖弹窗，整屏读到 [x60_0.79]")],
           WB not in okb(wb.replace("3/3_1.00", "0/3_0.99") + "FarmEchoTask:本周周本次数已领满（0/3），不进本，跳过\n"),
           (bad(okww_checks(sh_o, expect_nest=False)), bad(okww_checks(sh_n, expect_nest=False)), [(c.label, c.ok) for c in okww_checks(wbok + sh_n.replace(wb, ""), expect_nest=False) if c.label.startswith("周本")]),
           (summarize(okww_checks(nwb, expect_nest=False), "OK-WW") is not None, WB not in bad(wf), summarize(wf, "OK-WW"),
            "结晶波片不足" in (summarize(okww_checks(r_sh, expect_nest=False, expect_daily=False, expect_stamina=False), "OK-WW") or ""),
            summarize(okww_checks(r_sh.replace("INFO TaskExecutor FarmEchoTask:波片不足", "INFO MainThread pyappify-update:波片不足"), expect_nest=False, expect_daily=False, expect_stamina=False), "OK-WW") is not None),
           (WB in okb(wb + _fe("这一趟按失败结束：周本：回读没读到本周剩余次数", lv="ERROR")), pe(nwb.replace("3/3_1.00", "0/3_0.99") + "FarmEchoTask:本周周本次数已领满（0/3），不进本，跳过\n")),
           ([(c.label, c.detail) for c in okww_checks(oct5, expect_nest=False, expect_daily=False, expect_stamina=False)], CR in pe(oct5))),
          ((True, 1, True), (True, []), (True, ["点了确认 1 次、领完没再读次数，没核实领到"], True), ["领完再读次数没变 1 次，没领到"], True, [True, True], True,
           ([SL], [SL], [("周本（这一趟领到了 1 次，之后结晶波片不足，剩下的奖励没领）", False)]), (True, True, None, True, True), (True, []), ([("周本", "进了本，但日志里没有开打的记录：一次没打")], False)))

    # Nest filter, 10-05 words, second-run backstops, M6 fixtures
    t5 = _fe("Box(name='已击败残象：0/41', x=889, y=373, width=195, height=30, confidence=100) is not complete", cls="NightmareNestTask") + "".join(_fe(f"left_click 已击败残象：{n} (1729, {y}) after_sleep 2", cls="NightmareNestTask") for n, y in (("0/41", 347), ("0/48", 567), ("0/48", 722), ("0/24", 868))) + _fe("nightmare nest: combat detected after pickup", cls="NightmareNestTask") + DONE + "ForgeryTask:used all stamina\n"
    g5 = okww_checks(t5, expect_nest=True, only_nest="落渊南丘")
    t6 = "NightmareNestTask:nightmare nest: 只刷 ['落渊南丘']（设置来自母本）\nNightmareNestTask:left_click 已击败残象：0/41 (1729, 347) after_sleep 2\nNightmareNestTask:nightmare nest: 指定点位都已打满，跳过\n" + DONE + "ForgeryTask:used all stamina\n"
    D05 = _fe("opened gray_book_boss", cls="NightmareNestTask") + _fe("Box(name='已击败残象：0/48', x=889, y=374, width=198, height=30, confidence=100) is not complete", cls="NightmareNestTask") + _fe("left_click 已击败残象：0/48 (1729, 348) after_sleep 2", cls="NightmareNestTask") + _fe("nightmare nest unreachable, skip this run: go_nest:48:18", cls="NightmareNestTask")
    nc_ = lambda t, **k: okww_checks(t, **dict({"expect_nest": True, "expect_daily": False, "expect_stamina": False}, **k))
    oth = lambda t, nm: {x.label: x.ok for x in outcome.nest_filter_checks(t, nm)}.get("残象聚落没进别的点位")
    c05, cr05 = outcome.nest_filter_checks(D05, "落渊南丘")[0], D05 + _fe("can't find gray_book_boss, make sure f2 is the hotkey for book", lv="ERROR", cls="NightmareNestTask") + _fe("NightmareNestTask Failed Traceback (most recent call last):", lv="ERROR", cls="DailyTask")
    bc = {x.label: x for x in nc_(cr05, only_nest="落渊南丘")}
    np_ = [x for x in nc_("NightmareNestTask:opened gray_book_boss\nNightmareNestTask:nightmare nest: 只刷 ['落渊南丘']（设置来自母本）\nNightmareNestTask:nightmare nest: 只刷指定点位的改动没装上，这一轮不刷巢穴\n", only_nest="落渊南丘") if x.label == "残象聚落"]
    TWO = "NightmareNestTask:nightmare nest: 只刷 ['梦枢天罗', '落渊南丘']（设置来自母本）\nNightmareNestTask:left_click 已击败残象：0/48 (1729, 348) after_sleep 2\nNightmareNestTask:enter combat None\nNightmareNestTask:left_click 已击败残象：0/41 (1729, 420) after_sleep 2\nNightmareNestTask:enter combat None\n"
    OS = f"FarmEchoTask:{outcome.FAILED_MARK}周本领奖：点了确认后没等到结算页（没有「退出副本」），停下不按 ESC。\n"
    SEC = "DailyTask:info_set total daily points 160\nFarmEchoTask:info_set Teleport to Boss Weekly Challenge 0\nFarmEchoTask:teleport_to_boss prepared as Weekly Challenge\nFarmEchoTask:周本领奖：已点确认\n" + OS + "NightmareNestTask:nightmare nest: 只刷 ['梦枢天罗', '落渊南丘']（设置来自母本）\nNightmareNestTask:left_click 已击败残象：0/48 (1729, 348) after_sleep 2\nNightmareNestTask:enter combat None\nNightmareNestTask:nightmare nest: 指定点位都已打满，跳过（截图 nest_all_full）\n" + DONE
    gs = {x.label: x for x in okww_checks(SEC, expect_nest=True, only_nest="梦枢天罗,落渊南丘")}
    sn = SEC.replace(OS, "FarmEchoTask:周本领奖：点了确认后没看到「退出副本」，交回上游。整屏读到 挑战成功\n"); gs2 = {x.label: x for x in okww_checks(sn, expect_nest=True, only_nest="梦枢天罗,落渊南丘")}
    WHY, TAIL = "周本领奖：点了确认后没等到结算页（没有「退出副本」），停下不按 ESC。", _fe("info_set total daily points 160", cls="DailyTask") + _fe("Daily Task Completed", cls="DailyTask")
    r1141 = _fe("info_set Teleport to Boss Weekly Challenge 0") + _fe("teleport_to_boss prepared as Weekly Challenge") + _fe("周本领奖：已点确认") + _fe(outcome.FAILED_MARK + WHY, lv="ERROR") + _fe(f"附加任务出错，不拖垮当趟日常: {WHY} Traceback (most recent call last):", lv="ERROR", cls="DailyTask") + TAIL
    b11 = [x for x in okww_checks(r1141, expect_nest=False, expect_stamina=False) if not x.ok]
    add = lambda t, l="附加任务出错": [(x.ok, x.detail) for x in okww_checks(t, expect_nest=False) if x.label == l]
    ao = _fe("附加任务出错，不拖垮当趟日常:  Traceback (most recent call last):", lv="ERROR", cls="DailyTask") + TAIL
    FX = _fx("m6-okww"); r21, t21 = outcome.parse_okww_log(FX / "0921-weekly.log"), (FX / "0921-weekly.log").read_text(encoding="utf-8")
    r22, t22 = outcome.parse_okww_log(FX / "0922-weekly.log"), (FX / "0922-weekly.log").read_text(encoding="utf-8")
    rt = outcome.parse_okww_log(_write(tmpdir() / "_m6_t.log", (FX / "0921-tacet.log").read_text(encoding="utf-8")))
    check("nest words / backstops / M6 OK-WW",
          (("残象聚落只刷指定点位（过滤生效）" in bad(g5), "残象聚落没进别的点位" in bad(g5), any("41、48、24" in c.detail for c in g5 if not c.ok), "残象聚落" not in bad(g5), bad(okww_checks(t6, expect_nest=True, only_nest="落渊南丘")), [c.label for c in okww_checks(t6, expect_nest=True) if "点位" in c.label]),
           (c05.ok, "刷了全部" in c05.detail, "一个都没刷" in c05.detail, "一个点位都没进" in outcome.nest_filter_checks("NightmareNestTask:opened gray_book_boss\n", "落渊南丘")[0].detail, np_[0].ok, "补丁没贴上" in np_[0].detail),
           (bool(outcome._NEST_ENGAGED.search(cr05)), bc["残象聚落"].ok, "一次没打" in bc["残象聚落"].detail, "残象聚落没进别的点位" in bc, "打了" in outcome._okww_error("DailyTask:NightmareNestTask Failed Traceback (most recent call last):\nException: boom"),
            [x.ok for x in nc_(D05.replace("nightmare nest unreachable, skip this run: go_nest:48:18", "enter combat None")) if x.label == "残象聚落"],
            (oth(TWO, "梦枢天罗,落渊南丘"), oth(TWO, "落渊南丘"), oth(TWO + "NightmareNestTask:left_click 已击败残象：0/45 (1729, 500) after_sleep 2\n", "梦枢天罗，落渊南丘")), (list(mastercfg.ONLY_NESTS), mastercfg.nest_names(" 梦枢天罗，落渊南丘 "))),
           ((gs["今日日常此前已完成，本轮仅领奖"].ok, gs[WB].ok, "没等到结算页" in gs[WB].detail, "刷体力" in gs, [k for k in {x.label for x in okww_checks(SEC.replace("NightmareNestTask", "X"), expect_nest=True)} if k.startswith("残象聚落") and "点位" not in k]),
            (outcome.FAILED_MARK in sn, gs2["今日日常此前已完成，本轮仅领奖"].ok, gs2[WB].ok), (len(b11), "没等到结算页" in b11[0].detail),
            (add(ao), summarize(okww_checks(ao, expect_nest=False), "OK-WW") is not None),
            [d for _, d in add(_fe("附加任务出错，不拖垮当趟日常: Teleport to boss failed Traceback (most recent call last):", lv="ERROR", cls="DailyTask") + TAIL)],
            add(_fe(outcome.FAILED_MARK + "连续 3 次失败，退出本次任务，不再重试", lv="ERROR") + TAIL, "这一趟按失败结束"), summarize(okww_checks(TAIL, expect_nest=False, expect_stamina=False), "OK-WW")),
           (r21.get("okww_error"), [s for s in r21.get("okww_steps", []) if "周本" in s], [s for s in r21.get("okww_step_errors", []) if "周本" in s],
            [(k.label, k.ok, k.detail) for k in okww_checks(t21, expect_nest=False) if "周本" in k.label],
            [s for s in r22.get("okww_steps", []) if "周本" in s], all(k.ok for k in okww_checks(t22, expect_nest=False) if "周本" in k.label), (rt.get("okww_stamina_left"), rt.get("okww_stamina_left_exact")))),
          ((True, True, True, True, [], []), (False, False, True, True, False, True), (False, False, True, False, False, [True], (True, False, False), (["梦枢天罗", "落渊南丘"], ["梦枢天罗", "落渊南丘"])),
           ((True, False, True, True, []), (False, True, False), (1, True), ([(False, "日志里只有这一句，没写原因")], True), ["Teleport to boss failed"], [(False, "连续 3 次失败，退出本次任务，不再重试")], None),
           ("周本：选了等级后没等到「开启挑战」，没进本，一次没打（等了 10 秒）", [], ["周本（没进本，一次没打，原因见失败于）"], [("周本", False, "没进本，一次没打：选了等级后没等到「开启挑战」")], ["周本（已完成：进本前读到本周 0/3，早已领满，这一趟没领）"], True, (0, False))))


def _part_gamelog_errors():
    """Game-log ERROR registry, check_round alarming/INFO/techlog, and zh_CN variants."""
    tmp = tmpdir(); os.environ.update(ARK_STATE_DIR=str(tmp / "state"), ARK_HISTORY_DIR=str(tmp / "history"), ARK_AUTOMAS_DIR="")
    from ark_relay.core import statestore as techlog, texts
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features import errwatch, outcome as ge

    SC, TE = "2026-10-15 09:20:31,117 ERROR ok.core.start_controller ", "2026-10-05 09:41:00,433 ERROR TaskExecutor "
    ME, MA = "[2026-09-27 09:33:23.006][ERR][Px23408][Tx41825]", "[2026-10-02 21:46:55.570][ERR]"
    SAMPLES = {
        "MAA": [MA + "[AutoStart] <2> Failed to set startup: No value exists with that name.", MA + "[TaskQueueViewModel] <2> 识别错误, 已返回",
                MA + "[GameDataReportService] <2> Error during HTTP POST request to https://penguin-stats.io/PenguinStats/api/v2/report"],
        "MaaEnd": [
            "[2026-10-21 09:55:08.002] " + ME + "[navigation_state_machine.cpp][L2696][mapnavigator::NavigationStateMachine::FailNavigation] Off-route with no route progress past the wedge timeout; terminating so the pipeline can retry.",
            "[2026-12-03 09:54:27.776] " + ME + "[navigation_state_machine.cpp][L346][mapnavigator::FailNavigation] Dynamic recovery timeout reached and navigation was terminated.",
            "[2026-12-15 09:51:52.339] " + ME + "[navigation_state_machine.cpp][L362][mapnavigator::FailNavigation] Interact prompt not recognized on the point. [current_distance=0.299666] [yaw_error=0.000000] [stalled_ms=0]",
            ME + "[TemplateMatcher.cpp][L54][MaaNS::VisionNS::TemplateMatcher::template_match] __CancelButtonType1Icon templ size is too large [image=[258,20,16]] [templ=[29,29,16]]",
            ME + "[Vision/VisionUtils.hpp][L349][MaaNS::VisionNS::correct_roi] roi is out of range [image.size()=[1280,720]] [res=[67,722,143,40]]",
            ME + "[RuntimeCache.cpp][L66][MaaNS::RuntimeCache::set_reco_detail] uid is invalid ",
            ME + "[ActionHelper.cpp][L30][MaaNS::TaskNS::ActionHelper::wait_freezes] failed to get target rect for wait_freezes [noti_ctx.name=__SceneImageCheckFinishExitSuccess]",
            ME + '[PipelineTask.cpp][L292][MaaNS::TaskNS::PipelineTask::recognize_list] get_pipeline_data failed, node not exist [node={"anchor":true,"jump_back":true,"name":"__ScenePrivateMapSwipeToStep0Anchor"}]',
        ],
        "OK-WW": [
            SC + "start_controller:Game window is not connected BitBlt_True_1920x1080", SC + "bitblt_utils:capture_by_bitblt invalid params: hwnd=0, w=1920, h=1080",
            SC + "start_controller:waiting for game to start error 鸣潮   is not connected, please select the game window.",
            SC + "start_controller:waiting for game to start error Selected capture method is not supported by the game or your system!",
            TE + "bitblt_utils:capture_by_bitblt exception: BitBlt failed", TE + "post_message:PostMessage error 590386: (1400, 'PostMessage', '无效的窗口句柄。')",
            TE + "CombatCheck:target_enemy failed, try recheck break out of combat", TE + "BaseCombatTask:combat check not in combat",
            TE + "Denia:clicked liberation but no effect", TE + "BaseCombatTask:too long a liberation, the boss was killed by the liberation",
            TE + "BaseCombatTask:not in_team while switching", SC + "DeviceManager:refresh error Traceback (most recent call last):",
            SC + "start_controller:check_device_error exception: 'NoneType' object is not subscriptable Traceback (most recent call last):",
            SC + "start_controller:waiting for game to start error 'NoneType' object is not subscriptable",
        ],
    }
    MUST_PUSH = {
        "OK-WW": [TE + "DailyTask:can not battle pass, maybe ended", TE + "FarmEchoTask:farm 4c error, try handle monthly card Traceback (most recent call last):",
                  TE + "NightmareNestTask:can't find gray_book_boss, make sure f2 is the hotkey for book", TE + "DailyTask:附加任务出错，不拖垮当趟日常:  Traceback (most recent call last):",
                  TE + "DeviceManager:refresh error Traceback (most recent call last):", SC + "start_controller:waiting for game to start error 'NoneType' object has no attribute 'hwnd'",
                  TE + "bitblt_utils:capture_by_bitblt invalid params: hwnd=0, w=1920, h=1080", SC + "bitblt_utils:capture_by_bitblt invalid params: hwnd=1312226, w=0, h=1080"],
        "MAA": [MA + "[VersionUpdateDialogViewModel] <2> mirrorc failed", MA + "[GameDataReportService] <2> Error during HTTP POST request to https://penguin-stats.cn/PenguinStats/api/v2/report"],
        "MaaEnd": [ME + '[PipelineTask.cpp][L292][MaaNS::TaskNS::PipelineTask::recognize_list] get_pipeline_data failed, node not exist [node={"jump_back":true,"name":"SomeNodeThatIsGone"}]',
                   "[2026-12-03 09:54:27.776] " + ME + "[navigation_state_machine.cpp][L346][mapnavigator::FailNavigation] Unhandled fatal navigation failure."],
    }
    NAF = {("OK-WW", "too long a liberation"), ("MAA", "Failed to set startup: No value exists with that name."), ("MaaEnd", "templ size is too large"),
           ("MaaEnd", "roi is out of range"), ("MaaEnd", "uid is invalid"), ("MaaEnd", "failed to get target rect for wait_freezes"), ("MaaEnd", '"anchor":true')}
    UNK = ("not known", "unknown", "unexplained", "not found yet", "tbd", "to be checked", "不明", "待查", "没查清")
    ents, probs = ge.parse(ge.REGISTRY.read_text(encoding="utf-8"))
    bad_e = [e.line_no for e in ents if len(e.why) < 30 or any(w in e.why.lower() for w in UNK) or len(e.source) < 10
             or not (hs := [s for s in SAMPLES.get(e.script, []) if e.pattern.search(s)])
             or (e.kind == "not-a-fault" and not any(k[0] == e.script and any(k[1] in s for s in hs) for k in NAF))]
    r1015 = "\n".join(SAMPLES["OK-WW"][11:14] + [SAMPLES["OK-WW"][3], SAMPLES["OK-WW"][6], SAMPLES["OK-WW"][7], TE + "Qingxiao:clicked liberation but no effect"])
    bad_r = "MAA | x | verdict: fine - it is ok | src\nMAA | ( | verdict: recovered - a long enough reason for a bad regex | src\nFoo | x | verdict: recovered - a long enough reason for a bad script | src\nMAA | x | recovered - no verdict: prefix here at all, so it is refused | src\nMAA | x | verdict: recovered - three parts only\n"
    txt = "\n".join(SAMPLES["OK-WW"] + MUST_PUSH["OK-WW"][:1] * 3 + ["2026-10-11 09:00:00,000 INFO fine"])
    check("registry / samples / MUST_PUSH / 10-15 / folding",
          ((probs, {e.script for e in ents}, bad_e), [s for sc, ls in SAMPLES.items() for s in ls if ge.known(sc, s) is None],
           [s for sc, ls in MUST_PUSH.items() for s in ls if ge.known(sc, s) is not None],
           (ge.unregistered("OK-WW", r1015), sorted({e.kind for e, _, _ in ge.recovered_kinds("OK-WW", r1015)}), len(ge.parse(bad_r)[1]),
            [("battle pass" in ln, n) for ln, n in ge.unregistered("OK-WW", txt)], ge.unregistered("OK-WW", "\n".join(SAMPLES["OK-WW"])), ge.unregistered("X", "\n".join(MUST_PUSH["OK-WW"])))),
          (([], {"MAA", "MaaEnd", "OK-WW"}, []), [], [], ([], ["recovered"], 5, [(True, 3)], [], [])))

    start, end = "任务开始: 🎱基质刷取", "任务完成: 🎱基质刷取"
    retry, done = "✈️准备传送到最近锚点", "✅已完成一次基质刷取"
    for err in SAMPLES["MaaEnd"][:3]:
        for steps, want in (
            ([err, retry, done, end], (0, 1)), ([err, done, end], (1, 0)), ([retry, done, err, end], (1, 0)),
            ([err, retry, done], (1, 0)), ([err, retry, done, "任务失败: 🎱基质刷取"], (1, 0)),
            ([err, end, start, retry, done, end], (1, 0)), ([err, retry, done, err, end], (1, 1)),
            ([err, retry, done, MUST_PUSH["MaaEnd"][1], end], (1, 1)),
        ):
            unknown, healed = ge._log_errors("MaaEnd", "\n".join([start, *steps]))
            check("FailNavigation proof in the same task", (len(unknown), len(healed)), want)
    check("critical errors always reported", len(ge.unregistered("OK-WW", TE.replace(" ERROR ", " CRITICAL ") + "DailyTask:failed")), 1)

    ARK = logging.getLogger(errwatch.ARK); sd = tmp / "r" / "state"; sd.mkdir(parents=True)
    logp = _write(tmp / "r" / "OK-WW-09-12-00.log", txt); st0 = datetime(2026, 10, 11, 9, 12, tzinfo=SERVER_TZ)
    rec = types.SimpleNamespace(script="OK-WW", run_id="2026-10-11/wuwa/OK-WW-09-12-00", log_path=logp, started=st0)
    eng = types.SimpleNamespace(cfg=types.SimpleNamespace(state_dir=str(sd)))
    with _cap_log(ARK) as h:
        f1 = ge.check_round(eng, rec); al = getattr(h.records[0], errwatch.ALARM, None)
        red = techlog.unhandled(techlog.path_for("2026-10-11", sd).read_text(encoding="utf-8"))
        h.records.clear(); infs, ol = [], ARK.level
        ih = logging.Handler(logging.INFO); ih.emit = lambda r: infs.append(r) if r.levelno == logging.INFO else None
        ARK.setLevel(logging.INFO); ARK.addHandler(ih)
        try: logp.write_text("\n".join(SAMPLES["OK-WW"]), encoding="utf-8"); f2 = ge.check_round(eng, rec); w2 = list(h.records)
        finally: ARK.removeHandler(ih); ARK.setLevel(ol)
        h.records.clear()
        maa = types.SimpleNamespace(script="MAA", run_id="2026-10-11/ak/MAA-09-00-00", log_path=_write(tmp / "r" / "gui.log", SAMPLES["MAA"][0]), started=st0)
        f3, w3 = ge.check_round(eng, maa), list(h.records)
        rec.log_path = tmp / "r" / "missing.log"; ge.check_round(eng, rec); w4 = ["日志读不了" in r.getMessage() for r in h.records]
    zh4, zh22 = SC + "start_controller:waiting for game to start error 当前游戏或模拟器不支持选择的截图方式!", SC + "start_controller:waiting for game to start error 鸣潮  未连接，请选择正确的游戏窗口。"
    r1122 = "\n".join([SAMPLES["OK-WW"][1], SC + "start_controller:Game window is not connected BitBlt_True_0x0", zh22])
    kof = lambda ln: [e.pattern.pattern for e, _, _ in ge.recovered_kinds("OK-WW", ln)]
    check("check_round & zh_CN variants",
          ((len(f1), al, (texts.plain(al[0]), texts.plain(al[1])), [("can not battle pass" in t, rec.run_id in t) for _, t in red]),
           (f2, w2, len(infs), rec.run_id in infs[0].getMessage() and infs[0].getMessage().count("combat check not in combat") == 1, [texts.plain(errwatch.first_line(r)) for r in infs]),
           (f3, w3, w4), (ge.unregistered("OK-WW", zh4), kof(zh4) == [ge.known("OK-WW", SAMPLES["OK-WW"][3]).pattern.pattern],
                          ge.unregistered("OK-WW", r1122), [(e.kind, n) for e, _, n in ge.recovered_kinds("OK-WW", r1122)],
                          kof(zh22) == [ge.known("OK-WW", SAMPLES["OK-WW"][2]).pattern.pattern], len(ge.unregistered("OK-WW", TE + "无法领取先约电台奖励")))),
          ((1, (texts.gamelog_unknown_errors("鸣潮"), texts.gamelog_unknown_errors_body("鸣潮", "09:12", 1)), ([], []), [(True, True)]),
           ([], [], 1, True, [[]]), ([], [], [True]), ([], True, [], [("recovered", 1)] * 3, True, 1)))


def _part_flush_undone_and_verdict():
    """Flush waits only for own script, undone push fallback carries full alarm, and missing history log fails verdict."""
    _relay_env()
    from ark_relay.core import engine as eng, texts
    from ark_relay.core.config import SERVER_TZ, RunRecord
    from ark_relay.features import errwatch, handle, outcome

    TODAY = _snap_of([("MAA", "arknights", "完成"), ("OK-WW", "wuwa", "异常"), ("MaaEnd", "endfield", "运行")])
    rnds = lambda: [RunRecord(rid, "OK-WW", "wuwa", datetime(2026, 10, 1, *a, tzinfo=SERVER_TZ), datetime(2026, 10, 1, *b, tzinfo=SERVER_TZ), False, ["OK-WW 运行超时"], {})
                    for rid, a, b in (("2026-10-01/wuwa/OK-WW-05-18-20", (9, 18), (11, 20)), ("2026-10-01/wuwa/OK-WW-07-20-22", (11, 20), (13, 21)), ("2026-10-01/wuwa/OK-WW-09-21-22", (13, 21), (15, 23)))]
    def bfl(snap, fl=True):
        e = _mk_eng(notifier=_Notes(False), idle=False); e._scripts_running = lambda: True if snap is None else eng._judge_snapshot(snap)
        eng._automas_snapshot = lambda: snap
        for r in rnds(): e._pending[(r.script, r.user)] = r
        if fl: e._flush_pending()
        return e
    with _swap(eng.config, IS_WINDOWS=True), _swap(eng, _automas_snapshot=getattr(eng, "_automas_snapshot", None)):
        e = bfl(TODAY); al = [t for t, _, a in e.notifier.sent if a]
        held = [(eh.notifier.sent, list(eh._pending)) for s in (_snap_of([("MAA", "a", "完成"), ("OK-WW", "w", "运行"), ("MaaEnd", "e", "等待")]),
                _snap_of([("MAA", "a", "完成"), ("OK-WW", "w", "等待"), ("MaaEnd", "e", "等待")]), None) for eh in (bfl(s),)]
        e2 = bfl(TODAY, False); sc = rnds()[-1]; sc.user, sc.run_id = "wuwa2", "2026-10-01/wuwa2/OK-WW-09-21-22"; e2._pending[(sc.script, sc.user)] = sc
        cs = []; e2.notifier.send = lambda t, b="", **k: (cs.append(t), ["群机器人没回"] if len(cs) == 1 else [])[1]; e2._flush_pending()
        es = {"tasks": [{"task": {"scripts": {"order": [], "data": {}}}}]}
        check("flush own script / C-03 / _script_unfinished",
              ((len(al), any("OK-WW" in t or "鸣潮" in t for t in al), dict(e._pending)), held, (len(cs), list(e2._pending)),
               [eng._script_unfinished(s, n) for s, n in ((TODAY, "MaaEnd"), (TODAY, "OK-WW"), (TODAY, "MAA"), (es, "OK-WW"), ({"tasks": []}, "OK-WW"))]),
              ((1, True, {}), [([], [("OK-WW", "wuwa")])] * 3, (2, [("OK-WW", "wuwa")]), [True, False, False, True, False]))

    MSG, START = "OK-WW 这一轮有 2 项没干成，但它自己没报错：\n· 刷体力：没进本\n· 每日任务：活跃度 80/100", datetime(2026, 10, 11, 9, 0, 5, tzinfo=SERVER_TZ)
    with _swap(handle, _ship_evidence=lambda e, r: "https://cos.example/okww.zip", _hand_started=lambda e, r: "", _weekly_gates=lambda e, r: None, _push_unverified=lambda e, r: None):
        def run_fb(errs):
            e = _mk_eng(notifier=_Notes(list(errs))); e._verify_outcome = lambda r: MSG
            with _cap_log(handle.log) as g: handle._handle(e, RunRecord("2026-10-11/wuwa/OK-WW-05-00-05", "OK-WW", "wuwa", START, START + timedelta(minutes=30), True))
            return [x for x in g.records if "有项目没干成" in x.getMessage()]
        lf, lo = run_fb(["down"]), run_fb([]); gv = getattr(lf[0], errwatch.ALARM, None)
    vr = tmpdir(); ev = types.SimpleNamespace(cfg=types.SimpleNamespace(maaend_dir=vr, maa_dir=None, automas_dir=None, state_dir=vr))
    mvr = lambda sc, lp=None: RunRecord(f"2026-10-12/u/{sc}-06-58-38", sc, "u", START, START + timedelta(minutes=40), True, log_path=lp)
    mm = outcome.text(handle._verify_outcome(ev, mvr("MAA")))
    check("undone fallback & missing history log",
          ((len(lf), gv[0], all(w in gv[1] for w in ("刷体力：没进本", "每日任务", "https://cos.example/okww.zip")), getattr(lo[0], errwatch.ALARM, None)),
           [(m is not None, "AUTO-MAS 这一轮的运行日志" in outcome.text(m)) for sc in ("MaaEnd", "OK-WW") for m in (handle._verify_outcome(ev, mvr(sc)),)],
           (handle._verify_outcome(ev, mvr("MaaEnd", _write(vr / "e.log", ""))) is not None, "MAA 自己的日志" in mm, "AUTO-MAS 这一轮" in mm)),
          ((1, texts.ROUND_INCOMPLETE, True, None), [(True, True), (True, True)], (True, True, False)))


def _part_tape_and_logging():
    """Day tape hooks/redaction/cap/boundary, RelayLogHandler rotation, slice_log New Year, and _setup_logging error."""
    sys.path.insert(0, str(RELAY.parent / "scripts" / "mac")); os.environ.update(ARK_STATE_DIR=str(tmpdir()), ARK_MAS_PORT="36163"); _stub_pywin32()
    import boot_stages, redact
    from ark_relay import __main__ as relay_main
    from ark_relay.core import engine, statestore as logfile
    from ark_relay.features import banners, evidence, maintenance, redbutton as mas_client, selfcheck as tape, shutdown

    BJ = timezone(timedelta(hours=8)); bj = lambda *a: datetime(*a, tzinfo=BJ)
    class Clock(datetime):
        at = bj(2026, 10, 9, 8, 48, 56)
        @classmethod
        def now(cls, tz=None): return Clock.at.astimezone(tz) if tz else Clock.at.replace(tzinfo=None)
    class Resp(_Resp2): status = 200
    def serve(tbl):
        def uo(req, timeout=None, **k):
            u = req if isinstance(req, str) else req.full_url
            for p, a in tbl.items():
                if u.startswith(p):
                    if isinstance(a, BaseException): raise a
                    return Resp(a)
            raise urllib.error.URLError(ConnectionRefusedError(111, "refused"))
        return uo
    lns = lambda st, d: [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines()] if (p := st / "tape" / f"{d}.jsonl").exists() else []
    fresh = lambda at, am=None: (setattr(Clock, "at", at), (st := tmpdir()), tape.install(st, am), st)[3]
    def rsd(fn):
        try: fn(); return None
        except Exception as e: return e

    with _swap(tape, datetime=Clock):
        tape.uninstall(); st0 = Path(os.environ["ARK_STATE_DIR"]); tape.answer("mas", "/api/queue/get", body=b"{}"); tape.syslog((1074,), 60, [])
        require("pre-install no tape", not (st0 / "tape").exists())
        st, base, snap, qd = fresh(bj(2026, 10, 12, 10)), "http://127.0.0.1:36163", _snap_of([("MAA", "a", "运行")]), {"code": 200, "data": {"q": 1}}
        with _swap(maintenance, GET_PAUSE=0), _swap(urllib.request, urlopen=serve({
            base + "/api/queue/get": json.dumps(qd).encode(), base + "/api/dispatch/runtime-snapshot": json.dumps(snap).encode(),
            base + "/api/dispatch/start": urllib.error.HTTPError(base + "/api/dispatch/start", 500, "boom", {}, None),
            maintenance._URL: json.dumps({"code": 0, "data": {}}).encode(), "https://prts.wiki/": json.dumps({"parse": {"wikitext": {"*": "x"}}}).encode(),
            "https://endfield.hypergryph.com/": b"<html>ef</html>", "https://ak.hypergryph.com/api/news": json.dumps({"code": 0, "data": {"list": [], "end": True}}).encode()})):
            hk = (mas_client.mas_post("/api/queue/get", {"queueId": "q"}), (mas_client.mas_post("/api/queue/get", {"queueId": "q"}), getattr(rsd(lambda: mas_client.mas_post("/api/dispatch/start", {"mode": "x"})), "code", None))[1],
                  engine._automas_snapshot(), maintenance.update_hint(now=bj(2026, 10, 12, 10)), banners._json("https://prts.wiki/api.php?page=x", "ua"),
                  banners._text("https://endfield.hypergryph.com/v", "ua"), json.loads(maintenance._get("https://ak.hypergryph.com/api/news?category=NEWS&page=1"))["code"],
                  type(rsd(lambda: maintenance._get("https://nowhere.invalid/x", timeout=1))).__name__)
        xml = f"<Event xmlns='http://schemas.microsoft.com/win/2004/08/events/event'><System><Provider Name='User32'/><EventID>1074</EventID><TimeCreated SystemTime='{datetime.fromtimestamp(bj(2026, 10, 12, 9, 59, 1).timestamp(), timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.%f')}0Z'/><Channel>System</Channel><Computer>INS</Computer></System><EventData><Data Name='param1'>C:\\WINDOWS\\system32\\shutdown.exe (INS)</Data><Data Name='param7'>NT AUTHORITY\\SYSTEM</Data></EventData></Event>"
        sys.modules["win32evtlog"] = types.SimpleNamespace(EvtQueryChannelPath=1, EvtQueryReverseDirection=0x200, EvtRenderEventXml=1, EvtQuery=lambda *a: iter([xml]), EvtRender=lambda e, f: e, EvtNext=lambda q, n: tuple(x for _, x in zip(range(n), q, strict=False)))
        try: s_ok = shutdown.shutdown_event_xml(600); shutdown.shutdown_event_xml(600)
        finally: sys.modules.pop("win32evtlog", None)
        s_no, recs = shutdown.shutdown_event_xml(600), lns(st, "20261012"); q = recs[1]
        check("tape hooks & records",
              (hk, s_ok, s_no, [(r["kind"], r.get("path") or r.get("url") or "") for r in recs],
               (q["req"], q["status"], q["len"], q["json"], q["sha256"]),
               (recs[2]["status"], recs[2]["error"].split(":")[0], recs[6]["text"], recs[7]["status"], recs[9]["events"], recs[10]["error"].split(":")[0])),
              ((qd, 500, snap, "", {"parse": {"wikitext": {"*": "x"}}}, "<html>ef</html>", 0, "URLError"), [xml], None,
               [("boot", ""), ("mas", "/api/queue/get"), ("mas", "/api/dispatch/start"), ("mas", "/api/dispatch/runtime-snapshot"), ("web", maintenance._URL),
                ("web", "https://prts.wiki/api.php?page=x"), ("web", "https://endfield.hypergryph.com/v"), ("web", "https://ak.hypergryph.com/api/news?category=NEWS&page=1"),
                ("web", "https://nowhere.invalid/x"), ("syslog", ""), ("syslog", "")],
               ({"queueId": "q"}, 200, len(json.dumps(qd)), qd, hashlib.sha256(json.dumps(qd).encode()).hexdigest()),
               (500, "HTTPError", "<html>ef</html>", 200, [xml], "ModuleNotFoundError")))

        Clock.at = bj(2026, 10, 12, 11); tape.install(_write(tmpdir() / "sf", "x"))
        with _swap(maintenance, GET_PAUSE=0), _swap(urllib.request, urlopen=serve({base + "/api/queue/get": b'{"code": 200}'})):
            u1 = mas_client.mas_post("/api/queue/get"); stb = fresh(bj(2026, 10, 12, 11))
            with _swap(tape, _append=lambda *a: (_ for _ in ()).throw(OSError(28, "full"))):
                u2 = mas_client.mas_post("/api/queue/get"); tape.syslog((1074,), 60, ["<Event/>"]); tape.answer("web", "https://x.invalid/", body=b"\xff\xfe")
        lint = (RELAY.parent / "scripts" / "mac" / "lint-repo.sh").read_text(encoding="utf-8")
        ident = re.compile(re.search(r"^ID_RE='([^']+)'", lint, re.M).group(1).encode())
        str_ = fresh(bj(2026, 10, 12, 12)); akid, hook, uid = "AK" + "ID" + "Ab1" * 11, "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=" + "1a2b3c4d-" * 4, "\u7279\u5f81\u7801\uff1a123456789"
        bd = json.dumps({"link": f"x.zip?q-ak={akid}&q-signature={'ab' * 20}", "hook": hook, "Password": "hunter2hunter2", "MirrorChyanCDK": "x" * 20, "ocr": f"id {uid}", "keyword": "kept"}).encode()
        tape.answer("web", hook, req={"SendKey": "SCT" + "q" * 20}, body=bd); tape.answer("mas", "/api/x", body=("plain " + uid).encode())
        raw = (str_ / "tape" / "20261012.jsonl").read_bytes(); rr = [json.loads(x) for x in raw.decode().splitlines()][1]
        with _swap(tape, DAY_CAP_BYTES=2000):
            stc = fresh(bj(2026, 10, 12, 13))
            for i in range(40): tape.answer("mas", "/api/dispatch/runtime-snapshot", body=json.dumps({"i": i, "pad": "x" * 50}).encode())
            pc = stc / "tape" / "20261012.jsonl"; ks, sz = [r["kind"] for r in lns(stc, "20261012")], pc.stat().st_size
            tape.install(stc); tape.answer("mas", "/api/other", body=b"{}"); sz2 = pc.stat().st_size
        stp = tmpdir()
        for nm in ("20260920.jsonl", "20260929.jsonl", "20260930.jsonl", "20261011.jsonl", "notes.txt"): _write(stp / "tape" / nm, "{}\n")
        Clock.at = bj(2026, 10, 13, 0, 5); tape.install(stp)
        am = tmpdir(); _write(am / "config" / "queues.yaml", '{"Queue": 1, "Token": "abc"}'); stm = fresh(bj(2026, 10, 12, 23, 59, 50), am)
        for t_, b_ in (((2026, 10, 12, 23, 59, 50), b'{"a": 1}'), ((2026, 10, 12, 23, 59, 58), b'{"a": 1}'), ((2026, 10, 13, 0, 0, 1), b'{"a": 1}'),
                       ((2026, 10, 13, 0, 5), b'{"a": 1}'), ((2026, 10, 13, 0, 9), b'{"a": 2}'), (None, None), ((2026, 10, 13, 0, 10), b'{"a": 2}')):
            tape.install(stm, am) if t_ is None else (setattr(Clock, "at", bj(*t_)), tape.answer("mas", "/api/queue/get", body=b_))
        d12, d13, c3 = lns(stm, "20261012"), lns(stm, "20261013"), ["config"] * len(tape.CONFIG_FILES); chg = d13[1 + len(c3)]
        tape.uninstall()
        check("tape broken / redact / cap / prune / midnight",
              ((u1, u2, not (stb / "tape" / "20261012.jsonl").exists() or all(json.loads(x) for x in (stb / "tape" / "20261012.jsonl").read_text().splitlines())),
               ((tape.KEY_HINTS, tape.KEY_ALLOW, tape.MASK) == (redact.SECRET_KEY_HINTS, redact.SECRET_KEY_ALLOW, redact.MASK),
                [n for n, pat, _ in tape.SECRET_PATTERNS if n != "cos-signature" and re.search(pat, raw)], bool(ident.search(raw)),
                (rr["json"]["Password"], rr["json"]["MirrorChyanCDK"], rr["json"]["keyword"], rr["req"]["SendKey"]), rr["url"].endswith("key=REDACTED"), "UIDREDACT" in rr["json"]["ocr"], rr["sha256"] == hashlib.sha256(bd).hexdigest()),
               (ks.count("truncated"), ks[-1], sz <= 2200, sz2 == sz), sorted(p.name for p in (stp / "tape").iterdir()),
               ([r["kind"] for r in d12], [r["kind"] for r in d13], [(r["file"], r.get("json") or r["error"].split(":")[0]) for r in d12[1:4]], (chg["json"], chg["prev_seen"], chg["repeats"]), [r["kind"] for r in d13].count("config"), threading.active_count() <= 2)),
              (({"code": 200}, {"code": 200}, True), (True, [], False, (redact.MASK, redact.MASK, "kept", redact.MASK), True, True, True),
               (1, "truncated", True, True), ["20260930.jsonl", "20261011.jsonl", "20261013.jsonl", "notes.txt"],
               (["boot", *c3, "mas"], ["mas", *c3, "mas", "boot"], [("queues.yaml", {"Queue": 1, "Token": tape.MASK}), ("scripts.yaml", "FileNotFoundError"), ("plans.yaml", "FileNotFoundError")], ({"a": 2}, "2026-10-13T00:05:00.000+08:00", 1), len(c3), True)))

    # 2. RelayLogHandler + slice_log New Year + _setup_logging OSError
    ld = tmpdir(); h = logfile.RelayLogHandler(ld / "relay.log", max_bytes=2000, backups=2); h.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(name)s  %(message)s", "%m-%d %H:%M:%S"))
    src, lf, grab, rrot = logging.getLogger("ark.test_verify_maa"), logfile._log_logfile, Grab2(), h.rotate
    sp = (src.propagate, lf.propagate); src.propagate = lf.propagate = False; src.addHandler(h); lf.addHandler(h); lf.addHandler(grab)
    ws_, lk = (lambda: ((o := [m for lv, m in grab.recs if lv == logging.WARNING]), grab.recs.clear(), o)[2]), (lambda s, d: (_ for _ in ()).throw(PermissionError(32, "busy")))
    try:
        h.rotate = lk
        for i in range(60): src.warning("held %03d %s", i, "y" * 40)
        w1, txt = ws_(), (ld / "relay.log").read_text(encoding="utf-8"); h._retry_at = time.monotonic() - 1; src.warning("still"); w2 = ws_()
        h.rotate, h._retry_at = rrot, time.monotonic() - 1; src.warning("after"); w3, rok = ws_(), (ld / "relay.log.1").exists(); h.rotate = lk
        for i in range(60): src.warning("again %03d %s", i, "z" * 40)
        w4 = ws_()
    finally: src.removeHandler(h); lf.removeHandler(h); lf.removeHandler(grab); src.propagate, lf.propagate = sp; h.close()
    with _tz_shanghai():
        sdn = tmpdir(); sny = _write(sdn / "relay.log", "12-31 23:40:00 INFO before\n12-31 23:55:00 INFO old year\n  continuation\n01-01 00:05:00 INFO new year\n01-01 00:30:00 INFO after\n")
        tny = evidence.slice_log(sny, (datetime(2026, 12, 31, 23, 50).timestamp(), datetime(2027, 1, 1, 0, 20).timestamp()), sdn / "o1" / "relay.log").read_text(encoding="utf-8")
        sny.write_text("10-12 10:00:00 INFO a\n10-12 11:00:00 INFO b\n", encoding="utf-8")
        tord = evidence.slice_log(sny, (datetime(2026, 10, 12, 10, 30).timestamp(), datetime(2026, 10, 12, 11, 30).timestamp()), sdn / "o2" / "relay.log").read_text(encoding="utf-8")
    rlg, svh, sve, ep = logging.getLogger(), logging.getLogger().handlers[:], os.environ.get("ARK_LOG_FILE"), _write(tmpdir() / "nad", "x") / "relay.log"
    try:
        rlg.handlers.clear(); os.environ["ARK_LOG_FILE"] = str(ep); relay_main._setup_logging(verbose=False); e1 = relay_main.log_file_error()
        for x in rlg.handlers: x.close()
        rlg.handlers.clear(); os.environ["ARK_LOG_FILE"] = str(tmpdir() / "relay.log"); relay_main._setup_logging(verbose=False); e2 = relay_main.log_file_error()
    finally:
        for x in rlg.handlers: x.close()
        rlg.handlers[:] = svh; os.environ.pop("ARK_LOG_FILE", None) if sve is None else os.environ.__setitem__("ARK_LOG_FILE", sve)
    with _cap_log(boot_stages.log) as gb:
        relay_main._LOG_FILE_ERROR[0] = NotADirectoryError(20, "Not a directory", str(ep)); boot_stages._say_log_file_problem(boot_stages.log); wbs = [r.levelno for r in gb.records if "relay.log" in r.getMessage()]
        gb.records.clear(); relay_main._LOG_FILE_ERROR[0] = None; boot_stages._say_log_file_problem(boot_stages.log); wbs0 = list(gb.records)
    check("RelayLogHandler / slice_log / _setup_logging", ((len(w1), "轮转没成" in w1[0], sum(f"held {i:03d}" in txt for i in range(60)), "轮转没成" in txt, w2, rok, w3, len(w4)), (tuple(w in tny for w in ("old year", "continuation", "new year", "before", "after")), tord), (isinstance(e1, OSError), e2, wbs, wbs0)),
          ((1, True, 60, True, [], True, [], 1), ((True, True, True, False, False), "10-12 11:00:00 INFO b\n"), (True, None, [logging.WARNING], [])))


def _part_monthcard_gates_and_misc():
    """Monthcard, no-stamina-farm flag, revival gates, Kuro error codes, healthcheck annihilation, and setup-tasks."""
    _stub_pywin32()
    import ark_relay.features.banners as _b
    from ark_relay.core import config, plan, winproc
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.core.engine import Engine
    from ark_relay.core.notify import route_of
    from ark_relay.features import annihilation, automas_keeper, commands, okww_overlay, phone as mc, wuwa as P

    # 1. Monthcard
    D, s, s2, p, p2 = date(2026, 9, 26), tmpdir(), tmpdir(), tmpdir(), tmpdir()
    last, bare = (lambda sd, g, t=D: mc.status(sd, today=t)[g]["最后领取"]), (lambda sd, g, t=D: {k: v for k, v in mc.status(sd, today=t)[g].items() if k != "登记于"})
    a1, b1 = mc.apply(s, {"game": "明日方舟", "left": 3}, today=D), bare(s, "明日方舟")
    a2 = mc.apply(s, {"game": "明日方舟", "add": 2}, today=D)[1]
    mc.apply(s, {"game": "鸣潮", "add": 1}, today=D); mc.apply(s, {"game": "终末地", "left": 0}, today=date(2026, 9, 1)); eb = bare(s, "终末地")
    mc.apply(s, {"game": "终末地", "add": 1}, today=D); mc.apply(s2, {"game": "鸣潮", "left": 0}, today=D); mc.apply(s2, {"game": "鸣潮", "add": 1}, today=D)
    p1 = mc.apply(p, {"game": "鸣潮", "left": 3, "last": "2026-09-28", "at": "2026-09-25T18:30:00.123Z"}, today=D)[0]; ra = mc.status(p, today=D)["鸣潮"]["登记于"]
    ok_old, m_old = mc.apply(p, {"game": "鸣潮", "left": 1, "last": "2026-09-20", "at": "2026-09-25T18:00:00Z"}, today=D); l_old = last(p, "鸣潮")
    mc.apply(p, {"game": "鸣潮", "add": 1, "last": "2026-10-28", "at": "2026-09-25T19:00:00Z"}, today=D); l_new = last(p, "鸣潮")
    mc.apply(p, {"game": "鸣潮", "add": 1}, today=D); mc.apply(p2, {"game": "终末地", "add": 1, "at": "2026-09-25T15:30:00Z"}, today=D)
    rej_ok = all(mc.apply(sd, c, today=D)[0] is False and mc.status(sd, today=D) == bef for sd, c in (
        *((p, x) for x in ({"game": "鸣潮", "left": 3, "last": "9-28"}, {"game": "鸣潮", "left": 3, "last": "2029-01-01"}, {"game": "鸣潮", "left": 3, "at": "昨天"}, {"game": "鸣潮", "left": -1, "last": "2026-09-28"})),
        *((s, x) for x in ({"game": "原神", "left": 3}, {"game": "明日方舟"}, {"game": "明日方舟", "add": 1, "left": 3}, {"game": "明日方舟", "add": 0}, {"game": "明日方舟", "add": 13}, {"game": "明日方舟", "left": -1}, {"game": "明日方舟", "left": 401}, {"game": "明日方舟", "left": 2.5}, {"game": "明日方舟", "add": True})))
        for bef in (mc.status(sd, today=D),))
    n = tmpdir(); d0 = mc.due_notice(n, today=D); mc.apply(n, {"game": "明日方舟", "left": 6}, today=D); d6 = mc.due_notice(n, today=D)
    for g, l, dt in (("明日方舟", 5, D), ("鸣潮", 1, D), ("终末地", 0, date(2026, 9, 20))): mc.apply(n, {"game": g, "left": l}, today=dt)
    nt, nb = mc.due_notice(n, today=D); uns = mc.due_notice(n, today=D) is not None; mc.mark_sent(n, today=D)
    bc = tmpdir(); _write(bc / mc.FILE, "{坏"); emc, smc, amc = tmpdir(), [], [["Server酱"]]; mc.apply(emc, {"game": "鸣潮", "left": 2})
    fk = types.SimpleNamespace(state=types.SimpleNamespace(dir=emc), notifier=types.SimpleNamespace(send=lambda t, b: smc.append(t) or amc[0]))
    Engine._monthcard_notice(fk); Engine._monthcard_notice(fk); amc[0] = []; Engine._monthcard_notice(fk); Engine._monthcard_notice(fk)
    check("monthcard full lifecycle",
          ((a1, b1, a2, last(s, "鸣潮"), eb, last(s, "终末地"), last(s2, "鸣潮"), mc.apply(tmpdir(), {"game": "明日方舟", "left": "3"}, today=D)[0]),
           (p1, ra, ok_old, l_old, m_old.endswith("（已有更晚的登记，这条没改）"), l_new, last(p, "鸣潮"), "登记于" in mc.status(p, today=D)["鸣潮"], last(p2, "终末地"), rej_ok),
           (d0, d6, nt, nb, route_of(nt), uns, mc.due_notice(n, today=D), "鸣潮月卡还剩 0 天" in mc.due_notice(n, today=date(2026, 9, 27))[1], mc.due_notice(n, today=date(2026, 10, 2)),
            mc.status(bc, today=D), mc.apply(bc, {"game": "鸣潮", "left": 2}, today=D)[0], (bc / (mc.FILE + ".bad")).read_text(encoding="utf-8"), len(smc), "monthcard" in commands.REVERSIBLE)),
          (((True, "明日方舟月卡：最后一次领取 9 月 29 日"), {"最后领取": "2026-09-29", "还剩": 3, "已过期": False}, "明日方舟月卡：最后一次领取 11 月 28 日", "2026-10-25", {"最后领取": "2026-09-01", "还剩": -25, "已过期": True}, "2026-10-25", "2026-10-26", True),
           (True, "2026-09-26T02:30:00.123+08:00", True, "2026-09-28", True, "2026-10-28", "2026-11-27", True, "2026-10-24", True),
           (None, None, "💳 月卡快到期", "鸣潮月卡还剩 1 天，最后一次领取是 9月27日，记得续费。\n明日方舟月卡还剩 5 天，最后一次领取是 10月1日，记得续费。", "info", True, None, True, None, {}, False, "{坏", 3, True)))

    # 2. NO_STAMINA_FARM_FLAG, NO_TACET_FARM_FLAG, BOSS_MATERIAL_FILE & revival gates
    snf, fnf = tmpdir(), tmpdir() / "no-stamina-farm.flag"; os.environ["ARK_STATE_DIR"] = str(snf)
    ntf, bmf = tmpdir() / "no-tacet-farm.flag", tmpdir() / "ark-okww-boss-material.json"
    bit = lambda: plan._okww_farm_bit({"Which to Farm": "Simulation Domain"}, {"Simulation Domain": "模拟领域"})
    tbit = lambda: plan._okww_farm_bit({"Which to Farm": "Tacet Suppression", "Which Tacet Suppression to Farm": 1}, {})
    with _swap(config, NO_STAMINA_FARM_FLAG=str(fnf), NO_TACET_FARM_FLAG=str(ntf), BOSS_MATERIAL_FILE=str(bmf)):
        l0 = bit(); fnf.touch(); l1, onv = bit(), config.no_stamina_farm(); fnf.unlink()
        (snf / "no-stamina-farm.flag").touch(); ign = config.no_stamina_farm(); (snf / "no-stamina-farm.flag").unlink()
        ntf.touch(); lt_off = tbit()
        bmf.write_text('{"target": "安娜", "row": "共鸣者突破材料"}', encoding="utf-8"); lt_boss = tbit()
        bmf.unlink(); ntf.unlink()
        nf_res = ((l0.startswith("体力刷"), "不刷体力" in l0), (onv, l1.startswith("体力刷"), all(w in l1 for w in ("今天不刷体力", "上限", "关掉这个开关才恢复"))), (config.no_stamina_farm(), bit().startswith("体力刷"), ign), ("无音区刷取已关闭" in lt_off, "强敌·安娜共鸣者突破材料" in lt_boss and "无音区已关" in lt_boss))
    nso = {}; exec(compile(okww_overlay.source_text(), "ark_overrides.py", "exec"), nso)
    psn = lambda nms: (lambda: (winproc.ProcState.ALIVE if nms else winproc.ProcState.GONE, [winproc.ProcInfo(i + 1, nm, "", (), 1.0) for i, nm in enumerate(nms)]))
    unk = lambda: (winproc.ProcState.UNKNOWN, [])
    rg = []
    for sfn, fn in ((psn(["AUTO-MAS-Setup.exe"]), automas_keeper._installer_running), (psn(["explorer.exe"]), automas_keeper._installer_running),
                    (unk, automas_keeper._installer_running), (unk, automas_keeper._automas_shell_running),
                    (psn(["AUTO-MAS.exe"]), automas_keeper._automas_shell_running), (psn(["explorer.exe"]), automas_keeper._automas_shell_running)):
        with _swap(winproc, snapshot=sfn): rg.append(fn())
    check("no-stamina-farm, no-tacet-farm & revival gates",
          (nf_res, (re.findall(r'^NO_STAMINA_FLAG = r"([^"]+)"', okww_overlay.source_text(), re.M), nso.get("NO_STAMINA_FLAG"), nso.get("NO_TACET_FLAG")), rg, automas_keeper.SHELL_GRACE_SECONDS >= 600),
          (((True, False), (True, False, True), (False, True, False), (True, True)), ([config.NO_STAMINA_FARM_FLAG], config.NO_STAMINA_FARM_FLAG, config.NO_TACET_FARM_FLAG), [True, False, None, True, True, False], True))

    # 3. Kuro errors, healthcheck annihilation, setup-tasks.ps1
    ERR, NOW = {"code": 1511, "msg": "系统繁忙", "data": None}, datetime(2026, 10, 13, 12, 0)
    off = lambda u, *a, **k: (_ for _ in ()).throw(OSError("offline"))
    def kr(fn):
        try: fn(); return ""
        except P.KuroAnswerProblem as e: return str(e)
    def kw(run, words):
        with _cap_log(_b.log) as g, _swap(_b, _json=_b._json, _text=_b._text):
            try: run()
            except Exception: pass
            return any(words in r.getMessage() for r in g.records)
    posts = {"code": 200, "data": {"list": [{"postTitle": "[某池]角色活动唤取", "postId": "9", "publishTime": int(datetime(2026, 10, 1).timestamp() * 1000)}]}}
    end_r, home, tdk = [], json.loads(_fx("wuwa_home.json").read_text(encoding="utf-8")), tmpdir()
    with _swap(_b, _json=lambda u, *a, **k: ERR if u.endswith("/homepage/getPage") else off(u), _text=off):
        whp = kr(lambda: _b._wuwa(NOW, notes={}, trace=_b.Trace.new()))
    two = {"code": 200, "data": {"list": [{"postTitle": "[甲]角色活动唤取", "postId": "1", "publishTime": 2}, {"postTitle": "[乙]角色活动唤取", "postId": "2", "publishTime": 1}]}}
    gp = {"code": 200, "data": {"postDetail": {"postContent": [{"contentType": 1, "content": "甲的正文"}]}}}
    wp2 = kr(lambda: P.update_wuwa_history(tdk, NOW, article_get=lambda u: "[]", get=lambda p_, pl: two if p_ == P._KURO_NEWS else gp if pl["postId"] == "1" else ERR))
    hc_src = RELAY.parent / "scripts" / "mac" / "lib" / "healthcheck.py"; hc_ns: dict = {}
    fnd = [n for n in ast.parse(hc_src.read_text(encoding="utf-8")).body if isinstance(n, ast.FunctionDef) and n.name in {"game_week", "annihilation_check"}]
    exec(compile(ast.Module(body=fnd, type_ignores=[]), str(hc_src), "exec"), hc_ns); ac, W = hc_ns["annihilation_check"], "2026-W41"
    with _tz_shanghai():
        gws = [hc_ns["game_week"](t.timestamp()) == annihilation.week_key(t) for t in (datetime(2026, 10, 5, 3, 59, tzinfo=SERVER_TZ), datetime(2026, 10, 5, 4, 1, tzinfo=SERVER_TZ), datetime(2026, 1, 7, 12, 0, tzinfo=SERVER_TZ))]
    ps1 = (RELAY.parent / "scripts" / "windows" / "setup-tasks.ps1").read_text(encoding="utf-8"); ver = ps1[ps1.find('"--- verify ---"'):]
    lt, ls = re.findall(r'"([^"]+)"', re.findall(r'foreach \(\$t in @\(([^)]*)\)\)', ver)[0]), re.findall(r'"([^"]+)"', re.findall(r'foreach \(\$s in @\(([^)]*)\)\)', ver)[0])
    check("kuro errors / healthcheck / setup-tasks",
          ((P.kuro_checked({"code": 200, "data": {"list": []}}, "x"), P.kuro_checked({"data": {"list": []}}, "x"), "code=1511" in kr(lambda: P.kuro_checked(ERR, "x")),
            "code=1511" in kr(lambda: P._kuro_gacha("3.7", "某池", NOW, lambda p_, pl: ERR)), "帖子 9" in kr(lambda: P._kuro_gacha("3.7", "某池", NOW, lambda p_, pl: posts if p_ == P._KURO_NEWS else ERR)),
            kw(lambda: end_r.append(P._wuwa_first_half_end("3.8", NOW, None, _b.Trace.new(), lambda p_, pl: ERR, None)), "库街区唤取公告取不到"), end_r, "/wiki/core/homepage/getPage" in whp,
            kw(lambda: (setattr(_b, "_json", lambda u, *a, **k: home if u.endswith("/homepage/getPage") else ERR if u.endswith("/getEntryDetail") else off(u)), setattr(_b, "_text", off), _b._wuwa(NOW, notes={}, trace=_b.Trace.new())), "查不到名字"),
            "code=1511" in kr(lambda: P.update_wuwa_history(tdk, NOW, get=lambda p_, pl: ERR, article_get=lambda u: "[]")), "帖子 2" in wp2, sorted(json.loads((tdk / "banners" / "ww-notices.json").read_text(encoding="utf-8"))["text"])),
           ([ac({"Annihilation": sw}, dt, W)[0] for sw, dt in (("Annihilation", {"AnnihilationCompletedWeek": "2026-W40"}), ("Annihilation", {"AnnihilationCompletedWeek": W}), ("Close", {"AnnihilationCompletedWeek": "2026-W40"}), ("Close", {}), ("Close", {"AnnihilationCompletedWeek": W}))],
            "'Close'" in ac({"Annihilation": "Close"}, {}, W)[1], gws),
           ("AUTO-MAS_AutoStart" in lt, "\\ArkRelay\\main" in lt, "ArkRelayWatchdog" in ls, '-ne "Running"' in ver)),
          (({"code": 200, "data": {"list": []}}, {"data": {"list": []}}, True, True, True, True, [None], True, True, True, True, ["1"]),
           ([True, True, False, False, True], True, [True, True, True]), (True, True, True, True)))


if __name__ == "__main__":
    sys.exit(run_parts([
        _part_maa_verify_and_drops, _part_maa_config_unreachable_and_master, _part_maa_start_watchdog, _part_collector_and_episodes,
        _part_activity_and_okww_weekly, _part_okww_outcome_nest_and_m6, _part_gamelog_errors, _part_flush_undone_and_verdict,
        _part_tape_and_logging, _part_monthcard_gates_and_misc]))
