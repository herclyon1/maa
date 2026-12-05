"""MAA collector, login reachability, cross-game outcome verification, and game-log error checks."""
from __future__ import annotations

# ruff: noqa: PLC0415
import json
import logging
import os
import sys
import tempfile
import types
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
RELAY = HERE.parent
sys.path[:0] = [str(HERE), str(RELAY)]
from _fakes import Grab2, Notes3, _LogGrab, _NoSource, _Resp2, _Stub  # noqa: E402
from _parts import check, fails, fx_dir, mas_queue, mas_script, require, run_parts, tmpdir, write_mas_yaml  # noqa: E402

_SHARED = (check, fails, fx_dir, require, tmpdir)


def _fx(*parts) -> Path:
    return fx_dir(HERE, "fixtures").joinpath(*parts)


def _stub_pywin32():
    """service.py imports pywin32 at module scope: stub what is missing so its helpers import anywhere."""
    for name in ("win32serviceutil", "win32service", "win32event", "win32api", "win32con", "win32file",
                 "servicemanager", "win32process", "win32security", "win32ts", "win32profile", "wmi", "pythoncom"):
        sys.modules.setdefault(name, _Stub(name))


class _Notes:
    """A notifier that keeps (title, body, alert) and answers `answer` ([] when not given)."""
    def __init__(self, answer=None):
        self.sent, self._answer = [], answer

    def send(self, title, body="", **kw):
        self.sent.append((title, body, kw.get("alert", False)))
        return [] if self._answer is None else self._answer


def _relay_env(automas: bool = True) -> tuple[Path, Path]:
    """A temp AUTO-MAS / history / state tree in the environment, every outside push channel blank."""
    tmp = tmpdir()
    am = tmp / ("AUTO-MAS" if automas else "nowhere")
    if automas:
        (am / "config").mkdir(parents=True)
        for name in ("QueueConfig.json", "ScriptConfig.json"):
            (am / "config" / name).write_text('{"instances": []}', encoding="utf-8")
    (tmp / "history").mkdir()
    os.environ.update(ARK_HISTORY_DIR=str(tmp / "history"), ARK_AUTOMAS_DIR=str(am), ARK_STATE_DIR=str(tmp / "state"),
                      SERVERCHAN_KEY="", WECOM_CORPID="", WECOM_SECRET="", WECOM_BOT_URL="", ARK_PHONE_TOPIC="")
    return tmp, am


def _history_db(base: Path, rows: list[tuple]) -> Path:
    """AUTO-MAS's data/history.db under `base` holding `rows`; returns base/history."""
    import sqlite3
    (base / "data").mkdir(parents=True, exist_ok=True)
    (base / "history").mkdir(parents=True, exist_ok=True)
    db = base / "data" / "history.db"
    db.unlink(missing_ok=True)
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE records (id TEXT PRIMARY KEY, time TEXT NOT NULL, timestamp REAL NOT NULL, "
                "date TEXT NOT NULL, username TEXT NOT NULL, script_name TEXT NOT NULL, status TEXT NOT NULL, "
                "message TEXT NOT NULL, data TEXT NOT NULL, log_path TEXT, log_text_fallback TEXT, "
                "storage_errors TEXT NOT NULL)")
    con.executemany("INSERT INTO records VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    con.commit()
    con.close()
    return base / "history"


def _write(p: Path, text: str) -> Path:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


def _part_activity_topup():
    """A waveplate-short daily activity is topped up by the evening shift (features/makeup/activity.py)."""
    import ark_relay.core.engine as _engine
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features import activity, makeup, outcome
    MORNING = """\
2026-10-23 09:28:35,899 INFO TaskExecutor BaseWWTask:当前体力大于等于双倍, 99 >= 80
2026-10-23 09:28:40,123 INFO TaskExecutor BaseWWTask:current stamina: 19 not enough to continue
2026-10-23 09:28:44,124 INFO TaskExecutor ForgeryTask:used all stamina
2026-10-23 09:29:13,332 INFO TaskExecutor DailyTask:活跃奖励：活跃度 80
2026-10-23 09:29:22,684 INFO TaskExecutor DailyTask:活跃奖励：领完核对通过（活跃度 80，已领 20、40、60、80，各档对勾分 20:0.97，40:0.93，60:0.98，80:0.96，100:0.49）
"""

    def at(hh, mm, day=23):
        return datetime(2026, 10, day, hh, mm, tzinfo=SERVER_TZ)

    def setup():
        root = tmpdir()
        write_mas_yaml(root, queues=[
            mas_queue(q, {"Name": name, "TimeEnabled": True}, times=[("t" + q, {"Enabled": True, "Time": t})],
                      items=[("i" + q, {"ScriptId": sid})])
            for q, name, t, sid in (("q1", "早班", "2000-01-01T01:00:00Z", "okww"),
                                    ("q2", "晚班", "2000-01-01T13:30:00Z", "maa"))])
        group = []
        eng = types.SimpleNamespace(
            cfg=types.SimpleNamespace(state_dir=tmpdir(), automas_dir=root),
            notifier=types.SimpleNamespace(
                send_group=lambda t, b: (group.append((t, b)), [])[1],
                send=lambda t, b, alert=False: (group.append(("ALARM " + t if alert else t, b)), [])[1]))
        return eng, group

    def rec(run_id, start=(9, 18), end=(9, 30)):
        return types.SimpleNamespace(script="OK-WW", run_id=run_id, started=at(*start), finished=at(*end))

    def oks(cs):
        return [c.ok for c in cs if c.label == activity.LABEL]

    def morning(eng, r, text=MORNING, log=MORNING):
        cs = outcome.daily_reward_checks(log)
        activity.morning(eng, r, text, cs)
        return cs

    def alarms(group):
        return [b for t, b in group if t.startswith("ALARM")]

    eng, group = setup()
    checks = outcome.daily_reward_checks(MORNING)
    check("没改之前：活跃这一项是没干完", oks(checks), [False])
    activity.morning(eng, rec("OK-WW-05-16-50"), MORNING, checks)
    item = next(c for c in checks if c.label == activity.LABEL)
    check("这一项不再算没干完（不进「这一轮没干完」）", item.ok, True)
    check("账上写着早班几分、晚班几点补", ("早班 80 分" in item.detail, "21:30" in item.detail), (True, True))
    check("整轮判下来没有没干完的项", outcome.summarize(checks, "OK-WW"), None)
    check("群里说了一声（通知，不是报警）", [t for t, _ in group], ["🔁 鸣潮早班活跃没满，晚班补"])
    check("那一声里有分数和晚班时刻", ("80 分" in group[0][1], "21:30" in group[0][1], "晚班还没满会再报" in group[0][1]), (True, True, True))
    check("记下了晚班的时刻", activity.read(eng.cfg.state_dir, "2026-10-23").get("due", "")[11:16], "21:30")
    checks2 = morning(eng, rec("OK-WW-05-16-50"))
    check("同一条记录再判一次（重放）：群里不再说第二遍", len(group), 1)
    check("…而且已经记过的这一天，再短就照常算没干完", oks(checks2), [False])
    for label, r, text, log in (
            ("日志里没说波片用完 → 还是没干完、群里不说", rec("r2"), "活跃奖励：活跃度 80",
             "2026-10-23 09:29:13,332 INFO TaskExecutor DailyTask:活跃奖励：活跃度 80\n"),
            ("晚班之后才短（今天没有下一班）→ 照常报", rec("r3", (21, 30), (21, 45)), MORNING, MORNING)):
        e, g = setup()
        check(label, (oks(morning(e, r, text, log)), g), ([False], []))

    sent, blocked = [], {"why": ""}
    makeup._dispatch = lambda script: (sent.append(script), (True, "脚本「OK-WW」已单独开跑"))[1]
    makeup._blocked = lambda e, now: blocked["why"]
    _engine.forget_scripts_cache = lambda: None
    WAIT = "鸣潮活跃晚班补还没完"
    check("21:30 之前：不派", activity.maybe_run(eng, at(12, 0)), False)
    check("21:30 之前：关机和日报不等它（早班照常关机）", activity.holding(eng, at(12, 0)), "")
    check("醒来的时刻是 21:30", activity.next_moment(eng.cfg.state_dir, at(12, 0))[0], at(21, 30))
    check("21:30 到了：关机和日报等它", activity.holding(eng, at(21, 31)), WAIT)
    blocked["why"] = "队列「晚班」还差 MAA"
    check("晚班 MAA 还在跑：先不派", (activity.maybe_run(eng, at(21, 31)), sent), (False, []))
    blocked["why"] = ""
    check("跑完空闲了：派鸣潮一次", (activity.maybe_run(eng, at(21, 50)), sent), (True, ["OK-WW"]))
    check("派过就不再派", (activity.maybe_run(eng, at(22, 0)), sent), (False, ["OK-WW"]))
    check("还没出结果：继续等", activity.holding(eng, at(22, 0)), WAIT)
    tr = rec("OK-WW-13-50-00", (21, 50), (21, 52))
    tr.transitional = True
    activity.on_record(eng, tr)
    check("audit 11-08 B-07: a 「游戏更新成功，即将重启任务」 record is not the top-up's", activity.holding(eng, at(21, 53)), WAIT)
    activity.on_record(eng, rec("OK-WW-13-50-12", (21, 50), (22, 5)))
    check("补的那一趟记录到了：不再等", activity.holding(eng, at(22, 6)), "")
    check("补完还没满：照常是没干完（「这一轮没干完」报警）", oks(morning(eng, rec("OK-WW-13-50-12", (21, 50), (22, 5)))), [False])
    check("群里没有多出一句「晚班补」", len(group), 1)
    eng4, group4 = setup()
    morning(eng4, rec("r4"))
    makeup._dispatch = lambda script: (False, "调度程序没回应")
    t, results = at(21, 40), []
    for _ in range(3):
        activity.maybe_run(eng4, t)
        results.append(activity.read(eng4.cfg.state_dir, "2026-10-23").get("result"))
        t += timedelta(seconds=activity.RETRY_GAP_S + 1)
    check("前两次记「派不下去」、第三次放手", results, ["couldnt_run", "couldnt_run", "gave_up"])
    check("放手后关机和日报不再等", activity.holding(eng4, t), "")
    a4 = [b for tt, b in group4 if tt.startswith("ALARM ⚠️ 这一轮没干完")]
    check("三次没派下去：报一次警，说清没满和为什么", (len(a4), "80 分" in a4[0], "没派下去" in a4[0]), (1, True, True))
    activity.maybe_run(eng4, t + timedelta(minutes=30))
    check("不重复报", len(alarms(group4)), 1)
    eng5, group5 = setup()
    morning(eng5, rec("r5"))
    makeup._dispatch = lambda script: (True, "ok")
    activity.maybe_run(eng5, at(21, 40))
    late = at(21, 40) + activity.STALE + timedelta(minutes=1)
    check("派了但一直没有记录：过了 STALE 不再等", activity.holding(eng5, late), "")
    activity.maybe_run(eng5, late)
    check("…并且报一次警（派了没记录）", ["还没有这一趟的记录" in b for b in alarms(group5)], [True])
    eng6, group6 = setup()
    morning(eng6, rec("r6"))
    activity.maybe_run(eng6, at(9, 0, day=24))
    check("那晚没开机、第二天才醒：报一次警（晚班没补上）", ["晚班没补上" in b for b in alarms(group6)], [True])


def _part_attempts_streak():
    """「重试 N 次全部失败」 counts the failed streak of this shift, not the whole day."""
    from ark_relay.core.config import RunRecord
    from ark_relay.features import handle as records

    def rec_of(e: dict) -> RunRecord:
        return RunRecord(run_id=e["run_id"], script=e["script"], user=e["user"], ok=e["ok"],
                         started=datetime.fromisoformat(e["started"]), finished=datetime.fromisoformat(e["finished"]),
                         failed_tasks=list(e["failed_tasks"]), raw=dict(e["raw"]), transitional=e["transitional"])

    real = [json.loads(line) for line in _fx("ledger-2026-10-10-maa.jsonl").read_text(encoding="utf-8").splitlines()]
    evening = dict(real[4], ok=False, failed_tasks=["MAA 在完成任务前中止"])
    again = dict(evening, run_id="2026-10-10/arknights/MAA-18-10-00",
                 started="2026-10-10T22:10:00+08:00", finished="2026-10-10T22:11:00+08:00")
    healed = dict(real[2], run_id="2026-10-10/arknights/MAA-05-10-00", ok=True, failed_tasks=[],
                  started="2026-10-10T09:10:00+08:00", finished="2026-10-10T09:30:00+08:00")
    with tempfile.TemporaryDirectory() as td:
        for label, rows, r, want in (
                ("the real morning alarm: MAA-05-02-18 -> 3", real, real[2], 3),
                ("evening failure -> 1, not 5 (the morning and a person's run are not its tries)", real[:4] + [evening], evening, 1),
                ("failure after the 21:30 success -> 1", real + [again], again, 1),
                ("morning healed later -> 3", real, real[0], 3),
                ("a retry that got through counts as the last try: three failures and the success -> 4",
                 real[:3] + [healed] + real[3:], real[0], 4)):
            eng = types.SimpleNamespace(cfg=types.SimpleNamespace(automas_dir=None, state_dir=td),
                                        state=types.SimpleNamespace(read_ledger=lambda day, rows=rows: rows))
            check(label, records._attempts(eng, rec_of(r), "2026-10-10"), want)


def _part_claim_no_claim_gate():
    """The claim patch must never spend waveplates while the 4-cost echo farm runs."""
    from ark_relay.features import echofarm, okww_overlay

    class FarmEchoTask:
        def incr_drop(self, dropped):
            self.events.append("upstream-incr")

        def handle_claim_button(self):          # upstream's own: ESC, i.e. 取消
            self.events.append("upstream-esc")
            return True

    mods = {"src": types.ModuleType("src"), "src.task": types.ModuleType("src.task"),
            "src.task.FarmEchoTask": types.SimpleNamespace(FarmEchoTask=FarmEchoTask)}
    saved = {k: sys.modules.get(k) for k in mods}
    sys.modules.update(mods)
    ns = {}
    exec(compile(okww_overlay.source_text(), "ark_overrides.py", "exec"), ns)
    ns["_install_claim"]()
    for k, v in saved.items():
        if v is None:
            sys.modules.pop(k, None)
        else:
            sys.modules[k] = v

    class Task(FarmEchoTask):
        """Inside the weekly realm right after a fight: everything the claim would touch."""
        def __init__(self, boss="Weekly Challenge"):
            self.events, self._in_realm = [], True
            self.config = {"Teleport to Boss": boss}
            for name in ("in_world", "walk_to_treasure", "pick_f", "click_dialog_right_button", "ocr",
                         "send_key", "back", "click", "teleport_to_configured_boss_and_prepare"):
                setattr(self, name, (lambda n: lambda *a, **kw: self.events.append(n))(name))
            self.in_world = lambda: False
            self.wait_until = lambda cond, **kw: cond()
            self.find_treasure_icon = lambda: True
            self.log_info = lambda msg: self.events.append(f"log:{msg}")

    def flagged(call):
        flag.write_text("farming 4c echoes\n", encoding="utf-8")
        try:
            t = Task()
            getattr(t, call)(*(() if call == "handle_claim_button" else (True,)))
        finally:
            flag.unlink()
        return t

    def acts(t):
        return [e for e in t.events if not e.startswith("log:")]

    flag = tmpdir() / "ark-okww-farm.no-claim"
    ns["NO_CLAIM"] = str(flag)
    t = flagged("incr_drop")
    check("刷声骸时先记一行掉落的主词条", [e for e in t.events if e.startswith("log:刷声骸掉落：")][:1] != [], True)
    check("上游的掉落计数照跑", acts(t)[:1], ["upstream-incr"])
    check("没走去结晶、没按 F、没点确认、没重进", acts(t)[1:], [])
    check("挂着标记时领奖弹窗照上游按 ESC（取消），不点确认", flagged("handle_claim_button").events, ["upstream-esc"])
    t = Task()
    t.ocr = lambda *a, **kw: []
    t.box_of_screen = lambda *a: None
    t.sleep = lambda s: None
    t.screenshot = lambda name: t.events.append(f"shot:{name}")
    t.log_error = lambda msg, notify=False: t.events.append(f"err:{msg}")
    stopped_not_opened = False
    try:
        t.incr_drop(True)
    except ns["_ArkStop"]:
        stopped_not_opened = True
    check("摘掉标记：同一圈会去结晶按 F（闸真的是那个文件）", acts(t)[1:3], ["walk_to_treasure", "pick_f"])
    check("按 F 后两次都没弹出领奖框：留图报群停机、不再静默放走也不重进",
          (stopped_not_opened, "shot:weekly_claim_not_opened" in t.events,
           any(e.startswith("err:周本领奖：") for e in t.events), "teleport_to_configured_boss_and_prepare" in t.events),
          (True, True, True, False))
    name = Path(echofarm.NO_CLAIM.replace("\\", "/")).name
    check(f"中继写的路径和改动文件读的路径是同一个（{name}）", Path(okww_overlay.source_text().split('NO_CLAIM = "')[1].split('"')[0]).name, name)
    for call, want in (("incr_drop", ["upstream-incr"]), ("handle_claim_button", ["upstream-esc"])):
        t = Task(boss="Boss Challenge")
        getattr(t, call)(*(() if call == "handle_claim_button" else (True,)))
        check(f"强敌（Boss Challenge）：{call} 只跑上游", t.events, want)
    src = Path(echofarm.__file__).read_text(encoding="utf-8")
    check("中继刷强敌写的是 Boss Challenge", '"Boss Challenge"' in src)
    # A weekly-boss farm writes Weekly Challenge: the marker must be up before OK-WW starts, on the one start path.
    check("刷周本也是先挂标记再启动（同一个 start）", 0 <= src.index("_set_no_claim(True)") < src.index("ok, why = _launch()"))


def _part_drops():
    """MAA's drop blocks carry a running total per stage: take the last block per stage, sum across stages."""
    import time
    from ark_relay.core import collector
    from ark_relay.features import collector_maa

    def ts(hhmmss: str, rest: str) -> str:
        return f"[2026-08-15 {hhmmss}.091][INF][TaskQueueViewModel]     <2> {rest}"

    def drop(hhmmss, stage, *lines):
        return [ts(hhmmss, f"{stage} 掉落统计: "), *lines]

    def parse(*lines: str) -> dict:
        return collector.parse_maa_log(_write(tmpdir() / "run.log", "\n".join(lines)))

    DONE = ts("09:11:00", "完成任务: 理智作战")
    for name, lines, want in (
            ("the real format parses at all",
             [ts("09:04:12", "开始行动 1~6 次, -72理智"), *drop("09:06:29", "TO-5", "龙门币 : 864 (+864)"),
              ts("09:06:58", "完成任务: 理智作战")],
             {"stages": ["TO-5"], "drop_statistics": {"龙门币": 864}, "sanity_spent": 72}),
            ("one stage, two batches: last block, 次数 and sanity summed",
             [ts("09:04:12", "开始行动 1~10 次, -120理智"),
              *drop("09:25:00", "TO-5", "龙门币 : 1440 (+1440)", "技巧概要·卷2 : 2 (+2)", "当前次数 : 10"),
              ts("09:26:00", "开始行动 11~17 次, -84理智"),
              *drop("09:45:00", "TO-5", "龙门币 : 2448 (+1008)", "技巧概要·卷2 : 4 (+2)", "当前次数 : 7"), DONE],
             {"drop_statistics": {"龙门币": 2448, "技巧概要·卷2": 4}, "run_times": 17, "stages": ["TO-5"],
              "sanity_spent": 204}),
            ("two different stages: per stage, summed across",
             [*drop("21:32:00", "剿灭作战", "龙门币 : 500 (+500)", "当前次数 : 1"), ts("21:34:00", "完成任务: 剿灭作战"),
              *drop("22:10:00", "1-7", "龙门币 : 2448 (+2448)", "当前次数 : 17"), DONE],
             {"drop_statistics": {"龙门币": 2948}, "stages": ["剿灭作战", "1-7"], "run_times": 18}),
            ("two stages, two batches each: 500 + 2448",
             [*drop("09:00:00", "剿灭作战", "龙门币 : 300 (+300)"), *drop("09:05:00", "剿灭作战", "龙门币 : 500 (+200)"),
              *drop("09:10:00", "1-7", "龙门币 : 1000 (+1000)"), *drop("09:20:00", "1-7", "龙门币 : 2448 (+1448)"), DONE],
             {"drop_statistics": {"龙门币": 2948}}),
            ("a timestamped line closes the block: a stray line after it is ignored",
             [*drop("09:10:00", "1-7", "龙门币 : 1000 (+1000)"), DONE, "龙门币 : 9999 (+8999)"],
             {"drop_statistics": {"龙门币": 1000}}),
            ("medicine used",
             [ts("09:04:03", "已使用理智药 1(+1)"), *drop("09:10:00", "1-7", "龙门币 : 1000 (+1000)"), DONE],
             {"medicine_used": 1}),
            ("no drops at all: no key", [ts("21:30:00", "开始任务"), ts("21:31:00", "任务完成")],
             {"drop_statistics": "absent"})):
        out = parse(*lines)
        check(name, {k: out.get(k, "absent") for k in want}, want)

    # MAA's ~9000-character 「Request body:」 lines: parsed fast, same result.
    real = fx_dir(HERE, "replay").joinpath("2026-09-07", "arknights", "MAA-05-03-55.log").read_text(
        encoding="utf-8", errors="replace")
    body = max(real.splitlines(), key=len)
    check("the real line is a long Request body", (len(body) > 9000, "Request body:" in body), (True, True))
    for label, text, limit, want in (
            ("one such line: nothing, in well under 0.1 s", body, 0.1, ({}, [], 0, 0, 0)),
            ("the whole file: same stages, drops, sanity and runs as before, in under a second", real, 1.0,
             ({"SR-5": {"龙门币": 720, "旧磁带": 60, "糖": 4, "装置": 2, "倒吊人": 1}}, ["SR-5"], 60, 0, 5)),
            ("a drop block after such a line still parses, fast",
             body + "\n" + ts("09:06:29", "TO-5 掉落统计: ") + "\n龙门币 : 864 (+864)\n" + ts("09:06:58", "完成任务: 理智作战"),
             0.1, ({"TO-5": {"龙门币": 864}}, ["TO-5"]))):
        t0 = time.perf_counter()
        got = collector_maa._maa_scan_lines(text)
        check(label, (got[:len(want)], time.perf_counter() - t0 < limit), (want, True))


def _part_episodes():
    """False alarms of the 2026-09-02 morning: MaaEnd unreachable shape, update-restart episodes, the daily report."""
    from ark_relay.core import collector, ledger as core
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features import maintenance as efstatus

    def maaend_log(gap_s=20, done_at=None, n=4):
        t = datetime(2026, 9, 2, 9, 56, 23)
        out = []
        for i, nm in enumerate(["🎁赠送干员礼物", "🔧装备制造", "🤝拜访好友", "🎁基建任务", "🛍️信用点购物"][:n]):
            out.append(f"[{t:%Y-%m-%d %H:%M:%S}.249] 任务开始: {nm}")
            t += timedelta(seconds=gap_s)
            out.append(f"[{t:%Y-%m-%d %H:%M:%S}.717] 任务{'完成' if done_at == i else '失败'}: {nm}")
        out += [f"[{t:%Y-%m-%d %H:%M:%S}.145] 任务开始: ⛔ 结束进程", f"[{t:%Y-%m-%d %H:%M:%S}.595] 任务失败: ⛔ 结束进程"]
        return "\n".join(out)
    for label, kw, want in (("今天的形状 → 进不了游戏", {}, True), ("有一个完成 → 不是", {"done_at": 1}, False),
                            ("每个卡 5 分钟 → 不是（那是真故障）", {"gap_s": 300}, False), ("只败 2 个 → 不够数", {"n": 2}, False)):
        check(label, collector.maaend_unreachable(maaend_log(**kw)), want)
    check("结束进程那条不算", "结束进程" in maaend_log(), True)
    # The shape is not proof: the parser records the shape; handle._confirm_unreachable sets the flag on official evidence.
    raw = collector.parse_maaend_log(_write(tmpdir() / "MaaEnd-09-56-23.log", maaend_log()))
    check("解析只记形状、不直接判进不了游戏", (raw.get("maaend_unreachable_shape"), "maaend_unreachable" in raw), (True, False))

    def ent(run_id, script, hh, mm, dur, ok, transitional=False, raw=None, failed=None):
        st = datetime(2026, 9, 2, hh, mm, tzinfo=SERVER_TZ)
        return {"run_id": run_id, "script": script, "user": "u", "ok": ok, "started": st.isoformat(),
                "finished": (st + timedelta(minutes=dur)).isoformat(), "duration_known": True,
                "transitional": transitional, "failed_tasks": failed or ([] if ok else ["x"]), "raw": raw or {}}
    unreach = {"maaend_unreachable": True}
    today = [ent("maa", "MAA", 9, 0, 17, True), ent("ww1", "OK-WW", 9, 18, 1, False, transitional=True),
             ent("ww2", "OK-WW", 9, 20, 7, False, failed=["OK-WW 流程产生错误，请检查游戏状态"]),
             ent("ww3", "OK-WW", 9, 28, 13, True), ent("ef1", "MaaEnd", 9, 42, 6, False, raw=unreach),
             ent("ef2", "MaaEnd", 9, 49, 6, False, raw=unreach), ent("ef3", "MaaEnd", 9, 56, 5, False, raw=unreach)]
    k = core.episode_kinds(today)
    check("更新重启那条 update、紧跟的真实失败不被洗白、成功那条不标、终末地三条都是维护",
          [k.get(x) for x in ("ww1", "ww2", "ww3", "ef1", "ef2", "ef3")], ["update", None, None] + ["maintenance"] * 3)
    title, body = core.format_daily("2026-09-02", today)
    check("含真实失败时不误标全绿（中性标题）", title, "📋 09-02 · 今日日报")
    pure_title, _ = core.format_daily("2026-09-02", [x for x in today if x["run_id"] != "ww2"])
    check("无真实失败（仅更新重启+维护跳过）标维护日跳过其余全绿", "维护日跳过，其余全绿 ✅" in pure_title, True)
    check("日报：没有 ❌、更新重启过渡行不进、终末地画 3 个 ⏸、不含「不算失败」、有维护说明",
          ("❌" in body, body.count("↪️ 鸣潮"), body.count("⏸ 终末地"), "不算失败" in body, "维护" in body),
          (False, 0, 3, False, True))
    for change, files in (("anticheat", ["AntiCheatExpert\\pld.dat"]), ("none", []),
                          ("patch", ["Content\\Paks\\pakchunk0.pak"]), ("unknown", [])):
        ace = [ent("w1", "OK-WW", 9, 20, 1, False, transitional=True,
                   raw={"okww_restart_dialog": True, "okww_client_change": change, "okww_client_files": files}),
               ent("w2", "OK-WW", 9, 22, 15, True)]
        tech: list = []
        _, bace = core.format_daily("2026-09-12", ace, tech=tech)
        check(f"重启弹窗：{change} 换了的文件只进技术日志；日报不塞不算失败/没查到/多半",
              (all(f in " ".join(tech) for f in files), any(f in bace for f in files),
               "不算失败" not in bace and "没查到" not in bace and "多半" not in bace), (True, False, True))

    soft = [ent("m", "MAA", 9, 0, 17, True), ent("s", "MaaEnd", 9, 28, 50, False, failed=["应急理智加强剂", "自动采集"],
            raw={"maaend_collect_done": 13, "maaend_collect_total": 15, "maaend_collect_failed": ["路线15：红矛叶", "路线16：协议纹石"]})]
    check("终末地只差自动采集 / 应急理智加强剂：不再分成 soft", core.episode_kinds(soft).get("s"), None)
    tech_soft: list = []
    ts, bs = core.format_daily("2026-09-03", soft, tech=tech_soft)
    check("标题不误标全绿，也不塞失败报错词", ts, "📋 09-03 · 今日日报")
    check("日报不含 ❌ 与失败项（细节已记技术日志、真错由群告警汇报）",
          ("❌" not in bs and "失败于" not in bs and "没走通" not in bs, any("路线15：红矛叶" in x for x in tech_soft)), (True, True))
    check("不再写「不算失败」「上游问题」", ("不算失败" in bs, "上游问题" in bs, "个别上游项" in ts), (False, False, False))
    md = [ent("u", "MAA", 9, 0, 17, False, failed=["开始唤醒"], raw={"maintenance_day": True})]
    check("更新日的明日方舟失败仍归为真失败（不标 maintenance），日报中性标题不误标全绿",
          (core.episode_kinds(md), core.format_daily("2026-09-03", md)[0]), ({}, "📋 09-03 · 今日日报"))
    real = [ent("a", "OK-WW", 9, 18, 7, False), ent("b", "OK-WW", 9, 28, 13, True)]
    check("真故障不能被顺手洗白：没有更新重启的失败→不是插曲", core.episode_kinds(real), {})
    t2, b2 = core.format_daily("2026-09-02", real)
    check("有真失败的一天日报不误标全绿，也不把失败词塞进日报", (t2, "❌" not in b2), ("📋 09-02 · 今日日报", True))
    check("更新重启后最终没成功→仍是失败", core.episode_kinds(
        [ent("a", "OK-WW", 9, 18, 1, False, transitional=True), ent("b", "OK-WW", 9, 20, 7, False)]), {})

    data = json.loads(_fx("ef_bulletin_2026-09-02.json").read_text(encoding="utf-8"))
    check("官方公告：认出今天 10:00 版本更新", efstatus.update_hint(datetime(2026, 9, 2, 10, 30, tzinfo=SERVER_TZ), fetch=lambda: data),
          "官方公告：今天 09:00 「雪凇幽梦」版本更新")
    check("别的日子→空", efstatus.update_hint(datetime(2026, 9, 3, 10, 30, tzinfo=SERVER_TZ), fetch=lambda: data), "")
    check("接口挂了→空不炸", efstatus.update_hint(fetch=lambda: (_ for _ in ()).throw(OSError())), "")


def _part_flush_waits_own_script():
    """A held failure alarm waits only for its own script, never for the whole queue."""
    _relay_env()
    from ark_relay.core import engine as eng
    from ark_relay.core.config import SERVER_TZ, Config, RunRecord
    from ark_relay.core.ledger import State

    def snap(okww, maaend):
        """The runtime-snapshot read on the machine at 2026-10-01 16:11, two statuses swapped in."""
        def s(name, user, status):
            return {"info": {"name": name, "status": status, "userList": [{"name": user, "status": status}]}}
        return {"tasks": [{"taskId": "8f47a684", "mode": "AutoProxy", "stopping": False, "task": {"scripts": {
            "order": [{"uid": "s0"}, {"uid": "s1"}, {"uid": "s2"}],
            "data": {"s0": s("MAA", "arknights", "完成"), "s1": s("OK-WW", "wuwa", okww), "s2": s("MaaEnd", "endfield", maaend)}}}}],
            "scheduledScripts": []}

    TODAY = snap("异常", "运行")

    def okww_rounds():
        """That day's three rounds: two hours each, written together at 15:23:06."""
        return [RunRecord(run_id=run_id, script="OK-WW", user="wuwa", started=datetime(2026, 10, 1, *a, tzinfo=SERVER_TZ),
                          finished=datetime(2026, 10, 1, *b, tzinfo=SERVER_TZ), ok=False, failed_tasks=["OK-WW 运行超时"], raw={})
                for run_id, a, b in (("2026-10-01/wuwa/OK-WW-05-18-20", (9, 18), (11, 20)),
                                     ("2026-10-01/wuwa/OK-WW-07-20-22", (11, 20), (13, 21)),
                                     ("2026-10-01/wuwa/OK-WW-09-21-22", (13, 21), (15, 23)))]

    def build(snapshot, flush=True):
        cfg = Config()
        cfg.state_dir = tmpdir()
        e = eng.Engine(cfg, source=_NoSource(), state=State(cfg.state_dir), notifier=_Notes(False))
        # The queue-wide check answers truthfully (MaaEnd running -> busy), as on the machine
        e._scripts_running = lambda: True if snapshot is None else eng._judge_snapshot(snapshot)
        eng._automas_snapshot = lambda: snapshot
        for r in okww_rounds():
            e._pending[(r.script, r.user)] = r          # a later round replaces the earlier one, as in _hold_for_retry
        if flush:
            e._flush_pending()
        return e

    real_win, real_snapshot = eng.config.IS_WINDOWS, getattr(eng, "_automas_snapshot", None)
    try:
        eng.config.IS_WINDOWS = True
        e = build(TODAY)
        alarms = [t for t, _, alert in e.notifier.sent if alert]
        check("10-01 回放：OK-WW 已「异常」、MaaEnd 还在跑 → 推了一条 OK-WW 的真报警、从待推里拿掉",
              (len(alarms), any("OK-WW" in t or "鸣潮" in t for t in alarms), dict(e._pending)), (1, True, {}))
        for label, s in (("OK-WW 自己还在重试 → 照旧等它", snap("运行", "等待")),
                         ("OK-WW 排着队还没轮到（等待）→ 也算在跑", snap("等待", "等待")),
                         ("问不到 AUTO-MAS → 退回整条队列的判断，宁可多等", None)):
            e = build(s)
            check(label + "：一条都不推、还在待推里", (e.notifier.sent, list(e._pending)), ([], [("OK-WW", "wuwa")]))

        e = build(TODAY, flush=False)
        second = okww_rounds()[-1]
        second.user, second.run_id = "wuwa2", "2026-10-01/wuwa2/OK-WW-09-21-22"
        e._pending[(second.script, second.user)] = second
        calls = []
        e.notifier.send = lambda title, body="", **kw: (calls.append(title), ["群机器人没回"] if len(calls) == 1 else [])[1]
        e._flush_pending()
        check("audit 11-08 C-03: one alarm that cannot go out does not hold the ones after it",
              (len(calls), list(e._pending)), (2, [("OK-WW", "wuwa")]))

        empty = {"tasks": [{"task": {"scripts": {"order": [], "data": {}}}}]}
        for label, s, name, want in (("MaaEnd 运行 → MaaEnd 在跑", TODAY, "MaaEnd", True),
                                     ("OK-WW 异常 → OK-WW 不在跑", TODAY, "OK-WW", False),
                                     ("MAA 完成 → MAA 不在跑", TODAY, "MAA", False),
                                     ("刚派下去没状态 → 当作在跑", empty, "OK-WW", True),
                                     ("没有任务 → 不在跑", {"tasks": []}, "OK-WW", False)):
            check("只看名字对得上的那一格：" + label, eng._script_unfinished(s, name), want)
    finally:
        eng.config.IS_WINDOWS, eng._automas_snapshot = real_win, real_snapshot


def _part_gathering_route_node_failed():
    """A gathering route whose own Goto / Start node fails is booked as failed, and gets no whole make-up."""
    from ark_relay.core import texts
    from ark_relay.features import collect_retry as cr, collect_watch, makeup, collector_maaend as cm, handle as pushes

    def collector_line(t, node):
        return (f"[2026-11-05 {t}.737] 2026-11-05T{t}+08:00 ERR github.com/MaaXYZ/MaaEnd/agent/go-service/"
                f"common/failurecollector/action.go:60 > FailureCollector subtask failed task={node}")

    LOG = "\n".join([
        "[2026-11-05 11:39:04.400] 任务开始: 🧺自动采集",
        "[2026-11-05 11:39:40.100] 采集纯晶多齿叶",
        "[2026-11-05 11:41:30.200] 采集轻黯石",
        "[2026-11-05 11:43:08.300] 采集轻红柱状菌",
        "[2026-11-05 11:43:56.522] [2026-11-05 11:43:56.497][ERR][Px21872][Tx56783][navigation_state_machine.cpp][L297]"
        "[mapnavigator::NavigationStateMachine::failNavigation] Localization lost beyond timeout (re-acquire failed; "
        "likely shoved off-route into another zone); terminating navigation.",
        collector_line("11:43:56", "AutoCollectValleyIVPinkBolete1Start"),
        "[2026-11-05 11:43:56.884] 采集中黯石",
        collector_line("11:50:06", "AutoCollectValleyIVAuronyx1Start"),
        "[2026-11-05 11:53:34.367] 采集协议纹石（路线2）",
        collector_line("11:53:54", "AutoCollectWulingProtocolith2Start"),
        "[2026-11-05 11:54:57.226] 任务失败: 🧺自动采集",
        "[2026-11-05 11:54:57.394] 任务开始: 📅日常奖励领取",
    ]) + "\n"
    IDS = ["AutoCollectValleyIVPinkBolete1", "AutoCollectValleyIVAuronyx1", "AutoCollectWulingProtocolith2"]
    NAMES = ["采集轻红柱状菌", "采集中黯石", "采集协议纹石（路线2）"]
    CHRYSO, KALK = "AutoCollectValleyIVChrysodendra1", "AutoCollectValleyIVKalkonyx1"
    check("collector_maaend: the routes the failure collector named, in order", cm.collector_failed_routes(LOG), IDS)
    d = tmpdir()
    maaend = d / "maaend"
    zh_json = maaend / "locales" / "interface" / "zh_cn.json"
    zh_json.parent.mkdir(parents=True)
    zh_json.write_bytes(_fx("maaend-2026-10-29", "locales", "interface", "zh_cn.json").read_bytes())
    log = _write(d / "0.log", LOG)
    check("locale: route id -> item", cm.route_items(maaend).get("AutoCollectValleyIVPinkBolete1"), "轻红柱状菌")
    out = cm.parse_maaend_log(log, maaend)
    check("booked failed by locale (the Wuling one by its line), walked 2 of 5 not 5 of 5, ids kept",
          (out.get("maaend_collect_failed"), out.get("maaend_collect_done"), out.get("maaend_collect_total"),
           out.get("maaend_collect_failed_ids")), (NAMES, 2, 5, IDS))
    check("no locale: every one by the line before it", cm.parse_maaend_log(log, None).get("maaend_collect_failed"), NAMES)
    plain = _write(d / "1.log", "\n".join(ln for ln in LOG.splitlines() if "FailureCollector" not in ln) + "\n")
    out1 = cm.parse_maaend_log(plain, maaend)
    check("without failure lines: as before", (out1.get("maaend_collect_failed"), out1.get("maaend_collect_done"),
                                               out1.get("maaend_collect_total")), (None, 5, 5))

    zh = cr._locale(maaend)
    labels = cr.failed_labels_from_locale(zh)
    by_label = cr.route_ids_by_label(zh)
    check("collect_retry.failed_routes", cr.failed_routes(LOG, labels), IDS)
    with_line = LOG.replace("[2026-11-05 11:41:30.200] 采集轻黯石",
                            "[2026-11-05 11:41:30.200] 采集轻黯石\n[2026-11-05 11:42:00.000] 轻黯石采集失败")
    check("a 「…采集失败」 line first, then the collector's", cr.failed_routes(with_line, labels)[:2],
          [KALK, "AutoCollectValleyIVPinkBolete1"])
    summary = ("[2026-11-05 11:00:00.000] 采集轻黯石\n[2026-11-05 11:05:00.000] 采集纯晶多齿叶\n"
               "[2026-11-05 11:06:00.000] 轻黯石采集失败\n[2026-11-05 11:06:01.000] 任务失败: 🧺自动采集\n")
    for label, got, want in (
            ("walked: the two routes before the logout", cr.walked_routes(LOG, by_label, labels), {CHRYSO, KALK}),
            ("a run cut while a route was open: that route not counted",
             cr.walked_routes("\n".join(LOG.splitlines()[:3]) + "\n", by_label), {CHRYSO}),
            ("a 「…采集失败」 summary at the end fails that route by name, not the last one",
             cr.walked_routes(summary, by_label, labels), {CHRYSO})):
        check("collect_retry: " + label, got, want)
    hist = d / "history"
    _write(hist / "r1.log", "\n".join(LOG.splitlines()[:3] + ["[2026-11-05 10:50:00.000] 采集轻红柱状菌",
                                                             "[2026-11-05 11:00:00.000] 任务完成: 🧺自动采集"]))
    _write(hist / "r2.log", LOG)
    check("walked today: the first run's routes count for the second run's failures",
          cr.walked_today([{"script": "MaaEnd", "run_id": "r1"}, {"script": "MaaEnd", "run_id": "r2"}], hist, by_label, None, zh),
          {CHRYSO, KALK, "AutoCollectValleyIVPinkBolete1"})
    check("route_label: a v2.36 route in Chinese; unknown stays the id",
          (cr.route_label("AutoCollectValleyIVPinkBolete1", zh), cr.route_label(IDS[2], zh)), ("采集轻红柱状菌", IDS[2]))

    N = "[INF][Px1][Tx1][EventDispatcher.cpp][L1][MaaNS::EventDispatcher::notify] !!!OnEventNotify!!! [handle=true] "
    FW = "\n".join([
        "[2026-11-05 13:01:10.100]" + N + '[msg=Node.Action.Starting] [details={"action_id":1,"name":"AutoCollectValleyIVChrysodendra1End","task_id":2}]',
        "[2026-11-05 13:02:20.702]" + N + '[msg=Node.PipelineNode.Failed] [details={"focus":null,"name":"AutoCollectWulingProtocolith2Goto","node_id":3}]',
        "[2026-11-05 13:03:00.000]" + N + '[msg=Node.PipelineNode.Failed] [details={"focus":null,"name":"AutoCollectAfterStashBackpack","node_id":4}]'])

    def watched(line):
        m = collect_watch._ROUTE_FAILED.search(line)
        return (m.group(1) or m.group(2)) if m else None

    real_hist = _fx("maaend-2026-11-05", "history-MaaEnd-07-24-54-gathering.log").read_text(encoding="utf-8")
    check("the real 11-05 lines: 15 routes named by the failure collector", len(cm.collector_failed_routes(real_hist)), 15)
    real_out = cm.parse_maaend_log(_write(tmpdir() / "0.log", real_hist), None)
    check("the logged-out attempt: 2 of 17 walked, its first failed route is the one the logout hit",
          (real_out.get("maaend_collect_done"), real_out.get("maaend_collect_total"),
           (real_out.get("maaend_collect_failed") or [""])[0]), (2, 17, "采集轻红柱状菌"))
    real_fw = _fx("maaend-2026-11-05", "maafw-route-node-failed.log").read_text(encoding="utf-8")
    check("judge on the real maafw lines", cr.judge(real_fw, [IDS[2], IDS[0]], "11:00:00"), {IDS[2]: False, IDS[0]: False})
    check("the live watch on the real lines", [watched(x) for x in real_fw.splitlines()],
          ["WulingProtocolith2", None, "ValleyIVPinkBolete1", None])
    check("collect_retry.judge: End passes, a failed Goto fails, a non-route node is ignored",
          cr.judge(FW, [CHRYSO, IDS[2], IDS[1]], "13:00:00"), {CHRYSO: True, IDS[2]: False, IDS[1]: None})
    check("node_lines quotes the failed node",
          "AutoCollectWulingProtocolith2Goto" in cr.node_lines(FW, [IDS[2]], "13:00:00").get(IDS[2], ""), True)
    for label, line, want in (
            ("a failed Goto node", FW.splitlines()[1], "WulingProtocolith2"),
            ("the old Failed node", '[msg=Node.Action.Starting] [details={"name":"AutoCollectRoute10Failed"}]', "Route10"),
            ("v2.36's __…Failed node", '[msg=Node.Action.Starting] [details={"name":"__AutoCollectValleyIVChrysodendra1Failed"}]',
             "ValleyIVChrysodendra1"),
            ("not a route: none", FW.splitlines()[2], None),
            ("ResetFailures is not a failure", '[msg=Node.Action.Starting] [details={"name":"AutoCollectResetFailures"}]', None)):
        check("collect_watch: " + label, watched(line), want)

    def row(run_id, started, result, **kw):
        return dict({"script": "MaaEnd", "user": "endfield", "run_id": run_id, "started": started, "ok": False,
                     "raw": {"maaend_result": result}}, **kw)
    ROWS = [row("MaaEnd-06-22-52", "2026-11-05T10:24:37+08:00", "MaaEnd 部分任务执行失败: 🧺自动采集"),
            row("MaaEnd-07-24-54", "2026-11-05T11:26:30+08:00", "MaaEnd 部分任务执行失败: 🧺自动采集、📅日常奖励领取"),
            row("MaaEnd-08-01-16", "2026-11-05T12:02:51+08:00", "运行超过 120 分钟，已终止")]

    def only(rows, held=ROWS[2]):
        return makeup.maaend_round_only_gathering(lambda day: list(rows), held)

    def broken(day):
        raise OSError("unreadable")
    why = only(ROWS)
    check("makeup: the 11-05 round: no whole make-up, because of the 10:24 attempt, in plain words",
          (why, texts.plain(why)), (texts.makeup_only_gathering("10:24"), []))
    for label, rows, want in (
            ("a round whose complete attempts had more than gathering left: make-up as before", ROWS[1:], ""),
            ("an ok row ends the round: an earlier round's attempt does not count", [dict(ROWS[0], ok=True)] + ROWS[1:], ""),
            ("another account's attempt does not count", [dict(ROWS[0], user="someone")] + ROWS[1:], "")):
        check(label, only(rows), want)
    check("an unreadable ledger: fail-closed refuses whole make-up", makeup.maaend_round_only_gathering(broken, ROWS[2]),
          "账本读不出来，拿不准前面几次是不是只差自动采集")
    check("the held attempt itself left only gathering", only(ROWS[:1], ROWS[0]), texts.makeup_only_gathering("10:24"))
    phrase = pushes._gave_up_phrase("不补跑：" + texts.makeup_only_gathering("10:24"))
    title, head = pushes._unresolved_title_head("终末地", "早班", phrase, "自动采集", "https://example.test/x")
    check("the alarm: 「没干完」, not 「没跑成」: title, first line, then why no whole make-up",
          (title, head.splitlines()[0], head.splitlines()[1]),
          ("⚠️ 终末地早班没干完", "终末地早班跑完了但没干完：自动采集，这一类不整轮补跑（证据包 https://example.test/x）",
           "没补跑：10:24 那一遍除了自动采集，别的都干完了，整轮再跑只会把干完的再做一遍；没走通的采集路线关机前单独补"))
    check("plain words", texts.plain(title + head.replace("https://example.test/x", "")), [])
    check("any other make-up outcome: as before", pushes._unresolved_title_head("终末地", "早班", "补跑也没成", "自动采集", ""),
          (texts.unresolved("终末地", "早班"), texts.unresolved_head("终末地", "早班", "补跑也没成", "自动采集", "")))


def _part_healthcheck_annihilation():
    """The evening health check judges annihilation by the post-hand-over model."""
    import ast
    import time
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features.annihilation import week_key
    SRC = RELAY.parent / "scripts" / "mac" / "lib" / "healthcheck.py"
    ns: dict = {}
    wanted = {"game_week", "annihilation_check"}
    found = [n for n in ast.parse(SRC.read_text(encoding="utf-8")).body if isinstance(n, ast.FunctionDef) and n.name in wanted]
    check("both functions are in healthcheck.py", sorted(n.name for n in found), sorted(wanted))
    exec(compile(ast.Module(body=found, type_ignores=[]), str(SRC), "exec"), ns)
    if "annihilation_check" in ns:
        ac, W = ns["annihilation_check"], "2026-W41"
        for label, switch, data, want in (
                ("on the map, week not done: fine (AUTO-MAS will fight it)", "Annihilation", {"AnnihilationCompletedWeek": "2026-W40"}, True),
                ("on the map, week done: fine", "Annihilation", {"AnnihilationCompletedWeek": W}, True),
                ("Close, week not done: wrong (nothing reopens it)", "Close", {"AnnihilationCompletedWeek": "2026-W40"}, False),
                ("Close, no record at all: wrong", "Close", {}, False),
                ("Close, week done: fine (same rule as the boot alarm)", "Close", {"AnnihilationCompletedWeek": W}, True)):
            check(label, ac({"Annihilation": switch}, data, W)[0], want)
        check("the detail names the value", "'Close'" in ac({"Annihilation": "Close"}, {}, W)[1], True)

    # time.tzset is POSIX only; the game machine runs on Beijing time, so a Windows runner (UTC) leaves this to the Mac.
    if "game_week" in ns and hasattr(time, "tzset"):
        old_tz = os.environ.get("TZ")
        os.environ["TZ"] = "Asia/Shanghai"          # the game machine's clock
        time.tzset()
        try:
            for t in (datetime(2026, 10, 5, 3, 59, tzinfo=SERVER_TZ), datetime(2026, 10, 5, 4, 1, tzinfo=SERVER_TZ),
                      datetime(2026, 1, 7, 12, 0, tzinfo=SERVER_TZ)):
                check(f"its week marker is the relay's (Monday 04:00 reset): {t:%m-%d %H:%M}", ns["game_week"](t.timestamp()), week_key(t))
        finally:
            if old_tz is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = old_tz
            time.tzset()


def _part_kuro_error_code():
    """库街区 answering HTTP 200 with an error code in the body is a failed fetch."""
    import ark_relay.features.banners as _b
    from ark_relay.features import wuwa as P
    ERR = {"code": 1511, "msg": "系统繁忙", "data": None}
    NOW = datetime(2026, 10, 13, 12, 0)

    def raises(fn):
        try:
            fn()
        except P.KuroAnswerProblem as e:
            return str(e)
        except Exception as e:  # noqa: BLE001
            return f"other {type(e).__name__}"
        return ""

    def offline(url, *a, **k):
        raise OSError("offline")

    def warned(run, words):
        g = Grab2()
        _b.log.addHandler(g)
        real = _b._json, _b._text
        try:
            run()
        except Exception:  # noqa: BLE001
            pass
        finally:
            _b._json, _b._text = real
            _b.log.removeHandler(g)
        return [m for lv, m in g.recs if lv == logging.WARNING and words in m] != []

    ok_body = {"code": 200, "data": {"list": []}}
    check("code 200 passes through", P.kuro_checked(ok_body, "x"), ok_body)
    check("no code at all is left to the shape checks", P.kuro_checked({"data": {"list": []}}, "x"), {"data": {"list": []}})
    check("code 1511 raises and names the code", "code=1511" in raises(lambda: P.kuro_checked(ERR, "x")), True)
    check("_kuro_gacha: an error list raises instead of returning None",
          "code=1511" in raises(lambda: P._kuro_gacha("3.7", "某池", NOW, lambda path, payload: ERR)), True)
    posts = {"code": 200, "data": {"list": [{"postTitle": "[某池]角色活动唤取", "postId": "9",
                                             "publishTime": int(datetime(2026, 10, 1).timestamp() * 1000)}]}}
    check("_kuro_gacha: an error post detail raises too", "帖子 9" in raises(
        lambda: P._kuro_gacha("3.7", "某池", NOW, lambda path, payload: posts if path == P._KURO_NEWS else ERR)), True)
    end = []
    check("_wuwa_first_half_end: one WARNING naming the failed notice fetch",
          warned(lambda: end.append(P._wuwa_first_half_end("3.8", NOW, None, _b.Trace.new(), lambda path, payload: ERR, None)),
                 "库街区唤取公告取不到"), True)
    check("_wuwa_first_half_end: no end", end, [None])
    real = _b._json, _b._text
    _b._json, _b._text = (lambda url, *a, **k: ERR if url.endswith("/homepage/getPage") else offline(url)), offline
    try:
        why = raises(lambda: _b._wuwa(NOW, notes={}, trace=_b.Trace.new()))
    finally:
        _b._json, _b._text = real
    check("_wuwa: homepage error body raises (collect records it as not read)", "/wiki/core/homepage/getPage" in why, True)
    home = json.loads(_fx("wuwa_home.json").read_text(encoding="utf-8"))

    def entry_error():
        _b._json = lambda url, *a, **k: (home if url.endswith("/homepage/getPage")
                                         else ERR if url.endswith("/getEntryDetail") else offline(url))
        _b._text = offline
        _b._wuwa(NOW, notes={}, trace=_b.Trace.new())
    check("_wuwa: entry name error body: WARNING 查不到名字", warned(entry_error, "查不到名字"), True)
    td = tmpdir()
    menu = json.dumps([])
    check("update_wuwa_history: an error list raises (update_history reports the step as not done)",
          "code=1511" in raises(lambda: P.update_wuwa_history(td, NOW, get=lambda path, payload: ERR, article_get=lambda u: menu)), True)
    two = {"code": 200, "data": {"list": [{"postTitle": "[甲]角色活动唤取", "postId": "1", "publishTime": 2},
                                          {"postTitle": "[乙]角色活动唤取", "postId": "2", "publishTime": 1}]}}
    good = {"code": 200, "data": {"postDetail": {"postContent": [{"contentType": 1, "content": "甲的正文"}]}}}
    why = raises(lambda: P.update_wuwa_history(td, NOW, article_get=lambda u: menu, get=lambda path, payload: (
        two if path == P._KURO_NEWS else good if payload["postId"] == "1" else ERR)))
    cache = json.loads((td / "banners" / "ww-notices.json").read_text(encoding="utf-8"))
    check("an error post raises; the post fetched before it is kept, the failed one is not cached as empty",
          ("帖子 2" in why, sorted(cache["text"])), (True, ["1"]))


def _part_logfile_silent():
    """A relay.log rotation that keeps failing is said through logging, once per failure streak."""
    import time
    from ark_relay.core import statestore as logfile
    d = tmpdir()
    h = logfile.RelayLogHandler(d / "relay.log", max_bytes=2000, backups=2)
    h.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(name)s  %(message)s", "%m-%d %H:%M:%S"))
    # As in production (the root logger's handler): every ark.* logger, ark.logfile included, reaches it.
    src = logging.getLogger("ark.test_verify_maa")
    lf = logfile._log_logfile
    saved_prop = src.propagate, lf.propagate
    src.propagate = lf.propagate = False
    src.addHandler(h)
    lf.addHandler(h)
    grab = Grab2()
    lf.addHandler(grab)
    real_rotate = h.rotate

    def warnings():
        out = [m for lv, m in grab.recs if lv == logging.WARNING]
        grab.recs.clear()
        return out

    def locked(src_, dst):
        raise PermissionError(32, "being used by another process")

    try:
        h.rotate = locked
        for i in range(60):
            src.warning("held %03d %s", i, "y" * 40)
        w = warnings()
        text = (d / "relay.log").read_text(encoding="utf-8")
        check("rotation keeps failing: one WARNING on ark.logfile saying so; the file has every line and that line",
              (len(w), bool(w) and "轮转没成" in w[0], sum(f"held {i:03d}" in text for i in range(60)), "轮转没成" in text),
              (1, True, 60, True))
        h._retry_at = time.monotonic() - 1
        src.warning("still held")
        check("the retry fails again: no second WARNING in the same streak", warnings(), [])
        h.rotate = real_rotate
        h._retry_at = time.monotonic() - 1
        src.warning("after the lock")
        check("the lock clears: rotated, no WARNING on success", ((d / "relay.log.1").exists(), warnings()), (True, []))
        h.rotate = locked
        for i in range(60):
            src.warning("held again %03d %s", i, "z" * 40)
        check("a new streak -> WARNING again", len(warnings()), 1)
    finally:
        src.removeHandler(h)
        lf.removeHandler(h)
        lf.removeHandler(grab)
        src.propagate, lf.propagate = saved_prop
        h.close()


def _part_logslice_new_year():
    """A relay.log slice across New Year keeps the January lines."""
    import time
    # The window and the stamps are local wall-clock times, so this holds in any zone (tzset is Unix only).
    if hasattr(time, "tzset"):
        os.environ["TZ"] = "Asia/Shanghai"
        time.tzset()
    from ark_relay.features.evidence import slice_log
    d = tmpdir()
    src = _write(d / "relay.log", "12-31 23:40:00 INFO before the window\n12-31 23:55:00 INFO old year\n"
                 "  continuation of the old-year line\n01-01 00:05:00 INFO new year\n01-01 00:30:00 INFO after the window\n")
    out = slice_log(src, (datetime(2026, 12, 31, 23, 50).timestamp(), datetime(2027, 1, 1, 0, 20).timestamp()),
                    d / "out" / "relay.log")
    text = out.read_text(encoding="utf-8") if out else ""
    check("across New Year: the December line inside (with its continuation) and the January line kept, the outside out",
          tuple(w in text for w in ("old year", "continuation", "new year", "before the window", "after the window")),
          (True, True, True, False, False))
    src.write_text("10-12 10:00:00 INFO a\n10-12 11:00:00 INFO b\n", encoding="utf-8")
    out = slice_log(src, (datetime(2026, 10, 12, 10, 30).timestamp(), datetime(2026, 10, 12, 11, 30).timestamp()),
                    d / "out2" / "relay.log")
    check("an ordinary window is unchanged: only the line inside", out.read_text(encoding="utf-8") if out else "", "10-12 11:00:00 INFO b\n")


def _part_main_logfile_silent():
    """relay.log that cannot be created is said once errwatch is listening."""
    import ast
    _stub_pywin32()
    import boot_stages
    from ark_relay import __main__ as relay_main
    root = logging.getLogger()
    saved_handlers, saved_env = root.handlers[:], os.environ.get("ARK_LOG_FILE")
    blocker = _write(tmpdir() / "not-a-dir", "x")
    err_path = blocker / "relay.log"

    def setup(path):
        os.environ["ARK_LOG_FILE"] = str(path)
        relay_main._setup_logging(verbose=False)
        return getattr(relay_main, "log_file_error", lambda: None)()
    try:
        root.handlers.clear()
        check("_setup_logging keeps the OSError when relay.log cannot be created", isinstance(setup(err_path), OSError), True)
        for h in root.handlers:
            h.close()
        root.handlers.clear()
        check("a later good setup clears it", setup(tmpdir() / "relay.log"), None)
    finally:
        for h in root.handlers:
            h.close()
        root.handlers[:] = saved_handlers
        if saved_env is None:
            os.environ.pop("ARK_LOG_FILE", None)
        else:
            os.environ["ARK_LOG_FILE"] = saved_env

    said = []
    grab = type("G", (logging.Handler,), {"emit": lambda self, r: said.append((r.levelno, r.getMessage()))})()
    svc = boot_stages.log
    svc.addHandler(grab)
    try:
        say = getattr(boot_stages, "_say_log_file_problem", None)
        if say is None:
            check("boot_stages has the step", False, True)
        else:
            relay_main._LOG_FILE_ERROR[0] = NotADirectoryError(20, "Not a directory", str(err_path))
            say(svc)
            check("boot_stages says it: one WARNING naming relay.log", [lv for lv, m in said if "relay.log" in m], [logging.WARNING])
            said.clear()
            relay_main._LOG_FILE_ERROR[0] = None
            say(svc)
            check("no error -> nothing said", said, [])
    finally:
        svc.removeHandler(grab)
        if hasattr(relay_main, "_LOG_FILE_ERROR"):
            relay_main._LOG_FILE_ERROR[0] = None

    fn = next(n for n in ast.walk(ast.parse(Path(boot_stages.__file__).read_text(encoding="utf-8")))
              if isinstance(n, ast.FunctionDef) and n.name == "_stage_bootstrap")
    calls = [(n.lineno, ast.unparse(n.func)) for n in ast.walk(fn) if isinstance(n, ast.Call)]
    install = [ln for ln, f in calls if f == "errwatch.install"]
    step = [ln for ln, f in calls if f == "_say_log_file_problem"]
    check("_stage_bootstrap calls it once, after errwatch.install", (len(step), bool(install and step and step[0] > install[0])), (1, True))


def _part_monthcard():
    """Monthly-card reminders (spec BOARD/月卡到期提示-规格.md)."""
    from ark_relay.core.engine import Engine
    from ark_relay.core.notify import route_of
    from ark_relay.features import phone as monthcard
    D = date(2026, 9, 26)

    def last(s, game, today=D):
        return monthcard.status(s, today=today)[game]["最后领取"]

    def bare(s, game, today=D):
        return {k: v for k, v in monthcard.status(s, today=today)[game].items() if k != "登记于"}

    def refused(s, cases):
        for cmd, why in cases:
            before = monthcard.status(s, today=D)
            check(f"拒：{why}；拒后不改", (monthcard.apply(s, cmd, today=D)[0], monthcard.status(s, today=D)), (False, before))

    s = tmpdir()
    check("还剩 X 天：最后领取 = 今天 + X（接受、回执、状态）",
          (monthcard.apply(s, {"game": "明日方舟", "left": 3}, today=D), {g: bare(s, g) for g in monthcard.status(s, today=D)}),
          ((True, "明日方舟月卡：最后一次领取 9 月 29 日（还剩 3 天）"), {"明日方舟": {"最后领取": "2026-09-29", "还剩": 3, "已过期": False}}))
    check("续费：在最后领取日上加 30×N", monthcard.apply(s, {"game": "明日方舟", "add": 2}, today=D)[1], "明日方舟月卡：最后一次领取 11 月 28 日（还剩 63 天）")
    monthcard.apply(s, {"game": "鸣潮", "add": 1}, today=D)
    check("没登记过：买的当天是第 1 天", last(s, "鸣潮"), "2026-10-25")
    monthcard.apply(s, {"game": "终末地", "left": 0}, today=date(2026, 9, 1))
    check("过期后状态", bare(s, "终末地"), {"最后领取": "2026-09-01", "还剩": -25, "已过期": True})
    monthcard.apply(s, {"game": "终末地", "add": 1}, today=D)
    check("过期后续费从今天算", last(s, "终末地"), "2026-10-25")
    check("最后领取日当天续费接着加", monthcard.apply(tmpdir(), {"game": "鸣潮", "left": 0}, today=D)[0], True)
    s2 = tmpdir()
    monthcard.apply(s2, {"game": "鸣潮", "left": 0}, today=D)
    monthcard.apply(s2, {"game": "鸣潮", "add": 1}, today=D)
    check("还剩 0 天续一次 = 今天 + 30", last(s2, "鸣潮"), "2026-10-26")
    p = tmpdir()
    ok, _ = monthcard.apply(p, {"game": "鸣潮", "left": 3, "last": "2026-09-28", "at": "2026-09-25T18:30:00.123Z"}, today=D)
    check("手机算好的日期：隔天才收到也照手机的日期", (ok, last(p, "鸣潮")), (True, "2026-09-28"))
    check("登记于 = 手机登记时间（上海钟、带毫秒）", monthcard.status(p, today=D)["鸣潮"]["登记于"], "2026-09-26T02:30:00.123+08:00")
    ok, msg = monthcard.apply(p, {"game": "鸣潮", "left": 1, "last": "2026-09-20", "at": "2026-09-25T18:00:00Z"}, today=D)
    check("更早的登记（重发晚到）不改，回执说明没改", (ok, last(p, "鸣潮"), msg.endswith("（已有更晚的登记，这条没改）")), (True, "2026-09-28", True))
    monthcard.apply(p, {"game": "鸣潮", "add": 1, "last": "2026-10-28", "at": "2026-09-25T19:00:00Z"}, today=D)
    check("更晚的登记照改", last(p, "鸣潮"), "2026-10-28")
    monthcard.apply(p, {"game": "鸣潮", "add": 1}, today=D)
    check("不带 last 照旧自己算，不带 at 也有登记于", (last(p, "鸣潮"), "登记于" in monthcard.status(p, today=D)["鸣潮"]), ("2026-11-27", True))
    refused(p, ((({"game": "鸣潮", "left": 3, "last": "9-28"}), "日期格式不对"),
                ({"game": "鸣潮", "left": 3, "last": "2029-01-01"}, "日期太远"),
                ({"game": "鸣潮", "left": 3, "at": "昨天"}, "时间看不懂"),
                ({"game": "鸣潮", "left": -1, "last": "2026-09-28"}, "带 last 也照查 left")))
    refused(s, (({"game": "原神", "left": 3}, "不认识的游戏"), ({"game": "明日方舟"}, "两个都没填"),
                ({"game": "明日方舟", "add": 1, "left": 3}, "两个都填"), ({"game": "明日方舟", "add": 0}, "0 次"),
                ({"game": "明日方舟", "add": 13}, "超 12 次"), ({"game": "明日方舟", "left": -1}, "负天数"),
                ({"game": "明日方舟", "left": 401}, "超 400 天"), ({"game": "明日方舟", "left": 2.5}, "小数"),
                ({"game": "明日方舟", "add": True}, "布尔")))
    check("字符串数字照收", monthcard.apply(tmpdir(), {"game": "明日方舟", "left": "3"}, today=D)[0], True)
    n = tmpdir()
    check("提醒：没登记不发", monthcard.due_notice(n, today=D), None)
    monthcard.apply(n, {"game": "明日方舟", "left": 6}, today=D)
    check("还剩 6 天不发", monthcard.due_notice(n, today=D), None)
    monthcard.apply(n, {"game": "明日方舟", "left": 5}, today=D)
    monthcard.apply(n, {"game": "鸣潮", "left": 1}, today=D)
    monthcard.apply(n, {"game": "终末地", "left": 0}, today=date(2026, 9, 20))
    title, body = monthcard.due_notice(n, today=D)
    check("标题、正文按剩余天数排、过期的不在内、走 Server酱", (title, body, route_of(title)),
          ("💳 月卡快到期", "鸣潮月卡还剩 1 天，最后一次领取是 9月27日，记得续费。\n明日方舟月卡还剩 5 天，最后一次领取是 10月1日，记得续费。",
           "info"))
    check("没送到就不算发过：下一轮还给", monthcard.due_notice(n, today=D) is not None, True)
    monthcard.mark_sent(n, today=D)
    check("送到后当天不再发", monthcard.due_notice(n, today=D), None)
    check("第二天再发", monthcard.due_notice(n, today=date(2026, 9, 27)) is not None, True)
    check("最后领取日当天（还剩 0）还发", "鸣潮月卡还剩 0 天" in monthcard.due_notice(n, today=date(2026, 9, 27))[1], True)
    check("全过期后不发", monthcard.due_notice(n, today=date(2026, 10, 2)), None)
    b = tmpdir()
    _write(b / monthcard.FILE, "{坏")
    check("登记文件坏了：状态为空、写入拒绝覆写、坏文件留了副本",
          (monthcard.status(b, today=D), monthcard.apply(b, {"game": "鸣潮", "left": 2}, today=D)[0],
           (b / (monthcard.FILE + ".bad")).read_text(encoding="utf-8")), ({}, False, "{坏"))

    e = tmpdir()
    monthcard.apply(e, {"game": "鸣潮", "left": 2})
    sent, answer = [], [["Server酱"]]
    fake = types.SimpleNamespace(state=types.SimpleNamespace(dir=e),
                                 notifier=types.SimpleNamespace(send=lambda t, b: sent.append(t) or answer[0]))
    Engine._monthcard_notice(fake)
    check("主循环那一步：推了一条", sent, ["💳 月卡快到期"])
    Engine._monthcard_notice(fake)
    check("没送到：下一轮再推", sent, ["💳 月卡快到期"] * 2)
    answer[0] = []
    Engine._monthcard_notice(fake)
    Engine._monthcard_notice(fake)
    check("送到后当天不再推", len(sent), 3)
    os.environ["ARK_STATE_DIR"] = str(tmpdir())
    from ark_relay.features import commands
    check("经手机指令正门：白名单、免确认", "monthcard" in commands.REVERSIBLE, True)
    p2 = tmpdir()
    monthcard.apply(p2, {"game": "终末地", "add": 1, "at": "2026-09-25T15:30:00Z"}, today=D)
    check("不带 last 只带 at（隔夜收到）：按发出那天的上海日期算第 1 天", last(p2, "终末地"), "2026-10-24")


def _part_nofarm_visible():
    """A one-shot switch nobody displays is a switch that gets forgotten."""
    import re
    STATE = tmpdir()
    os.environ["ARK_STATE_DIR"] = str(STATE)
    from ark_relay.core import config, plan
    from ark_relay.core.config import no_stamina_farm
    from ark_relay.features import okww_overlay
    # The relay reads the fixed path the OK-WW override obeys, whatever ARK_STATE_DIR says: point it at a temp file.
    REAL_FLAG = config.NO_STAMINA_FARM_FLAG
    FLAG = tmpdir() / "no-stamina-farm.flag"
    config.NO_STAMINA_FARM_FLAG = str(FLAG)

    def bit():
        return plan._okww_farm_bit({"Which to Farm": "Simulation Domain"}, {"Simulation Domain": "模拟领域"})
    line = bit()
    check("没挂开关时，一切照旧：读出来是没挂、照常预告刷什么、不提那个开关", (no_stamina_farm(), line.startswith("体力刷"), "不刷体力" in line), (False, True, False))
    FLAG.touch()
    line = bit()
    check("挂上开关：读出来是挂着的、不再说在刷什么、说清今天不刷、波片会涨到上限、怎么恢复",
          (no_stamina_farm(), line.startswith("体力刷"), "今天不刷体力" in line, "上限" in line, "关掉这个开关才恢复" in line),
          (True, False, True, True, True))
    FLAG.unlink()
    check("删掉之后自己恢复：读出来又是没挂、预告也回来了", (no_stamina_farm(), bit().startswith("体力刷")), (False, True))
    (STATE / "no-stamina-farm.flag").touch()
    check("ARK_STATE_DIR does not move the flag: a flag under it is not the flag", no_stamina_farm(), False)
    (STATE / "no-stamina-farm.flag").unlink()
    config.NO_STAMINA_FARM_FLAG = REAL_FLAG
    ns = {}
    exec(compile(okww_overlay.source_text(), "ark_overrides.py", "exec"), ns)
    check("the path the OK-WW override reads (source and run value) is NO_STAMINA_FARM_FLAG",
          (re.findall(r'^NO_STAMINA_FLAG = r"([^"]+)"', okww_overlay.source_text(), re.M), ns.get("NO_STAMINA_FLAG")),
          ([config.NO_STAMINA_FARM_FLAG], config.NO_STAMINA_FARM_FLAG))


def _part_refresh_raw_unread():
    """refresh_raw applies the "MAA sanity never read" rule, like bookkeeping does."""
    from ark_relay.core import collector
    D = _fx("refresh-unread-1009")
    out = collector.refresh_raw(json.loads((D / "ledger.jsonl").read_text(encoding="utf-8")), D)
    check("unread after refresh", (out.get("sanity"), out["raw"].get("sanity"), out["raw"].get("sanity_unread")), (None, None, True))


def _part_revive_gates():
    """The revival must not force-kill a window that is legitimately busy."""
    _stub_pywin32()
    from ark_relay.core import winproc
    from ark_relay.features import automas_keeper

    def snap(names):
        rows = [winproc.ProcInfo(pid=i + 1, name=n, exe="", cmdline=(), create_time=1.0) for i, n in enumerate(names)]
        return lambda: (winproc.ProcState.ALIVE if rows else winproc.ProcState.GONE, rows)

    orig_snap = winproc.snapshot
    try:
        for label, s, fn, want in (
                ("安装程序在跑时 _installer_running（否决）", snap(["AUTO-MAS-Setup.exe"]), automas_keeper._installer_running, True),
                ("平时 _installer_running", snap(["explorer.exe"]), automas_keeper._installer_running, False),
                ("探测失败时 _installer_running 答「不知道」(None)", lambda: (winproc.ProcState.UNKNOWN, []),
                 automas_keeper._installer_running, None),
                ("探测失败时 _automas_shell_running 保守取 True", lambda: (winproc.ProcState.UNKNOWN, []),
                 automas_keeper._automas_shell_running, True),
                ("窗口在时 _automas_shell_running", snap(["AUTO-MAS.exe"]), automas_keeper._automas_shell_running, True),
                ("窗口不在时 _automas_shell_running", snap(["explorer.exe"]), automas_keeper._automas_shell_running, False)):
            winproc.snapshot = s
            check(label, fn(), want)
        # Long enough for a real first-run wizard, far shorter than the stuck state it guards against.
        check("宽限期至少 10 分钟", automas_keeper.SHELL_GRACE_SECONDS >= 600, True)
    finally:
        winproc.snapshot = orig_snap


def _part_scan_skips_seen():
    """scan() 对处理过的 history.db 记录不再解析：先按行算 run_id，见过的直接跳过。"""
    from ark_relay.core import collector
    root = _history_db(tmpdir(), [
        (rid, f"{day}T05:00:00+04:00", ts, day, "arknights", "MAA", "ok", "Success!", "{}", f"{day}/{rid}/0.log", "", "[]")
        for rid, day, ts in (("id-old", "2026-08-25", 1787619600.0), ("id-new", "2026-09-07", 1788742800.0))])
    for day, rid in (("2026-08-25", "id-old"), ("2026-09-07", "id-new")):
        _write(root / day / rid / "0.log", "x\n")
    calls = []
    orig = collector.parse_db_record
    try:
        collector.parse_db_record = lambda row, r, *a, **k: calls.append(row[0]) or orig(row, r, *a, **k)
        out = collector.scan(root, {"2026-08-25/arknights/MAA-05-00-00"})
    finally:
        collector.parse_db_record = orig
    check("只返回没见过的；见过的根本不解析（解析次数）", ([r.run_id for r in out], len(calls)), (["2026-09-07/arknights/MAA-05-00-00"], 1))


def _part_setup_tasks_verify():
    """setup-tasks.ps1's verify list covers what the relay itself needs."""
    import re
    ps1 = (RELAY.parent / "scripts" / "windows" / "setup-tasks.ps1").read_text(encoding="utf-8")
    verify = ps1[ps1.find('"--- verify ---"'):]
    tasks = re.findall(r'foreach \(\$t in @\(([^)]*)\)\)', verify)
    services = re.findall(r'foreach \(\$s in @\(([^)]*)\)\)', verify)
    listed_tasks = re.findall(r'"([^"]+)"', tasks[0]) if tasks else []
    listed_services = re.findall(r'"([^"]+)"', services[0]) if services else []
    check("AUTO-MAS_AutoStart, the relay's task and the watchdog service (as retire_legacy names them) are checked; "
          "a service that is there but not running is not OK",
          ("AUTO-MAS_AutoStart" in listed_tasks, "\\ArkRelay\\main" in listed_tasks, "ArkRelayWatchdog" in listed_services,
           "-ne \"Running\"" in verify), (True, True, True, True))


def _part_tape():
    """The relay's day tape (ark_relay/features/selfcheck.py)."""
    import hashlib
    import re
    import threading
    import urllib.error
    import urllib.request
    sys.path.insert(0, str(RELAY.parent / "scripts" / "mac"))
    os.environ["ARK_STATE_DIR"] = str(tmpdir())
    os.environ["ARK_MAS_PORT"] = "36163"
    import redact
    from ark_relay.core import engine
    from ark_relay.features import banners, maintenance, shutdown, redbutton as mas_client, selfcheck as tape
    BJ = timezone(timedelta(hours=8))

    def bj(*a) -> datetime:
        return datetime(*a, tzinfo=BJ)

    class Clock(datetime):
        """tape's `datetime`, with now() pinned to `Clock.at` (Beijing)."""
        @classmethod
        def now(cls, tz=None):
            return Clock.at.astimezone(tz) if tz else Clock.at.replace(tzinfo=None)
    Clock.at = bj(2026, 10, 9, 8, 48, 56)

    def lines(state: Path, day: str) -> list[dict]:
        p = state / "tape" / f"{day}.jsonl"
        return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines()] if p.exists() else []

    class Resp(_Resp2):
        status = 200

    def serve(table: dict):
        """A urlopen answering by URL prefix: bytes -> 200, an exception -> raised."""
        def urlopen(req, timeout=None, **k):
            url = req if isinstance(req, str) else req.full_url
            for prefix, ans in table.items():
                if url.startswith(prefix):
                    if isinstance(ans, BaseException):
                        raise ans
                    return Resp(ans)
            raise urllib.error.URLError(ConnectionRefusedError(111, "refused"))
        return urlopen

    def fresh(day_at: datetime, automas: Path | None = None) -> Path:
        Clock.at = day_at
        st = tmpdir()
        tape.install(st, automas)
        return st

    def raised(fn):
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            return exc
        return None

    tape.datetime = Clock
    real_urlopen = urllib.request.urlopen
    tape.uninstall()
    st = Path(os.environ["ARK_STATE_DIR"])
    tape.answer("mas", "/api/queue/get", body=b"{}")
    tape.syslog((1074,), 60, [])
    require("nothing is written before install(): no tape folder appears", not (st / "tape").exists(), list(st.iterdir()))
    # Each hook puts what it received on the tape and behaves as before.
    st = fresh(bj(2026, 10, 12, 10, 0, 0))
    base = "http://127.0.0.1:36163"
    snap = {"tasks": [{"taskId": "t1", "task": {"scripts": {"order": [{"uid": "s0"}], "data": {"s0": {"info": {"name": "MAA", "status": "运行"}}}}}}]}
    queue = {"code": 200, "data": {"q": 1}}
    urllib.request.urlopen = serve({
        base + "/api/queue/get": json.dumps(queue).encode(),
        base + "/api/dispatch/runtime-snapshot": json.dumps(snap).encode(),
        base + "/api/dispatch/start": urllib.error.HTTPError(base + "/api/dispatch/start", 500, "boom", {}, None),
        maintenance._URL: json.dumps({"code": 0, "data": {}}).encode(),
        "https://prts.wiki/": json.dumps({"parse": {"wikitext": {"*": "x"}}}).encode(),
        "https://endfield.hypergryph.com/": "<html>ef</html>".encode(),
        "https://ak.hypergryph.com/api/news": json.dumps({"code": 0, "data": {"list": [], "end": True}}).encode(),
    })
    try:
        check("mas_post returns the decoded answer", mas_client.mas_post("/api/queue/get", {"queueId": "q"}), queue)
        mas_client.mas_post("/api/queue/get", {"queueId": "q"})             # same answer: not written again
        check("mas_post still raises the HTTP error",
              getattr(raised(lambda: mas_client.mas_post("/api/dispatch/start", {"mode": "x"})), "code", None), 500)
        check("runtime-snapshot still parsed", engine._automas_snapshot(), snap)
        check("efstatus reads as before (no update today)", maintenance.update_hint(now=bj(2026, 10, 12, 10)), "")
        check("banners._json / _text return the answer and the page",
              (banners._json("https://prts.wiki/api.php?page=x", "ua"), banners._text("https://endfield.hypergryph.com/v", "ua")),
              ({"parse": {"wikitext": {"*": "x"}}}, "<html>ef</html>"))
        check("maintenance._get returns the page",
              json.loads(maintenance._get("https://ak.hypergryph.com/api/news?category=NEWS&page=1"))["code"], 0)
        check("maintenance._get still raises what urlopen raised",
              type(raised(lambda: maintenance._get("https://nowhere.invalid/x", timeout=1))).__name__, "URLError")
    finally:
        urllib.request.urlopen = real_urlopen

    def esc(v) -> str:
        return str(v).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("'", "&apos;").replace('"', "&quot;")

    t_ev = bj(2026, 10, 12, 9, 59, 1).timestamp()
    ev_data = {"param1": r"C:\WINDOWS\system32\shutdown.exe (INS)", "param7": "NT AUTHORITY\\SYSTEM"}
    xml = (f"<Event xmlns='http://schemas.microsoft.com/win/2004/08/events/event'><System><Provider Name='User32'/>"
           f"<EventID>1074</EventID><TimeCreated SystemTime='"
           f"{datetime.fromtimestamp(t_ev, timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.%f')}0Z'/><Channel>System</Channel>"
           f"<Computer>INS</Computer></System><EventData>"
           + "".join(f"<Data Name='{esc(k)}'>{esc(v)}</Data>" for k, v in ev_data.items()) + "</EventData></Event>")
    evtlog = types.SimpleNamespace(EvtQueryChannelPath=1, EvtQueryReverseDirection=0x200, EvtRenderEventXml=1,
                                   EvtQuery=lambda *a: iter([xml]), EvtRender=lambda e, flag: e)
    evtlog.EvtNext = lambda q, n: tuple(x for _, x in zip(range(n), q, strict=False))
    sys.modules["win32evtlog"] = evtlog
    try:
        check("shutdown_event_xml returns the event", shutdown.shutdown_event_xml(600), [xml])
        shutdown.shutdown_event_xml(600)                                    # the same event: not again
    finally:
        del sys.modules["win32evtlog"]
    check("unreadable System log: still None", shutdown.shutdown_event_xml(600), None)
    recs = lines(st, "20261012")
    check("the tape's lines, in order", [(r["kind"], r.get("path") or r.get("url") or "") for r in recs], [
        ("boot", ""), ("mas", "/api/queue/get"), ("mas", "/api/dispatch/start"),
        ("mas", "/api/dispatch/runtime-snapshot"), ("web", maintenance._URL),
        ("web", "https://prts.wiki/api.php?page=x"), ("web", "https://endfield.hypergryph.com/v"),
        ("web", "https://ak.hypergryph.com/api/news?category=NEWS&page=1"), ("web", "https://nowhere.invalid/x"),
        ("syslog", ""), ("syslog", "")])
    q = recs[1]
    check("an AUTO-MAS answer: request, status, length, body, and the received bytes' hash",
          (q["req"], q["status"], q["len"], q["json"], q["sha256"]),
          ({"queueId": "q"}, 200, len(json.dumps(queue)), queue, hashlib.sha256(json.dumps(queue).encode()).hexdigest()))
    check("a failed call: status and error", (recs[2]["status"], recs[2]["error"].split(":")[0]), (500, "HTTPError"))
    check("a page that is not JSON is kept as text; maintenance's answer carries the real status",
          (recs[6]["text"], recs[7]["status"]), ("<html>ef</html>", 200))
    check("the System log event as read, and the unreadable read",
          (recs[9]["events"], recs[10]["error"].split(":")[0]), ([xml], "ModuleNotFoundError"))

    # A broken tape changes nothing the relay sees.
    blocker = _write(tmpdir() / "state-is-a-file", "x")
    Clock.at = bj(2026, 10, 12, 11)
    tape.install(blocker)                              # <file>/tape cannot be made
    urllib.request.urlopen = serve({"http://127.0.0.1:36163/api/queue/get": b'{"code": 200}'})
    try:
        check("mas_post with an unwritable tape folder", mas_client.mas_post("/api/queue/get"), {"code": 200})
        st = fresh(bj(2026, 10, 12, 11))
        broken = tape._append
        tape._append = lambda *a: (_ for _ in ()).throw(OSError(28, "No space left on device"))
        try:
            check("mas_post with a write that fails", mas_client.mas_post("/api/queue/get"), {"code": 200})
            tape.syslog((1074,), 60, ["<Event/>"])
            tape.answer("web", "https://x.invalid/", body=b"\xff\xfe broken")
        finally:
            tape._append = broken
        require("no exception left any entry point", True)
        require("nothing half-written", not (st / "tape" / "20261012.jsonl").exists()
                or all(json.loads(x) for x in (st / "tape" / "20261012.jsonl").read_text().splitlines()))
    finally:
        urllib.request.urlopen = real_urlopen

    # Secrets never reach the file. The game UID label, from the one copy of the pattern (lint-repo.sh).
    lint = (RELAY.parent / "scripts" / "mac" / "lint-repo.sh").read_text(encoding="utf-8")
    identity = re.compile(re.search(r"^ID_RE='([^']+)'", lint, re.M).group(1).encode())
    check("key-name hints, exceptions and mask are scripts/mac/redact.py's", (tape.KEY_HINTS, tape.KEY_ALLOW, tape.MASK),
          (redact.SECRET_KEY_HINTS, redact.SECRET_KEY_ALLOW, redact.MASK))
    st = fresh(bj(2026, 10, 12, 12))
    akid = "AK" + "ID" + "Ab1" * 11                        # built here so this file holds no key shape
    hook = "https://qyapi.weixin.qq.com/cgi-bin/" + "webhook/send?key=" + "1a2b3c4d-" * 4
    uid = "\u7279\u5f81\u7801" + "\uff1a" + "123456789"        # the UID label, built here (lint item 3)
    body = json.dumps({"link": f"x.zip?q-ak={akid}&q-signature={'ab' * 20}", "hook": hook,
                       "Password": "hunter2hunter2", "MirrorChyanCDK": "x" * 20, "ocr": f"id {uid}",
                       "keyword": "kept"}).encode()
    tape.answer("web", hook, req={"SendKey": "SCT" + "q" * 20}, body=body)
    tape.answer("mas", "/api/x", body=("plain " + uid).encode())
    raw = (st / "tape" / "20261012.jsonl").read_bytes()
    # A COS signature alone opens nothing and committed recordings keep it, so it is not counted.
    check("no secret shape left", [n for n, pat, _r in tape.SECRET_PATTERNS if n != "cos-signature" and re.search(pat, raw)], [])
    require("no game UID left (lint item 11's pattern)", not identity.search(raw))
    rec = [json.loads(x) for x in raw.decode().splitlines()][1]
    check("secret-named values masked, others kept",
          (rec["json"]["Password"], rec["json"]["MirrorChyanCDK"], rec["json"]["keyword"], rec["req"]["SendKey"]),
          (redact.MASK, redact.MASK, "kept", redact.MASK))
    require("the URL's webhook key masked", rec["url"].endswith("key=REDACTED"), rec["url"])
    require("UID digits masked to their length", "UIDREDACT" in rec["json"]["ocr"], rec["json"]["ocr"])
    check("hash is of the received bytes", rec["sha256"], hashlib.sha256(body).hexdigest())
    # Day cap, restart after it, old days pruned.
    cap = tape.DAY_CAP_BYTES
    tape.DAY_CAP_BYTES = 2000
    try:
        st = fresh(bj(2026, 10, 12, 13))
        for i in range(40):
            tape.answer("mas", "/api/dispatch/runtime-snapshot", body=json.dumps({"i": i, "pad": "x" * 50}).encode())
        p = st / "tape" / "20261012.jsonl"
        kinds = [r["kind"] for r in lines(st, "20261012")]
        check("exactly one truncated line, and it is the last", (kinds.count("truncated"), kinds[-1]), (1, "truncated"))
        size = p.stat().st_size
        require("the file stays near the cap", size <= 2000 + 200, size)
        tape.install(st)                                  # a restart the same day
        tape.answer("mas", "/api/other", body=b"{}")
        check("nothing more after a restart", p.stat().st_size, size)
    finally:
        tape.DAY_CAP_BYTES = cap
    st = tmpdir()
    for name in ("20260920.jsonl", "20260929.jsonl", "20260930.jsonl", "20261011.jsonl", "notes.txt"):
        _write(st / "tape" / name, "{}\n")
    Clock.at = bj(2026, 10, 13, 0, 5)
    tape.install(st)
    check("days before the 14 kept are deleted, other files kept", sorted(p.name for p in (st / "tape").iterdir()),
          ["20260930.jsonl", "20261011.jsonl", "20261013.jsonl", "notes.txt"])

    # Beijing day boundary; a repeat is written once, also across a restart.
    automas = tmpdir()
    _write(automas / "config" / "queues.yaml", '{"Queue": 1, "Token": "abc"}')
    st = fresh(bj(2026, 10, 12, 23, 59, 50), automas)
    for at, b in (((2026, 10, 12, 23, 59, 50), b'{"a": 1}'), ((2026, 10, 12, 23, 59, 58), b'{"a": 1}'),
                  ((2026, 10, 13, 0, 0, 1), b'{"a": 1}'), ((2026, 10, 13, 0, 5), b'{"a": 1}'),
                  ((2026, 10, 13, 0, 9), b'{"a": 2}'), (None, None), ((2026, 10, 13, 0, 10), b'{"a": 2}')):
        if at is None:
            tape.install(st, automas)                       # a restart
        else:
            Clock.at = bj(*at)
            tape.answer("mas", "/api/queue/get", body=b)
    d12, d13 = lines(st, "20261012"), lines(st, "20261013")
    cfg3 = ["config"] * len(tape.CONFIG_FILES)
    check("10-12: boot, the config files, the answer once", [r["kind"] for r in d12], ["boot", *cfg3, "mas"])
    check("10-13 opens with the config read at midnight, then the answer again", [r["kind"] for r in d13], ["mas", *cfg3, "mas", "boot"])
    check("config: masked by key name; a missing file says so",
          [(r["file"], r.get("json") or r["error"].split(":")[0]) for r in d12[1:4]],
          [("queues.yaml", {"Queue": 1, "Token": tape.MASK}), ("scripts.yaml", "FileNotFoundError"), ("plans.yaml", "FileNotFoundError")])
    changed = d13[1 + len(cfg3)]
    check("a changed answer says when the old one was last seen, and how often",
          (changed["json"], changed["prev_seen"], changed["repeats"]), ({"a": 2}, "2026-10-13T00:05:00.000+08:00", 1))
    check("10-13 has one config snapshot (the restart found it)", [r["kind"] for r in d13].count("config"), len(cfg3))
    tape.uninstall()
    require("no thread left behind", threading.active_count() <= 2, threading.enumerate())


def _part_transitional():
    """「中途重启」不是失败。"""
    from ark_relay.core import collector
    root = tmpdir()

    def parsed(stem, result):
        f = _write(root / "2026-08-28" / "wuwa" / f"{stem}.json", json.dumps({"general_result": result}, ensure_ascii=False))
        return collector.parse_record(f, root)

    rec = parsed("OK-WW-05-32-24", "游戏更新成功，即将重启任务")
    check("客户端更新后重启：解析出来了、不算成功、标为中途重启、保留原因为防末次失败无词",
          (rec is not None, rec.ok, rec.transitional, rec.failed_tasks), (True, False, True, ["游戏更新成功，即将重启任务"]))
    r2 = parsed("OK-WW-05-40-00", "OK-WW 流程产生错误，请检查游戏状态")
    check("真故障：照旧算失败、不是中途重启、失败清单有内容", (r2.ok, r2.transitional, bool(r2.failed_tasks)), (False, False, True))
    r3 = parsed("OK-WW-05-50-00", "Success!")
    check("正常成功：算成功、不是中途重启", (r3.ok, r3.transitional), (True, False))
    p = collector.record_to_payload(rec)
    check("标记穿过 payload 往返：带着这个键、中途重启不附日志尾巴、读回来还是中途重启",
          (p.get("transitional"), p.get("log_tail"), collector.payload_to_record(p).transitional), (True, "", True))
    check("老 payload 没这个键时默认 False（不改判历史）",
          collector.payload_to_record({k: v for k, v in p.items() if k != "transitional"}).transitional, False)


def _part_undone_fallback_full():
    """When the 「⚠️ 这一轮没干完」 push fails, the fallback errwatch pushes carries the whole message, not its first line."""
    tmp, _ = _relay_env(automas=False)
    from ark_relay.core import engine as eng_mod, texts
    from ark_relay.core.config import SERVER_TZ, Config, RunRecord
    from ark_relay.core.ledger import State
    from ark_relay.features import errwatch, handle
    handle._ship_evidence = lambda eng, rec: "https://cos.example/okww.zip"
    handle._hand_started = lambda eng, rec: ""
    handle._weekly_gates = lambda eng, rec: None
    handle._push_unverified = lambda eng, rec: None
    MSG = "OK-WW 这一轮有 2 项没干成，但它自己没报错：\n· 刷体力：没进本\n· 每日任务：活跃度 80/100"
    START = datetime(2026, 10, 11, 9, 0, 5, tzinfo=SERVER_TZ)

    def run(errs):
        cfg = Config()
        cfg.state_dir = tmp / f"s-{len(errs)}"
        cfg.state_dir.mkdir()
        e = eng_mod.Engine(cfg, source=_NoSource(), state=State(cfg.state_dir), notifier=_Notes(list(errs)))
        e._scripts_running = lambda: False
        e._script_running = lambda name: False
        e._verify_outcome = lambda r: MSG
        rec = RunRecord(run_id="2026-10-11/wuwa/OK-WW-05-00-05", script="OK-WW", user="wuwa",
                        started=START, finished=START + timedelta(minutes=30), ok=True)
        grab = _LogGrab(logging.WARNING)
        handle.log.addHandler(grab)
        try:
            handle._handle(e, rec)
        finally:
            handle.log.removeHandler(grab)
        return [r for r in grab.records if "有项目没干成" in r.getMessage()]

    lines = run(["group robot down"])
    given = getattr(lines[0], errwatch.ALARM, None) if lines else None
    check("the push failed: one WARNING, errwatch gets its own title, every undone item and the evidence link",
          (len(lines), given[0] if given else None,
           bool(given) and "刷体力：没进本" in given[1] and "每日任务" in given[1] and "https://cos.example/okww.zip" in given[1]),
          (1, texts.ROUND_INCOMPLETE, True))
    lines = run([])
    check("the push went out: not an own alarm (no second copy)", getattr(lines[0], errwatch.ALARM, None) if lines else "-", None)


def _part_verdict_no_history_log():
    """A run AUTO-MAS booked as 「正常退出」 with no history .log is not verified, not 「everything done」."""
    from ark_relay.core.config import SERVER_TZ, RunRecord
    from ark_relay.features import handle as verdict
    START = datetime(2026, 10, 12, 10, 59, 40, tzinfo=SERVER_TZ)
    root = tmpdir()
    eng = types.SimpleNamespace(cfg=types.SimpleNamespace(maaend_dir=root, maa_dir=None, automas_dir=None, state_dir=root))

    def rec(script, log_path=None):
        user = {"MAA": "arknights", "MaaEnd": "endfield", "OK-WW": "wuwa"}[script]
        return RunRecord(run_id=f"2026-10-12/{user}/{script}-06-58-38", script=script, user=user,
                         started=START, finished=START + timedelta(minutes=40), ok=True, log_path=log_path)

    for script in ("MaaEnd", "OK-WW"):
        msg = verdict._verify_outcome(eng, rec(script))
        check(f"{script}: no history .log: not 「everything done」, says the log is missing",
              (msg is not None, "AUTO-MAS 这一轮的运行日志" in (msg or "")), (True, True))
    empty = _write(root / "MaaEnd-06-58-38.log", "")
    check("MaaEnd: an empty history .log: not 「everything done」", verdict._verify_outcome(eng, rec("MaaEnd", empty)) is not None, True)
    msg = verdict._verify_outcome(eng, rec("MAA")) or ""
    check("MAA: judged from its own log, asks for MAA's own log, not AUTO-MAS's",
          ("MAA 自己的日志" in msg, "AUTO-MAS 这一轮" in msg), (True, False))


def _part_weekly_three_claims():
    """The weekly boss claims every reward left in one run, not one a day."""
    from ark_relay.core import collector, texts
    from ark_relay.features import okww_overlay, outcome, weeklyboss
    REPLAY = fx_dir(HERE, "replay") / "2026-09-07" / "wuwa"
    first = (REPLAY / "OK-WW-06-00-55.log").read_text(encoding="utf-8", errors="replace")
    retry = (REPLAY / "OK-WW-06-08-44.log").read_text(encoding="utf-8", errors="replace")
    check("真实日志（09-07 那三次是报错重试凑的）：第一趟领 1 次就报错（AUTO-MAS 因此重试）", (first.count("周本领奖：已点确认"), "farm 4c error" in first), (1, True))
    check("剩余：重试那趟进本前 1；第一趟之后没回读就不减（留进本前读数 2）；重试那趟自己读到 1",
          (weeklyboss.left_after_claims(retry.split("周本领奖")[0]), weeklyboss.left_after_claims(first),
           weeklyboss.left_after_claims(retry)), (1, 2, 1))

    src = okww_overlay.source_text()
    ns = {}
    exec(compile(src, "ark_overrides.py", "exec"), ns)

    class Skip(Exception):
        """Stands in for ok's TaskDisabledException."""
    ns["TaskDisabledException"] = Skip
    # As _install_hooks does inside OK-WW: the stop that ends a run as failed is a TaskDisabledException subclass.
    ns["_ArkStop"] = type("ArkStop", (Skip,), {})
    left_of, after, readback = ns["_weekly_left"], ns["_after_claim"], ns["_readback"]
    check("读出 2/3、3/3（OCR 的全角斜杠）、读不到就是 None",
          (left_of("[本周剩余可收取次数：2/3_1.00, x60_0.79]"), left_of("本周剩余可收取次数：3／3"), left_of("[x60_0.79]")), (2, 3, None))
    PAGE = {k: f"本周剩余可收取次数：{k}/3_{'0.99' if k == 0 else '1.00'}" for k in (2, 1, 0)}

    class Task:
        def __init__(self, left, reads=(), fail=None):
            self._ark_weekly_left, self.fail, self.reads = left, fail, list(reads)
            self.entries, self.logs, self.errors, self.shots = 0, [], [], []

        def log_info(self, msg):
            self.logs.append(msg)

        def log_error(self, msg, notify=False):
            self.errors.append((msg, notify))

        def screenshot(self, name):
            self.shots.append(name)

        def teleport_to_configured_boss_and_prepare(self):
            """The way back in up to the level page, as click_configured_boss_level reads it."""
            self.entries += 1
            if self.fail:
                raise self.fail
            raw = self.reads.pop(0)
            now = left_of(raw)
            before, self._ark_claim_before = self._ark_claim_before, None
            if before is not None:              # 和 click_configured_boss_level 一样：有进本前的读数才回读
                readback(self, before, now, raw)
            self._ark_weekly_left = now
            if now == 0:
                raise Skip()            # the 0/3 skip: no 单人挑战

    def run(start, reads):
        """Upstream's loop, reduced: every lap ends in a claim and _after_claim takes the way back in."""
        t, claims = Task(start, reads), 0
        try:
            while claims < 5:
                claims += 1
                after(t)
        except Skip:
            pass
        return claims, t.entries, t

    def stops(t):
        try:
            after(t)
        except Skip:
            return True
        return False

    c, e, t = run(3, [PAGE[2], PAGE[1], PAGE[0]])
    check("周一 3/3：一趟领 3 次，进选等级页 3 次（最后一次只读数，0/3 不进本）", (c, e), (3, 3))
    check("每次都回读确认", [m for m in t.logs if "回读确认" in m], [f"周本领奖：回读确认领到，本周剩余 {k}/3→{k - 1}/3" for k in (3, 2, 1)])
    check("没有报错；领满读到 0/3 是真没事可做：不按失败结束", (t.errors, getattr(t, "_ark_failed", None)), ([], None))
    check("周二 2/3：一趟领 2 次", run(2, [PAGE[1], PAGE[0]])[:2], (2, 2))
    c, e, t = run(1, [PAGE[0]])
    check("只剩 1 次：领完回去读一眼 0/3 就停，领满写日志", (c, e, t.logs[0]), (1, 1, "周本领奖：本周三次已领满，回选等级页读一眼次数核对（读到 0/3 就不进本）"))
    # Read-back unread, unchanged or mismatched, or nothing read before: screenshot and warn, never stop the run.
    t = Task(2, [PAGE[2]])
    check("回读次数没变：不停、不按失败结束、不报手机、留图、日志写了",
          (stops(t), getattr(t, "_ark_failed", None), t.errors, t.shots, any("回读次数没变（2/3）" in m for m in t.logs)),
          (False, None, [], ["weekly_claim_unchanged"], True))
    t = Task(3, ["[x60_0.79]"] * 4)
    check("回读没读到：不停、不报手机、原文进日志", (stops(t), t.errors, any("x60_0.79" in m for m in t.logs)), (False, [], True))
    t = Task(3, [PAGE[1]])
    check("回读少了两次：对不上，留图、不停", (stops(t), t.shots), (False, ["weekly_readback_mismatch"]))
    t = Task(None, [PAGE[2]])
    check("进本前没读到：不停，照常重新进本；不报手机，日志写了",
          (stops(t), t.entries, t.errors, any("核对不了，照常重新进本" in m for m in t.logs)), (False, 1, [], True))
    t = Task(3, fail=Skip())
    check("波片不够 / 0/3 的有意跳过要往上抛，且不留回读的账", (stops(t), getattr(t, "_ark_claim_before", None)), (True, None))
    t = Task(3, fail=RuntimeError("Teleport to boss failed"))
    check("重进失败：重试 1 次（共进 2 回），还不行就跳过这次周本", (stops(t), t.entries), (True, 2))
    check("重进失败：日志写了原因；跳过、不报手机、不按失败；回读的账清掉",
          (any("重新进本没做成" in m and "Teleport to boss failed" in m for m in t.logs),
           any(m.startswith("这一趟跳过：") for m in t.logs), t.errors, getattr(t, "_ark_failed", None), t._ark_claim_before),
          (True, True, [], None, None))

    body = src[src.index("def incr_drop"):src.index("class _EarlyOpen")]
    check("领奖钩子退出副本后调 _after_claim，且在 except 之后（有意跳过不被吞）；进本前存剩余次数、选等级页上回读",
          ("_after_claim(self)" in body, "_after_claim(self)" in body[body.index("except Exception as exc"):],
           "self._ark_weekly_left = now" in src, "_readback(self, before, now, raw)" in src), (True, True, True, True))

    d = tmpdir()

    def parsed(text):
        return collector.parse_okww_log(_write(d / "x.log", text))

    def steps(text):
        return parsed(text).get("okww_steps") or []

    def split(text):
        p = parsed(text)
        return p.get("okww_steps") or [], p.get("okww_step_errors") or []

    def weekly(text, label="周本领到了奖励"):
        return [c for c in outcome.okww_checks(text, expect_nest=False, expect_daily=False, expect_stamina=False)
                if (c.label == label if label else "周本" in c.label)]

    HEAD = "2026-10-05 10:01:00,000 INFO TaskExecutor FarmEchoTask:info_set Teleport to Boss Weekly Challenge 0\n"
    OCR = "2026-10-05 10:02:00,000 INFO TaskExecutor FarmEchoTask:周本本周剩余次数原文: [本周剩余可收取次数：{k}/3_0.99, x60_0.79]\n"
    CLAIM = "2026-10-05 10:03:00,000 INFO TaskExecutor FarmEchoTask:周本领奖：已点确认\n"
    BACK = "2026-10-05 10:03:05,000 INFO TaskExecutor FarmEchoTask:周本领奖：回读确认领到，本周剩余 {k}/3→{n}/3\n"

    def claim(k):
        """One claim the overlay re-read the counter for: k left before it."""
        return CLAIM + BACK.format(k=k, n=k - 1)

    three = HEAD + OCR.format(k=3) + claim(3) + OCR.format(k=2) + claim(2) + OCR.format(k=1) + claim(1)
    back = three + OCR.format(k=0) + "2026-10-05 10:04:00,000 INFO TaskExecutor FarmEchoTask:本周周本次数已领满（0/3），不进本，跳过\n"
    for label, text, want_steps, want_left in (
            ("一趟三次：日报写本周已领满，开关记账剩 0（最后一次回读 1/3→0/3）", three, "领了 3 次，本周已领满", 0),
            ("第三次后回读 0/3 再跳过：日报照旧写领了 3 次，开关记账剩 0", back, "领了 3 次，本周已领满", 0),
            ("波片只够两次：还剩 1 次", HEAD + OCR.format(k=3) + claim(3) + OCR.format(k=2) + claim(2), "领了 2 次，本周还剩 1 次", None),
            ("3/3 领 1 次还剩 2 次", HEAD + OCR.format(k=3) + claim(3), "领了 1 次，本周还剩 2 次", None),
            ("只剩 1 次领完：本周已领满", HEAD + OCR.format(k=1) + claim(1), "领了 1 次，本周已领满", None)):
        check(label, (steps(text), weeklyboss.left_after_claims(text) if want_left is not None else None),
              ([f"周本（已完成，{want_steps}）"], want_left))

    # The 2026-11-23 shape: three laps went to claim, two confirmed, one left with waveplates enough: not done.
    check("WEEKLY_GO_CLAIM 常量和覆盖层日志一致", outcome.WEEKLY_GO_CLAIM in src, True)
    GO = f"2026-11-23 10:05:00,000 INFO TaskExecutor FarmEchoTask:{outcome.WEEKLY_GO_CLAIM}\n"
    TACET = "2026-11-23 10:12:00,000 INFO TaskExecutor TacetTask:enter combat None\n"
    UNFULL = ([], ["无音区（未进本）", "周本（未领满：只领了 2 次，本周还剩 1 次）"])
    dropped_lap = HEAD + OCR.format(k=3) + GO + claim(3) + OCR.format(k=2) + GO + claim(2) + OCR.format(k=1) + GO + TACET
    w = weekly(dropped_lap)
    check("3 圈去领奖只领 2 次：核对判失败、文案过 plain()、日报纯白名单为空、异常拆入 okww_step_errors",
          ([(c.ok, "3 圈" in c.detail and "2 次" in c.detail) for c in w], texts.plain(w[0].detail), split(dropped_lap)),
          ([(False, True)], [], UNFULL))
    stamina_after = HEAD + OCR.format(k=3) + claim(3) + OCR.format(k=2) + claim(2) + TACET
    w = weekly(stamina_after)
    check("剩 1 次非波片不足却后续刷体力：核对判失败、文案过 plain()、日报为空、异常拆入 step_errors",
          ([(c.ok, "后续又刷了体力" in c.detail) for c in w], texts.plain(w[0].detail), split(stamina_after)),
          ([(False, True)], [], UNFULL))
    err_mid = HEAD + OCR.format(k=3) + claim(3) + "2026-11-23 10:08:00,000 ERROR TaskExecutor FarmEchoTask:farm 4c error\n"
    check("领 1 次后 farm 4c error：核对判失败且文案过 plain()；日报不写已完成、异常进 step_errors",
          ([(c.ok, texts.plain(c.detail)) for c in weekly(err_mid)], split(err_mid)),
          ([(False, [])], ([], ["周本（领了 1 次，之后出错，原因见失败于）"])))
    extra = three + CLAIM
    check("领满 3 次另有未核实点击：核对判失败且异常拆入 step_errors 写领奖有异常",
          ([(c.ok, texts.plain(c.detail)) for c in weekly(extra)], *split(extra)),
          ([(False, [])], [], ["周本（领奖有异常：领了 3 次，本周已领满；另有点了确认 1 次、领完没再读次数，没核实领到）"]))
    check("新 _stop 文案全部过 plain()",
          (texts.plain("周本领奖：走到结晶交互两次都没弹出领奖框，不让它静默退本漏领，停下"),
           texts.plain("周本领奖：交互后没弹出领奖框，再次环顾也没看到结晶，停下")), ([], []))
    short_legit = (HEAD + OCR.format(k=3) + GO + claim(3) + OCR.format(k=2) + GO
                   + "2026-11-23 10:08:00,000 INFO TaskExecutor FarmEchoTask:结晶波片不足，取消并跳过本次周本\n")
    check("合法波片不足：仍走波片不足分支（不被漏领误盖）", [c.detail for c in weekly(short_legit, None)], [outcome.WEEKLY_SHORT_SAY])
    clicks = HEAD + OCR.format(k=3) + CLAIM + OCR.format(k=2) + CLAIM + OCR.format(k=1) + CLAIM
    check("只点了确认、没回读（三次）：日报纯白名单为空、异常拆入 step_errors；剩余按最后一次读数 1，不减",
          (split(clicks), weeklyboss.left_after_claims(clicks)), (([], ["周本（点了确认 3 次、领完没再读次数，没核实领到）"]), 1))
    for label, tail, want in (("回读次数没变：剩余按回读的数", "x FarmEchoTask:周本领奖：回读次数没变（2/3），这次没领到\n", 2),
                              ("回读没读到：剩余按进本前读数", "x FarmEchoTask:周本领奖：回读没读到本周剩余次数\n", 2)):
        check(label, weeklyboss.left_after_claims(HEAD + OCR.format(k=2) + CLAIM + tail), want)
    check("一个读数都没有：None", weeklyboss.left_after_claims(HEAD + CLAIM), None)


def _part_maa_checks():
    """MAA 的结果核对：开了没收尾、报错、中止才算失败，已确认无害的噪音不算；_maa_app_log 的切窗。"""
    from ark_relay.features.handle import _maa_app_log
    from ark_relay.features.outcome import maa_checks, summarize

    def run(chains=("StartUp", "Fight", "Infrast", "Recruit", "Mall", "Award", "CloseDown"), *, drop_end=(), error=(),
            stopped=(), extra=""):
        """造一段 asst.log：每条链一对 Start/Completed，可指定谁不收尾/谁报错。"""
        out = []
        for c in chains:
            out.append(f'[2026-08-30 09:00:00][INF] TaskChainStart {{"taskchain":"{c}","taskid":1}}')
            end = "Error" if c in error else "Stopped" if c in stopped else None if c in drop_end else "Completed"
            if end:
                out.append(f'[2026-08-30 09:10:00][INF] TaskChain{end} {{"taskchain":"{c}","taskid":1}}')
        return "\n".join(out) + extra

    noisy = run(extra="\n[2026-08-30 09:05:00][ERR] skill has no recognition result" * 21
                + "\n[2026-08-30 09:05:00][ERR] Unknown task: FightSeries-OldMethodFlag" * 10
                + "\n[2026-08-30 09:06:00][TRC] asst::InfrastAbstractTask::on_run_fails | enter")
    late = run(extra='\n[2026-09-22 21:47:11][INF] TaskChainStopped {"taskchain":"CloseDown","taskid":7}')
    for label, text in (("正常一轮：七条链各一对，全绿", run()), ("已确认无害的噪音再多也全绿", noisy),
                        ("已完成的链后面多一条停止回执不算中止（2026-09-22 CloseDown 真实形状）", late)):
        check(label, summarize(maa_checks(text), "MAA"), None)
    got = maa_checks(run(drop_end=("Infrast",)))
    check("开了没收尾（队列卡死、自己不吭声）：判失败、说出是哪条链",
          (any(c.label == "每一项都做到了结尾" and not c.ok for c in got), any("Infrast" in c.detail for c in got if not c.ok)), (True, True))
    check("任务链 Error / Stopped 判失败；一条任务链事件都没有 = 窗口切错，判失败",
          [any(not c.ok for c in maa_checks(t)) for t in (run(error=("Fight",)), run(stopped=("Mall",)), "随便什么日志，没有 TaskChain")],
          [True, True, True])
    check("空文本同样不许全绿", summarize(maa_checks(""), "MAA") is not None, True)
    d = tmpdir()
    _write(d / "debug" / "asst.log", "[2026-08-29 21:42:19][TRC] 上一趟\n  上一趟的续行\n[2026-08-30 09:09:41][INF] 本趟\n"
           "  本趟的续行\n[2026-08-30 23:00:00][INF] 下一趟\n")
    got3 = _maa_app_log(d, datetime(2026, 8, 30, 9, 0), datetime(2026, 8, 30, 10, 0))
    check("_maa_app_log 切窗：上一趟及其续行不带、本趟及其续行带进来、下一趟不带（没有上界时的 bug）",
          tuple(w in got3 for w in ("上一趟", "上一趟的续行", "本趟", "本趟的续行", "下一趟")), (False, False, True, True, False))
    check("不给上界时下一趟会进来（duration_known=False 时的取舍）", "下一趟" in _maa_app_log(d, datetime(2026, 8, 30, 9, 0)), True)
    check("目录没配返回 None（不是空串——空串会被判据当成全绿）；窗口内一行都没有也返回 None",
          (_maa_app_log(None, datetime(2026, 1, 1)), _maa_app_log(d, datetime(2030, 1, 1))), (None, None))


def _part_maa_closedown_postaction():
    """MAA's CloseDown post-action cut off by AUTO-MAS's own close is not 「开了没收尾」."""
    from ark_relay.features.outcome import maa_checks
    LOG = _fx("maa-2026-10-21", "asst-callbacks.log").read_text(encoding="utf-8")

    def bad(text):
        return {c.label: c.detail for c in maa_checks(text) if not c.ok}

    require("the real record ends with a CloseDown start and no receipt",
            LOG.rstrip().endswith('"taskchain":"CloseDown","taskid":7,"uuid":"d912769d7cb0ae0a"}')
            or 'TaskChainStart {"taskchain":"CloseDown"' in LOG.splitlines()[-1])
    got = bad(LOG)
    require("CloseDown after AllTasksCompleted is not 「开了没收尾」", "每一项都做到了结尾" not in got, repr(got))
    require("without AllTasksCompleted a dangling CloseDown still fails", "CloseDown" in bad(
        "\n".join(ln for ln in LOG.splitlines() if "AllTasksCompleted" not in ln)).get("每一项都做到了结尾", ""))
    lines = LOG.splitlines()
    award = next(i for i, ln in enumerate(lines) if 'TaskChainStart {"taskchain":"Award"' in ln)
    cut = "\n".join(ln for i, ln in enumerate(lines) if not (i > award and '"taskchain":"Award"' in ln and "Start" not in ln))
    require("another dangling chain still fails", "Award" in bad(cut).get("每一项都做到了结尾", ""))


def _part_maa_config_rejected():
    """MAA refusing its own config, a round with no fight, and sanity MAA never read."""
    import shutil
    tmp, AUTOMAS = _relay_env()
    HIST = tmp / "history"
    from ark_relay.core import collector, texts, engine as eng_mod, ledger as core
    from ark_relay.core.config import SERVER_TZ, Config
    from ark_relay.core.ledger import State
    from ark_relay.features import handle, makeup
    from ark_relay.features.collector_maa import parse_maa_log
    FX = _fx("maa-2026-10-10")
    REJ = "MAA 不接受这份配置（理智作战 序列化失败，关卡 YW-4），原样补跑还是一样"
    bad = parse_maa_log(FX / "MAA-05-02-18.log")
    good = parse_maa_log(FX / "MAA-08-05-07.log")
    rej = bad.get("maa_config_rejected") or ""
    check("MAA 自己不接受配置：认出来，写了任务名「理智作战」「序列化失败」和关卡 YW-4（取自 GetFightStage）；正常那一趟没有",
          (bool(rej), "理智作战" in rej, "序列化失败" in rej, "YW-4" in rej, "maa_config_rejected" in good), (True, True, True, True, False))
    check("打了几仗：失败那一趟 0 仗；正常那一趟 14 仗（开始行动 1~10、11~14），打过关的次数照旧",
          (bad.get("fight_count"), good.get("fight_count"), good.get("run_times")), (0, 14, 14))

    # The fixture records under history/<today>/arknights/ (a make-up is only for a failure of today).
    day = datetime.now(tz=SERVER_TZ).strftime("%Y-%m-%d")
    H = HIST / day / "arknights"
    H.mkdir(parents=True)
    for f in FX.iterdir():
        if f.suffix == ".log":
            _write(H / f.name, f.read_text(encoding="utf-8").replace("2026-10-10", day))
        else:
            shutil.copy(f, H / f.name)

    def parsed(stem):
        return collector.parse_record(H / f"{stem}.json", HIST)
    r_bad, r_first, r_good = parsed("MAA-05-02-18"), parsed("MAA-05-00-01"), parsed("MAA-08-05-07")
    check("只有 json 的那一趟（第一次）：不记打了几仗（读不到不是零）", "fight_count" in (r_first.raw or {}), False)
    check("理智：失败那一趟记为没读到（0 且没有回满时间），正常那一趟 2 照旧",
          ((r_bad.sanity, r_bad.raw.get("sanity_unread")), (r_good.sanity, r_good.raw.get("sanity_unread"))), ((None, True), (2, None)))
    _, body = core.format_failure(r_bad)
    check("报警里写理智没读到、不写剩余理智 0、写 MAA 不接受这份配置哪个任务哪一关、写一仗都没打",
          (texts.SANITY_UNREAD in body, "剩余理智 0" in body, "不接受这份配置" in body, "理智作战" in body, "YW-4" in body, "一仗都没打" in body),
          (True, False, True, True, True, True))
    check("日志都没有的那一趟：不说一仗都没打", "一仗都没打" in core.format_failure(r_first)[1], False)

    def build(*recs):
        cfg = Config()
        cfg.state_dir = tmpdir()
        cfg.automas_dir = AUTOMAS
        e = eng_mod.Engine(cfg, source=_NoSource(), state=State(cfg.state_dir), notifier=_Notes())
        e._scripts_running = lambda: False
        e._script_running = lambda name: False
        e._unfinished_queues = lambda now, entries: []
        e._deferred_update_busy = lambda: False
        for r in recs:
            e.state.append_ledger(r)
        return e

    handle._ship_evidence = lambda eng, rec: ""
    dispatched = []
    makeup._dispatch = lambda script: (dispatched.append(script), (True, "ok"))[1]
    makeup._kill_game = lambda: None
    check("补跑：不接受配置的不补，理由写明", makeup.maa_work_done(build(r_bad), r_bad), REJ)
    plain = parsed("MAA-05-02-18")
    plain.raw.pop("maa_config_rejected", None)
    why0 = makeup.maa_work_done(build(plain), plain)
    check("别的失败、日志里 0 仗：说一仗都没打，不说拿不准；还是不补（只有没进游戏的才整轮补跑）", ("一仗都没打" in why0, "拿不准" in why0, bool(why0)), (True, False, True))
    unread = parsed("MAA-05-00-01")
    check("日志读不到：照旧拿不准", "拿不准" in makeup.maa_work_done(build(unread), unread))
    for order in (("MAA-05-00-01", "MAA-05-02-18"), ("MAA-05-02-18", "MAA-05-00-01")):
        e = build()
        for stem in order:
            e._handle(parsed(stem))
        e._flush_pending()
        group = [(t, b) for t, b, a in e.notifier.sent if a]
        body = group[-1][1] if group else ""
        check(f"两次失败落地（{order[0]} 先到）：同一轮就进群一次、不再压着",
              ([t for t, _ in group], dict(e._pending)), ([texts.unresolved("明日方舟", "早班")], {}))
        check(f"（{order[0]} 先到）开头写明没补跑的原因、不再说拿不准、一仗都没打、理智没读到不是 0、两次都算上",
              ("没补跑：" + REJ in body, "拿不准" in body, "一仗都没打" in body, texts.SANITY_UNREAD in body, "剩余理智 0" in body,
               "重试 2 次" in body), (True, False, True, True, False, True))
        if order[0] == "MAA-05-00-01":
            makeup.maybe_run(e)
            mk = makeup.read_marker(e.cfg.state_dir, day).get("MAA") or {}
            check("没派补跑；当天补跑记成不补，写明原因", (dispatched, mk.get("result"), "不接受这份配置" in str(mk.get("note"))),
                  ([], makeup.GAVE_UP, True))


def _part_maa_start_watchdog():
    """A hung Arknights start -> end MAA.exe so AUTO-MAS restarts it now, not 45 minutes later (#137)."""
    from ark_relay.core import texts
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.core.notify import route_of
    from ark_relay.core.statestore import StateStore
    from ark_relay.features import maa_start_watchdog as W, runwatch
    TMP = tmpdir()
    T0 = datetime(2026, 11, 5, 9, 3, 23)
    PID = 16328
    KILLED = texts.MAA_START_STUCK_KILLED

    def plus(minutes=0, seconds=0):
        return T0 + timedelta(minutes=minutes, seconds=seconds)

    def line(at, rest, pid=PID):
        return f"[{at:%Y-%m-%d %H:%M:%S}.760][INF][Px{pid}][Tx43461] {rest}\n"

    def chain(kind, name="StartUp"):
        return f'Assistant::append_callback | {kind} {{"taskchain":"{name}","taskid":1,"uuid":"d912769d7cb0ae0a"}}'

    def sub(task, n=1, name="StartUp", kind="SubTaskStart"):
        return ('Assistant::append_callback | ' + kind + ' {"class":"asst::ProcessTask","details":{"action":"ClickSelf",'
                f'"algorithm":"MatchTemplate","exec_times":{n},"max_times":2147483647,'
                '"result":{"rect":[611,652,58,58],"score":0.808239,"template":"GameStart.png"},'
                f'"task":"{task}"}},"first":["StartAtHome","StartWithSanity","SwitchTheme@ToggleSettingsMenu",'
                '"StartUpBegin"],"pre_task":"StartUpBegin","subtask":"ProcessTask",'
                f'"taskchain":"{name}","taskid":0,"uuid":"d912769d7cb0ae0a"}}')

    CUR_TASK = '{"class":"asst::ProcessTask","cur_task":"StartUp@GameStart","details":{"cur_retry":0,"retry_times":50}}'
    BANNER = ["-----------------------------", "MaaCore Process Start", "Version v6.21.4"]

    def banner(at, pid=PID):
        return "".join(line(at, b, pid) for b in BANNER)

    class World:
        """The machine as the watchdog sees it."""
        def __init__(self, name, state=False):
            self.dir = TMP / name
            self.log = _write(self.dir / "debug" / "asst.log", "")
            self.clock = T0
            self.snap = {"tasks": [{"task": {"scripts": {"order": [{"uid": "s0"}, {"uid": "s1"}], "data": {"s0": {"info": {"name": "MAA", "status": "运行"}}, "s1": {"info": {"name": "MaaEnd", "status": "等待"}}}}}}]}
            self.procs = [("System", 4), ("MAA.exe", PID), ("dnplayer.exe", 9000)]
            self.kills, self.sent = [], []
            self.kill_result = (True, "")
            self.dog = W.Watchdog(self, self.dir, now=lambda: self.clock, snapshot=lambda: self.snap,
                                  processes=lambda: self.procs, kill=self._kill, active=True)
            if state:
                self.dog.state_dir = self.dir / "state"
                self.dog.state_dir.mkdir()

        def _kill(self, pid, image):
            self.kills.append((pid, image))
            return self.kill_result

        def send(self, title, body, alert=False):
            self.sent.append((title, body, alert))
            return []

        def write(self, text):
            with self.log.open("ab") as fh:
                fh.write(text.encode("utf-8"))

        def at(self, t):
            self.clock = t
            return self.dog.tick()

        def closed_at(self, t):
            return self.at(t), self.dog.start

    def hang_until(w, end, start=T0, pid=PID, every=4.4):
        """The 11-05 shape up to `end`: start, the resource check at +22 s, presses every 4.4 s."""
        w.write(line(start, chain("TaskChainStart"), pid) + line(start + timedelta(seconds=3), sub("StartUpBegin"), pid)
                + line(start + timedelta(seconds=22), sub("GameStartCheckResourceOCR"), pid))
        t, n = start + timedelta(seconds=29), 0
        while t <= end:
            n += 1
            w.write(line(t, sub("GameStart", n), pid) + line(t + timedelta(seconds=3), sub("GameStart", n, kind="SubTaskCompleted"), pid)
                    + line(t + timedelta(seconds=4), CUR_TASK, pid))
            t += timedelta(seconds=every)
        return n

    def hung(name, minutes=10, **kw):
        w = World(name, **kw)
        hang_until(w, plus(minutes))
        return w

    # The 11-05 hang.
    w = World("hang")
    check_at = plus(seconds=22)                    # the last resource-check screen, 09:03:45
    presses = hang_until(w, check_at + timedelta(seconds=299))
    check("4:59 after the last resource check: nothing, nothing ended yet", (w.at(check_at + timedelta(seconds=299)), w.kills), (None, []))
    w.write(line(check_at + timedelta(seconds=299.5), sub("GameStart", presses + 1)))
    presses += 1
    check("5:00 after it: MAA is ended, only MAA.exe by the PID that wrote the start, one group alarm",
          (w.at(check_at + timedelta(seconds=300)), w.kills, [(t, a) for t, _, a in w.sent]), (KILLED, [(PID, "MAA.exe")], [(KILLED, True)]))
    body = w.sent[0][1]
    check("the body says when the start began, counts the presses, says how long nothing moved",
          ("MAA 09:03 开始开明日方舟，5 分钟了还没进到游戏里" in body, f"「开始唤醒」点了 {presses} 次画面都没变" in body,
           "最近 5 分钟没在下载更新，也没在校验资源" in body), (True, True, True))
    check("a later look: no second kill, no second alarm", (w.at(check_at + timedelta(seconds=400)), len(w.kills), len(w.sent)), (None, 1, 1))
    w = World("normal")
    w.write(line(T0, chain("TaskChainStart")) + line(plus(seconds=29), sub("GameStart")) + line(plus(seconds=66), chain("TaskChainCompleted"))
            + line(plus(seconds=67), chain("TaskChainStart", "Fight")))
    check("a normal start finished in 66 s: nothing open", w.closed_at(plus(30)), (None, None))
    w = World("download")
    w.write(line(T0, chain("TaskChainStart")))
    t = plus(seconds=30)
    while t < plus(20):
        w.write(line(t, sub("GameStartUpdateOCR")))
        t += timedelta(seconds=6)
    check("20 minutes of a download: not a hang, the download moved the clock", (w.at(plus(20)), w.dog.start.progress > plus(19)), (None, True))
    w.write(line(plus(20, 10), sub("GameStart")))
    check("4 minutes after the download ended: still nothing; 5 minutes after: ended", (w.at(plus(24)), w.at(plus(25))), (None, KILLED))
    check("its text: 25 minutes in, quiet for the last 5", "25 分钟了还没进到游戏里" in w.sent[0][1] and "最近 5 分钟没在下载更新" in w.sent[0][1], True)
    for label, attr, value in (
            ("no snapshot", "snap", None),
            ("MAA 完成 in the snapshot", "snap", {"tasks": [{"task": {"scripts": {"order": [{"uid": "s0"}], "data": {"s0": {"info": {"name": "MAA", "status": "完成"}}}}}}]}),
            ("no process list", "procs", None), ("a different MAA.exe PID", "procs", [("MAA.exe", 19236)]),
            ("PID there but not MAA.exe", "procs", [("svchost.exe", PID)])):
        w = hung("blind-" + str(abs(hash(label))))
        setattr(w, attr, value)
        check("never blind: " + label + ": nothing ended", (w.at(plus(10)), w.kills, w.sent), (None, [], []))
    w = hung("gone")
    w.procs = [("System", 4)]
    w.at(plus(10))
    check("the MAA that began it is gone: the start is forgotten", w.dog.start, None)
    w = hung("retry")
    w.write(banner(plus(10, 5), 19236))
    check("a new MAA's banner clears the open start", w.closed_at(plus(11)), (None, None))
    w.procs = [("MAA.exe", 19236)]
    hang_until(w, plus(17), start=plus(11), pid=19236)
    check("the retry's own clock: 5:00 after its own check screen; the retry's PID is the one ended",
          (w.at(plus(11, 22 + 299)), w.at(plus(11, 22 + 300)), w.kills), (None, KILLED, [(19236, "MAA.exe")]))
    w = hung("same-pid")
    w.write(banner(plus(10, 5)))
    check("a banner from the same PID (reused) still clears it", w.closed_at(plus(11)), (None, None))
    for kind in ("TaskChainError", "TaskChainStopped"):
        w = hung("closed-" + kind)
        w.write(line(plus(10, 1), chain(kind)))
        check(kind + " closes the start", w.closed_at(plus(11)), (None, None))
    w = World("other-chain")
    w.write(line(T0, chain("TaskChainStart")) + line(plus(seconds=40), sub("GameStart", name="Fight"))
            + line(plus(seconds=41), chain("TaskChainCompleted", "Fight")))
    w.at(plus(1))
    check("a Fight press and a Fight end do not touch the start", (w.dog.start.presses, w.dog.start.at), (0, T0))
    w = World("partial")
    whole = line(T0, chain("TaskChainStart"))
    w.write(whole[:40])
    check("reading asst.log: half a line: not read yet", w.closed_at(plus(seconds=1))[1], None)
    w.write(whole[40:])
    w.at(plus(seconds=2))
    check("the rest of it: read once", w.dog.start.at if w.dog.start else None, T0)
    w = World("rotated")
    hang_until(w, plus(2))
    w.at(plus(2))
    w.log.write_bytes((banner(plus(3, 1), 19236) + line(plus(4), chain("TaskChainStart"), 19236)).encode())
    w.at(plus(4, 10))
    check("a rotated log is read from its start", (w.dog.start.pid, w.dog.start.at), (19236, plus(4)))
    w = World("midway")
    filler = line(T0 - timedelta(hours=1), "x" * 300)
    w.write(filler * (W.BACKLOG_BYTES // len(filler) + 50))
    hang_until(w, plus(6))
    check("relay started mid-hang: the backlog finds the start and ends it", w.at(plus(6)), KILLED)
    w = World("old-open")
    w.write(line(T0 - timedelta(hours=12), chain("TaskChainStart"), 777))
    w.procs = [("MAA.exe", PID)]
    check("an old start left open by a MAA that is gone: nothing", (w.at(T0), w.kills), (None, []))
    w = World("off")
    w.dog.active = False
    hang_until(w, plus(10))
    check("not on Windows: never looks", (w.at(plus(10)), w.kills), (None, []))
    w = World("kill-fails")
    w.kill_result = (False, "退出码 128")
    hang_until(w, plus(6))
    check("kill failed: its own title, says so, still one alarm",
          (w.at(plus(6)), "结束 MAA 没成功（退出码 128）" in w.sent[0][1], w.at(plus(7)), len(w.sent)),
          (texts.MAA_START_STUCK_KILL_FAILED, True, None, 1))
    for t in (KILLED, texts.MAA_START_STUCK_KILL_FAILED):
        check(f"{t}: the group route", route_of(t, alert=True), "group")
    for b in (texts.maa_start_stuck_body("09:03", 5, 69, True, "", 5), texts.maa_start_stuck_body("09:03", 25, 0, True, "", 5),
              texts.maa_start_stuck_body("09:03", 5, 69, False, "结束命令 30 秒没返回", 5)):
        check("plain language: " + b[:24], texts.plain(b), [])

    # The restart mark: the shift's clocks restart from the kill, as after AUTO-MAS's own timeout.
    w = hung("mark", 6, state=True)
    w.at(plus(6))
    store = StateStore(w.dog.state_dir)
    check("the kill leaves the timeout mark of its own moment", store.get("marks", "alerted:2026-11-05"), ["超时|MAA|09:09:23"])
    check("runwatch.retry_clock restarts the shift from it",
          runwatch.retry_clock(types.SimpleNamespace(state=types.SimpleNamespace(store=store)),
                               datetime(2026, 11, 5, 9, 0, tzinfo=SERVER_TZ), 87), datetime(2026, 11, 5, 9, 9, 23, tzinfo=SERVER_TZ))
    w = World("mark-failed-kill", state=True)
    w.kill_result = (False, "退出码 128")
    hang_until(w, plus(6))
    w.at(plus(6))
    check("a kill that failed leaves no mark (nothing restarted)", StateStore(w.dog.state_dir).get("marks", "alerted:2026-11-05"), None)
    # audit 11-08 B-05: StartUp's end lost to a rotation does not get a fighting MAA killed.
    w = World("rotated-mid-start")
    w.write(line(T0, chain("TaskChainStart")) + line(plus(seconds=30), sub("StartUpBegin")))
    w.at(plus(seconds=31))
    w.write(line(plus(seconds=60), chain("TaskChainCompleted")))         # written, then rotated before the next read
    w.log.rename(w.log.with_name("asst.bak.log"))
    w.log.write_bytes(line(plus(seconds=70), sub("FightBegin", name="Fight")).encode())
    check("the completion line is read from asst.bak.log", w.closed_at(plus(seconds=75))[1], None)
    w = World("rotated-lost")
    w.write(line(T0, chain("TaskChainStart")) + line(plus(seconds=30), sub("StartUpBegin")))
    w.at(plus(seconds=31))
    w.log.write_bytes(line(plus(seconds=70), chain("TaskChainStart", "Fight")).encode())   # no bak at all
    check("no completion anywhere, but a Fight chain of the same MAA began: start closed", w.closed_at(plus(seconds=75))[1], None)
    check("so nothing is killed 10 minutes into the fight", (w.at(plus(10)), w.kills), (None, []))
    w = World("other-pid-chain")
    w.write(line(T0, chain("TaskChainStart")) + line(plus(seconds=5), chain("TaskChainStart", "Fight"), pid=999))
    w.at(plus(seconds=6))
    check("another MAA's chain does not close this start", w.dog.start and w.dog.start.pid, PID)


def _part_maa_window_overlap():
    """时间窗的 5 分钟余量会伸进下一趟，把下一趟的「开始」当成本趟的悬挂。"""
    from ark_relay.features import outcome

    def ev(*events):
        return "\n".join(f'[2026-08-31 {ts}][INF][Px][Tx] TaskChain{kind} {{"taskchain":"{chain}","uuid":"x"}}'
                         for ts, kind, chain in events)

    def bad(text):
        return [c for c in outcome.maa_checks(text) if not c.ok]

    # The first run: StartUp/Fight/CloseDown pairs; then the second, cut at Infrast's start (completes 21:43).
    OVERLAP = ev(("21:31:10", "Start", "StartUp"), ("21:32:10", "Completed", "StartUp"), ("21:32:11", "Start", "Fight"),
                 ("21:33:30", "Completed", "Fight"), ("21:33:31", "Start", "CloseDown"), ("21:33:35", "Completed", "CloseDown"),
                 ("21:33:50", "Start", "StartUp"), ("21:34:40", "Completed", "StartUp"), ("21:34:41", "Start", "Fight"),
                 ("21:35:20", "Completed", "Fight"), ("21:35:21", "Start", "Infrast"))
    check("越界的下一趟不许算进本趟：没有误报", [c.name for c in bad(OVERLAP)], [])
    real = bad(ev(("21:31:10", "Start", "StartUp"), ("21:32:10", "Completed", "StartUp"), ("21:32:11", "Start", "Infrast")))
    check("真的悬挂还是要报，说的是 Infrast", (len(real) >= 1, any("Infrast" in (c.detail or "") for c in real)), (True, True))
    check("单趟不受影响：全过", [c.name for c in bad(ev(("21:33:50", "Start", "StartUp"), ("21:34:40", "Completed", "StartUp"),
                                                       ("21:35:21", "Start", "Infrast"), ("21:43:20", "Completed", "Infrast")))], [])


def _part_maa_write_master_first():
    """MAA setting writes go to the master copy only (AUTO-MAS copies it over MAA's own config before every run);
    a failure leaves it as it was."""
    from ark_relay.core import mastercfg
    DOC = {"Current": "Default", "Configurations": {"Default": {"TaskQueue": [
        {"Type": "StartUp"}, {"Type": "Infrast", "UsesOfDrones": "Money"}]}}}

    def drones(f: Path) -> str:
        return mastercfg._maa_infrast(json.loads(f.read_text(encoding="utf-8")))["UsesOfDrones"]

    def write(master_doc=DOC):
        """A tree with this master, then write_maa's reply; an exception escaping it is a failure, kept as text."""
        root = tmpdir()
        automas, maa = root / "AUTO-MAS", root / "MAA"
        write_mas_yaml(automas, scripts=[mas_script("abc123", "MaaConfig", {"Info": {"Name": "MAA", "Path": str(maa)}})])
        mf = automas / "data" / "abc123" / "Default" / "ConfigFile" / "gui.new.json"
        mf.parent.mkdir(parents=True)
        if master_doc is not None:
            mf.write_text(master_doc if isinstance(master_doc, str) else json.dumps(master_doc), encoding="utf-8")
        own = _write(maa / "config" / "gui.new.json", json.dumps(DOC))
        try:
            ok, msg = mastercfg.write_maa(automas, "Infrast/UsesOfDrones", "PureGold")
        except Exception as exc:  # noqa: BLE001
            ok, msg = None, f"raised {type(exc).__name__}: {exc}"
        return ok, msg, mf, own

    ok, msg, mf, own = write()
    require("written", ok is True, msg)
    require("master has the new value", drones(mf) == "PureGold", drones(mf))
    require("MAA's own copy untouched", drones(own) == "Money", drones(own))
    ok, msg, mf, own = write(None)
    require("no master copy: refused, says the master is missing", ok is False and "母本" in msg, msg)
    require("no master copy: MAA's own copy untouched", drones(own) == "Money", drones(own))
    ok, msg, mf, own = write({"Current": "Default", "Configurations": {"Default": {"TaskQueue": []}}})
    require("the master has no Infrast task: refused", ok is False, msg)
    ok, msg, mf, own = write("{broken")
    require("the master does not parse: refused without an exception, master untouched",
            ok is False and mf.read_text(encoding="utf-8") == "{broken", msg)
    g = mastercfg._write_maa_copies.__globals__
    real = g["atomic_write_text"]
    g["atomic_write_text"] = lambda path, text: (_ for _ in ()).throw(PermissionError("locked"))
    try:
        ok, msg, mf, own = write()
    finally:
        g["atomic_write_text"] = real
    require("the master fails at write time: refused without an exception", ok is False and "写的时候出错" in msg, msg)
    require("master untouched", drones(mf) == "Money", drones(mf))


def _part_maa_unreachable():
    """MAA 登录不上（进不了游戏）的记账标记、补跑判断和客户端更新后的整轮重跑，对真实语料一致。"""
    import gzip
    import shutil
    from ark_relay.core import collector, notify, texts, engine as eng_mod
    from ark_relay.core.config import SERVER_TZ, Config
    from ark_relay.core.ledger import State
    from ark_relay.features import gameupdate, makeup
    CORPUS = fx_dir(HERE, "gamesim") / "corpus" / "maa" / "history"

    def booked(day: str, stem: str):
        """The corpus record as the collector books it: <history>/<date>/<user>/<stem>.json + .log."""
        root = tmpdir()
        dest = root / day / "arknights"
        dest.mkdir(parents=True)
        shutil.copyfile(CORPUS / day / f"{stem}.json", dest / f"{stem}.json")
        (dest / f"{stem}.log").write_bytes(gzip.decompress((CORPUS / day / f"{stem}.log.gz").read_bytes()))
        return collector.parse_record(dest / f"{stem}.json", root)

    def engine(sd: Path):
        cfg = Config()
        cfg.state_dir = sd
        cfg.automas_dir = None
        cfg.maa_dir = tmpdir()            # MAA's own debug logs: none kept for the corpus runs
        return eng_mod.Engine(cfg, source=_NoSource(), state=State(sd), notifier=Notes3())

    def rerun(sd, r):
        return gameupdate.needs_rerun(sd, r.started, "MAA")

    def alone(r):
        sd = tmpdir()
        e = engine(sd)
        done = makeup.maa_work_done(e, r)
        State(sd).append_ledger(r)
        return done, rerun(sd, r)

    rec = booked("2026-09-23", "MAA-05-00-01")
    check("没进游戏（MAA 未能正确登录 PRTS）：认成明日方舟的失败，记录上写了「进不了游戏」",
          (rec.script, rec.ok, rec.failed_tasks, rec.raw.get("maa_unreachable")), ("MAA", False, ["MAA 未能正确登录 PRTS"], True))
    check("没开始干活，可以补；客户端更新后会重跑它", alone(rec), ("", True))
    rec = booked("2026-08-26", "MAA-11-03-30")
    check("打过仗才失败（MAA 部分任务执行失败）：是失败、有干活的证据、记录上不写「进不了游戏」",
          (rec.ok, bool(rec.raw.get("drop_statistics") or rec.raw.get("stages")), "maa_unreachable" in rec.raw), (False, True, False))
    done, again = alone(rec)
    check("补跑的判断也说不是没进游戏；客户端更新后不重跑", (done != "", again), (True, False))
    rec = booked("2026-09-23", "MAA-05-03-07")
    check("跑成了：成功、不写「进不了游戏」", (rec.ok, "maa_unreachable" in rec.raw), (True, False))
    e = engine(tmpdir())
    seen, disagree = 0, []
    for js in sorted(CORPUS.glob("*/*.json")):
        if js.name == "expected.json" or not js.with_suffix(".log.gz").exists():
            continue
        r = booked(js.parent.name, js.stem)
        if r is None or r.ok or r.script != "MAA" or not r.failed_tasks:
            continue
        seen += 1
        if bool(r.raw.get("maa_unreachable")) != (makeup.maa_work_done(e, r) == ""):
            disagree.append(r.run_id)
    check("一条规则：语料里每一条明日方舟失败（不少于 20 条），记账写的标记和补跑的判断都对得上", (seen >= 20, disagree), (True, []))

    def today_round(*picks, maintenance=False, starts=None):
        """Book the corpus records onto today's ledger (05:00 + one hour each, or `starts`); the last is the round's
        latest attempt. Returns (state dir, engine, last record)."""
        now = datetime.now(tz=SERVER_TZ)
        sd = tmpdir()
        e = engine(sd)
        last = None
        for i, (cday, stem) in enumerate(picks):
            r = booked(cday, stem)
            start = starts[i] if starts else now.replace(hour=5 + i, minute=0, second=1, microsecond=0)
            r.run_id = f"{start:%Y-%m-%d}/arknights/{stem}"
            r.started, r.finished = start, (start + timedelta(minutes=8) if starts else start.replace(minute=10))
            last = r
            if i == len(picks) - 1 and maintenance:
                r.raw.pop("maa_unreachable", None)
                r.raw["maintenance"] = "05:00-10:00"
            e.state.append_ledger(r)
        return sd, e, last

    A, B, OK = ("2026-08-26", "MAA-05-16-47"), ("2026-09-23", "MAA-05-00-01"), ("2026-09-23", "MAA-05-03-07")
    a = booked(*A)
    check("A：失败、吃过理智药、不写「进不了游戏」", (a.ok, bool(a.raw.get("medicine_used")), "maa_unreachable" in a.raw), (False, True, False))
    sd, e, b = today_round(A, B)
    check("同一轮前一次打过仗、后一次（B）没登录上：B 写了「进不了游戏」，补跑不补，客户端更新后不整轮重跑",
          (b.raw.get("maa_unreachable"), makeup.maa_work_done(e, b) != "", rerun(sd, b)), (True, True, False))
    sd, e, b = today_round(A, B, maintenance=True)
    check("B 撞上维护：这一轮打过仗，维护后也不整轮重跑", rerun(sd, b), False)
    today0 = datetime.now(tz=SERVER_TZ).replace(hour=0, minute=0, second=0, microsecond=0)
    sd, e, b = today_round(A, B, starts=[today0 - timedelta(minutes=10), today0 + timedelta(minutes=5)])
    check("跨午夜的一轮（ledger 各按自己的开始日）：前一天打过仗，客户端更新后也不整轮重跑", rerun(sd, b), False)
    sd, e, b = today_round(B)
    check("对照：只有 B 一次：重跑", rerun(sd, b), True)
    sd, e, b = today_round(A, OK, B)
    check("A 和 B 中间跑成过一轮：B 这一轮没开始干活，重跑，补跑的判断也一样", (rerun(sd, b), makeup.maa_work_done(e, b)), (True, ""))
    sd, e, b = today_round(B, maintenance=True)
    check("只有 B 一次、撞上维护：维护后重跑", rerun(sd, b), True)
    # A maintenance attempt whose failure is not a login failure but shows no work is still re-run after the update.
    sd = tmpdir()
    b = booked(*B)
    b.run_id = f"{datetime.now(tz=SERVER_TZ):%Y-%m-%d}/arknights/MAA-05-00-01"
    b.started = b.finished = datetime.now(tz=SERVER_TZ).replace(hour=5, minute=0, second=1, microsecond=0)
    b.failed_tasks = ["MAA 在完成任务前中止"]
    b.raw.pop("maa_unreachable", None)
    b.raw["maintenance"] = "05:00-10:00"
    State(sd).append_ledger(b)
    check("撞上维护、没打过仗的别的失败：维护后照旧重跑", rerun(sd, b), True)
    # Its log unread (no fight count): the marked span reaches 45 minutes past the window, so it may have fought.
    sd = tmpdir()
    b.raw.pop("fight_count", None)
    State(sd).append_ledger(b)
    check("撞上维护、日志没读到的别的失败：拿不准打没打过，不重跑", rerun(sd, b), False)
    for label, maint in (("登录不上", False), ("撞上维护", True)):
        sd, e, b = today_round(A, B, maintenance=maint)
        notes, reran, problems, sent = [], [], [], []
        gameupdate._rerun_script(types.SimpleNamespace(state_dir=sd), b.started,
                                 lambda s: sent.append(s) or (True, "ok"), "MAA", reran, problems, notes)
        why = makeup.maa_round_work_done(State(sd).read_ledger, e.state.read_ledger(f"{b.started:%Y-%m-%d}")[-1], downtime=maint)
        check(f"整轮不补时（{label}）：没派明日方舟，发一条通知说为什么（补跑的同一条理由），大白话",
              (sent, reran, problems, bool(why), notes, [texts.plain(n) for n in notes]),
              ([], [], [], True, [f"MAA：客户端更新好了，这一轮不再整轮补跑：{why}"], [[]]))
        # A fought (fight_count 8, medicine_used 2): the reason names it, not 「拿不准」.
        check(f"{label}：理由说的是前面打过仗、吃过理智药", ("这一轮已经开始干活" in why, "吃过理智药" in why, "拿不准" in why), (True, True, False))
    sd, e, b = today_round(B)
    notes, reran, sent = [], [], []
    gameupdate._rerun_script(types.SimpleNamespace(state_dir=sd), b.started, lambda s: sent.append(s) or (True, "ok"), "MAA", reran, [], notes)
    check("只有 B 一次：照旧补跑、不多说话", (sent, reran, notes), (["MAA"], ["MAA"], []))

    def deferred(e, run_deferred):
        """One _maybe_deferred_update with today's maintenance pending and this run_deferred, its thread joined."""
        real_gu = (gameupdate.pending, gameupdate.run_deferred)
        gameupdate.pending = lambda state_dir: {"明日方舟": "今天官方维护"}
        gameupdate.run_deferred = run_deferred
        try:
            e._maybe_deferred_update()
            t = getattr(e, "_gu_thread", None)
            if t is not None:
                t.join(10)
        finally:
            gameupdate.pending, gameupdate.run_deferred = real_gu

    # Where the note lands: the engine sends run_deferred's notes; not an alarm, so the info route only, never the group.
    sd, e, b = today_round(A, B)
    e._unfinished_queues = lambda *a, **k: []
    e._scripts_running = lambda *a, **k: False

    def _deferred(cfg, now=None, dispatch=None, **k):
        out: list = []
        gameupdate._rerun_script(cfg, now, lambda s: (True, "ok"), "MAA", [], [], out)
        return out, [], []
    deferred(e, _deferred)
    check("不补跑的那句：走通知（Server酱），不进群",
          ([notify.route_of(title, alert=alert) for title, body, alert in e.notifier.sent if "不再整轮补跑" in body], notify._ORDERS["info"]),
          (["info"], ("Server酱",)))

    # Maintenance day: a make-up just dispatched and not yet booked holds the post-queue update, so MAA is not sent twice.
    now = datetime.now(tz=SERVER_TZ)
    day = now.strftime("%Y-%m-%d")
    rec = booked("2026-09-23", "MAA-05-00-01")
    rec.run_id = f"{day}/arknights/MAA-05-00-01"
    rec.started = rec.finished = now.replace(hour=0, minute=0, second=1)
    sd = tmpdir()
    e = engine(sd)
    e.state.append_ledger(rec)
    e._unfinished_queues = lambda *a, **k: []
    ran: list = []

    def run_deferred(cfg, now=None, dispatch=None, **k):
        ran.append(gameupdate.needs_rerun(sd, now, "MAA"))
        return [], [], []
    for result, extra in ((makeup.DISPATCHED, {}), (makeup.OK, {"record": rec.run_id})):
        makeup._write_marker(sd, day, {"MAA": dict({"result": result, "dispatched_at": now.isoformat(), "run_id": rec.run_id,
                                                    "tries": 1}, **extra)})
        deferred(e, run_deferred)
        if result == makeup.DISPATCHED:
            check("维护日补跑在路上：更新没起，没往群里推", (ran, [x for x in e.notifier.sent if x[2]]), ([], []))
    check("补跑落地后：更新照常起", len(ran), 1)


def _part_outcome_main():
    """结果核对：出现在日志里 != 做成了。"""
    from ark_relay.features.outcome import maa_sanity_short, maaend_checks, okww_checks, patch_effect_checks, summarize

    def bad(checks):
        return sorted(c.label for c in checks if not c.ok)

    def ok_bad(text, **kw):
        return bad(okww_checks(text, expect_nest=False, **kw))

    def pe(text, **kw):
        return bad(patch_effect_checks(text, **kw))

    DONE = "DailyTask:Daily Task Completed\n"
    got = okww_checks("NightmareNestTask:opened gray_book_boss\nNightmareNestTask:open_boss_book canxiang\n" + DONE
                      + "ForgeryTask:not enough stamina\n", expect_nest=True)
    check("任务起来了但一场没打：残象聚落判没干成，每日任务算跑完，体力不足不算故障",
          ("残象聚落" in bad(got), "每日任务跑完" not in bad(got), "刷体力" not in bad(got)), (True, True, True))
    got2 = okww_checks("NightmareNestTask:nightmare nest: 列表里没找到指定的点位 ['落渊南丘']\n" + DONE + "ForgeryTask:enter combat None\n",
                       expect_nest=True)
    check("配置里的点位名对不上是故障（不是「已满」），说清是名字对不上让人去核对（不写「多半」）",
          ("残象聚落" in bad(got2), any("核对配置里的名字" in c.detail and "多半" not in c.detail for c in got2 if not c.ok)), (True, True))
    got3 = okww_checks("NightmareNestTask:open_boss_book canxiang\nBox(name='已击败残象：0/41', x=890, y=373) is not complete\n"
                       "NightmareNestTask:enter combat None\n" + DONE + "ForgeryTask:enter combat None\n", expect_nest=True)
    check("真的打了才算干成：有战斗证据就算干成，全都干成时不报警", (bad(got3), summarize(got3, "OK-WW")), ([], None))
    check("点位已打满：正常，不报警", bad(okww_checks("NightmareNestTask:nightmare nest: 指定点位都已打满，跳过\n" + DONE
                                              + "ForgeryTask:used all stamina\n", expect_nest=True)), [])
    check("没配残象聚落时不凭空要求它", ok_bad(DONE + "ForgeryTask:enter combat None\n"), [])
    mtext = "2026-08-27 09:51:24 INFO [App] 自动执行任务完成，关闭自身\n"
    mgot = maaend_checks(mtext, ["2026.08.27-09.44.59.746_SceneAnyEnterWorld.png", "2026.08.27-09.51.23.972_SceneAnyEnterWorld.png"])
    msg = summarize(mgot, "MaaEnd")
    check("MaaEnd 卡弹窗（靠 on_error 截图抓）：「跑完了」不等于「没卡住」，跑完这一项仍算通过，给出带截图名的人话告警",
          ("界面没卡住" in bad(mgot), "MaaEnd 跑完" not in bad(mgot), msg is not None and "没干成" in msg, "SceneAnyEnterWorld" in (msg or "")),
          (True, True, True, True))
    check("MaaEnd 干净跑完：没有截图就不报警", summarize(maaend_checks(mtext, []), "MaaEnd"), None)
    text6 = ("DailyTask:info_set current daily progress 0\nDailyTask:info_set total daily points 110\n"
             "DailyTask:info_set current task claim daily\n" + DONE)
    # 活跃度 >= 100 still keeps expect_stamina (a claim-only run must not skip the stamina farm unnoticed).
    check("开始时已完成仍保留刷体力检查", [c.label for c in okww_checks(text6, expect_nest=True)], ["今日日常此前已完成，本轮仅领奖", "刷体力"])
    got6 = okww_checks(text6, expect_nest=True, expect_stamina=False)
    check("开始时已完成（不要求刷体力）→不报警、只有一条「仅领奖」", (summarize(got6, "OK-WW"), [c.label for c in got6]), (None, ["今日日常此前已完成，本轮仅领奖"]))
    check("已完成但没收尾→要报", summarize(okww_checks("DailyTask:info_set total daily points 110\n", expect_nest=True), "OK-WW") is not None, True)
    check("未满时照常核对（巢穴没打要报）", any(c.label == "残象聚落" and not c.ok for c in okww_checks(
        "DailyTask:info_set total daily points 90\nNightmareNestTask:open_boss_book canxiang\n" + DONE + "ForgeryTask:not enough stamina\n",
        expect_nest=True)), True)

    # Every overlay change: triggered means its own line must be there (2026-09-07 weekly, 09-13 nest real lines).
    WK_RUN, NEST_ONLY, ORDER = "周本改动在跑（进本前读剩余次数）", "巢穴改动在跑（只刷指定点位）", "日常改动在跑（附加任务提到刷体力之前）"
    wk = ("2026-09-07 10:06:33,670 INFO TaskExecutor FarmEchoTask:left_click boss_proceed (1824, 416) after_sleep 1\n"
          "2026-09-07 10:06:35,359 INFO TaskExecutor FarmEchoTask:周本本周剩余次数原文: [本周剩余可收取次数：2/3_1.00, x60_0.79]\n")
    day = ("2026-09-13 09:21:58,916 INFO TaskExecutor NightmareNestTask:opened gray_book_boss\n"
           "2026-09-13 12:45:52,773 INFO TaskExecutor NightmareNestTask:nightmare nest: 只刷 ['落渊南丘']（设置来自母本）\n"
           "2026-09-13 09:33:01,760 INFO TaskExecutor TacetTask:info_set current_stamina 239\n")
    check("周本触发且有痕迹；触发但没痕迹＝改动没跑到；没触发就不评判；读到空列表（证明跑了，没证明读到）不算痕迹",
          (pe(wk), WK_RUN in pe(wk.splitlines()[0] + "\n"), patch_effect_checks(DONE),
           WK_RUN in pe(wk.replace("[本周剩余可收取次数：2/3_1.00, x60_0.79]", "[]"))), ([], True, [], True))
    check("M7 之前的日志没有体力原文＝体力改动没跑", pe(day, tacet_shot_today=True), ["体力读数改动在跑（读字原文进日志）"])
    day += "2026-09-13 09:33:01,700 INFO TaskExecutor TacetTask:体力读字原文（第 1 次）: ['55', '239/240', '+']\n"
    check("巢穴＋顺序都对；刷了无音区但没留图",
          (pe(day, tacet_shot_today=True), "无音区改动在跑（结算页留图）" in pe(day, tacet_shot_today=False)), ([], True))
    check("09-13 09:19 那种：打开了页面却没有「只刷」＝没跑到",
          NEST_ONLY in pe(day.replace("nightmare nest: 只刷 ['落渊南丘']（设置来自母本）", "left_click 已击败残象：0/48")), True)
    check("刷体力在巢穴之前＝顺序改动没生效", ORDER in pe("\n".join(day.splitlines()[2:3] + day.splitlines()[0:2]) + "\n"), True)
    sh = ("[2026-09-14 09:02:17.941][INF][Px14564][Tx21613] asst::FightTimesTaskPlugin::analyze_sanity_remain Current Sanity: 17 , Max Sanity: 210\n"
          '[2026-09-14 09:02:17.941][INF][Px14564][Tx21613] Assistant::append_callback | SubTaskExtraInfo {"class":"asst::FightTimesTaskPlugin","details":{"sanity_cost":25,"series":1,"times_finished":0},"subtask":"FightTimesTask","taskchain":"Fight","taskid":2}\n')
    no_conn = ("[2026-11-09 09:01:43.100][INF][Px12844][Tx3] -----------------------------\n"
               "[2026-11-09 09:01:57.063][INF][Px12844][Tx11] connect return: false\n")
    nxt = ("[2026-11-09 09:03:19.000][INF][Px2236][Tx5] -----------------------------\n"
           + sh.replace("2026-09-14 09:02:17", "2026-11-09 09:04:43").replace("Px14564", "Px2236").replace("Current Sanity: 17", "Current Sanity: 20"))
    for label, text, want in (
            ("MAA 理智不够没打（2026-09-14 剿灭真实行）：17 < 25 且 0 次 = 理智不够", sh, {"have": 17, "cost": 25}),
            ("打了一次就不算", sh.replace('"times_finished":0', '"times_finished":1'), None),
            ("理智够就不算", sh.replace("Current Sanity: 17", "Current Sanity: 90"), None),
            ("没有这些行就不判", "TaskChainStart Fight\n", None),
            ("下一趟（另一个 MAA 进程）读的理智不算到没连上的这一趟", no_conn + nxt, None),
            ("那一趟自己读的照算", nxt, {"have": 20, "cost": 25})):
        check(label, maa_sanity_short(text), want)

    # The weekly boss not claimed is not done (2026-09-14 09:19 real lines).
    WB, CLAIM_RUN = "周本领到了奖励", "周本领奖改动在跑（打完按 F 领奖）"
    wb = ("2026-09-14 10:02:00,000 INFO TaskExecutor FarmEchoTask:info_set Teleport to Boss Weekly Challenge 0\n"
          "2026-09-14 10:02:15,000 INFO TaskExecutor FarmEchoTask:周本本周剩余次数原文: [本周剩余可收取次数：3/3_1.00, x60_0.79]\n"
          "2026-09-14 10:02:30,615 INFO TaskExecutor FarmEchoTask:teleport_to_boss prepared as realm\n"
          "2026-09-14 10:02:32,000 INFO TaskExecutor FarmEchoTask:enter combat None\n"
          "2026-09-14 10:04:16,000 INFO TaskExecutor FarmEchoTask:left_click claim_cancel_button_hcenter_vcenter (538, 675) after_sleep 0\n"
          + DONE + "ForgeryTask:used all stamina\n")
    nowb = "".join(ln for ln in wb.splitlines(keepends=True) if "teleport_to_boss prepared" not in ln and "enter combat" not in ln)
    check("打了没领＝红；没进本不说「打了」；触发→痕迹也报", (WB in ok_bad(wb), ok_bad(nowb).count("周本"), CLAIM_RUN in pe(wb)), (True, 1, True))
    click = "2026-09-14 10:04:20,000 INFO TaskExecutor FarmEchoTask:周本领奖：已点确认\n"
    wb_ok = wb + click + "2026-09-14 10:04:25,000 INFO TaskExecutor FarmEchoTask:周本领奖：回读确认领到，本周剩余 3/3→2/3\n"
    check("回读确认领到＝绿、改动有痕迹", (WB not in ok_bad(wb_ok), pe(wb_ok)), (True, []))

    def wb_detail(text):
        return [c.detail for c in okww_checks(text, expect_nest=False) if c.label == WB]
    # The click alone is logged before anything shows the claim landed.
    check("只有「已点确认」＝不算领到、说没回读、改动没做成",
          (WB in ok_bad(wb + click), wb_detail(wb + click), CLAIM_RUN in pe(wb + click)),
          (True, ["点了确认 1 次、领完没再读次数，没核实领到"], True))
    check("回读次数没变＝红、说没领到", wb_detail(
        wb + click + "2026-09-14 10:04:25,000 INFO TaskExecutor FarmEchoTask:周本领奖：回读次数没变（3/3），这次没领到\n"),
        ["领完再读次数没变 1 次，没领到"])
    check("回读没读到＝红", WB in ok_bad(wb + click + "2026-09-14 10:04:25,000 INFO TaskExecutor FarmEchoTask:周本领奖：回读没读到本周剩余次数\n"), True)
    # Failure lines of the claim hook are not its trace (they used to match 「周本领奖：」).
    for fail_line in ("周本领奖：这一步没做成 WaitFailedException()", "周本领奖：没认出领奖弹窗，整屏读到 [x60_0.79]"):
        check(f"失败行不算痕迹：{fail_line[:12]}", CLAIM_RUN in pe(wb + f"2026-09-14 10:04:20,000 INFO TaskExecutor FarmEchoTask:{fail_line}\n"), True)
    check("本周领满＝绿", WB not in ok_bad(wb.replace("3/3_1.00", "0/3_0.99") + "FarmEchoTask:本周周本次数已领满（0/3），不进本，跳过\n"), True)
    short_label = "周本（结晶波片不足，奖励没领）"
    short_old = wb + "2026-09-14 10:04:20,000 INFO TaskExecutor FarmEchoTask:结晶波片不足，取消并跳过本次周本\n"
    got_old = okww_checks(short_old, expect_nest=False)
    check("波片不足（旧行）＝红、进群、说奖励没领",
          (bad(got_old), "结晶波片不足" in (summarize(got_old, "OK-WW") or ""), [(c.label, c.ok, c.detail) for c in got_old if c.label.startswith("周本")]),
          ([short_label], True, [(short_label, False, "周本奖励没领：结晶波片不足")]))
    short_new = short_old + ("2026-09-14 10:04:21,000 ERROR TaskExecutor FarmEchoTask:这一趟按失败结束："
                             "周本：结晶波片不够领奖（游戏提示「结晶波片不足，无法获取奖励」）\n")
    got_new = okww_checks(short_new, expect_nest=False)
    check("波片不足（新行，覆盖层按失败结束）＝红、进群、说奖励没领",
          (bad(got_new), summarize(got_new, "OK-WW") is not None, [c.label for c in got_new if c.label.startswith("周本")]),
          ([short_label], True, [short_label]))
    got_part = okww_checks(wb_ok + short_new.replace(wb, ""), expect_nest=False)
    check("领到一次后波片不足＝红、说领到几次、进群",
          ([(c.label, c.ok) for c in got_part if c.label.startswith("周本")], summarize(got_part, "OK-WW") is not None),
          ([("周本（这一趟领到了 1 次，之后结晶波片不足，剩下的奖励没领）", False)], True))
    # A genuinely incomplete weekly run still fails and reaches the group: no claim and no shortage explains it.
    check("没进本的周本仍然进群", summarize(okww_checks(nowb, expect_nest=False), "OK-WW") is not None, True)
    wfull = okww_checks(_fx("okww-1006-weekly-full.log").read_text(encoding="utf-8"), expect_nest=False, expect_daily=False, expect_stamina=False)
    check("更新说明里的「结晶波片不足」不再判没干完、不进群", (WB not in bad(wfull), summarize(wfull, "OK-WW")), (True, None))
    real_short = ("2026-10-06 09:21:23,627 INFO TaskExecutor FarmEchoTask:info_set Teleport to Boss Weekly Challenge 0\n"
                  "2026-10-06 09:21:52,194 INFO TaskExecutor FarmEchoTask:周本本周剩余次数原文: [本周剩余可收取次数：3/3_0.99, x60_0.79]\n"
                  "2026-10-06 09:21:59,000 INFO TaskExecutor FarmEchoTask:波片不足挡住开启挑战，点取消跳过本次周本\n"
                  "2026-10-06 09:22:00,000 ERROR TaskExecutor FarmEchoTask:这一趟按失败结束：周本：结晶波片不够领奖（游戏提示「结晶波片不足，无法获取奖励」），点了取消，这一趟没打\n")
    got_real = okww_checks(real_short, expect_nest=False, expect_daily=False, expect_stamina=False)
    check("真的波片不足进群、说奖励没领",
          ("结晶波片不足" in (summarize(got_real, "OK-WW") or ""), [(c.label, c.ok) for c in got_real]), (True, [(short_label, False)]))
    # A changelog or other non-task line carrying the overlay's wording does not count.
    fake = real_short.replace("INFO TaskExecutor FarmEchoTask:波片不足", "INFO MainThread pyappify-update:波片不足")
    check("别的进程行里的波片不足不算",
          summarize(okww_checks(fake, expect_nest=False, expect_daily=False, expect_stamina=False), "OK-WW") is not None, True)
    stop_unknown = wb + "2026-09-14 10:04:21,000 ERROR TaskExecutor FarmEchoTask:这一趟按失败结束：周本：回读没读到本周剩余次数\n"
    check("不认识的画面停下＝红、仍进群；周本打了没领（没有波片不足）仍进群",
          (WB in ok_bad(stop_unknown), summarize(okww_checks(stop_unknown, expect_nest=False), "OK-WW") is not None,
           summarize(okww_checks(wb, expect_nest=False), "OK-WW") is not None), (True, True, True))
    skip_day = nowb.replace("3/3_1.00", "0/3_0.99") + "FarmEchoTask:本周周本次数已领满（0/3），不进本，跳过\n"
    check("0/3 跳过的日子不评判领奖改动（没打就没得领）", pe(skip_day), [])
    # Entered but never fought: the 2026-10-05 morning, 「打完了」 20 s after landing, no FarmEchoTask enter combat.
    oct5 = ("2026-10-05 10:33:22,369 INFO TaskExecutor FarmEchoTask:info_set Teleport to Boss Weekly Challenge 0\n"
            "2026-10-05 10:33:35,438 INFO TaskExecutor FarmEchoTask:left_click boss_proceed (1824, 416) after_sleep 1\n"
            "2026-10-05 10:33:48,793 INFO TaskExecutor FarmEchoTask:teleport_to_boss prepared as realm\n"
            "2026-10-05 10:33:49,173 INFO TaskExecutor FarmEchoTask:start wait in combat\n"
            "2026-10-05 10:33:49,217 INFO TaskExecutor FarmEchoTask:boss_string is []\n"
            "2026-10-05 10:34:08,629 INFO TaskExecutor FarmEchoTask:farm echo walk_find_echo None\n"
            "2026-10-05 10:34:08,702 INFO TaskExecutor FarmEchoTask:周本领奖：打完了，去结晶按 F\n"
            "2026-10-05 10:34:08,702 INFO TaskExecutor FarmEchoTask:start walk_to_treasure\n"
            "2026-10-05 10:34:38,744 INFO TaskExecutor FarmEchoTask:周本领奖：这一步没做成 WaitFailedException()\n"
            "2026-10-05 10:35:53,304 INFO TaskExecutor TacetTask:enter combat None\n")
    check("10-05：说进了本一次没打，不说「打了没领」；别的任务的 enter combat 不算周本开打",
          ([(c.label, c.detail) for c in okww_checks(oct5, expect_nest=False, expect_daily=False, expect_stamina=False)], CLAIM_RUN in pe(oct5)),
          ([("周本", "进了本，但日志里没有开打的记录：一次没打")], False))

    text5 = ("2026-09-13 09:22:07,105 INFO TaskExecutor NightmareNestTask:Box(name='已击败残象：0/41', x=889, y=373, width=195, height=30, confidence=100) is not complete\n"
             + "".join(f"2026-09-13 {t} INFO TaskExecutor NightmareNestTask:left_click 已击败残象：{n} (1729, {y}) after_sleep 2\n"
                       for t, n, y in (("09:22:07,306", "0/41", 347), ("09:24:38,554", "0/48", 567), ("09:26:59,672", "0/48", 722),
                                       ("09:30:25,602", "0/24", 868)))
             + "2026-09-13 09:31:27,063 INFO TaskExecutor NightmareNestTask:nightmare nest: combat detected after pickup\n"
             + DONE + "ForgeryTask:used all stamina\n")
    got5 = okww_checks(text5, expect_nest=True, only_nest="落渊南丘")
    check("只刷落渊南丘（09-13：四个点位全进了）：没有「只刷」= 过滤没生效；三种计数上限 = 进了别的点位，点名 41、48、24；旧判据仍当「有战斗记录」",
          ("残象聚落只刷指定点位（过滤生效）" in bad(got5), "残象聚落没进别的点位" in bad(got5),
           any("41、48、24" in c.detail for c in got5 if not c.ok), "残象聚落" not in bad(got5)), (True, True, True, True))
    text6 = ("NightmareNestTask:nightmare nest: 只刷 ['落渊南丘']（设置来自母本）\n"
             "2026-09-09 09:21:24 NightmareNestTask:left_click 已击败残象：0/41 (1729, 347) after_sleep 2\n"
             "2026-09-09 09:22:21 NightmareNestTask:left_click 已击败残象：0/41 (1729, 347) after_sleep 2\n"
             "2026-09-09 09:26:01 NightmareNestTask:nightmare nest: 指定点位都已打满，跳过\n" + DONE + "ForgeryTask:used all stamina\n")
    check("只刷落渊南丘（09-09：只进了 0/41）：过滤生效且只进一个点位；没配过滤就不加这两条",
          (bad(okww_checks(text6, expect_nest=True, only_nest="落渊南丘")),
           [c.label for c in okww_checks(text6, expect_nest=True) if "指定点位" in c.label or "别的点位" in c.label]), ([], []))


def _part_outcome_nest_words():
    """The nest-filter check says what the log shows, not what might have happened."""
    from ark_relay.core import mastercfg
    from ark_relay.features import outcome
    DAY_1005 = """\
2026-10-05 10:35:06,057 INFO TaskExecutor NightmareNestTask:opened gray_book_boss
2026-10-05 10:35:14,196 INFO TaskExecutor NightmareNestTask:Box(name='已击败残象：0/48', x=889, y=374, width=198, height=30, confidence=100) is not complete
2026-10-05 10:35:14,398 INFO TaskExecutor NightmareNestTask:left_click 已击败残象：0/48 (1729, 348) after_sleep 2
2026-10-05 10:35:18,183 INFO TaskExecutor NightmareNestTask:nightmare nest unreachable, skip this run: go_nest:48:18
"""

    def checks(text, **kw):
        return outcome.okww_checks(text, **dict({"expect_nest": True, "expect_daily": False, "expect_stamina": False}, **kw))

    def other_spots(text, names):
        return {x.label: x.ok for x in outcome.nest_filter_checks(text, names)}.get("残象聚落没进别的点位")

    c = outcome.nest_filter_checks(DAY_1005, "落渊南丘")[0]
    check("10-05 那种（没过滤、点了一个没传送过去）：判过滤没生效、不再说「刷了全部」、说了一个都没刷",
          (c.ok, "刷了全部" in c.detail, "一个都没刷" in c.detail), (False, False, True))
    check("没过滤、一个都没进：说了一个点位都没进",
          "一个点位都没进" in outcome.nest_filter_checks("NightmareNestTask:opened gray_book_boss\n", "落渊南丘")[0].detail)
    nest = [x for x in checks("NightmareNestTask:opened gray_book_boss\nNightmareNestTask:nightmare nest: 只刷 ['落渊南丘']（设置来自母本）\n"
                              "NightmareNestTask:nightmare nest: 只刷指定点位的改动没装上，这一轮不刷巢穴\n", only_nest="落渊南丘")
            if x.label == "残象聚落"]
    check("过滤改动没装上、这一轮没刷：巢穴判没干成，说清是补丁没贴上（有错不报比报错更严重）", ([x.ok for x in nest], "补丁没贴上" in nest[0].detail), ([False], True))
    CRASH = DAY_1005 + """\
2026-10-05 10:35:22,335 ERROR TaskExecutor NightmareNestTask:can't find gray_book_boss, make sure f2 is the hotkey for book
2026-10-05 10:35:22,358 ERROR TaskExecutor DailyTask:NightmareNestTask Failed Traceback (most recent call last):
"""
    by = {x.label: x for x in checks(CRASH, only_nest="落渊南丘")}
    check("10-05 整段（传送不过去、F2 打不开、任务崩了）：「is not complete」那行不算打过，残象聚落判没干成、说一次没打，不写「没进别的点位」",
          (bool(outcome._NEST_ENGAGED.search(CRASH)), by["残象聚落"].ok, "一次没打" in by["残象聚落"].detail, "残象聚落没进别的点位" in by),
          (False, False, True, False))
    check("错误翻译不再说「打了」", "打了" in outcome._okww_error(
        "DailyTask:NightmareNestTask Failed Traceback (most recent call last):\nException: boom"), False)
    check("真打过的早上（10-03 那种）：有 enter combat 就算干成",
          [x.ok for x in checks(DAY_1005.replace("nightmare nest unreachable, skip this run: go_nest:48:18", "enter combat None"))
           if x.label == "残象聚落"], [True])
    TWO = ("NightmareNestTask:nightmare nest: 只刷 ['梦枢天罗', '落渊南丘']（设置来自母本）\n"
           "NightmareNestTask:left_click 已击败残象：0/48 (1729, 348) after_sleep 2\nNightmareNestTask:enter combat None\n"
           "NightmareNestTask:left_click 已击败残象：0/41 (1729, 420) after_sleep 2\nNightmareNestTask:enter combat None\n")
    THREE = TWO + "NightmareNestTask:left_click 已击败残象：0/45 (1729, 500) after_sleep 2\n"
    check("只刷两个：进两个点位不算进了别的；设置只一个却进了两个、设置两个却进了三个（全角逗号）判进了别的",
          (other_spots(TWO, "梦枢天罗,落渊南丘"), other_spots(TWO, "落渊南丘"), other_spots(THREE, "梦枢天罗，落渊南丘")), (True, False, False))
    check("定的两个；全角逗号也认", (list(mastercfg.ONLY_NESTS), mastercfg.nest_names(" 梦枢天罗，落渊南丘 ")),
          (["梦枢天罗", "落渊南丘"], ["梦枢天罗", "落渊南丘"]))

    OLD_STOP = "FarmEchoTask:" + outcome.FAILED_MARK + "周本领奖：点了确认后没等到结算页（没有「退出副本」），停下不按 ESC。\n"
    SECOND = ("DailyTask:info_set total daily points 160\nFarmEchoTask:info_set Teleport to Boss Weekly Challenge 0\n"
              "FarmEchoTask:teleport_to_boss prepared as Weekly Challenge\nFarmEchoTask:周本领奖：认出弹窗，点确认。读到 ...\n"
              "FarmEchoTask:周本领奖：已点确认\n" + OLD_STOP +
              "NightmareNestTask:nightmare nest: 只刷 ['梦枢天罗', '落渊南丘']（设置来自母本）\n"
              "NightmareNestTask:left_click 已击败残象：0/48 (1729, 348) after_sleep 2\nNightmareNestTask:enter combat None\n"
              "NightmareNestTask:nightmare nest: 指定点位都已打满，跳过（截图 nest_all_full）\nDailyTask:Daily Task Completed\n")
    got = {x.label: x for x in outcome.okww_checks(SECOND, expect_nest=True, only_nest="梦枢天罗,落渊南丘")}
    check("日常早做完的第二趟（10-12 11:41 补跑）：认出日常早做完、周本判没干成、说了停在哪、聚落照判、活跃度>=100仍保留刷体力项",
          (got["今日日常此前已完成，本轮仅领奖"].ok, got["周本领到了奖励"].ok, "没等到结算页" in got["周本领到了奖励"].detail,
           [x.ok for k, x in got.items() if k.startswith("残象聚落") and "点位" not in k], "刷体力" in got), (True, False, True, [True], True))
    got = {x.label for x in outcome.okww_checks(SECOND.replace("NightmareNestTask", "X"), expect_nest=True)}
    check("这趟没跑聚落就不判聚落", [k for k in got if k.startswith("残象聚落") and "点位" not in k], [])
    # Today the overlay logs this line and hands the lap back to upstream: still no confirmed claim, so not claimed.
    SECOND_NOW = SECOND.replace(OLD_STOP, "FarmEchoTask:周本领奖：点了确认后没看到「退出副本」，交回上游。整屏读到 挑战成功\n")
    got = {x.label: x for x in outcome.okww_checks(SECOND_NOW, expect_nest=True, only_nest="梦枢天罗,落渊南丘")}
    check("新句子（样本确实换掉了旧句子）：认出日常早做完，周本照样判没领到",
          (outcome.FAILED_MARK in SECOND_NOW, got["今日日常此前已完成，本轮仅领奖"].ok, got["周本领到了奖励"].ok), (False, True, False))

    # Backstop: 「这一趟按失败结束」 or 「附加任务出错」 in the log means the run is not done, whatever else is judged.
    WHY = "周本领奖：点了确认后没等到结算页（没有「退出副本」），停下不按 ESC。"
    TAIL = ("2026-10-12 07:45:20,100 INFO TaskExecutor DailyTask:info_set total daily points 160\n"
            "2026-10-12 07:58:51,996 INFO TaskExecutor DailyTask:Daily Task Completed\n")
    REAL_1141 = ("2026-10-12 07:44:30,000 INFO TaskExecutor FarmEchoTask:info_set Teleport to Boss Weekly Challenge 0\n"
                 "2026-10-12 07:44:40,000 INFO TaskExecutor FarmEchoTask:teleport_to_boss prepared as Weekly Challenge\n"
                 "2026-10-12 07:44:52,609 INFO TaskExecutor FarmEchoTask:周本领奖：已点确认\n"
                 "2026-10-12 07:45:02,499 ERROR TaskExecutor FarmEchoTask:" + outcome.FAILED_MARK + WHY + "\n"
                 "2026-10-12 07:45:02,600 ERROR TaskExecutor DailyTask:附加任务出错，不拖垮当趟日常: " + WHY
                 + " Traceback (most recent call last):\n"
                 '  File "D:\\ark\\okww\\data\\apps\\ok-ww\\working\\src\\task\\DailyTask.py", line 1, in run\n' + TAIL)
    bad = [x for x in outcome.okww_checks(REAL_1141, expect_nest=False, expect_stamina=False) if not x.ok]
    check("11:41 那种：判没干成，同一个原因只报一条（周本那项已经说了），说了停在哪", (len(bad), "没等到结算页" in bad[0].detail if bad else False), (1, True))

    def added(text, label="附加任务出错"):
        return [(x.ok, x.detail) for x in outcome.okww_checks(text, expect_nest=False) if x.label == label]
    # Dailies done, the additional task raised before the weekly book opened: every other item green, so only this catches it.
    ADD_ONLY = "2026-10-05 10:34:52,359 ERROR TaskExecutor DailyTask:附加任务出错，不拖垮当趟日常:  Traceback (most recent call last):\n" + TAIL
    check("只有附加任务出错：判没干成、没写原因就照实说、会推送",
          (added(ADD_ONLY), outcome.summarize(outcome.okww_checks(ADD_ONLY, expect_nest=False), "OK-WW") is not None),
          ([(False, "日志里只有这一句，没写原因")], True))
    check("原因去掉 Traceback 尾巴", [d for _, d in added("2026-09-21 10:21:00,184 ERROR TaskExecutor DailyTask:附加任务出错，不拖垮当趟日常: "
                                                       "Teleport to boss failed Traceback (most recent call last):\n" + TAIL)],
          ["Teleport to boss failed"])
    check("刷声骸按失败结束（不是周本）：判没干成", added("2026-10-12 07:50:00,000 ERROR TaskExecutor FarmEchoTask:" + outcome.FAILED_MARK
                                               + "连续 3 次失败，退出本次任务，不再重试\n" + TAIL, "这一趟按失败结束"),
          [(False, "连续 3 次失败，退出本次任务，不再重试")])
    check("干净的日常早做完（不要求刷体力）：照旧全绿",
          outcome.summarize(outcome.okww_checks(TAIL, expect_nest=False, expect_stamina=False), "OK-WW"), None)


def _part_gamelog_errors():
    """Game-log ERROR lines: the registry of known shapes, check_round's one alarm per round, the wiring in handle."""
    tmp = tmpdir()
    os.environ.update(ARK_STATE_DIR=str(tmp / "state"), ARK_HISTORY_DIR=str(tmp / "history"), ARK_AUTOMAS_DIR="")
    from ark_relay.core import statestore as techlog, texts
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features import errwatch, outcome as ge
    # One real line per known shape, as the machine wrote it.
    SAMPLES = {
        "MAA": [
            "[2026-09-27 09:00:55.117][ERR][AutoStart]              <2> Failed to set startup: No value exists with that name.",
            "[2026-10-02 21:46:55.570][ERR][TaskQueueViewModel]     <2> 识别错误, 已返回",
            "[2026-10-29 21:34:09.756][ERR][GameDataReportService]  <2> Error during HTTP POST request to https://penguin-stats.io/PenguinStats/api/v2/report",
        ],
        "MaaEnd": [
            "[2026-10-21 09:55:08.002] [2026-10-21 09:55:07.977][ERR][Px6540][Tx4086][navigation_state_machine.cpp][L2696][mapnavigator::NavigationStateMachine::FailNavigation] Off-route with no route progress past the wedge timeout; terminating so the pipeline can retry. [current_distance=9.953856] [yaw_error=59.709557] [stalled_ms=0]",
            "[2026-12-03 09:54:27.776] [2026-12-03 09:54:27.756][ERR][Px4920][Tx64811][navigation_state_machine.cpp][L346][mapnavigator::FailNavigation] Dynamic recovery timeout reached and navigation was terminated. [current_distance=1.804508] [yaw_error=3.418830] [stalled_ms=3557]",
            "[2026-09-27 09:33:23.006][ERR][Px23408][Tx41825][TemplateMatcher.cpp][L54][MaaNS::VisionNS::TemplateMatcher::template_match] __CancelButtonType1Icon templ size is too large [image=[258,20,16]] [templ=[29,29,16]]",
            "[2026-09-27 09:43:52.582][ERR][Px23408][Tx41825][Vision/VisionUtils.hpp][L349][MaaNS::VisionNS::correct_roi] roi is out of range [image.size()=[1280,720]] [res=[67,722,143,40]]",
            "[2026-09-27 09:44:13.860][ERR][Px23408][Tx41825][RuntimeCache.cpp][L66][MaaNS::RuntimeCache::set_reco_detail] uid is invalid ",
            "[2026-09-27 09:33:24.290][ERR][Px23408][Tx41825][ActionHelper.cpp][L30][MaaNS::TaskNS::ActionHelper::wait_freezes] failed to get target rect for wait_freezes [noti_ctx.name=__SceneImageCheckFinishExitSuccess]",
            "[2026-09-28 11:09:53.122][ERR][Px9932][Tx43027][PipelineTask.cpp][L292][MaaNS::TaskNS::PipelineTask::recognize_list] get_pipeline_data failed, node not exist [node={\"anchor\":true,\"jump_back\":true,\"name\":\"__ScenePrivateMapSwipeToStep0Anchor\"}]",
        ],
        "OK-WW": [
            "2026-09-27 09:17:33,335 ERROR ok.core.start_controller start_controller:Game window is not connected BitBlt_True_1920x1080",
            "2026-11-22 09:25:05,233 ERROR ok.core.start_controller bitblt_utils:capture_by_bitblt invalid params: hwnd=0, w=1920, h=1080",
            "2026-09-27 09:17:33,339 ERROR ok.core.start_controller start_controller:waiting for game to start error 鸣潮   is not connected, please select the game window.",
            "2026-09-29 09:20:35,119 ERROR ok.core.start_controller start_controller:waiting for game to start error Selected capture method is not supported by the game or your system!",
            "2026-09-27 09:18:09,708 ERROR TaskExecutor bitblt_utils:capture_by_bitblt exception: BitBlt failed",
            "2026-10-05 09:41:00,433 ERROR TaskExecutor post_message:PostMessage error 590386: (1400, 'PostMessage', '无效的窗口句柄。')",
            "2026-09-27 09:21:24,985 ERROR TaskExecutor CombatCheck:target_enemy failed, try recheck break out of combat",
            "2026-09-27 09:21:24,986 ERROR TaskExecutor BaseCombatTask:combat check not in combat",
            "2026-09-30 18:01:49,174 ERROR TaskExecutor Denia:clicked liberation but no effect",
            "2026-11-16 09:58:53,023 ERROR TaskExecutor BaseCombatTask:too long a liberation, the boss was killed by the liberation",
            "2026-10-10 09:06:42,695 ERROR TaskExecutor BaseCombatTask:not in_team while switching",
            "2026-10-15 09:20:31,117 ERROR ok.core.start_controller DeviceManager:refresh error Traceback (most recent call last):",
            "2026-10-15 09:20:31,127 ERROR ok.core.start_controller start_controller:check_device_error exception: 'NoneType' object is not subscriptable Traceback (most recent call last):",
            "2026-10-15 09:20:31,127 ERROR ok.core.start_controller start_controller:waiting for game to start error 'NoneType' object is not subscriptable",
        ],
    }
    ROUND_1015 = """\
2026-10-15 09:20:31,117 ERROR ok.core.start_controller DeviceManager:refresh error Traceback (most recent call last):
  File "D:\\ark\\okww\\data\\apps\\ok-ww\\working\\ok\\util\\window.py", line 343, in is_match
pywintypes.error: (1400, 'GetClassName', '无效的窗口句柄。')
2026-10-15 09:20:31,118 INFO ok.core.start_controller start_controller:start_device: None
2026-10-15 09:20:31,127 ERROR ok.core.start_controller start_controller:check_device_error exception: 'NoneType' object is not subscriptable Traceback (most recent call last):
TypeError: 'NoneType' object is not subscriptable
2026-10-15 09:20:31,127 ERROR ok.core.start_controller start_controller:waiting for game to start error 'NoneType' object is not subscriptable
2026-10-15 09:20:33,135 ERROR ok.core.start_controller start_controller:waiting for game to start error Selected capture method is not supported by the game or your system!
2026-10-15 09:22:59,239 ERROR TaskExecutor CombatCheck:target_enemy failed, try recheck break out of combat
2026-10-15 09:22:59,239 ERROR TaskExecutor BaseCombatTask:combat check not in combat
2026-10-15 09:25:19,909 ERROR TaskExecutor Qingxiao:clicked liberation but no effect
2026-10-15 09:31:40,834 INFO TaskExecutor DailyTask:Daily Task Completed
"""
    # Real failures inside rounds booked as a success: never on the list.
    MUST_PUSH = {
        "OK-WW": [
            "2026-09-29 09:28:53,798 ERROR TaskExecutor DailyTask:can not battle pass, maybe ended",
            "2026-10-05 10:34:50,807 ERROR TaskExecutor FarmEchoTask:farm 4c error, try handle monthly card Traceback (most recent call last):",
            "2026-10-05 10:35:22,335 ERROR TaskExecutor NightmareNestTask:can't find gray_book_boss, make sure f2 is the hotkey for book",
            "2026-10-05 10:34:52,359 ERROR TaskExecutor DailyTask:附加任务出错，不拖垮当趟日常:  Traceback (most recent call last):",
            "2026-10-15 09:25:00,000 ERROR TaskExecutor DeviceManager:refresh error Traceback (most recent call last):",
            "2026-10-15 09:20:31,127 ERROR ok.core.start_controller start_controller:waiting for game to start error 'NoneType' object has no attribute 'hwnd'",
            "2026-11-22 09:30:00,000 ERROR TaskExecutor bitblt_utils:capture_by_bitblt invalid params: hwnd=0, w=1920, h=1080",
            "2026-11-22 09:25:05,233 ERROR ok.core.start_controller bitblt_utils:capture_by_bitblt invalid params: hwnd=1312226, w=0, h=1080",
        ],
        "MAA": [
            "[2026-10-02 23:40:26.537][ERR][VersionUpdateDialogViewModel] <2> mirrorc failed",
            # Made up from the real penguin-stats.io line: the backup domain failing too is not recovered.
            "[2026-10-29 21:34:09.813][ERR][GameDataReportService]  <2> Error during HTTP POST request to https://penguin-stats.cn/PenguinStats/api/v2/report",
        ],
        "MaaEnd": [
            # Made up from the real anchor line: a node that does not exist without being an anchor.
            "[2026-09-28 11:09:53.122][ERR][Px9932][Tx43027][PipelineTask.cpp][L292][MaaNS::TaskNS::PipelineTask::recognize_list] get_pipeline_data failed, node not exist [node={\"jump_back\":true,\"name\":\"SomeNodeThatIsGone\"}]",
            "[2026-12-03 09:54:27.776] [2026-12-03 09:54:27.756][ERR][Px4920][Tx64811][navigation_state_machine.cpp][L346][mapnavigator::FailNavigation] Unhandled fatal navigation failure.",
        ],
    }
    # Entries that may say not-a-fault (line-number free: matched by script and a sample they match).
    NOT_A_FAULT = {
        ("OK-WW", "too long a liberation"),     # OK-WW leaves a fight when a liberation outlives its target; the claim checks it
        ("MAA", "Failed to set startup: No value exists with that name."),   # removing a start-with-Windows value not there
        ("MaaEnd", "templ size is too large"),  # MaaFramework: a template larger than its region counts as not found
        ("MaaEnd", "roi is out of range"),      # MaaFramework drops a search region past the screen (VisionUtils.hpp L347-350)
        ("MaaEnd", "uid is invalid"),           # no detail stored for a recognition that returned early (RuntimeCache.cpp)
        ("MaaEnd", "failed to get target rect for wait_freezes"),   # freeze wait of an inverted node skipped (ActionHelper.cpp)
        ("MaaEnd", '"anchor":true'),            # an [Anchor] candidate whose anchor is not set is skipped by design
    }
    UNKNOWN = ("not known", "unknown", "unexplained", "not found yet", "tbd", "to be checked", "不明", "待查", "没查清")
    entries, problems = ge.parse(ge.REGISTRY.read_text(encoding="utf-8"))
    check("the registry: every line parses, entries for all three scripts", (problems, {e.script for e in entries}),
          ([], {"MAA", "MaaEnd", "OK-WW"}))
    for e in entries:
        hits = [s for s in SAMPLES.get(e.script, []) if e.pattern.search(s)]
        check(f"line {e.line_no} {e.script}: a why of some length not calling the cause unknown, a source, matches a real sample",
              (len(e.why) >= 30, [w for w in UNKNOWN if w in e.why.lower()], len(e.source) >= 10, bool(hits)), (True, [], True, True))
        if e.kind == "not-a-fault":
            check(f"line {e.line_no} {e.script}: not-a-fault is on NOT_A_FAULT",
                  any(k[0] == e.script and any(k[1] in s for s in hits) for k in NOT_A_FAULT), True)
    for script, lines in SAMPLES.items():
        for s in lines:
            check(f"sample is listed: {s[:70]}", ge.known(script, s) is not None, True)
    for script, lines in MUST_PUSH.items():
        for s in lines:
            check(f"real failure is not listed: {s[:70]}", ge.known(script, s), None)

    check("the 10-15 09:20 round (alarm f7a4bb6a): nothing unlisted; the start-wait kinds count as recovered, not not-a-fault",
          (ge.unregistered("OK-WW", ROUND_1015), sorted({e.kind for e, _l, _n in ge.recovered_kinds("OK-WW", ROUND_1015)})), ([], ["recovered"]))
    bad = ("MAA | x | verdict: fine - it is ok | src\n"
           "MAA | ( | verdict: recovered - a long enough reason for a bad regex | src\n"
           "Foo | x | verdict: recovered - a long enough reason for a bad script | src\n"
           "MAA | x | recovered - no verdict: prefix here at all, so it is refused | src\n"
           "MAA | x | verdict: recovered - three parts only\n")
    check("the parser refuses the bad shapes: five bad lines, five problems", len(ge.parse(bad)[1]), 5)
    text = "\n".join(SAMPLES["OK-WW"] + MUST_PUSH["OK-WW"][:1] * 3 + ["2026-10-11 09:00:00,000 INFO fine"])
    check("unregistered: listed lines drop out, the rest folded by shape (one shape left, seen three times)",
          [("battle pass" in line, n) for line, n in ge.unregistered("OK-WW", text)], [(True, 3)])
    check("nothing for a log with listed lines only; an unknown script reads nothing",
          (ge.unregistered("OK-WW", "\n".join(SAMPLES["OK-WW"])), ge.unregistered("X", "\n".join(MUST_PUSH["OK-WW"]))), ([], []))

    ARK = logging.getLogger(errwatch.ARK)
    h = _LogGrab(logging.WARNING)
    ARK.addHandler(h)
    try:
        sd = tmp / "r" / "state"
        sd.mkdir(parents=True)
        logp = _write(tmp / "r" / "OK-WW-09-12-00.log", text)
        started = datetime(2026, 10, 11, 9, 12, tzinfo=SERVER_TZ)
        rec = types.SimpleNamespace(script="OK-WW", run_id="2026-10-11/wuwa/OK-WW-09-12-00", log_path=logp, started=started)
        eng = types.SimpleNamespace(cfg=types.SimpleNamespace(state_dir=str(sd)))
        found = ge.check_round(eng, rec)
        alarm = getattr(h.records[0], errwatch.ALARM, None) if h.records else None
        check("check_round returns the unlisted shape; one pushed WARNING (known recovered lines are INFO), with its own title and body",
              (len(found), len(h.records), alarm),
              (1, 1, (texts.gamelog_unknown_errors("鸣潮"), texts.gamelog_unknown_errors_body("鸣潮", "09:12", 1))))
        check("title and body read as plain words", (texts.plain(alarm[0]), texts.plain(alarm[1])) if alarm else None, ([], []))
        red = techlog.unhandled(techlog.path_for("2026-10-11", sd).read_text(encoding="utf-8"))
        check("one red item quoting the raw line", [("can not battle pass" in t, rec.run_id in t) for _, t in red], [(True, True)])
        h.records.clear()
        info_lines = []
        ih = logging.Handler(logging.INFO)
        ih.emit = lambda r: info_lines.append(r) if r.levelno == logging.INFO else None
        old_lvl = ARK.level
        ARK.setLevel(logging.INFO)
        ARK.addHandler(ih)
        try:
            logp.write_text("\n".join(SAMPLES["OK-WW"]), encoding="utf-8")
            check("a log with listed recovered lines only: nothing unlisted", ge.check_round(eng, rec), [])
            check("... no WARNING pushed, logged as one INFO line naming the run and each kind once, its first line plain words",
                  (h.records, len(info_lines), bool(info_lines) and rec.run_id in info_lines[0].getMessage()
                   and info_lines[0].getMessage().count("combat check not in combat") == 1,
                   [texts.plain(errwatch.first_line(r)) for r in info_lines]), ([], 1, True, [[]]))
        finally:
            ARK.removeHandler(ih)
            ARK.setLevel(old_lvl)
        h.records.clear()
        maa = types.SimpleNamespace(script="MAA", run_id="2026-10-11/ak/MAA-09-00-00", log_path=_write(tmp / "r" / "gui.log", SAMPLES["MAA"][0]),
                                    started=started)
        check("a log with listed not-a-fault lines only: nothing at all", (ge.check_round(eng, maa), h.records), ([], []))
        h.records.clear()
        rec.log_path = tmp / "r" / "missing.log"
        ge.check_round(eng, rec)
        check("an unreadable log is said, never taken as clean", ["日志读不了" in r.getMessage() for r in h.records], [True])
    finally:
        ARK.removeHandler(h)

    src = (RELAY / "ark_relay" / "features" / "handle.py").read_text(encoding="utf-8")
    body = src[src.index("def _handle_success"):src.index("def _retry_healed")]
    check("handle's success path calls gamelog_errors.check_round, after the outcome check's early return",
          ("gamelog_errors.check_round(eng, rec)" in body, body.index("gamelog_errors.check_round") > body.index("_verify_outcome")), (True, True))

    def kind_of(line):
        return [e.pattern.pattern for e, _, _ in ge.recovered_kinds("OK-WW", line)]

    def listed(line):
        return [ge.known("OK-WW", line).pattern.pattern]
    START = "ERROR ok.core.start_controller start_controller:waiting for game to start error "
    ZH_1104 = "2026-11-04 09:21:32,965 " + START + "当前游戏或模拟器不支持选择的截图方式!"
    check("OK-WW v3.7.14 zh_CN (ledger #136): the 11-04 capture-method line is listed, as the recovered English entry",
          (ge.unregistered("OK-WW", ZH_1104), kind_of(ZH_1104) == listed(
              "2026-10-10 09:20:00,000 " + START + "Selected capture method is not supported by the game or your system!")), ([], True))
    ZH_1122 = "2026-11-22 09:25:05,235 " + START + "鸣潮  未连接，请选择正确的游戏窗口。"
    ROUND_1122 = "\n".join([
        "2026-11-22 09:25:05,233 ERROR ok.core.start_controller bitblt_utils:capture_by_bitblt invalid params: hwnd=0, w=1920, h=1080",
        "2026-11-22 09:25:05,234 ERROR ok.core.start_controller start_controller:Game window is not connected BitBlt_True_0x0", ZH_1122])
    check("11-22 #189: all three start-wait lines are registered and count as recovered",
          (ge.unregistered("OK-WW", ROUND_1122), [(e.kind, n) for e, _, n in ge.recovered_kinds("OK-WW", ROUND_1122)]),
          ([], [("recovered", 1)] * 3))
    check("11-22 #189: zh not-connected maps to the listed English not-connected entry",
          kind_of(ZH_1122) == listed("2026-09-27 09:17:33,339 " + START + "鸣潮   is not connected, please select the game window."), True)
    check("a real failure in zh still reaches the group",
          len(ge.unregistered("OK-WW", "2026-11-04 09:30:00,000 ERROR TaskExecutor 无法领取先约电台奖励")), 1)


def _part_m6_counts():
    """M6 (2026-09-23): run counts and sanity spent against the real 09-20..22 logs."""
    from unittest import mock
    from ark_relay.core import plan
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features import annihilation, collector_maa, collector_maaend
    maa = """[2026-09-20 09:02:43.459][INF][TaskQueueViewModel]     <2> 开始行动 1~10 次, -60理智
理智: 117/210
[2026-09-20 09:04:10.692][INF][TaskQueueViewModel]     <2> 1-7 掉落统计:
龙门币 : 720 (+720)
固源岩 : 14 (+14)
基础作战记录 : 13 (+13)
酯原料 : 2 (+2)
破损装置 : 2 (+2)
当前次数 : 10
[2026-09-20 09:04:26.536][INF][TaskQueueViewModel]     <2> 开始行动 11~19 次, -54理智
理智: 57/210
[2026-09-20 09:05:53.031][INF][TaskQueueViewModel]     <2> 1-7 掉落统计:
龙门币 : 1368 (+648)
基础作战记录 : 26 (+13)
固源岩 : 23 (+9)
破损装置 : 3 (+1)
双酮 : 1 (+1)
赤金 : 1 (+1)
酯原料 : 2
当前次数 : 9
[2026-09-20 09:06:15.563][INF][TaskQueueViewModel]     <2> 完成任务: 理智作战
"""
    f = _write(tmpdir() / "maa.log", maa)
    r = collector_maa.parse_maa_log(f)
    check("方舟 09-20 早：次数、理智、酯原料、龙门币",
          (r.get("run_times"), r.get("sanity_spent"), r.get("drop_statistics", {}).get("酯原料"), r.get("drop_statistics", {}).get("龙门币")),
          (19, 114, 2, 1368))
    f.write_text(maa + "[2026-09-20 21:36:28.217][INF][TaskQueueViewModel]     <2> 开始行动 20~21 次, -12理智\n", encoding="utf-8")
    check("方舟 单趟编号", collector_maa.parse_maa_log(f).get("run_times"), 21)
    end = "\n".join(["[2026-09-22 09:47:29.620] 任务开始: 🎱基质刷取",
                     *[f"[2026-09-22 09:4{i}:00.000] 当前理智 {v}/360" for i, v in enumerate([237, 158, 78, 38, 38, 39])],
                     *["[2026-09-22 09:50:42.245] ✅已完成一次基质刷取"] * 5, "[2026-09-22 09:58:39.769] 任务完成: 🎱基质刷取"])
    check("终末地 09-22 理智", collector_maaend._maaend_farm(end).get("maaend_sanity_spent"), 400)
    ov = {"AutoCollectValleyIV": {"type": "switch", "value": True},
          "AutoCollectValleyIVRareRoutes": {"caseNames": ["Route4", "Route5", "Route6", "Route13", "Route14"]},
          "AutoCollectValleyIVCommonRoutes": {"caseNames": []},
          "AutoCollectWuling": {"type": "switch", "value": True},
          "AutoCollectWulingRareRoutes": {"caseNames": [f"Route{i}" for i in (1, 2, 3, 7, 8, 9, 10, 11, 12, 15, 16, 17)]},
          "AutoCollectSchedule": {"caseNames": ["AutoCollectScheduleMonday"]}}
    n_both = plan._collect_route_count(ov)
    ov["AutoCollectWuling"]["value"] = False
    check("采集路线：新两键 17、关掉的区不算 5、已删旧键不再误计 0",
          (n_both, plan._collect_route_count(ov), plan._collect_route_count({"AutoCollectRoutes": {"caseNames": ["a", "b"]}})), (17, 5, 0))
    sun = datetime(2026, 9, 20, 21, 0, tzinfo=SERVER_TZ)
    done_this_week = {"Info": {"Annihilation": "Annihilation"}, "Data": {"AnnihilationCompletedWeek": annihilation.week_key(sun)}}
    with mock.patch.object(annihilation, "_maa_user", lambda d: done_this_week):
        for label, tomorrow, want in (("周日排周一 剿灭照打（新的一周）", sun + timedelta(days=1), False),
                                      ("周五排周六 本周已打满", sun - timedelta(days=2), True)):
            with mock.patch.object(plan, "_tomorrow", lambda t=tomorrow: t):
                check(label, plan._annihilation_done_tomorrow(Path("automas")), want)


def _part_m6_okww():
    """M6 OK-WW report fixes, replayed on the machine's own log slices (fixtures/m6-okww, the 09-21 and 09-22 runs)."""
    from ark_relay.features import outcome as o
    FX = _fx("m6-okww")
    r = o.parse_okww_log(FX / "0921-weekly.log")
    t = (FX / "0921-weekly.log").read_text(encoding="utf-8")
    check("09-21 失败原因不再说「没能退出副本」", r.get("okww_error"), "周本：选了等级后没等到「开启挑战」，没进本，一次没打（等了 10 秒）")
    check("09-21 异常步骤拆到 okww_step_errors、白名单步骤为空",
          ([s for s in r.get("okww_steps", []) if "周本" in s], [s for s in r.get("okww_step_errors", []) if "周本" in s]),
          ([], ["周本（没进本，一次没打，原因见失败于）"]))
    check("09-21 核对：没进本不说「打了」", [(k.label, k.ok, k.detail) for k in o.okww_checks(t, expect_nest=False) if "周本" in k.label],
          [("周本", False, "没进本，一次没打：选了等级后没等到「开启挑战」")])
    r = o.parse_okww_log(FX / "0922-weekly.log")
    t = (FX / "0922-weekly.log").read_text(encoding="utf-8")
    check("09-22 0/3：说清不是这一趟领的，仍算本周已完成（每周记账看「已完成」），核对不报错",
          ([s for s in r.get("okww_steps", []) if "周本" in s], "已完成" in r["okww_steps"][0],
           all(k.ok for k in o.okww_checks(t, expect_nest=False) if "周本" in k.label)),
          (["周本（已完成：进本前读到本周 0/3，早已领满，这一趟没领）"], True, True))
    r = o.parse_okww_log(_write(tmpdir() / "_m6_tacet_tmp.log", (FX / "0921-tacet.log").read_text(encoding="utf-8")))
    check("没有领奖框原文时照旧：最后一次读数 0", (r.get("okww_stamina_left"), r.get("okww_stamina_left_exact")), (0, False))


def _part_collector_db_order_and_oserror():
    """history.db: ties ordered by (timestamp, id); a locked db.stat() is tracked; corrupt JSON, a failing stat() and
    malformed data/sanity fields never crash parse_record() or scan()."""
    import time
    from ark_relay.core import collector
    from ark_relay.core.config import SERVER_TZ

    def row(rid, t_iso, ts, user="arknights", script="MAA", data="{}"):
        return (rid, t_iso, ts, t_iso[:10], user, script, "ok", "Success!", data, f"{t_iso[:10]}/{rid}/0.log", "", "[]")

    ts, t_iso = 1793149260.5, "2026-10-28T05:01:00.500000+04:00"
    id_lo, id_hi = "0000aaaa-1111-2222-3333-444455556666", "ffffbbbb-1111-2222-3333-444455556666"
    root_a = tmpdir() / "db_order_a"
    hist_a = _history_db(root_a, [row(id_hi, t_iso, ts), row(id_lo, t_iso, ts)])   # rowid order disagrees with id order
    for rid in (id_lo, id_hi):
        _write(hist_a / "2026-10-28" / rid / "0.log", "[2026-10-28 09:01:00.000] 开始任务\n[2026-10-28 09:05:00.000] 任务完成\n")
    check("_db_rows tie-breaks equal timestamp by id ascending", [r[0] for r in collector._db_rows(hist_a)], [id_lo, id_hi])
    ids_a = [r.run_id for r in collector.scan(hist_a, set())]
    check("scan assigns base to smaller id and suffixed run_id to larger id",
          ids_a, ["2026-10-28/arknights/MAA-05-01-00", f"2026-10-28/arknights/MAA-05-01-00-{id_hi[:8]}"])
    seen = set(ids_a)
    check("rescan with seen returns empty (no duplicate booking)", collector.scan(hist_a, seen), [])
    _history_db(root_a, [row(id_lo, t_iso, ts), row(id_hi, t_iso, ts)])    # VACUUM / rowid reorder: run_ids must not change
    check("after opposite insertion order, _db_rows keeps same order and scan with original seen still returns []",
          ([r[0] for r in collector._db_rows(hist_a)], collector.scan(hist_a, seen)), ([id_lo, id_hi], []))

    db_file = root_a / "data" / "history.db"
    real_stat = Path.stat
    warns = _LogGrab(logging.WARNING)
    collector.log.addHandler(warns)
    saved_streak = collector._db_fail_streak[0]
    collector._db_fail_streak[0] = 0

    def deny(path, why):
        def stat(self, *a, **kw):
            if self == path:
                raise PermissionError(13, why)
            return real_stat(self, *a, **kw)
        return stat

    Path.stat = deny(db_file, "history.db locked (test)")
    try:
        for _ in range(4):
            check("locked history.db returns []", collector._db_rows(hist_a), [])
        now = datetime(2026, 11, 26, 10, 0, tzinfo=SERVER_TZ)
        check("PermissionError on stat: streak incremented (tracked, not swallowed as missing), next_moment schedules the retry, "
              "exactly one WARNING on the first failure of the streak",
              (collector._db_fail_streak[0], collector.next_moment(now), len([r for r in warns.records if "历史记录库读不了" in r.getMessage()])),
              (4, (now + timedelta(seconds=45), "重读 AUTO-MAS 的 history.db"), 1))
    finally:
        Path.stat = real_stat
        collector.log.removeHandler(warns)
    check("after lock clears, _db_rows succeeds and resets streak", (len(collector._db_rows(hist_a)), collector._db_fail_streak[0]), (2, 0))
    empty_root = tmpdir() / "no_db" / "history"
    empty_root.mkdir(parents=True)
    check("missing history.db returns [] without raising streak", (collector._db_rows(empty_root), collector._db_fail_streak[0]), ([], 0))
    collector._db_fail_streak[0] = saved_streak
    hroot = tmpdir() / "hist_bad"
    day_dir = hroot / "2026-11-26" / "arknights"
    day_dir.mkdir(parents=True)
    bad_json, good_json = day_dir / "MAA-05-00-01.json", day_dir / "MAA-05-05-00.json"
    bad_json.write_bytes(b'{"maa_result": "\xe4\xb8')  # truncated multi-byte UTF-8
    _write(good_json, json.dumps({"maa_result": "Success!"}))
    _write(day_dir / "MAA-05-05-00.log", "[2026-11-26 09:05:00.000] 开始\n[2026-11-26 09:10:00.000] 完成\n")
    old = time.time() - 600
    for f in (bad_json, good_json):
        os.utime(f, (old, old))
    good_rec = collector.parse_record(good_json, hroot)
    check("corrupt UTF-8 JSON skipped, sibling valid JSON still parsed",
          (collector.parse_record(bad_json, hroot), good_rec.run_id if good_rec else ""), (None, "2026-11-26/arknights/MAA-05-05-00"))
    no_log_json = _write(day_dir / "MAA-05-06-00.json", json.dumps({"maa_result": "Success!"}))
    Path.stat = deny(no_log_json, "json stat locked (test)")      # stat() fails inside _record_identity after read_text()
    try:
        rec = collector.parse_record(no_log_json, hroot)
    finally:
        Path.stat = real_stat
    check("transient stat OSError in _record_identity falls back to started without raising",
          (rec is not None, rec.run_id if rec else "", rec.finished == rec.started if rec else False),
          (True, "2026-11-26/arknights/MAA-05-06-00", True))

    rid_bad = "11112222-3333-4444-5555-666677778888"
    hist_bad = _history_db(tmpdir() / "db_malformed", [row(rid_bad, "2026-10-28T06:00:00+04:00", 1793152800.0, "endfield", "MaaEnd",
                                                           json.dumps({"sanity": {"kind": "snapshot", "value": "not-an-int"}}))])
    _write(hist_bad / "2026-10-28" / rid_bad / "0.log", "[2026-10-28 10:00:00.000] 开始\n[2026-10-28 10:01:00.000] 结束\n")
    check("malformed sanity string in history.db still yields record without crashing",
          [(r.run_id, r.ok) for r in collector.scan(hist_bad, set())], [("2026-10-28/endfield/MaaEnd-06-00-00", True)])


def _part_slice_l_activity_and_okww_outcome():
    """activity.next_moment past the retry, weekly unverified + short, boss-full farm."""
    from ark_relay.core import collector, texts
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features import activity, makeup, outcome
    st_dir = tmpdir()

    def at(hh, mm, ss=0):
        return datetime(2026, 11, 26, hh, mm, ss, tzinfo=SERVER_TZ)
    activity._write(st_dir, "2026-11-26", {
        "booked": at(9, 30).isoformat(), "run_id": "OK-WW-09-18-00", "points": 80, "due": at(21, 30).isoformat(), "tries": 1,
        "result": "couldnt_run", "dispatched_at": at(21, 40).isoformat(), "note": "调度程序没回应"})
    RETRY = (at(21, 45), "鸣潮活跃晚班补再派一次")
    check("activity.next_moment: 冷却未满（21:41）返回 21:45 重试时刻；正好到达冷却边界（21:45:00）返回 None，不触发 1 秒空转",
          (activity.next_moment(st_dir, at(21, 41)), activity.next_moment(st_dir, at(21, 45))), (RETRY, None))
    orig_blocked = makeup._blocked
    try:
        makeup._blocked = lambda e, now: "正在刷声骸"
        eng = types.SimpleNamespace(cfg=types.SimpleNamespace(state_dir=st_dir), notifier=types.SimpleNamespace(send=lambda *a, **k: []))
        check("冷却已过但正在刷声骸：maybe_run 暂不派；仍处于 couldnt_run：next_moment 返回 None，不返回过去时刻",
              (activity.maybe_run(eng, at(21, 46)), activity.next_moment(st_dir, at(21, 46))), (False, None))
    finally:
        makeup._blocked = orig_blocked
    check("传 UTC 时区 now 同样换算到服务器时区", activity.next_moment(st_dir, at(21, 41).astimezone(timezone.utc)), RETRY)
    # Weekly: verified + unverified claims + waveplates short: never missed, never 「已完成」.
    HEAD = "2026-11-26 10:01:00,000 INFO TaskExecutor FarmEchoTask:info_set Teleport to Boss Weekly Challenge 0\n"
    OCR = "2026-11-26 10:02:00,000 INFO TaskExecutor FarmEchoTask:周本本周剩余次数原文: [本周剩余可收取次数：{k}/3_0.99, x60_0.79]\n"
    CLAIM = "2026-11-26 10:03:00,000 INFO TaskExecutor FarmEchoTask:周本领奖：已点确认\n"
    BACK = "2026-11-26 10:03:05,000 INFO TaskExecutor FarmEchoTask:周本领奖：回读确认领到，本周剩余 {k}/3→{n}/3\n"
    SAME = "2026-11-26 10:03:05,000 INFO TaskExecutor FarmEchoTask:周本领奖：回读次数没变（{k}/3），这次没领到\n"
    SHORT = "2026-11-26 10:05:00,000 INFO TaskExecutor FarmEchoTask:结晶波片不足，取消并跳过本次周本\n"
    NOWAVE = ("2026-11-26 10:05:00,000 INFO TaskExecutor FarmEchoTask:波片不足挡住开启挑战，点取消跳过本次周本\n"
              "2026-11-26 10:05:01,000 ERROR TaskExecutor FarmEchoTask:这一趟按失败结束：周本：结晶波片不够领奖"
              "（游戏提示「结晶波片不足，无法获取奖励」），点了取消，这一趟没打\n")
    ONE = HEAD + OCR.format(k=3) + CLAIM + BACK.format(k=3, n=2)

    def done_said(text):
        return any("已完成" in s for s in outcome._okww_steps(text, 0))

    mixed = ONE + OCR.format(k=2) + CLAIM + SHORT
    reason = outcome.weekly_incomplete_reason(mixed)
    check("第 1 圈核实 + 第 2 圈未核实 + 第 3 圈波片不足：weekly_incomplete_reason 非空", ("没核实领到" in reason, texts.plain(reason)), (True, []))
    steps_mixed, errs_mixed = outcome._okww_steps_split(mixed, 0)
    check("日报步骤绝不写「已完成」；异常步骤拆入 okww_step_errors 写清未领满、未核实与波片不足",
          (any("已完成" in s for s in steps_mixed), steps_mixed, errs_mixed),
          (False, [], ["周本（未领满：只领了 1 次，本周还剩 2 次；另有点了确认 1 次、领完没再读次数，没核实领到；剩下的奖励没领：结晶波片不足）"]))
    check("okww_checks 判失败并同时带波片不足与未核实明细",
          [(c.ok, outcome.WEEKLY_SHORT_SAY in c.detail, "没核实领到" in c.detail, texts.plain(c.label), texts.plain(c.detail))
           for c in outcome.okww_checks(mixed, expect_nest=False, expect_daily=False, expect_stamina=False) if "周本" in c.label],
          [(False, True, True, [], [])])
    old_stop = ONE + CLAIM + NOWAVE
    check("旧版波片不足带「这一趟按失败结束」＋未核实：weekly_incomplete_reason 仍非空且日报不写已完成",
          (bool(outcome.weekly_incomplete_reason(old_stop)), done_said(old_stop)), (True, False))
    same_short = ONE + CLAIM + SAME.format(k=2) + SHORT
    check("第 2 圈回读次数没变 + 波片不足：weekly_incomplete_reason 非空且日报不写已完成",
          ("次数没变" in outcome.weekly_incomplete_reason(same_short), done_said(same_short)), (True, False))
    check("剩余 0/3 但另有未核实点击 + 波片不足：异常进 step_errors 写「领奖有异常」且白名单为空",
          outcome._okww_steps_split(HEAD + OCR.format(k=1) + CLAIM + BACK.format(k=1, n=0) + CLAIM + SHORT, 0),
          ([], ["周本（领奖有异常：领了 1 次，本周已领满；另有点了确认 1 次、领完没再读次数，没核实领到；剩下的奖励没领：结晶波片不足）"]))
    legit = ONE + NOWAVE
    check("对照：全部已核实 + 波片不足：仍返回空 reason，因未领满拆入 step_errors",
          (outcome.weekly_incomplete_reason(legit), *outcome._okww_steps_split(legit, 0)),
          ("", [], ["周本（未领满：只领了 1 次，本周还剩 2 次；剩下的奖励没领：结晶波片不足）"]))

    # The boss's breakthrough material full, the farm stopped: _okww_farm does not report 「无音区（日志里没有序号）」.
    L = "2026-11-26 09:20:0{} INFO TaskExecutor TacetTask:{}\n"
    KEEP = "体力先留着不刷（无音区关着，等定下一个刷什么）"
    FULL = "强敌·莉莉共鸣者突破材料（已满，未刷）"
    boss_full = L.format(1, "强敌领奖：莉莉的共鸣者突破材料 46/46") + L.format(2, f"强敌领奖：莉莉的共鸣者突破材料已经够了（46/46），{KEEP}")
    for tag, sample in (("读到 46/46 已满", boss_full),
                        ("培养目标页不再列这一行", L.format(1, f"强敌领奖：莉莉的共鸣者突破材料已经够了（培养目标页上不再列这一行），{KEEP}")),
                        ("左栏无培养目标", L.format(1, "强敌领奖：莉莉的共鸣者突破材料已经够了（素材获取左栏没有「培养目标」这一格，"
                                                   f"莉莉练满了或培养目标已取消），{KEEP}"))):
        farm, reward = outcome._okww_farm(sample)
        check(f"{tag}：标明强敌已满未刷、不报无音区，文案过 plain()", (farm, reward, texts.plain(farm)), (FULL, "", []))
    parsed = collector.parse_okww_log(_write(tmpdir() / "boss_full.log", boss_full))
    check("parse_okww_log：okww_farm 记强敌已满且不写无音区产出", (parsed.get("okww_farm"), "okww_farm_reward" in parsed), (FULL, False))
    check("若满后确实传送去刷了无音区：照常识别该无音区", outcome._okww_farm(
        boss_full + "2026-11-26 09:21:00,000 INFO TaskExecutor TacetTask:info_set Teleport to Tacet Suppression 1\n")[0].startswith("无音区·"), True)
    check("强敌体力不足停刷（无无音区传送）：不误报无音区", outcome._okww_farm(
        L.format(1, "强敌领奖：莉莉的共鸣者突破材料 9/46") + L.format(2, "强敌领奖：体力 30 + 备用 0 不够领一次的 60，这趟刷完")), ("", ""))


def _part_maa_zero_fight_alarm_1203():
    """MAA IfFight=True spending 0 sanity / 0 fights alarms cleanly; IfFight=False and annihilation pass."""
    from ark_relay.core import ledger as ledger_mod, texts
    from ark_relay.core.config import SERVER_TZ, Config, RunRecord
    from ark_relay.core.engine import Engine
    from ark_relay.core.ledger import State
    from ark_relay.features import handle, outcome
    from ark_relay.features.collector_maa import parse_maa_log

    def chain(t, kind, name, taskid):
        return f'[2026-12-02 {t}][INF] Assistant::append_callback | TaskChain{kind} {{"taskchain":"{name}","taskid":{taskid}}}'
    asst_base = "\n".join(chain(t, k, n, i) for t, k, n, i in (
        ("21:32:05", "Start", "StartUp", 1), ("21:33:00", "Completed", "StartUp", 1), ("21:33:01", "Start", "Fight", 2),
        ("21:33:05", "Completed", "Fight", 2), ("21:33:06", "Start", "Infrast", 3), ("21:40:00", "Completed", "Infrast", 3),
        ("21:40:01", "Start", "CloseDown", 4), ("21:40:05", "Completed", "CloseDown", 4)))
    no_fight_log = "\n".join(ln for ln in asst_base.splitlines() if "Fight" not in ln)

    def said(log, raw, expect, stage):
        return outcome.summarize(outcome.maa_checks(log, raw=raw, expect_fight=expect, stage=stage), "MAA")

    msg_zero = said(asst_base, {"fight_count": 0}, True, "OS-4")
    check("IfFight=True + 0 fights fails", msg_zero is not None and "OS-4" in msg_zero and "0 理智" in msg_zero, True)
    check("zero-fight alarm wording passes texts.plain", texts.plain(said(asst_base, {"fight_count": 0}, True, "1-7") or ""), [])
    check("IfFight=True without Fight chain fails", said(no_fight_log, {}, True, "OS-4") is not None, True)
    for label, log, raw, expect, stage in (
            ("IfFight=False + 0 fights is green (an intended rest day)", no_fight_log, {"fight_count": 0}, False, "1-7"),
            ("annihilation pass skipped by regular-fight check", asst_base, {"annihilation": True, "fight_count": 0}, True, "OS-4"),
            ("IfFight=True + 72 sanity spent is green", asst_base, {"sanity_spent": 72, "fight_count": 6, "stages": ["1-7"]}, True, "1-7")):
        check(label, said(log, raw, expect, stage), None)

    # End to end: handle._verify_outcome with maa_sanity_short marks raw and sends MAA_SANITY_SHORT (non-annihilation wording).
    root = tmpdir("maa-zero-fight-")
    automas, maa_dir, state_dir = root / "AUTO-MAS", root / "MAA", root / "state"
    state_dir.mkdir(parents=True)
    _write(automas / "config" / "ScriptConfig.json", json.dumps({
        "instances": [{"uid": "m1", "type": "MaaConfig"}],
        "m1": {"Info": {"Name": "MAA", "Path": str(maa_dir)}, "UserData": {"u1": {
            "Info": {"Name": "ark", "Status": True, "RemainedDay": 10},
            "Stage": {"StageMode": "Fixed", "Stage": "1-7", "MedicineNumb": 0}, "Task": {"IfFight": True}}}}}))
    _write(maa_dir / "debug" / "asst.log",
           "[2026-12-03 09:00:00][INF] Assistant::append_callback | TaskChainStart {\"taskchain\":\"StartUp\"}\n"
           "[2026-12-03 09:01:00][INF] Assistant::append_callback | TaskChainCompleted {\"taskchain\":\"StartUp\"}\n"
           "[2026-12-03 09:01:05][INF] Assistant::append_callback | TaskChainStart {\"taskchain\":\"Fight\"}\n"
           "[2026-12-03 09:01:10][INF] analyze_sanity_remain Current Sanity: 3 , Max Sanity: 135\n"
           "[2026-12-03 09:01:11][INF] SubTaskExtraInfo {\"details\":{\"sanity_cost\":6,\"series\":1,\"times_finished\":0}}\n"
           "[2026-12-03 09:01:15][INF] Assistant::append_callback | TaskChainCompleted {\"taskchain\":\"Fight\"}\n")
    notes = _Notes()
    eng = Engine(Config(history_dir=root, automas_dir=automas, maa_dir=maa_dir, state_dir=state_dir), _NoSource(), State(state_dir), notes)
    rec = RunRecord(run_id="2026-12-03/arknights/MAA-01-00-00", script="MAA", user="ark", started=datetime(2026, 12, 3, 9, 0, tzinfo=SERVER_TZ),
                    finished=datetime(2026, 12, 3, 9, 2, tzinfo=SERVER_TZ), ok=True, failed_tasks=[], raw={"fight_count": 0})
    msg_short = handle._verify_outcome(eng, rec)
    check("sanity short sends MAA_SANITY_SHORT without ROUND_INCOMPLETE",
          (msg_short, rec.raw.get("maa_sanity_short"), len(notes.sent), notes.sent[0][0] if notes.sent else "",
           "剿灭" not in (notes.sent[0][1] if notes.sent else "")), (None, {"have": 3, "cost": 6}, 1, texts.MAA_SANITY_SHORT, True))

    # MAA's GUI skipping Fight with 「关卡计划内没有当日开放的关卡」 and selected null.
    raw_skip = parse_maa_log(_write(root / "gui_skip.log", "\n".join([
        '[2026-12-04 00:15:16.970][INF][TaskQueueViewModel] <2> Index 0, Type "StartUp", Name 开始唤醒, IsEnable true',
        '[2026-12-04 00:15:16.972][INF][TaskQueueViewModel] <2> Index 1, Type "Fight", Name 理智任务, IsEnable true',
        '[2026-12-04 00:15:16.973][INF][FightSettingsUserControlModel] <2> GetFightStage: from ["DS-2"], selected null',
        '[2026-12-04 00:15:16.974][WRN][TaskQueueViewModel] <2> 关卡计划内没有当日开放的关卡',
        '[2026-12-04 00:15:16.974][INF][TaskQueueViewModel] <2> 理智任务 任务跳过',
        '[2026-12-04 00:15:16.975][INF][TaskQueueViewModel] <2> Index 2, Type "Infrast", Name 基建换班, IsEnable true'])))
    rej_skip = raw_skip.get("maa_config_rejected", "")
    check("GUI stage skip populates maa_config_rejected with DS-2 (not null); plain_rejected maps it to stage unreachable",
          (rej_skip, ledger_mod.plain_rejected(rej_skip)), ("理智任务 关卡计划内没有当日开放的关卡，关卡 DS-2", "关卡 DS-2 当时走不到"))
    skip_true, skip_none = said(no_fight_log, raw_skip, True, "DS-2"), said(no_fight_log, raw_skip, None, "")
    check("GUI stage skip alarms for both expect_fight=True and expect_fight=None",
          (bool(skip_true) and "关卡计划内没有当日开放的关卡" in skip_true and "DS-2" in skip_true,
           bool(skip_none) and "关卡计划内没有当日开放的关卡" in skip_none and "DS-2" in skip_none,
           texts.plain((skip_true or "").replace("DS-2", "1-7")), texts.plain((skip_none or "").replace("DS-2", "1-7"))), (True, True, [], []))
    check("GUI stage skip remains green when expect_fight=False", said(no_fight_log, raw_skip, False, "DS-2"), None)


if __name__ == "__main__":
    sys.exit(run_parts([
        _part_activity_topup, _part_attempts_streak, _part_claim_no_claim_gate, _part_drops, _part_episodes,
        _part_flush_waits_own_script, _part_gathering_route_node_failed, _part_healthcheck_annihilation, _part_kuro_error_code,
        _part_logfile_silent, _part_logslice_new_year, _part_main_logfile_silent, _part_monthcard, _part_nofarm_visible,
        _part_refresh_raw_unread, _part_revive_gates, _part_scan_skips_seen, _part_setup_tasks_verify, _part_tape,
        _part_transitional, _part_undone_fallback_full, _part_verdict_no_history_log, _part_weekly_three_claims, _part_maa_checks,
        _part_maa_closedown_postaction, _part_maa_config_rejected, _part_maa_start_watchdog, _part_maa_window_overlap,
        _part_maa_write_master_first, _part_maa_unreachable, _part_outcome_main, _part_outcome_nest_words, _part_gamelog_errors,
        _part_m6_counts, _part_m6_okww, _part_collector_db_order_and_oserror, _part_slice_l_activity_and_okww_outcome,
        _part_maa_zero_fight_alarm_1203]))
