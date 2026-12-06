"""Post-shift power-off, skip-next-shutdown mark, farm waits, and persistent StateStore."""
from __future__ import annotations

# ruff: noqa: PLC0415
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _parts import (
    check, fails, fx_dir, mas_queue, mas_script, require, run_parts, tmpdir, write_mas_yaml,
)

_SHARED = (check, fails, fx_dir, mas_queue, mas_script, require, tmpdir, write_mas_yaml)
# relay/ first for every part (run_parts restores sys.path after each one)
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
_NO_PUSH = dict(WECOM_CORPID="", WECOM_SECRET="", WECOM_BOT_URL="", ARK_PHONE_TOPIC="")
_TWO_SHIFTS = (("m", "早班", "09:00"), ("e", "晚班", "21:30"))
_S123 = [(i, {"ScriptId": i}) for i in ("s1", "s2", "s3")]


def _three_scripts():
    return [mas_script("s1", "MaaConfig", {"Info": {"Name": "s1", "Path": "D:\\MAA"}}),
            mas_script("s2", "OkwwConfig", {"Info": {"Name": "s2", "Path": "D:\\ark\\okww"}}),
            mas_script("s3", "MaaEndConfig", {"Info": {"Name": "s3", "Path": "D:\\MaaEnd"}})]


def _shifts(items, times=_TWO_SHIFTS):
    """早班/晚班-style queues; `items` is one item list for all, or {queue uid: items}."""
    return [mas_queue(uid, {"Name": name, "TimeEnabled": True, "AfterAccomplish": "NoAction"},
                      times=[("t", {"Enabled": True, "Time": t})],
                      items=items[uid] if isinstance(items, dict) else items)
            for uid, name, t in times]


def _relay_env(queues, scripts=None, shutdown=True, **env):
    """A fresh AUTO-MAS / state / history set and the relay's env pointing at it."""
    TMP = tmpdir()
    AUTOMAS, STATE = TMP / "AUTO-MAS", TMP / "state"
    STATE.mkdir()
    (TMP / "history").mkdir()
    write_mas_yaml(AUTOMAS, queues=queues, scripts=_three_scripts() if scripts is None else scripts)
    os.environ.update(ARK_HISTORY_DIR=str(TMP / "history"), ARK_AUTOMAS_DIR=str(AUTOMAS),
                      ARK_STATE_DIR=str(STATE), SERVERCHAN_KEY="", **env)
    if shutdown:
        os.environ.update(ARK_SHUTDOWN_AFTER_RUN="1", ARK_SHUTDOWN_MIN_UPTIME="600")
    return TMP, AUTOMAS, STATE


def _engine(notifier):
    """An Engine on the env's Config with no game running."""
    from ark_relay.core import engine as eng
    from ark_relay.core.config import Config
    from ark_relay.core.ledger import State
    cfg = Config()
    e = eng.Engine(cfg, source=None, state=State(cfg.state_dir), notifier=notifier)
    e._scripts_running = lambda: False
    return e


def _rec(rid, script, user, a, b, ok=True, failed=(), **more):
    return {"run_id": rid, "script": script, "user": user, "started": a.isoformat(),
            "finished": b.isoformat(), "ok": ok, "failed_tasks": list(failed), **more}


def _ledger(state, day, rows):
    """Write one day's ledger (jsonl, the real format)."""
    (state / f"ledger-{day}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows),
                                               encoding="utf-8")


class _Quiet:
    """A notifier that sends nothing; `ret` is what send() answers."""
    def __init__(self, ret=None):
        self.ret = [] if ret is None else ret

    def send(self, title, body="", **kw):
        return self.ret


class _LedgerEng:
    """The engine as the shutdown decision sees it at `now`: only records landed by then."""
    _gu_rerun_at = None

    def __init__(self, d, now):
        self.d, self.now = d, now
        self.cfg = SimpleNamespace(state_dir=d, automas_dir=None)
        self.state = SimpleNamespace(read_ledger=self.read_ledger)

    def read_ledger(self, day):
        from datetime import datetime
        p = self.d / f"ledger-{day}.jsonl"
        rows = [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()] \
            if p.is_file() else []
        return [e for e in rows if datetime.fromisoformat(e.get("finished") or e["started"]) <= self.now]

    def _round_is_manual(self, group):
        from ark_relay.features import shutdown
        return shutdown._round_is_manual(self, group)


def _fixture_verdicts():
    """(manual, key) at a 2026 moment over a state folder, on the 09:00 / 21:30 schedule."""
    from datetime import datetime

    from ark_relay.core import plan
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features import shutdown
    plan.schedule = lambda _d: [{"name": "早班", "times": ["09:00"], "items": ["s1"]},
                                {"name": "晚班", "times": ["21:30"], "items": ["s1"]}]

    def at(s):
        return datetime.fromisoformat(f"2026-{s}").replace(tzinfo=SERVER_TZ)

    def manual(d, when):
        eng = _LedgerEng(d, at(when))
        return shutdown._last_round_manual(eng, eng.now, shutdown._recent_entries(eng, eng.now))

    def key(d, when):
        eng = _LedgerEng(d, at(when))
        return shutdown._shutdown_key(eng, eng.now)
    return manual, key


def _without_unfixed_gate(shutdown):
    """Turn the unfixed-shift gate off for a part testing other gates on real days whose last
    record failed (that gate has its own part). Returns the real one."""
    real = getattr(shutdown._shift_unfixed, "real", shutdown._shift_unfixed)

    def off(shift, entries, off_shift=frozenset()):
        return []
    off.real = real
    shutdown._shift_unfixed = off
    return real


def _restore_unfixed_after(fn):
    """Ensure a part that swaps shutdown._shift_unfixed always restores it, even on failure."""
    def wrapped():
        from ark_relay.features import shutdown
        real = getattr(shutdown._shift_unfixed, "real", shutdown._shift_unfixed)
        try:
            return fn()
        finally:
            shutdown._shift_unfixed = real
    wrapped.__name__ = fn.__name__
    wrapped.__doc__ = fn.__doc__
    return wrapped


def _part_shutdown_main():
    """Exercise the shutdown gate against a fake AUTO-MAS + ledger."""
    import subprocess
    from datetime import datetime, timedelta

    _, _, STATE = _relay_env(
        [mas_queue("q1", {"Name": "Evening-MAA", "TimeEnabled": True, "AfterAccomplish": "NoAction"},
                   times=[("t1", {"Enabled": True, "Time": "21:30"})], items=[("i1", {"ScriptId": "s1"})])],
        [mas_script("s1", "MaaConfig", {"Info": {"Name": "arknights", "Path": "D:\\MAA-v5.1.0-win-x64"}},
                    users=[("u1", {"Info": {"Name": "arknights"},
                                   "Stage": {"Stage": "1-7", "MedicineNumb": 0}, "Task": {}})])])

    from ark_relay.core import engine as eng
    from ark_relay.core import plan
    from ark_relay.core.config import SERVER_TZ, Config
    from ark_relay.core.ledger import State
    from ark_relay.core.notify import Notifier
    from ark_relay.core.statestore import StateStore
    from ark_relay.features import errwatch, modes
    from ark_relay.features import shutdown as sd
    from ark_relay.features.commands import ALLOWED, apply_command

    cfg = Config()
    print("queues seen by plan:", [q["name"] for q in plan.schedule(cfg.automas_dir)])
    E = eng.Engine(cfg, source=None, state=State(cfg.state_dir), notifier=Notifier(cfg))
    E._scripts_running = lambda: False           # no games on this Mac
    BOOT = [None]                                # GetTickCount64 is Windows-only
    E._boot_time = lambda now: BOOT[0]
    E.state.report_sent = lambda d: True          # the report gate is not what is tested here

    def day_at(d, hh, mm):
        return datetime(2026, 8, d, hh, mm, tzinfo=SERVER_TZ)

    def at(hh, mm):
        return day_at(21, hh, mm)

    def ledgers(by_day):
        """{day of August: rows}; every other day this test touches is emptied."""
        for d in (20, 21, 22):
            _ledger(STATE, f"2026-08-{d:02}", by_day.get(d, []))

    def ledger(*rows):
        ledgers({21: rows})

    def verdict(now):
        return sd.decide(E, now).code

    run = {"script": "MAA", "started": at(21, 31).isoformat(),
           "finished": at(22, 15).isoformat(), "ok": True, "run_id": "x"}
    run_y, run_z = dict(run, run_id="y"), dict(run, run_id="z")

    for label, rows, handled, started, boot, now, want in (
            ("shift done at 22:25", [run], True, at(21, 20), at(21, 20), at(22, 25), "go"),
            ("restarted after the shift -> not-shift", [run], False, at(22, 20), at(21, 20), at(22, 35), "not-shift"),
            ("booted after the queue -> not-shift", [run], True, at(21, 20), at(22, 20), at(22, 35), "not-shift"),
            ("boot time unknown -> not-shift", [run], True, at(21, 20), None, at(22, 35), "not-shift"),
            ("21:25, the 21:30 queue still ahead -> shift-ahead", [], True, at(21, 20), at(21, 20), at(21, 25),
             "shift-ahead"),
            ("08:50, nothing due at all -> not-shift", [], True, at(21, 20), at(8, 40), at(8, 50), "not-shift"),
            ("long shift: finished 23:50, judged 23:55 -> go", [dict(run, finished=at(23, 50).isoformat())],
             True, at(21, 20), at(21, 20), at(23, 55), "go")):
        ledger(*rows)
        E._handled_any, E._started_at, BOOT[0] = handled, started, boot
        check(label, verdict(now), want)
        if label.startswith("21:25"):
            check("due at 21:30, no records yet -> 21:40 is not go", verdict(at(21, 40)) == "go", False)

    calls = []
    RC = {"/a": 0}

    def fake_run(args, *a, **k):          # like subprocess.run: a finished process (_power_off reads it)
        calls.append(list(args))
        return subprocess.CompletedProcess(args, RC["/a"] if list(args)[:2] == ["shutdown", "/a"] else 0, b"", b"")
    eng.subprocess = SimpleNamespace(run=fake_run, CompletedProcess=subprocess.CompletedProcess)
    ledger(run)
    E._handled_any, E._started_at, BOOT[0] = True, at(21, 20), at(21, 20)
    E._last_round_manual = lambda now, entries: False
    E._unfinished_queues = lambda now, entries: []
    store = StateStore(STATE)                    # every switch lives in state.db's modes section

    def dbg(t=None):
        if t is None:
            store.pop("modes", "debug_until")
        else:
            store.set("modes", "debug_until", f"{t:%Y-%m-%d %H:%M}")

    def clear(*keys):
        for k in ("shutdown_skipped", *keys):
            store.pop("modes", k)

    def go(now):
        """A fresh power-off round at `now`; `calls` then holds what it ran."""
        E._shutdown_issued = False
        calls.clear()
        return E._maybe_shutdown(now)

    def power_offs():
        return [c for c in calls if c[:2] == ["shutdown", "/s"]]

    clear()
    dbg(at(23, 0) + timedelta(hours=1))
    check("调试模式生效中：不关机、没发关机命令", (go(at(23, 0)), len(calls)), (False, 0))
    check("并且把这一次机会记下来了（标明是调试模式记的）", store.get("modes", "shutdown_skipped"), "2026-08-21:1|debug")
    dbg(at(23, 30) - timedelta(hours=1))
    check("调试模式到期后释放被吞的 |debug 机会并重判关机（R-06），发出关机命令", (go(at(23, 30)), len(calls)), (True, 1))
    check("过期 debug_until 与 |debug 跳过标记均已清理",
          (store.get("modes", "debug_until"), store.get("modes", "shutdown_skipped")), (None, None))
    ledger(run, run_y)                           # the next run: a new power-off opportunity
    check("下一趟队列跑完：照常关机，发出关机命令", (go(at(23, 40)), len(calls)), (True, 1))
    dbg()
    clear()
    ledger(run)
    check("没开过调试模式时，本来就该关机", go(at(23, 0)), True)

    dbg()
    clear()
    ledger(run)
    store.set("modes", "skip_next_shutdown", True)
    check("按下之后：这一次不关机，没有发出关机命令", (go(at(23, 0)), len(calls)), (False, 0))
    check("标记被用掉了（用完即失效）", bool(store.get("modes", "skip_next_shutdown")), False)
    check("同一次机会不会因为标记没了就补关", go(at(23, 10)), False)
    ledger(run, run_y)
    check("下一趟队列跑完：正常关机（不用再按一次才关）", go(at(23, 40)), True)

    dbg(at(23, 0) + timedelta(hours=1))
    clear("skip_next_shutdown")
    ledger(run)
    go(at(23, 0))                                 # debug on: eats this one
    check("先确认标记确实写下了", bool(store.get("modes", "shutdown_skipped")), True)
    modes.set_debug(STATE, off=True)
    check("手动关掉后标记被清掉", bool(store.get("modes", "shutdown_skipped")), False)
    check("于是恢复正常关机", go(at(23, 5)), True)
    clear()
    dbg()

    clear("skip_next_shutdown")
    ledger(run)
    K = E._shutdown_key(at(23, 0))
    modes.set_skip_shutdown(STATE, True)
    check("mark: shift end (occasion K) -> no power-off", go(at(23, 0)), False)
    check("mark: spent, occasion K recorded as skipped", (modes.skip_armed(STATE), modes.shutdown_skipped(STATE)),
          (False, K))
    for hh, mm in ((23, 5), (23, 30), (23, 59)):
        check(f"mark: re-check {hh}:{mm:02} at K, no mark left -> stays on", E._maybe_shutdown(at(hh, mm)), False)
    check("mark: the re-checks issued nothing", len(calls), 0)
    check("mark: the re-checks stop at the 'skipped' gate", verdict(at(23, 30)), "skipped")
    ok, _ = modes.set_skip_shutdown(STATE, False)
    check("mark: pulling back after it was spent changes nothing",
          (ok, modes.skip_armed(STATE), modes.shutdown_skipped(STATE)), (True, False, K))
    modes.set_skip_shutdown(STATE, True)           # armed again while K is already skipped
    check("re-arm at K -> stays on", E._maybe_shutdown(at(23, 40)), False)
    check("re-arm at K: the skipped occasion does not spend it", modes.skip_armed(STATE), True)
    ledger(run, run_y)                              # the next queue run finishes
    K1 = E._shutdown_key(at(23, 45))
    check("re-arm: the next run is a new occasion", K1 != K, True)
    check("re-arm: the next run does not power off either, issued nothing", (go(at(23, 45)), len(calls)), (False, 0))
    check("re-arm: spent there, that occasion skipped", (modes.skip_armed(STATE), modes.shutdown_skipped(STATE)),
          (False, K1))
    ledger(run, run_y, run_z)                       # and the run after that
    check("the run after that powers off as usual, with exactly one command",
          (E._maybe_shutdown(at(23, 50)), len(calls)), (True, 1))
    clear()

    ledger(run)
    modes.set_skip_shutdown(STATE, True)
    check("debug-off: the mark is spent at K", go(at(23, 0)), False)
    modes.set_debug(STATE, 1)
    modes.set_debug(STATE, off=True)
    check("debug-off: the mark's skipped occasion is kept", modes.shutdown_skipped(STATE), K)
    check("debug-off: the next re-check stays on, nothing issued", (E._maybe_shutdown(at(23, 5)), len(calls)), (False, 0))
    E._shutdown_issued = False
    clear()

    check("动作在白名单里", "skip_shutdown" in ALLOWED, True)
    clear("skip_next_shutdown")
    for label, order, want in (("下指令后开关打开", {"action": "skip_shutdown"}, (True, True)),
                               ("再下一条 off 就关掉", {"action": "skip_shutdown", "off": True}, (True, False))):
        check(label, (apply_command(order)[0], modes.skip_armed(STATE)), want)
    check("白名单外的动作照样拒绝", apply_command({"action": "poweroff_now"})[0], False)


    def boom():
        raise RuntimeError("网络不通")
    flag = []
    ledger(run)
    for label, hook, running in (
            ("关机前拉到了「下次跑完不关机」", lambda: apply_command({"action": "skip_shutdown"}), None),
            ("关机前拉到了调试模式", lambda: dbg(at(23, 0) + timedelta(hours=1)), None),
            ("关机前刚派了脚本", lambda: flag.append(1), lambda: bool(flag)),
            ("关机前那一拉抛异常：fail-closed 保守留机", boom, None)):
        clear("skip_next_shutdown", "debug_until")
        E._before_shutdown = hook
        E._scripts_running = running or (lambda: False)
        check(f"{label}：不关、没发关机命令", (go(at(23, 0)), len(calls)), (False, 0))
    E._before_shutdown = None
    E._scripts_running = lambda: False
    clear()

    clear("skip_next_shutdown")
    ledger(run)
    check("countdown: power-off issued", go(at(23, 0)), True)
    check("countdown: errwatch marked stopping", errwatch._stopping.is_set(), True)
    calls.clear()
    check("countdown: order accepted", apply_command({"action": "skip_shutdown"})[0], True)
    check("countdown: shutdown /a was run", ["shutdown", "/a"] in calls, True)
    check("countdown: engine no longer going down", E._shutdown_issued, False)
    check("countdown: no flag left over for tomorrow", modes.skip_armed(STATE), False)
    check("countdown: this opportunity marked skipped",
          store.get("modes", "shutdown_skipped"), E._shutdown_key(at(23, 0)))
    check("countdown: errwatch no longer stopping", errwatch._stopping.is_set(), False)
    calls.clear()
    check("countdown: next 30-second round does not power off again, issued nothing",
          (E._maybe_shutdown(at(23, 1)), power_offs()), (False, []))
    ledger(run, run_y)
    calls.clear()
    check("countdown: next queue round powers off as usual", E._maybe_shutdown(at(23, 40)), True)

    RC["/a"] = 1116
    clear("skip_next_shutdown")
    check("1116: flag stored as before", (apply_command({"action": "skip_shutdown"})[0], modes.skip_armed(STATE)),
          (True, True))
    store.pop("modes", "skip_next_shutdown")
    RC["/a"] = 0
    E._shutdown_issued = False
    calls.clear()
    check("no countdown: flag stored", (apply_command({"action": "skip_shutdown"})[0], modes.skip_armed(STATE)),
          (True, True))
    check("no countdown: shutdown /a not run", ["shutdown", "/a"] in calls, False)
    store.pop("modes", "skip_next_shutdown")

    ledger(run, run_y, run_z)
    clear()
    check("cancel: power-off issued", go(at(23, 50)), True)
    calls.clear()
    ok, _ = apply_command({"action": "skip_shutdown", "off": True})
    check("cancel: shutdown /a not run, still going down", (["shutdown", "/a"] in calls, E._shutdown_issued),
          (False, True))
    RC["/a"] = 5
    ok, _ = apply_command({"action": "skip_shutdown"})
    check("refused: order reported as failed, still going down, no flag stored",
          (ok, E._shutdown_issued, modes.skip_armed(STATE)), (False, True, False))
    E._shutdown_issued = False
    sd._ISSUED[0] = None
    clear()

    RC["/a"] = 0
    store.pop("modes", "skip_next_shutdown")

    def fresh(boot):
        E._shutdown_issued = False
        sd._ISSUED[0] = None
        E._handled_any, E._started_at, BOOT[0] = True, boot, boot
        calls.clear()

    morning = {"script": "MAA", "started": day_at(21, 4, 10).isoformat(),
               "finished": day_at(21, 4, 50).isoformat(), "ok": True, "run_id": "m"}

    # (a) debug on two hours before the evening shift: nothing to skip, nothing recorded.
    clear()
    dbg(day_at(21, 22, 0))
    ledgers({21: [morning]})
    fresh(day_at(21, 14, 0))
    for label, now, want in (("19:30, debug on, no shift since boot", day_at(21, 19, 30), "not-shift"),
                             ("21:00, debug on, the 21:30 shift ahead", day_at(21, 21, 0), "shift-ahead")):
        check(f"(a) {label} -> {want}, stays on", (verdict(now), E._maybe_shutdown(now)), (want, False))
    check("(a) nothing recorded as skipped", modes.shutdown_skipped(STATE), "")
    dbg(day_at(21, 21, 20))                     # debug runs out before the shift
    ledgers({21: [morning, run]})
    check("(a) the evening shift ends -> powers off, one command",
          (E._maybe_shutdown(day_at(21, 22, 25)), len(power_offs())), (True, 1))

    clear()
    dbg(day_at(22, 1, 0))
    ledgers({21: [morning]})
    fresh(day_at(21, 21, 20))
    check("(b) 00:05, debug on, the shift still running -> shift-running, stays on",
          (verdict(day_at(22, 0, 5)), E._maybe_shutdown(day_at(22, 0, 5))), ("shift-running", False))
    check("(b) nothing recorded as skipped", modes.shutdown_skipped(STATE), "")
    dbg(day_at(22, 0, 30))
    ledgers({21: [morning, dict(run, run_id="late", finished=day_at(22, 0, 40).isoformat())]})
    check("(b) key advances when the shift record lands in yesterday's ledger",
          E._shutdown_key(day_at(22, 0, 45)), "2026-08-21:2")
    check("(b) 00:45, the shift ended, debug ran out -> go", verdict(day_at(22, 0, 45)), "go")
    check("(b) 00:45: powers off, one command", (E._maybe_shutdown(day_at(22, 0, 45)), len(power_offs())), (True, 1))

    # (c) debug on right after the shift ends: held while on; once it expires the |debug skip
    # is released and decide() re-evaluates to "go" (R-06).
    clear()
    dbg(day_at(21, 23, 0))
    ledgers({21: [morning, run]})
    fresh(day_at(21, 21, 20))
    K = E._shutdown_key(day_at(21, 22, 25))
    check("(c) 22:25, the shift ended, debug on -> debug, stays on",
          (verdict(day_at(21, 22, 25)), E._maybe_shutdown(day_at(21, 22, 25))), ("debug", False))
    check("(c) this opportunity recorded with |debug", modes.shutdown_skipped_raw(STATE), K + modes.DEBUG_SKIP_TAG)
    dbg(day_at(21, 22, 30))
    check("(c) 22:40, debug ran out -> |debug released, decide re-evaluates to go", verdict(day_at(21, 22, 40)), "go")
    check("(c) 22:40: powers off on expiry re-check, one command",
          (E._maybe_shutdown(day_at(21, 22, 40)), len(power_offs())), (True, 1))
    check("(c) expired debug_until and |debug cleared",
          (store.get("modes", "debug_until"), modes.shutdown_skipped_raw(STATE)), (None, ""))

    # (c') debug on at a shift end whose daily report has not gone out: the report gate holds
    # the machine; debug mode is spent once the report has gone, if still on.
    clear()
    dbg(day_at(21, 23, 0))
    ledgers({21: [morning, run]})
    fresh(day_at(21, 21, 20))
    E.state.report_sent = lambda d: False
    E._report_cutoff = lambda now: day_at(21, 22, 0)
    check("(c') report not out -> report", verdict(day_at(21, 22, 25)), "report")
    E._maybe_shutdown(day_at(21, 22, 25))
    check("(c') nothing recorded while waiting for the report", modes.shutdown_skipped(STATE), "")
    E.state.report_sent = lambda d: True
    del E._report_cutoff
    check("(c') report out, debug still on -> debug", E._maybe_shutdown(day_at(21, 22, 35)), False)
    check("(c') …and recorded", modes.shutdown_skipped(STATE), E._shutdown_key(day_at(21, 22, 35)))

    # (d) the phone's 「下次跑完不关机」 mark armed hours before: spent at the shift end only.
    clear()
    dbg()
    ledgers({21: [morning]})
    fresh(day_at(21, 14, 0))
    modes.set_skip_shutdown(STATE, True)
    check("(d) 19:30: stays on", E._maybe_shutdown(day_at(21, 19, 30)), False)
    check("(d) 21:00 -> shift-ahead", verdict(day_at(21, 21, 0)), "shift-ahead")
    E._maybe_shutdown(day_at(21, 21, 0))
    check("(d) not spent before the shift", (modes.skip_armed(STATE), modes.shutdown_skipped(STATE)), (True, ""))
    ledgers({21: [morning, run]})
    K = E._shutdown_key(day_at(21, 22, 25))
    check("(d) the shift ends: stays on", E._maybe_shutdown(day_at(21, 22, 25)), False)
    check("(d) spent there, that opportunity skipped, no power-off command",
          (modes.skip_armed(STATE), modes.shutdown_skipped(STATE), power_offs()), (False, K, []))
    ledgers({21: [morning, run, run_y]})
    check("(d) the next shift end powers off", E._maybe_shutdown(day_at(21, 23, 40)), True)

    # (e) a mark spent at the evening shift end holds across midnight until the next shift.
    clear()
    ledgers({21: [run]})
    fresh(day_at(21, 21, 20))
    modes.set_skip_shutdown(STATE, True)
    check("(e) the evening shift ends: stays on", E._maybe_shutdown(day_at(21, 22, 25)), False)
    check("(e) 23:59 / 00:00 the next day: still skipped across midnight",
          (verdict(day_at(21, 23, 59)), verdict(day_at(22, 0, 0))), ("skipped", "skipped"))
    check("(e) 00:00 the next day: stays on, no power-off command",
          (E._maybe_shutdown(day_at(22, 0, 0)), len(power_offs())), (False, 0))
    ledgers({21: [run], 22: [{"script": "MAA", "started": day_at(22, 9, 0).isoformat(),
                              "finished": day_at(22, 9, 40).isoformat(), "ok": True, "run_id": "m22"}]})
    check("(e) the next shift finishes: powers off, one command",
          (E._maybe_shutdown(day_at(22, 9, 45)), len(power_offs())), (True, 1))
    E._shutdown_issued = False
    sd._ISSUED[0] = None


@_restore_unfixed_after
def _part_shutdown_after_restart():
    """A relay restarted after the shift does not power the machine off."""
    import logging
    from datetime import datetime

    _, _, STATE = _relay_env(_shifts(_S123), **_NO_PUSH)
    from ark_relay.core.ledger import State
    from ark_relay.features import collect_retry
    from ark_relay.features import evidence as error_evidence
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features import shutdown
    REAL_UNFIXED = _without_unfixed_gate(shutdown)

    def at(hh, mm, ss=0):
        return datetime(2026, 10, 1, hh, mm, ss, tzinfo=SERVER_TZ)

    _ledger(STATE, "2026-10-01", [
        _rec(r, s, "u", a, b, ok is True,
             [] if ok is True else (["OK-WW 运行超时"] if ok == "超时" else ["赠送干员礼物", "装备制造"]))
        for r, s, a, b, ok in (
            ("2026-10-01/arknights/MAA-05-00-01", "MAA", at(9, 0, 50), at(9, 18, 15), True),
            ("2026-10-01/wuwa/OK-WW-05-18-20", "OK-WW", at(9, 18, 37), at(9, 19, 16), "超时"),
            ("2026-10-01/wuwa/OK-WW-07-20-22", "OK-WW", at(11, 20, 35), at(11, 21, 10), "超时"),
            ("2026-10-01/wuwa/OK-WW-09-21-22", "OK-WW", at(13, 21, 35), at(13, 22, 10), "超时"),
            ("2026-10-01/endfield/MaaEnd-11-23-07", "MaaEnd", at(15, 24, 12), at(15, 29, 59), True),
            ("2026-10-01/endfield/MaaEnd-12-10-02", "MaaEnd", at(16, 11, 6), at(16, 11, 6), "失败"),
            ("2026-10-01/endfield/MaaEnd-12-11-12", "MaaEnd", at(16, 12, 15), at(16, 58, 22), True))])

    e = _engine(_Quiet(False))
    e._handled_any = False                 # the process deployed at 17:41 had handled nothing
    e._started_at = at(17, 41, 52)
    BOOT = [at(8, 45, 11)]                 # LastBootUpTime read on the machine
    e._boot_time = lambda now: BOOT[0]
    e.state.report_sent = lambda d: True

    check("17:55, restarted after the shift: not-shift, stays on", shutdown.decide(e, at(17, 55)).code, "not-shift")
    check("the round still reaches back to MAA 09:00 (it was the shift, just not seen landing)",
          [x["script"] for x in shutdown._round_of_newest(e._recent_entries(at(17, 43)))][0], "MAA")


    class Grab(logging.Handler):
        def __init__(self, prefix):
            super().__init__(logging.DEBUG)
            self.prefix, self.got = prefix, []

        def emit(self, record):
            if record.getMessage().startswith(self.prefix):
                self.got.append((record.levelname, record.getMessage(),
                                 sorted(k for k in vars(record) if "recover" in k.lower())))

    grab = Grab("不关机：")
    lg, level = shutdown.log, shutdown.log.level
    lg.setLevel(logging.DEBUG)              # INFO must reach the handler to be told from WARNING
    lg.addHandler(grab)
    e._last_wait_note = ""
    check("a shift that landed unseen -> stays on", shutdown.execute_tick(e, at(17, 55)), False)
    check("...and says so as a WARNING", [lv for lv, m, _ in grab.got if shutdown.LANDING_UNSEEN in m], ["WARNING"])
    shutdown.execute_tick(e, at(17, 56))
    check("once per change, not every tick", len([1 for _, m, _ in grab.got if shutdown.LANDING_UNSEEN in m]), 1)
    BOOT[0] = None
    shutdown.execute_tick(e, at(17, 57))
    check("boot time unreadable -> a WARNING", [lv for lv, m, _ in grab.got if shutdown.BOOT_UNKNOWN in m],
          ["WARNING"])
    BOOT[0] = at(17, 30)                    # booted by hand after the runs: a person's state
    shutdown.execute_tick(e, at(17, 58))
    check("a boot by hand stays INFO", grab.got[-1][0], "INFO")
    lg.removeHandler(grab)
    lg.setLevel(level)
    BOOT[0] = at(8, 45, 11)
    e._last_wait_note = ""

    e._handled_any = True
    shutdown._shift_unfixed = REAL_UNFIXED
    v = shutdown.decide(e, at(17, 55))
    check("with the unfixed-shift gate: this day's OK-WW ended timed out, so it stays on",
          (v.code, v.reason), ("shift-failed", "这一班有游戏任务没跑完、还没修好：鸣潮（OK-WW 运行超时）"))
    _without_unfixed_gate(shutdown)
    check("17:55, records landed in this process -> go", shutdown.decide(e, at(17, 55)).code, "go")

    saved = (error_evidence.upload_daily_logs, collect_retry.maybe_run, e._power_off)
    error_evidence.upload_daily_logs = lambda cfg, **kw: {"errors": ["relay: ConnectionError: COS down"]}
    collect_retry.maybe_run = lambda eng_, now: False
    e._power_off = lambda: False             # stop right after the upload
    up = Grab("关机前证据上传失败")
    shutdown.log.addHandler(up)
    shutdown.execute_tick(e, at(17, 55))
    check("the upload failure is logged once, a WARNING, not marked recovered",
          [(lv, keys) for lv, _, keys in up.got], [("WARNING", [])])
    error_evidence.upload_daily_logs, collect_retry.maybe_run, e._power_off = saved

    for label, boot, handled in (("booted 17:30 -> not-shift", at(17, 30), False),
                                 ("even with records landing in this process", at(17, 30), True),
                                 ("no boot time -> not-shift", None, False)):
        BOOT[0], e._handled_any = boot, handled
        check(label, shutdown.decide(e, at(17, 55)).code, "not-shift")
    e.state.report_sent = State(e.cfg.state_dir).report_sent
    BOOT[0] = at(8, 45, 11)


    def rec(script, a, b, ok=True, failed=()):
        return _rec("", script, "u", a, b, ok, failed)
    okww_to = rec("OK-WW", at(13, 21, 35), at(13, 22, 10), False, ["OK-WW 运行超时"])
    inside = rec("MaaEnd", at(15, 24, 12), at(16, 0))
    me_to = rec("MaaEnd", at(10, 29, 47), at(11, 22, 10), False, ["MaaEnd 进程超时"])
    for label, rows, want in (
            ("hand-run MaaEnd at 13:00 stays its own round",
             [rec("OK-WW", at(9, 18), at(9, 30), False, ["任务执行：开跑时游戏不在大世界"]),
              rec("MaaEnd", at(13, 0), at(13, 30))], 1),
            ("MaaEnd at 15:24 (13:21:35 + 120 + 10 = 15:31:35) joins", [okww_to, inside], 2),
            ("MaaEnd by hand at 15:40 stays its own round", [okww_to, rec("MaaEnd", at(15, 40), at(16, 10))], 1),
            ("after a MaaEnd timeout: 11:22:10 + 40 + 10 = 12:12:10 -> 12:03 joins",
             [me_to, dict(inside, started=at(12, 3, 14).isoformat())], 2),
            ("OK-WW by hand at 13:30 stays its own round", [me_to, rec("OK-WW", at(13, 30), at(13, 45))], 1)):
        check(label, len(shutdown._round_of_newest(rows)), want)
    shutdown._shift_unfixed = REAL_UNFIXED


def _part_shutdown_unfixed_shift():
    """A shift whose game task failed and was not fixed afterwards keeps the machine on (11-20)."""
    from datetime import datetime, timedelta

    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features import shutdown
    shutdown._shift_unfixed = getattr(shutdown._shift_unfixed, "real", shutdown._shift_unfixed)

    def at(h, m=0):
        return datetime(2026, 11, 20, h, m, tzinfo=SERVER_TZ)
    M = [{"name": "早班", "due": at(9, 30), "kinds": ["MAA", "MaaEnd", "OK-WW"]}]
    ME = M + [{"name": "晚班", "due": at(21, 30), "kinds": ["MAA", "MaaEnd", "OK-WW"]}]

    def rec(script, h, m, ok, failed=(), **raw_or_flags):
        flags = {k: v for k, v in raw_or_flags.items() if k in ("transitional", "incomplete", "user")}
        raw = {k: v for k, v in raw_or_flags.items() if k not in ("transitional", "incomplete", "user")}
        return dict(script=script, started=at(h, m).isoformat(),
                    finished=(at(h, m) + timedelta(minutes=20)).isoformat(),
                    ok=ok, failed_tasks=list(failed), raw=raw, **flags)
    TASKS = ["赠送干员礼物", "装备制造", "拜访好友", "基建任务"]
    END_TASKS = ["终末地（赠送干员礼物、装备制造、拜访好友…）"]
    MAA_OK, OKWW_OK, END_BAD = rec("MAA", 9, 30, True), rec("OK-WW", 11, 0, True), rec("MaaEnd", 9, 34, False, TASKS)
    bad, good = rec("MaaEnd", 10, 0, False, TASKS), rec("MaaEnd", 11, 0, True)
    rows = [
        ("终末地失败、没补上：点名终末地和前三项", M, [MAA_OK, OKWW_OK, END_BAD], (), END_TASKS),
        ("后来同一个脚本最新那条成功：算修好了", M, [MAA_OK, END_BAD, rec("MaaEnd", 11, 30, True), OKWW_OK], (), []),
        ("先成功后失败：按最新的，失败", M,
         [rec("MaaEnd", 9, 34, True), rec("MaaEnd", 11, 30, False, ["基质刷取"])], (), ["终末地（基质刷取）"]),
        ("okww_unreachable 不留", M, [rec("OK-WW", 11, 0, False, ["等不到窗口"], okww_unreachable=True)], (), []),
        ("maa_sanity_short 不留", M,
         [rec("MAA", 9, 30, False, ["开始作战"], maa_sanity_short={"have": 17, "cost": 25})], (), []),
        ("MAA 剿灭失败 + MAA 日常成功：仍拦关机", M,
         [rec("MAA", 9, 30, False, ["剿灭"], annihilation=True), rec("MAA", 9, 45, True, annihilation=False)], (),
         ["明日方舟剿灭（剿灭）"]),
        ("鸣潮 ok=True 但每日活跃没满（incomplete）：拦关机", M,
         [rec("OK-WW", 11, 0, True, incomplete="· 每日活跃：60/100")], (), ["鸣潮（没干完：· 每日活跃：60/100）"]),
        ("终末地 ok=True 但仅差自动采集：放行给关机前补跑", M,
         [rec("MaaEnd", 9, 34, True, incomplete="· 自动采集 真的没走通")], (), []),
        ("中间失败（transitional）、最后成功", M,
         [rec("OK-WW", 11, 0, False, ["x"], transitional=True), rec("OK-WW", 11, 5, True)], (), []),
        ("只有中间失败（如装新版自重启、无重试）：必须拦", M,
         [rec("MaaEnd", 9, 34, False, TASKS, transitional=True, maaend_update_restart="v2.40")], (), END_TASKS),
        ("鸣潮也点名", M, [rec("OK-WW", 11, 0, False, ["每日活跃奖励"])], (), ["鸣潮（每日活跃奖励）"]),
        ("config_skip 账号名 fallback 与修好后真实账号名不同：仍算已修好", M,
         [rec("MaaEnd", 9, 30, False, ["启动前配置检查未通过"], user="", automas_config_skip=True),
          rec("MaaEnd", 9, 45, True, user="endfield")], (), []),
        ("早上的失败不拖到晚班：晚班只看晚班", ME, [END_BAD, rec("MaaEnd", 21, 34, True)], (), []),
        ("排期前的记录不算这一班的", ME[1:], [END_BAD], (), []),
        ("只差自动采集：不留（关机那一刻中继会重走这些路线）", M, [rec("MaaEnd", 9, 34, False, ["🧺自动采集"])], (), []),
        ("自动采集加别的：留", M, [rec("MaaEnd", 9, 34, False, ["🧺自动采集", "基质刷取"])], (),
         ["终末地（🧺自动采集、基质刷取）"]),
        ("测试窗口里或手动起的那一趟（在 off 里）失败：不留", M, [rec("MaaEnd", 9, 34, True), bad], {id(bad)}, []),
        ("班上失败、后来手动跑成：修好了", M, [END_BAD, good], {id(good)}, []),
    ]
    # Not ours to fix: official maintenance, official servers unreachable, the user's own stop.
    rows += [(flag, M, [rec("MaaEnd", 9, 34, False, TASKS, **{flag: True})], (), [])
             for flag in ("maintenance", "maaend_unreachable", "okww_unreachable", "manual_stop",
                          "maaend_update_after_done")]
    # A stop-everything does not cover an earlier real failure.
    rows += [(f"先失败后停一切(ok={stop_ok})：仍留着不关机", M,
              [END_BAD, rec("MaaEnd", 9, 50, stop_ok, manual_stop=True)], (), END_TASKS) for stop_ok in (False, True)]
    for label, queues, entries, off, want in rows:
        check(label, shutdown._shift_unfixed(queues, entries, *([off] if off else [])), want)


def _part_shutdown_hand_and_test_runs():
    """Hand-started and test-window runs never join a 早班/晚班 round nor move the skip key."""
    FIX = fx_dir(Path(__file__), "fixtures") / "shutdown-1010-1013"
    manual, key = _fixture_verdicts()
    for label, when, want in (
            ("10-12 21:45:34 晚班 MAA 21:30 finished: a shift (test-window MaaEnd 18:26 / 20:04 left out)",
             "10-12T21:45:34", False),
            ("10-13 11:13:55 newest record is the hand-started test OK-WW 11:07: manual, stays on",
             "10-13T11:13:55", True),
            ("10-12 12:10:36 the newest record was the hand-started OK-WW 11:41: stays on", "10-12T12:10:36", True),
            ("10-10 09:39:30 早班 done -> not manual (relay.log: 60 秒后关机)", "10-10T09:39:30", False),
            ("10-10 12:25:09 hand-started MAA 12:05 -> manual", "10-10T12:25:09", True),
            ("10-10 21:50:00 晚班 done -> not manual", "10-10T21:50:00", False),
            ("10-11 09:59:27 早班 done -> not manual (the skip gate held it)", "10-11T09:59:27", False),
            ("10-11 21:45:42 晚班 done -> not manual", "10-11T21:45:42", False),
            ("10-13 10:00:36 早班 done -> not manual (the mark was spent here)", "10-13T10:00:36", False),
            ("10-12 11:39 早班 with the MaaEnd retry 10:59 (chained in the round) -> not manual",
             "10-12T11:39:00", False)):
        check(label, manual(FIX, when), want)
    for label, when, want in (
            ("10-13 10:00:36 the spent 「下次跑完不关机」 recorded :3", "10-13T10:00:36", "2026-10-13:3"),
            ("10-13 11:13:55 the test OK-WW does not move the skip key: still :3", "10-13T11:13:55", "2026-10-13:3"),
            ("10-12 21:45:34 key counts the shift records only (6 of 9 rows)", "10-12T21:45:34", "2026-10-12:6")):
        check(label, key(FIX, when), want)


def _part_shutdown_held_past_shift():
    """A power-off opportunity belongs to the moment a shift finished, not to the whole boot."""
    import shutil
    from datetime import datetime

    NOT_THURSDAY = ["Monday", "Tuesday", "Wednesday", "Friday", "Saturday", "Sunday"]  # 10-15 is a Thursday
    _, _, STATE = _relay_env(_shifts([("i1", {"Info": {"ScriptId": "s1"}}), ("i2", {"Info": {"ScriptId": "s2"}}),
                                      ("i3", {"Info": {"ScriptId": "s3"}, "Schedule": {"Days": NOT_THURSDAY}})],
                                     (("m", "早班", "08:50"), ("e", "晚班", "21:30"))), **_NO_PUSH)
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.core.statestore import StateStore
    from ark_relay.features import collect_retry, errwatch, makeup, modes, shutdown, trigger
    from ark_relay.features import evidence as error_evidence
    from ark_relay.features import phone as heartbeat
    from ark_relay.features import selfcheck as shiftcheck

    def at(hh, mm, ss=0):
        return datetime(2026, 10, 15, hh, mm, ss, tzinfo=SERVER_TZ)

    def row(r, s, a, b, ok=True, raw=None, user="u"):
        return _rec(f"2026-10-15/x/{r}", s, user, a, b, ok, [] if ok else ["开始唤醒"],
                    **({} if raw is None else {"raw": dict(raw)}))
    MORNING = [row("MAA-1", "MAA", at(8, 50, 40), at(9, 9, 12), user="arknights"),
               row("OK-WW-1", "OK-WW", at(9, 9, 40), at(9, 31, 5), user="wuwa")]
    EVENING = [row("MAA-2", "MAA", at(21, 30, 40), at(21, 49, 2), user="arknights"),
               row("OK-WW-2", "OK-WW", at(21, 49, 30), at(22, 8, 10), user="wuwa")]
    MAKEUP_ROW = row("MaaEnd-mk", "MaaEnd", at(9, 34), at(9, 52), user="endfield")

    def ledger(rows):
        _ledger(STATE, "2026-10-15", rows)

    def marker(result, dispatched, script="MaaEnd", tasks=(makeup.WHOLE_MAAEND,)):
        (STATE / "makeup").mkdir(exist_ok=True)
        body = {"dispatched_at": dispatched.isoformat(), "result": result, "tries": 1}
        (STATE / "makeup" / "2026-10-15.json").write_text(
            json.dumps({script: dict(body, tasks=list(tasks)) if tasks else body}), encoding="utf-8")

    e = _engine(_Quiet())
    e.state.report_sent = lambda d: True
    BOOT = [at(8, 35)]
    e._boot_time = lambda now: BOOT[0]
    UPDATING = [False]
    e._deferred_update_busy = lambda: UPDATING[0]
    powered = []
    e._power_off = lambda: powered.append(1) or True     # never the real `shutdown` on this machine
    e._before_shutdown = None
    saved = (error_evidence.upload_daily_logs, collect_retry.maybe_run)
    error_evidence.upload_daily_logs = lambda cfg, **kw: {}
    collect_retry.maybe_run = lambda eng_, now: False

    def fresh(boot=None, started=None):
        """A new relay process on boot `boot` that saw the shift's records land."""
        BOOT[0] = boot or at(8, 35)
        e._started_at = started or at(8, 35, 20)
        e._handled_any = True
        e._shutdown_issued = False
        e._shutdown_issued_at = None
        e._last_wait_note = ""
        UPDATING[0] = False
        powered.clear()
        errwatch.clear_stopping()
        for k in ("shutdown_forfeit", "relay_poweroff", "relay_poweroff_why"):
            e.state.store.pop("marks", k)
        shutil.rmtree(STATE / "makeup", ignore_errors=True)
        (STATE / trigger.DISPATCH_FILE).unlink(missing_ok=True)
        for k in ("shutdown_skipped", "skip_next_shutdown"):   # a skip spent above is not carried on
            e.state.store.pop("modes", k)

    def tick(now):
        shutdown.execute_tick(e, now)
        return shutdown.decide(e, now)

    def off(now):
        return shutdown.execute_tick(e, now), powered

    def forfeit():
        return e.state.store.get("marks", "shutdown_forfeit")

    def why():
        return str((e.state.store.get("marks", "relay_poweroff_why") or {}).get("why"))

    # Since 12-05 a game-client update or a makeup run after the shift only puts the power-off off.
    fresh()
    ledger(MORNING)
    UPDATING[0] = True                                   # 09:33 the deferred client update starts
    v = tick(at(9, 33))
    check("09:33 更新中：暂缓关机，不写「这一班不再关机」标记", (v.code, powered, forfeit()), ("updating", [], None))
    marker(makeup.DISPATCHED, at(12, 58))                # dispatched as run_script records it on the machine
    trigger.note_dispatch(STATE, "脚本 MaaEnd", at(12, 58))
    UPDATING[0] = False
    v = tick(at(12, 59))
    check("12:59 补跑中：暂缓关机，仍不写标记", (v.code, powered, forfeit()), ("makeup", [], None))
    marker(makeup.OK, at(12, 58))
    ledger(MORNING + [row("MaaEnd-mk", "MaaEnd", at(12, 59, 30), at(13, 16), user="endfield")])
    check("13:17 补跑走通、更新也完了：判可以关", shutdown.decide(e, at(13, 17, 18)).code, "go")
    check("…真发出关机", off(at(13, 17, 18)), (True, [1]))
    check("…原因写着是早班跑完", "早班" in why(), True)

    # The relay restarts mid-update (same boot, the landing seen before): powers off once it is done.
    fresh()
    ledger(MORNING)
    UPDATING[0] = True
    tick(at(9, 33))
    e._handled_any = False
    shutdown.note_handled(e, at(9, 31, 30))              # the process before the restart saw it land
    e._started_at = at(13, 0)
    v = tick(at(13, 12))
    check("13:12 重启满 10 分钟、更新还没完：暂缓", (v.code, powered), ("updating", []))
    UPDATING[0] = False
    check("13:20 更新完：照常关机", off(at(13, 20)), (True, [1]))
    check("shiftcheck：这一班算跑完的班", (shiftcheck.finished_shift(e, at(13, 20)) or {}).get("name"), "早班")
    e.state.store.pop("marks", "handled_boot")

    fresh()
    ledger(MORNING)
    check("a plain morning: 09:32 -> power-off issued", off(at(9, 32)), (True, [1]))

    fresh()
    ledger(MORNING)
    marker(makeup.DISPATCHED, at(9, 32))
    trigger.note_dispatch(STATE, "脚本 MaaEnd", at(9, 32))
    v = tick(at(9, 33))
    check("只有补跑：09:33 补跑中暂缓关机，不写标记", (v.code, powered, forfeit()), ("makeup", [], None))
    marker(makeup.OK, at(9, 32))
    ledger(MORNING + [MAKEUP_ROW])
    check("09:53 补跑落账：照常关机", off(at(9, 53)), (True, [1]))

    def makeup_landed(boot=None, started=None):
        fresh(boot, started)
        ledger(MORNING + [MAKEUP_ROW])
        marker(makeup.OK, at(9, 32))
        trigger.note_dispatch(STATE, "脚本 MaaEnd", at(9, 32))

    # After the makeup lands every other gate still holds: debug, the mark, an alarm hold, a hand boot.
    makeup_landed()
    modes.set_debug(STATE, now=at(9, 50))
    check("调试模式开着：不关", (*off(at(9, 53)), forfeit()), (False, [], None))
    modes.set_debug(STATE, off=True, now=at(9, 54))
    makeup_landed()
    e.state.store.set("modes", "skip_next_shutdown", True)
    check("「下次跑完不关机」：不关", (*off(at(9, 53)), forfeit()), (False, [], None))
    e.state.store.pop("modes", "skip_next_shutdown")
    makeup_landed()
    modes.set_alarm_hold(STATE, "终末地早班失败过，补跑后走通了", now=at(9, 52), boot_at=at(8, 35).isoformat())
    check("故障留机锁生效中：不关", (*off(at(9, 53)), forfeit()), (False, [], None))
    check("…判的是留机锁（或它记下的跳过）", shutdown.decide(e, at(9, 53, 30)).code in ("alarm-hold", "skipped"), True)
    check("关掉留机锁", modes.clear_alarm_hold(STATE, now=at(9, 54))[0], True)
    check("留机锁关掉后：照常关", off(at(9, 55)), (True, [1]))
    makeup_landed(boot=at(9, 40), started=at(9, 40, 20))  # switched on by hand after the shift
    v = shutdown.decide(e, at(9, 55))
    check("手动开机：不关", (v.code, *off(at(9, 55))), ("not-shift", False, []))

    # The update hidden behind another gate (an alarm not pushed yet): powers off once both let go.
    fresh()
    ledger(MORNING)
    UPDATING[0] = True
    e._recovered = [object()]                            # 「还有告警没推出去」 comes before 「updating」
    v = tick(at(9, 33))
    check("09:33 被告警闸门拦着：不关、不写标记", (v.code != "go", powered, forfeit()), (True, [], None))
    e._recovered = []
    UPDATING[0] = False
    check("09:50 都放手：照常关机", off(at(9, 50)), (True, [1]))

    # Issued but still up 10 minutes on (not-down): no power-off for this shift, not even after a
    # restart; the evening shift of the same boot powers off as usual.
    fresh()
    ledger(MORNING)
    check("09:32 发出关机", off(at(9, 32)), (True, [1]))
    powered.clear()
    check("09:42 还开着：判没关下去", tick(at(9, 42, 30)).code != "go", True)
    got = forfeit()
    check("…写下「这一班不再关机」标记（_give_up_poweroff）",
          (isinstance(got, dict), "早班" in str((got or {}).get("shift"))), (True, True))
    v = tick(at(9, 50))
    check("09:50 本班：不再关机，原因说清是关机没成",
          (v.code, powered, "关机没成" in v.reason, "下一趟早班/晚班跑完照常关机" in v.reason),
          ("not-shift", [], True, True))
    e._handled_any = False
    shutdown.note_handled(e, at(9, 31, 30))
    e._started_at = at(10, 0)
    e._shutdown_issued = False
    e._shutdown_issued_at = None
    check("10:00 中继重启后本班：仍不关机", (tick(at(10, 5)).code, powered), ("not-shift", []))
    e.state.store.pop("marks", "handled_boot")
    ledger(MORNING + EVENING)
    e._handled_any = True
    e._started_at = at(8, 35, 20)
    e._last_wait_note = ""
    check("22:09 晚班跑完：判可以关", shutdown.decide(e, at(22, 9)).code, "go")
    check("…真发出关机", off(at(22, 9)), (True, [1]))

    # Why the machine went off: kept with the relay's power-off, carried on the last COS beat.
    fresh()
    ledger(MORNING)
    shutdown.execute_tick(e, at(9, 32))
    w = why()
    check("the reason names the shift, its time and when it finished",
          ("早班" in w, "08:50" in w, "09:31" in w), (True, True, True))
    now_real = datetime.now(tz=SERVER_TZ)
    e.state.store.set("marks", "relay_poweroff", now_real.isoformat())   # as if issued just now
    e.state.store.set("marks", "relay_poweroff_why",
                      dict(e.state.store.get("marks", "relay_poweroff_why"), at=now_real.isoformat()))
    puts = []
    heartbeat.cos_put = lambda cos, key, body, timeout, **kw: puts.append(json.loads(body)) or ""
    hb = heartbeat.Heartbeat("t0pic", STATE, post=lambda b, t: None, cos=SimpleNamespace())
    hb.cos_beat(bye=True)
    beat = puts[-1] if puts else {}
    check("the bye beat says the relay powered off, why, and when (seconds, as the beat's own 'at')",
          ((beat.get("off") or {}).get("by"), (beat.get("off") or {}).get("why"), (beat.get("off") or {}).get("at")),
          ("relay", w, int(now_real.timestamp())))
    check("…the fields the App reads are unchanged", {"at", "every", "cos_every", "bye"} <= set(beat), True)
    hb.cos_beat()
    check("an ordinary beat carries no 'off'", "off" in puts[-1], False)
    e.state.store.pop("marks", "relay_poweroff")
    errwatch.mark_os_shutdown()
    hb.cos_beat(bye=True)
    check("Windows shutting down without the relay's command -> by windows",
          puts[-1].get("off", {}).get("by"), "windows")
    errwatch._os_shutdown.clear()
    hb.cos_beat(bye=True)
    check("a service stop, the machine staying up -> by service", puts[-1].get("off", {}).get("by"), "service")
    check("StateStore reads the new marks back", StateStore(STATE).get("marks", "relay_poweroff_why") is not None, True)

    # The unfixed-shift gate, walked through its three fixes: AUTO-MAS's own retry, a makeup, a hand run.
    MAA_OK = row("MAA-1", "MAA", at(8, 50, 40), at(9, 9, 12), True, {})
    MAA_BAD = row("MAA-1", "MAA", at(8, 50, 40), at(9, 9, 12), False, {})
    OKWW_OK = row("OK-WW-1", "OK-WW", at(9, 9, 40), at(9, 31, 5), True, {})
    OKWW_BAD = row("OK-WW-1", "OK-WW", at(9, 9, 40), at(9, 31, 5), False, {})
    fresh()
    ledger([MAA_OK, OKWW_BAD])
    v = tick(at(9, 32))
    check("鸣潮失败、没人修：不关机，说清是谁，没把这一班的关机时机记成用掉",
          (v.code, v.reason, powered, forfeit()),
          ("shift-failed", "这一班有游戏任务没跑完、还没修好：鸣潮（开始唤醒）", [], None))
    ledger([MAA_OK, OKWW_BAD, row("OK-WW-2", "OK-WW", at(9, 33), at(9, 50), True, {})])
    tick(at(9, 51))
    check("AUTO-MAS 自己重试跑成了：照常关机", powered, [1])

    fresh()
    ledger([MAA_BAD, OKWW_OK])
    check("明日方舟失败：不关机", tick(at(9, 32)).code, "shift-failed")
    marker(makeup.DISPATCHED, at(9, 40), "MAA", ())
    v = tick(at(9, 41))
    check("补跑一开跑：只暂缓关机，不把这一班的关机记成用掉",
          (v.code, "MAA 正在补跑" in v.reason, powered, forfeit()), ("makeup", True, [], None))
    ledger([MAA_BAD, OKWW_OK, row("MAA-2", "MAA", at(9, 41), at(9, 58), True, {})])
    marker(makeup.OK, at(9, 40), "MAA", ())
    tick(at(10, 0))
    check("补跑跑成了：照常关机（12-05 起）", powered, [1])

    fresh()
    ledger([MAA_BAD, OKWW_OK])
    check("明日方舟失败：不关机（手动那一路）", tick(at(9, 32)).code, "shift-failed")
    ledger([MAA_BAD, OKWW_OK, row("MAA-3", "MAA", at(10, 30), at(10, 45), True, {"hand_started": True})])
    v = tick(at(10, 46))
    check("有人手动跑成了：不再是这道闸留着，按原来的规矩手动那一轮不自动关机",
          (v.code, "手动" in v.reason, powered), ("not-shift", True, []))
    error_evidence.upload_daily_logs, collect_retry.maybe_run = saved


def _part_shutdown_notice():
    """The 「今晚不关机」 message must never go out when the machine is in fact shutting down."""
    import re
    from datetime import datetime, timedelta

    from ark_relay.core import texts
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features import errwatch, shutdown

    src = Path(shutdown.__file__).read_text(encoding="utf-8")
    check("中继自己发出的关机是唯一不推的码", getattr(shutdown, "RELAY_POWER_OFF", None), "issued")

    class _Store(dict):
        def get(self, ns, key):
            return dict.get(self, (ns, key))

        def set(self, ns, key, value):
            self[(ns, key)] = value

        def pop(self, ns, key):
            return dict.pop(self, (ns, key), None)

    def engine(cutoff, issued_at=None):
        sent = []
        e = SimpleNamespace(
            state=SimpleNamespace(store=_Store(), dir=tmpdir(), read_ledger=lambda day: []),
            notifier=SimpleNamespace(send=lambda t, b, alert=False: sent.append((t, b, alert)) or []),
            _report_cutoff=lambda now: cutoff, sent=sent, cfg=SimpleNamespace(shutdown_after_run=True),
            _shutdown_issued=False, _shutdown_key=lambda now: f"{now:%Y-%m-%d}:3")
        if issued_at is not None:
            e._shutdown_issued, e._shutdown_issued_at = True, issued_at
        return e

    def cancels(e):
        return sorted(p.name for p in Path(e.state.dir).glob("shutdown-cancels-*"))

    NIGHT = datetime(2026, 10, 6, 22, 0, tzinfo=SERVER_TZ)
    CUTOFF = NIGHT.replace(hour=21, minute=30)

    e = engine(CUTOFF)      # every reason the machine stays on: nothing pushed (only 「关机被取消」 is)
    for code, why in (("running", "还有脚本或游戏在跑"), ("pending", "还有告警没推出去"), ("debug", "调试模式开着"),
                      ("not-shift", "不是早班/晚班跑完"), ("shift-running", "等排期的那趟跑完再判关机")):
        shutdown._say_if_moment_passed(e, NIGHT, shutdown.Verdict(False, code, why))
    check("none of them pushed", e.sent, [])

    # Issued and still up ISSUED_STUCK_MIN on: not down, pushed once.
    STUCK_MIN = getattr(shutdown, "ISSUED_STUCK_MIN", 10)
    e = engine(NIGHT + timedelta(hours=3), NIGHT)          # long before that day's cutoff, on purpose
    v = shutdown.decide(e, NIGHT + timedelta(minutes=STUCK_MIN - 1))
    check("刚发出去不久：还是「正在关」，说清机器正在关（不像「有人下令别关」）",
          (v.code, "机器正在关" in v.reason, "已经下过了" in v.reason), ("issued", True, False))
    shutdown._say_if_moment_passed(e, NIGHT + timedelta(minutes=STUCK_MIN - 1), v)
    check("正在关：不推", e.sent, [])
    later = NIGHT + timedelta(minutes=STUCK_MIN)
    v = shutdown.decide(e, later)
    check(f"{STUCK_MIN} 分钟后还在判：没关下去", v.code, "not-down")
    check("原因写着几点发的命令且系统日志读不出时提示核查", "22:00" in v.reason and "系统事件日志读不出" in v.reason)
    shutdown._say_if_moment_passed(e, later, v)
    check("pushed 「关机被取消」 at once", [(t, a) for t, _, a in e.sent], [(texts.SHUTDOWN_CANCELLED, True)])
    check("one plain line with the time (fail-closed when system log unreadable)", e.sent[0][1] if e.sent else "",
          f"关机没成功（关机命令 22:00 发出，过了 {STUCK_MIN} 分钟机器还开着；系统日志读不出，请核查是否被取消）")
    shutdown._say_if_moment_passed(e, later + timedelta(hours=1), shutdown.decide(e, later + timedelta(hours=1)))
    check("同一次没关下去：只推一次", len(e.sent), 1)
    check("文字是人话", texts.plain(e.sent[0][1]) if e.sent else [], [])
    e = engine(CUTOFF)
    e._shutdown_issued = True                        # issued, but not when (an engine from before 10-06)
    check("不知道几点发的：照旧「正在关」", shutdown.decide(e, later).code, "issued")

    # A cancelled power-off, whoever did it: one line to the group, nobody named (10-10 23:22).
    NS = "http://schemas.microsoft.com/win/2004/08/events/event"
    FIX = fx_dir(Path(__file__), "fixtures")
    REAL_1001 = (FIX / "system-1001-cancel.xml").read_text(encoding="utf-8").splitlines()
    REAL_1002 = (FIX / "system-1002-cancel.xml").read_text(encoding="utf-8").splitlines()

    def ev1074(utc):
        data = "".join(f"<Data>{d}</Data>" for d in ("C:\\Windows\\system32\\shutdown.exe (INS)", "INS", "x",
                                                     "0x80040001", "关机", "ark-relay: run complete",
                                                     "INS\\Administrator"))
        return (f'<Event xmlns="{NS}"><System><EventID>1074</EventID>'
                f'<TimeCreated SystemTime="{utc}"/></System><EventData>{data}</EventData></Event>')

    saved_reader = shutdown.shutdown_event_xml
    asked = []

    def run(xmls, issued):
        """decide at ISSUED_STUCK_MIN after `issued`, the day's report already out."""
        shutdown.shutdown_event_xml = lambda s, ids=(1074, 1075), x=xmls: asked.append((s, ids)) or x
        e = engine(issued.replace(hour=23, minute=59), issued)     # before that day's cutoff, on purpose
        e.state.report_sent = lambda d: d == f"{issued:%Y-%m-%d}"
        at = issued + timedelta(minutes=STUCK_MIN)
        v = shutdown.decide(e, at)
        shutdown._say_if_moment_passed(e, at, v)
        return e, v, at

    for label, xmls, when in (("10-01 (a 566 before the abort)", REAL_1001, datetime(2026, 10, 1, 21, 48, 52, tzinfo=SERVER_TZ)),
                              ("10-02 (no 566, 7 s after the command)", REAL_1002, datetime(2026, 10, 2, 21, 49, 1, tzinfo=SERVER_TZ))):
        e, v, at = run(xmls, when)
        check(f"{label}: cancelled, says when it went out and was cancelled, not who",
              (v.code, all(w in v.reason for w in (f"{when:%H:%M}", "被取消了")),
               "Administrator" in v.reason or "键鼠" in v.reason), ("cancelled", True, False))
        check(f"{label}: pushed once, the time only", [(t, b) for t, b, _ in e.sent],
              [(texts.SHUTDOWN_CANCELLED, f"关机被取消（{v.reason.split('，')[1][:5]}）")])
        check(f"{label}: nothing kept for the daily report", cancels(e), [])
        shutdown._say_if_moment_passed(e, at + timedelta(minutes=5), shutdown.decide(e, at + timedelta(minutes=5)))
        check(f"{label}: still one push five minutes on", len(e.sent), 1)
    check("the reader still asks for the 566 (harmless) and covers the command", asked[-1][0] >= STUCK_MIN * 60, True)
    issued = datetime(2026, 10, 1, 21, 48, 52, tzinfo=SERVER_TZ)
    for label, xmls in (("取消之后又有 1074（又有人下了关机）：照旧没关下去", [ev1074("2026-10-01T13:55:00Z")] + REAL_1001),
                        ("只有中继的 1074：没关下去", [ev1074("2026-10-01T13:48:52Z")]),
                        ("系统日志读不到：照旧没关下去", None)):
        check(label, run(xmls, issued)[1].code, "not-down")
    shutdown.shutdown_event_xml = saved_reader
    e = engine(CUTOFF, issued)
    check("命令刚发出不久：不读系统日志，照旧「正在关」", shutdown.decide(e, issued + timedelta(minutes=1)).code, "issued")
    check("cancelled_at：事件串是空的", shutdown.cancelled_at([]), None)
    check("cancel_event：真实 1075 的账户是 param2",
          getattr(shutdown, "cancel_event", lambda x: (None, None))(REAL_1002)[1], "INS\\Administrator")

    # Every other code decide returns: not pushed, not in the daily report (10-10 23:22).
    codes = set(re.findall(r'Verdict\((?:True|False),\s*"([^"]+)"', src))
    check("decide's codes found", {"off", "debug", "skipped", "issued", "not-down", "cancelled", "uptime", "makeup",
                                   "not-shift", "report", "running", "go"} <= codes)
    for code in sorted(codes - {"go", "not-down", "cancelled"}) + ["shift-ahead", "shift-running"]:
        e = engine(CUTOFF)
        e.state.report_sent = lambda day: False
        e._boot_time = lambda now: NIGHT.replace(hour=11, minute=45)
        shutdown._say_if_moment_passed(e, NIGHT, shutdown.Verdict(False, code, f"测试原因 {code}"))
        check(f"{code}: not pushed, nothing kept for the daily report", (e.sent, cancels(e)), ([], []))
    for code, why in (("off", "关机功能没开"), ("uptime", "开机不够久"),
                      ("report", "到点该关机了，但日报还没发出去，继续等")):
        check(f"{code} 的原因在 decide 里原样写着", f'"{code}", "{why}"' in src)

    # Debug mode eats this power-off: recorded, nothing pushed (decide itself is tested on a real engine).
    e = engine(CUTOFF)
    e._last_wait_note = ""
    real_decide = shutdown.decide
    shutdown.decide = lambda eng, now: shutdown.Verdict(False, "debug", "调试模式开着，这一次关机跳过")
    try:
        got = shutdown.execute_tick(e, NIGHT)
    finally:
        shutdown.decide = real_decide
    check("debug: no power-off, nothing pushed", (got, e.sent), (False, []))
    check("…this occasion recorded as before (no late power-off)",
          shutdown.modes.shutdown_skipped(e.state.dir), f"{NIGHT:%Y-%m-%d}:3")

    # After a power-off that did not happen: the issued state clears, alarms and the next shift resume.
    shutdown.shutdown_event_xml = lambda s, ids=(1074, 1075): None
    e = engine(NIGHT + timedelta(hours=3), NIGHT)
    e._boot_time = lambda now: None
    e._last_wait_note = ""
    errwatch.mark_stopping()
    shutdown.execute_tick(e, NIGHT + timedelta(minutes=STUCK_MIN))
    check("没关下去：发出状态清掉", (e._shutdown_issued, e._shutdown_issued_at), (False, None))
    check("没关下去：errwatch 不再当成正在关机", errwatch._stopping.is_set(), False)
    check("没关下去：群里照样推了一条", len(e.sent), 1)
    shutdown.shutdown_event_xml = saved_reader


def _part_shutdown_open_test_window():
    """A test window can never swallow a 早班/晚班, even when test-off is never run."""
    import shutil

    FIX = fx_dir(Path(__file__), "fixtures") / "shutdown-1010-1013"
    manual, key = _fixture_verdicts()
    EVENING = [
        {"run_id": "2026-10-13/arknights/MAA-17-30-20", "script": "MAA", "user": "arknights",
         "started": "2026-10-13T21:30:20+08:00", "finished": "2026-10-13T21:45:10+08:00", "ok": True, "failed_tasks": []},
        {"run_id": "2026-10-13/endfield/MaaEnd-17-46-00", "script": "MaaEnd", "user": "endfield",
         "started": "2026-10-13T21:46:00+08:00", "finished": "2026-10-13T22:05:00+08:00", "ok": True, "failed_tasks": []},
    ]

    def state_dir(windows, extra=(), strip_hand=()):
        """The fixture state with `windows` as test-windows.json, `extra` records appended to their
        day's ledger, and raw.hand_started dropped from run ids `strip_hand`."""
        d = tmpdir("shutdown-open-window-")
        for p in FIX.iterdir():
            shutil.copy(p, d / p.name)
        (d / "test-windows.json").write_text(json.dumps(windows), encoding="utf-8")
        for e in extra:
            with (d / f"ledger-{e['started'][:10]}.jsonl").open("a", encoding="utf-8") as f:
                f.write(json.dumps(e) + "\n")
        for p in d.glob("ledger-*.jsonl"):
            rows = [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()]
            for r in rows:
                if r["run_id"] in strip_hand:
                    r.get("raw", {}).pop("hand_started", None)
            p.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
        return d

    def both(d, when):
        return manual(d, when), key(d, when)

    real = json.loads((FIX / "test-windows.json").read_text(encoding="utf-8"))
    open_all = [{k: v for k, v in w.items() if k != "until"} for w in real]
    # The review's case: the 10-13 11:05 OK-WW window never closed, a 晚班 runs that evening.
    d = state_dir(open_all, EVENING)
    for label, when, want in (
            ("21:50 晚班 MAA 21:30 finished: a shift, key moves past the spent skip :3 -> :4", "10-13T21:50:00",
             (False, "2026-10-13:4")),
            ("22:06 晚班 MaaEnd finished too: still a shift, key :5", "10-13T22:06:00", (False, "2026-10-13:5")),
            ("11:13:55 the hand-started test OK-WW still keeps it on, key :3", "10-13T11:13:55",
             (True, "2026-10-13:3"))):
        check(label, both(d, when), want)
    # Every real 10-10..10-13 verdict holds with all windows left open (10-12 20:03 open covers 21:30).
    for when, want in [("10-10T09:39:30", False), ("10-10T12:25:09", True), ("10-10T21:50:00", False),
                       ("10-11T09:59:27", False), ("10-11T21:45:42", False), ("10-12T11:39:00", False),
                       ("10-12T12:10:36", True), ("10-12T21:45:34", False), ("10-13T10:00:36", False)]:
        check(f"{when} manual={want}", manual(d, when), want)
    check("10-12 21:45:34 key counts the 6 shift rows", key(d, "10-12T21:45:34"), "2026-10-12:6")
    check("10-13 10:00:36 key :3", key(d, "10-13T10:00:36"), "2026-10-13:3")
    # A 晚班 that starts while a fresh window is open (opened 21:20, never closed).
    d = state_dir(real + [{"since": "2026-10-13T21:20:00+08:00", "what": "MAA"}], EVENING)
    check("21:50 MAA 21:30 is the shift's: not manual, key :4", both(d, "10-13T21:50:00"), (False, "2026-10-13:4"))
    check("22:06 MaaEnd 21:46 continues the shift: not manual, key :5", both(d, "10-13T22:06:00"),
          (False, "2026-10-13:5"))
    # A test run AUTO-MAS could not tell was hand-started is still a test run inside its window.
    d = state_dir(open_all, strip_hand={"2026-10-13/wuwa/OK-WW-07-05-49"})
    check("11:13:55 OK-WW 11:07 (window opened 11:05, after the shift ended): manual, key :3",
          both(d, "10-13T11:13:55"), (True, "2026-10-13:3"))


def _part_shutdown_round():
    """The round a record belongs to, for the 「最近一轮是手动触发的」 gate."""
    from datetime import datetime, timedelta

    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features import shutdown, trigger

    def e(run_id, script, start, end, ok=True):
        def at(hms):
            h, m, s = (int(x) for x in hms.split(":"))
            return (datetime(2026, 9, 19, tzinfo=SERVER_TZ) + timedelta(hours=h, minutes=m, seconds=s)).isoformat()
        return {"run_id": run_id, "script": script, "user": script.lower(), "started": at(start),
                "finished": at(end), "ok": ok}

    class Eng:
        """Just enough engine: the schedule is 09:00 and 21:30, MANUAL_WINDOW_MIN=30."""
        _gu_rerun_at = None

        def _round_is_manual(self, group):
            first = min(datetime.fromisoformat(x["started"]).astimezone(SERVER_TZ) for x in group)
            for hh, mm in ((9, 0), (21, 30)):
                due = first.replace(hour=hh, minute=mm, second=0, microsecond=0)
                if abs((first - due).total_seconds()) <= shutdown.MANUAL_WINDOW_MIN * 60:
                    return False
            return True

    eng = Eng()
    NOW = datetime(2026, 9, 19, 12, 9, 32, tzinfo=SERVER_TZ)

    def ids(rows):
        return [x["run_id"] for x in shutdown._round_of_newest(rows)]

    def manual(rows, hh, mm, en=eng):
        return shutdown._last_round_manual(en, NOW.replace(hour=hh, minute=mm), rows)

    # The day replayed: 09:00 早班, OK-WW hung two hours then re-run, the tail 11:35-12:09.
    today = [
        e("arknights/MAA-05-00-01", "MAA", "09:00:51", "09:16:02"),
        e("wuwa/OK-WW-05-16-07", "OK-WW", "09:16:22", "09:34:40", ok=False),
        e("wuwa/OK-WW-07-35-45", "OK-WW", "11:35:58", "11:42:27"),
        e("endfield/MaaEnd-07-42-32", "MaaEnd", "11:42:36", "12:08:47"),
        e("endfield/MaaEnd-08-08-51", "MaaEnd", "12:08:57", "12:09:15"),
    ]
    check("整轮五条都在同一轮里（第一条是 09:00:51 的 MAA）", ids(today), [x["run_id"] for x in today])
    check("不是手动 → 允许关机", shutdown._last_round_manual(eng, NOW, today), False)
    check("旧规则（只看最近两小时）的尾巴单看确实像手动（09-19 卡住的原因）",
          eng._round_is_manual([x for x in today if x["started"] >= today[2]["started"]]), True)
    afternoon = today[:1] + [e("endfield/MaaEnd-07-00-00", "MaaEnd", "15:00:00", "15:20:00")]
    late_retry = today[:2] + [e("wuwa/OK-WW-late", "OK-WW", "15:40:00", "15:46:00")]
    evening = today + [e("arknights/MAA-17-30-03", "MAA", "21:32:01", "21:46:37")]
    for label, rows, last, hh, mm, want in (
            ("下午手动跑一趟（和早班隔了四个多小时）：自成一轮，判为手动", afternoon, "endfield/MaaEnd-07-00-00", 15, 25, True),
            ("手动重跑早上失败的那家，隔了六小时：不再串回早班，判为手动", late_retry, "wuwa/OK-WW-late", 15, 50, True),
            ("晚班 21:30 的方舟自成一轮，贴着排班，不是手动", evening, "arknights/MAA-17-30-03", 21, 47, False)):
        check(label, (ids(rows), manual(rows, hh, mm)), ([last], want))

    # A makeup the relay dispatched itself (commands.run_script records 「脚本 MaaEnd」): not manual.
    sd = tmpdir()
    eng_sd = Eng()
    eng_sd.cfg = SimpleNamespace(state_dir=sd)
    makeup_run = today + [e("endfield/MaaEnd-makeup", "MaaEnd", "15:10:40", "15:25:00", ok=False)]
    check("补跑那趟自成一轮（隔得太久，串不回早班）", ids(makeup_run), ["endfield/MaaEnd-makeup"])
    check("没有派单记录：照旧判手动（原来的行为）", manual(makeup_run, 15, 30, eng_sd), True)
    trigger.note_dispatch(sd, "脚本 MaaEnd", now=NOW.replace(hour=15, minute=8, second=0))
    for label, rows, hh, mm, want in (
            ("有中继的派单记录：不是手动", makeup_run, 15, 30, False),
            ("补跑的重试串在一起也一样", makeup_run + [e("endfield/MaaEnd-makeup-2", "MaaEnd", "15:25:10", "15:40:00")],
             15, 50, False),
            ("派的是终末地，这趟是明日方舟：仍算手动", today + [e("arknights/MAA-hand", "MAA", "15:10:40", "15:25:00")],
             15, 30, True),
            ("派单后一小时才开始的那趟不算它的：仍算手动",
             today + [e("endfield/MaaEnd-later", "MaaEnd", "16:00:00", "16:20:00")], 16, 30, True)):
        check(label, manual(rows, hh, mm, eng_sd), want)
    (sd / trigger.DISPATCH_FILE).write_text(json.dumps([{"at": NOW.replace(hour=15, minute=8).isoformat(),
                                                         "what": "队列 早班"}]), encoding="utf-8")
    check("手机「现在跑」派的是整个队列，不在这里算：仍按原来的判法", manual(makeup_run, 15, 30, eng_sd), True)
    check("没有 finished 的旧记录也不炸：单条就是一轮", len(shutdown._round_of_newest(
        [{"run_id": "x", "script": "MAA", "user": "a", "started": today[0]["started"], "ok": True}])), 1)


def _part_shutdown_stale_shift():
    """A script the morning shift never recorded does not keep the evening shift from powering off."""
    from datetime import datetime

    _, _, STATE = _relay_env(_shifts({"m": [(f"i{n}", {"ScriptId": s}) for n, s in enumerate(("s1", "s3", "s2"))],
                                      "e": [("i0", {"ScriptId": "s1"})]}), **_NO_PUSH)
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features import selfcheck as shiftcheck
    from ark_relay.features import shutdown

    def at(hh, mm, ss=0):
        return datetime(2026, 11, 7, hh, mm, ss, tzinfo=SERVER_TZ)

    # The morning: MAA and MaaEnd recorded, OK-WW never (crashed before its record).
    MORNING = [_rec("2026-11-07/x/MAA-1", "MAA", "arknights", at(9, 0, 40), at(9, 19, 12)),
               _rec("2026-11-07/x/MaaEnd-1", "MaaEnd", "endfield", at(9, 19, 40), at(9, 50, 5))]
    EVENING = [_rec("2026-11-07/x/MAA-2", "MAA", "arknights", at(21, 30, 40), at(21, 49, 2))]
    e = _engine(_Quiet())
    e.state.report_sent = lambda d: True
    e._boot_time = lambda now: at(8, 45)
    e._deferred_update_busy = lambda: False
    e._started_at = at(8, 45, 20)
    e._handled_any = True

    _ledger(STATE, "2026-11-07", MORNING + EVENING)
    v = shutdown.decide(e, at(21, 50))
    check("早班漏了 OK-WW，晚班 MAA 跑完：21:50 -> go", (v.code, v.reason), ("go", "本轮已处理完毕"))
    check("收工体检算的是晚班", (shiftcheck.finished_shift(e, at(21, 50)) or {}).get("name"), "晚班")
    check("……早班的超时提醒照旧看得到它（_shift_overdue 还看全部队列）",
          sorted(q["name"] for q in shutdown._shift_queues(e, at(21, 50), at(8, 45))), ["早班", "晚班"])
    _ledger(STATE, "2026-11-07", MORNING)
    v = shutdown.decide(e, at(21, 45))
    check("晚班自己还没记录：21:45 -> shift-running，等的是晚班的 MAA，不是早班的 OK-WW",
          (v.code, "晚班" in v.reason, "早班" in v.reason), ("shift-running", True, False))
    v = shutdown.decide(e, at(15, 0))
    check("晚班还没到点：15:00 -> shift-running on 早班（缺 OK-WW）",
          (v.code, "早班" in v.reason and "OK-WW" in v.reason), ("shift-running", True))

    def q(name, h, m):
        return {"name": name, "due": at(h, m), "kinds": []}
    check("_current_shift: 09:00 与 09:05 是一班", [x["name"] for x in shutdown._current_shift([q("a", 9, 0), q("b", 9, 5)])],
          ["b", "a"])
    check("_current_shift: 09:00 与 21:30：只留 21:30",
          [x["name"] for x in shutdown._current_shift([q("早班", 9, 0), q("晚班", 21, 30)])], ["晚班"])
    check("_current_shift: 空的还是空的", shutdown._current_shift([]), [])


def _part_shutdown_waits_for_farm():
    """A farm in progress has to hold off the automatic shutdown."""
    from ark_relay.features import echofarm, shutdown

    src = Path(shutdown.__file__).read_text(encoding="utf-8")
    check("闸的代号是 farming", '"farming"' in src)
    check("拦的理由点名刷到几点", "才收工" in src)
    check("排在「脚本在跑」之后", src.index('"running"') < src.index('"farming"'))
    root = tmpdir()
    echofarm._store(root).set("queues", "echo_farm", {"boss": 1, "name": "天傀劫煞", "until": "2026-09-09 17:45",
                                                      "started": "2026-09-09 13:45", "saved": {}})
    rec = echofarm.current(root)
    check("正在刷的时候记录读得出来，话里带上目标名和收工时刻",
          (bool(rec), "天傀劫煞" in (rec.get("name") or ""), rec.get("until")), (True, True, "2026-09-09 17:45"))


@_restore_unfixed_after
def _part_shutdown_whitelist():
    """Only the decision right after a morning / evening shift finished may power off."""
    from datetime import datetime, timedelta
    from unittest import mock

    _, _, STATE = _relay_env(_shifts(_S123), **_NO_PUSH)
    from ark_relay.core import texts
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.core.notify import route_of
    from ark_relay.features import handle, runwatch, shutdown
    REAL_UNFIXED = _without_unfixed_gate(shutdown)

    def at(hh, mm, ss=0):
        return datetime(2026, 10, 10, hh, mm, ss, tzinfo=SERVER_TZ)

    MORNING = [("MAA-05-00-01", "MAA", "arknights", at(9, 0, 51), at(9, 1, 10), False),
               ("MAA-05-01-15", "MAA", "arknights", at(9, 1, 59), at(9, 2, 14), False),
               ("MAA-05-02-18", "MAA", "arknights", at(9, 3, 1), at(9, 3, 17), False),
               ("OK-WW-05-03-21", "OK-WW", "wuwa", at(9, 3, 36), at(9, 13, 15), True),
               ("MaaEnd-05-13-19", "MaaEnd", "endfield", at(9, 14, 23), at(9, 37, 28), True)]
    BY_HAND = [("MAA-08-05-07", "MAA", "arknights", at(12, 5, 54), at(12, 24, 26), True)]
    EVENING = [(r.replace("-05-", "-17-"), s, u, a + timedelta(hours=12, minutes=30),
                b + timedelta(hours=12, minutes=30), ok) for r, s, u, a, b, ok in MORNING]

    def ledger(rows):
        _ledger(STATE, "2026-10-10", [_rec(f"2026-10-10/x/{r}", s, u, a, b, ok, [] if ok else ["MAA 在完成任务前中止"])
                                      for r, s, u, a, b, ok in rows])

    e = _engine(_Quiet(False))
    cfg = e.cfg
    e.state.report_sent = lambda d: True
    BOOT = [None]
    e._boot_time = lambda now: BOOT[0]

    def judge(now, boot, started, handled=True):
        BOOT[0], e._started_at, e._handled_any = boot, started, handled
        return shutdown.decide(e, now)

    B845, S845 = at(8, 45), at(8, 45, 18)
    ledger(MORNING)
    check("10-10 09:39:30 morning shift finished on its own boot, seen landing (powered off here) -> go",
          judge(at(9, 39, 30), B845, S845).code, "go")
    ledger(MORNING + BY_HAND + EVENING)
    check("evening shift: 22:09:30, booted 21:15 -> go", judge(at(22, 9, 30), at(21, 15), at(21, 15, 18)).code, "go")
    check("the machine left on since the morning: the evening shift still ends it",
          judge(at(22, 9, 30), B845, S845).code, "go")
    ledger(MORNING + BY_HAND)                  # booted by hand at 11:45, then a run by hand
    for now in (at(11, 55, 30), at(12, 25, 9), at(17, 31, 44), at(20, 20)):
        v = judge(now, at(11, 45, 20), at(11, 45, 29))
        check(f"booted by hand: {now:%H:%M:%S} -> not-shift", v.code, "not-shift")
    check("the reason says so in his terms and names the boot",
          (v.reason.startswith("不是早班/晚班跑完，不关机"), "10-10 11:45 开的机" in v.reason), (True, True))
    check("21:00, the 21:30 shift ahead -> waits for it (shift-ahead)",
          judge(at(21, 0), at(11, 45, 20), at(11, 45, 29)).code, "shift-ahead")
    ledger(MORNING + BY_HAND + EVENING)
    check("…and the evening shift on that boot ends it -> go", judge(at(22, 9, 30), at(11, 45, 20), at(11, 45, 29)).code,
          "go")

    ledger(MORNING)
    v = judge(at(10, 1), B845, at(9, 50), handled=False)
    check("relay restarted 09:50 after the shift: 10:01 -> not-shift, says the relay restarted",
          (v.code, "重启" in v.reason), ("not-shift", True))
    check("restarted mid-shift and the last record landed after it -> go",
          judge(at(9, 49), B845, at(9, 20), handled=True).code, "go")

    # A deploy restarts the relay after the shift was seen landing: the decision goes on (10-10 21:45).
    e.state.store.pop("marks", "handled_boot")
    BOOT[0] = B845
    shutdown.note_handled(e, at(9, 37, 40))           # the old process saw MaaEnd land
    for label, now, boot, started, want in (
            ("restarted 09:45, same boot, landing seen before -> go once the relay is up 10 min",
             at(9, 56), B845, at(9, 45), "go"),
            ("…and before that the uptime floor, not not-shift", at(9, 50), B845, at(9, 45), "uptime"),
            ("the boot read a few seconds off is the same boot", at(9, 56), at(8, 45, 40), at(9, 45), "go"),
            ("a later boot does not inherit it -> not-shift", at(12, 30), at(11, 45, 20), at(11, 45, 29), "not-shift")):
        check(label, judge(now, boot, started, handled=False).code, want)
    e.state.store.pop("marks", "handled_boot")
    BOOT[0] = B845
    shutdown.note_handled(e, at(8, 50))               # something landed before the shift came due
    check("landing seen only before the shift came due -> not-shift",
          judge(at(9, 50), B845, at(9, 45), handled=False).code, "not-shift")
    e.state.store.pop("marks", "handled_boot")
    check("nothing kept -> not-shift (as before)", judge(at(9, 50), B845, at(9, 45), handled=False).code, "not-shift")

    ledger([])
    check("before the shift, booted for it: 08:55:19 -> shift-ahead", judge(at(8, 55, 19), B845, S845).code,
          "shift-ahead")
    ledger(MORNING[:4])               # no MaaEnd
    v = judge(at(11, 40), B845, S845)
    check("11:40, MaaEnd never ran, past the old two-hour window -> shift-running, names what is missing",
          (v.code, "MaaEnd" in v.reason), ("shift-running", True))
    ledger([])
    check("09:00:01, the shift just started -> shift-running", judge(at(9, 0, 1), B845, S845).code, "shift-running")
    ledger(MORNING)
    check("shift finished while someone uses the machine: 09:39:30 -> go, nothing asks about keyboard / mouse",
          judge(at(9, 39, 30), B845, S845).code, "go")

    # A shift script that never records: one group alarm once the shift is overdue (10-12 20:04).
    class Rec:
        def __init__(self):
            self.sent = []

        def send(self, title, body="", **kw):
            self.sent.append((title, body, kw.get("alert")))
            return []

    powered = []
    e._power_off = lambda: powered.append(1) or False    # never the real `shutdown` on this machine
    e.notifier = Rec()
    sent = e.notifier.sent
    e._scripts_running = lambda: True                 # a hung game process holds the queue "busy"
    ledger(MORNING[:4])                               # MaaEnd never records
    BOOT[0], e._started_at, e._handled_any = B845, S845, True
    due = at(9, 0)
    limit, _ = runwatch.planned_minutes(e, 9, 0, due)
    deadline = due + timedelta(minutes=limit + runwatch.OVERRUN_SLACK_MIN)
    e._last_wait_note = ""
    MARK = f"alerted:{due:%Y-%m-%d}"
    UNFINISHED = {"tasks": [{"queueId": "m", "taskId": "t1", "task": {"scripts": {
        "order": [{"uid": "s0"}], "data": {"s0": {"info": {"name": "MaaEnd", "status": "运行"}}}}}}]}
    check("the loop is woken at that moment (nothing else wakes it with AUTO-MAS silent)",
          [m for m, _ in shutdown.overdue_moments(e, at(9, 50))], [deadline])
    for now in (at(9, 50), deadline - timedelta(minutes=1)):
        shutdown.execute_tick(e, now)
    check(f"still within {limit}+{runwatch.OVERRUN_SLACK_MIN} min of 09:00: nothing pushed", sent, [])
    past = deadline + timedelta(minutes=1)
    shutdown.execute_tick(e, past)
    check("past it: exactly one alarm", len(sent), 1)
    title, body, alert = sent[0] if sent else ("", "", None)
    check("…sent as an alarm to the group, naming the queue, the missing script and how long, in plain words",
          (alert, route_of(title, alert=alert), "早班" in title, "MaaEnd" in body,
           f"{int((past - due).total_seconds() // 60)} 分钟" in body, texts.plain(title + "\n" + body)),
          (True, "group", True, True, True, []))
    runwatch.check_overrun(e, past + timedelta(minutes=1), UNFINISHED)
    check("AUTO-MAS answers again a minute later, task unfinished: check_overrun does not push the same run",
          len(sent), 1)
    for later in (deadline + timedelta(minutes=2), deadline + timedelta(hours=3)):
        shutdown.execute_tick(e, later)
    check("re-checked later: still one push for this shift", len(sent), 1)
    check("…and no more wake-ups for it", shutdown.overdue_moments(e, deadline + timedelta(minutes=3)), [])
    e.state.store.pop("marks", MARK)
    handle._mark_alerted(e, f"{due:%Y-%m-%d}", "队列超时|早班|09:00")
    sent.clear()
    shutdown.execute_tick(e, deadline + timedelta(minutes=5))
    check("the overrun alarm already went for this run: not pushed twice", sent, [])
    e.state.store.pop("marks", MARK)
    cfg.shutdown_after_run = False
    shutdown.execute_tick(e, deadline + timedelta(minutes=5))
    check("the relay's power-off switched off: the fault is pushed all the same", len(sent), 1)
    cfg.shutdown_after_run = True
    e.state.store.pop("marks", MARK)
    ledger(MORNING)
    sent.clear()
    e._scripts_running = lambda: False
    shutdown._alarm_shift_overdue(e, deadline + timedelta(minutes=5))
    check("every script recorded: no such alarm", sent, [])

    # #176: the queue's planned end is past, the script whose turn it is has not spent its own minutes yet.
    ledger(MORNING[:4])
    e.state.store.pop("marks", MARK)
    sent.clear()
    e._scripts_running = lambda: True
    own_end = at(9, 13, 15) + timedelta(minutes=64 + runwatch.OVERRUN_SLACK_MIN)
    with mock.patch.object(runwatch, "planned_minutes", lambda *a: (20, 3)), \
            mock.patch.object(runwatch, "script_minutes", lambda eng, script, hh, mm, today: {"MaaEnd": 64}.get(script)):
        check("the loop is woken when MaaEnd's own time is up, not at the queue's 09:50",
              [m for m, _ in shutdown.overdue_moments(e, at(9, 40))], [own_end])
        for label, now in (("09:51, past the queue's planned end: neither alarm goes out", at(9, 51)),
                           ("a minute before MaaEnd's own time is up: still neither", own_end - timedelta(minutes=1))):
            shutdown._alarm_shift_overdue(e, now)
            runwatch.check_overrun(e, now, UNFINISHED)
            check(label, sent, [])
        shutdown._alarm_shift_overdue(e, own_end + timedelta(minutes=1))
        check("past it: one alarm", len(sent), 1)
        body = sent[0][1] if sent else ""
        check("…it says since when MaaEnd has had its turn and by which of its own days it is late",
              ("轮到 MaaEnd 是 09:13" in body, "64 + 30" in body, texts.plain(body)), (True, True, []))
        runwatch.check_overrun(e, own_end + timedelta(minutes=2), UNFINISHED)
        check("…and check_overrun does not push the same run again", len(sent), 1)
        e.state.store.pop("marks", MARK)
        sent.clear()
        runwatch.check_overrun(e, own_end + timedelta(minutes=1), UNFINISHED)
        two = (texts.shift_overrun("早班"), texts.shift_no_result("早班"))
        check("the other way round: check_overrun is the one that goes out past it, with the same line",
              [(t_, "轮到 MaaEnd 是 09:13" in b) for t_, b, _a in sent if t_ in two], [(two[0], True)])
        shutdown._alarm_shift_overdue(e, own_end + timedelta(minutes=2))
        check("…and the no-result alarm does not repeat it", [t_ for t_, _b, _a in sent if t_ in two], [two[0]])
    with mock.patch.object(runwatch, "planned_minutes", lambda *a: (20, 3)), \
            mock.patch.object(runwatch, "script_minutes", lambda eng, script, hh, mm, today: 900):
        e.state.store.pop("marks", MARK)
        check("a script with a very long day of its own: no later than the shift's cap (09:00 + 180 + 30)",
              [m for m, _ in shutdown.overdue_moments(e, at(9, 40))],
              [due + timedelta(minutes=runwatch.SHIFT_CAP_MIN + runwatch.OVERRUN_SLACK_MIN)])
    check("this section never reached the power-off", powered, [])
    shutdown._shift_unfixed = REAL_UNFIXED


def _part_exit_shutdown_window():
    """An AUTO-MAS exit looks back an hour for a Windows shutdown request, not 120 s."""
    import logging
    import re
    from datetime import datetime, timedelta, timezone

    from _fakes import Lines, _stub_win32
    _stub_win32("win32serviceutil", "win32service", "win32event", "win32api", "win32con", "win32file",
                "servicemanager", "win32process", "win32security", "win32ts", "win32profile", "wmi",
                "pythoncom", "win32evtlog", "win32gui")
    from ark_relay.features import automas_keeper, errwatch, procwatch, shutdown

    REAL_1074 = (fx_dir(Path(__file__), "fixtures") /
                 "system-1010-0427-manual-shutdown.xml").read_text(encoding="utf-8").strip()
    NS = "http://schemas.microsoft.com/win/2004/08/events/event"
    now = datetime.now(tz=timezone.utc)

    def stamp(ago):
        return (now - timedelta(seconds=ago)).strftime("%Y-%m-%dT%H:%M:%S.0000000Z")

    def ev1074(ago):
        return (now - timedelta(seconds=ago), 1074, re.sub(r"SystemTime='[^']*'", f"SystemTime='{stamp(ago)}'", REAL_1074))

    def ev6005(ago):        # a boot as EvtRender gives it (Provider EventLog)
        return (now - timedelta(seconds=ago), 6005,
                f"<Event xmlns='{NS}'><System><Provider Name='EventLog'/><EventID Qualifiers='32768'>6005</EventID>"
                f"<TimeCreated SystemTime='{stamp(ago)}'/><Channel>System</Channel></System>"
                "<EventData><Binary/></EventData></Event>")

    log_events: list = []     # (utc, event id, xml): the System log, any order

    def fake_reader(window_s, ids=(1074, 1075)):
        """The query's id and time filter over log_events, newest first."""
        t_now = datetime.now(tz=timezone.utc)
        hits = [(t, x) for t, eid, x in log_events if eid in ids and (t_now - t).total_seconds() <= window_s]
        return [x for t, x in sorted(hits, key=lambda h: h[0], reverse=True)]

    shutdown.shutdown_event_xml = fake_reader
    procwatch.GOING_DOWN_SETTLE_SECONDS = 0.0
    errwatch.relay_shutdown_issued = lambda: False
    automas_keeper._exit_code = lambda h: 0
    automas_keeper._tasklist = lambda: b"explorer.exe"
    automas_keeper.win32api.CloseHandle = lambda h: None

    def exit_now(*events):
        log_events[:] = events
        keep = Lines()
        log = logging.getLogger("ark.test_shutdown")
        log.handlers[:] = [keep]
        log.setLevel(logging.INFO)
        log.propagate = False
        k = automas_keeper._AutomasKeeper.__new__(automas_keeper._AutomasKeeper)
        k.log, k.handle, k.gone = log, object(), None
        k._exited()
        return bool(k.gone and k.gone.get("shutdown")), keep.lines

    held, msgs = exit_now(ev1074(300))
    check("shutdown /s /t 300: a 1074 300 s before the exit is a Windows shutdown, its initiator named",
          (held, any("shutdown.exe" in m and "发起了 Windows 关机" in m for m in msgs)), (True, True))
    held, msgs = exit_now(ev1074(1500), ev6005(1400))
    check("a 1074 before this boot (a 6005 after it): not a shutdown, an unexpected exit",
          (held, any("意外退出了" in m for m in msgs)), (False, True))
    check("a 1074 older than an hour: not a shutdown", exit_now(ev1074(4000))[0], False)


def _part_power_off_returncode():
    """A shutdown command that failed must not count as a power-off."""
    import logging

    from _fakes import Grab2
    from ark_relay.core import engine
    POWER_OFF = "本轮已处理完毕，60 秒后关机"   # what engine.Engine._power_off logs
    grab = Grab2()
    engine.log.addHandler(grab)
    engine.log.setLevel(logging.DEBUG)
    seen = []
    orig = engine.subprocess.run      # the real subprocess.run: put back below

    def done(code, err=b""):
        return lambda cmd, **kw: (seen.append(cmd), SimpleNamespace(returncode=code, stdout=b"", stderr=err))[1]

    def boom(cmd, **kw):
        raise OSError("shutdown.exe not found")
    # What Windows prints is in the console codepage (GBK on the machine).
    for label, run, want_ok in (("1190 (already scheduled)", done(1190, "系统关机已经安排好了。(1190)".encode("gbk")), False),
                                ("exit 0", done(0), True), ("shutdown.exe cannot start", boom, False)):
        engine.subprocess.run = run
        grab.recs.clear()
        seen.clear()
        got = engine.Engine._power_off(None)
        errs = [m for lv, m in grab.recs if lv >= logging.ERROR]
        said = any(m.startswith(POWER_OFF) for _, m in grab.recs)
        check(f"{label}: powered off = {want_ok}, logs 「60 秒后关机」 only then", (got, said), (want_ok, want_ok))
        if label.startswith("1190"):
            check("1190: one ERROR with the exit code and Windows' own words",
                  (len(errs), bool(errs) and "1190" in errs[0], bool(errs) and "系统关机已经安排好了" in errs[0]),
                  (1, True, True))
        if want_ok:   # planned, reason Application: Maintenance (without /d Windows logs it as unplanned)
            check("exit 0: argv /s /t 60 /d p:4:1, no ERROR", (seen and seen[0][:6], errs),
                  (["shutdown", "/s", "/t", "60", "/d", "p:4:1"], []))
    engine.subprocess.run = orig


def _part_poweroff_ok():
    """A hand power-off waits for the relay's own work (scripts/mac/lib/poweroff_ok.py)."""
    from datetime import datetime, timedelta

    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts" / "mac" / "lib"))
    import poweroff_ok
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features import echofarm

    NOW = datetime(2026, 10, 22, 16, 44, 50, tzinfo=SERVER_TZ)

    def why(sd=None, running=lambda: False, lines=(), **retry):
        sd = sd or tmpdir()
        if retry:
            f = sd / "collect-retry" / f"{NOW:%Y-%m-%d}.json"
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(json.dumps(dict(run_id="r1", **retry)), encoding="utf-8")
        return poweroff_ok.reasons(NOW, sd, running, list(lines))

    got = why(routes=["AutoCollectRoute2"], started=(NOW - timedelta(seconds=30)).isoformat())
    check("采集补跑开了还没写结束 → 先别关，说了几点开始的",
          (any("采集补跑在跑" in w for w in got), any("16:44" in w for w in got)), (True, True))
    got = why(lines=["10-22 16:44:18 INFO    ark.service  📱 手机指令 debug_mode：调试模式已关闭"])
    check("调试模式刚关 → 先等中继判一次关机", any("调试模式" in w for w in got), True)
    check("调度程序或游戏在跑 → 先别关", bool(why(running=lambda: True)), True)
    sd = tmpdir()
    echofarm._store(sd).set("queues", "echo_farm", {"name": "周本第 1 个", "until": "2026-10-22 16:41"})
    check("刷声骸在跑 → 先别关", any("刷声骸在跑" in w for w in why(sd)), True)
    check("什么都没在跑 → 可以关", why(), [])
    check("补跑已经跑完 → 不拦",
          why(started=(NOW - timedelta(minutes=30)).isoformat(), finished=NOW.isoformat()), [])
    check("开始太久的印记（中继停过，下次开机它自己补）→ 不拦", why(started=(NOW - timedelta(days=1)).isoformat()), [])


def _part_skip_shutdown_wording():
    """The 「下次跑完不关机」 mark is named and described one way everywhere a human reads it."""
    import re

    from ark_relay.features import modes
    RELAY = Path(__file__).resolve().parents[1]
    REPO = RELAY.parent
    NAME = "下次跑完不关机"
    OTHER_NAMES = re.compile(r"今晚别关机|这次别关机|下一次别关机|下次不关机|下一次跑完别关机")
    EXTS = {".py", ".js", ".html", ".css", ".md", ".bat", ".ps1", ".sh", ".txt", ".json"}
    # Dated records quote what was said on that day; rewriting them would falsify the record.
    HISTORY = re.compile(r"^docs/(SURVEY-.*|ERROR-LEDGER-.*|NEXT-BOOT|SILENT-FAILURES-AUDIT|CODE-HISTORY)\.md$")
    files = [p for root in (RELAY / "ark_relay", REPO / "docs", REPO / "scripts" / "windows", REPO / "scripts" / "mac")
             for p in root.rglob("*") if p.is_file() and p.suffix in EXTS and "node_modules" not in p.parts]
    files += [p for p in [*RELAY.glob("*.py"), RELAY / "README.md", REPO / "README.md"] if p.is_file()]
    hits, scanned = [], 0
    for p in files:
        rel = p.relative_to(REPO).as_posix()
        if HISTORY.match(rel) or rel == "relay/manifest.json":
            continue
        scanned += 1
        hits += [f"{rel}:{n}: {ln.strip()[:80]}"
                 for n, ln in enumerate(p.read_text(encoding="utf-8", errors="replace").splitlines(), 1)
                 if OTHER_NAMES.search(ln)]
    check("files scanned (sanity: the walk found the tree)", scanned >= 50, True)
    check("no other name for the mark", hits, [])

    # set_skip_shutdown receipts say which run, and that only an unspent mark is pulled back.
    d = tmpdir()
    ok_on, on = modes.set_skip_shutdown(d, True)
    ok_back, back = modes.set_skip_shutdown(d, False)          # armed -> pulled back
    ok_none, none = modes.set_skip_shutdown(d, False)          # nothing armed (never, or spent)
    check("all accepted", (ok_on, ok_back, ok_none), (True, True, True))
    for label, text in (("arm", on), ("pull back", back), ("nothing to pull back", none)):
        check(f"{label}: names the mark and the run (早班/晚班)", (NAME in text, "早班/晚班" in text), (True, True))
    check("arm: says it is one-time, in one short sentence",
          ("只管一次" in on, len(on) <= 32 and "再下一趟" not in on), (True, True))
    check("debug off: says it is off, asks for nothing", modes.set_debug(d, off=True)[1], "调试模式已关闭")
    for label, text in (("pull back", back), ("nothing to pull back", none)):
        check(f"{label}: says 还没用上, no bare 已取消, next run shuts down as usual",
              ("还没用上" in text, "已取消" in text, "照常关机" in text), (True, False, True))
    check("nothing to pull back: says it may already be spent", "已经用掉" in none, True)


def _part_skip_failed_pushed():
    """A skip of a queue that did not take effect, or whose restore failed, reaches the group."""
    import logging
    from datetime import datetime

    from _fakes import Notes3
    from _fakes import Rows
    from ark_relay.core import engine as eng_mod
    from ark_relay.core import plan, texts
    from ark_relay.core.config import SERVER_TZ, Config
    from ark_relay.core.ledger import State
    from ark_relay.core.notify import route_of
    from ark_relay.features import modes, queues

    ANSWER = {}
    live = {"早班": True}

    def fake_apply(d, q, enabled):
        ok, detail = ANSWER[q]
        if ok:
            live[q] = enabled
        return ok, detail
    queues.apply = fake_apply
    plan.schedule = lambda d: [{"name": q, "times": ["09:00"]} for q in live if live[q]]
    today = datetime.now(tz=SERVER_TZ).strftime("%Y-%m-%d")

    def engine(answer):
        cfg = Config()
        cfg.state_dir, cfg.automas_dir = tmpdir(), tmpdir()
        live["早班"] = True
        ANSWER["早班"] = answer
        e = eng_mod.Engine(cfg, source=SimpleNamespace(fetch=lambda seen: []), state=State(cfg.state_dir),
                           notifier=Notes3())
        modes.add_day_queue(e.state.dir, today, "早班")
        return e

    e = engine((False, "队列「早班」定时关闭没生效：调度程序里它仍是开启"))
    e._observe_modes()
    check("跳过没生效（调度程序没接受）：一条报警，走群",
          [(a, route_of(t, alert=a)) for t, _, a in e.notifier.sent], [(True, "group")])
    check("正文就是那句失败：今天照常跑", any("没生效，今天照常跑" in b for _, b, _ in e.notifier.sent), True)
    e._observe_modes()
    check("下一轮同一句不再推（同一个错，一次）", len(e.notifier.sent), 1)
    e = engine((True, "调度程序已确认"))
    e._observe_modes()
    check("跳过生效了：确认那条照旧只进日志，标题是跳过模式，不带报警",
          [(t, a, route_of(t, alert=a)) for t, _, a in e.notifier.sent], [(texts.SKIP_MODE, False, "log")])
    e = engine((False, "调度程序没有应答"))
    tries = []
    e.notifier.send = lambda t, b="", alert=False, **k: (tries.append((t, alert)), ["群机器人发送失败"])[1]
    seen = Rows()
    eng_mod.log.addHandler(seen)
    e._observe_modes()
    eng_mod.log.removeHandler(seen)
    check("推送没送出去：推了，没送出", tries, [(eng_mod.SKIP_FAILED, True)])
    check("…记一条 WARNING，带那句失败（错误推送会把它补推进群）",
          [lv for lv, m in seen.rows if "没生效，今天照常跑" in m and "没推出去" in m], [logging.getLevelName(logging.WARNING)])


def _part_skip_flag_collision():
    """Two features share the 「skip-」 prefix: sweeping stale queue marks must not sweep the other."""
    from datetime import datetime

    from ark_relay.core import plan
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.core.statestore import StateStore
    from ark_relay.features import modes, queues

    STATE = tmpdir()
    NOW = datetime(2026, 8, 31, 12, 44, tzinfo=SERVER_TZ)
    modes.set_skip_shutdown(STATE, True)
    check("按下之后确实开着", modes.skip_armed(STATE), True)
    modes.process_skip(STATE, None, NOW)
    check("扫过一拍还在", modes.skip_armed(STATE), True)
    for _ in range(5):                      # the engine ticks every 30 s
        modes.process_skip(STATE, None, NOW)
    check("扫过六拍还在", modes.skip_armed(STATE), True)
    check("用掉之后才消失，用完就没了", (modes.take_skip(STATE), modes.skip_armed(STATE)), (True, False))
    store = StateStore(STATE)
    store.set("queues", "skip_day:2026-08-20", "Evening-MAA")
    modes.set_skip_shutdown(STATE, True)
    msgs = modes.process_skip(STATE, None, NOW)
    check("真正过期的队列标记照旧清掉、说了这件事，关机标记没受牵连",
          (store.get("queues", "skip_day:2026-08-20"), any("过期的跳过标记" in m for m in msgs), modes.skip_armed(STATE)),
          (None, True, True))
    for bogus in ("next_shutdown", "2026-13-40", "", "pending"):
        check(f"{bogus!r} 不是日期", modes._is_day(bogus), False)
    check("2026-08-20 是日期", modes._is_day("2026-08-20"), True)

    # Two queues skipped the same day: both stop, cancelling one leaves the other, each restores
    # past its slot, a day change clears them (2026-09-30).
    S3 = tmpdir()
    AM = Path("/tmp/automas")
    T0 = datetime(2026, 9, 30, 8, 50, tzinfo=SERVER_TZ)
    D3 = T0.strftime("%Y-%m-%d")
    live = {"早班": True, "晚班": True}

    def fake_apply(d, q, enabled):
        live[q] = enabled
        return True, "ok"
    queues.apply = fake_apply
    plan.schedule = lambda d: [{"name": q, "times": {"早班": ["09:00"], "晚班": ["21:00"]}[q]} for q in live if live[q]]

    def kv(key, s=S3):
        return StateStore(s).get("queues", key)
    StateStore(S3).set("queues", "skip_restore", {"queue": "早班", "day": D3, "last_time": "09:00"})  # the old shape
    live["早班"] = False
    check("旧格式恢复标记照读", modes.skipped_today_all(S3, T0), ["早班"])
    modes.add_day_queue(S3, D3, "晚班")
    check("再跳晚班：两个都算今天跳过", modes.skipped_today_all(S3, T0), ["晚班", "早班"])
    check("统一以列表存储（只有一个未生效也是列表）", kv(f"skip_day:{D3}"), ["晚班"])
    modes.process_skip(S3, AM, T0)
    check("晚班停用了，早班没被提前恢复", (live["晚班"], live["早班"]), (False, False))
    check("两条恢复标记都在（列表），晚班的跳过标记用掉了",
          (sorted(m["queue"] for m in kv("skip_restore")), kv(f"skip_day:{D3}")), (["早班", "晚班"], None))
    ok, _ = modes.unskip(S3, AM, "晚班", T0)
    check("取消晚班：晚班立刻恢复、早班仍停", (ok, live["晚班"], live["早班"]), (True, True, False))
    check("剩下早班一条，统一存列表", kv("skip_restore"), [{"queue": "早班", "day": D3, "last_time": "09:00"}])
    modes.add_day_queue(S3, D3, "晚班")
    ok, msg = modes.unskip(S3, AM, "中班", T0)
    check("取消没跳过的：两个名字都说出来", (ok, "早班" in msg and "晚班" in msg), (False, True))
    modes.process_skip(S3, AM, T0)
    check("又停了晚班", live["晚班"], False)
    modes.process_skip(S3, AM, datetime(2026, 9, 30, 9, 31, tzinfo=SERVER_TZ))
    check("早班过点恢复，晚班还没到点", (live["早班"], live["晚班"]), (True, False))
    modes.process_skip(S3, AM, datetime(2026, 9, 30, 21, 31, tzinfo=SERVER_TZ))
    check("晚班过点也恢复，标记清空", (live["晚班"], kv("skip_restore")), (True, None))
    StateStore(S3).set("queues", f"skip_day:{D3}", ["早班", "晚班"])     # two flags engage in one tick
    modes.process_skip(S3, AM, T0)
    check("同一拍两个都停", (live["早班"], live["晚班"]), (False, False))
    StateStore(S3).set("queues", "skip_restore", [*kv("skip_restore"), "坏的"])
    msgs = modes.process_skip(S3, AM, datetime(2026, 9, 30, 9, 31, tzinfo=SERVER_TZ))
    check("坏的那条单独清掉并说了，晚班的标记没被一起清掉",
          (any("损坏" in m for m in msgs), modes.skipped_today_all(S3, T0)), (True, ["晚班"]))
    StateStore(S3).set("queues", "skip_day:2026-09-29", ["早班", "晚班"])
    msgs = modes.process_skip(S3, AM, T0)
    check("跨日：昨天没生效的一串清掉", (kv("skip_day:2026-09-29"), any("2026-09-29" in m for m in msgs)), (None, True))
    StateStore(S3).set("queues", f"skip_day:{D3}", [])
    check("空列表不当默认队列", modes.skipped_today_all(S3, T0), ["晚班"])
    S4 = tmpdir()                   # a skip pressed on the phone while the engine disables another queue
    live.update({"早班": True, "晚班": True})

    def apply_while_pressed(d, q, enabled):
        live[q] = enabled
        if q == "早班" and not enabled:
            modes.add_day_queue(S4, D3, "晚班")
        return True, "ok"
    queues.apply = apply_while_pressed
    StateStore(S4).set("queues", f"skip_day:{D3}", "早班")
    modes.process_skip(S4, AM, T0)
    check("停早班途中拨了晚班：晚班的跳过没被写掉", kv(f"skip_day:{D3}", S4), ["晚班"])
    modes.process_skip(S4, AM, T0)
    check("下一拍晚班也停了", (live["早班"], live["晚班"]), (False, False))

    # skipped_today / unskip: the phone page's queue switch reads it and switches it back (2026-09-15).
    S2 = tmpdir()
    DAY = NOW.strftime("%Y-%m-%d")
    check("没跳过时是 None", modes.skipped_today(S2, NOW), None)
    StateStore(S2).set("queues", f"skip_day:{DAY}", "早班")
    check("标记写下就读得到", modes.skipped_today(S2, NOW), "早班")
    check("取消别的队列不算", modes.unskip(S2, None, "晚班", NOW)[0], False)
    check("标记阶段取消：成功，标记没了", (modes.unskip(S2, None, "早班", NOW)[0], modes.skipped_today(S2, NOW)),
          (True, None))
    calls = []        # engaged: marker present, queue disabled; the restore goes through queues.apply
    queues.apply = lambda d, q, enabled: (calls.append((q, enabled)) or (True, "ok"))
    StateStore(S2).set("queues", "skip_restore", {"queue": "早班", "day": DAY, "last_time": "09:00"})
    check("已生效阶段也读得到", modes.skipped_today(S2, NOW), "早班")
    check("已生效阶段取消：成功，立刻把队列重新启用，恢复标记清掉了",
          (modes.unskip(S2, AM, "早班", NOW)[0], calls, modes.skipped_today(S2, NOW)), (True, [("早班", True)], None))
    check("再取消一次：如实说本来就没跳过", modes.unskip(S2, AM, "早班", NOW)[0], False)


def _part_skip_receipt_lost():
    """A skip that failed stays a failure when its red receipt could not be written."""
    from ark_relay.core import engine
    from ark_relay.features import modes

    sd = tmpdir()
    real_add = modes.add_receipt

    def broken_add(*a, **k):
        raise OSError(28, "No space left on device")
    modes.add_receipt = broken_add
    try:
        msg = modes._engage_failed(sd, "早班", "调度程序没回应")
    finally:
        modes.add_receipt = real_add
    check("nothing reached the receipts file", (sd / modes._RECEIPTS).exists(), False)
    check("the failure is still a failure for the engine", engine.skip_failed(sd, msg), True)
    check("the phone page lists it as red", [r["ok"] for r in modes.receipts(sd) if r["text"] == msg], [False])
    check("another state folder does not see it", engine.skip_failed(tmpdir(), msg), False)
    ok_msg = "今天（2026-10-13）跳过队列「晚班」：已临时停用，过后自动恢复"
    modes._skip_receipt(sd, "skip_today", True, ok_msg)
    check("a written green receipt is still an acknowledgement", engine.skip_failed(sd, ok_msg), False)


def _part_skip_receipts():
    """Skip-queue outcomes reach the phone page's receipts, and a failed skip lets go of the day."""
    from datetime import datetime

    from ark_relay.core import plan, texts
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.core.statestore import StateStore
    from ark_relay.features import modes, queues

    T0 = datetime(2026, 9, 30, 8, 51, tzinfo=SERVER_TZ)
    T1 = datetime(2026, 9, 30, 9, 31, tzinfo=SERVER_TZ)
    DAY = T0.strftime("%Y-%m-%d")
    AM = Path("/tmp/automas-not-used")
    ANSWER = {"早班": (True, ""), "晚班": (True, "")}
    live = {"早班": True, "晚班": True}

    def fake_apply(d, q, enabled):
        ok, detail = ANSWER[q]
        if ok:
            live[q] = enabled
        return ok, detail
    real = queues.apply, plan.schedule
    queues.apply = fake_apply
    plan.schedule = lambda d: [{"name": q, "times": {"早班": ["09:00"], "晚班": ["21:00"]}[q]} for q in live if live[q]]

    def fresh(**answers):
        live.update({"早班": True, "晚班": True})
        ANSWER.update(answers)
        s = tmpdir()
        for q in answers:
            modes.add_day_queue(s, DAY, q)
        return s

    def rcpt(s):
        return [(r["action"], r["ok"], r["text"]) for r in modes.receipts(s)]

    def has(r, *words, i=0):
        return bool(r) and all(w in r[i][2] for w in words)

    # [a] engaging fails: red receipt, says today runs as usual, the day's mark dropped.
    S = fresh(早班=(False, "队列「早班」定时关闭没生效：调度程序里它仍是开启"))
    msgs = modes.process_skip(S, AM, T0)
    r = rcpt(S)
    check("[a] 一条红回执 skip_today（手机开关发的那个）", [(a, ok) for a, ok, _ in r], [("skip_today", False)])
    check("[a] 回执带队列名、说没生效、今天照常跑，带上调度程序的原话，推送也是同一句",
          (has(r, "「早班」", "没生效", "今天照常跑"), has(r, "仍是开启"), bool(r) and r[0][2] in msgs), (True, True, True))
    check("[a] 当天跳过标记没了、快照不再列它、没留恢复标记、队列还开着",
          (StateStore(S).get("queues", f"skip_day:{DAY}"), modes.skipped_today_all(S, T0),
           StateStore(S).get("queues", "skip_restore"), live["早班"]), (None, [], None, True))
    check("[a] 下一拍不再重试、不再出消息、不多写回执", (modes.process_skip(S, AM, T0), len(modes.receipts(S))), ([], 1))
    S = fresh()
    modes.add_day_queue(S, DAY, "晚班")
    modes.process_skip(S, None, T0)
    r = rcpt(S)
    check("[a2] 没有 AUTO-MAS 目录：同样红回执、说了今天照常跑、标记清掉",
          ([(a, ok) for a, ok, _ in r], has(r, "今天照常跑", "「晚班」"), modes.skipped_today_all(S, T0)),
          ([("skip_today", False)], True, []))
    S = fresh(早班=(False, "队列「早班」定时关闭失败：调度程序报错（超时）"), 晚班=(True, "队列「晚班」：定时关闭（调度程序已确认）"))
    modes.process_skip(S, AM, T0)
    check("[a3] 两个队列一个成一个败：只丢败的那个", modes.skipped_today_all(S, T0), ["晚班"])
    check("[a3] 两条回执：早班红、晚班绿", [(ok, "早班" in t) for _, ok, t in rcpt(S)], [(False, True), (True, False)])

    S = fresh(早班=(True, "队列「早班」：定时关闭（调度程序已确认）"))
    modes.process_skip(S, AM, T0)
    r = rcpt(S)
    check("[b] 生效成功：一条绿回执 skip_today，文字是 queues.apply 自己的话，仍算今天跳过",
          ([(a, ok) for a, ok, _ in r], has(r, "队列「早班」：定时关闭（调度程序已确认）"), modes.skipped_today_all(S, T0)),
          ([("skip_today", True)], True, ["早班"]))
    S = fresh(早班=(True, "队列「早班」：定时关闭（备份 QueueConfig.bak-20260930-085100.json）"))
    modes.process_skip(S, AM, T0)
    r = rcpt(S)
    check("[b2] 走改文件那条路（调度程序没开）：绿回执，不说调度程序已确认，带备份文件名",
          ([(a, ok) for a, ok, _ in r], has(r, "调度程序已确认"), has(r, "备份")), ([("skip_today", True)], False, True))
    ANSWER["早班"] = (True, "队列「早班」：定时开启（调度程序已确认）")
    modes.process_skip(S, AM, T1)
    r = rcpt(S)
    check("[c] 过点恢复成功：第二条是 unskip_today 绿，带队列名和 apply 的原话",
          (r[-1][:2] if r else None, has(r, "「早班」", "调度程序已确认", i=-1)), (("unskip_today", True), True))
    S = fresh(早班=(True, "队列「早班」：定时关闭（调度程序已确认）"))
    modes.process_skip(S, AM, T0)
    ANSWER["早班"] = (False, "队列「早班」定时开启没生效：调度程序里它仍是关闭")
    for _ in range(5):
        modes.process_skip(S, AM, T1)
    r = rcpt(S)
    check("[c2] 过点恢复失败：一绿一红（每拍重试但回执只写一次），红的说了恢复失败和原话，恢复标记还在",
          ([(a, ok) for a, ok, _ in r], has(r, "恢复失败", "仍是关闭", i=-1), modes.skipped_today_all(S, T0)),
          ([("skip_today", True), ("unskip_today", False)], True, ["早班"]))
    ANSWER["早班"] = (True, "队列「早班」：定时开启（调度程序已确认）")
    modes.process_skip(S, AM, T1)
    check("[c2] 再试成功补一条绿", rcpt(S)[-1][:2], ("unskip_today", True))
    for _, _, t in rcpt(S):
        check(f"[d] 回执文字过人话闸门：{t[:30]}", texts.plain(t), [])
    queues.apply, plan.schedule = real

    # [e] the engine pushes the state to the phone page when skipping has news, not the same line twice.
    TMP = tmpdir()
    os.environ.update(ARK_HISTORY_DIR=str(TMP / "h"), ARK_AUTOMAS_DIR="", ARK_STATE_DIR=str(TMP / "state"),
                      SERVERCHAN_KEY="", **_NO_PUSH)
    from _fakes import Notes
    from ark_relay.core import engine as eng_mod
    from ark_relay.core.config import Config
    from ark_relay.core.ledger import State
    cfg = Config()
    cfg.state_dir = tmpdir()
    e = eng_mod.Engine(cfg, source=SimpleNamespace(fetch=lambda seen: []), state=State(cfg.state_dir), notifier=Notes())
    e._scripts_running = lambda: False
    pushed = []
    e._push_state = lambda why: pushed.append(why)
    for label, said, want in (("推了一次状态", ["跳过「早班」失败：x——没生效，今天照常跑；要跳过请再按一次"], 1),
                              ("同一句第二拍不再推", None, 1), ("没消息不推", [], 1)):
        if said is not None:
            modes.process_skip = lambda *a, s=said, **k: list(s)
        e._observe_modes()
        check(f"[e] {label}", len(pushed), want)
    e._push_state = None
    modes.process_skip = lambda *a, **k: ["另一句"]
    e._observe_modes()
    check("[e] 没接手机通道（None）也不出错", len(e.notifier.sent), 2)


def _part_skip_sat_out():
    """A queue skipped on purpose stays skipped for that day's checks after its restore."""
    from datetime import datetime

    _, AUTOMAS, STATE = _relay_env(
        [mas_queue("q1", {"Name": "晚班", "TimeEnabled": True}, times=[("t1", {"Enabled": True, "Time": "21:30"})],
                   items=[("i1", {"ScriptId": "s1"})])],
        [mas_script("s1", "MaaConfig", {"Info": {"Name": "arknights", "Path": "D:\\MAA-v5.1.0-win-x64"}},
                    users=[("u1", {"Info": {"Name": "arknights"}})])], shutdown=False)
    from ark_relay.core.config import SERVER_TZ, Config
    from ark_relay.core.engine import Engine
    from ark_relay.core.ledger import State
    from ark_relay.core.notify import Notifier
    from ark_relay.features import modes, queues, shutdown

    sent = []

    class FakeNotifier(Notifier):
        def send(self, title, body, *, alert=False, daily=False):
            sent.append((title, alert))
            return []

    def at(hh, mm):
        return datetime(2026, 11, 1, hh, mm, 45, tzinfo=SERVER_TZ)

    cfg = Config()
    E = Engine(cfg, source=None, state=State(cfg.state_dir), notifier=FakeNotifier(cfg))
    E._boot_time = lambda now: at(8, 0)
    DAY = "2026-11-01"

    def reset():
        sent.clear()
        E._missed_alerted.clear()
        E.state.store.pop("marks", f"alerted:{DAY}")
        E.state.store.pop("queues", f"skip_done:{DAY}")
    reset()
    E._check_missed_runs(at(22, 3))
    check("control, not skipped: 22:03 with no 21:30 record still alarms", len(sent), 1)
    reset()
    real_apply = queues.apply
    queues.apply = lambda d, q, enabled: (True, "")
    modes.add_day_queue(STATE, DAY, "晚班")
    modes.process_skip(STATE, AUTOMAS, at(21, 8))     # engages: marker for today
    check("engaged", modes.skipped_today_all(STATE, at(21, 9)), ["晚班"])
    modes.process_skip(STATE, AUTOMAS, at(22, 3))     # past the slot: restored, marker dropped
    queues.apply = real_apply
    check("phone switch is off again, but the day remembers it sat out",
          (modes.skipped_today_all(STATE, at(22, 4)), modes.sat_out(STATE, DAY)), ([], ["晚班"]))
    E._check_missed_runs(at(22, 3))
    check("the 11-01 false alarm: skipped, engaged, restored after the slot -> no 「没有运行」", sent, [])
    check("overdue and shutdown: the skipped queue owes no script",
          shutdown._missing_kinds(E, {"name": "晚班", "due": at(21, 30).replace(second=0), "kinds": ["MAA"]}, []), [])
    check("only that day: tomorrow not sat out", modes.sat_out(STATE, "2026-11-02"), [])


def _part_skip_shutdown_bat_error():
    """skip-shutdown.bat shows Python's own error when the status read gives nothing."""
    import re

    bat = (Path(__file__).resolve().parents[2] / "scripts" / "windows" / "skip-shutdown.bat"
           ).read_bytes().decode("utf-8").replace("\r\n", "\n")
    read = next((ln for ln in bat.splitlines() if ln.startswith("for /f") and "skip_armed" in ln), "")
    m = re.search(r'2\^>"(%\w+%)"', read)
    check("the status read is there, its stderr goes to a file (not thrown away)",
          (bool(read), "2^>nul" in read, bool(m)), (True, False, True))
    var = m.group(1) if m else "%ERRF%"
    start = bat.find('if "%STATE%"==""')
    check("an empty read types that file", f'type "{var}"' in bat[start:bat.find(") else (", start)], True)
    before = bat[:bat.find(read)] if read else ""
    before = before[before.rfind(":menu"):]
    check("STATE and the error file are cleared before each read",
          ('set "STATE="' in before, f'del "{var}"' in before), (True, True))


def _part_farm_poweroff():
    """A farm script's own deadline power-off is recognised; anything else is pushed as before."""
    from datetime import datetime, timezone

    from ark_relay.features import procwatch as S

    TMP = tmpdir()
    REQ_AT = datetime(2026, 11, 13, 0, 20, 6, tzinfo=timezone.utc)      # 08:20:06 on the relay's clock
    ASKED = {"clock": "08:20:06", "at": REQ_AT, "process": r"C:\WINDOWS\system32\shutdown.exe (INS)",
             "user": r"INS\Administrator"}

    def mark(**kw):
        d = TMP / f"m{len(list(TMP.iterdir()))}"
        d.mkdir()
        (d / S.FARM_POWEROFF_MARK).write_text(json.dumps(
            {"at": REQ_AT.timestamp() - 1, "by": "is_run.py", "outcome": "deadline", **kw}), encoding="utf-8")
        return d

    got = S.farm_poweroff_planned(ASKED, base=mark()) or {}
    check("is_run.py deadline mark 1 s before the request: names the script, the mark's time on the relay's clock",
          (bool(got), got.get("by"), got.get("at")), (True, "is_run.py", "08:20:05"))
    check("spa_run.py counts too", bool(S.farm_poweroff_planned(ASKED, base=mark(by="spa_run.py", outcome="maxrounds"))))
    bad = TMP / "bad"
    bad.mkdir()
    (bad / S.FARM_POWEROFF_MARK).write_text("{not json", encoding="utf-8")
    for label, asked, base in (
            ("no mark", ASKED, TMP / "nothing-here"), ("no request standing", None, mark()),
            ("request not from shutdown.exe", dict(ASKED, process=r"C:\Windows\explorer.exe"), mark()),
            ("mark from another script", ASKED, mark(by="someone.py")),
            ("the farm failed", ASKED, mark(outcome="failed")), ("no outcome", ASKED, mark(outcome="")),
            ("mark 31 minutes before the request", ASKED, mark(at=REQ_AT.timestamp() - 31 * 60)),
            ("mark after the request (a later run)", ASKED, mark(at=REQ_AT.timestamp() + 60)),
            ("unreadable mark", ASKED, bad)):
        check(label, S.farm_poweroff_planned(asked, base=base), None)


def _part_place_desktop_bat():
    """The desktop .bat's mark is seen at once by a running relay and kept across its writes."""
    from ark_relay.core.statestore import StateStore
    from ark_relay.features import modes

    st = tmpdir()
    relay_store = StateStore(st)
    relay_store.set("versions", "code", "1")
    ok, msg = modes.set_skip_shutdown(st, True)
    require("switch receipt is the relay's own wording", ok and msg.startswith("已记下「下次跑完不关机」"), msg)
    require("a running relay sees the mark at once (skip_armed, fresh store)", modes.skip_armed(st))
    require("... and through its long-lived store", relay_store.get("modes", "skip_next_shutdown") is True)
    relay_store.set("versions", "code", "2")
    require("the relay's next write keeps the mark",
            modes.skip_armed(st) and StateStore(st).get("versions", "code") == "2")
    modes.set_skip_shutdown(st, False)
    require("pulling it back is seen at once too",
            not modes.skip_armed(st) and relay_store.get("modes", "skip_next_shutdown") is None)


def _part_statestore_main():
    """state.db: the one state source, only registered keys, transactional writes, no old loose files."""
    import logging

    import ark_relay.core.statestore as SS
    from _fakes import Grab
    from ark_relay.core.ledger import State
    from ark_relay.core.statestore import StateStore

    def warns(name):
        g = Grab()                      # WARNING and up of one logger: each line is a group message
        logging.getLogger(name).addHandler(g)
        return g

    d = tmpdir()
    s = StateStore(d)
    check("空目录：读到空段，不落盘", (s.section("weekly"), sorted(p.name for p in d.iterdir())), ({}, []))
    s.set("weekly", "garden", {"done_week": "2026-W37"})
    check("登记过的能写，落盘了（另开只读实例从 state.db 读回），不再导出 state.json",
          (s.get("weekly", "garden"), StateStore(d, read_only=True).get("weekly", "garden"), (d / "state.json").exists()),
          ({"done_week": "2026-W37"}, {"done_week": "2026-W37"}, False))
    try:
        s.set("weekly", "made_up", 1)
        check("未登记键被拒", False, True)
    except KeyError as e:
        check("未登记键被拒", "没在字段表里登记" in str(e), True)
    s.set("marks", "report:2026-09-07", "2026-09-07T22:00:00")
    check("通配键", s.get("marks", "report:2026-09-07"), "2026-09-07T22:00:00")
    s.pop("weekly", "garden")
    check("pop", s.get("weekly", "garden"), None)
    s2 = StateStore(d)
    check("另一个实例看到同一份（按 mtime 重读）", s2.get("marks", "report:2026-09-07"), "2026-09-07T22:00:00")
    s2.set("versions", "okww", "v3.6.7")
    check("第一个实例也看到", s.get("versions", "okww"), "v3.6.7")

    d2 = tmpdir()
    (d2 / "garden.json").write_text(json.dumps({"done_week": "2026-W36"}), encoding="utf-8")
    (d2 / "okww-version.txt").write_text("v3.6.7", encoding="utf-8")
    (d2 / "report-2026-09-06.sent").write_text("", encoding="utf-8")
    t2 = StateStore(d2)
    check("旧散文件不再迁入：值没进状态库",
          (t2.get("weekly", "garden"), t2.get("versions", "okww"), t2.get("marks", "report:2026-09-06")), (None, None, None))
    check("旧文件原样留着，不改名", sorted(p.name for p in d2.iterdir()),
          ["garden.json", "okww-version.txt", "report-2026-09-06.sent"])

    d3 = tmpdir()
    u = StateStore(d3)
    for k, v in (("report:2026-09-06", True), ("interim:2026-09-06", "7"), ("interim:2026-09-05", ""),
                 ("banner:明日方舟-202609041200", True)):
        u.set("marks", k, v)
    u.set("queues", "pending", {"MaaEnd|endfield": {"run_id": "x"}})
    st = State(d3)
    check("State 读回来的语义没变：report_sent / interim_covered（旧空标记不再重播）",
          (st.report_sent("2026-09-06"), st.report_sent("2026-09-07"), st.interim_covered("2026-09-06"),
           st.interim_covered("2026-09-05"), st.interim_covered("2026-09-07")), (True, False, 7, 10**6, 0))
    # A non-numeric marker for a day still being judged suppresses every further interim that day,
    # so it is said - once, since the interim check runs every tick.
    cw = warns("ark.core")

    def said():
        return len([ln for ln in cw.lines if "interim:2026-09-08" in ln])
    st.store.set("marks", "interim:2026-09-08", "abc")
    check("非数字标记仍按「已发、条数不详」，说一声，只说一次",
          ([st.interim_covered("2026-09-08") for _ in range(3)], said()), ([10**6] * 3, 1))
    st.store.set("marks", "interim:2026-09-08", "3")
    check("改好后照常", st.interim_covered("2026-09-08"), 3)
    st.store.set("marks", "interim:2026-09-08", "")
    st.interim_covered("2026-09-08")
    check("又坏了再说一次", said(), 2)
    check("卡池、告警队列", (st.banner_announced("明日方舟-202609041200"), st.load_pending()),
          (True, {"MaaEnd|endfield": {"run_id": "x"}}))
    st.mark_report_sent("2026-09-07")
    check("写完能读回", st.report_sent("2026-09-07"), True)

    # state.db unreadable: fail-closed, copied aside before anything can overwrite it, never wiped.
    d6 = tmpdir()
    SS._SWEPT.clear()
    SS._CORRUPT_SAID.clear()
    broken1 = b"NOT-A-SQLITE-DB weekly garden 2026-W4"
    (d6 / SS.DB_FILE).write_bytes(broken1)
    os.utime(d6 / SS.DB_FILE, (1_790_000_000, 1_790_000_000))
    sw = warns("ark.statestore")

    def raises(fn):
        try:
            fn()
        except SS.StateCorruptError:
            return True
        return False
    check("损坏状态库读失败必须 fail-closed 抛 StateCorruptError", raises(lambda: StateStore(d6).section("weekly")), True)
    copies = sorted(d6.glob("state.db.corrupt-*"))
    check("另存了一份原样，日志记录了另存文件名",
          (len(copies), copies and copies[0].read_bytes(), any(copies[0].name in ln for ln in sw.lines) if copies else False),
          (1, broken1, True))
    check("损坏状态库写操作 fail-closed 拒绝覆写清盘", raises(lambda: StateStore(d6).set("versions", "okww", "v3.6.7")), True)
    check("损坏原文件未被覆写", (d6 / SS.DB_FILE).read_bytes(), broken1)
    (d6 / SS.DB_FILE).write_bytes(b"{bad")
    os.utime(d6 / SS.DB_FILE, (1_790_000_100, 1_790_000_100))
    raises(lambda: StateStore(d6).get("versions", "okww"))
    check("又坏了（新的 mtime）再存一份", len(list(d6.glob("state.db.corrupt-*"))), 2)

    # Another instance just wrote with the same mtime: not read from the old cache; the copy is deep.
    d7 = tmpdir()
    a, b = StateStore(d7), StateStore(d7)
    a.set("updates", "queue_skips", [{"script": "MAA"}])
    check("b 先读一遍", b.get("updates", "queue_skips"), [{"script": "MAA"}])
    st7 = (d7 / SS.DB_FILE).stat()
    a.set("updates", "queue_skips", [])
    os.utime(d7 / SS.DB_FILE, ns=(st7.st_atime_ns, st7.st_mtime_ns))     # the same mtime as b's copy
    check("a 写过之后，b 读到的是新的（不是 mtime 相同的旧缓存）", b.get("updates", "queue_skips"), [])
    c = StateStore(d7)
    c.set("updates", "queue_skips", [{"script": "OK-WW"}])
    c.section("updates")["queue_skips"].append({"script": "MaaEnd"})
    check("改写副本里的列表，不动缓存", c.get("updates", "queue_skips"), [{"script": "OK-WW"}])


def _part_state_read_lock():  # noqa: C901
    """state.db reads a Windows lock refuses, and alarm day marks written by two writers:
    no alarm pushed twice, no mark lost, no relay state lost."""
    import sqlite3

    from _fakes import Grab
    from ark_relay.core import statestore
    from ark_relay.core.statestore import StateStore
    from ark_relay.features import handle

    DAY = "2026-10-08"
    MARK = f"alerted:{DAY}"
    REAL_OPEN_CONN = statestore._open_conn
    NO_WAITS = (0.0, 0.0, 0.0)
    LINES = Grab()                   # WARNING and up on ark.statestore: each line is a group message
    statestore.log.addHandler(LINES)

    class read_fails:
        """Refuse every state.db connection, as a Windows lock / IO error does."""
        def __init__(self, exc=None):
            self.exc = exc or PermissionError(13, "state.db being scanned (test)")
            self.tries = 0

        def __enter__(self):
            self.waits = statestore.LOCK_WAITS
            statestore.LOCK_WAITS = NO_WAITS

            def _open(db_path, *a, **kw):
                self.tries += 1
                raise self.exc
            statestore._open_conn = _open
            return self

        def __exit__(self, *a):
            statestore._open_conn = REAL_OPEN_CONN
            statestore.LOCK_WAITS = self.waits

    class Eng:
        """What unresolved.send and daymarks use of the engine: one long-lived store."""
        def __init__(self, d):
            self.state = SimpleNamespace(dir=d, store=StateStore(d))
            self.notifier = SimpleNamespace(sent=[])
            self.notifier.send = lambda title, body="", alert=False, **kw: self.notifier.sent.append(title) or []

        def _already_alerted(self, day, key):
            return handle._already_alerted(self, day, key)

        def _mark_alerted(self, day, key):
            return handle._mark_alerted(self, day, key)

    def forget(d):
        """This process has read nothing of `d` yet (a relay just started)."""
        getattr(statestore, "_LAST_GOOD", {}).pop(str(d / statestore.DB_FILE), None)
        getattr(statestore, "_UNREAD", {}).pop(str(d / statestore.DB_FILE), None)

    def folder(data=None):
        """A state folder whose state.db holds `data` ({section: {key: value}}), unread by this process."""
        d = tmpdir()
        if data is not None:
            statestore._open_conn(d / statestore.DB_FILE, init=True).close()
            seed = StateStore(d)
            for sec, kv in data.items():
                for k, v in kv.items():
                    seed.set(sec, k, v)
            forget(d)
        return d

    def bump(d, by=5):
        """Move the file's mtime on, as an outside write does."""
        p = d / statestore.DB_FILE
        os.utime(p, (p.stat().st_atime, p.stat().st_mtime + by))

    def on_disk(d):
        return StateStore(d)._load(fresh=True)

    def corrupt_copies(d):
        return sorted(p.name for p in d.glob(statestore.DB_FILE + ".corrupt-*"))

    def item1a():
        d = folder()
        eng = Eng(d)
        title = "明日方舟 没跑成（test）"
        check("first push goes out", handle.send(eng, DAY, "未解决", "run-1", title, "body"), True)
        StateStore(d).set("versions", "okww", "v9")     # another writer: the file's mtime moves on
        bump(d)
        with read_fails():
            again = handle.send(eng, DAY, "未解决", "run-1", title, "body")
            marked = handle._already_alerted(eng, DAY, handle._key("未解决", "run-1"))
        check("state.db locked: the replayed record is not pushed again, its day mark still reads as sent",
              (again, eng.notifier.sent.count(title), marked), (True, 1, True))
        check("a healthy file a lock refused is not copied aside", corrupt_copies(d), [])
        check("first read refusal logs one ERROR straight to group",
              (len(LINES.lines), "读不出来" in LINES.lines[0] if LINES.lines else False), (1, True))
        check("the lock gone, the next read sees what the other writer wrote",
              eng.state.store.get("versions", "okww"), "v9")

    def item1b():
        d = folder({"marks": {MARK: ["k"]}, "modes": {"debug_until": "2026-10-08 23:00"}})
        cold = StateStore(d)
        forget(d)
        cold._data = None
        raised = ""
        with read_fails() as lock:
            try:
                cold.get("marks", MARK)
            except statestore.StateCorruptError:
                raised = "StateCorruptError"
        check("a never-read locked state.db fails closed with StateCorruptError, after waiting the lock out",
              (raised, lock.tries), ("StateCorruptError", len(NO_WAITS) + 1))
        check("the lock gone, the same instance reads the file (nothing cached from the lock), not copied aside",
              (cold.get("marks", MARK), corrupt_copies(d)), (["k"], []))
        check("first refusal logs one ERROR", len(LINES.lines), 1)

    def item1c():
        d = folder({"marks": {MARK: ["k"]}, "modes": {"skip_next_shutdown": True}})
        StateStore(d).get("marks", MARK)                # read once in this process
        bump(d)
        with read_fails() as lock:
            got = (StateStore(d).get("marks", MARK), StateStore(d).get("modes", "skip_next_shutdown"))
        check("a store built per call answers with what this process read last", got, (["k"], True))
        check("first refusal waits LOCK_WAITS, second skips sleep while refusal run is active",
              lock.tries, len(NO_WAITS) + 2)

    def item1d():
        d = folder({"marks": {MARK: ["k"]}, "weekly": {"garden": {"done_week": "2026-W41"}}})
        store = StateStore(d)
        store.get("marks", MARK)
        bump(d)
        raised = ""
        try:
            with read_fails(OSError(5, "Input/output error (test)")):
                store.set("versions", "okww", "v9")
        except OSError as exc:
            raised = type(exc).__name__
        disk = on_disk(d)
        check("a write whose read meets another OSError raises, leaves everything on file, not copied aside",
              (raised, (disk["marks"], disk["weekly"], disk["versions"]), corrupt_copies(d)),
              ("OSError", ({MARK: ["k"]}, {"garden": {"done_week": "2026-W41"}}, {}), []))

    def item1e():
        d = folder()
        other = sqlite3.connect(str(d / statestore.DB_FILE))
        other.execute("CREATE TABLE notkv (x)")
        other.commit()
        other.close()
        (d / (statestore.DB_FILE + "-wal")).write_bytes(b"fake-wal")
        (d / (statestore.DB_FILE + "-shm")).write_bytes(b"fake-shm")
        try:
            StateStore(d).get("marks", MARK)
            got = "NO_ERROR"
        except statestore.StateCorruptError:
            got = "StateCorruptError"
        check("state.db that is SQLite but holds no kv table fails closed with StateCorruptError", got,
              "StateCorruptError")
        copies = corrupt_copies(d)
        check("db + wal + shm are all copied aside before anything overwrites them",
              (len(copies), any(c.endswith("-wal") for c in copies), any(c.endswith("-shm") for c in copies)),
              (3, True, True))

    def item2():
        d = folder({"marks": {}})
        one, two = Eng(d), Eng(d)
        one.state.store.get("marks", MARK)              # one's cached copy: no marks yet
        m0 = (d / statestore.DB_FILE).stat().st_mtime
        two._mark_alerted(DAY, "b")
        os.utime(d / statestore.DB_FILE, (m0, m0))      # the second write lands within the clock's resolution
        one._mark_alerted(DAY, "a")
        check("two writers marking the same day: both marks are on file, each reads both back",
              (sorted(on_disk(d)["marks"].get(MARK) or []), one._already_alerted(DAY, "b"), two._already_alerted(DAY, "a")),
              (["a", "b"], True, True))

    for title, fn in (("1a: state.db locked after an alarm went out: not pushed again", item1a),
                      ("1b: the first read of state.db locked", item1b),
                      ("1c: a store built per call while state.db is locked", item1c),
                      ("1d: a write whose read meets an OSError other than a lock", item1d),
                      ("1e: state.db that is SQLite but not the relay's table", item1e),
                      ("2: two writers marking one day's alarms", item2)):
        print(f"\n[{title}]")
        LINES.lines.clear()
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            check(f"{title}: ran to the end", f"{type(exc).__name__}: {exc}", "")
        finally:
            statestore._open_conn = REAL_OPEN_CONN


def _part_state_unread():
    """Reads put off with nothing to bring them back: each wakes the main loop again."""
    import logging
    import sqlite3
    import time as _time
    from datetime import datetime, timedelta

    TMP = tmpdir()
    AUTOMAS = TMP / "AUTO-MAS"
    write_mas_yaml(AUTOMAS, queues=[], scripts=[])
    (TMP / "history").mkdir()
    os.environ.update(ARK_HISTORY_DIR=str(TMP / "history"), ARK_AUTOMAS_DIR=str(AUTOMAS),
                      ARK_STATE_DIR=str(TMP / "state"), SERVERCHAN_KEY="", **_NO_PUSH)
    from _fakes import Rows
    from ark_relay.core import collector, statestore
    from ark_relay.core import engine as eng
    from ark_relay.core.config import SERVER_TZ, Config
    from ark_relay.core.ledger import State
    from ark_relay.features import errwatch, needtable

    rows = Rows()
    statestore.log.addHandler(rows)
    statestore.log.setLevel(logging.DEBUG)
    # errwatch's handler sits on the "ark" logger: what reaches it there is what the group hears.
    at_errwatch = []
    _ark_rows = Rows()
    _ark_rows.emit = lambda r: at_errwatch.append(r.levelname) if r.name == statestore.log.name else None
    logging.getLogger(errwatch.ARK).addHandler(_ark_rows)
    clock = [1000.0]
    statestore.time = SimpleNamespace(monotonic=lambda: clock[0], sleep=lambda s: None, time=_time.time)
    REAL_OPEN = statestore._open_conn
    lock = {"on": False, "tries": 0}

    def guarded_open(db_path, *a, **kw):
        if lock["on"] and Path(db_path).name == statestore.DB_FILE:
            lock["tries"] += 1
            raise PermissionError(13, "being used by another process (test)")
        return REAL_OPEN(db_path, *a, **kw)
    statestore._open_conn = guarded_open

    def errors():
        return [lv for lv, _ in rows.rows if lv != "DEBUG"]

    d = tmpdir() / "state"
    st = statestore.StateStore(d)
    st.update("weekly", "garden", lambda _: {"done_week": "2026-W45"})
    path = d / statestore.DB_FILE
    # Unreadable: the first refusal pushes one ERROR at once, reads get the last copy, writes raise.
    rows.rows.clear()
    lock.update(on=True, tries=0)
    check("新建的实例读不出来：拿到的是上次读到的那份", statestore.StateStore(d).get("weekly", "garden"),
          {"done_week": "2026-W45"})
    check("记下了从什么时候开始读不出来", statestore.refused_since(path), 1000.0)
    check("首次拒读立刻一条 ERROR（同时记 DEBUG 详情，不等 10 分钟），立刻到了 errwatch 挂的 logger（直推群）",
          (errors(), at_errwatch.count("ERROR")), (["ERROR"], 1))
    raised = ""
    try:
        st.update("weekly", "garden", lambda _: {"done_week": "2026-W46"})
    except OSError as exc:
        raised = type(exc).__name__
    check("写不进去就报错（不拿空的盖上去）", raised, "PermissionError")
    lock["tries"] = 0
    st.get("weekly", "garden")
    check("读不出来期间每次读都再去读主库（不用过期缓存），同一段拒读里不重复发第二条 ERROR",
          (lock["tries"], errors()), (1, ["ERROR"]))
    check("重读间隔为 45 秒", statestore.UNREAD_RETRY_S, 45)
    clock[0] = 1000.0 + 1800
    st.get("weekly", "garden")
    check("过了 30 分钟：同一段拒读里仍只有首条 ERROR", errors().count("ERROR"), 1)
    lock["on"] = False
    rows.rows.clear()
    check("读回来了：读得到，不再记着读不出来",
          (st.get("weekly", "garden"), statestore.refused_since(path)), ({"done_week": "2026-W45"}, None))
    check("一条 INFO，说持续了多久、之前报过", [(lv, "30 分钟" in m and "已报过" in m) for lv, m in rows.rows], [("INFO", True)])
    st.update("weekly", "garden", lambda _: {"done_week": "2026-W46"})
    check("又写得进去", statestore.StateStore(d).get("weekly", "garden"), {"done_week": "2026-W46"})
    lock["on"] = True
    clock[0] = 5000.0
    rows.rows.clear()
    statestore.StateStore(d).get("weekly", "garden")
    check("再锁住：新的一段从这次算起且立刻再报一条 ERROR",
          (statestore.refused_since(path), errors().count("ERROR")), (5000.0, 1))
    lock["on"] = False
    st.get("weekly", "garden")

    def build(state_dir=None):
        cfg = Config()
        cfg.state_dir = tmpdir()
        e = eng.Engine(cfg, source=SimpleNamespace(fetch=lambda seen: []), state=State(cfg.state_dir),
                       notifier=SimpleNamespace(send=lambda *a, **k: False))
        e._scripts_running = lambda: False
        cfg.state_dir = state_dir or cfg.state_dir
        return e

    NOW = datetime(2026, 11, 8, 10, 0, tzinfo=SERVER_TZ)
    e = build()

    def reread():
        return "重读 state.json" in (e.next_deadline(NOW) or (None, ""))[1]
    check("主循环：读得到时没有重读的闹钟", reread(), False)
    e.state.store.update("weekly", "garden", lambda _: {"done_week": "2026-W45"})
    lock["on"] = True
    statestore.StateStore(e.cfg.state_dir).get("weekly", "garden")
    check("读不出来时：45 秒后重读", e.next_deadline(NOW), (NOW + timedelta(seconds=45), "重读 state.json"))
    lock["on"] = False
    e.state.store.get("weekly", "garden")
    check("读回来后闹钟就没了", reread(), False)
    statestore._open_conn = REAL_OPEN

    # The demand table: the day's first try failed, the main loop is woken 30 min later to retry.
    needtable._running.clear()
    nd = tmpdir()
    check("今天还没建过：没有这个闹钟", needtable.next_moment(nd, NOW), None)

    def tried(**done):
        (nd / needtable.MARK).write_text(json.dumps({"day": "2026-11-08", "ok": False, "skip": False, "tries": 1,
                                                     "last_at": (NOW - timedelta(minutes=5)).isoformat(), **done}),
                                         encoding="utf-8")
    tried()
    RETRY = (NOW + timedelta(minutes=25), "终末地需求表当天第二次重算")
    check("第一次没成：失败后 30 分钟", needtable.next_moment(nd, NOW), RETRY)
    check("到点之后不再给过去的时刻（这一轮就会去试）", needtable.next_moment(nd, NOW + timedelta(minutes=26)), None)
    check("next_deadline 里有这个闹钟", build(nd).next_deadline(NOW), RETRY)
    for done in ({"ok": True}, {"skip": True}, {"tries": 2}, {"day": "2026-11-07"}):
        tried(**done)
        check(f"不用再试（{done}）：没有闹钟", needtable.next_moment(nd, NOW), None)
    needtable._running.update(thread=SimpleNamespace(is_alive=lambda: True), day="2026-11-08", count=1)
    check("正在建：最晚 30 分钟后看一眼", needtable.next_moment(nd, NOW),
          (NOW + timedelta(minutes=30), "看终末地需求表重算完没有"))
    needtable._running.clear()

    # AUTO-MAS records: a missing log waiting to be recorded, history.db unreadable: both wake the loop.
    collector._put_off.clear()
    collector._db_fail_streak[0] = 0
    check("没有等着的：没有闹钟", collector.next_moment(NOW), None)
    collector._put_off.extend([(NOW + timedelta(seconds=s)).timestamp() for s in (90, 30, -5)])
    check("缺日志的：最早那条到点时（过去的不算）", collector.next_moment(NOW),
          (NOW + timedelta(seconds=30), "补记缺日志的运行记录"))
    collector._put_off.clear()
    collector._db_fail_streak[0] = 1
    DB = (NOW + timedelta(seconds=45), "重读 AUTO-MAS 的 history.db")
    check("history.db 读不了：45 秒后再读，next_deadline 里有它", (collector.next_moment(NOW), build().next_deadline(NOW)),
          (DB, DB))
    collector._db_fail_streak[0] = 0
    hist = TMP / "mas2" / "history"
    hist.mkdir(parents=True)
    db2 = TMP / "mas2" / "data" / "history.db"
    db2.parent.mkdir(parents=True)
    con2 = sqlite3.connect(db2)
    con2.execute("CREATE TABLE records (id TEXT, time TEXT, date TEXT, username TEXT, "
                 "script_name TEXT, message TEXT, data TEXT, log_path TEXT, timestamp REAL)")
    con2.execute("INSERT INTO records VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                 ("rid-young", "2026-11-08T10:00:00", "2026-11-08", "arknights", "MAA",
                  "Success!", "{}", "2026-11-08/rid-young/0.log", 1.0))
    con2.commit()
    con2.close()
    collector._db_log_missing.clear()
    before_scan = datetime.now(tz=SERVER_TZ).timestamp()
    collector.scan(hist, set())
    check("扫到一条没日志的新记录：记下它约 120 秒后补记",
          (len(collector._put_off), abs((collector._put_off[0] - before_scan) - 120) < 5), (1, True))
    log_p = hist / "2026-11-08" / "rid-young" / "0.log"
    log_p.parent.mkdir(parents=True, exist_ok=True)
    log_p.write_text("", encoding="utf-8")
    collector.scan(hist, set())
    check("日志来了：不再等", collector._put_off, [])


def _part_atomic_write():
    """State files are written only through config.atomic_write_* (fsync + replace), never in place."""
    import re

    ROOT = Path(__file__).resolve().parents[1]
    cfg = (ROOT / "ark_relay" / "core" / "config.py").read_text(encoding="utf-8")
    body = cfg[cfg.index("def atomic_write_bytes"):] if "def atomic_write_bytes" in cfg else ""
    body = body[:body.index("\ndef ", 1)] if "\ndef " in body[1:] else body
    check("config.atomic_write_bytes exists, fsyncs and uses os.replace",
          ("def atomic_write_bytes" in cfg, "os.fsync" in body, "os.replace" in body), (True, True, True))
    offenders = []          # nowhere else a hand-written 「.tmp then replace」 pair
    for p in sorted(p for p in (ROOT / "ark_relay").rglob("*.py") if "okww_files" not in p.parts) + \
            [ROOT / "app_main.py", ROOT / "boot_stages.py"]:
        if p.name == "config.py":
            continue
        src = p.read_text(encoding="utf-8")
        for m in re.finditer(r'^\s*(\w+)\s*=\s*.*with_suffix\([^\n]*\.tmp', src, re.M):
            if re.search(rf"\b(os\.replace\(\s*{m.group(1)}|{m.group(1)}\.replace\()", src[m.end():m.end() + 600]):
                offenders.append(f"{p.name}:{src[:m.start()].count(chr(10)) + 1}")
    check("没有别处再手抄原子写", offenders, [])
    # A state file the relay reads back, half-written by a power cut, reads as empty (failure streaks
    # reset, sent markers lost, pushes repeated): these writers must not overwrite in place.
    # Appends (open "a" / "ab") are allowed: a cut loses at most the last line.
    DIRECT = re.compile(r"\.write_text\(|\.write_bytes\(|\bopen\([^)\n]*[\"'](?:w|wb|w\+|wb\+|x|xb)[\"']")
    ATOMIC = re.compile(r"atomic_write_(text|bytes)\(")

    def src_of(name):
        return (ROOT / name).read_text(encoding="utf-8")

    def direct(name):
        return [f"{name}:{src_of(name)[:m.start()].count(chr(10)) + 1}" for m in DIRECT.finditer(src_of(name))]
    for name in ("annihilation.py", "weeklyboss.py", "preupdate.py"):
        check(f"features/{name} 走的是共用实现", bool(ATOMIC.search(src_of(f"ark_relay/features/{name}"))), True)
    check("core/desktop.py 走的是共用实现", bool(ATOMIC.search(src_of("ark_relay/core/desktop.py"))), True)
    for name in ("collect_retry", "report", "phone", "errwatch", "evidence", "banners"):
        name = f"ark_relay/features/{name}.py"
        check(f"{name} has no direct state-file overwrite and writes via atomic_write_*",
              (direct(name), bool(ATOMIC.search(src_of(name)))), ([], True))
    check("boot_stages.py has no direct state-file overwrite", direct("boot_stages.py"), [])


def _part_state_pending():
    """Saving and loading the alarms still to push (once untested, it broke in production)."""
    from datetime import datetime, timedelta

    from ark_relay.core.collector import payload_to_record, record_to_payload
    from ark_relay.core.config import SERVER_TZ, RunRecord
    from ark_relay.core.ledger import State

    check("save_pending 是普通函数，不是 property（09-08 那次的原形）",
          (type(State.__dict__["save_pending"]).__name__, isinstance(State.__dict__["save_pending"], property)),
          ("function", False))
    now = datetime.now(tz=SERVER_TZ)
    rec = RunRecord(run_id="2026-09-08/wuwa/OK-WW-05-22-26", script="OK-WW", user="wuwa",
                    started=now - timedelta(minutes=10), finished=now, ok=False, failed_tasks=["任务执行：某个错"], raw={})
    d = tmpdir()
    st = State(d)
    st.save_pending({"pending": [record_to_payload(rec)], "recovered": []})
    back = State(d).load_pending()
    check("存进去、另起一个实例读回来，内容一样（条数、run_id、recovered 空）",
          (len(back.get("pending") or []), back["pending"][0]["run_id"], back.get("recovered")),
          (1, "2026-09-08/wuwa/OK-WW-05-22-26", []))
    r2 = payload_to_record(back["pending"][0])
    check("读回来能还原成记录，告警才发得出去", (r2.script, r2.failed_tasks, r2.ok), ("OK-WW", ["任务执行：某个错"], False))
    st.save_pending({"pending": [], "recovered": []})
    check("空的也存得下：清空后读回来是空的", State(d).load_pending(), {"pending": [], "recovered": []})
    check("没存过时读回空字典，不抛异常", State(tmpdir()).load_pending(), {})


def _part_statestore_threads():
    """Two threads writing state.db must not lose each other's key."""
    import threading
    import time

    from ark_relay.core import config, statestore
    from ark_relay.core.statestore import StateStore

    d = tmpdir()
    StateStore(d).set("queues", "phone_seen", [])
    real_read = statestore._read_kv
    errors: list = []

    def racing(first_write, second):
        """Run `first_write` with its read inside the transaction slowed down once, so that a second
        thread (`second`) writes in between."""
        other: list = []

        def slow_read(conn):
            if not other:
                def phone_thread():
                    try:
                        second()
                    except Exception as exc:  # noqa: BLE001
                        errors.append(exc)
                other.append(threading.Thread(target=phone_thread))
                other[0].start()
                time.sleep(0.3)          # the phone thread gets every chance to write now
            return real_read(conn)
        statestore._read_kv = slow_read
        try:
            first_write()
        finally:
            statestore._read_kv = real_read
        other[0].join(5)
        return StateStore(d)

    s = racing(lambda: StateStore(d).set("modes", "debug_until", "2026-10-13 21:10"),
               lambda: StateStore(d).set("queues", "phone_seen", ["ntfy-1"]))
    check("a second writer between the first's read and write: both keys are there, no writer raised",
          (s.get("modes", "debug_until"), s.get("queues", "phone_seen"), errors),
          ("2026-10-13 21:10", ["ntfy-1"], []))
    s = racing(lambda: StateStore(d).pop("modes", "debug_until"),
               lambda: StateStore(d).set("queues", "phone_seen", ["ntfy-2"]))
    check("pop is under the same lock: the popped key is gone, the other thread's write survived",
          (s.get("modes", "debug_until"), s.get("queues", "phone_seen")), (None, ["ntfy-2"]))

    # Two writes of the same file never share a temp file.
    d2 = tmpdir()
    target = d2 / "errwatch-queue.json"
    real_fsync = config.os.fsync
    inner_err: list = []
    nested = []

    def fsync_then_second_write(fd):
        real_fsync(fd)
        if not nested:          # a second writer of the same path while the first one's temp file is open
            nested.append(1)
            try:
                config.atomic_write_bytes(target, b'{"b": 1}')
            except OSError as exc:
                inner_err.append(exc)
    config.os.fsync = fsync_then_second_write
    outer_err = None
    try:
        config.atomic_write_bytes(target, b'{"a": 1}')
    except OSError as exc:
        outer_err = exc
    finally:
        config.os.fsync = real_fsync
    check("neither write failed, the last write wins whole, no temp file left behind",
          (inner_err, repr(outer_err) if outer_err else None, target.read_bytes(), sorted(p.name for p in d2.iterdir())),
          ([], None, b'{"a": 1}', ["errwatch-queue.json"]))

    # Temp files a kill or power cut left in the state folder are removed at the next start.
    d3 = tmpdir()
    names = ("state.json.abc123.tmp", "errwatch-queue.json.def456.tmp", "state.json.tmp",
             "errwatch-queue.json.xyz.tmp", "errwatch-queue.json")
    for n in names:
        (d3 / n).write_text("{", encoding="utf-8")
    stale = time.time() - statestore.STRAY_TMP_AGE_S - 60
    for n in (names[0], names[2], names[3]):
        os.utime(d3 / n, (stale, stale))
    statestore._SWEPT.discard(str(d3))
    statestore.StateStore(d3)
    check("stale temp files are gone; a fresh one (a live write) and the real file stay",
          sorted(p.name for p in d3.iterdir()), sorted([names[1], names[4]]))


def _part_alarm_hold_root_cure():
    """alarm_hold: preboot blackout, CAS, zombie re-lock, cross-boot rebuild, boot-imminent,
    ShutdownGuardWatch, audit_boot_alarm_hold (incl. 6008 with LRM), phone wake and boot backlog."""
    import logging
    import time as _time
    from datetime import datetime

    import boot_stages
    from ark_relay.core import notify, plan, texts
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.core.statestore import StateStore
    from ark_relay.features import modes, phone, procwatch, shutdown

    LOG = logging.getLogger("ark.test_shutdown")
    EV = '<Event xmlns="http://schemas.microsoft.com/win/2004/08/events/event"><System><EventID>{}</EventID>' \
         '<TimeCreated SystemTime="2026-11-24T{}.000Z"/></System>{}</Event>'
    sd = tmpdir()

    def t(h, m, s=0, d=24):
        return datetime(2026, 11, d, h, m, s, tzinfo=SERVER_TZ)

    for hh, mm, ss, want in ((8, 29, 59, False), (8, 30, 0, True), (8, 39, 59, True), (8, 40, 0, False),
                             (21, 10, 0, True), (21, 20, 0, False)):
        check(f"{hh:02}:{mm:02}:{ss:02} preboot blackout = {want}", modes.in_preboot_blackout(t(hh, mm, ss)), want)
    check("set_alarm_hold skipped in blackout", modes.set_alarm_hold(sd, "x", now=t(8, 35)), False)
    check("set_alarm_hold sets outside blackout",
          modes.set_alarm_hold(sd, "首次报警", now=t(10, 0), boot_at=t(8, 40).isoformat()), True)
    check("alarm_hold until=21:10", (modes.alarm_hold_info(sd, now=t(10, 5)) or {}).get("until"), "2026-11-24 21:10")
    check("same-boot second alarm preserves created_at",
          (modes.set_alarm_hold(sd, "二次报警", now=t(10, 10), boot_at=t(8, 40).isoformat()),
           modes.alarm_hold_info(sd, now=t(10, 15))["created_at"]), (True, t(10, 0).isoformat()))
    check("cross-boot alarm rebuilds created_at & boot_at",
          (modes.set_alarm_hold(sd, "新开机报警", now=t(10, 36), boot_at=t(10, 35).isoformat()),
           modes.alarm_hold_info(sd, now=t(10, 37))["created_at"], modes.alarm_hold_info(sd, now=t(10, 37))["boot_at"]),
          (True, t(10, 36).isoformat(), t(10, 35).isoformat()))
    check("CAS rejects stale expected_at",
          modes.clear_alarm_hold(sd, expected_at=t(10, 30).isoformat(), now=t(10, 40))[0], False)
    check("CAS clears with matching expected_at",
          modes.clear_alarm_hold(sd, expected_at=t(10, 38).isoformat(), now=t(10, 40))[0], True)
    check("late external alert_ts <= cleared_at rejected",
          modes.set_alarm_hold(sd, "迟到外部", now=t(10, 41), at=t(10, 36), external=True), False)
    check("new local alarm external=False still sets", modes.set_alarm_hold(sd, "新本地", now=t(10, 42), external=False), True)
    modes.mark_shutdown_skipped(sd, "2026-11-24:1", by_alarm=True)
    modes.set_debug(sd, off=True, release_skip=True)
    check("set_debug off preserves |alarm", modes.shutdown_skipped_raw(sd), "2026-11-24:1|alarm")
    old, in_win = modes.expire_alarm_hold_if_due(sd, now=t(21, 11))
    check("expired inside window pops |alarm", (bool(old), in_win, modes.shutdown_skipped_raw(sd)), (True, True, ""))
    StateStore(sd).set("modes", "alarm_hold", {"bad": 1})
    check("corrupt lock detected", (modes.alarm_hold_info(sd, now=t(11, 0)) or {}).get("corrupt"), True)
    check("clear cleans the corrupt lock", (modes.clear_alarm_hold(sd, now=t(11, 0))[0], modes.alarm_hold_raw(sd)),
          (True, None))

    saved_rdq = plan.recent_due_queues
    plan.recent_due_queues = lambda _d, _n, window_minutes=120: [{"name": "早班", "due": t(9, 0), "kinds": ["MAA"]},
                                                                 {"name": "晚班", "due": t(21, 30), "kinds": ["MAA"]}]
    eng_stub = SimpleNamespace(cfg=SimpleNamespace(automas_dir=None))
    for label, tm, want in (("08:37:59 not imminent", t(8, 37, 59), False), ("08:38:00 imminent", t(8, 38, 0), True),
                            ("08:40:00 imminent (no gap!)", t(8, 40, 0), True), ("08:41:00 imminent", t(8, 41, 0), True),
                            ("08:59:59 imminent", t(8, 59, 59), True), ("09:00:00 due reached", t(9, 0, 0), False),
                            ("21:18:00 imminent", t(21, 18, 0), True), ("21:20:00 imminent (no gap!)", t(21, 20, 0), True),
                            ("21:29:59 imminent", t(21, 29, 59), True)):
        check(label, bool(shutdown._boot_imminent(eng_stub, tm)), want)
    plan.recent_due_queues = saved_rdq

    # procwatch.ShutdownGuardWatch: a live 1074 is aborted once an alarm hold stands.
    sd2 = tmpdir()
    sent: list = []
    aborts: list = []

    class Notes:
        def send(self, title, body, *, alert=False, daily=False):
            sent.append((title, body, alert))
            return []
    xml_1074 = EV.format(1074, "02:30:00", '<EventData><Data>C:\\Windows\\System32\\shutdown.exe</Data><Data>PC</Data>'
                         '<Data>r</Data><Data>0x0</Data><Data>power off</Data><Data>手动测试</Data>'
                         '<Data>PC\\Admin</Data></EventData>')
    xml_1075 = EV.format(1075, "02:30:05", "")
    check("shutdown_requested parses param6 comment", (procwatch.shutdown_requested([xml_1074]) or {}).get("comment"),
          "手动测试")
    w = procwatch.ShutdownGuardWatch(sd2, SimpleNamespace(_abort_power_off=lambda: aborts.append(1) or 0), Notes())
    w.start(subscribe=False)
    try:
        w._q.put(("xml", xml_1074))
        _time.sleep(0.05)
        check("1074 without hold does not abort yet", len(aborts), 0)
        shutdown.on_alarm_hold()
        _time.sleep(0.08)
        check("alarm_hold signal aborts the pending 1074, pushes ALARM_SHUTDOWN_ABORTED",
              (len(aborts), sent and sent[0][0]), (1, texts.ALARM_SHUTDOWN_ABORTED))
        w._q.put(("xml", xml_1074))
        w._q.put(("xml", xml_1075))
        _time.sleep(0.05)
        shutdown.on_alarm_hold()
        _time.sleep(0.05)
        check("1075 cleared pending 1074", len(aborts), 1)
        modes.set_alarm_hold(sd2, "故障在身", now=t(11, 0))
        StateStore(sd2).set("modes", "alarm_hold", {      # until far ahead: alarm_hold_info reads the wall clock
            "until": "2099-12-31 21:10", "boot": "2099-12-31 21:20", "reason": "故障在身",
            "created_at": "2026-11-24T11:00:00+08:00", "at": "2026-11-24T11:00:00+08:00", "boot_at": ""})
        w._q.put(("xml", xml_1074))
        _time.sleep(0.08)
        check("1074 during active hold aborts immediately", len(aborts), 2)
    finally:
        w.stop()

    # boot_stages.audit_boot_alarm_hold: an early 1074, a 6008 (with LRM marks) after / before until.
    sent.clear()
    snap1 = {"until": "2026-11-24 21:10", "boot": "2026-11-24 21:20", "reason": "鸣潮故障",
             "created_at": "2026-11-24T10:00:00+08:00", "at": "2026-11-24T10:00:00+08:00",
             "boot_at": "2026-11-24T08:40:00+08:00"}
    xml_6005 = EV.format(6005, "13:20:00", "")

    def ev6008(cut):
        return EV.format(6008, "13:20:10", f'<EventData><Data>\u200e{cut}</Data>'
                                           '<Data>\u200e2026/\u200e11/\u200e24</Data></EventData>')

    def audit(snap, events, d=None):
        d = d or tmpdir()
        sent.clear()
        StateStore(d).set("modes", "alarm_hold", snap)
        modes._BOOT_HOLD_SNAP = dict(snap) if d == sd3 else modes.alarm_hold_raw(d)
        shutdown.shutdown_event_xml = events
        boot_stages.audit_boot_alarm_hold(SimpleNamespace(state_dir=d), Notes(), LOG)
        return d
    sd3 = tmpdir()
    shutdown._boot_time = lambda _e, _n=None: t(21, 20)
    try:
        d = audit(snap1, lambda w, ids: [xml_6005, xml_1074] if 1074 in ids else [], sd3)
        check("prior boot shut down at 10:30 before until: ALARM_EARLY_SHUTDOWN, prior hold cleared",
              ([x[0] for x in sent], modes.alarm_hold_raw(d)), ([texts.ALARM_EARLY_SHUTDOWN], None))
        d = audit(snap1, lambda w, ids: [xml_6005] if 1074 in ids else [ev6008("21:15:03")], sd3)
        check("6008 after until with LRM: no false alarm, the stale hold still cleared",
              (sent, modes.alarm_hold_raw(d)), ([], None))
        audit(snap1, lambda w, ids: [xml_6005] if 1074 in ids else [ev6008("10:30:00")], sd3)
        check("6008 before until reports ALARM_EARLY_SHUTDOWN", [x[0] for x in sent], [texts.ALARM_EARLY_SHUTDOWN])
        # 12-06 P0 regression: a corrupt snap at bootstrap must not wipe a real boot alarm's newer valid lock.
        sd4 = tmpdir()
        sent.clear()
        StateStore(sd4).set("modes", "alarm_hold", {"until": "坏掉的值"})
        modes._BOOT_HOLD_SNAP = modes.alarm_hold_raw(sd4)
        now4 = datetime.now(SERVER_TZ)
        check("boot alarm replaces corrupt hold with valid lock", modes.set_alarm_hold(sd4, "自更新失败", now=now4, at=now4), True)
        boot_stages.audit_boot_alarm_hold(SimpleNamespace(state_dir=sd4), Notes(), LOG)
        raw4 = modes.alarm_hold_raw(sd4)
        check("corrupt snap does NOT wipe newer valid lock written during boot",
              (isinstance(raw4, dict) and raw4.get("reason") == "自更新失败", bool(modes.alarm_hold_info(sd4)),
               StateStore(sd4).get("modes", "alarm_hold_cleared_at"), sent), (True, True, None, []))
        check("Mac external set_alarm_hold for same boot alarm still accepted",
              modes.set_alarm_hold(sd4, "自更新失败", now=now4, at=now4.isoformat(timespec="seconds"), external=True), True)
        d = audit({"until": "坏掉的值"}, lambda w, ids: [xml_6005] if 1074 in ids else [ev6008("10:30:00")])
        check("genuinely still-corrupt hold is cleared without cleared_at watermark and alerts",
              (modes.alarm_hold_raw(d), StateStore(d).get("modes", "alarm_hold_cleared_at"), [x[0] for x in sent]),
              (None, None, [texts.ALARM_EARLY_SHUTDOWN]))
    finally:
        modes._BOOT_HOLD_SNAP = None

    woke, receipts, pushed, notified = [], [], [], []
    phone._phone_execute(lambda b: (True, "故障留机锁已关闭"), SimpleNamespace(send=lambda *a, **k: notified.append(a)),
                         LOG, lambda why: pushed.append(why), lambda *a, **k: receipts.append(a),
                         {"action": "alarm_hold", "off": True, "internal": True}, "alarm_hold", None, True,
                         wake=lambda: woke.append(1))
    check("phone: internal off calls wake(), skips receipt, notify, push_state",
          (woke, receipts, notified, pushed), ([1], [], [], []))
    kept = phone.boot_backlog([
        {"action": "alarm_hold", "on": True, "_meta": {"ntfy_time": 100}},
        {"action": "alarm_hold", "off": True, "_meta": {"ntfy_time": 100}},
        {"action": "alarm_hold", "off": True, "expected_at": "2026-11-24T10:00:00+08:00", "_meta": {"ntfy_time": 100}},
    ], LOG, started=200.0)
    check("boot_backlog keeps only pre-boot off with expected_at", len(kept), 1)
    check("notify.is_hold_exempt covers emoji prefixes & cant_enter",
          (notify.is_hold_exempt(texts.ALARM_HOLD_EXPIRED), notify.is_hold_exempt(texts.cant_enter("MaaEnd")),
           notify.is_hold_exempt(texts.ROUND_INCOMPLETE)), (True, True, False))


def _part_statestore_stat_errors():
    """stat() transient / persistent OSError in _load(fresh=True): retried, raised, never wiping state.db."""
    from contextlib import contextmanager

    from ark_relay.core import statestore
    from ark_relay.core.statestore import StateStore

    REAL_STAT = Path.stat
    NO_WAITS = (0.0, 0.0, 0.0)

    def on_disk(d):
        return StateStore(d)._load(fresh=True)

    @contextmanager
    def stat_fails(target, fail_count, exc):
        """Path.stat of `target` raises `exc` for the first `fail_count` calls (<0: always)."""
        state = {"tries": 0, "fails": 0}

        def fake_stat(self, *a, **kw):
            if self == target:
                state["tries"] += 1
                if fail_count < 0 or state["tries"] <= fail_count:
                    state["fails"] += 1
                    raise exc
            return REAL_STAT(self, *a, **kw)
        real_waits = statestore.LOCK_WAITS
        Path.stat, statestore.LOCK_WAITS = fake_stat, NO_WAITS
        try:
            yield state
        finally:
            Path.stat, statestore.LOCK_WAITS = REAL_STAT, real_waits

    def raised(fn, exc_type):
        try:
            fn()
        except exc_type as exc:
            return type(exc).__name__
        return ""

    d = tmpdir()
    seed = {"modes": {"alarm_hold": {"until": "2026-11-26T20:00:00+08:00", "reason": "test"}},
            "weekly": {"garden": {"done_week": "2026-W48"}}, "marks": {"report:2026-11-26": "2026-11-26T22:00:00"},
            "queues": {"phone_seen": ["id-1"]}, "updates": {"preupdate": {"day": "2026-11-26"}},
            "versions": {"code": "20261126"}}
    store = StateStore(d)
    for sec, kv in seed.items():
        for k, v in kv.items():
            store.set(sec, k, v)
    HOLD = seed["modes"]["alarm_hold"]
    check("baseline read sees alarm_hold", store.get("modes", "alarm_hold"), HOLD)
    target = d / statestore.DB_FILE
    with stat_fails(target, -1, PermissionError(13, "antivirus lock on stat (test)")) as st:
        check("persistent stat PermissionError: a fresh write retries LOCK_WAITS + 1 times then raises",
              (raised(lambda: store.set("versions", "okww", "v9.9.9"), PermissionError), st["tries"]),
              ("PermissionError", len(NO_WAITS) + 1))
        check("no corrupt copy for a lock error, refused_since recorded, _LAST_GOOD not overwritten with {}",
              (list(d.glob("state.db.corrupt-*")), statestore.refused_since(target) is not None,
               statestore._LAST_GOOD[str(target)]["modes"]["alarm_hold"]), ([], True, HOLD))
        check("plain read while stat locked falls back to last good",
              StateStore(d).get("weekly", "garden"), {"done_week": "2026-W48"})
    check("disk state.db untouched (all sections preserved)", on_disk(d), seed)
    check("after lock clears, plain read recovers and clears refused_since",
          (store.get("weekly", "garden"), statestore.refused_since(target)), ({"done_week": "2026-W48"}, None))
    with stat_fails(target, 2, PermissionError(13, "brief stat lock (test)")) as st:
        store.set("versions", "okww", "v9.9.9")
        # 2 failed stat tries + 1 succeeded in _prepare_write_conn + 1 post-write stat in _finish_write
        check("transient lock failed twice, retried and succeeded", (st["fails"], st["tries"]), (2, 4))
    after = on_disk(d)
    check("transient recovery kept alarm_hold and wrote new key",
          (after["modes"].get("alarm_hold"), after["weekly"].get("garden"), after["versions"].get("okww")),
          (HOLD, seed["weekly"]["garden"], "v9.9.9"))
    with stat_fails(target, -1, OSError(5, "I/O error on stat (test)")) as st:
        check("non-lock OSError fails on first try and raises, without sleeping",
              (raised(lambda: store.update("queues", "phone_seen", lambda cur: [*(cur or []), "id-2"]), OSError),
               st["tries"]), ("OSError", 1))
    check("disk still intact after non-lock OSError", on_disk(d)["modes"]["alarm_hold"], HOLD)
    store.get("modes", "alarm_hold")  # clear _UNREAD after test
    d_new = tmpdir()
    s_new = StateStore(d_new)
    check("FileNotFoundError on a brand-new dir: reads empty and not refused",
          (s_new.section("weekly"), statestore.refused_since(d_new / statestore.DB_FILE)), ({}, None))
    s_new.set("versions", "okww", "v1.0.0")
    check("first write creates state.db", on_disk(d_new)["versions"]["okww"], "v1.0.0")


def _part_override_audit_fail_closed():
    """A shutdown let past the guard (ARK_SHUTDOWN_OVERRIDE) must leave its OVERRIDE line; when the line
    cannot be written the override is refused (exit 5), never let through without a trace."""
    import importlib.util
    import subprocess

    lib = Path(__file__).resolve().parents[2] / "scripts" / "mac" / "lib"
    spec = importlib.util.spec_from_file_location("shutdown_guard_ovr", lib / "shutdown_guard.py")
    sg = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(sg)
    d = tmpdir("sg-override-")
    (d / "not-a-dir").write_text("x", encoding="utf-8")
    bad_log = d / "not-a-dir" / "mac_actions.log"          # its parent is a file: the line cannot be written
    good_log = d / "logs" / "mac_actions.log"
    os.environ["ARK_ACTION_LOG"] = str(bad_log)
    check("写不进审计行：拒绝越过（log_override False，log-override 子命令退出 5）",
          (sg.log_override("test", "why"), sg.main(["log-override", "test", "why"])), (False, 5))
    os.environ["ARK_ACTION_LOG"] = str(good_log)
    check("写得进：放行并留痕", sg.log_override("test", "因为\n换行"), True)
    check("审计行带 OVERRIDE 和原因（换行压成空格）",
          "\ttest\tOVERRIDE 因为 换行" in good_log.read_text(encoding="utf-8").strip(), True)
    check("审计文件只给本人读写", oct(good_log.stat().st_mode & 0o777), "0o600")
    os.environ["ARK_ACTION_LOG"] = os.devnull
    check("ARK_ACTION_LOG=/dev/null 是调用方明说不留日志，不算失败", sg.log_override("test", "why"), True)
    # The bash side, ark_sg_check_local: an unwritable line returns 5 and never prints 「已越过」.
    script = (f'. "{lib}/shutdown-guard.sh"; ARK_SG_PYTHON="{sys.executable}"; '
              'ark_sg_check_local test-caller; echo "RC=$?"')
    for log, want_rc, want_said in ((bad_log, "RC=5", False), (good_log, "RC=0", True)):
        r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30,
                           env={**os.environ, "ARK_SHUTDOWN_OVERRIDE": "演练", "ARK_ACTION_LOG": str(log)})
        check(f"{log.name}@{log.parent.name}: {want_rc}",
              (r.stdout.strip().splitlines()[-1:], "shutdown guard overridden" in r.stderr), ([want_rc], want_said))
    os.environ["ARK_ACTION_LOG"] = os.devnull


def _part_debug_expiry_redecides():
    """R-06 (2026-10-06 replay): debug mode expiring wakes the engine (next_deadline), releases the
    |debug skip it ate and re-runs decide(), keeping a human skip_next_shutdown and |alarm intact."""
    from datetime import datetime, timedelta

    from ark_relay.core import engine as engine_mod
    from ark_relay.core import ledger as ledger_mod
    from ark_relay.core.config import SERVER_TZ, Config
    from ark_relay.core.statestore import StateStore
    from ark_relay.features import modes
    from ark_relay.features import shutdown as sd

    base = tmpdir("dbg-exp-")
    state_dir, mas_dir = base / "state", base / "automas"
    write_mas_yaml(mas_dir, queues=_shifts([("i1", {"ScriptId": "s1"})], (("q_am", "早班", "09:00"), ("q_pm", "晚班", "21:30"))),
                   scripts=[mas_script("s1", "MaaConfig", {"Info": {"Name": "MAA", "Path": "D:\\MAA-v5.1.0-win-x64"}})])
    cfg = Config(history_dir=base / "hist", state_dir=state_dir, automas_dir=mas_dir,
                 shutdown_after_run=True, shutdown_min_uptime=300)
    eng = engine_mod.Engine(cfg, SimpleNamespace(fetch=lambda seen: []), ledger_mod.State(state_dir),
                            SimpleNamespace(send=lambda *a, **k: []))
    eng._scripts_running = lambda: False
    eng._last_round_manual = lambda now, entries: False
    eng._unfinished_queues = lambda now, entries: []
    eng.state.report_sent = lambda d: True
    eng._handled_any = True
    issued = []
    eng._power_off = lambda: issued.append(1) or True
    real_now = datetime.now(tz=SERVER_TZ)
    day = datetime(2026, 10, 6, tzinfo=SERVER_TZ)     # boot 08:45, the shift finished 09:30

    def at(hh, mm):
        return day.replace(hour=hh, minute=mm)
    eng._started_at = at(8, 45)
    eng._boot_time = lambda now=None: at(8, 45)
    lp = eng.state.ledger_path("2026-10-06")
    lp.parent.mkdir(parents=True, exist_ok=True)
    lp.write_text(json.dumps({"script": "MAA", "user": "u", "run_id": "2026-10-06/ark/r1", "ok": True,
                              "started": at(9, 1).isoformat(), "finished": at(9, 30).isoformat()}) + "\n",
                  encoding="utf-8")
    store = StateStore(state_dir)

    def expired(minutes):
        store.set("modes", "debug_until", f"{real_now - timedelta(minutes=minutes):%Y-%m-%d %H:%M}")

    def fresh():
        eng._shutdown_issued = False
        issued.clear()

    # Debug active 17:38..19:26 eats the opportunity with |debug; the loop wakes at debug_until (21:10).
    store.set("modes", "debug_until", "2026-10-06 21:10")
    dl = eng.next_deadline(at(19, 26))
    check("next_deadline wakes at 21:10 debug_until", (dl[0], "调试模式到期" in dl[1]) if dl else None, (at(21, 10), True))
    check("17:38 debug active -> decide is debug, _maybe_shutdown stays on",
          (sd.decide(eng, at(17, 38)).code, eng._maybe_shutdown(at(17, 38))), ("debug", False))
    key = eng._shutdown_key(at(19, 26))
    check("19:26 _maybe_shutdown stays on", eng._maybe_shutdown(at(19, 26)), False)
    check("shutdown_skipped carries |debug tag, no power-off issued",
          (modes.shutdown_skipped_raw(state_dir), len(issued)), (key + modes.DEBUG_SKIP_TAG, 0))
    expired(1)
    eng._debug_last = True
    eng._observe_modes()
    check("debug expires: _observe_modes cleared debug_until and released the |debug skip",
          (store.get("modes", "debug_until"), modes.shutdown_skipped_raw(state_dir)), (None, ""))
    # 21:10: 10 min before the 21:20 boot, outside the 2-min boot-imminent window.
    check("21:10 after expiry -> decide() is go (not skipped)", sd.decide(eng, at(21, 10)).code, "go")
    check("21:10 _maybe_shutdown powers off cleanly, one power-off", (eng._maybe_shutdown(at(21, 10)), len(issued)),
          (True, 1))
    fresh()
    store.set("modes", "debug_until", "2026-10-06 21:08")
    modes.mark_shutdown_skipped(state_dir, key, by_debug=True)
    check("without _observe_modes first: decide() does not stay stuck on |debug", sd.decide(eng, at(21, 10)).code, "go")
    check("_maybe_shutdown clears expired debug and powers off", eng._maybe_shutdown(at(21, 10)), True)
    check("disk cleaned of debug_until and |debug",
          (store.get("modes", "debug_until"), modes.shutdown_skipped_raw(state_dir)), (None, ""))
    fresh()
    for label, how, raw in (("human untagged", {"by_debug": False}, key), ("|alarm", {"by_alarm": True},
                                                                              key + modes.ALARM_SKIP_TAG)):
        modes.mark_shutdown_skipped(state_dir, key, **how)
        expired(5)
        check(f"debug expires over a {label} skip: expiry reported, the skip preserved, decide() respects it",
              (bool(modes.expire_debug_if_due(state_dir)), modes.shutdown_skipped_raw(state_dir),
               sd.decide(eng, at(21, 10)).code), (True, raw, "skipped"))
    store.set("modes", "debug_until", "not-a-date")
    check("malformed debug_until does not expire, stays active (fail-safe)",
          (modes.expire_debug_if_due(state_dir), modes.debug_active(state_dir)), (None, True))


if __name__ == "__main__":
    sys.exit(run_parts([_part_shutdown_main, _part_shutdown_after_restart, _part_shutdown_unfixed_shift, _part_shutdown_hand_and_test_runs, _part_shutdown_held_past_shift, _part_shutdown_notice, _part_shutdown_open_test_window, _part_shutdown_round, _part_shutdown_stale_shift, _part_shutdown_waits_for_farm, _part_shutdown_whitelist, _part_exit_shutdown_window, _part_power_off_returncode, _part_poweroff_ok, _part_skip_shutdown_wording, _part_skip_failed_pushed, _part_skip_flag_collision, _part_skip_receipt_lost, _part_skip_receipts, _part_skip_sat_out, _part_skip_shutdown_bat_error, _part_farm_poweroff, _part_place_desktop_bat, _part_statestore_main, _part_state_read_lock, _part_state_unread, _part_atomic_write, _part_state_pending, _part_statestore_threads, _part_alarm_hold_root_cure, _part_statestore_stat_errors, _part_debug_expiry_redecides, _part_override_audit_fail_closed]))
