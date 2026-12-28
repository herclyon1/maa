"""Boot sequence, backend readiness, AUTO-MAS keeper, and update announcements."""
from __future__ import annotations

# ruff: noqa: PLC0415
import itertools
import logging
import os
import subprocess
import sys
import tempfile
import threading
import time
import types
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _fakes import Lines, Notes, Notes2, Notes4, _LogGrab, _Notifier, _Stub, _stub_win32
from _fakes import Pushes as _Pushes
from _fakes import Rows as _Keep
from _parts import check, fx_dir, run_parts, tmpdir
from unittest.mock import patch as _mock_patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

_WIN32 = ("win32serviceutil", "win32service", "win32event", "win32api",
          "win32con", "win32file", "servicemanager", "win32process",
          "win32security", "win32ts", "win32profile", "wmi", "pythoncom")


class _Records(_LogGrab):
    """Keeps every record."""
    def warnings(self):
        return [r.getMessage() for r in self.records if r.levelno >= logging.WARNING]


def _logger(name, *handlers, level=None):
    """`name`'s logger writing to `handlers` alone (run_parts puts every logger back)."""
    lg = logging.getLogger(name)
    lg.handlers[:] = list(handlers)
    lg.propagate = False
    if level is not None:
        lg.setLevel(level)
    return lg


def _keeper_rig(watch=True):
    """The AUTO-MAS keeper on a fake monotonic clock: no backend process, the API silent, the
    WMI listener up (`watch`), every revival recorded. Returns (clock, revivals, log rows)."""
    _stub_win32(*_WIN32, "win32evtlog", "win32gui")
    import boot_stages
    from ark_relay.features import automas_keeper, commands, procwatch
    clock, revives, rows = [1000.0], [], _Keep()
    time.monotonic = lambda: clock[0]
    automas_keeper._python_processes = lambda: []
    commands.mas_up = lambda: False
    procwatch._start_process_watch = lambda evt, alive, log: watch
    boot_stages._revive_automas = lambda: revives.append(clock[0])
    automas_keeper.log.addHandler(rows)
    automas_keeper.log.setLevel(logging.INFO)
    return clock, revives, rows


def _part_boot_backend_wait():
    """Boot steps that need the AUTO-MAS backend wait for it right before they run."""
    import boot_stages
    from ark_relay.core import mastercfg, texts
    from ark_relay.features import commands, selfcheck
    from ark_relay.features import efstart as efstart_setup

    # The fake machine: the clock only moves when the relay sleeps; the backend answers
    # from `back_at` on (None: never).
    now, back_at, polls = [0.0], [None], [0]

    def _up() -> bool:
        polls[0] += 1
        return back_at[0] is not None and now[0] >= back_at[0]

    def _mas(path, body=None, timeout=20):
        if not _up():
            raise ConnectionRefusedError(10061, "refused")
        return {"code": 200, "data": {}}

    def _install(cfg):
        """efstart_setup.install's answer when the API refuses (its own text) or answers."""
        return (True, []) if _up() else (False, ["调度程序没应答，终末地的开游戏设置没核对：连不上"])

    # The relay's own waits read the time module (as tests/test_automas_boot_one_alarm.py
    # fakes it); nothing else in this test sleeps.
    boot_stages.time.monotonic = lambda: now[0]
    boot_stages.time.sleep = lambda s: now.__setitem__(0, now[0] + s)
    boot_stages._stop_requested = lambda: False
    commands.mas_up, commands._mas = _up, _mas
    efstart_setup.install, efstart_setup.check_d3d11 = _install, lambda: None
    BACKEND = (4242, r"D:\ark\automas\AUTO-MAS\backend\.venv\Scripts\python.exe D:\ark\automas\AUTO-MAS\main.py")
    _real_run = selfcheck.run

    def _run(cfg, **kw):
        """The real self-check, its machine reads faked: the process table holds the
    backend only while the API answers (a restarting backend has neither)."""
        return _real_run(cfg, procs=lambda: [BACKEND] if _up() else [(1, "explorer.exe")],
                         run_ok=lambda cmd: (True, ""), schedule=lambda: [{"times": ["21:30"]}],
                         contract=lambda d: types.SimpleNamespace(missing=[], unreadable=[], judged=True),
                         has_module=lambda m: True, virt=lambda: "VBS=0 HV=False", **kw)

    selfcheck.run = _run
    # The scripts' update settings are another line's business (an empty fake reply has none).
    selfcheck._handed_updates_gaps = lambda data: []
    mastercfg.check_maaend_preupdate = lambda *a, **k: []

    def boot(down_for):
        """Power on with the backend down for `down_for` seconds (None: never back); run the
    two steps that alarmed on 10-17. Returns (warnings, notifier, the self-check lines)."""
        now[0], polls[0] = 1000.0, 0
        back_at[0] = None if down_for is None else now[0] + down_for
        boot_stages._backend_gave_up = [None]
        rec = _Records()
        lg = _logger("ark.test_boot", rec, level=logging.INFO)
        selfcheck.log.handlers[:] = [rec]
        selfcheck.log.setLevel(logging.INFO)
        n = _Notifier()
        with tempfile.TemporaryDirectory() as td:
            os.environ["ARK_LOG_FILE"] = str(Path(td) / "relay.log")
            cfg = types.SimpleNamespace(automas_dir=None, state_dir=td, history_dir=td,
                                        phone_topic="t", phone_pin="p")
            boot_stages._stage_endfield_start(cfg, n, lg)
            boot_stages._stage_selfcheck(cfg, n, lg)
        lines = {r.getMessage() for r in rec.records if r.getMessage().startswith("开机自检")}
        return rec.warnings(), n, lines

    def endfield_start():
        """_stage_endfield_start alone; the records of its log."""
        rec = _Records()
        with tempfile.TemporaryDirectory() as td:
            boot_stages._stage_endfield_start(types.SimpleNamespace(automas_dir=None, state_dir=td), _Notifier(),
                                              _logger("ark.test_boot", rec))
        return rec

    def mas_lines(lines):
        return sorted(x for x in lines if "调度程序有应答" in x or "后台程序在跑" in x)

    print("\n[10-17 21:21: the backend restarts and is back after 60 s - the steps wait, no alarm]")
    warns, n, lines = boot(60)
    check("no WARNING (efstart_setup's 「连不上」 is not logged)", warns, [])
    check("no self-check alarm", [t for t, _, _ in n.sent if t == texts.SELFCHECK_FAILED], [])
    check("both AUTO-MAS self-check lines pass",
          mas_lines(lines), sorted(["开机自检 ✓ 调度程序的后台程序在跑", "开机自检 ✓ 调度程序有应答"]))
    check("waited about the 60 s, not the whole limit", 1060 <= now[0] < 1060 + 2 * boot_stages.BACKEND_POLL_SECONDS)
    check("polled every few seconds, not once", polls[0] > 10)

    print("\n[the backend never comes back - the same failures as before, saying the wait]")
    warns, n, lines = boot(None)
    limit = boot_stages.BACKEND_WAIT_SECONDS
    check("efstart_setup's WARNING, its own text kept",
          [w for w in warns if "终末地开游戏的设置没全对上" in w and "调度程序没应答，终末地的开游戏设置没核对：连不上" in w
           and f"等了 {limit} 秒" in w] != [])
    check("the self-check alarm, once", [t for t, _, _ in n.sent].count(texts.SELFCHECK_FAILED), 1)
    body = next((b for t, b, _ in n.sent if t == texts.SELFCHECK_FAILED), "")
    check("its body lists 调度程序有应答 with the wait", f"调度程序有应答：开机后中继叫过它一次，又等了 {limit} 秒，仍然没有应答" in body)
    check("its body lists 调度程序的后台程序在跑", "调度程序的后台程序在跑" in body)
    check("the boot waited the limit once, not again for the self-check",
          now[0], 1000.0 + limit)

    print("\n[the backend answers at once - nothing waits, nothing is logged about it]")
    warns, n, lines = boot(0)
    check("no WARNING", warns, [])
    check("no time spent", now[0], 1000.0)

    print("\n[ensure_automas already gave up (revived, 120 s, 🔌 sent): no second wait]")
    real_revive, real_shell = boot_stages._revive_automas, boot_stages.shell_running
    boot_stages._revive_automas, boot_stages.shell_running = (lambda: None), (lambda: False)
    now[0], back_at[0] = 1000.0, None
    boot_stages._backend_gave_up = [None]
    boot_stages.ensure_automas(timeout=120)
    boot_stages._revive_automas, boot_stages.shell_running = real_revive, real_shell
    t_after = now[0]
    rec = endfield_start()
    check("the step did not wait again", now[0], t_after)
    check("its failure line says the 120 s", any("等了 120 秒" in w for w in rec.warnings()))

    print("\n[a wait ran out, then the backend answered, then went again: the next step waits again]")
    lg = _logger("ark.test_boot", _Records())
    now[0], back_at[0] = 1000.0, None
    boot_stages._backend_gave_up = [120.0]
    back_at[0] = now[0]                                  # answering now
    check("answering: (True, 0)", boot_stages.await_backend(lg, "测试"), (True, 0.0))
    check("……the earlier gave-up wait is forgotten", boot_stages._backend_gave_up[0], None)
    back_at[0] = None                                    # down again
    t0 = now[0]
    up, waited = boot_stages.await_backend(lg, "测试")
    check("down again: waits the whole limit again, not the old 120 s at once",
          (up, waited, now[0] - t0 >= boot_stages.BACKEND_WAIT_SECONDS), (False, waited, True))
    check("……and says the time it waited this time", waited >= boot_stages.BACKEND_WAIT_SECONDS)

    print("\n[a stop mid-wait: the step neither waits on nor alarms]")
    now[0], back_at[0] = 1000.0, None
    boot_stages._backend_gave_up = [None]
    stops = iter([False, False, True])
    boot_stages._stop_requested = lambda: next(stops, True)
    rec = endfield_start()
    check("no WARNING", rec.warnings(), [])
    check("stopped after a few polls", now[0] < 1000.0 + 4 * boot_stages.BACKEND_POLL_SECONDS)


def _part_boot_config_alarm():
    """Config warnings and a bad-config exit at boot reach the group (audit s23 F1, 10-13)."""
    import boot_stages
    from ark_relay.core import notify
    from ark_relay.features import errwatch
    from ark_relay.features import evidence as error_evidence

    class Recorder:
        """Stands in for notify.Notifier: takes every push, sends nothing."""

        made: list["Recorder"] = []

        def __init__(self, cfg):
            self._state_dir = Path(cfg.state_dir)
            self.sent: list[tuple[str, str]] = []
            Recorder.made.append(self)

        def send_group(self, title, body, **_kw):
            self.sent.append((title, body))
            return []

        def send(self, title, body, **_k):
            self.sent.append((title, body))
            return []

        def went_to_group(self):
            return True

    notify.Notifier = Recorder
    error_evidence.upload_daily_logs = lambda cfg: {}
    keys = ("ARK_HISTORY_DIR", "ARK_STATE_DIR", "ARK_LOG_FILE", "SERVERCHAN_KEY",
            "WECOM_BOT_URL", "WECOM_CORPID", "WECOM_SECRET", "WECOM_AGENTID", "ARK_AUTOMAS_DIR")

    def boot(state: Path, history: Path) -> tuple[object, list, list]:
        """_stage_bootstrap with only these folders and a ServerChan key set (so no group robot);
    returns what it returned, the pushes made by the time it returned, and every push made once
    errwatch has drained."""
        ark = logging.getLogger(errwatch.ARK)
        before = list(ark.handlers)
        # errwatch globals _stage_bootstrap sets: put back, so a later boot in the same
        # process does not push through this one's cfg.
        saved_errwatch = (errwatch._handler[0], errwatch._relay_poweroff[0], errwatch._evidence_uploader[0])
        Recorder.made.clear()
        for k in keys:
            os.environ.pop(k, None)
        os.environ.update({"ARK_STATE_DIR": str(state), "ARK_LOG_FILE": str(state / "relay.log"),
                           "ARK_HISTORY_DIR": str(history), "SERVERCHAN_KEY": "test-key"})
        try:
            out = boot_stages._stage_bootstrap()
            at_return = [x for r in Recorder.made for x in r.sent]
            errwatch.drain(5.0)
        finally:
            for h in [h for h in ark.handlers if h not in before]:
                ark.removeHandler(h)
                h.close()
            errwatch._handler[0], errwatch._relay_poweroff[0], errwatch._evidence_uploader[0] = saved_errwatch
        return out, at_return, [x for r in Recorder.made for x in r.sent]

    def said(sent, words: str) -> bool:
        return any(words in title + body for title, body in sent)

    print("[bad config (no history folder) plus a config warning (no group robot)]")
    state = tmpdir()
    out, at_return, sent = boot(state, state / "no-such-folder")
    check("the relay does not start", out, None)
    # The push quotes the record's first line, which is plain words; the setting names
    # stay in relay.log (texts.plain would not quote them).
    check("the exit reached the group before it", said(at_return, "中继没有启动"), True)
    check("the warning reached the group too", said(sent, "读设置"), True)
    check("one push each, not one per problem", len(sent), 2)

    print("[good config with the same warning: the relay starts and the warning is pushed]")
    state = tmpdir()
    (state / "history").mkdir()
    out, _, sent = boot(state, state / "history")
    check("the relay starts", out is not None, True)
    check("the 配置提醒 warning reached the group (from 「读设置」, ark.config)", said(sent, "读设置"), True)
    check("nothing about not starting", said(sent, "没有启动"), False)


def _part_boot_restore_recovered():
    """boot_stages._stage_reenable_maaend: a narrowed MaaEnd master left over from the
last session and put back at boot is a fault the relay got over by itself.
    """
    _stub_win32(*_WIN32)
    import boot_stages
    from ark_relay.core import mastercfg
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features import errwatch, gameupdate, makeup, masterhold

    def run(essence_restore, makeup_restore):
        """One pass of the stage with the two restores answering these; (WARNINGs, pushes, state dir)."""
        state = tmpdir("boot-restore-")
        rec, pushes = _Records(), _Pushes()
        h = errwatch.ErrorKindAlert(pushes, state_dir=state, known={}, pace=0, retry=(0.05,))
        lg = _logger(f"ark.test_boot_restore.{id(rec)}", rec, h, level=logging.DEBUG)
        answers = {masterhold.ESSENCE: essence_restore, masterhold.MAKEUP: makeup_restore}
        masterhold.restore = lambda cfg, owner=None, notifier=None: answers[owner]
        cfg = types.SimpleNamespace(state_dir=state, automas_dir=state, maaend_dir=state)
        boot_stages._stage_reenable_maaend(cfg, types.SimpleNamespace(send=lambda *a, **k: []), lg)
        h.drain(3.0)                 # every queued record delivered (a delivered one leaves the queue)
        h.close()
        return rec.at(logging.WARNING), pushes, state

    gameupdate.spmed_check = lambda cfg: None
    mastercfg.prune_maaend_orphans = lambda a, m: ([], "")
    mastercfg.migrate_maaend_options = lambda a, m: (False, "")
    makeup.maaend_still_running = lambda state_dir: False
    ESSENCE = "母本里的终末地任务已改回原样（2026-10-05/endfield/MaaEnd-21-40-00 切刷垫子补刷时临时改过）"
    MAKEUP = "终末地母本已改回补跑前的样子"

    print("[both narrowings left over and put back at boot: real fault, pushed to group]")
    warns, pushes, state = run((ESSENCE, ""), (MAKEUP, ""))
    check("two WARNINGs for leftover narrowings", len(warns), 2)
    check("they say what was put back and that it was left over",
          all("上次关机前没改回" in m and "这次开机改回了" in m for m in warns) and len(warns) == 2)
    check("both reached the group (zero recovered suppression)", len(pushes.sent), 2)
    section = errwatch.daily_section(state, datetime.now(tz=SERVER_TZ).strftime("%Y-%m-%d"))
    check("techlog errkinds lists them as pushed, never 「只进日报」",
          ("切刷垫子补刷时临时改过" in section, "只进日报" in section), (True, False))

    print("\n[the make-up's narrowing could not be put back: pushed]")
    warns, pushes, _ = run(("", ""), ("", "找不到终末地的母本"))
    check("one WARNING", len(warns), 1)
    check("it reached the group", len(pushes.sent), 1)

    print("\n[nothing left over: nothing said]")
    check("no WARNING", run(("", ""), ("", ""))[0], [])


def _part_keeper_blind_backoff():
    """The keeper does not back off when it revived nothing (audit s15 #1, 2026-10-13)."""
    clock, revives, keep = _keeper_rig()
    from ark_relay.features import automas_keeper, commands, procwatch

    # The machine's state, read from its own self-check lines.
    lines = (fx_dir(Path(__file__), "fixtures") / "keeper_blind_20261010.log").read_text(encoding="utf-8").splitlines()
    procs_unreadable = any("读得到每个程序是怎么启动的" in ln and "读不到" in ln for ln in lines)
    api_answers = any("✓ 调度程序有应答" in ln for ln in lines)
    check("record: process table unreadable", procs_unreadable, True)
    check("record: API answering", api_answers, True)
    automas_keeper._python_processes = lambda: None if procs_unreadable else []
    commands.mas_up = lambda: api_answers

    def waits(at, n):
        """A keeper made at `at`, checked `n` times at its revival deadline; the wait each check sets."""
        clock[0] = at
        k = automas_keeper._AutomasKeeper(automas_keeper.log, Notes2())
        out = []
        for _ in range(n):
            clock[0] = k.revive_deadline
            k.check(False, clock[0])
            out.append(round(k.revive_deadline - clock[0]))
        return out

    print("[进程表读不到、接口有应答：没拉起过就不退避，按活性检查间隔查]")
    k = automas_keeper._AutomasKeeper(automas_keeper.log, Notes2())
    check("no handle at start", k.handle, None)
    keep.rows.clear()
    checks = []
    start = clock[0]
    while clock[0] - start < 2 * 3600:
        clock[0] += k.cap_wait(3600.0)
        due = k.revive_deadline
        k.check(False, clock[0])
        if due is not None and clock[0] >= due:
            checks.append(clock[0])
    gaps = [round(b - a) for a, b in itertools.pairwise(checks)]
    check("checks within the first two hours (>= 40, was 5)", len(checks) >= 40, True)
    check("no gap longer than the liveness interval", max(gaps) if gaps else None, procwatch.AUTOMAS_CHECK_SECONDS)
    check("nothing revived", revives, [])
    said = [lv for lv, m in keep.rows if "挂不上它的进程句柄" in m]
    check("said once", len(said), 1)
    check("at INFO", said, ["INFO"])

    print("[真拉起过、没起来：照旧翻倍退避]")
    automas_keeper._python_processes = lambda: []
    commands.mas_up = lambda: False
    automas_keeper._installer_running = lambda: False
    automas_keeper._automas_shell_running = lambda: False
    check("180, 360, 720, 1440", waits(50000.0, 4), [180, 360, 720, 1440])
    check("four revivals", len(revives), 4)

    print("[拦着没拉（安装程序开着）：不翻倍]")
    automas_keeper._installer_running = lambda: True
    revives.clear()
    check("held: the wait stays 180", waits(90000.0, 3), [180, 180, 180])
    check("held: nothing revived", revives, [])


def _part_keeper_exit():  # noqa: C901
    """The AUTO-MAS keeper: an exit while the machine goes down is INFO with its reason; any other exit is decided by whether the backend comes back.
    """
    SYNCHRONIZE = 0x00100000
    opened, exit_codes, refuse_query = [], {}, [False]

    def open_process(access, inherit, pid):
        opened.append(access)
        if access != SYNCHRONIZE and refuse_query[0]:
            raise OSError("access denied")
        return f"handle:{pid}"

    def get_exit_code(h):
        if h not in exit_codes:
            raise OSError("no query right")
        return exit_codes[h]

    def stub(name, **attrs):
        m = _Stub(name)
        m.__dict__.update(attrs)
        return m

    FAKES = {"win32api": stub("win32api", CloseHandle=lambda h: None, OpenProcess=open_process),
             "win32con": stub("win32con", SYNCHRONIZE=SYNCHRONIZE),
             "win32process": stub("win32process", GetExitCodeProcess=get_exit_code),
             "win32event": stub("win32event", CreateEvent=lambda *a: object(), SetEvent=lambda h: None)}
    for name in ("win32serviceutil", "win32service", "win32file", "servicemanager", "win32security",
                 "win32ts", "win32profile", "wmi", "pythoncom", "win32com", "win32com.client"):
        FAKES[name] = _Stub(name)
    sys.modules.update(FAKES)          # run_parts puts sys.modules back after the part
    sys.modules.pop("app_main", None)
    import app_main
    import boot_stages
    from ark_relay.core import texts, winproc
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.core.notify import route_of
    # automas_keeper also holds what automas_procs / dirwatch / mainloop were; procwatch what
    # shutdown_signs was.
    from ark_relay.features import automas_keeper, errwatch, procwatch

    # The backend's API answers unless a case says otherwise (清单-1108 A-06: a handle is
    # adopted only once the API answers; the cases on that are at the end).
    api = {"up": True}
    automas_keeper._api_up = lambda: api["up"]
    real_time, real_revive, real_handle = procwatch.time, boot_stages._revive_automas, automas_keeper._automas_handle

    def set_time(t):
        """Swap `time` in app_main, procwatch and automas_keeper."""
        for m in (app_main, procwatch, automas_keeper):
            m.time = t

    class VClock:
        def __init__(self):
            self.now, self.due = 5000.0, []

        def monotonic(self):
            return self.now

        def sleep(self, s):
            self.now += max(0.0, s)
            for item in [d for d in self.due if d[0] <= self.now]:
                self.due.remove(item)
                item[1]()

        def at(self, delay, fn):
            self.due.append((self.now + delay, fn))

        def time(self):
            return self.now

    @contextmanager
    def virtual(now=None):
        """Every keeper module on a fresh virtual clock (at `now`) for the block."""
        vt = VClock()
        if now is not None:
            vt.now = now
        set_time(vt)
        try:
            yield vt
        finally:
            set_time(real_time)

    TASKS = {"plain": b"explorer.exe 4 Console", "setup": b"AUTO-MAS-Setup.exe 1234 Console",
             "shell": b"AUTO-MAS.exe 18864 Console"}
    tasks = {"list": TASKS["plain"]}

    def fake_run(cmd, **kw):
        key = " ".join(cmd).lower()
        if key.startswith("tasklist /fi imagename eq auto-mas.exe"):
            out = TASKS["shell"] if b"auto-mas.exe" in tasks["list"].lower() else b"INFO: No tasks are running"
        elif key.startswith("tasklist"):
            out = tasks["list"]
        else:
            out = b""
        return types.SimpleNamespace(stdout=out, returncode=0)

    def fake_snapshot():
        raw = tasks["list"]
        if raw is None:
            return winproc.ProcState.UNKNOWN, []
        rows = []
        for idx, ln in enumerate(raw.decode("utf-8", "replace").splitlines(), 1):
            parts = ln.split()
            if parts:
                rows.append(winproc.ProcInfo(pid=idx, name=parts[0], exe="", cmdline=(), create_time=1.0))
        return (winproc.ProcState.ALIVE if rows else winproc.ProcState.GONE), rows

    def pushed(rec):
        """The group pushes errwatch made from the keeper's records (waits for its push thread: a
        record is queued as it is logged and leaves the queue only once delivered)."""
        rec.errwatch.drain(3.0)
        return [b for _, b in rec.pushes.sent]

    def stop(k):
        """The service's stop reaching the keeper (absent before 2026-10-06: nothing happens)."""
        getattr(k, "stopping", lambda: None)()

    def os_shutdown_stop(k):
        """Windows' own stop notice, a second after the exit was ruled on (relay.log 04:28:44 the
    exit line, 04:28:45 「收到停止通知（Windows 关机）」)."""
        with virtual(k.gone["at"] + 1.0):
            errwatch.mark_os_shutdown()
            errwatch.mark_stopping()
            try:
                stop(k)
            finally:
                errwatch._stopping.clear()
                errwatch._os_shutdown.clear()

    errwatch.system_shutting_down = lambda: False
    subprocess.run = fake_run
    winproc.snapshot = fake_snapshot
    events = {"xml": []}      # the System log's 1074 / 1075 events, newest first
    procwatch._shutdown_event_xml = lambda *a: events["xml"]

    @contextmanager
    def shutdown_events(*xml):
        events["xml"] = list(xml)
        try:
            yield
        finally:
            events["xml"] = []

    def ev1074(when_utc, process=r"C:\Windows\system32\shutdown.exe (INS)", user=r"INS\Administrator"):
        """A User32 1074 as EvtRender gives it (layout per the event's param1..param7)."""
        params = [process, "INS", "Other (Unplanned)", "0x0", "power off", "", user]
        data = "".join(f'<Data Name="param{i}">{v}</Data>' for i, v in enumerate(params, 1))
        return ('<Event xmlns="http://schemas.microsoft.com/win/2004/08/events/event"><System>'
                '<Provider Name="User32"/><EventID Qualifiers="32768">1074</EventID>'
                f'<TimeCreated SystemTime="{when_utc}"/><Channel>System</Channel></System>'
                f'<EventData>{data}</EventData></Event>')

    def ev1075(when_utc):
        return ('<Event xmlns="http://schemas.microsoft.com/win/2004/08/events/event"><System>'
                '<Provider Name="User32"/><EventID Qualifiers="32768">1075</EventID>'
                f'<TimeCreated SystemTime="{when_utc}"/></System><EventData><Data Name="param1">x</Data>'
                '</EventData></Event>')
    revived = []
    boot_stages._revive_automas = lambda: revived.append(procwatch.time.now)

    def keeper(handle="handle:21932"):
        """A keeper holding `handle`, as _loop builds it (its own __init__, WMI listener faked)."""
        rec = _Records()
        rec.state, rec.pushes = tmpdir("keeper-exit-"), _Pushes()
        rec.errwatch = errwatch.ErrorKindAlert(rec.pushes, state_dir=rec.state, known={}, pace=0, retry=(0.05,))
        log = _logger(f"ark.test.keeper.{len(revived)}.{id(rec)}", rec, rec.errwatch, level=logging.DEBUG)
        automas_keeper._automas_handle = lambda: handle
        procwatch._start_process_watch = lambda evt, alive, lg: True
        return automas_keeper._AutomasKeeper(log, Notes2()), rec

    def run_exit(code, task_list="plain", down=None, down_after=None, running_after=False, down_after_fn=None):
        """The backend's handle signals; returns (records, revivals, keeper)."""
        exit_codes.clear()
        if code is not None:
            exit_codes["handle:21932"] = code
        tasks["list"] = TASKS[task_list]
        revived.clear()
        with virtual() as vt:
            k, rec = keeper()
            if down:
                down()
            if down_after is not None:
                vt.at(down_after, down_after_fn or errwatch.mark_stopping)
            automas_keeper._automas_running = lambda: running_after
            automas_keeper._automas_handle = lambda: None
            try:
                k.check(True, vt.now)
            finally:
                errwatch._stopping.clear()
                errwatch._relay_poweroff[0] = lambda: False
        return rec, list(revived), k

    def recheck(k, n, task="plain"):
        """`n` more checks, each just past the revival deadline, with no backend to be found."""
        with virtual() as vt:
            automas_keeper._automas_running = lambda: False
            automas_keeper._automas_handle = lambda: None
            tasks["list"] = TASKS[task]
            for _ in range(n):
                vt.now = k.revive_deadline + 1
                k.check(False, vt.now)

    def relay_poweroff():
        """The relay itself issued the machine power-off (errwatch.relay_shutdown_issued)."""
        errwatch._relay_poweroff[0] = lambda: True

    def first(msg):
        return msg.splitlines()[0]

    def not_a_fault(rec):
        return any("不算故障" in m for m in rec.at(logging.INFO))

    print("[the relay's own power-off (issued 60 s before): INFO, no revival]")
    rec, rv, k = run_exit(0x40010004, down=relay_poweroff)
    check("no WARNING", rec.at(logging.WARNING), [])
    check("INFO says it is the relay's own power-off, with the exit code",
          any("不算故障" in m and "0x40010004" in m and "中继自己发出了关机命令" in m for m in rec.at(logging.INFO)))
    check("no revival against the closing session", rv, [])
    check("handle let go", k.handle, None)

    print("\n[the relay's power-off cancelled after the exit: the next check revives it and says so]")
    rec, rv, k = run_exit(0x40010004, down=relay_poweroff)   # run_exit puts the power-off back: cancelled
    check("a check is armed while the power-off is under way", k.revive_deadline is not None, True)
    # cap_wait reads time.monotonic(), so ask it on the virtual clock the deadline was set
    # on (a fresh VClock reads the same 5000.0 run_exit's check got). On the real clock the
    # answer depended on the machine's uptime: a Mac up for days read the deadline as long
    # past (1 s), a Windows runner booted minutes before (monotonic counts from boot there)
    # read it as over an hour away (3600 s, run 38360295330).
    with virtual() as vt:
        check("so the loop wakes for it, no later than the deadline",
              k.cap_wait(3600.0), max(1.0, (k.revive_deadline or 0) - vt.now))
        check("which is well inside the hour", k.cap_wait(3600.0) < 3600.0, True)
    revived.clear()
    with virtual():
        automas_keeper._automas_running = lambda: False
        k.check(False, (k.revive_deadline or 0) + 1)
    check("revived once the power-off is off", len(revived), 1)
    check("one WARNING (pushed): AUTO-MAS is not running", [("没在运行" in m) for m in rec.at(logging.WARNING)], [True])

    # 清单-1108 A-06: the relay issues its power-off from this same loop thread
    # (engine.tick -> shutdown.execute_tick), so nothing can set the flag while the
    # keeper rules on an exit there; the 15 s settle wait only held the loop.
    print("\n[a power-off 2 s after the exit cannot come from another thread: the keeper does not wait]")
    rec, rv, k = run_exit(1, down_after=2.0, down_after_fn=relay_poweroff)
    check("ruled at once: an exit nothing explained, no 15 s stall", (k.gone is not None, not_a_fault(rec)), (True, False))

    print("\n[a `shutdown /s` by hand: unexpected exit warns at once, and the stop warns not back]")
    rec, rv, k = run_exit(1, down_after=2.0)
    check("not called 「not a fault」", not_a_fault(rec), False)
    stop(k)
    warns = rec.at(logging.WARNING)
    check("the stop: WARNING on exit + WARNING on stop not back",
          len(warns) == 2 and "意外退出" in warns[0] and "中继停下时还没重新起来" in warns[1])
    check("both reached the group", len(pushed(rec)), 2)
    stop(k)
    check("stop said once", len(rec.at(logging.WARNING)), 2)

    print("\n[10-10 04:28: Windows shut down by hand, the stop notice right after the exit was ruled on - pushed, said as the shutdown]")
    rec, rv, k = run_exit(1)
    os_shutdown_stop(k)
    warns = rec.at(logging.WARNING)
    check("exit WARNING + shutdown stop WARNING", len(warns), 2)
    check("the stop line says Windows shut down, not 「意外退出…没在关机」",
          bool(warns) and "Windows 关机" in warns[-1] and "没在关机" not in warns[-1] and "意外" not in warns[-1])
    check("both reached the group", len(pushed(rec)), 2)

    print("\n[10-10 04:28 sample: a 1074 80 s before the exit - no revival, the stop says who shut down]")
    with shutdown_events(ev1074("2026-10-09T20:27:24.5512345Z")):
        rec, rv, k = run_exit(1)
        check("no revival into the closing session", rv, [])
        check("INFO names the requester and the time",
              any("shutdown.exe" in m and "04:27:24" in m for m in rec.at(logging.INFO)))
        check("not called 「意外退出」", any("意外退出" in m for m in rec.at(logging.INFO)), False)
        with virtual(k.gone["at"] + 1.0) as vt:
            k.check(False, vt.now)                   # a loop wake before the stop: still no revival
        check("still no revival on the next wake", list(revived), [])
        os_shutdown_stop(k)
        warns = rec.at(logging.WARNING)
        check("one WARNING at the stop", len(warns), 1)
        check("it says Windows shut down, by whom and when",
              bool(warns) and "Windows 关机" in warns[0] and "shutdown.exe" in warns[0]
              and "INS\\Administrator" in warns[0] and "04:27:24" in warns[0])
        check("it reached the group", len(pushed(rec)), 1)

    print("\n[a 1074 followed by a 1075 (shutdown /a): not a shutdown - revived at once, said as unexpected]")
    with shutdown_events(ev1075("2026-10-09T20:27:40Z"), ev1074("2026-10-09T20:27:24Z")):
        rec, rv, k = run_exit(1)
    check("revived once", len(rv), 1)
    check("said as an unexpected exit (WARNING)", any("意外退出" in m for m in rec.at(logging.WARNING)))

    print("\n[a 1074 but the machine stays up past SHUTDOWN_NO_SHOW_SECONDS: revived then]")
    with shutdown_events(ev1074("2026-10-09T20:27:24Z")):
        rec, rv, k = run_exit(1)
        check("not revived at once", rv, [])
        with virtual(k.gone["at"] + automas_keeper.SHUTDOWN_NO_SHOW_SECONDS + 1) as vt:
            automas_keeper._automas_running = lambda: False
            k.check(False, vt.now)
        check("revived once the shutdown did not come", len(revived), 1)
        check("said why", any("还没关机" in m for m in rec.at(logging.INFO)))

    print("\n[the relay's own power-off (10-09 21:41:51 / 21:49:11 wrote a 1074 too): INFO, nothing pushed]")
    with shutdown_events(ev1074("2026-10-09T13:41:51Z", user="NT AUTHORITY\\SYSTEM")):
        rec, rv, k = run_exit(1, down=relay_poweroff)
        stop(k)
    check("no WARNING", rec.at(logging.WARNING), [])
    check("no revival", rv, [])
    check("nothing reached the group", pushed(rec), [])

    print("\n[shutdown_requested reads the newest event: 1074 alone, 1075 newest, nothing]")
    got = procwatch.shutdown_requested([ev1074("2026-10-09T20:27:24.5512345Z", "p.exe (INS)", "INS\\u")])
    check("process / user / clock (UTC -> the machine's clock)",
          (got or {}).get("process") == "p.exe (INS)" and (got or {}).get("user") == "INS\\u"
          and (got or {}).get("clock") == "04:27:24")
    check("1075 newest -> None", procwatch.shutdown_requested([ev1075("2026-10-09T20:28:00Z"),
                                                               ev1074("2026-10-09T20:27:24Z", "p", "u")]), None)
    check("no events -> None", procwatch.shutdown_requested([]), None)

    print("\n[Windows itself says it is shutting down (SM_SHUTTINGDOWN), not the relay: pushed at the stop]")
    errwatch.system_shutting_down = lambda: True
    rec, rv, k = run_exit(1)
    errwatch.system_shutting_down = lambda: False
    check("not called 「not a fault」", not_a_fault(rec), False)
    stop(k)
    check("the stop: exit WARNING + stop WARNING", len(rec.at(logging.WARNING)), 2)
    check("both reached the group", len(pushed(rec)), 2)

    print("\n[an exit nothing explains: immediate WARNING with the evidence, immediate revival INFO (no double push)]")
    rec, rv, k = run_exit(0xC0000005)
    said = [m for m in rec.at(logging.WARNING) if "意外退出" in m]
    line = first(said[0]) if said else ""
    check("one WARNING line on the exit immediately", len(rec.at(logging.WARNING)), 1)
    check("one unexpected-exit WARNING", len(said), 1)
    check("it is plain Chinese", texts.plain(line), [])
    check("it carries the exit code", "0xC0000005" in line)
    check("and what was ruled out", "没在关机" in line and "没在装更新" in line)
    check("and whether the window was there", "窗口也没了" in line)
    check("revived once", len(rv), 1)
    check("the immediate revival action line is INFO (no duplicate push)",
          any("正在重新打开" in m for m in rec.at(logging.INFO)))
    check("exit WARNING reached the group immediately", len(pushed(rec)), 1)

    print("\n[... and the relay's revival brings it back: recovery INFO, no duplicate push]")
    with virtual():
        automas_keeper._automas_running = lambda: True
        automas_keeper._automas_handle = lambda: "handle:31000"
        k.check(False, k.revive_deadline + 1)
    warns = rec.at(logging.WARNING)
    check("still only the initial exit WARNING (no duplicate recovery WARNING)", len(warns), 1)
    infos = [first(m) for m in rec.at(logging.INFO) if "中继已重新打开" in m]
    line = infos[-1] if infos else ""
    check("「AUTO-MAS 后台意外退出过（…退出码…），中继已重新打开」 logged at INFO",
          line.startswith("AUTO-MAS 后台意外退出过（") and "退出码 0xC0000005" in line and "中继已重新打开" in line)
    check("it is plain Chinese", texts.plain(line), [])
    check("recovery does not push a 2nd alarm", [x for x in pushed(rec) if "中继已重新打开" in x], [])
    check("the keeper holds the new backend", (k.handle, k.gone), ("handle:31000", None))

    print("\n[the exit code cannot be read: said so, at WARNING immediately]")
    rec, rv, _ = run_exit(None, task_list="shell")
    said = [m for m in rec.at(logging.WARNING) if "意外退出" in m]
    check("WARNING saying the code could not be read and the window is up",
          len(said) == 1 and "读不到" in said[0] and "窗口还在" in said[0])
    check("only one WARNING (grace line stays INFO)", len(rec.at(logging.WARNING)), 1)

    print("\n[an update installer is running when it exits: INFO, hands off]")
    rec, rv, k = run_exit(0, task_list="setup")
    said = [m for m in rec.at(logging.INFO) if "退出了" in m]
    check("INFO saying an installer was up", len(said) == 1 and "安装" in said[0])
    check("no WARNING yet", rec.at(logging.WARNING), [])
    check("not called 「not a fault」", not_a_fault(rec), False)
    check("no revival while it installs", rv, [])

    print("\n[... the update done, AUTO-MAS starts its backend itself: normal installer closure -> INFO]")
    automas_keeper._automas_handle = lambda: "handle:32000"
    k.on_process_started()
    check("installer closure emits INFO (no WARNING, not pushed, not daily report)",
          (rec.at(logging.WARNING),
           any("现在又在运行了" in m and "不是中继打开的" in m for m in rec.at(logging.INFO)),
           pushed(rec)),
          ([], True, []))

    print("\n[an installer run that never comes back: pushed at the REVIVE_ALERT_AFTER-th check]")
    rec, rv, k = run_exit(0, task_list="setup")
    recheck(k, automas_keeper.REVIVE_ALERT_AFTER - 1, task="setup")
    warns = rec.at(logging.WARNING)
    check("one WARNING", len(warns), 1)
    line = first(warns[0]) if warns else ""
    check("it says it has not come back, with the exit and the installer",
          "还没回来" in line and "退出码 0x0" in line and "安装或卸载程序还开着" in line)
    check("it reached the group", len(pushed(rec)), 1)
    check("still no revival while the installer is up", rv + revived, [])
    stop(k)
    check("the stop does not push it a second time", len(rec.at(logging.WARNING)), 1)

    print("\n[the relay's revivals fail: 「🔌 AUTO-MAS 启动不起来」 really fires, with the exit that started it]")
    rec, rv, k = run_exit(0xC0000005)
    recheck(k, automas_keeper.REVIVE_ALERT_AFTER - 1)
    calls = k.notifier.sent
    check("one alarm: 🔌 AUTO-MAS 启动不起来, alert=True",
          [(t, a) for t, _, a in calls], [(texts.AUTOMAS_DOWN, True)])
    check("that title goes to the group", route_of(texts.AUTOMAS_DOWN, alert=True), "group")
    body = calls[0][1] if calls else ""
    check("its body names the exit that started it", "起因" in body and "0xC0000005" in body)
    check("exit + subsequent revivals warned immediately (no 3-round suppression)",
          len(rec.at(logging.WARNING)), automas_keeper.REVIVE_ALERT_AFTER)
    recheck(k, 1)
    check("a revival after the alarm emits another WARNING",
          len(rec.at(logging.WARNING)), automas_keeper.REVIVE_ALERT_AFTER + 1)

    print("\n[the deadline passes with no backend (not after an exit): plain WARNING]")
    revived.clear()
    tasks["list"] = TASKS["plain"]
    with virtual():
        k, rec = keeper(handle=None)
        automas_keeper._automas_running = lambda: False
        automas_keeper._automas_handle = lambda: None
        k.check(False, k.revive_deadline + 1)
    warns = rec.at(logging.WARNING)
    check("one WARNING", len(warns), 1)
    check("plain Chinese, says what is wrong", bool(warns) and not texts.plain(warns[0])
          and "没在运行" in warns[0], True)
    check("revived", len(revived), 1)

    print("\n[the deadline passes while the relay's own power-off is under way: leave it]")
    revived.clear()
    with virtual() as vt:
        k, rec = keeper(handle=None)
        relay_poweroff()
        vt.now = k.revive_deadline + 1
        k.check(False, vt.now)
        wait = k.cap_wait(3600.0)
        errwatch._relay_poweroff[0] = lambda: False
    check("no revival", revived, [])
    check("no WARNING", rec.at(logging.WARNING), [])
    check("and the loop is not woken every second meanwhile", wait >= 60, True)

    print("\n[the keeper's stopping() reaches the WMI listener]")
    stops = []
    k, rec = keeper()
    k.wmi_alive["watch"] = types.SimpleNamespace(stopping=lambda: stops.append(1))
    stop(k)
    check("the listener was told", stops, [1])
    check("nothing pending, nothing said", rec.at(logging.WARNING), [])

    print("\n[the listener found itself broken before _start_process_watch returned]")
    automas_keeper._automas_handle = lambda: "handle:1"
    procwatch._start_process_watch = lambda evt, alive, lg: (alive.update(ok=False), True)[1]
    k = automas_keeper._AutomasKeeper(logging.getLogger("ark.test_boot"), Notes2())
    check("the keeper does not overwrite that with 'alive'", k.wmi_alive["ok"], False)

    print("\n[the handle is opened with the right to read the exit code, and without it if refused]")
    automas_keeper._automas_handle = real_handle
    automas_keeper._python_processes = lambda: [(21932, r"D:\ark\automas\runtime\python.exe D:\ark\automas\repo\main.py")]
    opened.clear()
    refuse_query[0] = False
    check("got a handle", automas_keeper._automas_handle(), "handle:21932")
    check("asked for SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION", opened, [SYNCHRONIZE | 0x1000])
    opened.clear()
    refuse_query[0] = True
    check("refused: still a handle", automas_keeper._automas_handle(), "handle:21932")
    check("second try with SYNCHRONIZE alone", opened, [SYNCHRONIZE | 0x1000, SYNCHRONIZE])

    print("\n[清单-1108 A-06: a revived backend is adopted only once its API answers]")
    with virtual() as vt:
        k, rec = keeper(handle=None)
        k.revive_failures, k.revive_wait = 2, 720.0
        automas_keeper._automas_handle = lambda: "handle:31000"
        api["up"] = False
        k.on_process_started()
        check("process up, API silent: handle held, the revivals still counted",
              (k.handle, k.revive_failures, k.api_since is not None), ("handle:31000", 2, True))
        check("the loop wakes to ask again", k.cap_wait(3600.0), automas_keeper.API_RECHECK_SECONDS)
        k.check(False, vt.now + 30)
        check("still silent: nothing reset, no WARNING yet", (k.revive_failures, rec.at(logging.WARNING)), (2, []))
        vt.now += automas_keeper.API_GRACE_SECONDS
        k.check(False, vt.now)
        k.check(False, vt.now + 30)
        check("silent past the grace: one WARNING (pushed), said once",
              [("接口一直没响应" in m) for m in rec.at(logging.WARNING)], [True])
        api["up"] = True
        k.check(False, vt.now + 60)
        check("the API answers: adopted, the revival state reset",
              (k.revive_failures, k.revive_wait, k.api_since, k.cap_wait(3600.0)),
              (0, float(automas_keeper.REVIVE_FIRST_WAIT), None, 3600.0))
        api["up"] = False
        k.handle, k.revive_deadline = None, vt.now + 61
        automas_keeper._automas_running = lambda: True
        k.check(False, vt.now + 62)
        check("found by the liveness check with the API silent: held, not adopted", k.api_since is not None, True)
        exit_codes["handle:31000"] = 1
        automas_keeper._automas_running = lambda: False
        automas_keeper._automas_handle = lambda: None
        k.check(True, vt.now + 120)
        check("its exit clears the API wait", (k.api_since, k.api_warned), (None, False))
    api["up"] = True

    print("\n[清单-1108 A-06: a revival kills the process trees and any leftover backend, and says what schtasks answered]")
    killed_names, killed_pids = [], []
    subprocess.run = lambda cmd, **kw: types.SimpleNamespace(
        returncode=0x41301 if cmd[:2] == ["schtasks", "/run"] else 0, stdout=b"already running")
    winproc.terminate_by_name = lambda names, *, tree=False, timeout=10.0: (
        killed_names.append((tuple(names), tree)), (True, ""))[1]
    winproc.terminate_pid = lambda pid, *, expected_name=None, tree=False, timeout=10.0: (
        killed_pids.append((pid, expected_name, tree)), (True, ""))[1]
    boot_stages.time = types.SimpleNamespace(sleep=lambda s: None, monotonic=time.monotonic, time=time.time)
    automas_keeper._python_processes = lambda: [(31000, r"D:\ark\automas\runtime\python.exe D:\ark\automas\repo\main.py"),
                                                (2, r"C:\python.exe other.py")]
    grab = _Records()
    boot_stages.log.addHandler(grab)
    boot_stages.log.setLevel(logging.DEBUG)
    real_revive()
    check("the shell and the runtime with their children (tree=True)",
          killed_names, [(("AUTO-MAS.exe",), True), (("auto-mas-runtime.exe",), True)])
    check("the leftover backend by its pid, nothing else", killed_pids, [(31000, "python.exe", True)])
    check("schtasks /run's refusal is said with its code at WARNING", any("0x41301" in m for m in grab.at(logging.WARNING)), True)


def _part_keeper_hold_once():
    """A hold that lasts is said at WARNING once, not at every check (review of bd80586d, 2026-10-13).
    """
    clock, revives, keep = _keeper_rig()
    from ark_relay.features import automas_keeper
    automas_keeper._automas_shell_running = lambda: False
    OLD_COUNT = 8   # before bd80586d: checks at 180, 540, 1260, 2700, 4500, 6300 s ... within 2 hours

    def two_hours(label, installer, hint):
        print(f"[{label}：两小时只报一次]")
        automas_keeper._installer_running = lambda: installer
        revives.clear()
        clock[0] += 100000.0
        k = automas_keeper._AutomasKeeper(automas_keeper.log, Notes2())
        keep.rows.clear()
        checks = 0
        start = clock[0]
        while clock[0] - start < 2 * 3600:
            clock[0] = k.revive_deadline
            k.check(False, clock[0])
            checks += 1
        warned = [m for lv, m in keep.rows if lv == "WARNING" and hint in m]
        infos = [m for lv, m in keep.rows if lv == "INFO" and hint in m]
        check(f"{label}: still checked every 180 s", checks >= 40, True)
        check(f"{label}: nothing revived", revives, [])
        check(f"{label}: WARNINGs at most the old count ({OLD_COUNT})", len(warned) <= OLD_COUNT, True)
        check(f"{label}: one WARNING", len(warned), 1)
        check(f"{label}: the rest at INFO", len(infos), checks - 1)
        return k

    two_hours("安装程序开着", True, "安装程序正在运行")
    k = two_hours("读不到程序列表", None, "读不到正在运行的程序列表")

    print("[拦着之后真拉起过、又拦住：再说一次]")
    automas_keeper._installer_running = lambda: False
    clock[0] = k.revive_deadline
    k.check(False, clock[0])
    check("revived once", len(revives), 1)
    automas_keeper._installer_running = lambda: True
    keep.rows.clear()
    for _ in range(3):
        clock[0] = k.revive_deadline
        k.check(False, clock[0])
    check("a new hold after a revival: one WARNING",
          [lv for lv, m in keep.rows if "安装程序正在运行" in m], ["WARNING", "INFO", "INFO"])


def _part_stop_during_boot():
    _stub_win32(*_WIN32)
    import app_main
    import boot_stages
    from ark_relay.features import automas_keeper, commands, errwatch, okww_overlay, preupdate

    STAGES = ("selfupdate", "flush_copies", "patch_okww", "automas_jobfix", "backfill_manual_stops", "announce_update",
              "evidence_sources", "inbox_and_phone", "stagegate", "selfcheck", "preupdate",
              "reenable_maaend", "collect_watch", "gameupdate", "annihilation")

    def boot(stop_during: str | None, updated: bool = False) -> list[str]:
        """Run AppHost.main with every boot step recorded; `stop_during` asks for a
    stop while that step runs (as SvcStop does from another thread); `updated`
    makes the self-update find new code (the outgoing process returns)."""
        ran: list[str] = []
        svc = app_main.AppHost.__new__(app_main.AppHost)
        svc._stop_asked = threading.Event()

        def step(name):
            def run(*_a, **_k):
                ran.append(name)
                if name == stop_during:
                    svc._stop_asked.set()
                if name == "selfupdate":
                    return updated
                if name == "inbox_and_phone":
                    return None, None, None
                return None
            return run

        saved = {name: getattr(boot_stages, f"_stage_{name}") for name in STAGES}
        saved_loop = automas_keeper._loop
        for name in STAGES:
            setattr(boot_stages, f"_stage_{name}", step(name))
        # cfg: only state_dir is read outside the recorded steps (_stage_announce_update's argument).
        boot_stages._stage_bootstrap = lambda: (logging.getLogger("ark.test"), types.SimpleNamespace(state_dir=None),
                                                None, None)
        app_main._wait_for_network = lambda log: None
        automas_keeper._loop = lambda *a, **k: ran.append("loop")
        try:
            svc.main()
        finally:       # the steps below run the real _stage_preupdate / _stage_patch_okww
            automas_keeper._loop = saved_loop
            for name, fn in saved.items():
                setattr(boot_stages, f"_stage_{name}", fn)
        return ran

    def upto(name):
        return list(STAGES[:STAGES.index(name) + 1])

    for label, stop_during, updated, want in (
            ("no stop: every boot step, then the main loop", None, False, list(STAGES) + ["loop"]),
            ("stop during the update announcement (the smoke's case): nothing after it",
             "announce_update", False, upto("announce_update")),
            ("stop during patch_okww: nothing after it", "patch_okww", False, upto("patch_okww")),
            ("stop during the self-update: not even the OK-WW overrides", "selfupdate", False, ["selfupdate"]),
            ("self-update found new code: the outgoing process flushes and patches nothing", None, True, ["selfupdate"]),
            ("stop during the inbox step: no stage gate, no pre-update, no loop",
             "inbox_and_phone", False, upto("inbox_and_phone"))):
        print(f"[{label}]")
        check("steps", boot(stop_during, updated), want)

    print("[errwatch: close() ends the push thread inside a retry backoff]")

    class Refused:
        def __init__(self):
            self.tries = threading.Event()

        def send(self, title, body, **k):
            self.tries.set()
            return ["企业微信机器人: refused"]

    notifier = Refused()
    h = errwatch.ErrorKindAlert(notifier, state_dir=tmpdir(), known={}, retry=(30.0,))
    lg = _logger("ark.test.stopwake", h)
    lg.warning("something went wrong")
    check("first push tried", notifier.tries.wait(5), True)
    sender = h._sender
    time.sleep(0.2)                     # into the 30 s backoff
    t0 = time.monotonic()
    h.close()
    sender.join(5)
    check("push thread gone after close()", sender.is_alive(), False)
    check("close() woke it in under 2 s", time.monotonic() - t0 < 2, True)
    check("record still queued for the next start", len(h.pending()), 1)

    print("[stop during the boot pre-update (10-16 02:35): no OK-WW launch, no mark_run, no alarm]")
    preupdate.wanted_today = preupdate.should_run = lambda *a, **k: True
    commands.mas_up = lambda *a, **k: True
    boot_stages._seconds_to_next_queue = lambda *a, **k: 10 * 3600.0   # room for a second try
    # win32api is stubbed above, so GetSystemMetrics would read as "Windows is going down".
    errwatch.system_shutting_down = lambda: False

    def preupdate_stage(stop_in: str, notes_first: bool = False):
        """Run _stage_preupdate with every program step faked; `stop_in` names the step during
    which SvcStop arrives ("automas", "okww" or "" for none). Returns what ran, and the alarms."""
        ran: list[str] = []
        cfg = types.SimpleNamespace(automas_dir=Path("automas"), okww_dir=Path("okww"),
                                    state_dir=Path("state-never-written"))
        notifier = Notes4()

        def automas(*_a, problems=None, **_k):
            ran.append("automas")
            if notes_first:
                problems.append("AUTO-MAS 预更新：等了 180 秒仍问不到更新状态，**没有检查更新**")
            if stop_in == "automas":
                errwatch.mark_stopping()
            return ""

        def okww(*_a, problems=None, **_k):
            ran.append("okww")
            if stop_in == "okww":
                errwatch.mark_stopping()
            return ""
        preupdate.mark_run = lambda *a, **k: ran.append("mark_run")
        preupdate.run_automas, preupdate.run_okww = automas, okww
        okww_overlay.retry_pending = lambda *a, **k: ran.append("retry_pending")
        okww_overlay.drift_line = lambda *a, **k: ran.append("drift_line") and ""
        try:
            boot_stages._stage_preupdate(cfg, notifier, logging.getLogger("ark.test_boot"))
        finally:
            errwatch._stopping.clear()
        return ran, [t for t, alert in notifier.sent if alert]

    ran, alarms = preupdate_stage("")
    check("no stop: both items, overrides, mark_run", ran, ["automas", "okww", "retry_pending", "drift_line", "mark_run"])
    ran, alarms = preupdate_stage("automas")
    check("(d) stop during the AUTO-MAS item: OK-WW never launched, no mark_run", ran, ["automas"])
    check("(d) no alarm", alarms, [])
    ran, alarms = preupdate_stage("okww")
    check("(e) stop during the OK-WW item: no override writes, no mark_run", ran, ["automas", "okww"])
    check("(e) no alarm", alarms, [])
    ran, alarms = preupdate_stage("automas", notes_first=True)
    check("a stopping relay gives an item no second try, and says nothing", (ran, alarms), (["automas"], []))

    print("[a stop during the second try is not a verdict: no recovered (self-fixed) line]")
    tries = []

    def step(problems):
        """Try 1 leaves a note; SvcStop arrives during try 2, which returns no note."""
        tries.append(1)
        if len(tries) == 1:
            problems.append("OK-WW 预更新：拿不到控制台会话，**没有检查更新**")
        else:
            errwatch.mark_stopping()
        return ""

    rec = _Records()
    log = _logger("ark.test_boot.once_more", rec)
    boot_stages._once_more(types.SimpleNamespace(automas_dir=Path("automas")), log, "OK-WW", 240.0, [], step)
    errwatch._stopping.clear()
    check("the retry ran (the stop came during it)", len(tries), 2)
    check("no WARNING and no recovered-tagged line",
          [r for r in rec.records if r.levelname == "WARNING"], [])

    print("[every boot puts back a switch a killed pre-update left off]")
    asked = []
    preupdate.restore_autostart_leftover = lambda okww, state: asked.append((okww, state)) or ""
    okww_overlay.install = okww_overlay.write_master_pointer = lambda *a, **k: ""
    okww_overlay.report_line = okww_overlay.drift_line = lambda *a, **k: ""
    boot_stages._stage_patch_okww(types.SimpleNamespace(automas_dir=None, okww_dir=Path("okww"), state_dir=Path("st")),
                                  Notes4(), logging.getLogger("ark.test_boot"))
    check("_stage_patch_okww restores from the record", asked, [(Path("okww"), Path("st"))])


def _part_smoke_boot_lines():
    SMOKE = Path(__file__).resolve().parents[2] / "scripts" / "windows" / "smoke.py"
    text = (fx_dir(Path(__file__), "fixtures") / "relay-0909-boot-smoke.log").read_text(encoding="utf-8")

    def run(log_text: str) -> str:
        work = tmpdir()
        data = work / "data"
        data.mkdir()
        (data / "relay.log").write_text(log_text, encoding="utf-8")
        code = work / "code"
        (code / "ark_relay").mkdir(parents=True)
        (code / "ark_relay" / "__init__.py").write_text("", encoding="utf-8")
        r = subprocess.run([sys.executable, "-X", "utf8", str(SMOKE), f"--root={code}", f"--data={data}"],
                           cwd=work, capture_output=True, text=True, encoding="utf-8", timeout=60)
        return r.stdout

    lines = text.splitlines()
    since_boot = len(lines) - next(i for i, ln in enumerate(lines) if "服务模式启动" in ln)

    print("[09-09 12:57:24: more than 60 lines since the start]")
    check("the fixture has more than 60 lines from the start on", since_boot > 60, True)
    out = run(text)
    check("every line from the start on is read", f"SMOKE 启动后日志 {since_boot} 行" in out, True)
    check("the start-time failure one line after the start is reported",
          "启动后日志里有报错：09-09 12:57:24 ERROR   ark.service  启动时贴 OK-WW 补丁失败" in out, True)
    check("the previous process's error (12:57:20, before the start) is not",
          "09-09 12:57:20" in out, False)
    check("so the smoke fails", "SMOKE_FAIL" in out, True)

    print("\n[no start line in the file: the last 60 lines, as before]")
    out = run("\n".join(ln for ln in lines if "服务模式启动" not in ln) + "\n")
    check("60 lines read", "SMOKE 启动后日志 60 行" in out, True)

    print("\n[release note announcement line mentioning error words does not false-fail smoke]")
    clean_log = (
        "2026-12-12 23:13:57 INFO    ark.service  服务模式启动\n"
        "2026-12-12 23:13:58 INFO    ark.notify  不推送（日报或手机页已有）：🔄 中继已更新 ｜ 修复写不进与 Traceback 误判\n"
    )
    out = run(clean_log)
    check("release note line ignored by smoke log scan", "SMOKE 启动后日志 2 行，报错 0 行" in out, True)


def _part_update_announce_main():
    """Cover the "tell me the moment an update takes effect" path."""
    from ark_relay.core.statestore import StateStore
    from ark_relay.features import selfupdate as su

    def fresh(**versions):
        """A code folder with its state folder. The versions live in state.db alone (the old
        code-version.txt / announced-version.txt are neither read nor migrated since the WAL
        single-source change), so the fixtures go there too."""
        root = tmpdir()
        (root / "state").mkdir()
        for key, value in versions.items():
            StateStore(root / "state").set("versions", key, value)
        return root

    print("[an old code-version.txt / announced-version.txt left on disk is not a version source]")
    r = fresh()
    (r / "state" / "code-version.txt").write_text("20260821200000")
    check("a leftover text file alone says nothing", su.pending_announcement(r), None)

    print("[first update ever - old code applied it, left no marker]")
    r = fresh(code="20260821200000")
    n = su.pending_announcement(r)
    check("announces", bool(n), True)
    check("version", n and n["version"], 20260821200000)
    check("no file list", n and n["files"], [])
    check("second boot is silent", su.pending_announcement(r), None)

    print("\n[normal update - marker carries the file list]")
    r = fresh(code="20260822090000", announced="20260821200000")
    su._record_announcement(r, {"version": 20260822090000, "previous": 20260821200000,
                                "files": ["ark_relay/core/engine.py"], "at": "2026-08-22T09:00:00+08:00"})
    n = su.pending_announcement(r)
    check("file list survives", n and n["files"], ["ark_relay/core/engine.py"])
    check("previous version", n and n["previous"], 20260821200000)
    check("not repeated", su.pending_announcement(r), None)

    for label, r in (("no update - must stay silent", fresh(code="20260822090000", announced="20260822090000")),
                     ("no version file at all - fresh install, nothing to say", fresh())):
        print(f"\n[{label}]")
        check("silent", su.pending_announcement(r), None)

    print("\n[corrupt marker must not crash or block]")
    r = fresh(code="20260822090000", announced="20260821200000")
    (r / "state" / "update-announce.json").write_text("{not json")
    check("falls back to version comparison", bool(su.pending_announcement(r)), True)
    check("corrupt marker removed", (r / "state" / "update-announce.json").exists(), False)

    print("\n[failure is announced too - a silent one leaves old code running]")
    r = fresh()
    su._record_failure(r, "缓存未刷新", 20260821113000, 20260821111012,
                       ["ark_relay/core/engine.py", "ark_relay/core/ledger.py"])
    f = su.take_failure(r)
    check("reported", bool(f), True)
    check("reason", f and f["reason"], "缓存未刷新")
    check("file list", f and f["files"], ["ark_relay/core/engine.py", "ark_relay/core/ledger.py"])
    check("count", f and f["count"], 2)
    check("not repeated", su.take_failure(r), None)

    print("\n[a later success clears the stale complaint]")
    r = fresh()
    su._record_failure(r, "x", 1, 2, ["a.py"])
    su._clear_failure(r)
    check("cleared", su.take_failure(r), None)

    print("\n[corrupt failure marker is removed, not retried forever]")
    r = fresh()
    (r / "state" / "update-failed.json").write_text("{broken")
    check("returns nothing", su.take_failure(r), None)
    check("file removed", (r / "state" / "update-failed.json").exists(), False)

    print("\n[failure and success markers are independent]")
    r = fresh(code="20260822090000")
    su._record_failure(r, "x", 1, 2, ["a.py"])
    check("failure present", bool(su.take_failure(r)), True)
    check("announcement still works", bool(su.pending_announcement(r)), True)

    print("\n[COS gets a bounded timeout (overseas GitHub/RAW fallback retired)]")
    check("COS_TIMEOUT > 0 and RAW_TIMEOUT retired",
          (su.COS_TIMEOUT > 0, not hasattr(su, "RAW_TIMEOUT")), (True, True))


def _part_announce_update_log():
    """The update announcement says 「更新说明已记入当天日报」 only when it recorded them (audit s23 F6, 10-13),
    and the same notes deployed twice are not pushed twice."""
    import boot_stages
    from ark_relay.core.statestore import StateStore
    from ark_relay.features import report, selfupdate

    selfupdate.take_failure = lambda root: None
    selfupdate.pending_announcement = lambda root: {"files": ["a.py"], "version": "123", "at": ""}

    def announce(notes_text: "str | None", here: "Path | None" = None):
        """One announcement of version 123 from a code folder (`here`, else a new one) whose
    RELEASE-NOTES.md holds `notes_text` (None: no file). Returns (log lines, notes handed to
    the daily report, titles pushed, versions remembered as announced without a push)."""
        if here is None:
            here = tmpdir()
            (here / "state").mkdir()
        (here / "RELEASE-NOTES.md").unlink(missing_ok=True)
        if notes_text is not None:
            (here / "RELEASE-NOTES.md").write_text(notes_text, encoding="utf-8")
        kept, remembered, pushes, lines = [], [], Notes(), Lines()
        boot_stages.HERE = here
        selfupdate._remember_announced = lambda root, version: remembered.append(version)
        report.remember_change = lambda state_dir, notes, version="", day=None: kept.append(notes)
        boot_stages._stage_announce_update(pushes, _logger("ark.test_boot", lines, level=logging.DEBUG), here / "state")
        return lines.lines, kept, [t for t, _ in pushes.sent], remembered

    print("[no RELEASE-NOTES.md text: nothing goes to the daily report, and the log does not say it did]")
    for text in ("", None):
        lines, kept, _, _ = announce(text)
        check(f"notes {text!r}: nothing recorded", kept, [])
        check(f"notes {text!r}: no 「已记入当天日报」 line", any("已记入当天日报" in m for m in lines), False)
        check(f"notes {text!r}: says there were no notes", any("没有更新说明" in m for m in lines), True)

    print("[notes present: recorded, and said so]")
    lines, kept, _, _ = announce("- 修好了一件事。")
    check("recorded", kept, ["- 修好了一件事。"])
    check("the 「已记入当天日报」 line", any(m == "更新说明已记入当天日报（v123）" for m in lines), True)

    print("\n[「上一条推送的说明」是个正经登记字段，写得进也读得回]")
    root = tmpdir()
    (root / "state").mkdir()
    st = StateStore(root / "state")
    check("一开始是空的", st.get("versions", "announced_notes"), None)
    st.set("versions", "announced_notes", "- 改了甲\n- 改了乙")
    check("换个实例读得回", StateStore(root / "state").get("versions", "announced_notes"),
          "- 改了甲\n- 改了乙")

    print("\n[开机那一段真的用这个字段：原文一样不推，改一个字就推，空说明不参与比较]")
    root = tmpdir()
    (root / "state").mkdir()
    _, kept, pushed, _ = announce("- 改了甲\n- 改了乙", root)
    check("头一回 → 推，并记入日报", (len(pushed), kept), (1, ["- 改了甲\n- 改了乙"]))
    lines, kept, pushed, remembered = announce("- 改了甲\n- 改了乙", root)
    check("一模一样 → 不推、不再记日报", (pushed, kept), ([], []))
    check("……并说了为什么", any("一模一样" in m for m in lines), True)
    check("跳过时仍然记下版本号，免得下次又当成新的", remembered, [123])
    _, kept, pushed, _ = announce("- 改了甲\n- 改了乙\n- 改了丙", root)
    check("多一行 → 推", (len(pushed), kept), (1, ["- 改了甲\n- 改了乙\n- 改了丙"]))
    check("推成功之后才写", StateStore(root / "state").get("versions", "announced_notes"), "- 改了甲\n- 改了乙\n- 改了丙")
    _, _, pushed, remembered = announce("", root)
    check("空说明不参与比较（回退到列文件名那条路）", (len(pushed), remembered), (1, []))
    check("……也不覆盖上一条说明", StateStore(root / "state").get("versions", "announced_notes"), "- 改了甲\n- 改了乙\n- 改了丙")


def _part_keeper_wmi_down_backoff():
    """With WMI down, failed revivals still obey exponential backoff (180->360->720->1440->1800)
    while the 120 s liveness beat still adopts a backend that starts on its own."""
    clock, revives, _ = _keeper_rig(watch=False)
    from ark_relay.features import automas_keeper, commands, procwatch
    automas_keeper._automas_handle = lambda: None
    automas_keeper._installer_running = lambda: False
    automas_keeper._automas_shell_running = lambda: False
    k = automas_keeper._AutomasKeeper(automas_keeper.log, Notes2())
    check("WMI unavailable at start", k.wmi_alive["ok"], False)

    print("[WMI 不可用且拉起连败：按 180->360->720->1440->1800 退避，不每 2 分钟死循环]")
    while len(revives) < 6 and clock[0] < 20000.0:
        clock[0] += k.cap_wait(3600.0)
        k.check(False, clock[0])
    gaps = [round(b - a) for a, b in itertools.pairwise(revives)]
    check("six revivals triggered", len(revives), 6)
    check("exponential backoff gaps", gaps, [180, 360, 720, 1440, 1800])

    print("[退避期间 AUTO-MAS 自己起来了：按活性间隔及时挂回句柄并清零退避]")
    revives_before = len(revives)
    started_at = clock[0]
    # Simulate AUTO-MAS starting right after the 6th revival (during the 1800 s backoff).
    fake_handle = object()
    automas_keeper._automas_handle = lambda: fake_handle
    commands.mas_up = lambda: True
    w = k.cap_wait(3600.0)
    check("wakes on liveness beat during long backoff", w, procwatch.AUTOMAS_CHECK_SECONDS)
    clock[0] += w
    k.check(False, clock[0])
    check("adopted handle without waiting 1800 s", k.handle is fake_handle, True)
    check("adopted within liveness beat", clock[0] - started_at, procwatch.AUTOMAS_CHECK_SECONDS)
    check("did not revive again", len(revives), revives_before)
    check("backoff state reset after confirm", (k.revive_failures, k.revive_deadline), (0, None))


def _part_keeper_v510_hot_update():
    """Replay 2026-12-06 01:59:34 AUTO-MAS v5.10 workspace-stage hot-update self-restart:
    0 false WARNINGs/revives on real hot-update switch, while real crash during staged state STILL alerts."""
    clock, revives, _ = _keeper_rig(watch=True)
    from ark_relay.features import automas_keeper, commands, errwatch, stagegate
    am = tmpdir("automas-v510-")
    rt = am / "debug" / "runtime"
    rt.mkdir(parents=True)
    op_id = "01M93NDB13JBCJJQT246TS9P0Q"
    stage_log = rt / "workspace stage-20261206.log"
    sync_log = rt / "workspace-sync-20261206.log"
    # Verbatim 12-06 01:53:30 Win11 staged event
    stage_log.write_text(
        '{"timestamp":"2026-12-06T01:53:30.4892295+08:00","level":"info","kind":"operation","command":"workspace stage",'
        f'"operationId":"{op_id}","message":"运行时操作诊断","details":{{"code":"OK","durationMs":18261,"operation":"operation.end",'
        '"stage":"workspace.clone","status":"succeeded","success":true,"summary":{"branch":"release/v5.10.0-beta.1",'
        '"commit":"f2152b5a0f84a2de400538e4abb242919506f284","staged":true,"version":"v5.10.0-beta.1"},"terminalWritten":true}}\n',
        encoding="utf-8",
    )
    old_env = os.environ.get("ARK_AUTOMAS_DIR")
    os.environ["ARK_AUTOMAS_DIR"] = str(am)
    try:
        # 1. Exact 12-06 01:59:34 hot-update switch: exit 0xF -> 6s later repository_retired -> 26s later backend back
        automas_keeper._exit_code = lambda h: 0xF
        automas_keeper._tasklist = lambda: b"explorer.exe"
        automas_keeper._installer_running = lambda: False
        automas_keeper._automas_shell_running = lambda: False
        automas_keeper._automas_running = lambda: False
        automas_keeper._automas_handle = lambda: "handle:old"
        commands.mas_up = lambda: True
        notes = Notes2()
        k = automas_keeper._AutomasKeeper(automas_keeper.log, notes)
        rec = _LogGrab()
        automas_keeper.log.addHandler(rec)
        sg_rec = _LogGrab()
        stagegate.log.addHandler(sg_rec)
        stagegate._live_said.clear()
        try:
            automas_keeper._automas_handle = lambda: None
            k.check(True, clock[0])
            # stagegate fallback during hot-update window: 0 WARNING & 0 INFO spam
            stagegate._live_fallback("URLError: connection refused")
            stagegate._live_fallback("TimeoutError: timed out")
            check("12-06 01:59 hot-update exit: 0 WARNINGs & 0 premature revives",
                  ([r.levelno for r in rec.records if r.levelno >= logging.WARNING], len(revives), k.gone["hot_op"]),
                  ([], 0, op_id))
            check("stagegate during hot-update: 0 WARNING & 0 INFO spam",
                  [r.levelno for r in sg_rec.records if r.levelno >= logging.INFO], [])
            # 6s later: Win11 workspace-sync retires the staged opId
            sync_log.write_text(
                '{"timestamp":"2026-12-06T01:59:40.3871175+08:00","level":"info","kind":"operation","command":"workspace-sync",'
                f'"operationId":"01M93NS2WCHF6RHT8YCRCF6R27","message":"受管目录删除审计","details":{{"kind":"repository_retired",'
                f'"operationId":"{op_id}","removed":true,"result":"succeeded"}}}}\n',
                encoding="utf-8",
            )
            clock[0] += 26.0
            automas_keeper._automas_handle = lambda: "handle:new"
            automas_keeper._automas_running = lambda: True
            k.on_process_started()
            check("12-06 02:00 hot-update recovered: 0 WARNINGs, 0 group alarms, gone cleared",
                  ([r.levelno for r in rec.records if r.levelno >= logging.WARNING], notes.sent, k.gone),
                  ([], [], None))

            # 2. Real crash while an old staged update sits unretired -> STILL warns on recovery!
            rec.records.clear()
            op2 = "01M99FAKEUNRETIRED00000000"
            stage_log.write_text(stage_log.read_text(encoding="utf-8") +
                '{"timestamp":"2026-12-06T08:46:48+08:00","level":"info","command":"workspace stage",'
                f'"operationId":"{op2}","details":{{"operation":"operation.end","status":"succeeded","summary":{{"staged":true}}}}}}\n',
                encoding="utf-8",
            )
            automas_keeper._automas_handle = lambda: None
            automas_keeper._automas_running = lambda: False
            k.handle = "handle:live2"
            k.check(True, clock[0])
            clock[0] += automas_keeper.HOT_UPDATE_GRACE_S + 1.0
            k.check(False, clock[0])  # past grace -> must revive!
            check("real crash past hot-update grace triggers revival", len(revives), 1)
            automas_keeper._automas_handle = lambda: "handle:revived2"
            automas_keeper._automas_running = lambda: True
            k.on_process_started()
            check("real crash with unretired staged op STILL logs WARNING on recovery",
                  any(r.levelno == logging.WARNING for r in rec.records), True)
        finally:
            automas_keeper.log.removeHandler(rec)
            stagegate.log.removeHandler(sg_rec)
    finally:
        if old_env is None:
            os.environ.pop("ARK_AUTOMAS_DIR", None)
        else:
            os.environ["ARK_AUTOMAS_DIR"] = old_env


def _part_stale_backend_state_and_active_op():
    """_clear_stale_backend_state removes dead-PID runtime-state/backend.json only, and
    _automas_op_active detects in-flight runtime-state/operations/active.json."""
    import boot_stages
    from ark_relay.core import winproc

    root = tmpdir()
    rs = root / "runtime-state"
    rs.mkdir(parents=True, exist_ok=True)
    bj = rs / "backend.json"
    bj.write_text('{"pid": 999999, "command": "backend supervise"}', encoding="utf-8")

    orig_pid_state = winproc.pid_state
    try:
        # Alive PID must NEVER be removed
        winproc.pid_state = lambda pid: winproc.ProcState.ALIVE
        check("alive backend.json kept", (boot_stages._clear_stale_backend_state(root), bj.exists()), (False, True))
        # Dead PID is removed cleanly
        winproc.pid_state = lambda pid: winproc.ProcState.GONE
        check("dead backend.json removed", (boot_stages._clear_stale_backend_state(root), bj.exists()), (True, False))
        # Missing file is a clean no-op
        check("missing backend.json no-op", boot_stages._clear_stale_backend_state(root), False)
    finally:
        winproc.pid_state = orig_pid_state

    # Active operation guard: active swap returns True, while terminal needs_repair returns False & flags repair
    check("no active.json -> False", boot_stages._automas_op_active(root), False)
    ops = rs / "operations"
    ops.mkdir(parents=True, exist_ok=True)
    op_file = ops / "active.json"
    op_file.write_text('{"stage": "swapping"}', encoding="utf-8")
    check("with active.json -> True", (boot_stages._automas_op_active(root), boot_stages._automas_op_needs_repair(root)),
          (True, (False, "")))
    op_file.write_text('{"stage": "backing_up", "status": "needs_repair", "failedStage": "backup-quiescent", "code": "BACKEND_EXIT_UNCONFIRMED"}', encoding="utf-8")
    check("needs_repair active.json -> not active & flagged",
          (boot_stages._automas_op_active(root), boot_stages._automas_op_needs_repair(root)),
          (False, (True, "BACKEND_EXIT_UNCONFIRMED")))

    # ensure_automas must NOT kill AUTO-MAS at 150s while active internal op (e.g. operation swap) is running,
    # and MUST bail early + revive if the active op flips into needs_repair during the extra grace window.
    from ark_relay.features import commands, selfcheck
    clk = [0.0]
    revived: list[float] = []
    rec = _LogGrab()
    old_lvl = boot_stages.log.level
    boot_stages.log.setLevel(logging.INFO)
    boot_stages.log.addHandler(rec)
    old_env = os.environ.get("ARK_AUTOMAS_DIR")
    os.environ["ARK_AUTOMAS_DIR"] = str(root)
    try:
        # Case 1: operation swap still active at 150s, API comes up at 210s -> waits cleanly, 0 kills, selfcheck recognizes it
        op_file.write_text('{"stage": "swapping", "status": "running"}', encoding="utf-8")
        clk[0] = 0.0
        revived.clear()
        rec.records.clear()
        with _mock_patch.multiple(boot_stages.time, sleep=lambda s: clk.__setitem__(0, clk[0] + s), monotonic=lambda: clk[0]), \
             _mock_patch.multiple(boot_stages, shell_running=lambda: True, _stop_requested=lambda: False,
                                  _revive_automas=lambda: revived.append(clk[0])), \
             _mock_patch.object(commands, "mas_up", lambda: clk[0] >= 210):
            ok_swap = boot_stages.ensure_automas(timeout=120, grace=150)
        up_lines = [r.getMessage() for r in rec.records if "自己起来了" in r.getMessage()]
        sc_lines = selfcheck.daily_lines("2026-12-28", "12-28 08:48:30 INFO     ark.service  " + (up_lines[0] if up_lines else ""))
        check("ensure_automas waits through active operation swap (no premature 150s kill)",
              (ok_swap, revived, any("自己起来了" in x for x in sc_lines),
               any(r.levelno >= logging.WARNING for r in rec.records)),
              (True, [], True, False))

        # Case 2: active op hits needs_repair at 165s -> stops waiting immediately (doesn't burn full 240s) and revives
        clk[0] = 0.0
        revived.clear()
        rec.records.clear()
        def _op_flips():
            if clk[0] >= 165:
                op_file.write_text('{"stage": "backing_up", "status": "needs_repair", "code": "BACKEND_EXIT_UNCONFIRMED"}', encoding="utf-8")
            return clk[0] >= 220
        op_file.write_text('{"stage": "swapping", "status": "running"}', encoding="utf-8")
        with _mock_patch.multiple(boot_stages.time, sleep=lambda s: clk.__setitem__(0, clk[0] + s), monotonic=lambda: clk[0]), \
             _mock_patch.multiple(boot_stages, shell_running=lambda: True, _stop_requested=lambda: False,
                                  _revive_automas=lambda: revived.append(clk[0])), \
             _mock_patch.object(commands, "mas_up", _op_flips):
            ok_rep = boot_stages.ensure_automas(timeout=120, grace=150)
        check("ensure_automas bails early on needs_repair and revives before burning full extra grace",
              (ok_rep, len(revived) == 1 and 165.0 <= revived[0] < 200.0), (True, True))
    finally:
        boot_stages.log.removeHandler(rec)
        boot_stages.log.setLevel(old_lvl)
        if old_env is None:
            os.environ.pop("ARK_AUTOMAS_DIR", None)
        else:
            os.environ["ARK_AUTOMAS_DIR"] = old_env


if __name__ == "__main__":
    sys.exit(run_parts([_part_boot_backend_wait, _part_boot_config_alarm, _part_boot_restore_recovered,
                        _part_keeper_blind_backoff, _part_keeper_exit, _part_keeper_hold_once, _part_stop_during_boot,
                        _part_smoke_boot_lines, _part_update_announce_main, _part_announce_update_log,
                        _part_keeper_wmi_down_backoff, _part_keeper_v510_hot_update,
                        _part_stale_backend_state_and_active_op]))
