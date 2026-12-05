"""Queues, run plans, shift windows, stage gates, dispatch, runwatch, and missed runs."""
from __future__ import annotations

# ruff: noqa: PLC0415
import contextlib
import copy
import io
import json
import os
import sys
import types
from datetime import datetime, timedelta
from pathlib import Path

RELAY = Path(__file__).resolve().parents[1]
ROOT = RELAY.parent
sys.path.insert(0, str(RELAY / "tests"))
sys.path.insert(0, str(RELAY))          # every part imports ark_relay from relay/
from _fakes import Grab, _NoSource, _Stub
from _parts import (
    check, copy_automas_yaml, dump_yaml, fails, fx_dir, mas_queue, mas_script, require,
    run_parts, stagegate_fx, tmpdir, write_mas_yaml,
)

GUARD = ROOT / "scripts" / "windows" / "dispatch_guard.py"
ALL_DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
# The 10-11 AUTO-MAS fixture: 早班 09:00 runs MAA, OK-WW, MaaEnd; 晚班 21:30 runs MAA.
MORNING_UID = "cc32e55a-55d0-408d-980d-642e66d111ae"
EVENING_UID = "6f09a385-b0ae-4ff6-9890-50339bdaddeb"
MAAEND_ITEM = "572b030a-6eb2-4122-954e-07b3010c8d88"
# Every outside channel blank: nothing a part does may reach a real notifier.
QUIET_ENV = dict(SERVERCHAN_KEY="", WECOM_CORPID="", WECOM_SECRET="", WECOM_BOT_URL="", ARK_PHONE_TOPIC="")
_FX_YAML: dict[str, Path] = {}


def _stub_pywin32():
    """boot_stages and the service helpers import pywin32 at module scope; stub what is missing."""
    for name in ("win32serviceutil", "win32service", "win32event", "win32api",
                 "win32con", "win32file", "servicemanager", "win32process",
                 "win32security", "win32ts", "win32profile", "wmi", "pythoncom"):
        sys.modules.setdefault(name, _Stub(name))


class _Notes:
    """A notifier with the real send() signature that keeps (title, body, alert); `fail` fails every send."""
    def __init__(self):
        self.sent, self.fail = [], False

    def send(self, title, body, *, alert=False, daily=False):
        if self.fail:
            return ["群机器人发送失败"]
        self.sent.append((title, body, alert))
        return []

    def titles(self, part=""):
        return [t for t, _b, _a in self.sent if part in t]


def _fast_yaml():
    """Parse each distinct YAML text once in this part: mastercfg.loads is pure, so a repeat of the
    same text gets a deep copy of the first parse instead of another slow pure-Python ruamel run."""
    from ark_relay.core import mastercfg
    real, memo = mastercfg.loads, {}

    def loads(text):
        if text not in memo:
            memo[text] = real(text)
        return copy.deepcopy(memo[text])

    mastercfg.loads = loads


def _relay_env(automas=None, **extra) -> Path:
    """Fresh state / history folders (and AUTO-MAS folder) in the relay's environment; the temp root."""
    tmp = tmpdir()
    for sub in ("state", "history"):
        (tmp / sub).mkdir()
    os.environ.update(ARK_HISTORY_DIR=str(tmp / "history"), ARK_STATE_DIR=str(tmp / "state"),
                      ARK_AUTOMAS_DIR=str(automas or tmp / "AUTO-MAS"), **QUIET_ENV, **extra)
    return tmp


def _fixture_automas(dst=None) -> Path:
    """A fresh copy of the 10-11 AUTO-MAS config in native YAML (converted once per run)."""
    if "base" not in _FX_YAML:
        _FX_YAML["base"] = copy_automas_yaml(fx_dir(Path(__file__), "fixtures") / "automas-config-2026-10-11")
    return copy_automas_yaml(_FX_YAML["base"], dst)


def _edit_yaml(path, fn) -> None:
    """Rewrite the YAML file at `path` with fn applied to its document."""
    from ark_relay.core import mastercfg
    doc = mastercfg.read(path)
    fn(doc)
    Path(path).write_text(dump_yaml(doc), encoding="utf-8")


def _engine(notifier=None, state_dir=None, source=None, **attrs):
    """An Engine on a fresh Config (its state in `state_dir` when given); `attrs` are set on it."""
    from ark_relay.core.config import Config
    from ark_relay.core.engine import Engine
    from ark_relay.core.ledger import State
    cfg = Config()
    if state_dir is not None:
        cfg.state_dir = state_dir
    e = Engine(cfg, source=source, state=State(cfg.state_dir), notifier=_Notes() if notifier is None else notifier)
    for k, v in attrs.items():
        setattr(e, k, v)
    return e


def _pinned_clock():
    """A datetime class whose now() answers its `at`; a new class each call, `at` is the part's own."""
    class Clock(datetime):
        at = None

        @classmethod
        def now(cls, tz=None):
            return cls.at

    return Clock


def _queue_backend(all_days, okww=True):
    """AUTO-MAS's queue API over one queue 「早班」 of MAA, MaaEnd (and OK-WW), as a class.
    `fail_get_after_update`: the item/get after the n-th update raises (the write landed, the
    read-back timed out). `fail_update`: the n-th update lands and then raises (the reply was lost).
    `up=False`: every call is refused. `calls` keeps every path asked."""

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
            self.updates, self.up, self.calls = 0, up, []
            self.fail_get, self.fail_update = fail_get_after_update, fail_update

        def __call__(self, path, body=None, timeout=20):
            self.calls.append(path)
            if not self.up:
                raise ConnectionRefusedError(61, "Connection refused")
            if path == "/api/queue/get":
                return {"data": self.queues}
            if path == "/api/scripts/get":
                return {"data": self.scripts}
            if path == "/api/queue/item/get":
                if self.fail_get and self.updates == self.fail_get:
                    self.fail_get = 0
                    raise TimeoutError("timed out")
                return {"index": [{"uid": u} for u in self.items], "data": json.loads(json.dumps(self.items))}
            if path == "/api/queue/item/update":
                for sec, val in body["data"].items():
                    self.items[body["queueItemId"]].setdefault(sec, {}).update(val)
                self.updates += 1
                if self.fail_update and self.updates == self.fail_update:
                    raise ConnectionResetError("reply lost")
                return {"status": "success"}
            raise AssertionError(f"unexpected call {path}")

        def days(self, uid):
            return self.items[uid]["Schedule"]["Days"]

    return Backend


def _skip_world(okww=True):
    """commands / queues on a pinned clock and a fake queue API: (commands, queues, Backend, run, D)
    with run(be, fn, at=D) calling fn() against `be` at `at`; D is Monday 2026-10-12 10:00."""
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features import commands, queues
    clock = _pinned_clock()
    commands.datetime = queues.datetime = clock
    real = commands._mas
    d0 = datetime(2026, 10, 12, 10, 0, tzinfo=SERVER_TZ)

    def run(be, fn, at=d0):
        commands._mas, clock.at = be, at
        try:
            return fn()
        finally:
            commands._mas = real

    return commands, queues, _queue_backend(ALL_DAYS, okww), run, d0


def _doc_editor(pristine, path):
    """edit(fn): write `path` as the pristine YAML document with fn applied to it."""
    from ark_relay.core import mastercfg

    def edit(fn) -> None:
        doc = mastercfg.loads(pristine)
        fn(doc)
        path.write_text(dump_yaml(doc), encoding="utf-8")

    return edit


def _timeset(doc, queue):
    """The Info of the first start time of `queue` in a queues.yaml document."""
    ts = doc["data"][queue]["TimeSet"]
    return ts["data"][ts["order"][0]["uid"]]["Info"]


def _without(day):
    return [d for d in ALL_DAYS if d != day]


def _write_ledger(state, day, rows):
    """That day's ledger: one ok row per (script, started, finished)."""
    lines = [json.dumps({"run_id": f"r{i}", "script": s, "started": a.isoformat(),
                         "finished": b.isoformat(), "ok": True}) for i, (s, a, b) in enumerate(rows)]
    state.ledger_path(day.strftime("%Y-%m-%d")).write_text("\n".join(lines) + "\n", encoding="utf-8")


def _edit_ledger(state, day, fn):
    """Rewrite the ledger of `day` (YYYY-MM-DD) with fn applied to its list of rows; the rows."""
    p = state.ledger_path(day)
    rows = [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines()]
    fn(rows)
    p.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    return rows


def _out(fn, *a, **k):
    """(return value, or ("exit", code) on SystemExit; stdout) of fn(*a, **k)."""
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            got = fn(*a, **k)
    except SystemExit as e:
        got = ("exit", e.code)
    return got, buf.getvalue()


def _guard(fresh=False):
    """scripts/windows/dispatch_guard.py as a module (`fresh`: its own copy, stubs on the other stay)."""
    import importlib.util
    sys.path.insert(0, str(GUARD.parent))
    if not fresh:
        import dispatch_guard
        return dispatch_guard
    spec = importlib.util.spec_from_file_location("dispatch_guard_fresh", GUARD)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _part_stagegate_main():
    """Stage gate: can MAA navigate to the stage AUTO-MAS will hand it? Then the pull / alarm / put-back."""
    from ark_relay.core import texts
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features import stagegate as sg
    _fast_yaml()
    fx = stagegate_fx()
    os.environ.update(SERVERCHAN_KEY="")

    def at(d, hh, mm):
        return datetime(2026, 10, d, hh, mm, tzinfo=SERVER_TZ)

    def broken_maa(text):
        d = fx.maa_dir(tmpdir())
        (d / "resource" / "tasks" / "Stages" / "ZZ.json").write_text(text, encoding="utf-8")
        return d

    M = MORNING = fx.maa_dir(tmpdir())
    A = AFTERNOON = fx.maa_dir(tmpdir(), yw=fx.YW_AFTERNOON)
    v, why = sg.check("YW-4", MORNING)
    check("morning: YW-4 is a definite no", v, sg.NO)
    check("the reason names the stage and the folder", ("YW-4" in why, "resource/tasks" in why), (True, True))
    nocache = fx.maa_dir(tmpdir())
    (nocache / "cache" / "resource" / "tasks" / "tasks.json").unlink()
    YES, NO, UNKNOWN = sg.YES, sg.NO, sg.UNKNOWN
    for label, stage, maa, want in (
            ("afternoon (YW-4 in YW.json): yes", "YW-4", A, YES),
            ("morning: YW-6 (in YW.json) yes", "YW-6", M, YES),
            ("empty stage = current / last stage: yes", "", M, YES),
            ("main line 1-7 with Episode1: yes", "1-7", M, YES),
            ("main line 9-3 without Episode9: no", "9-3", M, NO),
            ("prefixed main line H12-3 with Episode12: yes", "H12-3", M, YES),
            ("SSReopen-YW with YW-OpenOpt: yes", "SSReopen-YW", A, YES),
            ("SSReopen-YW without YW-OpenOpt: no", "SSReopen-YW", M, NO),
            ("SSReopen-OR (OR-OpenOpt exists): yes", "SSReopen-OR", M, YES),
            ("SSReopen- with a 3-letter code is not the reopen form: no", "SSReopen-ORX", M, NO),
            ("12-17-Hard with ChapterDifficultyHard: yes", "12-17-Hard", M, YES),
            ("12-17-hard: MAA capitalises the suffix: yes", "12-17-hard", M, YES),
            ("12-17-Tough: only Normal / Hard: no", "12-17-Tough", M, NO),
            ("5-3-Hard: no difficulty below chapter 10: no", "5-3-Hard", M, NO),
            ("15-2-Hard with ChangeToRaidDifficulty + RaidConfirm: yes", "15-2-Hard", M, YES),
            ("15-2-Normal without NormalConfirm: no", "15-2-Normal", M, NO),
            ("Episode15 exists but 15-2 has no suffix: yes", "15-2", M, YES),
            ("a key only in cache/resource/tasks (hot update): yes", "HotFix-1", M, YES),
            ("a key in a sub-folder (Roguelike/): yes", "Sami@Roguelike@Begin", M, YES),
            ("an unknown name with '@' (MAA may derive it): unknown", "YW-9@SideStoryStage", M, UNKNOWN),
            ("non-ASCII digits are not \\d for MAA: no", "１-7", M, NO),
            # could not read -> unknown, never no
            ("no MAA folder configured", "YW-4", None, UNKNOWN),
            ("MAA folder without resource/tasks", "YW-4", tmpdir(), UNKNOWN),
            ("one task file does not parse", "YW-4", broken_maa("{ not json"), UNKNOWN),
            ("no hot update folder content is fine (MAA loads none)", "YW-4", nocache, NO)):
        check(label, sg.check(stage, maa)[0], want)

    # which stage AUTO-MAS will send (AutoProxy.set_maa); Saturday 09:00 Beijing = 05:00 game day (UTC+4)
    SAT9 = at(10, 9, 0)
    UID = "6a2c3a4e-0000-4000-8000-000000000001"
    blank = {k: "-" for k in ("Stage", "Stage_1", "Stage_2", "Stage_3")}
    plan_all = {"instances": [{"uid": UID, "type": "MaaPlanConfig"}],
                UID: {"Info": {"Name": "p", "Mode": "ALL"}, "ALL": dict(blank, Stage="YW-4")}}
    plan_week = {"instances": [{"uid": UID}],
                 UID: {"Info": {"Name": "p", "Mode": "Weekly"}, "ALL": dict(blank, Stage="1-7"),
                       "Saturday": dict(blank, Stage="YW-4")}}
    for label, kw, want in (
            ("Fixed: Info.Stage YW-4 -> no", {}, (NO, "YW-4")),
            ("Fight switched off: nothing to check", {"fight": False}, YES),
            ("'*' is sent as '' (current stage): yes", {"stage": "*"}, YES),
            ("'-' everywhere: no stage, yes", {"stage": "-"}, YES),
            ("afternoon: yes", {"maa": A}, YES),
            ("plan table, ALL: YW-4 -> no", {"mode": UID, "plan": plan_all}, (NO, "YW-4")),
            ("plan table, Weekly, Saturday: YW-4 -> no", {"mode": UID, "plan": plan_week}, NO),
            ("plan table, Weekly, Friday falls back to ALL (1-7): yes",
             {"mode": UID, "plan": plan_week, "now": at(9, 21, 30)}, YES),
            ("03:30 Beijing: game day (UTC+4) and local day disagree -> unknown",
             {"mode": UID, "plan": plan_week, "now": at(10, 3, 30)}, UNKNOWN),
            ("StageMode names a plan that is not there: unknown", {"mode": UID, "plan": {"instances": []}}, UNKNOWN)):
        maa, now = kw.pop("maa", M), kw.pop("now", SAT9)
        got = sg.run_verdict(fx.automas_dir(tmpdir(), **kw), maa, now)
        check(label, got[:2] if isinstance(want, tuple) else got[0], want)
    check("YW-4 first, 1-7 as an alternate: not a definite no",
          sg.run_verdict(fx.automas_dir(tmpdir(), stage_1="1-7"), M, SAT9)[0] != NO, True)
    check("no ScriptConfig.json: unknown", sg.run_verdict(tmpdir(), M, SAT9)[0], UNKNOWN)
    check("PULL_FROM_QUEUE is False (as shipped: no user quote for it in USER-SWITCHES.txt)",
          getattr(sg, "PULL_FROM_QUEUE", None), False)

    # pull switched on: before each MAA due, pull MAA from that queue run, one alarm
    sg.PULL_FROM_QUEUE = True
    skipped, restored = [], []

    def world(maa=None, **kw):
        return types.SimpleNamespace(state_dir=tmpdir(), automas_dir=fx.automas_dir(tmpdir(), **kw),
                                     maa_dir=maa or fx.maa_dir(tmpdir()))

    def skipper(queue, script):
        skipped.append((queue, script))
        return {"queue": queue, "queueId": "Q-" + queue, "script": script, "scriptId": "S-MAA", "position": 0,
                "day": "2026-10-10"}

    def restorer(rec):
        restored.append((rec["queue"], rec["script"]))
        return True

    def step(cfg, n, now, busy=False, skip=None, **kw):
        sg.step(cfg, n, now, busy=lambda: busy, skipper=skip or skipper, restorer=restorer, **kw)

    BOOT = {"lead_min": sg.BOOT_LEAD_MIN}
    cfg, n = world(), _Notes()
    step(cfg, n, at(10, 8, 45))
    check("08:45: outside the 10-minute lead, nothing", (skipped, n.sent), ([], []))
    step(cfg, n, at(10, 8, 52))
    check("08:52: MAA pulled from 早班 only", skipped, [("早班", "MAA")])
    check("exactly one alarm, to the group", [(t, a) for t, _b, a in n.sent], [(texts.stage_gate("早班"), True)])
    check("the alarm says which stage and why", ("YW-4" in n.sent[0][1], "resource/tasks" in n.sent[0][1]),
          (True, True))
    step(cfg, n, at(10, 8, 53))
    step(cfg, n, at(10, 8, 59))
    check("later ticks: no second pull, no second alarm", (len(skipped), len(n.sent)), (1, 1))
    n2 = _Notes()
    step(cfg, n2, at(10, 8, 56))            # a relay restart reads the same state
    check("after a relay restart: still one", (len(skipped), n2.sent), (1, []))
    check("excused: 早班 09:00", sg.excused(cfg.state_dir, "早班", at(10, 9, 0)), True)
    check("not excused: 晚班 21:30", sg.excused(cfg.state_dir, "晚班", at(10, 21, 30)), False)
    check("早班 still had MaaEnd: not settled alone", sg.settled_alone(cfg.state_dir, "早班", at(10, 9, 0)), False)
    step(cfg, n, at(10, 9, 3))
    check("09:03: the queue has just started, not yet", restored, [])
    step(cfg, n, at(10, 9, 20), busy=True)
    check("09:20, MaaEnd still running: not yet", restored, [])
    step(cfg, n, at(10, 9, 41))
    check("09:41, nothing running: put back into 早班", restored, [("早班", "MAA")])
    check("the pull record is gone", sg.skips(cfg.state_dir), [])
    check("still excused after the put-back (the report / missed checks keep knowing)",
          sg.excused(cfg.state_dir, "早班", at(10, 9, 0)), True)
    check("the daily report omits stagegate pull failures (group already alarmed)",
          sg.report_line(cfg.state_dir, "2026-10-10"), "")
    tline = sg.tech_report_line(cfg.state_dir, "2026-10-10")
    check("the tech log still records the pull with reason", ("早班" in tline, "YW-4" in tline), (True, True))
    step(cfg, n, at(10, 21, 22))
    check("21:22 晚班: checked on its own, pulled on its own", skipped[-1], ("晚班", "MAA"))
    check("one alarm for that due", n.titles()[-1], texts.stage_gate("晚班"))
    check("晚班 had only MAA: settled alone", sg.settled_alone(cfg.state_dir, "晚班", at(10, 21, 30)), True)
    check("recent_pulled gives that run to the shutdown check",
          [q["name"] for q in sg.recent_pulled(cfg.state_dir, at(10, 21, 40))], ["晚班"])

    skipped.clear()
    restored.clear()
    cfg, n = world(), _Notes()
    step(cfg, n, at(10, 8, 52))
    check("pulled", skipped, [("早班", "MAA")])
    fx.set_yw(cfg.maa_dir, fx.YW_AFTERNOON)
    yw = cfg.maa_dir / "resource" / "tasks" / "Stages" / "YW.json"
    st = os.stat(yw)
    os.utime(yw, ns=(st.st_atime_ns, st.st_mtime_ns + 10**9))
    step(cfg, n, at(10, 8, 55))
    check("YW.json gained YW-4: back into 早班 before 09:00", restored, [("早班", "MAA")])
    check("no second alarm", len(n.sent), 1)

    restored.clear()
    cfg, n = world(), _Notes()
    step(cfg, n, at(10, 21, 22))
    step(cfg, n, at(11, 7, 0), busy=False)
    check("a pull left over from yesterday: back next morning", restored, [("晚班", "MAA")])

    skipped.clear()
    for label, w in (("reachable: no pull, no alarm", world(maa=fx.maa_dir(tmpdir(), yw=fx.YW_AFTERNOON))),
                     ("unknown (a task file does not parse): no pull, no alarm", world(maa=broken_maa("{"))),
                     ("Fight off: no pull, no alarm", world(fight=False))):
        n = _Notes()
        step(w, n, at(10, 8, 52))
        check(label, (skipped, n.sent), ([], []))

    # the boot pass: the machine is up at 08:40 / 21:20 for 09:00 / 21:30
    cfg, n = world(), _Notes()
    step(cfg, n, at(10, 8, 46), **BOOT)
    check("boot at 08:46 (14 min before): a no is acted on at once", (skipped, len(n.sent)), ([("早班", "MAA")], 1))
    step(cfg, n, at(10, 8, 52))
    check("the tick in the last 10 minutes does not repeat it", (len(skipped), len(n.sent)), (1, 1))
    skipped.clear()
    cfg, n = world(stage="1-7"), _Notes()
    step(cfg, n, at(10, 8, 46), **BOOT)
    check("boot: reachable, nothing done", (skipped, n.sent), ([], []))
    fx.automas_dir(cfg.automas_dir, stage="YW-4")      # changed after boot (e.g. from AUTO-MAS's own screen)
    step(cfg, n, at(10, 8, 52))
    check("a boot-time yes is not kept: the tick checks again and catches the change", skipped, [("早班", "MAA")])
    skipped.clear()
    cfg, n = world(), _Notes()
    step(cfg, n, at(10, 9, 1), **BOOT)
    check("boot at 09:01 (after the due): too late for 早班, nothing", (skipped, n.sent), ([], []))

    # pull not possible
    cfg, n = world(), _Notes()
    step(cfg, n, at(10, 8, 52), skip=lambda q, s: None)
    check("MAA was not in the queue any more: still the one alarm (the next shift has the same stage)",
          n.titles(), [texts.stage_gate("早班")])
    check("... saying MAA was not in this shift", "本来就没有 MAA" in n.sent[0][1], True)
    check("... and nothing to put back", sg.skips(cfg.state_dir), [])
    cfg, n = world(), _Notes()
    step(cfg, n, at(10, 8, 52), skip=lambda q, s: (_ for _ in ()).throw(RuntimeError("queue api down")))
    check("the pull failed: still the one alarm", n.titles(), [texts.stage_gate("早班")])
    check("... and it says MAA could not be taken out", "没能" in n.sent[0][1], True)
    check("nothing to put back", sg.skips(cfg.state_dir), [])

    # as shipped (pull off): before each due, one alarm only - MAA still runs and is refused by MAA
    sg.PULL_FROM_QUEUE = False
    skipped.clear()
    restored.clear()
    cfg, n = world(), _Notes()
    step(cfg, n, at(10, 8, 52))
    check("no pull", skipped, [])
    check("one alarm, to the group, its own title", [(t, a) for t, _b, a in n.sent], [(texts.stage_gate_warn("早班"), True)])
    check("it says which stage, why, and that MAA still runs and will be refused",
          ("YW-4" in n.sent[0][1], "resource/tasks" in n.sent[0][1], "MAA 照跑" in n.sent[0][1]), (True, True, True))
    step(cfg, n, at(10, 8, 55))
    step(cfg, _Notes(), at(10, 8, 57))
    check("once per due, restarts included", (len(n.sent), skipped), (1, []))
    check("nothing to put back", sg.skips(cfg.state_dir), [])
    check("missed checks: not excused", (sg.excused(cfg.state_dir, "早班", at(10, 9, 0)),
                                          sg.settled_alone(cfg.state_dir, "早班", at(10, 9, 0))), (False, False))
    check("shutdown: no pulled shift", sg.recent_pulled(cfg.state_dir, at(10, 9, 10)), [])
    check("report: no 「没开跑」 section (MAA's own failure is reported as before)",
          sg.report_line(cfg.state_dir, "2026-10-10"), "")
    step(cfg, n, at(10, 21, 22))
    check("晚班: its own alarm", n.titles()[-1], texts.stage_gate_warn("晚班"))
    cfg, n = world(), _Notes()
    step(cfg, n, at(10, 8, 46), **BOOT)
    step(cfg, n, at(10, 8, 52))
    check("boot pass + tick: still one alarm", (len(n.sent), skipped), (1, []))

    # task files unreadable: one WARNING per due, not one per check
    grab = Grab()
    sg.log.addHandler(grab)
    cfg, n = world(maa=broken_maa("{")), _Notes()
    step(cfg, n, at(10, 8, 46), **BOOT)
    step(cfg, n, at(10, 8, 51))
    step(cfg, n, at(10, 8, 52))
    step(cfg, _Notes(), at(10, 8, 55))             # a relay restart
    check("boot pass, ticks and a restart: one WARNING for 早班", len(grab.lines), 1)
    check("it names the file it could not read", "ZZ.json" in (grab.lines or [""])[0], True)
    step(cfg, n, at(10, 21, 22))
    check("晚班 is another due: one more", len(grab.lines), 2)
    check("no alarm, no pull", (n.sent, skipped), ([], []))
    sg.log.removeHandler(grab)


def _part_stagegate_users():
    """Several MAA users: an unreachable user's stage is said, users AUTO-MAS does not run are not
    looked at, and a pull never takes MAA from a user whose stage is reachable (stagegate.run_verdict)."""
    from ark_relay.core import mastercfg, texts
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.core.mastercfg import MOVED
    from ark_relay.features import stagegate as sg
    _fast_yaml()
    fx = stagegate_fx()
    os.environ.update(SERVERCHAN_KEY="")
    SAT9 = datetime(2026, 10, 10, 9, 0, tzinfo=SERVER_TZ)
    MORNING = fx.maa_dir(tmpdir())          # YW-4 has no navigation task here; 1-7 has

    def two_users(second_stage="1-7", first_info=None):
        """The fixture's MAA user 「arknights」 on YW-4, plus 「小号」 on `second_stage`;
        `first_info` items go to the group AUTO-MAS keeps them in (mastercfg.MOVED, else Info)."""
        d = fx.automas_dir(tmpdir())

        def edit(data):
            users = data["data"]["S-MAA"]["users"]
            for k, v in (first_info or {}).items():
                users["data"]["U1"].setdefault(MOVED.get(k, "Info"), {})[k] = v
            users["order"].append({"uid": "U3", "type": "MaaUserConfig"})
            users["data"]["U3"] = {"Info": {"Name": "小号"},
                                   "Stage": {"Stage": second_stage, "Stage_1": "-", "Stage_2": "-", "Stage_3": "-",
                                             "StageMode": "Fixed", "MedicineNumb": 0},
                                   "Task": {"IfFight": True}}
        _edit_yaml(d / "config" / "scripts.yaml", edit)
        return d

    every = []
    v, stage, why = sg.run_verdict(two_users(), MORNING, SAT9, [], every)
    check("two users, one unreachable: 结论是走不到", (v, stage), (sg.NO, "YW-4"))
    check("原因点名用户", why.startswith("用户「arknights」："), True)
    check("每个用户的结论都给出来", [x[0] for x in every], [sg.NO, sg.YES])
    for label, d, want in (
            ("两个都走不到：照旧走不到", two_users("YW-4"), sg.NO),
            ("两个都走得到：走得到", two_users("1-7", {"Stage": "1-7"}), sg.YES),
            ("走不到的那个 Status 关着：走得到", two_users(first_info={"Status": False}), sg.YES),
            ("走不到的那个 RemainedDay 0：走得到", two_users(first_info={"RemainedDay": 0}), sg.YES),
            ("RemainedDay 还有天数：照看", two_users(first_info={"RemainedDay": 3}), sg.NO),
            ("一个用户、首关 YW-4、备选 1-7：不知道（MAA 按开放日挑，中继不复刻）",
             fx.automas_dir(tmpdir(), stage_1="1-7"), sg.UNKNOWN)):
        check(label, sg.run_verdict(d, MORNING, SAT9)[0], want)
    one = fx.automas_dir(tmpdir())
    _edit_yaml(one / "config" / "scripts.yaml",
               lambda d: d["data"]["S-MAA"]["users"]["data"]["U1"]["Info"].update(Status=False))
    check("只有一个用户、它不跑：没有用户可看，不拦", sg.run_verdict(one, MORNING, SAT9), (sg.YES, "", "MAA 没有用户"))

    # pull on and only one user unreachable: say it, do not pull (it would take the reachable one too)
    pulled = []
    sg.PULL_FROM_QUEUE = True
    cfg = types.SimpleNamespace(state_dir=tmpdir(), automas_dir=two_users(), maa_dir=MORNING)
    n = _Notes()
    sg.step(cfg, n, datetime(2026, 10, 10, 8, 52, tzinfo=SERVER_TZ), busy=lambda: False,
            skipper=lambda q, s: pulled.append((q, s)) or {"queue": q, "script": s}, restorer=lambda rec: True)
    check("没拿掉 MAA", pulled, [])
    check("报了一次「走不到、MAA 照跑」", n.titles(), [texts.stage_gate_warn("早班")])
    check("……里面点名用户", "arknights" in n.sent[0][1], True)


def _part_stage_set_refused():
    """Every way of setting MAA's stage refuses a stage MAA cannot navigate to, and says so
    (his words 2026-10-10 16:58: 走不到就报修改失败)."""
    import logging
    _stub_pywin32()
    fx = stagegate_fx()
    TMP = tmpdir()
    MORNING = fx.maa_dir(TMP / "maa-morning")
    AFTERNOON = fx.maa_dir(TMP / "maa-afternoon", yw=fx.YW_AFTERNOON)
    AUTOMAS = fx.automas_dir(TMP / "AUTO-MAS", stage="1-7")
    os.environ.update(ARK_STATE_DIR=str(TMP / "state"), ARK_AUTOMAS_DIR=str(AUTOMAS), ARK_MAA_DIR=str(MORNING),
                      SERVERCHAN_KEY="")
    from ark_relay.core import texts
    from ark_relay.features import commands
    from ark_relay.features import phone as inbox
    from ark_relay.features import phone as phone_channel
    _fast_yaml()
    PHRASE = "MAA 走不到，修改失败"
    writes = []
    commands._backend_scripts = lambda: ({"stub": {}}, "")        # the backend answers
    commands._user_item_report = lambda s, p, v: (writes.append((s, p, v)), (True, f"{p}：→ {v}"))[1]
    commands._user_item_via_api = lambda s, p, v: (writes.append((s, p, v)), ("", "1-7", v))[1]

    def phone(body):
        """One order through the phone channel's executor, as live / drained / boot backlog do."""
        writes.clear()
        n, receipts = _Notes(), []
        phone_channel._phone_execute(commands.apply_command, n, logging.getLogger("ark.test_schedule"),
                                     lambda *a, **k: None, lambda a, s, ok, msg, **k: receipts.append((ok, msg)),
                                     dict(body, confirmed=True), body["action"], None, True)
        return receipts[0], n.sent

    (ok, msg), sent = phone({"action": "set_stage", "value": "YW-4"})
    check("set_stage refused: the receipt is a failure", ok, False)
    check("the receipt says 「MAA 走不到，修改失败」, the stage and why",
          (PHRASE in msg, "YW-4" in msg, "resource/tasks" in msg), (True, True, True))
    check("nothing written", writes, [])
    check("and the group hears 「📱 配置没改成」 with the same text", [(t, a, PHRASE in b) for t, b, a in sent],
          [(texts.CONFIG_FAILED, True, True)])
    for path in ("Info.Stage", "Info.Stage_1", "Info.Stage_3"):
        (ok, msg), _sent = phone({"action": "set_config", "script": "MAA", "path": path, "value": "YW-4"})
        check(f"set_config {path}: refused with the phrase, nothing written", (ok, PHRASE in msg, writes),
              (False, True, []))
    (ok, msg), _sent = phone({"action": "set_config", "script": "MAA", "path": "Info.Stage", "value": "1-7"})
    check("a reachable stage is written", (ok, writes), (True, [("MAA", "Info.Stage", "1-7")]))

    sp = AUTOMAS / "config" / "scripts.yaml"
    _edit_yaml(sp, lambda d: d["data"]["S-MAA"]["Info"].update(Name="maa明日方舟"))
    (ok, msg), _sent = phone({"action": "set_config", "script": "maa明日方舟", "path": "Info.Stage", "value": "YW-4"})
    check("the MAA script under another display name: refused by its install path, not its name",
          (ok, PHRASE in msg, writes), (False, True, []))
    _edit_yaml(sp, lambda d: d["data"]["S-MAA"]["Info"].update(Name="MAA"))

    writes.clear()
    lines = inbox.Inbox(TMP / "state", automas_dir=AUTOMAS)._apply([{"action": "set_stage", "value": "YW-4"}])
    check("order.sh (the repo inbox at boot / before power-off): a failure with the phrase",
          (lines[0].startswith("✗"), PHRASE in lines[0]), (True, True))
    check("nothing written", writes, [])

    commands._backend_scripts = lambda: (None, "")      # AUTO-MAS down: set_stage would edit the file
    before = sp.read_text(encoding="utf-8")
    ok, msg = commands.apply_command({"action": "set_stage", "value": "YW-4", "confirmed": True})
    check("AUTO-MAS down: refused with the phrase", (ok, PHRASE in msg), (False, True))
    check("the config file is untouched", sp.read_text(encoding="utf-8"), before)
    commands._backend_scripts = lambda: ({"stub": {}}, "")

    os.environ["ARK_MAA_DIR"] = str(AFTERNOON)
    (ok, msg), _sent = phone({"action": "set_stage", "value": "YW-4"})
    check("afternoon files: YW-4 is written", (ok, writes), (True, [("MAA", "Stage.Stage", "YW-4")]))
    os.environ["ARK_MAA_DIR"] = str(TMP / "no-such-maa")
    (ok, msg), _sent = phone({"action": "set_stage", "value": "YW-4"})
    check("task files unreadable: refused fail-closed", (ok, PHRASE in msg, writes), (False, True, []))


def _part_stagegate_hooks():
    """Where the stage gate is wired in: setting a stage, and what a stage-gate pull means
    for the missed-run checks and the shutdown decision."""
    import inspect
    fx = stagegate_fx()
    TMP = tmpdir()
    MORNING = fx.maa_dir(TMP / "maa-morning")
    AFTERNOON = fx.maa_dir(TMP / "maa-afternoon", yw=fx.YW_AFTERNOON)
    AUTOMAS = fx.automas_dir(TMP / "AUTO-MAS")
    _relay_env(AUTOMAS, ARK_MAA_DIR=str(MORNING))
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.core.engine import Engine
    from ark_relay.features import commands, shutdown
    from ark_relay.features import stagegate as sg
    _fast_yaml()

    def at(hh, mm, d=10):
        return datetime(2026, 10, d, hh, mm, tzinfo=SERVER_TZ)

    backend_calls, api_calls = [], []
    commands._backend_scripts = lambda: (backend_calls.append(1), (None, "backend stub"))[1]
    commands._user_item_via_api = lambda s, p, v: (api_calls.append((s, p, v)), ("", "1-7", v))[1]
    ok, msg = commands._set_stage("YW-4")
    check("morning files: refused", ok, False)
    check("the reason names the stage and says 「MAA 走不到，修改失败」", ("YW-4" in msg, "MAA 走不到，修改失败" in msg),
          (True, True))
    check("refused before anything is written", backend_calls, [])
    check("lower case is upper-cased first, still refused", commands._set_stage("yw-4")[0], False)
    os.environ["ARK_MAA_DIR"] = str(AFTERNOON)
    commands._set_stage("YW-4")
    check("afternoon files: goes on to the backend", backend_calls, [1])
    os.environ["ARK_MAA_DIR"] = str(TMP / "no-such-maa")
    backend_calls.clear()
    ok_u, msg_u = commands._set_stage("YW-4")
    check("task files unreadable: refused fail-closed", (ok_u, "读不了" in msg_u, backend_calls), (False, True, []))
    os.environ["ARK_MAA_DIR"] = str(MORNING)
    backend_calls.clear()
    commands._set_stage("1-7")
    check("1-7 (Episode1 exists): goes on", backend_calls, [1])
    ok, msg = commands._set_config({"script": "MAA", "path": "Info.Stage", "value": "YW-4"})
    check("the phone's generic setter: refused too", (ok, "YW-4" in msg), (False, True))
    check("... and nothing written", api_calls, [])
    commands._set_config({"script": "MAA", "path": "Info.Stage", "value": "1-7"})
    check("a reachable stage via set_config goes through", api_calls, [("MAA", "Info.Stage", "1-7")])
    for label, path, value in (("other items are not the gate's business", "Info.MedicineNumb", 3),
                               ("'-' (no alternate) is not a stage", "Info.Stage_1", "-")):
        commands._set_config({"script": "MAA", "path": path, "value": value})
        check(label, api_calls[-1], ("MAA", path, value))

    n = _Notes()
    E = _engine(n, _boot_time=lambda now: at(8, 40), _started_at=at(8, 41), _scripts_running=lambda: False,
                _script_running=lambda kind: False)
    cfg = E.cfg

    def pull(queue, due, others):
        """Record a stage-gate pull the way stagegate.step leaves it."""
        sg.note_pull(cfg.state_dir, {"queue": queue, "queueId": "Q", "script": "MAA", "scriptId": "S-MAA",
                                     "position": 0, "day": due.strftime("%Y-%m-%d")},
                     due=due, stage="YW-4", why="它的关卡资料里没有这一关的导航", others=others)

    _write_ledger(E.state, at(0, 0), [("MaaEnd", at(9, 1), at(9, 30))])   # 早班 ran MaaEnd only (MAA pulled 08:52)
    pull("早班", at(9, 0), ["MaaEnd"])
    E._check_missed_runs(at(10, 30))
    check("早班: MaaEnd ran, MAA was pulled -> no alarm about 早班", n.titles("早班"), [])
    check("shutdown: 早班 is not unfinished", E._unfinished_queues(at(10, 30), E._recent_entries(at(10, 30))), [])

    # an MAA-only shift that was pulled: no 「没有运行」, and the machine may power off
    n.sent.clear()
    E._missed_alerted.clear()
    E._boot_time = lambda now: at(21, 10)
    E._started_at = at(21, 11)
    fx.automas_dir(AUTOMAS, queues={"早班": ("09:00", ["MAA", "MaaEnd"]), "晚班": ("21:30", [])})  # 晚班 empty while MAA is out
    pull("晚班", at(21, 30), [])
    E._check_missed_runs(at(22, 0))
    check("晚班 pulled: no 「晚班 没有运行」", n.titles("晚班"), [])
    shift = shutdown._shift_queues(E, at(21, 45), at(21, 10))
    check("shutdown: the pulled shift counts as this boot's shift, done",
          ([q["name"] for q in shift], shutdown._missing_scripts(E, shift, E._recent_entries(at(21, 45)))), (["晚班"], []))

    # without a pull the old alarms still fire
    n.sent.clear()
    E2 = _engine(n, state_dir=tmpdir(), _boot_time=lambda now: at(21, 10), _started_at=at(21, 11),
                 _scripts_running=lambda: False)
    fx.automas_dir(AUTOMAS)
    E2._check_missed_runs(at(22, 0))
    check("晚班 not pulled, nothing ran: 「晚班 没有运行」 alarms", n.titles("晚班") != [], True)
    check("not pulled: the shutdown check still waits for 晚班's MAA",
          shutdown._missing_scripts(E2, shutdown._shift_queues(E2, at(21, 45), at(21, 10)),
                                    E2._recent_entries(at(21, 45))) != [], True)

    # wiring: the tick runs the gate before the missed check and the shutdown; boot runs it once
    tick = inspect.getsource(Engine.tick)
    check("tick: 关卡门 before 漏跑检查 before 关机",
          0 < tick.find("self._stage_gate") < tick.find("self._check_missed_runs") < tick.find("self._maybe_shutdown"),
          True)
    seen, real_step = [], sg.step
    sg.step = lambda cfg_, n_, now_=None, **kw: seen.append(kw["busy"])
    E._stage_gate()
    sg.step = lambda cfg_, n_, now_=None, **kw: seen.append(kw["lead_min"])
    E._stage_gate(lead_min=sg.BOOT_LEAD_MIN)
    sg.step = real_step
    check("Engine._stage_gate passes the scripts-running probe, and the boot lead when asked",
          seen, [E._scripts_running, sg.BOOT_LEAD_MIN])
    svc = (RELAY / "service.py").read_text(encoding="utf-8")
    check("boot sequence calls the gate stage right after AUTO-MAS answers, before the pre-update",
          0 < svc.find("_stage_inbox_and_phone(") < svc.find("boot_stages._stage_stagegate(engine, log)")
          < svc.find("boot_stages._stage_preupdate("), True)
    boot = (RELAY / "boot_stages.py").read_text(encoding="utf-8")
    check("the boot stage runs the gate (boot_stages needs pywin32, read as text)",
          ("def _stage_stagegate(engine, log)" in boot, "engine._stage_gate(lead_min=stagegate.BOOT_LEAD_MIN)" in boot),
          (True, True))
    rep = (RELAY / "ark_relay" / "features" / "report.py").read_text(encoding="utf-8")
    check("daily report keeps stagegate out of user daily report and writes it to tech log only",
          ("stagegate.report_line(" not in rep, "stagegate.tech_report_line(" in rep), (True, True))


def _part_plan_after_accomplish():
    """「明日安排」 names every AUTO-MAS after-run action, not only "Shutdown"."""
    from ark_relay.core import mastercfg, plan
    _fast_yaml()
    plan.maintenance_lines = lambda day: []      # official sites: no relay test may reach the internet

    def power_lines(after):
        am = _fixture_automas()
        if after is not None:
            _edit_yaml(am / "config" / "queues.yaml",
                       lambda d: [node["Info"].update(AfterAccomplish=after) for _, node in mastercfg.iter_nodes(d)])
        return [ln for ln in plan.next_plan(am).splitlines() if ln.startswith("⏻")]

    check("real config (NoAction): no power line", power_lines(None), [])
    for value, zh in (("Shutdown", "关机"), ("ShutdownForce", "强制关机"), ("Hibernate", "休眠"), ("Reboot", "重启"),
                      ("Sleep", "睡眠"), ("KillSelf", "退出 AUTO-MAS"), ("Logoff", "注销")):
        check(f"{value} -> {zh}", power_lines(value), [f"⏻ 跑完自动{zh}"] * 2)


def _part_plan_collect_days_master():
    """The plan's gathering-day line reads the master copy, not MaaEnd's own file."""
    import shutil
    from ark_relay.core import mastercfg, plan
    from ark_relay.core.config import SERVER_TZ
    _fast_yaml()
    plan.maintenance_lines = lambda day: []      # official sites: no relay test may reach the internet
    FIX = fx_dir(Path(__file__), "fixtures") / "maaend-2026-09-10" / "tasks" / "AutoCollect.json"

    def doc(schedule):
        opts = {} if schedule is None else {"AutoCollectSchedule": {"type": "checkbox", "caseNames": schedule}}
        return {"instances": [{"id": "automas", "tasks": [
            {"taskName": "AutoCollect", "enabled": True, "optionValues": opts}]}]}

    def setup(master_days, own_days):
        root = tmpdir()
        automas, maaend = root / "automas", root / "maaend"
        cfg = automas / "data" / "sid" / "Default" / "ConfigFile"
        cfg.mkdir(parents=True)
        (cfg / "mxu-MaaEnd.json").write_text(json.dumps(doc(master_days)), encoding="utf-8")
        (maaend / "config").mkdir(parents=True)
        (maaend / "tasks").mkdir()
        (maaend / "config" / "mxu-MaaEnd.json").write_text(json.dumps(doc(own_days)), encoding="utf-8")
        (maaend / "interface.json").write_text('{"import": ["tasks/AutoCollect.json"]}', encoding="utf-8")
        shutil.copy(FIX, maaend / "tasks" / "AutoCollect.json")
        _fixture_automas(automas)

        def point_at_maaend(d):
            for _, node in mastercfg.iter_nodes(d):
                if "maaend" in str(node["Info"].get("Path", "")).lower():
                    node["Info"]["Path"] = str(maaend)
        _edit_yaml(automas / "config" / "scripts.yaml", point_at_maaend)
        return automas

    def maaend_lines(automas, day):
        """The MaaEnd block's gathering line(s) in next_plan, for that tomorrow."""
        plan._tomorrow = lambda: datetime(2026, 10, day, 12, tzinfo=SERVER_TZ)
        return [ln.strip() for ln in plan.next_plan(automas).splitlines() if "自动采集" in ln]

    # the phone moved the days to Mon/Thu; MaaEnd's own file still says Tuesday only
    automas = setup(["AutoCollectScheduleMonday", "AutoCollectScheduleThursday"], ["AutoCollectScheduleTuesday"])
    check("Tuesday is not a gathering day", maaend_lines(automas, 13), ["自动采集仅 周一、四 跑"])
    got = maaend_lines(automas, 15)
    require("Thursday is", len(got) == 1 and got[0].startswith("⏳ 先跑自动采集"), repr(got))
    got = maaend_lines(setup(None, None), 13)
    require("no AutoCollectSchedule saved (MaaEnd's default_case, every day): the line says it runs",
            len(got) == 1 and got[0].startswith("⏳ 先跑自动采集"), repr(got))


def _part_plan_queue_weekdays():
    """The relay's view of which scripts a queue runs follows AUTO-MAS v5.7's own rules."""
    AUTOMAS = _fixture_automas(tmpdir() / "AUTO-MAS")
    _relay_env(AUTOMAS)
    from ark_relay.core import plan
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features import shutdown
    _fast_yaml()
    QC = AUTOMAS / "config" / "queues.yaml"
    edit = _doc_editor(QC.read_text(encoding="utf-8"), QC)

    def at(day: int, hh: int, mm: int) -> datetime:
        return datetime(2026, 10, day, hh, mm, tzinfo=SERVER_TZ)   # 10-12 is a Monday

    def due(now, window=120):
        return {q["name"]: q["kinds"] for q in plan.recent_due_queues(AUTOMAS, now, window_minutes=window)}

    edit(lambda d: None)
    check("the machine's own config: 早班 at 09:30 waits for MAA, OK-WW and MaaEnd",
          due(at(12, 9, 30)), {"早班": ["MAA", "OK-WW", "MaaEnd"]})
    edit(lambda d: d["data"][MORNING_UID]["QueueItem"]["data"][MAAEND_ITEM]["Schedule"].update(Days=_without("Monday")))
    check("MaaEnd skipped today (Schedule.Days, as the relay's skip writes it): 早班 no longer waits for it on Monday",
          due(at(12, 9, 30)), {"早班": ["MAA", "OK-WW"]})
    check("on Tuesday it waits for MaaEnd again", due(at(13, 9, 30)), {"早班": ["MAA", "OK-WW", "MaaEnd"]})

    n = _Notes()
    E = _engine(n, _boot_time=lambda now: at(12, 8, 45), _started_at=at(12, 8, 46))
    _write_ledger(E.state, at(12, 0, 0), [("MAA", at(12, 9, 1), at(12, 9, 21)), ("OK-WW", at(12, 9, 25), at(12, 9, 45))])
    entries = E.state.read_ledger("2026-10-12")
    E._check_partial_queues(at(12, 11, 0), "2026-10-12", entries)
    check("no 「MaaEnd 没有运行（早班）」 for the skipped MaaEnd", n.sent, [])
    check("the skipped MaaEnd does not hold off the power-off", shutdown._unfinished_queues(E, at(12, 10, 0), entries), [])

    edit(lambda d: _timeset(d, MORNING_UID).update(Days=_without("Monday")))
    require("a time whose weekdays leave out today: 早班 is not due on Monday", "早班" not in due(at(12, 9, 30)))
    require("早班 is due on Tuesday", "早班" in due(at(13, 9, 30)))
    edit(lambda d: _timeset(d, EVENING_UID).update(Days=["Monday"]))
    check("yesterday's 21:30 still counts after midnight, by yesterday's weekday: Monday's 晚班 due at Tuesday 00:10",
          due(at(13, 0, 10), 180), {"晚班": ["MAA"]})
    check("Sunday's 晚班 (not a run day) is not due at Monday 00:10", due(at(12, 0, 10), 180), {})
    edit(lambda d: d["data"][MORNING_UID]["Info"].update(CycleEnabled=True))
    check("a cycle queue ignores its timed settings: 早班 is not timed", [q["name"] for q in plan.schedule(AUTOMAS)], ["晚班"])

    def add_empty_item(d):
        items = d["data"][MORNING_UID]["QueueItem"]
        items["order"].append({"uid": "empty", "type": "QueueItem"})
        items["data"]["empty"] = {"Info": {"ScriptId": "-"}, "Schedule": {"Days": ALL_DAYS}}

    edit(add_empty_item)
    morning = next(q for q in plan.schedule(AUTOMAS) if q["name"] == "早班")
    check("an item with no script picked: ScriptId \"-\" is not a script", "-" in morning["items"], False)


def _part_plan_silent():
    """Tomorrow's plan says when a source it needs could not be read (docs/SILENT-FAILURES-AUDIT.md, plan.py rows):
    each unreadable source is left out of the plan with one WARNING, not repeated, and said again after a good read."""
    import datetime as _dt
    import logging
    from unittest import mock
    os.environ["ARK_STATE_DIR"] = str(tmpdir())
    os.environ.pop("ARK_OKWW_DIR", None)
    from ark_relay.core import plan

    class Warns(logging.Handler):
        def __init__(self):
            super().__init__(logging.DEBUG)
            self.records = []

        def emit(self, record):
            self.records.append(record)

        def take(self):
            out = [r for r in self.records if r.levelno >= logging.WARNING]
            self.records.clear()
            return out

    grab = Warns()
    plan.log.addHandler(grab)

    def fresh():
        getattr(plan, "_last_error", {}).clear()
        grab.records.clear()

    def farm_dir(text):
        d = tmpdir()
        if text is not None:
            (d / "FarmEchoTask.json").write_text(text, encoding="utf-8")
        return d

    def cycle(row, broken, good, ok_label, ok_want, with_tb=False):
        """broken() twice (one WARNING, then none), good() (no WARNING), broken() again (WARNING again)."""
        got = broken()
        w = grab.take()
        check(f"{row}: unreadable -> one WARNING" + (" with the traceback" if with_tb else ""),
              (len(w), bool(w and w[0].exc_info)) if with_tb else len(w), (1, True) if with_tb else 1)
        broken()
        check(f"{row}: same condition again -> no second WARNING", len(grab.take()), 0)
        if ok_label:
            check(f"{row}: {ok_label}", good(), ok_want)
        else:
            good()
        check(f"{row}: readable -> no WARNING", len(grab.take()), 0)
        broken()
        check(f"{row}: broken again after a good read -> WARNING again", len(grab.take()), 1)
        return got

    ECHO = ["Teleport and Farm 4C Echo"]
    fresh()
    bad, good = farm_dir("{not json"), farm_dir(json.dumps({"Teleport to Boss": "Normal"}))
    got = cycle("FarmEchoTask.json", lambda: plan._okww_extra_bit(bad, ECHO, {ECHO[0]: "传送刷4C声骸"}),
                lambda: plan._okww_extra_bit(good, ECHO, {ECHO[0]: "传送刷4C声骸"}),
                "readable -> named as the echo task", "附加 传送刷4C声骸")
    check("FarmEchoTask.json unreadable -> omitted from daily plan (never writes 读不到 or guesses 4C name)", got, "")
    check("missing file is not an error -> echo name, no WARNING",
          (plan._okww_extra_bit(farm_dir(None), ECHO, {}), len(grab.take())), ("附加 Teleport and Farm 4C Echo", 0))

    fresh()
    weekly = farm_dir(json.dumps({"Teleport to Boss": "Weekly Challenge", "Boss Level": "90",
                                  "Which Weekly Boss to Teleport": 2}))
    gate = "ark_relay.features.weeklyboss.WeeklyBossGate.settings"

    def boss_broken():
        with mock.patch(gate, side_effect=OSError("state.json locked")):
            return plan._okww_extra_bit(weekly, ECHO, {})

    def boss_good():
        with mock.patch(gate, return_value={"本周已打": False, "名字": ""}):
            return plan._okww_extra_bit(weekly, ECHO, {}).endswith("明天会打")
    got = cycle("weekly-boss bookkeeping", boss_broken, boss_good, "readable -> 明天会打", True)
    check("weekly-boss unknown -> omitted from daily plan (never writes 读不到 or 明天会打)", got, "")

    fresh()

    def automas(script_config):
        root = tmpdir()
        d = root / "data" / "okww-sid" / "Default" / "ConfigFile"
        d.mkdir(parents=True)
        (d / "DailyTask.json").write_text(json.dumps({
            "Which to Farm": "Simulation Challenge", "Material Selection": "Shell Credit",
            "Additional Tasks to Run After Daily Task": ["Some Master Task"]}), encoding="utf-8")
        (root / "config").mkdir()
        (root / "config" / "scripts.yaml").write_text(script_config, encoding="utf-8")
        return root

    bad_root, off_root = automas(":\n  - [broken"), automas("order: []\ndata: {}\n")
    extra = lambda root: [b for b in plan._okww_plan_bits(root) if b.startswith("附加")]   # noqa: E731
    got = cycle("AUTO-MAS scripts.yaml", lambda: extra(bad_root), lambda: extra(off_root),
                "readable, quick config off -> the master's list", ["附加 Some Master Task"])
    check("scripts.yaml unreadable -> omitted from daily plan (never writes 附加任务读不到 or master list)", got, [])

    fresh()
    ann = "ark_relay.features.annihilation.WeeklyGate.settings"

    def ann_broken():
        with mock.patch(ann, side_effect=RuntimeError("gate broke")):
            return plan._annihilation_done_tomorrow(None)

    def ann_good():
        with mock.patch(ann, return_value={"本周已完成": False, "当前": ""}):
            return plan._annihilation_done_tomorrow(None)
    got = cycle("annihilation weekly status", ann_broken, ann_good, "", None, with_tb=True)
    check("annihilation unreadable -> unknown (None), not reported as done or as running", got, None)

    fresh()
    day = _dt.date(2026, 10, 11)

    def maint(**kw):
        def run():
            with mock.patch("ark_relay.features.maintenance.today", **kw):
                return plan.maintenance_lines(day)
        return run
    got = cycle("maintenance_lines", maint(side_effect=KeyError("window")), maint(return_value={}), "", None, with_tb=True)
    check("maintenance_lines error -> no line (as before)", got, [])


def _part_plan_stage_modes():
    """「明日安排」 shows MAA's stages the way AUTO-MAS v5.7 hands them to MAA."""
    import logging
    from ark_relay.core import mastercfg, plan
    from ark_relay.core.mastercfg import MOVED
    _fast_yaml()
    plan.maintenance_lines = lambda day: []      # official sites: no relay test may reach the internet
    PLAN_UID = "c88cfe9e-6617-4fb8-9225-183ca571e3ae"

    def maa_block(edit_info=None, edit_plan=None) -> list[str]:
        """「▸ 明日方舟」 of next_plan on the 10-11 config in native v5.10 YAML."""
        am = _fixture_automas()

        def users(d):
            for entry, node in mastercfg.iter_nodes(d):
                if entry.get("type") == "MaaConfig":
                    for u in mastercfg.script_users(entry, node).values():
                        for k, v in (edit_info or {}).items():
                            u.setdefault(MOVED.get(k, "Info"), {})[k] = v
        _edit_yaml(am / "config" / "scripts.yaml", users)
        if edit_plan:
            _edit_yaml(am / "config" / "plans.yaml", lambda d: edit_plan(d["data"][PLAN_UID]))
        lines = plan.next_plan(am).splitlines()
        out = []
        for ln in lines[lines.index("▸ 明日方舟") + 1:]:
            if not ln.startswith("　"):
                break
            out.append(ln.strip())
        return out

    got = maa_block()
    require("real config (YW-4, Fixed, 999): stage line", "理智 YW-4（固定）" in got, repr(got))
    require("999 is a number of potions, not 'unlimited'", "理智药最多 999 个" in got, repr(got))
    got = maa_block({"Stage": "-"})
    require("empty stage '-': no '理智 -'", not any(b.startswith("理智 -") for b in got) and "理智 没设关卡（固定）" in got,
            repr(got))

    warned = Grab()
    plan.log.addHandler(warned)
    plan._last_error.clear()
    got = maa_block({"StageMode": "", "Annihilation": ""})
    plan.log.removeHandler(warned)
    check("no StageMode / annihilation read: daily plan omits the unreadable stage setting (never writes 读不到)", got, [])
    require("group WARNING emitted for unreadable stage setting",
            any("明日方舟关卡设置读不到" in m for m in warned.lines), repr(warned.lines))
    got = maa_block({"Stage": "*", "Stage_1": "1-7", "Stage_2": "-", "Stage_3": "CE-6"})
    require("\"*\": current/last stage, then the fallbacks in order",
            "理智 当前/上次关卡（固定），打不了依次换 1-7、CE-6" in got, repr(got))

    def weekly(node):
        node["Info"]["Mode"] = "Weekly"
        for day in ALL_DAYS:
            node[day].update({"Stage": f"S-{day[:3]}", "MedicineNumb": 2})

    got = maa_block({"StageMode": PLAN_UID}, weekly)
    day = plan._tomorrow().strftime("%A")[:3]
    require("StageMode is a plan table (Weekly): stage from tomorrow's row, plan named, no raw uid",
            f"理智 S-{day}（计划表「新 MAA 计划表」）" in got and not any(PLAN_UID in b for b in got), repr(got))
    require("potions from the plan table, not the user's 999", "理智药最多 2 个" in got, repr(got))


def _part_plan_startup_mode():
    """queue_rows' 「开机跑」 comes from AUTO-MAS v5.7's StartUpMode; 「时刻」 stays while the timer is off."""
    from ark_relay.core import mastercfg, plan
    _fast_yaml()
    real = _fixture_automas()
    rows = plan.queue_rows(real)
    check("real 10-11 config (both queues StartUpMode Never): 开机跑 is False, not None", [r["开机跑"] for r in rows],
          [False, False])
    want = {q["name"]: q["times"] for q in plan._queues(real / "config")}
    require("each queue has its times, as the plan reads them",
            all(r.get("时刻") == want[r["名"]] for r in rows) and all(r.get("时刻") for r in rows), repr(rows))

    am = _fixture_automas()

    def modes(d):
        uids = [e["uid"] for e, _ in mastercfg.iter_nodes(d)]
        d["data"][uids[0]]["Info"]["StartUpMode"] = "Always"
        d["data"][uids[1]]["Info"]["StartUpMode"] = "DailyFirst"
    _edit_yaml(am / "config" / "queues.yaml", modes)
    check("Always and DailyFirst both run at start-up", [r["开机跑"] for r in plan.queue_rows(am)], [True, True])

    am = _fixture_automas()
    _edit_yaml(am / "config" / "queues.yaml", lambda d: d["data"][d["order"][0]["uid"]]["Info"].update(TimeEnabled=False))
    off = plan.queue_rows(am)
    require("a queue skipped today: 定时 off but 时刻 still there",
            off[0]["定时"] is False and off[0].get("时刻") == rows[0].get("时刻"), repr(off[0]))


def _part_queue_apply_backend():
    """A queue switch must reach the running AUTO-MAS, not just the file; 「现在跑一趟」 dispatches the queue."""
    import urllib.error
    from ark_relay.core import mastercfg
    from ark_relay.core import plan as _plan
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.core.statestore import StateStore
    from ark_relay.features import commands, modes, queues

    def automas_dir():
        d = tmpdir()
        write_mas_yaml(d, queues=[mas_queue("q1", {"Name": "早班", "TimeEnabled": True},
                                            times=[("t1", {"Enabled": True, "Time": "09:00"})],
                                            items=[("i1", {"ScriptId": "s1"})]),
                                  mas_queue("q2", {"Name": "晚班", "TimeEnabled": True})],
                       scripts=[mas_script("s1", "MaaConfig", {"Info": {"Name": "MAA", "Path": "D:\\ark\\maa"}})])
        return d

    def file_enabled(d, qid):
        return mastercfg.read(d / "config" / "queues.yaml")["data"][qid]["Info"]["TimeEnabled"]

    class Backend:
        """Fake AUTO-MAS backend. `sticks=False` accepts updates but never applies them."""
        def __init__(self, sticks=True):
            self.sticks, self.calls = sticks, []
            self.mem = {"q1": {"Info": {"Name": "早班", "TimeEnabled": True}},
                        "q2": {"Info": {"Name": "晚班", "TimeEnabled": True}}}

        def __call__(self, path, body=None, timeout=20):
            self.calls.append((path, body))
            if path == "/api/queue/get":
                return {"code": 200, "data": json.loads(json.dumps(self.mem))}
            if path == "/api/queue/update":
                if self.sticks:
                    self.mem[body["queueId"]]["Info"].update(body["data"]["Info"])
                return {"code": 200}
            if path == "/api/dispatch/start":
                return {"status": "success"}
            raise AssertionError(path)

        def updates(self):
            return sum(c[0] == "/api/queue/update" for c in self.calls)

    def raising(exc):
        def mas(path, body=None, timeout=20):
            raise exc
        return mas

    def apply(mas, *a, d=None, **k):
        commands._mas = mas
        d = d or automas_dir()
        return (*queues.apply(d, *a, **k), d)

    REFUSED = urllib.error.URLError(ConnectionRefusedError(61, "Connection refused"))   # as urllib raises it
    be = Backend()
    ok, msg, d = apply(be, "早班", enabled=False)
    check("backend up: reports success", ok, True)
    check("says it was read back", "调度程序已确认" in msg, True)
    check("update call body", ("/api/queue/update", {"queueId": "q1", "data": {"Info": {"TimeEnabled": False}}}) in be.calls,
          True)
    check("backend memory now off", be.mem["q1"]["Info"]["TimeEnabled"], False)
    check("file left alone (AUTO-MAS owns it while up)", file_enabled(d, "q1"), True)
    ok, msg, _ = apply(be, "早班", d=d, enabled=False)
    check("same value again: no second update", (ok, be.updates()), (True, 1))
    ok, msg, _ = apply(be, "新队列", d=d, enabled=True)
    check("old name maps to 早班 and re-enables", (ok, be.mem["q1"]["Info"]["TimeEnabled"]), (True, True))
    ok, msg, _ = apply(be, "不存在", d=d, enabled=False)
    check("unknown queue fails and lists what exists", (ok, "早班" in msg and "晚班" in msg), (False, True))
    ok, msg, _ = apply(be, "早班", d=d, enabled="false")
    check("non-bool rejected before any backend write", (ok, be.updates()), (False, 2))
    ok, msg, _ = apply(Backend(sticks=False), "早班", enabled=False)
    check("backend up, update does not stick: reports failure", ok, False)
    check("says the read-back value", "没生效" in msg and "仍是开启" in msg, True)
    ok, msg, d = apply(raising(ConnectionRefusedError("backend down")), "晚班", enabled=False)
    check("backend down: falls back to the file, reports success", ok, True)
    check("file now off", file_enabled(d, "q2"), False)
    ok, msg, d = apply(raising(REFUSED), "早班", enabled=False)
    check("refused as urllib raises it: still the file path", (ok, file_enabled(d, "q1")), (True, False))
    ok, msg, _ = apply(raising(REFUSED), "新队列", d=d, enabled=True)
    check("file path: the old name 「新队列」 maps to 早班", (ok, "早班" in msg, file_enabled(d, "q1")), (True, True, True))
    ok, msg, _ = apply(raising(REFUSED), "不存在", d=d, enabled=True)
    check("file path: an unknown queue fails and lists what exists", (ok, "早班" in msg), (False, True))

    # docs/SILENT-FAILURES-AUDIT.md queues.py:127: only a refused connection is "down"; a live AUTO-MAS
    # that times out would overwrite a file edit from memory
    for label, exc in (("timeout", TimeoutError("timed out")),
                       ("HTTP 500", urllib.error.HTTPError("http://x", 500, "err", {}, None))):
        ok, msg, d = apply(raising(exc), "早班", enabled=False)
        check(f"{label}: reports failure", ok, False)
        check(f"{label}: says the scheduler did not answer", "调度程序没应答" in msg, True)
        check(f"{label}: file left alone", file_enabled(d, "q1"), True)
    ok, msg, d = apply(lambda path, body=None, timeout=20: {"code": 200, "data": ["not", "a", "dict"]}, "早班",
                       enabled=False)
    check("odd answer: reports failure, file left alone", (ok, file_enabled(d, "q1")), (False, True))

    # skip engage: a read-back mismatch drops the flag and says 跳过失败
    S = tmpdir() / "state"
    S.mkdir(parents=True)
    d = automas_dir()
    commands._mas = be = Backend(sticks=False)
    real_schedule = _plan.schedule
    _plan.schedule = lambda _d: [{"name": "早班", "times": ["09:00"]}, {"name": "晚班", "times": ["21:30"]}]
    T0 = datetime(2026, 9, 30, 8, 51, tzinfo=SERVER_TZ)
    day = T0.strftime("%Y-%m-%d")
    modes.add_day_queue(S, day, "早班")
    msgs = modes.process_skip(S, d, T0)
    check("message says 跳过失败", any("跳过「早班」失败" in m for m in msgs), True)
    check("never claims 已临时停用", any("已临时停用" in m for m in msgs), False)
    check("flag dropped: the page shows the queue running today", StateStore(S).get("queues", f"skip_day:{day}"), None)
    check("no restore marker left behind", StateStore(S).get("queues", "skip_restore"), None)
    be.sticks = True
    modes.add_day_queue(S, day, "早班")      # the operator presses the switch again
    msgs = modes.process_skip(S, d, T0)
    check("retry succeeds: 已临时停用 only now", any("已临时停用" in m for m in msgs), True)
    check("backend memory off", be.mem["q1"]["Info"]["TimeEnabled"], False)
    modes.process_skip(S, d, datetime(2026, 9, 30, 9, 31, tzinfo=SERVER_TZ))
    check("restore goes through the backend too", be.mem["q1"]["Info"]["TimeEnabled"], True)
    check("marker cleared", StateStore(S).get("queues", "skip_restore"), None)
    _plan.schedule = real_schedule

    # commands._run_now: the old name, the dispatch body (since 11-16 the top uid is the queue), unknown names
    commands._mas = be = Backend()
    ok, msg = commands._run_now("Evening-MAA")
    check("_run_now: the old name maps to 晚班 and succeeds", (ok, "晚班" in msg), (True, True))
    check("晚班 is dispatched", ("/api/dispatch/start", {"mode": "AutoProxy", "tasks": {"0": {"uid": "q2"}}}) in be.calls,
          True)
    ok, msg = commands._run_now("没有的队列")
    check("an unknown queue fails and lists what exists", (ok, "早班" in msg and "晚班" in msg), (False, True))


def _part_queue_names():
    """队列改名「早班/晚班」后，旧名字（新队列 / Evening-MAA）仍然被认。"""
    STATE = tmpdir()
    os.environ["ARK_STATE_DIR"] = str(STATE)
    from ark_relay.core import config as names
    from ark_relay.core.statestore import StateStore
    from ark_relay.features import commands

    for label, name, want in (("新队列→早班", "新队列", "早班"), ("Evening-MAA→晚班", "Evening-MAA", "晚班"),
                              ("现名原样", "早班", "早班"), ("带空白也认", " 新队列 ", "早班"),
                              ("未知名原样", "别的", "别的"), ("空→空", "", "")):
        check(f"canonical {label}", names.canonical(name), want)

    def marks():
        return {k: v for k, v in StateStore(STATE).section("queues").items() if k.startswith("skip_day:")}

    ok, msg = commands._skip_today("Evening-MAA")
    check("skip_today 成功", ok, True)
    check("落盘的是现名", list(marks().values()), [["晚班"]])
    check("提示用现名", "「晚班」" in msg, True)
    for k in marks():               # clear the 晚班 skip so the default queue is the only one flagged
        StateStore(STATE).pop("queues", k)
    commands.apply_command({"action": "skip_today"})
    check("默认队列是早班", any(v in (["早班"], "早班") for v in marks().values()), True)


def _part_queue_skip_holders():
    """Today-only queue skips held by two sources, across days, and over repeated items."""
    from ark_relay.features import gameupdate
    commands, queues, Backend, run, D = _skip_world()
    D1, D2 = D + timedelta(days=1), D + timedelta(days=2)
    WD = commands.WEEKDAYS
    automas = tmpdir()

    def day(t):
        return t.strftime("%Y-%m-%d")

    def keep(be, state, scripts, at=D):
        return run(be, lambda: queues.apply(automas, "早班", scripts=scripts, state_dir=state), at)

    # fix 1: a queue command replayed at the next boot keeps today's skip
    state, be = tmpdir(), Backend()
    keep(be, state, ["MAA"])
    check("day D: MaaEnd loses Monday", WD[D.weekday()] in be.days("i2"), False)
    ok, _msg = keep(be, state, ["MAA"], D1.replace(hour=8))    # the mailbox replays it before boot_check's restore
    check("the replay succeeds", ok, True)
    rec = next(r for r in gameupdate.skips(state) if r["script"] == "MaaEnd")
    check("the record moves to D+1 and keeps the true original days", (rec["day"], rec["days"]), (day(D1), ALL_DAYS))
    done = run(be, lambda: (gameupdate.restore_skips(state, before_day=day(D1), manual_too=False)
                            + gameupdate.restore_skips(state, before_day=day(D1))), D1.replace(hour=8))
    check("the boot restore of earlier days leaves it", done, [])
    check("MaaEnd still does not run on D+1", WD[D1.weekday()] in be.days("i2"), False)
    run(be, lambda: gameupdate.restore_skips(state, before_day=day(D2)), D2.replace(hour=8))
    check("D+2's restore gives every weekday back (none lost for good)", (be.days("i2"), be.days("i3")),
          (ALL_DAYS, ALL_DAYS))
    check("nothing left recorded", gameupdate.skips(state), [])

    # fix 4: a queue command never undoes a maintenance skip
    state, be = tmpdir(), Backend()
    r = run(be, lambda: commands.skip_script_in_queue("早班", "MaaEnd"))
    r["why"] = "维护"
    gameupdate._add_skip(state, r)
    ok, msg = keep(be, state, ["MAA", "MaaEnd"])
    check("listing MaaEnd succeeds", ok, True)
    check("MaaEnd stays out today (maintenance)", WD[D.weekday()] in be.days("i2"), False)
    check("the maintenance record is kept as the update's",
          [gameupdate._sources(r) for r in gameupdate.skips(state) if r["script"] == "MaaEnd"], [{"update"}])
    check("the receipt does not claim it was put back", "恢复 MaaEnd" in msg, False)
    check("…and says why MaaEnd will not run", "MaaEnd 今天为游戏更新先跳过" in msg, True)

    # fix 4: a queue skip of an item the update holds survives the update's put-back
    state, be = tmpdir(), Backend()
    gameupdate._add_skip(state, run(be, lambda: commands.skip_script_in_queue("早班", "OK-WW")))
    ok, msg = keep(be, state, ["MAA", "MaaEnd"])
    check("skipping OK-WW is reported", (ok, "今天跳过 OK-WW" in msg), (True, True))
    check("one record, held by both", [gameupdate._sources(r) for r in gameupdate.skips(state)], [{"queue", "update"}])
    check("no re-run asked for (he said skip it)", gameupdate.needs_rerun(state, D, "OK-WW"), False)
    done = run(be, lambda: gameupdate.restore_skips(state, manual_too=False))
    check("the update's put-back leaves OK-WW out today", (done, WD[D.weekday()] in be.days("i3")), ([], False))
    check("the record stays, held by the queue command", [gameupdate._sources(r) for r in gameupdate.skips(state)],
          [{"queue"}])
    done = run(be, lambda: gameupdate.restore_skips(state, before_day=day(D1)), D1)
    check("the next day's restore gives it back", (done, be.days("i3")), (["OK-WW→「早班」"], ALL_DAYS))

    # fix 5: a script in the queue twice: both items skip, each recorded
    def twice():
        return {"i4": {"Info": {"ScriptId": "s-end"}, "Schedule": {"Days": list(ALL_DAYS)}}}
    state, be = tmpdir(), Backend(twice())
    ok, msg = keep(be, state, ["MAA", "OK-WW"])
    check("succeeds, one line for MaaEnd", (ok, msg.count("今天跳过 MaaEnd")), (True, 1))
    check("both MaaEnd items lose today", (WD[D.weekday()] in be.days("i2"), WD[D.weekday()] in be.days("i4")),
          (False, False))
    check("one record per item", sorted(r["queueItemId"] for r in gameupdate.skips(state)), ["i2", "i4"])
    done = run(be, lambda: gameupdate.restore_skips(state, before_day=day(D1)), D1)
    check("both get their days back the next day", (len(done), be.days("i2"), be.days("i4")), (2, ALL_DAYS, ALL_DAYS))
    recs = run(Backend(twice()), lambda: gameupdate._skip_default("早班", "MaaEnd"))
    check("the maintenance skip covers both items too", sorted(r["queueItemId"] for r in recs), ["i2", "i4"])


def _part_queue_skip_partial():
    """A today-only queue skip that fails part-way keeps its undo record (and names what it had changed)."""
    import ark_relay.core.plan as plan
    from ark_relay.features import gameupdate
    commands, queues, Backend, run, D = _skip_world(okww=False)
    D1 = D + timedelta(days=1)
    MON = commands.WEEKDAYS[D.weekday()]
    automas = tmpdir()

    def second_maaend():
        return {"i3": {"Info": {"ScriptId": "s-end"}, "Schedule": {"Days": list(ALL_DAYS)}}}

    def caught(fn):
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            return exc
        return None

    be = Backend(fail_get_after_update=1)
    exc = run(be, lambda: caught(lambda: commands.skip_script_in_queue("早班", "MaaEnd")))
    check("one item, the read-back times out: the write landed (Monday removed)", MON in be.days("i2"), False)
    check("the error carries the undo record with the original days",
          [(r["queueItemId"], r["days"]) for r in getattr(exc, "recs", [])], [("i2", ALL_DAYS)])
    be = Backend(second_maaend(), fail_update=2)
    exc = run(be, lambda: caught(lambda: commands.skip_script_all_items("早班", "MaaEnd")))
    check("two items of one script, the second reply lost: both writes landed",
          (MON in be.days("i2"), MON in be.days("i3")), (False, False))
    check("the error carries both records (the first is not thrown away)",
          sorted(r["queueItemId"] for r in getattr(exc, "recs", [])), ["i2", "i3"])

    state, be = tmpdir(), Backend(second_maaend(), fail_get_after_update=2)
    ok, msg = run(be, lambda: queues.apply(automas, "早班", scripts=["MAA"], state_dir=state))
    check("queues.apply: the reply says it failed", (ok, "失败" in msg), (False, True))
    check("both items' records are kept, held by the queue command",
          sorted((r["queueItemId"], r["days"], tuple(gameupdate._sources(r))) for r in gameupdate.skips(state)),
          [("i2", ALL_DAYS, ("queue",)), ("i3", ALL_DAYS, ("queue",))])
    run(be, lambda: gameupdate.restore_skips(state, before_day=D1.strftime("%Y-%m-%d")), D1)
    check("the next day's restore gives Monday back to both", (be.days("i2"), be.days("i3")), (ALL_DAYS, ALL_DAYS))

    # gameupdate's maintenance skip keeps the record of a skip that failed part-way
    state, be = tmpdir(), Backend(fail_get_after_update=1)
    cfg = types.SimpleNamespace(state_dir=state, automas_dir=state, maa_dir=None, maaend_dir=None, okww_dir=None)
    plan_backup = plan.schedule
    plan.schedule = lambda d: [{"name": "早班", "times": ["11:00"], "items": ["s1"]}]
    src = {"终末地": lambda n: (D.replace(hour=10), D.replace(hour=12), "官方公告")}
    try:
        notes, probs = run(be, lambda: gameupdate.boot_check(cfg, budget_s=0, now=D, maint_sources=src,
                                                             hint=lambda n: ""))
    finally:
        plan.schedule = plan_backup
    check("boot_check: the failure is reported", any("跳过 MaaEnd 失败" in p for p in probs), True)
    check("the record is kept with the original days",
          [(r["queueItemId"], r["days"], r.get("why")) for r in gameupdate.skips(state)], [("i2", ALL_DAYS, "官方公告")])

    # a queue's today-only script list that fails part-way names what it had already changed
    class Failing(_queue_backend(ALL_DAYS)):
        fail_item = ""

        def __call__(self, path, body=None, timeout=20):
            if path == "/api/queue/item/update" and body["queueItemId"] == self.fail_item:
                raise ConnectionResetError("调度程序没应答")
            return super().__call__(path, body, timeout)

    state, be = tmpdir(), Failing()
    ok, msg = run(be, lambda: queues.apply(automas, "早班", scripts=["MAA", "OK-WW"], state_dir=state))
    check("setup: MaaEnd skipped today", (ok, MON in be.days("i2")), (True, False))
    be.fail_item = "i3"
    ok, msg = run(be, lambda: queues.apply(automas, "早班", scripts=["MAA", "MaaEnd"], state_dir=state))
    check("restore MaaEnd lands, then skipping OK-WW fails: reported as failed", ok, False)
    check("MaaEnd really was put back in AUTO-MAS", MON in be.days("i2"), True)
    check("the receipt names the failing step", "跳过 OK-WW 失败" in msg, True)
    check("the receipt also says MaaEnd was already put back", "这之前已经改了：恢复 MaaEnd" in msg, True)
    state, be = tmpdir(), Failing()
    be.fail_item = "i2"
    ok, msg = run(be, lambda: queues.apply(automas, "早班", scripts=["MAA"], state_dir=state))
    check("nothing landed before the failure: failed, no 「这之前已经改了」", (ok, "这之前已经改了" in msg), (False, False))


def _part_queue_skip_scripts():
    """A queue command's script list skips the rest for today, through Schedule.Days."""
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features import gameupdate
    commands, queues, Backend, run, _d = _skip_world()
    NOW = datetime.now(tz=SERVER_TZ)
    NOT_TODAY = _without(commands.WEEKDAYS[NOW.weekday()])
    automas, state = tmpdir(), tmpdir()

    def keep(be, queue, scripts, **kw):
        return run(be, lambda: queues.apply(automas, queue, scripts=scripts, **kw), NOW)

    be = Backend()
    ok, msg = keep(be, "早班", ["maa"], state_dir=state)
    check("run only MAA today: succeeds", ok, True)
    check("the receipt names both skips", ("今天跳过 MaaEnd" in msg, "今天跳过 OK-WW" in msg), (True, True))
    check("MAA keeps every day, the others lose today", {u: be.days(u) for u in be.items},
          {"i1": ALL_DAYS, "i2": NOT_TODAY, "i3": NOT_TODAY})
    check("no item is deleted or added", [c for c in be.calls if c.endswith(("delete", "add", "order"))], [])
    check("no removed-*.json next to the config", list(automas.glob("**/removed-*.json")), [])
    check("two records, source queue, original days kept",
          sorted((r["script"], r["source"], r["days"] == ALL_DAYS) for r in gameupdate.skips(state)),
          [("MaaEnd", "queue", True), ("OK-WW", "queue", True)])
    # the game-update side leaves a queue command's skip alone
    check("needs_rerun ignores it", gameupdate.needs_rerun(state, NOW, "MaaEnd"), False)
    done = gameupdate.restore_skips(state, restorer=lambda r: True, manual_too=False)
    check("restore after the re-run keeps it", (done, len(gameupdate.skips(state))), ([], 2))
    done = gameupdate.restore_skips(state, restorer=lambda r: True, before_day=NOW.strftime("%Y-%m-%d"))
    check("the boot restore on the same day keeps it too", (done, len(gameupdate.skips(state))), ([], 2))
    check("same command again: nothing more to do", keep(be, "早班", ["MAA"], state_dir=state),
          (True, "已经是这个状态，无需改动"))
    ok, msg = keep(be, "早班", ["MAA", "MaaEnd"], state_dir=state)
    check("list MaaEnd again the same day: succeeds and says so", (ok, "恢复 MaaEnd" in msg), (True, True))
    check("MaaEnd has today back", be.days("i2"), ALL_DAYS)
    check("only OK-WW is still recorded", [r["script"] for r in gameupdate.skips(state)], ["OK-WW"])
    tomorrow = (NOW + timedelta(days=1)).strftime("%Y-%m-%d")
    done = run(be, lambda: gameupdate.restore_skips(state, before_day=tomorrow), NOW)
    check("next morning's boot restore gives OK-WW its day back", (done, be.days("i3"), gameupdate.skips(state)),
          (["OK-WW→「早班」"], ALL_DAYS, []))
    ok, msg = keep(be, "早班", ["Nope"], state_dir=state)
    check("an unknown script is refused and named", (ok, "Nope" in msg), (False, True))
    ok, msg = keep(be, "晚班", ["MAA"], state_dir=state)
    check("an unknown queue is refused", (ok, "晚班" in msg), (False, True))
    ok, msg = keep(Backend(up=False), "早班", ["MAA"], state_dir=state)
    check("backend down: refused, no file edit", (ok, "调度程序没应答" in msg), (False, True))
    ok, msg = keep(be, "早班", ["MAA"])
    check("no state dir: refused before touching anything", (ok, be.days("i2")), (False, ALL_DAYS))


def _part_dayroll_skips():
    """A machine left on past midnight puts back the queue-command skips of the day before."""
    _stub_pywin32()
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features import automas_keeper as day_roll
    from ark_relay.features import commands, gameupdate
    from ark_relay.features import evidence as error_evidence

    class Log:
        def __init__(self): self.lines = []
        def info(self, msg, *a, **k): self.lines.append(msg % a)
        def warning(self, *a, **k): pass
        def exception(self, *a, **k): self.lines.append("exception")

    D = datetime(2026, 10, 12, 23, 0, tzinfo=SERVER_TZ)
    state = tmpdir()

    def rec(script, item, **kw):
        return dict({"queue": "早班", "queueId": "q1", "queueItemId": item, "script": script, "scriptId": "s-" + item,
                     "position": 0, "day": "2026-10-12", "days": ["Monday"]}, **kw)

    gameupdate._add_skip(state, rec("MaaEnd", "i2", source="queue"))       # a queue command's skip
    gameupdate._add_skip(state, rec("OK-WW", "i3", why="维护"))           # the update's
    gameupdate._add_skip(state, rec("MAA", "i1", why="维护"))
    gameupdate._add_skip(state, rec("MAA", "i1", source="queue"))          # held by both
    put, ok_restore = [], [False]

    def restorer(r):
        put.append(r["script"])
        return ok_restore[0]

    commands.restore_script_in_queue = restorer
    cfg = types.SimpleNamespace(state_dir=state)
    log = Log()
    roll = day_roll._DayRoll(cfg, log, now=D)
    check("the loop wakes just past midnight: 23:59:30 with an hour to sleep: 31 s",
          roll.cap_wait(3600, D.replace(minute=59, second=30)), 31.0)
    check("a nearer alarm stays", roll.cap_wait(10, D.replace(minute=59, second=30)), 10)
    check("before midnight nothing is put back: 23:59:59, first check after start (today's records only)",
          (roll.check(D.replace(minute=59, second=59)), put, roll.pending), ([], [], False))
    fresh = day_roll._DayRoll(cfg, Log(), now=D + timedelta(hours=1))
    ok_restore[0] = True
    check("a relay restart (not a reboot) after midnight puts back the day before's at once",
          fresh.check(D + timedelta(hours=1)), ["MaaEnd→「早班」"])
    gameupdate._add_skip(state, rec("MaaEnd", "i2", source="queue"))       # same state again for the rest
    ok_restore[0] = False
    put.clear()
    for r in gameupdate.skips(state):
        if r["script"] == "MAA":
            gameupdate._add_skip(state, dict(r, source="queue", sources=["queue"]))

    n1 = D + timedelta(hours=1, seconds=1)
    check("past midnight, AUTO-MAS not answering: first try fails, kept", (roll.check(n1), put, roll.pending),
          ([], ["MaaEnd"], True))
    check("…and the loop wakes in 2 minutes to try again, not at the next alarm (清单-1108 A-04)",
          roll.cap_wait(3600, n1), day_roll._DayRoll.RETRY_S)
    ok_restore[0] = True
    put.clear()
    check("the next wake puts it back", (roll.check(n1 + timedelta(minutes=5)), put),
          (["MaaEnd→「早班」"], ["MaaEnd"]))
    check("…and logs it", any("过了零点" in line for line in log.lines), True)

    # every round hands the loop's moment to the log back-fill, which starts once per start and per day
    calls = []
    real_step = error_evidence.backfill_step
    error_evidence.backfill_step = lambda c, now=None, **kw: calls.append((c is cfg, now)) or True
    try:
        at = D + timedelta(hours=2)
        roll.check(at)
        roll.check(at + timedelta(minutes=1))
        check("each check calls the step with this relay's config and the round's moment",
              calls, [(True, at), (True, at + timedelta(minutes=1))])
        error_evidence.backfill_step = lambda c, now=None, **kw: (_ for _ in ()).throw(RuntimeError("boom"))
        said = log.lines.count("exception")
        check("a step that breaks does not break the midnight put-back", roll.check(at + timedelta(minutes=2)), [])
        check("……and it is said (one log.exception)", log.lines.count("exception") - said, 1)
    finally:
        error_evidence.backfill_step = real_step
        error_evidence._backfill.update(day=None, thread=None)
    check("the update's holds stay (MAA keeps the update's, loses the queue's)",
          sorted((r["script"], tuple(sorted(gameupdate._sources(r)))) for r in gameupdate.skips(state)),
          [("MAA", ("update",)), ("OK-WW", ("update",))])
    put.clear()
    check("nothing more the same day", (roll.check(n1 + timedelta(hours=3)), put, roll.pending), ([], [], False))
    check("nothing open: no 2-minute wakes", roll.cap_wait(3600, n1 + timedelta(hours=3)), 3600)


def _part_due_weekdays_everywhere():
    """Every place that reads a queue's times asks plan.runs_at whether the time runs anything that day
    (audit 10-13: five places read raw queue times, and 「明日安排」 listed skipped items)."""
    from unittest import mock
    AUTOMAS = _fixture_automas(tmpdir() / "AUTO-MAS")
    _relay_env(AUTOMAS)
    from ark_relay.core import plan
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features import gameupdate, preupdate, runwatch, shutdown
    _fast_yaml()
    plan.maintenance_lines = lambda day: []      # official sites: no relay test may reach the internet
    QC = AUTOMAS / "config" / "queues.yaml"
    edit = _doc_editor(QC.read_text(encoding="utf-8"), QC)

    def at(day: int, hh: int, mm: int) -> datetime:
        return datetime(2026, 10, day, hh, mm, tzinfo=SERVER_TZ)   # 10-12 is a Monday

    def as_is(d):
        pass

    def morning_off_monday(d):
        _timeset(d, MORNING_UID).update(Days=_without("Monday"))

    def maaend_off_tuesday(d):
        d["data"][MORNING_UID]["QueueItem"]["data"][MAAEND_ITEM]["Schedule"].update(Days=_without("Tuesday"))

    def dues_today(now):
        return {q["name"]: [x.strftime("%H:%M") for x in q["dues"]] for q in gameupdate._queues_today(AUTOMAS, now)}

    def watched(now):
        return [(q["name"], hhmm) for q, hhmm, *_ in runwatch.overrun_moments(E, now)]

    E = _engine()
    edit(lambda d: _timeset(d, EVENING_UID).update(Days=["Monday"]))
    times = shutdown._schedule_times(E)
    check("shutdown: Monday 21:35 is next to Monday's 晚班 (a hand start otherwise)",
          shutdown._near_due(at(12, 21, 35), times), True)
    check("Tuesday 21:35 is not (晚班 runs on Mondays only)", shutdown._near_due(at(13, 21, 35), times), False)
    patches = {"": contextlib.nullcontext,
               "rw": lambda: mock.patch.object(runwatch, "planned_minutes", lambda *a: (60, 0)),
               "tm": lambda: mock.patch.object(plan, "_tomorrow", lambda: at(13, 12, 0))}    # tomorrow is a Tuesday
    tuesday_off = lambda d: _timeset(d, MORNING_UID).update(Days=_without("Tuesday"))   # noqa: E731
    for label, patch, fn, got, want in (
            ("engine control: Monday 08:59 wakes for 早班 09:00", "", as_is,
             lambda: "早班" in (E.next_deadline(at(12, 8, 59)) or (None, ""))[1], True),
            ("engine: 早班 off on Monday: that missed-run wake-up is gone", "", morning_off_monday,
             lambda: "早班" in (E.next_deadline(at(12, 8, 59)) or (None, ""))[1], False),
            ("runwatch control: Monday noon watches 早班 09:00", "rw", as_is,
             lambda: ("早班", "09:00") in watched(at(12, 12, 0)), True),
            ("runwatch: 早班 off on Monday: not watched", "rw", morning_off_monday,
             lambda: ("早班", "09:00") in watched(at(12, 12, 0)), False),
            ("runwatch: 晚班 (Sunday 21:30) still watched", "rw", morning_off_monday,
             lambda: ("晚班", "21:30") in watched(at(12, 12, 0)), True),
            ("preupdate control: Monday 08:00, 早班 runs OK-WW", "", as_is,
             lambda: preupdate.wanted_today(AUTOMAS, at(12, 8, 0)), True),
            ("preupdate: 早班 off on Monday: no pre-update wanted", "", morning_off_monday,
             lambda: preupdate.wanted_today(AUTOMAS, at(12, 8, 0)), False),
            ("gameupdate control: Monday 08:00 sees 早班 09:00", "", as_is,
             lambda: dues_today(at(12, 8, 0)).get("早班"), ["09:00"]),
            ("gameupdate: 早班 off on Monday: no 早班 due", "", morning_off_monday,
             lambda: dues_today(at(12, 8, 0)).get("早班"), []),
            ("gameupdate: 晚班 21:30 still there", "", morning_off_monday,
             lambda: dues_today(at(12, 8, 0)).get("晚班"), ["21:30"]),
            ("明日安排 control: 终末地 listed under 早班", "tm", as_is, lambda: "▸ 终末地" in plan.next_plan(AUTOMAS), True),
            ("明日安排: MaaEnd skipped on Tuesday: not listed", "tm", maaend_off_tuesday,
             lambda: "▸ 终末地" in plan.next_plan(AUTOMAS), False),
            ("明日安排: the rest of 早班 still listed", "tm", maaend_off_tuesday,
             lambda: ("🕘 09:00" in (t := plan.next_plan(AUTOMAS)), "▸ 鸣潮" in t), (True, True)),
            ("明日安排: 早班 off on Tuesday: its time is not listed", "tm", tuesday_off,
             lambda: "🕘 09:00" in plan.next_plan(AUTOMAS), False),
            ("明日安排: 晚班 still listed", "tm", tuesday_off, lambda: "🕘 21:30" in plan.next_plan(AUTOMAS), True)):
        edit(fn)
        with patches[patch]():
            check(label, got(), want)


def _part_shift_clock_after_retry():
    """A script that timed out and was retried by AUTO-MAS restarts the shift's clock (ledger #138); after
    a client update the scripts the relay re-ran itself are timed from the re-run (「⏰ 一直没出结果」)."""
    from unittest import mock
    from ark_relay.core import texts
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features import runwatch, shutdown

    class Store:
        def __init__(self, marks):
            self.marks = marks

        def get(self, ns, key):
            return self.marks.get(key) if ns == "marks" else None

    def eng_with(marks):
        return types.SimpleNamespace(state=types.SimpleNamespace(store=Store(marks)))

    def t(h, m, s=0, day=5):
        return datetime(2026, 11, day, h, m, s, tzinfo=SERVER_TZ)

    due = t(9, 0)
    LIMIT = 87          # 「近 7 天最长 87 分钟跑完」 in the 10:57 alarm
    DAY = "alerted:2026-11-05"
    check("retry_clock, no state at all (bare engine): None", runwatch.retry_clock(types.SimpleNamespace(), due, LIMIT),
          None)
    for label, marks, start, limit, want in (
            ("no marks: nothing restarts the clock", {}, due, LIMIT, None),
            ("MAA timed out at 09:48 and was retried: from 09:48", {DAY: ["超时|MAA|09:48:12", "队列超时|早班|09:00"]},
             due, LIMIT, t(9, 48, 12)),
            ("two timeouts in the run: the later one", {DAY: ["超时|MAA|09:48:12", "超时|MAA|10:30:00"]},
             due, LIMIT, t(10, 30)),
            ("a timeout before the shift's time does not count", {DAY: ["超时|MAA|08:59:59"]}, due, LIMIT, None),
            ("a timeout after the planned end (10:57) moves nothing", {DAY: ["超时|MaaEnd|10:57:01"]}, due, LIMIT, None),
            ("malformed marks are skipped", {DAY: ["超时|MAA|bad", "nonsense"]}, due, LIMIT, None),
            ("an evening shift's timeout after midnight is read from the next day",
             {DAY: [], "alerted:2026-11-06": ["超时|OK-WW|00:10:00"]}, t(21, 20), 180, t(0, 10, 0, day=6))):
        check(label, runwatch.retry_clock(eng_with(marks), start, limit), want)

    e = eng_with({DAY: ["超时|MAA|09:48:12"]})
    check("_overdue_from without the limit: the queue's time, as before", shutdown._overdue_from(e, due, ["MaaEnd"]), due)
    check("with the limit: from the retry", shutdown._overdue_from(e, due, ["MaaEnd"], LIMIT), t(9, 48, 12))
    e._gu_rerun_at, e._gu_reran = t(12, 2, 15), {"MaaEnd"}
    check("a later update re-run still wins", shutdown._overdue_from(e, due, ["MaaEnd"], LIMIT), t(12, 2, 15))
    e._gu_rerun_at = t(9, 30)
    check("an earlier update re-run loses to the later retry", shutdown._overdue_from(e, due, ["MaaEnd"], LIMIT),
          t(9, 48, 12))
    deadline = shutdown._overdue_from(eng_with({DAY: ["超时|MAA|09:48:12"]}), due, ["MaaEnd"], LIMIT) \
        + timedelta(minutes=LIMIT + runwatch.OVERRUN_SLACK_MIN)
    check("the 11-05 case: no alarm at 10:57", t(10, 57) < deadline, True)
    check("a MaaEnd that hangs after the retry is still caught (11:45)", deadline, t(11, 45, 12))

    # after a client update, without retry marks
    d1, rerun = t(9, 0, day=1), t(12, 2, 15, day=1)
    for label, reran, at, kinds, want in (
            ("no re-run: the queue's time", None, None, ["MAA"], d1),
            ("MAA re-run after the update: from 12:02", {"MAA"}, rerun, ["MAA"], rerun),
            ("another script also missing: still from the queue's time", {"MAA"}, rerun, ["MAA", "OK-WW"], d1),
            ("a different script was re-run: from the queue's time", {"OK-WW"}, rerun, ["MAA"], d1),
            ("yesterday's re-run does not move today's shift", {"MAA"}, datetime(2026, 10, 31, 22, 0, tzinfo=SERVER_TZ), ["MAA"], d1)):
        e = types.SimpleNamespace()
        if reran is not None:
            e._gu_rerun_at, e._gu_reran = at, reran
        check(label, shutdown._overdue_from(e, d1, kinds), want)

    auto = tmpdir() / "automas"
    write_mas_yaml(auto, queues=[mas_queue("q1", {"Name": "早班", "TimeEnabled": True},
                                           times=[("0", {"Enabled": True, "Time": "09:00"})],
                                           items=[("0", {"ScriptId": "s0"})])])
    with mock.patch.object(runwatch, "planned_minutes", lambda *a: (LIMIT, 7)):
        for label, marks, want in (("overrun deadline, no retry: 09:00 + 87 + 30", {}, t(10, 57)),
                                   ("MAA retried at 09:48: 09:48 + 87 + 30", {DAY: ["超时|MAA|09:48:12"]}, t(11, 45, 12))):
            stub = types.SimpleNamespace(cfg=types.SimpleNamespace(automas_dir=auto),
                                         state=types.SimpleNamespace(store=Store(marks)))
            check(label, [dl for _, hhmm, _, d, _, dl, _ in runwatch.overrun_moments(stub, t(10, 57)) if hhmm == "09:00"],
                  [want])

    old = texts.shift_no_result_body("早班", due, t(11, 50), "MaaEnd", LIMIT, 30, 7)
    check("no retry: the no-result text has no restart clause", "重新算" in old, False)
    new = texts.shift_no_result_body("早班", due, t(11, 50), "MaaEnd", LIMIT, 30, 7, restarted=t(9, 48, 12))
    check("after a retry it says when the clock restarted", "AUTO-MAS 09:48 重试，从那时重新算" in new, True)
    ov = texts.shift_overrun_body("早班", due, t(11, 50), LIMIT, 30, "", "", 7, restarted=t(9, 48, 12))
    check("the overrun text ends at the restarted deadline", "该在 11:45 前结束" in ov, True)
    ov0 = texts.shift_overrun_body("早班", due, t(11, 50), LIMIT, 30, "", "", 7)
    check("without a retry the overrun deadline is 10:57 as before", "该在 10:57 前结束" in ov0 and "重新算" not in ov0, True)


def _part_shiftcheck():
    """After-shift check (selfcheck/shiftcheck.py): the four sign-off items the relay had no check for,
    judged once after every finished morning / evening shift."""
    import inspect
    import logging
    from ark_relay.core import ledger, texts
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.core.statestore import StateStore
    from ark_relay.features import selfcheck, shutdown
    from ark_relay.features import selfcheck as shiftcheck

    def by_name(checks, name):
        return next(c for c in checks if c.name == name)

    green = shiftcheck.judge("", False, False, "", [])
    check("four items", len(green), 4)
    check("all green", [c.ok for c in green], [True] * 4)
    check("all green -> one line saying so", shiftcheck.summary("晚班", green), "收工体检（晚班）4 项都对")
    check("his own MAA settings are not judged (活动关优先 / 作战开关)",
          [c.name for c in green if "活动关" in c.name or "作战" in c.name], [])
    red = shiftcheck.judge(texts.annihilation_off_body("明日方舟 · 剿灭"), True, True, "2026-10-11 20:50",
                           [{"since": "2026-10-11 09:12:00", "until": "2026-10-11 09:40:00"},
                            {"since": "2026-10-11 10:00:00", "until": None}])
    ann, dbg, win = (by_name(red, n) for n in (texts.SHIFTCHECK_ANNIHILATION, texts.SHIFTCHECK_DEBUG,
                                               texts.SHIFTCHECK_TEST_WINDOW))
    check("annihilation Close, week not done -> red with the boot alarm's words",
          (ann.ok, ann.detail), (False, texts.annihilation_off_body("明日方舟 · 剿灭")))
    check("「下次跑完不关机」 armed -> holds, with a note", by_name(red, texts.SHIFTCHECK_SKIP).ok, True)
    check("debug mode on -> holds, the note says until when", (dbg.ok, "2026-10-11 20:50" in dbg.detail), (True, True))
    check("switches off -> no note", [c.detail for c in green], [""] * 4)
    check("a test window still open -> red, names the open one (not the closed one)",
          (win.ok, "10:00:00" in win.detail), (False, True))
    check("closed test windows only -> green",
          by_name(shiftcheck.judge("", False, False, "", [{"since": "a", "until": "b"}]), texts.SHIFTCHECK_TEST_WINDOW).ok,
          True)
    line = shiftcheck.summary("早班", red)
    check("red line counts two not held", line.startswith("收工体检（早班）4 项里 2 项不对、0 项判不了："), True)
    check("his switches follow as a note, not among 不对",
          line.split("；你自己开着的：")[1:], [f"{texts.SHIFTCHECK_SKIP}：{texts.SHIFTCHECK_SKIP_ON}；"
                                            f"{texts.SHIFTCHECK_DEBUG}：{texts.shiftcheck_debug_on('2026-10-11 20:50')}"])
    check("only the skip mark armed -> 都对 plus the note (10-13 10:00:31 said 1 项不对)",
          shiftcheck.summary("早班", shiftcheck.judge("", True, False, "", [])),
          f"收工体检（早班）4 项都对；你自己开着的：{texts.SHIFTCHECK_SKIP}：{texts.SHIFTCHECK_SKIP_ON}")
    check("red line is plain language", texts.plain(line), [])
    check("red line is one line (the daily report reads relay.log line by line)", "\n" in line, False)
    unread = shiftcheck.judge(None, False, False, "", [])
    check("annihilation switch unreadable -> cannot be judged (None), not green",
          by_name(unread, texts.SHIFTCHECK_ANNIHILATION).ok, None)
    check("unreadable line says 判不了", "1 项判不了" in shiftcheck.summary("晚班", unread), True)

    # once per finished shift, on the tick, before the report and the shutdown
    src = inspect.getsource(__import__("ark_relay.core.engine", fromlist=["Engine"]).Engine.tick)
    check("tick runs 收工体检 before 日报 and 关机", 0 < src.index('"收工体检"') < src.index('"日报"') < src.index('"关机"'),
          True)

    class Gate:
        def __init__(self, line=""):
            self.line = line

        def switch_off_line(self, now=None):
            return self.line

    class Rec(logging.Handler):
        def __init__(self):
            super().__init__()
            self.records = []

        def emit(self, record):
            self.records.append(record)

        def said(self):
            return [(r.levelno, r.getMessage()) for r in self.records]

    rec = Rec()
    shiftcheck._log_shiftcheck.addHandler(rec)
    shiftcheck._log_shiftcheck.setLevel(logging.DEBUG)
    td = tmpdir()
    (td / "automas" / "config").mkdir(parents=True)
    due = datetime(2026, 10, 11, 21, 30, tzinfo=SERVER_TZ)
    store = StateStore(td)
    eng = types.SimpleNamespace(cfg=types.SimpleNamespace(state_dir=td, automas_dir=td / "automas"),
                                state=types.SimpleNamespace(store=store, dir=td), _annihilation=Gate(""),
                                _handled_any=True, _last_round_manual=lambda now, entries: False)

    def shift(name, due_at, kinds, ran=None):
        """This boot's one shift `name` due at `due_at`, booted 15 minutes before, `ran` recorded a minute in."""
        shutdown._shift_queues = lambda e, n, b: [{"name": name, "due": due_at, "kinds": kinds}]
        eng._boot_time = lambda now: due_at - timedelta(minutes=15)
        eng._recent_entries = lambda now: [{"script": k, "started": (due_at + timedelta(minutes=1)).isoformat()}
                                           for k in (ran or ["MAA"])]

    real_queues = shutdown._shift_queues
    try:
        shift("晚班", due, ["MAA"])
        now = due + timedelta(hours=1)
        got = shiftcheck.maybe_run(eng, now)
        check("finished shift -> checked", got is not None and [c.ok for c in got], [True] * 4)
        check("the line went to relay.log at INFO", rec.said(), [(logging.INFO, "收工体检（晚班）4 项都对")])
        check("second tick of the same shift -> not again", shiftcheck.maybe_run(eng, now + timedelta(minutes=1)), None)
        check("the shift is remembered across a restart (state.json marks)",
              StateStore(td).get("marks", shiftcheck.MARK), due.isoformat())

        # the next morning's shift is checked again, every item red
        due2 = datetime(2026, 10, 12, 5, 0, tzinfo=SERVER_TZ)
        shift("早班", due2, ["MAA"])
        eng._annihilation = Gate(texts.annihilation_off_body("明日方舟 · 剿灭"))
        store.set("modes", "skip_next_shutdown", True)
        store.set("modes", "debug_until", "2099-01-01 00:00")
        (td / "test-windows.json").write_text(json.dumps([{"since": "2026-10-12 04:50:00", "until": None}]),
                                              encoding="utf-8")
        rec.records.clear()
        got = shiftcheck.maybe_run(eng, due2 + timedelta(hours=2))
        check("next shift, faults red and switches noted, read from the state files", got and [c.ok for c in got],
              [False, True, True, False])
        check("switch notes read from the state files", got and [bool(c.detail) for c in got][1:3], [True, True])
        check("red goes out as a WARNING (errwatch takes it to the group)", [r.levelno for r in rec.records],
              [logging.WARNING])
        check("red line names the morning shift", rec.records[0].getMessage().startswith("收工体检（早班）4 项里 2 项不对"),
              True)

        # not finished / not a scheduled shift: nothing
        due3 = due2 + timedelta(hours=16, minutes=30)
        later = due3 + timedelta(hours=1)
        shift("晚班", due3, ["MAA", "OK-WW"])
        check("a script of the shift not recorded yet -> not checked", shiftcheck.maybe_run(eng, later), None)
        check("still running -> no line (it may yet finish)",
              rec.records[-1:] and rec.records[-1].getMessage().startswith("收工体检（早班）"), True)
        rec.records.clear()
        shift("晚班", due3, ["MAA", "OK-WW"], ["MAA", "OK-WW"])
        eng._last_round_manual = lambda now, entries: True
        check("last round started by hand -> not checked", shiftcheck.maybe_run(eng, later), None)
        check("a due shift not judged says so once at INFO, in words the daily report quotes",
              rec.said(), [(logging.INFO, "收工体检（晚班）这班没查：最近一轮是手动触发的")])
        shiftcheck.maybe_run(eng, later + timedelta(minutes=1))
        check("not repeated on the next tick", len(rec.records), 1)
        check("the daily report quotes it",
              selfcheck.daily_lines("2026-10-12", "10-12 22:31:05 INFO    ark.shiftcheck  " + rec.records[0].getMessage()
                                    + "\n")[2:], ["· 收工体检（晚班）这班没查：最近一轮是手动触发的"])
        rec.records.clear()
        eng._last_round_manual = lambda now, entries: False
        eng._handled_any = False
        check("records never seen landing on this boot (relay restarted after the shift) -> not checked",
              shiftcheck.maybe_run(eng, later), None)
        eng._handled_any = True
        eng._boot_time = lambda now: None
        check("boot time unknown -> not checked", shiftcheck.maybe_run(eng, later), None)
        eng._boot_time = lambda now: due3 - timedelta(minutes=15)
        shutdown._shift_queues = lambda e, n, b: []
        check("no scheduled shift on this boot -> not checked", shiftcheck.maybe_run(eng, later), None)

        due4 = due3 + timedelta(hours=8)          # a queue with no name (plan gives "?"): labelled by its time
        shift("?", due4, ["MAA"])
        rec.records.clear()
        shiftcheck.maybe_run(eng, due4 + timedelta(hours=1))
        check("unnamed 05:xx queue -> 早班", rec.records and rec.records[0].getMessage().startswith("收工体检（早班）"), True)

        # a crash inside the check: ERROR, said in the line, retried on the next tick (not marked done)
        shift("晚班", due3, ["MAA", "OK-WW"], ["MAA", "OK-WW"])
        real_read = shiftcheck.read
        shiftcheck.read = lambda e, n: 1 / 0
        rec.records.clear()
        try:
            check("crash -> []", shiftcheck.maybe_run(eng, later), [])
        finally:
            shiftcheck.read = real_read
        check("crash is a relay fault: ERROR with its traceback (errwatch pushes it), saying the shift was not checked",
              [(r.levelno, r.getMessage(), bool(r.exc_info)) for r in rec.records],
              [(logging.ERROR, texts.shiftcheck_broken("晚班"), True)])
        retried = shiftcheck.maybe_run(eng, later + timedelta(minutes=1))
        check("crashed shift retries on next tick and completes", bool(retried) and len(retried) == 4, True)
        check("once completed, not run again", shiftcheck.maybe_run(eng, later + timedelta(minutes=2)), None)
    finally:
        shutdown._shift_queues = real_queues

    log = """10-11 21:20:00 INFO    ark.service  服务模式启动
10-11 21:21:00 INFO    ark.service  AUTO-MAS 自己起来了（等了 21 秒）
10-11 22:31:05 INFO    ark.shiftcheck  收工体检（晚班）4 项里 1 项不对、0 项判不了：调试模式：开着，到 2026-10-12 04:50，这期间跑完不关机
10-10 22:31:05 INFO    ark.shiftcheck  收工体检（晚班）4 项都对
10-11 06:40:00 INFO    ark.shiftcheck  收工体检（早班）4 项都对
"""
    lines = selfcheck.daily_lines("2026-10-11", log)
    check("the daily report quotes both shifts of the day after the two relay lines, not yesterday's",
          lines[2:], ["· 收工体检（晚班）4 项里 1 项不对、0 项判不了：调试模式：开着，到 2026-10-12 04:50，这期间跑完不关机",
                      "· 收工体检（早班）4 项都对"])
    check("the shift line does not count as a boot", lines[1], "· 调度程序开机：21:21 自己起来了（等了 21 秒）")
    check("no shift line -> still the two lines", len(selfcheck.daily_lines("2026-10-09", log)), 2)

    # audit 11-08 C-07: a test window left open does not take later scheduled runs out of the report
    real, tests = ledger.split_test([{"run_id": "t", "started": "2026-10-12T05:10:00+08:00"},
                                     {"run_id": "s", "started": "2026-10-12T09:00:00+08:00"}],
                                    [{"since": "2026-10-12T04:50:00+08:00", "until": None}])
    check("the run inside the window is a test", [e["run_id"] for e in tests], ["t"])
    check("the 09:00 shift, 4 h after it opened, is real", [e["run_id"] for e in real], ["s"])


def _part_next_deadline():
    """When the loop is allowed to sleep until - the one number that decides whether the relay wakes up at all."""
    tmp = _relay_env()
    AUTOMAS = tmp / "AUTO-MAS"

    def write_queues(times_by_name):
        """A queues.yaml shaped the way AUTO-MAS v5.10 writes it."""
        write_mas_yaml(AUTOMAS, scripts=[], queues=[
            mas_queue(f"q{i}", {"Name": name, "TimeEnabled": True},
                      times=[(str(n), {"Enabled": True, "Time": t}) for n, t in enumerate(times)],
                      items=[("0", {"ScriptId": "s0"})])
            for i, (name, times) in enumerate(times_by_name.items())])

    write_queues({"早班": ["09:00"], "晚班": ["21:30"]})
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features import echofarm
    from ark_relay.features.handle import MISSED_GRACE_MIN
    from ark_relay.features.shutdown import ISSUED_STUCK_MIN
    _fast_yaml()

    def build():
        return _engine(state_dir=tmpdir(), source=_NoSource(), _scripts_running=lambda: False)

    def at(hh, mm, day=8):
        return datetime(2026, 9, day, hh, mm, tzinfo=SERVER_TZ)

    e = build()
    when, why = e.next_deadline(at(8, 0))
    check("08:00: the next moment is 「早班漏没漏跑」 (09:25)", when, at(9, 0) + timedelta(minutes=MISSED_GRACE_MIN))
    check("理由点名了队列", "早班" in why, True)
    check("no wake-up checkpoint reason since 2026-10-10", "检查点" in why, False)
    check("09:10: still 「早班漏没漏跑」 (09:25)", e.next_deadline(at(9, 10))[0], at(9, 0) + timedelta(minutes=MISSED_GRACE_MIN))
    e._missed_alerted.add("2026-09-08/早班/09:00")
    check("已经告警过的队列不再排队（否则同一件事反复叫醒）：跳到晚班那一档", e.next_deadline(at(9, 10))[0].hour >= 21, True)
    e2 = build()
    check("日报没发时，21:30 的截止时刻必须在候选里", e2.next_deadline(at(21, 0)), (at(21, 30), "日报截止"))
    e2.state.mark_report_sent("2026-09-08")
    when, why = e2.next_deadline(at(21, 0))
    check("日报发过了就不再为它醒：换成别的理由", why != "日报截止", True)
    check("仍然有下一个时刻", when is not None, True)

    e3, bad = build(), []
    for hh in range(24):
        for mm in (0, 1, 29, 30, 31, 59):
            now = at(hh, mm)
            got = e3.next_deadline(now)
            if got is None:
                bad.append(f"{hh:02d}:{mm:02d} 没有下一个时刻")
            elif got[0] <= now:
                bad.append(f"{hh:02d}:{mm:02d} 给了过去的 {got[0]}")
    check("永远不给一个已经过去的时刻（给了循环就空转）：一天 144 个时刻全部合法", bad[:3], [])
    check("今天的都过完了就滚到明天，不许返回 None", e3.next_deadline(at(23, 59))[0].date(), at(0, 0, day=9).date())

    e4 = build()
    e4._shutdown_issued = True
    check("已经下过关机令就别再醒了：返回 None", e4.next_deadline(at(9, 0)), None)
    e4._shutdown_issued_at = at(9, 0)          # audit s2 F2: wake once to see the power-off went through
    got = e4.next_deadline(at(9, 1))
    check("关机令发出后只醒一次：醒在发令后 ISSUED_STUCK_MIN 分钟", got and got[0], at(9, 0) + timedelta(minutes=ISSUED_STUCK_MIN))
    check("那一刻过了就不再给过去的时刻", e4.next_deadline(at(9, 0) + timedelta(minutes=ISSUED_STUCK_MIN)), None)

    write_queues({"早班": ["07:15"], "晚班": ["21:30"]})
    when, why = build().next_deadline(at(6, 0))
    check("队列时间改了，醒来的时刻跟着挪到 07:15 那一档（读的是 AUTO-MAS 自己那份）", when,
          at(7, 15) + timedelta(minutes=MISSED_GRACE_MIN))
    check("理由点名新队列时刻", "07:15" in why, True)
    write_queues({"早班": ["坏掉的时刻"], "晚班": ["21:30"]})
    raised, got = "", None
    try:
        got = build().next_deadline(at(6, 0))
    except Exception as exc:  # noqa: BLE001
        raised = f"{type(exc).__name__}: {exc}"
    check("队列时间写坏了不许把整个循环带走：不抛异常", raised, "")
    check("坏的那档被跳过，好的还在", got is not None, True)
    write_queues({"早班": ["09:00"], "晚班": ["21:30"]})

    e7 = build()
    store = echofarm._store(e7.cfg.state_dir)
    store.set("queues", "echo_farm", {"boss": 1, "name": "天傀劫煞", "until": at(8, 30).strftime("%Y-%m-%d %H:%M"),
                                      "started": at(6, 2).strftime("%Y-%m-%d %H:%M"), "saved": {}})
    when, why = e7.next_deadline(at(7, 0))
    check("正在刷声骸时：先去看一眼它还活着没", "刷声骸" in why, True)
    check("而且很快就看", (when - at(7, 0)).total_seconds() / 60.0, float(echofarm.RESTART_QUIET_MINUTES))
    when2, why2 = e7.next_deadline(at(8, 29))
    check("快到点时叫醒的是收工那一下", "收工" in why2, True)
    check("就是 08:30 那一刻", when2.strftime("%H:%M"), "08:30")
    store.pop("queues", "echo_farm")
    check("没在刷的时候不多这两个闹钟", "刷声骸" in build().next_deadline(at(7, 0))[1], False)


def _part_next_plan_imports():
    """next_plan can be called at all (2026-09-04 it broke here), with or without an AUTO-MAS folder."""
    from ark_relay.core import plan
    d = tmpdir()
    check("next_plan without an AUTO-MAS folder returns text", isinstance(plan.next_plan(d), str), True)
    check("next_plan(None) returns text", isinstance(plan.next_plan(None), str), True)
    check("the moved helper _asar_value_labels is safe on empty input", (plan._asar_value_labels(None, d),
                                                                         plan._asar_value_labels(d, d)), ({}, {}))


def _part_next_queue_weekdays():
    """boot_stages._seconds_to_next_queue skips a queue time that runs nothing today (audit s23 F4, 10-13)."""
    import boot_stages
    from ark_relay.core import plan
    from ark_relay.core.config import SERVER_TZ

    def at(day, hh, mm):
        return datetime(2026, 10, day, hh, mm, tzinfo=SERVER_TZ)     # 10-13 is a Tuesday

    evening = {"name": "晚班", "times": ["21:30"], "items": ["maa2"]}
    saturday_morning = [{"name": "早班", "times": ["09:00"], "items": ["maa"], "days": {"09:00": ["Saturday"]}}, evening]
    item_off_tuesday = [{"name": "早班", "times": ["09:00"], "items": ["maaend"],
                         "entries": [("maaend", _without("Tuesday"))]}, evening]
    to_evening = (at(13, 21, 30) - at(13, 8, 40)).total_seconds() - 90
    for label, sched, now, want in (
            ("09:00 fires on Saturdays only, Tuesday 08:40: aims at 21:30", saturday_morning, at(13, 8, 40), to_evening),
            ("on a Saturday 08:40 the 09:00 queue counts", saturday_morning, at(17, 8, 40), 20 * 60 - 90.0),
            ("09:00's only item sits Tuesdays out: aims at 21:30", item_off_tuesday, at(13, 8, 40), to_evening),
            ("Wednesday 08:40: the 09:00 queue counts", item_off_tuesday, at(14, 8, 40), 20 * 60 - 90.0),
            ("21:29 -> the floor", saturday_morning, at(13, 21, 29), 120.0),
            ("after the last queue -> the no-queue-left figure", saturday_morning, at(13, 22, 0), 3600.0)):
        plan.schedule = lambda automas_dir, s=sched: s
        check(label, boot_stages._seconds_to_next_queue(None, now), want)


def _part_dispatch_guard_idle():
    """run-one.sh wait-idle waits on dispatch_guard.py idle's exit code; the busy gate counts scripts and games
    by install path, never itself (its own arguments name OK-WW)."""
    import runpy
    import psutil

    def idle_exit(procs_list: list[tuple[int, str, list[str]]]) -> int:
        """dispatch_guard.py idle's exit code with mocked psutil.process_iter."""
        real_iter, argv = psutil.process_iter, sys.argv
        psutil.process_iter = lambda attrs=None: [
            types.SimpleNamespace(info={"pid": pid, "name": name, "cmdline": cmd, "create_time": 1.0})
            for pid, name, cmd in procs_list]
        sys.argv = [str(GUARD), "idle"]
        try:
            runpy.run_path(str(GUARD), run_name="__main__")
        except SystemExit as e:
            return int(e.code or 0)
        finally:
            psutil.process_iter, sys.argv = real_iter, argv
        return 0

    for label, procs, want in (
            ("什么都没在跑 → 0", [(0, "System Idle Process", []), (1234, "explorer.exe", [])], 0),
            ("MaaEnd 在跑 → 3", [(4321, "MaaEnd.exe", [])], 3),
            ("只有游戏开着 → 3", [(5555, "Endfield.exe", [])], 3),
            ("OK-WW 自己的 python 在跑 → 3",
             [(1234, "explorer.exe", []), (7996, "pythonw.exe", [r"D:\ark\okww\data\apps\ok-ww\working\main.py"])], 3)):
        check(f"idle: {label}", idle_exit(procs), want)
    run_one = (ROOT / "scripts" / "mac" / "run-one.sh").read_text(encoding="utf-8")
    check("run-one.sh wait-idle 用的是 idle 的退出码，不 grep 状态那一行", ("--py \"$G\" idle" in run_one, "grep" in run_one),
          (True, False))

    g = _guard()
    check("OKWW_CMD_SUB 存在", bool(g.OKWW_CMD_SUB))
    check(f"判据是安装路径，带路径分隔符（{g.OKWW_CMD_SUB}）", "\\" in g.OKWW_CMD_SUB)
    for label, cmd, want in (
            ("AUTO-MAS 起的 pythonw",
             r"D:\ark\okww\data\apps\ok-ww\python\pythonw.exe D:\ark\okww\data\apps\ok-ww\working\main.py -t 1 -e", True),
            ("手动起的 python", r"D:\ark\okww\data\apps\ok-ww\python\python.exe main.py -t 2", True),
            ("闸门自己（参数里带 OK-WW）", r"C:\Python314\python.exe C:\ProgramData\winrun-run-123.py OK-WW", False),
            ("参数里带小写 ok-ww 的别的命令", r"C:\Python314\python.exe something.py --script ok-ww", False),
            ("中继自己", r"C:\Program Files\Python314\pythonservice.exe", False)):
        check(label, g._is_okww_cmdline(cmd), want)


def _part_dispatch_guard_silent():
    """dispatch_guard.py must not read "cannot ask" as "nothing there"."""
    import subprocess
    import time
    import urllib.error
    g = _guard()

    class Answer:
        def __init__(self, body):
            self.body = body

        def read(self):
            return self.body

    def snapshots(*answers):
        """urlopen answering the runtime-snapshot with each item in turn (the last one repeats); an exception is raised."""
        left = list(answers)

        def urlopen(*a, **k):
            item = left.pop(0) if len(left) > 1 else left[0]
            if isinstance(item, BaseException):
                raise item
            return Answer(item)
        return urlopen

    REFUSED = urllib.error.URLError(ConnectionRefusedError(61, "refused"))
    SNAP_EMPTY = json.dumps({"tasks": []}).encode()
    SNAP_MAA = json.dumps({"tasks": [{"taskId": "t1", "task": {"scripts": {"order": [{"uid": "s0"}], "data": {
        "s0": {"info": {"name": "MAA"}}}}}}]}).encode()
    SNAP_V59 = json.dumps({"tasks": [{"taskId": "t-v59", "mode": "AutoProxy", "task": {"scripts": {
        "order": [{"uid": "a"}, {"uid": "b"}],
        "data": {"a": {"info": {"name": "MAA"}}, "b": {"info": {"name": "MaaEnd"}}}}}}]}).encode()
    for label, answer, want in (("connection refused -> None", REFUSED, None),
                                ("timeout -> None", TimeoutError("timed out"), None),
                                ("not JSON -> None", b"<html>not json</html>", None),
                                ("an empty snapshot -> []", SNAP_EMPTY, []),
                                ("v5.9 nested scripts -> labels", SNAP_V59, [("t-v59", "MAA、MaaEnd")])):
        g.urllib.request.urlopen = snapshots(answer)
        check(f"live_tasks: {label}", _out(g.live_tasks)[0], want)

    sleeps, waits = [], []

    def stop_with(urlopen, running_seq):
        """stop_all with the snapshot answered by `urlopen` and running() giving `running_seq` in turn."""
        kills, runs = [], list(running_seq)
        g.urllib.request.urlopen = urlopen
        g.running = lambda: runs.pop(0) if len(runs) > 1 else runs[0]
        g.post = lambda *a, **k: {"message": "操作成功"}
        g._kill_by_name = lambda exe: kills.append(("name", exe))
        g._kill_pids = lambda pids: kills.extend(("pid", p) for p in pids)
        g.okww_pids = lambda: []
        real = (g.time.sleep, g._target_pids, g._wait_gone)
        g.time.sleep = lambda s: sleeps.append(s)
        g._target_pids = lambda **k: [4242]
        g._wait_gone = lambda pids, timeout: waits.append((tuple(pids), timeout)) or True
        sleeps.clear()
        waits.clear()
        try:
            ok, out = _out(g.stop_all)
        finally:
            g.time.sleep, g._target_pids, g._wait_gone = real
        return ok, out, kills

    ok, out, kills = stop_with(snapshots(REFUSED), [(["MAA"], [])])
    check("AUTO-MAS unreachable and MAA still up: no taskkill was run", kills, [])
    check("stop_all reports failure", ok, False)
    check("it does not claim nothing is running", "没有在跑的任务" in out, False)
    check("it says why it refused to kill", "不 taskkill" in out, True)
    ok, out, kills = stop_with(snapshots(SNAP_MAA, REFUSED), [(["MAA"], [])])
    check("the 12 s recheck cannot ask: no taskkill after a failed recheck", kills, [])
    check("stop_all reports failure after a failed recheck", ok, False)
    ok, out, kills = stop_with(snapshots(SNAP_EMPTY), [([], ["Endfield"]), ([], [])])
    check("AUTO-MAS answered nothing running and a game is left: taskkill was run", len(kills) > 0, True)
    check("stop_all reports clean after taskkill", ok, True)
    check("no fixed sleep: it waits on the processes, capped 12 s after the API stop and 8 s after the kill",
          (sleeps, waits), ([], [((4242,), g.STOP_WAIT_API_S), ((4242,), g.STOP_WAIT_S)]))
    ok, out, kills = stop_with(snapshots(REFUSED), [([], [])])
    check("AUTO-MAS unreachable but nothing running: no taskkill", kills, [])
    check("stop_all reports clean when nothing runs", ok, True)

    # _wait_gone ends the moment the process exits, and gives up at the cap (both children start at once)
    long = subprocess.Popen([sys.executable, "-I", "-S", "-c", "import time; time.sleep(60)"])
    short = subprocess.Popen([sys.executable, "-I", "-S", "-c", "import time; time.sleep(0.1)"])
    try:
        t0 = time.monotonic()
        gone = g._wait_gone([short.pid], 10)
        check("a process that exits in 0.1 s: True well before the 10 s cap", (gone, time.monotonic() - t0 < 5),
              (True, True))
        t0 = time.monotonic()
        gone = g._wait_gone([long.pid], 0.3)
        check("a process still running at the cap: False after ~0.3 s", (gone, 0.25 < time.monotonic() - t0 < 5),
              (False, True))
    finally:
        long.kill()
        long.wait()
        short.wait()
    check("no pids (or an unreadable process table): nothing to wait for", (g._wait_gone([], 5), g._wait_gone(None, 5)),
          (True, True))

    # a corrupt test-windows.json is not 'no window open'
    g.TEST_WINDOWS = str(tmpdir() / "test-windows.json")
    check("missing file: test-status says closed (exit 0)", _out(g.test_status)[0], 0)
    Path(g.TEST_WINDOWS).write_text('[{"since": "2026-10-10T01:00:00+08:00", "until": nu', encoding="utf-8")
    before = Path(g.TEST_WINDOWS).read_bytes()
    got, out = _out(g.test_status)
    check("test-status exits non-zero", isinstance(got, tuple) and got[1] not in (0, None), True)
    check("it does not print the closed status line", "测试窗口：没开" in out, False)
    for name, fn in (("test_on", lambda: g.test_on("MAA")), ("test_off", g.test_off)):
        got, _o = _out(fn)
        check(f"{name} exits non-zero", isinstance(got, tuple) and got[1] not in (0, None), True)
    check("the file is untouched", Path(g.TEST_WINDOWS).read_bytes(), before)


def _part_dispatch_guard_test_debug():
    """A test dispatch turns debug mode on first, and test-off turns off only what it turned on."""
    from ark_relay.features import commands as relay_commands
    from ark_relay.features import modes
    g = _guard()

    def setup():
        state = tmpdir()
        g.STATE_DIR = str(state)
        g.TEST_WINDOWS = str(state / "test-windows.json")
        dispatched.clear()
        return state

    def windows():
        return json.loads(Path(g.TEST_WINDOWS).read_text(encoding="utf-8"))

    def test_start():
        return _out(g.start, "OK-WW", test=True)

    dispatched = []
    g.status = lambda: []
    g.ids = lambda: {"OK-WW": "sid-okww"}
    POST = g.post = lambda path, body=None: dispatched.append(body["tasks"]["0"]["children"]["0"]["uid"]) or {
        "status": "success"}
    g._modes = lambda: modes

    state = setup()
    rc, out = test_start()
    check("debug off -> the test start turns it on before dispatching: dispatched", (rc, dispatched), (0, ["sid-okww"]))
    # the bodies it sends are the relay's own (commands.dispatch_body): AUTO-MAS's shape since 11-16 21:21
    check("one script: the same body as the relay's", g.start_body(script_id="sid-okww"),
          relay_commands.dispatch_body(script_id="sid-okww"))
    check("one queue: the same body as the relay's", g.start_body(queue_id="qid-m"),
          relay_commands.dispatch_body(queue_id="qid-m"))
    sent = []
    g.post = lambda path, body=None: sent.append((path, body)) or {"HTTP": 422, "msg": "Unprocessable"}
    real_qids, g.qids = g.qids, lambda: {"早班": "qid-m"}
    rc, out = _out(g.start_queue, "早班")
    g.post, g.qids = POST, real_qids
    check("start_queue sends the queue's body", sent, [("/api/dispatch/start", relay_commands.dispatch_body(queue_id="qid-m"))])
    check("a 422 is a refusal, said in words", (rc, "不认这次派发的写法" in out), (4, True))
    check("debug mode on", modes.debug_active(state), True)
    check("the window records the debug_until it wrote", windows()[-1].get("debug_set"), modes.debug_until(state))
    check("test-status says this window turned it on", "调试模式是这个窗口开的" in _out(g.test_status)[1], True)
    rc, out = _out(g.test_off)
    check("test-off: window closed", windows()[-1]["until"] is not None, True)
    check("test-off: debug mode off again", (rc, modes.debug_active(state)), (0, False))

    state = setup()           # 10-13: the morning shift spent 「下次跑完不关机」 (key :3), then a test
    modes.mark_shutdown_skipped(state, "2026-10-13:3")       # what take_skip's caller writes
    test_start()
    rc, out = _out(g.test_off)
    check("test-off: debug mode off", (rc, modes.debug_active(state)), (0, False))
    check("test-off: the spent mark's skipped occasion is still there (no power-off after the test)",
          modes.shutdown_skipped(state), "2026-10-13:3")
    state = setup()           # a skip debug mode itself recorded during the window
    test_start()
    modes.mark_shutdown_skipped(state, "2026-10-13:4", by_debug=True)   # shutdown.execute_tick, verdict "debug"
    _out(g.test_off)
    check("test-off: debug mode's own skip (told apart from the mark's) is cleared", modes.shutdown_skipped(state), "")

    state = setup()
    modes.set_debug(state, 2)
    before = modes.debug_until(state)
    rc, out = test_start()
    check("debug already on: dispatched", (rc, dispatched), (0, ["sid-okww"]))
    check("debug untouched", modes.debug_until(state), before)
    check("the window does not claim it", "debug_set" in windows()[-1], False)
    rc, out = _out(g.test_off)
    check("test-off leaves it on", (rc, modes.debug_until(state)), (0, before))
    state = setup()
    test_start()
    modes.set_debug(state, 3)
    extended = modes.debug_until(state)
    _out(g.test_off)
    check("changed during the window (e.g. extended from the phone): test-off leaves it as extended",
          modes.debug_until(state), extended)

    state = setup()

    class Broken:
        debug_active = staticmethod(lambda sd: False)
        debug_until = staticmethod(lambda sd: "")

        @staticmethod
        def set_debug(sd, cycles=1, off=False):
            raise OSError(13, "Access is denied")

    g._modes = lambda: Broken
    rc, out = test_start()
    check("debug mode cannot be written: the test dispatch is refused, non-zero", rc, 6)
    check("nothing dispatched", dispatched, [])
    check("says why", "调试模式开不了" in out and "Access is denied" in out, True)
    check("no test window opened", Path(g.TEST_WINDOWS).exists(), False)
    state = setup()
    g._modes = lambda: modes
    Path(g.TEST_WINDOWS).write_text("{not json", encoding="utf-8")
    rc, out = test_start()
    check("test-windows.json unreadable: refused with exit 5 before debug mode is switched on",
          rc[1] if isinstance(rc, tuple) else rc, 5)
    check("debug mode left off (nothing would ever turn it off again)", modes.debug_active(state), False)
    check("nothing dispatched", dispatched, [])
    check("the window file is left as it was", Path(g.TEST_WINDOWS).read_text(encoding="utf-8"), "{not json")

    state = setup()
    g.post = lambda path, body=None: {"HTTP": 500, "msg": "boom"}
    rc, out = test_start()
    check("a test dispatch AUTO-MAS refuses: exit 4, says it takes back the window and debug mode it opened",
          (rc, "撤掉这次开的测试窗口和调试模式" in out), (4, True))
    check("refused: window closed, debug mode off again",
          (windows()[-1]["until"] is not None, modes.debug_active(state)), (True, False))
    g.post = POST
    state = setup()
    test_start()
    g.post = lambda path, body=None: {"status": "failed", "message": "busy"}
    rc, out = test_start()
    g.post = POST
    check("refused inside an open window: exit 4, the window stays open, debug stays on",
          (rc, windows()[-1]["until"], modes.debug_active(state)), (4, None, True))
    _out(g.test_off)

    fresh = _guard(fresh=True)                    # its own copy: the stubs above stay on g
    fresh.running = lambda: ([], [])
    fresh.post = lambda path, body=None: {"HTTP": 502, "msg": "Bad Gateway"}
    rc, out = _out(fresh.start, "OK-WW")
    check("script list answered with an HTTP error: start exits 4, says the list could not be read (not a KeyError)",
          (rc, "问不到 AUTO-MAS 的脚本表" in out), (4, True))
    rc, out = _out(fresh.start_queue, "早班")
    check("start_queue: exit 4, says the list could not be read", (rc, "问不到 AUTO-MAS 的队列表" in out), (4, True))
    fresh.running = lambda: ([], ["Endfield"])
    fresh._status_details = lambda *a, **k: None
    rc, out = _out(fresh.start, "OK-WW")
    check("a game left open is not idle: a dispatch is refused with the game named",
          (rc, "Endfield" in out and "拒绝派发" in out), (2, True))
    rc, out = _out(fresh.start_queue, "早班")
    check("start_queue refused too", (rc, "Endfield" in out), (2, True))
    check("Wuthering Waves.exe (the launcher) is a game too", "Wuthering Waves.exe" in fresh.GAME_EXES, True)

    state = setup()
    rc, out = _out(g.start, "OK-WW")
    check("a normal (non-test) dispatch does not touch debug mode", (rc, modes.debug_active(state)), (0, False))


def _part_dispatch_note_timing():
    """The relay notes "this run is mine" right before the dispatch call, after the OK-WW overlay step."""
    tmp = _relay_env()
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features import commands, trigger
    from ark_relay.features import okww_overlay as ov
    clock = {"t": datetime(2026, 10, 13, 8, 0, 0, tzinfo=SERVER_TZ)}
    created: list = []

    def slow_overlay(where):
        clock["t"] += timedelta(seconds=120)     # an overlay step that takes two minutes
        return ""

    def mas(path, body=None):
        if path == "/api/scripts/get":
            return {"data": {"s1": {"Info": {"Name": "OK-WW"}}}}
        if path == "/api/queue/get":
            return {"data": {"q1": {"Info": {"Name": "早班"}}}}
        # AUTO-MAS labels the relay's start manual_task, like a click on its screen.
        top = body["tasks"]["0"]       # the queue, or "-" with the one script under it (commands.dispatch_body)
        created.append(trigger.Task(id=top["children"]["0"]["uid"] if top["uid"] == "-" else top["uid"],
                                    mode="AutoProxy", source=trigger.MANUAL, created=clock["t"] + timedelta(seconds=2)))
        return {"status": "success"}

    real_note = trigger.note_dispatch
    ov.retry_pending, commands._mas = slow_overlay, mas
    trigger.note_dispatch = lambda state_dir, what, now=None: real_note(state_dir, what, now=clock["t"])
    state = tmp / "state"
    check("a slow overlay step before a single-script dispatch: dispatched", commands.run_script("OK-WW")[0], True)
    check("the relay's own run is not hand-started", trigger.hand_started_task(created[-1], state), False)
    clock["t"] += timedelta(hours=1)
    check("a slow overlay step before a queue dispatch: dispatched", commands._run_now("早班")[0], True)
    check("the relay's own run is not hand-started", trigger.hand_started_task(created[-1], state), False)


def _part_runwatch_main():
    """Watch a running queue: push every timeout at once, and a shift that overruns."""
    import logging
    from unittest import mock
    tmp = _relay_env()
    AUTOMAS = tmp / "AUTO-MAS"
    (AUTOMAS / "debug").mkdir(parents=True)
    write_mas_yaml(AUTOMAS, scripts=[], queues=[
        mas_queue(uid, {"Name": name, "TimeEnabled": True}, times=[("0", {"Enabled": True, "Time": t})],
                  items=[("0", {"ScriptId": "s0"})])
        for uid, name, t in ((MORNING_UID, "早班", "09:00"), (EVENING_UID, "晚班", "21:30"))])
    from ark_relay.core import engine as eng
    from ark_relay.core import plan as _plan
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features import handle as _handle
    from ark_relay.features import runwatch
    from ark_relay.features import trigger as _trigger
    _fast_yaml()
    APPLOG = AUTOMAS / "debug" / "app.log"
    LINES = [
        "2026-10-01 09:18:20.376 | INFO     | OK-WW 自动代理 | 用户 wuwa - 尝试次数: 1/3",
        "2026-10-01 09:18:20.701 | INFO     | OK-WW 自动代理 | 启动 OK-WW 进程: D:\\ark\\okww\\ok-ww.exe -t 1 -e",
        "2026-10-01 11:20:12.246 | INFO     | OK-WW 自动代理 | OK-WW 任务结果: OK-WW 运行超时, 日志锁已释放",
        "2026-10-01 11:20:12.255 | WARNING  | OK-WW 自动代理 | 用户 wuwa - OK-WW 代理异常: OK-WW 运行超时",
        "2026-10-01 11:20:22.291 | INFO     | OK-WW 自动代理 | 用户 wuwa - 尝试次数: 2/3",
        "2026-10-01 13:21:12.400 | INFO     | OK-WW 自动代理 | OK-WW 任务结果: OK-WW 运行超时, 日志锁已释放",
        "2026-10-01 13:21:22.468 | INFO     | OK-WW 自动代理 | 用户 wuwa - 尝试次数: 3/3",
        "2026-10-01 15:23:06.615 | INFO     | OK-WW 自动代理 | OK-WW 任务结果: OK-WW 运行超时, 日志锁已释放",
        "2026-10-01 15:23:07.031 | INFO     | MaaEnd 自动代理 | 用户 endfield - 原配置阶段尝试次数: 1/3",
        "2026-10-01 16:10:00.012 | INFO     | MaaEnd 自动代理 | MaaEnd 任务结果: MaaEnd 进程超时, 日志锁已释放",
        "2026-10-01 16:10:02.996 | INFO     | MaaEnd 自动代理 | 用户 endfield - 原配置阶段尝试次数: 2/3",
    ]

    def at(hh, mm, day=1, month=10):
        return datetime(2026, month, day, hh, mm, tzinfo=SERVER_TZ)

    def write_log(upto, frm=0, mode="w"):
        with APPLOG.open(mode, encoding="utf-8") as fh:
            fh.write("".join(ln + "\n" for ln in LINES[frm:upto]))

    def build():
        return _engine(state_dir=tmpdir(), source=_NoSource(), _scripts_running=lambda: False)

    def alarms(e):
        return [(t, b) for t, b, a in e.notifier.sent if a]

    # 10-01 replay: OK-WW's first timeout at 11:20 is pushed at once
    write_log(4)
    e = build()
    e._run_watch(at(11, 21))
    got = alarms(e)
    check("one alarm", len(got), 1)
    check("names the game and script", bool(got) and "鸣潮（OK-WW）" in got[0][0], True)
    check("says attempt 1/3, start and end", bool(got) and "第 1/3 次跑超时：09:18 开跑，11:20" in got[0][1], True)
    check("says how many retries are left", bool(got) and "再试 2 次" in got[0][1], True)
    write_log(8, 4, "a")
    e._run_watch(at(13, 22))
    e._run_watch(at(15, 24))
    got = alarms(e)
    check("the second and third OK-WW timeouts the same day are pushed too: three alarms", len(got), 3)
    check("second: attempt 2/3", len(got) > 1 and "第 2/3 次跑超时：11:20 开跑，13:21" in got[1][1], True)
    check("third: the last attempt", len(got) > 2 and "第 3/3 次跑超时" in got[2][1] and "这已是最后一次" in got[2][1], True)
    check("no 「不重复报」 promise any more", any("不重复报" in b for _, b in got), False)
    e._run_watch(at(15, 25))
    check("the same line is not pushed twice", len(alarms(e)), 3)
    write_log(11, 8, "a")
    e._run_watch(at(16, 11))
    got = alarms(e)
    check("MaaEnd's first timeout at 16:10 is its own alarm: four alarms now", len(got), 4)
    check("the fourth is 终末地", len(got) == 4 and "终末地（MaaEnd）" in got[3][0], True)
    check("first attempt, 15:23 to 16:10", len(got) == 4 and "第 1/3 次跑超时：15:23 开跑，16:10" in got[3][1], True)
    write_log(11)
    e2 = build()
    e2._run_watch(at(17, 30))
    check("a relay started later does not replay the morning: nothing older than 30 minutes is news", alarms(e2), [])
    write_log(4)
    e3 = build()
    e3.notifier.fail = True
    e3._run_watch(at(11, 21))
    check("nothing sent while the channel fails", alarms(e3), [])
    e3.notifier.fail = False
    e3._run_watch(at(11, 22))
    check("an alarm that could not be sent is sent on the next tick", len(alarms(e3)), 1)

    # an alarm still unsent when it goes stale: one WARNING, not dropped silently (audit s18 F3)
    said = []
    h = type("H", (logging.Handler,), {"emit": lambda self, r: said.append((r.levelno, r.getMessage()))})()
    runwatch.log.addHandler(h)
    e3b = build()
    e3b.notifier.fail = True
    e3b._run_watch(at(11, 21))
    said.clear()
    e3b._run_watch(at(12, 0))
    gave_up = [m for lv, m in said if lv == logging.WARNING and "不再重试" in m]
    check("one WARNING says the timeout alarm was given up", len(gave_up), 1)
    check("it names the script and the time", bool(gave_up) and "OK-WW 11:20" in gave_up[0], True)
    said.clear()
    e3b._run_watch(at(12, 1))
    check("not said again", [m for lv, m in said if "不再重试" in m], [])
    check("a stale line read fresh from app.log is still dropped quietly",
          runwatch.check_timeouts(e3b, [runwatch.Timeout(at(9, 0), "MAA", "进程超时")], at(12, 0)), [])
    check("... with no WARNING", [m for lv, m in said if "不再重试" in m], [])
    runwatch.log.removeHandler(h)
    write_log(0)
    e4 = build()
    e4._run_watch(at(11, 0))
    write_log(4)
    e4._run_watch(at(11, 21))
    check("app.log rotated (AUTO-MAS restarted): read from the start again, timeout found", len(alarms(e4)), 1)

    # ---- shift overrun: planned end = longest finish of the last 7 days, from the ledger
    def t(day, hh, mm, ss=0, month=9):
        return datetime(2026, month, day, hh, mm, ss, tzinfo=SERVER_TZ)

    def seed(state):
        """Ledger shapes of 09-24..09-30 (morning) plus a 21:30 evening run each day."""
        morning_end = {24: (10, 50), 25: (10, 0), 26: (9, 49), 27: (9, 53), 29: (9, 49), 30: (9, 47)}
        for d, (hh, mm) in morning_end.items():
            rows = [("MAA", t(d, 9, 0, 50), t(d, 9, 18)), ("OK-WW", t(d, 9, 18, 30), t(d, 9, 30)),
                    ("MaaEnd", t(d, 9, 31), t(d, hh, mm))]
            if d == 30:     # a make-up run hours later is not part of the shift
                rows.append(("MaaEnd", t(d, 15, 33), t(d, 15, 48)))
            rows.append(("MAA", t(d, 21, 30, 50), t(d, 21, 45 + d % 5)))
            _write_ledger(state, t(d, 0, 0), rows)
        _write_ledger(state, t(28, 0, 0), [
            ("MAA", t(28, 9, 0, 52), t(28, 9, 4, 4)), ("MAA", t(28, 9, 4, 8), t(28, 9, 27, 32)),
            ("OK-WW", t(28, 9, 27, 53), t(28, 10, 28, 37)), ("MaaEnd", t(28, 10, 29, 47), t(28, 11, 22, 10)),
            ("MaaEnd", t(28, 12, 3, 14), t(28, 12, 40, 2)), ("MAA", t(28, 21, 30, 54), t(28, 21, 46, 29))])

    def snap(okww, maaend, queue=MORNING_UID):
        status = {"MAA": "完成", "OK-WW": okww, "MaaEnd": maaend}
        return {"tasks": [{"taskId": "8f47a684", "mode": "AutoProxy", "queueId": queue, "log": "正在启动游戏...",
                           "task": {"scripts": {"order": [{"uid": f"s{i}"} for i in range(3)], "data": {
                               f"s{i}": {"info": {"name": k, "status": v}} for i, (k, v) in enumerate(status.items())}}}}]}

    def planned(e, day=1):
        return runwatch.planned_minutes(e, 9, 0, at(9, 0, day=day))

    def fail_day(state, day, timeout=False):
        """Mark every record of 09-<day> failed, the way a retry day looks in the ledger."""
        def fn(rows):
            for r in rows:
                r["ok"], r["failed_tasks"] = False, ["OK-WW 运行超时" if timeout else "MAA 未能正确登录 PRTS"]
        _edit_ledger(state, f"2026-09-{day}", fn)

    e5 = build()
    seed(e5.state)
    check("早班: 220 minutes (09-28, hole included)", planned(e5), (220, 7))
    check("晚班: 19 minutes", runwatch.planned_minutes(e5, 21, 30, at(21, 30))[0], 19)
    check("make-up run on 09-30 is not counted", runwatch.run_minutes(e5.state.read_ledger("2026-09-30"), t(30, 9, 0)), 47)
    check("no history -> fallback", planned(build()), (180, 0))

    def failed_okww(rows):
        for r in rows[1:]:
            r["ok"], r["failed_tasks"] = False, ["OK-WW 运行超时"]
        rows.append({"run_id": "me", "script": "MaaEnd", "started": at(15, 23).isoformat(),
                     "finished": at(17, 40).isoformat(), "ok": True})
    _write_ledger(e5.state, at(0, 0), [("MAA", at(9, 0), at(9, 18)), ("OK-WW", at(9, 18), at(11, 20)),
                                       ("OK-WW", at(11, 20), at(13, 21)), ("OK-WW", at(13, 21), at(15, 23))])
    _edit_ledger(e5.state, "2026-10-01", failed_okww)
    check("10-01 itself (failed, seven hours) does not become tomorrow's limit: 10-02 早班 stays 220",
          planned(e5, 2)[0], 220)
    _write_ledger(e5.state, at(0, 0), [("MAA", at(9, 0), at(9, 18)), ("OK-WW", at(9, 18), at(10, 20)),
                                       ("MaaEnd", at(10, 20), at(15, 40))])
    rows = _edit_ledger(e5.state, "2026-10-01", lambda rows: rows[-1].update(
        raw={"maaend_result": "MaaEnd 进程超时", "maaend_done_then_hung": True}))
    check("a MaaEnd that did every task and then hung (booked ok) reads as a timeout (audit 11-08 B-D17)",
          runwatch._timed_out(rows[-1]), True)
    check("……so 10-01's 400 minutes do not raise 10-02's 早班 limit", planned(e5, 2)[0], 220)
    check("an MAA record whose own result says 超时 too", runwatch._timed_out({"ok": True, "raw": {"maa_result": "MAA 进程超时"}}),
          True)
    check("a plain clean record is not", runwatch._timed_out({"ok": True, "raw": {"maaend_result": "Success!"}}), False)
    e5.state.ledger_path("2026-10-01").unlink()

    e9 = build()
    seed(e9.state)
    for d in (24, 25, 29, 30):
        fail_day(e9.state, d)
    check("the real 09-24..09-30 mix: only 26/27/28 clean -> three clean days are enough", planned(e9), (220, 3))
    fail_day(e9.state, 26)
    check("fewer than three clean days: 2 clean -> the 7 non-timeout days", planned(e9), (220, 7))
    fail_day(e9.state, 28, timeout=True)
    check("a timed-out day never counts", planned(e9), (110, 6))
    for d in (24, 25, 26, 27, 29, 30):
        fail_day(e9.state, d, timeout=True)
    check("only when every day timed out -> 180", planned(e9), (180, 0))

    real_win, real_snap = eng.config.IS_WINDOWS, eng._automas_snapshot
    eng.config.IS_WINDOWS = True
    write_log(0)
    eng._automas_snapshot = lambda: snap("运行", "等待")
    e5._run_watch(at(13, 9))
    check("10-01, still running (09:00 + 220 + 30 = 13:10): 13:09 not yet", alarms(e5), [])
    e5._run_watch(at(13, 10))
    got = alarms(e5)
    check("13:10: one alarm", len(got), 1)
    check("title", bool(got) and got[0][0] == "⏰ 早班超时还没跑完", True)
    check("body has the numbers", bool(got) and "已跑 250 分钟" in got[0][1] and "220 + 30" in got[0][1], True)
    check("body has each script's state", bool(got) and "OK-WW 运行" in got[0][1], True)
    e5._run_watch(at(14, 0))
    check("not repeated the same day", len(alarms(e5)), 1)
    e6 = build()
    seed(e6.state)
    for label, snapshot in (("the shift already finished: nothing", lambda: snap("异常", "完成")),
                            ("a task of another queue: nothing", lambda: snap("运行", "等待", queue="someone-else")),
                            ("AUTO-MAS cannot be asked: nothing", lambda: None)):
        eng._automas_snapshot = snapshot
        e6._run_watch(at(13, 30))
        check(label, alarms(e6), [])
    e7 = build()
    seed(e7.state)
    eng._automas_snapshot = lambda: snap("等待", "等待", queue=EVENING_UID)
    e7._run_watch(at(22, 18))
    check("晚班 (21:30 + 19 + 30 = 22:19): 22:18 not yet", alarms(e7), [])
    e7._run_watch(at(22, 19))
    check("22:19: alarm", [x[0] for x in alarms(e7)], ["⏰ 晚班超时还没跑完"])

    # a 晚班 the relay starts late (the phone's run_now) is timed from its own start (11-09 #151)
    late_at = datetime(2026, 10, 2, 0, 52, 21, tzinfo=SERVER_TZ)

    def late(hh, mm, ss=0):
        return datetime(2026, 10, 2, hh, mm, ss, tzinfo=SERVER_TZ)

    def late_engine(noted_at=late_at, created="2026-10-02 00:52:21.335", source="manual_task"):
        e = build()
        seed(e.state)
        APPLOG.write_text(f"{created} | INFO     | 业务调度 | 创建任务: 8f47a684-1111-4222-8333-944455556666, "
                          f"模式: AutoProxy, 触发来源: {source}\n", encoding="utf-8")
        # phone/commands.py notes every run_now it dispatches; one noted hours away is not this task's
        _trigger.note_dispatch(e.cfg.state_dir, "run_now 晚班", now=noted_at)
        return e

    el = late_engine()
    el._run_watch(late(0, 52, 28))
    check("00:52:28, 7 s into the late run: no alarm", alarms(el), [])
    el = late_engine()
    el._run_watch(late(1, 41))
    check("01:41, before 00:52:21 + 19 + 30: no alarm", alarms(el), [])
    el._run_watch(late(1, 42))
    got = alarms(el)
    check("01:42, past its own end: one alarm", [x[0] for x in got], ["⏰ 晚班超时还没跑完"])
    body = got[0][1] if got else ""
    check("the body counts from 00:52, not 21:30",
          ("晚班排的是 21:30，这趟 00:52 才开跑，到现在 01:42 还没跑完，已跑 49 分钟" in body,
           "该在 01:41 前结束" in body, "22:19" in body, "重试" in body), (True, True, False, False))
    el = late_engine()
    _handle._mark_alerted(el, "2026-10-02", "超时|MAA|01:10:00")
    el._run_watch(late(1, 42))
    check("a timeout AUTO-MAS retried at 01:10 inside the late run restarts its clock", alarms(el), [])
    el._run_watch(late(1, 59))
    got = alarms(el)
    check("……so it alarms at 01:10 + 19 + 30 = 01:59, saying both",
          bool(got) and "这趟 00:52 才开跑" in got[0][1] and "AUTO-MAS 01:10 重试" in got[0][1]
          and "该在 01:59 前结束" in got[0][1], True)
    el = late_engine(created="2026-10-01 21:30:00.780", source="scheduled_task")
    el._run_watch(at(22, 18))
    el._run_watch(at(22, 19))
    got = alarms(el)
    check("AUTO-MAS's own timer task (created 21:30:00.780) keeps the 21:30 clock",
          bool(got) and "晚班 21:30 开跑" in got[0][1] and "才开跑" not in got[0][1], True)
    el = late_engine(noted_at=late_at - timedelta(hours=2))
    el._run_watch(late(1, 42))
    check("the same late task started by a person: not the shift, no overrun alarm", alarms(el), [])
    write_log(0)

    e10 = build()
    eng._automas_snapshot = lambda: snap("运行", "等待")
    e10._run_watch(at(12, 30))
    got = alarms(e10)
    check("no usable day (audit s1 #4): 09:00 + 180 + 30 -> alarm at 12:30", len(got), 1)
    check("no history: says there is no record to go by",
          bool(got) and "没有可参考的记录，按 180 分钟算" in got[0][1] and "近 7 天" not in got[0][1], True)
    check("with history: still quotes the 7 days", "近 7 天和前两周同一天里最长 220 分钟跑完" in alarms(e5)[0][1], True)
    eng.config.IS_WINDOWS, eng._automas_snapshot = real_win, real_snap

    e8 = build()
    e8._scripts_running = lambda: True
    d = e8.next_deadline(at(10, 0))
    check("the loop comes back every minute while something runs", d and d[0] == at(10, 0) + timedelta(seconds=60), True)
    e8._scripts_running = lambda: False
    d = e8.next_deadline(at(10, 0))
    check("idle: no one-minute wake", bool(d) and d[0] == at(10, 0) + timedelta(seconds=60), False)

    # a queue time not exactly HH:MM: still watched, or said once (audit row runwatch.py:250)
    odd = tmp / "odd-automas"
    write_mas_yaml(odd, queues=[mas_queue("q1", {"Name": "早班", "TimeEnabled": True},
                                          times=[("0", {"Enabled": True, "Time": "09:00:00"}),
                                                 ("1", {"Enabled": True, "Time": "nine"})],
                                          items=[("0", {"ScriptId": "s0"})])])
    warned = Grab()
    _plan.log.addHandler(warned)
    getattr(_plan, "_last_error", {}).clear()
    stub = types.SimpleNamespace(cfg=types.SimpleNamespace(automas_dir=odd))
    noon = datetime(2026, 10, 10, 12, 0, tzinfo=SERVER_TZ)
    with mock.patch.object(runwatch, "planned_minutes", lambda *a: (60, 0)):
        got = [(hhmm, due.strftime("%H:%M")) for _, hhmm, _, due, _, _, _ in runwatch.overrun_moments(stub, noon)]
        check("09:00:00 is watched as 09:00", got, [("09:00", "09:00")])
        check("an unparsable time is said, naming it", sum("nine" in w for w in warned.lines), 1)
        list(runwatch.overrun_moments(stub, noon))
        check("same condition again -> no second WARNING", sum("nine" in w for w in warned.lines), 1)
    _plan.log.removeHandler(warned)


def _part_runwatch_chain_retry():
    """The overrun limit counts a shift whose failed attempt AUTO-MAS retried successfully as clean."""
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features import runwatch
    FIX = fx_dir(RELAY, "fixtures") / "runwatch-chain-1005-1012"

    def morning(day):
        rows = [json.loads(x) for x in (FIX / f"ledger-2026-10-{day:02d}-morning.jsonl").read_text(
            encoding="utf-8").splitlines() if x.strip()]
        return runwatch._chain(rows, datetime(2026, 10, day, 9, 0, tzinfo=SERVER_TZ))

    for label, day, want in (
            ("10-12: MaaEnd 10:05 failed, its 10:59 retry succeeded -> clean; "
             "the hand-started OK-WW 11:41-11:49 does not lengthen it", 12, (158, True, False)),
            ("10-08: three failed MaaEnd attempts, the last (10:35-11:12) succeeded -> clean", 8, (132, True, False)),
            ("10-05: MaaEnd's last record failed (a retry used up by its self-update) -> not clean", 5,
             (150, False, False))):
        check(label, morning(day), want)


def _part_run_limit():
    """Endfield's failure retry limit in AUTO-MAS checked once per boot, kept at 1 (the user's 11-05 decision;
    queues.step via Engine._run_limit_guard)."""
    import logging
    from ark_relay.core import engine as engine_mod
    from ark_relay.core import texts
    from ark_relay.core.notify import route_of
    from ark_relay.features import commands, errwatch
    from ark_relay.features import queues as R

    def Eng():
        return types.SimpleNamespace(notifier=_Notes())

    state = {"limit": 1, "up": True, "refuse": "", "writes": 0, "reads": 0, "dupe": False, "nokey": False}

    def fake_backend():
        state["reads"] += 1
        if not state["up"]:
            return None, ""
        end = {"Info": {"Name": "MaaEnd"}, "Run": {} if state["nokey"] else {"RunTimesLimit": state["limit"]}}
        data = {"sid-end": end, "sid-ark": {"Info": {"Name": "MAA"}, "Run": {"RunTimesLimit": 3}}}
        if state["dupe"]:
            data["sid-end2"] = {"Info": {"Name": "maaend"}, "Run": {"RunTimesLimit": 3}}
        return {"data": data}, ""

    def fake_write(reply, script, path, value):
        state["writes"] += 1
        check("只改终末地的 Run.RunTimesLimit、改成 1", (script, path, value), ("MaaEnd", "Run.RunTimesLimit", 1))
        if state["refuse"]:
            return False, "调度程序没有接受这次修改：" + state["refuse"]
        state["limit"] = value
        return True, "失败重试上限 3 → 1（调度程序已确认）"

    class Lines(logging.Handler):
        def __init__(self):
            super().__init__()
            self.recs = []

        def emit(self, record):
            self.recs.append(record)

    LINES = Lines()
    logging.getLogger(R.__name__).addHandler(LINES)
    logging.getLogger(R.__name__).setLevel(logging.DEBUG)
    commands._backend_scripts = fake_backend
    commands._script_item_via_api = fake_write
    check("目标：终末地 Run.RunTimesLimit = 1", (R.SCRIPT, R.PATH, R.LIMIT), ("MaaEnd", "Run.RunTimesLimit", 1))
    e = Eng()
    check("是 1：核过", R.step(e), True)
    check("没写", state["writes"], 0)
    check("没通知（这次开机就算核过了）", e.notifier.sent, [])
    state["limit"] = 3
    LINES.recs.clear()
    check("被改回 3：核过", R.step(e), True)
    check("改回 1", (state["writes"], state["limit"]), (1, 1))
    check("没推送", e.notifier.sent, [])
    check("技术日志记了一行 INFO", [(r.levelname, "改回 1" in r.getMessage()) for r in LINES.recs], [("INFO", True)])
    e = Eng()
    state.update(limit=3, refuse="正在运行，无法更新配置项", writes=0)
    check("调度程序在跑、不收改动：这次没核完", R.step(e), False)
    check("在跑时改不了：不报警", e.notifier.sent, [])
    state["refuse"] = ""
    check("跑完那一轮核完", R.step(e), True)
    check("改回去了", state["limit"], 1)
    check("还是没推送", e.notifier.sent, [])
    e = Eng()
    state.update(limit=3, refuse="写入失败: 连接被拒绝", writes=0)
    LINES.recs.clear()
    check("别的原因改不回来：核完（已报）", R.step(e), True)
    check("第一次就进群", [(t, a) for t, _, a in e.notifier.sent], [(texts.RUN_LIMIT_STUCK, True)])
    check("报警进群", route_of(texts.RUN_LIMIT_STUCK, alert=True), "group")
    check("报警里有调度程序的原话", "连接被拒绝" in e.notifier.sent[0][1], True)
    check("日志是 WARNING、标了已推群", [(r.levelname, getattr(r, errwatch.PUSHED, False)) for r in LINES.recs],
          [("WARNING", True)])
    e = Eng()
    e.notifier.fail = True
    LINES.recs.clear()
    R.step(e)
    check("报警没送到：errwatch 拿到这条报警的标题和正文（日志行交给它补推）",
          [getattr(r, errwatch.ALARM, (None,))[0] for r in LINES.recs], [texts.RUN_LIMIT_STUCK])
    state["refuse"] = ""
    e = Eng()
    state.update(limit=3, up=False, writes=0)
    check("读不到调度程序：这次没核完", R.step(e), False)
    check("调度程序没开：没写", state["writes"], 0)
    check("什么都没说", e.notifier.sent, [])
    state["up"] = True
    for key, why in (("nokey", "没有「失败重试上限」"), ("dupe", "有 2 个")):     # unreadable item / two same-name scripts
        e = Eng()
        state.update(limit=3, writes=0, **{key: True})
        check(f"{key}：核完（已报）", R.step(e), True)
        check(f"{key}：没写", state["writes"], 0)
        check(f"{key}：进群一次、说清原因", [(t, a, why in b) for t, b, a in e.notifier.sent],
              [(texts.RUN_LIMIT_STUCK, True, True)])
        state[key] = False

    # the engine: once per boot, not every round
    eng = engine_mod.Engine.__new__(engine_mod.Engine)
    eng.notifier = _Notes()
    state.update(limit=1, reads=0)
    for _ in range(5):
        eng._run_limit_guard()
    check("五轮只问了一次", state["reads"], 1)
    eng2 = engine_mod.Engine.__new__(engine_mod.Engine)
    eng2.notifier = _Notes()
    state.update(limit=3, refuse="正在运行，无法更新配置项", reads=0)
    eng2._run_limit_guard()
    eng2._run_limit_guard()
    state["refuse"] = ""
    eng2._run_limit_guard()
    eng2._run_limit_guard()
    check("在跑时每轮再核，改回后不再问", state["reads"], 3)
    logging.getLogger(R.__name__).removeHandler(LINES)
    body = texts.run_limit_stuck_body("终末地", 3, 1, "x")
    check("文案：没有英文变量名", "RunTimesLimit" in body, False)
    check("不再说「连着 3 次」", "3 次" in body, False)


def _part_run_probe():
    """run-probe.py (watch-run.sh's probe on the game machine): a MaaEnd update install is UPD, not FAIL."""
    import importlib.util
    from ark_relay.core import collector
    FIX = fx_dir(Path(__file__), "fixtures") / "automas-runprobe"
    spec = importlib.util.spec_from_file_location("run_probe", ROOT / "scripts" / "windows" / "run-probe.py")
    probe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(probe)
    probe.HISTORY = str(FIX)
    sys.argv = ["run-probe.py", "2026-10-13"]
    rows = {}
    for ln in _out(probe.main)[1].splitlines():
        tag, stem, kind, ok, res = ln.split("|", 4)
        rows[stem] = (tag, kind, ok, json.loads(res))
    check("the 10-13 MaaEnd update record: UPD, ok 1, not a FAIL", rows.get("MaaEnd-05-59-12"),
          ("UPD", "MaaEnd", "1", "[更新] Success!"))
    check("real runs are judged as before: MaaEnd Success!: REC ok", rows.get("MaaEnd-05-13-19"),
          ("REC", "MaaEnd", "1", "Success!"))
    check("MaaEnd partial failure: REC fail", rows.get("MaaEnd-05-29-15", ("",) * 4)[:3], ("REC", "MaaEnd", "0"))
    check("MAA Success!: REC ok", rows.get("MAA-05-00-23", ("",) * 4)[:3], ("REC", "MAA", "1"))
    for label, result, want in (("「[更新] 跳过更新」 is not a run either", "[更新] 跳过更新", ("UPD", "1")),
                                ("a failed update is a failed record", "[更新] MaaEnd 更新失败，已停止后续任务: x", ("REC", "0")),
                                ("a stage-labelled success is a success", "[日常] Success!", ("REC", "1")),
                                ("an unknown label is a failure (as collector._split_stage)", "[新阶段] Success!",
                                 ("REC", "0"))):
        check(label, probe.judge("MaaEnd", result), want)
    check("the labels match collector.py (the same rule as the relay's collector)",
          (probe.STAGE_LABELS, probe.UPDATE_LABEL, probe.UPDATE_FINE),
          (collector._STAGE_LABELS, collector._UPDATE_LABEL, collector._UPDATE_FINE))


def _part_same_weekday():
    """The shift's planned end counts the same weekday one and two weeks back when that day was clean (#155, 11-09)."""
    from unittest import mock
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.core.ledger import State
    from ark_relay.features import handle, runwatch

    def world():
        return types.SimpleNamespace(cfg=types.SimpleNamespace(automas_dir=None), state=State(tmpdir()))

    def d9(mo, d, h=9, m=0):
        return datetime(2026, mo, d, h, m, tzinfo=SERVER_TZ)

    def fail_last(rows, why="OK-WW 没打完周本", i=-1):
        rows[i]["ok"], rows[i]["failed_tasks"] = False, [why]

    def seed(e, days):
        """Per (month, day): (OK-WW's end in minutes after 09:00:50, clean?)."""
        for (mo, d), (m, ok) in days.items():
            start = datetime(2026, mo, d, 9, 0, 50, tzinfo=SERVER_TZ)
            _write_ledger(e.state, start, [("MAA", start, start + timedelta(minutes=10)),
                                           ("OK-WW", start + timedelta(minutes=11), start + timedelta(minutes=m))])
            if not ok:
                _edit_ledger(e.state, start.strftime("%Y-%m-%d"), fail_last)

    em = world()
    mins = {(10, 26): (142, True), (10, 27): (56, True), (10, 28): (63, True), (10, 29): (87, True),
            (10, 30): (65, True), (10, 31): (62, True), (11, 1): (62, True), (11, 2): (151, False),
            (11, 3): (80, False), (11, 4): (81, True), (11, 6): (68, True), (11, 7): (80, True), (11, 8): (60, True)}
    seed(em, mins)
    check("Monday 11-09: 10-26's clean 142 (14 days back) is the limit, not 11-04's 81",
          runwatch.planned_minutes(em, 9, 0, d9(11, 9)), (142, 4))   # 4 clean days in 11-02..11-08: 04, 06, 07, 08
    check("……a 7-day window alone (11-02 not clean) would have given 81",
          max(m for (mo, d), (m, ok) in mins.items() if ok and d9(mo, d, 0) >= d9(11, 2, 0)), 81)
    check("Tuesday 11-10: last Tuesday 11-03 was not clean, 10-27's 56 is below the week's 81",
          runwatch.planned_minutes(em, 9, 0, d9(11, 10))[0], 81)

    # a Monday that raised 「队列超时」 and still finished clean is the next Monday's limit (#176)
    e2 = world()
    seed(e2, {(11, 2): (151, False), (11, 9): (123, True), (11, 10): (60, True), (11, 11): (62, True),
              (11, 12): (65, True), (11, 13): (58, True), (11, 14): (58, True), (11, 15): (59, True)})
    monday16 = d9(11, 16)
    with mock.patch.object(runwatch.plan, "schedule", lambda _dir: [{"name": "早班"}]):
        check("before the alarm mark: 11-09's 123 is the Monday limit", runwatch.planned_minutes(e2, 9, 0, monday16), (123, 7))
        handle._mark_alerted(e2, "2026-11-09", "队列超时|早班|09:00")
        check("11-09 raised the alarm and was clean: still Monday 11-16's limit (was 65)",
              runwatch.planned_minutes(e2, 9, 0, monday16), (123, 6))
        check("……but not a weekday's: Tuesday 11-10 keeps its own days (no clean one yet in its window -> fallback)",
              runwatch.planned_minutes(e2, 9, 0, d9(11, 10)), (180, 0))
        check("……and Sunday 11-15's limit is the week's 65, not the alarmed Monday's 123",
              runwatch.planned_minutes(e2, 9, 0, d9(11, 15))[0], 65)
        handle._mark_alerted(e2, "2026-11-02", "队列超时|早班|09:00")
        check("an alarmed Monday that was not clean (11-02) still does not count",
              runwatch._past_run(e2, monday16, 14, 9, 0, ["早班"], alarmed_counts=True), (151, False))
        _edit_ledger(e2.state, "2026-11-09", lambda rows: rows[-1].update(raw={"general_result": "OK-WW 运行超时"}))
        check("an alarmed Monday that timed out never counts", runwatch.planned_minutes(e2, 9, 0, monday16), (65, 6))

    # #176, the 11-16 timeline: once the queue's planned minutes are spent, the script whose turn it is has its own
    e3 = world()

    def shift_day(d, okww, maaend, okww_ok=True):
        t0 = datetime(2026, 11, d, 9, 0, 30, tzinfo=SERVER_TZ)
        a = t0 + timedelta(minutes=17)
        b = a + timedelta(minutes=2) + timedelta(minutes=okww)
        _write_ledger(e3.state, t0, [("MAA", t0, a), ("OK-WW", a + timedelta(minutes=2), b),
                                     ("MaaEnd", b + timedelta(minutes=3), b + timedelta(minutes=3 + maaend))])
        if not okww_ok:
            _edit_ledger(e3.state, t0.strftime("%Y-%m-%d"), lambda rows: fail_last(rows, "没进游戏", 1))

    for d, okww, maaend, ok in ((10, 11, 25, True), (11, 11, 23, True), (12, 11, 64, False), (13, 11, 24, True),
                                (14, 11, 23, True), (15, 11, 26, True)):
        shift_day(d, okww, maaend, ok)
    due16 = monday16
    kinds = ["MAA", "OK-WW", "MaaEnd"]
    for label, script, want in (
            ("MaaEnd's own longest clean run of the week is Thursday's 64 (its own record was clean that day)", "MaaEnd", 64),
            ("鸣潮's own: 11 (Thursday's failed one does not count)", "OK-WW", 11),
            ("a script never recorded: nothing to go by", "X", None)):
        check(label, runwatch.script_minutes(e3, script, 9, 0, due16), want)
    limit16 = runwatch.planned_minutes(e3, 9, 0, due16)[0]
    check("the queue's limit that Monday is a weekday's (no clean Monday, Thursday not clean)", limit16 < 70, True)
    queue_end = due16 + timedelta(minutes=limit16 + runwatch.OVERRUN_SLACK_MIN)

    def rows16(*rows):
        return [{"script": s_, "started": a.isoformat(), "finished": b.isoformat(), "ok": True} for s_, a, b in rows]

    def hm(h, m, sec=0):
        return datetime(2026, 11, 16, h, m, sec, tzinfo=SERVER_TZ)

    at_1035 = rows16(("MAA", hm(9, 0, 30), hm(9, 17)), ("OK-WW", hm(9, 19), hm(10, 12, 48)))
    hold, turn = runwatch.turn_deadline(e3, due16, due16, queue_end, kinds, at_1035)
    check("11-16 at 10:35: it is MaaEnd's turn since 鸣潮's record ended at 10:12:48, its own day is 64",
          turn, ("MaaEnd", hm(10, 12, 48), 64))
    check("……so both alarms wait until 10:12:48 + 64 + 30 = 11:46:48, and MaaEnd finished at 11:19: no alarm that day",
          (hold, hold > hm(11, 19, 14)), (hm(11, 46, 48), True))
    e3.state.ledger_path("2026-11-12").unlink()
    hold, turn = runwatch.turn_deadline(e3, due16, due16, queue_end, kinds, at_1035)
    check("without a gathering day in its history (longest 26): 10:12:48 + 26 + 30 = 11:08:48, before its 11:19 end",
          (hold, turn[2]), (hm(11, 8, 48), 26))
    shift_day(12, 11, 64, False)
    check("never earlier than the queue's own deadline: 鸣潮's turn since 09:17, 11 + 30 ends before it",
          runwatch.turn_deadline(e3, due16, due16, queue_end, kinds, rows16(("MAA", hm(9, 0, 30), hm(9, 17)))),
          (queue_end, None))
    check("every script recorded: the queue's deadline",
          runwatch.turn_deadline(e3, due16, due16, queue_end, kinds, at_1035 + rows16(("MaaEnd", hm(10, 15), hm(11, 19)))),
          (queue_end, None))
    check("no record yet: the first script's turn runs from the shift's start",
          runwatch.own_turn(e3, due16, due16, kinds, []), ("MAA", due16, 17))
    by_hand = rows16(("MAA", hm(9, 0, 30), hm(9, 17)))
    by_hand.append({"script": "OK-WW", "started": hm(9, 20).isoformat(), "finished": hm(9, 40).isoformat(), "ok": True,
                    "raw": {"hand_started": True}})
    check("a run somebody started by hand is not the queue's record", runwatch.own_turn(e3, due16, due16, kinds, by_hand)[:2],
          ("OK-WW", hm(9, 17)))
    with mock.patch.object(runwatch, "script_minutes", lambda *a: 900):
        check("capped at the shift's start + 180 + 30 however long the script's own day was",
              runwatch.turn_deadline(e3, due16, due16, queue_end, kinds, at_1035)[0],
              due16 + timedelta(minutes=runwatch.SHIFT_CAP_MIN + runwatch.OVERRUN_SLACK_MIN))
    check("the chain reads as before the split: 11-10 took 58 minutes, clean, no timeout",
          runwatch._chain(e3.state.read_ledger("2026-11-10"), d9(11, 10)), (58, True, False))


def _part_missed_runs_main():
    """A queue that was due and produced nothing must alarm - and must not alarm when the machine simply
    was not awake for it."""
    import importlib
    tmp = _relay_env()
    write_mas_yaml(tmp / "AUTO-MAS", queues=[
        mas_queue("q1", {"Name": "Evening-MAA", "TimeEnabled": True}, times=[("t1", {"Enabled": True, "Time": "21:30"})],
                  items=[("i1", {"ScriptId": "s1"})])],
        scripts=[mas_script("s1", "MaaConfig", {"Info": {"Name": "arknights", "Path": "D:\\MAA-v5.1.0-win-x64"}},
                            users=[("u1", {"Info": {"Name": "arknights"}})])])
    import ark_relay.core.plan as _plan
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features import modes as _modes
    _fast_yaml()
    LEDGER = tmp / "state" / "ledger-2026-08-21.jsonl"
    n = _Notes()            # the real send() signature: the missed-run alarm is sent with alert=True
    BOOT = [None]
    E = _engine(n, _boot_time=lambda now: BOOT[0])
    orig_due = _plan.recent_due_queues

    def at(hh, mm, ss=0):
        return datetime(2026, 8, 21, hh, mm, ss, tzinfo=SERVER_TZ)

    def reset(*boot_started):
        """A clean slate; (boot time, relay start) when given, else as they were."""
        n.sent.clear()
        E._missed_alerted.clear()
        E.state.store.pop("marks", "alerted:2026-08-21")   # the settled keys on disk too
        if boot_started:
            BOOT[0], E._started_at = boot_started

    def ran(*rows):
        LEDGER.write_text("\n".join(json.dumps({"script": s, "started": a.isoformat(), "finished": b.isoformat(),
                                                 "ok": True, "run_id": f"x{i}"}) for i, (s, a, b) in enumerate(rows))
                          + "\n", encoding="utf-8")

    def due(name, when, kinds):
        _plan.recent_due_queues = lambda d, now, window_minutes=120: [{"name": name, "due": when, "kinds": kinds}]

    for label, boot, started, now, want in (
            ("selfupdate restarted the relay past the queue time (machine awake for 21:30): the swallowed alarm",
             at(21, 20), at(21, 33), at(22, 0), 1),
            ("machine really was off: must stay quiet", at(22, 40), at(22, 42), at(23, 10), 0),
            ("not late yet, grace is 25 minutes: silent at +20min", at(21, 20), at(21, 22), at(21, 50), 0),
            ("alarms at +26min", at(21, 20), at(21, 22), at(21, 56), 1),
            ("uptime unknown: falls back to the relay's start time, silent as before", None, at(21, 33), at(22, 0), 0)):
        reset(boot, started)
        E._check_missed_runs(now)
        check(label, len(n.sent), want)
    reset(at(21, 20), at(21, 22))
    ran(("MAA", at(21, 31), at(22, 15)))
    E._check_missed_runs(at(22, 30))
    check("it did run: must stay quiet", len(n.sent), 0)
    LEDGER.unlink()
    reset(at(21, 20), at(21, 22))
    for _ in range(5):
        E._check_missed_runs(at(22, 0))
    check("alarms once, not every tick", len(n.sent), 1)

    # partial queue: MAA ran, MaaEnd never did, relay restarted past the time (same fix in _check_partial_queues)
    reset(at(21, 20), at(21, 40))
    ran(("MAA", at(21, 31), at(21, 55)))
    due("Evening-MAA", at(21, 30), ["MAA", "MaaEnd"])
    E._check_partial_queues(at(23, 0), "2026-08-21", E.state.read_ledger("2026-08-21"))
    check("alarms about the missing MaaEnd", len(n.sent), 1)
    reset(at(23, 0), at(21, 40))     # machine genuinely was not awake
    E._check_partial_queues(at(23, 30), "2026-08-21", E.state.read_ledger("2026-08-21"))
    check("silent when the machine was off", len(n.sent), 0)
    LEDGER.unlink()
    reset(at(21, 20), at(21, 20))
    due("Evening-MAA", at(21, 30), ["MAA"])
    E._check_missed_runs(at(22, 0))
    _plan.recent_due_queues = orig_due
    check("漏跑告警走双通道 (alert=True; daily messages go one way)", [a for _t, _b, a in n.sent], [True])
    reset()
    _modes.debug_active = lambda *a, **k: True
    E._check_missed_runs(at(22, 0))
    importlib.reload(_modes)
    check("调试模式下漏跑也报群（2026-10-06：只要是报错都要发）", len(n.sent), 1)

    # relay restarted after the alarm went out: no second push (09-17 21:55 / 23:00; audit s8 #1)
    reset(at(21, 20), at(21, 22))
    E._check_missed_runs(at(21, 56))
    check("first push", len(n.sent), 1)
    E_again = _engine(n, _boot_time=lambda now: at(21, 20), _started_at=at(22, 57),   # same boot: uptime did not reset
                      _scripts_running=lambda: False)
    E_again._check_missed_runs(at(23, 0))
    check("the restarted relay stays quiet", len(n.sent), 1)
    reset()
    ran(("MAA", at(21, 31), at(21, 55)))
    due("Evening-MAA", at(21, 30), ["MAA", "MaaEnd"])
    for eng_ in (E, E_again):
        eng_._script_running = lambda kind: False
        eng_._check_partial_queues(at(23, 0), "2026-08-21", eng_.state.read_ledger("2026-08-21"))
    _plan.recent_due_queues = orig_due
    LEDGER.unlink()
    check("same for a missing script in a queue that ran: one push across the restart", len(n.sent), 1)

    # audit 11-08 C-06: a run a person started at AUTO-MAS is not the queue's run
    reset(at(21, 20), at(21, 0))
    real_recent = E._recent_entries
    E._recent_entries = lambda now: [{"run_id": "2026-08-21/wuwa/OK-WW-17-40-00", "script": "OK-WW",
                                      "started": at(21, 40).isoformat(), "ok": True, "raw": {"hand_started": "手动"}}]
    E._check_missed_runs(at(22, 0))
    check("hand-started run only: still the missed-run alarm", len(n.sent), 1)
    reset(at(21, 20), at(21, 0))
    E._recent_entries = lambda now: [{"run_id": "2026-08-21/arknights/MAA-17-31-00", "script": "MAA",
                                      "started": at(21, 31).isoformat(), "ok": True, "raw": {"manual_stop": "停一切"}}]
    E._check_missed_runs(at(22, 0))
    check("a run 停一切 stopped did start: no missed-run alarm", len(n.sent), 0)
    E._recent_entries = real_recent

    # #190 2026-11-23: OK-WW ran to 10:24:40 (past the 10:15 grace); just handed over to MaaEnd -> 5 minutes' grace
    reset(at(8, 45), at(8, 45))
    ran(("MAA", at(9, 0, 31), at(9, 18, 54)), ("OK-WW", at(9, 21, 11), at(10, 24, 40)))
    due("早班", at(9, 0), ["MAA", "OK-WW", "MaaEnd"])
    E._script_running = lambda kind: False
    entries = E.state.read_ledger("2026-08-21")
    E._check_partial_queues(at(10, 25, 2), "2026-08-21", entries)
    check("OK-WW 刚结束 22 秒不误报 MaaEnd 没跑", len(n.sent), 0)
    nd = E.next_deadline(at(10, 25, 2))
    check("next_deadline 延到 OK-WW 结束 + 5 分钟（10:29:40）再查", nd[0] if nd else None, at(10, 29, 40))
    E._script_running = lambda kind: kind == "MaaEnd"
    E._check_partial_queues(at(10, 29, 45), "2026-08-21", entries)
    check("5 分钟后 MaaEnd 真在跑 → 不报", len(n.sent), 0)
    E._script_running = lambda kind: False
    E._check_partial_queues(at(10, 29, 45), "2026-08-21", entries)
    check("5 分钟后仍没跑 → 照常报缺项", len(n.sent), 1)
    _plan.recent_due_queues = orig_due


def _part_missed_weekdays():
    """「🔌 晚班 没有运行」 follows AUTO-MAS v5.7's weekday rules."""
    AUTOMAS = _fixture_automas(tmpdir() / "AUTO-MAS")
    _relay_env(AUTOMAS)
    from ark_relay.core import texts
    from ark_relay.core.config import SERVER_TZ
    _fast_yaml()
    QC = AUTOMAS / "config" / "queues.yaml"
    edit = _doc_editor(QC.read_text(encoding="utf-8"), QC)

    def at(day: int, hh: int, mm: int) -> datetime:
        return datetime(2026, 10, day, hh, mm, tzinfo=SERVER_TZ)   # 10-13 is a Tuesday

    def skip_evening_items(day):
        def fn(doc):
            items = doc["data"][EVENING_UID]["QueueItem"]
            for inst in items["order"]:
                items["data"][inst["uid"]].setdefault("Schedule", {})["Days"] = _without(day)
        return fn

    n = _Notes()
    E = _engine(n, _boot_time=lambda now: at(13, 20, 0), _started_at=at(13, 20, 1), _scripts_running=lambda: False)
    for label, fn, want in (
            ("normal Tuesday, 晚班 due and nothing ran: 「晚班 没有运行」 is pushed", lambda d: None, 1),
            ("晚班's time runs on Monday only: no missed-run alarm on a day the time does not fire",
             lambda d: _timeset(d, EVENING_UID).update(Days=["Monday"]), 0),
            ("晚班's only item (MAA) skipped for Tuesday through Schedule.Days: no alarm", skip_evening_items("Tuesday"), 0)):
        edit(fn)
        n.sent.clear()
        E._missed_alerted.clear()
        E._check_missed_runs(at(13, 22, 10))     # Tuesday, 40 min past 晚班, nothing recorded
        check(label, len(n.titles(texts.not_run("晚班"))), want)


def _part_debug_window():
    """Debug mode lasts until 10 minutes before the next power-on, fails towards ON, and its off order
    releases only the skips it should."""
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.core.statestore import StateStore
    from ark_relay.features import modes
    from ark_relay.features.commands import apply_command

    def at(s):
        return datetime.strptime(s, "%Y-%m-%d %H:%M").replace(tzinfo=SERVER_TZ)

    tmp = tmpdir()
    ok, msg = modes.set_debug(tmp, 1, now=at("2026-08-22 21:00"))        # the exact case from the incident
    check("设置成功", ok, True)
    check("到期时刻 = 08:40 前 10 分钟", modes.debug_until(tmp), "2026-08-23 08:30")
    for label, when, want in (("当晚 23:30 仍然生效", "2026-08-22 23:30", True),
                              ("跨过午夜 00:10 仍然生效（旧实现在这里失效）", "2026-08-23 00:10", True),
                              ("次日 08:29 仍然生效", "2026-08-23 08:29", True),
                              ("次日 08:31 已经失效", "2026-08-23 08:31", False)):
        check(label, modes.debug_active(tmp, at(when)), want)
    modes.set_debug(tmp, 1, now=at("2026-08-23 10:00"))
    check("上午设置 -> 到 21:20 前 10 分钟", modes.debug_until(tmp), "2026-08-23 21:10")
    modes.set_debug(tmp, 2, now=at("2026-08-22 21:00"))
    check("cycles=2 跨到晚班开机前", modes.debug_until(tmp), "2026-08-23 21:10")
    store = StateStore(tmp)
    for label, value, when in (("非标准日期格式（bare date）保守按生效处理（fail-closed）", "2026-08-22", "2026-08-23 00:01"),
                               ("值损坏时保守取生效（错的那头会关掉一台在用的机器）", "???", "2026-08-23 12:00")):
        store.set("modes", "debug_until", value)
        check(label, modes.debug_active(tmp, at(when)), True)
    modes.set_debug(tmp, off=True)
    check("关闭后不再生效", modes.debug_active(tmp, at("2026-08-22 22:00")), False)
    store.set("modes", "shutdown_skipped", "2026-10-14:3")
    modes.set_debug(tmp, off=True)
    check("test-off keeps a skip the mark recorded", store.get("modes", "shutdown_skipped"), "2026-10-14:3")
    modes.set_debug(tmp, off=True, release_skip=True)
    check("off by hand releases it", store.get("modes", "shutdown_skipped"), None)
    store.set("modes", "shutdown_skipped", "2026-10-14:3|debug")
    modes.set_debug(tmp, off=True)
    check("debug mode's own skip is released either way", store.get("modes", "shutdown_skipped"), None)
    os.environ["ARK_STATE_DIR"] = str(tmp)
    store.set("modes", "shutdown_skipped", "2026-10-14:3")
    ok, _ = apply_command({"action": "debug_mode", "off": True, "confirmed": True})
    check("the debug_mode off order releases the mark's skip", (ok, StateStore(tmp).get("modes", "shutdown_skipped")),
          (True, None))


def _part_dispatch_guard_status_details():
    """dispatch_guard.py status prints atomic live context: start times, AUTO-MAS live tasks, today's recent
    history (SQLite history.db + legacy JSON fallback), heartbeat-filtered relay.log tail, and recent script logs."""
    import sqlite3
    import time
    g = _guard()
    d, day, now_ts = tmpdir(), "2026-11-20", time.time()

    def put(path, text, age):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        os.utime(path, (now_ts - age, now_ts - age))

    # legacy JSON layout (<script>-HH-MM-SS.json), UTC+4 folders: OK-WW (older mtime) vs MAA (newer), a corrupt
    # newest JSON, and yesterday's 22:10 (= today 02:10 Beijing)
    hist, prev = d / "history" / day / "u1", d / "history" / "2026-11-19" / "u1"
    put(prev / "MAA-10-00-00.json", json.dumps({"maa_result": "YesterdayRun"}), 70000)     # 11-19 14:00 BJ
    put(prev / "MaaEnd-22-10-00.json", json.dumps({"maaend_result": "EarlyShiftDone"}), 40000)
    put(hist / "OK-WW-07-04-09.json", json.dumps({"general_result": "error: kicked"}), 3600)
    put(hist / "MAA-21-25-00.json", json.dumps({"maa_result": "Success!"}), 120)
    put(hist / "ZZZ-23-59-59.json", "{corrupt json", 10)
    relay_log = d / "relay.log"         # a real event followed by 10 heartbeat lines
    relay_log.write_text("\n".join([
        "11-20 11:03:58 INFO    ark.relay  OK-WW-07-04-09 失败，等待 AUTO-MAS 重试",
        "11-20 11:05:10 INFO    ark.relay  AUTO-MAS 自动重试 OK-WW-07-04-09",
    ] + [f"11-20 11:{10 + i:02d}:00 INFO    ark.service  下一个闹钟 11:{11 + i:02d} 在跑巡查：读 AUTO-MAS 日志、核对有没有超时"
         for i in range(10)]) + "\n", encoding="utf-8")
    ok_log = d / "ok-script.log"        # >1 MB: the 64 KB tail-seek
    put(ok_log, ("2026-11-20 08:00:00,000 INFO old_padding " + "x" * 100 + "\n") * 8000
        + "2026-11-20 11:05:12,100 INFO TaskExecutor DailyTask: start retry\n"
        + "2026-11-20 11:07:01,100 INFO TaskExecutor DailyTask: farm done\n"
        + "2026-11-20 11:08:15,100 INFO TaskExecutor DailyTask: open F2\n"
        + "2026-11-20 11:09:17,100 INFO TaskExecutor 活跃奖励：活跃度 200\n"
        + "2026-11-20 11:09:31,200 INFO TaskExecutor 活跃奖励：领完核对通过\n", 60)
    g.HISTORY_DIR, g.RELAY_LOG = str(d / "history"), str(relay_log)
    g.SCRIPT_LOGS = (("ok-ww", "ok-script.log", str(ok_log)), ("MAA", "asst.log", str(d / "missing_asst.log")))

    def details():
        return _out(g._status_details, [], [], now_epoch=now_ts, today_str=day)[1]

    g.running = lambda: (["ok-ww"], ["Client-Win64-Shipping"])
    g._proc_start_times = lambda: ["ok-ww(pid 9001, 11:05:12 起)", "Client-Win64-Shipping(pid 9002, 11:05:14 起)"]
    g.live_tasks = lambda timeout=10, quiet=False: [("t99999999", "OK-WW")]
    out = _out(g.status, detail=True)[1]
    for label, ok in (("status(detail=True) 活跃：首行保持原格式", "脚本在跑: ['ok-ww'] ｜游戏在跑: ['Client-Win64-Shipping']" in out),
                      ("输出进程启动时间", "ok-ww(pid 9001, 11:05:12 起)" in out),
                      ("输出 AUTO-MAS 活跃任务", "AUTO-MAS 在跑: OK-WW(t9999999)" in out),
                      ("过滤掉 10 条心跳，保留真实事件", "AUTO-MAS 自动重试 OK-WW-07-04-09" in out and "下一个闹钟" not in out),
                      (">1MB 日志 seek-tail 读到尾部最新行", "活跃奖励：领完核对通过" in out),
                      (">1MB 日志未把 08:00 旧填充吐出来", "old_padding" not in out)):
        check(label, ok)

    g.running = lambda: ([], [])
    g.live_tasks = lambda timeout=10, quiet=False: []
    out = details()
    i_okww, i_maa = out.find("OK-WW-07-04-09 | OK-WW | error: kicked"), out.find("MAA-21-25-00 | MAA | Success!")
    for label, ok in (("空闲旧 JSON 降级：排除前一天北京记录", "YesterdayRun" not in out),
                      ("带入 UTC+4 22:10（北京 02:10）且坏 JSON 不挤占 3 条名额", "MaaEnd-22-10-00 | MaaEnd | EarlyShiftDone" in out),
                      ("MAA(新 mtime) 排在 OK-WW(旧 mtime) 之后，非按脚本名字母序", i_okww != -1 and i_maa > i_okww),
                      ("空闲仍显示 60 秒前刚更新的 ok-script.log", "活跃奖励：领完核对通过" in out)):
        check(label, ok)

    # the live SQLite data/history.db (AUTO-MAS v5.8.0-beta.2+) takes priority, UTC+4 -> Beijing
    (d / "data").mkdir()
    db_path = d / "data" / "history.db"
    con = sqlite3.connect(db_path)
    con.execute("CREATE TABLE records (id TEXT, timestamp REAL, time TEXT, date TEXT, "
                "username TEXT, script_name TEXT, message TEXT, data TEXT, log_path TEXT)")
    con.executemany("INSERT INTO records VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", [
        (f"r{i}", 100.0 * (i + 1), t, t[:10], "u", s, m, "{}", f"{t[:10]}/r{i}/0.log") for i, (t, s, m) in enumerate((
            ("2026-11-19T10:00:00", "MAA", "Yesterday"),
            ("2026-11-19T22:30:00", "MAA", "NightOldest"),                # Beijing 11-20 02:30
            ("2026-11-20T06:58:00", "OK-WW", "Kicked1"),                  # Beijing 10:58
            ("2026-11-20T07:09:31", "OK-WW", "Daily Task Completed"),     # Beijing 11:09:31
            ("2026-11-20T08:21:00", "MaaEnd", "All Done")))])             # Beijing 12:21
    con.commit()
    con.close()
    hb_only = d / "relay_hb_only.log"
    hb_only.write_text("11-20 12:00:00 INFO    ark.service  下一个闹钟 12:01 在跑巡查：读 AUTO-MAS 日志\n"
                       "11-20 12:01:00 INFO    ark.service  下一个闹钟 12:02 在跑巡查：读 AUTO-MAS 日志\n", encoding="utf-8")
    g.RELAY_LOG = str(hb_only)
    out = details()
    i_r2, i_r3, i_r4 = (out.find(x) for x in ("10:58:00 | OK-WW | Kicked1", "11:09:31 | OK-WW | Daily Task Completed",
                                               "12:21:00 | MaaEnd | All Done"))
    check("history.db 按 timestamp DESC 取今日最新 3 条（排除最旧 r1）", "NightOldest" not in out)
    check("SQLite 输出按北京时刻正序呈现 3 条", i_r2 != -1 and i_r2 < i_r3 < i_r4)
    check("纯心跳 relay.log 输出明确无非心跳提示", "(最近 64KB 无非心跳记录)" in out)
    db_path.write_bytes(b"not a valid sqlite database file!!!")
    check("损坏 history.db 静默降级读到旧 JSON 记录，不崩", "MAA-21-25-00 | MAA | Success!" in details())

    g.HISTORY_DIR = str(d / "no_such_root" / "history")       # everything missing, AUTO-MAS refused
    g.RELAY_LOG = str(d / "no_such_relay.log")
    g.SCRIPT_LOGS = (("ok-ww", "ok-script.log", str(d / "no_such_ok.log")),)
    g.live_tasks = lambda timeout=10, quiet=False: None
    res, out = _out(g.status, detail=True)
    check("全部缺失 + AUTO-MAS 离线：返回空闲列表", res, [])
    check("首行完整", "脚本在跑: 无 ｜游戏在跑: 无" in out)
    check("显示 AUTO-MAS 连不上", "AUTO-MAS 在跑: 连不上" in out)

    def boom(*a, **k):
        raise OSError("拒绝访问")
    g.running = lambda: (["MAA"], [])
    g._proc_start_times = g.live_tasks = boom
    g.RELAY_LOG = str(d)   # a folder: is_file() is False, so it is skipped, not an error
    out = _out(g.status, detail=True)[1]
    check("某块查询出错：进程启动查询出错写明", "进程启动: 查询出错（OSError: 拒绝访问）" in out)
    check("AUTO-MAS 查询出错写明", "AUTO-MAS 在跑: 查询出错（OSError: 拒绝访问）" in out)


def _part_runwatch_queue_task_terminal_ahead():
    """_queue_task & check_overrun skip historical terminal tasks ahead of a live task."""
    tmp = _relay_env()
    AUTOMAS = tmp / "AUTO-MAS"
    (AUTOMAS / "debug").mkdir(parents=True)
    write_mas_yaml(AUTOMAS, scripts=[], queues=[mas_queue(MORNING_UID, {"Name": "早班", "TimeEnabled": True},
                                                          times=[("0", {"Enabled": True, "Time": "09:00"})],
                                                          items=[("0", {"ScriptId": "s0"})])])
    (AUTOMAS / "debug" / "app.log").write_text("", encoding="utf-8")
    from ark_relay.core import engine as eng
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features import runwatch
    _fast_yaml()

    def task(tid, statuses, queue=MORNING_UID, info=None, log=None):
        """A runtime-snapshot task: v5.8 carries queueId, v5.9 carries task.info (queue name and status)."""
        t = {"taskId": tid, "mode": "AutoProxy", "task": {"scripts": {
            "order": [{"uid": f"s{i}"} for i in range(len(statuses))],
            "data": {f"s{i}": {"info": {"name": k, "status": v}} for i, (k, v) in enumerate(statuses)}}}}
        if queue:
            t["queueId"] = queue
        if info:
            t["task"]["info"] = info
        if log:
            t["log"] = log
        return t

    old_v58 = task("old-v58-done", [("MAA", "完成"), ("OK-WW", "异常"), ("MaaEnd", "完成")], log="历史终态日志")
    live_v58 = task("live-v58-run", [("MAA", "完成"), ("OK-WW", "运行"), ("MaaEnd", "等待")], log="当前卡住日志")
    old_v59 = task("old-v59-done", [("MAA", "完成"), ("MaaEnd", "完成")], None,
                   {"name": "早班", "mode": "AutoProxy", "status": "success"})
    old_v59_cancelled = task("old-v59-cancelled", [], None, {"name": "早班", "mode": "AutoProxy", "status": "cancelled"})
    live_v59 = task("live-v59-run", [("MAA", "完成"), ("MaaEnd", "运行")], None,
                    {"name": "早班", "mode": "AutoProxy", "status": "running"}, "v5.9 当前在跑")
    other_q_live = task("other-q-run", [("MAA", "运行")], "someone-else", {"name": "早班", "status": "running"})
    for label, tasks, want in (
            ("v5.8 queueId：历史终态在前、当前在跑在后 → 命中当前在跑", [old_v58, live_v58], live_v58),
            ("v5.9 同名：历史终态与空脚本取消在前、当前在跑在后 → 命中当前在跑", [old_v59, old_v59_cancelled, live_v59], live_v59),
            ("全是历史终态 → 返回首个终态（不误判为在跑）", [old_v58], old_v58)):
        check(label, runwatch._queue_task({"tasks": tasks}, MORNING_UID, "早班") is want, True)
    check("带别的 queueId 的任务即使 info.name 同名也不串台",
          runwatch._queue_task({"tasks": [other_q_live]}, MORNING_UID, "早班"), None)

    # check_overrun end to end: the live task's overrun still alarms with old terminal tasks ahead of it
    eng.config.IS_WINDOWS = True
    for label, tasks, want, state in (
            ("v5.8 同 queueId 历史终态在前", [old_v58, live_v58], ["⏰ 早班超时还没跑完"], "OK-WW 运行"),
            ("v5.9 同名历史终态在前", [old_v59, old_v59_cancelled, live_v59], ["⏰ 早班超时还没跑完"], "MaaEnd 运行"),
            ("全都是历史终态 → 不误报超时", [old_v58, old_v59, old_v59_cancelled], [], None)):
        e = _engine(state_dir=tmpdir(), source=_NoSource(), _scripts_running=lambda: False)
        eng._automas_snapshot = lambda tasks=tasks: {"tasks": tasks}
        e._run_watch(datetime(2026, 10, 1, 12, 30, tzinfo=SERVER_TZ))   # fallback 180 + 30 = 210 min after 09:00
        got = [(t, b) for t, b, a in e.notifier.sent if a]
        check(f"{label}：超时告警" if want else label, [t for t, _ in got], want)
        if state:
            check(f"{label}：告警正文展示的是当前在跑任务的状态", bool(got) and state in got[0][1], True)


def _part_partial_queue_midnight_dedup():
    """_check_partial_queues keys and marks by the queue's own due date, so a 21:30 evening queue that
    alerted before 00:00 does not re-alert at 00:01 after midnight."""
    from ark_relay.core import plan as _plan
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features import handle
    yday, today = "2026-11-25", "2026-11-26"
    due_yday = datetime(2026, 11, 25, 21, 30, tzinfo=SERVER_TZ)
    due_today = datetime(2026, 11, 26, 21, 30, tzinfo=SERVER_TZ)
    boot_at = datetime(2026, 11, 25, 21, 20, tzinfo=SERVER_TZ)
    KEY = "漏跑|2026-11-25/Evening-MAA/21:30/MaaEnd"

    def t(d, hh, mm):
        return datetime(2026, 11, d, hh, mm, tzinfo=SERVER_TZ)

    def make_eng(state_dir, n):
        e = _engine(n, state_dir=state_dir, _boot_time=lambda now: boot_at, _started_at=boot_at,
                    _script_running=lambda kind: False)
        e.cfg.automas_dir, e.cfg.partial_grace, e.cfg.partial_window = None, 60, 240
        return e

    def maa_ran(e, due):
        _write_ledger(e.state, due, [("MAA", due + timedelta(minutes=1), due + timedelta(minutes=20))])
        _plan.recent_due_queues = lambda d, n, window_minutes=120: [
            {"name": "Evening-MAA", "due": due, "kinds": ["MAA", "MaaEnd"]}]

    def world():
        sd, n = tmpdir(), _Notes()
        e = make_eng(sd, n)
        maa_ran(e, due_yday)
        return sd, n, e

    orig_recent = _plan.recent_due_queues
    try:
        sd1, n1, e1 = world()
        entries1 = e1.state.read_ledger(yday)
        e1._check_partial_queues(t(25, 23, 30), yday, entries1)
        check("跨零点前 23:30 报一次缺项", len(n1.sent), 1)
        check("记号落在排期所属日期 yday", handle._already_alerted(e1, yday, KEY), True)
        e1._check_partial_queues(t(26, 0, 1), today, entries1)
        check("跨零点后 00:01 同进程不再重复报", len(n1.sent), 1)
        make_eng(sd1, n1)._check_partial_queues(t(26, 0, 5), today, entries1)
        check("跨零点后重启进程也不再重复报", len(n1.sent), 1)

        sd2, n2, e2 = world()          # the first alert at 00:05: marks yday, does not block today's 21:30
        entries2 = e2.state.read_ledger(yday)
        e2._check_partial_queues(t(26, 0, 5), today, entries2)
        e2._check_partial_queues(t(26, 0, 10), today, entries2)
        check("00:05 首次告警只报一次", len(n2.sent), 1)
        check("00:05 首次告警记号仍落在 yday", handle._already_alerted(e2, yday, KEY), True)
        maa_ran(e2, due_today)
        e2._check_partial_queues(t(26, 23, 30), today, e2.state.read_ledger(yday) + e2.state.read_ledger(today))
        check("不影响今天 21:30 同一班次的正常告警", len(n2.sent), 2)

        sd3, n3, e3 = world()          # settled by runwatch on yday: quiet past midnight
        handle._settle(e3, yday, f"{yday}/Evening-MAA/21:30/MaaEnd")
        make_eng(sd3, n3)._check_partial_queues(t(26, 0, 10), today, e3.state.read_ledger(yday))
        check("runwatch 在 yday 落过记号后，跨零点也不再报", len(n3.sent), 0)
    finally:
        _plan.recent_due_queues = orig_recent


def _part_stagegate_weekdays():
    """stagegate.step honours TimeSet.Info.Days and QueueItem.Schedule.Days via plan.runs_at."""
    from ark_relay.core import texts
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features import stagegate as sg
    _fast_yaml()
    fx = stagegate_fx()
    os.environ.update(SERVERCHAN_KEY="")
    NO_SUN = _without("Sunday")
    SAT, SUN = (datetime(2026, 10, d, 8, 52, tzinfo=SERVER_TZ) for d in (10, 11))   # a Saturday, a Sunday
    SUN_0846 = SUN.replace(minute=46)

    def make_world(*, time_days=ALL_DAYS, maa_days=ALL_DAYS, maaend_days=ALL_DAYS):
        am = fx.automas_dir(tmpdir(), beta3=True)

        def edit(qc):          # Q0 is 早班 (09:00): I0=S-MAA, I1=S-END
            qc["data"]["Q0"]["TimeSet"]["data"]["T1"]["Info"]["Days"] = list(time_days)
            qc["data"]["Q0"]["QueueItem"]["data"]["I0"]["Schedule"]["Days"] = list(maa_days)
            qc["data"]["Q0"]["QueueItem"]["data"]["I1"]["Schedule"]["Days"] = list(maaend_days)
        _edit_yaml(am / "config" / "queues.yaml", edit)
        return types.SimpleNamespace(state_dir=tmpdir(), automas_dir=am, maa_dir=fx.maa_dir(tmpdir())), _Notes(), []

    def step(cfg, n, pulled, now, **kw):
        sg.step(cfg, n, now, busy=lambda: False, restorer=lambda rec: True, **kw,
                skipper=lambda q, s: pulled.append((q, s)) or {"queue": q, "queueId": "Q0", "script": s,
                                                               "scriptId": "S-MAA", "position": 0, "day": "2026-10-11"})

    # the queue's time does not fire on Sundays: no alarm, no pull, no dues written
    for pull_on in (False, True):
        sg.PULL_FROM_QUEUE = pull_on
        cfg, n, pulled = make_world(time_days=NO_SUN)
        step(cfg, n, pulled, SUN_0846, lead_min=sg.BOOT_LEAD_MIN)
        step(cfg, n, pulled, SUN)
        check(f"PULL={pull_on} 周日不告警、不拉出", (n.sent, pulled), ([], []))
        check(f"PULL={pull_on} 周日不落 stagegate_dues", sg._dues(cfg.state_dir), {})
        step(cfg, n, pulled, SAT)
        check(f"PULL={pull_on} 对照周六正常告警", n.titles(),
              [texts.stage_gate("早班") if pull_on else texts.stage_gate_warn("早班")])
        check(f"PULL={pull_on} 对照周六拉出行为一致", pulled, [("早班", "MAA")] if pull_on else [])

    sg.PULL_FROM_QUEUE = True
    cfg, n, pulled = make_world(maa_days=NO_SUN)        # the queue runs on Sunday, its MAA item does not
    step(cfg, n, pulled, SUN)
    check("MAA 条目周日不跑：无假告警、不误拉", (n.sent, pulled), ([], []))
    step(cfg, n, pulled, SAT)
    check("对照周六 MAA 要跑：正常触发并拉出", (len(n.sent), pulled), (1, [("早班", "MAA")]))
    cfg, n, pulled = make_world(maaend_days=NO_SUN)     # on Sunday 早班 runs MAA only
    step(cfg, n, pulled, SUN)
    check("周日拉出 MAA 后 settled_alone=True", sg.settled_alone(cfg.state_dir, "早班", SUN.replace(hour=9, minute=0)), True)
    step(cfg, n, pulled, SAT)
    check("对照周六 MaaEnd 也跑：settled_alone=False", sg.settled_alone(cfg.state_dir, "早班", SAT.replace(hour=9, minute=0)),
          False)


if __name__ == "__main__":
    sys.exit(run_parts([
    _part_stagegate_main,
    _part_stagegate_users,
    _part_stage_set_refused,
    _part_stagegate_hooks,
    _part_plan_after_accomplish,
    _part_plan_collect_days_master,
    _part_plan_queue_weekdays,
    _part_plan_silent,
    _part_plan_stage_modes,
    _part_plan_startup_mode,
    _part_queue_apply_backend,
    _part_queue_names,
    _part_queue_skip_holders,
    _part_queue_skip_partial,
    _part_queue_skip_scripts,
    _part_dayroll_skips,
    _part_due_weekdays_everywhere,
    _part_shift_clock_after_retry,
    _part_shiftcheck,
    _part_next_deadline,
    _part_next_plan_imports,
    _part_next_queue_weekdays,
    _part_dispatch_guard_idle,
    _part_dispatch_guard_silent,
    _part_dispatch_guard_test_debug,
    _part_dispatch_note_timing,
    _part_runwatch_main,
    _part_runwatch_chain_retry,
    _part_run_limit,
    _part_run_probe,
    _part_same_weekday,
    _part_missed_runs_main,
    _part_missed_weekdays,
    _part_debug_window,
    _part_dispatch_guard_status_details,
    _part_runwatch_queue_task_terminal_ahead,
    _part_partial_queue_midnight_dedup,
    _part_stagegate_weekdays,
    ]))
