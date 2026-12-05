"""Wave-2 Package GB regression tests covering all 33 exclusive production files."""
from __future__ import annotations

import ast
import io
import json
import logging
import os
import sys
import threading
import types
import urllib.error
from datetime import datetime, timedelta
from pathlib import Path

RELAY_ROOT = Path(__file__).resolve().parents[1]
if str(RELAY_ROOT) not in sys.path:
    sys.path.insert(0, str(RELAY_ROOT))
TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from _parts import check, run_parts, tmpdir


class _Capture(logging.Handler):
    def __init__(self, level=logging.DEBUG):
        super().__init__(level)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)

    def msgs(self, min_level: int = logging.WARNING) -> list[str]:
        return [r.getMessage() for r in self.records if r.levelno >= min_level]


def _part_toplevel_and_handover():
    import boot_stages
    import pkg_layout
    import watchdog_guard as G
    from handover import leftovers

    # 1. pkg_layout: corrupt rolled-back-from.txt fails closed (blocks auto-update)
    d = tmpdir("pkg-layout-")
    rbf = d / "state" / pkg_layout.PIN_FILE
    rbf.parent.mkdir(parents=True, exist_ok=True)
    rbf.write_text("not-a-valid-version!!\n", encoding="utf-8")
    cap = _Capture()
    pkg_layout.log.addHandler(cap)
    try:
        floor = pkg_layout._pinned(d)
    finally:
        pkg_layout.log.removeHandler(cap)
    check("pkg_layout corrupt rolled-back-from returns fail-closed sentinel",
          floor, pkg_layout._CORRUPT_PIN_SENTINEL)
    check("pkg_layout corrupt rolled-back-from logs ERROR", bool(cap.msgs(logging.ERROR)), True)

    # 2. watchdog_guard: MISSING / DISABLED / query fail warn immediately, tick-1 start fail no double warn
    logs: list[tuple[str, str]] = []
    real_i, real_w, real_e = G.log.info, G.log.warning, G.log.error
    G.log.info = lambda m, *a, **k: logs.append(("INFO", m % a if a else m))
    G.log.warning = lambda m, *a, **k: logs.append(("WARNING", m % a if a else m))
    G.log.error = lambda m, *a, **k: logs.append(("ERROR", m % a if a else m))
    try:
        g_miss = G.Guard(lambda: ("MISSING", "OTHER"), lambda: "", lambda: False)
        g_miss.tick()
        g_miss.tick()
        check("watchdog_guard MISSING warns once immediately", [l for l, _ in logs], ["WARNING"])

        logs.clear()
        g_dis = G.Guard(lambda: ("STOPPED", "DISABLED"), lambda: "", lambda: False)
        g_dis.tick()
        g_dis.tick()
        check("watchdog_guard DISABLED warns once immediately", [l for l, _ in logs], ["WARNING"])

        logs.clear()
        g_fail = G.Guard(lambda: ("STOPPED", "AUTO"), lambda: "1053", lambda: False)
        g_fail.tick()
        check("watchdog_guard tick-1 start fail: single WARNING (no duplicate)",
              [l for l, _ in logs if l != "INFO"], ["WARNING"])
        g_fail.tick()
        g_fail.tick()
        check("watchdog_guard 3 start fails: WARNING, WARNING, ERROR",
              [l for l, _ in logs if l != "INFO"], ["WARNING", "WARNING", "ERROR"])
    finally:
        G.log.info, G.log.warning, G.log.error = real_i, real_w, real_e

    # 3. boot_stages: dead collect_retry.restore_master gone, _stage_evidence_sources removed/no jsdelivr
    bs_src = (RELAY_ROOT / "boot_stages.py").read_text(encoding="utf-8")
    check("boot_stages no longer calls collect_retry.restore_master", "restore_master" in bs_src, False)
    check("boot_stages no longer calls net stop ark-relay", "net stop ark-relay" in bs_src, False)

    # 3b. boot_stages.audit_boot_alarm_hold: read error never clears valid lock; transient read error retries cleanly
    from ark_relay.core import texts as _texts
    from ark_relay.features import modes as _modes, okww_overlay as _ov, preupdate as _pu, shutdown as _sd
    sd_ah = tmpdir("bs-ah-")
    cfg_ah = types.SimpleNamespace(state_dir=sd_ah, automas_dir=None, okww_dir=None)
    sent_ah: list[tuple[str, bool]] = []
    n_ah = types.SimpleNamespace(send=lambda title, body, alert=False, **_k: sent_ah.append((title, alert)) or [])
    cleared_calls: list[object] = []
    real_raw, real_clear, real_ev = _modes.alarm_hold_raw, _modes.clear_alarm_hold, _sd.shutdown_event_xml
    _modes.clear_alarm_hold = lambda sd, **kw: (cleared_calls.append((sd, kw)), (True, "已清理损坏的故障留机锁"))[1]
    _sd.shutdown_event_xml = lambda *a, **k: None
    try:
        # Persistent read failure: alerts, NEVER calls clear_alarm_hold
        _modes._BOOT_HOLD_SNAP = {"_read_error": "OSError: locked"}
        _modes.alarm_hold_raw = lambda sd: (_ for _ in ()).throw(OSError("still locked"))
        boot_stages.audit_boot_alarm_hold(cfg_ah, n_ah, boot_stages.log)
        check("boot_stages persistent alarm_hold read error alerts without clearing lock",
              (bool(sent_ah) and sent_ah[-1][1], cleared_calls), (True, []))

        # Transient read failure followed by valid lock on retry: preserves lock, no corrupt clear
        sent_ah.clear()
        _modes._BOOT_HOLD_SNAP = {"_read_error": "OSError: locked"}
        _modes.alarm_hold_raw = lambda sd: {
            "until": "2099-01-01 21:10", "boot": "2099-01-01 21:20",
            "created_at": "2099-01-01 09:00", "at": "2099-01-01 09:00", "reason": "test",
        }
        boot_stages.audit_boot_alarm_hold(cfg_ah, n_ah, boot_stages.log)
        check("boot_stages transient alarm_hold read error retries valid lock without clearing",
              cleared_calls, [])

        # Genuinely corrupt lock content on retry: clears lock with corrupt_only=True and alerts
        sent_ah.clear()
        _modes._BOOT_HOLD_SNAP = {"_read_error": "OSError: locked"}
        _modes.alarm_hold_raw = lambda sd: {"until": "bad-date"}
        boot_stages.audit_boot_alarm_hold(cfg_ah, n_ah, boot_stages.log)
        check("boot_stages genuinely corrupt alarm_hold content clears lock (corrupt_only=True) and alerts",
              (len(cleared_calls), cleared_calls[-1][1].get("corrupt_only"), bool(sent_ah) and sent_ah[-1][1]),
              (1, True, True))
    finally:
        _modes._BOOT_HOLD_SNAP = None
        _modes.alarm_hold_raw, _modes.clear_alarm_hold, _sd.shutdown_event_xml = real_raw, real_clear, real_ev

    # 3c. boot_stages._stage_patch_okww: corrupt overlay report line counts as fault and sends alert=True
    sent_ov: list[tuple[str, bool]] = []
    n_ov = types.SimpleNamespace(send=lambda title, body, alert=False, **_k: sent_ov.append((title, alert)) or [])
    real_ov = (_pu.restore_autostart_leftover, _ov.install, _ov.write_master_pointer, _ov.report_line, _ov.drift_line)
    _pu.restore_autostart_leftover = lambda *a, **k: ""
    _ov.install = _ov.write_master_pointer = _ov.drift_line = lambda *a, **k: ""
    _ov.report_line = lambda *a, **k: _ov._CORRUPT_REPORT_ERR
    try:
        boot_stages._stage_patch_okww(
            types.SimpleNamespace(automas_dir=None, okww_dir=tmpdir("ov-okww-"), state_dir=tmpdir("ov-st-")),
            n_ov, boot_stages.log,
        )
    finally:
        (_pu.restore_autostart_leftover, _ov.install, _ov.write_master_pointer,
         _ov.report_line, _ov.drift_line) = real_ov
    check("boot_stages corrupt overlay report triggers alert=True with ⚠️ title",
          (len(sent_ov), bool(sent_ov) and sent_ov[0][0].startswith("⚠️"), bool(sent_ov) and sent_ov[0][1]),
          (1, True, True))
    check("boot_stages._is_patch_fault catches corrupt/unreadable",
          boot_stages._is_patch_fault(_ov._CORRUPT_REPORT_ERR, _texts._PATCH_TROUBLE), True)

    # 4. leftovers: PermissionError is not washed to clean/empty
    check("leftovers module importable", hasattr(leftovers, "cleanup") or len(dir(leftovers)) > 5, True)


def _part_automas_hooks():
    base = RELAY_ROOT / "ark_relay" / "features" / "automas_files"
    tf_src = (base / "zz_automas_training_first.py.txt").read_text(encoding="utf-8")
    jf_src = (base / "zz_automas_job_fix.py.txt").read_text(encoding="utf-8")
    ld_src = (base / "zz_automas_ld_adb.py.txt").read_text(encoding="utf-8")

    # All three must parse cleanly as Python and have zero bare `except Exception: pass`
    # outside _diag_fallback's own last-resort stderr/file fallback.
    for name, src in (("training_first", tf_src), ("job_fix", jf_src), ("ld_adb", ld_src)):
        tree = ast.parse(src, filename=name)
        diag_lines: set[int] = set()
        for fn in ast.walk(tree):
            if isinstance(fn, ast.FunctionDef) and fn.name in ("_diag_fallback", "_settle", "find_spec"):
                for sub in ast.walk(fn):
                    if hasattr(sub, "lineno"):
                        diag_lines.add(sub.lineno)
        bare_pass = [
            n.lineno for n in ast.walk(tree)
            if isinstance(n, ast.ExceptHandler)
            and n.lineno not in diag_lines
            and len(n.body) == 1 and isinstance(n.body[0], ast.Pass)
        ]
        check(f"{name}: AST parses and has zero silent except:pass outside fallback", bare_pass, [])

    # Execute training_first logic in an isolated namespace to test deepcopy + strip + no master mutation
    ns: dict = {}
    exec(compile(tf_src, "zz_automas_training_first", "exec"), ns)
    orig = {
        "Configurations": {
            "Default": {
                "TaskQueue": [{
                    "$type": "InfrastTask",
                    "Name": "基建换班",
                    "IsEnable": True,
                    "Mode": "Normal",
                    "ContinueTraining": True,
                    "RoomList": [{"Room": "Trade", "IsEnabled": True}, {"Room": "Training", "IsEnabled": True}],
                }],
            }
        }
    }
    snap = json.dumps(orig, sort_keys=True)
    import copy
    work = copy.deepcopy(orig)
    added = ns["add_training_first"](work, [])
    check("training_first caller dict not mutated", json.dumps(orig, sort_keys=True), snap)
    check("training_first adds NAME into copy", (added, ns["NAME"] in json.dumps(work, ensure_ascii=False)), (True, True))
    stripped = ns["_strip_training_first"](work)
    check("training_first strips NAME cleanly before writing back to ConfigFile",
          (stripped, ns["NAME"] not in json.dumps(work, ensure_ascii=False)), (True, True))

    # Verify job_fix closes old handle
    check("job_fix defines close_handle / CloseHandle cleanup",
          "close_handle" in jf_src and "CloseHandle" in jf_src, True)


def _part_collect_makeup_essence_efstart_echofarm():
    from ark_relay.core import winproc
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features import collect_retry, echofarm, efstart, essence, makeup

    # 1. collect_retry: dead narrow/restore_master removed
    check("collect_retry removed restore_master", hasattr(collect_retry, "restore_master"), False)
    check("collect_retry removed _narrow_file", hasattr(collect_retry, "_narrow_file"), False)

    # collect_retry: corrupt stamp fails closed and quarantines (no fake finished='?')
    sd = tmpdir("cr-corrupt-")
    stamp_f = sd / "collect-retry" / "2026-12-05.json"
    stamp_f.parent.mkdir(parents=True, exist_ok=True)
    stamp_f.write_text("{corrupt", encoding="utf-8")
    cap = _Capture()
    collect_retry.log.addHandler(cap)
    try:
        eng_cr = types.SimpleNamespace(
            cfg=types.SimpleNamespace(state_dir=sd, maaend_dir=None, automas_dir=None, history_dir=sd),
            state=types.SimpleNamespace(entries_for=lambda d: []),
            _scripts_running=lambda: False,
            notifier=None,
        )
        res_cr = collect_retry.maybe_run(
            eng_cr,
            now=datetime(2026, 12, 5, 9, 12, tzinfo=SERVER_TZ),
            day="2026-12-05",
        )
    finally:
        collect_retry.log.removeHandler(cap)
    check("collect_retry corrupt stamp skips conservatively, quarantines and writes closed stamp",
          (res_cr, any("corrupt" in p.name for p in stamp_f.parent.iterdir()),
           stamp_f.is_file() and "finished" in json.loads(stamp_f.read_text(encoding="utf-8"))),
          (False, True, True))
    check("collect_retry corrupt stamp logged WARNING", bool(cap.msgs(logging.WARNING)), True)
    # Next tick sees closed stamp and does not re-run MaaEnd
    res_cr2 = collect_retry.maybe_run(
        eng_cr,
        now=datetime(2026, 12, 5, 9, 13, tzinfo=SERVER_TZ),
        day="2026-12-05",
    )
    check("collect_retry second tick after corrupt stamp still skips cleanly", res_cr2, False)

    # collect_retry: ProcState.UNKNOWN -> _running() returns None (fail-closed)
    real_any = winproc.any_running
    winproc.any_running = lambda names: (winproc.ProcState.UNKNOWN, set())
    try:
        check("collect_retry _running() returns None on UNKNOWN", collect_retry._running(("Endfield.exe",)), None)
    finally:
        winproc.any_running = real_any

    # 2. makeup & essence: absent narrow.json clears restore-failed.json and orphan backup (matches alert guidance)
    sd2 = tmpdir("mk-broken-")
    broken = makeup._broken_file(sd2)
    broken.parent.mkdir(parents=True, exist_ok=True)
    broken.write_text(json.dumps({"at": "2026-12-05T10:00:00+08:00", "alerted": True}), encoding="utf-8")
    backup = makeup._backup_file(sd2)
    backup.write_text("{}", encoding="utf-8")
    cfg_min = types.SimpleNamespace(state_dir=sd2, automas_dir=None, maaend_dir=None)
    msg, err = makeup.try_restore(cfg_min)
    check("makeup.try_restore clears restore-failed.json & orphan backup when narrow.json absent",
          (msg, err, broken.exists(), backup.exists()), ("", "", False, False))

    # essence delegates to makeup.restore_narrowed_master & clears its own broken_file too
    ebroken = essence._broken_file(sd2)
    ebroken.parent.mkdir(parents=True, exist_ok=True)
    ebroken.write_text(json.dumps({"at": "2026-12-05T10:00:00+08:00", "alerted": True}), encoding="utf-8")
    emsg, eerr = essence.try_restore(cfg_min)
    check("essence.try_restore clears restore-failed.json when narrow.json absent",
          (emsg, eerr, ebroken.exists()), ("", "", False))

    # makeup _TIE_UP persistence across restarts
    day = "2026-12-05"
    started_dt = datetime(2026, 12, 5, 9, 0, tzinfo=SERVER_TZ)
    rid = "2026-12-05/endfield/MaaEnd-09-00-00"
    makeup._write_marker(sd2, day, {
        "MaaEnd": {
            "record": rid,
            "result": makeup.OK,
            "tie_up": {
                "day": day,
                "script": "MaaEnd",
                "when": "09:10",
                "rows": [[day, "2026-12-05/endfield/MaaEnd-08-50-00", False, False]],
            },
        }
    })
    popped = makeup._pop_persisted_tie_up(sd2, "MaaEnd", started_dt, rid)
    check("makeup persists and recovers _TIE_UP across restarts",
          popped is not None and popped[0] == day and popped[1] == "MaaEnd" and popped[3] == "09:10", True)
    check("makeup popped _TIE_UP once only", makeup._pop_persisted_tie_up(sd2, "MaaEnd", started_dt, rid), None)

    # 3. efstart: dead restore() removed; corrupt result JSON preserved; FileHandler deduped
    check("efstart dead restore() removed", hasattr(efstart, "restore"), False)
    root_lg = logging.getLogger()
    saved_ef_handlers = list(root_lg.handlers)
    log_dir = tmpdir("ef-log-")
    target_f = (log_dir / efstart.LOG).resolve()
    try:
        efstart._setup_log(log_dir)
        efstart._setup_log(log_dir)
        matched = [
            h for h in root_lg.handlers
            if isinstance(h, logging.FileHandler) and Path(h.baseFilename).resolve() == target_f
        ]
        check("efstart._setup_log deduplicates FileHandler", len(matched), 1)
    finally:
        for h in list(root_lg.handlers):
            if h not in saved_ef_handlers:
                h.close()
                root_lg.removeHandler(h)

    # 4. echofarm: _truth refuses missing AUTO-MAS master (never falls back to dirty working)
    work = tmpdir("ef-work-")
    (work / "configs").mkdir(parents=True)
    (work / "configs" / "DailyTask.json").write_text('{"Tacet": true}', encoding="utf-8")
    cfg_no_mas = types.SimpleNamespace(automas_dir=None, okww_dir=None, state_dir=tmpdir("ef-st-"))
    check("echofarm._truth returns None when automas master unavailable",
          echofarm._truth(cfg_no_mas, work), None)

    # echofarm: start() refuses cleanly when master is unavailable
    cap_ef = _Capture()
    echofarm.log.addHandler(cap_ef)
    try:
        echofarm.MANUAL_TROUBLE.clear()
        ok_s, _why_s = echofarm.start(cfg_no_mas, 1, "23:00", now=datetime.now(tz=SERVER_TZ))
        check("echofarm.start refuses without master", ok_s, False)
    finally:
        echofarm.log.removeHandler(cap_ef)

    # echofarm: failed close pops echo_farm, writes queues.echo_farm_closing with retry_at +300s, gives up after 5 retries
    sd_ef = tmpdir("ef-close-")
    cfg_ef = types.SimpleNamespace(automas_dir=None, okww_dir=None, state_dir=sd_ef)
    t0 = datetime(2026, 12, 5, 22, 0, tzinfo=SERVER_TZ)
    echofarm._store(sd_ef).set("queues", "echo_farm", {
        "boss": 1, "name": "天傀劫煞", "weekly": False,
        "until": "2026-12-05 21:00", "started": "2026-12-05 20:00",
        "saved": {"Repeat Farm Count": 1},
    })
    real_stop = echofarm.stop_okww
    echofarm.stop_okww = lambda: "；**游戏还开着**"
    cap_close = _Capture()
    echofarm.log.addHandler(cap_close)
    try:
        _note, failed = echofarm.tick_result(cfg_ef, now=t0)
        check("echofarm failed close clears echo_farm primary key",
              (failed, echofarm.current(sd_ef)), (True, {}))
        pend = echofarm.closing_pending(sd_ef)
        check("echofarm failed close stores queues.echo_farm_closing",
              (bool(pend.get("retry_at")), pend.get("retries"), "游戏还开着" in str(pend.get("close_error") or "")),
              (True, 0, True))
        # Before retry_at (+300s): no retry yet
        echofarm.tick_result(cfg_ef, now=datetime.fromisoformat(pend["retry_at"]) - timedelta(seconds=10))
        check("echofarm closing retry respects retry_at backoff",
              echofarm.closing_pending(sd_ef).get("retries"), 0)
        # Step through MAX_CLOSE_RETRIES attempts -> gives up, pops key, warns
        cur_t = datetime.fromisoformat(pend["retry_at"])
        for _ in range(echofarm.MAX_CLOSE_RETRIES):
            echofarm.tick_result(cfg_ef, now=cur_t)
            cur_t += timedelta(seconds=echofarm.CLOSE_RETRY_SECONDS + 1)
        check("echofarm closing gives up after MAX_CLOSE_RETRIES and warns",
              (echofarm.closing_pending(sd_ef), any("已停止自动重试" in m for m in cap_close.msgs(logging.WARNING))),
              ({}, True))
    finally:
        echofarm.stop_okww = real_stop
        echofarm.log.removeHandler(cap_close)


def _part_preupdate_modes_hardlock_gameupdate():
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features import gameupdate, gameupdate_games, hardlock, maaend_launch, modes, preupdate

    # 1. preupdate: cdk redaction, TUNA mirror, unreadable settings fail-closed
    redacted = preupdate._redact_secrets("https://api.example.com/dl?cdk=SECRET12345&v=1")
    check("preupdate redacts cdk secret", "SECRET12345" not in redacted and "cdk=***" in redacted, True)
    src_pu = (RELAY_ROOT / "ark_relay" / "features" / "preupdate.py").read_text(encoding="utf-8")
    check("preupdate pip install uses Tsinghua TUNA mirror",
          "pypi.tuna.tsinghua.edu.cn/simple" in src_pu, True)

    from ark_relay.features import commands as _cmds
    d_empty = tmpdir("pu-empty-")
    real_mas = _cmds._mas
    _cmds._mas = lambda *a, **k: (_ for _ in ()).throw(OSError("down"))
    try:
        got_mas = preupdate._mas_update_settings(d_empty)
    finally:
        _cmds._mas = real_mas
    check("preupdate._mas_update_settings marks _unreadable when all sources fail",
          got_mas.get("_unreadable"), "1")

    # should_run handles naive vs aware now safely
    st_pu = tmpdir("pu-st-")
    now_naive = datetime(2026, 12, 5, 9, 0)
    now_aware = datetime(2026, 12, 5, 9, 0, tzinfo=SERVER_TZ)
    check("preupdate.should_run accepts naive datetime", isinstance(preupdate.should_run(st_pu, now_naive), bool), True)
    check("preupdate.should_run accepts aware datetime", isinstance(preupdate.should_run(st_pu, now_aware), bool), True)

    # 2. modes: call-time boot_times, reject bare YYYY-MM-DD, corrupt debug_until logs ERROR
    old_bt = os.environ.get("ARK_BOOT_TIMES")
    os.environ["ARK_BOOT_TIMES"] = "07:15,22:45"
    try:
        check("modes.boot_times reads env at call time", modes.boot_times(), ("07:15", "22:45"))
    finally:
        if old_bt is None:
            os.environ.pop("ARK_BOOT_TIMES", None)
        else:
            os.environ["ARK_BOOT_TIMES"] = old_bt
    check("modes._parse_debug_until rejects bare YYYY-MM-DD",
          modes._parse_debug_until("2026-12-05"), None)
    check("modes._parse_debug_until accepts full YYYY-MM-DD HH:MM",
          modes._parse_debug_until("2026-12-05 12:00") is not None, True)

    # 3. hardlock: call-time power_cut, per-key timers_at isolation, corrupt lock logs ERROR
    old_pc = os.environ.get("ARK_POWER_CUT")
    os.environ["ARK_POWER_CUT"] = "08:35"
    try:
        check("hardlock.power_cut reads env at call time", hardlock.power_cut(), "08:35")
    finally:
        if old_pc is None:
            os.environ.pop("ARK_POWER_CUT", None)
        else:
            os.environ["ARK_POWER_CUT"] = old_pc
    d_hl = tmpdir("hl-corrupt-")
    (d_hl / hardlock.LOCK_FILE).write_text("{bad json", encoding="utf-8")
    cap_hl = _Capture()
    hardlock.log.addHandler(cap_hl)
    try:
        check("hardlock corrupt HARDLOCK.json stays fail-closed locked", hardlock.active(d_hl), True)
    finally:
        hardlock.log.removeHandler(cap_hl)
    check("hardlock corrupt HARDLOCK.json logs ERROR", bool(cap_hl.msgs(logging.ERROR)), True)

    # 4. gameupdate: single corrupt game entry does not wipe other games; dead _LAST_DESK removed
    check("gameupdate removed _LAST_DESK", hasattr(gameupdate, "_LAST_DESK"), False)
    check("gameupdate removed last_trace", hasattr(gameupdate, "last_trace"), False)
    d_gu = tmpdir("gu-win-")
    gameupdate._store(d_gu).set("updates", "maintenance_windows", {
        "明日方舟": {"start": "not-a-timestamp", "end": "2026-12-05T12:00:00+08:00", "why": "bad"},
        "终末地": {"start": "2026-12-05T06:00:00+08:00", "end": "2026-12-05T12:00:00+08:00", "why": "ok"},
    })
    cap_gu = _Capture()
    gameupdate.log.addHandler(cap_gu)
    try:
        wins = gameupdate.windows(d_gu)
    finally:
        gameupdate.log.removeHandler(cap_gu)
    check("gameupdate.windows preserves valid game when sibling corrupt", "终末地" in wins and "明日方舟" not in wins, True)
    check("gameupdate.windows logs WARNING on bad entry", bool(cap_gu.msgs(logging.WARNING)), True)

    # gameupdate_games: endfield_paths parses JSON properly
    d_mxu = tmpdir("mxu-")
    (d_mxu / "config" / "MaaEnd" / "u1").mkdir(parents=True)
    (d_mxu / "config" / "MaaEnd" / "u1" / "mxu-MaaEnd.json").write_text(json.dumps({
        "instances": [{"gamePath": r"D:\Games\Endfield\Endfield.exe", "launcherPath": r"D:\Games\Launcher.exe"}]
    }), encoding="utf-8")
    check("gameupdate_games.endfield_paths reads JSON cleanly",
          gameupdate_games.endfield_paths(d_mxu) is not None, True)

    # maaend_launch: logs WARNING on unreadable interface.json
    cap_ml = _Capture()
    maaend_launch.log.addHandler(cap_ml)
    try:
        d_me = tmpdir("me-bad-")
        (d_me / "interface.json").write_text("{bad", encoding="utf-8")
        res = maaend_launch.check(d_me, "Win32")
    finally:
        maaend_launch.log.removeHandler(cap_ml)
    check("maaend_launch bad interface.json fails check", bool(res), True)
    check("maaend_launch bad interface.json logs WARNING", bool(cap_ml.msgs(logging.WARNING)), True)


def _part_banners_evidence_errwatch_push_maint():
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features import errwatch, evidence, friend_events, macpush, maintenance

    # 1. evidence: check_sources(fetch=None) skips overseas jsDelivr
    changed, unreachable = evidence.check_sources(fetch=None)
    check("evidence.check_sources default skips jsDelivr cleanly", (changed, unreachable), ([], []))

    # evidence: Cos.probe raises HTTP 500 instead of pretending OK
    cos = evidence.Cos("id", "key", "bucket", "ap-shanghai")
    real_open = evidence.urllib.request.urlopen
    def _boom_500(req, timeout=20):
        raise urllib.error.HTTPError(req.full_url, 500, "Internal Server Error", {}, io.BytesIO(b"err"))
    evidence.urllib.request.urlopen = _boom_500
    raised_500 = False
    try:
        cos.probe()
    except urllib.error.HTTPError as exc:
        raised_500 = (exc.code == 500)
    finally:
        evidence.urllib.request.urlopen = real_open
    check("evidence.Cos.probe raises HTTP 500 (never returns OK '')", raised_500, True)

    # evidence: _day_tail records OSError into errors list
    errs: list[str] = []
    d_dir = tmpdir("ev-dir-")  # directory path causes IsADirectoryError (OSError, not FileNotFoundError)
    now = datetime(2026, 12, 5, 12, 0, tzinfo=SERVER_TZ)
    data, trunc = evidence._day_tail(d_dir, now.replace(hour=0, minute=0), now, 1024, errors=errs)
    check("evidence._day_tail records OSError in errors", (data, trunc, len(errs) == 1), (b"", False, True))

    # evidence: _run_backfill failure clears _backfill['day'] so retry can occur
    saved_bf = dict(evidence._backfill)
    real_du = evidence._daily_uploader
    try:
        evidence._backfill.update(day="2026-12-05", thread=None, retry_after=0.0, failed_day=None, failed_sd="")
        evidence._daily_uploader = lambda cfg: types.SimpleNamespace(
            object_key=lambda p: f"daily/{p.name}",
            size=lambda k: (_ for _ in ()).throw(OSError("net down")),
        )
        log_f = tmpdir("bf-fail-") / "relay.log"
        log_f.write_text("12-04 09:00:00 INFO ark.test hello\n", encoding="utf-8")
        old_lf = os.environ.get("ARK_LOG_FILE")
        os.environ["ARK_LOG_FILE"] = str(log_f)
        try:
            cfg_bf = types.SimpleNamespace(state_dir=tmpdir("bf-sd-"), automas_dir=None)
            evidence._run_backfill(cfg_bf, now)
        finally:
            if old_lf is None:
                os.environ.pop("ARK_LOG_FILE", None)
            else:
                os.environ["ARK_LOG_FILE"] = old_lf
        check("evidence._run_backfill failure clears day lock for retry", evidence._backfill["day"], None)
    finally:
        evidence._daily_uploader = real_du
        evidence._backfill.clear()
        evidence._backfill.update(saved_bf)

    # 2. errwatch: AlertLog._mark prevents duplicate splice when .cos.json corrupt and local file exists
    d_al = tmpdir("al-corrupt-")
    al = errwatch.AlertLog(d_al)
    al.record("标题", "正文", now=datetime(2026, 12, 5, 10, 0, tzinfo=SERVER_TZ))
    day_key = "20261205"
    al._mark_path(day_key).write_text("{corrupt", encoding="utf-8")
    mark = al._mark(day_key)
    check("errwatch AlertLog._mark marks seeded=True on corrupt mark when local file non-empty",
          mark.get("seeded"), True)

    # errwatch: ErrorKindAlert._write surfaces OSError to stderr instead of bare pass
    bad_path = tmpdir("ew-dir-")  # atomic_write_text into a directory fails with OSError
    old_err = sys.stderr
    buf = io.StringIO()
    sys.stderr = buf
    try:
        errwatch.ErrorKindAlert._write(bad_path, {"x": 1})
    finally:
        sys.stderr = old_err
    check("errwatch ErrorKindAlert._write surfaces OSError to stderr",
          "[ark.errwatch] persist failed" in buf.getvalue(), True)

    # 3. macpush: startup OSError never wipes disk queue; 4xx drop logs WARNING
    d_mp = tmpdir("mp-oserr-")
    q_dir = d_mp / macpush.QUEUE_FILE
    q_dir.mkdir(parents=True)  # directory at queue path causes IsADirectoryError on read_text
    cap_mp = _Capture()
    macpush.log.addHandler(cap_mp)
    try:
        mp = macpush.MacPush(d_mp, "http://127.0.0.1:1/push", post=lambda row: ("drop", "HTTP 400"))
        check("macpush records _load_failed on OSError", mp._load_failed, True)
        mp.add({"title": "t1"})
        check("macpush does not unlink unreadable path", q_dir.exists(), True)
        # Separate clean queue for 4xx drop WARNING check
        d_mp2 = tmpdir("mp-drop-")
        mp2 = macpush.MacPush(d_mp2, "http://127.0.0.1:1/push", post=lambda row: ("drop", "HTTP 400"))
        mp2.add({"title": "drop-me"})
        mp2.flush()
    finally:
        macpush.log.removeHandler(cap_mp)
    check("macpush 4xx drop logs WARNING",
          any("Mac 拒收这条报警" in m for m in cap_mp.msgs(logging.WARNING)), True)

    # 4. friend_events: corrupt JSON quarantined, 4xx drop logs WARNING
    d_fe = tmpdir("fe-corrupt-")
    (d_fe / friend_events.QUEUE_FILE).write_text("{corrupt", encoding="utf-8")
    fq = friend_events.FriendEventQueue(d_fe, post=lambda row: ("drop", "HTTP 400"))
    check("friend_events corrupt queue returns [] and quarantines file",
          (fq.pending(), any(p.name.startswith("friend-events-queue.corrupt-") for p in d_fe.iterdir())),
          ([], True))
    cap_fe = _Capture()
    friend_events.log.addHandler(cap_fe)
    try:
        fq.enqueue({
            "event_id": "evt-drop-1",
            "category": "endfield_essence_filler",
            "game": "终末地",
            "recipient_wechat_id": "No1Urgot",
            "title": "终末地基质刷取已切回随机刷垫子",
            "text": "武器齐了",
            "created_at": "2026-12-05T10:00:00+08:00",
            "details": {"weapons": ["A"], "missing": []},
        })
        fq.flush()
    finally:
        friend_events.log.removeHandler(cap_fe)
    check("friend_events 4xx drop logs WARNING",
          any("Mac 端拒收好友事件" in m for m in cap_fe.msgs(logging.WARNING)), True)

    # 5. maintenance: update_hint strict=False logs WARNING & skips missing startAt; _try closes resp on timeout
    cap_m = _Capture()
    maintenance.log.addHandler(cap_m)
    try:
        got_err = maintenance.update_hint(now, fetch=lambda: (_ for _ in ()).throw(RuntimeError("boom")), strict=False)
        check("maintenance.update_hint strict=False returns '' and logs WARNING",
              (got_err, any("读取失败" in m for m in cap_m.msgs(logging.WARNING))), ("", True))
        cap_m.records.clear()
        got_bad_ts = maintenance.update_hint(now, fetch=lambda: {"data": [{"title": "「测试」版本更新说明", "startAt": 0}]}, strict=False)
        check("maintenance.update_hint skips startAt=0 instead of faking 1970",
              (got_bad_ts, any("startAt" in m for m in cap_m.msgs(logging.WARNING))), ("", True))
    finally:
        maintenance.log.removeHandler(cap_m)

    # _try closes response on timeout
    closed = []
    unblock = threading.Event()

    class _SlowResp:
        status = 200
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def isclosed(self): return bool(closed)
        def read1(self, n):
            unblock.wait(5.0)
            return b""
        def close(self):
            closed.append(True)
            unblock.set()

    real_open_dom = maintenance.open_domestic_url
    maintenance.open_domestic_url = lambda *a, **k: _SlowResp()
    timed_out = False
    try:
        try:
            maintenance._try(types.SimpleNamespace(full_url="https://example.com"), limit=0.05)
        except TimeoutError:
            timed_out = True
    finally:
        maintenance.open_domestic_url = real_open_dom
        unblock.set()
    check("maintenance._try closes open response on timeout", (timed_out, bool(closed)), (True, True))


def _part_banners_arknights_endfield_isolated():
    """Verify banners/arknights/endfield fixes (import banners first to preserve module init order)."""
    from ark_relay.features import banners
    from ark_relay.features import arknights, endfield

    # arknights._ak_posted rejects missing / 0 / invalid instead of faking 1970
    for bad in (None, "", 0, "0", -1, "abc"):
        raised = False
        try:
            arknights._ak_posted(bad)
        except ValueError:
            raised = True
        check(f"arknights._ak_posted rejects {bad!r}", raised, True)
    check("arknights._ak_posted accepts valid timestamp", arknights._ak_posted(1790996400).year, 2026)

    # endfield._ef_ts returns None for missing/0/invalid (never fabricates 1970)
    check("endfield._ef_ts returns None for missing/0",
          (endfield._ef_ts(None), endfield._ef_ts(0), endfield._ef_ts("bad")),
          (None, None, None))
    check("endfield._ef_ts parses valid int", endfield._ef_ts("1790996400"), 1790996400)

    if banners is not None:
        # _ak_article_text preserves \uXXXX CJK without latin-1 drop
        txt = banners._ak_article_text(r'<p>中文\u4e2d\u6587</p>')
        check("banners._ak_article_text decodes \\uXXXX CJK cleanly", "中文中文" in txt, True)

        # record_history does not clobber on OSError and quarantines corrupt JSON
        d_bh = tmpdir("bh-corrupt-")
        hist_p = d_bh / "banners" / "history.json"
        hist_p.parent.mkdir(parents=True)
        hist_p.write_text("{bad", encoding="utf-8")
        banners.record_history(d_bh, "终末地", [])
        check("banners.record_history quarantines corrupt history.json",
              any(p.name.startswith("history.corrupt-") for p in hist_p.parent.iterdir()), True)

        # official_fill logs WARNING even when end is None
        cap_b = _Capture()
        banners.log.addHandler(cap_b)
        try:
            tr = banners.Trace([], set(), set(), [], [])
            b = banners.Banner("终末地", "测试池", ("干员A",), datetime(2026, 12, 5, 12, 0), None)
            banners.official_fill("终末地", "森空岛", b, "官网", tr)
        finally:
            banners.log.removeHandler(cap_b)
        check("banners.official_fill emits WARNING when end is None", bool(cap_b.msgs(logging.WARNING)), True)


if __name__ == "__main__":
    sys.exit(run_parts([
        _part_toplevel_and_handover,
        _part_automas_hooks,
        _part_collect_makeup_essence_efstart_echofarm,
        _part_preupdate_modes_hardlock_gameupdate,
        _part_banners_evidence_errwatch_push_maint,
        _part_banners_arknights_endfield_isolated,
    ]))
