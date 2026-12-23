"""Weekly annihilation, sanity plan, weekly boss, garden, nightmare nest, and WuWa tables."""
from __future__ import annotations

# ruff: noqa: PLC0415
import json
import logging
import os
import shutil
import subprocess
import sys
import types
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path, PureWindowsPath
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from _fakes import Grab2, Notes, Notes2, Notes5, _Lines, _LogGrab, _NoSource, _Resp, _stub_win32
from _parts import check, copy_automas_yaml, dump_yaml, fails, fx_dir, mas_queue, mas_script, run_parts, tmpdir, write_mas_yaml

_WIN32 = ("win32serviceutil", "win32service", "win32event", "win32api", "win32con", "win32file",
          "servicemanager", "win32process", "win32security", "win32ts", "win32profile", "wmi", "pythoncom")


def _fx(*parts) -> Path:
    return fx_dir(Path(__file__), "fixtures").joinpath(*parts)


def _rjson(f: Path):
    return json.loads(f.read_text(encoding="utf-8"))


def _wjson(f: Path, obj, **kw) -> Path:
    f.write_text(json.dumps(obj, **kw), encoding="utf-8")
    return f


def _quiet_env(state: Path) -> None:
    os.environ.update(ARK_STATE_DIR=str(state), SERVERCHAN_KEY="", WECOM_CORPID="", WECOM_SECRET="",
                      WECOM_BOT_URL="", ARK_PHONE_TOPIC="")


def _cfgdir(automas: Path, sid: str = "sid") -> Path:
    """<automas>/data/<sid>/Default/ConfigFile, made."""
    d = automas / "data" / sid / "Default" / "ConfigFile"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _master(automas: Path, data: dict) -> Path:
    """`data` as the MaaEnd master <automas>/data/59da8762/Default/ConfigFile/mxu-MaaEnd.json."""
    return _wjson(_cfgdir(automas, "59da8762") / "mxu-MaaEnd.json", data, ensure_ascii=False)


def _plan_master(automas: Path, *, ps_on: bool, ess_on: bool, daily: bool = True, protoset: bool = True) -> Path:
    """A small master: [DailyRewards,] ProtocolSpace (Promotions[, Protoset]) and AutoEssence (VFTheHub)."""
    ps = {"ProtocolSpaceTab": {"type": "select", "caseName": "OperatorProgression"},
          "OperatorProgression": {"type": "select", "caseName": "Promotions"}}
    if protoset:
        ps["PromotionsRewardsSetOption"] = {"type": "select", "caseName": "Protoset"}
    tasks = [{"id": "a1", "taskName": "DailyRewards", "enabled": True, "optionValues": {}}] if daily else []
    tasks += [{"id": "a2", "taskName": "ProtocolSpace", "enabled": ps_on, "optionValues": ps},
              {"id": "a3", "taskName": "AutoEssence", "enabled": ess_on, "optionValues": {
                  "AutoEssenceChooseLocation": {"type": "checkbox", "caseNames": ["VFTheHub"]}}}]
    return _master(automas, {"instances": [{"id": "automas", "name": "AUTO-MAS", "tasks": tasks}]})


def _maaend_automas(automas: Path, master: Path, automas_fx: Path, maaend: Path, edit) -> Path:
    """An AUTO-MAS dir holding the MaaEnd master `master`, each of its tasks passed through
    `edit`, whose scripts.yaml points the MaaEnd script at `maaend`."""
    from ark_relay.core import mastercfg
    data = _rjson(master)
    for t in data["instances"][0]["tasks"]:
        edit(t)
    _master(automas, data)
    copy_automas_yaml(automas_fx.parent, automas)
    sc = automas / "config" / "scripts.yaml"
    d = mastercfg.read(sc)
    for _entry, node in mastercfg.iter_nodes(d):
        info = node.get("Info") or {}
        if "maaend" in str(info.get("Path", "")).lower():
            info["Path"] = str(maaend)
    sc.write_text(dump_yaml(d), encoding="utf-8")
    return automas


def _offline(url, *a, **k):
    raise OSError(f"offline: {url}")


def _fake_skland(skland, calls: list, reading: dict) -> dict:
    """Skland's login and annihilation read (for mock.patch.multiple): each call is noted in
    `calls`; the read answers `reading["value"]`, and the login raises when `reading["raise"]` is set."""

    def fake_login(token, d_id=""):
        calls.append("login")
        if reading.get("raise"):
            raise skland.SklandError("boom")
        return object()

    def fake_anni(cred):
        calls.append("info")
        return dict(reading["value"])

    return {"login": fake_login, "arknights_annihilation": fake_anni}


_SKIP = {"annihilation": True, "annihilation_no_entry": True, "annihilation_done": False}


def _skland_ts(hh, mm, ss=0) -> int:
    from ark_relay.core.config import SERVER_TZ
    return int(datetime(2026, 11, 16, hh, mm, ss, tzinfo=SERVER_TZ).timestamp())


def _full(ts) -> dict:
    return {"current": 1800, "total": 1800, "store_ts": ts}


class _SklandEng:
    """An engine with a Skland token, 2026-11-16's ledger `ledger`, and the ledger marks it took."""

    def __init__(self, ledger=None, token="t"):
        self.cfg = type("Cfg", (), {"skland_token": token})()
        self.ledger = [] if ledger is None else ledger
        self.marks = []
        eng = self

        class St:
            def read_ledger(st, day):
                return eng.ledger if day == "2026-11-16" else []

            def mark_raw(st, day, run_id, key, value):
                eng.marks.append((day, run_id, key))
                for e in eng.ledger:
                    if e["run_id"] == run_id:
                        e["raw"][key] = value
                return True
        self.state = St()


def _part_annihilation_no_progress():
    """Annihilation without a progress line is not "done for the week"."""
    from ark_relay.features import collector_maa
    from ark_relay.features import handle
    from ark_relay.core import ledger as core
    from ark_relay.core.config import SERVER_TZ, RunRecord

    FX = _fx("maa-annihilation-2026-09-21", "MAA-17-30-02.log")
    TMP = tmpdir()
    real = FX.read_text(encoding="utf-8")
    # The fight block runs from the 「开始行动」 line through the 「剿灭模式」 line
    # (开始行动 / 理智 / 掉落统计 / drops / 剿灭模式); cut it out by content, not line
    # number - the file mixes line endings.
    a = real.rfind("\n", 0, real.index("开始行动 1 次, -25理智")) + 1
    b = real.index("\n", real.index("剿灭模式 : 1800 / 1800")) + 1
    unfought = TMP / "MAA-unfought.log"
    unfought.write_text(real[:a] + real[b:], encoding="utf-8")

    print("[真日志 09-21：打满那周照样打一把，有进度行]")
    full = collector_maa.parse_maa_log(FX)
    check("认出是剿灭", full.get("annihilation"), True)
    check("进度 1800/1800", full.get("annihilation_progress"), [1800, 1800])
    check("打满 = 完成", full.get("annihilation_done"), True)

    print("\n[没打（09-14 那种）：没有进度行、没花理智]")
    got = collector_maa.parse_maa_log(unfought)
    check("认出是剿灭", got.get("annihilation"), True)
    check("没有进度", got.get("annihilation_progress"), None)
    check("没花理智", got.get("sanity_spent"), None)
    check("不算完成", got.get("annihilation_done"), False)

    print("\n[consequence: a successful run never books annihilation in the relay]")

    class Gate:
        calls = 0

        def on_success(self, now=None):
            self.calls += 1
            return "closed"

    class Boss:
        def on_success(self, now=None):
            return ""

    class Eng:
        def __init__(self):
            self._annihilation, self._weeklyboss, self._garden, self.notifier = Gate(), Boss(), None, Notes()

    t = datetime(2026, 9, 14, 9, 2, tzinfo=SERVER_TZ)
    for label, raw in (("unfought run", got), ("full run", full)):
        eng = Eng()
        rec = RunRecord(run_id="2026-09-14/arknights/MAA-05-00-01", script="MAA", user="arknights",
                        started=t, finished=t, ok=True, raw=dict(raw))
        handle._weekly_gates(eng, rec)
        check(f"{label}: annihilation gate not asked", eng._annihilation.calls, 0)
        check(f"{label}: nothing sent", eng.notifier.sent, [])

    print("\n[日报：没进度行不写「此前已完成」]")
    e = {"run_id": "2026-09-14/arknights/MAA-05-00-01", "script": "MAA", "user": "u", "ok": True,
         "started": t.isoformat(), "finished": t.isoformat(), "duration_known": True,
         "transitional": False, "failed_tasks": [], "raw": got, "drops": {}, "recruits": {},
         "sanity": None, "sanity_full_at": ""}
    _, body = core.format_daily("2026-09-14", [e])
    check("不说已完成", "此前已完成" in body, False)
    check("白名单日报不写没读到进度", "没读到剿灭进度" in body, False)

    # Counter-examples kept from the other audit team's test (relay2-patchC-1005):
    # a progress line below the cap is "not done", and the ledger rows this fix is
    # about really are the no-progress, sanity-short shape.
    print("\n[真日志 09-07 截到 1480/1800：有进度但没满]")
    REAL0907 = fx_dir(Path(__file__), "replay") / "2026-09-07" / "arknights" / "MAA-05-00-00.log"
    lines0907 = REAL0907.read_text(encoding="utf-8").splitlines(keepends=True)
    cut = next(i for i, l in enumerate(lines0907) if "剿灭模式 : 1480 / 1800" in l)
    partial = TMP / "MAA-partial.log"
    partial.write_text("".join(lines0907[:cut + 1]), encoding="utf-8")
    part = collector_maa.parse_maa_log(partial)
    check("进度 1480/1800", part.get("annihilation_progress"), [1480, 1800])
    check("没满 = 没完成", part.get("annihilation_done"), False)
    _, body = core.format_daily("2026-09-14", [dict(e, raw=part)])
    check("日报写中性进度（无 ⚠️ 报警词）", ("本周剿灭进度 1480/1800" in body, "⚠️" in body), (True, False))
    _, body = core.format_daily("2026-09-14", [dict(e, raw=full)])
    check("打满的日报写已打满", "本周剿灭已打满（1800/1800）" in body, True)

    print("\n[09-14 账本 1-3 行就是这个形状：理智不够、没有进度、却记成完成]")
    LEDGER = _fx("ledger-2026-09-14", "ledger.jsonl")
    old = [json.loads(x) for x in LEDGER.read_text(encoding="utf-8").splitlines()[:3]]
    check("三行都是理智 17/25、没有进度",
          all(r["raw"].get("maa_sanity_short") == {"have": 17, "cost": 25}
              and not r["raw"].get("annihilation_progress") for r in old), True)
    check("三行当时都被记成完成", [r["raw"].get("annihilation_done") for r in old], [True, True, True])


def _part_annihilation_not_healed_by_routine():
    """A Routine success does not heal an Annihilation failure; a locked 代理指挥 is named."""
    _quiet_env(tmpdir() / "state")
    from ark_relay.features import handle
    from ark_relay.features import outcome
    from ark_relay.features import makeup
    from ark_relay.core import texts
    from ark_relay.core import engine as eng_mod
    from ark_relay.core import ledger as ledger_report
    from ark_relay.core.config import SERVER_TZ, Config, RunRecord
    from ark_relay.core.ledger import State

    AUTOMAS = tmpdir()
    write_mas_yaml(
        AUTOMAS,
        scripts=[mas_script("s-MAA", "MaaConfig", {"Info": {"Name": "MAA", "Path": r"D:\ark\MAA"}})],
        queues=[mas_queue("q0", {"Name": "早班", "TimeEnabled": True},
                          times=[("t0", {"Enabled": True, "Time": "09:00"})], items=[("i0", {"ScriptId": "s-MAA"})])],
    )
    DAY = datetime.now(tz=SERVER_TZ).replace(hour=0, minute=0, second=0, microsecond=0)

    def at(hh, mm=0, ss=0):
        return DAY.replace(hour=hh, minute=mm, second=ss)

    def build():
        cfg = Config()
        cfg.state_dir = tmpdir()
        cfg.automas_dir = AUTOMAS
        cfg.maa_dir = None
        e = eng_mod.Engine(cfg, source=_NoSource(), state=State(cfg.state_dir), notifier=Notes5())
        e._scripts_running = lambda: False
        e._script_running = lambda name: False
        e._unfinished_queues = lambda now, entries: []
        e._deferred_update_busy = lambda: False
        e._verify_outcome = lambda r: None
        e._archive_maaend_evidence = lambda r: None
        e._maintenance_today = lambda game: False
        return e

    def rec(started, minutes, ok, annihilation, failed=None):
        raw = {"annihilation": True, "fight_count": 0} if annihilation else {}
        if annihilation and ok:   # what collector_maa reads off a full annihilation week
            raw.update(fight_count=1, annihilation_progress=[1800, 1800], annihilation_done=True)
        return RunRecord(run_id=f"{started:%Y-%m-%d}/arknights/MAA-{started:%H-%M-%S}", script="MAA", user="arknights",
                         started=started, finished=started + timedelta(minutes=minutes), ok=ok,
                         failed_tasks=[] if ok else list(failed or ["剿灭作战"]), raw=dict(raw))

    def alarms(e):
        return [(t, b) for t, b, a in e.notifier.sent if a]

    handle._ship_evidence = lambda eng, r: ""
    handle._weekly_gates = lambda eng, r: None

    LOCKED_LOG = ("[2026-10-26 09:02:38.378][INF] Start Task Chain: StartUp\n"
                  "[2026-10-26 09:02:39.816][TRC] asst::PipelineAnalyzer::analyze | MatchTemplate Annihilation@UnableToAgent2\n"
                  "[2026-10-26 09:02:40.343][INF] Assistant::append_callback | TaskChainError {\"taskchain\":\"Fight\"}\n")

    print("[the asst.log line marks a locked 代理指挥]")
    check("Annihilation@UnableToAgent2 is a locked proxy", outcome.maa_annihilation_no_proxy(LOCKED_LOG))
    check("a plain fight failure is not", outcome.maa_annihilation_no_proxy("TaskChainError {\"taskchain\":\"Fight\"}"), False)

    print("\n[three Annihilation failures, then a Routine success: not healed, the group hears it]")
    e = build()
    handle._maa_app_log = lambda maa_dir, started, until=None: LOCKED_LOG
    fails_in = [rec(at(9, 0, 57), 2, False, True), rec(at(9, 2, 41), 2, False, True), rec(at(9, 4, 51), 2, False, True)]
    for r in fails_in:
        handle._handle(e, r)
    check("the last Annihilation failure is held", (e._pending.get(("MAA", "arknights")) or fails_in[0]).run_id,
          fails_in[-1].run_id)
    check("…marked as a locked proxy", bool((e._pending[("MAA", "arknights")].raw or {}).get("annihilation_no_proxy")))
    handle._maa_app_log = lambda maa_dir, started, until=None: ""
    handle._handle(e, rec(at(9, 6, 56), 17, True, False))
    check("the Routine success left it held (no _recovered bypass)",
          (("MAA", "arknights") in e._pending, hasattr(e, "_recovered")), (True, False))
    check("…and the ledger's later success skips the Routine run", handle._later_success(e, fails_in[-1]), "")
    e._flush_pending()
    makeup.maybe_run(e, at(9, 30))
    e._flush_pending()
    got = alarms(e)
    check("one alarm reached the group", len(got), 1)
    check("…counting the three Annihilation tries, not the Routine round", any("重试 3 次" in b for _, b in got))
    check("…it says 代理指挥 is locked", any(texts.ANNIHILATION_NO_PROXY in b for _, b in got))
    check("…nothing held afterwards", ("MAA", "arknights") in e._pending, False)

    print("\n[the daily report: whitelist-only, no bare failure rows or 补跑成功 leaked into report]")
    entries = e.state.read_ledger(f"{DAY:%Y-%m-%d}")
    d_title, d_body = ledger_report.format_daily(f"{DAY:%Y-%m-%d}", entries, shifts=[("早班", "09:00")])
    check("daily report omits failed annihilation row and 没跑成/补跑成功",
          ("没跑成" in d_title or "没跑成" in d_body, "补跑成功" in d_body), (False, False))

    print("\n[an Annihilation success settles a held Annihilation failure via group alert, not _recovered]")
    e = build()
    handle._handle(e, rec(at(9, 0, 57), 2, False, True))
    handle._handle(e, rec(at(9, 3, 0), 15, True, True))
    check("settled from _pending immediately (no _recovered bucket)",
          (("MAA", "arknights") in e._pending, hasattr(e, "_recovered")), (False, False))
    e._flush_pending()
    check("original failure pushed to group as retried-then-ok (not buried in daily report)",
          any("中途失败过，重试后成功" in t for t, _ in alarms(e)), True)

    print("\n[audit 11-08 B-04: the daily report's retry notes keep the two jobs apart too]")
    _ann = {"run_id": "d/arknights/MAA-05-00-00", "script": "MAA", "user": "arknights", "ok": False,
            "started": "2026-10-26T05:00:00+08:00", "failed_tasks": ["MAA 运行超时"], "raw": {"annihilation": True}}
    _rou = {"run_id": "d/arknights/MAA-06-00-00", "script": "MAA", "user": "arknights", "ok": True,
            "started": "2026-10-26T06:00:00+08:00", "failed_tasks": [], "raw": {"tasks_done": ["基建换班"]}}
    check("a Routine success is not the retry of a timed-out Annihilation", ledger_report.retried_notes([_ann, _rou]), {})
    _ann2 = dict(_rou, run_id="d/arknights/MAA-07-00-00", started="2026-10-26T07:00:00+08:00",
                 raw={"annihilation": True, "tasks_done": []})
    check("a later Annihilation success is", list(ledger_report.retried_notes([_ann, _rou, _ann2])), [_ann["run_id"]])


def _part_annihilation_status():
    """Annihilation (剿灭) weekly status, read from AUTO-MAS (hand-over item 13, 2026-10-11)."""
    os.environ["ARK_MAS_PORT"] = "36163"   # config.mas_base(); the fake below answers only there
    from ark_relay.features import annihilation as A
    from ark_relay.features import errwatch
    from ark_relay.core.config import SERVER_TZ

    CAP = _Lines()
    logging.getLogger(errwatch.ARK).addHandler(CAP)
    logging.getLogger(errwatch.ARK).setLevel(logging.DEBUG)
    MAA_SID, MAA_UID = "8e4f0b4a-maa-script", "c2d1a0f3-maa-user"
    END_SID, END_UID = "59da8762-maaend-script", "a7b6c5d4-maaend-user"
    MON_0846 = datetime(2026, 10, 5, 8, 46, 3, tzinfo=SERVER_TZ)
    MON_0300 = datetime(2026, 10, 5, 3, 0, tzinfo=SERVER_TZ)

    print("[week marker: the one AUTO-MAS writes]")
    check("10-05 08:46 is W41", A.week_key(MON_0846), "2026-W41")
    check("10-05 03:00 still belongs to W40 (reset is 04:00)", A.week_key(MON_0300), "2026-W40")
    check("single-digit week is zero-padded like AUTO-MAS's",
          A.week_key(datetime(2026, 1, 7, 12, 0, tzinfo=SERVER_TZ)), "2026-W02")

    class Backend:
        """AUTO-MAS's backend as seen through urlopen."""

        def __init__(self, user, mode="up"):
            self.mode = mode
            self.calls = []
            self.scripts = {MAA_SID: {"Info": {"Name": "MAA", "Path": "D:\\ark\\maa"}},
                            END_SID: {"Info": {"Name": "MaaEnd", "Path": "D:\\ark\\maaend"}}}
            self.users = {MAA_SID: {MAA_UID: user}, END_SID: {END_UID: {"Info": {"Name": "endfield"}}}}

        def urlopen(self, req, timeout=None):
            url = req.full_url
            assert url.startswith("http://127.0.0.1:36163/"), url
            path = url[len("http://127.0.0.1:36163"):]
            body = json.loads((req.data or b"{}").decode())
            self.calls.append(path)
            if self.mode == "down":
                raise urllib.error.URLError(ConnectionRefusedError(61, "Connection refused"))
            if self.mode == "hung":
                raise TimeoutError("timed out")
            if path == "/api/scripts/get":
                if self.mode == "no_maa":
                    return _Resp({"data": {END_SID: self.scripts[END_SID]}})
                return _Resp({"data": self.scripts})
            if path == "/api/scripts/user/get":
                return _Resp({"data": self.users.get(body["scriptId"], {})})
            raise AssertionError(f"the status read must not call {path}")

    def user(week, switch="Annihilation"):
        return {"Info": {"Name": "arknights", "IfQuickConfig": True}, "Task": {"Annihilation": switch},
                "Data": {"AnnihilationCompletedWeek": week}}

    def world(backend_user, file_user=None, mode="up"):
        root = tmpdir()
        automas = root / "automas"
        write_mas_yaml(automas, scripts=[
            mas_script(MAA_SID, "MaaConfig", {"Info": {"Name": "MAA", "Path": "D:\\ark\\maa"}},
                       users=[(MAA_UID, file_user or backend_user)]),
            mas_script(END_SID, "MaaEndConfig", {"Info": {"Name": "MaaEnd", "Path": "D:\\ark\\maaend"}},
                       users=[(END_UID, {"Info": {"Name": "endfield"}})])])
        be = Backend(backend_user, mode)
        urllib.request.urlopen = be.urlopen
        return A.WeeklyGate(root / "state", automas), be

    def read_warns():
        return [m for lv, m in CAP.lines if lv == "WARNING" and "读不出方舟账号的设置" in m]

    print("\n[AUTO-MAS recorded this week: done, and the line says so]")
    g, be = world(user("2026-W41"))
    check("settings", g.settings(MON_0846), {"本周已完成": True, "当前": "Annihilation"})
    check("week_line", g.week_line(MON_0846), "明日方舟 · 剿灭：本周已打满，暂停到下周一")
    check("reads only (no update call)", [c for c in be.calls if "update" in c], [])

    print("\n[recorded last week: not done, the switch is named]")
    g, be = world(user("2026-W40", "Chernobog@Annihilation"))
    check("settings", g.settings(MON_0846), {"本周已完成": False, "当前": "Chernobog@Annihilation"})
    check("week_line", g.week_line(MON_0846), "明日方舟 · 剿灭：本周还没打满，开关开着（Chernobog@Annihilation）")
    check("Monday 03:00 still counts W40 as this week", g.settings(MON_0300)["本周已完成"], True)

    print("\n[switch off (Close), week not done: the line says off, and the boot alarms]")
    g, be = world(user("2026-W40", "Close"))
    check("week_line says the switch is off, not on",
          g.week_line(MON_0846), "明日方舟 · 剿灭：本周还没打满，开关关着，这周不会打")
    line = g.switch_off_line(MON_0846)
    check("switch_off_line names it", ("开关是关闭" in line, "不会把它打开" in line), (True, True))
    check("…in plain words (texts gate)", A.texts.plain(line), [])

    class Engine:
        _annihilation, _garden, _weeklyboss = g, None, None

    for name in ("win32event", "win32api", "win32con", "win32file", "win32process",
                 "win32security", "win32ts", "win32profile", "wmi", "pythoncom"):
        sys.modules.setdefault(name, types.ModuleType(name))
    import boot_stages
    CAP.lines.clear()
    n = Notes2()
    g._status = lambda now=None, _s=g._status: _s(MON_0846)
    boot_stages._stage_annihilation(Engine(), n, logging.getLogger(errwatch.ARK + ".boot"))
    check("one group alarm at boot", [(t, a) for t, _b, a in n.sent], [(A.texts.ANNIHILATION_OFF, True)])
    check("one WARNING logged", len([m for lv, m in CAP.lines if lv == "WARNING" and "剿灭" in m]), 1)
    check("the setting is not written", [c for c in be.calls if "update" in c], [])

    for label, u, mode in (("switch off but this week done (AUTO-MAS's own skip): no alarm", user("2026-W41", "Close"), "up"),
                           ("switch on, not done: no alarm", user("2026-W40", "Annihilation"), "up"),
                           ("unreadable: not this alarm", user("2026-W40", "Close"), "hung")):
        print(f"\n[{label}]")
        g, be = world(u, mode=mode)
        check("no alarm line", g.switch_off_line(MON_0846), "")

    print("\n[never recorded: not done]")
    g, be = world({"Info": {"Name": "arknights"}, "Task": {"Annihilation": "Annihilation"}})
    check("no Data section -> not done", g.settings(MON_0846)["本周已完成"], False)

    print("\n[backend down: the file is safe and read]")
    g, be = world(user("2026-W40"), file_user=user("2026-W41"), mode="down")
    check("refused connection -> ScriptConfig.json", g.settings(MON_0846), {"本周已完成": True, "当前": "Annihilation"})

    print("\n[backend up but not answering properly: no stale file value, said once]")
    A._READ_SAID.clear()
    CAP.lines.clear()
    g, be = world(user("2026-W40"), file_user=user("2026-W41"), mode="hung")
    check("hung backend: not the file's stale week (unknown)", g.settings(MON_0846), {"本周已完成": None, "当前": ""})
    check("…and the line says it could not read", g.week_line(MON_0846), "明日方舟 · 剿灭：读不到调度程序记的本周进度")
    check("one WARNING for two reads", len(read_warns()), 1)
    g, be = world(user("2026-W41"), mode="no_maa")
    check("backend answers without MAA: not the file either", g.settings(MON_0846)["本周已完成"], None)

    print("\n[machine going down: the backend is not asked, the file is read, nothing warned]")
    A._READ_SAID.clear()
    CAP.lines.clear()
    g, be = world(user("2026-W40"), file_user=user("2026-W41"), mode="up")

    def reset(req, timeout=None):
        be.calls.append(req.full_url)
        raise ConnectionResetError(10054, "远程主机强迫关闭了一个现有的连接。")
    urllib.request.urlopen = reset
    errwatch.mark_os_shutdown()     # SvcShutdown: Windows is going down
    try:
        check("stopping: settings from ScriptConfig.json", g.settings(MON_0846), {"本周已完成": True, "当前": "Annihilation"})
        check("stopping: backend not asked", be.calls, [])
        check("stopping: no WARNING", [m for lv, m in CAP.lines if lv == "WARNING"], [])
    finally:
        errwatch._os_shutdown.clear()
    A._READ_SAID.clear()
    be.calls.clear()
    CAP.lines.clear()
    errwatch.mark_stopping()
    try:
        g.settings(MON_0846)
        check("service stop only: the backend is asked", len(be.calls) >= 1, True)
        check("service stop only: the reset warns (pushed)", len(read_warns()), 1)
    finally:
        errwatch.clear_stopping()
    A._READ_SAID.clear()
    CAP.lines.clear()
    check("not stopping: the same reset still warns (a live backend failing is a fault)",
          (g.settings(MON_0846)["当前"], len(read_warns())), ("", 1))

    print("\n[no AUTO-MAS dir: nothing asked]")
    g = A.WeeklyGate(tmpdir(), None)
    urllib.request.urlopen = lambda *a, **k: (_ for _ in ()).throw(AssertionError("asked"))
    check("unknown, nothing read", g.settings(MON_0846), {"本周已完成": None, "当前": ""})


def _part_annihilation_unreadable_none():
    """An unreadable annihilation week record is "unknown", not "not done"."""
    from ark_relay.core import plan
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features import annihilation as A
    from ark_relay.core import mastercfg

    # next_plan's maintenance notices come from the official sites; nothing here is about
    # them, and no relay test may reach the internet (run 38363145659 sat in those
    # fetches on Windows until the 180 s limit).
    plan.maintenance_lines = lambda day: []
    MON = datetime(2026, 10, 12, 8, 46, tzinfo=SERVER_TZ)
    UNKNOWN = {"本周已完成": None, "当前": ""}

    def user_is(u):
        return mock.patch.object(A, "_maa_user", lambda d: u)

    print("[settings(): unreadable is None, not False]")
    with user_is({}):
        check("AUTO-MAS unreadable", A.WeeklyGate(None, Path("automas")).settings(MON), UNKNOWN)
    check("no AUTO-MAS dir", A.WeeklyGate(None, None).settings(MON), UNKNOWN)
    done = {"Task": {"Annihilation": "Annihilation"}, "Data": {"AnnihilationCompletedWeek": A.week_key(MON)}}
    with user_is(done):
        check("readable and done", A.WeeklyGate(None, Path("automas")).settings(MON)["本周已完成"], True)
    not_done = {"Task": {"Annihilation": "Annihilation"}, "Data": {}}
    with user_is(not_done):
        check("readable, never recorded: False", A.WeeklyGate(None, Path("automas")).settings(MON)["本周已完成"], False)

    print("\n[week_key: the plain strftime]")
    check("Monday 04:00 is the new week", A.week_key(datetime(2026, 10, 12, 4, 0, tzinfo=SERVER_TZ)), "2026-W42")
    check("Monday 03:59 is the old one", A.week_key(datetime(2026, 10, 12, 3, 59, tzinfo=SERVER_TZ)), "2026-W41")

    print("\n[tomorrow's plan says it cannot tell]")
    automas = tmpdir() / "automas"
    copy_automas_yaml(_fx("automas-config-2026-10-11"), automas)
    sc = automas / "config" / "scripts.yaml"
    cfg = mastercfg.read(sc)
    for entry, node in mastercfg.iter_nodes(cfg):
        if entry.get("type") == "MaaConfig":
            for user in mastercfg.script_users(entry, node).values():
                if isinstance(user, dict):
                    user.setdefault("Task", {})["Annihilation"] = "Annihilation"
    sc.write_text(dump_yaml(cfg), encoding="utf-8")
    plan._tomorrow = lambda: datetime(2026, 10, 13, 12, tzinfo=SERVER_TZ)
    with user_is({}):
        plan._last_error.clear()
        g_plan = _LogGrab(logging.WARNING)
        plan.log.addHandler(g_plan)
        check("_annihilation_done_tomorrow -> None", plan._annihilation_done_tomorrow(automas), None)
        lines = [ln.strip() for ln in plan.next_plan(automas).splitlines() if "剿灭" in ln]
    check("the plan line is omitted when unreadable (never writes 读不到)", lines, [])
    check("unreadable emits WARNING to group", any("剿灭本周进度读不到" in r.getMessage() for r in g_plan.records), True)
    with user_is(not_done):
        lines = [ln.strip() for ln in plan.next_plan(automas).splitlines() if "剿灭" in ln]
    check("readable, not done: the map, as before", bool(lines) and all("读不到" not in ln for ln in lines), True)

    print("\n[a scripts.yaml of the wrong shape: settings() returns unknown + warns once, plan answers None]")
    bad = tmpdir() / "bad"
    (bad / "config").mkdir(parents=True)
    (bad / "config" / "scripts.yaml").write_text("[]", encoding="utf-8")
    A._FILE_ERR_SAID.clear()
    grab = _LogGrab(logging.WARNING)
    logging.getLogger().addHandler(grab)
    with mock.patch.object(A, "_going_down", lambda: True):      # read the file, skip the backend
        check("settings() returns unknown on bad shape", A.WeeklyGate(None, bad).settings(MON), UNKNOWN)
        check("plan answers None", plan._annihilation_done_tomorrow(bad), None)
    check("one WARNING per layer (annihilation read + plan)",
          tuple(len([r for r in grab.records if r.name == name and "剿灭" in r.getMessage()])
                for name in ("ark.annihilation", "ark.plan")), (1, 1))


def _part_annihilation_skipped_checked_on_skland():
    """A pass MAA skipped because the terminal listed no annihilation counts as done only on Skland's figure."""
    _quiet_env(tmpdir() / "state")
    from ark_relay.features import collector_maa
    from ark_relay.features import handle
    from ark_relay.core import skland
    from ark_relay.core import ledger as ledger_report
    from ark_relay.core.config import SERVER_TZ, RunRecord

    print("[真日志 11-16：终端里没剿灭入口，MAA 跳过]")
    got = collector_maa.parse_maa_log(_fx("maa-annihilation-2026-11-16", "MAA-05-00-29.log"))
    check("认出是剿灭", got.get("annihilation"), True)
    check("认出是跳过", got.get("annihilation_no_entry"), True)
    check("没有进度", got.get("annihilation_progress"), None)
    check("MAA 的猜测不算完成", got.get("annihilation_done"), False)
    old = collector_maa.parse_maa_log(_fx("maa-annihilation-2026-09-21", "MAA-17-30-02.log"))
    check("打过的那种不算跳过", old.get("annihilation_no_entry"), None)

    MON = datetime(2026, 11, 16, 9, 0, 29, tzinfo=SERVER_TZ)

    def rec(raw):
        return RunRecord(run_id="2026-11-16/arknights/MAA-05-00-29", script="MAA", user="arknights",
                         started=MON, finished=MON + timedelta(minutes=2), ok=True, raw=dict(raw))

    calls, reading = [], {}
    stored_now, last_week = _skland_ts(9, 9, 57), _skland_ts(3, 50)
    with mock.patch.multiple(skland, **_fake_skland(skland, calls, reading)):
        print("\n[森空岛：本周已满、数据是本周存的 → 算打满]")
        reading["value"] = _full(stored_now)
        r = rec(_SKIP)
        full = handle._annihilation_checked_full(_SklandEng(), r)
        check("读到 1800/1800", (full or {}).get("current"), 1800)
        e = _SklandEng()
        handle._say_annihilation_checked(e, r, full)
        check("记在这一趟上", r.raw.get("annihilation_official", {}).get("total"), 1800)
        check("写回账本", [m[2] for m in e.marks], ["annihilation_official"])
        check("理智不够那条不再认它", handle._annihilation_sanity_short(e, r), None)

        print("\n[其余情况一律照旧报没证据]")
        for label, rd, token in (
                ("周一 04:00 前存的数 → 不算", {"value": _full(last_week)}, "t"),
                ("1480/1800 → 不算", {"value": {"current": 1480, "total": 1800, "store_ts": stored_now}}, "t"),
                ("不知道哪天存的 → 不算", {"value": _full(0)}, "t"),
                ("森空岛出错 → 不算、不抛", {"value": _full(0), "raise": True}, "t"),
                ("没有凭证 → 不算", {"value": _full(stored_now)}, "")):
            reading.clear()
            reading.update(rd)
            check(label, handle._annihilation_checked_full(_SklandEng(token=token), rec(_SKIP)), None)
        calls.clear()
        check("不是跳过（09-14 那种）→ 不算",
              handle._annihilation_checked_full(_SklandEng(), rec({"annihilation": True, "annihilation_done": False})), None)
        check("不是跳过就不去问森空岛", calls, [])

    print("\n[当天账本：剿灭那趟有官方读数 → 早班两趟都不再报剿灭没证据]")
    anni_row = {"run_id": "2026-11-16/arknights/MAA-05-00-29", "script": "MAA", "ok": True,
                "raw": {**_SKIP, "annihilation_official": {**_full(stored_now), "read_at": "2026-11-16 09:17:15"}}}
    routine_row = {"run_id": "2026-11-16/arknights/MAA-05-02-20", "script": "MAA", "ok": True,
                   "raw": {"sanity_spent": 24}}
    items = dict(ledger_report.day_unverified_items([anni_row, routine_row]))
    check("MAA 没有没证据的项", items.get("MAA"), None)
    items = dict(ledger_report.day_unverified_items([{**anni_row, "raw": dict(_SKIP)}, routine_row]))
    check("没有官方读数 → 剿灭照旧没证据", bool(items.get("MAA")), True)


def _part_annihilation_day_rechecked():
    """A later MAA record of the day backs an earlier skipped pass the first Skland read missed."""
    _quiet_env(tmpdir() / "state")
    from ark_relay.features import handle
    from ark_relay.core import skland
    from ark_relay.core import ledger as ledger_report
    from ark_relay.core.config import SERVER_TZ, RunRecord

    MORNING = datetime(2026, 11, 16, 9, 0, 29, tzinfo=SERVER_TZ)
    EVENING = datetime(2026, 11, 16, 21, 34, 36, tzinfo=SERVER_TZ)
    stored_now, last_week = _skland_ts(9, 9, 57), _skland_ts(3, 50)
    MORNING_MARK = [("2026-11-16", "2026-11-16/arknights/MAA-05-00-29", "annihilation_official")]

    def rows(extra=()):
        return [{"run_id": "2026-11-16/arknights/MAA-05-00-29", "script": "MAA", "user": "arknights",
                 "started": MORNING.isoformat(), "ok": True, "raw": dict(_SKIP)},
                {"run_id": "2026-11-16/arknights/MAA-05-02-20", "script": "MAA", "user": "arknights",
                 "started": (MORNING + timedelta(minutes=2)).isoformat(), "ok": True,
                 "raw": {"sanity_spent": 24}}, *extra]

    def unverified(e):
        return dict(ledger_report.day_unverified_items(e.ledger)).get("MAA")

    evening = RunRecord(run_id="2026-11-16/arknights/MAA-17-34-36", script="MAA", user="arknights",
                        started=EVENING, finished=EVENING + timedelta(minutes=18), ok=True,
                        raw={"sanity_spent": 204})
    calls, reading = [], {}
    with mock.patch.multiple(skland, **_fake_skland(skland, calls, reading)):
        print("[11-16 晚班：Routine 那趟落地，早班跳过的剿灭还没读数 → 读一次森空岛，标在早班那行]")
        reading["value"] = _full(stored_now)
        e = _SklandEng(rows())
        check("补核前当天有剿灭没证据", bool(unverified(e)), True)
        calls.clear()
        handle._annihilation_verdicts(e, evening)
        check("只读一次森空岛", calls, ["login", "info"])
        check("标在早班那一行", e.marks, MORNING_MARK)
        check("晚班自己不沾", evening.raw.get("annihilation_official"), None)
        check("当天没有没证据的项了", unverified(e), None)

        print("\n[森空岛出错 / 上周的数 → 不标，照旧报]")
        reading["raise"] = True
        e = _SklandEng(rows())
        handle._annihilation_checked_day(e, evening)
        check("出错不标", e.marks, [])
        check("出错照旧没证据", bool(unverified(e)), True)
        reading.clear()
        reading["value"] = _full(last_week)
        e = _SklandEng(rows())
        handle._annihilation_checked_day(e, evening)
        check("上周存的数不标", e.marks, [])
        e = _SklandEng(rows(), token="")
        calls.clear()
        handle._annihilation_checked_day(e, evening)
        check("没凭证不去问", calls, [])

        print("\n[不需要核的情况都不去问森空岛]")
        reading["value"] = _full(stored_now)
        backed = rows()
        backed[0]["raw"]["annihilation_official"] = _full(stored_now)
        for name, ledger, r in (
                ("早班已有读数", backed, evening),
                ("跳过那趟失败了", [{**rows()[0], "ok": False}], evening),
                ("跳过那趟被红按钮停了", [{**rows()[0], "raw": {**_SKIP, "manual_stop": True}}], evening),
                ("跳过那趟理智不够", [{**rows()[0], "raw": {**_SKIP, "maa_sanity_short": {"have": 20, "cost": 25}}}], evening),
                ("账本行坏了", [{"run_id": "x", "script": "MAA", "ok": True, "raw": dict(_SKIP)}], evening),
                ("不是 MAA", rows(), RunRecord(run_id="2026-11-16/endfield/MaaEnd-06-12-46", script="MaaEnd",
                                              user="endfield", started=EVENING, finished=EVENING, ok=True))):
            calls.clear()
            handle._annihilation_checked_day(_SklandEng(ledger), r)
            check(f"{name} → 不问", calls, [])

        print("\n[落地这趟自己就是跳过的剿灭 → 标在它自己身上]")
        own = RunRecord(run_id="2026-11-16/arknights/MAA-05-00-29", script="MAA", user="arknights",
                        started=MORNING, finished=MORNING + timedelta(minutes=2), ok=True, raw=dict(_SKIP))
        e = _SklandEng(rows())
        calls.clear()
        handle._annihilation_checked_day(e, own)
        check("还是只读一次", calls, ["login", "info"])
        check("标一次、标在它自己", e.marks, MORNING_MARK)
        check("记录上也有", own.raw.get("annihilation_official", {}).get("total"), 1800)

    print("\n[有人手动开的那趟：推没证据之前同样先核剿灭]")
    order = []

    class HandEng:
        _pending = {}

        def _verify_outcome(self, rec):
            return ""
    with mock.patch.multiple(handle, _weekly_gates=lambda eng, rec: order.append("gates"),
                             _annihilation_verdicts=lambda eng, rec: order.append("annihilation"),
                             _push_unverified=lambda eng, rec: order.append("unverified")):
        got = handle._hand_started_alarm(HandEng(), evening, ("MAA", "arknights"))
    check("先核剿灭再推没证据", order, ["gates", "annihilation", "unverified"])
    check("跑完了不报", got, None)


def _part_sanity_plan_both_on():
    """Both sanity tasks on: the evening plan must name both, not only the first."""
    from ark_relay.features import sanity_plan

    def automas_with(data: dict) -> Path:
        root = tmpdir() / "automas"
        _master(root, data)
        return root

    def edit_protocolspace(data: dict, fn) -> dict:
        out = json.loads(json.dumps(data))
        for ins in out["instances"]:
            for t in ins.get("tasks") or []:
                if t["taskName"] == "ProtocolSpace":
                    fn(t)
        return out

    real = _rjson(_fx("maaend-2026-09-10", "master-before.json"))
    tasks = [t for i in real["instances"] if i.get("id") == "automas" for t in i["tasks"]]
    order = [t["taskName"] for t in tasks if t["taskName"] in sanity_plan.SANITY_TASKS]
    check("real master: ProtocolSpace is listed before AutoEssence", order, ["ProtocolSpace", "AutoEssence"])

    print("\n[real master as is: only AutoEssence on]")
    r = sanity_plan.read(automas_with(real))
    check("label names essence farming only", r.get("label"), "基质刷取 → 藏剑谷 → 清波寨")
    check("one task", [t["tab"] for t in r.get("tasks") or []], ["Essence"])
    check("no 'both on' wording", "都开着" in (r.get("label") or ""), False)

    print("\n[both on: ProtocolSpace first, AutoEssence gets what is left]")
    both = edit_protocolspace(real, lambda t: t.__setitem__("enabled", True))
    r = sanity_plan.read(automas_with(both))
    check("top level still describes the first task", r.get("tab"), "OperatorProgression")
    check("each task in list order", [t["tab"] for t in r.get("tasks") or []], ["OperatorProgression", "Essence"])
    check("label names both, in order", r.get("label"),
          "干员养成 → 干员经验 → 高级认知载体、初级认知载体，用完再 基质刷取 → 藏剑谷 → 清波寨（2 项都开着，按母本顺序先打前面的）")
    check("understood", r.get("understood"), True)

    print("\n[ProtocolSpace on with no tab chosen: say it is unreadable, no blank]")
    notab = edit_protocolspace(both, lambda t: t["optionValues"].pop("ProtocolSpaceTab"))
    r = sanity_plan.read(automas_with(notab))
    check("not understood", r.get("understood"), False)
    check("label says no tab was chosen, and still names the other task",
          r.get("label", "").split("，用完再 ")[:2],
          ["读不懂：ProtocolSpace 没有选页签，不知道理智会用在哪", "基质刷取 → 藏剑谷 → 清波寨（2 项都开着，按母本顺序先打前面的）"])


def _part_sanity_plan_master():
    """理智方案读写母本——不再依赖 AUTO-MAS 的快速配置。"""
    from ark_relay.features import sanity_plan

    def tasks_of(d):
        return d["instances"][0]["tasks"]

    root = tmpdir()
    am = root / "automas"
    mf = _plan_master(am, ps_on=True, ess_on=False)

    print("[读：协议空间]")
    r = sanity_plan.read(am)
    check("tab", r["tab"], "OperatorProgression")
    check("line", r["line"], "Promotions")
    check("有人话标签", "干员养成" in r["label"] and "干员进阶" in r["label"], True)

    print("\n[切到基质刷取]")
    ok, msg = sanity_plan.set_plan(am, "Essence", location="WLQingboStockade")
    check("写成功", ok, True)
    r = sanity_plan.read(am)
    check("tab 变了", r["tab"], "Essence")
    check("地点写进去了", r["locations"], ["WLQingboStockade"])
    check("标签是人话", r["label"], "基质刷取 → 清波寨")
    tasks = {x["taskName"]: x for x in tasks_of(_rjson(mf))}
    check("AutoEssence 开了", tasks["AutoEssence"]["enabled"], True)
    check("ProtocolSpace 关了", tasks["ProtocolSpace"]["enabled"], False)
    check("别的任务没被动", tasks["DailyRewards"]["enabled"], True)

    print("\n[基质刷取在「目标选择」模式：写地点没用，拒绝，不替他切回随机（审计 11-08 D-13）]")
    doc = _rjson(mf)
    ess = next(x for x in tasks_of(doc) if x["taskName"] == "AutoEssence")
    ess["optionValues"]["AutoEssenceMenu"] = {"type": "select", "caseName": "Target"}
    _wjson(mf, doc, ensure_ascii=False)
    before = mf.read_text(encoding="utf-8")
    ok, msg = sanity_plan.set_plan(am, "Essence", location="VFTheHub")
    check("目标选择 + 地点：拒绝", ok, False)
    check("……说清楚是哪种模式、为什么不生效", ("目标选择" in msg, "随机模式" in msg), (True, True))
    check("……母本一个字没动", mf.read_text(encoding="utf-8"), before)
    ok, _ = sanity_plan.set_plan(am, "Essence")
    check("目标选择、不写地点：照常", ok, True)
    check("……读出来的标签说目标选择，不说那个不生效的地点", sanity_plan.read(am)["label"], "基质刷取 → 目标选择")
    ess["optionValues"]["AutoEssenceMenu"] = {"type": "select", "caseName": "Random"}
    _wjson(mf, doc, ensure_ascii=False)
    ok, _ = sanity_plan.set_plan(am, "Essence", location="VFTheHub")
    check("随机模式 + 地点：照常写", (ok, sanity_plan.read(am)["locations"]), (True, ["VFTheHub"]))

    print("\n[切回协议空间]")
    ok, _ = sanity_plan.set_plan(am, "OperatorProgression", "SkillUp")
    check("写成功", ok, True)
    check("line 变了", sanity_plan.read(am)["line"], "SkillUp")

    print("\n[拒绝造字段 / 拒绝造任务]")
    ok, msg = sanity_plan.set_plan(am, "WeaponProgression", "WeaponEXP")
    check("母本里没有 WeaponProgression 键就拒绝", ok, False)
    check("说清原因", "中继不会自己新建" in msg, True)

    am2 = root / "no_ess" / "automas"
    d2 = _plan_master(am2, ps_on=True, ess_on=False)
    dd = _rjson(d2)
    dd["instances"][0]["tasks"] = [x for x in tasks_of(dd) if x["taskName"] != "AutoEssence"]
    _wjson(d2, dd, ensure_ascii=False)
    ok, msg = sanity_plan.set_plan(am2, "Essence")
    check("母本里没有 AutoEssence 就拒绝（这正是那个静默故障）", ok, False)
    check("说清要先加任务", "拒绝新建" in msg, True)

    print("\n[两项理智任务都开着]")
    am3 = root / "both" / "automas"
    f3 = _plan_master(am3, ps_on=True, ess_on=True)
    r = sanity_plan.read(am3)
    check("两项都报", [t["tab"] for t in r["tasks"]], ["OperatorProgression", "Essence"])
    check("标签里有基质刷取", "基质刷取 → 枢纽区" in r["label"], True)
    check("标签按母本顺序：协议空间在前", r["label"].index("干员养成") < r["label"].index("基质刷取"), True)
    check("顶层仍是第一项（老调用方不变）", r["tab"], "OperatorProgression")
    check("看得懂", r["understood"], True)
    # Counter-example: one task on keeps the old single label exactly.
    r1 = sanity_plan.read(am2)
    check("只开一项：标签不带「都开着」", "都开着" in r1["label"], False)
    check("只开一项：tasks 只有一个", len(r1["tasks"]), 1)

    print("\n[页签读不懂就说读不懂]")
    d3 = _rjson(f3)
    next(x for x in tasks_of(d3) if x["taskName"] == "ProtocolSpace")["optionValues"]["ProtocolSpaceTab"] = \
        {"type": "select", "caseName": "NewTabV3"}
    _wjson(f3, d3, ensure_ascii=False)
    r = sanity_plan.read(am3)
    check("不认识的页签：understood False", r["understood"], False)
    check("标签说读不懂并带原值", "读不懂" in r["label"] and "NewTabV3" in r["label"], True)
    check("另一项照常报", "基质刷取" in r["label"], True)

    print("\n[找不到母本]")
    check("返回空而不是炸", sanity_plan.read(root / "nowhere"), {})
    ok, _ = sanity_plan.set_plan(root / "nowhere", "Essence")
    check("写也不炸", ok, False)


def _part_sanity_plan_reward_names():
    """The sanity plan speaks MaaEnd's own reward-set names, not AUTO-MAS's A / B."""
    from ark_relay.core import mastercfg
    from ark_relay.features import phone as inbox
    from ark_relay.features import sanity_plan

    MASTER = _fx("maaend-2026-09-10", "master-before.json")
    MAAEND = _fx("maaend-protocolspace-v2.30.0-rc.1")
    AUTOMAS_FX = _fx("automas-config-2026-10-11", "config")

    def setup() -> Path:
        """The real master with ProtocolSpace on, under an AUTO-MAS dir whose
        ScriptConfig points the MaaEnd script at the definition fixture."""
        def on(t):
            if t["taskName"] == "ProtocolSpace":
                t["enabled"] = True
        return _maaend_automas(tmpdir() / "automas", MASTER, AUTOMAS_FX, MAAEND, on)

    def protocolspace(automas: Path) -> dict:
        d = _rjson(next((automas / "data").glob("*/Default/ConfigFile/mxu-MaaEnd.json")))
        return next(t for t in d["instances"][0]["tasks"] if t["taskName"] == "ProtocolSpace")["optionValues"]

    print("[the reward table names exactly MaaEnd's cases, with MaaEnd's own Chinese]")
    opts, _ = mastercfg._maaend_defs(MAAEND)
    zh = _rjson(MAAEND / "locales" / "interface" / "zh_cn.json")
    want_table = {}
    for key, opt in opts.items():
        if key.endswith("RewardsSetOption"):
            line = key[: -len("RewardsSetOption")]
            for c in opt["cases"]:
                want_table[(line, c["name"])] = zh[c["label"][1:]].split(".", 1)[1]   # drop the "A." / "B." prefix
    check("REWARD == MaaEnd's cases and labels", sanity_plan.REWARD, want_table)

    print("\n[read(): the machine's master names the item that drops]")
    am = setup()
    r = sanity_plan.read(am)
    check("line", r.get("line"), "OperatorEXP")
    check("rewards_set is MaaEnd's case", r.get("rewards_set"), "CognitiveCarriers")
    check("item named", r.get("item"), "高级认知载体、初级认知载体")
    check("label ends with the item",
          r.get("label", "").split("，用完再 ")[0], "干员养成 → 干员经验 → 高级认知载体、初级认知载体")

    print("\n[set_plan(): a case MaaEnd defines is accepted and written]")
    ok, msg = sanity_plan.set_plan(am, "OperatorProgression", "OperatorEXP", "AdvancedCombatRecord")
    check("accepted", ok, True)
    check("written as MaaEnd's case",
          protocolspace(am).get("OperatorEXPRewardsSetOption"), {"type": "select", "caseName": "AdvancedCombatRecord"})
    check("read() now names B", sanity_plan.read(am).get("item"), "高级作战记录")
    ok, msg = sanity_plan.set_plan(am, "OperatorProgression", "Promotions", "Protodisk")
    check("Promotions + Protodisk accepted", ok, True)
    check("written", protocolspace(am).get("PromotionsRewardsSetOption", {}).get("caseName"), "Protodisk")

    print("\n[set_plan(): a value MaaEnd does not define is refused, nothing written]")
    am2 = setup()
    before = protocolspace(am2)
    ok, msg = sanity_plan.set_plan(am2, "OperatorProgression", "OperatorEXP", "RewardsSetA")
    check("AUTO-MAS's RewardsSetA refused", ok, False)
    check("refusal names MaaEnd's cases", "AdvancedCombatRecord" in msg and "CognitiveCarriers" in msg, True)
    check("master untouched", protocolspace(am2), before)
    ok, msg = sanity_plan.set_plan(am2, "OperatorProgression", "OperatorEXP", "Protodisk")
    check("another line's case refused", ok, False)
    ok, msg = sanity_plan.set_plan(am2, "OperatorProgression", "T-Creds", "CognitiveCarriers")
    check("a line with no reward set refuses any", ok, False)
    check("master still untouched", protocolspace(am2), before)

    print("\n[set_plan(): MaaEnd's definition unreadable -> refuse rather than guess]")
    am3 = setup()
    sc = am3 / "config" / "scripts.yaml"
    d = mastercfg.read(sc)
    for _entry, node in mastercfg.iter_nodes(d):
        info = node.get("Info") or {}
        if str(info.get("Path", "")) == str(MAAEND):
            info["Path"] = str(tmpdir() / "no-maaend-here")
    sc.write_text(dump_yaml(d), encoding="utf-8")
    ok, msg = sanity_plan.set_plan(am3, "OperatorProgression", "OperatorEXP", "CognitiveCarriers")
    check("refused", ok, False)
    check("says the definition could not be read", "读不到" in msg, True)

    print("\n[the phone's answer: no ✅ for a value MaaEnd does not define]")
    box = inbox.Inbox(tmpdir() / "state", automas_dir=setup())
    order = {"action": "sanity_plan", "tab": "OperatorProgression", "line": "OperatorEXP"}
    out = box._apply([{**order, "rewards_set": "RewardsSetA"}])
    check("answer is a refusal", [o.startswith("✗ 理智方案") for o in out], [True])
    out = box._apply([{**order, "rewards_set": "AdvancedCombatRecord"}])
    check("a real case gets ✅", [o.startswith("✅ 理智方案") for o in out], [True])

    print("\n[orders run in the order written (11-08 [D-08])]")
    with mock.patch.object(inbox, "apply_command", lambda c: (True, "first")):
        out = box._apply([{"action": "skip_today", "queue": "x"}, {**order, "rewards_set": "AdvancedCombatRecord"}])
    check("the earlier order answers first", [o.startswith("✅ first") for o in out], [True, False])


def _part_sanity_plan_weekday():
    """Tomorrow's sanity line honours MaaEnd's weekday ticks for the sanity tasks."""
    from ark_relay.core import plan
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.core.config import GAME_ZH

    MASTER = _fx("maaend-2026-09-10", "master-before.json")
    MAAEND_FX = _fx("maaend-2026-09-10")
    AUTOMAS_FX = _fx("automas-config-2026-10-11", "config")
    DAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
    ESSENCE = ["理智用于 基质刷取 → 藏剑谷 → 清波寨"]
    # next_plan's maintenance notices come from the official sites; nothing here is about
    # them, and run 38363145659 (Windows) sat in those fetches until the 180 s limit.
    plan.maintenance_lines = lambda day: []

    def setup(edit) -> Path:
        root = tmpdir()
        maaend = root / "maaend"
        maaend.mkdir(parents=True)
        shutil.copy(MAAEND_FX / "interface.json", maaend / "interface.json")
        shutil.copytree(MAAEND_FX / "tasks", maaend / "tasks")

        def each(t):
            if t["taskName"] == "AutoCollect":
                t["enabled"] = False         # keeps the gathering line out of the way
            edit(t)
        return _maaend_automas(root / "automas", MASTER, AUTOMAS_FX, maaend, each)

    def sanity_lines(automas: Path, tomorrow: datetime) -> list[str]:
        """The sanity line(s) of the Endfield (MaaEnd) block in next_plan."""
        plan._tomorrow = lambda: tomorrow
        out, inside = [], False
        for ln in plan.next_plan(automas).splitlines():
            if ln.startswith("▸"):
                inside = ln == f"▸ {GAME_ZH['MaaEnd']}"
            elif inside and ("理智" in ln or "刷体力" in ln):
                out.append(ln.strip())
        return out

    def days_but(task: str, skip: str):
        def edit(t):
            if t["taskName"] == task:
                t["optionValues"][f"{task}Schedule"]["caseNames"] = [f"{task}Schedule{d}" for d in DAYS if d != skip]
        return edit

    def both_no_tue_ps(t):
        if t["taskName"] == "ProtocolSpace":
            t["enabled"] = True
        days_but("ProtocolSpace", "Tuesday")(t)

    TUESDAY = datetime(2026, 10, 13, 12, tzinfo=SERVER_TZ)
    WEDNESDAY = datetime(2026, 10, 14, 12, tzinfo=SERVER_TZ)

    print("[the machine's master as is: AutoEssence on every day]")
    check("Tuesday names essence farming", sanity_lines(setup(lambda t: None), TUESDAY), ESSENCE)

    print("\n[AutoEssence not ticked for Tuesday]")
    am = setup(days_but("AutoEssence", "Tuesday"))
    got = sanity_lines(am, TUESDAY)
    check("Tuesday: not 「理智用于 基质刷取」", any(ln.startswith("理智用于") for ln in got), False)
    check("Tuesday: says the sanity task sits the day out", len(got) == 1 and "不跑" in got[0], True)
    check("Wednesday: still runs", sanity_lines(am, WEDNESDAY), ESSENCE)

    print("\n[both on, ProtocolSpace not ticked for Tuesday: only essence farming]")
    am = setup(both_no_tue_ps)
    check("Tuesday: essence farming only", sanity_lines(am, TUESDAY), ESSENCE)
    got = sanity_lines(am, WEDNESDAY)
    check("Wednesday: both, ProtocolSpace first",
          len(got) == 1 and got[0].startswith("理智用于 干员养成") and "基质刷取" in got[0], True)

    print("\n[no AutoEssenceSchedule saved: MaaEnd's default_case (all seven days)]")
    am = setup(lambda t: t["optionValues"].pop("AutoEssenceSchedule", None) if t["taskName"] == "AutoEssence" else None)
    check("Tuesday names essence farming", sanity_lines(am, TUESDAY), ESSENCE)

    print("\n[the default_case itself comes from MaaEnd's definition]")
    from ark_relay.features import sanity_plan
    bare = {"taskName": "AutoEssence", "optionValues": {}}
    check("all seven days from tasks/AutoEssence", sanity_plan._ticked_days(bare, MAAEND_FX), list(range(7)))
    check("no definition -> unknown (kept by read)", sanity_plan._ticked_days(bare, None), None)
    check("the sit-out line", sanity_lines(setup(days_but("AutoEssence", "Tuesday")), TUESDAY),
          ["刷体力明天（周二）不跑（基质刷取仅周一、三、四、五、六、日 跑）"])


def _part_sanity_span():
    """理智/波片的「消耗」和「剩余」不能漏掉最后一趟。"""
    from ark_relay.features import collector_maaend, outcome as collector_okww
    from ark_relay.features import report

    # 终末地：五次领取，读数 979→659
    end5 = "\n".join([
        "[2026-09-03 09:00:00.000] 任务开始: 🎱基质刷取",
        *[f"[2026-09-03 09:0{i}:00.000] 当前理智 {979 - 80 * i}/360" for i in range(5)],
        *["[2026-09-03 09:06:00.000] ✅已完成一次基质刷取"] * 5,
        "[2026-09-03 09:07:00.000] 任务完成: 🎱基质刷取",
    ])
    check("终末地五趟消耗", collector_maaend._maaend_farm(end5).get("maaend_sanity_spent"), 400)

    # 终末地：只刷一趟，一个读数——这一条算不出，交给上层补
    end1 = "\n".join([
        "[2026-09-04 09:42:45.603] 任务开始: 🎱基质刷取",
        "[2026-09-04 09:44:00.149] ✅已完成一次基质刷取",
        "[2026-09-04 09:44:45.736] 当前理智 37/360",
        "[2026-09-04 09:44:49.380] 任务完成: 🎱基质刷取",
    ])
    one = collector_maaend._maaend_farm(end1)
    check("单趟不硬编数字", one.get("maaend_sanity_spent"), None)
    check("单趟留了口子", one.get("maaend_sanity_runs_only"), 1)
    es = [{"script": "MaaEnd", "sanity": 116, "raw": {}}, {"script": "MaaEnd", "sanity": 37, "raw": dict(one)}]
    report._fill_single_run_sanity(es)
    check("单趟由上一条补出", es[1]["raw"].get("maaend_sanity_spent"), 79)

    # 鸣潮：收尾用的是另一种句式
    ok = "\n".join(["info_set current_stamina 236", "info_set current_stamina 157", "info_set current_stamina 77",
                    "current stamina: 37 must_use completed, no need to use back_up"])
    tail = collector_okww._OKWW_STAMINA_END.findall(ok)
    check("鸣潮收尾读数认得出", tail[-1] if tail else None, "37")
    series = [int(m.group(1)) for m in collector_okww._OKWW_STAMINA.finditer(ok)] + [int(tail[-1])]
    check("鸣潮消耗", sum(a - b for a, b in zip(series, series[1:], strict=False) if a > b), 199)


def _part_weeklyboss_count():
    """「任务跑完」不等于「三次领满」。"""
    from ark_relay.features import weeklyboss as W
    from ark_relay.core.config import SERVER_TZ

    TMP = tmpdir()
    LOG = TMP / "ok-ww.log"
    os.environ["ARK_OKWW_LOG"] = str(LOG)
    NOW = datetime(2026, 8, 31, 20, 0, tzinfo=SERVER_TZ)

    def gate(name):
        (TMP / name).mkdir()
        g = W.WeeklyBossGate(TMP / name, None)
        g.configure(index=1)
        return g

    def write(*lines):
        LOG.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def left(n, when=""):
        return f"{when}周本本周剩余次数原文: [Box(text='本周剩余可收取次数：{n}/3')]"

    print("\n[读得出剩余次数]")
    write(left(3))
    check("读到 3", W.remaining_from_log(), 3)
    write(left(3), left(1))
    check("取最后一条", W.remaining_from_log(), 1)
    write("什么都没有")
    check("读不到就是 None", W.remaining_from_log(), None)

    print("\n[weekly boss position: OK-WW lists 9 (total_weekly_number); True / 乱值不收（11-08 [D-03]）]")
    (TMP / "sx").mkdir()
    gx = W.WeeklyBossGate(TMP / "sx", None)
    for idx, want in ((9, True), (10, False), (20, False), (0, False), (True, False), ("x", False), ("3", True)):
        check(f"{idx!r} is {'accepted' if want else 'refused'}", gx.configure(index=idx)[0], want)
    check("the refusal names the range", "1~9" in gx.configure(index=10)[1], True)

    print("\n[还剩就不许记账]")
    write(left(2))
    g = gate("state")
    msg = g.on_success(NOW)
    check("说清楚还剩几次", "还剩 2 次" in msg, True)
    check("没记成已打完", g.settings(NOW)["本周已打"], False)

    print("\n[归零才记账]")
    write(left(0))
    msg = g.on_success(NOW)
    check("记成已打完", g.settings(NOW)["本周已打"], True)
    check("话说得对", "三次已领满" in msg and msg.startswith("鸣潮 · 周本："), True)

    print("\n[读不到时宁可不记]")
    write("什么都没有")
    g2 = gate("s2")
    check("不记账", g2.on_success(NOW), "")
    check("开关继续挂着", g2.settings(NOW)["本周已打"], False)

    # docs/SILENT-FAILURES-AUDIT.md weeklyboss.py:263 - this was INFO only, so a broken
    # OCR patch meant the boss was never booked done and nobody was told.
    print("\n[remaining claims unreadable after a won round: a WARNING, not INFO]")
    _log = _Lines()
    logging.getLogger(W.log.name.rsplit(".", 1)[0]).addHandler(_log)   # every relay logger's parent
    (TMP / "s3").mkdir()
    check("still not booked", W.WeeklyBossGate(TMP / "s3", None).on_success(NOW), "")
    check("one WARNING says the count could not be read",
          len([m for lv, m in _log.lines if lv == "WARNING" and "剩余次数" in m]), 1)

    print("\n[周日留下的 0/3 不算周一这趟（11-08 [D-02]）]")
    g2 = gate("sd2")
    write(left(0, "2026-08-30 21:00:00,000 INFO "), "2026-08-31 20:00:05,000 INFO 进入周本失败")
    check("周一这趟没读到次数：不记成打满", g2.on_success(NOW, since=NOW), "")
    write(left(0, "2026-08-30 21:00:00,000 INFO "), left(0, "2026-08-31 20:00:05,000 INFO "))
    check("周一这趟自己读到 0/3：记成打满", "已领满" in g2.on_success(NOW, since=NOW), True)


def _part_weeklyboss_cycle():
    """周本要和剿灭一个作息：周一 04:00 自动挂回来，领满就摘掉、之后不再检测。"""
    from ark_relay.features import weeklyboss as W
    from ark_relay.core.config import SERVER_TZ

    TMP = tmpdir()
    LOG = TMP / "ok.log"
    os.environ["ARK_OKWW_LOG"] = str(LOG)
    STATE = TMP / "state"
    STATE.mkdir()
    # 假 AUTO-MAS：母本目录靠 DailyTask.json 认出来
    CFG = _cfgdir(TMP / "automas")
    DAILY, FARM = CFG / "DailyTask.json", CFG / "FarmEchoTask.json"
    _wjson(DAILY, {W.KEY: ["Auto Farm all Nightmare Nest"]})
    _wjson(FARM, {})

    def listed():
        return W.TASK_NAME in _rjson(DAILY)[W.KEY]

    def at(mon_day, hh, mm=0):
        return datetime(2026, 8, mon_day, hh, mm, tzinfo=SERVER_TZ)

    def left(n):
        LOG.write_text(f"周本本周剩余次数原文: [本周剩余可收取次数：{n}/3]\n", encoding="utf-8")

    g = W.WeeklyBossGate(STATE, TMP / "automas")
    g.configure(index=1)

    print("\n[开着就挂上，配置一起写对]")
    g.enforce(at(31, 10))
    check("附加任务里有周本", listed(), True)
    farm = _rjson(FARM)
    check("传送目标", farm.get("Teleport to Boss"), W.WEEKLY)
    check("难度是最高级", farm.get("Boss Level"), W.MAX_LEVEL)
    check("次数", farm.get("Repeat Farm Count"), 3)

    print("\n[没领满就一直挂着——这正是剿灭没有、而周本必须有的]")
    left(2)
    g.on_success(at(31, 11))
    g.enforce(at(31, 11))
    check("还剩 2 次，开关不许摘", listed(), True)

    print("\n[领满才摘掉，之后不再检测]")
    left(0)
    g.on_success(at(31, 12))
    check("记成本周已打", g.settings(at(31, 12))["本周已打"], True)
    g.enforce(at(31, 12))
    check("附加任务里已摘掉", listed(), False)
    g.enforce(at(31, 20))          # 同一周内反复跑，不许再挂回去
    check("同周内再跑也不挂回来", listed(), False)

    print("\n[周一 04:00 前仍算上一周]")
    g.enforce(datetime(2026, 9, 7, 3, 59, tzinfo=SERVER_TZ))
    check("周一 03:59 还不刷新", listed(), False)

    print("\n[过了周一 04:00 自动挂回来]")
    g.enforce(datetime(2026, 9, 7, 4, 1, tzinfo=SERVER_TZ))
    check("下周一自动挂回来", listed(), True)
    check("状态不再显示「本周已打」", g.settings(datetime(2026, 9, 7, 4, 1, tzinfo=SERVER_TZ))["本周已打"], False)

    print("\n[没有总开关：和剿灭一样，只有「本周做完」才摘掉]")
    check("settings 里没有开关", "开" in g.settings(datetime(2026, 9, 7, 5, 0, tzinfo=SERVER_TZ)), False)
    check("次数固定 3", g.settings()["打几次"], 3)
    check("等级固定 90", g.settings()["难度等级"], "90")

    # docs/SILENT-FAILURES-AUDIT.md weeklyboss.py:75 - an unreadable FarmEchoTask.json
    # used to leave the weekly boss armed with no teleport target and no word.
    print("\n[FarmEchoTask.json unreadable while switching on: said once per condition]")
    _log = _Lines()
    logging.getLogger(W.log.name.rsplit(".", 1)[0]).addHandler(_log)   # every relay logger's parent
    MON = datetime(2026, 9, 7, 5, 0, tzinfo=SERVER_TZ)
    FARM.write_text("{ torn", encoding="utf-8")
    g.enforce(MON)
    g.enforce(MON)
    farm_warn = lambda: [m for lv, m in _log.lines if lv == "WARNING" and W.FARM in m]  # noqa: E731
    check("one WARNING for two rounds (enforce runs every round)", len(farm_warn()), 1)
    check("no target: the weekly boss is not left listed", listed(), False)
    _wjson(FARM, {})
    g.enforce(MON)
    check("readable again: the target is written", _rjson(FARM).get("Teleport to Boss"), W.WEEKLY)
    check("readable again: listed again", listed(), True)
    FARM.write_text("{ torn", encoding="utf-8")
    g.enforce(MON)
    check("after it cleared, a new failure is said again", len(farm_warn()), 2)

    print("\n[the target is written before the task is listed; a failed write lists nothing]")
    _wjson(DAILY, {W.KEY: []})
    _wjson(FARM, {"Teleport to Boss": "No"})
    order = []
    _real_write = W._write

    def _spy(f, cfg, **kw):
        order.append(Path(f).name)
        return _real_write(f, cfg, **kw)

    with mock.patch.object(W, "_write", _spy):
        g.enforce(MON)
    check("FarmEchoTask.json first, DailyTask.json after", order, [W.FARM, W.DAILY])
    check("…and listed", listed(), True)
    _wjson(DAILY, {W.KEY: []})
    _wjson(FARM, {"Teleport to Boss": "No"})
    with mock.patch.object(W, "_write", lambda f, cfg, **kw: False if Path(f).name == W.FARM else _real_write(f, cfg, **kw)):
        g.enforce(MON)
    check("target write failed: the task is not listed", listed(), False)
    g.enforce(MON)
    check("next round with a writable target: listed", listed(), True)


def _part_weeklyboss_reopen():
    """「新的一周」通知要带上鸣潮周本（用户 2026-09-07）。"""
    from ark_relay.features import weeklyboss as W
    from ark_relay.core.config import SERVER_TZ

    TMP = tmpdir()
    os.environ["ARK_OKWW_LOG"] = str(TMP / "ok.log")
    STATE = TMP / "state"
    STATE.mkdir()
    CFG = _cfgdir(TMP / "automas")
    _wjson(CFG / "DailyTask.json", {W.KEY: []})
    _wjson(CFG / "FarmEchoTask.json", {})
    MON = datetime(2026, 9, 7, 8, 48, tzinfo=SERVER_TZ)          # 2026-W37
    g = W.WeeklyBossGate(STATE, TMP / "automas")
    g._save({"enabled": True, "index": 1, "count": 3, "level": "90", "name": "千傀重楼", "done_week": "2026-W36"})

    print("[机器上 09-07 的状态：上周领满，周一开机]")
    line = g.maybe_reopen(MON)
    check("说清打哪个", line, "鸣潮 · 周本：千傀重楼，本周还没领满")
    check("记账已清", "done_week" in g._load(), False)
    check("同一次开机再问就不再说", g.maybe_reopen(MON), "")
    check("week_line 仍能报状态", g.week_line(MON), "鸣潮 · 周本：千傀重楼，本周还没领满")

    print("[本周已领满 / 开关关着]")
    s = g._load()
    s["done_week"] = "2026-W37"
    g._save(s)
    check("已领满", g.week_line(MON), "鸣潮 · 周本：千傀重楼 本周三次已领满，暂停到下周一")
    check("没有总开关", "开" in g.settings(MON), False)

    print("[开机那一段：剿灭、周常乐园、周本合成一条「新的一周」，三行都在]")
    _stub_win32(*_WIN32)
    import boot_stages

    class Log:
        def exception(self, *a, **k): print("    EXC", a)

    class Gate:
        def __init__(self, reopen, line): self._r, self._l = reopen, line; self.enforced = 0
        def maybe_reopen(self): return self._r
        def week_line(self): return self._l
        def enforce(self): self.enforced += 1

    class AnniStatus:
        """Annihilation since the 2026-10-11 hand-over: a status line only, no roll-over."""
        def __init__(self, line): self._l = line
        def week_line(self): return self._l
        def maybe_reopen(self): raise AssertionError("annihilation must not roll over in the relay any more")
        def enforce(self): raise AssertionError("annihilation must not be enforced by the relay any more")

    def stage(ann, garden, boss):
        n = Notes()
        boot_stages._stage_annihilation(type("Eng", (), {"_annihilation": ann, "_garden": garden, "_weeklyboss": boss})(),
                                        n, Log())
        return n.sent

    A_LINE = "明日方舟 · 剿灭：本周还没打满，开关开着（Annihilation）"
    G_LINE = "鸣潮 · 周常乐园：本周还没做，每趟都会去检查"
    B_LINE = "鸣潮 · 周本：千傀重楼，本周还没领满"
    B_FULL = "鸣潮 · 周本：千傀重楼 本周三次已领满，暂停到下周一"

    boss, garden = Gate(B_LINE, B_LINE), Gate(G_LINE, G_LINE)
    check("both roll over: one notice, annihilation status first", stage(AnniStatus(A_LINE), garden, boss),
          [("🗓️ 新的一周", "\n".join([A_LINE, G_LINE, B_LINE]))])
    check("weekly boss is really put back before saying so", boss.enforced, 1)
    check("weekly garden likewise", garden.enforced, 1)
    check("only the garden rolls over: the other two still report",
          stage(AnniStatus(A_LINE), Gate(G_LINE, G_LINE), Gate("", B_FULL)),
          [("🗓️ 新的一周", "\n".join([A_LINE, G_LINE, B_FULL]))])
    check("nothing rolls over: nothing sent (annihilation alone never triggers it)",
          stage(AnniStatus(A_LINE), Gate("", G_LINE), Gate("", B_LINE)), [])
    check("no annihilation gate: the other lines still go out", stage(None, Gate(G_LINE, G_LINE), Gate("", B_LINE)),
          [("🗓️ 新的一周", "\n".join([G_LINE, B_LINE]))])


def _part_garden_gate():
    """周常乐园的周门：本周做完就关掉检查，周一 04:00 开回来。"""
    from ark_relay.features import annihilation as garden
    from ark_relay.features.annihilation import week_key
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.core.statestore import StateStore

    print("[周界：周一 04:00]")   # 周一 04:00 才翻篇。03:59 跑的那轮必须还算上一周。
    mon = datetime(2026, 8, 24, 3, 59, tzinfo=SERVER_TZ)      # 周一 03:59
    check("周一 03:59 和上周日同一周", week_key(mon) == week_key(mon - timedelta(hours=6)), True)
    check("周一 04:01 已经是新的一周", week_key(mon + timedelta(minutes=2)) != week_key(mon), True)

    print("[记账 → 落盘 → 周一恢复]")
    tmp = tmpdir()
    # 造一份和机器上一样的母本：<automas>/data/<sid>/Default/ConfigFile/DailyTask.json
    f = _wjson(_cfgdir(tmp / "automas", "c5e96ddc") / "DailyTask.json",
               {"Which to Farm": "Forgery Challenge", garden.KEY: [garden.TASK_NAME, "Other Task"], "Exit After Task": True},
               ensure_ascii=False, indent=2)
    automas = tmp / "automas"

    def tasks() -> list[str]:
        return _rjson(f)[garden.KEY]

    def other_keys() -> dict:
        return {k: v for k, v in _rjson(f).items() if k != garden.KEY}

    def saved():
        return StateStore(tmp, read_only=True).get("weekly", "garden")

    now = datetime(2026, 8, 26, 12, 0, tzinfo=SERVER_TZ)   # 周三
    g = garden.GardenGate(tmp, automas)
    before_other = other_keys()
    check("第一次记账有回话", bool(g.on_success(now)), True)
    check("记账**不碰配置**（落盘留给 enforce）", garden.TASK_NAME in tasks(), True)
    check("状态文件记下了本周", saved()["done_week"], week_key(now))
    check("同一周重复记账不再啰嗦", g.on_success(now), "")
    check("enforce 生效", g.enforce(now), True)
    check("检查已关掉", garden.TASK_NAME in tasks(), False)
    check("同组别的任务没被误伤", "Other Task" in tasks(), True)
    check("DailyTask 其余键原样保留", other_keys(), before_other)
    check("已经关掉了就不再重复写", g.enforce(now), False)

    nxt = now + timedelta(days=7)
    check("新的一周会把检查放回去", g.enforce(nxt), True)
    check("检查回来了", garden.TASK_NAME in tasks(), True)
    check("过期记账留给开机清", saved().get("done_week"), week_key(now))
    check("开机清账并说新的一周", bool(g.maybe_reopen(nxt)), True)
    check("过期记账已清掉", saved() or {}, {})

    g.on_success(nxt)
    with mock.patch.object(garden, "atomic_write_text", lambda f, text: None):   # the write "went through", the file did not change
        check("写了但读回来没变：不算改成", g.enforce(nxt), False)
        check("……开关还在（没谎称关了）", garden.TASK_NAME in tasks(), True)
    check("下一轮照常写成", g.enforce(nxt), True)

    # 找不到母本时必须安静地不动手，而不是抛异常把中继带崩
    g2 = garden.GardenGate(tmp, tmp / "nowhere")
    g2._save({"done_week": week_key(now)})
    check("母本找不到时 enforce 返回 False 而不炸", g2.enforce(now), False)


def _part_garden_rollover_after_tick():
    """A periodic tick after Monday 04:00 must not eat the weekly garden's roll-over."""
    import boot_stages
    from ark_relay.core import texts
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features import annihilation as G
    from ark_relay.features.annihilation import week_key

    SAT = datetime(2026, 10, 3, 20, 0, tzinfo=SERVER_TZ)
    TICK = datetime(2026, 10, 5, 4, 43, 37, tzinfo=SERVER_TZ)
    TICK2 = datetime(2026, 10, 5, 5, 0, 0, tzinfo=SERVER_TZ)
    BOOT = datetime(2026, 10, 5, 8, 46, 3, tzinfo=SERVER_TZ)

    class AtBoot(G.GardenGate):
        """The gate as the boot stage calls it (no `now`), pinned to 10-05 08:46:03."""

        def maybe_reopen(self, now=None):
            return super().maybe_reopen(now or BOOT)

        def enforce(self, now=None):
            return super().enforce(now or BOOT)

        def week_line(self, now=None):
            return super().week_line(now or BOOT)

    class Log:
        def exception(self, *a, **k):
            fails.append("boot stage logged an exception")

        def warning(self, *a, **k):
            pass

    def switch_on() -> bool:
        return G.TASK_NAME in _rjson(f)[G.KEY]

    check("10-03 is game-week 2026-W40", week_key(SAT), "2026-W40")
    check("10-05 04:43 is the new week 2026-W41", week_key(TICK), "2026-W41")

    print("\n[garden done in W40, switched off]")
    tmp = tmpdir()
    f = _wjson(_cfgdir(tmp / "automas") / "DailyTask.json", {G.KEY: [G.TASK_NAME]})
    g = AtBoot(tmp / "state", tmp / "automas")
    g.on_success(SAT)
    check("switched off in W40", (g.enforce(SAT), switch_on()), (True, False))

    print("\n[Monday 04:43:37 tick puts the switch back; 05:00 tick finds nothing to do]")
    check("04:43:37 switch back on", (g.enforce(TICK), switch_on()), (True, True))
    check("05:00 no change", g.enforce(TICK2), False)
    check("not done this week", g.settings(TICK2), {"本周已完成": False})

    print("\n[08:46:03 boot: the garden still rolls over into the new week]")
    n = Notes()
    boot_stages._stage_annihilation(type("E", (), {"_garden": g, "_weeklyboss": None, "_annihilation": None})(), n, Log())
    check("a new-week notice goes out", [t for t, _ in n.sent], [texts.NEW_WEEK])
    check("it carries the garden's line", [b for _, b in n.sent], ["鸣潮 · 周常乐园：本周还没做，每趟都会去检查"])
    check("asked again: nothing more", g.maybe_reopen(), "")
    check("switch stays on", switch_on(), True)


def _part_garden_unified():
    """周常乐园和剿灭、周本一套接口：settings / week_line / maybe_reopen / configure。"""
    from ark_relay.features import annihilation as G
    from ark_relay.core.config import SERVER_TZ

    TMP = tmpdir()
    f = _wjson(_cfgdir(TMP / "automas") / "DailyTask.json", {G.KEY: ["Check Weekly Garden"]})

    def listed():
        return G.TASK_NAME in _rjson(f)[G.KEY]

    MON = datetime(2026, 9, 7, 8, 48, tzinfo=SERVER_TZ)
    SUN = datetime(2026, 9, 6, 12, 0, tzinfo=SERVER_TZ)
    NOT_DONE, DONE = "鸣潮 · 周常乐园：本周还没做，每趟都会去检查", "鸣潮 · 周常乐园：本周已完成，暂停检查到下周一"
    g = G.GardenGate(TMP / "state", TMP / "automas")

    print("[默认开着、本周没做]")
    check("settings", g.settings(SUN), {"本周已完成": False})
    check("week_line", g.week_line(SUN), NOT_DONE)

    print("[周日做完 → 记账、摘掉]")
    check("on_success 的话", g.on_success(SUN), DONE)
    check("本周已完成", g.settings(SUN)["本周已完成"], True)
    check("week_line", g.week_line(SUN), DONE)
    check("enforce 摘掉", g.enforce(SUN), True)
    check("母本里没了", listed(), False)

    print("[周一开机 → maybe_reopen 清账并给出状态行，enforce 挂回去]")
    check("maybe_reopen", g.maybe_reopen(MON), NOT_DONE)
    check("再问就不说了", g.maybe_reopen(MON), "")
    check("enforce 挂回去", g.enforce(MON), True)
    check("母本里回来了", listed(), True)

    print("[没有总开关：和剿灭一样只显示状态]")
    check("settings 里没有开关", "开" in g.settings(MON), False)
    check("没有 configure", hasattr(g, "configure"), False)


def _part_nest_patch_visible():
    """A refused nest patch must not leave every report saying 「只打落渊南丘」."""
    import hashlib
    from ark_relay.core import texts
    from ark_relay.core import plan
    from ark_relay.features import okww_overlay
    from ark_relay.features.okww_overlay import nest_patch_present

    _FAKE_OVERLAY = b"# fake installed overlay\n"
    _FAKE_SHA = hashlib.sha256(_FAKE_OVERLAY).hexdigest()[:16]
    FIND = "NightmareNestTask.find_nest"

    def okww():
        """An OK-WW folder with an installed ark_overrides.py matching _FAKE_SHA."""
        root = tmpdir()
        dest = okww_overlay.target(root)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(_FAKE_OVERLAY)
        return root

    def report_is(rep):
        return mock.patch.object(okww_overlay, "last_report", lambda: rep)

    print("[改动在不在，看 OK-WW 自己写下的那份报告，不看配置也不看源文件]")
    for label, rep, want in (
            ("绑上了就是在", {"applied": [FIND], "skipped": [], "error": ""}, True),
            ("被跳过了就是不在", {"applied": [], "error": "", "skipped": [{"what": FIND, "why": "上游正文变了"}]}, False),
            ("整个文件炸了也是不在", {"error": "Traceback ..."}, False),
            ("raised after binding find_nest: present", {"applied": [FIND], "error": "Traceback ..."}, True),
            ("raised before binding find_nest: absent", {"applied": ["FarmEchoTask.run"], "error": "Traceback ..."}, False),
            ("报告 sha 过期时说不知道，不拿旧报告当真", {"applied": [FIND], "overlay_sha": "0000000000000000"}, None),
            ("还没有报告时说不知道，不瞎猜", {}, None)):
        with report_is({"overlay_sha": _FAKE_SHA, **rep} if rep else {}):
            check(label, nest_patch_present(okww()), want)
    check("目录是 None 时说不知道", nest_patch_present(None), None)

    print("\n[补丁没贴上时，明日安排必须改口]")
    nest = {"Only Farm These Nests": "落渊南丘"}
    zh = {"Tacet Discord Nest": "残象聚落"}
    os.environ["ARK_OKWW_DIR"] = str(okww())
    with report_is({"applied": [FIND], "skipped": [], "overlay_sha": _FAKE_SHA}):
        good = plan._okww_nest_bit({}, nest, [], zh)
    check("贴上了就照常说只打南丘", "只打落渊南丘" in (good or ""), True)
    nw = _LogGrab(logging.WARNING)
    plan.log.addHandler(nw)
    plan._last_error.clear()
    with report_is({"applied": [], "overlay_sha": _FAKE_SHA, "skipped": [{"what": FIND, "why": "结构变了"}]}):
        bad = plan._okww_nest_bit({}, nest, [], zh)
    check("没贴上时日报省略该项（绝不塞警告文案）", bad, "")
    check("没贴上时改走 WARNING 推企微群并点名本该只打哪",
          any("本该只打落渊南丘" in r.getMessage() and "这一轮不会刷巢穴" in r.getMessage() for r in nw.records), True)

    print("\n[通知标题要分得出「贴上了」和「贴不上」]")
    check("全都贴上了", texts.patches(3, ["a 已贴上", "b 已贴上", "c 已贴上"]), "🩹 OK-WW 补丁（3 条）")
    t = texts.patches(3, ["a 已贴上", "巢穴任务**贴不上了**（上游结构变了）", "c 已贴上"])
    check("有贴不上的就换标题", t.startswith("⚠️"), True)
    check("标题里写清几条没贴上", "1 条没贴上" in t, True)
    check("没传明细时不瞎报", texts.patches(2), "🩹 OK-WW 补丁（2 条）")
    check("写不进去也算没贴上", texts.patches(1, ["某补丁 写不进去"]).startswith("⚠️"), True)


def _part_nest_source_and_strings():
    """The health check's 「nest source = upstream's own」 item follows OK-WW's updates; the two
    nest sentences the relay reads are written by our own override."""
    from ark_relay.features import okww_overlay as O
    from ark_relay.features import outcome as collector_okww, outcome

    UPSTREAM = b"class NightmareNestTask:\n    def run(self):\n        pass\n"
    NEWER = UPSTREAM + b"\n# a later OK-WW release\n"
    WORK = ("data", "apps", "ok-ww", "working", "src", "task")
    REPO = ("data", "apps", "ok-ww", "repo", "src", "task")

    def machine(work, repo=None):
        root = tmpdir()
        for parts, data in ((WORK, work), (REPO, repo)):
            if data is not None:
                f = root.joinpath(*parts, "NightmareNestTask.py")
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_bytes(data)
        return root

    for title, work, repo, want, why_label, words in (
            ("the running copy is OK-WW's own checkout: green, whatever version",
             NEWER, NEWER, True, "says size and sha1", (f"{len(NEWER)} 字节", "sha1")),
            ("someone edited the running copy: red",
             NEWER + b"x = 1\n", NEWER, False, "says it differs from OK-WW's own copy", ("有人改过",)),
            ("the running copy missing: red", None, NEWER, False, "says it cannot read it", ("读不了运行的那份",)),
            ("OK-WW's own checkout missing: red, says it cannot tell",
             NEWER, None, False, "says the checkout is unreadable", ("git 副本读不了",))):
        print(f"\n[{title}]")
        ok, why = O.nest_source_pristine(machine(work, repo))
        check("ok" if want else "not ok", ok, want)
        check(why_label, all(w in why for w in words), True)
    check("ok with CRLF on the machine", O.nest_source_pristine(machine(UPSTREAM.replace(b"\n", b"\r\n"), UPSTREAM))[0], True)

    patched = O.source_text()
    print("\n[读的那两句话，写的一侧必须还在补丁源码里]")
    check("「已打满」在补丁里", outcome._NEST_ALL_FULL in patched, True)
    check("「没找到点位」在补丁里", outcome._NEST_NOT_FOUND in patched, True)
    check("collector 那份正则也匹配补丁里的句子", bool(collector_okww._OKWW_NEST_FULL.search(patched)), True)
    print("\n[两个读的模块用的是同一句话，不许各写一份]")
    check("outcome 与 collector 一致", bool(collector_okww._OKWW_NEST_FULL.search(outcome._NEST_ALL_FULL)), True)


def _part_wuwa_banners():
    """Wuthering Waves banners: how the bulletin and the notices are read (2026-10-13 audit); a debut
    whose name has a middle dot is not dropped as a rerun."""
    import ark_relay.features.banners as _b
    from ark_relay.features import wuwa as W

    print("[collaboration and memory banners: 联动 / 忆旅 as well as 活动]")
    for kind in ("活动", "联动", "忆旅"):
        body = f"<p>全新角色</p><p>5星共鸣者「某人」</p><p>※可通过[某池]角色{kind}唤取获得</p><p>全新武器</p>"
        check(f"bulletin pool name, 角色{kind}唤取", W.parse_wuwa_preview(body), [("某人", "某池")])
        nb = W.parse_wuwa_notice_banners({"recommend": [{
            "tabTitle": f"[某池]角色{kind}唤取",
            "content": "5星角色「某人」 活动时间✦ 2026年10月01日11:00 ~ 2026年10月22日09:59"}]})
        check(f"notice banner, 角色{kind}唤取", [(x.name, x.chars) for x in nb], [("某池", ("某人",))])
    check("a weapon banner is still not a character banner",
          W.parse_wuwa_notice_banners({"recommend": [{
              "tabTitle": "「碎骨」武器联动唤取",
              "content": "5星武器「某刀」 活动时间✦ 2026年10月01日11:00 ~ 2026年10月22日09:59"}]}), [])

    def home(*tabs):
        """A wiki homepage with one character tab per (banner, entry id, start, end)."""
        return {"code": 200, "data": {"contentJson": {"sideModules": [{
            "title": "角色活动唤取",
            "content": {"tabs": [{"name": n, "countDown": {"dateRange": [a, z]},
                                  "imgs": [{"linkConfig": {"entryId": e}}]} for n, e, a, z in tabs]}}]}}}

    def run_wuwa(now, page, notice, names, catalogue=None):
        """_wuwa against fakes; (banners, notes, WARNING messages, trace)."""
        def fake(url, *a, **k):
            if url == W._WW_NOTICE:
                return notice
            if url.endswith("/wiki/core/homepage/getPage"):
                return page
            if url.endswith("/getEntryDetail"):
                eid = dict(x.split("=") for x in a[1].decode().split("&"))["id"]
                return {"code": 200, "data": {"name": names[eid]}}
            if url.endswith("/wiki/core/catalogue/item/getPage"):
                return {"code": 200, "data": {"results": {"records": catalogue or []}}}
            raise OSError(f"offline: {url}")
        g = Grab2()
        _b.log.addHandler(g)
        notes: dict = {}
        tr = _b.Trace.new()
        with mock.patch.multiple(_b, _json=fake, _text=_offline):
            got, _nxt = _b._wuwa(now, notes=notes, trace=tr)
        return got, notes, [m for lv, m in g.recs if lv == logging.WARNING], tr

    print("[no debut read from a fetched bulletin: warn, and report the running pools]")
    NOW = datetime(2026, 10, 13, 12, 0)
    page = home(("某某之池", "1", "2026-10-01 11:00", "2026-10-22 09:59"))
    renamed = {"game": [{"tabTitle": "3.7版本更新公告", "content": "<p>全新角色</p><p>5星共鸣者「某人」</p>"}]}
    got, _notes, warns, _t = run_wuwa(NOW, page, renamed, {"1": "某人"})
    check("bulletin title changed: the running pool is still reported", [b.name for b in got], ["某某之池"])
    check("…with a WARNING naming why", [m for m in warns if "读不出这一版的新角色" in m and "版本内容说明" in m] != [], True)
    reshaped = {"game": [{"tabTitle": "3.7版本内容说明", "content": "<p>全新角色</p><p>五星角色：某人</p><p>全新武器</p>"}]}
    got, _notes, warns, _t = run_wuwa(NOW, page, reshaped, {"1": "某人"})
    check("全新角色 format changed: the running pool is still reported", [b.name for b in got], ["某某之池"])
    check("…with a WARNING", [m for m in warns if "读不出这一版的新角色" in m and "写法变了" in m] != [], True)
    fine = {"game": [{"tabTitle": "3.7版本内容说明",
                      "content": "<p>全新角色</p><p>5星共鸣者「别人」</p><p>※可通过[别的池]角色活动唤取获得</p><p>全新武器</p>"}]}
    got, _notes, warns, _t = run_wuwa(NOW, page, fine, {"1": "某人"})
    check("a readable debut list still drops a rerun", [b.name for b in got], [])
    check("…without that WARNING", [m for m in warns if "读不出这一版的新角色" in m], [])

    print("[the next version's previewed characters leave out who is running now]")
    both = {"game": [{"tabTitle": "3.7版本内容说明",
                      "content": "<p>全新角色</p><p>5星共鸣者「心」</p><p>※可通过[但愿长圆如此夜]角色活动唤取获得</p>"
                                 "<p>5星共鸣者「锁暝」</p><p>※可通过[余心所向九死未悔]角色活动唤取获得</p><p>全新武器</p>"}]}
    second = home(("余心所向九死未悔", "S", "2026-10-22 10:00", "2026-11-11 11:59"))

    def badge(name, a, z):
        return {"name": name, "content": {"showTeaserIcon": True, "showTeaserIconNum": 2, "teaserDateRange": [a, z]}}

    cat = [badge("锁暝", "2026-09-03 00:00:00", "2027-09-03 00:00:00"),
           badge("新来的", "2026-10-20 00:00:00", "2026-11-12 00:00:00")]
    got, notes, _w, _t = run_wuwa(datetime(2026, 10, 22, 21, 30), second, both, {"S": "锁暝"}, cat)
    check("the running debut is reported", [b.name for b in got], ["余心所向九死未悔"])
    check("the 下期 note names only the one not out yet", notes.get("鸣潮", ""), "官方已预告下一版新角色：新来的")

    print("[no debut read (the fallback): this version's second half is not the next version's]")
    first = home(("但愿长圆如此夜", "X", "2026-10-01 11:00", "2026-10-22 09:59"))
    five = {"game": [{"tabTitle": "3.7版本内容说明",
                      "content": "<p>全新角色</p><p>五星共鸣者「心」</p><p>※可通过[但愿长圆如此夜]角色活动唤取获得</p>"
                                 "<p>五星共鸣者「锁暝」</p><p>※可通过[余心所向九死未悔]角色活动唤取获得</p><p>全新武器</p>"}]}
    cat13 = [badge("锁暝", "2026-09-03 00:00:00", "2027-09-03 00:00:00"),
             badge("新来的", "2026-10-01 00:00:00", "2026-11-12 00:00:00")]
    got, notes, warns, _t = run_wuwa(NOW, first, five, {"X": "心"}, cat13)
    check("fixture: no debut read, the running pool still reported",
          ([b.name for b in got], any("读不出这一版的新角色" in m for m in warns)), (["但愿长圆如此夜"], True))
    check("the bulletin's own second-half character is not called next version's",
          notes.get("鸣潮", ""), "官方已预告下一版新角色：新来的")
    untitled = {"game": [{"tabTitle": "3.7版本更新公告", "content": "<p>五星共鸣者「锁暝」</p>"}]}
    got, notes, _w, _t = run_wuwa(NOW, first, untitled, {"X": "心"}, cat13)
    check("no bulletin text at all: no 「next version」 claim, since none can be told apart",
          "下一版" in notes.get("鸣潮", ""), False)

    print("[middle dot: parsers fold every middle dot to U+00B7]")
    WIKI = "秧秧·玄翎"       # U+00B7, as the wiki writes it
    GAME = "秧秧・玄翎"       # U+30FB, as the game notice writes it
    notice = {
        "game": [{"tabTitle": "3.7版本内容说明",
                  "content": f"<p>全新角色</p><p>5星共鸣者「{GAME}」</p><p>※可通过[某某之池]角色活动唤取获得</p><p>全新武器</p>"}],
        "recommend": [{"tabTitle": "[某某之池]角色活动唤取",
                       "content": f"5星角色「{GAME}」 活动时间✦ 2026年10月01日11:00 ~ 2026年10月22日09:59"}],
    }
    check("bulletin debut", W.parse_wuwa_preview(notice["game"][0]["content"]), [(WIKI, "某某之池")])
    check("notice banner", W.parse_wuwa_notice_banners(notice)[0].chars, (WIKI,))
    for dot in ("·", "・", "･", "•", "‧"):
        check(f"U+{ord(dot):04X} folds", W._one_dot(f"秧秧{dot}玄翎"), WIKI)

    print("[_wuwa keeps the running debut]")
    got, _notes, _w, tr = run_wuwa(NOW, home(("某某之池", 777, "2026-10-01 11:00", "2026-10-22 09:59")), notice, {"777": WIKI})
    check("the running debut is reported", [(b.name, b.chars) for b in got], [("某某之池", (WIKI,))])
    check("the game notice is matched to it", any("游戏公告" in x and "某某之池" in x for x in tr.sources), True)


def _part_wuwa_update_close():
    """Closing WuWa for real: the game, OK-WW and the Kuro launcher (preupdate_okww._okww_close)."""
    from ark_relay.core import winproc
    from ark_relay.features import echofarm
    from ark_relay.features import preupdate as pk

    root = PureWindowsPath("D:/Wuthering Waves")
    print("[启动器进程：按启动器目录前缀认 launcher.exe 和 launcher_main.exe]")
    for label, path, rooted, want in (
            ("版本子目录里的 launcher_main.exe", "D:\\Wuthering Waves\\2.6.5.0\\launcher_main.exe", True, True),
            ("入口壳 launcher.exe", "D:\\Wuthering Waves\\launcher.exe", True, True),
            ("斜杠和大小写不影响", "d:/wuthering waves/2.6.5.0/LAUNCHER_MAIN.EXE", True, True),
            ("别的目录同名不算", "C:\\Other\\launcher_main.exe", True, False),
            ("前缀要到目录边界（Wuthering Waves Game 不算）", "D:\\Wuthering Waves Game\\launcher.exe", True, False),
            ("同目录别的程序不算", "D:\\Wuthering Waves\\2.6.5.0\\Client.exe", True, False),
            ("没有目录时按 \\Wuthering Waves\\ 这一段认 launcher_main.exe",
             "D:\\Wuthering Waves\\2.6.5.0\\launcher_main.exe", False, True),
            ("没有目录时游戏本体目录不算", "D:\\Wuthering Waves Game\\launcher_main.exe", False, False)):
        check(label, pk._is_wuwa_launcher(path, *((root,) if rooted else ())), want)

    print("[winproc 结束启动器：按 PID 校验并只记返回 True 的那个]")
    PROCS = [
        winproc.ProcInfo(4242, "launcher.exe", "D:\\Wuthering Waves\\launcher.exe", (), 1.0),
        winproc.ProcInfo(4343, "launcher_main.exe", "D:\\Wuthering Waves\\2.6.5.0\\launcher_main.exe", (), 1.0),
        winproc.ProcInfo(5151, "launcher_main.exe", "C:\\Program Files\\Other\\launcher_main.exe", (), 1.0),
    ]

    class R:
        def __init__(self, rc=0, out=b""):
            self.returncode, self.stdout, self.stderr = rc, out, b""

    find_calls, kill_pids = [], []

    def fake_find(names, *, cmdline_sub=None, exe_under=None):
        names_t = tuple(names)
        find_calls.append(names_t)
        if "launcher_main.exe" in names_t:
            return winproc.ProcState.ALIVE, PROCS
        return winproc.ProcState.GONE, []

    def fake_tpid(pid, *, expected_name=None, tree=False, timeout=10.0):
        kill_pids.append(pid)
        return (True, "") if pid == 4242 else (False, "拒绝访问")

    with mock.patch.multiple(winproc, find_by_name=fake_find, terminate_pid=fake_tpid):
        stopped = pk._stop_wuwa_launcher(root)
    check("两个都试了（按 PID）", kill_pids, [4242, 4343])
    check("只记返回成功的那个", stopped, [4242])
    check("别处的不碰", 5151 in kill_pids, False)
    check("列进程一次查两个名字", sum(1 for c in find_calls if "launcher_main.exe" in c and "launcher.exe" in c), 1)

    print("[_okww_close：关完复查，剩下的从桌面会话再关一次，再说实话]")
    bat = tmpdir() / "ark-okww-stop.bat"
    echofarm.STOP_BAT = str(bat)          # never the repo cwd
    alive = {"game": ["Client-Win64-Shipping.exe"], "procs": [PROCS[1]]}
    echofarm.game_alive = lambda timeout=None: list(alive["game"])
    calls = []

    def find_alive(names, *, cmdline_sub=None, exe_under=None):
        if "launcher_main.exe" in tuple(names):
            return (winproc.ProcState.ALIVE if alive["procs"] else winproc.ProcState.GONE), list(alive["procs"])
        return winproc.ProcState.GONE, []

    def close(find, run, **kw):
        """_okww_close with the in-session kills refused ("session 0") and `run` as subprocess.run."""
        with mock.patch.multiple(winproc, find_by_name=find,
                                 terminate_pid=lambda pid, *, expected_name=None, tree=False, timeout=10.0: (False, "session 0"),
                                 terminate_by_name=lambda names, *, tree=False, timeout=10.0: (False, "session 0")), \
                mock.patch.object(subprocess, "run", run):
            return pk._okww_close(sleep=lambda s: None, launcher_root=root, **kw)

    def run2(cmd, *a, **k):
        calls.append(list(cmd))
        if cmd[:2] == ["schtasks", "/run"]:
            alive["game"], alive["procs"] = [], []    # the desktop door worked
        return R()

    check("桌面那边关掉了 → []", close(find_alive, run2), [])
    text = bat.read_text(encoding="utf-8")
    check("bat 里按 PID 关启动器", "taskkill /F /PID 4343" in text, True)
    check("bat 里照旧按名字关游戏", 'taskkill /F /IM "Client-Win64-Shipping.exe"' in text, True)
    check("走了计划任务", any(c[:2] == ["schtasks", "/run"] for c in calls), True)

    alive.update(game=["Client-Win64-Shipping.exe"], procs=[PROCS[1]])
    check("都没关掉 → 点名", close(find_alive, lambda cmd, *a, **k: (calls.append(list(cmd)), R())[1]),
          ["Client-Win64-Shipping.exe", "launcher_main.exe"])

    clock = [0.0]

    def slow_find(names, *, cmdline_sub=None, exe_under=None):
        if "launcher_main.exe" in tuple(names):
            clock[0] += 20
            return winproc.ProcState.ALIVE, list(alive["procs"])
        return winproc.ProcState.GONE, []

    looks = []
    real_left = pk._okww_left
    with mock.patch.object(pk, "_okww_left", lambda r, t=None: looks.append(t) or real_left(r, t)):
        left = close(slow_find, lambda cmd, *a, **k: R(), clock=lambda: clock[0])
    check("限时：用完 STOP_OKWW_SECONDS 就不再看（不是看满十次）", 1 < len(looks) < 10, True)
    check("……每次给查询的预算不超过剩下的", all(t is not None and t <= echofarm.STOP_OKWW_SECONDS for t in looks), True)
    check("……照实说还在", left, ["Client-Win64-Shipping.exe", "launcher_main.exe"])

    alive.update(game=[], procs=[])
    with mock.patch.object(winproc, "find_by_name", lambda names, *, cmdline_sub=None, exe_under=None: (winproc.ProcState.UNKNOWN, [])):
        left, pids = pk._okww_left(root)
    check("启动器列表读不到 → 说读不到，不当没了", left, ["鸣潮启动器（查不到它还开没开着）"])
    check("…也没有 PID 可关", pids, [])

    print("[启动器列表：进程表 UNKNOWN 不当成「启动器已关」（审计 11-08 A-22）]")
    for label, ans, want in (
        ("进程表不可读 (UNKNOWN)", (winproc.ProcState.UNKNOWN, []), None),
        ("进程表可读且为空 (GONE)", (winproc.ProcState.GONE, []), []),
        ("进程表可读且命中启动器", (winproc.ProcState.ALIVE, [PROCS[0]]), [(4242, PROCS[0].exe)]),
    ):
        with mock.patch.object(winproc, "find_by_name", lambda names, *, cmdline_sub=None, exe_under=None, _a=ans: _a):
            check(label, pk._wuwa_launcher_procs(root), want)


def _part_boss_table_matches():
    from ark_relay.core.wuwa_tables import wuwa_boss

    PAGE = [(1, "天傀劫煞"), (2, "万囿牢·朽躯"), (3, "梦魇亚当·重锤"), (4, "无铭探索者")]
    check("手机那份和中继一字不差", PAGE, wuwa_boss.choices())

    print("\n[没登记的位置只说「第 N 个」，不许猜]")
    check("登记过的给名字", wuwa_boss.label(1), "天傀劫煞")
    check("没登记的说第几个", wuwa_boss.label(9), "第 9 个")
    check("不是数字也不崩", wuwa_boss.label("x"), "第 x 个")
    check("no VERIFIED constant (nothing read it)", hasattr(wuwa_boss, "VERIFIED"), False)
    check("天傀劫煞 is listed under 瑝珑·梦州 (2026-09-30 re-read)", wuwa_boss.BOSSES[1], ("天傀劫煞", "瑝珑·梦州"))

    print("\n[状态包里不许再带这张表——放进去当天就撑爆了 ntfy 的上限]")
    feat_dir = Path(__file__).resolve().parents[1] / "ark_relay" / "features"
    phone_files = [feat_dir / "phone.py", *sorted((feat_dir / "phone_parts").glob("*.py"))]
    bosses_hits = [p.name for p in phone_files if '"bosses"' in p.read_text(encoding="utf-8")]
    check("phone.py 及 phone_parts/*.py 均不发 bosses", bosses_hits, [])


def _part_sanity_plan_write_rollback():
    """sanity_plan.set_plan handles backup/write/rollback PermissionError without crashing phone batches;
    the backup goes to <state>/backups (config.backup_file), never beside the master."""
    from ark_relay.features import phone as inbox
    from ark_relay.features import sanity_plan

    STATE = tmpdir()
    os.environ["ARK_STATE_DIR"] = str(STATE)
    BAKS = STATE / "backups" / "mxu-MaaEnd.json"

    def make_master() -> tuple[Path, Path, str]:
        root = tmpdir() / "automas"
        mf = _plan_master(root, ps_on=True, ess_on=False, daily=False, protoset=False)
        return root, mf, mf.read_text(encoding="utf-8")

    def baks() -> list[Path]:
        return sorted(BAKS.glob("mxu-MaaEnd.json.*.bak"))

    def corrupt_then_fail(path, text, newline=None):
        Path(path).write_text("{corrupt", encoding="utf-8")
        raise OSError("disk full")

    def lock_write(path, text, newline=None):
        raise PermissionError(13, "file locked by MaaEnd", str(path))

    def fail_rollback(path, data):
        raise PermissionError(13, "rollback denied", str(path))

    def fail_backup(src, tag="", *a, **kw):
        raise PermissionError(13, "dir read-only", str(src))

    print("[1. 目标文件被锁：atomic_write_text 报 PermissionError 且原文件未坏 → 不覆写、不抛异常、批处理不中断]")
    am, mf, before = make_master()
    written_back: list = []
    with mock.patch.multiple(sanity_plan, atomic_write_text=lock_write,
                             atomic_write_bytes=lambda path, data: written_back.append(Path(path))):
        ok, msg = sanity_plan.set_plan(am, "Essence")
        check("返回失败而非未捕获 PermissionError", ok, False)
        check("说明原文件未改动", "写入失败，原文件未改动" in msg, True)
        check("没有往锁住的原文件写回", written_back, [])
        check("原文件内容一字未动", mf.read_text(encoding="utf-8"), before)
        check("备份在 state 目录，母本旁边什么也没留",
              (len(baks()), sorted(p.name for p in mf.parent.iterdir())), (1, ["mxu-MaaEnd.json"]))

        print("\n[1b. 手机指令批处理：sanity_plan 遇文件锁后继续执行后续指令并保留完整回执]")
        box = inbox.Inbox(tmpdir() / "state", automas_dir=am)
        with mock.patch.object(inbox, "apply_command", lambda cmd: (True, f"后续指令完成:{cmd.get('action')}")):
            out = box._apply([{"action": "sanity_plan", "tab": "Essence"}, {"action": "skip_today", "queue": "早班"}])
        check("两条指令都返回了回执", len(out), 2)
        check("第一条是理智方案失败回执", out[0].startswith("✗ 理智方案：写入失败"), True)
        check("第二条后续指令照常执行并拿回执", out[1], "✅ 后续指令完成:skip_today")

    print("\n[2. 写入中途损坏原文件且目标可写 → 正常从备份回滚]")
    am2, mf2, before2 = make_master()
    with mock.patch.object(sanity_plan, "atomic_write_text", corrupt_then_fail):
        ok, msg = sanity_plan.set_plan(am2, "Essence")
    check("返回失败并说明已回滚", (ok, "写入失败，已回滚" in msg), (False, True))
    check("原文件已恢复成备份内容", mf2.read_text(encoding="utf-8"), before2)

    print("\n[3. 原文件损坏且回滚也报 PermissionError → 不抛异常并点出备份在哪]")
    am3, _mf3, _before3 = make_master()
    with mock.patch.multiple(sanity_plan, atomic_write_text=corrupt_then_fail, atomic_write_bytes=fail_rollback):
        ok, msg = sanity_plan.set_plan(am3, "Essence")
    check("回滚失败也不抛异常", ok, False)
    check("回执说明未能回滚并点出备份", ("未能回滚" in msg, bool(baks()) and str(baks()[-1]) in msg), (True, True))

    print("\n[4. 备份阶段自身报 PermissionError → 不抛异常、原文件未动]")
    am4, mf4, before4 = make_master()
    with mock.patch.object(sanity_plan, "backup_file", fail_backup):
        ok, msg = sanity_plan.set_plan(am4, "Essence")
    check("备份失败返回失败不抛异常", (ok, "备份母本失败" in msg), (False, True))
    check("原文件未动", mf4.read_text(encoding="utf-8"), before4)


def _part_weeklyboss_plan():
    """多周周本轮换计划：下周起生效、按周推进 达妮娅→辛吉勒姆→换回天演溯心，并写目标核对文件与覆盖层定位。"""
    from ark_relay.features import okww_overlay, weeklyboss as W
    from ark_relay.core.config import SERVER_TZ

    TMP = tmpdir()
    LOG = TMP / "ok.log"
    os.environ["ARK_OKWW_LOG"] = str(LOG)
    STATE = TMP / "state"
    STATE.mkdir()
    CFG = _cfgdir(TMP / "automas")
    DAILY, FARM = CFG / "DailyTask.json", CFG / "FarmEchoTask.json"
    _wjson(DAILY, {W.KEY: ["Auto Farm all Nightmare Nest"]})
    _wjson(FARM, {"Teleport to Boss": W.WEEKLY, "Which Weekly Boss to Teleport": 1, "Repeat Farm Count": 3, "Boss Level": "90"})

    g = W.WeeklyBossGate(STATE, TMP / "automas")
    # 模拟 2026-12-15（2026-W51）本周已打满天演溯心（#1）
    T_W51 = datetime(2026, 12, 15, 9, 20, tzinfo=SERVER_TZ)
    g._save({"index": 1, "name": "天演溯心", "done_week": "2026-W51"})

    ok, msg = g.set_plan(
        [
            {"index": 3, "name": "达妮娅", "domain": "虚妄诞生之种", "weeks": 3},
            {"index": 4, "name": "辛吉勒姆", "domain": "星海迷途之扉", "weeks": 3},
        ],
        return_to={"index": 1, "name": "天演溯心", "domain": "定序诸理之律"},
        start_next_week=True,
        now=T_W51,
    )
    check("登记计划成功", ok, True)
    check("回执含两段目标与回归目标", ("达妮娅(0/3周)" in msg, "辛吉勒姆(0/3周)" in msg, "回天演溯心" in msg), (True, True, True))
    g.enforce(T_W51)
    check("本周 W51 仍保持原第 1 个且不挂任务", (g.settings(T_W51)["第几个周本"], W.TASK_NAME in _rjson(DAILY)[W.KEY]), (1, False))

    def finish_week(dt, boss_name):
        LOG.write_text(f"周本名称原文: [{boss_name}_1.00]\n周本本周剩余次数原文: [本周剩余可收取次数：0/3]\n", encoding="utf-8")
        return g.on_success(dt)

    # 下周一 2026-12-21（2026-W52）：自动切到 达妮娅 #3
    W52 = datetime(2026, 12, 21, 9, 0, tzinfo=SERVER_TZ)
    line = g.maybe_reopen(W52)
    check("W52 开机新周通知已切达妮娅", "达妮娅" in line, True)
    g.enforce(W52)
    check("W52 母本已写第 3 个", _rjson(FARM)["Which Weekly Boss to Teleport"], 3)
    tf = _rjson(STATE / W.TARGET_FILE)
    check("W52 目标核对文件写入虚妄诞生之种", (tf["name"], tf["domain"]), ("达妮娅", "虚妄诞生之种"))

    # 连续刷满 3 周达妮娅（W52 / W53 / 2027-W01）
    m1 = finish_week(W52 + timedelta(hours=1), "达妮娅")
    check("W52 计 1/3 周", "1/3 周" in m1, True)
    check("W52 重复调用不重算", finish_week(W52 + timedelta(hours=2), "达妮娅"), "")

    W53 = W52 + timedelta(days=7)
    g.enforce(W53)
    m2 = finish_week(W53 + timedelta(hours=1), "达妮娅")
    check("W53 计 2/3 周", "2/3 周" in m2, True)

    W01 = W53 + timedelta(days=7)
    g.enforce(W01)
    m3 = finish_week(W01 + timedelta(hours=1), "达妮娅")
    check("第 3 周满自动推进到辛吉勒姆", ("3/3 周已完成" in m3, "辛吉勒姆" in m3), (True, True))
    check("目标核对文件已切星海迷途之扉", _rjson(STATE / W.TARGET_FILE)["domain"], "星海迷途之扉")

    # 连续刷满 3 周辛吉勒姆（W02 / W03 / W04）
    W02 = W01 + timedelta(days=7)
    g.enforce(W02)
    check("W02 母本已写第 4 个", _rjson(FARM)["Which Weekly Boss to Teleport"], 4)
    finish_week(W02 + timedelta(hours=1), "辛吉勒姆")

    W03 = W02 + timedelta(days=7)
    g.enforce(W03)
    finish_week(W03 + timedelta(hours=1), "辛吉勒姆")

    W04 = W03 + timedelta(days=7)
    g.enforce(W04)
    m6 = finish_week(W04 + timedelta(hours=1), "辛吉勒姆")
    check("第 6 周满自动换回天演溯心并清计划", ("全部完成" in m6, "天演溯心" in m6, "plan" not in g._load()), (True, True, True))

    W05 = W04 + timedelta(days=7)
    g.enforce(W05)
    check("W05 母本已恢复第 1 个", _rjson(FARM)["Which Weekly Boss to Teleport"], 1)
    check("W05 目标核对文件已恢复定序诸理之律", _rjson(STATE / W.TARGET_FILE)["domain"], "定序诸理之律")

    # 手动 configure 应清除自动计划与目标核对文件；带 name/domain 时同时锁定副本名核对文件
    g.set_plan([{"index": 3, "name": "达妮娅", "domain": "虚妄诞生之种", "weeks": 2}], now=W05)
    g.configure(index=2)
    check("手动改周本后清掉计划且删目标文件", ("plan" not in g._load(), (STATE / W.TARGET_FILE).exists()), (True, False))
    g.set_plan([{"index": 3, "name": "达妮娅", "domain": "虚妄诞生之种", "weeks": 2}], now=W05)
    ok_named, msg_named = g.configure(index=1, name="划定时代之锚·战歌重奏", domain="划定时代之锚")
    tf_named = _rjson(STATE / W.TARGET_FILE)
    check("带副本名改周本清计划并写目标核对文件",
          (ok_named, "划定时代之锚·战歌重奏" in msg_named, "plan" not in g._load(), tf_named["domain"], tf_named["index"]),
          (True, True, True, "划定时代之锚", 1))

    # 覆盖层按副本名定位回归（含向下滚轮 1 次命中辛吉勒姆同排前往按钮）
    src = okww_overlay.source_text()
    ns = {"re": __import__("re"), "os": os, "json": json, "Path": Path}
    # 仅编译语法校验 + 提取 _click_weekly_by_domain 与 _norm_zh 行为验证
    compile(src, "ark_overrides.py", "exec")
    m = __import__("re").search(r"(WEEKLY_TARGET_FILE = .*?def _install_teleport)", src, __import__("re").S)
    check("覆盖层包含 _click_weekly_by_domain", m is not None, True)
    exec(m.group(1).rsplit("def _install_teleport", 1)[0], ns)
    ns["_BOOK_SCREENS"] = ["team_close"]

    class _Box:
        def __init__(self, name, y, h=40):
            self.name, self.y, self.height = name, y, h

    class _FakeTask:
        height = 1080
        def __init__(self):
            self.scrolled = 0
            self.clicked = None
            self.logs = []
        def box_of_screen(self, *a): return a
        def sleep(self, _s): pass
        def log_info(self, s): self.logs.append(s)
        def draw_boxes(self, **_kw): pass
        def scroll_relative(self, _x, _y, d): self.scrolled += d
        def ocr(self, box=None):
            if self.scrolled == 0:
                return [_Box("定序诸理之律", 300), _Box("虚妄诞生之种", 640)]
            return [_Box("虚妄诞生之种", 400), _Box("星海迷途之扉", 660)]
        def _book_proceed_buttons(self):
            if self.scrolled == 0:
                return [_Box("btn1", 305), _Box("btn3", 645)]
            return [_Box("btn3", 405), _Box("btn4", 665)]
        def click(self, btn, **_kw): self.clicked = btn.name
        def wait_feature(self, *_a, **_kw): return _Box("team_close", 0)

    ft = _FakeTask()
    res = ns["_click_weekly_by_domain"](ft, "星海迷途之扉")
    check("覆盖层滚轮后精准点中星海迷途之扉对应按钮", (res, ft.clicked, ft.scrolled < 0), (True, "btn4", True))

    class _DirectChallengeTask(_FakeTask):
        def ocr(self, box=None):
            if box and box[0] >= 0.60:
                return [_Box("直接挑战", 302)]
            return [_Box("划定时代之锚·战歌重奏", 300)]
        def _book_proceed_buttons(self):
            return []

    dt = _DirectChallengeTask()
    res_dc = ns["_click_weekly_by_domain"](dt, "划定时代之锚")
    check("覆盖层 _book_proceed_buttons 漏识时兜底点中同排「直接挑战」", (res_dc, dt.clicked), (True, "直接挑战"))


if __name__ == "__main__":
    sys.exit(run_parts([_part_annihilation_no_progress, _part_annihilation_not_healed_by_routine, _part_annihilation_status,
                        _part_annihilation_unreadable_none, _part_annihilation_skipped_checked_on_skland,
                        _part_annihilation_day_rechecked, _part_sanity_plan_both_on, _part_sanity_plan_master,
                        _part_sanity_plan_reward_names, _part_sanity_plan_weekday, _part_sanity_span,
                        _part_weeklyboss_count, _part_weeklyboss_cycle, _part_weeklyboss_reopen, _part_weeklyboss_plan,
                        _part_garden_gate, _part_garden_rollover_after_tick, _part_garden_unified, _part_nest_patch_visible,
                        _part_nest_source_and_strings, _part_wuwa_banners, _part_wuwa_update_close,
                        _part_boss_table_matches, _part_sanity_plan_write_rollback]))
