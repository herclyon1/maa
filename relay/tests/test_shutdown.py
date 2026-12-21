"""Post-shift power-off, skip-next-shutdown mark, farm waits, alarm_hold, and StateStore."""
from __future__ import annotations

# ruff: noqa: PLC0415
import importlib.util, json, logging, os, re, shutil, sqlite3, subprocess, sys, threading, time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _parts import check, fails, fx_dir, mas_queue, mas_script, require, run_parts, tmpdir, write_mas_yaml

_SHARED = (check, fails, fx_dir, mas_queue, mas_script, require, tmpdir, write_mas_yaml)
RELAY = Path(__file__).resolve().parents[1]; REPO = RELAY.parent; sys.path.insert(0, str(RELAY))
_NO_PUSH = dict(WECOM_CORPID="", WECOM_SECRET="", WECOM_BOT_URL="", ARK_PHONE_TOPIC="")
_TWO_SHIFTS, _S123 = (("m", "早班", "09:00"), ("e", "晚班", "21:30")), [(i, {"ScriptId": i}) for i in ("s1", "s2", "s3")]
_three_scripts = lambda: [mas_script("s1", "MaaConfig", {"Info": {"Name": "s1", "Path": "D:\\MAA"}}),
                          mas_script("s2", "OkwwConfig", {"Info": {"Name": "s2", "Path": "D:\\ark\\okww"}}),
                          mas_script("s3", "MaaEndConfig", {"Info": {"Name": "s3", "Path": "D:\\MaaEnd"}})]
_shifts = lambda items, times=_TWO_SHIFTS: [mas_queue(u, {"Name": n, "TimeEnabled": True, "AfterAccomplish": "NoAction"}, times=[("t", {"Enabled": True, "Time": t})], items=items[u] if isinstance(items, dict) else items) for u, n, t in times]
_rec = lambda rid, s, u, a, b, ok=True, f=(), **m: {"run_id": rid, "script": s, "user": u, "started": a.isoformat(), "finished": b.isoformat(), "ok": ok, "failed_tasks": list(f), **m}
_ledger = lambda st, day, rows: (st / f"ledger-{day}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")


def _relay_env(queues, scripts=None, shutdown=True, **env):
    root = tmpdir(); automas, state = root / "AUTO-MAS", root / "state"; state.mkdir(); (root / "history").mkdir()
    write_mas_yaml(automas, queues=queues, scripts=_three_scripts() if scripts is None else scripts)
    os.environ.update(ARK_HISTORY_DIR=str(root / "history"), ARK_AUTOMAS_DIR=str(automas), ARK_STATE_DIR=str(state), SERVERCHAN_KEY="", **env)
    if shutdown: os.environ.update(ARK_SHUTDOWN_AFTER_RUN="1", ARK_SHUTDOWN_MIN_UPTIME="600")
    return root, automas, state


def _engine(notifier):
    from ark_relay.core import engine as eng
    from ark_relay.core.config import Config
    from ark_relay.core.ledger import State
    cfg = Config(); e = eng.Engine(cfg, source=None, state=State(cfg.state_dir), notifier=notifier); e._scripts_running = lambda: False; return e


class _Quiet:
    def __init__(self, ret=None): self.ret = [] if ret is None else ret
    def send(self, title, body="", **kw): return self.ret
    def send_group(self, title, body="", **kw): return self.ret


class _RecNotes:
    def __init__(self): self.sent = []
    def send(self, title, body="", *, alert=False, daily=False, **kw): self.sent.append((title, body, alert)); return []
    def send_group(self, title, body="", **kw): self.sent.append((title, body, False)); return []


class _LedgerEng:
    _gu_rerun_at = None
    def __init__(self, d, now): self.d, self.now, self.cfg, self.state = d, now, SimpleNamespace(state_dir=d, automas_dir=None), SimpleNamespace(read_ledger=self.read_ledger)
    def read_ledger(self, day):
        p = self.d / f"ledger-{day}.jsonl"
        rows = [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()] if p.is_file() else []
        return [e for e in rows if datetime.fromisoformat(e.get("finished") or e["started"]) <= self.now]
    def _round_is_manual(self, group): from ark_relay.features import shutdown; return shutdown._round_is_manual(self, group)


def _fixture_verdicts():
    from ark_relay.core import plan; from ark_relay.core.config import SERVER_TZ; from ark_relay.features import shutdown
    plan.schedule = lambda _d: [{"name": "早班", "times": ["09:00"], "items": ["s1"]}, {"name": "晚班", "times": ["21:30"], "items": ["s1"]}]
    at = lambda s: datetime.fromisoformat(f"2026-{s}").replace(tzinfo=SERVER_TZ)
    return (lambda d, w: (en := _LedgerEng(d, at(w))) and shutdown._last_round_manual(en, en.now, shutdown._recent_entries(en, en.now)),
            lambda d, w: (en := _LedgerEng(d, at(w))) and shutdown._shutdown_key(en, en.now))


def _without_unfixed_gate(shutdown):
    real = getattr(shutdown._shift_unfixed, "real", shutdown._shift_unfixed)
    off = lambda shift, entries, off_shift=frozenset(): []; off.real = real; shutdown._shift_unfixed = off; return real


def _restore_unfixed_after(fn):
    def wrapped():
        from ark_relay.features import shutdown; real = getattr(shutdown._shift_unfixed, "real", shutdown._shift_unfixed)
        try: return fn()
        finally: shutdown._shift_unfixed = real
    wrapped.__name__, wrapped.__doc__ = fn.__name__, fn.__doc__; return wrapped


def _part_shutdown_gates_and_modes():
    """Core shutdown gates, debug_until (incl. R-06 expiry), skip_next_shutdown, before_shutdown, countdown /a."""
    _, _, STATE = _relay_env(
        [mas_queue("q1", {"Name": "Evening-MAA", "TimeEnabled": True, "AfterAccomplish": "NoAction"},
                   times=[("t1", {"Enabled": True, "Time": "21:30"})], items=[("i1", {"ScriptId": "s1"})])],
        [mas_script("s1", "MaaConfig", {"Info": {"Name": "arknights", "Path": "D:\\MAA-v5.1.0-win-x64"}},
                    users=[("u1", {"Info": {"Name": "arknights"}, "Stage": {"Stage": "1-7", "MedicineNumb": 0}, "Task": {}})])])
    from ark_relay.core import engine as eng; from ark_relay.core.config import SERVER_TZ, Config
    from ark_relay.core.ledger import State; from ark_relay.core.notify import Notifier; from ark_relay.core.statestore import StateStore
    from ark_relay.features import errwatch, modes, shutdown as sd; from ark_relay.features.commands import ALLOWED, apply_command
    cfg = Config(); E = eng.Engine(cfg, source=None, state=State(cfg.state_dir), notifier=Notifier(cfg))
    E._scripts_running, E.state.report_sent, BOOT = (lambda: False), (lambda d: True), [None]; E._boot_time = lambda n: BOOT[0]
    day_at, at = (lambda d, h, m: datetime(2026, 8, d, h, m, tzinfo=SERVER_TZ)), (lambda h, m: datetime(2026, 8, 21, h, m, tzinfo=SERVER_TZ))
    ledgers = lambda by_d: [_ledger(STATE, f"2026-08-{d:02}", by_d.get(d, [])) for d in (20, 21, 22)]
    ledger, verdict = (lambda *rows: ledgers({21: rows})), (lambda now: sd.decide(E, now).code)
    run = {"script": "MAA", "started": at(21, 31).isoformat(), "finished": at(22, 15).isoformat(), "ok": True, "run_id": "x"}
    run_y, run_z = dict(run, run_id="y"), dict(run, run_id="z")
    dec_got = []
    for rows, hdl, st_, bt, now in (([run], True, at(21, 20), at(21, 20), at(22, 25)), ([run], False, at(22, 20), at(21, 20), at(22, 35)),
                                    ([run], True, at(21, 20), at(22, 20), at(22, 35)), ([run], True, at(21, 20), None, at(22, 35)),
                                    ([], True, at(21, 20), at(21, 20), at(21, 25)), ([], True, at(21, 20), at(8, 40), at(8, 50)),
                                    ([dict(run, finished=at(23, 50).isoformat())], True, at(21, 20), at(21, 20), at(23, 55))):
        ledger(*rows); E._handled_any, E._started_at, BOOT[0] = hdl, st_, bt; dec_got.append(verdict(now))
        if now == at(21, 25): dec_got.append(verdict(at(21, 40)) == "go")
    check("core decide() table", dec_got, ["go", "not-shift", "not-shift", "not-shift", "shift-ahead", False, "not-shift", "go"])

    calls, RC = [], {"/a": 0}
    eng.subprocess = SimpleNamespace(
        run=lambda args, *a, **k: (calls.append(list(args)), subprocess.CompletedProcess(
            args, RC["/a"] if list(args)[:2] == ["shutdown", "/a"] else 0, b"", b""))[1],
        CompletedProcess=subprocess.CompletedProcess)
    ledger(run); E._handled_any, E._started_at, BOOT[0] = True, at(21, 20), at(21, 20)
    E._last_round_manual, E._unfinished_queues = (lambda n, e: False), (lambda n, e: [])
    store = StateStore(STATE)
    dbg = lambda t=None: store.pop("modes", "debug_until") if t is None else store.set("modes", "debug_until", f"{t:%Y-%m-%d %H:%M}")
    clear = lambda *ks: [store.pop("modes", k) for k in ("shutdown_skipped", *ks)]
    power_offs = lambda: [c for c in calls if c[:2] == ["shutdown", "/s"]]
    def go(now): E._shutdown_issued = False; calls.clear(); return E._maybe_shutdown(now)
    def fresh(boot): E._shutdown_issued = False; sd._ISSUED[0] = None; E._handled_any, E._started_at, BOOT[0] = True, boot, boot; calls.clear()

    # debug_until + R-06 expiry + manual off + skip_next_shutdown lifecycle
    clear(); dbg(at(23, 0) + timedelta(hours=1))
    d_on = (go(at(23, 0)), len(calls), store.get("modes", "shutdown_skipped"))
    dbg(at(23, 30) - timedelta(hours=1))
    d_exp = (go(at(23, 30)), len(calls), store.get("modes", "debug_until"), store.get("modes", "shutdown_skipped"))
    ledger(run, run_y); d_nxt = (go(at(23, 40)), len(calls))
    dbg(at(23, 0) + timedelta(hours=1)); clear("skip_next_shutdown"); ledger(run); go(at(23, 0))
    has_tag = bool(store.get("modes", "shutdown_skipped")); modes.set_debug(STATE, off=True)
    d_off = (has_tag, bool(store.get("modes", "shutdown_skipped")), go(at(23, 5)))
    clear("skip_next_shutdown"); dbg(); ledger(run); K = E._shutdown_key(at(23, 0)); modes.set_skip_shutdown(STATE, True)
    sk_k = (go(at(23, 0)), modes.skip_armed(STATE), modes.shutdown_skipped(STATE),
            [E._maybe_shutdown(at(h, m)) for h, m in ((23, 5), (23, 30), (23, 59))], len(calls), verdict(at(23, 30)),
            modes.set_skip_shutdown(STATE, False)[0], modes.skip_armed(STATE), modes.shutdown_skipped(STATE))
    modes.set_skip_shutdown(STATE, True); rearm_k = (E._maybe_shutdown(at(23, 40)), modes.skip_armed(STATE))
    ledger(run, run_y); K1 = E._shutdown_key(at(23, 45))
    rearm_k1 = (K1 != K, go(at(23, 45)), len(calls), modes.skip_armed(STATE), modes.shutdown_skipped(STATE))
    ledger(run, run_y, run_z); rz = (E._maybe_shutdown(at(23, 50)), len(calls))
    clear(); ledger(run); modes.set_skip_shutdown(STATE, True); go(at(23, 0)); modes.set_debug(STATE, 1); modes.set_debug(STATE, off=True)
    check("debug & skip_next_shutdown lifecycle", (d_on, d_exp, d_nxt, d_off, sk_k, rearm_k, rearm_k1, rz, modes.shutdown_skipped(STATE), E._maybe_shutdown(at(23, 5)), len(calls)),
          ((False, 0, "2026-08-21:1|debug"), (True, 1, None, None), (True, 1), (True, False, True),
           (False, False, K, [False, False, False], 0, "skipped", True, False, K), (False, True), (True, False, 0, False, K1), (True, 1), K, False, 0))
    E._shutdown_issued = False; clear()

    # apply_command whitelist + _before_shutdown hooks + active countdown /a
    bf_got, flag = [], []; ledger(run)
    for hook, running in ((lambda: apply_command({"action": "skip_shutdown"}), None), (lambda: dbg(at(23, 0) + timedelta(hours=1)), None),
                          (lambda: flag.append(1), lambda: bool(flag)), (lambda: (_ for _ in ()).throw(RuntimeError("网络不通")), None)):
        clear("skip_next_shutdown", "debug_until"); E._before_shutdown, E._scripts_running = hook, running or (lambda: False)
        bf_got.append((go(at(23, 0)), len(calls)))
    E._before_shutdown, E._scripts_running = None, (lambda: False); clear("skip_next_shutdown")
    check("skip_shutdown whitelist & 4 before_shutdown hooks",
          ("skip_shutdown" in ALLOWED, apply_command({"action": "skip_shutdown"})[0], modes.skip_armed(STATE),
           apply_command({"action": "skip_shutdown", "off": True})[0], modes.skip_armed(STATE), apply_command({"action": "poweroff_now"})[0], bf_got),
          (True, True, True, True, False, False, [(False, 0)] * 4))
    ledger(run); K_cd = E._shutdown_key(at(23, 0)); c_iss = (go(at(23, 0)), errwatch._stopping.is_set()); calls.clear()
    c_ab = (apply_command({"action": "skip_shutdown"})[0], ["shutdown", "/a"] in calls, E._shutdown_issued, modes.skip_armed(STATE), store.get("modes", "shutdown_skipped"), errwatch._stopping.is_set())
    calls.clear(); r_stay = (E._maybe_shutdown(at(23, 1)), power_offs()); ledger(run, run_y); calls.clear(); r_next = E._maybe_shutdown(at(23, 40))
    RC["/a"] = 1116; clear("skip_next_shutdown"); r_1116 = (apply_command({"action": "skip_shutdown"})[0], modes.skip_armed(STATE))
    store.pop("modes", "skip_next_shutdown"); RC["/a"] = 0; E._shutdown_issued = False; calls.clear()
    r_no_cd = (apply_command({"action": "skip_shutdown"})[0], modes.skip_armed(STATE), ["shutdown", "/a"] in calls)
    store.pop("modes", "skip_next_shutdown"); ledger(run, run_y, run_z); clear(); go(at(23, 50)); calls.clear()
    apply_command({"action": "skip_shutdown", "off": True}); r_off = (["shutdown", "/a"] in calls, E._shutdown_issued)
    RC["/a"] = 5; r_5 = (apply_command({"action": "skip_shutdown"})[0], E._shutdown_issued, modes.skip_armed(STATE))
    check("countdown /a & edge cases", (c_iss, c_ab, r_stay, r_next, r_1116, r_no_cd, r_off, r_5),
          ((True, True), (True, True, False, False, K_cd, False), (False, []), True, (True, True), (True, True, False), (False, True), (False, True, False)))
    E._shutdown_issued = False; sd._ISSUED[0] = None; RC["/a"] = 0; clear("skip_next_shutdown")

    # Scenarios (a)-(e): pre-shift debug, cross-midnight, report-first, pre-shift arm, cross-midnight skip
    morning = {"script": "MAA", "started": day_at(21, 4, 10).isoformat(), "finished": day_at(21, 4, 50).isoformat(), "ok": True, "run_id": "m"}
    clear(); dbg(day_at(21, 22, 0)); ledgers({21: [morning]}); fresh(day_at(21, 14, 0))
    a1 = [(verdict(t), E._maybe_shutdown(t)) for t in (day_at(21, 19, 30), day_at(21, 21, 0))] + [modes.shutdown_skipped(STATE)]
    dbg(day_at(21, 21, 20)); ledgers({21: [morning, run]}); a2 = (E._maybe_shutdown(day_at(21, 22, 25)), len(power_offs()))
    clear(); dbg(day_at(22, 1, 0)); ledgers({21: [morning]}); fresh(day_at(21, 21, 20))
    b1 = (verdict(day_at(22, 0, 5)), E._maybe_shutdown(day_at(22, 0, 5)), modes.shutdown_skipped(STATE))
    dbg(day_at(22, 0, 30)); ledgers({21: [morning, dict(run, run_id="late", finished=day_at(22, 0, 40).isoformat())]})
    b2 = (E._shutdown_key(day_at(22, 0, 45)), verdict(day_at(22, 0, 45)), E._maybe_shutdown(day_at(22, 0, 45)), len(power_offs()))
    clear(); dbg(day_at(21, 23, 0)); ledgers({21: [morning, run]}); fresh(day_at(21, 21, 20))
    E.state.report_sent, E._report_cutoff = (lambda d: False), (lambda now: day_at(21, 22, 0))
    cp1 = (verdict(day_at(21, 22, 25)), E._maybe_shutdown(day_at(21, 22, 25)), modes.shutdown_skipped(STATE))
    E.state.report_sent = lambda d: True; del E._report_cutoff
    Kcp = E._shutdown_key(day_at(21, 22, 35)); cp2 = (E._maybe_shutdown(day_at(21, 22, 35)), modes.shutdown_skipped(STATE))
    clear(); dbg(); ledgers({21: [morning]}); fresh(day_at(21, 14, 0)); modes.set_skip_shutdown(STATE, True)
    d1 = (E._maybe_shutdown(day_at(21, 19, 30)), verdict(day_at(21, 21, 0)), E._maybe_shutdown(day_at(21, 21, 0)), modes.skip_armed(STATE), modes.shutdown_skipped(STATE))
    ledgers({21: [morning, run]}); Kd = E._shutdown_key(day_at(21, 22, 25))
    d2 = (E._maybe_shutdown(day_at(21, 22, 25)), modes.skip_armed(STATE), modes.shutdown_skipped(STATE), power_offs())
    ledgers({21: [morning, run, run_y]}); d3 = E._maybe_shutdown(day_at(21, 23, 40))
    clear(); ledgers({21: [run]}); fresh(day_at(21, 21, 20)); modes.set_skip_shutdown(STATE, True)
    e1 = (E._maybe_shutdown(day_at(21, 22, 25)), verdict(day_at(21, 23, 59)), verdict(day_at(22, 0, 0)), E._maybe_shutdown(day_at(22, 0, 0)), len(power_offs()))
    ledgers({21: [run], 22: [{"script": "MAA", "started": day_at(22, 9, 0).isoformat(), "finished": day_at(22, 9, 40).isoformat(), "ok": True, "run_id": "m22"}]})
    e2_ok = (E._maybe_shutdown(day_at(22, 9, 45)), len(power_offs()))
    check("scenarios (a)-(e)", (a1, a2, b1, b2, cp1, cp2, d1, d2, d3, e1, e2_ok),
          ([("not-shift", False), ("shift-ahead", False), ""], (True, 1), ("shift-running", False, ""), ("2026-08-21:2", "go", True, 1),
           ("report", False, ""), (False, Kcp), (False, "shift-ahead", False, True, ""),
           (False, False, Kd, []), True, (False, "skipped", "skipped", False, 0), (True, 1)))
    E._shutdown_issued = False; sd._ISSUED[0] = None

    # R-06 replay: next_deadline, _observe_modes & decide() expiry release, human/|alarm kept, malformed fail-safe
    base = tmpdir("dbg-exp-"); sdir, mdir = base / "state", base / "automas"
    write_mas_yaml(mdir, queues=_shifts([("i1", {"ScriptId": "s1"})], (("q_am", "早班", "09:00"), ("q_pm", "晚班", "21:30"))),
                   scripts=[mas_script("s1", "MaaConfig", {"Info": {"Name": "MAA", "Path": "D:\\MAA-v5.1.0-win-x64"}})])
    e2 = eng.Engine(Config(history_dir=base / "hist", state_dir=sdir, automas_dir=mdir, shutdown_after_run=True, shutdown_min_uptime=300), SimpleNamespace(fetch=lambda s: []), State(sdir), _Quiet())
    e2._scripts_running, e2._last_round_manual, e2._unfinished_queues, e2.state.report_sent, e2._handled_any, issued = (lambda: False), (lambda n, e: False), (lambda n, e: []), (lambda d: True), True, []
    e2._power_off = lambda: issued.append(1) or True; real_now, day6 = datetime.now(tz=SERVER_TZ), datetime(2026, 10, 6, tzinfo=SERVER_TZ)
    at6 = lambda h, m: day6.replace(hour=h, minute=m); e2._started_at, e2._boot_time = at6(8, 45), (lambda now=None: at6(8, 45))
    _ledger(sdir, "2026-10-06", [_rec("2026-10-06/ark/r1", "MAA", "u", at6(9, 1), at6(9, 30))])
    st2 = StateStore(sdir); exp = lambda m: st2.set("modes", "debug_until", f"{real_now - timedelta(minutes=m):%Y-%m-%d %H:%M}")
    st2.set("modes", "debug_until", "2026-10-06 21:10"); dl, key6 = e2.next_deadline(at6(19, 26)), e2._shutdown_key(at6(19, 26))
    r_act = (sd.decide(e2, at6(17, 38)).code, e2._maybe_shutdown(at6(17, 38)), e2._maybe_shutdown(at6(19, 26)), modes.shutdown_skipped_raw(sdir), len(issued))
    exp(1); e2._debug_last = True; e2._observe_modes()
    r_obs = (st2.get("modes", "debug_until"), modes.shutdown_skipped_raw(sdir), sd.decide(e2, at6(21, 10)).code, e2._maybe_shutdown(at6(21, 10)), len(issued))
    e2._shutdown_issued = False; issued.clear(); st2.set("modes", "debug_until", "2026-10-06 21:08"); modes.mark_shutdown_skipped(sdir, key6, by_debug=True)
    r_dec = (sd.decide(e2, at6(21, 10)).code, e2._maybe_shutdown(at6(21, 10)), st2.get("modes", "debug_until"), modes.shutdown_skipped_raw(sdir))
    e2._shutdown_issued = False; issued.clear(); keep_res = []
    for how, raw in (({"by_debug": False}, key6), ({"by_alarm": True}, key6 + modes.ALARM_SKIP_TAG)):
        modes.mark_shutdown_skipped(sdir, key6, **how); exp(5)
        keep_res.append((bool(modes.expire_debug_if_due(sdir)), modes.shutdown_skipped_raw(sdir) == raw, sd.decide(e2, at6(21, 10)).code))
    st2.set("modes", "debug_until", "not-a-date")
    check("R-06 debug expiry & fail-safe", ((dl[0], "调试模式到期" in dl[1]) if dl else None, r_act, r_obs, r_dec, keep_res, modes.expire_debug_if_due(sdir), modes.debug_active(sdir)),
          ((at6(21, 10), True), ("debug", False, False, key6 + modes.DEBUG_SKIP_TAG, 0), (None, "", "go", True, 1), ("go", True, None, ""), [(True, True, "skipped")] * 2, None, True))


@_restore_unfixed_after
def _part_shift_rounds_and_unfixed():
    """Restart-after-shift, _round_of_newest chaining, _shift_unfixed matrix, stale morning shift, makeup dispatch."""
    _, _, STATE = _relay_env(_shifts(_S123), **_NO_PUSH)
    from ark_relay.core.config import SERVER_TZ; from ark_relay.core.ledger import State
    from ark_relay.features import collect_retry, evidence as error_evidence, outcome, selfcheck as shiftcheck, shutdown, trigger
    gathering = outcome.verdict([outcome.Check("自动采集 真的走了路线", False, "没走通", key="自动采集")], "MaaEnd")
    gathering_and = outcome.verdict([outcome.Check("自动采集 真的走了路线", False, "没走通", key="自动采集"),
                                     outcome.Check("基质刷取 真的刷了", False, "没刷", key="基质刷取")], "MaaEnd")
    REAL_UNFIXED = _without_unfixed_gate(shutdown); at = lambda h, m, s=0: datetime(2026, 10, 1, h, m, s, tzinfo=SERVER_TZ)
    _ledger(STATE, "2026-10-01", [
        _rec(r, s, "u", a, b, ok is True, [] if ok is True else (["OK-WW 运行超时"] if ok == "超时" else ["赠送干员礼物", "装备制造"]))
        for r, s, a, b, ok in (("2026-10-01/arknights/MAA-05-00-01", "MAA", at(9, 0, 50), at(9, 18, 15), True),
            ("2026-10-01/wuwa/OK-WW-05-18-20", "OK-WW", at(9, 18, 37), at(9, 19, 16), "超时"), ("2026-10-01/wuwa/OK-WW-07-20-22", "OK-WW", at(11, 20, 35), at(11, 21, 10), "超时"),
            ("2026-10-01/wuwa/OK-WW-09-21-22", "OK-WW", at(13, 21, 35), at(13, 22, 10), "超时"), ("2026-10-01/endfield/MaaEnd-11-23-07", "MaaEnd", at(15, 24, 12), at(15, 29, 59), True),
            ("2026-10-01/endfield/MaaEnd-12-10-02", "MaaEnd", at(16, 11, 6), at(16, 11, 6), "失败"), ("2026-10-01/endfield/MaaEnd-12-11-12", "MaaEnd", at(16, 12, 15), at(16, 58, 22), True))])

    e = _engine(_Quiet(False)); e._handled_any, e._started_at = False, at(17, 41, 52)
    BOOT = [at(8, 45, 11)]; e._boot_time, e.state.report_sent = (lambda n: BOOT[0]), (lambda d: True)
    class _Grab(logging.Handler):
        def __init__(self, pfx): super().__init__(logging.DEBUG); self.pfx, self.got = pfx, []
        def emit(self, r):
            if r.getMessage().startswith(self.pfx):
                self.got.append((r.levelname, r.getMessage(), sorted(k for k in vars(r) if "recover" in k.lower())))
    grab, lg, lv0 = _Grab("不关机："), shutdown.log, shutdown.log.level
    lg.setLevel(logging.DEBUG); lg.addHandler(grab); e._last_wait_note = ""
    t1 = shutdown.execute_tick(e, at(17, 55)); shutdown.execute_tick(e, at(17, 56))
    BOOT[0] = None; shutdown.execute_tick(e, at(17, 57)); BOOT[0] = at(17, 30); shutdown.execute_tick(e, at(17, 58))
    lg.removeHandler(grab); lg.setLevel(lv0); BOOT[0] = at(8, 45, 11); e._last_wait_note = ""
    e._handled_any = True; shutdown._shift_unfixed = REAL_UNFIXED; vu = shutdown.decide(e, at(17, 55))
    _without_unfixed_gate(shutdown); vgo = shutdown.decide(e, at(17, 55)).code
    up = _Grab("关机前证据上传失败"); lg.addHandler(up)
    with mock.patch.object(error_evidence, "upload_daily_logs", lambda cfg, **kw: {"errors": ["COS down"]}), \
         mock.patch.object(collect_retry, "maybe_run", lambda eng_, now: False), mock.patch.object(e, "_power_off", lambda: False):
        shutdown.execute_tick(e, at(17, 55))
    lg.removeHandler(up)
    ns_codes = []
    for bt, hdl in ((at(17, 30), False), (at(17, 30), True), (None, False)):
        BOOT[0], e._handled_any = bt, hdl; ns_codes.append(shutdown.decide(e, at(17, 55)).code)
    e.state.report_sent = State(e.cfg.state_dir).report_sent; shutdown._shift_unfixed = REAL_UNFIXED
    # 当天目标（影子）：真引擎、真账本。旧判定和它一致不记；把旧的本班失败闸拿掉（旧判定说关）就记一行，同样的只记一次
    from ark_relay.features import daygoals
    BOOT[0], e._handled_any = at(8, 45, 11), True; dg = _Grab("当天目标（影子）"); daygoals.log.addHandler(dg); daygoals._last_said[0] = None
    dlv = daygoals.log.level; daygoals.log.setLevel(logging.INFO)
    goals = daygoals.outstanding(e, at(17, 55)); agree = shutdown.decide(e, at(17, 55)).code; n_agree = len(dg.got)
    for _ in range(3):
        daygoals.shadow(e, at(17, 55), shutdown.Verdict(True, "go", "本轮已处理完毕"))
    daygoals.log.removeHandler(dg); daygoals.log.setLevel(dlv)
    check("daygoals shadow: the day's unfixed OK-WW as 现在能做; agrees quietly, a disagreement said once",
          ([str(g) for g in goals], agree, n_agree, len(dg.got), "旧判定「go：本轮已处理完毕」" in dg.got[-1][1] and "鸣潮（OK-WW 运行超时）" in dg.got[-1][1]),
          (["早班：鸣潮（OK-WW 运行超时）（现在能做）"], "shift-failed", 0, 1, True))
    check("restart/logging/unfixed/upload-warn/hand-boot",
          ([x["script"] for x in shutdown._round_of_newest(e._recent_entries(at(17, 43)))][0], t1,
           [lv for lv, m, _ in grab.got if shutdown.LANDING_UNSEEN in m], [lv for lv, m, _ in grab.got if shutdown.BOOT_UNKNOWN in m],
           grab.got[-1][0], (vu.code, vu.reason), vgo, [(lv, ks) for lv, _, ks in up.got], ns_codes),
          ("MAA", False, ["WARNING"], ["WARNING"], "INFO",
           ("shift-failed", "这一班有游戏任务没跑完、还没修好：鸣潮（OK-WW 运行超时）"), "go", [("WARNING", [])], ["not-shift"] * 3))

    rec1 = lambda s, a, b, ok=True, f=(): _rec("", s, "u", a, b, ok, f)
    okww_to = rec1("OK-WW", at(13, 21, 35), at(13, 22, 10), False, ["OK-WW 运行超时"])
    inside, me_to = rec1("MaaEnd", at(15, 24, 12), at(16, 0)), rec1("MaaEnd", at(10, 29, 47), at(11, 22, 10), False, ["MaaEnd 进程超时"])
    check("_round_of_newest timeout chaining",
          [len(shutdown._round_of_newest(rows)) for rows in (
              [rec1("OK-WW", at(9, 18), at(9, 30), False, ["任务执行：开跑时游戏不在大世界"]), rec1("MaaEnd", at(13, 0), at(13, 30))],
              [okww_to, inside], [okww_to, rec1("MaaEnd", at(15, 55), at(16, 25))],   # 过了 OK-WW 硬上限 150 分钟（runwatch 那张表）
              [me_to, dict(inside, started=at(12, 3, 14).isoformat())], [me_to, rec1("OK-WW", at(13, 30), at(13, 45))])],
          [1, 2, 1, 2, 1])

    # _shift_unfixed full matrix (11-20)
    at20 = lambda h, m=0: datetime(2026, 11, 20, h, m, tzinfo=SERVER_TZ)
    M = [{"name": "早班", "due": at20(9, 30), "kinds": ["MAA", "MaaEnd", "OK-WW"]}]
    ME = M + [{"name": "晚班", "due": at20(21, 30), "kinds": ["MAA", "MaaEnd", "OK-WW"]}]
    def urec(s, h, m, ok, f=(), **kw):
        fl = {k: v for k, v in kw.items() if k in ("transitional", "incomplete", "user")}
        return dict(script=s, started=at20(h, m).isoformat(), finished=(at20(h, m) + timedelta(minutes=20)).isoformat(),
                    ok=ok, failed_tasks=list(f), raw={k: v for k, v in kw.items() if k not in fl}, **fl)
    TASKS, END_TASKS = ["赠送干员礼物", "装备制造", "拜访好友", "基建任务"], ["终末地（赠送干员礼物、装备制造、拜访好友…）"]
    MAA_OK, OKWW_OK, END_BAD = urec("MAA", 9, 30, True), urec("OK-WW", 11, 0, True), urec("MaaEnd", 9, 34, False, TASKS)
    bad_o, good_o = urec("MaaEnd", 10, 0, False, TASKS), urec("MaaEnd", 11, 0, True)
    cases = [
        (M, [MAA_OK, OKWW_OK, END_BAD], (), END_TASKS), (M, [MAA_OK, END_BAD, urec("MaaEnd", 11, 30, True), OKWW_OK], (), []),
        (M, [urec("MaaEnd", 9, 34, True), urec("MaaEnd", 11, 30, False, ["基质刷取"])], (), ["终末地（基质刷取）"]),
        (M, [urec("OK-WW", 11, 0, False, ["等不到窗口"], okww_unreachable=True)], (), []),
        (M, [urec("MAA", 9, 30, False, ["开始作战"], maa_sanity_short={"have": 17, "cost": 25})], (), []),
        (M, [urec("MAA", 9, 30, False, ["剿灭"], annihilation=True), urec("MAA", 9, 45, True, annihilation=False)], (), ["明日方舟剿灭（剿灭）"]),
        (M, [urec("OK-WW", 11, 0, True, incomplete="· 每日活跃：60/100")], (), ["鸣潮（没干完：· 每日活跃：60/100）"]),
        (M, [urec("MaaEnd", 9, 34, True, incomplete=gathering)], (), []),
        # 采集之外还有没干成的：按 key 去掉采集那一项，剩的照样留机
        (M, [urec("MaaEnd", 9, 34, True, incomplete=gathering_and)], (), ["终末地（没干完：MaaEnd 这一轮有 1 项没干成，但它自己没报错：基质刷取 真的刷了：没刷）"]),
        # 配置检查拒跑、后面没有干净的一趟：留机；有人手动开的那趟只差采集失败：关机照样不等
        (M, [urec("MaaEnd", 9, 30, False, [], user="", automas_config_skip=True)], (), ["终末地（没说是哪一项）"]),
        (M, [urec("MaaEnd", 9, 34, False, ["🧺自动采集"], hand_started=True)], (), []),
        # 12-08 前旧账本的中文段落不拆项：拿不准剩的是不是只有采集，按没修好留机
        (M, [urec("MaaEnd", 9, 34, True, incomplete="· 自动采集 真的没走通")], (), ["终末地（没干完：· 自动采集 真的没走通）"]),
        (M, [urec("OK-WW", 11, 0, False, ["x"], transitional=True), urec("OK-WW", 11, 5, True)], (), []),
        (M, [urec("MaaEnd", 9, 34, False, TASKS, transitional=True, maaend_update_restart="v2.40")], (), END_TASKS),
        (M, [urec("OK-WW", 11, 0, False, ["每日活跃奖励"])], (), ["鸣潮（每日活跃奖励）"]),
        (M, [urec("MaaEnd", 9, 30, False, ["启动前配置检查未通过"], user="", automas_config_skip=True), urec("MaaEnd", 9, 45, True, user="endfield")], (), []),
        (ME, [END_BAD, urec("MaaEnd", 21, 34, True)], (), []), (ME[1:], [END_BAD], (), []),
        (M, [urec("MaaEnd", 9, 34, False, ["🧺自动采集"])], (), []), (M, [urec("MaaEnd", 9, 34, False, ["🧺自动采集", "基质刷取"])], (), ["终末地（🧺自动采集、基质刷取）"]),
        (M, [urec("MaaEnd", 9, 34, True), bad_o], {id(bad_o)}, []), (M, [END_BAD, good_o], {id(good_o)}, []),
        *[(M, [urec("MaaEnd", 9, 34, False, TASKS, **{fl: True})], (), []) for fl in ("maintenance", "maaend_unreachable", "okww_unreachable", "manual_stop", "maaend_update_after_done")],
        *[(M, [END_BAD, urec("MaaEnd", 9, 50, ok, manual_stop=True)], (), END_TASKS) for ok in (False, True)],
    ]
    check("_shift_unfixed 28-case matrix", [shutdown._shift_unfixed(qs, ents, *([off] if off else [])) for qs, ents, off, _ in cases], [w for _, _, _, w in cases])

    # 09-19 round replay + makeup dispatch + stale morning shift
    at19 = lambda hms: (datetime(2026, 9, 19, tzinfo=SERVER_TZ) + timedelta(**dict(zip(("hours", "minutes", "seconds"), (int(x) for x in hms.split(":")))) )).isoformat()
    mk19 = lambda rid, s, a, b, ok=True: {"run_id": rid, "script": s, "user": s.lower(), "started": at19(a), "finished": at19(b), "ok": ok}
    class _RE:
        _gu_rerun_at = None
        def _round_is_manual(self, grp):
            first = min(datetime.fromisoformat(x["started"]).astimezone(SERVER_TZ) for x in grp)
            return not any(abs((first - first.replace(hour=h, minute=m, second=0, microsecond=0)).total_seconds()) <= shutdown.MANUAL_WINDOW_MIN * 60 for h, m in ((9, 0), (21, 30)))
    re_e, NOW19 = _RE(), datetime(2026, 9, 19, 12, 9, 32, tzinfo=SERVER_TZ)
    ids = lambda rows: [x["run_id"] for x in shutdown._round_of_newest(rows)]
    man = lambda rows, h, m, en=re_e: shutdown._last_round_manual(en, NOW19.replace(hour=h, minute=m), rows)
    t19 = [mk19("arknights/MAA-05-00-01", "MAA", "09:00:51", "09:16:02"), mk19("wuwa/OK-WW-05-16-07", "OK-WW", "09:16:22", "09:34:40", False),
           mk19("wuwa/OK-WW-07-35-45", "OK-WW", "11:35:58", "11:42:27"), mk19("endfield/MaaEnd-07-42-32", "MaaEnd", "11:42:36", "12:08:47"),
           mk19("endfield/MaaEnd-08-08-51", "MaaEnd", "12:08:57", "12:09:15")]
    sd_d = tmpdir(); eng_sd = _RE(); eng_sd.cfg = SimpleNamespace(state_dir=sd_d)
    mk_run = t19 + [mk19("endfield/MaaEnd-makeup", "MaaEnd", "15:10:40", "15:25:00", False)]
    m_before = (ids(mk_run), man(mk_run, 15, 30, eng_sd))
    trigger.note_dispatch(sd_d, "脚本 MaaEnd", now=NOW19.replace(hour=15, minute=8, second=0))
    m_disp = [man(rows, h, m, eng_sd) for rows, h, m in (
        (mk_run, 15, 30), (mk_run + [mk19("endfield/MaaEnd-makeup-2", "MaaEnd", "15:25:10", "15:40:00")], 15, 50),
        (t19 + [mk19("arknights/MAA-hand", "MAA", "15:10:40", "15:25:00")], 15, 30),
        (t19 + [mk19("endfield/MaaEnd-later", "MaaEnd", "16:00:00", "16:20:00")], 16, 30),
        (t19 + [{**mk19("endfield/MaaEnd-hand", "MaaEnd", "15:10:40", "15:25:00"), "raw": {"hand_started": "t1"}}], 15, 30))]
    (sd_d / trigger.DISPATCH_FILE).write_text(json.dumps([{"at": NOW19.replace(hour=15, minute=8).isoformat(), "what": "队列 早班"}]), encoding="utf-8")
    check("09-19 round & makeup dispatch",
          (ids(t19), shutdown._last_round_manual(re_e, NOW19, t19), re_e._round_is_manual(t19[2:]),
           [(ids(r), man(r, h, m)) for r, h, m in (
               (t19[:1] + [mk19("endfield/MaaEnd-07-00-00", "MaaEnd", "15:00:00", "15:20:00")], 15, 25),
               (t19[:2] + [mk19("wuwa/OK-WW-late", "OK-WW", "15:40:00", "15:46:00")], 15, 50),
               (t19 + [mk19("arknights/MAA-17-30-03", "MAA", "21:32:01", "21:46:37")], 21, 47))],
           m_before, m_disp, man(mk_run, 15, 30, eng_sd),
           len(shutdown._round_of_newest([{"run_id": "x", "script": "MAA", "user": "a", "started": t19[0]["started"], "ok": True}]))),
          ([x["run_id"] for x in t19], False, True,
           [(["endfield/MaaEnd-07-00-00"], True), (["wuwa/OK-WW-late"], True), (["arknights/MAA-17-30-03"], False)],
           (["endfield/MaaEnd-makeup"], True), [False, False, True, False, True], True, 1))

    _, _, ST7 = _relay_env(_shifts({"m": [(f"i{n}", {"ScriptId": s}) for n, s in enumerate(("s1", "s3", "s2"))], "e": [("i0", {"ScriptId": "s1"})]}), **_NO_PUSH)
    at7 = lambda h, m, s=0: datetime(2026, 11, 7, h, m, s, tzinfo=SERVER_TZ)
    M7 = [_rec("2026-11-07/x/MAA-1", "MAA", "arknights", at7(9, 0, 40), at7(9, 19, 12)), _rec("2026-11-07/x/MaaEnd-1", "MaaEnd", "endfield", at7(9, 19, 40), at7(9, 50, 5))]
    E7 = [_rec("2026-11-07/x/MAA-2", "MAA", "arknights", at7(21, 30, 40), at7(21, 49, 2))]
    e7 = _engine(_Quiet()); e7.state.report_sent = lambda d: True
    e7._boot_time, e7._deferred_update_busy, e7._started_at, e7._handled_any = (lambda n: at7(8, 45)), (lambda: False), at7(8, 45, 20), True
    _ledger(ST7, "2026-11-07", M7 + E7); v7 = shutdown.decide(e7, at7(21, 50))
    fs7 = (shiftcheck.finished_shift(e7, at7(21, 50)) or {}).get("name")
    _ledger(ST7, "2026-11-07", M7); v7e, v7m = shutdown.decide(e7, at7(21, 45)), shutdown.decide(e7, at7(15, 0))
    q7 = lambda n, h, m: {"name": n, "due": at7(h, m), "kinds": []}
    check("stale morning doesn't block evening & _current_shift",
          ((v7.code, v7.reason), fs7, sorted(q["name"] for q in shutdown._shift_queues(e7, at7(21, 50), at7(8, 45))),
           (v7e.code, "晚班" in v7e.reason, "早班" in v7e.reason, v7m.code, "早班" in v7m.reason and "OK-WW" in v7m.reason),
           [x["name"] for x in shutdown._current_shift([q7("a", 9, 0), q7("b", 9, 5)])],
           [x["name"] for x in shutdown._current_shift([q7("早班", 9, 0), q7("晚班", 21, 30)])], shutdown._current_shift([])),
          (("go", "本轮已处理完毕"), "晚班", ["早班", "晚班"], ("shift-running", True, False, "shift-running", True), ["b", "a"], ["晚班"], []))


def _part_test_windows_and_fixtures():
    """Hand/test runs never join 早班/晚班 or move skip key; unclosed test windows never swallow shifts."""
    FIX = fx_dir(Path(__file__), "fixtures") / "shutdown-1010-1013"
    manual, key = _fixture_verdicts()
    HIST = (("10-12T21:45:34", False), ("10-13T11:13:55", True), ("10-12T12:10:36", True), ("10-10T09:39:30", False),
            ("10-10T12:25:09", True), ("10-10T21:50:00", False), ("10-11T09:59:27", False), ("10-11T21:45:42", False),
            ("10-13T10:00:36", False), ("10-12T11:39:00", False))
    check("fixture 1010-1013 verdicts & keys",
          ([manual(FIX, w) for w, _ in HIST], [key(FIX, w) for w in ("10-13T10:00:36", "10-13T11:13:55", "10-12T21:45:34")]),
          ([want for _, want in HIST], ["2026-10-13:3", "2026-10-13:3", "2026-10-12:6"]))
    EVENING = [{"run_id": "2026-10-13/arknights/MAA-17-30-20", "script": "MAA", "user": "arknights", "started": "2026-10-13T21:30:20+08:00", "finished": "2026-10-13T21:45:10+08:00", "ok": True, "failed_tasks": []},
               {"run_id": "2026-10-13/endfield/MaaEnd-17-46-00", "script": "MaaEnd", "user": "endfield", "started": "2026-10-13T21:46:00+08:00", "finished": "2026-10-13T22:05:00+08:00", "ok": True, "failed_tasks": []}]
    def state_dir(windows, extra=(), strip_hand=()):
        d = tmpdir("shutdown-open-window-")
        for p in FIX.iterdir(): shutil.copy(p, d / p.name)
        (d / "test-windows.json").write_text(json.dumps(windows), encoding="utf-8")
        for e in extra:
            with (d / f"ledger-{e['started'][:10]}.jsonl").open("a", encoding="utf-8") as f: f.write(json.dumps(e) + "\n")
        for p in d.glob("ledger-*.jsonl"):
            rows = [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()]
            for r in rows:
                if r["run_id"] in strip_hand: r.get("raw", {}).pop("hand_started", None)
            p.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
        return d
    real = json.loads((FIX / "test-windows.json").read_text(encoding="utf-8"))
    open_all = [{k: v for k, v in w.items() if k != "until"} for w in real]
    d1 = state_dir(open_all, EVENING); d2 = state_dir(real + [{"since": "2026-10-13T21:20:00+08:00", "what": "MAA"}], EVENING)
    d3 = state_dir(open_all, strip_hand={"2026-10-13/wuwa/OK-WW-07-05-49"})
    both = lambda d, w: (manual(d, w), key(d, w))
    check("open/fresh/stripped test-windows",
          ([both(d1, w) for w in ("10-13T21:50:00", "10-13T22:06:00", "10-13T11:13:55")],
           [manual(d1, w) for w, _ in HIST], key(d1, "10-12T21:45:34"), key(d1, "10-13T10:00:36"),
           [both(d2, w) for w in ("10-13T21:50:00", "10-13T22:06:00")], both(d3, "10-13T11:13:55")),
          ([(False, "2026-10-13:4"), (False, "2026-10-13:5"), (True, "2026-10-13:3")],
           [want for _, want in HIST], "2026-10-12:6", "2026-10-13:3",
           [(False, "2026-10-13:4"), (False, "2026-10-13:5")], (True, "2026-10-13:3")))


def _part_held_updates_makeup_and_farm():
    """Update/makeup holds, forfeit on not-down, bye COS beat poweroff reason, 3 unfixed fixes, and farm gate."""
    NOT_THU = ["Monday", "Tuesday", "Wednesday", "Friday", "Saturday", "Sunday"]
    _, _, STATE = _relay_env(_shifts([("i1", {"Info": {"ScriptId": "s1"}}), ("i2", {"Info": {"ScriptId": "s2"}}),
                                      ("i3", {"Info": {"ScriptId": "s3"}, "Schedule": {"Days": NOT_THU}})],
                                     (("m", "早班", "08:50"), ("e", "晚班", "21:30"))), **_NO_PUSH)
    from ark_relay.core.config import SERVER_TZ; from ark_relay.core.statestore import StateStore
    from ark_relay.features import collect_retry, echofarm, errwatch, evidence as error_evidence, makeup, modes, phone as heartbeat, selfcheck as shiftcheck, shutdown, trigger
    at = lambda h, m, s=0: datetime(2026, 10, 15, h, m, s, tzinfo=SERVER_TZ)
    row = lambda r, s, a, b, ok=True, raw=None, user="u": _rec(f"2026-10-15/x/{r}", s, user, a, b, ok, [] if ok else ["开始唤醒"], **({} if raw is None else {"raw": dict(raw)}))
    MORNING = [row("MAA-1", "MAA", at(8, 50, 40), at(9, 9, 12), user="arknights"), row("OK-WW-1", "OK-WW", at(9, 9, 40), at(9, 31, 5), user="wuwa")]
    EVENING = [row("MAA-2", "MAA", at(21, 30, 40), at(21, 49, 2), user="arknights"), row("OK-WW-2", "OK-WW", at(21, 49, 30), at(22, 8, 10), user="wuwa")]
    MK_ROW, ledger = row("MaaEnd-mk", "MaaEnd", at(9, 34), at(9, 52), user="endfield"), (lambda rows: _ledger(STATE, "2026-10-15", rows))
    def marker(res, disp, scr="MaaEnd", tasks=(makeup.WHOLE_MAAEND,)):
        (STATE / "makeup").mkdir(exist_ok=True); body = {"dispatched_at": disp.isoformat(), "result": res, "tries": 1}
        (STATE / "makeup" / "2026-10-15.json").write_text(json.dumps({scr: dict(body, tasks=list(tasks)) if tasks else body}), encoding="utf-8")
    e = _engine(_Quiet()); e.state.report_sent, BOOT, UPD, powered = (lambda d: True), [at(8, 35)], [False], []
    e._boot_time, e._deferred_update_busy, e._power_off, e._before_shutdown = (lambda n: BOOT[0]), (lambda: UPD[0]), (lambda: powered.append(1) or True), None
    def fresh(boot=None, started=None):
        BOOT[0], e._started_at, e._handled_any = boot or at(8, 35), started or at(8, 35, 20), True
        e._shutdown_issued, e._shutdown_issued_at, e._last_wait_note, UPD[0] = False, None, "", False
        powered.clear(); errwatch.clear_stopping(); shutil.rmtree(STATE / "makeup", ignore_errors=True); (STATE / trigger.DISPATCH_FILE).unlink(missing_ok=True)
        for ns, ks in (("marks", ("shutdown_forfeit", "relay_poweroff", "relay_poweroff_why")), ("modes", ("shutdown_skipped", "skip_next_shutdown"))):
            for k in ks: e.state.store.pop(ns, k)
    tick, off = (lambda now: (shutdown.execute_tick(e, now), shutdown.decide(e, now))[1]), (lambda now: (shutdown.execute_tick(e, now), list(powered)))
    forfeit, why = (lambda: e.state.store.get("marks", "shutdown_forfeit")), (lambda: str((e.state.store.get("marks", "relay_poweroff_why") or {}).get("why")))

    with mock.patch.object(error_evidence, "upload_daily_logs", lambda cfg, **kw: {}), \
         mock.patch.object(collect_retry, "maybe_run", lambda eng_, now: False):
        fresh(); ledger(MORNING); UPD[0] = True; v1 = (tick(at(9, 33)).code, list(powered), forfeit())
        marker(makeup.DISPATCHED, at(12, 58)); trigger.note_dispatch(STATE, "脚本 MaaEnd", at(12, 58)); UPD[0] = False
        v2 = (tick(at(12, 59)).code, list(powered), forfeit())
        marker(makeup.OK, at(12, 58)); ledger(MORNING + [row("MaaEnd-mk", "MaaEnd", at(12, 59, 30), at(13, 16), user="endfield")])
        check("update -> makeup -> go", (v1, v2, shutdown.decide(e, at(13, 17, 18)).code, off(at(13, 17, 18)), "早班" in why()),
              (("updating", [], None), ("makeup", [], None), "go", (True, [1]), True))

        fresh(); ledger(MORNING); UPD[0] = True; tick(at(9, 33)); e._handled_any = False
        shutdown.note_handled(e, at(9, 31, 30)); e._started_at = at(13, 0); vm1 = (tick(at(13, 12)).code, list(powered))
        UPD[0] = False; vm2 = (off(at(13, 20)), (shiftcheck.finished_shift(e, at(13, 20)) or {}).get("name"))
        e.state.store.pop("marks", "handled_boot")
        fresh(); ledger(MORNING); vp = off(at(9, 32))
        fresh(); ledger(MORNING); marker(makeup.DISPATCHED, at(9, 32)); trigger.note_dispatch(STATE, "脚本 MaaEnd", at(9, 32))
        vmk1 = (tick(at(9, 33)).code, list(powered), forfeit()); marker(makeup.OK, at(9, 32)); ledger(MORNING + [MK_ROW])
        check("mid-update restart, plain morning, makeup-only", (vm1, vm2, vp, vmk1, off(at(9, 53))),
              (("updating", []), ((True, [1]), "早班"), (True, [1]), ("makeup", [], None), (True, [1])))

        def mk_landed(boot=None, started=None):
            fresh(boot, started); ledger(MORNING + [MK_ROW]); marker(makeup.OK, at(9, 32)); trigger.note_dispatch(STATE, "脚本 MaaEnd", at(9, 32))
        mk_landed(); modes.set_debug(STATE, now=at(9, 50)); g_dbg = (*off(at(9, 53)), forfeit()); modes.set_debug(STATE, off=True, now=at(9, 54))
        mk_landed(); e.state.store.set("modes", "skip_next_shutdown", True); g_skp = (*off(at(9, 53)), forfeit()); e.state.store.pop("modes", "skip_next_shutdown")
        mk_landed(); modes.set_alarm_hold(STATE, "终末地早班失败过", now=at(9, 52), boot_at=at(8, 35).isoformat())
        g_ah = (*off(at(9, 53)), forfeit(), shutdown.decide(e, at(9, 53, 30)).code in ("alarm-hold", "skipped"),
                modes.clear_alarm_hold(STATE, now=at(9, 54))[0], off(at(9, 55)))
        mk_landed(boot=at(9, 40), started=at(9, 40, 20)); g_hb = (shutdown.decide(e, at(9, 55)).code, *off(at(9, 55)))
        fresh(); ledger(MORNING); UPD[0] = True; e._recovered = [object()]; g_al = (tick(at(9, 33)).code != "go", list(powered), forfeit())
        e._recovered, UPD[0] = [], False; g_al2 = off(at(9, 50))
        check("post-makeup gates & alarm-before-update", (g_dbg, g_skp, g_ah, g_hb, g_al, g_al2),
              ((False, [], None), (False, [], None), (False, [], None, True, True, (True, [1])), ("not-shift", False, []), (True, [], None), (True, [1])))

        fresh(); ledger(MORNING); p0 = off(at(9, 32)); powered.clear()
        f1 = (tick(at(9, 42, 30)).code != "go", isinstance(forfeit(), dict), "早班" in str((forfeit() or {}).get("shift")))
        vf = tick(at(9, 50)); f2 = (vf.code, list(powered), "关机没成" in vf.reason, "下一趟早班/晚班跑完照常关机" in vf.reason)
        e._handled_any = False; shutdown.note_handled(e, at(9, 31, 30)); e._started_at = at(10, 0); e._shutdown_issued, e._shutdown_issued_at = False, None
        f3 = (tick(at(10, 5)).code, list(powered)); e.state.store.pop("marks", "handled_boot"); ledger(MORNING + EVENING)
        e._handled_any, e._started_at, e._last_wait_note = True, at(8, 35, 20), ""
        check("not-down forfeit survives restart, evening powers off", (p0, f1, f2, f3, shutdown.decide(e, at(22, 9)).code, off(at(22, 9))),
              ((True, [1]), (True, True, True), ("not-shift", [], True, True), ("not-shift", []), "go", (True, [1])))

        fresh(); ledger(MORNING); shutdown.execute_tick(e, at(9, 32)); w = why(); now_real = datetime.now(tz=SERVER_TZ)
        e.state.store.set("marks", "relay_poweroff", now_real.isoformat())
        e.state.store.set("marks", "relay_poweroff_why", dict(e.state.store.get("marks", "relay_poweroff_why"), at=now_real.isoformat()))
        puts = []; heartbeat.cos_put = lambda cos, key, body, timeout, **kw: puts.append(json.loads(body)) or ""
        hb = heartbeat.Heartbeat("t0pic", STATE, post=lambda b, t: None, cos=SimpleNamespace())
        hb.cos_beat(bye=True); b_rel = puts[-1]; hb.cos_beat(); b_ord = "off" in puts[-1]
        e.state.store.pop("marks", "relay_poweroff"); errwatch.mark_os_shutdown(); hb.cos_beat(bye=True); b_win = puts[-1].get("off", {}).get("by")
        errwatch._os_shutdown.clear(); hb.cos_beat(bye=True); b_svc = puts[-1].get("off", {}).get("by")
        check("bye COS beat carries relay/windows/service poweroff",
              ("早班" in w and "08:50" in w and "09:31" in w, (b_rel.get("off") or {}).get("by"), (b_rel.get("off") or {}).get("why"),
               (b_rel.get("off") or {}).get("at"), {"at", "every", "cos_every", "bye"} <= set(b_rel), b_ord, b_win, b_svc,
               StateStore(STATE).get("marks", "relay_poweroff_why") is not None),
              (True, "relay", w, int(now_real.timestamp()), True, False, "windows", "service", True))

        MAA_OK, MAA_BAD = row("MAA-1", "MAA", at(8, 50, 40), at(9, 9, 12), True, {}), row("MAA-1", "MAA", at(8, 50, 40), at(9, 9, 12), False, {})
        OK_OK, OK_BAD = row("OK-WW-1", "OK-WW", at(9, 9, 40), at(9, 31, 5), True, {}), row("OK-WW-1", "OK-WW", at(9, 9, 40), at(9, 31, 5), False, {})
        fresh(); ledger([MAA_OK, OK_BAD]); vu1 = tick(at(9, 32)); r_u1 = (vu1.code, vu1.reason, list(powered), forfeit())
        ledger([MAA_OK, OK_BAD, row("OK-WW-2", "OK-WW", at(9, 33), at(9, 50), True, {})]); tick(at(9, 51)); r_u2 = list(powered)
        fresh(); ledger([MAA_BAD, OK_OK]); r_m1 = tick(at(9, 32)).code; marker(makeup.DISPATCHED, at(9, 40), "MAA", ())
        vm = tick(at(9, 41)); r_m2 = (vm.code, "MAA 正在补跑" in vm.reason, list(powered), forfeit())
        ledger([MAA_BAD, OK_OK, row("MAA-2", "MAA", at(9, 41), at(9, 58), True, {})]); marker(makeup.OK, at(9, 40), "MAA", ()); tick(at(10, 0)); r_m3 = list(powered)
        fresh(); ledger([MAA_BAD, OK_OK]); r_h1 = tick(at(9, 32)).code
        ledger([MAA_BAD, OK_OK, row("MAA-3", "MAA", at(10, 30), at(10, 45), True, {"hand_started": True})]); vh = tick(at(10, 46))
        check("3 unfixed fixes (retry/makeup/hand)", (r_u1, r_u2, r_m1, r_m2, r_m3, r_h1, vh.code, "手动" in vh.reason, list(powered)),
              (("shift-failed", "这一班有游戏任务没跑完、还没修好：鸣潮（开始唤醒）", [], None), [1], "shift-failed", ("makeup", True, [], None), [1], "shift-failed", "not-shift", True, []))

    # echofarm behavioral + gate order check
    fresh(); ledger(MORNING)
    echofarm._store(STATE).set("queues", "echo_farm", {"boss": 1, "name": "天傀劫煞", "until": "2026-10-15 17:45", "started": "2026-10-15 09:00", "saved": {}})
    vf_farm = shutdown.decide(e, at(9, 32)); rec_f = echofarm.current(STATE)
    check("farming gate holds with boss name & finish time",
          (vf_farm.code, "才收工" in vf_farm.reason, bool(rec_f), "天傀劫煞" in (rec_f.get("name") or ""), rec_f.get("until")),
          ("farming", True, True, True, "2026-10-15 17:45"))


@_restore_unfixed_after
def _part_shutdown_whitelist_and_overdue():
    """D-1010 shift whitelist, handled_boot across deploy, and the shift no-result alarm (runwatch only)."""
    _, _, STATE = _relay_env(_shifts(_S123), **_NO_PUSH)
    from ark_relay.core import texts; from ark_relay.core.config import SERVER_TZ; from ark_relay.core.notify import route_of; from ark_relay.features import handle, runwatch, shutdown
    REAL_UNFIXED = _without_unfixed_gate(shutdown)

    at = lambda h, m, s=0: datetime(2026, 10, 10, h, m, s, tzinfo=SERVER_TZ)
    MORNING = [("MAA-05-00-01", "MAA", "arknights", at(9, 0, 51), at(9, 1, 10), False), ("MAA-05-01-15", "MAA", "arknights", at(9, 1, 59), at(9, 2, 14), False),
               ("MAA-05-02-18", "MAA", "arknights", at(9, 3, 1), at(9, 3, 17), False), ("OK-WW-05-03-21", "OK-WW", "wuwa", at(9, 3, 36), at(9, 13, 15), True),
               ("MaaEnd-05-13-19", "MaaEnd", "endfield", at(9, 14, 23), at(9, 37, 28), True)]
    BY_HAND = [("MAA-08-05-07", "MAA", "arknights", at(12, 5, 54), at(12, 24, 26), True)]
    EVENING = [(r.replace("-05-", "-17-"), s, u, a + timedelta(hours=12, minutes=30), b + timedelta(hours=12, minutes=30), ok) for r, s, u, a, b, ok in MORNING]
    ledger = lambda rows: _ledger(STATE, "2026-10-10", [_rec(f"2026-10-10/x/{r}", s, u, a, b, ok, [] if ok else ["MAA 在完成任务前中止"]) for r, s, u, a, b, ok in rows])
    e = _engine(_Quiet(False)); cfg = e.cfg; e.state.report_sent = lambda d: True; BOOT = [None]; e._boot_time = lambda n: BOOT[0]
    def judge(now, boot, started, hdl=True): BOOT[0], e._started_at, e._handled_any = boot, started, hdl; return shutdown.decide(e, now)

    B845, S845, B1145, S1145 = at(8, 45), at(8, 45, 18), at(11, 45, 20), at(11, 45, 29)
    ledger(MORNING); g_m = judge(at(9, 39, 30), B845, S845).code
    ledger(MORNING + BY_HAND + EVENING); g_e = (judge(at(22, 9, 30), at(21, 15), at(21, 15, 18)).code, judge(at(22, 9, 30), B845, S845).code, judge(at(22, 9, 30), B1145, S1145).code)
    ledger(MORNING + BY_HAND); hb_vs = [judge(n, B1145, S1145) for n in (at(11, 55, 30), at(12, 25, 9), at(17, 31, 44), at(20, 20))]
    g_sa = judge(at(21, 0), B1145, S1145).code
    ledger(MORNING); v_rs = judge(at(10, 1), B845, at(9, 50), False); g_mid = judge(at(9, 49), B845, at(9, 20), True).code
    e.state.store.pop("marks", "handled_boot"); BOOT[0] = B845; shutdown.note_handled(e, at(9, 37, 40))
    g_hb = [judge(n, b, s, False).code for n, b, s in ((at(9, 56), B845, at(9, 45)), (at(9, 50), B845, at(9, 45)), (at(9, 56), at(8, 45, 40), at(9, 45)), (at(12, 30), B1145, S1145))]
    e.state.store.pop("marks", "handled_boot"); BOOT[0] = B845; shutdown.note_handled(e, at(8, 50)); g_pre = judge(at(9, 50), B845, at(9, 45), False).code
    e.state.store.pop("marks", "handled_boot"); g_none = judge(at(9, 50), B845, at(9, 45), False).code
    ledger([]); g_emp = (judge(at(8, 55, 19), B845, S845).code, judge(at(9, 0, 1), B845, S845).code)
    ledger(MORNING[:4]); v_miss = judge(at(11, 40), B845, S845)
    check("D-1010 whitelist & handled_boot",
          (g_m, g_e, [v.code for v in hb_vs], hb_vs[-1].reason.startswith("不是早班/晚班跑完，不关机") and "10-10 11:45 开的机" in hb_vs[-1].reason,
           g_sa, (v_rs.code, "重启" in v_rs.reason), g_mid, g_hb, g_pre, g_none, g_emp, (v_miss.code, "MaaEnd" in v_miss.reason)),
          ("go", ("go", "go", "go"), ["not-shift"] * 4, True, "shift-ahead", ("not-shift", True), "go",
           ["go", "uptime", "go", "not-shift"], "not-shift", "not-shift", ("shift-ahead", "shift-running"), ("shift-running", True)))

    # 「一直没出结果」只由 runwatch.check_overrun 报（整班过了 SHIFT_HARD_CAP_MIN、缺的脚本 AUTO-MAS 也没在跑）；
    # shutdown 只看这一班有没有结果，自己不再报。AUTO-MAS 还显示在跑的，过了整班硬上限报「超时还没跑完」。
    powered = []; e._power_off = lambda: powered.append(1) or False
    e.notifier = _RecNotes(); sent = e.notifier.sent; e._scripts_running = lambda: True
    ledger(MORNING[:4]); BOOT[0], e._started_at, e._handled_any = B845, S845, True
    due = at(9, 0); cap_at = due + timedelta(minutes=runwatch.SHIFT_HARD_CAP_MIN); MARK = f"alerted:{due:%Y-%m-%d}"
    UNFIN = {"tasks": [{"queueId": "m", "taskId": "t1", "task": {"scripts": {"order": [{"uid": "s0"}], "data": {"s0": {"info": {"name": "MaaEnd", "status": "运行"}}}}}}]}
    wk1 = [m for m, _ in runwatch.overdue_moments(e, at(9, 50))]
    for n in (at(9, 50), cap_at - timedelta(minutes=1), cap_at + timedelta(minutes=1)): shutdown.execute_tick(e, n)
    s_tick = list(sent)
    runwatch.check_overrun(e, cap_at - timedelta(minutes=1), None); s_bef = list(sent)
    runwatch.check_overrun(e, cap_at + timedelta(minutes=1), None); title, body, alert = sent[0]
    runwatch.check_overrun(e, cap_at + timedelta(minutes=2), None); runwatch.check_overrun(e, cap_at + timedelta(minutes=3), UNFIN)
    s_dedup, wk2 = len(sent), runwatch.overdue_moments(e, cap_at + timedelta(minutes=3))
    e.state.store.pop("marks", MARK); sent.clear(); runwatch.check_overrun(e, cap_at + timedelta(minutes=1), UNFIN)
    s_run = [(t_, "MaaEnd 运行" in b_, "整班已跑 301 分钟" in b_) for t_, b_, _ in sent]
    e.state.store.pop("marks", MARK); handle._mark_alerted(e, f"{due:%Y-%m-%d}", "队列超时|早班|09:00"); sent.clear()
    runwatch.check_overrun(e, cap_at + timedelta(minutes=5), None); s_alr = list(sent)
    e.state.store.pop("marks", MARK); handle._settle(e, f"{due:%Y-%m-%d}", f"{due:%Y-%m-%d}/早班/09:00/MaaEnd")
    runwatch.check_overrun(e, cap_at + timedelta(minutes=5), None); s_settled, wk_settled = list(sent), runwatch.overdue_moments(e, at(9, 50))
    e._missed_alerted.clear(); e.state.store.pop("marks", MARK); cfg.shutdown_after_run = False
    runwatch.check_overrun(e, cap_at + timedelta(minutes=5), None); s_off = len(sent)
    cfg.shutdown_after_run = True; e.state.store.pop("marks", MARK); ledger(MORNING); sent.clear(); e._scripts_running = lambda: False
    runwatch.check_overrun(e, cap_at + timedelta(minutes=5), None); s_all = (list(sent), runwatch.overdue_moments(e, at(9, 50)))
    ledger(MORNING[:4]); e.state.store.pop("marks", MARK); sent.clear(); BOOT[0] = None
    runwatch.check_overrun(e, cap_at + timedelta(minutes=5), None); s_noboot = list(sent)
    check("no-result alarm only from runwatch: shift cap, dedup, settled, running",
          (wk1, s_tick, s_bef, alert, route_of(title, alert=alert), title == texts.shift_no_result("早班") and "MaaEnd" in body
           and f"{runwatch.SHIFT_HARD_CAP_MIN} 分钟" in body, texts.plain(title + "\n" + body), s_dedup, wk2,
           s_run, s_alr, s_settled, wk_settled, s_off, s_all, s_noboot, powered),
          ([cap_at], [], [], True, "group", True, [], 1, [], [(texts.shift_overrun("早班"), True, True)], [], [], [], 1, ([], []), [], []))
    shutdown._shift_unfixed = REAL_UNFIXED


def _part_notice_1075_poweroff_and_guards():
    """1075 manual cancel, not-down notice, AUTO-MAS exit 1074 window, _power_off rc, poweroff_ok, farm poweroff, override guard."""
    from _fakes import Grab2, Lines, _stub_win32; from ark_relay.core import engine, texts; from ark_relay.core.config import SERVER_TZ
    from ark_relay.features import busy, echofarm, errwatch, modes, procwatch, shutdown
    src = Path(shutdown.__file__).read_text(encoding="utf-8")
    class _S(dict):
        get, set, pop = (lambda self, ns, k: dict.get(self, (ns, k))), (lambda self, ns, k, v: self.__setitem__((ns, k), v)), (lambda self, ns, k: dict.pop(self, (ns, k), None))
    def mk_eng(cutoff, issued_at=None):
        sent = []; e = SimpleNamespace(state=SimpleNamespace(store=_S(), dir=tmpdir(), read_ledger=lambda d: []),
                                       notifier=SimpleNamespace(send=lambda t, b, alert=False: sent.append((t, b, alert)) or [],
                                                                send_group=lambda t, b, **_k: sent.append((t, b, False)) or []),
                                       _report_cutoff=lambda n: cutoff, sent=sent, cfg=SimpleNamespace(shutdown_after_run=True),
                                       _shutdown_issued=issued_at is not None, _shutdown_key=lambda n: f"{n:%Y-%m-%d}:3")
        if issued_at is not None: e._shutdown_issued_at = issued_at
        return e
    cancels = lambda e: sorted(p.name for p in Path(e.state.dir).glob("shutdown-cancels-*"))
    NIGHT = datetime(2026, 10, 6, 22, 0, tzinfo=SERVER_TZ); CUTOFF = NIGHT.replace(hour=21, minute=30); STUCK = getattr(shutdown, "ISSUED_STUCK_MIN", 10)
    e = mk_eng(NIGHT + timedelta(hours=3), NIGHT); v0 = shutdown.decide(e, NIGHT + timedelta(minutes=STUCK - 1))
    shutdown._say_if_moment_passed(e, NIGHT + timedelta(minutes=STUCK - 1), v0); later = NIGHT + timedelta(minutes=STUCK); v1 = shutdown.decide(e, later)
    for t_ in (later, later + timedelta(hours=1)): shutdown._say_if_moment_passed(e, t_, shutdown.decide(e, t_))
    e_no = mk_eng(CUTOFF); e_no._shutdown_issued = True
    check("RELAY_POWER_OFF & issued->not-down single plain push",
          (getattr(shutdown, "RELAY_POWER_OFF", None), v0.code, "机器正在关" in v0.reason and "已经下过了" not in v0.reason,
           v1.code, "22:00" in v1.reason and "系统事件日志读不出" in v1.reason, [(t, a) for t, _, a in e.sent],
           e.sent[0][1], texts.plain(e.sent[0][1]), shutdown.decide(e_no, later).code),
          ("issued", "issued", True, "not-down", True, [(texts.SHUTDOWN_CANCELLED, True)],
           f"关机没成功（关机命令 22:00 发出，过了 {STUCK} 分钟机器还开着；系统日志读不出，请核查是否被取消）", [], "issued"))
    NS, FIX = "http://schemas.microsoft.com/win/2004/08/events/event", fx_dir(Path(__file__), "fixtures")
    REAL_1001, REAL_1002 = ((FIX / f).read_text(encoding="utf-8").splitlines() for f in ("system-1001-cancel.xml", "system-1002-cancel.xml"))
    ev1074 = lambda utc: (f'<Event xmlns="{NS}"><System><EventID>1074</EventID><TimeCreated SystemTime="{utc}"/></System><EventData>'
                          + "".join(f"<Data>{d}</Data>" for d in ("C:\\Windows\\system32\\shutdown.exe (INS)", "INS", "x", "0x80040001", "关机", "ark-relay: run complete", "INS\\Administrator")) + '</EventData></Event>')
    saved_r, asked = shutdown.shutdown_event_xml, []
    try:
        def run_ev(xmls, iss):
            shutdown.shutdown_event_xml = lambda s, ids=(1074, 1075), x=xmls: asked.append((s, ids)) or x
            e_ = mk_eng(iss.replace(hour=23, minute=59), iss); e_.state.report_sent = lambda d: d == f"{iss:%Y-%m-%d}"
            at_ = iss + timedelta(minutes=STUCK); v_ = shutdown.decide(e_, at_); shutdown._say_if_moment_passed(e_, at_, v_); return e_, v_, at_
        c_res = []
        for xmls, when in ((REAL_1001, datetime(2026, 10, 1, 21, 48, 52, tzinfo=SERVER_TZ)), (REAL_1002, datetime(2026, 10, 2, 21, 49, 1, tzinfo=SERVER_TZ))):
            e_, v_, at_ = run_ev(xmls, when); shutdown._say_if_moment_passed(e_, at_ + timedelta(minutes=5), shutdown.decide(e_, at_ + timedelta(minutes=5)))
            c_res.append((v_.code, f"{when:%H:%M}" in v_.reason and "被取消了" in v_.reason, "Administrator" in v_.reason or "键鼠" in v_.reason,
                          e_.sent == [(texts.SHUTDOWN_CANCELLED, f"关机被取消（{v_.reason.split('，')[1][:5]}）", False)], cancels(e_)))
        iss = datetime(2026, 10, 1, 21, 48, 52, tzinfo=SERVER_TZ)
        nd_codes = [run_ev(x, iss)[1].code for x in ([ev1074("2026-10-01T13:55:00Z")] + REAL_1001, [ev1074("2026-10-01T13:48:52Z")], None)]
        check("1075 real fixtures, window, not-down, cancel_event",
              (c_res, asked[-1][0] >= STUCK * 60, nd_codes, shutdown.decide(mk_eng(CUTOFF, iss), iss + timedelta(minutes=1)).code,
               shutdown.cancelled_at([]), getattr(shutdown, "cancel_event", lambda x: (None, None))(REAL_1002)[1]),
              ([("cancelled", True, False, True, [])] * 2, True, ["not-down"] * 3, "issued", None, "INS\\Administrator"))
    finally: shutdown.shutdown_event_xml = saved_r

    codes = set(re.findall(r'Verdict\((?:True|False),\s*"([^"]+)"', src))
    silent_bad = []
    for code in sorted(codes - {"go", "not-down", "cancelled"}) + ["shift-ahead", "shift-running"]:
        e_ = mk_eng(CUTOFF); e_.state.report_sent = lambda d: False; e_._boot_time = lambda n: NIGHT.replace(hour=11, minute=45)
        shutdown._say_if_moment_passed(e_, NIGHT, shutdown.Verdict(False, code, f"t {code}"))
        if e_.sent or cancels(e_): silent_bad.append(code)
    e_d = mk_eng(CUTOFF); e_d._last_wait_note = ""
    with mock.patch.object(shutdown, "decide", lambda eng, now: shutdown.Verdict(False, "debug", "dbg")):
        got_d = shutdown.execute_tick(e_d, NIGHT)
    with mock.patch.object(shutdown, "shutdown_event_xml", lambda s, ids=(1074, 1075): None):
        e_nd = mk_eng(NIGHT + timedelta(hours=3), NIGHT); e_nd._boot_time = lambda n: None; e_nd._last_wait_note = ""
        errwatch.mark_stopping(); shutdown.execute_tick(e_nd, NIGHT + timedelta(minutes=STUCK))
    check("silent Verdict codes, debug tick, not-down clears state",
          ({"off", "debug", "skipped", "issued", "not-down", "cancelled", "uptime", "makeup", "not-shift", "report", "running", "go"} <= codes,
           silent_bad, got_d, e_d.sent, shutdown.modes.shutdown_skipped(e_d.state.dir),
           e_nd._shutdown_issued, e_nd._shutdown_issued_at, errwatch._stopping.is_set(), len(e_nd.sent)),
          (True, [], False, [], f"{NIGHT:%Y-%m-%d}:3", False, None, False, 1))

    # AUTO-MAS exit 1074 1h lookback
    _stub_win32("win32serviceutil", "win32service", "win32event", "win32api", "win32con", "win32file", "servicemanager",
                "win32process", "win32security", "win32ts", "win32profile", "wmi", "pythoncom", "win32evtlog", "win32gui")
    from ark_relay.features import automas_keeper
    REAL_1074 = (FIX / "system-1010-0427-manual-shutdown.xml").read_text(encoding="utf-8").strip()
    nu = datetime.now(tz=timezone.utc); stu = lambda ago: (nu - timedelta(seconds=ago)).strftime("%Y-%m-%dT%H:%M:%S.0000000Z")
    e74 = lambda ago: (nu - timedelta(seconds=ago), 1074, re.sub(r"SystemTime='[^']*'", f"SystemTime='{stu(ago)}'", REAL_1074))
    e05 = lambda ago: (nu - timedelta(seconds=ago), 6005, f"<Event xmlns='{NS}'><System><Provider Name='EventLog'/><EventID Qualifiers='32768'>6005</EventID><TimeCreated SystemTime='{stu(ago)}'/><Channel>System</Channel></System><EventData><Binary/></EventData></Event>")
    evs = []
    shutdown.shutdown_event_xml = lambda ws, ids=(1074, 1075): [x for _, x in sorted([(t, x) for t, eid, x in evs if eid in ids and (datetime.now(tz=timezone.utc) - t).total_seconds() <= ws], key=lambda h: h[0], reverse=True)]
    procwatch.GOING_DOWN_SETTLE_SECONDS = 0.0; errwatch.relay_shutdown_issued = lambda: False
    automas_keeper._exit_code, automas_keeper._tasklist, automas_keeper.win32api.CloseHandle = (lambda h: 0), (lambda: b"explorer.exe"), (lambda h: None)
    def exit_now(*events):
        evs[:] = events; keep = Lines(); lg = logging.getLogger("ark.test_shutdown"); lg.handlers[:] = [keep]; lg.setLevel(logging.INFO); lg.propagate = False
        k = automas_keeper._AutomasKeeper.__new__(automas_keeper._AutomasKeeper); k.log, k.handle, k.gone = lg, object(), None; k._exited()
        return bool(k.gone and k.gone.get("shutdown")), keep.lines
    h1, m1 = exit_now(e74(300)); h2, m2 = exit_now(e74(1500), e05(1400)); shutdown.shutdown_event_xml = saved_r
    check("AUTO-MAS exit 1074 window", (h1, any("shutdown.exe" in m and "发起了 Windows 关机" in m for m in m1), h2, any("意外退出了" in m for m in m2), exit_now(e74(4000))[0]), (True, True, False, True, False))

    grab = Grab2(); engine.log.addHandler(grab); engine.log.setLevel(logging.DEBUG); seen, po_res = [], []
    done_rc = lambda c, err=b"": (lambda cmd, **kw: (seen.append(cmd), SimpleNamespace(returncode=c, stdout=b"", stderr=err))[1])
    for lbl, fn in (("1190", done_rc(1190, "系统关机已经安排好了。(1190)".encode("gbk"))), ("exit0", done_rc(0)), ("oserr", lambda c, **k: (_ for _ in ()).throw(OSError("no")))):
        with mock.patch.object(engine.subprocess, "run", fn): grab.recs.clear(); seen.clear(); got = engine.Engine._power_off(None)
        errs = [m for lv, m in grab.recs if lv >= logging.ERROR]; said = any(m.startswith("本轮已处理完毕，60 秒后关机") for _, m in grab.recs)
        po_res.append((got, said, (len(errs), "1190" in errs[0] and "系统关机已经安排好了" in errs[0]) if lbl == "1190" else (seen[0][:6], errs) if lbl == "exit0" else True))
    engine.log.removeHandler(grab)
    check("_power_off 1190/exit0/oserr", po_res, [(False, False, (1, True)), (True, True, (["shutdown", "/s", "/t", "60", "/d", "p:4:1"], [])), (False, False, True)])

    lib = REPO / "scripts" / "mac" / "lib"
    NP = datetime(2026, 10, 22, 16, 44, 50, tzinfo=SERVER_TZ)
    def pwhy(sd=None, running=lambda: False, holds=True, **rt):
        sd = sd or tmpdir()
        if rt: f = sd / "collect-retry" / f"{NP:%Y-%m-%d}.json"; f.parent.mkdir(parents=True, exist_ok=True); f.write_text(json.dumps(dict(run_id="r1", **rt)), encoding="utf-8")
        return busy.reasons(sd, NP, scripts_running=running, holds=holds)
    sdf = tmpdir(); echofarm._store(sdf).set("queues", "echo_farm", {"name": "周本第 1 个", "until": "2026-10-22 16:41"})
    # 刚关：调试模式 32 秒前人手关掉（台账 #110 的真实间隔），三分钟前关的不算；只有要 holds 的调用方看它
    sdd, sdo = tmpdir(), tmpdir()
    modes.set_debug(sdd, off=True, now=NP - timedelta(seconds=32)); modes.set_debug(sdo, off=True, now=NP - timedelta(minutes=3))
    sdn = tmpdir(); (sdn / "essence").mkdir(); (sdn / "essence" / "narrow.json").write_text("{}", encoding="utf-8")
    check("busy reasons: collect retry, just-off grace, scripts, farm, narrowed master, idle",
          (any("采集补跑在跑" in w and "16:44" in w for w in pwhy(routes=["R2"], started=(NP - timedelta(seconds=30)).isoformat())),
           any("调试模式刚关" in w for w in pwhy(sdd)), pwhy(sdo), pwhy(sdd, holds=False),
           bool(pwhy(running=lambda: True)), any("刷声骸在跑" in w for w in pwhy(sdf)), any("母本还没改回" in w for w in pwhy(sdn)),
           pwhy(), pwhy(started=(NP - timedelta(minutes=30)).isoformat(), finished=NP.isoformat()), pwhy(started=(NP - timedelta(days=1)).isoformat())),
          (True, True, [], [], True, True, True, [], [], []))

    FT, RQ = tmpdir(), datetime(2026, 11, 13, 0, 20, 6, tzinfo=timezone.utc)
    ASK = {"clock": "08:20:06", "at": RQ, "process": r"C:\WINDOWS\system32\shutdown.exe (INS)", "user": r"INS\Administrator"}
    def fm(**kw):
        d = FT / f"m{len(list(FT.iterdir()))}"; d.mkdir()
        (d / procwatch.FARM_POWEROFF_MARK).write_text(json.dumps({"at": RQ.timestamp() - 1, "by": "is_run.py", "outcome": "deadline", **kw}), encoding="utf-8"); return d
    gf = procwatch.farm_poweroff_planned(ASK, base=fm()) or {}
    bf = FT / "bad"; bf.mkdir(); (bf / procwatch.FARM_POWEROFF_MARK).write_text("{bad", encoding="utf-8")
    check("farm_poweroff_planned accept & 9 rejects",
          ((gf.get("by"), gf.get("at"), bool(procwatch.farm_poweroff_planned(ASK, base=fm(by="spa_run.py", outcome="maxrounds")))),
           [procwatch.farm_poweroff_planned(a_, base=b_) for a_, b_ in (
               (ASK, FT / "no"), (None, fm()), (dict(ASK, process=r"C:\Windows\explorer.exe"), fm()), (ASK, fm(by="x.py")),
               (ASK, fm(outcome="failed")), (ASK, fm(outcome="")), (ASK, fm(at=RQ.timestamp() - 1860)), (ASK, fm(at=RQ.timestamp() + 60)), (ASK, bf))]),
          (("is_run.py", "08:20:05", True), [None] * 9))

    spec = importlib.util.spec_from_file_location("shutdown_guard_ovr", lib / "shutdown_guard.py")
    sg = importlib.util.module_from_spec(spec); spec.loader.exec_module(sg)
    dsg = tmpdir("sg-override-"); (dsg / "not-a-dir").write_text("x", encoding="utf-8")
    blog, glog = dsg / "not-a-dir" / "mac_actions.log", dsg / "logs" / "mac_actions.log"
    os.environ["ARK_ACTION_LOG"] = str(blog); r_bad = (sg.log_override("test", "why"), sg.main(["log-override", "test", "why"]))
    os.environ["ARK_ACTION_LOG"] = str(glog); r_ok = (sg.log_override("test", "因为\n换行"), "\ttest\tOVERRIDE 因为 换行" in glog.read_text(encoding="utf-8").strip(), oct(glog.stat().st_mode & 0o777))
    os.environ["ARK_ACTION_LOG"] = os.devnull; r_null = sg.log_override("test", "why")
    sh = f'. "{lib}/shutdown-guard.sh"; ARK_SG_PYTHON="{sys.executable}"; ark_sg_check_local test-caller; echo "RC=$?"'
    sh_res = [(r.stdout.strip().splitlines()[-1:], "shutdown guard overridden" in r.stderr) for r in
              (subprocess.run(["bash", "-c", sh], capture_output=True, text=True, timeout=30, env={**os.environ, "ARK_SHUTDOWN_OVERRIDE": "演练", "ARK_ACTION_LOG": str(lp)}) for lp in (blog, glog))]
    check("shutdown_guard override fail-closed", (r_bad, r_ok, r_null, sh_res),
          ((False, 5), (True, True, "0o600"), True, [(["RC=5"], False), (["RC=0"], True)]))


def _part_skip_queues_receipts_and_wording():
    """Skip-shutdown wording/bat/desktop, queue skip collision, receipts, failed-push alert, and sat_out."""
    from _fakes import Notes, Notes3, Rows; from ark_relay.core import engine as eng_mod, plan, texts
    from ark_relay.core.config import SERVER_TZ, Config; from ark_relay.core.ledger import State
    from ark_relay.core.notify import Notifier, route_of; from ark_relay.core.statestore import StateStore; from ark_relay.features import modes, queues, shutdown

    # Wording scan, receipt wording, skip-shutdown.bat, desktop .bat live visibility, lost receipt
    OTHER = re.compile(r"今晚别关机|这次别关机|下一次别关机|下次不关机|下一次跑完别关机")
    EXTS = {".py", ".js", ".html", ".css", ".md", ".bat", ".ps1", ".sh", ".txt", ".json"}
    HIST = re.compile(r"^docs/(SURVEY-.*|ERROR-LEDGER-.*|NEXT-BOOT|SILENT-FAILURES-AUDIT|CODE-HISTORY)\.md$")
    files = [p for r in (RELAY / "ark_relay", REPO / "docs", REPO / "scripts" / "windows", REPO / "scripts" / "mac")
             for p in r.rglob("*") if p.is_file() and p.suffix in EXTS and "node_modules" not in p.parts] + [p for p in [*RELAY.glob("*.py"), RELAY / "README.md", REPO / "README.md"] if p.is_file()]
    hits, scanned = [], 0
    for p in files:
        rel = p.relative_to(REPO).as_posix()
        if HIST.match(rel) or rel == "relay/manifest.json": continue
        scanned += 1; hits += [f"{rel}:{n}" for n, ln in enumerate(p.read_text(encoding="utf-8", errors="replace").splitlines(), 1) if OTHER.search(ln)]
    d = tmpdir(); (ok1, on), (ok2, back), (ok3, none) = modes.set_skip_shutdown(d, True), modes.set_skip_shutdown(d, False), modes.set_skip_shutdown(d, False)
    bat = (REPO / "scripts" / "windows" / "skip-shutdown.bat").read_bytes().decode("utf-8").replace("\r\n", "\n")
    rln = next((ln for ln in bat.splitlines() if ln.startswith("for /f") and "skip_armed" in ln), "")
    me = re.search(r'2\^>"(%\w+%)"', rln); var = me.group(1) if me else "%ERRF%"
    si = bat.find('if "%STATE%"==""'); bef = bat[:bat.find(rln)] if rln else ""; bef = bef[bef.rfind(":menu"):]
    st_b = tmpdir(); rs = StateStore(st_b); rs.set("versions", "code", "1"); okb, msgb = modes.set_skip_shutdown(st_b, True)
    seen_on = (okb and msgb.startswith("已记下「下次跑完不关机」"), modes.skip_armed(st_b), rs.get("modes", "skip_next_shutdown") is True)
    rs.set("versions", "code", "2"); kept_on = (modes.skip_armed(st_b), StateStore(st_b).get("versions", "code") == "2")
    modes.set_skip_shutdown(st_b, False); seen_off = (not modes.skip_armed(st_b), rs.get("modes", "skip_next_shutdown") is None)
    sd_l = tmpdir()
    with mock.patch.object(modes, "add_receipt", lambda *a, **k: (_ for _ in ()).throw(OSError(28, "No space"))):
        fmsg = modes._engage_failed(sd_l, "早班", "调度程序没回应")
    no_rcpt = (sd_l / modes._RECEIPTS).exists()
    okm = "今天（2026-10-13）跳过队列「晚班」：已临时停用，过后自动恢复"; modes._skip_receipt(sd_l, "skip_today", True, okm)
    check("wording/bat/desktop/lost-receipt",
          (scanned >= 50, hits, ok1 and ok2 and ok3, all("下次跑完不关机" in t and "早班/晚班" in t for t in (on, back, none)),
           "只管一次" in on and len(on) <= 32 and "再下一趟" not in on, modes.set_debug(d, off=True)[1],
           all("还没用上" in t and "已取消" not in t and "照常关机" in t for t in (back, none)) and "已经用掉" in none,
           bool(rln) and "2^>nul" not in rln and bool(me) and f'type "{var}"' in bat[si:bat.find(") else (", si)] and 'set "STATE="' in bef and f'del "{var}"' in bef,
           seen_on, kept_on, seen_off, no_rcpt, eng_mod.skip_failed(sd_l, fmsg),
           [r["ok"] for r in modes.receipts(sd_l) if r["text"] == fmsg], eng_mod.skip_failed(tmpdir(), fmsg), eng_mod.skip_failed(sd_l, okm)),
          (True, [], True, True, True, "调试模式已关闭", True, True, (True, True, True), (True, True), (True, True), False, True, [False], False, False))

    # Flag collision, multi-queue skip/restore, receipts [a]-[e], failed-push
    st_c = tmpdir(); NOW = datetime(2026, 8, 31, 12, 44, tzinfo=SERVER_TZ); modes.set_skip_shutdown(st_c, True)
    for _ in range(6): modes.process_skip(st_c, None, NOW)
    c_stay = (modes.skip_armed(st_c), modes.take_skip(st_c), modes.skip_armed(st_c))
    StateStore(st_c).set("queues", "skip_day:2026-08-20", "Evening-MAA"); modes.set_skip_shutdown(st_c, True)
    ms_c = modes.process_skip(st_c, None, NOW)
    check("skip flag collision & _is_day",
          (c_stay, StateStore(st_c).get("queues", "skip_day:2026-08-20"), any("过期的跳过标记" in m for m in ms_c), modes.skip_armed(st_c),
           [modes._is_day(x) for x in ("next_shutdown", "2026-13-40", "", "pending", "2026-08-20")]),
          ((True, True, False), None, True, True, [False, False, False, False, True]))

    S3, AM, T0, T1, D3 = tmpdir(), Path("/tmp/automas"), datetime(2026, 9, 30, 8, 50, tzinfo=SERVER_TZ), datetime(2026, 9, 30, 9, 31, tzinfo=SERVER_TZ), "2026-09-30"
    live, ANSWER = {"早班": True, "晚班": True}, {"早班": (True, "ok"), "晚班": (True, "ok")}
    def fake_apply(d_, q, enabled):
        ok_, det = ANSWER[q]
        if ok_: live[q] = enabled
        return ok_, det
    sched_fn = lambda d_: [{"name": q, "times": {"早班": ["09:00"], "晚班": ["21:00"]}[q]} for q in live if live[q]]
    kv = lambda k, s=S3: StateStore(s).get("queues", k)
    with mock.patch.object(queues, "apply", fake_apply), mock.patch.object(plan, "schedule", sched_fn):
        StateStore(S3).set("queues", "skip_restore", {"queue": "早班", "day": D3, "last_time": "09:00"}); live["早班"] = False
        modes.add_day_queue(S3, D3, "晚班"); g_leg = (modes.skipped_today_all(S3, T0), kv(f"skip_day:{D3}"))
        modes.process_skip(S3, AM, T0); g_both = (live["晚班"], live["早班"], sorted(m["queue"] for m in kv("skip_restore")), kv(f"skip_day:{D3}"))
        g_un1 = (modes.unskip(S3, AM, "晚班", T0)[0], live["晚班"], live["早班"], kv("skip_restore"))
        modes.add_day_queue(S3, D3, "晚班"); ok_u, msg_u = modes.unskip(S3, AM, "中班", T0)
        modes.process_skip(S3, AM, T0); modes.process_skip(S3, AM, T1); g_t1 = (live["早班"], live["晚班"])
        modes.process_skip(S3, AM, datetime(2026, 9, 30, 21, 31, tzinfo=SERVER_TZ)); g_t2 = (live["晚班"], kv("skip_restore"))
        StateStore(S3).set("queues", f"skip_day:{D3}", ["早班", "晚班"]); modes.process_skip(S3, AM, T0)
        StateStore(S3).set("queues", "skip_restore", [*kv("skip_restore"), "坏的"])
        mb = modes.process_skip(S3, AM, T1); StateStore(S3).set("queues", "skip_day:2026-09-29", ["早班", "晚班"])
        mo = modes.process_skip(S3, AM, T0); StateStore(S3).set("queues", f"skip_day:{D3}", [])
        check("multi-queue skip/unskip/restore/corrupt/cross-day",
              (g_leg, g_both, g_un1, (ok_u, "早班" in msg_u and "晚班" in msg_u), g_t1, g_t2,
               any("损坏" in m for m in mb), modes.skipped_today_all(S3, T0), kv("skip_day:2026-09-29"), any("2026-09-29" in m for m in mo)),
              ((["晚班", "早班"], ["晚班"]), (False, False, ["早班", "晚班"], None),
               (True, True, False, [{"queue": "早班", "day": D3, "last_time": "09:00"}]), (False, True), (True, False), (True, None), True, ["晚班"], None, True))

        S4 = tmpdir(); live.update({"早班": True, "晚班": True})
        def apply_race(d_, q, enabled):
            live[q] = enabled
            if q == "早班" and not enabled: modes.add_day_queue(S4, D3, "晚班")
            return True, "ok"
        with mock.patch.object(queues, "apply", apply_race):
            StateStore(S4).set("queues", f"skip_day:{D3}", "早班"); modes.process_skip(S4, AM, T0); gr = kv(f"skip_day:{D3}", S4); modes.process_skip(S4, AM, T0)
        S2, DAY2, calls2 = tmpdir(), NOW.strftime("%Y-%m-%d"), []
        with mock.patch.object(queues, "apply", lambda d_, q, enabled: calls2.append((q, enabled)) or (True, "ok")):
            r_s2a = (modes.skipped_today(S2, NOW), (StateStore(S2).set("queues", f"skip_day:{DAY2}", "早班"), modes.skipped_today(S2, NOW))[1],
                     modes.unskip(S2, None, "晚班", NOW)[0], modes.unskip(S2, None, "早班", NOW)[0], modes.skipped_today(S2, NOW))
            StateStore(S2).set("queues", "skip_restore", {"queue": "早班", "day": DAY2, "last_time": "09:00"})
            r_s2b = (modes.skipped_today(S2, NOW), modes.unskip(S2, AM, "早班", NOW)[0], calls2, modes.skipped_today(S2, NOW), modes.unskip(S2, AM, "早班", NOW)[0])
        check("concurrent add & skipped_today/unskip stages", ((gr, live["早班"], live["晚班"]), r_s2a, r_s2b),
              ((["晚班"], False, False), (None, "早班", False, True, None), ("早班", True, [("早班", True)], None, False)))

        # Receipts [a]-[d] + failed push + [e] _push_state dedup
        def fr(**ans):
            live.update({"早班": True, "晚班": True}); ANSWER.update(ans); s = tmpdir()
            for q in ans: modes.add_day_queue(s, D3, q)
            return s
        rcpt = lambda s: [(r["action"], r["ok"], r["text"]) for r in modes.receipts(s)]
        Sa = fr(早班=(False, "队列「早班」定时关闭没生效：调度程序里它仍是开启")); ma = modes.process_skip(Sa, AM, T0); ra = rcpt(Sa)
        Sa2 = fr(); modes.add_day_queue(Sa2, D3, "晚班"); modes.process_skip(Sa2, None, T0); ra2 = rcpt(Sa2)
        Sa3 = fr(早班=(False, "失败（超时）"), 晚班=(True, "定时关闭（调度程序已确认）")); modes.process_skip(Sa3, AM, T0)
        Sb = fr(早班=(True, "队列「早班」：定时关闭（调度程序已确认）")); modes.process_skip(Sb, AM, T0)
        Sb2 = fr(早班=(True, "队列「早班」：定时关闭（备份 QueueConfig.bak-20260930.json）")); modes.process_skip(Sb2, AM, T0); rb2 = rcpt(Sb2)
        ANSWER["早班"] = (True, "队列「早班」：定时开启（调度程序已确认）"); modes.process_skip(Sb2, AM, T1); rc_ok = rcpt(Sb2)[-1]
        Sc2 = fr(早班=(True, "队列「早班」：定时关闭（调度程序已确认）")); modes.process_skip(Sc2, AM, T0)
        ANSWER["早班"] = (False, "定时开启没生效：调度程序里它仍是关闭")
        for _ in range(5): modes.process_skip(Sc2, AM, T1)
        rc2_f = ([(a, ok) for a, ok, _ in rcpt(Sc2)], "恢复失败" in rcpt(Sc2)[-1][2] and "仍是关闭" in rcpt(Sc2)[-1][2], modes.skipped_today_all(Sc2, T0))
        ANSWER["早班"] = (True, "定时开启（调度程序已确认）"); modes.process_skip(Sc2, AM, T1)
        check("skip receipts [a]-[d]",
              (([(a, ok) for a, ok, _ in ra], all(w in ra[0][2] for w in ("「早班」", "没生效", "今天照常跑", "仍是开启")) and ra[0][2] in ma,
                StateStore(Sa).get("queues", f"skip_day:{D3}"), modes.skipped_today_all(Sa, T0), modes.process_skip(Sa, AM, T0), len(modes.receipts(Sa))),
               ([(a, ok) for a, ok, _ in ra2], "今天照常跑" in ra2[0][2] and "「晚班」" in ra2[0][2], modes.skipped_today_all(Sa2, T0)),
               (modes.skipped_today_all(Sa3, T0), [(ok, "早班" in t) for _, ok, t in rcpt(Sa3)]),
               (rcpt(Sb)[0][:2], "调度程序已确认" in rcpt(Sb)[0][2], modes.skipped_today_all(Sb, T0)),
               (rb2[0][:2], "调度程序已确认" in rb2[0][2], "备份" in rb2[0][2], rc_ok[:2], "「早班」" in rc_ok[2]),
               rc2_f, rcpt(Sc2)[-1][:2], [texts.plain(t) for _, _, t in rcpt(Sc2)]),
              (([("skip_today", False)], True, None, [], [], 1), ([("skip_today", False)], True, []), (["晚班"], [(False, True), (True, False)]),
               (("skip_today", True), True, ["早班"]), (("skip_today", True), False, True, ("unskip_today", True), True),
               ([("skip_today", True), ("unskip_today", False)], True, ["早班"]), ("unskip_today", True), [[], [], []]))

        today_s = datetime.now(tz=SERVER_TZ).strftime("%Y-%m-%d")
        def mk_obs(ans):
            c = Config(); c.state_dir, c.automas_dir = tmpdir(), tmpdir(); live["早班"] = True; ANSWER["早班"] = ans
            e_ = eng_mod.Engine(c, source=SimpleNamespace(fetch=lambda s: []), state=State(c.state_dir), notifier=Notes3())
            modes.add_day_queue(e_.state.dir, today_s, "早班"); return e_
        eo1 = mk_obs((False, "没生效：仍是开启")); eo1._observe_modes(); eo1._observe_modes()
        eo2 = mk_obs((True, "已确认")); eo2._observe_modes()
        eo3 = mk_obs((False, "没有应答")); tries, sr = [], Rows()
        eo3.notifier.send = lambda t, b="", alert=False, **k: (tries.append((t, alert)), ["失败"])[1]
        eng_mod.log.addHandler(sr); eo3._observe_modes(); eng_mod.log.removeHandler(sr)
        ce = Config(); ce.state_dir = tmpdir()
        ee = eng_mod.Engine(ce, source=SimpleNamespace(fetch=lambda s: []), state=State(ce.state_dir), notifier=Notes())
        ee._scripts_running = lambda: False; pushed = []; ee._push_state = lambda why: pushed.append(why)
        p_counts = []
        for said in (["跳过「早班」失败：x——没生效，今天照常跑；要跳过请再按一次"], None, []):
            with mock.patch.object(modes, "process_skip", lambda *a, s=(said or ["跳过「早班」失败：x——没生效，今天照常跑；要跳过请再按一次"]), **k: list(s)):
                ee._observe_modes(); p_counts.append(len(pushed))
        ee._push_state = None
        with mock.patch.object(modes, "process_skip", lambda *a, **k: ["另一句"]): ee._observe_modes()
        check("failed-push alert & _push_state dedup",
              ([(a, route_of(t, alert=a)) for t, _, a in eo1.notifier.sent], any("没生效，今天照常跑" in b for _, b, _ in eo1.notifier.sent),
               [(t, a, route_of(t, alert=a)) for t, _, a in eo2.notifier.sent], tries,
               [lv for lv, m in sr.rows if "没生效，今天照常跑" in m and "没推出去" in m], p_counts, len(ee.notifier.sent)),
              ([(True, "group")], True, [(texts.SKIP_MODE, False, "log")], [(eng_mod.SKIP_FAILED, True)], ["WARNING"], [1, 1, 1], 2))

    # sat_out suppresses false missed-run alarm & missing_kinds
    _, AM_S, ST_S = _relay_env([mas_queue("q1", {"Name": "晚班", "TimeEnabled": True}, times=[("t1", {"Enabled": True, "Time": "21:30"})], items=[("i1", {"ScriptId": "s1"})])],
                               [mas_script("s1", "MaaConfig", {"Info": {"Name": "arknights", "Path": "D:\\MAA"}}, users=[("u1", {"Info": {"Name": "arknights"}})])], shutdown=False)
    sent_s = []
    class _FN(Notifier):
        def send(self, title, body, *, alert=False, daily=False, **_kw): sent_s.append((title, alert)); return []
    at11 = lambda h, m: datetime(2026, 11, 1, h, m, 45, tzinfo=SERVER_TZ); cfg_s = Config()
    ES = eng_mod.Engine(cfg_s, source=None, state=State(cfg_s.state_dir), notifier=_FN(cfg_s)); ES._boot_time = lambda n: at11(8, 0)
    ES._check_missed_runs(at11(22, 3)); n_ctrl = len(sent_s); sent_s.clear(); ES._missed_alerted.clear(); ES.state.store.pop("marks", "alerted:2026-11-01")
    with mock.patch.object(queues, "apply", lambda d_, q, enabled: (True, "")):
        modes.add_day_queue(ST_S, "2026-11-01", "晚班"); modes.process_skip(ST_S, AM_S, at11(21, 8))
        eng_q = modes.skipped_today_all(ST_S, at11(21, 9)); modes.process_skip(ST_S, AM_S, at11(22, 3))
    ES._check_missed_runs(at11(22, 3))
    check("sat_out suppresses missed alarm & missing_kinds",
          (n_ctrl, eng_q, modes.skipped_today_all(ST_S, at11(22, 4)), modes.sat_out(ST_S, "2026-11-01"), sent_s,
           shutdown._missing_kinds(ES, {"name": "晚班", "due": at11(21, 30).replace(second=0), "kinds": ["MAA"]}, []), modes.sat_out(ST_S, "2026-11-02")),
          (1, ["晚班"], [], ["晚班"], [], [], []))


def _part_statestore_core_and_concurrency():
    """StateStore CRUD, schema, legacy files, State semantics, corruption fail-closed, thread races, atomic_write_bytes."""
    import ark_relay.core.statestore as SS; from _fakes import Grab; from ark_relay.core import config
    from ark_relay.core.collector import payload_to_record, record_to_payload; from ark_relay.core.config import SERVER_TZ, RunRecord
    from ark_relay.core.ledger import State; from ark_relay.core.statestore import StateStore

    d = tmpdir(); s = StateStore(d); emp = (s.section("weekly"), sorted(p.name for p in d.iterdir()))
    s.set("weekly", "garden", {"done_week": "2026-W37"})
    ro = (s.get("weekly", "garden"), StateStore(d, read_only=True).get("weekly", "garden"), (d / "state.json").exists())
    try: s.set("weekly", "made_up", 1); bad_k = False
    except KeyError as exc: bad_k = "没在字段表里登记" in str(exc)
    s.set("marks", "report:2026-09-07", "2026-09-07T22:00:00"); s.pop("weekly", "garden")
    s2 = StateStore(d); s2.set("versions", "okww", "v3.6.7")
    d2 = tmpdir()
    for fn, tx in (("garden.json", '{"done_week":"2026-W36"}'), ("okww-version.txt", "v3.6.7"), ("report-2026-09-06.sent", "")):
        (d2 / fn).write_text(tx, encoding="utf-8")
    t2 = StateStore(d2)
    check("CRUD/schema/sync/legacy-files",
          (emp, ro, bad_k, s.get("weekly", "garden"), s2.get("marks", "report:2026-09-07"), s.get("versions", "okww"),
           t2.get("weekly", "garden"), t2.get("versions", "okww"), t2.get("marks", "report:2026-09-06"), sorted(p.name for p in d2.iterdir())),
          (({}, []), ({"done_week": "2026-W37"}, {"done_week": "2026-W37"}, False), True, None, "2026-09-07T22:00:00", "v3.6.7",
           None, None, None, ["garden.json", "okww-version.txt", "report-2026-09-06.sent"]))

    d3 = tmpdir(); u = StateStore(d3)
    for k, v in (("report:2026-09-06", True), ("interim:2026-09-06", "7"), ("interim:2026-09-05", ""), ("banner:明日方舟-202609041200", True)):
        u.set("marks", k, v)
    u.set("queues", "pending", {"MaaEnd|endfield": {"run_id": "x"}}); st = State(d3)
    cw = Grab(); logging.getLogger("ark.core").addHandler(cw); st.store.set("marks", "interim:2026-09-08", "abc")
    bv = [st.interim_covered("2026-09-08") for _ in range(3)]; s1 = sum("interim:2026-09-08" in ln for ln in cw.lines)
    st.store.set("marks", "interim:2026-09-08", "3"); okv = st.interim_covered("2026-09-08")
    st.store.set("marks", "interim:2026-09-08", ""); st.interim_covered("2026-09-08")
    s2c = sum("interim:2026-09-08" in ln for ln in cw.lines); logging.getLogger("ark.core").removeHandler(cw); st.mark_report_sent("2026-09-07")
    now = datetime.now(tz=SERVER_TZ); dp = tmpdir(); stp = State(dp)
    rec = RunRecord(run_id="2026-09-08/wuwa/OK-WW-05-22-26", script="OK-WW", user="wuwa", started=now - timedelta(minutes=10), finished=now, ok=False, failed_tasks=["任务执行：某个错"], raw={})
    stp.save_pending({"pending": [record_to_payload(rec)], "recovered": []}); back = State(dp).load_pending(); r2p = payload_to_record(back["pending"][0])
    stp.save_pending({"pending": [], "recovered": []})
    check("State report/interim/banner/pending roundtrip",
          (st.report_sent("2026-09-06"), st.report_sent("2026-09-07"), st.interim_covered("2026-09-06"), st.interim_covered("2026-09-05"),
           st.interim_covered("2026-09-07"), bv, s1, okv, s2c, st.banner_announced("明日方舟-202609041200"), st.load_pending(),
           type(State.__dict__["save_pending"]).__name__, isinstance(State.__dict__["save_pending"], property),
           len(back["pending"]), back["pending"][0]["run_id"], back["recovered"], r2p.script, r2p.failed_tasks, r2p.ok,
           State(dp).load_pending(), State(tmpdir()).load_pending()),
          (True, True, 7, 10**6, 0, [10**6] * 3, 1, 3, 2, True, {"MaaEnd|endfield": {"run_id": "x"}},
           "function", False, 1, "2026-09-08/wuwa/OK-WW-05-22-26", [], "OK-WW", ["任务执行：某个错"], False, {"pending": [], "recovered": []}, {}))

    d6 = tmpdir(); SS._SWEPT.clear(); SS._CORRUPT_SAID.clear(); broken1 = b"NOT-A-SQLITE-DB weekly garden 2026-W4"
    (d6 / SS.DB_FILE).write_bytes(broken1); os.utime(d6 / SS.DB_FILE, (1_790_000_000,) * 2)
    sw = Grab(); logging.getLogger("ark.statestore").addHandler(sw)
    def rc(fn):
        try: fn(); return False
        except SS.StateCorruptError: return True
    rc1, copies, rc2 = rc(lambda: StateStore(d6).section("weekly")), sorted(d6.glob("state.db.corrupt-*")), rc(lambda: StateStore(d6).set("versions", "okww", "v3.6.7"))
    b_intact = (d6 / SS.DB_FILE).read_bytes()
    (d6 / SS.DB_FILE).write_bytes(b"{bad"); os.utime(d6 / SS.DB_FILE, (1_790_000_100,) * 2); rc(lambda: StateStore(d6).get("versions", "okww"))
    logging.getLogger("ark.statestore").removeHandler(sw)
    d7 = tmpdir(); a, b = StateStore(d7), StateStore(d7); a.set("updates", "queue_skips", [{"script": "MAA"}]); b.get("updates", "queue_skips")
    st7 = (d7 / SS.DB_FILE).stat(); a.set("updates", "queue_skips", []); os.utime(d7 / SS.DB_FILE, ns=(st7.st_atime_ns, st7.st_mtime_ns))
    b_got = b.get("updates", "queue_skips")
    c = StateStore(d7); c.set("updates", "queue_skips", [{"script": "OK-WW"}]); c.section("updates")["queue_skips"].append({"script": "MaaEnd"})
    check("corrupt db backup + same-mtime reload + deep copy",
          (rc1, rc2, len(copies), copies[0].read_bytes(), any(copies[0].name in ln for ln in sw.lines), b_intact,
           len(list(d6.glob("state.db.corrupt-*"))), b_got, c.get("updates", "queue_skips")),
          (True, True, 1, broken1, True, broken1, 2, [], [{"script": "OK-WW"}]))

    dt = tmpdir(); StateStore(dt).set("queues", "phone_seen", []); real_read, errs = SS._read_kv, []
    def racing(fw, sw_):
        other = []
        def slow_read(conn):
            if not other:
                def wrap():
                    try: sw_()
                    except Exception as exc: errs.append(exc)  # noqa: BLE001
                t = threading.Thread(target=wrap); other.append(t); t.start(); time.sleep(0.3)
            return real_read(conn)
        with mock.patch.object(SS, "_read_kv", slow_read): fw()
        other[0].join(5); return StateStore(dt)
    sr1 = racing(lambda: StateStore(dt).set("modes", "debug_until", "2026-10-13 21:10"), lambda: StateStore(dt).set("queues", "phone_seen", ["ntfy-1"]))
    g_r1 = (sr1.get("modes", "debug_until"), sr1.get("queues", "phone_seen"))
    sr2 = racing(lambda: StateStore(dt).pop("modes", "debug_until"), lambda: StateStore(dt).set("queues", "phone_seen", ["ntfy-2"]))
    g_r2 = (sr2.get("modes", "debug_until"), sr2.get("queues", "phone_seen"))
    da, real_fsync, ierr, nested, oerr = tmpdir(), config.os.fsync, [], [], None
    tgt = da / "errwatch-queue.json"
    def fsn(fd):
        real_fsync(fd)
        if not nested:
            nested.append(1)
            try: config.atomic_write_bytes(tgt, b'{"b": 1}')
            except OSError as exc: ierr.append(exc)
    with mock.patch.object(config.os, "fsync", fsn):
        try: config.atomic_write_bytes(tgt, b'{"a": 1}')
        except OSError as exc: oerr = exc
    ds = tmpdir(); nms = ("state.json.abc123.tmp", "errwatch-queue.json.def456.tmp", "state.json.tmp", "errwatch-queue.json.xyz.tmp", "errwatch-queue.json")
    for n in nms: (ds / n).write_text("{", encoding="utf-8")
    stale = time.time() - SS.STRAY_TMP_AGE_S - 60
    for n in (nms[0], nms[2], nms[3]): os.utime(ds / n, (stale, stale))
    SS._SWEPT.discard(str(ds)); SS.StateStore(ds)
    check("thread races, nested atomic_write_bytes, stray tmp sweep",
          (g_r1, g_r2, errs, ierr, oerr, tgt.read_bytes(), sorted(p.name for p in da.iterdir()), sorted(p.name for p in ds.iterdir())),
          (("2026-10-13 21:10", ["ntfy-1"]), (None, ["ntfy-2"]), [], [], None, b'{"a": 1}', ["errwatch-queue.json"], sorted([nms[1], nms[4]])))


def _part_statestore_locks_and_unread():
    """state.db lock/stat OSError handling, two-writer day marks, unread retry wakeup, needtable & collector deadlines."""
    root = tmpdir(); am = root / "AUTO-MAS"; write_mas_yaml(am, queues=[], scripts=[]); (root / "history").mkdir()
    os.environ.update(ARK_HISTORY_DIR=str(root / "history"), ARK_AUTOMAS_DIR=str(am), ARK_STATE_DIR=str(root / "state"), SERVERCHAN_KEY="", **_NO_PUSH)
    from _fakes import Grab, Rows; from ark_relay.core import collector, engine as eng_mod, statestore
    from ark_relay.core.config import SERVER_TZ, Config; from ark_relay.core.ledger import State
    from ark_relay.core.statestore import StateStore; from ark_relay.features import errwatch, handle, needtable
    DAY, MARK, REAL_OPEN, NO_WAITS = "2026-10-08", "alerted:2026-10-08", statestore._open_conn, (0.0, 0.0, 0.0)
    LINES = Grab(); statestore.log.addHandler(LINES)
    @contextmanager
    def read_fails(exc=None):
        st_l = {"tries": 0}
        with mock.patch.object(statestore, "_open_conn", lambda p, *a, **kw: (st_l.__setitem__("tries", st_l["tries"] + 1), (_ for _ in ()).throw(exc or PermissionError(13, "locked")))), \
             mock.patch.object(statestore, "LOCK_WAITS", NO_WAITS): yield st_l
    class _Eng:
        def __init__(self, d):
            self.state, self.notifier = SimpleNamespace(dir=d, store=StateStore(d)), SimpleNamespace(sent=[])
            self.notifier.send = lambda t, b="", alert=False, **kw: self.notifier.sent.append(t) or []
        _already_alerted, _mark_alerted = (lambda self, day, k: handle._already_alerted(self, day, k)), (lambda self, day, k: handle._mark_alerted(self, day, k))
    forget = lambda d: [getattr(statestore, m, {}).pop(str(d / statestore.DB_FILE), None) for m in ("_LAST_GOOD", "_UNREAD")]
    def folder(data=None):
        d = tmpdir()
        if data is not None:
            statestore._create_db(d / statestore.DB_FILE); sd_ = StateStore(d)
            for sec, kv in data.items():
                for k, v in kv.items(): sd_.set(sec, k, v)
            forget(d)
        return d
    bump = lambda d, by=5: os.utime(d / statestore.DB_FILE, (os.stat(d / statestore.DB_FILE).st_atime, os.stat(d / statestore.DB_FILE).st_mtime + by))
    on_disk, ccopies = (lambda d: StateStore(d)._load(fresh=True)), (lambda d: sorted(p.name for p in d.glob(statestore.DB_FILE + ".corrupt-*")))
    def raised_name(fn, tp):
        try: fn(); return ""
        except tp as exc: return type(exc).__name__
    # 1a-1e + 2
    d = folder(); e = _Eng(d); t = "明日方舟 没跑成（test）"; handle.send(e, DAY, "未解决", "run-1", t, "body"); StateStore(d).set("versions", "okww", "v9"); bump(d)
    with read_fails(): r1a = (handle.send(e, DAY, "未解决", "run-1", t, "body"), handle._already_alerted(e, DAY, handle._key("未解决", "run-1")))
    c1a = (*r1a, e.notifier.sent.count(t), ccopies(d), len(LINES.lines), "读不出来" in LINES.lines[0], e.state.store.get("versions", "okww"))
    LINES.lines.clear(); d = folder({"marks": {MARK: ["k"]}, "modes": {"debug_until": "2026-10-08 23:00"}}); cold = StateStore(d); forget(d); cold._data = None
    with read_fails() as lk1b: r1b = raised_name(lambda: cold.get("marks", MARK), statestore.StateCorruptError)
    c1b = (r1b, lk1b["tries"], cold.get("marks", MARK), ccopies(d), len(LINES.lines))
    d = folder({"marks": {MARK: ["k"]}, "modes": {"skip_next_shutdown": True}}); StateStore(d).get("marks", MARK); bump(d)
    with read_fails() as lk1c: g1c = (StateStore(d).get("marks", MARK), StateStore(d).get("modes", "skip_next_shutdown"))
    d = folder({"marks": {MARK: ["k"]}, "weekly": {"garden": {"done_week": "2026-W41"}}}); s1d = StateStore(d); s1d.get("marks", MARK); bump(d)
    with read_fails(OSError(5, "io")): r1d = raised_name(lambda: s1d.set("versions", "okww", "v9"), OSError)
    dk = on_disk(d); c1d = (r1d, dk["marks"], dk["weekly"], dk["versions"], ccopies(d))
    d = folder(); con = sqlite3.connect(str(d / statestore.DB_FILE)); con.execute("CREATE TABLE notkv (x)"); con.commit(); con.close()
    (d / (statestore.DB_FILE + "-wal")).write_bytes(b"w"); (d / (statestore.DB_FILE + "-shm")).write_bytes(b"s")
    g1e = raised_name(lambda: StateStore(d).get("marks", MARK), statestore.StateCorruptError); cp = ccopies(d)
    d2w = folder({"marks": {}}); one, two = _Eng(d2w), _Eng(d2w); one.state.store.get("marks", MARK)
    m0 = (d2w / statestore.DB_FILE).stat().st_mtime; two._mark_alerted(DAY, "b"); os.utime(d2w / statestore.DB_FILE, (m0, m0)); one._mark_alerted(DAY, "a")
    check("locks 1a-1e + two writers",
          (c1a, c1b, (g1c, lk1c["tries"]), c1d, g1e, len(cp), any(c.endswith("-wal") for c in cp) and any(c.endswith("-shm") for c in cp),
           sorted(on_disk(d2w)["marks"].get(MARK) or []), one._already_alerted(DAY, "b"), two._already_alerted(DAY, "a")),
          ((True, True, 1, [], 1, True, "v9"), ("StateCorruptError", len(NO_WAITS) + 1, ["k"], [], 1), ((["k"], True), len(NO_WAITS) + 2),
           ("OSError", {MARK: ["k"]}, {"garden": {"done_week": "2026-W41"}}, {}, []), "StateCorruptError", 3, True, ["a", "b"], True, True))
    statestore.log.removeHandler(LINES)

    # stat() errors (persistent, transient, non-lock OSError, fresh dir)
    REAL_STAT = Path.stat
    @contextmanager
    def stat_fails(tgt, count, exc):
        st_s = {"tries": 0, "fails": 0}
        def fs(self, *a, **kw):
            if self == tgt:
                st_s["tries"] += 1
                if count < 0 or st_s["tries"] <= count: st_s["fails"] += 1; raise exc
            return REAL_STAT(self, *a, **kw)
        with mock.patch.object(Path, "stat", fs), mock.patch.object(statestore, "LOCK_WAITS", NO_WAITS): yield st_s
    ds = tmpdir(); seed = {"modes": {"alarm_hold": {"until": "2026-11-26T20:00:00+08:00", "reason": "test"}},
                           "weekly": {"garden": {"done_week": "2026-W48"}}, "marks": {"report:2026-11-26": "2026-11-26T22:00:00"},
                           "queues": {"phone_seen": ["id-1"]}, "updates": {"preupdate": {"day": "2026-11-26"}}, "versions": {"code": "20261126"}}
    ss = StateStore(ds)
    for sec, kv in seed.items():
        for k, v in kv.items(): ss.set(sec, k, v)
    HOLD, tgt = seed["modes"]["alarm_hold"], ds / statestore.DB_FILE; ss.get("modes", "alarm_hold")
    with stat_fails(tgt, -1, PermissionError(13, "av")) as s1:
        sp1 = (raised_name(lambda: ss.set("versions", "okww", "v9"), PermissionError), s1["tries"], ccopies(ds),
               statestore.refused_since(tgt) is not None, statestore._LAST_GOOD[str(tgt)]["modes"]["alarm_hold"], StateStore(ds).get("weekly", "garden"))
    sp2 = (on_disk(ds), ss.get("weekly", "garden"), statestore.refused_since(tgt))
    with stat_fails(tgt, 2, PermissionError(13, "brief")) as s2: ss.set("versions", "okww", "v9.9.9"); sp3 = (s2["fails"], s2["tries"])
    aft = on_disk(ds)
    with stat_fails(tgt, -1, OSError(5, "io")) as s3:
        sp4 = (raised_name(lambda: ss.update("queues", "phone_seen", lambda cur: [*(cur or []), "id-2"]), OSError), s3["tries"])
    ss.get("modes", "alarm_hold"); dn = tmpdir(); sn = StateStore(dn); sp5 = (sn.section("weekly"), statestore.refused_since(dn / statestore.DB_FILE))
    sn.set("versions", "okww", "v1.0.0")
    check("stat() persistent/transient/non-lock/fresh",
          (sp1, sp2, sp3, (aft["modes"]["alarm_hold"], aft["versions"]["okww"]), sp4, on_disk(ds)["modes"]["alarm_hold"], sp5, on_disk(dn)["versions"]["okww"]),
          (("PermissionError", len(NO_WAITS) + 1, [], True, HOLD, {"done_week": "2026-W48"}), (seed, {"done_week": "2026-W48"}, None),
           (2, 4), (HOLD, "v9.9.9"), ("OSError", 1), HOLD, ({}, None), "v1.0.0"))

    # Unread retry wakeup, errwatch ERROR, needtable & collector deadlines
    rows, at_ew, ark_r = Rows(), [], Rows(); ark_r.emit = lambda r: at_ew.append(r.levelname) if r.name == statestore.log.name else None
    statestore.log.addHandler(rows); statestore.log.setLevel(logging.DEBUG); logging.getLogger(errwatch.ARK).addHandler(ark_r)
    clock, lock = [1000.0], {"on": False, "tries": 0}
    def g_open(p, *a, **kw):
        if lock["on"] and Path(p).name == statestore.DB_FILE: lock["tries"] += 1; raise PermissionError(13, "locked")
        return REAL_OPEN(p, *a, **kw)
    errs = lambda: [lv for lv, _ in rows.rows if lv != "DEBUG"]
    NOW = datetime(2026, 11, 8, 10, 0, tzinfo=SERVER_TZ)
    def build_e(sdir=None):
        c = Config(); c.state_dir = tmpdir()
        e_ = eng_mod.Engine(c, source=SimpleNamespace(fetch=lambda s: []), state=State(c.state_dir), notifier=_Quiet(False))
        e_._scripts_running = lambda: False; c.state_dir = sdir or c.state_dir; return e_
    with mock.patch.object(statestore, "_open_conn", g_open), \
         mock.patch.object(statestore, "time", SimpleNamespace(monotonic=lambda: clock[0], sleep=lambda s: None, time=time.time)):
        du = tmpdir() / "state"; stu = StateStore(du); stu.update("weekly", "garden", lambda _: {"done_week": "2026-W45"})
        p_u = du / statestore.DB_FILE; rows.rows.clear(); lock.update(on=True, tries=0)
        u1 = (StateStore(du).get("weekly", "garden"), statestore.refused_since(p_u), errs(), at_ew.count("ERROR"))
        ru = raised_name(lambda: stu.update("weekly", "garden", lambda _: {"done_week": "2026-W46"}), OSError)
        lock["tries"] = 0; stu.get("weekly", "garden"); t1 = lock["tries"]; clock[0] = 2800.0; stu.get("weekly", "garden")
        u2 = (ru, t1, statestore.UNREAD_RETRY_S, errs().count("ERROR"))
        lock["on"] = False; rows.rows.clear()
        u3 = (stu.get("weekly", "garden"), statestore.refused_since(p_u), [(lv, "30 分钟" in m and "已报过" in m) for lv, m in rows.rows])
        stu.update("weekly", "garden", lambda _: {"done_week": "2026-W46"}); lock["on"] = True; clock[0] = 5000.0; rows.rows.clear(); StateStore(du).get("weekly", "garden")
        u4 = (statestore.refused_since(p_u), errs().count("ERROR")); lock["on"] = False; stu.get("weekly", "garden")
        eu = build_e(); rr = lambda: "重读 state.json" in (eu.next_deadline(NOW) or (None, ""))[1]; d_ok = rr()
        eu.state.store.update("weekly", "garden", lambda _: {"done_week": "2026-W45"}); lock["on"] = True; StateStore(eu.cfg.state_dir).get("weekly", "garden")
        d_lk = eu.next_deadline(NOW); lock["on"] = False; eu.state.store.get("weekly", "garden")
        check("unread episode, recovery, 45s next_deadline", (u1, u2, u3, u4, d_ok, d_lk, rr()),
              (({"done_week": "2026-W45"}, 1000.0, ["ERROR"], 1), ("PermissionError", 1, 45, 1),
               ({"done_week": "2026-W45"}, None, [("INFO", True)]), (5000.0, 1), False, (NOW + timedelta(seconds=45), "重读 state.json"), False))
    statestore.log.removeHandler(rows); logging.getLogger(errwatch.ARK).removeHandler(ark_r)

    # needtable & collector deadlines + scan put_off
    needtable._running.clear(); nd = tmpdir(); n0 = needtable.next_moment(nd, NOW)
    tried = lambda **done: (nd / needtable.MARK).write_text(json.dumps({"day": "2026-11-08", "ok": False, "skip": False, "tries": 1, "last_at": (NOW - timedelta(minutes=5)).isoformat(), **done}), encoding="utf-8")
    tried(); RETRY = (NOW + timedelta(minutes=25), "终末地需求表当天第二次重算")
    n1 = (needtable.next_moment(nd, NOW), needtable.next_moment(nd, NOW + timedelta(minutes=26)), build_e(nd).next_deadline(NOW))
    n_done = [(tried(**d_), needtable.next_moment(nd, NOW))[1] for d_ in ({"ok": True}, {"skip": True}, {"tries": 2}, {"day": "2026-11-07"})]
    needtable._running.update(thread=SimpleNamespace(is_alive=lambda: True), day="2026-11-08", count=1); n_run = needtable.next_moment(nd, NOW); needtable._running.clear()
    collector._put_off.clear(); collector._db_fail_streak[0] = 0; c0 = collector.next_moment(NOW)
    collector._put_off.extend([(NOW + timedelta(seconds=s)).timestamp() for s in (90, 30, -5)]); c1 = collector.next_moment(NOW)
    collector._put_off.clear(); collector._db_fail_streak[0] = 1; DB = (NOW + timedelta(seconds=45), "重读 AUTO-MAS 的 history.db")
    c2 = (collector.next_moment(NOW), build_e().next_deadline(NOW)); collector._db_fail_streak[0] = 0
    hist, db2 = root / "mas2" / "history", root / "mas2" / "data" / "history.db"; hist.mkdir(parents=True); db2.parent.mkdir(parents=True)
    con2 = sqlite3.connect(db2)
    con2.execute("CREATE TABLE records (id TEXT, time TEXT, date TEXT, username TEXT, script_name TEXT, message TEXT, data TEXT, log_path TEXT, timestamp REAL)")
    con2.execute("INSERT INTO records VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", ("rid-young", "2026-11-08T10:00:00", "2026-11-08", "arknights", "MAA", "Success!", "{}", "2026-11-08/rid-young/0.log", 1.0))
    con2.commit(); con2.close(); collector._db_log_missing.clear()
    bs = datetime.now(tz=SERVER_TZ).timestamp(); collector.scan(hist, set()); po1 = (len(collector._put_off), abs((collector._put_off[0] - bs) - 120) < 5)
    lp = hist / "2026-11-08" / "rid-young" / "0.log"; lp.parent.mkdir(parents=True, exist_ok=True); lp.write_text("", encoding="utf-8"); collector.scan(hist, set())
    check("needtable & collector deadlines + scan", (n0, n1, n_done, n_run, c0, c1, c2, po1, collector._put_off),
          (None, (RETRY, None, RETRY), [None] * 4, (NOW + timedelta(minutes=30), "看终末地需求表重算完没有"),
           None, (NOW + timedelta(seconds=30), "补记缺日志的运行记录"), (DB, DB), (1, True), []))


def _part_alarm_hold_root_cure():
    """alarm_hold: preboot blackout, CAS, cross-boot, boot-imminent, ShutdownGuardWatch, boot audit, phone wake/backlog."""
    import boot_stages; from ark_relay.core import notify, plan, texts; from ark_relay.core.config import SERVER_TZ
    from ark_relay.core.statestore import StateStore; from ark_relay.features import modes, phone, procwatch, shutdown

    LOG = logging.getLogger("ark.test_shutdown")
    EV = '<Event xmlns="http://schemas.microsoft.com/win/2004/08/events/event"><System><EventID>{}</EventID><TimeCreated SystemTime="2026-11-24T{}.000Z"/></System>{}</Event>'
    sd = tmpdir(); t = lambda h, m, s=0, d=24: datetime(2026, 11, d, h, m, s, tzinfo=SERVER_TZ)
    check("blackout windows", [modes.in_preboot_blackout(t(h, m, s)) for h, m, s in ((8, 29, 59), (8, 30, 0), (8, 39, 59), (8, 40, 0), (21, 10, 0), (21, 20, 0))],
          [False, True, True, False, True, False])
    r_b = modes.set_alarm_hold(sd, "x", now=t(8, 35))
    r_s1 = modes.set_alarm_hold(sd, "首次报警", now=t(10, 0), boot_at=t(8, 40).isoformat()); u1 = (modes.alarm_hold_info(sd, now=t(10, 5)) or {}).get("until")
    r_s2 = modes.set_alarm_hold(sd, "二次报警", now=t(10, 10), boot_at=t(8, 40).isoformat()); c1 = modes.alarm_hold_info(sd, now=t(10, 15))["created_at"]
    r_xb = modes.set_alarm_hold(sd, "新开机报警", now=t(10, 36), boot_at=t(10, 35).isoformat()); ix = modes.alarm_hold_info(sd, now=t(10, 37))
    cas = (modes.clear_alarm_hold(sd, expected_at=t(10, 30).isoformat(), now=t(10, 40))[0], modes.clear_alarm_hold(sd, expected_at=t(10, 38).isoformat(), now=t(10, 40))[0],
           modes.set_alarm_hold(sd, "迟到外部", now=t(10, 41), at=t(10, 36), external=True), modes.set_alarm_hold(sd, "新本地", now=t(10, 42), external=False))
    modes.mark_shutdown_skipped(sd, "2026-11-24:1", by_alarm=True); modes.set_debug(sd, off=True, release_skip=True)
    kept_a = modes.shutdown_skipped_raw(sd); old_h, in_w = modes.expire_alarm_hold_if_due(sd, now=t(21, 11))
    StateStore(sd).set("modes", "alarm_hold", {"bad": 1})
    check("alarm_hold lifecycle, CAS, |alarm, corrupt",
          (r_b, r_s1, u1, r_s2, c1, r_xb, ix["created_at"], ix["boot_at"], cas, kept_a, bool(old_h), in_w, modes.shutdown_skipped_raw(sd),
           (modes.alarm_hold_info(sd, now=t(11, 0)) or {}).get("corrupt"), modes.clear_alarm_hold(sd, now=t(11, 0))[0], modes.alarm_hold_raw(sd)),
          (False, True, "2026-11-24 21:10", True, t(10, 0).isoformat(), True, t(10, 36).isoformat(), t(10, 35).isoformat(),
           (False, True, False, True), "2026-11-24:1|alarm", True, True, "", True, True, None))

    with mock.patch.object(plan, "recent_due_queues", lambda _d, _n, window_minutes=120: [{"name": "早班", "due": t(9, 0), "kinds": ["MAA"]}, {"name": "晚班", "due": t(21, 30), "kinds": ["MAA"]}]):
        es = SimpleNamespace(cfg=SimpleNamespace(automas_dir=None))
        check("boot_imminent 9 timestamps",
              [bool(shutdown._boot_imminent(es, tm)) for tm in (t(8, 37, 59), t(8, 38, 0), t(8, 40, 0), t(8, 41, 0), t(8, 59, 59), t(9, 0, 0), t(21, 18, 0), t(21, 20, 0), t(21, 29, 59))],
              [False, True, True, True, True, False, True, True, True])

    sd2, notes, aborts = tmpdir(), _RecNotes(), []
    xml_1074 = EV.format(1074, "02:30:00", '<EventData><Data>C:\\Windows\\System32\\shutdown.exe</Data><Data>PC</Data><Data>r</Data><Data>0x0</Data><Data>power off</Data><Data>手动测试</Data><Data>PC\\Admin</Data></EventData>')
    xml_1075 = EV.format(1075, "02:30:05", "")
    w = procwatch.ShutdownGuardWatch(sd2, SimpleNamespace(_abort_power_off=lambda: aborts.append(1) or 0), notes); w.start(subscribe=False)
    try:
        w._q.put(("xml", xml_1074)); time.sleep(0.05); a0 = len(aborts)
        shutdown.on_alarm_hold(); time.sleep(0.08); a1 = (len(aborts), notes.sent and notes.sent[0][0])
        w._q.put(("xml", xml_1074)); w._q.put(("xml", xml_1075)); time.sleep(0.05); shutdown.on_alarm_hold(); time.sleep(0.05); a2 = len(aborts)
        modes.set_alarm_hold(sd2, "故障在身", now=t(11, 0))
        StateStore(sd2).set("modes", "alarm_hold", {"until": "2099-12-31 21:10", "boot": "2099-12-31 21:20", "reason": "故障在身", "created_at": "2026-11-24T11:00:00+08:00", "at": "2026-11-24T11:00:00+08:00", "boot_at": ""})
        w._q.put(("xml", xml_1074)); time.sleep(0.08); a3 = len(aborts)
    finally: w.stop()
    check("ShutdownGuardWatch", ((procwatch.shutdown_requested([xml_1074]) or {}).get("comment"), a0, a1, a2, a3), ("手动测试", 0, (1, texts.ALARM_SHUTDOWN_ABORTED), 1, 2))

    snap1 = {"until": "2026-11-24 21:10", "boot": "2026-11-24 21:20", "reason": "鸣潮故障", "created_at": "2026-11-24T10:00:00+08:00", "at": "2026-11-24T10:00:00+08:00", "boot_at": "2026-11-24T08:40:00+08:00"}
    xml_6005 = EV.format(6005, "13:20:00", ""); sd3 = tmpdir()
    ev6008 = lambda cut: EV.format(6008, "13:20:10", f'<EventData><Data>\u200e{cut}</Data><Data>\u200e2026/\u200e11/\u200e24</Data></EventData>')
    def audit(snap, events, d=None):
        d = d or tmpdir(); notes.sent.clear(); StateStore(d).set("modes", "alarm_hold", snap)
        modes._BOOT_HOLD_SNAP = dict(snap) if d == sd3 else modes.alarm_hold_raw(d)
        shutdown.shutdown_event_xml = events; boot_stages.audit_boot_alarm_hold(SimpleNamespace(state_dir=d), notes, LOG); return d
    shutdown._boot_time = lambda _e, _n=None: t(21, 20)
    try:
        da = audit(snap1, lambda w_, ids: [xml_6005, xml_1074] if 1074 in ids else [], sd3); r_e1 = ([x[0] for x in notes.sent], modes.alarm_hold_raw(da))
        db = audit(snap1, lambda w_, ids: [xml_6005] if 1074 in ids else [ev6008("21:15:03")], sd3); r_e2 = (list(notes.sent), modes.alarm_hold_raw(db))
        audit(snap1, lambda w_, ids: [xml_6005] if 1074 in ids else [ev6008("10:30:00")], sd3); r_e3 = [x[0] for x in notes.sent]
        sd4 = tmpdir(); notes.sent.clear(); StateStore(sd4).set("modes", "alarm_hold", {"until": "坏掉的值"})
        modes._BOOT_HOLD_SNAP = modes.alarm_hold_raw(sd4); n4 = datetime.now(SERVER_TZ)
        n4 += timedelta(minutes=11) if modes.in_preboot_blackout(n4) else timedelta(0)   # 开机前 10 分钟不许挂锁：别撞在 08:30/21:10 那十分钟里跑红
        s4_ok = modes.set_alarm_hold(sd4, "自更新失败", now=n4, at=n4); boot_stages.audit_boot_alarm_hold(SimpleNamespace(state_dir=sd4), notes, LOG); raw4 = modes.alarm_hold_raw(sd4)
        r_p0 = (s4_ok, isinstance(raw4, dict) and raw4.get("reason") == "自更新失败", bool(modes.alarm_hold_info(sd4)), StateStore(sd4).get("modes", "alarm_hold_cleared_at"),
                list(notes.sent), modes.set_alarm_hold(sd4, "自更新失败", now=n4, at=n4.isoformat(timespec="seconds"), external=True))
        dc = audit({"until": "坏掉的值"}, lambda w_, ids: [xml_6005] if 1074 in ids else [ev6008("10:30:00")])
        r_cor = (modes.alarm_hold_raw(dc), StateStore(dc).get("modes", "alarm_hold_cleared_at"), [x[0] for x in notes.sent])
    finally: modes._BOOT_HOLD_SNAP = None
    woke, rcpts, pushed, notif = [], [], [], []
    phone._phone_execute(lambda b: (True, "故障留机锁已关闭"), SimpleNamespace(send=lambda *a, **k: notif.append(a)), LOG,
                         lambda why: pushed.append(why), lambda *a, **k: rcpts.append(a), {"action": "alarm_hold", "off": True, "internal": True},
                         "alarm_hold", None, True, wake=lambda: woke.append(1))
    kept = phone.boot_backlog([{"action": "alarm_hold", "on": True, "_meta": {"ntfy_time": 100}}, {"action": "alarm_hold", "off": True, "_meta": {"ntfy_time": 100}},
                               {"action": "alarm_hold", "off": True, "expected_at": "2026-11-24T10:00:00+08:00", "_meta": {"ntfy_time": 100}}], LOG, started=200.0)
    check("boot audit & phone wake/backlog/hold_exempt",
          (r_e1, r_e2, r_e3, r_p0, r_cor, woke, rcpts, notif, pushed, len(kept),
           notify.is_hold_exempt(texts.ALARM_HOLD_EXPIRED), notify.is_hold_exempt(texts.cant_enter("MaaEnd")), notify.is_hold_exempt(texts.ROUND_INCOMPLETE)),
          (([texts.ALARM_EARLY_SHUTDOWN], None), ([], None), [texts.ALARM_EARLY_SHUTDOWN], (True, True, True, None, [], True),
           (None, None, [texts.ALARM_EARLY_SHUTDOWN]), [1], [], [], [], 1, True, True, False))


def _part_atomic_write():
    """State files are written only through config.atomic_write_* (fsync + replace), never in place."""
    cfg = (RELAY / "ark_relay" / "core" / "config.py").read_text(encoding="utf-8")
    body = cfg[cfg.index("def atomic_write_bytes"):] if "def atomic_write_bytes" in cfg else ""
    body = body[:body.index("\ndef ", 1)] if "\ndef " in body[1:] else body
    offenders = []
    for p in sorted(p for p in (RELAY / "ark_relay").rglob("*.py") if "okww_files" not in p.parts) + [RELAY / "app_main.py", RELAY / "boot_stages.py"]:
        if p.name == "config.py": continue
        src = p.read_text(encoding="utf-8")
        for m in re.finditer(r'^\s*(\w+)\s*=\s*.*with_suffix\([^\n]*\.tmp', src, re.M):
            if re.search(rf"\b(os\.replace\(\s*{m.group(1)}|{m.group(1)}\.replace\()", src[m.end():m.end() + 600]):
                offenders.append(f"{p.name}:{src[:m.start()].count(chr(10)) + 1}")
    DIRECT = re.compile(r"\.write_text\(|\.write_bytes\(|\bopen\([^)\n]*[\"'](?:w|wb|w\+|wb\+|x|xb)[\"']")
    ATOMIC = re.compile(r"atomic_write_(text|bytes)\(")
    src_of = lambda nm: (RELAY / nm).read_text(encoding="utf-8")
    direct = lambda nm: [f"{nm}:{src_of(nm)[:m.start()].count(chr(10)) + 1}" for m in DIRECT.finditer(src_of(nm))]
    check("atomic_write_* static gate",
          ("def atomic_write_bytes" in cfg and "os.fsync" in body and "os.replace" in body, offenders,
           [bool(ATOMIC.search(src_of(f"ark_relay/{n}"))) for n in ("features/annihilation.py", "features/weeklyboss.py", "features/preupdate.py", "core/desktop.py")],
           [(direct(f"ark_relay/features/{n}.py"), bool(ATOMIC.search(src_of(f"ark_relay/features/{n}.py")))) for n in ("collect_retry", "report", "phone", "errwatch", "evidence", "banners")],
           direct("boot_stages.py")),
          (True, [], [True] * 4, [([], True)] * 6, []))


def _part_manual_shutdown_after():
    """手机「补跑一趟，跑完自动关机」：跑中等待、失败留机、干净跑完软关机并清标记、点下次不关机精准撤回不误伤下班。"""
    from ark_relay.core import config, engine, ledger, notify
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features import commands, modes, shutdown

    sd, am = tmpdir(), tmpdir()
    at = lambda h, m: datetime(2026, 12, 6, h, m, tzinfo=SERVER_TZ)
    cfg = config.Config(state_dir=sd, automas_dir=am, shutdown_after_run=True,
                        shutdown_min_uptime=0, report_before_shutdown=False)
    st = ledger.State(sd)
    eng = engine.Engine(cfg, SimpleNamespace(fetch=lambda seen: []), st, notify.Notifier(cfg))
    eng._started_at = at(21, 20)
    eng._boot_time = lambda now=None: at(21, 20)
    eng._scripts_running = lambda: False
    eng._handled_any = True
    powered = []
    eng._power_off = lambda: (powered.append(1), True)[1]

    # 默认不设 manual_shutdown_after：晚班跳过后手动跑完仍保持不关机（not-shift）
    v_default = shutdown.decide(eng, at(22, 40))

    # 手机下发「补跑晚班，跑完自动关机」
    modes.arm_manual_shutdown(sd, "晚班", kinds=["MAA"], now=at(22, 30), boot=at(21, 20))
    v_waiting = shutdown.decide(eng, at(22, 35))

    # 补跑失败（ok=False）-> 仍由 shift-failed 拦截，绝不关机
    lf = sd / "ledger-2026-12-06.jsonl"
    row_fail = {"run_id": "m-fail", "script": "MAA", "ok": False, "failed_tasks": ["开始唤醒"],
                "started": at(22, 31).isoformat(), "finished": at(22, 36).isoformat()}
    lf.write_text(json.dumps(row_fail, ensure_ascii=False) + "\n", encoding="utf-8")
    v_failed = shutdown.decide(eng, at(22, 37))

    # 补跑成功：日报未发先等日报，日报发完后 decide 放行 go，execute_tick 发出关机并清掉标记
    row_ok = {"run_id": "m-ok", "script": "MAA", "ok": True,
              "started": at(22, 38).isoformat(), "finished": at(22, 45).isoformat()}
    lf.write_text(json.dumps(row_fail, ensure_ascii=False) + "\n" + json.dumps(row_ok, ensure_ascii=False) + "\n", encoding="utf-8")
    st.mark_report_sent("2026-12-06")
    v_go = shutdown.decide(eng, at(22, 46))
    why_go = shutdown._poweroff_why(eng, at(22, 46))["why"]
    ok_po = shutdown.execute_tick(eng, at(22, 46))
    cleared_after_po = modes.manual_shutdown_active(sd, at(22, 47), booted=at(21, 20)) is None

    # 再次约定补跑完关机（不在倒计时中），随后点「下次跑完不关机」-> 只撤回本次补跑关机，不误埋 skip_next_shutdown
    with shutdown._SHUTDOWN_COND:
        shutdown._clear_issued(eng)
    modes.arm_manual_shutdown(sd, "晚班", kinds=["MAA"], now=at(22, 50), boot=at(21, 20))
    ok_cancel, msg_cancel = commands.apply_for_cfg(cfg, {"action": "skip_shutdown", "confirmed": True})
    cleared_after_cancel = modes.manual_shutdown_active(sd, at(22, 51), booted=at(21, 20)) is None
    skip_armed_after_cancel = modes.skip_armed(sd)

    check("manual_shutdown_after 完整闭环",
          (v_default.go, v_default.code, v_waiting.go, v_waiting.code, "手动补跑" in v_waiting.reason,
           v_failed.go, v_failed.code, v_go.go, v_go.code, "手动补跑" in why_go,
           ok_po, len(powered), cleared_after_po, ok_cancel, "补跑完自动关机" in msg_cancel,
           cleared_after_cancel, skip_armed_after_cancel),
          (False, "not-shift", False, "shift-running", True,
           False, "shift-failed", True, "go", True,
           True, 1, True, True, True,
           True, False))


def _part_causes_and_ledger_outcome():
    """One cause table (core.causes) for shutdown, make-up and the daily report; every ledger line
    carries `outcome`, written with the line and on every mark, filled in on read for old lines."""
    from ark_relay.core import causes, ledger
    from ark_relay.core.ledger import State
    from ark_relay.core.config import RunRecord, SERVER_TZ
    from ark_relay.features import makeup, shutdown
    sd = tmpdir("causes-"); st = State(sd); t0 = datetime(2026, 12, 8, 9, 0, tzinfo=SERVER_TZ)
    rec = lambda rid, ok, raw=None, failed=(): RunRecord(rid, "MaaEnd", "u", t0, t0 + timedelta(minutes=5), ok, list(failed), raw=dict(raw or {}))
    st.append_ledger(rec("a", True)); st.append_ledger(rec("b", False, failed=["自动采集"])); st.append_ledger(rec("c", True))
    st.mark_raw("2026-12-08", "b", "maaend_unreachable", True); st.mark_incomplete("2026-12-08", "c", "· 基质刷取：没刷")
    old = {"run_id": "d", "script": "MAA", "user": "u", "started": t0.isoformat(), "finished": t0.isoformat(), "ok": False,
           "failed_tasks": ["开始唤醒"], "raw": {"manual_stop": "停一切", "maintenance": "维护"}}
    with st.ledger_path("2026-12-08").open("a", encoding="utf-8") as f:
        f.write(json.dumps(old, ensure_ascii=False) + "\n")
    got = {e["run_id"]: e["outcome"] for e in st.read_ledger("2026-12-08")}
    on_disk = [json.loads(ln).get("outcome", {}).get("state") for ln in st.ledger_path("2026-12-08").read_text(encoding="utf-8").splitlines()]
    held = lambda raw: makeup.eligible(SimpleNamespace(script="MAA", started=t0, raw=raw), t0)
    check("cause table & ledger outcome (written, re-marked, old lines filled on read); make-up and report read the same table",
          (got, on_disk, [held(r) for r in ({}, {"maa_sanity_short": {"have": 5, "cost": 18}}, {"maaend_agreement_at": "x"}, {"relogin": 1})],
           ledger.episode_kinds([{"run_id": k, "script": "MAA", "user": "u", "started": t0.isoformat(), "ok": False, "raw": {f: 1}}
                                 for k, f in (("m", "okww_unreachable"), ("n", "maa_sanity_short"), ("h", "hand_started"))]),
           [k for k, r in causes.CAUSES.items() if r.shutdown_waits]),
          ({"a": {"state": "done", "why": ""}, "b": {"state": "blocked", "why": "终末地进不了游戏（客户端待更新）", "cause": "maaend_unreachable"},
            "c": {"state": "unfixed", "why": "没干完：· 基质刷取：没刷"}, "d": {"state": "blocked", "why": "有人按了停", "cause": "manual_stop"}},
           ["done", "blocked", "unfixed", None], [True, False, False, True], {"m": "maintenance", "n": "nosanity"},
           ["hand_started", "maaend_agreement_at"]))

    # 回归 2026-12-10 (#248): Attempt 1 已刷 19 次 1-7，Attempt 2 重试前若已被旧版记成 incomplete=[fight]，
    # 关机闸门 _shift_unfixed 必须认出同班已刷过理智，不再卡死留机 7 小时；反之若 Attempt 1 确实没刷则继续拦截。
    due = datetime(2026, 12, 10, 9, 0, tzinfo=SERVER_TZ)
    shift_m = [{"name": "早班", "due": due, "kinds": ["MAA"]}]
    inc_fight = {"who": "MAA", "checks": [
        {"label": "每一项都做到了结尾", "ok": True, "detail": "", "kind": "", "key": "", "data": {}},
        {"label": "理智作战实际刷了关", "ok": False, "detail": "消耗 0 理智", "kind": "", "key": "fight", "data": {"state": "not_fought"}},
    ]}
    e1_fought = {"run_id": "r1", "script": "MAA", "user": "u", "started": due.isoformat(),
                 "finished": (due + timedelta(minutes=14)).isoformat(), "ok": False,
                 "raw": {"fight_count": 19, "sanity_spent": 114, "stages": ["1-7"]}}
    e1_none = {"run_id": "r1b", "script": "MAA", "user": "u", "started": due.isoformat(),
               "finished": (due + timedelta(minutes=14)).isoformat(), "ok": False,
               "raw": {"fight_count": 0}}
    e2_retry = {"run_id": "r2", "script": "MAA", "user": "u", "started": (due + timedelta(minutes=15)).isoformat(),
                "finished": (due + timedelta(minutes=26)).isoformat(), "ok": True,
                "incomplete": inc_fight, "raw": {"fight_count": 0}}
    check("同班前次 MAA 已刷理智时，重试行的旧 incomplete=[fight] 不再阻断 D-1010 关机",
          (shutdown._shift_unfixed(shift_m, [e1_fought, e2_retry]),
           bool(shutdown._shift_unfixed(shift_m, [e1_none, e2_retry]))),
          ([], True))

    # 回归 2026-12-10（消除 shift-failed 静默空转盲区）：
    # 1) 故障留机锁开着时 shift-failed 仅记 INFO（不重复报警）；
    # 2) 留机锁解除后若仍被同原因 shift-failed 阻断，立刻记 no_hold WARNING（推群唤醒 AI 且不反手重锁）；
    # 3) 同原因后续 tick 只报 1 次不刷屏。
    from ark_relay.features import errwatch, modes
    _, _, sd_u = _relay_env(_shifts(_S123), **_NO_PUSH)
    t_u = lambda h, m, s=0: datetime(2026, 12, 10, h, m, s, tzinfo=SERVER_TZ)
    _ledger(sd_u, "2026-12-10", [
        _rec("2026-12-10/arknights/MAA-1", "MAA", "u", t_u(9, 1), t_u(9, 10), True, []),
        _rec("2026-12-10/wuwa/OK-WW-1", "OK-WW", "u", t_u(9, 11), t_u(9, 25), False, ["OK-WW 运行超时"]),
        _rec("2026-12-10/endfield/MaaEnd-1", "MaaEnd", "u", t_u(9, 26), t_u(9, 30), True, []),
    ])
    e_u = _engine(_Quiet(False))
    e_u._handled_any, e_u._started_at, e_u._boot_time = True, t_u(8, 45), lambda n: t_u(8, 45)
    e_u.state.report_sent = lambda d: True
    modes.set_alarm_hold(sd_u, "OK-WW 运行超时", now=t_u(9, 25), boot_at=t_u(8, 45).isoformat())
    recs = []
    pushed, noted = [], []
    class _GroupSink:
        def send(self, title, body="", **kw):
            pushed.append((title, body, kw.get("alert"), (kw.get("kind") or {}).get("hold")))
            return []
        def note_alarm(self, title):
            noted.append(title)
    class _Cap(logging.Handler):
        def emit(self, r):
            if "不关机" in r.getMessage():
                recs.append((r.levelname, r.getMessage(), bool(getattr(r, errwatch.NO_HOLD, False))))
    cap = _Cap()
    ew = errwatch.ErrorKindAlert(_GroupSink(), state_dir=sd_u, pace=0.0, retry=(0.01,))
    lv_prev = shutdown.log.level
    shutdown.log.setLevel(logging.INFO)
    shutdown.log.addHandler(cap)
    shutdown.log.addHandler(ew)
    try:
        v_code = shutdown.decide(e_u, t_u(9, 32)).code
        # 阶段 1：留机锁有效 → 只打 INFO，不推群
        shutdown.execute_tick(e_u, t_u(9, 32))
        n_held = list(recs)
        # 阶段 2：人工/AI 解锁后同原因仍被 shift-failed 阻断 → 立刻打 no_hold WARNING，推群唤醒 AI 且不重新上锁
        modes.clear_alarm_hold(sd_u, now=t_u(9, 35))
        shutdown.execute_tick(e_u, t_u(9, 36))
        # 阶段 3：同原因下一 tick 去重，不重复告警
        shutdown.execute_tick(e_u, t_u(9, 37))
        ew.drain(2.0)
        ew.close()
    finally:
        shutdown.log.removeHandler(ew)
        shutdown.log.removeHandler(cap)
        shutdown.log.setLevel(lv_prev)
    check("shift-failed 有留机锁记 INFO、解锁后立即打 no_hold WARNING 推群唤醒 AI 且去重不重锁",
          (v_code, len(n_held), n_held[0][0] if n_held else "",
           len(recs), recs[-1][0] if recs else "", recs[-1][2] if recs else False,
           "无故障留机锁" in (recs[-1][1] if recs else ""),
           len(pushed), pushed[0][2] if pushed else None, pushed[0][3] if pushed else None,
           noted, modes.alarm_hold_info(sd_u, now=t_u(9, 38))),
          ("shift-failed", 1, "INFO", 2, "WARNING", True, True, 1, True, False, [], None))

    # _plain_wait_reason 确保含英文日志词条的 shift-failed 告警不会塌缩成「程序发生运行异常」
    from ark_relay.core import texts as _texts
    mixed_why = "这一班有游戏任务没跑完、还没修好：鸣潮（没干完：OK-WW 这一轮有 1 项没干成：日志里没有「Daily Task Completed」）"
    plain_why = shutdown._plain_wait_reason(mixed_why)
    warn_msg = f"不关机（无故障留机锁但被未修失败项阻断，请排查防空转）：{plain_why}"
    check("_plain_wait_reason 收口为纯中文且 errwatch 不塌缩为运行异常",
          ("鸣潮" in plain_why, bool(_texts._pure_zh(warn_msg)), "程序发生运行异常" in _texts._said(warn_msg)),
          (True, True, False))

    # recheck_incomplete_entries：热更新后复核今日账本，新版规则已全过则清除旧 incomplete，真失败则保留
    import types
    from ark_relay.features import handle as _handle
    hdir = Path(tmpdir()) / "hist"
    amdir = Path(tmpdir()) / "am"
    cfg_dir = amdir / "data" / "wuwa" / "Default" / "ConfigFile"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "DailyTask.json").write_text('{"Auto Farm all Nightmare Nest": false}', encoding="utf-8")
    (hdir / "2026-12-20" / "rec-pass").mkdir(parents=True, exist_ok=True)
    (hdir / "2026-12-20" / "rec-pass" / "0.log").write_text(
        "2026-12-20 09:25:00,000 INFO TaskExecutor TacetTask:enter combat\n"
        "2026-12-20 09:25:59,000 INFO TaskExecutor DailyTask:活跃奖励：活跃度 120\n"
        "2026-12-20 09:25:59,000 INFO TaskExecutor DailyTask:活跃奖励：领完核对通过\n"
        "2026-12-20 09:32:29,000 INFO TaskExecutor DailyTask:战令：页面打开了，点了领取（等级 1000/1000）\n"
        "2026-12-20 09:32:32,000 WARNING TaskExecutor DailyTask:Daily tasks finished. Battle Pass rewards skipped because the page was not detected.\n",
        encoding="utf-8",
    )
    (hdir / "2026-12-20" / "rec-fail").mkdir(parents=True, exist_ok=True)
    (hdir / "2026-12-20" / "rec-fail" / "0.log").write_text(
        "2026-12-20 09:25:00,000 INFO TaskExecutor TacetTask:enter combat\n",
        encoding="utf-8",
    )
    sd_rc = Path(tmpdir()) / "st_rc"
    st_rc = State(sd_rc)
    e_rc = types.SimpleNamespace(
        cfg=types.SimpleNamespace(history_dir=hdir, automas_dir=amdir, maa_dir=None, maaend_dir=None, state_dir=sd_rc),
        state=st_rc,
    )
    rows_rc = [
        json.dumps({
            "run_id": rid, "script": "OK-WW", "user": "wuwa",
            "started": "2026-12-20T09:20:00+08:00", "finished": "2026-12-20T09:32:32+08:00",
            "ok": True, "failed_tasks": [], "duration_known": True,
            "raw": {"automas_record_id": aid}, "incomplete": "旧版误报",
        }, ensure_ascii=False)
        for rid, aid in (("2026-12-20/wuwa/OK-WW-05-19-11", "rec-pass"), ("2026-12-20/wuwa/OK-WW-05-30-00", "rec-fail"))
    ]
    st_rc.ledger_path("2026-12-20").write_text("\n".join(rows_rc) + "\n", encoding="utf-8")
    n_cleared = _handle.recheck_incomplete_entries(e_rc, datetime(2026, 12, 20, 9, 59, tzinfo=SERVER_TZ))
    after_rc = {row["run_id"]: row["outcome"]["state"] for row in st_rc.read_ledger("2026-12-20")}
    check("recheck_incomplete_entries 仅清除新版已过项、保留真未完成项",
          (n_cleared, after_rc["2026-12-20/wuwa/OK-WW-05-19-11"], after_rc["2026-12-20/wuwa/OK-WW-05-30-00"]),
          (1, "done", "unfixed"))

    from ark_relay.core.engine import Engine
    from ark_relay.features import gameupdate
    with mock.patch.object(_handle, "recheck_incomplete_entries", side_effect=[OSError("locked"), 0]) as read:
        try:
            Engine._recheck_incomplete(e_rc)
        except OSError:
            pass
        Engine._recheck_incomplete(e_rc)
        Engine._recheck_incomplete(e_rc)
        check("账本首读失败，下一次引擎事件复核成功后才停止", read.call_count, 2)

    stub = hdir / "2026-12-20" / "stub"
    stub.mkdir()
    (stub / "0.log").write_text(_handle.MAAEND_NOTHING_TO_RUN_LOG, encoding="utf-8")
    source = json.loads(rows_rc[0])
    old = _handle.outcome.verdict([_handle.outcome.Check("残象聚落", False)], "OK-WW")
    battle = _handle.outcome.verdict([_handle.outcome.Check(_handle.texts.OKWW_BATTLE_PASS_LABEL, False)], "OK-WW")
    _ledger(sd_rc, "2026-12-20", [
        dict(source, run_id="2026-12-20/bad", raw=["bad"]),
        dict(source, run_id="2026-12-20/stub", script="MaaEnd", raw={"automas_record_id": "stub"}),
        dict(source, run_id="2026-12-20/nest", incomplete=old),
        dict(source, run_id="2026-12-20/pass", incomplete=battle),
    ])
    at = datetime(2026, 12, 20, 9, 59, tzinfo=SERVER_TZ)
    cleared = _handle.recheck_incomplete_entries(e_rc, at)
    check("坏行、收尾存根、已关巢穴的旧失败保留，仅清战令实证成功项",
          (cleared, [bool(r.get("incomplete")) for r in st_rc.read_ledger("2026-12-20")]), (1, [True, True, True, False]))
    check("复核期间旧失败已换成新失败时不清账",
          st_rc.mark_incomplete("2026-12-20", "2026-12-20/nest", "", expected=battle), False)
    r = SimpleNamespace(script="MaaEnd", ok=False, raw={"maaend_unreachable_shape": True},
                        failed_tasks=["游戏启动失败"], started=at, run_id="launch")
    with (mock.patch.object(_handle.efstatus, "update_hint", return_value=""),
          mock.patch.object(gameupdate, "in_maintenance", return_value=""),
          mock.patch.object(gameupdate, "endfield_paths", return_value=(None, None)),
          mock.patch.object(gameupdate, "endfield_launcher_needs_update", return_value=(True, "1", "2"))):
        _handle._confirm_unreachable(e_rc, r)
    check("秒败特征和启动失败同时出现时仍查启动器版本", r.raw.get("maaend_unreachable"), True)

    # #282: MAA 旧 incomplete 卡在「能读到 MAA 自己的日志」，修完轮转后复核应清除；真失败仍保留
    maa_root = Path(tmpdir()) / "maa_rc"
    (maa_root / "debug").mkdir(parents=True)
    (maa_root / "debug" / "asst.bak.log").write_text(
        '[2026-12-21 09:00:59.000][INF][Px1][Tx1] TaskChainStart {"taskchain":"Fight"}\n'
        '[2026-12-21 09:03:40.000][INF][Px1][Tx1] TaskChainCompleted {"taskchain":"Fight"}\n',
        encoding="utf-8",
    )
    (maa_root / "debug" / "asst.log").write_text(
        "[2026-12-21 09:13:31.000][INF][Px1][Tx1] rotated\n",
        encoding="utf-8",
    )
    sd_m = Path(tmpdir()) / "st_m"
    st_m = State(sd_m)
    e_m = types.SimpleNamespace(
        cfg=types.SimpleNamespace(history_dir=hdir, automas_dir=None, maa_dir=maa_root, maaend_dir=None, state_dir=sd_m),
        state=st_m,
    )
    old_nolog = _handle.outcome.verdict([_handle.outcome.Check("能读到 MAA 自己的日志", False, "missing")], "MAA")
    _ledger(sd_m, "2026-12-21", [
        {"run_id": "2026-12-21/arknights/MAA-05-00-48", "script": "MAA", "user": "arknights",
         "started": "2026-12-21T09:00:52+08:00", "finished": "2026-12-21T09:03:42+08:00",
         "ok": True, "failed_tasks": [], "duration_known": True,
         "raw": {"annihilation": True, "annihilation_done": True}, "incomplete": old_nolog},
        {"run_id": "2026-12-21/arknights/MAA-05-10-00", "script": "MAA", "user": "arknights",
         "started": "2026-12-21T09:10:00+08:00", "finished": "2026-12-21T09:12:00+08:00",
         "ok": True, "failed_tasks": [], "duration_known": True,
         "raw": {"annihilation": True}, "incomplete": old_nolog},
    ])
    c_m = _handle.recheck_incomplete_entries(e_m, datetime(2026, 12, 21, 12, 31, tzinfo=SERVER_TZ))
    rows_m = {x["run_id"]: (bool(x.get("incomplete")), x["outcome"]["state"]) for x in st_m.read_ledger("2026-12-21")}
    check("#282 MAA 缺日志旧 incomplete 复核补读轮转后清除、真缺日志仍保留",
          (c_m, rows_m["2026-12-21/arknights/MAA-05-00-48"], rows_m["2026-12-21/arknights/MAA-05-10-00"]),
          (1, (False, "done"), (True, "unfixed")))


if __name__ == "__main__":
    sys.exit(run_parts([_part_shutdown_gates_and_modes, _part_shift_rounds_and_unfixed, _part_test_windows_and_fixtures,
                        _part_held_updates_makeup_and_farm, _part_shutdown_whitelist_and_overdue, _part_notice_1075_poweroff_and_guards,
                        _part_skip_queues_receipts_and_wording, _part_statestore_core_and_concurrency, _part_statestore_locks_and_unread,
                        _part_alarm_hold_root_cure, _part_atomic_write, _part_manual_shutdown_after, _part_causes_and_ledger_outcome]))
