"""MaaEnd collector, task-trail verification, and Endfield failure classification.
12-06: duplicated cases merged into tables and loops, shared set-up hoisted; every check of the old file is kept."""
from __future__ import annotations

# ruff: noqa: PLC0415
import gzip
import json
import logging
import os
import sys
import types
from datetime import datetime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from _fakes import Grab, Grab2, Log, Notes3 as _Notes, Rows, _LogGrab, _NoSource, _stub_win32
from _parts import check, fx_dir, require, run_parts, tmpdir

sys.path.insert(0, str(HERE.parent))       # relay/: every part imports ark_relay
FIX = fx_dir(HERE, "fixtures")
FAILED_0631 = ["拜访好友", "基建任务", "信用点购物", "转交委托", "据点交易", "环境监测", "自动囤货", "售卖弹性物资",
               "购买稳定物资", "协议空间", "选剑演武", "自动采集", "日常奖励领取"]


def _quiet(**paths):
    """A fresh temp folder; each ARK_* path named points into it ("" leaves it empty); no push channel set."""
    tmp = tmpdir()
    os.environ.update(SERVERCHAN_KEY="", WECOM_CORPID="", WECOM_SECRET="", WECOM_BOT_URL="", ARK_PHONE_TOPIC="",
                      **{k: str(tmp / v) if v else "" for k, v in paths.items()})
    return tmp


def _engine(cfg, notes, **stubs):
    """An Engine on cfg.state_dir with no new records and no script running, `stubs` set on it."""
    from ark_relay.core import engine as eng_mod
    from ark_relay.core.ledger import State
    e = eng_mod.Engine(cfg, source=_NoSource(), state=State(cfg.state_dir), notifier=notes)
    e._scripts_running = lambda: False
    e._script_running = lambda name: False
    for k, v in stubs.items():
        setattr(e, k, v)
    return e


def _end_dir(fw=None):
    """A MaaEnd folder whose debug/maafw.log holds `fw` (text or bytes; None: no maafw.log)."""
    d = tmpdir()
    (d / "debug").mkdir()
    if fw is not None:
        (d / "debug" / "maafw.log").write_bytes(fw if isinstance(fw, bytes) else fw.encode("utf-8"))
    return d


def _parse_run(history, fw):
    """collector_maaend.parse_maaend_log of a run log holding `history`, with a MaaEnd folder (see _end_dir)."""
    from ark_relay.features import collector_maaend
    d = _end_dir(fw)
    (d / "run.log").write_text(history, encoding="utf-8")
    return collector_maaend.parse_maaend_log(d / "run.log", d)


def _part_mc28_task_trail():  # noqa: C901
    """MaaEnd's four trail tasks booked from MaaEnd's own steps (records._mark_task_trails), not from the desktop picture."""
    _quiet(ARK_HISTORY_DIR="history", ARK_STATE_DIR="state", ARK_LOG_FILE="relay.log")
    from types import SimpleNamespace as NS

    from ark_relay.core import texts
    from ark_relay.core.config import SERVER_TZ, RunRecord
    from ark_relay.features import collector_maaend as cm
    from ark_relay.core import ledger as core
    from ark_relay.features import handle

    TT = FIX / "maaend-task-trail"
    SHOT_TIMES = {k: v for k, v in json.loads((TT / "shot-times.json").read_text(encoding="utf-8")).items()
                  if not k.startswith("_")}
    ABORT_SAID = "终末地自己检查画面没过，把后面的任务全停了，这一项没做成，它记的原因：左上角的账号编号显示不全"
    FOUR = ["赠送干员礼物", "装备制造", "转交委托", "环境监测"]

    def maaend(*names, edit=None):
        """A MaaEnd folder whose debug/ holds the named fixture logs, unpacked."""
        d = tmpdir()
        (d / "debug").mkdir()
        for name in names:
            text = gzip.decompress((TT / name).read_bytes()).decode("utf-8")
            (d / "debug" / name.removesuffix(".gz")).write_bytes((edit(text) if edit else text).encode("utf-8"))
        return d

    def drop(*parts):
        """An edit for maaend() taking out every line that holds all of `parts`."""
        return lambda t: "".join(x for x in t.splitlines(keepends=True) if not all(p in x for p in parts))

    def failed(entry):
        """An edit for maaend() turning MaaFW's Succeeded of task `entry` into Failed."""
        return lambda t: t.replace(f'[msg=Tasker.Task.Succeeded] [details={{"entry":"{entry}"',
                                   f'[msg=Tasker.Task.Failed] [details={{"entry":"{entry}"')

    def shots(prefix):
        """The pictures of one run under a state/shots/, with the times they were really taken."""
        state, files = tmpdir(), {}
        for rel, taken in SHOT_TIMES.items():
            if rel.startswith(prefix):
                p = state / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(b"png")
                t = datetime.strptime(taken, "%Y-%m-%d %H:%M:%S").timestamp()
                os.utime(p, (t, t))
                files[rel.rsplit("-", 1)[-1].removesuffix(".png")] = rel
        return files

    class Ledger:
        """The ledger rows handle._book leaves for the next run: what records._trail_miss_streak reads."""
        def __init__(self):
            self.rows = []

        def read_ledger(self, day):
            return [r for r in self.rows if r["started"][:10] == day]

    def judge(log, end_dir, files=None, ledger=None, later=0):
        """One fixture run, booked the way handle._book books it (records._mark_task_trails). `ledger` holds the
        day's earlier rows and gets this run's row after; `later` moves the run's start by that many minutes, so
        the same log can stand for runs in a row. -> (all four found and done, {task: 「said」}, the booked raw)."""
        path = log if isinstance(log, Path) else TT / log
        raw = cm.parse_maaend_log(path)
        if files:
            raw["tasks_shot_files"] = files
        day, run = path.name.removesuffix(".log").split("_")
        started = (datetime.strptime(f"{day} {run[7:]}", "%Y-%m-%d %H-%M-%S").replace(tzinfo=SERVER_TZ)
                   + timedelta(minutes=later))
        rec = RunRecord(run_id=f"{day}/endfield/{run}" + (f"+{later}" if later else ""), script="MaaEnd",
                        user="endfield", started=started, finished=started + timedelta(hours=1), ok=True,
                        failed_tasks=[], raw=raw, log_path=path)
        ledger = ledger if ledger is not None else Ledger()
        handle._mark_task_trails(NS(cfg=NS(maaend_dir=str(end_dir)), state=ledger), rec)
        ledger.rows.append({"run_id": rec.run_id, "script": "MaaEnd", "started": started.isoformat(), "ok": True, "raw": raw})
        trails = raw.get("tasks_trail") or {}
        said = {t: str(v.get("said") or "") for t, v in trails.items()}
        for line in said.values():
            check("…the booked verdict reads as plain Chinese", texts.plain(line), [])
        return bool(trails) and all(v.get("found") and v.get("ok") for v in trails.values()), said, raw

    def logged(fn):
        """fn() with every record of handle.log kept: (its result, [(level, message)])."""
        g, old = Grab2(), handle.log.level
        handle.log.addHandler(g)
        handle.log.setLevel(logging.DEBUG)
        try:
            return fn(), g.recs
        finally:
            handle.log.removeHandler(g)
            handle.log.setLevel(old)

    print("\n[10-08 06-31-06：装备制造查画面没过，终末地自己停了整条任务链；截图文件在 → 以前算它做成了]")
    st, ev, raw = judge("2026-10-08_MaaEnd-06-31-06.log", maaend("maafw-2026-10-08.log.gz"),
                        shots("shots/2026-10-08/MaaEnd-10-32-23/"))
    check("MaaEnd aborted its own chain after the scene check: not done, 装备制造 unverified",
          (st, core.maaend_unverified(raw)), (False, ["装备制造"]))
    check("the booked verdict says MaaEnd stopped itself and quotes its own reason",
          ev["装备制造"].startswith(ABORT_SAID + "，它说开着隐藏账号编号的模组会挡住左上方的字，认不出画面"), True)
    check("…and blames no scheduler", "调度程序" in ev["装备制造"], False)
    check("the gift before it counts as done, one 「赠送」 click", ev["赠送干员礼物"], "点了「赠送」1 次")
    # Without MaaEnd's abort step (its two lines taken out) the gear task only ran its
    # entry and the scene check: still a FAIL, said as no step that did the job.
    st, ev, raw = judge("2026-10-08_MaaEnd-06-31-06.log",
                        maaend("maafw-2026-10-08.log.gz", edit=drop('"name":"__SceneCheckAbortPipeline"')))
    check("no abort step: 装备制造 that only ran its entry is not done", (st, core.maaend_unverified(raw)),
          (False, ["装备制造"]))
    check("the booked verdict says only its entry ran", ev["装备制造"].startswith("终末地自己的记录里只走了"), True)

    print("\n[10-08：同一天前一趟已经做成了装备制造，06-31-06 这趟终末地自己停了]")
    day08, fw08 = Ledger(), maaend("maafw-2026-10-08.log.gz")
    check("05-29-15 crafted (09:33): all four done", judge("2026-10-08_MaaEnd-05-29-15.log", fw08, ledger=day08)[0], True)
    st, ev, raw = judge("2026-10-08_MaaEnd-06-31-06.log", fw08, ledger=day08)
    check("06-31-06's abort is booked as not done, with MaaEnd's own reason",
          (st, ev["装备制造"].startswith(ABORT_SAID)), (False, True))
    notes = core._rows_for(day08.rows[-1], datetime(2026, 10, 8, 10, 35, tzinfo=SERVER_TZ))[4]
    check("daily report whitelist omits unverified 装备制造 from notes (error/reason goes to group, not daily)",
          (any(core.UNVERIFIED in n for n in notes), any("装备制造" in n for n in notes)), (False, False))
    check("…and no 「没证据」 item is left for the day: the earlier run backs it",
          dict(core.day_unverified_items(day08.rows)).get("MaaEnd"), None)

    print("\n[10-08 日报：06-31-06 没做的那些，10:35 那趟重试按项说：选剑演武没证据，其余做成了]")
    judge("2026-10-08_MaaEnd-06-34-21.log", fw08, ledger=day08)
    aborted = dict(day08.rows[1], ok=False, failed_tasks=FAILED_0631)
    check("06-31-06 is the aborted run", aborted["run_id"].endswith("06-31-06"), True)
    later = day08.rows[-1]["raw"]
    check("in 06-34-21 only 选剑演武 lacks evidence among them",
          [t for t in core.maaend_unverified(later) if t in aborted["failed_tasks"]], ["选剑演武"])
    note = core.retried_notes([day08.rows[0], aborted, day08.rows[-1]]).get(aborted["run_id"], "")
    print(f"    {note}")
    rest = sorted(t for t in aborted["failed_tasks"] if t != "选剑演武")
    check("the retry note says 做成了 for the twelve and 没证据 for 选剑演武 alone",
          note.endswith("开始的那趟重试里：" + "、".join(rest) + " 做成了；选剑演武 程序说做完了，但没证据，不算完成"), True)
    check("…in plain Chinese", texts.plain(note), [])
    unread_later = dict(day08.rows[-1], raw=dict(later, tasks_trail_miss=1, tasks_trail={
        t: dict(v, found=False, unread=True, ok=False) for t, v in later["tasks_trail"].items()}))
    note = core.retried_notes([aborted, unread_later]).get(aborted["run_id"], "")
    check("a retry whose own record was not read: unread tasks count as 没证据, not 做成了",
          "环境监测" in note and "转交委托" in note and "选剑演武" in note and "程序说做完了，但没证据，不算完成" in note, True)
    all_backed = dict(day08.rows[-1], raw=dict(later, tasks_evidence=dict(later.get("tasks_evidence") or {}, 选剑演武=["x"])))
    check("all backed: one wording for the whole list, as before",
          core.retried_notes([aborted, all_backed]).get(aborted["run_id"], "").endswith("开始的那趟重试里做成了"), True)

    print("\n[10-08 05-29-15：四个任务都做成了；截图是结束后 5-6 秒拍的]")
    st, ev, raw = judge("2026-10-08_MaaEnd-05-29-15.log", maaend("maafw-2026-10-08.log.gz"),
                        shots("shots/2026-10-08/MaaEnd-09-30-35/"))
    check("all four done, none unverified", (st, core.maaend_unverified(raw)), (True, []))
    for task, said in (("赠送干员礼物", "点了「赠送」1 次"), ("装备制造", "点了「制作」1 次"),
                       ("转交委托", "确认转交了 5 单"), ("环境监测", "接了委托、拍了监测照片")):
        check(f"booked: {task} {said}", said in ev[task], True)

    print("\n[10-08 06-34-21 重跑：转交委托、环境监测都没东西可做，是正常结束]")
    st, ev, raw = judge("2026-10-08_MaaEnd-06-34-21.log", maaend("maafw-2026-10-08.log.gz"))
    check("all four done", st, True)
    check("booked: nothing was there to transfer / photograph",
          (ev["转交委托"], ev["环境监测"]), ("两个地区都走了一遍，没有可转交的委托", "两个监测终端都看过了，没有可接的委托"))

    print("\n[10-13 05-36-57：送礼 1 次、制作 1 次、转交 5 单、环境监测没委托]")
    st, ev, raw = judge("2026-10-13_MaaEnd-05-36-57.log", maaend("maafw-2026-10-13.log.gz"))
    check("all four done", st, True)
    check("booked verdicts of all four", all(x in " ".join(ev.values()) for x in (
        "点了「赠送」1 次", "点了「制作」1 次", "确认转交了 5 单", "两个监测终端都看过了")), True)

    print("\n[10-16 09-53-33：四个任务的记录分在三个轮换下来的框架日志里]")
    ROT = ("maafw.bak.2026.10.16-13.57.50.72.log.gz", "maafw.bak.2026.10.16-14.00.46.901.log.gz",
           "maafw.bak.2026.10.16-14.04.13.468.log.gz")
    st, ev, raw = judge("2026-10-16_MaaEnd-09-53-33.log", maaend(*ROT), shots("shots/2026-10-16/"))
    check("all four done", st, True)
    check("delivery found in the file rotated at 14:00:46.901, the moment it ended", ev["转交委托"], "确认转交了 5 单")

    print("\n[终末地自己记成失败的任务：判不过]")
    st, ev, raw = judge("2026-10-16_MaaEnd-09-53-33.log", maaend(*ROT, edit=failed("EnvironmentMonitoringMain")))
    check("environment monitoring booked Failed by MaaFW: not done, unverified",
          (st, "环境监测" in core.maaend_unverified(raw)), (False, True))
    check("the booked verdict says so", ev["环境监测"], "终末地自己记的结果是失败")

    print("\n[MaaEnd v3.8.0+ 环境监测入口套壳 EnvironmentMonitoringSchedule 同样认得出来]")
    st, ev, raw = judge(
        "2026-10-16_MaaEnd-09-53-33.log",
        maaend(*ROT, edit=lambda s: s.replace('"entry":"EnvironmentMonitoringMain"', '"entry":"EnvironmentMonitoringSchedule"')),
    )
    check("EnvironmentMonitoringSchedule wrapper recognized as done",
          (st, "环境监测" in core.maaend_unverified(raw)), (True, False))
    _sched_skip = (
        '[2026-12-30 12:06:54.475][INF][Px1][Tx1][Utils/EventDispatcher.hpp][L77][MaaNS::EventDispatcher::notify] '
        '!!!OnEventNotify!!! [msg=Tasker.Task.Starting] [details={"entry":"EnvironmentMonitoringSchedule","task_id":99}]\n'
        '[2026-12-30 12:06:54.550][INF][Px1][Tx1][Utils/EventDispatcher.hpp][L77][MaaNS::EventDispatcher::notify] '
        '!!!OnEventNotify!!! [msg=Node.PipelineNode.Succeeded] '
        '[details={"name":"EnvironmentMonitoringScheduleEnd","node_id":101,"task_id":99}]\n'
        '[2026-12-30 12:06:54.560][INF][Px1][Tx1][Utils/EventDispatcher.hpp][L77][MaaNS::EventDispatcher::notify] '
        '!!!OnEventNotify!!! [msg=Tasker.Task.Succeeded] [details={"entry":"EnvironmentMonitoringSchedule","task_id":99}]\n'
    )
    _d_skip = tmpdir()
    (_d_skip / "debug").mkdir()
    (_d_skip / "debug" / "maafw.log").write_text(_sched_skip, encoding="utf-8")
    _tab, _why = cm.trail_table(_d_skip, {"环境监测": (datetime(2026, 12, 30, 12, 6, 54), datetime(2026, 12, 30, 12, 6, 55))})
    check("EnvironmentMonitoringScheduleEnd counts as schedule-skipped ok",
          (_why, _tab["环境监测"]["found"], _tab["环境监测"]["ok"], _tab["环境监测"]["said"]),
          ("", True, True, "今天不在执行周期里，按设置跳过"))

    print("\n[没有框架日志：第一趟账本先不判，连续两趟算没证据]")
    empty, book = tmpdir(), Ledger()
    _, got = logged(lambda: judge("2026-10-13_MaaEnd-05-36-57.log", empty, ledger=book))
    first = book.rows[-1]["raw"]
    check("first run without MaaFW's log: booked as the first miss in a row", first.get("tasks_trail_miss"), 1)
    check("…the ledger calls the four unverified right away (no grace period)", core.maaend_unverified(first), FOUR)
    check("…so the day has 「没证据」 items to push immediately", dict(core.day_unverified_items(book.rows)).get("MaaEnd"), FOUR)
    check("…said at WARNING right away", any(lv == logging.WARNING and "按没证据算" in m for lv, m in got), True)
    notes = core._rows_for(book.rows[-1], datetime(2026, 10, 13, 10, 0, tzinfo=SERVER_TZ))[4]
    check("…and the daily report omits unread notice and does not count the four done",
          (any("没读到" in n or "先不判" in n for n in notes), any("赠送干员礼物" in n for n in notes if n.startswith("做了"))),
          (False, False))
    check("…in plain Chinese", texts.plain(" ".join(notes)), [])
    judge("2026-10-13_MaaEnd-05-36-57.log", empty, ledger=book, later=60)
    second = book.rows[-1]["raw"]
    check("second in a row: streak increments to 2 and stays unbacked",
          (second.get("tasks_trail_miss"), core.maaend_unverified(second),
           dict(core.day_unverified_items(book.rows[-1:])).get("MaaEnd")), (2, FOUR, FOUR))
    st, _, _ = judge("2026-10-13_MaaEnd-05-36-57.log", maaend("maafw-2026-10-13.log.gz"), ledger=book, later=120)
    check("with the log again: all done, the streak starts over", (st, book.rows[-1]["raw"].get("tasks_trail_miss")), (True, 0))
    judge("2026-10-13_MaaEnd-05-36-57.log", empty, ledger=book, later=180)
    check("one miss after that: a first miss again, immediately unverified",
          (book.rows[-1]["raw"].get("tasks_trail_miss"), core.maaend_unverified(book.rows[-1]["raw"])), (1, FOUR))

    print("\n[框架日志在一趟里面换了文件、前一段没了：没盖到的任务先不判，盖到的照判]")
    SPLIT = "[2026-10-08 09:38:30"

    def split_1008(*parts, edit=None):
        text = gzip.decompress((TT / "maafw-2026-10-08.log.gz").read_bytes()).decode("utf-8")
        lines = (edit(text) if edit else text).splitlines(keepends=True)
        files = {"bak": "".join(x for x in lines if x[:20] < SPLIT), "cur": "".join(x for x in lines if x[:20] >= SPLIT)}
        names = {"bak": "maafw.bak.2026.10.08-09.38.30.012.log", "cur": "maafw.log"}
        d = tmpdir()
        (d / "debug").mkdir()
        for part in parts:
            (d / "debug" / names[part]).write_text(files[part], encoding="utf-8")
        return d

    st, ev, raw = judge("2026-10-08_MaaEnd-05-29-15.log", split_1008("bak", "cur"))
    check("both parts: the split alone changes nothing, all done", (st, ev["转交委托"]), (True, "确认转交了 5 单"))
    part = Ledger()
    (st, ev, raw), got = logged(lambda: judge("2026-10-08_MaaEnd-05-29-15.log", split_1008("cur"), ledger=part))
    raw = part.rows[-1]["raw"]
    OLD3 = ["赠送干员礼物", "装备制造", "转交委托"]
    check("only maafw.log: the three tasks before it are unread, 环境监测 is found",
          ({t: (v["found"], v["unread"]) for t, v in raw["tasks_trail"].items()}, raw["tasks_trail_miss"]),
          ({"赠送干员礼物": (False, True), "装备制造": (False, True), "转交委托": (False, True),
            "环境监测": (True, False)}, 1))
    check("…转交委托 too, though maafw.log holds its later steps: the log starts inside it",
          cm.log_reaches(cm.task_events(split_1008("cur"), datetime(2026, 10, 8, 9, 37, 39), datetime(2026, 10, 8, 9, 39, 28)),
                         datetime(2026, 10, 8, 9, 37, 39)), False)
    check("环境监测 is booked done from the part that is there", ev["环境监测"].startswith("接了委托"), True)
    check("…the ledger calls the three unverified immediately, 环境监测 remains verified",
          (core.maaend_unverified(raw), dict(core.day_unverified_items(part.rows)).get("MaaEnd")), (OLD3, OLD3))
    check("…said at WARNING with what the log lacks",
          any(lv == logging.WARNING and "赠送干员礼物、装备制造、转交委托 在终末地自己的记录里读不到" in m
              and "开始前 5 秒里一条记录也没有" in m and "按没证据算" in m for lv, m in got), True)
    notes = core._rows_for(part.rows[-1], datetime(2026, 10, 8, 10, 31, tzinfo=SERVER_TZ))[4]
    check("…and the daily report row omits the unread/unjudged notice and omits the three unjudged tasks",
          (any("没读到" in n or "先不判" in n for n in notes), any(t in " ".join(notes) for t in OLD3)), (False, False))
    check("…in plain Chinese", texts.plain(" ".join(notes)), [])
    judge("2026-10-08_MaaEnd-05-29-15.log", split_1008("cur"), ledger=part, later=60)
    raw = part.rows[-1]["raw"]
    check("the same again the next run: the ledger now calls the three unbacked, with that reason",
          (raw["tasks_trail_miss"], core.maaend_unverified(raw), core.maaend_unbacked_why(raw, "装备制造")),
          (2, OLD3, "终末地自己的记录连续 2 趟没读到这一项"))
    # A log that reaches the task's start but holds no run of it: not a rotation, so no
    # wait - the gear task's start lines taken out of the whole, unsplit log.
    cov = Ledger()
    st, ev, raw = judge("2026-10-08_MaaEnd-05-29-15.log",
                        split_1008("bak", "cur", edit=drop("Tasker.Task.Starting", '"entry":"GearAssemblyStart"')), ledger=cov)
    check("the log covers 装备制造's start but has no run of it: unverified at once, no wait",
          (st, cov.rows[-1]["raw"]["tasks_trail_miss"], core.maaend_unverified(cov.rows[-1]["raw"])),
          (False, 0, ["装备制造"]))

    print("\n[读法：两个进程各记一遍的事件只算一次；子任务里的步骤算在发起它的任务上]")
    end = maaend("maafw-2026-10-08.log.gz")

    def trail(folder, entry, t0, t1, t_events=None):
        return cm.task_trail(cm.task_events(folder, t0, t_events or t1), entry, t0, t1)

    t0, t1 = datetime(2026, 10, 8, 9, 40, 57), datetime(2026, 10, 8, 9, 44, 14)
    env = trail(end, "EnvironmentMonitoringMain", t0, t1)
    check("10-08 environment monitoring: Succeeded at 09:44:14.463",
          (env["result"], f"{env['ended']:%H:%M:%S.%f}"[:12]), ("Succeeded", "09:44:14.463"))
    check("the photo job ran as its own sub-task and is counted (AcceptEternalSunset once)",
          env["nodes"].get("AcceptEternalSunset"), 1)
    g0, g1 = datetime(2026, 10, 8, 9, 30, 36), datetime(2026, 10, 8, 9, 33, 2)
    check("both processes log every step; ConfirmGift (hit once, 09:30-09:33) counted 1 time, not 2",
          trail(end, "GiftOperatorMain", g0, g1)["nodes"].get("GiftOperatorConfirmGift"), 1)
    gift13 = trail(maaend("maafw-2026-10-13.log.gz"), "GiftOperatorMain",
                   datetime(2026, 10, 13, 9, 38, 17), datetime(2026, 10, 13, 9, 41, 36))
    check("10-13: a step is the node that was hit - ConfirmGift clicked once, its two dialog skips and "
          "the leave after it are their own steps (not 3 ConfirmGift)",
          tuple(gift13["nodes"].get(n) for n in ("GiftOperatorConfirmGift", "GiftOperatorGiftDialog", "GiftOperatorLeave")),
          (1, 2, 1))
    gear = trail(end, "GearAssemblyStart", datetime(2026, 10, 8, 10, 34, 11), datetime(2026, 10, 8, 10, 34, 16))
    check("10-08 10:34 gear: MaaFW books it Succeeded, its trail holds MaaEnd's abort step once",
          (gear["result"], gear["nodes"].get("__SceneCheckAbortPipeline")), ("Succeeded", 1))
    no_end = maaend("maafw-2026-10-08.log.gz", edit=drop("Tasker.Task.Succeeded", '"entry":"GiftOperatorMain"'))
    gift = trail(no_end, "GiftOperatorMain", g0, g1, t_events=datetime(2026, 10, 8, 9, 33, 22))
    check("a gift run with no end event stops at its window: 装备制造's steps are not counted in it",
          (gift["ended"], gift["nodes"].get("GiftOperatorConfirmGift"), "GearAssemblyClickProduceBtn" in gift["nodes"]),
          (None, 1, False))

    print("\n[StopTask 这种节点照样记一步、任务记成功（10-16 13:58:58 信用点商店）]")
    events = cm.task_events(maaend(*ROT), datetime(2026, 10, 16, 13, 58, 50), datetime(2026, 10, 16, 13, 58, 59))
    stop = [(w, d) for w, msg, d in events if msg == "Node.PipelineNode.Succeeded"
            and (d.get("node_details") or {}).get("name") == "CreditShoppingBuyItemStop"]
    check("the StopTask node has its Node.PipelineNode.Succeeded line, action StopTask",
          [(f"{w:%H:%M:%S.%f}"[:12], (d.get("action_details") or {}).get("action")) for w, d in stop][:1],
          [("13:58:58.769", "StopTask")])
    check("…and its task (CreditShoppingMain) is booked Succeeded at that instant",
          [f"{w:%H:%M:%S.%f}"[:12] for w, msg, d in events
           if msg == "Tasker.Task.Succeeded" and d.get("entry") == "CreditShoppingMain"][:1], ["13:58:58.769"])

    GEAR_TASK, GIFT_TASK = 200000002, 200000001

    def fw_step(at, task_id, node_id, name, parent):
        details = {"action_details": {"action": "DoNothing", "action_id": node_id + 200000000, "box": [0, 0, 0, 0],
                                      "detail": {}, "name": name, "success": True},
                   "focus": None, "name": parent,
                   "node_details": {"action_id": node_id + 200000000, "completed": True, "name": name,
                                    "node_id": node_id, "reco_id": node_id + 100000000},
                   "node_id": node_id, "task_id": task_id}
        return (f"[2026-10-13 {at}][INF][Px19280][Tx5463][Utils/EventDispatcher.hpp][L65]"
                f"[MaaNS::EventDispatcher::notify] !!!OnEventNotify!!! [handle=true] "
                f"[msg=Node.PipelineNode.Succeeded] [details={json.dumps(details, separators=(',', ':'))}] \n")

    def splice(drop_nodes, steps):
        """An edit for maaend(): the real 10-13 lines without the steps whose node_id is in
        `drop_nodes` (both processes' copies), plus `steps` [(time, task_id, name, parent)]."""
        def edit(text):
            keep = [x for x in text.splitlines(keepends=True) if not any(f'"node_id":{n},' in x for n in drop_nodes)]
            return "".join(keep) + "".join(fw_step(at, task, 390000000 + i, name, parent)
                                           for i, (at, task, name, parent) in enumerate(steps))
        return edit

    def run_1013(edit):
        return judge("2026-10-13_MaaEnd-05-36-57.log", maaend("maafw-2026-10-13.log.gz", edit=edit))

    REWARD = (300000427, 300000436, 300000441)
    print("\n[装备制造：点了「制作」后背包已满（GearAssemblyCheckMaterialEnough），是没东西可做，不是做成了]")
    st, ev, raw = run_1013(splice(REWARD, [
        ("09:41:46.900", GEAR_TASK, "GearAssemblyCheckMaterialEnough", "GearAssemblyClickProduceBtn")]))
    check("bag full: done (a normal end)", st, True)
    check("booked as the nothing-to-do end, not as 「点了「制作」1 次」", ev["装备制造"], "背包已满，做不出来，算没东西可做")

    print("\n[装备制造：列表翻到底都做不了（GearAssemblyCheckFailedAndFinish）]")
    st, ev, raw = run_1013(splice((300000426, *REWARD), [
        ("09:41:46.300", GEAR_TASK, "GearAssemblyCheckFailedAndContinue", "GearAssemblySelectFirstGear"),
        ("09:41:46.600", GEAR_TASK, "GearAssemblyGearListScrollEnd", "GearAssemblyCheckFailedAndContinue"),
        ("09:41:46.900", GEAR_TASK, "GearAssemblyCheckFailedAndFinish", "GearAssemblyGearListScrollEnd")]))
    check("nothing craftable: done (a normal end)", st, True)
    check("booked verdict names both causes the step recognises (NotEnough or NotUnlocked)",
          ev["装备制造"], "装备列表翻到底，没有能做的（材料不够或没解锁），算没东西可做")

    GIFT_AFTER_UI = (300000358, 300000361, 300000363, 300000366, 300000367, 300000368)

    def chain(t, pairs, step=0.08):
        """[(time, gift task, name, parent)] from second `t` of 09:41, `step` apart; and the next second."""
        out = []
        for name, parent in pairs:
            out.append((f"09:41:{t:06.3f}", GIFT_TASK, name, parent))
            t += step
        return out, t

    FULL = (("GiftOperatorGiftFull", "GiftOperatorGiftUI"),
            ("GiftOperatorGiftFullLeave", "GiftOperatorGiftFull"),
            ("GiftOperatorGiftFullBackInWorld", "GiftOperatorGiftFullLeave"))
    RETRY = (("GiftOperatorGiftFullRetry", "GiftOperatorGiftFullBackInWorld"),
             ("GiftOperatorEntry", "GiftOperatorGiftFullRetry"),
             ("GiftOperatorGiftUI", "GiftOperatorBranchGift"))

    print("\n[送礼：一个干员送满、换人后送出去了 → 还是做成了]")
    st, ev, raw = run_1013(splice((), chain(29.5, FULL + RETRY, step=0.12)[0]))
    check("one full operator, then the real ConfirmGift: done, said as the gift sent", (st, ev["赠送干员礼物"]), (True, "点了「赠送」1 次"))

    print("\n[送礼：连换 5 次干员都送满了（GiftOperatorGiftFullFail）→ 没东西可做]")
    steps, t = chain(30.0, FULL)
    for pairs in [RETRY + FULL] * 5 + [(("GiftOperatorGiftFullFail", "GiftOperatorGiftFullBackInWorld"),)]:
        more, t = chain(t, pairs)
        steps += more
    check("the synthetic chain ends before the task's end event (09:41:36.138)", t < 36.1, True)
    st, ev, raw = run_1013(splice(GIFT_AFTER_UI, steps))
    check("all full: done (normal end)", st, True)
    check("booked as the nothing-to-do end", ev["赠送干员礼物"], "连换 5 次干员，礼物都已送满，算没东西可做")
    booked_failed = splice(GIFT_AFTER_UI, steps)
    st, ev, raw = run_1013(lambda text: failed("GiftOperatorMain")(booked_failed(text)))
    check("…the same when MaaFW books that stop as Failed", (st, "礼物都已送满，算没东西可做" in ev["赠送干员礼物"]), (True, True))

    print("\n[送礼：只碰到一次送满、后面什么也没有 → 不算没东西可做]")
    st, ev, raw = run_1013(splice(GIFT_AFTER_UI, chain(30.0, FULL)[0]))
    check("GiftFull alone is not an end (its next is the retry): not done, unverified",
          (st, core.maaend_unverified(raw)), (False, ["赠送干员礼物"]))

    # ---- The ledger's 「没证据」 reads the same MaaFW judgment, not the picture ------------
    print("\n[账本：四个任务有没有证据看终末地自己的记录，桌面截图不算]")
    abort_log = TT / "2026-10-08_MaaEnd-06-31-06.log"
    araw = cm.parse_maaend_log(abort_log)
    check("装备制造's only line, MaaEnd's scene-check note, is no evidence on its own (audit 11-08 B-07)",
          bool((araw.get("tasks_evidence") or {}).get("装备制造")), False)
    araw["tasks_shot"] = ["赠送干员礼物", "装备制造"]   # 103411 / 103416 in that bundle
    started = datetime(2026, 10, 8, 10, 32, 8, tzinfo=SERVER_TZ)

    def mark(raw, maaend_dir, **state):
        rec = RunRecord(run_id=raw.pop("_id", "2026-10-08/endfield/MaaEnd-06-31-06"), script="MaaEnd", user="endfield",
                        started=started, finished=started + timedelta(minutes=3), ok=True, failed_tasks=[],
                        raw=raw, log_path=abort_log)
        handle._mark_task_trails(NS(cfg=NS(maaend_dir=maaend_dir), **state), rec)
        return rec

    mark(araw, maaend("maafw-2026-10-08.log.gz"))
    check("booked: the gift did its job, the gear task did not",
          {t: v.get("ok") for t, v in (araw.get("tasks_trail") or {}).items()}, {"赠送干员礼物": True, "装备制造": False})
    check("the aborted gear task is unverified despite its picture and its log line", core.maaend_unverified(araw), ["装备制造"])
    pics_only = {"tasks_done": FOUR, "tasks_evidence": {}, "tasks_shot": FOUR, "tasks_trail": {}}
    check("booked with the trail rule and nothing in MaaFW: a picture alone backs nothing",
          core.maaend_unverified(pics_only), ["赠送干员礼物", "装备制造", "转交委托", "环境监测"])
    no_dir = mark({"_id": "x", "tasks_done": ["赠送干员礼物"]}, None, state=Ledger())
    check("no MaaEnd folder configured: the gift is booked as not found and immediately unverified",
          ({t: v.get("found") for t, v in no_dir.raw.get("tasks_trail").items()}, no_dir.raw.get("tasks_trail_miss"),
           core.maaend_unverified(no_dir.raw)), ({"赠送干员礼物": False}, 1, ["赠送干员礼物"]))

    print("\n[「没证据」的原因按项写：四个任务看终末地自己的记录，其余看日志里的回显]")
    judged = [{"script": "MaaEnd", "raw": {"tasks_trail": {"装备制造": {"found": True, "ok": False}}}},
              {"script": "MaaEnd", "raw": {"tasks_done": ["赠送干员礼物"]}}]

    def why(script, items):
        return handle._unverified_why(script, items, judged)

    check("only tasks judged by their log line: that, MaaEnd's own record not named",
          (why("MaaEnd", ["基建任务"]), why("MaaEnd", ["赠送干员礼物"])), ("日志里没有游戏回显", "日志里没有游戏回显"))
    check("only tasks judged from MaaEnd's own record: that", why("MaaEnd", ["装备制造"]), "终末地自己的记录里看不到做成或没东西可做")
    check("both: each part names its tasks", why("MaaEnd", ["装备制造", "基建任务"]),
          "装备制造 在终末地自己的记录里看不到做成或没东西可做，基建任务 的日志里没有游戏回显")
    check("other games unchanged", why("MAA", ["剿灭"]), "日志里没有「剿灭模式 x/y」这行进度")
    check("all in plain Chinese",
          texts.plain(" ".join(why("MaaEnd", x) for x in (["基建任务"], ["装备制造"], ["装备制造", "基建任务"]))), [])

    print("\n\n[audit 11-08 B-07: a task with no end event does not take the next task's first nodes]")
    _t = datetime(2026, 11, 8, 10, 0, 0)
    _ev = [(_t, "Tasker.Task.Starting", {"entry": "GiftOperatorMain", "task_id": 1}),
           (_t + timedelta(seconds=10), "Node.PipelineNode.Succeeded", {"task_id": 1, "node_id": 1, "name": "GiftOperatorEnter"}),
           (_t + timedelta(seconds=20), "Tasker.Task.Starting", {"entry": "GearAssemblyStart", "task_id": 2}),
           (_t + timedelta(seconds=21), "Node.PipelineNode.Succeeded", {"task_id": 2, "node_id": 2, "name": "GiftOperatorConfirmGift"})]
    _tr = cm.task_trail(_ev, "GiftOperatorMain", _t, _t + timedelta(seconds=19))
    check("no end event: its own node is kept", _tr["nodes"].get("GiftOperatorEnter"), 1)
    check("the next task's node 2 s after its start is not borrowed", _tr["nodes"].get("GiftOperatorConfirmGift"), None)
    _ev2 = _ev[:2] + [(_t + timedelta(seconds=15), "Node.PipelineNode.Succeeded",
                       {"task_id": 559, "node_id": 3, "name": "EnvironmentMonitoringTakePhoto"})] + _ev[2:]
    check("a sub-task's node before the next start still counts (sub-tasks post no Starting)",
          cm.task_trail(_ev2, "GiftOperatorMain", _t, _t + timedelta(seconds=19))["nodes"].get("EnvironmentMonitoringTakePhoto"), 1)


def _part_mc28_one_alarm():
    """A held MaaEnd abort and its retry reach the group once each: same day twice, replays, restarts."""
    _quiet(ARK_STATE_DIR="state", ARK_HISTORY_DIR="history", ARK_AUTOMAS_DIR="nowhere", ARK_LOG_FILE="relay.log")
    from ark_relay.core import texts
    from ark_relay.core.config import SERVER_TZ, Config, RunRecord
    from ark_relay.features import collector_maaend, handle, makeup

    TT = FIX / "maaend-task-trail"
    handle._ship_evidence = lambda eng, rec: "https://cos.example/endfield.zip"
    handle._hand_started = lambda eng, rec: ""
    handle._weekly_gates = lambda eng, rec: None

    ABORT = ("2026-10-08_MaaEnd-06-31-06.log", datetime(2026, 10, 8, 10, 32, 8, tzinfo=SERVER_TZ), 2.2)
    RETRY = ("2026-10-08_MaaEnd-06-34-21.log", datetime(2026, 10, 8, 10, 35, 24, tzinfo=SERVER_TZ), 38)
    CRAFTED = ("2026-10-08_MaaEnd-05-29-15.log", datetime(2026, 10, 8, 9, 30, 13, tzinfo=SERVER_TZ), 60)
    REASON = "· 装备制造：终末地自己检查画面没过，把后面的任务全停了，这一项没做成"
    HEALED, UNV1, UNV2 = (texts.self_healed("MaaEnd"), texts.unverified_alarm("终末地", "早班", 1),
                          texts.unverified_alarm("终末地", "早班", 2))
    EVENING = ("2026-10-08/endfield/MaaEnd-14-31-06", "2026-10-08/endfield/MaaEnd-14-34-21")

    def engine(state=None):
        """(Engine, Notes, state folder): a fresh Engine on `state` (a new folder when None)."""
        cfg = Config()
        if state is None:
            state = tmpdir() / "state"
            state.mkdir()
        cfg.state_dir = state
        cfg.maaend_dir = str(_end_dir(gzip.decompress((TT / "maafw-2026-10-08.log.gz").read_bytes())))
        notes = _Notes()
        return _engine(cfg, notes, _verify_outcome=lambda r: None), notes, state

    def book(e, run, ok, rid=None, later_h=0):
        name, started, mins = run
        started += timedelta(hours=later_h)
        log = TT / name
        rec = RunRecord(run_id=rid or f"2026-10-08/endfield/{name[11:-4]}", script="MaaEnd", user="endfield",
                        started=started, finished=started + timedelta(minutes=mins), ok=ok,
                        failed_tasks=[] if ok else list(FAILED_0631),
                        raw=collector_maaend.parse_maaend_log(log), log_path=log)
        handle._handle(e, rec)
        return rec

    def group(*notes):
        return [(t, b) for n in notes for t, b, alert in n.sent if alert]

    def show(*notes):
        for t, b in group(*notes):
            print(f"    group: {t} | {b[:120]!r}")

    print("[real shape: 06-31-06 ok=False with 13 failed tasks, held; its retry 06-34-21 ok=True]")
    e, notes, state = engine()
    book(e, ABORT, ok=False)
    check("nothing reaches the group while the abort waits for its retry", group(notes), [])
    book(e, RETRY, ok=True)
    handle._flush_pending(e)
    show(notes)
    check("two group messages: retry-healed for abort + unverified alarm for retry", [t for t, _ in group(notes)], [HEALED, UNV2])
    unv_body = next((b for t, b in group(notes) if t == UNV2), "")
    check("…carrying MaaEnd's own verdict and reason for 装备制造", (REASON in unv_body, "账号编号显示不全" in unv_body), (True, True))

    print("\n[real shape twice the same day: abort + retry in the morning, abort + retry in the evening]")
    e, notes, state = engine()
    book(e, ABORT, ok=False)
    book(e, RETRY, ok=True)
    handle._flush_pending(e)
    n_morning = len(group(notes))
    book(e, ABORT, ok=False, rid=EVENING[0], later_h=8)
    book(e, RETRY, ok=True, rid=EVENING[1], later_h=8)
    handle._flush_pending(e)
    show(notes)
    check("the morning abort+retry: two messages (retry-healed + unverified)", n_morning, 2)
    check("the evening abort+retry reaches the group too: four messages in all", len(group(notes)), 4)
    check("…the evening unverified alarm names 装备制造 and MaaEnd's reason",
          [("装备制造" in b, "账号编号显示不全" in b) for t, b in group(notes)[n_morning:] if t != HEALED], [(True, True)])

    print("\n[ok=True abort twice the same day: the 「没证据」 alarm for the same items goes out once]")
    e, notes, state = engine()
    book(e, ABORT, ok=True)
    book(e, ABORT, ok=True, rid=EVENING[0], later_h=8)
    show(notes)
    got = group(notes)
    check("two group messages for two aborts", len(got), 2)
    check("…the first the 「没证据」 alarm with the reason",
          (got[0][0] if got else "", REASON in (got[0][1] if got else "")), (UNV1, True))
    check("…the second its own 「没证据」 alarm too (D210, audit 11-08 C-01)", REASON in (got[1][1] if len(got) > 1 else ""), True)

    print("\n[the same ok=True record replayed (its handling broke off): still the one alarm it sent]")
    e, notes, state = engine()
    book(e, ABORT, ok=True)
    book(e, ABORT, ok=True)
    show(notes)
    check("one group message, the 「没证据」 alarm", [t for t, _ in group(notes)], [UNV1])

    print("\n[a relay restart between the abort and its retry]")
    e, notes, state = engine()
    book(e, ABORT, ok=False)
    e2, notes2, _ = engine(state)
    check("the abort is still held after the restart", [r.run_id for r in e2._pending.values()], ["2026-10-08/endfield/MaaEnd-06-31-06"])
    book(e2, RETRY, ok=True)
    handle._flush_pending(e2)
    show(notes, notes2)
    check("retry-healed + unverified alarm with the reason", [(t, REASON in b) for t, b in group(notes, notes2)],
          [(HEALED, False), (UNV2, True)])

    print("\n[a run of the same day that crafted is booked after the held abort: the failure still reaches the group]")
    e, notes, state = engine()
    book(e, ABORT, ok=False)
    book(e, CRAFTED, ok=True, rid="2026-10-08/endfield/MaaEnd-07-29-15")
    handle._flush_pending(e)
    show(notes)
    check("11-28 铁律：即使同天另一趟已做成，这一趟的真实失败仍推群（原故障仍需排查）",
          [(t, "原故障仍需排查" in b) for t, b in group(notes)], [(HEALED, True)])

    print("\n[the held abort's retries never get through: its alarm goes out]")   # last: its stubs stay
    e, notes, state = engine()
    handle.after_makeup = lambda eng, rec, now=None: (handle.UNRESOLVED, "补跑也没成")
    makeup.refuse_rejected = lambda eng, rec: None
    book(e, ABORT, ok=False)
    check("waiting, nothing sent", group(notes), [])
    handle._flush_pending(e)
    show(notes)
    check("one message: the failure alarm", len(group(notes)), 1)


def _part_maaend_checks():  # noqa: C901
    """outcome.maaend_checks: the app log is read with the run log, a clean end that did no work is not green,
    and 自动采集 walking only routes 1-3 is work done."""
    from ark_relay.core import texts
    from ark_relay.features import handle, outcome
    from ark_relay.features import outcome as _oc
    from ark_relay.features.outcome import maaend_checks, summarize

    HISTORY = "\n".join(f"[2026-08-29 09:3{i}:00.000] 任务开始: 任务{i}\n"
                        f"[2026-08-29 09:3{i}:30.000] 任务完成: 任务{i}" for i in range(3))
    APP = "2026-08-29 09:54:38 INFO  [App] 自动执行任务完成，关闭自身\n"
    SHOTS = [f"2026.08.29-09.39.5{i}___ScenePrivateMapZoomOut.png" for i in range(3)]

    def failed(checks):
        return [c.label for c in checks if not c.ok]

    def bad(checks):
        return {c.label: c.detail for c in checks if not c.ok}

    print("=== 只看 history 日志（早班那次的错误做法）===")
    check("会误判成没跑完", "MaaEnd 跑完" in failed(maaend_checks(HISTORY, SHOTS)), True)
    print("\n=== 连 app 日志一起看（修好之后）===")
    got2 = maaend_checks(HISTORY + "\n" + APP, SHOTS)
    check("不再误判没跑完", "MaaEnd 跑完" in failed(got2), False)
    check("已重试恢复的未归类出错截图不算故障", failed(got2), [])
    check("且截图仍如实列出", any("出错截图" in c.label for c in got2), True)
    print("\n=== 万能跳转失败：跑完了也照样算故障 ===")
    got3 = maaend_checks(HISTORY + "\n" + APP, ["2026.08.27-09.44.59_SceneAnyEnterWorld.png"])
    check("SceneAnyEnterWorld 一律算故障", "界面没卡住" in failed(got3), True)
    check("告警里带截图名", "SceneAnyEnterWorld" in (summarize(got3, "MaaEnd") or ""), True)
    print("\n=== a task started and never ended: AUTO-MAS reports it (hand-over grey item 3) ===")
    check("the relay no longer adds its own dangling-task check",
          [c.label for c in maaend_checks("[x] 任务开始: 基质刷取\n" + APP, []) if "收了尾" in c.label], [])
    print("\n=== _maaend_app_log 真的能读到那句 ===")
    td = _end_dir("框架日志，不该被读进来\n")
    (td / "debug" / "2026-08-29-7.log").write_text(APP, encoding="utf-8")
    txt = handle._maaend_app_log(td, datetime.now() - timedelta(hours=1))
    check("读到了收尾标记", "自动执行任务完成" in txt, True)
    check("没把框架日志混进来", "框架日志" in txt, False)

    F10 = FIX / "maaend-2026-09-10"
    app = (F10 / "app-2026-09-10-4.log").read_text(encoding="utf-8")
    print("\n[10:08 那趟：自动采集 38 秒报完成，一条路线没走]")
    got = maaend_checks((F10 / "MaaEnd-06-08-39.log").read_text(encoding="utf-8") + "\n" + app, [])
    b = bad(got)
    check("自动采集 被判为没干成", "自动采集 真的走了路线" in b)
    check("说清是几秒就报完成", "38 秒" in b.get("自动采集 真的走了路线", ""))
    check("新版本丢掉旧设置 被判为故障", "自动采集的设置" in b and "其他的设置" in b)
    check("说清丢了多少项（2 + 34 = 36）", "2 个路线选项" in b.get("自动采集的设置", "") and "34 个选项" in b.get("其他的设置", ""))
    check("点名 AutoCollectRoutes", "AutoCollectRoutes" in b.get("自动采集的设置", ""))
    check("「跑完」那一项仍然通过", "MaaEnd 跑完" not in b)
    msg = summarize(got, "MaaEnd")
    check("会给出人话告警", msg is not None and "没干成" in msg)
    check("没干成只数真没干的那一项", msg.splitlines()[0], "MaaEnd 这一轮有 1 项没干成，但它自己没报错：")
    check("设置被重置另起一段，不算没干成", "另外这一轮没按你的设置跑（新版本把设置重置成了默认值）：" in msg)
    check("同时有没干成时不算「只是设置」", _oc.settings_only(_oc.verdict(got, "MaaEnd")), False)
    check("没干成的事只列自动采集（按 key，不抠中文）", _oc.undone_items(_oc.verdict(got, "MaaEnd")), ["自动采集"])

    print("\n[09:39 那趟：日常全做了、基质刷了三次——不能误伤]")
    got2 = maaend_checks((F10 / "MaaEnd-05-38-38.log").read_text(encoding="utf-8")
                         + "\n2026-09-10 10:08:00 INFO [App] 自动执行任务完成，关闭自身\n", [])
    b2 = bad(got2)
    check("基质刷取 算干成", "基质刷取 真的刷了" not in b2)
    check("没有自动采集就不检查它", not any(k.startswith("自动采集") for k in b2))
    check("没有丢设置的行就不报", not any(k.endswith("的设置") for k in b2))
    check("整趟不报警", summarize(got2, "MaaEnd"), None)

    print("\n[协议空间：开了没进去也要报]")
    fake = ("[2026-09-10 09:00:00.000] 任务开始: ⚔️协议空间\n[2026-09-10 09:00:20.000] 任务完成: ⚔️协议空间\n"
            "2026-09-10 09:00:21 INFO [App] 自动执行任务完成，关闭自身\n")
    check("协议空间没进去被判为没干成", "协议空间 真的进了" in bad(maaend_checks(fake, [])))
    fake_ok = fake.replace("任务完成: ⚔️协议空间", "进入协议空间成功\n[2026-09-10 09:05:00.000] 任务完成: ⚔️协议空间")
    check("进了就通过", "协议空间 真的进了" not in bad(maaend_checks(fake_ok, [])))

    print("[排班说今天不采，秒完成是对的，不能当假绿]")
    skipped = ("[2026-09-11 10:01:51.385] 任务开始: 🧺自动采集\n"
               "[2026-09-11 10:01:51.482] 现在游戏时间是周五，根据执行周期跳过任务\n"
               "[2026-09-11 10:01:51.566] 任务完成: 🧺自动采集\n")
    check("按周期跳过不报「没走路线」", "自动采集 真的走了路线" not in bad(maaend_checks(skipped, [])))
    msg_skip = summarize(maaend_checks(skipped + fake, []), "MaaEnd") or ""
    check("跳过的单独一行「按周期今天不跑」", "按周期今天不跑：自动采集" in msg_skip.splitlines())
    check("跳过的不列进「干成的」", not any(ln.startswith("干成的") and "自动采集" in ln for ln in msg_skip.splitlines()))

    print("\n[2026-10-10 早班：新版把 6 项囤货清单改成开关，旧值被重置为默认——也算丢了旧设置]")
    app1010 = (FIX / "maaend-2026-10-10" / "app-2026-10-10-3.log").read_text(encoding="utf-8")
    b3 = bad(maaend_checks(app1010, [], own_log=True))
    check("类型变了被重置 被判为故障", "自动囤货的设置" in b3)
    check("说清是 6 个购买选项、没按设置买", "6 个购买选项被 MaaEnd 新版本重置成默认值，今天没按你的设置买" in b3.get("自动囤货的设置", ""))
    check("点名囤货那几项", "AutoStockBuyCulturalGoodsValleyIV" in b3.get("自动囤货的设置", ""))
    hist1010 = (fx_dir(HERE, "replay") / "2026-10-10" / "endfield" / "MaaEnd-05-13-19.log").read_text(encoding="utf-8")
    msg3 = summarize(maaend_checks(hist1010 + "\n" + app1010, [], own_log=True), "MaaEnd") or ""
    check("只有设置被重置：不说「没干成」", "没干成" not in msg3)
    check("只有设置被重置：开头说没按你的设置跑", msg3.splitlines()[0], "MaaEnd 这一轮没按你的设置跑（新版本把设置重置成了默认值）：")
    v3 = _oc.verdict(maaend_checks(hist1010 + "\n" + app1010, [], own_log=True), "MaaEnd")
    check("推送认得这是「只是设置」", (_oc.settings_only(v3), _oc.text(v3) == msg3), (True, True))
    check("同一项出现几次只算一次", "6 个" in bad(maaend_checks("\n".join([app1010] * 3), [], own_log=True)).get("自动囤货的设置", ""))
    check("别的 WARN（隐藏主窗口失败）不算丢设置", not any(k.endswith("的设置") for k in bad(maaend_checks(
        "2026-10-10 09:14:22 WARN  [App] 自启动时隐藏主窗口失败: Command plugin:window|hide not allowed by ACL\n", []))))

    print("\n[自动采集 只走了线路1-3：算走了路线，不是假绿]")
    text = (FIX / "maaend-collect-xianlu-1012.log").read_text(encoding="utf-8")
    got = {c.label: c.ok for c in outcome.maaend_checks(text, []) if "自动采集" in c.label}
    check("线路1-3 count as walked routes", got.get("自动采集 真的走了路线") is True, True)


def _part_maaend_dir_resolve():
    """MaaEnd 路径必须自己解析出来，解析不出来必须喊。"""
    from ark_relay.core.config import Config

    def automas(tmp, path_value):
        """造一个最小的 AUTO-MAS 配置目录，只够 plan.script_dir 认出 MaaEnd。"""
        (tmp / "config").mkdir(parents=True, exist_ok=True)
        (tmp / "config" / "scripts.yaml").write_text(
            "order:\n  - uid: u1\n    type: MaaEndConfig\ndata:\n  u1:\n    Info:\n      Name: 终末地\n"
            f"      Path: {json.dumps(path_value)}\n", encoding="utf-8")
        return tmp

    print("=== maaend_dir 解析 ===")
    tmp = tmpdir()
    want = tmp / "maaend"
    (want / "debug").mkdir(parents=True)
    automas(tmp, str(want))
    c = Config(automas_dir=tmp, maaend_dir=None)
    check("环境变量没设时能从 AUTO-MAS 解析出来", c.maaend_dir is not None and Path(c.maaend_dir) == want, True)
    check("显式配置优先，不被解析覆盖", Path(Config(automas_dir=tmp, maaend_dir=tmp / "elsewhere").maaend_dir), tmp / "elsewhere")
    check("没有 automas_dir 时保持 None 且不抛异常", Config(automas_dir=None, maaend_dir=None).maaend_dir, None)
    check("AUTO-MAS 里查不到就是 None，不许编路径", Config(automas_dir=automas(tmpdir(), ""), maaend_dir=None).maaend_dir, None)

    print("\n=== 解析不出来时必须喊，不许静默 return ===")
    from ark_relay.core import engine as E
    from ark_relay.features import handle as H

    seen = Grab2()
    H.log.addHandler(seen)
    E.Engine._archive_maaend_evidence(types.SimpleNamespace(cfg=Config(automas_dir=None, maaend_dir=None)),
                                      types.SimpleNamespace(run_id="r/1", script="MaaEnd"))
    check("maaend_dir 缺失时打了 ERROR", any(lv >= logging.ERROR for lv, _ in seen.recs), True)
    check("ERROR 里点名 maaend_dir", any("maaend_dir" in m for _, m in seen.recs), True)


def _part_maaend_logged_out_and_agreement():  # noqa: C901
    """A MaaEnd task that failed because the account was logged in elsewhere names that as its cause;
    #187: the game opened on the one-time 「协议更新」 dialog, and the failed tasks name that."""
    from ark_relay.core import texts
    from ark_relay.core.ledger import _with_causes
    from ark_relay.features import collector_maaend as C

    HISTORY = (FIX / "maaend-2026-11-05" / "history-MaaEnd-07-24-54-gathering.log").read_text(encoding="utf-8")
    OLD = (FIX / "maaend-2026-11-05" / "maafw-logged-out-ocr.log").read_text(encoding="utf-8")

    def cause(out, task="自动采集"):
        return (out.get("maaend_fail_causes") or {}).get(task)

    print("[11-05 原样：11:43:57 弹「登录认证已失效」，11:54:57 自动采集失败]")
    out = _parse_run(HISTORY, OLD)
    check("记下弹框的时刻", out.get("maaend_logged_out_at"), "11:43:57")
    check("自动采集的原因是被挤下线", cause(out), C.LOGGED_OUT)
    check("报警「卡在」那一段带上原因", _with_causes(out.get("tasks_failed") or [], out.get("maaend_fail_causes")),
          ["自动采集（" + C.LOGGED_OUT + "）"])

    print("\n[框架日志里没有那句话、或者没有框架日志：不写原因]")
    out = _parse_run(HISTORY, OLD.replace(C.LOGGED_OUT_TEXT, "资源完整性"))
    check("没有那句话：不记时刻", "maaend_logged_out_at" in out, False)
    check("没有那句话：不写原因", cause(out), None)
    check("没有框架日志：不写原因", cause(_parse_run(HISTORY, None)), None)

    print("\n[弹框之前就失败的任务：不算被挤下线]")
    early = "\n".join(line for line in HISTORY.splitlines() if line < "[2026-11-05 11:43:5")
    check("弹框前失败：不写原因", cause(_parse_run(early + "\n[2026-11-05 11:43:00.000] 任务失败: 🧺自动采集\n", OLD)), None)

    print("\n[2026-11-28 (#209/#212)：param_.expected 里的待识别词表不算真正弹框]")
    out = _parse_run(HISTORY, '[2026-11-05 11:43:57.149][DBG][Px11764][Tx47189][OCRer.cpp][L87] OCR '
                              '[all_results_=[{"box":[368,381,50,28],"score":0.96,"text":"Lv.60"}]] '
                              '[filtered_results_=[]] [best_result_=null] [cost=119ms] [param_.model=] '
                              '[param_.only_rec=false] [param_.expected=["自动登出","登录认证已失效","请您仔细阅读并同意以下协议"]]\n')
    check("param_.expected 不记登录失效时刻", "maaend_logged_out_at" in out, False)
    check("param_.expected 不记协议更新时刻", "maaend_agreement_at" in out, False)
    check("param_.expected 不误判失败原因", cause(out), None)

    H20 = (FIX / "maaend-2026-11-20" / "history-MaaEnd-05-32-21.log").read_text(encoding="utf-8")
    FW = (FIX / "maaend-2026-11-20" / "maafw-agreement-ocr.log").read_text(encoding="utf-8")
    print("\n[11-20 原样（证据包里的框架日志从 10:46:38 起）：10:46:39 读到「请您仔细阅读并同意以下协议」]")
    out = _parse_run(H20, FW)
    causes = out.get("maaend_fail_causes") or {}
    check("记下第一次读到的时刻", out.get("maaend_agreement_at"), "10:46:39")
    check("只标读到它的那个任务（基质刷取 10:46:38 开始）", causes, {"基质刷取": C.AGREEMENT})
    check("那之前失败的不硬套（框架日志里看不到那时候）", "赠送干员礼物" in causes, False)
    check("报警「卡在」那一段", _with_causes(["基质刷取", "日常奖励领取"], causes), ["基质刷取（" + C.AGREEMENT + "）", "日常奖励领取"])
    check("说法是平白中文", texts.plain(C.AGREEMENT), [])

    # As the machine's rotated logs have it: MaaFW's OCR read the dialog once at every task's
    # start, 1-2 s in (09:34:28, 09:40:03, 09:45:35 …).
    def read_at(stamp):
        return FW.replace("[2026-11-20 10:46:39.237]", f"[{stamp}]")
    starts = [datetime.strptime(ln[1:24], "%Y-%m-%d %H:%M:%S.%f") for ln in H20.splitlines() if "任务开始" in ln]
    every_task = "".join(read_at(f"{t + timedelta(seconds=1.5):%Y-%m-%d %H:%M:%S.%f}"[:23]) for t in starts)

    print("\n[游戏机上的整份框架日志：每个任务开头都读到这句 → 15 个失败的全带上]")
    causes = _parse_run(H20, every_task).get("maaend_fail_causes") or {}
    check("15 个失败的都是这个原因", (len(causes), set(causes.values())), (15, {C.AGREEMENT}))
    check("自动采集是周五按周期跳过、完成的，不算", "自动采集" in causes, False)

    print("\n[只在第一个任务里读到（之后有人点了同意）：后面的失败是它们自己的事，不标]")
    out = _parse_run(H20, read_at("2026-11-20 09:34:28.920"))
    check("只有赠送干员礼物带原因", out.get("maaend_fail_causes"), {"赠送干员礼物": C.AGREEMENT})
    check("时刻照记", out.get("maaend_agreement_at"), "09:34:28")

    print("\n[11-20 游戏机上真实的样子：09:34-10:46 在压缩过的轮转文件里，maafw.log 从 10:46:38 起]")

    def rotated(d, stamp, text, suffix=".log.gz"):
        f = d / "debug" / f"maafw.bak.{stamp}{suffix}"
        f.write_bytes(gzip.compress(text.encode("utf-8")) if suffix.endswith(".gz") else text.encode("utf-8"))
        return f

    def reads(lo, hi=None):
        return "".join(ln + "\n" for ln in every_task.splitlines() if lo <= ln[1:17] and (hi is None or ln[1:17] < hi))

    d = _end_dir(FW.replace(C.AGREEMENT_TEXT, "本次更新"))
    rotated(d, "2026.11.20-09.40.02.867", reads("", "2026-11-20 09:40"))
    rotated(d, "2026.11.20-10.13.19.711", reads("2026-11-20 09:40", "2026-11-20 10:13"))
    rotated(d, "2026.11.20-10.46.38.827", reads("2026-11-20 10:13"))
    old = rotated(d, "2026.11.19-10.09.48.424", FW.replace("[2026-11-20 10:46:39.237]", "[2026-11-19 10:00:00.000]"))
    rotated(d, "2026.11.20-11.30.00.000", "[2026-11-20 11:00:00.000][DBG] after\n")
    rotated(d, "2026.11.20-12.00.00.000", "[2026-11-20 11:40:00.000][DBG] later\n")
    (d / "debug" / "maafw.bak.2026.11.20-10.13.19.711.log.gz.2026.11.21-00.00.00.000.tmp").write_bytes(b"\x1f\x8b broken")
    (d / "debug" / "maafw.bak.2026.11.20-10.40.00.000.log.gz").write_bytes(b"\x1f\x8b not really gzip")
    (d / "debug" / "maafw.log").write_text(FW, encoding="utf-8")
    (d / "run.log").write_text(H20, encoding="utf-8")
    out = C.parse_maaend_log(d / "run.log", d)
    causes = out.get("maaend_fail_causes") or {}
    check("09:34 读到（压缩文件里；这里造的是每个任务开始后 1.5 秒）", out.get("maaend_agreement_at"), "09:34:29")
    check("15 个失败的都是这个原因", (len(causes), set(causes.values())), (15, {C.AGREEMENT}))
    run20 = (datetime(2026, 11, 20, 9, 34, 22), datetime(2026, 11, 20, 10, 57, 46))
    check("只读盖到这一趟的：前一天的不读、写到一半的 .tmp 不读、过了这一趟的只读紧接着的那一个",
          [f.name for f in C._fw_files(d, *run20)],
          ["maafw.bak.2026.11.20-09.40.02.867.log.gz", "maafw.bak.2026.11.20-10.13.19.711.log.gz",
           "maafw.bak.2026.11.20-10.40.00.000.log.gz", "maafw.bak.2026.11.20-10.46.38.827.log.gz",
           "maafw.bak.2026.11.20-11.30.00.000.log.gz", "maafw.log"])
    check("坏的压缩文件跳过，不出错", len(C.maafw_grep(d, *run20, (C.AGREEMENT_TEXT,))) > 0, True)
    check("不给时间段：跟以前一样只列不压缩的", [f.name for f in C._fw_files(d)], ["maafw.log"])
    rotated(d, "2026.11.20-09.40.02.867", FW.replace("[2026-11-20 10:46:39.237]", "[2026-11-20 09:34:28.920]"), ".log")
    check("同一次轮转既有 .log 又有 .log.gz（11-15 那样）：只读一份",
          sum("09.40.02.867" in f.name for f in C._fw_files(d, *run20)), 1)
    old.unlink()

    print("\n[没有这句、或者没有框架日志：不写原因，跟以前一样]")
    out = _parse_run(H20, FW.replace(C.AGREEMENT_TEXT, "资源完整性"))
    check("没有那句话：不记时刻、不写原因", ("maaend_agreement_at" in out, out.get("maaend_fail_causes")), (False, None))
    check("没有框架日志：不写原因", _parse_run(H20, None).get("maaend_fail_causes"), None)

    print("\n[两个框都有：被挤下线的说法排在协议窗口前面]")
    causes = _parse_run(H20, every_task + OLD.replace("2026-11-05 11:43:57", "2026-11-20 10:30:00")).get("maaend_fail_causes") or {}
    check("10:30 之前失败的：协议窗口", causes.get("据点交易"), C.AGREEMENT)
    check("10:30 之后失败的：被挤下线", causes.get("基质刷取"), C.LOGGED_OUT)

    print("\n[边界回归：损坏 deflate 体、cpp-algo 独立轮转、毫秒级任务切分、首行 slack、点同意后不再记时刻]")
    d_edge = _end_dir()
    (d_edge / "debug" / "cpp-algo" / "debug").mkdir(parents=True)
    # M2: valid gzip header + corrupted deflate payload (raises zlib.error, not BadGzipFile)
    good_gz = bytearray(gzip.compress(b"[2026-11-20 09:34:28.920] hello world\n" * 20))
    good_gz[14:18] = b"\xff\xff\xff\xff"
    (d_edge / "debug" / "maafw.bak.2026.11.20-09.45.00.000.log.gz").write_bytes(bytes(good_gz))
    # M3: cpp-algo earlier rotation must not break main debug/ scan; invalid date must not raise
    (d_edge / "debug" / "maafw.bak.2026.11.20-10.30.00.000.log.gz").write_bytes(
        gzip.compress(read_at("2026-11-20 09:34:28.920").encode("utf-8")))
    (d_edge / "debug" / "cpp-algo" / "debug" / "maafw.bak.2026.11.20-10.05.00.000.log.gz").write_bytes(
        gzip.compress(b"[2026-11-20 09:35:00.000] cpp-algo line\n"))
    (d_edge / "debug" / "maafw.bak.2026.99.99-99.99.99.000.log.gz").write_bytes(b"bad date")
    sel = C._fw_files(d_edge, datetime(2026, 11, 20, 9, 30), datetime(2026, 11, 20, 10, 0))
    check("cpp-algo 不截断主 debug/ 且包含 cpp-algo .log.gz，非法日期跳过",
          (any(f.parent == d_edge / "debug" and "10.30.00" in f.name for f in sel),
           any("cpp-algo" in str(f) and f.suffix == ".gz" for f in sel)), (True, True))
    check("损坏 deflate 体（zlib.error）跳过不崩，正常文件仍读出",
          any(C.AGREEMENT_TEXT in x for x in C._fw_lines(sel, datetime(2026, 11, 20, 9, 30), datetime(2026, 11, 20, 10, 0))), True)
    # N2: maafw_text reads rotated .log.gz (真实结构化 OCR 命中，拒绝 param_.expected 裸子串)
    (d_edge / "debug" / "maafw.bak.2026.11.20-10.30.00.000.log.gz").write_bytes(gzip.compress(
        '[2026-11-20 09:36:00.000][DBG][Px1][Tx1][OCRer.cpp] [all_results_=[{"text":"因仓储空间已满，部分物品未能完全领取"}]] [param_.expected=[]]\n'
        .encode("utf-8")))
    check("maafw_text 也能从 .log.gz 读到仓储空间已满", "仓储空间已满" in C.maafw_text(d_edge), True)

    # M5: adjacent task boundary (0.15s apart), millisecond precision, first-line slack, and no false stamp
    def h(*rows):
        return "".join(f"[2026-11-20 {t}] {x}\n" for t, x in rows)

    h_adj = h(("09:34:27.524", "任务开始: 💝赠送干员礼物"), ("09:40:02.875", "任务失败: 💝赠送干员礼物"),
              ("09:40:03.020", "任务开始: 🔧装备制造"), ("09:42:00.000", "任务失败: 🔧装备制造"))
    h_ms = h(("10:41:05.000", "任务开始: ♻️基质分解回收"), ("10:46:38.835", "任务失败: ♻️基质分解回收"),
             ("10:46:38.927", "任务开始: 🎱基质刷取"), ("10:52:11.606", "任务失败: 🎱基质刷取"))
    h_done = h(("09:34:27.524", "任务开始: 💝赠送干员礼物"), ("09:35:00.000", "任务完成: 💝赠送干员礼物"),
               ("09:35:01.000", "任务开始: 🔧装备制造"), ("09:40:00.000", "任务失败: 🔧装备制造"))
    # R2-M2: LOGGED_OUT appearing after all failures (no task failed after it) must NOT set maaend_logged_out_at
    # (whether such a run gets a make-up no longer turns on it: a logout never cancels one).
    h_late_out = h(("09:34:00.000", "任务开始: 🎱基质刷取"), ("09:38:00.000", "任务失败: 🎱基质刷取"),
                   ("09:39:00.000", "任务开始: 🏅日常奖励领取"), ("09:40:00.000", "任务完成: 🏅日常奖励领取"),
                   ("09:42:05.000", "任务完成: ❌关闭游戏（PC）"))
    for label, history, fw, key, want in (
            ("相邻任务 0.15s 切分：任务 1 末尾弹窗不串台给任务 2", h_adj, read_at("2026-11-20 09:40:01.000"),
             None, {"赠送干员礼物": C.AGREEMENT}),
            ("毫秒精度：同秒后半段的弹窗不反标给已结束的上一任务", h_ms, read_at("2026-11-20 10:46:38.990"),
             None, {"基质刷取": C.AGREEMENT}),
            ("首行前 0.7s 读到弹窗：t0 向前扩 slack 不漏标", h_adj, read_at("2026-11-20 09:34:26.800"),
             "maaend_agreement_at", ("09:34:26", {"赠送干员礼物": C.AGREEMENT})),
            ("任务 1 读弹窗后成功、任务 2 无关失败：不标原因也不写 maaend_agreement_at", h_done,
             read_at("2026-11-20 09:34:28.920"), "maaend_agreement_at", (False, None)),
            ("关游戏前才弹登录失效（其后无失败任务）：不写 maaend_logged_out_at", h_late_out,
             OLD.replace("2026-11-05 11:43:57", "2026-11-20 09:42:00"), "maaend_logged_out_at", (False, None))):
        out = _parse_run(history, fw)
        got = out.get("maaend_fail_causes")
        if key is not None:
            got = ((key in out) if want[0] is False else out.get(key), got)
        check(label, got, want)
    # R2-N2: maafw_parser.bak_time parses unpadded milliseconds like shot_time (.93 = 93 ms, not 930 ms)
    from ark_relay.core import maafw_parser  # noqa: PLC0415
    check("_bak_time 不补零毫秒（.93 = 93 ms）", maafw_parser.bak_time("maafw.bak.2026.11.20-09.40.02.93.log.gz"),
          datetime(2026, 11, 20, 9, 40, 2, 93000))


def _part_maaend_recovered():  # noqa: C901
    """MaaEnd hung and the relay ends it: which of the two log lines is "recovered"."""
    _quiet(ARK_STATE_DIR="state")
    from ark_relay.features import errwatch, handle, maaend_watchdog
    from ark_relay.core import statestore as techlog, texts
    from ark_relay.core.config import SERVER_TZ, RunRecord

    from _fakes import Refuses

    ark = logging.getLogger(errwatch.ARK)
    LINES = _LogGrab()                         # every ark.* record, so the test can read `ark_recovered`
    ark.addHandler(LINES)
    ark.setLevel(logging.DEBUG)

    def said(*parts):
        return [r for r in LINES.records if all(p in r.getMessage() for p in parts)]

    def levels_of(*parts):
        rows = said(*parts)
        assert rows, f"no log record matching {parts}"
        return [r.levelno for r in rows]

    def watch():
        sd = tmpdir() / "state"                          # its own tech/ next to it (techlog.tech_dir)
        h = errwatch.ErrorKindAlert(Refuses(), state_dir=sd, known={}, retry=(3600.0,), fallback_after=1e9)
        ark.addHandler(h)
        LINES.records.clear()
        return h, sd

    def unwatch(h):
        ark.removeHandler(h)
        h.close()

    RUNNING = {"tasks": [{"task": {"scripts": {"order": [{"uid": "s0"}], "data": {"s0": {"info": {"name": "MaaEnd", "status": "运行"}}}}}}]}
    PROCS = [("MaaEnd.exe", 11224), ("Endfield.exe", 18800)]   # no plugins: the kill loop stays quiet
    HUNG_MXU = ["2026-10-01 16:58:19 DEBUG [App] 收到 state-changed，已刷新运行时状态, kind: task-progress",
                "2026-10-01 16:58:22 DEBUG [App] 收到 state-changed，已刷新运行时状态, kind: tasks-completed"]

    class Dog:
        """One watchdog with everything outside replaced."""
        def __init__(self, mxu_lines):
            self.debug = tmpdir() / "debug"
            self.debug.mkdir()
            self.stderr = self.debug / "go-service.stderr.log"
            self.stderr.write_text("", encoding="utf-8")
            (self.debug / "2026-10-01-6.log").write_text("\n".join(mxu_lines) + "\n", encoding="utf-8")
            self.t, self.wall = 1000.0, datetime(2026, 10, 1, 16, 58, 22)
            self.notes, self.killed = _Notes(), []
            self.dog = maaend_watchdog.Watchdog(
                self.notes, self.debug, clock=lambda: self.t, snapshot=lambda: RUNNING,
                processes=lambda: list(PROCS), kill=self._kill, plugin_paths=lambda: {}, active=True)
            self.dog.tick(1, 1, "")                          # first sight of this MaaEnd

        def _kill(self, pid, image):
            self.killed.append((pid, image))
            return True, ""

        def at(self, hh, mm, ss):
            new = datetime(2026, 10, 1, hh, mm, ss)
            self.t += (new - self.wall).total_seconds()
            self.wall = new
            return self.dog.tick(1, 1, "")

    print("[finished, did not exit -> left to AUTO-MAS (v5.7.0-beta.2): no kill, no send, no WARNING]")
    h, sd = watch()
    d = Dog(HUNG_MXU)
    for hh, mm, ss in ((16, 58, 53), (16, 59, 24), (17, 0, 0)):     # well past the old 30 s
        check(f"{hh}:{mm:02d}:{ss:02d}: nothing done", d.at(hh, mm, ss), None)
    check("never killed", d.killed, [])
    check("nothing sent", d.notes.sent, [])
    check("no 「卡死」 line", said("MaaEnd 卡死"), [])
    check("nothing queued for the group", h.pending(), [])
    unwatch(h)

    print("\n[crash -> the ⚠️ is the one push; the 「卡死」 WARNING repeats it and is not queued (2026-10-11)]")
    h, sd = watch()
    d = Dog([])
    d.stderr.write_text("Exception 0xc0000005 0x0 0xffffffffffffffff 0x7ffc630b5456\n", encoding="utf-8")
    d.at(16, 59, 0)                                   # crash read -> kill
    check("the 「卡死」 line is a WARNING", levels_of("MaaEnd 卡死"), [logging.WARNING])
    check("it is not queued for the group (errwatch.group_pushed: the ⚠️ went out)", [str(x.get("line"))[:9] for x in h.pending()], [])
    check("the ⚠️ notice still rings", [(t, a) for t, _, a in d.notes.sent], [(texts.MAAEND_STUCK_KILLED, True)])
    unwatch(h)

    SHIPPED = []

    def _fake_ship(eng, rec):
        # The real one uploads to COS; here only who asked for a bundle is recorded.
        SHIPPED.append(rec.run_id)
        rec.raw["evidence_page"] = "https://example.invalid/bundle"
        return rec.raw["evidence_page"]

    handle._ship_evidence = _fake_ship

    def eng(history_dir=None):
        """What _mark_no_self_exit reads: cfg.history_dir (None: no app.log read, idle stays 0), a state with marks."""
        marks = []
        return types.SimpleNamespace(cfg=types.SimpleNamespace(history_dir=history_dir),
                                     state=types.SimpleNamespace(marks=marks, mark_raw=lambda *a: marks.append(a)))

    def automas_app_log(lines):
        """<automas>/history next to <automas>/debug/app.log, as collector reads it."""
        root = tmpdir() / "automas"
        (root / "history").mkdir(parents=True)
        (root / "debug").mkdir()
        (root / "debug" / "app.log").write_text("\n".join(lines) + "\n", encoding="utf-8")
        return root / "history"

    def exit_rec(n):
        return RunRecord(run_id=f"2026-10-06/endfield/MaaEnd-05-28-0{n}", script="MaaEnd", user="endfield",
                         started=datetime(2026, 10, 6, 9, 51, 51, tzinfo=SERVER_TZ),
                         finished=datetime(2026, 10, 6, 9, 52, 54, tzinfo=SERVER_TZ), ok=True)

    def queued(text):
        return any(text in str(x.get("line")) for x in h.pending())

    print("\n[bookkeeping: the 「🟠 任务全部完成」 line with no AUTO-MAS kill line is pushed]")
    h, sd = watch()
    rec = exit_rec(1)
    handle._mark_no_self_exit(eng(), rec)
    check("the bookkeeping line is a plain WARNING", levels_of("🟠 MaaEnd", "任务全部完成"), [logging.WARNING])
    check("it is queued for the group", queued("任务全部完成"), True)
    check("the no-exit run ships its evidence bundle", SHIPPED, [rec.run_id])
    handle._mark_no_self_exit(eng(), rec)
    check("a replay of the same record does not ship it twice", SHIPPED, [rec.run_id])
    unwatch(h)

    print("\n[bookkeeping: AUTO-MAS ended the finished MaaEnd -> INFO closure, not pushed]")
    MAS_RESULT = "2026-10-06 09:52:55.101 | INFO     | MaaEnd 自动代理 | MaaEnd 任务结果: Success!, 日志锁已释放"
    MAS_ENDED = "2026-10-06 09:52:55.104 | WARNING  | MaaEnd 自动代理 | MaaEnd 队列已结束但进程未退出，正在中止脚本进程"
    SHIPPED.clear()
    h, sd = watch()
    rec, e = exit_rec(2), eng(automas_app_log([MAS_RESULT, MAS_ENDED]))
    handle._mark_no_self_exit(e, rec)
    check("one WARNING line naming AUTO-MAS's kill", [r.levelno for r in said("MaaEnd", "任务全部完成", "AUTO-MAS")], [logging.WARNING])
    red = [t for f in sorted(techlog.tech_dir(sd).glob("*.md")) for _, t in techlog.unhandled(f.read_text(encoding="utf-8"))
           if "任务全部完成" in t]
    check("no red item for it", red, [])
    check("queued for the group (errwatch pushes WARNING)", queued("AUTO-MAS"), True)
    check("still booked for the technical log", [m[2:] for m in e.state.marks], [("maaend_no_self_exit", 0)])
    check("still ships its evidence bundle", SHIPPED, [rec.run_id])
    unwatch(h)

    print("\n[bookkeeping: an AUTO-MAS kill line from another run is not this run's]")
    h, sd = watch()
    late = "2026-10-06 09:55:00.000 | WARNING  | MaaEnd 自动代理 | MaaEnd 队列已结束但进程未退出，正在中止脚本进程"
    handle._mark_no_self_exit(eng(automas_app_log([MAS_RESULT, late])), exit_rec(3))
    check("plain WARNING pushed to group", levels_of("🟠 MaaEnd", "任务全部完成"), [logging.WARNING])
    check("it is queued for the group", queued("任务全部完成"), True)
    unwatch(h)


def _part_maaend_reenable():  # noqa: C901
    """Boot: the booster step is read and rings the group when unknown; no task is switched off or on."""
    import shutil

    _stub_win32("win32serviceutil", "win32service", "win32event", "win32api", "win32con", "win32file",
                "servicemanager", "win32process", "win32security", "win32ts", "win32profile", "wmi", "pythoncom")

    import boot_stages
    from ark_relay.features import errwatch, gameupdate
    from ark_relay.core import mastercfg, notify, texts
    from ark_relay.core.statestore import StateStore

    MASTER = FIX / "maaend-2026-09-10" / "master-before.json"
    V_BETA4 = FIX / "maaend228" / "interface.json"                       # v2.28.0-beta.4
    V_BETA5 = FIX / "maaend-2026-09-10" / "interface.json"                 # v2.28.0-beta.5
    V_230 = FIX / "maaend-v2.30.0-beta.4-spmed"                            # interface + nodes
    NODES_230 = V_230 / "resource" / "pipeline" / "nodes.json"
    # The confirm step under neither of its names: v2.30's real file has it as
    # __AutoUseSpMedicationUseEmergencySpBooster, in the fixed shape (test_spmed.py).
    NODES_GONE = {k: v for k, v in json.loads(NODES_230.read_text(encoding="utf-8")).items()
                  if k not in ("AutoUseSpMedicationQuickUse", "__AutoUseSpMedicationUseEmergencySpBooster")}
    FOUR = ["GiftOperator", "GearAssembly", "DeliveryJobs", "EnvironmentMonitoring"]
    SPMED = {"taskName": "AutoUseSpMedication", "enabled": False, "enabledByController": {"Win32-Front": False}, "optionValues": {}}
    FIXED = {"AutoUseSpMedicationQuickUse": {"action": "Click", "recognition": {"type": "And", "param": {"all_of": [
        "YellowConfirmButtonType2", {"recognition": "OCR", "expected": "确认"}]}}}}
    BROKEN = {"AutoUseSpMedicationQuickUse": {"action": "Click", "recognition": {"type": "And", "param": {"all_of": [
        "YellowConfirmButtonType2", {"param": {"expected": "确认"}, "type": "OCR"}]}}}}
    NO_RECOGNITION = {"AutoUseSpMedicationQuickUse": {"next": ["AutoUseSpMedicationDialogText"]}}

    CAP = Rows()
    logging.getLogger(errwatch.ARK).addHandler(CAP)
    logging.getLogger(errwatch.ARK).setLevel(logging.DEBUG)

    # Only the booster check is under test: the later steps of the
    # stage (dead entries, option migration, route restore) are stubbed.
    mastercfg.prune_maaend_orphans = lambda *a: ([], "")
    mastercfg.migrate_maaend_options = lambda *a: ([], "")
    TITLE = getattr(texts, "SPMED_UNRECOGNISED", "<no such title>")

    def machine(*, version=None, nodes=None, off=(), extra_tasks=()):
        """state dir + MaaEnd dir + AUTO-MAS dir. Returns (cfg, master path, store)."""
        root = tmpdir()
        state, maaend, automas = root / "state", root / "maaend", root / "automas"
        state.mkdir()
        maaend.mkdir()
        if version is not None:
            shutil.copy(version, maaend / "interface.json")
        if nodes is not None:
            pipe = maaend / "resource" / "pipeline"
            pipe.mkdir(parents=True)
            if isinstance(nodes, Path):
                shutil.copy(nodes, pipe / "nodes.json")
            else:
                (pipe / "nodes.json").write_text(json.dumps(nodes, ensure_ascii=False), encoding="utf-8")
        target = automas / "data" / "59da8762-sid" / "Default" / "ConfigFile" / "mxu-MaaEnd.json"
        target.parent.mkdir(parents=True)
        j = json.loads(MASTER.read_text(encoding="utf-8"))
        tasks = j["instances"][0]["tasks"]
        tasks.extend(json.loads(json.dumps(t)) for t in extra_tasks)
        for t in tasks:
            if t.get("taskName") in off:
                t["enabled"] = False
                if isinstance(t.get("enabledByController"), dict):
                    t["enabledByController"] = {k: False for k in t["enabledByController"]}
        target.write_text(json.dumps(j, ensure_ascii=False, indent=2), encoding="utf-8")
        return types.SimpleNamespace(state_dir=state, maaend_dir=maaend, automas_dir=automas), target, StateStore(state)

    def boot(cfg):
        """One boot's re-enable stage. Returns (pushes, log lines of ark.*)."""
        n = _Notes()
        CAP.rows.clear()
        boot_stages._stage_reenable_maaend(cfg, n, Log())
        return n.sent, list(CAP.rows)

    def spmed_pushes(sent):
        return [(t, a) for t, _b, a in sent if t == TITLE]

    check("fixture versions are what the names say",
          [json.loads(p.read_text(encoding="utf-8"))["version"] for p in (V_BETA4, V_BETA5, V_230 / "interface.json")],
          ["v2.28.0-beta.4", "v2.28.0-beta.5", "v2.30.0-beta.4"])
    check("the real v2.30.0-beta.4 nodes.json has no AutoUseSpMedicationQuickUse",
          "AutoUseSpMedicationQuickUse" in json.loads(NODES_230.read_text(encoding="utf-8")), False)

    print("\n[booster task on, no record, MaaEnd v2.30 with the step under neither name: the task is not touched,"
          " the group is told, every boot]")
    on_sp = dict(SPMED, enabled=True, enabledByController={"Win32-Front": True})
    cfg, target, store = machine(version=V_230 / "interface.json", nodes=NODES_GONE, extra_tasks=[on_sp])
    before = target.read_bytes()
    sent, lines = boot(cfg)
    check("master not rewritten", target.read_bytes(), before)
    check("the unknown booster step rings the group", spmed_pushes(sent), [(TITLE, True)])
    check("group told", len(spmed_pushes(sent)), 1)
    check("that title routes to the group", notify.route_of(TITLE, alert=True), "group")
    body = next((b for t, b, _a in sent if t == TITLE), "")
    check("the text says the task stays on and why it rings", ("一直开着" in body, "找不到" in body), (True, True))
    check("the text is plain Chinese", texts.plain(body), [])
    check("next boot: rings again (each time it is seen)", len(spmed_pushes(boot(cfg)[0])), 1)

    for label, nodes in (("node with no recognition block", NO_RECOGNITION), ("the 09-03 broken shape", BROKEN)):
        print(f"\n[{label}: group told]")
        sent, _ = boot(machine(version=V_BETA5, nodes=nodes, extra_tasks=[on_sp])[0])
        check("group told", len(spmed_pushes(sent)), 1)
        check("not the old 「游戏更新没能确认」 info push", [t for t, _b, _a in sent if "没能确认" in t], [])

    print("\n[no record, fixed shape: nothing written, nothing pushed]")
    cfg, target, store = machine(version=V_BETA5, nodes=FIXED, off=FOUR)
    before = target.read_bytes()
    sent, _ = boot(cfg)
    check("master not rewritten", target.read_bytes(), before)
    check("no push", sent, [])

    print("\n[obsolete switch-off record keys are unregistered and re-enable functions are gone]")
    cfg, target, store = machine(version=V_BETA5, nodes=FIXED, off=FOUR + ["AutoCollect"], extra_tasks=[SPMED])
    before = target.read_bytes()
    sent, lines = boot(cfg)
    check("master not rewritten", target.read_bytes(), before)
    rejected = []
    for old_key in ("maaend_disabled_1_5_3", "maaend_reenable_next_boot", "maaend_disabled_spmed"):
        try:
            store.set("updates", old_key, {"tasks": ["AutoCollect"]})
        except KeyError:
            rejected.append(old_key)
    check("legacy switch-off keys rejected by StateStore schema", rejected,
          ["maaend_disabled_1_5_3", "maaend_reenable_next_boot", "maaend_disabled_spmed"])
    check("nothing pushed, nothing logged about them", (sent, [m for _lv, m in lines if "开回" in m]), ([], []))
    check("the re-enable functions are gone",
          [n for n in ("maaend_enable", "maaend_reenable_records", "maaend_set_enabled") if hasattr(gameupdate, n)], [])

    print("\n[the booster step's shape, read from nodes.json]")
    shape = gameupdate.spmed_shape
    check("spmed_shape exists", callable(shape), True)
    for label, nodes, want in (("fixed", FIXED, "fixed"), ("broken", BROKEN, "broken"),
                               ("no recognition block", NO_RECOGNITION, "unknown"),
                               ("v2.30: the step under its new name, fixed shape", NODES_230, "fixed"),
                               ("the step under neither name", NODES_GONE, "missing")):
        check(label, shape(machine(nodes=nodes)[0].maaend_dir), want)
    check("nodes.json missing", shape(machine()[0].maaend_dir), "unreadable")
    check("no MaaEnd directory", shape(None), "")


def _part_maaend_stopped_between_tasks():
    """A MaaEnd that stopped between two tasks is not a finished round."""
    from ark_relay.core import collector
    from ark_relay.features import outcome
    from ark_relay.features.collector_maaend import _maaend_all_done

    LOG_0928 = (FIX / "maaend-farm-drops" / "2026-09-28a.log").read_text(encoding="utf-8").splitlines(keepends=True)
    # Line 164 starts 环境监测, line 165 completes it, and line 166 starts the next task.
    assert "任务完成: 🌿环境监测" in LOG_0928[164], LOG_0928[164]
    assert "任务开始: 🌿环境监测" in LOG_0928[163], LOG_0928[163]
    assert "任务完成: ❌关闭游戏（PC）" in LOG_0928[-1], LOG_0928[-1]
    STOPPED = "".join(LOG_0928[:165])     # stopped right after 环境监测 completed
    STUCK = "".join(LOG_0928[:164])       # 环境监测 started, never ended
    FULL = "".join(LOG_0928)
    NONE = "".join(LOG_0928[:13])         # no task line at all
    PARTIAL, TIMEOUT = "MaaEnd 部分任务执行失败: ", "MaaEnd 进程超时"
    root = tmpdir()
    stems = []

    def record(result, log, day="2026-09-28", stem=None):
        d = root / day / "endfield"
        d.mkdir(parents=True, exist_ok=True)
        stems.append(stem or f"MaaEnd-06-{len(stems) + 1:02d}-00")
        (d / f"{stems[-1]}.json").write_text(json.dumps({"maaend_result": result}, ensure_ascii=False), encoding="utf-8")
        (d / f"{stems[-1]}.log").write_text(log, encoding="utf-8")
        return collector.parse_record(d / f"{stems[-1]}.json", root)

    for what, result, log, want in (
            ("stopped after 环境监测; AUTO-MAS lists 自动采集, which never started", "[日常] " + PARTIAL + "🧺自动采集", STOPPED,
             {"ok": False, "failed_tasks": ["自动采集"], "maaend_name_mismatch": None}),
            ("stopped after 环境监测, killed for 进程超时", TIMEOUT, STOPPED,
             {"ok": False, "failed_tasks": [TIMEOUT], "maaend_done_then_hung": None}),
            ("the full 09-28 11:22 log, killed for 进程超时 -> done, then hung", TIMEOUT, FULL,
             {"ok": True, "failed_tasks": [], "maaend_done_then_hung": True}),
            ("the full 09-28 log, AUTO-MAS cannot match a renamed task (关闭游戏 era)", PARTIAL + "SellProduct", FULL,
             {"ok": True, "maaend_name_mismatch": ["SellProduct"]}),
            ("stuck mid-task: 环境监测 started, no end; partial failure stays a failure", PARTIAL + "🌿环境监测", STUCK,
             {"ok": False, "failed_tasks": ["环境监测"]}),
            ("stuck mid-task: timeout stays a failure", TIMEOUT, STUCK, {"ok": False, "failed_tasks": [TIMEOUT]}),
            ("never started: partial failure stays a failure", PARTIAL + "🎁赠送干员礼物", NONE,
             {"ok": False, "failed_tasks": ["赠送干员礼物"]}),
            ("never started: timeout stays a failure", TIMEOUT, NONE, {"ok": False, "failed_tasks": [TIMEOUT]}),
            ("closing task started but never completed: not a success", TIMEOUT, "".join(LOG_0928[:-1]), {"ok": False}),
            ("a task started after the closing task: not a success", TIMEOUT, FULL + "[2026-09-28 11:22:11.000] 任务开始: 🧺自动采集\n"
             "[2026-09-28 11:22:12.000] 任务完成: 🧺自动采集\n", {"ok": False})):
        r = record(result, log)
        check(what, {k: getattr(r, k) if k in ("ok", "failed_tasks") else r.raw.get(k) for k in want}, want)
    stem_stopped = stems[0]

    print("\n[the full 09-01 log, renamed task (结束进程 era)]")
    r = record(PARTIAL + "SellProduct", (FIX / "maaend_full_2026-09-01.log").read_text(encoding="utf-8"),
               day="2026-09-01", stem="MaaEnd-03-00-00")
    check("ok; records the name AUTO-MAS missed", (r.ok, r.raw.get("maaend_name_mismatch")), (True, ["SellProduct"]))

    print("\n[re-judging the ledger only moves towards done]")
    old = {"run_id": f"2026-09-28/endfield/{stem_stopped}", "script": "MaaEnd", "ok": False, "failed_tasks": ["自动采集"], "raw": {}}
    fresh = collector.refresh_raw(old, root)
    check("stopped run stays failed", (fresh.get("ok"), fresh.get("failed_tasks")), (False, ["自动采集"]))
    fresh = collector.refresh_raw({"run_id": old["run_id"], "script": "MaaEnd", "ok": True, "failed_tasks": [], "raw": {}}, root)
    check("an entry already marked ok is left ok", (fresh.get("ok"), fresh.get("failed_tasks")), (True, []))

    print("\n[audit 11-08 B-02/B-03: a closing task does not excuse tasks that never started]")
    check("the real 09-28 round, closing task last: done", _maaend_all_done(FULL), True)
    no_proto = "".join(x for x in LOG_0928 if "⚔️协议空间" not in x)
    check("closing task ran, but a display name AUTO-MAS lists never started: not done", _maaend_all_done(no_proto, ["协议空间"]), False)
    check("the listed name did start (AUTO-MAS's stale verdict): still done", _maaend_all_done(FULL, ["协议空间"]), True)
    check("a bare key AUTO-MAS could not name still passes (09-06 SellProduct)", _maaend_all_done(FULL, ["SellProduct"]), True)
    twice = FULL.replace("[2026-09-28 11:22:07.978] 任务开始: ❌关闭游戏（PC）",
                         "[2026-09-28 11:22:07.000] 任务开始: 🎁赠送干员礼物\n[2026-09-28 11:22:07.978] 任务开始: ❌关闭游戏（PC）")
    check("a task started twice and completed once is not done (count, not set)", _maaend_all_done(twice), False)
    check("maaend_checks: started without an end is a failed check",
          [c.label for c in outcome._maaend_cut_short(twice) if not c.ok], ["赠送干员礼物 跑完"])
    check("10-08 10:34 MaaEnd stopped itself before the closing task: failed check",
          [c.label for c in outcome._maaend_cut_short((FIX / "maaend_stop_task_2026-10-08.log").read_text(encoding="utf-8"))],
          ["MaaEnd 没被中途停掉"])
    hung = FULL + "[2026-09-28 11:40:00.000] 任务开始: 停止任务\n[2026-09-28 11:40:00.100] 任务完成: 停止任务\n"
    check("a stop after the closing task (AUTO-MAS stopping a done MaaEnd) is not a failure", outcome._maaend_cut_short(hung), [])


def _part_maaend_stub_record():
    """A MaaEnd record AUTO-MAS wrote for an attempt that never ran is not a run."""
    import shutil

    from ark_relay.core import collector
    from ark_relay.core import ledger as core
    from ark_relay.features import evidence, handle

    root = tmpdir() / "history"
    d = root / "2026-09-18" / "endfield"
    d.mkdir(parents=True)
    for f in (FIX / "maaend-2026-09-18").iterdir():
        shutil.copy(f, d / f.name)
    recs = {n: collector.parse_record(d / f"{n}.json", root) for n in ("MaaEnd-05-26-03", "MaaEnd-05-54-35", "MaaEnd-05-54-44")}

    print("[空记录：解析为「中途重启」，不算失败、不进失败清单]")
    stub = recs["MaaEnd-05-54-35"]
    check("解析出来了", stub is not None)
    check("不算成功", stub.ok, False)
    check("标为中途重启", stub.transitional, True)
    check("保留失败原因文本（防成最后一趟时无词可报）", stub.failed_tasks, ["未捕获到日志"])
    real1, real3 = recs["MaaEnd-05-26-03"], recs["MaaEnd-05-54-44"]
    check("真失败的两趟照旧：不是中途重启、失败清单有基质刷取",
          (real1.transitional, real3.transitional, real1.failed_tasks, real3.failed_tasks), (False, False, ["基质刷取"], ["基质刷取"]))

    print("\n[尝试次数：只数真跑过的]")
    ledger = [{"run_id": r.run_id, "script": r.script, "user": r.user, "ok": r.ok,
               "started": r.started.isoformat(), "finished": r.finished.isoformat(),
               "failed_tasks": r.failed_tasks, "transitional": r.transitional, "raw": r.raw}
              for r in (real1, stub, real3)]
    eng = types.SimpleNamespace(state=types.SimpleNamespace(read_ledger=lambda day: ledger))
    check("三条记录，尝试 2 次", handle._attempts(eng, real3, "2026-09-18"), 2)

    print("\n[日报白名单：空记录与真实失败行均不进日报，仅记入技术日志]")
    core.episode_kinds(ledger)
    tech1: list = []
    title, body = core.format_daily("2026-09-18", ledger, "", "", tech=tech1)
    check("空记录不出现在日报里", "05-54-35" not in body and "未捕获" not in body)
    check("真实失败行严格不进日报（改记技术日志、真错推群）",
          ("基质刷取" not in body, "❌" not in body, any("基质刷取" in t for t in tech1)), (True, True, True))
    check("标题不是全绿且不塞失败字样", title, "📋 09-18 · 今日日报")
    check("重启次数仅进技术日志，不进日报", ("重启 1 次" not in body, any("终末地装新版后自己重启 1 次" in t for t in tech1)), (True, True))

    print("\n[老版本记的账没有 transitional 标记（09-18 早上的三条就是）：照样识别空记录]")
    old_ledger = [{k: v for k, v in e.items() if k != "transitional"} for e in ledger]
    tech_o: list = []
    title_o, body_o = core.format_daily("2026-09-18", old_ledger, "", "", tech=tech_o)
    check("没有标记也不成一行", "05-54-35" not in body_o and "未捕获" not in body_o)
    check("标题中性不误标全绿，技术日志记下重启 1 次",
          (title_o, any("终末地装新版后自己重启 1 次" in t for t in tech_o)), ("📋 09-18 · 今日日报", True))
    check("没有重启的日子不出这一行", "自更新重启" not in core.format_daily("2026-09-18", [e for e in ledger if e is not ledger[1]], "", "")[1])

    print("\n[证据包带上 relay.log 与调度程序 app.log 的时间窗切片]")
    t = tmpdir()
    (t / "automas" / "debug").mkdir(parents=True)
    t0 = datetime(2026, 9, 18, 9, 54, 0)
    relay_log = t / "relay.log"
    relay_log.write_text(
        "09-18 09:40:00 INFO    ark.service  太早，不在窗内\n"
        "09-18 09:54:36 WARNING ark.handle  ⏳ MaaEnd 失败，暂不推送，等重试结果\n"
        "Traceback (most recent call last):\n"
        "  File \"x.py\", line 1\n"
        "09-18 10:30:00 INFO    ark.service  太晚，不在窗内\n", encoding="utf-8")
    (t / "automas" / "debug" / "app.log").write_text(
        "2026-09-18 09:20:00.000 | INFO | 早\n"
        "2026-09-18 09:54:35.100 | INFO | MaaEnd 自动代理 | 启动 MaaEnd\n"
        "2026-09-18 09:54:44.200 | WARNING | MaaEnd 自动代理 | 未捕获到日志\n"
        "2026-09-18 11:00:00.000 | INFO | 晚\n", encoding="utf-8")
    os.environ["ARK_LOG_FILE"] = str(relay_log)
    cfg = types.SimpleNamespace(automas_dir=t / "automas", state_dir=t / "state", maaend_dir=None, maa_dir=None, okww_dir=None, history_dir=None)
    win = (t0.timestamp(), (t0 + timedelta(minutes=12)).timestamp())
    check("两个切片都在", sorted(p.name for p in evidence.context_files(cfg, win, t / "out")), ["automas-app.log", "relay.log"])
    rl = (t / "out" / "relay.log").read_text(encoding="utf-8")
    check("中继日志只留窗内的行，堆栈续行跟着", "09:54:36" in rl and "Traceback" in rl and "line 1" in rl and "太早" not in rl and "太晚" not in rl)
    al = (t / "out" / "automas-app.log").read_text(encoding="utf-8")
    check("调度程序日志只留窗内的行", "09:54:35" in al and "未捕获到日志" in al and "早" not in al.replace("早", "", 0) or ("09:20" not in al and "11:00" not in al))
    res = evidence.save_and_upload(cfg, "MaaEnd", "2026-09-18/endfield/MaaEnd-05-54-35", window=win)
    check("save_and_upload 的包里带上了两个切片", set(("relay.log", "automas-app.log")) <= set(res["files"]))
    check("没有 COS 时不炸、包照打", bool(res["archive"]))


def _part_maaend_bagfull():  # noqa: C901
    """An essence claim that never lands: a full bag when the storage-full notice was seen, otherwise an
    ordinary failure that carries the raw MaaEnd lines; the 2026-09-25 full bag is still found by the
    collector on the machine."""
    os.environ.update(ARK_STATE_DIR=str(tmpdir()), ARK_AUTOMAS_DIR="", ARK_MAAEND_DIR="")
    import sqlite3

    from ark_relay.features import collector_maaend as cm
    from ark_relay.core import collector, texts
    from ark_relay.features import makeup, report
    from ark_relay.core import ledger as core
    from ark_relay.features.collector_maaend import BAG_FULL, CLAIM_UNCONFIRMED, parse_maaend_log
    from ark_relay.core.config import SERVER_TZ, Config, RunRecord
    from ark_relay.core.collector import LocalSource

    RUN25 = FIX / "maaend_bagfull_2026-09-25.log"
    RUN24 = FIX / "maaend-farm-drops" / "2026-09-24_MaaEnd-06-07-50.log"
    NOTICE = (FIX / "maaend_bagfull_2026-09-25_maafw.log").read_bytes()
    PLAIN = "失败于：赠送干员礼物、基质刷取、日常奖励领取"
    CLICK, FAIL = "[2026-09-25 09:53:13.162] 👆点击确认领取按钮", "[2026-09-25 09:53:38.147] 任务失败: 🎱基质刷取"
    FW_IN_WINDOW = (
        '[2026-09-24 10:16:40.100][INF][Px7172][Tx32558][Utils/EventDispatcher.hpp][L65]'
        '[MaaNS::EventDispatcher::notify] !!!OnEventNotify!!! [handle=true] [msg=Node.Action.Starting] '
        '[details={"action_id":500000076,"focus":null,"name":"AutoEssenceClaimConfirm","task_id":200000013}] \n'
        '[2026-09-24 10:16:40.101][INF][Px18500][Tx10532][Utils/EventDispatcher.hpp][L65]'
        '[MaaNS::EventDispatcher::notify] !!!OnEventNotify!!! [handle=true] [msg=Node.Action.Starting] '
        '[details={"action_id":500000076,"focus":null,"name":"AutoEssenceClaimConfirm","task_id":200000013}] \n'
        '[2026-09-24 10:16:45.000][DBG][Px7172][Tx32558][OCRer.cpp][L90][MaaNS::VisionNS::OCRer::analyze] noise\n'
        '[2026-09-24 10:20:00.000][INF][Px7172][Tx32558][Utils/EventDispatcher.hpp][L65]'
        '[MaaNS::EventDispatcher::notify] !!!OnEventNotify!!! [handle=true] [msg=Tasker.Task.Starting] later\n')

    def failure_text(raw: dict) -> str:
        t0 = datetime(2026, 9, 24, 10, 0, tzinfo=SERVER_TZ)
        r = RunRecord(run_id="2026-09-24/endfield/MaaEnd-06-07-50", script="MaaEnd", user="endfield",
                      started=t0, finished=t0, ok=False, failed_tasks=list(raw.get("tasks_failed") or []), raw=raw)
        return core.format_failure(r)[1]

    def claim(raw):
        return (raw.get("maaend_claim_lines") or {}).get("基质刷取") or {}

    r = parse_maaend_log(RUN25, _end_dir(NOTICE))
    causes = r.get("maaend_fail_causes") or {}
    check("the essence failure after the claim click is a full bag", causes, {"基质刷取": "背包满了"})
    check("failure names stay unchanged (retries and alert keys match on them)", r.get("tasks_failed"), ["赠送干员礼物", "基质刷取", "日常奖励领取"])
    check("the alert line names the cause", core._fmt_failed(r["tasks_failed"], causes=causes), "失败于：赠送干员礼物、基质刷取（背包满了）、日常奖励领取")
    advice = texts.known_cause(causes)
    check("the alert says to clear the bag", "清出背包空间" in advice, True)
    check("the advice passes the plain-words gate", texts.plain(advice), [])
    require("a proven full bag carries no raw lines", not r.get("maaend_claim_lines"), repr(r.get("maaend_claim_lines")))

    print("[no storage-full notice: an ordinary failure, with the raw lines]")
    bare = parse_maaend_log(RUN25)
    require("without the framework log no cause is named (no softened 「unconfirmed」)", not bare.get("maaend_fail_causes"), repr(bare.get("maaend_fail_causes")))
    check("... and the failure is still a failure", "基质刷取" in (bare.get("tasks_failed") or []), True)
    check("the run log's lines from the click to the failure, verbatim", claim(bare).get("run"), [CLICK, FAIL])
    check("no MaaEnd folder: the framework part says why it is missing",
          (claim(bare).get("fw"), claim(bare).get("fw_why")), ([], "没配终末地的目录"))
    body = failure_text(bare)
    require("the failure text names the task plainly", "· " + PLAIN in body, body)
    require("... with no softened cause or bag advice",
            CLAIM_UNCONFIRMED not in body and "请看一眼背包" not in body and "也是这个样子" not in body, body)
    require("... and carries the raw lines", CLICK in body and FAIL in body, body)

    c24 = parse_maaend_log(RUN24, _end_dir(""))
    require("09-24: claim click then failure, no storage-full notice -> no cause", not c24.get("maaend_fail_causes"), repr(c24.get("maaend_fail_causes")))
    check("09-24: the essence failure is still reported", "基质刷取" in (c24.get("tasks_failed") or []), True)
    c24c = claim(c24)
    require("09-24: the run log stretch starts at the click and ends at the failure",
            bool(c24c.get("run")) and "点击确认领取按钮" in c24c["run"][0] and "任务失败" in c24c["run"][-1], repr(c24c.get("run")))
    check("09-24: an empty framework log is said, not hidden", (c24c.get("fw"), c24c.get("fw_why")), ([], "框架日志里这段时间没有记录"))
    c24b = parse_maaend_log(RUN24, _end_dir(NOTICE))
    require("a notice from another day's run does not count", not c24b.get("maaend_fail_causes"), repr(c24b.get("maaend_fail_causes")))

    print("[the framework log's lines of the same seconds go with it]")
    fwd = _end_dir(FW_IN_WINDOW)
    fw = claim(parse_maaend_log(RUN24, fwd)).get("fw") or []
    require("the event line inside the window, once (the second process's copy dropped)",
            len(fw) == 1 and "AutoEssenceClaimConfirm" in fw[0], repr(fw))
    require("stamp and level kept, process / thread / source brackets dropped",
            bool(fw) and fw[0].startswith("[2026-09-24 10:16:40.100][INF] !!!OnEventNotify!!!") and "Px7172" not in fw[0], repr(fw))
    require("lines after the failure are left out", not any("10:20:00" in x for x in fw), repr(fw))
    require("each line is cut to a length", all(len(x) <= 201 for x in fw), repr([len(x) for x in fw]))
    body = failure_text(parse_maaend_log(RUN24, fwd))
    require("the failure text carries the framework line under its heading", texts.CLAIM_LINES_FW in body and "AutoEssenceClaimConfirm" in body, body)

    print("[a long stretch is capped: first and last lines, the count of the rest]")
    many = [f"[2026-09-24 10:16:{i:02d}.000] 第 {i} 行" for i in range(40)]
    capped = cm._cap(many)
    require("first and last lines kept, one line for the rest",
            capped[:cm.CLAIM_HEAD_LINES] == many[:cm.CLAIM_HEAD_LINES]
            and capped[-cm.CLAIM_TAIL_LINES:] == many[-cm.CLAIM_TAIL_LINES:]
            and capped[cm.CLAIM_HEAD_LINES] == texts.claim_lines_skipped(40 - cm.CLAIM_HEAD_LINES - cm.CLAIM_TAIL_LINES), repr(capped))
    ok = parse_maaend_log(FIX / "maaend_full_2026-09-01.log")
    require("a normal run has no causes", not ok.get("maaend_fail_causes"), repr(ok.get("maaend_fail_causes")))
    require("... and no claim lines", not ok.get("maaend_claim_lines"), repr(ok.get("maaend_claim_lines")))

    STEM = "MaaEnd-05-47-21"

    def history() -> Path:
        base = tmpdir()
        root = base / "history"
        d = root / "2026-09-25" / "endfield"
        d.mkdir(parents=True)
        (d / f"{STEM}.json").write_text(json.dumps({"maaend_result": "MaaEnd 部分任务执行失败: 🎱基质刷取"}, ensure_ascii=False), encoding="utf-8")
        (d / f"{STEM}.log").write_bytes(RUN25.read_bytes())
        (base / "data").mkdir()
        con = sqlite3.connect(base / "data" / "history.db")
        try:
            con.execute("CREATE TABLE records (id TEXT, timestamp REAL, time TEXT, date TEXT, "
                        "username TEXT, script_name TEXT, message TEXT, data TEXT, log_path TEXT)")
            con.execute("INSERT INTO records VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        ("rec-bagfull-0925", 1790300841.0, "2026-09-25T05:47:21+04:00", "2026-09-25", "endfield",
                         "MaaEnd", "MaaEnd 部分任务执行失败: 🎱基质刷取", "{}", f"2026-09-25/endfield/{STEM}.log"))
            con.commit()
        finally:
            con.close()
        return root

    def fetch(hist: Path, end: Path | None):
        cfg = Config()
        cfg.history_dir = hist
        cfg.maaend_dir = end
        recs = LocalSource(cfg).fetch(set())
        return recs[0] if len(recs) == 1 else None

    print("[09-25 through the collector, MaaEnd folder from Config]")
    rec = fetch(history(), _end_dir(NOTICE))
    require("one record", rec is not None)
    if rec is None:
        return
    causes = rec.raw.get("maaend_fail_causes") or {}
    require("still a failure", rec.ok is False and "基质刷取" in rec.failed_tasks, repr((rec.ok, rec.failed_tasks)))
    check("the full bag is found through the collector", causes.get("基质刷取"), BAG_FULL)
    require("the alarm text says to clear the bag", "清出背包空间" in texts.known_cause(causes), texts.known_cause(causes))
    bag_full = getattr(makeup, "bag_full", lambda c: None)
    check("the make-up clears the bag first", bag_full(causes) is True, True)

    print("[the same run when the framework log has no notice: an ordinary failure with its raw lines]")
    bare = fetch(history(), _end_dir(b""))
    bc = (bare.raw.get("maaend_fail_causes") or {}) if bare else {}
    require("still a failure", bare is not None and bare.ok is False and "基质刷取" in bare.failed_tasks)
    check("no cause is named (no softened 「unconfirmed」)", bc, {})
    check("the alert line is the plain failure", core._fmt_failed(bare.raw.get("tasks_failed") or [], causes=bc) if bare else "", PLAIN)
    check("no bag advice", texts.known_cause(bc), "")
    check("the raw run-log lines travel with the record", claim(bare.raw).get("run") if bare else None, [CLICK, FAIL])
    _, body = core.format_failure(bare) if bare else ("", "")
    require("... and reach the failure text", CLICK in body, body)
    check("the make-up does not clear the bag without the notice", bag_full(bc) is False, True)
    nodir = fetch(history(), None)
    require("no MaaEnd folder at all: still a failure, raw lines attached, no cause",
            nodir is not None and not nodir.raw.get("maaend_fail_causes") and bool(claim(nodir.raw).get("run")))
    old = {"基质刷取": CLAIM_UNCONFIRMED}
    check("a ledger line from before 2026-10-06 is shown as a plain failure too",
          (core._fmt_failed(["基质刷取"], causes=old), texts.known_cause(old)), ("失败于：基质刷取", ""))

    print("[evening recompute (report): a proven full bag is not downgraded]")
    hist = history()
    entry = {"run_id": f"2026-09-25/endfield/{STEM}", "script": "MaaEnd", "ok": False,
             "failed_tasks": ["基质刷取"], "raw": {"maaend_fail_causes": {"基质刷取": BAG_FULL}}}
    later = collector.refresh_raw(entry, hist, _end_dir(b""))
    check("debug folder wiped since: still 背包满了", (later["raw"].get("maaend_fail_causes") or {}).get("基质刷取"), BAG_FULL)
    fresh = collector.refresh_raw(dict(entry, raw={}), hist, _end_dir(NOTICE))
    check("an old entry without the cause gets it from the framework log", (fresh["raw"].get("maaend_fail_causes") or {}).get("基质刷取"), BAG_FULL)

    # The daily report's recompute hands the MaaEnd folder on.
    seen: list = []

    class Stop(Exception):
        pass

    def spy(e, hist_dir, end_dir=None):
        seen.append(end_dir)
        raise Stop

    cfg = Config()
    cfg.history_dir, cfg.maaend_dir = hist, Path("/maaend")
    collector.refresh_raw = spy
    try:
        report._compose_daily(types.SimpleNamespace(cfg=cfg), "2026-09-25", [entry])
    except Stop:
        pass
    check("the daily report recomputes with the MaaEnd folder", seen, [Path("/maaend")])


def _part_maaend_close_game_wrapup():
    """关闭游戏（PC） is the round's wrap-up step, not a daily task."""
    from ark_relay.core import ledger as core
    from ark_relay.core.config import SERVER_TZ

    e = json.loads((FIX / "ledger-1012-maaend-close-game.jsonl").read_text(encoding="utf-8"))
    raw = e["raw"]
    check("not unverified", core.maaend_unverified(raw), [])
    check("not listed", core._maaend_listed(raw), ["日常奖励领取"])
    check("notes name the daily task only", core._block_maaend(e, raw, datetime(2026, 10, 12, 18, 28, tzinfo=SERVER_TZ))[4], ["做了 日常奖励领取"])
    check("gathering-only with 关闭游戏",
          core._skipped_gathering_only({"ok": True}, {"maaend_collect_skipped": "周日", "tasks_done": ["自动采集", "关闭游戏（PC）"]}), True)


def _part_maaend_collect_items_v236():
    """MaaEnd v2.36.0-beta.5 picks 自动采集 by item, not by route (installed 2026-10-29 10:27 Beijing)."""
    from ark_relay.core import mastercfg
    from ark_relay.features import collect_retry as cr
    from ark_relay.features import collector_maaend as cm, outcome

    F29 = FIX / "maaend-2026-10-29"
    d = tmpdir()
    maaend = d / "maaend"
    (maaend / "tasks").mkdir(parents=True)
    (maaend / "locales" / "interface").mkdir(parents=True)
    (maaend / "tasks" / "AutoCollect.json").write_bytes((F29 / "tasks" / "AutoCollect.json").read_bytes())
    (maaend / "locales" / "interface" / "zh_cn.json").write_bytes((F29 / "locales" / "interface" / "zh_cn.json").read_bytes())
    (maaend / "interface.json").write_text(json.dumps({"import": ["tasks/AutoCollect.json"]}), encoding="utf-8")
    automas = d / "automas"
    master = automas / "data" / "59da8762" / "Default" / "ConfigFile" / "mxu-MaaEnd.json"
    master.parent.mkdir(parents=True)
    old = {
        "AutoCollectValleyIV": {"type": "switch", "value": True},
        "AutoCollectValleyIVRareRoutes": {"type": "checkbox", "caseNames": ["Route4", "Route13"]},
        "AutoCollectValleyIVCommonRoutes": {"type": "checkbox", "caseNames": ["CommonRoute1"]},
        "AutoCollectWuling": {"type": "switch", "value": True},
        "AutoCollectWulingRareRoutes": {"type": "checkbox", "caseNames": ["Route7", "Route15", "Route99"]},
        "AutoCollectWulingCommonRoutes": {"type": "checkbox", "caseNames": ["CommonRoute5"]},
        "AutoCollectMode": {"type": "select", "caseName": "Always"},
    }
    master.write_text(json.dumps({"instances": [{"tasks": [{"taskName": "AutoCollect", "enabled": True, "optionValues": old}]}]}), encoding="utf-8")

    changes, note = mastercfg.migrate_maaend_options(automas, maaend)
    print("\n".join("    " + c for c in changes))
    ov = json.loads(master.read_text(encoding="utf-8"))["instances"][0]["tasks"][0]["optionValues"]
    for label, key, want in (
            ("四号谷地稀有：路线4、13 → 纯晶多齿叶、中黯石", "AutoCollectValleyIVRareItems", ["item_plant_crylplant_1_2", "item_plant_spcstone_1_2"]),
            ("四号谷地一般：线路1 → 映火荞花", "AutoCollectValleyIVCommonItems", ["item_plant_moss_spc_1"]),
            ("武陵稀有：路线7 → 血菌和武陵石两样，路线15 → 红矛叶", "AutoCollectWulingRareItems",
             ["item_plant_mushroom_2_1", "item_plant_spcstone_2_2", "item_plant_crylplant_2_3"]),
            ("武陵一般：线路5 → 蓬茸锦草", "AutoCollectWulingCommonItems", ["item_plant_grass_spc_1"])):
        check(label, ov.get(key, {}).get("caseNames"), want)
    check("旧的路线项都去掉了", [k for k in ov if k.endswith("Routes")], [])
    check("对不上的路线（Route99）在说明里点了名", any("Route99" in c for c in changes))
    check("区域开关和模式原样留着", (ov["AutoCollectValleyIV"], ov["AutoCollectMode"]["caseName"]), ({"type": "switch", "value": True}, "Always"))

    r = mastercfg.read_maaend(automas, maaend)
    A = "AutoCollect/"
    for k in ("AutoCollectValleyIVRareItems", "AutoCollectValleyIVCommonItems", "AutoCollectWulingRareItems", "AutoCollectWulingCommonItems"):
        check(f"手机页有 {k}，中文名", any("一" <= ch <= "鿿" for ch in r["labels"].get(A + k, "")))
    check("手机页没有没翻译的项", [k for k in r.get("untranslated", []) if k.startswith(A)], [])
    names = dict((v, n) for n, v in r["options"][A + "AutoCollectWulingRareItems"])
    check("武陵稀有的可选值带中文名", (names.get("item_plant_mushroom_2_1"), names.get("item_plant_spcstone_2_2")), ("血菌", "武陵石"))

    zh = json.loads((F29 / "locales" / "interface" / "zh_cn.json").read_text(encoding="utf-8"))
    labels = cr.failed_labels_from_locale(zh)
    check("补跑认得新版失败提示", labels.get("纯晶多齿叶采集失败"), "AutoCollectValleyIVChrysodendra1")
    check("两样一条路线的也认得", labels.get("血菌、武陵石采集失败"), "AutoCollectWulingBloodcapWulingstone1")
    check("从日志里挑出失败的路线", cr.failed_routes("[12:00:01] 纯晶多齿叶采集失败\n[12:03:00] 轻黯石采集失败\n[12:05:00] 星门菌采集失败\n", labels),
          ["AutoCollectValleyIVChrysodendra1", "AutoCollectValleyIVKalkonyx1", "AutoCollectWulingCosmagaric1"])
    parts = [{
        "__AutoCollectValleyIVChrysodendraDispatch": {"enabled": True},
        "__AutoCollectValleyIVChrysodendraSkipped": {"enabled": True},
        "AutoCollectValleyIVChrysodendra1Start": {"enabled": True},
        "__AutoCollectWulingCrimsonSpearleafDispatch": {"enabled": True},
        "__AutoCollectWulingCrimsonSpearleafSkipped": {"enabled": True},
        "AutoCollectWulingCrimsonSpearleaf1Start": {"enabled": True},
        "AutoCollectScheduleEnabled": {"attach": {"monday": True}},
    }]
    o = cr.build_override(parts, ["AutoCollectValleyIVChrysodendra1"], "thursday")
    check("补跑只留失败那样的调度和路线", sorted(k for k in o if "Chrysodendra" in k or "CrimsonSpearleaf" in k),
          ["AutoCollectValleyIVChrysodendra1Start", "__AutoCollectValleyIVChrysodendraDispatch", "__AutoCollectValleyIVChrysodendraSkipped"])
    check("今天是采集日", o["AutoCollectScheduleEnabled"]["attach"].get("thursday"), True)
    o2 = cr.build_override([{}], ["AutoCollectWulingCosmagaric1"], "thursday")
    check("日志里没有的那样也会补上调度入口", (o2.get("__AutoCollectWulingCosmagaricDispatch"), o2.get("AutoCollectWulingCosmagaric1Start")),
          ({"enabled": True}, {"enabled": True}))
    mf = ('[2026-10-29 12:00:00.000][INF] [msg=Node.Action.Starting] {"name":"__AutoCollectValleyIVChrysodendra1Failed"}\n'
          '[2026-10-29 12:00:05.000][INF] [msg=Node.Action.Starting] {"name":"AutoCollectWulingCosmagaric1End"}\n')
    check("补跑结论认新版节点", cr.judge(mf, ["AutoCollectValleyIVChrysodendra1", "AutoCollectWulingCosmagaric1"], "00:00:00"),
          {"AutoCollectValleyIVChrysodendra1": False, "AutoCollectWulingCosmagaric1": True})

    log_1102 = "\n".join(f"[2026-11-02 {t}] {x}" for t, x in (
        ("10:37:28.880", "开始执行任务, 数量: 1"), ("11:02:29.664", "任务开始: 🧺自动采集"),
        ("11:02:29.665", "正在前往四号谷地扫描拥有物资"), ("11:02:51.970", "正在前往武陵扫描拥有物资"),
        ("11:03:04.220", "仓库库存同步完成，开始按目标库存筛选采集物"), ("11:03:05.320", "采集纯晶多齿叶"),
        ("11:04:52.668", "采集轻黯石"), ("11:06:37.493", "采集轻红柱状菌"), ("11:07:39.258", "采集中黯石"),
        ("11:10:23.899", "采集晶化多齿叶"), ("11:11:23.671", "采集受蚀玉化叶"), ("11:13:02.786", "采集至晶多齿叶"),
        ("11:14:00.095", "采集血菌、武陵石"), ("11:17:37.438", "采集星门菌"), ("11:18:54.406", "采集燎石"),
        ("11:20:59.443", "采集重红柱状菌"), ("11:22:42.233", "采集重黯石"), ("11:24:21.668", "采集中红柱状菌"),
        ("11:25:10.574", "采集红矛叶"), ("11:26:26.877", "采集协议纹石"), ("11:28:24.733", "采集塔罗斯菌"),
        ("11:30:03.197", "任务完成: 🧺自动采集"), ("11:31:57.991", "自动执行任务完成")))
    checks = {c.label: c.ok for c in outcome.maaend_checks(log_1102, [], own_log=True)}
    check("11-02 早班 16 条新版采集路线判为「自动采集 真的走了路线」", checks.get("自动采集 真的走了路线"), True)
    (d / "0.log").write_text(log_1102, encoding="utf-8")
    parsed = cm.parse_maaend_log(d / "0.log")
    check("11-02 早班路线计数 16/16", (parsed.get("maaend_collect_done"), parsed.get("maaend_collect_total")), (16, 16))

    shot = "2026.11.02-11.21.15.123___MapNavigatorObstacleDevice_InteractPost.png"
    check("新版路线撞上中继器能对上路线 ID", cr.blocked_route_ids(log_1102, [shot], zh), {"AutoCollectWulingRubyBolete1": [shot]})
    mf_blocked = (
        '[2026-11-02 11:20:59.400][INF] [msg=Node.Recognition.Succeeded] {"name":"AutoCollectWulingRubyBolete1Start"}\n'
        '[2026-11-02 11:22:40.000][INF] [msg=Node.Action.Starting] {"name":"AutoCollectWulingRubyBolete1End"}\n')
    check("补跑复查认得新版路线节点窗口", cr.retry_blocked(mf_blocked, ["AutoCollectWulingRubyBolete1"], "11:00:00", [shot]),
          {"AutoCollectWulingRubyBolete1": [shot]})


def _part_maaend_farm_drops():
    """MaaEnd farming drops read from its 「获得以下物品：」 blocks (2026-09-29); both sanity tasks in one round are both read."""
    from ark_relay.features import collector_maaend as cm

    D = FIX / "maaend-farm-drops"

    def farm(name):
        return cm._maaend_farm((D / name).read_text(encoding="utf-8"))

    def pick(d):
        """Farm name, place, runs and drops. Sanity is checked separately below,
        only for the Protocol Space logs, where it was worked out by hand."""
        return {k: d[k] for k in ("maaend_farm", "maaend_farm_place", "maaend_farm_runs", "maaend_farm_drops") if k in d}

    PS27 = {"maaend_farm": "协议空间", "maaend_farm_runs": 1, "maaend_farm_drops": {"折金票": 68000, "行动资历": 960}}
    for label, name, want in (
            ("09-27 协议空间", "2026-09-27.log", PS27),
            ("09-28a 协议空间", "2026-09-28a.log",
             {"maaend_farm": "协议空间", "maaend_farm_runs": 2, "maaend_farm_drops": {"折金票": 136000, "行动资历": 1920}}),
            ("09-28b 没进去", "2026-09-28b.log", {"maaend_farm": "协议空间"}),
            ("09-24 基质刷取", "2026-09-24_MaaEnd-06-07-50.log", {"maaend_farm": "基质刷取", "maaend_farm_place": "清波寨",
                                                              "maaend_farm_runs": 2, "maaend_farm_drops": {"无暇基质": 6, "高纯基质": 4}}),
            ("09-25 基质刷取 背包满", "2026-09-25_MaaEnd-05-25-36.log", {"maaend_farm": "基质刷取", "maaend_farm_place": "清波寨"})):
        check(label, pick(farm(name)), want)
    for label, name, want in (
            ("09-27 理智", "2026-09-27.log", {"maaend_sanity_spent": 160, "sanity": 117, "sanity_cap": 360, "protocol_runs": 2}),
            ("09-28a 理智", "2026-09-28a.log", {"maaend_sanity_spent": 320, "sanity": 6, "sanity_cap": 360, "protocol_runs": 2}),
            ("09-28b 理智", "2026-09-28b.log", {"maaend_sanity_spent": None, "sanity": 17, "sanity_cap": 360, "protocol_runs": None})):
        r = cm.parse_maaend_log(D / name)
        check(label, {k: r.get(k) for k in want}, want)
    full = cm.parse_maaend_log(D / "2026-09-28b.log")
    check("09-28b 次数 / 产出 / 理智不足", (full.get("maaend_farm_runs"), full.get("maaend_farm_drops"), full.get("sanity_exhausted")),
          (None, None, True))

    t27 = (D / "2026-09-27.log").read_text(encoding="utf-8")
    whole = cm._item_blocks(t27.splitlines())
    check("09-27 全日 信用 / 武库配额", (whole.get("信用"), whole.get("武库配额")), (20 + 400 + 300, 80))
    check("09-27 产出不含信用", "信用" in (farm("2026-09-27.log").get("maaend_farm_drops") or {}), False)
    # Not tied to the task name: the same log with the task renamed is still read
    # as the farming task because its own lines carry 「当前理智 N/M」.
    renamed = t27.replace("⚔️协议空间", "⚔️某新理智玩法")
    check("改名 仍认", pick(cm._maaend_farm(renamed)), dict(PS27, maaend_farm="某新理智玩法"))
    # Renamed and without the sanity readings: no farming task at all, and the
    # 基建任务 / 信用点购物 blocks do not turn into one.
    check("改名无理智行 不认", cm._maaend_farm("\n".join(x for x in renamed.splitlines() if "当前理智" not in x)), {})
    # Block boundary: the first non-item line closes it, even at the same
    # timestamp; a framework line closes it too.
    lines = [
        "[2026-09-27 09:46:37.319] 获得以下物品：",
        "[2026-09-27 09:46:37.319] 折金票 ×68000",
        "[2026-09-27 09:46:37.319] 继续行动",
        "[2026-09-27 09:46:37.319] 行动资历 ×960",
        "[2026-09-27 09:46:38.000] 获得以下物品：",
        "[2026-09-27 09:46:38.000] 信用 ×20",
        "[2026-09-27 09:46:38.001][ERR][Px1][Tx1][A.cpp][L1][f] size x 16",
        "[2026-09-27 09:46:38.002] 信用 ×400",
    ]
    check("块边界", cm._item_blocks(lines), {"折金票": 68000, "信用": 20})

    print("\n[two sanity tasks in one round]")

    def task(text, key):
        lines = text.splitlines()
        a = next(i for i, x in enumerate(lines) if "任务开始" in x and key in x)
        b = next(i for i, x in enumerate(lines) if i > a and ("任务完成" in x or "任务失败" in x) and key in x)
        return "\n".join(lines[a:b + 1]) + "\n"

    ps, ess = task(t27, "协议空间"), task((D / "2026-09-24_MaaEnd-06-07-50.log").read_text(encoding="utf-8"), "基质刷取")
    one_ps, one_ess, both = cm._maaend_farm(ps), cm._maaend_farm(ess), cm._maaend_farm(ps + ess)
    require("each part alone farmed something", one_ps.get("maaend_farm_runs") and one_ess.get("maaend_farm_runs"), repr((one_ps, one_ess)))
    check("both tasks are named", both.get("maaend_farm"), "协议空间、基质刷取")
    check("runs add up", both.get("maaend_farm_runs"), one_ps["maaend_farm_runs"] + one_ess["maaend_farm_runs"])
    want = dict(one_ps.get("maaend_farm_drops") or {})
    for k, n in (one_ess.get("maaend_farm_drops") or {}).items():
        want[k] = want.get(k, 0) + n
    check("drops of both are kept", both.get("maaend_farm_drops"), want)
    check("a single task reads as before", cm._maaend_farm(ps), one_ps)


def _part_unreachable_evidence():  # noqa: C901
    """「进不了游戏」needs official evidence; the log's shape alone silences nothing."""
    _quiet(ARK_STATE_DIR="state")
    from ark_relay.core import collector, texts
    from ark_relay.features import gameupdate, handle, makeup
    from ark_relay.core.config import SERVER_TZ, Config, RunRecord

    LOG = FIX / "maaend_shape_local_fault_2026-09-25.log"
    DAY = datetime.now(tz=SERVER_TZ).replace(hour=0, minute=0, second=0, microsecond=0)
    START = DAY.replace(hour=9, minute=55)
    handle._ship_evidence = lambda eng, rec: ""
    makeup._dispatch = lambda script: (True, "已开跑")
    makeup._kill_game = lambda: None

    def build():
        cfg = Config()
        cfg.state_dir, cfg.automas_dir, cfg.maa_dir, cfg.maaend_dir = tmpdir(), None, None, _end_dir()
        return _engine(cfg, _Notes(), _unfinished_queues=lambda now, entries: [], _deferred_update_busy=lambda: False,
                       _verify_outcome=lambda r: None, _maintenance_today=lambda game: False)

    def rec_from_fixture():
        return RunRecord(run_id=f"{START:%Y-%m-%d}/endfield/MaaEnd-{START:%H-%M-%S}", script="MaaEnd",
                         user="endfield", started=START, finished=START + timedelta(minutes=4), ok=False,
                         failed_tasks=["🎁赠送干员礼物", "🎱基质刷取", "📅日常奖励领取"], raw=collector.parse_maaend_log(LOG))

    def handled(hint=None, e=None):
        """A fresh record of the fixture run handled by `e` (a new Engine when None); update_hint set to `hint` first."""
        if hint is not None:
            handle.efstatus.update_hint = hint
        e, r = e or build(), rec_from_fixture()
        handle._handle(e, r)
        return e, r

    def ledger_raw(e, r):
        for line in (Path(e.cfg.state_dir) / f"ledger-{START:%Y-%m-%d}.jsonl").read_text(encoding="utf-8").splitlines():
            ent = json.loads(line)
            if ent.get("run_id") == r.run_id:
                return ent.get("raw") or {}
        return None

    def no_notice(now=None, fetch=None, strict=False):
        return ""

    def group(e):
        return [t for t, _b, a in e.notifier.sent if a]

    check("反例日志确实是「秒败、零完成」的形状", collector.maaend_unreachable(LOG.read_text(encoding="utf-8")), True)

    print("[形状有、没有官方维护也没有更新公告 → 普通故障]")
    loud = Grab()
    handle.log.addHandler(loud)
    e, r = handled(no_notice)
    check("held failure: no 「像没进游戏」 WARNING (errwatch would push it now)", [m for m in loud.lines if "像没进游戏" in m], [])
    check("压着等补跑", ("MaaEnd", "endfield") in e._pending)
    check("不记成进不了游戏", r.raw.get("maaend_unreachable"), None)
    check("账本上也不是进不了游戏", (ledger_raw(e, r) or {}).get("maaend_unreachable"), None)
    check("补跑有份", makeup.eligible(r), True)
    check("没登记客户端待更新", gameupdate.pending(e.cfg.state_dir), {})
    e._flush_pending()
    check("没发「进不了游戏」的说明", any(t == texts.cant_enter("MaaEnd") for t, _b, _a in e.notifier.sent), False)
    check("没被当维护丢掉（还压着等补跑）", ("MaaEnd", "endfield") in e._pending)
    # The make-up did not fix it: the alarm goes to the group and names the shape.
    handle._push_unresolved(e, r, "补跑也没成", 1)
    body = e.notifier.sent[-1][1] if e.notifier.sent else ""
    check("报警里说了像没进游戏、按故障报", "像没进游戏" in body and "按故障报" in body, True)

    print("[形状有、公告读不到 → 普通故障，但记下「没读到」，不说成「没有公告」（审计 10-13 s1 #3）]")

    def hint_unreadable(now=None, fetch=None, strict=False):
        # efstatus.update_hint's own contract: "" on a failed read unless strict.
        if strict:
            raise OSError("notice page unreachable")
        return ""

    e, r = handled(hint_unreadable)
    check("还是普通故障", r.raw.get("maaend_unreachable"), None)
    check("记下公告没读到", r.raw.get("maaend_unreachable_unread"), True)
    check("账本上也记着", (ledger_raw(e, r) or {}).get("maaend_unreachable_unread"), True)
    check("没读到的说法不说「没有公告」", "没有官方" in getattr(texts, "UNREACHABLE_UNREAD_NOTE", "没有官方"), False)
    e, r = handled(no_notice)
    check("读到了、确实没有公告：不记没读到", r.raw.get("maaend_unreachable_unread"), None)

    print("[形状有 + 官方维护窗口 → 不补跑，进群一条，写明官方依据（2026-10-06 起）]")
    e = build()
    gameupdate._store(e.cfg.state_dir).set("updates", "maintenance_windows", {"终末地": {
        "start": DAY.replace(hour=6).isoformat(), "end": DAY.replace(hour=10).isoformat(),
        "why": "官方公告：06:00–10:00 停服维护"}})
    e, r = handled(e=e)
    check("记成进不了游戏", r.raw.get("maaend_unreachable"), True)
    check("账本上也是", (ledger_raw(e, r) or {}).get("maaend_unreachable"), True)
    check("补跑没份", makeup.eligible(r), False)
    check("登记了客户端待更新", "终末地" in gameupdate.pending(e.cfg.state_dir))
    e._flush_pending()
    check("进群一条「进不了游戏」", group(e), [texts.cant_enter("MaaEnd")])
    check("…写着官方依据", any("官方依据：官方公告：06:00–10:00 停服维护" in b for t, b, a in e.notifier.sent if a), True)
    check("不再压着", dict(e._pending), {})
    e._flush_pending()
    check("下一轮不再推", len(group(e)), 1)

    print("[形状有 + 官方更新公告 → 不补跑，进群一条，写明那条公告]")
    e, r = handled(lambda now=None, fetch=None, strict=False: "官方公告：今天 10:00 「雪凇幽梦」版本更新")
    check("记成进不了游戏", r.raw.get("maaend_unreachable"), True)
    check("补跑没份", makeup.eligible(r), False)
    e._flush_pending()
    check("进群一条「进不了游戏」", group(e), [texts.cant_enter("MaaEnd")])
    check("…写着那条官方公告", any("官方依据：官方公告：今天 10:00 「雪凇幽梦」版本更新" in b for t, b, a in e.notifier.sent if a), True)

    print("[形状有、公告没读到 → 报警用「没读到公告」那句，不说今天没有公告]")
    texts.UNREACHABLE_UNREAD_NOTE = UNREAD = "（测试）官方公告没读到"
    e, r = build(), rec_from_fixture()
    r.raw["maaend_unreachable_shape"] = True
    r.raw["maaend_unreachable_unread"] = True
    handle._push_unresolved(e, r, "补跑也没成", 1)
    body = e.notifier.sent[-1][1] if e.notifier.sent else ""
    check("用了没读到公告那句", UNREAD in body, True)
    check("没说今天没有公告", texts.UNREACHABLE_SHAPE_NOTE in body, False)


def _part_unreachable_note_pushed_now():
    """The 「像没进游戏」 note is on every MaaEnd failure alarm, not only the held one."""
    TMP = _quiet(ARK_STATE_DIR="state", ARK_HISTORY_DIR="history", ARK_AUTOMAS_DIR="nowhere", ARK_MAAEND_DIR="")
    from ark_relay.core import texts
    from ark_relay.core.config import SERVER_TZ, Config, RunRecord
    from ark_relay.features import handle

    from _fakes import Notes

    handle._ship_evidence = lambda eng, r: ""
    handle._weekly_gates = lambda eng, r: None
    handle.efstatus.update_hint = lambda now=None, fetch=None, strict=False: ""   # no official notice today
    T0 = datetime(2026, 10, 12, 6, 4, tzinfo=SERVER_TZ)

    def run(how, failed_tasks):
        cfg = Config()
        cfg.state_dir = TMP / how
        cfg.state_dir.mkdir()
        cfg.maaend_dir = None
        e = _engine(cfg, Notes(), _archive_maaend_evidence=lambda r: None)
        rec = RunRecord(run_id=f"2026-10-12/endfield/MaaEnd-06-04-{how}", script="MaaEnd", user="endfield",
                        started=T0, finished=T0 + timedelta(minutes=1), ok=False,
                        failed_tasks=failed_tasks, raw={"maaend_unreachable": True})
        handle._handle(e, rec)
        e._flush_pending()   # a hand-started failure waits for its task's retries (handle._hold_hand_started)
        return e, rec

    for how, label, stop, hand in (("hand", "有人在 AUTO-MAS 上手动开的", "", "task-hand"), ("stop", "停一切停掉的", "06:10 停一切", "")):
        print(f"\n[{label}那趟终末地：每个任务秒败、零完成、没有官方公告 → 报警里写「像没进游戏」]")
        handle._estop_overlap = lambda eng, r, s=stop: s
        handle._hand_started = lambda eng, r, h=hand: h
        e, rec = run(how, ["协议空间", "自动采集"])
        check("按普通失败处理（形状留着）", (rec.raw.get("maaend_unreachable_shape"), rec.raw.get("maaend_unreachable")), (True, None))
        check("当场报了一条", len(e.notifier.sent), 1)
        check("那条里写了「像没进游戏」", texts.UNREACHABLE_SHAPE_NOTE in (e.notifier.sent or [("", "")])[0][1])

    print("\n[公告没读到 → 写「没读到」那句]")
    handle._estop_overlap = lambda eng, r: ""
    handle._hand_started = lambda eng, r: "task-hand"

    def _unread(now=None, fetch=None, strict=False):
        raise OSError("efstatus down")

    handle.efstatus.update_hint = _unread
    e, rec = run("unread", ["协议空间"])
    body = (e.notifier.sent or [("", "")])[0][1]
    check("写了「没读到」", texts.UNREACHABLE_UNREAD_NOTE in body)
    check("不写「今天没有官方公告」", texts.UNREACHABLE_SHAPE_NOTE in body, False)


def _part_combat_shot_cache_lock():
    """collector_maaend._COMBAT_SHOT_CACHE is thread-safe across concurrent reads, writes, and >256 clears."""
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from ark_relay.core import desktop
    from ark_relay.features import collector_maaend as cm

    md = tmpdir() / "maaend_cache"
    on_err = md / "debug" / "on_error"
    on_err.mkdir(parents=True)
    names, expected = [], {}
    for i in range(300):
        name = f"2026.11.23-10.{i // 60:02d}.{i % 60:02d}.000___MapNavigatorObstacleDevice_InteractPost.png"
        (on_err / name).write_bytes(f"img-{i}".encode())
        names.append(name)
        expected[name] = (i % 2 == 0)

    def clear():
        with cm._COMBAT_SHOT_CACHE_LOCK:
            cm._COMBAT_SHOT_CACHE.clear()

    clear()
    print("[concurrent read/write + >256 clear under _COMBAT_SHOT_CACHE_LOCK]")

    def _fake_ocr(path: Path) -> str:
        idx = int(path.read_bytes().decode().split("-")[1])
        return "战斗中无法使用，请脱离战斗后尝试" if idx % 2 == 0 else "协议纹石 | 灼壳虫"

    desktop.ocr_image_file = _fake_ocr
    workers = 8
    barrier = threading.Barrier(workers)
    errors = []

    def _worker(tid: int):
        barrier.wait()
        for r in range(2):
            for n in (names if (tid + r) % 2 == 0 else list(reversed(names))):
                got = cm.is_combat_block_shot(md, n)
                if got != expected[n]:
                    errors.append(f"{n}: got {got!r}, want {expected[n]!r}")

    with ThreadPoolExecutor(max_workers=workers) as pool:
        for f in [pool.submit(_worker, tid) for tid in range(workers)]:
            f.result()

    check("concurrent reads/writes across >256 eviction raised nothing and matched verdicts", errors, [])
    with cm._COMBAT_SHOT_CACHE_LOCK:
        cache_len = len(cm._COMBAT_SHOT_CACHE)
    check("cache stays bounded to <= 256 entries after concurrent eviction", cache_len <= 256, True)

    print("\n[cache lock is not held across desktop.ocr_image_file]")
    clear()
    cached_name, slow_name = names[0], names[1]
    check("prime cached entry", cm.is_combat_block_shot(md, cached_name), expected[cached_name])
    entered, release = threading.Event(), threading.Event()
    ocr_calls = []

    def _blocking_ocr(path: Path) -> str:
        ocr_calls.append(path.name)
        if path.name == slow_name:
            entered.set()
            release.wait(timeout=5)
        return _fake_ocr(path)

    desktop.ocr_image_file = _blocking_ocr
    holder_res, got_cached = [], []
    t = threading.Thread(target=lambda: holder_res.append(cm.is_combat_block_shot(md, slow_name)))
    t.start()
    check("slow OCR call started", entered.wait(timeout=5), True)
    t2 = threading.Thread(target=lambda: got_cached.append(cm.is_combat_block_shot(md, cached_name)))
    t2.start()
    t2.join(timeout=2)
    check("cached lookup returns while another thread is inside OCR", (not t2.is_alive(), got_cached),
          (True, [expected[cached_name]]))
    release.set()
    t.join(timeout=5)
    check("slow OCR thread finished with right verdict", holder_res, [expected[slow_name]])
    check("cached lookup did not re-invoke OCR", ocr_calls, [slow_name])


def _part_slice_l_maaend_no_exit_stop_and_spaces():
    """Slice L regression: _all_done_no_exit ignores 停止任务 and handles spaced task names."""
    from ark_relay.features import outcome

    def log(n, *rows):
        """MaaEnd's own log of a round of `n` planned tasks, then rows of (time after 09:, line)."""
        return (f"2026-11-26 09:00:00 INFO  [Task] 实例 AUTO-MAS: 开始执行任务, 数量: {n}\n"
                + "".join(f"[2026-11-26 09:{t}] {x}\n" for t, x in rows))

    DONE_TWO = (("00:01", "任务开始: 🎁赠送干员礼物"), ("01:00", "任务完成: 🎁赠送干员礼物"),
                ("01:01", "任务开始: ❌关闭游戏（PC）"), ("01:10", "任务完成: ❌关闭游戏（PC）"))
    # (heading, label, log, maaend_no_self_exit, maaend_checks raises no alarm (None: not looked at))
    for head, label, text, exits, quiet in (
            ("[1. 跑完计划任务未自退，AUTO-MAS 发出停止任务只落盘「任务开始: 停止任务」：不算没干完]",
             "maaend_no_self_exit 认出已全完未自退；maaend_checks 无失败项、不发「没干完」假告警",
             log(2, *DONE_TWO, ("01:30", "任务开始: 停止任务")), True, True),
            ("", "带 emoji 停止任务 + Windows CRLF：同样通过",
             log(2, *DONE_TWO, ("01:30", "任务开始: 🛑 停止任务")).replace("\n", "\r\n"), True, True),
            ("\n[2. 反假绿：只跑完 1/2 就被停止任务收尾，停止任务不顶替计划完成数]", "1/2 + 停止任务完成：不算全完；maaend_checks 照常判失败",
             log(2, ("00:01", "任务开始: 🎁赠送干员礼物"), ("01:00", "任务完成: 🎁赠送干员礼物"),
                 ("01:05", "任务开始: 停止任务"), ("01:06", "任务完成: 停止任务")), False, False),
            ("\n[3. 含空格任务名按整名匹配（与 _maaend_cut_short 一致）]", "含空格任务全完成 + 停止任务：认出已全完且不报警",
             log(2, ("00:01", "任务开始: ⚔️ 协议空间 A"), ("01:00", "进入协议空间成功"), ("02:00", "任务完成: ⚔️ 协议空间 A"),
                 ("02:01", "任务开始: ❌ 关闭游戏（PC）"), ("02:10", "任务完成: ❌ 关闭游戏（PC）"), ("02:30", "任务开始: 停止任务")),
             True, True),
            ("", "同前缀不同后缀任务 B 未结束：不算全完",
             log(1, ("00:01", "任务开始: ⚔️ 协议空间 A"), ("01:00", "任务完成: ⚔️ 协议空间 A"), ("02:00", "任务开始: ⚔️ 协议空间 B")),
             False, None),
            ("", "开始「自动采集 谷地」却只结束「自动采集 武陵」：不算全完",
             log(1, ("00:01", "任务开始: 自动采集 谷地"), ("01:00", "任务完成: 自动采集 武陵")), False, None)):
        if head:
            print(head)
        got = outcome.maaend_no_self_exit(text, own_log=True)
        if quiet is not None:
            got = (got, outcome.summarize(outcome.maaend_checks(text, [], own_log=True), "MaaEnd") is None)
        check(label, got, exits if quiet is None else (exits, quiet))


if __name__ == "__main__":
    sys.exit(run_parts([_part_mc28_task_trail, _part_mc28_one_alarm, _part_maaend_checks, _part_maaend_dir_resolve,
                        _part_maaend_logged_out_and_agreement, _part_maaend_recovered, _part_maaend_reenable,
                        _part_maaend_stopped_between_tasks, _part_maaend_stub_record, _part_maaend_bagfull,
                        _part_maaend_close_game_wrapup, _part_maaend_collect_items_v236, _part_maaend_farm_drops,
                        _part_unreachable_evidence, _part_unreachable_note_pushed_now, _part_combat_shot_cache_lock,
                        _part_slice_l_maaend_no_exit_stop_and_spaces]))
