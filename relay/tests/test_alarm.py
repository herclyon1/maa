"""WeChat group alarms, error forwarding, alert log, Mac push, and notification routing."""
from __future__ import annotations

# ruff: noqa: PLC0415
import json
import logging
import os
import re
import sys
import threading
import time
import types
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _fakes import Notes5 as _Notes, _NoSource
from _parts import check, fails, fx_dir, mas_queue, mas_script, require, run_parts, tmpdir, write_mas_yaml

_SHARED = (check, fails, fx_dir, require, tmpdir)
# relay/ first for every part, as each part used to put it (run_parts restores sys.path after one)
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
_USERS = {"MAA": "arknights", "MaaEnd": "endfield", "OK-WW": "wuwa"}


def _env(tmp, history=True, cos=False, **extra):
    """State (and history) under tmp; every real push channel switched off."""
    env = {"ARK_STATE_DIR": str(tmp / "state"), "SERVERCHAN_KEY": "", "WECOM_CORPID": "", "WECOM_SECRET": "",
           "WECOM_BOT_URL": "", "ARK_PHONE_TOPIC": ""}
    if history:
        env.update(ARK_HISTORY_DIR=str(tmp / "history"), ARK_AUTOMAS_DIR="")
    if cos:
        env.update(COS_SECRET_ID="", COS_SECRET_KEY="", COS_BUCKET="", COS_REGION="")
    os.environ.update(env, **extra)


def _automas(queues):
    """An AUTO-MAS config dir: queues = [(name, [times], [script kinds])]."""
    root = tmpdir()
    specs = [("MAA", "MaaConfig", r"D:\ark\MAA"), ("MaaEnd", "MaaEndConfig", r"D:\ark\MaaEnd"),
             ("OK-WW", "OkwwConfig", r"D:\ark\okww")]
    scripts = [mas_script(f"s-{k}", typ, {"Info": {"Name": k, "Path": p}}) for k, typ, p in specs]
    qlist = [mas_queue(f"q{n}", {"Name": name, "TimeEnabled": True},
                       times=[(f"t{i}", {"Enabled": True, "Time": t}) for i, t in enumerate(times)],
                       items=[(f"i{i}", {"ScriptId": f"s-{k}"}) for i, k in enumerate(kinds)])
             for n, (name, times, kinds) in enumerate(queues)]
    write_mas_yaml(root, scripts=scripts, queues=qlist)
    return root


def _engine(automas, notes, **cfg_over):
    """An engine on a fresh state dir with the game PC, outcome check and evidence stubbed."""
    from ark_relay.core import engine as eng_mod
    from ark_relay.core.config import Config
    from ark_relay.core.ledger import State
    cfg = Config()
    cfg.state_dir, cfg.automas_dir, cfg.maa_dir = tmpdir(), automas, None
    for k, v in cfg_over.items():
        setattr(cfg, k, v)
    e = eng_mod.Engine(cfg, source=_NoSource(), state=State(cfg.state_dir), notifier=notes)
    e._scripts_running = lambda: False
    e._script_running = lambda name: False
    e._unfinished_queues = lambda now, entries: []
    e._deferred_update_busy = lambda: False
    e._verify_outcome = lambda r: None
    e._archive_maaend_evidence = lambda r: None
    e._maintenance_today = lambda game: False
    return e


def _rec(script, started, ok=False, failed=None, raw=None, transitional=False, tag="", fail="日常",
         dur=timedelta(minutes=20)):
    from ark_relay.core.config import RunRecord
    user = _USERS[script]
    return RunRecord(run_id=f"{started:%Y-%m-%d}/{user}/{script}-{started:%H-%M-%S}{tag}", script=script,
                     user=user, started=started, finished=started + dur, ok=ok,
                     failed_tasks=list(failed if failed is not None else ([] if ok or transitional else [fail])),
                     raw=dict(raw or {}), transitional=transitional)


def _today():
    """Today 00:00 Beijing (makeup.eligible and _flush_pending read the real date), as a date, and at(h, m, s)."""
    from ark_relay.core.config import SERVER_TZ
    day = datetime.now(tz=SERVER_TZ).replace(hour=0, minute=0, second=0, microsecond=0)
    return f"{day:%Y-%m-%d}", lambda hh, mm=0, ss=0: day.replace(hour=hh, minute=mm, second=ss)


def _shipper(page):
    """handle._ship_evidence stand-in: every run's evidence is at `page`."""
    def ship(eng, rec):
        rec.raw["evidence_page"] = page
        return page
    return ship


def _alarms(e):
    return [t for t, _, a in e.notifier.sent if a]


def _stub_report(report):
    """No network: the banner section and the report-writing model are stubbed (as in test_daily.py)."""
    report.plan = types.SimpleNamespace(next_plan=lambda d: "", activity_countdown=lambda d: "", schedule=lambda d: [])
    report.banners = types.SimpleNamespace(
        collect=lambda now, skland_token="", failed=None, notes=None, trace=None, versions=None, leads=None,
        read_image=None, state_dir=None: ([], {}),
        image_reader=lambda state_dir: None,
        render=lambda rows, now, nxt, notes=None, trace=None, failed=None, leads=None: "",
        Trace=types.SimpleNamespace(new=lambda: None), save_trace=lambda state_dir, now, text, tr: None,
        update_history=lambda state_dir, now: [], opening_tomorrow=lambda now, nxt: [])
    report.summary = types.SimpleNamespace(daily_report=lambda cfg, entries, plan="": "")


def _raised(fn, exc=Exception):
    """The exception fn raises; a check fails when it raises none."""
    try:
        fn()
    except exc as err:
        return err
    check("必须抛异常", "没抛", "抛了")
    return None


def _join_alarm_threads(names=("alarm-copy", "alarm-mac"), secs=3.0):
    for t in list(threading.enumerate()):
        if t.name in names:
            t.join(secs)


def _part_alert_dedup():
    """The alerted-today marks (state.json marks.alerted:<day>), and what still uses them."""
    from ark_relay.core import engine as eng_mod
    from ark_relay.core.config import SERVER_TZ, Config, RunRecord
    from ark_relay.core.engine import Engine
    from ark_relay.core.ledger import State
    from ark_relay.core.statestore import StateStore
    from ark_relay.features import handle
    from _fakes import Notes4
    E = object.__new__(Engine)
    d = tmpdir()
    E.state = types.SimpleNamespace(dir=d, store=StateStore(d))
    rec = types.SimpleNamespace(script="OK-WW", user="wuwa", failed_tasks=["流程产生错误"])
    k = E._alert_key(rec)
    check("第一次：没报过", E._already_alerted("2026-09-01", k), False)
    E._mark_alerted("2026-09-01", k)
    check("第二次：同键当天挡住", E._already_alerted("2026-09-01", k), True)
    rec2 = types.SimpleNamespace(script="OK-WW", user="wuwa", failed_tasks=["在完成任务前退出"])
    check("换一步失败：是新事，放行", E._already_alerted("2026-09-01", E._alert_key(rec2)), False)
    check("跨天重置", E._already_alerted("2026-09-02", k), False)
    E._mark_alerted("2026-09-01", E._alert_key(rec2))
    check("两键共存互不干扰", E._already_alerted("2026-09-01", k), True)
    rec3 = types.SimpleNamespace(script="OK-WW", user="wuwa", failed_tasks=None)
    check("failed_tasks 为空不炸", isinstance(E._alert_key(rec3), str), True)
    print("\n[OK-WW fails twice on the same step the same day: two alarms]")
    cfg = Config()
    cfg.state_dir, cfg.automas_dir, cfg.okww_dir = tmpdir(), None, None
    eng = eng_mod.Engine(cfg, source=_NoSource(), state=State(cfg.state_dir), notifier=Notes4())
    eng._scripts_running = lambda: False
    eng._script_running = lambda name: False
    eng._verify_outcome = lambda r: None
    handle._ship_evidence = lambda e, r: ""
    handle._archive_okww_evidence = lambda e, r: None
    now = datetime.now(tz=SERVER_TZ).replace(hour=9, minute=0, second=0, microsecond=0)
    for i, run in enumerate(("09-00-00", "21-30-00")):
        t = now + timedelta(hours=12 * i, minutes=30 * i)
        eng._handle(RunRecord(run_id=f"{t:%Y-%m-%d}/wuwa/OK-WW-{run}", script="OK-WW", user="wuwa", started=t,
                              finished=t + timedelta(minutes=20), ok=False, failed_tasks=["流程产生错误"], raw={}))
        eng._flush_pending()
    check("two final alarms, same step", [x for x in eng.notifier.sent if x[1]], [("❌ OK-WW 失败", True)] * 2)


def _part_first_error_alert():  # noqa: C901
    """Every WARNING / ERROR the relay logs is pushed to the group, every time, at once;
    nothing is dropped when the group refuses; nothing loops back from the push path."""
    import importlib
    TMP = tmpdir()
    B = TMP / "b"   # section_2's state dir; the daily-report part at the end reads it too
    _env(TMP, cos=True)
    from ark_relay.core import notify as notify_mod, texts
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.core.notify import route_of
    from ark_relay.features import errwatch, errwatch as alertlog, errwatch as known_fixed
    class _Notifier:
        """Records what reached the group; `fail` > 0 refuses that many sends first."""
        def __init__(self, fail=0):
            self.sent, self.fail, self.tries = [], fail, 0
        def send(self, title, body, *, alert=False, daily=False):
            self.tries += 1
            if self.fail:
                self.fail -= 1
                return ["企业微信机器人: errcode 45009 api freq out of limit"]
            self.sent.append((title, body, alert))
            return []
    def _wait(n, count, secs=3.0):
        """Until no ark handler has anything left to send (a wrongly-sent extra push would
        still be queued), or `secs`; the check after the call says whether n got `count`."""
        t0 = time.monotonic()
        while time.monotonic() - t0 < secs:
            if not any(x.pending() for x in ARK.handlers if isinstance(x, errwatch.ErrorKindAlert)):
                return
            time.sleep(0.01)
    ARK = logging.getLogger(errwatch.ARK)
    lg, eng, ban, han = (ARK.getChild(x) for x in ("service", "engine", "banners", "handle"))
    for x in (lg, eng, ban, han):
        x.setLevel(logging.INFO)
    TODAY = datetime.now(SERVER_TZ).strftime("%Y-%m-%d")
    HANDLERS = []
    def make(n, d, **kw):
        """A handler on the ark logger with no pacing (pace / retry in seconds)."""
        kw.setdefault("known", {})
        kw.setdefault("pace", 0)
        kw.setdefault("retry", (0.05,))
        h = errwatch.ErrorKindAlert(n, lambda: False, d, **kw)
        ARK.addHandler(h)
        HANDLERS.append(h)
        return h
    def fresh(d, n=None, **kw):
        n = n or _Notifier()
        return n, make(n, d, **kw)
    def drop(h):
        ARK.removeHandler(h)
        h.close()
    def faults(d):
        return errwatch.day_faults(d, TODAY)
    def section(fn):
        """Run one section now; an exception fails it and the rest still run."""
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            check(f"{fn.__name__} ran", f"{type(exc).__name__}: {exc}", "no exception")
        for x in HANDLERS:
            drop(x)
        return fn
    @section
    def section_1():
        print("[同一条 ERROR 出两次：报两次]")
        A = TMP / "a"
        n, h = fresh(A)
        lg.info("这是普通信息，不报")
        lg.error("AUTO-MAS 拉起后 %.0f 秒内接口仍不通", 45)
        _wait(n, 1)
        lg.error("AUTO-MAS 拉起后 %.0f 秒内接口仍不通", 45)
        _wait(n, 2)
        check("两条一样的 ERROR：两条推送", len(n.sent), 2)
        check("INFO 不报", any("普通信息" in b for _, b, _ in n.sent), False)
        check("标题是 texts.RELAY_ERROR", [t for t, _, _ in n.sent], [texts.RELAY_ERROR] * 2)
        check("是报警（alert=True）", [a for _, _, a in n.sent], [True, True])
        check("正文说出在哪一部分、中文术语自动转白话且过 plain()",
              "主程序" in n.sent[0][1] and "它说：AUTO-MAS 启动后 45 秒内数据入口仍不通" in n.sent[0][1]
              and texts.plain(n.sent[0][1]) == [])
        check("正文带时刻", datetime.now(SERVER_TZ).strftime("%H:") in n.sent[0][1])
        check("正文不再说「只报这一次」", any("只报这一次" in b or "只记进日报" in b for _, b, _ in n.sent), False)
        lg.error("AUTO-MAS 拉起后 %.0f 秒内接口仍不通", 60)
        _wait(n, 3)
        check("换了数字的同种：照报", len(n.sent), 3)
        drop(h)
        h = make(n, A)                              # a restart: same state dir
        lg.error("AUTO-MAS 拉起后 %.0f 秒内接口仍不通", 30)
        _wait(n, 4)
        check("重启后同种照报", len(n.sent), 4)
        check("不再有 errsigs.json（种类不再记成见过）", (A / "errsigs.json").exists(), False)
    @section
    def section_2():
        print("\n[WARNING 也报群：自己兜过去的也算报错]")
        n, h = fresh(B)
        ban.warning("B 站版本资讯第 2 张图没读出来，这次不再读后面的图")   # relay3.log:27790
        _wait(n, 1)
        ban.warning("B 站版本资讯第 5 张图没读出来，这次不再读后面的图")
        _wait(n, 2)
        try:
            raise ConnectionResetError("reset")
        except ConnectionResetError:
            ban.warning("PRTS 接口取不到 %s，改读页面", "卡池一览", exc_info=True)
        _wait(n, 3)
        lg.warning("鸣潮 3.7 版本活动日历读了 78 行，没找到日期")          # no failure word: still a WARNING
        _wait(n, 4)
        check("四条 WARNING 四条推送", len(n.sent), 4)
        check("带异常名的那条说的是原因，不抄英文、不说半截话（账本 #162）",
              ("中途断开" in n.sent[2][1], "ConnectionResetError" in n.sent[2][1], "留在中继日志里" in n.sent[2][1]),
              (True, False, False))
        check("人话原样说出来", "它说：鸣潮 3.7 版本活动日历读了 78 行，没找到日期" in n.sent[3][1])
        check("日报记下种类和次数", [(r["where"], r["count"], r["pushed"]) for r in faults(B)],
              [("ark.banners", 2, 2), ("ark.banners", 1, 1), ("ark.service", 1, 1)])
        sec = errwatch.daily_section(B, TODAY)
        check("日报一段：都「已报群」", sec.count("已报群"), 3)
        check("日报一段：次数", "（2 次）" in sec)
        check("日报一段是人话", texts.plain(sec), [])
    @section
    def section_3():
        print("\n[一小时超过 3 条：全报]")
        n, h = fresh(TMP / "f")
        for word in ("甲", "乙", "丙", "丁", "戊", "己"):
            eng.error(f"{word}出了错")
            _wait(n, 1, 0.05)
        _wait(n, 6)
        check("六种 ERROR 六条推送", len(n.sent), 6)
        check("一条不少", sorted(b.split("它说：")[1][:1] for _, b, _ in n.sent), sorted("甲乙丙丁戊己"))
    @section
    def section_4():
        print("\n[群不收：留在盘上排队，过后再推，一条不丢]")
        G = TMP / "g"
        n, h = fresh(G, retry=(0.3,), n=_Notifier(fail=2))
        eng.error("一种错")
        time.sleep(0.05)
        check("推不出去：排着队", [x["line"] for x in h.pending()], ["一种错"])
        QF = G / errwatch.QUEUE_FILE
        check("队列存在盘上", QF.exists() and json.loads(QF.read_text(encoding="utf-8"))[0]["line"], "一种错")
        eng.error("另一种错")
        eng.error("另一种错")
        _wait(n, 1, 3)
        check("群收了：一条合并的推送", len(n.sent), 1)
        title, body = n.sent[0][:2]
        check("合并的标题带条数", title, texts.relay_errors_merged(texts.RELAY_ERROR, 2))
        check("三条都在里面（一样的两条合成一行，写了次数）", ("一种错" in body, "另一种错" in body, "共 2 次" in body), (True, True, True))
        check("标题进群", route_of(title, alert=True), "group")
        check("送达后队列空了", h.pending(), [])
        check("盘上的队列也空了", QF.exists() and json.loads(QF.read_text(encoding="utf-8")), [])
        check("日报记成已报群 3 次", sum(int(r["pushed"]) for r in faults(G)), 3)
        eng.error("又一种错")
        _wait(n, 2)
        check("通了以后又是一条一推", (len(n.sent), n.sent[-1][0]), (2, texts.RELAY_ERROR))
    @section
    def section_5():
        print("\n[群一直不收时重启：盘上的队列开机后照样送出]")
        H = TMP / "h"
        n, h = fresh(H, retry=(10,), n=_Notifier(fail=1000))
        eng.error("重启前没送出去的错")
        QH = H / errwatch.QUEUE_FILE
        t0 = time.monotonic()
        while (not QH.exists() or not n.tries) and time.monotonic() - t0 < 1.0:
            time.sleep(0.01)
        drop(h)
        check("还在盘上", QH.exists() and [x["line"] for x in json.loads(QH.read_text(encoding="utf-8"))], ["重启前没送出去的错"])
        n2, h = fresh(H)
        _wait(n2, 1)
        check("新进程把它送出去了", len(n2.sent) == 1 and "重启前没送出去的错" in n2.sent[0][1])
    @section
    def section_5b():
        print("\n[the queue file on disk is unreadable at start: the group hears it]")
        Q = TMP / "q5b"
        Q.mkdir()
        (Q / errwatch.QUEUE_FILE).write_text('[{"title": "重启前排着的', encoding="utf-8")
        n, h = fresh(Q)
        h.drain(timeout=5.0)
        check("one push saying the queued alarms were lost", [texts.LOST_ALARM_QUEUE in b for t, b, _ in n.sent], [True])
        check("its text reads as plain words", texts.plain(texts.LOST_ALARM_QUEUE), [])
        check("no daily-only row", [r for r in faults(Q) if r.get("daily_only")], [])
        check("counted for the technical log", [errwatch.QUEUE_FILE in r.get("line", "") for r in faults(Q)], [True])
        drop(h)
        M = TMP / "q5b-missing"
        M.mkdir()
        n, h = fresh(M)
        h.drain(timeout=2.0)
        check("no queue file yet: nothing pushed, no row", (n.sent, faults(M)), ([], []))
    @section
    def section_robot():
        print("\n[群机器人配了：只走群机器人；它不收就排队，不落到 Server酱；等太久才按报警的老路走]")
        class _Robot(_Notifier):
            channels = ["企业微信机器人", "Server酱"]
            def __init__(self, fail=0):
                super().__init__(fail)
                self.via = []
            def send_group(self, title, body):
                self.via.append("group")
                return _Notifier.send(self, title, body, alert=True)
            def send(self, title, body, *, alert=False, daily=False):
                self.via.append("send")
                return _Notifier.send(self, title, body, alert=alert)
        def until(word):
            t0 = time.monotonic()
            while word not in n.via and time.monotonic() - t0 < 3:
                time.sleep(0.02)
        n, h = fresh(TMP / "robot", retry=(0.2,), n=_Robot(fail=1))
        eng.error("机器人第一次没收")
        _wait(n, 1)
        check("机器人不收：排队，过一会儿还是走机器人", n.via, ["group", "group"])
        check("送到了", len(n.sent), 1)
        drop(h)
        # The fallback delay is the product's; the test moves the handler's clock past it once
        # the robot has refused (a slow disk would otherwise pass a short real one on attempt 1).
        n = _Robot(fail=1000)
        skew = [0.0]
        h = make(n, TMP / "robot2", retry=(0.05,), fallback_after=errwatch.FALLBACK_AFTER_S,
                 clock=lambda: time.time() + skew[0])
        eng.error("机器人一直不收")
        until("group")
        check("没等够：只走机器人", ("group" in n.via, "send" in n.via), (True, False))
        skew[0] = errwatch.FALLBACK_AFTER_S + 1
        until("send")
        check("等够了才按报警老路（先机器人再 Server酱）走", ("group" in n.via, "send" in n.via), (True, True))
        check("走老路之前一直在排队", [x["line"] for x in h.pending()], ["机器人一直不收"])
        n.fail = 0
        _wait(n, 1)
        check("老路送到了就放下", (len(n.sent), h.pending()), (1, []))
        class _Fell(_Notifier):
            def went_to_group(self):
                return False
        check("报警落到 Server酱（没进群）：这一行照报", errwatch.group_pushed(texts.ROUND_INCOMPLETE, [], _Fell()), {})
    @section
    def section_6():
        print("\n[推送途中自己记的 WARNING / ERROR 不回到这里]")
        class _LoudNotifier(_Notifier):
            def send(self, title, body, *, alert=False, daily=False):
                super().send(title, body, alert=alert)
                notify_mod.log.error("通知一条渠道都没送到：x ｜ 标题：%s", title)
                notify_mod.log.warning("企业微信机器人推送失败: x")
                return []
        n, h = fresh(TMP / "loop", n=_LoudNotifier())
        lg.error("一种新错")
        _wait(n, 3, 1.0)
        check("推送里打的 ERROR / WARNING 不再引出第二条", len(n.sent), 1)
        check("在推送线程上认得出来", errwatch.in_push_path(), False)
        seen = []
        t = threading.Thread(target=lambda: seen.append(errwatch.in_push_path()), name=errwatch.PUSH_THREAD + "-x")
        t.start()
        t.join()
        check("推送线程上 in_push_path 为真", seen, [True])
    @section
    def section_7():
        print("\n[报警抄到 COS 失败：推送线程里抄的不回来，平常的照报]")
        n, h = fresh(TMP / "copy")
        names = []
        def bad_put(key, data):
            names.append(threading.current_thread().name)
            return "COS 403"
        def copy(sub):
            alertlog.AlertLog(TMP / sub, put=bad_put, get=lambda k: (b"", "")).copy("t", "x").join()
        t = threading.Thread(target=copy, args=("copy-a",), name=errwatch.PUSH_THREAD + "-y")
        t.start()
        t.join()
        _wait(n, 1, 0.5)
        check("推送线程里起的抄送线程也算推送途中", names[-1].startswith(errwatch.PUSH_THREAD), True)
        check("它记的 COS 失败不回来推", n.sent, [])
        copy("copy-b")
        _wait(n, 1)
        check("平常线程抄送失败：照报", len(n.sent) == 1 and "报警抄送" in n.sent[0][1])
    @section
    def section_8():
        print("\n[已经推进群的同一件事：调用方带了标记就不重推；没推出去就照报]")
        n, h = fresh(TMP / "flag")
        han.warning("⚠️ MAA 有项目没干成", extra=errwatch.group_pushed(texts.ROUND_INCOMPLETE, []))
        _wait(n, 1, 0.4)
        check("推出去了：这一行不再推", n.sent, [])
        han.warning("⚠️ MAA 有项目没干成", extra=errwatch.group_pushed(texts.ROUND_INCOMPLETE, ["发不出去"]))
        _wait(n, 1)
        check("没推出去：这一行照报", len(n.sent), 1)
        check("不带 alert 的只进日志标题走 log", route_of("🗓️ 周常", alert=False), "log")
        check("带 alert=True 绝不被日志前缀吞掉，算进了群", errwatch.group_pushed("🗓️ 周常", []), {errwatch.PUSHED: True})
        check("没进群（went_to_group=False）不算进了群",
              errwatch.group_pushed(texts.ROUND_INCOMPLETE, [],
                                    type("_N", (), {"went_to_group": staticmethod(lambda: False)})()), {})
        check("进群的标题、送达了：带标记", errwatch.group_pushed(texts.ROUND_INCOMPLETE, []), {errwatch.PUSHED: True})
    @section
    def section_9():
        print("\n[带自己标题和正文的报错]")
        n, h = fresh(TMP / "own")
        eng.warning("剿灭开关重新关闭失败: x", extra=errwatch.alarm("⚠️ 剿灭开关没能关上", "正文一句"))
        _wait(n, 1)
        check("用它自己的标题", n.sent and n.sent[0][0], "⚠️ 剿灭开关没能关上")
        check("正文是它的，带时刻", bool(n.sent) and n.sent[0][1].startswith("正文一句\n（"))
    @section
    def section_10():
        print("\n[已修好的毛病又出现：打上复发标记，每次都报]")
        check("登记表都写了修好的版本和说法", all(v.get("fixed_in") and v.get("what") for v in known_fixed.KNOWN.values()))
        check("登记表的说法是人话", [texts.plain(v["what"]) for v in known_fixed.KNOWN.values()],
              [[] for _ in known_fixed.KNOWN])
        C = TMP / "c"
        n, h = fresh(C, known=known_fixed.KNOWN, version=lambda: "20261005153900")
        ban.warning("库街区官方资讯里没找到 %s 版本资讯帖", "3.7")      # relay3.log:27777
        _wait(n, 1)
        ban.warning("库街区官方资讯里没找到 %s 版本资讯帖", "当期")
        _wait(n, 2)
        try:
            try:
                importlib.import_module("PIL_absent_for_test")
            except ModuleNotFoundError as exc:
                raise ModuleNotFoundError("No module named 'PIL'") from exc
        except ModuleNotFoundError:
            ban.warning("官方图转 PNG 失败，原样交给系统 OCR", exc_info=True)   # relay3.log:27778-27785
        _wait(n, 3)
        check("复发的 WARNING 也报，三条三推", len(n.sent), 3)
        check("没登记的照普通报错推", [t for t, _, _ in n.sent[:2]], [texts.RELAY_ERROR] * 2)
        check("复发有自己的标题，带修好的版本", n.sent[2][0] if len(n.sent) > 2 else None,
              texts.relay_error_recurred("20261005151027"))
        check("复发标题照样进群", route_of(texts.relay_error_recurred("20261005151027"), alert=True), "group")
        check("复发正文说当时修的是什么", len(n.sent) > 2 and "游戏机缺读图组件" in n.sent[2][1])
        check("日报写「复发：v… 修过的又出现了」", errwatch.daily_section(C, TODAY).count("复发：v20261005151027 修过的又出现了"), 1)
        drop(h)
        KNOWN_ERR = {errwatch.signature("ark.engine", "处理运行记录失败: <path>"): {"fixed_in": "20261006000000",
                                                                               "what": "运行记录读到一半就处理"}}
        E = TMP / "e"
        n = _Notifier()
        h = make(n, E, known=KNOWN_ERR, version=lambda: "20261005153900")   # running code older than the fix
        eng.error("处理运行记录失败: /x/y/t")
        _wait(n, 1)
        check("运行的版本比修复还旧：不算复发，按普通的报", n.sent and n.sent[0][0], texts.RELAY_ERROR)
        check("也不打复发标记", [r.get("fixed_in") for r in faults(E)], [None])
    @section
    def section_11():
        print("\n[关机途中也报（他不要把关机时的 WMI 断开藏起来）]")
        REAL = "进程启动事件监听中断，改用 120 秒活性检查，5 秒后重订阅"
        n, h = fresh(TMP / "down")
        errwatch.mark_stopping()                          # what SvcStop does (and SERVICE_CONTROL_SHUTDOWN)
        lg.error(REAL)
        _wait(n, 1)
        check("服务已收到停止/关机控制：照报", len(n.sent), 1)
        check("going_down() 还在、还认得停止", errwatch.going_down(), True)
        errwatch._stopping.clear()
        orig_ssd = errwatch.system_shutting_down
        errwatch.system_shutting_down = lambda: True
        lg.error(REAL)
        _wait(n, 2)
        check("Windows 说正在关机：照报", len(n.sent), 2)
        errwatch.system_shutting_down = orig_ssd
        check("探测函数坏了，going_down 答「没在关机」", errwatch.going_down(lambda: 1 / 0), False)
        drop(h)
        n = _Notifier()
        h = errwatch.install(n, lambda: True, state_dir=TMP / "inst", known={})
        HANDLERS.append(h)
        lg.error("装上去的那个也报，关机探测说在关机也报")
        _wait(n, 1, 4)
        check("install() 装的处理器照报（传进来的关机探测不再拦）", len(n.sent), 1)
    @section
    def section_12():
        print("\n[积压时：合并、一样的合成一行]")
        items = [{"title": texts.RELAY_ERROR, "where": "ark.report", "line": "日报没发出去", "n": 3,
                  "first": f"{TODAY} 21:21:05", "last": f"{TODAY} 21:25:10"},
                 {"title": "⚠️ 剿灭开关没能关上", "body": "正文", "n": 1, "first": f"{TODAY} 21:30:00",
                  "last": f"{TODAY} 21:30:00"}]
        check("span：一条", errwatch.span(items[1]), "21:30:00")
        check("span：合成的", errwatch.span(items[0]), "21:21:05 起共 3 次，最后一次 21:25:10")
        check("render：自己的正文", errwatch.render(items[1]), ("⚠️ 剿灭开关没能关上", "正文\n（21:30:00）"))
        t2, b2 = errwatch.merge(items)
        check("merge：标题", t2, texts.relay_errors_merged(texts.RELAY_ERROR, 2))
        check("merge：每条一段，结尾一句", ("【⚠️ 剿灭开关没能关上】" in b2, "共 3 次" in b2, b2.endswith(texts.RELAY_ERROR_TAIL)),
              (True, True, True))
        check("merge：一条就是它自己", errwatch.merge(items[1:]), errwatch.render(items[1]))
        check("merge 出来的是人话", texts.plain(b2), [])
    @section
    def section_recovered():
        print("\n[所有 WARNING 均直推企微群，没有「自己好了，只进日报」]")
        R = TMP / "recovered"
        n, h = fresh(R)
        lg.warning("手机通道断了 20 秒，已重新连上")
        lg.warning("维护公告：终末地 取不到")
        _wait(n, 2)
        check("两条 WARNING 都直推群", len(n.sent), 2)
        check("技术日志摘要绝不写「自己好了，只进日报」", "自己好了，只进日报" not in errwatch.daily_section(R, TODAY))
    @section
    def section_recovered_push_thread():
        print("\n[推送线程上的报错不回环到推送里，且仍记入当天报错表]")
        R = TMP / "recovered-push" / "state"
        n, h = fresh(R)
        t = threading.Thread(target=lambda: notify_mod.log.warning("企业微信机器人推送失败: 推送线程样例"),
                             name=errwatch.PUSH_THREAD + "-z")
        t.start()
        t.join()
        _wait(n, 0)
        check("推送线程上的报错不回到推送里", n.sent, [])
        check("记进当天报错表且无 recovered 标记",
              [bool(r.get("recovered")) for r in faults(R) if "推送线程样例" in str(r.get("line"))], [False])
    @section
    def section_drain():
        print("\n[关机前送着、硬杀前 drain：送完的落盘，开机不再重发]")
        class _Slow(_Notifier):
            def send(self, title, body, *, alert=False, daily=False):
                time.sleep(0.2)
                return super().send(title, body, alert=alert, daily=daily)
        D = TMP / "drain"
        n, h = fresh(D, pace=0, n=_Slow())
        eng.error("关机前送着的错")
        h.drain(2.0)
        check("drain 后盘上队列空（已落盘，不会重发）", json.loads((D / errwatch.QUEUE_FILE).read_text(encoding="utf-8")), [])
        check("群收到一条", len(n.sent), 1)
        n2 = _Notifier()
        make(n2, D, pace=0)
        _wait(n2, 0)
        check("新进程（开机）不再重发同一条", n2.sent, [])
    print("\n[这一段进技术日志，不进日报（D-1010；report.write_daily_techlog）]")
    from ark_relay.core import engine as eng_mod
    from ark_relay.core.config import Config
    from ark_relay.core.ledger import State
    from ark_relay.features import report
    _stub_report(report)
    cfg = Config()
    cfg.state_dir, cfg.history_dir, cfg.automas_dir = B, None, None
    e = eng_mod.Engine(cfg, source=_NoSource(), state=State(B), notifier=_Notifier())
    now = datetime.now(SERVER_TZ)
    entry = {"run_id": f"{TODAY}/ark/MAA-09-00-00", "script": "MAA", "user": "ark", "started": now.isoformat(),
             "finished": now.isoformat(), "ok": True, "failed_tasks": [], "duration_known": True,
             "transitional": False, "raw": {"tasks_done": ["日常"]}}
    _, body = e._compose_daily(TODAY, [entry])
    check("日报不带「中继自己记下的报错」", "中继自己记下的报错" in body, False)
    check("技术日志写成了", report.write_daily_techlog(e, TODAY), True)
    tech = (TMP / "tech" / f"{TODAY}.md").read_text(encoding="utf-8")
    check("技术日志带「中继自己记下的报错」", "中继自己记下的报错" in tech)
    check("技术日志写已报群", "已报群" in tech)
    check("排队中的写「还在排队等着报群」", "还在排队等着报群" in texts.relay_faults_section(
        [{"where": "ark.report", "line": "日报没发出去", "count": 2, "pushed": 0}]))
    print("\n[文案与路由]")
    check("标题走群", route_of(texts.RELAY_ERROR, alert=True), "group")
    check("原话是人话时照抄", "它说：日报没发出去" in texts.relay_error_body("ark.report", "日报没发出去", "10:47"))
    check("正文是人话（两种样例）", [texts.plain(texts.relay_error_body(*x)) for x in (
        ("ark.service", "ConnectionRefusedError: [WinError 10061]", "21:21"), ("ark.report", "日报没发出去", "10:47"))],
          [[], []])
    check("正文不再说「同一次开机只报这一条」", "同一次开机只报这一条" in texts.relay_error_body("ark.report", "x", ""), False)
    print("\n[ledger #162: a long line cut for the queue keeps the cause its end names]")
    _long = "维护公告：" + "很长的一段说明" * 30 + " ｜ URLError: <urlopen error [Errno 11001] getaddrinfo failed>"
    _cut = errwatch._kept(_long, 160)
    check("长行截到 160 字以内，末尾的原因还在", (len(_cut) <= 160, texts.fault_cause(_cut)), (True, texts.fault_cause(_long)))
    check("开头照旧是原话的开头", _cut.startswith("维护公告：很长的一段说明"), True)
    check("截出来的那条推送说的是原因", "域名解析失败" in texts.relay_error_body("ark.maintenance", _cut, "05:20:16"), True)
    for label, line, want in (("短行原样", "日报没发出去", "日报没发出去"),
                              ("开头就读得出原因的长行照旧只取开头", "TimeoutError: timed out " + "x" * 400,
                               ("TimeoutError: timed out " + "x" * 400)[:160]),
                              ("读不出原因的长行照旧只取开头", "长" * 400, "长" * 160)):
        check(label, errwatch._kept(line, 160), want)
    print("\n[audit 11-08 C-05: two faults alike in their first 160 characters are two queue keys]")
    _h = errwatch.ErrorKindAlert(None, lambda: False, tmpdir(), known={})
    _r1, _r2 = (logging.LogRecord("ark.handle", logging.WARNING, __file__, 1, "收集器读不了 " + "x" * 170 + tail, None, None)
                for tail in (" A 模块", " B 模块"))
    check("different tails, different keys", _h._item(_r1, "s1", "t")["key"] != _h._item(_r2, "s2", "t")["key"], True)
    _h.close()


def _part_failure_alert():
    """The immediate failure alert, and the three marks nobody ever read back."""
    from ark_relay.core import texts
    from ark_relay.core.config import SERVER_TZ, RunRecord
    from ark_relay.core.ledger import State, format_failure
    def rec(**kw):
        now = datetime(2026, 9, 8, 9, 18, tzinfo=SERVER_TZ)
        base = dict(run_id="2026-09-08/wuwa/OK-WW-09-00-00", script="OK-WW", user="wuwa",
                    started=now - timedelta(minutes=18), finished=now, ok=False,
                    failed_tasks=["任务执行：残象聚落"], raw={})
        return RunRecord(**{**base, **kw})
    print("[标题就是失败标题，脚本名原样带出去；时间可信时才写用时]")
    title, body = format_failure(rec())
    check("标题", title, texts.failed("OK-WW"))
    _, body2 = format_failure(rec(duration_known=False))
    _, many = format_failure(rec(failed_tasks=["一", "二", "三", "四", "五"]))
    _, none = format_failure(rec(failed_tasks=[]))
    _, with_sanity = format_failure(rec(raw={"sanity": 42, "sanity_full_at": "今天 21:30 回满"}))
    _, diag = format_failure(rec(), diagnosis="游戏没到主界面")
    for label, got in (
            ("正文带账号", "账号 wuwa" in body),
            ("写了用时 18 分钟", "用时 18 分钟" in body),
            ("不带偏差提示", "可能有偏差" not in body),
            ("起止都在", "09:00" in body and "09:18" in body),
            # 时间不可信时一个字都不许写成事实——文件名时间在这台机器上差好几小时
            ("不写用时", "用时 18 分钟" not in body2),
            ("明说时长未知", "时长未知" in body2),
            ("明说时间取自文件名", "时间取自文件名，不是日志" in body2),
            # 哪一步坏了必须一眼看见（08-27 丢过「失败于」三个字）
            ("单项带「失败于」", "失败于：任务执行：残象聚落" in body),
            ("多项写清共几项", "失败于 5 项：" in many),
            ("多项一个不落全列出来", all(x in many for x in ("一", "二", "三", "四", "五")) and "…" not in many),
            ("一项都没有时不留空，明说没读到", "失败于：未知（失败项没读到）" in none),
            ("写了剩余理智", "剩余理智 42" in with_sanity),
            ("写了回满时刻", "今天 21:30 回满" in with_sanity),
            ("没有理智就不写这行", "剩余理智" not in body),
            ("诊断在正文里", diag.endswith("游戏没到主界面")),
            ("有诊断才有分隔线", "─" in diag and "─" not in body)):
        check(label, got, True)
    print("\n[三个标记：写进去，换一个实例读回来还在（机器一天硬断电两次）]")
    d = tmpdir()
    st = State(d)
    check("没写过时临时日报没发过", st.interim_sent("2026-09-08"), False)
    st.mark_interim_sent("2026-09-08", covered=7)
    check("写完读回来算发过", State(d).interim_sent("2026-09-08"), True)
    check("覆盖条数读得回来", State(d).interim_covered("2026-09-08"), 7)
    check("别的日子不受影响", State(d).interim_sent("2026-09-07"), False)
    check("没写过时卡池没播报过", st.banner_announced("鸣潮|2026-09-10 10:00"), False)
    st.mark_banner_announced("鸣潮|2026-09-10 10:00")
    check("写完读回来算播报过", State(d).banner_announced("鸣潮|2026-09-10 10:00"), True)
    check("另一个游戏同一天不算", State(d).banner_announced("终末地|2026-09-10 10:00"), False)
    st.mark_report_sent("2026-09-08")
    check("日报标记独立于临时日报", (State(d).report_sent("2026-09-08"), State(d).report_sent("2026-09-09")), (True, False))


def _part_group_long_alarm():
    """One alarm must never flood the group (2026-11-05 北京 10:56)."""
    from ark_relay.core import notify, texts
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features import runwatch
    LOG = "\n".join(f"[2026-11-05 11:{i // 60:02d}:{i % 60:02d}.212] 正在识别画面并点击开始唤醒按钮第 {i} 次，等待游戏响应中……" * 2
                    for i in range(343)) + "\n[2026-11-05 11:26:30.212] 正在连接窗口... Endfield\n\n"
    split, LIMIT, MAX = notify.WeCom._split, notify.WeComBot._LIMIT, notify.WeComBot.MAX_PARTS
    print("[runwatch.last_log_line]")
    check("the last non-empty line", runwatch.last_log_line(LOG), "[2026-11-05 11:26:30.212] 正在连接窗口... Endfield")
    check("nothing: empty", runwatch.last_log_line(None), "")
    check("a long last line is cut to 200", len(runwatch.last_log_line("a\n" + "x" * 500)), 200)
    print("[the overrun alarm text]")
    due, now = datetime(2026, 11, 5, 9, 0, tzinfo=SERVER_TZ), datetime(2026, 11, 5, 10, 57, tzinfo=SERVER_TZ)
    body = texts.shift_overrun_body("早班", due, now, 87, 30, "MAA 完成、MaaEnd 运行", runwatch.last_log_line(LOG), 7)
    check("built from the whole log it is still one robot message", len(split(body, LIMIT)), 1)
    check("it quotes the last line", "AUTO-MAS 最后一句：[2026-11-05 11:26:30.212] 正在连接窗口... Endfield" in body, True)
    print("[WeComBot: at most MAX_PARTS messages]")
    posts = []
    notify._post_json = lambda url, payload: posts.append(payload["text"]["content"]) or {"errcode": 0}
    bot = notify.WeComBot.__new__(notify.WeComBot)
    bot.url = "https://fake.test/robot"
    def sent(text):
        posts.clear()
        bot.send_text(text)
        return posts
    huge = "⏰ 早班还没跑完\n早班 09:00 开跑……\nAUTO-MAS 最后一句：" + LOG
    check("the 11-05 text would have been many messages", len(split(huge, LIMIT)) > 20, True)
    sent(huge)
    check("now at most MAX_PARTS messages", len(posts) <= MAX, True)
    check("the first message starts with the title", posts[0].split("\n", 1)[1].startswith("⏰ 早班还没跑完"), True)
    check("the last message ends with the plain note", posts[-1].endswith("（后面还有很长一段没发，免得刷屏）"), True)
    check("every message within the robot's 2048 bytes", all(len(p.encode("utf-8")) <= 2048 for p in posts), True)
    check("numbering says the real count", posts[-1].startswith(f"（{len(posts)}/{len(posts)}）"), True)
    check("one huge line without breaks: also at most MAX_PARTS", len(sent("一" * 20000)) <= MAX, True)
    check("a short text: one message, unchanged", sent("短消息"), ["短消息"])
    sent("甲" * 500 + "\n" + "乙" * 500)
    check("a two-part text: two messages as before, no note", (len(posts), any("免得刷屏" in p for p in posts)), (2, False))
    print("\n[audit 11-08 C-04: a capped message keeps its evidence link at the end]")
    _capped = notify.WeComBot._cap("终末地早班没跑成\n" + "\n".join("日志行 " + "x" * 200 + f" {i}" for i in range(400))
                                   + "\n证据包：https://example.invalid/e/abc")
    check("capped to MAX_PARTS", len(split(_capped, LIMIT)) <= MAX, True)
    check("the head is kept", _capped.splitlines()[0], "终末地早班没跑成")
    check("the evidence link is the last line", _capped.splitlines()[-1], "证据包：https://example.invalid/e/abc")
    check("the cut is said, in the middle", "（中间还有很长一段没发，免得刷屏）" in _capped, True)


def _part_uptime_alarm():
    """The shutdown floor is an alarm: once 「开机不够久」 passes, the relay judges again."""
    TMP = tmpdir()
    AUTOMAS = TMP / "AUTO-MAS"
    write_mas_yaml(AUTOMAS, scripts=[], queues=[])
    (TMP / "history").mkdir()
    _env(TMP, ARK_AUTOMAS_DIR=str(AUTOMAS), ARK_SHUTDOWN_AFTER_RUN="1", ARK_SHUTDOWN_MIN_UPTIME="600",
         ARK_CHECK_TIMES="")
    from ark_relay.core import engine as eng
    from ark_relay.core.config import SERVER_TZ, Config
    from ark_relay.core.ledger import State
    from _fakes import Notes6
    def at(hh, mm, ss=0):
        return datetime(2026, 10, 1, hh, mm, ss, tzinfo=SERVER_TZ)
    def deadline(now, after_run=True):
        cfg = Config()
        cfg.state_dir = tmpdir()
        cfg.shutdown_after_run = after_run
        e = eng.Engine(cfg, source=None, state=State(cfg.state_dir), notifier=Notes6())
        e._scripts_running = lambda: False
        e._started_at = at(18, 3, 57)
        return e.next_deadline(now)
    FLOOR = "开机满下限，重新判一次关机"
    print("[10-01: restarted 18:03:57, floor 600 s -> the next alarm is 18:13:57]")
    when, why = deadline(at(18, 4, 15))
    check("when", when, at(18, 13, 57))
    check("why", why, FLOOR)
    d = deadline(at(18, 20))
    check("past the floor: not the floor any more", bool(d) and d[1] == FLOOR, False)
    d = deadline(at(18, 4, 15), after_run=False)
    check("shutdown switched off: no floor alarm", bool(d) and d[1] == FLOOR, False)


def _part_errwatch_midnight_counts():
    """errwatch's per-day counts survive the switch to the next day."""
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features import errwatch
    from _fakes import Notes
    def record(at: datetime, msg: str) -> logging.LogRecord:
        r = logging.LogRecord("ark.report", logging.WARNING, __file__, 1, msg, None, None)
        r.created = at.timestamp()
        return r
    state = tmpdir()
    h = errwatch.ErrorKindAlert(Notes(), state_dir=state, known={}, clock=lambda: 1000.0, pace=0, retry=(0,))
    try:
        h.handle(record(datetime(2026, 10, 12, 23, 59, 40, tzinfo=SERVER_TZ), "日报没发出去"))
        h.handle(record(datetime(2026, 10, 12, 23, 59, 50, tzinfo=SERVER_TZ), "日报没发出去"))   # unsaved repeat
        h.handle(record(datetime(2026, 10, 13, 0, 0, 5, tzinfo=SERVER_TZ), "补跑没派出去"))     # next day
    finally:
        h.close()
    day = json.loads((state / errwatch.DAY_DIR / "2026-10-12.json").read_text(encoding="utf-8"))
    check("10-12 keeps both records", [r.get("count") for r in day.values()], [2])


def _part_known_fixed_live():
    """Every known_fixed entry can still match: its message is logged at WARNING or above."""
    ROOT = Path(__file__).resolve().parents[1]
    from ark_relay.features import errwatch as known_fixed
    CALL = re.compile(r"\.(warning|error|exception|critical|info|debug)\(\s*(f?\"[^\"]*\"|f?'[^']*')", re.S)
    levels: dict[str, set[str]] = {}
    for f in (ROOT / "ark_relay").rglob("*.py"):
        if f.name != "known_fixed.py":
            for m in CALL.finditer(f.read_text(encoding="utf-8")):
                levels.setdefault(m.group(2), set()).add(m.group(1))
    for key in known_fixed.KNOWN:
        head = re.split(r"#|<path>|<url>|<id>", key.split("|")[1])[0].strip()
        found = {lv for lit, lvs in levels.items() if head in lit for lv in lvs}
        check(f"{key!r}: logged at WARNING or above", bool(found & {"warning", "error", "exception", "critical"}), True)


def _part_unresolved():
    """A MAA / MaaEnd problem the relay could not fix goes to the group - every time."""
    TMP = tmpdir()
    _env(TMP, history=False)
    from ark_relay.core import engine as eng_mod, texts
    from ark_relay.core.ledger import State
    from ark_relay.core.notify import route_of
    from ark_relay.features import collect_retry as _cr, handle, handle as unresolved, makeup, outcome, report
    from ark_relay.features.collector_maaend import AGREEMENT, BAG_FULL
    AUTOMAS = _automas([("早班", ["09:00"], ["MAA", "MaaEnd", "OK-WW"]), ("晚班", ["21:30"], ["MAA"])])
    D, at = _today()
    PAGE = "https://cos.example/run.zip"
    MAA_UNDONE = "MAA 这一轮有 1 项没干成，但它自己没报错：\n· 基建换班：日志里没有换班"
    MAA_X = "MAA 这一轮有 1 项没干成，但它自己没报错：\n· 基建换班：x"
    class Notes:
        def __init__(self, fail=False):
            self.sent, self.fail = [], fail
        def send(self, title, body="", **kw):
            if self.fail:
                return ["企业微信机器人：发不出去"]
            self.sent.append((title, body, kw.get("alert", False)))
            return []
    def build(automas=AUTOMAS, notes=None, verify=None):
        e = _engine(automas, notes or Notes())
        if verify is not None:
            e._verify_outcome = lambda r: verify
        return e
    handle._ship_evidence = _shipper(PAGE)
    dispatched = []
    makeup._dispatch = lambda script: (dispatched.append(script) or (True, "已开跑"))
    makeup._kill_game = lambda: None
    rec = partial(_rec, fail="开始唤醒")
    alarms = _alarms
    def last_body(e):
        bodies = [b for _, b, a in e.notifier.sent if a]
        return bodies[-1] if bodies else ""
    def head(e):
        return last_body(e).splitlines()[0]
    def run(e, *recs, flush=True):
        for r in recs:
            handle._handle(e, r)
        if flush:
            e._flush_pending()
        return e
    def fail_and_makeup_fails(e, script, started, failed=None):
        """A failure held, its make-up dispatched, the make-up's record failed too."""
        run(e, rec(script, started, failed=failed))
        held = (dict(e._pending), len(alarms(e)))
        makeup.maybe_run(e, started + timedelta(hours=1))
        e._flush_pending()
        waiting = dict(e._pending)
        run(e, rec(script, started + timedelta(hours=1, minutes=1), failed=failed))
        return held, waiting
    print("[哪一班：按 AUTO-MAS 的队列时刻，读不到就按中午前后]")
    e, bare = build(), build(automas=None)
    for label, eng, when, want in (("09:05 → 早班", e, at(9, 5), "早班"), ("14:00 的补跑也算早班", e, at(14), "早班"),
                                   ("21:35 → 晚班", e, at(21, 35), "晚班"), ("班前五分钟开的也算这一班", e, at(21, 26), "晚班"),
                                   ("没配置：11:00 → 早班", bare, at(11), "早班"), ("没配置：13:00 → 晚班", bare, at(13), "晚班")):
        check(label, unresolved.where(eng, rec("MAA", when))[1], want)
    print("\n[早班失败 → 补跑也没成 → 进群一次，带游戏、班次、原因、证据包]")
    e = build()
    held, waiting = fail_and_makeup_fails(e, "MAA", at(9, 5))
    check("补跑前压着，不推", (list(held[0]), held[1]), ([("MAA", "arknights")], 0))
    check("补跑派下去了，还在等它", list(waiting), [("MAA", "arknights")])
    check("一条进群", alarms(e), [texts.unresolved("明日方舟", "早班")])
    check("标题进群", route_of(texts.unresolved("明日方舟", "早班"), alert=True), "group")
    check("头一行", head(e), f"明日方舟早班没跑成，补跑也没成：卡在 开始唤醒（证据包 {PAGE}）")
    check("证据链接只出现一次", last_body(e).count(PAGE), 1)
    check("不再压着", dict(e._pending), {})
    e._flush_pending()
    check("下一轮不再推", len(alarms(e)), 1)
    run(e, rec("MAA", at(9, 50), tag="b"))
    check("同一班再失败一次：再推一条", alarms(e), [texts.unresolved("明日方舟", "早班")] * 2)
    check("…不再压着", dict(e._pending), {})
    run(e, rec("MAA", at(21, 35), failed=["开始唤醒"]))
    check("晚班再失败：推晚班", alarms(e)[2:], [texts.unresolved("明日方舟", "晚班")])
    check("晚班那条说补跑一天只有一次", "没补跑：补跑一天只有一次，今天的已经用过了" in last_body(e), True)
    run(e, rec("MAA", at(22, 10), failed=["开始唤醒"]))
    check("晚班再来：再推", len(alarms(e)), 4)
    e._flush_pending()
    check("同一条记录不推两次", len(alarms(e)), 4)
    print("\n[终末地找不到母本、补跑没能开跑 → 进群，说补跑为什么没开跑]")
    e = build()
    fail_and_makeup_fails(e, "MaaEnd", at(10), failed=["基质刷取"])
    # No make-up went out, so the second failed record is a failure of its own: it rings too.
    check("两条进群（补跑没开跑的那条、后来又失败的那条）", alarms(e), [texts.unresolved("终末地", "早班")] * 2)
    check("头一行", ([b for _, b, a in e.notifier.sent if a] or [""])[0].splitlines()[:1],
          [f"终末地早班没跑成，补跑没能开跑（找不到终末地的母本）：卡在 基质刷取（证据包 {PAGE}）"])
    check("没有派补跑", makeup.read_marker(e.cfg.state_dir, D)["MaaEnd"]["result"], makeup.GAVE_UP)
    print("\n[11-20 (#187)：三个任务是同一个原因，「卡在」后面只说一次]")
    TASKS = ["赠送干员礼物", "装备制造", "拜访好友", "基建任务"]
    ALL = {t: AGREEMENT for t in TASKS}
    for label, args, want in (
            ("同一个原因：说一次，放在后面", (TASKS, ALL, False), f"赠送干员礼物、装备制造、拜访好友…（{AGREEMENT}）"),
            ("前 3 项相同但第 4 项不同/无原因：不把尾因硬挂到省略号后", (TASKS, {t: AGREEMENT for t in TASKS[:3]}, False),
             f"赠送干员礼物（{AGREEMENT}）、装备制造（{AGREEMENT}）、拜访好友（{AGREEMENT}）…"),
            ("三个以内也一样", (TASKS[:2], ALL, False), f"赠送干员礼物、装备制造（{AGREEMENT}）"),
            ("原因不同：各说各的（跟以前一样）",
             (["基质刷取", "装备制造"], {"基质刷取": BAG_FULL, "装备制造": AGREEMENT}, False),
             f"基质刷取（{BAG_FULL}）、装备制造（{AGREEMENT}）"),
            ("有的有原因、有的没有：各说各的", (["基质刷取", "装备制造"], {"基质刷取": BAG_FULL}, False),
             f"基质刷取（{BAG_FULL}）、装备制造"),
            ("都没有原因：跟以前一样", (TASKS, {}, False), "赠送干员礼物、装备制造、拜访好友…"),
            ("只有一个：照旧带在它后面", (["基质刷取"], {"基质刷取": BAG_FULL}, False), f"基质刷取（{BAG_FULL}）"),
            ("手动停的不算卡点", ([texts.AUTOMAS_MANUAL_STOP, "装备制造"], {}, True), "装备制造")):
        check(label, handle._stuck(*args), want)
    e = run(build(), rec("MaaEnd", at(9, 34), failed=TASKS, raw={"maaend_fail_causes": ALL}))
    makeup.maybe_run(e, at(10, 34))
    e._flush_pending()
    run(e, rec("MaaEnd", at(10, 35), failed=TASKS, raw={"maaend_fail_causes": ALL}))
    heads = [b.splitlines()[0] for _, b, a in e.notifier.sent if a]
    check("进群那条的头一行：卡在 … 后面原因只说一次", [h.split("；", 1)[-1].split("：", 1)[-1] for h in heads[-1:]],
          [f"卡在 赠送干员礼物、装备制造、拜访好友…（{AGREEMENT}）（证据包 {PAGE}）"])
    print("\n[补跑走通：中途失败属于真实故障，直推企微群排查，绝不进日报（2026-11-28 规则）]")
    e = run(build(), rec("MAA", at(9, 5)))
    makeup.maybe_run(e, at(10, 5))
    run(e, rec("MAA", at(10, 6), ok=True))
    check("补跑记成走通", makeup.read_marker(e.cfg.state_dir, D)["MAA"]["result"], makeup.OK)
    check("补跑走通立即直推群（带 alert=True）", [(t, a) for t, _, a in e.notifier.sent],
          [(texts.makeup_passed("明日方舟", "早班"), True)])
    check("日报 makeup_line 严格返回空串（细节仅进技术日志）",
          (report.makeup_line(e.cfg.state_dir, D), report._makeup_tech_line(e.cfg.state_dir, D)),
          ("", "明日方舟失败后自动补跑，走通了（原来失败于：开始唤醒）"))
    check("不再压着（且引擎已移除 _recovered）", (dict(e._pending), hasattr(e, "_recovered")), ({}, False))
    before_again = len(e.notifier.sent)
    e._flush_pending()
    check("下一轮不重复推", len(e.notifier.sent), before_again)
    print("\n[不符合补跑条件的明日方舟失败（打过仗）：进群一次，写为什么没补跑]")
    e = run(build(), rec("MAA", at(9, 5), raw={"sanity_spent": 120}))
    makeup.maybe_run(e, at(10, 5))
    check("没派补跑", makeup.read_marker(e.cfg.state_dir, D)["MAA"]["result"], makeup.GAVE_UP)
    e._flush_pending()
    check("一条进群", alarms(e), [texts.unresolved("明日方舟", "早班")])
    check("写了没补跑的原因", "没补跑：这一轮已经开始干活（花过理智），再跑一遍会再吃一份理智药" in last_body(e), True)
    print("\n[派不下去，次数用完：进群一次，说补跑没能开跑]")
    e = run(build(), rec("MAA", at(9, 5)), flush=False)
    makeup._dispatch = lambda script: (False, "AUTO-MAS 没回话")
    for i in range(makeup.MAX_TRIES):
        e._flush_pending()
        makeup.maybe_run(e, at(10, 5 + 3 * i))
    makeup._dispatch = lambda script: (dispatched.append(script) or (True, "已开跑"))
    e._flush_pending()
    check("一条进群", alarms(e), [texts.unresolved("明日方舟", "早班")])
    check("说补跑没能开跑", "补跑没能开跑（AUTO-MAS 没回话）" in last_body(e), True)
    print("\n[没干完：每次都进群，同一班的失败也照报]")
    e = run(build(verify=MAA_UNDONE), rec("MAA", at(9, 5), ok=True), flush=False)
    check("一条进群", alarms(e), [texts.unresolved_undone("明日方舟", "早班")])
    check("头一行", head(e), f"明日方舟早班跑完了但没干完：基建换班，这一类不补跑（证据包 {PAGE}）")
    check("账本记了没干完", bool(e.state.read_ledger(D)[0].get("incomplete")), True)
    e._verify_outcome = lambda r: None
    fail_and_makeup_fails(e, "MAA", at(9, 40))
    check("同一班后来失败、补跑也没成：照报", alarms(e), [texts.unresolved_undone("明日方舟", "早班"), texts.unresolved("明日方舟", "早班")])
    e = build()
    fail_and_makeup_fails(e, "MAA", at(9, 5))
    e._verify_outcome = lambda r: MAA_UNDONE
    run(e, rec("MAA", at(11, 30), ok=True), flush=False)
    check("先失败已报过，同一班再没干完：照报", alarms(e), [texts.unresolved("明日方舟", "早班"), texts.unresolved_undone("明日方舟", "早班")])
    run(e, rec("MAA", at(21, 35), ok=True), flush=False)
    check("晚班没干完：再报", alarms(e)[2:], [texts.unresolved_undone("明日方舟", "晚班")])
    print("\n[终末地只是设置被新版本重置：照样进群，但说「没按你的设置跑」，不说没干完]")
    _reset = outcome.summarize([outcome.Check("任务全部完成（跑完没自己退出）", True),
                                *outcome._dropped_checks(["AutoStockBuyDailyGoodsValleyIV", "AutoStockBuyDailyGoodsWuling"])],
                               "MaaEnd")
    e = run(build(verify=_reset), rec("MaaEnd", at(9, 5), ok=True), flush=False)
    check("进群一条，标题是没按你的设置跑", alarms(e), [texts.unresolved_settings("终末地", "早班")])
    check("头一行", head(e), f"终末地早班跑完了，但新版本把设置重置成了默认值：自动囤货的设置，这一类不补跑（证据包 {PAGE}）")
    check("整条不说没干完 / 没干成", "没干" not in last_body(e), True)
    _mixed = outcome.summarize([outcome.Check("自动采集 真的走了路线", False, "自动采集 38 秒就报「任务完成」，日志里没有走了路线的痕迹"),
                                *outcome._dropped_checks(["AutoCollectRoutes", "SendWrongGift"])], "MaaEnd")
    e = run(build(verify=_mixed), rec("MaaEnd", at(9, 5), ok=True), flush=False)
    check("真没干成 + 设置被重置：按没干完进群", alarms(e), [texts.unresolved_undone("终末地", "早班")])
    check("头一行只点名真没干成的那项，不把设置算进没干完", head(e), f"终末地早班跑完了但没干完：自动采集，这一类不补跑（证据包 {PAGE}）")
    check("设置那两行还在正文里", "· 自动采集的设置：" in last_body(e) and "· 其他的设置：" in last_body(e), True)
    print("\n[终末地没干完的是自动采集：照样当场进群，第一句不再说「这一类不补跑」，说路线会单独补（账本 #166 #170）]")
    _only = outcome.summarize([outcome.Check("自动采集 真的走了路线", False, "路线2：协议纹石采集失败")], "MaaEnd")
    _routes = ["采集血菌", "采集协议纹石（路线2）"]
    _saved_ahead = _cr.retry_ahead
    COLLECT_UNDONE = f"终末地早班跑完了但没干完：自动采集，这一类不补跑（证据包 {PAGE}）"
    try:
        for _state, _want in ((_cr.AHEAD, "中继会在关机前单独补一次，补的结果另报"),
                              (_cr.AHEAD_DEBUG, "现在调试模式开着、中继不关机，所以还没有补"),
                              (_cr.AHEAD_SPENT, "不再补：今天单独补路线的那一次已经用过")):
            _cr.retry_ahead = lambda eng, r, _s=_state: (list(_routes), _s)
            e = run(build(verify=_only), rec("MaaEnd", at(9, 5), ok=True), flush=False)
            _first = head(e)
            check(f"{_state}：进群一条「没干完」，第一句说不整轮补、点名路线、说清会不会单独补",
                  (alarms(e), "这一类不整轮补跑" in _first, "这一类不补跑" in _first, _want in _first,
                   "采集协议纹石（路线2）" in _first),
                  ([texts.unresolved_undone("终末地", "早班")], True, False, True, True))
            check(f"{_state}：是人话", texts.plain(_first.replace(PAGE, "")), [])
        _cr.retry_ahead = lambda eng, r: ([], "")
        e = run(build(verify=_only), rec("MaaEnd", at(9, 5), ok=True), flush=False)
        check("日志里读不出没走通的路线（单独补没有可补的）：还是原来那句", head(e), COLLECT_UNDONE)
        _cr.retry_ahead = lambda eng, r: (_ for _ in ()).throw(OSError("boom"))
        e = run(build(verify=_only), rec("MaaEnd", at(9, 5), ok=True), flush=False)
        check("读路线时出错：报警照样进群，用原来那句", (alarms(e), head(e)), ([texts.unresolved_undone("终末地", "早班")], COLLECT_UNDONE))
        _asked = []
        _cr.retry_ahead = lambda eng, r: _asked.append(r.script) or (list(_routes), _cr.AHEAD)
        for label, script, verify in (
                ("明日方舟的没干完不问采集路线，照旧说这一类不补跑", "MAA",
                 outcome.summarize([outcome.Check("基建换班 真的换了", False, "没换")], "MAA")),
                ("终末地没干完的不是自动采集：也不问，照旧", "MaaEnd",
                 outcome.summarize([outcome.Check("基质刷取 真的刷了", False, "没刷")], "MaaEnd"))):
            e = run(build(verify=verify), rec(script, at(9, 5), ok=True), flush=False)
            check(label, (_asked, "这一类不补跑" in head(e)), ([], True))
    finally:
        _cr.retry_ahead = _saved_ahead
    print("\n[终末地只差自动采集 / 应急理智加强剂：照样进群]")
    e = run(build(verify="MaaEnd 这一轮有 1 项没干成，但它自己没报错：\n"
                         "· 自动采集 真的走了路线：自动采集 38 秒就报「任务完成」，日志里没有走了路线的痕迹\n干成的：MaaEnd 跑完"),
            rec("MaaEnd", at(9, 5), ok=True), flush=False)
    check("没干完只差自动采集：进群", alarms(e), [texts.unresolved_undone("终末地", "早班")])
    check("头一行写出自动采集", last_body(e).startswith("终末地早班跑完了但没干完：自动采集"), True)
    e._verify_outcome = lambda r: ("MaaEnd 这一轮有 1 项没干成，但它自己没报错：\n"
                                   "· 🧺自动采集 真的采集了：🧺自动采集 38 秒就报「任务完成」，日志里没有采集的痕迹")
    run(e, rec("MaaEnd", at(9, 30), ok=True), flush=False)
    check("只有自动采集没收尾：也进群", len(alarms(e)), 2)
    e._verify_outcome = lambda r: None
    run(e, rec("MaaEnd", at(9, 50), failed=["自动采集", "应急理智加强剂"]), flush=False)
    check("失败只在自动采集 / 应急理智加强剂：压着等补跑，不丢", list(e._pending), [("MaaEnd", "endfield")])
    e._flush_pending()
    makeup.maybe_run(e, at(10, 30))
    e._flush_pending()
    check("补跑之后没成：进群", alarms(e)[2:], [texts.unresolved("终末地", "早班")])
    check("写了卡在哪", "卡在 自动采集、应急理智加强剂" in last_body(e), True)
    for only in ("应急理智加强剂", "自动采集"):
        e = run(build(), rec("MaaEnd", at(9, 50), failed=[only]))
        makeup.maybe_run(e, at(10, 30))
        e._flush_pending()
        check(f"只有「{only}」失败：进群", alarms(e), [texts.unresolved("终末地", "早班")])
    print("\n[进不了游戏、理智不够、手动开的、更新日、红按钮停的都响]")
    e = build()
    # 「进不了游戏」needs official evidence (handle._confirm_unreachable); here the
    # update notice. Without it the shape alone rings: test_unreachable.py.
    real_hint = handle.efstatus.update_hint
    handle.efstatus.update_hint = lambda now=None, fetch=None, strict=False: "官方公告：今天 10:00 「雪凇幽梦」版本更新"
    handle._handle(e, rec("MaaEnd", at(9, 5), raw={"maaend_unreachable_shape": True}))
    handle.efstatus.update_hint = real_hint
    e._flush_pending()
    check("进不了游戏（有更新公告）：进群", alarms(e), [texts.cant_enter("MaaEnd")])
    check("…写着那条官方公告", "官方依据：官方公告：今天 10:00 「雪凇幽梦」版本更新" in last_body(e), True)
    e = build()
    e._maintenance_today = lambda game: True
    handle._handle(e, rec("MAA", at(9, 5)))
    check("更新日：马上进群，不压着、不补跑", (alarms(e), dict(e._pending)), ([texts.failed("MAA")], {}))
    check("更新日：头一行说是更新日", last_body(e).splitlines()[:1], [texts.UPDATE_DAY_NOTE])
    check("更新日：带证据包", PAGE in last_body(e), True)
    e._flush_pending()
    check("更新日：下一轮不重推", len(alarms(e)), 1)
    real_short = outcome.maa_sanity_short
    outcome.maa_sanity_short = lambda text: {"have": 17, "cost": 25}
    e = run(build(), rec("MAA", at(9, 5)))
    check("理智不够：马上进群、不压着", (alarms(e), dict(e._pending)), ([texts.MAA_SANITY_SHORT], {}))
    check("…写着两个数", "理智 17" in last_body(e) and "一次要 25" in last_body(e), True)
    handle._handle(e, rec("MAA", at(9, 5)))      # the same record replayed
    check("…同一条记录不推两次", (len(alarms(e)), dict(e._pending)), (1, {}))
    outcome.maa_sanity_short = real_short
    e = build()
    real_hand = handle._hand_started
    handle._hand_started = lambda eng, r: "手动开始"
    handle._handle(e, rec("MAA", at(9, 5)))
    check("手动开的失败：先压着，等同一任务后面那次", (alarms(e), list(e._pending)), ([], [("MAA", "arknights")]))
    e._flush_pending()
    check("手动开的失败：同一任务里没有后来跑成的，进群", (alarms(e), dict(e._pending)), ([texts.failed("MAA")], {}))
    check("…头一行说是手动开的", last_body(e).splitlines()[:1], [texts.HAND_STARTED_NOTE])
    handle._hand_started = lambda eng, r: "又一个手动任务"
    e._verify_outcome = lambda r: MAA_X
    handle._handle(e, rec("MAA", at(9, 40), ok=True))
    handle._hand_started = real_hand
    e._flush_pending()
    check("手动开的没干完：也进群", alarms(e), [texts.failed("MAA"), texts.ROUND_INCOMPLETE])
    check("…说是手动开的", last_body(e).startswith(texts.HAND_STARTED_NOTE), True)
    check("不补跑（没派）", makeup.read_marker(e.cfg.state_dir, D).get("MAA"), None)
    e = run(build(), rec("MAA", at(9, 5), raw={"manual_stop": "停一切"}))
    check("红按钮停的失败：进群，不压着", (alarms(e), dict(e._pending)), ([texts.failed("MAA")], {}))
    check("…说是停一切停掉的", last_body(e).startswith("这一趟是停一切停掉的（停一切）"), True)
    e = run(build(), rec("MAA", at(9, 5)), flush=False)
    check("压着的失败：先不进群", (alarms(e), list(e._pending)), ([], [("MAA", "arknights")]))
    handle._hand_started = lambda eng, r: "手动开始"
    handle._handle(e, rec("MAA", at(12, 5), ok=True))
    handle._hand_started = real_hand
    e._flush_pending()
    check("后来有人手动跑成了：压着的失败照报进群", (alarms(e), dict(e._pending)), ([texts.failed("MAA")], {}))
    check("…头一行说是有人手动跑成的", last_body(e).splitlines()[:1], [texts.hand_fixed_note("12:05")])
    print("\n[推不出去：留着，下一轮再推]")
    notes = Notes(fail=True)
    e = build(notes=notes)
    fail_and_makeup_fails(e, "MAA", at(9, 5))
    check("推不出去：还压着", list(e._pending), [("MAA", "arknights")])
    check("…没记成已报", e._already_alerted(D, unresolved.alert_key(e._pending[("MAA", "arknights")])), False)
    notes.fail = False
    e._flush_pending()
    check("下一轮推出去一条", alarms(e), [texts.unresolved("明日方舟", "早班")])
    check("推出去了才放下", dict(e._pending), {})
    notes = Notes(fail=True)
    e = run(build(notes=notes, verify=MAA_X), rec("MAA", at(9, 5), ok=True), flush=False)
    check("没干完推不出去：留着", len(e._unsent_unresolved), 1)
    notes.fail = False
    e._flush_pending()
    check("下一轮推出去", alarms(e), [texts.unresolved_undone("明日方舟", "早班")])
    check("推出去就不再留", e._unsent_unresolved, [])
    e._flush_pending()
    check("不重复推", len(alarms(e)), 1)
    print("\n[没干完推不出去，中继先重启了：重启后还在，推出去一次（audit s8 #3）]")
    e = run(build(notes=Notes(fail=True), verify=MAA_X), rec("MAA", at(9, 5), ok=True), flush=False)
    notes2 = Notes()
    def restarted():
        return eng_mod.Engine(e.cfg, source=_NoSource(), state=State(e.cfg.state_dir), notifier=notes2)
    e_re = restarted()
    check("重启后还留着", [x[3] for x in e_re._unsent_unresolved], [x[3] for x in e._unsent_unresolved])
    e_re._flush_pending()
    check("重启后推出去", alarms(e_re), [texts.unresolved_undone("明日方舟", "早班")])
    check("推出去后再重启，盘上不再留", restarted()._unsent_unresolved, [])
    print("\n[程序说做完了但没证据：一轮跑完、重试也没补上证据，进群一次（用户 10-08 13:31「这个为什么不报警」）]")
    GIFT = {"tasks_done": ["赠送干员礼物", "装备制造"], "tasks_evidence": {"赠送干员礼物": "", "装备制造": "正在检查画面，提示登出账号是正常现象"}}
    e = run(build(), rec("MaaEnd", at(9, 5), ok=True, raw=dict(GIFT)), flush=False)
    title = texts.unverified_alarm("终末地", "早班", 1)
    check("终末地 1 项没证据：进群", alarms(e), [title])
    check("标题走群", route_of(title, alert=True), "group")
    check("头一行写出哪一项、为什么不算、证据包", head(e), f"终末地早班：赠送干员礼物 程序说做完了，但游戏里拿不出证据（日志里没有游戏回显），不算完成，已交给我们这边去查（证据包 {PAGE}）")
    run(e, rec("MaaEnd", at(9, 40), ok=True, raw=dict(GIFT)), flush=False)
    check("同一天同样这几项又没证据：这一趟也进群（D210，audit 11-08 C-01）", alarms(e), [title, title])
    # A desktop picture taken after the task shows the next task: it backs nothing (verify ledger #28).
    e = run(build(), rec("MaaEnd", at(9, 5), ok=True, raw=dict(GIFT, tasks_shot=["赠送干员礼物"])), flush=False)
    check("只有一张任务结束截图不算证据：照推", alarms(e), [title])
    e = run(build(), rec("MaaEnd", at(9, 5), failed=["基建任务"], raw=dict(GIFT)),
            rec("MaaEnd", at(9, 40), ok=True, raw={"tasks_done": ["赠送干员礼物"], "tasks_evidence": {"赠送干员礼物": "获得 物品"}}))
    check("前一趟有失败、重试那趟补上了：仅推中途失败重试通过，不误报没证据", alarms(e), [texts.self_healed("MaaEnd")])
    ANNI = {"annihilation": "Annihilation"}
    e = run(build(), rec("MAA", at(9, 5), ok=True, raw=ANNI), flush=False)
    check("明日方舟剿灭没有进度行：进群", alarms(e), [texts.unverified_alarm("明日方舟", "早班", 1)])
    check("写出剿灭和原因", "剿灭 程序说做完了" in last_body(e) and "剿灭模式 x/y" in last_body(e), True)
    e = run(build(), rec("MAA", at(9, 5), ok=True, raw={**ANNI, "maa_sanity_short": True}), flush=False)
    check("理智不够没打剿灭是正常状态：不推", alarms(e), [])
    outcome.maa_sanity_short = lambda text: {"have": 20, "cost": 25}
    try:
        r = rec("MAA", at(9, 3), ok=True, raw=ANNI)
        e = run(build(), r, flush=False)
        check("剿灭记成功、其实理智不够：报理智不够，不报没证据", alarms(e), [texts.MAA_SANITY_SHORT])
        check("…写着两个数、写明 AUTO-MAS 记成了成功",
              "理智 20" in last_body(e) and "剿灭一次要 25" in last_body(e) and "记成成功" in last_body(e), True)
        check("…记在这一趟上", r.raw.get("maa_sanity_short"), {"have": 20, "cost": 25})
        run(e, rec("MAA", at(9, 3), ok=True, raw=ANNI), flush=False)   # replayed
        check("…同一条记录不推两次", len(alarms(e)), 1)
        for label, raw in (("有进度行的剿灭不去读理智：不推", {**ANNI, "annihilation_progress": [400, 400]}), ("不是剿灭那一趟：不读", {})):
            check(label, alarms(run(build(), rec("MAA", at(9, 3), ok=True, raw=raw), flush=False)), [])
    finally:
        outcome.maa_sanity_short = real_short
    e = run(build(), rec("MAA", at(9, 5), ok=True, raw={**ANNI, "annihilation_progress": "400/400"}), flush=False)
    check("剿灭有进度行：不推", alarms(e), [])
    e = run(build(), rec("OK-WW", at(9, 5), ok=True, raw={"okww_steps": ["周常乐园（没读到做完，不算完成）"]}), flush=False)
    check("鸣潮一步没读到做完：进群", alarms(e), [texts.unverified_alarm("鸣潮", "早班", 1)])
    print("\n[send 自己拼去重的键：一种报警 + 一条记录]")
    e = build()
    check("键是「种类|记录号」，和 state.json 里旧的标记一样", unresolved.alert_key(rec("MAA", at(9, 5))),
          f"未解决|{rec('MAA', at(9, 5)).run_id}")
    check("推出去了", unresolved.send(e, D, "手动", "rid-1", "t1", "b1"), True)
    check("记的是「手动|rid-1」", e._already_alerted(D, "手动|rid-1"), True)
    for label, args, n in (("同一条记录再来一遍：不重推，算推过", ("手动", "rid-1", "t1", "b1"), 1),
                           ("另一条记录：照推", ("手动", "rid-2", "t2", "b2"), 2),
                           ("同一条记录的另一种报警：照推", ("重启", "rid-1", "t3", "b3"), 3)):
        check(label, (unresolved.send(e, D, *args), len(alarms(e))), (True, n))
    print("\n[补跑被红按钮（停一切）停掉：不说「补跑也没成」，AUTO-MAS 的「任务被用户手动停止」不当卡点（11-05 13:19）]")
    for label, mk_raw in (("停一切时段当时还没补上（13:19 原样，只有 AUTO-MAS 那句话）", {}), ("停一切时段已经标上", {"manual_stop": "10:20"})):
        e = run(build(), rec("MAA", at(9, 5), failed=["开始唤醒"]))
        makeup.maybe_run(e, at(10, 5))
        e._flush_pending()
        run(e, rec("MAA", at(10, 6), failed=["任务被用户手动停止"], raw=mk_raw))
        m_ent = makeup.read_marker(e.cfg.state_dir, D).get("MAA") or {}
        check(label + "：补跑记成被停掉", (m_ent.get("result"), m_ent.get("note")), (makeup.FAILED, makeup.STOPPED_NOTE))
        heads = [b.splitlines()[0] for t, b, a in e.notifier.sent if a]
        check(label + "：没有「补跑也没成」", any("补跑也没成" in h for h in heads), False)
        check(label + "：没有把「任务被用户手动停止」当卡点", any("卡在 " + texts.AUTOMAS_MANUAL_STOP in h for h in heads), False)
        if not mk_raw:
            check(label + "：一条进群，头一行说补跑被红按钮停掉", heads, [f"明日方舟早班没跑成，{texts.MAKEUP_STOPPED_PHRASE}（证据包 {PAGE}）"])
    check("没被停掉、自己失败的补跑照旧说「补跑也没成」", makeup.STOPPED_NOTE != "开始唤醒", True)
    from test_texts import text_samples
    check("文案里没有「一整天一趟都没跑成」（整天报警没了）", any("一整天" in s for s in text_samples()), False)


def _part_silent_green_guards():
    """前置条件不满足时，绝不许静默变成「全绿」。"""
    from ark_relay.features import outcome
    from ark_relay.features.handle import _maa_app_log, _okww_nest_expected
    print("1) MAA 日志读不到 → 必须 None，不能是空串；3) OK-WW 配置读不到 → 必须 None，不能是 False")
    for label, got in (("没配目录", _maa_app_log(None, datetime.now())),
                       ("目录不存在", _maa_app_log("/no/such/dir", datetime.now())),
                       ("没配 automas_dir", _okww_nest_expected(None)),
                       ("目录不存在", _okww_nest_expected("/no/such/dir"))):
        check(label, got, None)
    print("2) 空文本现在也拦得住了（判据自己拦，上游读不到时也照样说得出「无从核对」）")
    check("空文本会被判据自己拦下", outcome.summarize(outcome.maa_checks(""), "MAA") is not None, True)
    print("4) 读不到配置时，残象聚落不许悄悄消失：engine 必须自己补一条")
    got = outcome.okww_checks("Daily Task Completed", expect_nest=False)
    check("expect_nest=False 时残象聚落这一项确实不存在（故必须另行补报）", any("残象" in c.label for c in got), False)
    print("5) 补报的那一条必须是「没干成」，会被 summarize 报出去")
    got.append(outcome.Check("能读到 OK-WW 生效中的配置", False, "读不到"))
    check("summarize 会把它报出来", outcome.summarize(got, "OK-WW") is not None, True)


def _part_alertlog_main():
    """Every group alarm is also kept in COS alerts/<Beijing YYYYMMDD>.jsonl, one JSON line each."""
    TMP = tmpdir()
    _env(TMP, cos=True)
    # The Mac is in Tokyo; the copy must not care. time.tzset() is Unix only, and the Windows
    # runner's zone is UTC - not +8 either, so "computed from UTC" is still what runs there.
    if hasattr(time, "tzset"):
        os.environ.update(TZ="Asia/Tokyo")
        time.tzset()
    from ark_relay.core import texts
    from ark_relay.core.config import Config
    from ark_relay.core.notify import Notifier
    from ark_relay.core.statestore import StateStore
    from ark_relay.features import errwatch as alertlog, phone
    from _fakes import _Resp2
    class FakeCos:
        """put/get the way alertlog.for_config wires phone.cos_put / cos_get."""
        def __init__(self, delay=0.0):
            self.objects, self.puts, self.put_fail, self.get_fail, self.delay = {}, [], "", "", delay
        def put(self, key, data):
            time.sleep(self.delay)
            self.puts.append(key)
            if self.put_fail:
                return self.put_fail
            self.objects[key] = data
            return None
        def get(self, key):
            return (None, self.get_fail) if self.get_fail else (self.objects.get(key), "")
    def lines(cos, key):
        return [json.loads(x) for x in cos.objects.get(key, b"").decode("utf-8").splitlines()]
    WW_BODY = ("OK-WW 2026-10-05/wuwa/OK-WW-05-39-25 有项目没干成：\n"
               "· 周本领到了奖励：周本打了，但没有领奖那一步：奖励没拿到\n"
               "干成的：每日任务跑完、刷体力")
    END_BODY = texts.unresolved_head("终末地", "早班", "补跑也没成", "基质刷取",
                                     "https://ark-1250000000.cos.ap-shanghai.myqcloud.com/"
                                     "2026-10-05_endfield_MaaEnd-07-30-14/MaaEnd.zip")
    print("[一行正好七个字段；ts 是北京时间，从 UTC 算，机器在东京也一样]")
    at = datetime(2026, 10, 5, 14, 39, 0, tzinfo=timezone.utc)          # Beijing 22:39, Tokyo 23:39
    r = alertlog.row(texts.ROUND_INCOMPLETE, WW_BODY, "20261005153900", now=at)
    r3 = alertlog.row(texts.unresolved("终末地", "早班"), END_BODY, "v", now=at)
    for label, got, want in (
            ("字段", list(r), ["ts", "game", "title", "text", "version", "evidence_run", "channel"]),
            ("北京时间", r["ts"], "2026-10-05 22:39:00"), ("鸣潮认得出", r["game"], "鸣潮"),
            ("运行编号", r["evidence_run"], "2026-10-05/wuwa/OK-WW-05-39-25"),
            ("正文原样（含换行）", r["text"], WW_BODY), ("版本", r["version"], "20261005153900"),
            ("终末地认得出", r3["game"], "终末地"),
            ("证据链接里的运行编号也认得出", r3["evidence_run"], "2026-10-05/endfield/MaaEnd-07-30-14"),
            ("MAA 失败认成明日方舟", alertlog.row(texts.failed("MAA"), "", now=at)["game"], "明日方舟"),
            ("MaaEnd 不会被认成明日方舟", alertlog.row(texts.failed("MaaEnd"), "", now=at)["game"], "终末地"),
            ("标题没说、正文提到两个游戏：空", alertlog.row("早班 没有运行", "明日方舟 和 鸣潮 都没跑", now=at)["game"], ""),
            ("东京 00:30 = 北京前一天 23:30：放前一天的对象",
             alertlog.row("x", "", now=datetime(2026, 10, 5, 15, 30, tzinfo=timezone.utc))["ts"][:10], "2026-10-05"),
            ("对象名", alertlog.key_for("20261005"), "alerts/20261005.jsonl")):
        check(label, got, want)
    now_bj = datetime.now(timezone.utc).timestamp() + 8 * 3600
    got = datetime.strptime(alertlog.row("x", "y")["ts"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp()
    check("不传时间：用当前 UTC + 8 小时（不是东京钟）", abs(got - now_bj) < 3)
    try:
        alertlog.beijing(datetime(2026, 10, 5, 12, 0))
        naive_refused = False
    except ValueError:
        naive_refused = True
    check("裸时间（不知道时区）不收", naive_refused)
    r2 = alertlog.row(texts.RELAY_ERROR, texts.relay_error_body("ark.report", "日报没发出去", "21:21"), "", now=at)
    check("中继自己的报错：游戏、运行编号、版本都空", (r2["game"], r2["evidence_run"], r2["version"]), ("", "", ""))
    AT_TODAY = alertlog.beijing().replace(hour=22, minute=39, second=0, microsecond=0)
    DAY_TODAY = AT_TODAY.strftime("%Y%m%d")
    KEY_TODAY = alertlog.key_for(DAY_TODAY)
    print("\n[本地先记一行，再把整天的文件 PUT 上去；第二条追加在后面]")
    cos = FakeCos()
    al = alertlog.AlertLog(TMP / "s1", put=cos.put, get=cos.get)
    al.copy(texts.ROUND_INCOMPLETE, WW_BODY, "1", now=AT_TODAY).join(3)
    al.copy(texts.unresolved("终末地", "早班"), END_BODY, "1", now=AT_TODAY).join(3)
    got = lines(cos, KEY_TODAY)
    check("两行都在、顺序对", [x["title"] for x in got], [texts.ROUND_INCOMPLETE, texts.unresolved("终末地", "早班")])
    check("每行都是 FIELDS 那几个字段", all(list(x) == list(alertlog.FIELDS) for x in got))
    check("本地也有这一天", (TMP / "s1" / "alerts" / f"{DAY_TODAY}.jsonl").exists())
    print("\n[COS 写不进：行留在本地、只记一条 WARNING；下一条报警把前面的一起补上]")
    records = []
    class _Grab(logging.Handler):
        def emit(self, record):
            records.append(record)
    grab = _Grab()
    alertlog._log_alertlog.addHandler(grab)
    alertlog._log_alertlog.setLevel(logging.INFO)
    cos = FakeCos()
    cos.put_fail = "回 503"
    al = alertlog.AlertLog(TMP / "s2", put=cos.put, get=cos.get)
    al.copy("⚠️ 一", "a", now=AT_TODAY).join(3)
    al.copy("⚠️ 二", "b", now=AT_TODAY).join(3)
    check("COS 上还没有", cos.objects, {})
    check("只记了一条 WARNING（不是每条报警一条）", [x.levelname for x in records], ["WARNING"])
    cos.put_fail = ""
    al.copy("⚠️ 三", "c", now=AT_TODAY).join(3)
    check("三条一起上去了", [x["title"] for x in lines(cos, KEY_TODAY)], ["⚠️ 一", "⚠️ 二", "⚠️ 三"])
    check("恢复时记一条 INFO", records[-1].levelname, "INFO")
    n_puts = len(cos.puts)
    alertlog.AlertLog(TMP / "s2", put=cos.put, get=cos.get).sync()
    check("都上去了以后，开机补传什么都不做", len(cos.puts), n_puts)
    alertlog._log_alertlog.removeHandler(grab)
    print("\n[本地没有这一天（状态目录被清过）：先读回 COS 上的，读不回来就不写，免得盖掉]")
    cos = FakeCos()
    cos.objects[KEY_TODAY] = (json.dumps(alertlog.row("⚠️ 早上的", "", now=AT_TODAY), ensure_ascii=False)
                              + "\n").encode("utf-8")
    cos.get_fail = "timed out"
    al = alertlog.AlertLog(TMP / "s3", put=cos.put, get=cos.get)
    al.copy("⚠️ 晚上的", "", now=AT_TODAY).join(3)
    check("读不回来：没有 PUT", cos.puts, [])
    cos.get_fail = ""
    al.sync()
    check("读回来以后：早上的在前，晚上的在后", [x["title"] for x in lines(cos, KEY_TODAY)], ["⚠️ 早上的", "⚠️ 晚上的"])
    print("\n[Notifier：送到群的报警才抄；日报、普通信息、只记日志的、没送到的都不抄；COS 慢不拖推送]")
    cfg = Config()
    cfg.state_dir = TMP / "n1"
    StateStore(cfg.state_dir).set("versions", "code", "20261005153900")
    n = Notifier(cfg)
    n._fan_out = lambda title, body, **kw: (["企业微信机器人"], {})
    fake = FakeCos(delay=0.45)
    n._alerts = alertlog.AlertLog(cfg.state_dir, put=fake.put, get=fake.get)
    t0 = time.monotonic()
    check("报警送达", n.send(texts.ROUND_INCOMPLETE, WW_BODY, alert=True), [])
    check("COS 慢 0.45 秒，推送不等它", time.monotonic() - t0 < 0.35)
    n.send("📋 10-05 · 全绿 ✅", "正文", daily=True)
    n.send("🆕 游戏更新", "正文")
    n.send("🔄 中继已更新", "正文")
    n.send_group("📣 明天开卡池", "正文")
    fake.delay = 0.0
    t0 = time.monotonic()
    while len(fake.puts) < 2 and time.monotonic() - t0 < 3.0:
        time.sleep(0.02)
    time.sleep(0.05)
    _join_alarm_threads()
    key = alertlog.key_for(alertlog.beijing().strftime("%Y%m%d"))
    got = lines(fake, key)
    check("群报警和 send_group 抄了，日报、普通信息、只记日志的没抄", [x["title"] for x in got], [texts.ROUND_INCOMPLETE, "📣 明天开卡池"])
    check("版本是这台机器正在跑的代码版本", got and got[0]["version"], "20261005153900")
    n._fan_out = lambda title, body, **kw: ([], {"企业微信机器人": "60020"})
    n.send("❌ OK-WW 失败", "没送到", alert=True)
    _join_alarm_threads()
    check("没送到的报警不抄（调用方每轮重发，抄了就是一串重复）", [x["title"] for x in lines(fake, key)][-1], "📣 明天开卡池")
    print("\n[这台机器没配 COS：照常送达，只在本地记]")
    cfg2 = Config()
    cfg2.state_dir = TMP / "n2"
    n2 = Notifier(cfg2)
    n2._fan_out = lambda title, body, **kw: (["企业微信机器人"], {})
    check("照常送达", n2.send(texts.RELAY_ERROR, "x", alert=True), [])
    check("没有上传器", n2.alert_log()._put, None)
    check("本地有一行", len(list((TMP / "n2" / "alerts").glob("*.jsonl"))), 1)
    print("\n[真的 PUT：私有（不带 public-read），404 当成还没有]")
    class _Ok(_Resp2):
        status = 200
    seen = []
    def fake_urlopen(req, timeout=None):
        seen.append((req.get_method(), req.full_url, {k.lower(): v for k, v in req.header_items()}))
        if req.get_method() == "GET":
            raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, None)
        return _Ok(b"")
    class _Cos:
        host = "bucket.cos.ap-shanghai.myqcloud.com"
        def authorization(self, method, key, now=None, ttl=3600):
            return f"sig-{method}-{key}"
    real = urllib.request.urlopen
    urllib.request.urlopen = fake_urlopen
    try:
        check("404：没有这个对象，不算出错", phone.cos_get(_Cos(), "alerts/20261006.jsonl", 5), (None, ""))
        check("私有 PUT 成功", phone.cos_put(_Cos(), "alerts/20261006.jsonl", b"{}\n", 5, public=False,
                                        content_type="application/x-ndjson; charset=utf-8"), None)
        check("不带 x-cos-acl", "x-cos-acl" in seen[-1][2], False)
        check("带签名", seen[-1][2].get("authorization"), "sig-PUT-alerts/20261006.jsonl")
        phone.cos_put(_Cos(), "state/x.json", b"{}", 5)
        check("手机状态照旧 public-read", seen[-1][2].get("x-cos-acl"), "public-read")
    finally:
        urllib.request.urlopen = real


def _part_alertlog_channel():
    """The alarm copy (alertlog row) names the channel that actually delivered it."""
    TMP = tmpdir()
    _env(TMP, cos=True, ARK_ALERT_PUSH_URL="")
    from ark_relay.core.config import Config
    from ark_relay.core.notify import Notifier
    from ark_relay.features import errwatch as alertlog
    def alert_rows(state_dir, day8):
        """The group-alarm copies of one Beijing day (state/alerts/<YYYYMMDD>.jsonl)."""
        try:
            text = (Path(state_dir) / "alerts" / f"{day8}.jsonl").read_text(encoding="utf-8")
        except OSError:
            return []
        out = []
        for line in text.splitlines():
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
        return [r for r in out if isinstance(r, dict)]
    class Fake:
        def __init__(self, name, broken=False):
            self.name, self.broken, self.enabled = name, broken, True
        def send_text(self, *a):
            if self.broken:
                raise RuntimeError(f"{self.name} down")
    class Pushes:
        """Stands in for macpush: keeps the rows instead of POSTing them."""
        def __init__(self):
            self.rows = []
        def push(self, row):
            self.rows.append(row)
    def build(name, broken=(), announcing=False):
        cfg = Config()
        cfg.state_dir = TMP / name
        n = Notifier(cfg)
        for attr, ch in (("serverchan", "Server酱"), ("wecom_bot", "企业微信机器人"), ("wecom", "企业微信")):
            setattr(n, attr, Fake(ch, ch in broken))
        n._alerts = alertlog.AlertLog(cfg.state_dir)       # local only, no COS
        n._mac = Pushes()
        if announcing:
            n._announcing = True          # no outage notice in this case
        return n
    def rows(n):
        return alert_rows(n._cfg.state_dir, alertlog.beijing().strftime("%Y%m%d"))
    print("[group robot takes the alarm: channel 企业微信机器人]")
    n = build("ok")
    check("delivered", n.send("⚠️ 出错了", "正文", alert=True), [])
    got = rows(n)
    check("one row", len(got), 1)
    check("channel", got and got[0].get("channel"), "企业微信机器人")
    check("the Mac gets the same row", n._mac.rows, got)
    print("\n[group robot refuses, Server酱 takes it: channel Server酱]")
    n = build("fallback", broken=("企业微信机器人",), announcing=True)
    check("delivered", n.send("⚠️ 出错了", "正文", alert=True), [])
    check("channel is the fallback", [r.get("channel") for r in rows(n)], ["Server酱"])
    print("\n[with the outage notice: each row names its own channel]")
    n = build("outage", broken=("企业微信机器人",))
    n.send("⚠️ 出错了", "正文", alert=True)
    got = rows(n)
    check("alarm and notice copied", [r["title"].startswith(("⚠️ 出错了", "🔌")) for r in got], [True, True])
    check("both went by Server酱", [r.get("channel") for r in got], ["Server酱", "Server酱"])
    print("\n[send_group: 企业微信机器人; unknown channel: empty]")
    n = build("group")
    n.send_group("📣 明天开卡池", "正文")
    check("channel", [r.get("channel") for r in rows(n)], ["企业微信机器人"])
    check("row() default", alertlog.row("t", "x").get("channel"), "")
    check("FIELDS ends with channel", alertlog.FIELDS[-1], "channel")
    print("\n[a day file with a pre-channel machine row still reads and merges]")
    old = (fx_dir(Path(__file__), "fixtures") / "alerts-20261013-old-row.jsonl").read_bytes()
    check("fixture row has no channel field", "channel" in json.loads(old), False)
    objects = {}
    day = alertlog.beijing().strftime("%Y%m%d")
    objects[alertlog.key_for(day)] = old
    n = build("merge", broken=("企业微信机器人",), announcing=True)
    n._alerts = alertlog.AlertLog(TMP / "merge", put=objects.__setitem__, get=lambda key: (objects.get(key), ""))
    n.send("⚠️ 新的", "正文", alert=True)
    _join_alarm_threads(("alarm-copy",), 5)
    merged = [json.loads(x) for x in objects[alertlog.key_for(day)].decode("utf-8").splitlines()]
    check("old row kept first, new row after", [r["title"] for r in merged], ["🖼️ 无音区产出", "⚠️ 新的"])
    check("old row reads as unknown channel", merged[0].get("channel", ""), "")
    check("new row has it", merged[1]["channel"], "Server酱")
    check("the day file reads both", len(alert_rows(TMP / "merge", day)), 2)
    _join_alarm_threads(secs=5)


def _part_alertlog_no_lock_on_cos():
    """alertlog: no lock held across a COS call; a failure first met on the push path
    does not silence the next one."""
    from ark_relay.features import errwatch as alertlog, errwatch
    print("[a slow PUT does not hold record() up, and what it records is not lost]")
    cos: dict[str, bytes] = {}
    in_put, release = threading.Event(), threading.Event()
    def slow_put(key, data):
        in_put.set()
        release.wait(5)
        cos[key] = data
    al = alertlog.AlertLog(tmpdir(), put=slow_put, get=lambda key: (None, ""))
    al.record("❌ MAA 失败", "第一条")
    syncer = threading.Thread(target=al.sync, daemon=True)
    syncer.start()
    in_put.wait(5)
    rec = threading.Thread(target=al.record, args=("❌ MaaEnd 失败", "第二条"), daemon=True)
    rec.start()
    rec.join(1)
    check("record() returns while the PUT is still out", rec.is_alive(), False)
    release.set()
    syncer.join(5)
    rec.join(5)
    in_put.clear()
    release.set()
    al.sync()
    lines = b"".join(cos.values()).decode("utf-8")
    check("both lines reach COS", ("第一条" in lines, "第二条" in lines), (True, True))
    print("\n[a failure first met on the push path does not silence the next one]")
    from _fakes import _LogGrab
    grab = _LogGrab(logging.WARNING)
    logging.getLogger(alertlog._log_alertlog.name).addHandler(grab)
    al = alertlog.AlertLog(tmpdir(), put=lambda key, data: "COS 503", get=lambda key: (None, ""))
    al.record("❌ MAA 失败", "x")
    t = threading.Thread(target=al.sync, name=f"{errwatch.PUSH_THREAD}-copy")
    t.start()
    t.join(5)
    al.sync()          # on this (non-push) thread: errwatch would take this WARNING
    logging.getLogger(alertlog._log_alertlog.name).removeHandler(grab)
    said = [r.threadName for r in grab.records if "报警同步到腾讯云对象存储失败" in r.getMessage() or "COS 没成" in r.getMessage()]
    check("the failure is said off the push path too", said, [f"{errwatch.PUSH_THREAD}-copy", "MainThread"])


def _part_macpush():
    """Every group alarm is also POSTed to the Mac's listener; what does not arrive is queued."""
    import socket
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    TMP = tmpdir()
    _env(TMP, cos=True)
    from ark_relay.core import texts
    from ark_relay.core.config import Config
    from ark_relay.core.notify import Notifier
    from ark_relay.core.statestore import StateStore
    from ark_relay.features import errwatch as alertlog, macpush
    _macs: list = []
    class Mac:
        """A stand-in for the Mac's listener: keeps every body it was POSTed. hold: the handler
        waits after reading the request until `release` (2 s at most); `entered` says it arrived."""
        def __init__(self, status=200, delay=0.0, hold=False):
            self.got, self.paths, self.types = [], [], []
            self.status, self.delay, self.hold = status, delay, hold
            self.entered, self.release = threading.Event(), threading.Event()
            mac = self
            class H(BaseHTTPRequestHandler):
                def do_POST(self):
                    body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                    mac.entered.set()
                    if mac.hold:
                        mac.release.wait(2.0)
                    if mac.delay:
                        time.sleep(mac.delay)
                    if mac.status == 200:
                        mac.got.append(json.loads(body.decode("utf-8")))
                        mac.paths.append(self.path)
                        mac.types.append(self.headers.get("Content-Type"))
                    self.send_response(mac.status)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                def log_message(self, *a):
                    pass
            self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
            self.srv.daemon_threads = True
            self._thread = threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
            self._thread.start()
            self.url = f"http://127.0.0.1:{self.srv.server_address[1]}/alert"
            _macs.append(self)
        def close(self):
            self.release.set()
            try:
                self.srv.shutdown()
                self.srv.server_close()
            except OSError:
                pass
            self._thread.join(2.0)
        def titles(self):
            return [x.get("title") for x in self.got]
    def join(t):
        if t is not None:
            t.join(10)
    def notifier(name, url):
        cfg = Config()
        cfg.state_dir = TMP / name
        cfg.alert_push_url = url
        StateStore(cfg.state_dir).set("versions", "code", "20261011190000")
        n = Notifier(cfg)
        n._fan_out = lambda title, body, **kw: (["企业微信机器人"], {})
        puts = []
        n._alerts = alertlog.AlertLog(cfg.state_dir, put=lambda key, data: puts.append((key, data)),
                                      get=lambda key: (None, ""))
        return n, puts
    def last_threads():
        _join_alarm_threads(secs=10)
    def titles(mp):
        return [x["title"] for x in mp.pending()]
    print("\n[默认地址：Mac 的 Tailscale 地址、验收端口 8931；.env 可改；测试里一律关着]")
    saved = os.environ.pop("ARK_ALERT_PUSH_URL", None)
    check("默认地址", Config().alert_push_url, "http://100.110.87.36:8931/alert")
    os.environ["ARK_ALERT_PUSH_URL"] = "http://10.0.0.9:1/x"
    check(".env 覆盖", Config().alert_push_url, "http://10.0.0.9:1/x")
    os.environ["ARK_ALERT_PUSH_URL"] = saved if saved is not None else ""
    check("测试环境里默认关着（_tmp.py），测试报警不会发到真的 Mac", Config().alert_push_url, "")
    check("关着时不排队、不发", macpush.MacPush(TMP / "off", "").push({"title": "x"}), None)
    check("关着时没有队列文件", (TMP / "off" / macpush.QUEUE_FILE).exists(), False)
    print("\n[POST 成功：送的就是 COS 那一行，一字不差；送到就从队列里删]")
    mac = Mac()
    n, cos = notifier("ok", mac.url)
    check("群报警照常送达", n.send(texts.ROUND_INCOMPLETE, "鸣潮 OK-WW 这一轮没干完", alert=True), [])
    last_threads()
    cos_row = json.loads(cos[-1][1].decode("utf-8").splitlines()[-1]) if cos else {}
    for label, got, want in (("Mac 收到一条", mac.titles(), [texts.ROUND_INCOMPLETE]),
                             ("路径 /alert", mac.paths, ["/alert"]),
                             ("Content-Type 是 JSON", mac.types, ["application/json; charset=utf-8"]),
                             ("字段正好是 COS 那几个", mac.got and tuple(mac.got[0]), alertlog.FIELDS),
                             ("和 COS 那一行完全一样（同一个 ts）", mac.got and mac.got[0], cos_row),
                             ("版本是本机代码版本", mac.got and mac.got[0]["version"], "20261011190000"),
                             ("送到后队列空了", n.mac_push().pending(), []),
                             ("队列文件删掉了", (TMP / "ok" / macpush.QUEUE_FILE).exists(), False)):
        check(label, got, want)
    n.send("📋 10-11 · 全绿 ✅", "正文", daily=True)
    n.send("🆕 游戏更新", "正文")
    n.send("🔄 中继已更新", "正文")
    n.send_group("📣 明天开卡池", "正文")
    last_threads()
    check("日报、普通信息、只记日志的不送；send_group 送", mac.titles(), [texts.ROUND_INCOMPLETE, "📣 明天开卡池"])
    print("\n[POST 超时（3 秒上限，测试里缩短）：进队列，推送不等它]")
    gate = Mac(hold=True)
    mp0 = macpush.MacPush(TMP / "gate", gate.url, timeout=5.0)
    th0 = mp0.push(alertlog.row("⚠️ 卡住的", "a"))
    check("push 立刻返回（POST 在自己的线程里）", (th0 is not None and th0.is_alive(), gate.release.is_set()), (True, False))
    check("请求已经发到假 Mac（它还没回话）", gate.entered.wait(5.0))
    gate.release.set()
    join(th0)
    check("放行后送到，队列空", (gate.titles(), mp0.pending()), (["⚠️ 卡住的"], []))
    mp = macpush.MacPush(TMP / "slow", Mac(delay=0.35).url, timeout=0.1)
    join(mp.push(alertlog.row("⚠️ 慢的", "a")))
    check("超时的留在队列里", titles(mp), ["⚠️ 慢的"])
    check("落了盘", json.loads((TMP / "slow" / macpush.QUEUE_FILE).read_text("utf-8"))[0]["title"], "⚠️ 慢的")
    check("超时上限默认 3 秒", macpush.TIMEOUT, 3.0)
    print("\n[Mac 没人听（积极拒绝）：进队列；下一条报警时先补旧的再发新的，按先后]")
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    down = f"http://127.0.0.1:{s.getsockname()[1]}/alert"
    s.close()
    mp = macpush.MacPush(TMP / "later", down)
    join(mp.push(alertlog.row("⚠️ 一", "a")))
    join(mp.push(alertlog.row("⚠️ 二", "b")))
    check("两条都留着", titles(mp), ["⚠️ 一", "⚠️ 二"])
    mac2 = Mac()
    mp.url = mac2.url                      # the Mac's listener is up again
    join(mp.push(alertlog.row("⚠️ 三", "c")))
    check("下一条报警时三条按先后送到", mac2.titles(), ["⚠️ 一", "⚠️ 二", "⚠️ 三"])
    check("全送到后队列空了", mp.pending(), [])
    print("\n[开机补发：新进程读回盘上的队列，开机那一下全送出去；送到才删]")
    mp = macpush.MacPush(TMP / "boot", down)
    join(mp.push(alertlog.row("⚠️ 关机前没送到", "x")))
    check("关机前没送到的在盘上", (TMP / "boot" / macpush.QUEUE_FILE).exists())
    mac3 = Mac()
    cfg = Config()
    cfg.state_dir = TMP / "boot"
    cfg.alert_push_url = mac3.url
    fresh = Notifier(cfg)                  # the process after the reboot
    check("新进程读回了队列", titles(fresh.mac_push()), ["⚠️ 关机前没送到"])
    join(fresh.mac_push().flush_async())   # what boot_stages.py does at start
    check("开机补发送到了", mac3.titles(), ["⚠️ 关机前没送到"])
    check("送到后才删", (TMP / "boot" / macpush.QUEUE_FILE).exists(), False)
    src = (Path(__file__).resolve().parents[1] / "boot_stages.py").read_text(encoding="utf-8")
    check("boot_stages.py 开机时调了补发", "notifier.mac_push().flush_async()" in src)
    print("\n[Mac 拒收（4xx）：丢掉，不卡住后面的；5xx 留着]")
    picky = Mac(status=400)
    mp = macpush.MacPush(TMP / "picky", picky.url)
    join(mp.push(alertlog.row("⚠️ 拒收的", "x")))
    check("4xx 丢掉", mp.pending(), [])
    picky.status = 503
    join(mp.push(alertlog.row("⚠️ 忙", "x")))
    check("5xx 留着", titles(mp), ["⚠️ 忙"])
    picky.status = 429
    join(mp.flush_async())
    check("429 也留着", len(mp.pending()), 1)
    print("\n[POST 失败不影响群报警，也不影响 COS 那份；不出 WARNING（WARNING 会进群）]")
    from _fakes import _LogGrab
    grab = _LogGrab()
    ark = logging.getLogger("ark.test_alarm").parent
    ark.addHandler(grab)
    ark.setLevel(logging.DEBUG)
    n, cos = notifier("down", down)
    check("Mac 连不上，群报警照常送达", n.send(texts.RELAY_ERROR, "x", alert=True), [])
    last_threads()
    check("COS 那份照常写了", len(cos), 1)
    check("没送到的留着", titles(n.mac_push()), [texts.RELAY_ERROR])
    check("第二条报警时也照常送达", n.send(texts.RELAY_ERROR, "x2", alert=True), [])
    last_threads()
    check("两条都留着", len(n.mac_push().pending()), 2)
    mine = [r for r in grab.records if r.name == "ark.macpush"]
    check("Mac 没开是正常状态：只记 INFO，没有 WARNING", sorted({r.levelname for r in mine}), ["INFO"])
    check("连续两次不通只说一次", len(mine), 1)
    class Boom:
        def push(self, row):
            raise RuntimeError("boom")
    n._mac = Boom()
    grab.records.clear()
    check("直送 Mac 这段抛异常，群报警照常送达", n.send(texts.RELAY_ERROR, "y", alert=True), [])
    last_threads()
    check("COS 那份照常写了（抛异常时）", len(cos), 3)
    check("真出错（代码坏了）才是 WARNING", [r.getMessage() for r in grab.records if r.levelno >= logging.WARNING], ["报警没能直送 Mac"])
    ark.removeHandler(grab)
    print("\n[同时来几条：只有一个在发，后来的不丢]")
    mac4 = Mac(delay=0.05)
    mp = macpush.MacPush(TMP / "burst", mac4.url)
    for t in [mp.push(alertlog.row(f"⚠️ {i}", "")) for i in range(5)]:
        join(t)
    check("五条都送到，按先后", mac4.titles(), [f"⚠️ {i}" for i in range(5)])
    check("队列空了", mp.pending(), [])
    print("\n[队列最多留 MAX_QUEUE 条（留新的）；坏掉的队列文件按空处理]")
    mp = macpush.MacPush(TMP / "cap", down)
    for i in range(macpush.MAX_QUEUE + 3):
        mp.add({"title": str(i)})
    check("留最新的 MAX_QUEUE 条", (len(mp.pending()), mp.pending()[0]["title"]), (macpush.MAX_QUEUE, "3"))
    (TMP / "bad").mkdir()
    (TMP / "bad" / macpush.QUEUE_FILE).write_text("{not json", encoding="utf-8")
    check("坏文件按空队列", macpush.MacPush(TMP / "bad", down).pending(), [])
    print("\n[audit 11-08 C-09: a corrupt queue file is kept aside and said at WARNING, not read as empty]")
    _bad_dir = TMP / "corrupt"
    _bad_dir.mkdir()
    (_bad_dir / macpush.QUEUE_FILE).write_text("[{not json", encoding="utf-8")
    _h = _LogGrab()
    macpush.log.addHandler(_h)
    _mp = macpush.MacPush(_bad_dir, "http://127.0.0.1:9/")
    macpush.log.removeHandler(_h)
    check("the queue reads as empty", _mp.pending(), [])
    check("one WARNING", [r.levelno for r in _h.records].count(logging.WARNING), 1)
    check("the broken file is kept aside", len(list(_bad_dir.glob("*.corrupt-*"))), 1)
    print("\n[11-13: an alarm left queued is sent after the next phone push, not only with the next alarm]")
    class _Cfg:
        def __init__(self, d, url="http://127.0.0.1:9/"):
            self.state_dir, self.alert_push_url = d, url
    _got = []
    _cfg = _Cfg(TMP / "netok")
    check("for_config hands out one instance per queue", macpush.for_config(_cfg) is macpush.for_config(_Cfg(TMP / "netok")), True)
    check("another queue, another instance", macpush.for_config(_cfg) is macpush.for_config(_Cfg(TMP / "netok2")), False)
    check("nothing queued: no send", macpush.flush_after_network_ok(_cfg), None)
    _shared = macpush.for_config(_cfg)
    _shared._post = lambda row: (_got.append(row.get("title")), ("ok", ""))[1]
    _shared.add({"title": "08:22 queued"})
    join(macpush.flush_after_network_ok(_cfg))
    check("queued row sent after the network came back", _got, ["08:22 queued"])
    check("queue empty after", _shared.pending(), [])
    check("switched off (no URL): nothing", macpush.flush_after_network_ok(_Cfg(TMP / "netoff", "")), None)
    for _m in _macs:
        _m.close()


def _part_every_failure_pushed():
    """Every failure the relay knows about reaches the group as an alarm."""
    TMP = tmpdir()
    _env(TMP, history=False)
    from _fakes import Lines, _stub_win32
    _stub_win32("win32serviceutil", "win32service", "win32event", "win32api", "win32con", "win32file",
                "servicemanager", "win32process", "win32security", "win32ts", "win32profile", "wmi",
                "pythoncom", "win32com", "win32com.client")
    import boot_stages
    from ark_relay.core import texts
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.core.notify import route_of
    from ark_relay.features import errwatch, gameupdate, handle, makeup, okww_overlay, preupdate
    errwatch.system_shutting_down = lambda: False
    AUTOMAS = _automas([("早班", ["09:00"], ["MAA", "MaaEnd", "OK-WW"]), ("晚班", ["21:30"], ["MAA"])])
    D, at = _today()
    handle._ship_evidence = lambda eng, r: ""
    handle._archive_okww_evidence = lambda eng, r: None
    handle._weekly_gates = lambda eng, r: None
    LINES = Lines()
    for name in ("ark.handle", "ark.makeup", "ark.engine"):
        logging.getLogger(name).addHandler(LINES)
        logging.getLogger(name).setLevel(logging.DEBUG)
    print("[OK-WW overrides that did not bind: alert=True from both boot stages]")
    BAD = ["OK-WW 升级后，中继的改动有 1 处和新版对不上：NightmareNestTask.find_nest 这一处先按 OK-WW 新版跑，等我们重抄"]
    GOOD = ["中继给 OK-WW 的改动文件已装到 D:\\ark\\okww"]
    check("the title routes to the group", route_of(texts.patches(1, BAD), alert=True), "group")
    check("the healthy title is log-only as the callers send it (alert=bool(faults) = False)",
          route_of(texts.patches(1, GOOD), alert=False), "log")
    check("alert=True is never swallowed by the 🩹 prefix", route_of(texts.patches(1, GOOD), alert=True), "group")
    # okww_overlay.report_line() wording: a skipped override and a crashed override file are trouble too
    for line in ["OK-WW 有改动没贴上（上游源码和登记的不一致）：x（y）", "中继给 OK-WW 的改动文件自己报错了，改动一条都没生效：boom"]:
        check(f"report_line trouble routes to the group: {line[:12]}", route_of(texts.patches(1, [line]), alert=True), "group")
    CFG = types.SimpleNamespace(automas_dir=None, maaend_dir=Path("maaend"), okww_dir=Path("okww"), state_dir=TMP)
    real = (okww_overlay.install, okww_overlay.write_master_pointer, okww_overlay.report_line, okww_overlay.drift_line,
            preupdate.run_okww, gameupdate.pending, gameupdate.run_deferred)
    okww_overlay.install = lambda okww: ""
    okww_overlay.write_master_pointer = lambda automas_dir: ""
    okww_overlay.report_line = lambda *a, **k: ""
    okww_overlay.drift_line = lambda okww, state_dir: BAD[0]
    preupdate.run_okww = lambda okww, problems=None, **_k: ""
    for label, stage in (("boot: sent as an alarm", lambda notes: boot_stages._stage_patch_okww(CFG, notes, boot_stages.log)),
                         ("pre-update: sent as an alarm",
                          lambda notes: boot_stages._preupdate_okww(CFG, notes, boot_stages.log, []))):
        notes = _Notes()
        stage(notes)
        check(label, [(t, a) for t, _, a in notes.sent], [(texts.patches(1, BAD), True)])
    (okww_overlay.install, okww_overlay.write_master_pointer, okww_overlay.report_line, okww_overlay.drift_line,
     preupdate.run_okww) = real[:5]
    print("\n[the game update after the queue could not confirm: alert=True]")
    e = _engine(AUTOMAS, _Notes())
    e.state.append_ledger(_rec("OK-WW", datetime.now(tz=SERVER_TZ), ok=True))
    gameupdate.pending = lambda state_dir: {"终末地": "今天 MaaEnd 进不了游戏"}
    gameupdate.run_deferred = lambda cfg, now, dispatch: ([], ["终末地：启动器没响应，没能确认有没有新版本"], [])
    e._maybe_deferred_update()
    e._gu_thread.join(10)
    gameupdate.pending, gameupdate.run_deferred = real[5:]
    check("sent as an alarm", [(t, a) for t, _, a in e.notifier.sent], [(texts.unconfirmed("游戏更新", 1), True)])
    check("…the title routes to the group", route_of(texts.unconfirmed("游戏更新", 1), alert=True), "group")
    print("\n[a MAA failure that had fought gets no make-up: the log does not say 「只进日报」, the group hears it]")
    e = _engine(AUTOMAS, _Notes())
    LINES.lines.clear()
    handle._handle(e, _rec("MAA", at(9, 5), raw={"sanity_spent": 120}))
    e._flush_pending()
    makeup.maybe_run(e, at(10, 5))
    check("no make-up", makeup.read_marker(e.cfg.state_dir, D)["MAA"]["result"], makeup.GAVE_UP)
    check("the log line does not say 「只进日报」", any("只进日报" in ln for ln in LINES.lines), False)
    check("…it says the failure goes to the group", any("明日方舟这次不补" in ln and "进群" in ln for ln in LINES.lines))
    e._flush_pending()
    check("the failure reached the group", _alarms(e), [texts.unresolved("明日方舟", "早班")])


def _part_recovered_daily_only():
    """A failure that healed itself (retry, make-up, update restart) is still pushed; the daily report stays clean."""
    TMP = tmpdir()
    _env(TMP, history=False)
    from ark_relay.core import ledger as core, notify, texts
    from ark_relay.core.config import SERVER_TZ, Config
    from ark_relay.features import errwatch, handle, makeup, report
    from _fakes import Refuses, _LogGrab
    AUTOMAS = _automas([("早班", ["09:00"], ["MAA", "MaaEnd", "OK-WW"])])
    D, at = _today()
    UPDATE = "游戏更新成功，即将重启任务"
    NEUTRAL = f"📋 {D[5:]} · 今日日报"
    def build(*recs):
        e = _engine(AUTOMAS, _Notes())
        for r in recs:
            handle._handle(e, r)
        return e
    def restart(script, started):
        """An attempt AUTO-MAS recorded as a restart (collector._TRANSITIONAL)."""
        key = {"MAA": "maa_result", "MaaEnd": "maaend_result", "OK-WW": "general_result"}[script]
        return _rec(script, started, raw={key: UPDATE if script == "OK-WW" else "未捕获到日志"}, transitional=True)
    def body_of(e, title):
        return next((b for t, b, a in e.notifier.sent if a and t == title), "")
    def daily(e):
        return core.format_daily(D, e.state.read_ledger(D))
    handle._ship_evidence = lambda eng, r: ""
    handle._archive_okww_evidence = lambda eng, r: None
    handle._weekly_gates = lambda eng, r: None
    makeup._dispatch = lambda script: (True, "已开跑")
    makeup._kill_game = lambda: None
    LINES = _LogGrab()
    for _name in ("ark.handle", "ark.notify"):
        logging.getLogger(_name).addHandler(LINES)
        logging.getLogger(_name).setLevel(logging.DEBUG)
    def said(*parts):
        return any(all(p in r.getMessage() for p in parts) for r in LINES.records)
    alarms = _alarms
    print("[AUTO-MAS 自己重试过去了：中途失败立即直推企微群，绝不进日报]")
    e = build(_rec("OK-WW", at(9, 10), failed=["日常"]), _rec("OK-WW", at(9, 40), ok=True, raw={"tasks_done": ["日常"]}))
    e._flush_pending()
    check("中途失败重试后通过立即直推群", alarms(e), [texts.self_healed("OK-WW")])
    check("放下了", (dict(e._pending), hasattr(e, "_recovered")), ({}, False))
    check("日志不再写只进日报", said(texts.self_healed("OK-WW"), "只进日报"), False)
    title, body = daily(e)
    check("日报不含失败/重试做成文案", ("重试里做成了" in body, "❌" in body), (False, False))
    check("日报标题中性不误标全绿，也不塞失败词", title, NEUTRAL)
    print("  …没有后来那次成功：照样进群")
    e = build(_rec("OK-WW", at(9, 10), failed=["日常"]))
    e._flush_pending()
    check("最终失败进群", alarms(e), [texts.failed("OK-WW")])
    print("\n[中继补跑走通了：中途失败直推企微群，日报严格省略（细节仅记技术日志）]")
    def makeup_case(second):
        e = build(_rec("MAA", at(9, 5), failed=["开始唤醒"]))
        e._flush_pending()
        makeup.maybe_run(e, at(10, 5))
        handle._handle(e, second)
        e._flush_pending()
        return e
    e = makeup_case(_rec("MAA", at(10, 6), ok=True))
    check("补跑记成走通", makeup.read_marker(e.cfg.state_dir, D)["MAA"]["result"], makeup.OK)
    check("补跑走通立即直推群", alarms(e), [texts.makeup_passed("明日方舟", "早班")])
    check("放下了", dict(e._pending), {})
    check("日志不再写只进日报", said(texts.makeup_passed("明日方舟", "早班"), "只进日报"), False)
    check("日报 makeup_line 为空，细节仅在技术日志",
          (report.makeup_line(e.cfg.state_dir, D), report._makeup_tech_line(e.cfg.state_dir, D)),
          ("", "明日方舟失败后自动补跑，走通了（原来失败于：开始唤醒）"))
    check("日报正文不含补跑失败字样", "补跑里做成了" in daily(e)[1], False)
    print("  …补跑也没成：进群")
    check("没跑成进群", alarms(makeup_case(_rec("MAA", at(10, 6), failed=["开始唤醒"]))), [texts.unresolved("明日方舟", "早班")])
    print("\n[真实失败 + 后续更新重启 + 成功：重启只解释自己，不洗白前面真实失败]")
    e = build(_rec("OK-WW", at(9, 10), failed=["日常"]), restart("OK-WW", at(9, 18)))
    check("前面压着的失败还是它（重启不顶替它）", e._pending[("OK-WW", "wuwa")].started, at(9, 10))
    handle._handle(e, _rec("OK-WW", at(9, 28), ok=True))
    e._flush_pending()
    check("前面有真实失败：后面有重启也直推群，不把真实失败洗白成更新重启", alarms(e), [texts.self_healed("OK-WW")])
    title, body = daily(e)
    check("日报中性不误标全绿且不塞更新重启 ↪️ 过渡行", (title, body.count("↪️ 鸣潮"), "不算失败" in body), (NEUTRAL, 0, False))
    print("  …那一串后面没有成功：照样进群，报的是前面那次失败")
    e = build(_rec("OK-WW", at(9, 10), failed=["日常"]), restart("OK-WW", at(9, 18)))
    e._flush_pending()
    check("最终失败进群", alarms(e), [texts.failed("OK-WW")])
    check("…说的是 09:10 那次的日常", "· 失败于：日常" in body_of(e, texts.failed("OK-WW")))
    print("\n[AUTO-MAS 记成重启的那一次：落地时不发，压着，后面那次定]")
    e = build(restart("OK-WW", at(9, 18)))
    check("落地时什么都没发", e.notifier.sent, [])
    check("压着", list(e._pending), [("OK-WW", "wuwa")])
    check("日志：先压着", said("是中途重启", "先压着"))
    handle._handle(e, _rec("OK-WW", at(9, 28), ok=True))
    e._flush_pending()
    check("后面成功了：什么都没发", e.notifier.sent, [])
    check("日志记为更新/中途重启后重跑成功（INFO）", said("更新/中途重启后重跑成功"))
    check("放下了", dict(e._pending), {})
    title, body = daily(e)
    check("纯更新重启日报全绿且不塞 ↪️ 过渡行", ("全绿 ✅" in title, body.count("↪️ 鸣潮"), "不算失败" in body), (True, 0, False))
    check("日报不含 ↪️ 更新过渡行", ("↪️ 鸣潮" in body, "更新后重跑" in body), (False, False))
    print("  …后面没有再跑：最终失败进群，写着 AUTO-MAS 记的什么")
    e = build(restart("OK-WW", at(9, 18)))
    e._flush_pending()
    check("最终失败进群", alarms(e), [texts.failed("OK-WW")])
    got = body_of(e, texts.failed("OK-WW"))
    check("…写着那次的时间和结果", f"09:18 开始的这一次，AUTO-MAS 记的结果是「{UPDATE}」" in got)
    check("…写着之后没有再跑出记录", "这次之后没有再跑出一次记录" in got)
    check("放下了", dict(e._pending), {})
    print("  …后面那次失败了：报的是后面那次")
    e = build(restart("OK-WW", at(9, 18)), _rec("OK-WW", at(9, 20), failed=["周常乐园"]))
    e._flush_pending()
    check("一条最终失败进群", alarms(e), [texts.failed("OK-WW")])
    got = body_of(e, texts.failed("OK-WW"))
    check("…说的是 09:20 那次（周常乐园），不带重启那句", ("周常乐园" in got, "这次之后没有再跑出一次记录" in got), (True, False))
    print("  …重启那条比后面成功的那条晚落地：已经好了，不压着、不发")
    e = build(_rec("OK-WW", at(9, 28), ok=True), restart("OK-WW", at(9, 18)))
    e._flush_pending()
    check("什么都没发", e.notifier.sent, [])
    check("不压着", dict(e._pending), {})
    check("日志：后面那次已经成功，不报也不进日报", said("是中途重启", "已经成功"))
    check("日报不含 ↪️", "↪️ 鸣潮" in daily(e)[1], False)
    print("  …终末地的空壳记录（未捕获到日志）也一样：落地不发，压着")
    e = build(restart("MaaEnd", at(10, 1)))
    check("落地时什么都没发", e.notifier.sent, [])
    check("压着", list(e._pending), [("MaaEnd", "endfield")])
    print("\n[推送传输：后一次送到了 → 只记 INFO；全没送到 → 照样报]")
    class Resp:
        def __init__(self, data):
            self.data = data
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False
        def read(self):
            return json.dumps(self.data).encode("utf-8")
    def fake_urlopen(script):
        """urlopen that, for each URL in turn, raises (an Exception in `script`) or answers (a dict)."""
        calls = []
        def urlopen(req, timeout=None):
            calls.append(req.full_url if hasattr(req, "full_url") else str(req))
            step = script.pop(0)
            if isinstance(step, Exception):
                raise step
            return Resp(step)
        urlopen.calls = calls
        urllib.request.urlopen = urlopen
        return urlopen
    def watch():
        sd = tmpdir()
        h = errwatch.ErrorKindAlert(Refuses(), state_dir=sd, known={}, retry=(3600.0,), fallback_after=1e9)
        logging.getLogger(errwatch.ARK).addHandler(h)
        LINES.records.clear()
        return h, sd
    def unwatch(h):
        logging.getLogger(errwatch.ARK).removeHandler(h)
        h.close()
    def warnings():
        return [r for r in LINES.records if r.levelno >= logging.WARNING]
    real_urlopen, real_sleep = urllib.request.urlopen, notify.time.sleep
    notify.time.sleep = lambda s: None
    REQ = urllib.request.Request("https://push.example/send", data=b"{}")
    try:
        h, sd = watch()
        fake_urlopen([urllib.error.URLError("handshake timed out"), {"errcode": 0}])
        check("第二次送到了", notify._post(REQ), {"errcode": 0})
        check("失败的那一次是 INFO", [r.levelname for r in LINES.records if "推送传输失败（第 1/3 次）" in r.getMessage()], ["INFO"])
        check("瞬态重试送到记 INFO，不发 WARNING、不排进群队",
              (warnings(), h.pending(), any(r.levelname == "INFO" and "推送传输前 1 次没成，第 2 次送到了" in r.getMessage()
                                            for r in LINES.records)), ([], [], True))
        check("不写进报错表", errwatch.day_faults(sd, datetime.now(tz=SERVER_TZ).strftime("%Y-%m-%d")), [])
        unwatch(h)
        print("  …三次都没送到：_post 抛出去，调用方报 ERROR，errwatch 排进推群的队")
        h, sd = watch()
        fake_urlopen([urllib.error.URLError("down")] * 3)
        check("抛出去了", isinstance(_raised(lambda: notify._post(REQ), urllib.error.URLError), urllib.error.URLError))
        check("_post 自己没写「送到了」", any("送到了" in r.getMessage() for r in LINES.records), False)
        cfg = Config()
        cfg.state_dir = tmpdir()
        cfg.wecom_bot_url = "https://bot.example/send"
        cfg.serverchan_key = ""
        cfg.wecom_corpid = ""
        n = notify.Notifier(cfg)
        fake_urlopen([urllib.error.URLError("down")] * 3)
        check("一条渠道都没送到：返回错误", bool(n.send("❌ OK-WW 失败", "正文", alert=True)), True)
        check("…调用方记录 ERROR", [r.levelname for r in warnings()], ["ERROR"])
        check("…排进了推群的队", len(h.pending()), 1)
        unwatch(h)
        print("  …Server酱 第一个地址没送到、第二个送到了：真实入口异常直推群（不再标自己好了）")
        h, sd = watch()
        sc = notify.ServerChan(type("C", (), {"serverchan_key": "sctp123tabc"})())
        opened = fake_urlopen([urllib.error.URLError("down")] * 3 + [{"code": 0}])
        sc.send_text("📋 日报", "正文")
        check("两个地址都试了", len(opened.calls), 4)
        check("一条直推群的 WARNING", [r.getMessage().startswith("Server酱 前面的地址没送到") for r in warnings()], [True])
        check("排进推群队列", len(h.pending()), 1)
        unwatch(h)
    finally:
        urllib.request.urlopen, notify.time.sleep = real_urlopen, real_sleep


def _part_manual_stop_backfill():
    """Runs the red button cut short before the press was recorded get ⏹ at the next boot."""
    TMP = tmpdir()
    _env(TMP)
    from ark_relay.core import engine as eng_mod, ledger as _core
    from ark_relay.core.config import SERVER_TZ, Config, RunRecord
    from ark_relay.core.ledger import State
    from ark_relay.features import commands, handle, report
    handle._screenshot_to = lambda out, state_dir=None: False   # the real one asks the Windows desktop agent
    _stub_report(report)
    from _fakes import Notes as _N
    class Notes(_N):
        def send_group(self, title, body):
            return []
    def at(d, hh, mm, ss=0):
        return datetime(2026, 9, d, hh, mm, ss, tzinfo=SERVER_TZ)
    def line(rid, script, user, s, f, ok, failed=None):
        return {"run_id": rid, "script": script, "user": user, "started": s.isoformat(),
                "finished": f.isoformat(), "ok": ok, "failed_tasks": failed or [],
                "duration_known": True, "transitional": False, "raw": {"tasks_done": ["日常"]} if ok else {}}
    OKWW = line("OK-WW-05-40-56", "OK-WW", "wuwa", at(30, 9, 38), at(30, 9, 46, 58), True)
    MAAEND = line("MaaEnd-05-46-45", "MaaEnd", "endfield", at(30, 9, 46, 58), at(30, 9, 47, 10), False, ["据点交易"])
    MAA = line("MAA-09-00-00", "MAA", "ark", at(30, 9, 0), at(30, 9, 30), True)
    TORN = '{"run_id": "half'
    W0930 = [{"start": "2026-09-30T09:46:28+08:00", "end": "2026-09-30T09:47:22+08:00"}]
    def build(windows=None):
        cfg = Config()
        cfg.state_dir, cfg.history_dir, cfg.automas_dir = tmpdir(), None, None
        st = State(cfg.state_dir)
        st.ledger_path("2026-09-30").write_text("\n".join([json.dumps(MAA, ensure_ascii=False), json.dumps(
            OKWW, ensure_ascii=False), TORN, json.dumps(MAAEND, ensure_ascii=False)]) + "\n", encoding="utf-8")
        if windows is not None:
            (Path(cfg.state_dir) / commands.ESTOP_WINDOWS_FILE).write_text(json.dumps(windows), encoding="utf-8")
        e = eng_mod.Engine(cfg, source=_NoSource(), state=st, notifier=Notes())
        e._scripts_running = lambda: False
        return e
    def stops(e, day="2026-09-30"):
        return {x["run_id"]: (x.get("raw") or {}).get("manual_stop") for x in e.state.read_ledger(day)}
    def kind_line(body, script):
        return next((ln for ln in body.splitlines() if f" {script}" in ln and ln[:1] in "✅❌⏹↻⚠"), "")
    def compose(e, extra=()):
        return e._compose_daily("2026-09-30", e.state.read_ledger("2026-09-30") + list(extra))
    EVENING = at(30, 21, 25)
    print("[改前的日报：OK-WW 记为 ✅，未标手动停止的失败 MaaEnd 由白名单省略]")
    _, body0 = compose(build(windows=[]))
    check("OK-WW 原来是 ✅", kind_line(body0, "鸣潮")[:1], "✅")
    check("MaaEnd 失败行不进日报", kind_line(body0, "终末地"), "")
    print("\n[窗口文件里有这次按下：两趟补记，窗口外的不动，第二次是空操作]")
    e = build(windows=W0930)
    n = handle.backfill_manual_stops(e, EVENING)
    got = stops(e)
    raw_text = e.state.ledger_path("2026-09-30").read_text(encoding="utf-8")
    for label, val, want in (("补了两趟", n, 2), ("OK-WW 记停一切", got.get("OK-WW-05-40-56"), "09:46 停一切"),
                             ("MaaEnd 记停一切", got.get("MaaEnd-05-46-45"), "09:46 停一切"),
                             ("窗口外的 MAA 不动", got.get("MAA-09-00-00"), None),
                             ("残行原样保留", TORN in raw_text.splitlines(), True),
                             ("行数不变", len(raw_text.splitlines()), 4),
                             ("再跑一次什么都不补", handle.backfill_manual_stops(e, EVENING), 0),
                             ("文件逐字节不变", e.state.ledger_path("2026-09-30").read_text(encoding="utf-8"), raw_text)):
        check(label, val, want)
    print("\n[日报走 _compose_daily（report 命令同一个函数）：两趟都是 ⏹]")
    title, body = compose(e)
    check("OK-WW 那行是 ⏹", kind_line(body, "鸣潮")[:1], "⏹")
    check("MaaEnd 那行是 ⏹", kind_line(body, "终末地")[:1], "⏹")
    check("有被停一切停掉的备注", "被停一切中途停掉，本轮已中止" in body, True)
    check("标题不算失败", "失败" in title, False)
    check("两趟都写「已停，未补」", body.count("已停，未补"), 2)
    print("\n[停掉之后同一脚本又跑过一趟：那趟停的不写「未补」]")
    title, body = compose(e, [line("OK-WW-10-30-00", "OK-WW", "wuwa", at(30, 10, 30), at(30, 10, 50), True)])
    check("只剩 MaaEnd 那条写「已停，未补」", body.count("已停，未补"), 1)
    check("共用判定：有 manual_stop 才算", [_core.manual_stop(x) for x in (
        {"raw": {"manual_stop": "09:46 停一切"}}, {"raw": {}}, {"raw": None}, {})], [True, False, False, False])
    print("\n[no press recorded: nothing is booked]")
    e = build(windows=None)
    check("no window file: nothing booked", handle.backfill_manual_stops(e, EVENING), 0)
    check("and no window file written", (Path(e.cfg.state_dir) / commands.ESTOP_WINDOWS_FILE).exists(), False)
    print("\n[another press on record: the file is left as it is]")
    e = build(windows=[{"start": "2026-09-30T20:00:00+08:00", "end": "2026-09-30T20:01:00+08:00"}])
    handle.backfill_manual_stops(e, EVENING)
    w = json.loads((Path(e.cfg.state_dir) / commands.ESTOP_WINDOWS_FILE).read_text(encoding="utf-8"))
    check("only that press", [x.get("start")[11:16] for x in w], ["20:00"])
    print("\n[过了午夜（北京时间）：昨天的账本照样补]")
    check("10-01 00:30 开机也补了两趟",
          handle.backfill_manual_stops(build(windows=W0930), datetime(2026, 10, 1, 0, 30, tzinfo=SERVER_TZ)), 2)
    print("\n[压着的告警：被停掉的两趟相关的清掉，别的不动]")
    def rec_of(d, **over):
        x = dict(d, **over)
        return RunRecord(run_id=x["run_id"], script=x["script"], user=x["user"],
                         started=datetime.fromisoformat(x["started"]), finished=datetime.fromisoformat(x["finished"]),
                         ok=x["ok"], failed_tasks=x["failed_tasks"], raw=dict(x["raw"]))
    e = build(windows=W0930)
    e._pending[("MaaEnd", "endfield")] = rec_of(MAAEND)          # the stopped run, held for the final alarm
    e._pending[("MAA", "ark")] = rec_of(MAA, run_id="MAA-08-00-00", ok=False, failed_tasks=["x"], raw={})  # unrelated
    e._persist_pending()
    handle.backfill_manual_stops(e, EVENING)
    check("MaaEnd 不再等着重试", ("MaaEnd", "endfield") in e._pending, False)
    check("MAA 的照旧压着", list(e._pending), [("MAA", "ark")])
    check("被停掉的 MaaEnd 失败进群", sorted(t for t, _ in e.notifier.sent), ["❌ MaaEnd 失败"])
    check("说明后面那趟是停一切停掉的", all("停一切停掉" in b for _, b in e.notifier.sent), True)
    check("磁盘上也清掉了（重启读回一致）", len(State(e.cfg.state_dir).load_pending().get("pending") or []), 1)
    print("\n[被停掉那趟之后的新失败：不清]")
    e = build(windows=W0930)
    e._pending[("MaaEnd", "endfield")] = rec_of(MAAEND, run_id="MaaEnd-10-30-00", started=at(30, 10, 30).isoformat(),
                                                finished=at(30, 10, 50).isoformat())
    handle.backfill_manual_stops(e, EVENING)
    check("10:30 的失败还压着", ("MaaEnd", "endfield") in e._pending, True)
    print("\n[开机阶段：出错不抛、写一行日志]")
    sys.modules.setdefault("win32event", types.ModuleType("win32event"))
    import boot_stages
    class Log:
        def __init__(self):
            self.lines = []
        def info(self, *a, **k):
            self.lines.append(a)
        def exception(self, *a, **k):
            self.lines.append(("EXC",) + a)
    lg = Log()
    e = build(windows=W0930)
    real = handle.backfill_manual_stops
    handle.backfill_manual_stops = lambda eng, now=None: real(eng, now or EVENING)
    try:
        boot_stages._stage_backfill_manual_stops(e, lg)
    finally:
        handle.backfill_manual_stops = real
    check("阶段跑完两趟有停一切", sorted(v for v in stops(e).values() if v), ["09:46 停一切", "09:46 停一切"])
    handle.backfill_manual_stops = lambda *a, **k: 1 / 0
    try:
        boot_stages._stage_backfill_manual_stops(e, lg)
        check("出错不抛", True, True)
        check("记了异常", any(x and x[0] == "EXC" for x in lg.lines), True)
    finally:
        handle.backfill_manual_stops = real


def _part_manual_stop_not_selfheal():
    """A run the red button (停一切) cut short is a manual stop, not the retry that healed the day."""
    TMP = tmpdir()
    AUTOMAS = TMP / "AUTO-MAS"
    write_mas_yaml(AUTOMAS, scripts=[], queues=[])
    (TMP / "history").mkdir()
    _env(TMP, ARK_AUTOMAS_DIR=str(AUTOMAS))
    from ark_relay.core import engine as eng_mod, ledger as core
    from ark_relay.core.config import SERVER_TZ, Config, RunRecord
    from ark_relay.core.ledger import State
    from ark_relay.features import commands, handle, report as scoreboard
    handle._screenshot_to = lambda out, state_dir=None: False   # the real one asks the Windows desktop agent
    from _fakes import Notes6 as Notes
    def at(hh, mm, ss=0):
        return datetime(2026, 9, 30, hh, mm, ss, tzinfo=SERVER_TZ)
    def rec(run_id, started, finished, script="OK-WW", user="wuwa", ok=False):
        return RunRecord(run_id=run_id, script=script, user=user, started=started, finished=finished,
                         ok=ok, failed_tasks=[] if ok else ["任务执行：卡在对话框"],
                         raw={"tasks_done": ["日常"]} if ok else {})
    def build(morning=False, press=None):
        cfg = Config()
        cfg.state_dir = tmpdir()
        e = eng_mod.Engine(cfg, source=_NoSource(), state=State(cfg.state_dir), notifier=Notes())
        e._scripts_running = lambda: False
        e._verify_outcome = lambda r: None
        if morning:     # the two genuine failures of 09-30, booked and held the way _hold_for_retry leaves them
            for rid, s, f in (("2026-09-30/wuwa/09-19-00", at(9, 12), at(9, 19)),
                              ("2026-09-30/wuwa/09-30-00", at(9, 21), at(9, 30))):
                r = rec(rid, s, f)
                e.state.append_ledger(r)
                e._pending[("OK-WW", "wuwa")] = r
            e._persist_pending()
        if press:
            (Path(e.cfg.state_dir) / commands.ESTOP_WINDOWS_FILE).write_text(json.dumps(
                [{"start": press[0].isoformat(timespec="seconds"), "end": press[1].isoformat(timespec="seconds")}]),
                encoding="utf-8")
        return e
    def titles(e):
        return [t for t, _ in e.notifier.sent]
    def says_stopped(e):
        return all("停一切停掉" in b for _, b in e.notifier.sent)
    gates = []
    handle._weekly_gates = lambda eng, r: gates.append(r.run_id)
    print("[09-30 原样：两次失败在等，第三趟被停一切停掉、AUTO-MAS 记成功]")
    e = build(morning=True, press=(at(9, 46, 40), at(9, 47, 30)))
    stopped = rec("2026-09-30/wuwa/09-47-05", at(9, 38), at(9, 47, 5), ok=True)
    e._handle(stopped)
    ledger = e.state.read_ledger("2026-09-30")
    row = [x for x in ledger if x["run_id"] == stopped.run_id]
    for label, got, want in (("引擎无 _recovered 旁路", hasattr(e, "_recovered"), False),
                             ("前面的失败不再等着重试", dict(e._pending), {}),
                             ("重启读回来也是空的",
                              dict(State(e.cfg.state_dir).load_pending() or {}).get("pending") or [], []),
                             ("没走成功那条路（周常门没碰）", gates, []),
                             ("停一切之前那次失败进群一条", titles(e), ["❌ OK-WW 失败"]),
                             ("说明后面那趟是停一切停掉的", says_stopped(e), True),
                             ("账本记了这一趟", len(row), 1),
                             ("账本那行记着是停一切停掉的", (row[0]["raw"] or {}).get("manual_stop"), "09:46 停一切"),
                             ("前两次失败还在账本里", sum(1 for x in ledger if not x["ok"]), 2)):
        check(label, got, want)
    print("\n[被停掉的那趟 AUTO-MAS 记成失败：也不当新失败压着等推]")
    e = build(press=(at(9, 46, 40), at(9, 47, 30)))
    e._handle(rec("2026-09-30/endfield/09-47-10", at(9, 47, 0), at(9, 47, 12), script="MaaEnd", user="endfield"))
    check("没进待推", dict(e._pending), {})
    check("AUTO-MAS 记的失败照报一条（2026-10-06）", titles(e), ["❌ MaaEnd 失败"])
    check("说明是停一切停掉的", says_stopped(e), True)
    print("\n[回归：窗口外的成功照旧算重试后通过，立即直推群排查]")
    gates.clear()
    e = build(morning=True, press=(at(8, 0), at(8, 1)))
    ok_later = rec("2026-09-30/wuwa/09-47-05", at(9, 38), at(9, 47, 5), ok=True)
    e._handle(ok_later)
    check("清空待推并直推群说明中途失败重试通过", (dict(e._pending), titles(e)), ({}, ["⚠️ OK-WW 中途失败过，重试后成功"]))
    check("走了成功那条路", gates, [ok_later.run_id])
    row = [x for x in e.state.read_ledger("2026-09-30") if x["run_id"] == ok_later.run_id]
    check("账本那行没有手动停止记号", (row[0]["raw"] or {}).get("manual_stop"), None)
    print("\n[没有按过红按钮（没有文件）：照旧]")
    e = build(morning=True)
    e._handle(rec("2026-09-30/wuwa/09-47-05", at(9, 38), at(9, 47, 5), ok=True))
    check("清空待推并直推群", (dict(e._pending), titles(e)), ({}, ["⚠️ OK-WW 中途失败过，重试后成功"]))
    print("\n[日报：停掉的那趟是 ⏹ 不是 ✅，失败行不进日报]")
    def entry(rid, s, f, ok, raw=None, failed=None):
        return {"run_id": rid, "script": "OK-WW", "user": "wuwa", "started": s.isoformat(), "finished": f.isoformat(),
                "ok": ok, "failed_tasks": failed or [], "duration_known": True, "transitional": False, "raw": raw or {}}
    fail1 = entry("r1", at(9, 12), at(9, 19), False, failed=["日常"])
    fail2 = entry("r2", at(9, 21), at(9, 30), False, failed=["日常"])
    manual = entry("r3", at(9, 38), at(9, 47, 5), True, raw={"manual_stop": "09:46 停一切", "tasks_done": ["日常"]})
    entries = [fail1, fail2, manual]
    check("episode_kinds 把它记成 manual", core.episode_kinds(entries).get("r3"), "manual")
    check("retried_notes 不把它当后来做成了", core.retried_notes(entries), {})
    title, body = core.format_daily("2026-09-30", entries)
    row3 = [ln for ln in body.splitlines() if "09:38" in ln]
    check("那一行的图标是 ⏹", bool(row3) and row3[0].startswith("⏹"), True)
    check("那一行不是 ✅", bool(row3) and row3[0].startswith("✅"), False)
    check("有备注说明被停一切停掉", "被停一切中途停掉，本轮已中止" in body, True)
    check("标题不含「重试后成功」", "重试后成功" in title, False)
    check("前两次失败不进日报，且标题中性不误标全绿", (title, "❌" in body, "没跑成" in body), ("📋 09-30 · 今日日报", False, False))
    title, body = core.format_daily("2026-09-30", [manual])
    check("只有停掉的那趟：标题说有一趟被手动停止", title.endswith("其余全绿 ✅（有一趟被手动停止）"), True)
    ok_run = entry("r4", at(10, 0), at(10, 20), True, raw={"tasks_done": ["日常"]})
    title, _ = core.format_daily("2026-09-30", [fail1, ok_run, dict(manual, run_id="r5", started=at(11, 0).isoformat())])
    check("存在真失败的一天不误标全绿", title, "📋 09-30 · 今日日报")
    print("\n[记分牌不算停掉的那趟]")
    calls = []
    real_record = scoreboard.record
    scoreboard.record = lambda *a, **k: calls.append(a)
    st = State(tmpdir())
    st.append_ledger(rec("x/1", at(9, 38), at(9, 47), ok=True))
    m = rec("x/2", at(9, 38), at(9, 47), ok=True)
    m.raw["manual_stop"] = "09:46 停一切"
    st.append_ledger(m)
    check("只记了正常那趟", len(calls), 1)
    scoreboard.record = real_record


def _part_notify_routing_main():
    """日常消息只发一个渠道，报警才全发。"""
    TMP = tmpdir()
    os.environ.update(ARK_STATE_DIR=str(TMP), ARK_HISTORY_DIR=str(TMP), SERVERCHAN_KEY="", WECOM_CORPID="")
    from ark_relay.core import notify as _notify_mod, texts as _texts
    from ark_relay.core.config import Config
    from ark_relay.core.notify import Notifier, route_of
    class Fake:
        """A channel that records the title line it was given and can be made to fail."""
        def __init__(self, log, name, broken=False):
            self.log, self.name, self.broken, self.enabled = log, name, broken, True
        def send_text(self, *a):
            self.log.append((self.name, a[0].split("\n")[0]))      # 企业微信 gets "标题\n\n正文" in one string
            if self.broken:
                raise RuntimeError(f"{self.name} 挂了")
    def build(broken=(), announcing=False):
        log = []
        n = Notifier(Config())
        for attr, ch in (("serverchan", "Server酱"), ("wecom_bot", "企业微信机器人"), ("wecom", "企业微信")):
            setattr(n, attr, Fake(log, ch, ch in broken))
        if announcing:
            n._announcing = True
        return n, log
    print("[三个通道各司其职：真报警进群，日报和其余走 Server酱，私聊永远不自动发]")
    for what, args, kw, want in (("日报", ("📋 日报", "正文"), {"daily": True}, "Server酱"),
                                 ("报警", ("⚠️ 出错了", "正文"), {"alert": True}, "企业微信机器人"),
                                 ("其余通知", ("🆕 游戏更新", "正文"), {}, "Server酱")):
        n, log = build()
        check(f"{what}发出去了", n.send(*args, **kw), [])
        check(f"{what}只走 {want}", [c for c, _ in log], [want])
    print("\n[一个通道挂了：日报回退到群机器人、报警回退到 Server酱，绝不落到私聊]")
    n, log = build(broken=("Server酱",), announcing=True)
    check("日报仍算送达", n.send("📋 日报", "正文", daily=True), [])
    check("先试 Server酱，回退到群机器人", [c for c, t in log if t == "📋 日报"], ["Server酱", "企业微信机器人"])
    n, log = build(broken=("企业微信机器人",), announcing=True)
    check("仍算送达", n.send("⚠️ 出错了", "正文", alert=True), [])
    check("试了群机器人，回退到 Server酱", [c for c, t in log if t == "⚠️ 出错了"], ["企业微信机器人", "Server酱"])
    check("企业微信私聊没被惊动", any(c == "企业微信" for c, _ in log), False)
    print("\n[这条报警到底进没进群（errwatch 据此决定那行日志要不要再推）]")
    n, log = build()
    n.send("⚠️ 出错了", "正文", alert=True)
    check("群机器人收了：进了群", n.went_to_group(), True)
    n, log = build(broken=("企业微信机器人",), announcing=True)
    n.send("⚠️ 出错了", "正文", alert=True)
    check("群机器人没收、Server酱 收了：没进群", n.went_to_group(), False)
    n, log = build()
    n.send("🆕 游戏更新", "正文")
    check("普通通知：没进群", n.went_to_group(), False)
    check("只发群机器人的：进了群", (n.send_group("⚠️ 出错了", "正文"), n.went_to_group()), ([], True))
    print("\n[Server酱 挂了：普通通知不往群里塞，也不进私聊，返回没送到]")
    n, log = build(broken=("Server酱",), announcing=True)
    check("返回失败", bool(n.send("🆕 游戏更新", "正文")), True)
    check("只试了 Server酱", sorted({c for c, _ in log}), ["Server酱"])
    print("\n[日报或手机页已经有的不再推：只记日志，算送达]")
    for t in ("🔄 中继已更新（3 个文件）", "🗓️ 周常", "⏭️ 跳过模式", "🛑 已停一切", "📱 配置已修改",
              "🗂️ 证据包已送出机器", "✅ 自动采集：补跑后全部走完",
              "🩹 OK-WW 补丁（18 条）", "🥚 开始刷声骸", "✅ 无音区结算截图：不发了"):
        check(f"只记日志：{t}", route_of(t, alert=t.startswith("⚠️")), "log")
    # alert=True is checked first: a real alarm with a log-only prefix still reaches the group.
    check("补丁全贴上、不带 alert：只记日志", route_of("🩹 OK-WW 补丁（18 条）"), "log")
    for t in ("✅ 自动采集：补跑后全部走完", "🩹 OK-WW 补丁（18 条）", "🔄 中继已更新（3 个文件）"):
        check(f"带 alert=True 的绝不被前缀吞掉：{t}", route_of(t, alert=True), "group")
    n, log = build()
    check("只记日志的返回空（调用方不再重推）", n.send("🔄 中继已更新", "正文"), [])
    check("一个通道都没碰", log, [])
    print("\n[还会推的：报警进群，其余进 Server酱]")
    for t in ("❌ OK-WW 失败", "⚠️ 这一轮没干完", "早班 没有运行", "🔌 AUTO-MAS 启动不起来", "⚠️ 中继自更新没成功",
              "🛑 没能停干净", "⚠️ 终末地 MaaEnd 卡住，已结束它让 AUTO-MAS 接着走", "⚠️ 终末地 MaaEnd 卡死，没能结束",
              "⏱️ 鸣潮（OK-WW）跑超时，AUTO-MAS 正在重试", "⏰ 早班超时还没跑完", "❌ 明日方舟早班没跑成", "⚠️ 终末地晚班没干完",
              "⚠️ 自动采集：补跑仍有路线没走通", "🚩 自动采集：有路线连续两天补跑失败，是复发性问题",
              "⚠️ 森空岛给了不止一个终末地角色，没有读", "🩺 中继自己报错了（3 条）", "⚠️ 明日方舟理智不够，这一趟没打",
              "⏸ MaaEnd 进不了游戏，稍后补跑", "📱 配置没改成", "🧹 终末地配置清掉了死条目", "⚠️ 终末地配置里的死条目没能清",
              "⚠️ 预更新没能确认（1 项）", "⚠️ 游戏更新没能确认（2 项）", "⚠️ OK-WW 补丁有 1 条没贴上（共 18 条）",
              "🔌 推送通道故障：企业微信机器人"):
        check(f"进群：{t}", route_of(t, alert=True), "group")
    for t in ("🆕 预更新", "🆕 游戏更新", "🔁 更新后重跑", "🥚 刷声骸收工", "⏸ MaaEnd 进不了游戏，稍后补跑", "🌙 关机被取消",
              "📱 配置没改成", "✗ set_stage: 找不到", "🔓 终末地日常已开回", "🗓️ 新的一周", "⚠️ OK-WW 补丁有 1 条没贴上（共 18 条）",
              "🔌 推送通道故障：企业微信", "💳 月卡快到期"):
        check(f"Server酱：{t}", route_of(t), "info")
    check("预更新没能确认：带 alert 就进群，不再降到 Server酱", route_of("⚠️ 预更新没能确认（1 项）", alert=True), "group")
    check("日报走 Server酱", route_of("📋 09-14 · 全绿 ✅", daily=True), "daily")
    print("\n[docs/NOTIFICATIONS.md 的表和代码一致]")
    _doc = (Path(__file__).resolve().parents[2] / "docs" / "NOTIFICATIONS.md").read_text(encoding="utf-8")
    _rows = re.findall(r"^\| (.+?) \| (group|daily|info|log) \| ", _doc, flags=re.M)
    check("表里至少 25 行", len(_rows) >= 25, True)
    _probe = {"📋 日报 / 🔎 临时查看 / （补发）": ("📋 09-14 · 全绿", True, False),
              "❌ <script> 失败": ("❌ OK-WW 失败", False, True),
              "<队列> 没有运行 / 机器没开机": ("早班 没有运行", False, True),
              "⏸ <script> 进不了游戏，稍后补跑": ("⏸ MaaEnd 进不了游戏，稍后补跑", False, True),
              "📱 配置没改成 / ✗ …": ("✗ set_stage: 没有这个字段", False, True),
              "⏭️ 跳过模式 / 🛑 已停一切 / 📱 配置已修改 / ✅ …": ("✅ 刷取关卡：TO-5 → 1-7", False, False),
              "🩹 OK-WW 补丁（N 条）": ("🩹 OK-WW 补丁（18 条）", False, False),
              "⚠️ OK-WW 补丁有 N 条没贴上": ("⚠️ OK-WW 补丁有 1 条没贴上（共 18 条）", False, True),
              "⚠️ 预更新没能确认 / ⚠️ 游戏更新没能确认": ("⚠️ 预更新没能确认（1 项）", False, True)}
    for cell, want in _rows:
        title, daily, alert = _probe.get(cell) or (cell.split(" / ")[0], False, want == "group")
        check(f"表：{cell} → {want}", route_of(title, alert=alert, daily=daily), want)
    print("\n[自己好了的：一条都不发，日报里有（用户 2026-10-06 05:07）]")
    _sec = _doc.split("### Recovered by itself", 1)
    check("文档有「Recovered by itself」那张表", len(_sec), 2)
    _rec_rows = re.findall(r"^\| ([^|]+?) \| [^|]+ \| [^|]+ \|$", _sec[1].split("\n### ", 1)[0], flags=re.M) if len(_sec) == 2 else []
    _rec_rows = [c for c in _rec_rows if not c.startswith(("Title", "---"))]
    NOT_SENT = {"⚠️ <script> 中途失败过，重试后成功": "self_healed",
                "⚠️ <script> 更新时失败过，重跑后成功": "healed_after_update",
                "⚠️ <游戏><班>失败过，补跑后走通了": "makeup_passed",
                "⚠️ 终末地装新版重启了这一趟（前面那趟已做完）": "MAAEND_UPDATE_AFTER_DONE",
                "🔁 自动采集：只补跑失败的路线": "COLLECT_RETRY_START"}
    for cell in NOT_SENT:
        check(f"表里有：{cell}", cell in _rec_rows, True)
        check(f"主表里没有它（它不再有路由）：{cell}", any(c == cell for c, _ in _rows), False)
    check("中途重启那一行在（压着，后面那次定）", any(c.startswith("(an attempt AUTO-MAS recorded as a restart") for c in _rec_rows), True)
    check("推送重试那一行在", any("推送传输失败" in c for c in _rec_rows), True)
    _src = "\n".join(f.read_text(encoding="utf-8") for f in sorted(
        p for p in (Path(__file__).resolve().parents[1] / "ark_relay").rglob("*.py") if not {"okww_files"} & set(p.parts)))
    for cell, name in NOT_SENT.items():
        sent = re.findall(r"(?:\.send|\.send_group|_push_now|unresolved\.send)\((?:[^()]|\([^()]*\))*?texts\." + name + r"\b", _src)
        check(f"没有哪个 send 发它：texts.{name}", sent, [])
    check("只补跑失败的路线：不再被 route_of 硬塞进群", route_of(_texts.COLLECT_RETRY_START), "info")
    print("\n[通道坏了：每一次被拒都报，不是每种故障报一次（2026-10-06）]")
    n, log = build(broken=("企业微信机器人",))
    check("第一条报警送到了（Server酱）", n.send("⚠️ 出错了", "正文", alert=True), [])
    check("第二条报警送到了（Server酱）", n.send("⚠️ 又出错了", "正文", alert=True), [])
    check("两次被拒，两条通道故障", len([t for c, t in log if t.startswith("🔌") and c == "Server酱"]), 2)
    check("故障通知只走还活着的渠道，不再重打刚失败的群机器人", [c for c, t in log if t.startswith("🔌")], ["Server酱", "Server酱"])
    n_sc, log_sc = build(broken=("Server酱",))
    check("Server酱挂了日报回退群机器人", n_sc.send("📋 日报", "正文", daily=True), [])
    check("故障通知走群机器人且不再死磕刚失败的 Server酱", [c for c, t in log_sc if t.startswith("🔌")], ["企业微信机器人"])
    n_other, log_other = build()
    n_other._announce_outage({"企业微信": "60020"}, ["Server酱"])
    check("非群组通道故障仍按群组顺序先发群机器人并一次即停", [c for c, t in log_other if t.startswith("🔌")], ["企业微信机器人"])
    print("\n[每条送到的推送记一行：走哪一路、哪个渠道收下（审查 10-13 s5 #4）]")
    from _fakes import Grab2
    _g = Grab2()
    _nlog = _notify_mod.log
    _nlog.addHandler(_g)
    _lvl = _nlog.level
    _nlog.setLevel(logging.INFO)
    try:
        n, log = build(broken=("Server酱",), announcing=True)
        n.send("📋 日报", "正文", daily=True)
        n, log = build()
        n.send("⚠️ 出错了", "正文", alert=True)
        n.send("🆕 游戏更新", "正文")
        n.send_group("🎴 明天开新卡池：鸣潮", "正文")
    finally:
        _nlog.removeHandler(_g)
        _nlog.setLevel(_lvl)
    _info = [m for lv, m in _g.recs if lv == logging.INFO and "送到" in m]
    for label, words in (("日报回退到群机器人：这一行写了 daily 路和群机器人", ("daily", "企业微信机器人", "📋 日报")),
                         ("报警：group 路、群机器人", ("group", "企业微信机器人", "⚠️ 出错了")),
                         ("其余通知：info 路、Server酱", ("info", "Server酱", "🆕 游戏更新")),
                         ("只发群的：group 路、群机器人", ("group", "企业微信机器人", "🎴"))):
        check(label, any(all(w in m for w in words) for m in _info), True)
    check("一条送到的推送只记一行", len(_info), 4)
    print("\n[一个线程正在报通道故障时，另一个线程的被拒照样报（审查 10-13 s5 #5）]")
    n, log = build(broken=("企业微信机器人",))
    inside, release = threading.Event(), threading.Event()
    _sc_send = n.serverchan.send_text
    def _slow(title, body=""):
        if title.startswith("🔌") and not inside.is_set():
            inside.set()                     # thread A is now inside its announcement
            release.wait(5)
        return _sc_send(title, body)
    n.serverchan.send_text = _slow
    ta = threading.Thread(target=lambda: n.send("⚠️ 甲线程的报警", "正文", alert=True))
    ta.start()
    check("甲线程进了通道故障通知", inside.wait(5), True)
    n.send("⚠️ 乙线程的报警", "正文", alert=True)
    release.set()
    ta.join(5)
    check("两条报警各报了一次通道故障（Server酱 收到两条 🔌）", len([t for c, t in log if c == "Server酱" and t.startswith("🔌")]), 2)
    print("\n[默认就是日常，不是报警]")
    n, log = build()
    n.send("🆕 预更新", "")
    check("预更新只走一处", [c for c, _ in log], ["Server酱"])


def _part_notify_channels():
    """推送通道自己那一层：一个挂了不能拖垮其余，失败原因必须回到调用方手里。"""
    import urllib.parse
    TMP = tmpdir()
    os.environ.update(ARK_STATE_DIR=str(TMP), ARK_HISTORY_DIR=str(TMP), SERVERCHAN_KEY="", WECOM_CORPID="",
                      WECOM_BOT_URL="")
    from ark_relay.core import notify
    from ark_relay.core.config import Config
    from ark_relay.core.notify import Notifier, ServerChan, WeCom, WeComBot, _image_bytes_for_wecom
    from _fakes import _Resp2
    # Fake HTTP for this process only. An unrouted URL is a hard failure: a test that
    # quietly reaches the real sctapi.ftqq.com is worse than no test.
    ROUTES: list = []       # [(url fragment, handler)]
    CALLS: list = []        # [(url, decoded request body)]
    def reset(*routes):
        ROUTES[:] = routes
        CALLS.clear()
    def once(*results):
        """A handler that hands back one result per call, then repeats the last."""
        box = list(results)
        return lambda _req: box.pop(0) if len(box) > 1 else box[0]
    def fake_urlopen(req, timeout=None):
        url = req if isinstance(req, str) else req.full_url
        CALLS.append((url, req.data.decode("utf-8", "replace") if not isinstance(req, str) and req.data else ""))
        for frag, handler in ROUTES:
            if frag in url:
                out = handler(req)
                if isinstance(out, BaseException):
                    raise out
                return _Resp2((json.dumps(out) if isinstance(out, dict) else out).encode("utf-8"))
        raise AssertionError(f"没挂假响应的 URL，测试差点真的联网: {url}")
    urllib.request.urlopen = fake_urlopen
    class _Clock:
        """Stand-in for `time` inside notify: records the backoff sleeps instead of waiting."""
        def __init__(self):
            self.slept: list = []
            self.now = 1_000_000.0
        def time(self):
            return self.now
        def sleep(self, seconds):
            self.slept.append(seconds)
    CLOCK = _Clock()
    notify.time = CLOCK
    def posted(fragment):
        return [b for u, b in CALLS if fragment in u]
    def urls(fragment=""):
        return [u for u, _ in CALLS if fragment in u]
    OK = {"errcode": 0, "errmsg": "ok"}
    TOKEN = {"errcode": 0, "access_token": "tok-1", "expires_in": 7200}
    TLS = urllib.error.URLError("TLS handshake timed out")
    H403 = urllib.error.HTTPError("https://x/", 403, "Forbidden", {}, None)
    print("[传输失败要重试：告警是一次性的，没人补发]")
    reset(("fake.test", once(TLS, TLS, OK)))
    CLOCK.slept.clear()
    check("第三次通了就算成功", notify._post_json("https://fake.test/send", {}), OK)
    check("一共试了 3 次", len(CALLS), 3)
    check("退避了 2 次", len(CLOCK.slept), 2)
    check("每次都在 [0, 上限] 里随机（full jitter）",
          all(0 <= w <= hi for w, hi in zip(CLOCK.slept, (1.5, 3.0), strict=True)), True)
    class _Edge:
        """Stand-in for notify._rng that always draws one end of the interval."""
        def __init__(self, top):
            self.top = top
        def uniform(self, lo, hi):
            return hi if self.top else lo
    print("\n[退避上限按指数翻倍、封顶；随机从 0 起，几台一起失败也不会一起重试]")
    real_rng = notify._rng
    notify._rng = _Edge(True)
    reset(("fake.test", once(TLS, TLS, OK)))
    CLOCK.slept.clear()
    notify._post_json("https://fake.test/send", {})
    check("上限依次 1.5、3.0 秒（指数）", CLOCK.slept, [1.5, 3.0])
    check("上限封顶", notify._backoff(20), notify._BACKOFF_CAP)
    notify._rng = _Edge(False)
    check("下限是 0", notify._backoff(1), 0.0)
    notify._rng = real_rng
    check("真随机：50 次不全一样", len({round(notify._backoff(1), 6) for _ in range(50)}) > 1, True)
    print("\n[errcode -1「系统繁忙」：文档说稍候重试、不超过 3 次]")
    reset(("fake.test", once({"errcode": -1, "errmsg": "system busy"}, OK)))
    CLOCK.slept.clear()
    check("第二次通了", notify._post_json("https://fake.test/send", {}), OK)
    check("试了 2 次", len(CALLS), 2)
    reset(("fake.test", once({"errcode": -1, "errmsg": "system busy"})))
    got = notify._post_json("https://fake.test/send", {})
    check("三次都忙：把 -1 原样交回调用方", (got.get("errcode"), len(CALLS)), (-1, 3))
    print("\n[三次都失败：把传输失败的原因抛给调用方，不许悄悄返回空]")
    reset(("fake.test", once(TLS)))
    err = _raised(lambda: notify._post_json("https://fake.test/send", {}))
    check("抛的是传输失败本身", "TLS handshake timed out" in str(err), True)
    check("试满 3 次才放弃", len(CALLS), 3)
    print("\n[HTTP 状态码是服务器的回答，不是传输失败：立刻抛，不许干等退避]")
    reset(("fake.test", once(H403)))
    CLOCK.slept.clear()
    err = _raised(lambda: notify._post_form("https://fake.test/send", {"a": "b"}), urllib.error.HTTPError)
    check("原样把状态码抛出去", getattr(err, "code", None), 403)
    check("只试了 1 次", len(CALLS), 1)
    check("一秒都没等", CLOCK.slept, [])
    print("\n[Server酱：sctp 是三代，多一个 uid 端点；SCT 是 Turbo，只有一个]")
    check("SCT 只有一个端点", ServerChan(types.SimpleNamespace(serverchan_key="SCTabc"))._endpoints(),
          ["https://sctapi.ftqq.com/SCTabc.send"])
    sctp = ServerChan(types.SimpleNamespace(serverchan_key="sctp123t456"))
    check("sctp 两个端点，sctapi 在前", [u.split("/")[2] for u in sctp._endpoints()], ["sctapi.ftqq.com", "123.push.ft07.com"])
    print("\n[第一个端点挂了就换第二个，一样算送达]")
    reset(("sctapi.ftqq.com", once(H403)), ("push.ft07.com", once({"code": 0})))
    sctp.send_text("⚠️ OK-WW 失败", "正文")
    check("两个端点都试过", len(CALLS), 2)
    print("\n[两个都失败：抛出来的原因里两个主机、两条理由都在]")
    reset(("sctapi.ftqq.com", once(H403)), ("push.ft07.com", once({"code": 40001, "message": "bad pushkey"})))
    msg = str(_raised(lambda: sctp.send_text("⚠️ 失败", "正文"), RuntimeError))
    for label, word in (("第一个主机在里面", "sctapi.ftqq.com"), ("第二个主机也在", "123.push.ft07.com"),
                        ("403 这条理由没被吞", "403"), ("40001 这条理由也没被吞", "40001")):
        check(label, word in msg, True)
    print("\n[code 非 0 不许当成功：0 只代表 API 收下了，本来就不保证送达]")
    reset(("sctapi.ftqq.com", once({"code": 40001, "message": "bad pushkey"})))
    sct = ServerChan(types.SimpleNamespace(serverchan_key="SCTabc"))
    check("原因里带着返回码", "40001" in str(_raised(lambda: sct.send_text("标题", "正文"), RuntimeError)), True)
    print("\n[没有 code / errno 的回答也不算成功（不认识的回答不许洗成送到了）]")
    reset(("sctapi.ftqq.com", once({"message": "something else"})))
    err = _raised(lambda: sct.send_text("标题", "正文"), RuntimeError)
    check("原因里带着原回答", "something else" in str(err), True)
    check("原因里没有 key", err is not None and "SCTabc" in str(err), False)
    print("\n[正文换行要加倍：Server酱 按 Markdown 渲染，单换行会被吃掉，日报糊成一坨]")
    reset(("sctapi.ftqq.com", once({"code": 0})))
    sct.send_text("标" * 200, "第一行\n第二行")
    form = urllib.parse.parse_qs(posted("sctapi.ftqq.com")[0])
    check("换行变成空行", form["desp"][0], "第一行\n\n第二行")
    check("标题截到 100 字", len(form["title"][0]), 100)
    print("\n[短消息原样一条，不加「（1/1）」这种噪声]")
    check("原样返回", WeCom._split("今天全绿"), ["今天全绿"])
    # The real cap of a WeCom text message; `_LIMIT` is below it to leave room for the
    # 「（1/3）」 number added after packing, so the finished parts are what is checked.
    API_CAP = 2048
    def widest(parts):
        return max(len(p.encode("utf-8")) for p in parts)
    print("\n[中文长日报：按 utf-8 **字节**算上限（按字数算，中文会整段漏过去）]")
    long_zh = "\n".join(f"第 {i} 行：明日方舟今天刷了理智，掉落记在账上" for i in range(40))
    check("字数没到 1800，字节数超过 2048", (len(long_zh) <= WeCom._LIMIT, len(long_zh.encode("utf-8")) > API_CAP), (True, True))
    parts = WeCom._split(long_zh)
    check("确实切开了", len(parts) > 1, True)
    check("每段都进得了 2048 字节", widest(parts) <= API_CAP, True)
    check("带序号", parts[0].startswith(f"（1/{len(parts)}）"), True)
    check("一行不丢、一行不改", "\n".join(p.split("\n", 1)[1] for p in parts), long_zh)
    print("\n[没有换行的超长单行也必须切得开——群机器人是整条拒收，重试一万次也过不去]")
    one_line = "刷" * 3000
    parts = WeCom._split(one_line)
    check("切开了", len(parts) > 1, True)
    check("每段都进得了 2048 字节", widest(parts) <= API_CAP, True)
    check("一个字都没丢", "".join(p.split("\n", 1)[1].replace("\n", "") for p in parts), one_line)
    check("_hard_wrap 按字节切，不按字数", max(len(c.encode("utf-8")) for c in WeCom._hard_wrap(one_line, 50)) <= 50, True)
    WECOM_CFG = types.SimpleNamespace(wecom_corpid="cid", wecom_secret="sec", wecom_agentid="1000002",
                                      wecom_touser="@all")
    print("\n[发送要带上 token；errcode 非 0 抛出，错误码必须留在原因里]")
    reset(("gettoken", once(TOKEN)),
          ("message/send", once({"errcode": 60020, "errmsg": "not allow to access from your ip"})))
    w = WeCom(WECOM_CFG)
    check("原因里有 60020", "60020" in str(_raised(lambda: w.send_text("⚠️ 失败"), RuntimeError)), True)
    check("请求带上了 token", "access_token=tok-1" in urls("message/send")[0], True)
    print("\n[token 缓存住：连发两条只换一次 token]")
    reset(("gettoken", once(TOKEN)), ("message/send", once(OK)))
    w2 = WeCom(WECOM_CFG)
    w2.send_text("第一条")
    w2.send_text("第二条")
    check("只取了一次 token", len(urls("gettoken")), 1)
    check("两条都发出去了", len(urls("message/send")), 2)
    print("\n[取 token 本身失败就抛，不许拿着空 token 去发]")
    # message/send is routed too: if it were called, the miss shows on 「没有硬着头皮去发」.
    reset(("gettoken", once({"errcode": 40001, "errmsg": "invalid secret", "access_token": ""})),
          ("message/send", once(OK)))
    err = str(_raised(lambda: WeCom(WECOM_CFG).send_text("正文"), RuntimeError))
    check("说清是 gettoken 失败", "gettoken" in err and "40001" in err, True)
    check("没有硬着头皮去发", urls("message/send"), [])
    print("\n[token 失效（42001 / 40014）：扔掉缓存、重取一次、重发一次]")
    for stale_code in (42001, 40014):
        reset(("gettoken", once(TOKEN, {"errcode": 0, "access_token": "tok-2", "expires_in": 7200})),
              ("message/send", once({"errcode": stale_code, "errmsg": "access_token expired"}, OK)))
        WeCom(WECOM_CFG).send_text("正文")
        check(f"{stale_code}：取了两次 token", len(urls("gettoken")), 2)
        check(f"{stale_code}：先用旧 token、重发用新 token",
              [("access_token=tok-1" in u, "access_token=tok-2" in u) for u in urls("message/send")],
              [(True, False), (False, True)])
    print("\n[重取后还失效：只重发一次，抛出来、原因里没有 token]")
    reset(("gettoken", once(TOKEN)),
          ("message/send", once({"errcode": 42001, "errmsg": "access_token expired, hint: access_token=tok-1"})))
    err = _raised(lambda: WeCom(WECOM_CFG).send_text("正文"), RuntimeError)
    check("原因里有 42001", "42001" in str(err), True)
    check("原因里没有 token", err is not None and "tok-1" in str(err), False)
    check("message/send 只试了 2 次", len(urls("message/send")), 2)
    print("\n[取 token 网络断了：抛出的原因里没有 corpsecret]")
    reset(("gettoken", once(urllib.error.URLError("down corpsecret=sec&x"))))
    err = _raised(lambda: WeCom(WECOM_CFG).send_text("正文"), RuntimeError)
    check("说清是 gettoken 失败", "gettoken" in str(err), True)
    check("密钥打了码", err is not None and ("sec&" in str(err) or "=sec" in str(err)), False)
    print("\n[几个线程一起发：token 只取一次（缓存有锁）]")
    reset(("gettoken", once(TOKEN)), ("message/send", once(OK)))
    w4 = WeCom(WECOM_CFG)
    workers = [threading.Thread(target=w4.send_text, args=(f"第{i}条",)) for i in range(6)]
    for th in workers:
        th.start()
    for th in workers:
        th.join()
    check("只取了一次 token", len(urls("gettoken")), 1)
    check("六条都发了", len(urls("message/send")), 6)
    print("\n[群机器人：errcode 非 0 抛出；它的字节上限比自建应用更严]")
    check("上限 1800", WeComBot._LIMIT, 1800)
    reset(("qyapi.weixin.qq.com/cgi-bin/webhook", once({"errcode": 93000, "errmsg": "invalid webhook url"})))
    bot = WeComBot(types.SimpleNamespace(wecom_bot_url="https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=k"))
    check("原因里有 93000", "93000" in str(_raised(lambda: bot.send_text("正文"), RuntimeError)), True)
    print("\n[超长日报按段发出去，不是一整条撞上限被拒]")
    reset(("webhook", once(OK)))
    bot.send_text("刷" * 3000)
    check("拆成了多条", len(posted("webhook")) > 1, True)
    check("每条正文都进得了 2048 字节",
          max(len(json.loads(b)["text"]["content"].encode("utf-8")) for b in posted("webhook")) <= API_CAP, True)
    print("\n[真通道走完整条 HTTP 路径：日报进群、其余进 Server酱、自建应用不碰]")
    cfg = Config()
    cfg.serverchan_key = "SCTabc"
    cfg.wecom_corpid, cfg.wecom_secret = "cid", "sec"
    cfg.wecom_agentid, cfg.wecom_touser = "1000002", "@all"
    cfg.wecom_bot_url = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=k"
    reset(("gettoken", once(TOKEN)), ("message/send", once({"errcode": 0})), ("sctapi.ftqq.com", once({"code": 0})),
          ("webhook", once({"errcode": 0})))
    n = Notifier(cfg)
    check("三个通道都算配好了", n.channels, ["企业微信", "企业微信机器人", "Server酱"])
    check("日报算送达", n.send("📋 日报", "正文", daily=True), [])
    check("Server酱 收到了日报（群机器人 2048 字节就截成好几条）", len(posted("sctapi.ftqq.com")), 1)
    check("群机器人没收到日报", posted("webhook"), [])
    check("普通通知算送达", n.send("🆕 游戏更新", "正文"), [])
    check("Server酱 收到了普通通知", len(posted("sctapi.ftqq.com")), 2)
    check("群机器人还是没收到", posted("webhook"), [])
    check("自建应用从头到尾没被碰", posted("message/send"), [])
    print("\n[群机器人拒收报警：回退到 Server酱；自建应用仍然不碰]")
    reset(("gettoken", once(TOKEN)), ("message/send", once({"errcode": 0})), ("sctapi.ftqq.com", once({"code": 0})),
          ("webhook", once({"errcode": 45009, "errmsg": "api freq out of limit"})))
    check("报警仍算送达", Notifier(cfg).send("⚠️ OK-WW 失败", "正文", alert=True), [])
    check("Server酱 接住了", len(posted("sctapi.ftqq.com")) >= 1, True)
    check("自建应用没被碰", posted("message/send"), [])
    print("\n[群通知没配机器人时必须报错，不能返回空当作发过了（卡池播报靠它决定下轮再播）]")
    cfg_nobot = Config()
    cfg_nobot.serverchan_key = "SCTabc"
    reset(("sctapi.ftqq.com", once({"code": 0})))
    check("说清是机器人没开", Notifier(cfg_nobot).send_group("📣 明天开卡池", "正文"), ["企业微信机器人没开"])
    check("绝不偷偷改走 Server酱", posted("sctapi.ftqq.com"), [])
    print("\n[发图出错要把原因返回，不许抛——它跑在日报发出之后，抛出去会把那一轮带走]")
    check("没配机器人时说清楚", Notifier(cfg_nobot).send_group_image(Path("/nonexistent.png")), ["群机器人未配置"])
    cfg_bot = Config()
    cfg_bot.wecom_bot_url = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=k"
    reset(("webhook", once({"errcode": 40006, "errmsg": "invalid media size"})))
    got = Notifier(cfg_bot).send_group_image(TMP / "shot.png")
    check("发图失败返回原因而不是抛出", len(got), 1)
    check("原因里有真东西", got[0] != "", True)
    print("\n[一个通道都没配：配置闸门挡在启动之前，send 自己也不许报绿]")
    blank = Config()
    check("闸门认得出「没有任何推送渠道」", any("推送渠道" in p for p in blank.validate()), True)
    got = Notifier(blank).send("标题", "正文")
    check("没有通道时 send() 必须报「没送到」，不许返回空", got != [], True)
    check("原因说的是没配渠道", any("渠道" in x for x in got), True)
    print("\n[超过 2MB 的截图要压下去，否则无音区结算截图整张发不出去]")
    from PIL import Image
    big = TMP / "big.png"
    Image.frombytes("RGB", (1920, 1080), os.urandom(1920 * 1080 * 3)).save(big, "PNG")
    check("原图确实超限", big.stat().st_size > 1_800_000, True)
    check("压完在限内", len(_image_bytes_for_wecom(big)) <= 1_800_000, True)
    small = TMP / "small.png"
    Image.new("RGB", (64, 64), (10, 20, 30)).save(small, "PNG")
    check("没超限的原样返回（重编码会让 md5 对不上）", _image_bytes_for_wecom(small), small.read_bytes())


def _part_notify_resilience():
    """HTTPException retries in _post, alive-only outage announcements, and netretry budget guard."""
    import http.client
    TMP = tmpdir()
    os.environ.update(ARK_STATE_DIR=str(TMP), ARK_HISTORY_DIR=str(TMP), SERVERCHAN_KEY="", WECOM_CORPID="",
                      WECOM_BOT_URL="")
    from ark_relay.core import notify
    from ark_relay.core.config import Config
    from ark_relay.features import errwatch
    from _fakes import _Resp2
    def ok(key="errcode"):
        return _Resp2(json.dumps({key: 0}).encode("utf-8"))
    def url_of(req):
        return req.full_url if hasattr(req, "full_url") else str(req)
    real_open, real_sleep = urllib.request.urlopen, notify.time.sleep
    notify.time.sleep = lambda s: None
    try:
        print("[_post 重试 IncompleteRead / BadStatusLine / 截断 UTF-8]")
        calls: list[str] = []
        seq: list = [http.client.IncompleteRead(b'{"err'), http.client.BadStatusLine("HTTP/1.1"), ok()]
        def scripted(req, timeout=None):
            calls.append(url_of(req))
            got = seq.pop(0)
            if isinstance(got, BaseException):
                raise got
            return got
        urllib.request.urlopen = scripted
        check("IncompleteRead 与 BadStatusLine 均会重试并最终送达",
              notify._post_json("https://fake.test/bot", {"k": 1}), {"errcode": 0})
        check("一共尝试 3 次", len(calls), 3)
        calls.clear()
        seq[:] = [_Resp2(b"\xff\xfe"), ok()]
        check("损坏 UTF-8 响应也会重试并最终送达", notify._post_json("https://fake.test/bot", {"k": 2}), {"errcode": 0})
        check("损坏 UTF-8 重试后第 2 次成功", len(calls), 2)
        calls.clear()
        seq[:] = [http.client.IncompleteRead(b"")] * notify._RETRIES
        err = _raised(lambda: notify._post_json("https://fake.test/bot", {"k": 3}), http.client.IncompleteRead)
        check("连续 3 次 IncompleteRead 最终原样抛出", (type(err).__name__, len(calls)), ("IncompleteRead", 3))
        print("\n[_announce_outage 不再重复猛打刚失败的通道，同时保持 errwatch.PUSHED 契约]")
        cfg = Config()
        cfg.state_dir = TMP
        cfg.wecom_bot_url = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=k"
        cfg.serverchan_key = "SCTabc"
        bot_hits, sc_hits = [], []
        def fake_channels(req, timeout=None):
            if "webhook" in url_of(req):
                bot_hits.append(url_of(req))
                raise http.client.IncompleteRead(b"cut")
            sc_hits.append(url_of(req))
            return ok("code")
        urllib.request.urlopen = fake_channels
        seen_warn = []
        class _WarnGrab(logging.Handler):
            def emit(self, record):
                if record.levelno >= logging.WARNING:
                    seen_warn.append((record.getMessage(), bool(getattr(record, errwatch.PUSHED, False))))
        grab = _WarnGrab()
        notify.log.addHandler(grab)
        try:
            n = notify.Notifier(cfg)
            check("群机器人连续 IncompleteRead 后回退 Server酱送达", n.send("⚠️ 故障测试", "正文", alert=True), [])
            check("群机器人仅在原发送试了 3 次，故障通告不再重打群机器人", len(bot_hits), notify._RETRIES)
            check("Server酱 收到原消息与通道故障通告共 2 次", len(sc_hits), 2)
            check("仅送达 Server酱时保留 PUSHED=False 契约（等机器人恢复再进群）", [p for m, p in seen_warn if "企业微信机器人推送失败" in m], [False])
            bot_hits.clear()
            sc_hits.clear()
            seen_warn.clear()
            def sc_down(req, timeout=None):
                if "sctapi" in url_of(req):
                    sc_hits.append(url_of(req))
                    raise urllib.error.HTTPError(url_of(req), 502, "Bad Gateway", {}, None)
                bot_hits.append(url_of(req))
                return ok()
            urllib.request.urlopen = sc_down
            check("Server酱 502 时日报回退群机器人送达", n.send("📋 日报", "正文", daily=True), [])
            check("Server酱 仅原发送试 1 次，故障通告不再重打 Server酱", len(sc_hits), 1)
            check("群机器人收到日报与通道故障通告共 2 次", len(bot_hits), 2)
            check("群机器人已收到通道故障通告时标 PUSHED=True（errwatch 不重复推送）",
                  [p for m, p in seen_warn if "Server酱推送失败" in m], [True])
        finally:
            notify.log.removeHandler(grab)
    finally:
        urllib.request.urlopen, notify.time.sleep = real_open, real_sleep


def _part_maaend_chained_update_restart():
    """MaaEnd 补跑过程中连续装新版自重启：不吃当天唯一真实故障补跑额度、接续派发、防死循环且按 INFO 静默通过。"""
    TMP = tmpdir()
    _env(TMP, history=False)
    from ark_relay.core import texts
    from ark_relay.features import handle, handle as unresolved, makeup
    from _fakes import Grab, Notes2
    AUTOMAS = _automas([("早班", ["09:00"], ["MaaEnd"])])
    mdir = AUTOMAS / "data" / "s-MaaEnd" / "Default" / "ConfigFile"
    mdir.mkdir(parents=True)
    (mdir / "mxu-MaaEnd.json").write_text(
        json.dumps({"instances": [{"id": "automas", "name": "AUTO-MAS", "tasks": []}]}), encoding="utf-8")
    D, at = _today()
    dispatched = []
    def build():
        dispatched.clear()
        return _engine(AUTOMAS, Notes2(), maaend_dir=None)
    handle._ship_evidence = _shipper("https://cos.example/maaend-upd.zip")
    makeup._dispatch = lambda script: (dispatched.append(script) or (True, "已开跑"))
    makeup._kill_game = lambda: None
    rec = partial(_rec, "MaaEnd", fail="开始唤醒", dur=timedelta(seconds=30))
    def upd(started, ver, **kw):
        return rec(started, transitional=True, raw={"maaend_update_restart": ver}, **kw)
    def alarms(e):
        return [(t, b) for t, b, a in e.notifier.sent if a]
    def marker(e):
        return makeup.read_marker(e.cfg.state_dir, D).get("MaaEnd") or {}
    print("[a] 12-05 两跳连续装新版自重启：v3.4.0-rc.1 -> 补跑#1 -> v3.4.0 -> 补跑#2 -> 成功零报警")
    e = build()
    handle._handle(e, upd(at(9, 37), "v3.4.0-rc.1", failed=["MaaEnd 装新版 v3.4.0-rc.1 后自己重启，这一次重试被用掉"]))
    e._flush_pending()
    check("首跳压着未报警", (list(e._pending), alarms(e)), ([("MaaEnd", "endfield")], []))
    check("第1次补跑派发", makeup.maybe_run(e, at(9, 38)), True)
    check("第1次补跑已派", dispatched, ["MaaEnd"])
    # The first make-up wrote seen_running_at; the second hop must clear it before it dispatches.
    m1 = makeup.read_marker(e.cfg.state_dir, D)
    m1["MaaEnd"]["seen_running_at"] = at(9, 38, 30).isoformat()
    makeup._write_marker(e.cfg.state_dir, D, m1)
    r2 = upd(at(9, 39), "v3.4.0", failed=["MaaEnd 装新版 v3.4.0 后自己重启，这一次重试被用掉"])
    handle._handle(e, r2)
    m2 = marker(e)
    check("第2次装新版落 UPDATE_RESTARTED 且不写 NO_RECORD",
          (m2.get("result"), m2.get("record"), m2.get("update_versions")),
          (makeup.UPDATE_RESTARTED, r2.run_id, ["v3.4.0-rc.1", "v3.4.0"]))
    check("after_makeup 判定 WAIT", unresolved.after_makeup(e, r2, at(9, 39, 35)), (unresolved.WAIT, ""))
    e._flush_pending()
    check("第2次装新版不推群报警", alarms(e), [])
    check("第2次补跑立即接续派发", makeup.maybe_run(e, at(9, 40)), True)
    check("第2次补跑已派", dispatched, ["MaaEnd", "MaaEnd"])
    m3 = marker(e)
    check("第2跳状态干净：DISPATCHED、tries=1、update_restarts=2、旧时间戳已清",
          (m3.get("result"), m3.get("tries"), m3.get("update_restarts"), "record" in m3, "seen_running_at" in m3),
          (makeup.DISPATCHED, 1, 2, False, False))
    handle._handle(e, rec(at(9, 41), ok=True, raw={"tasks_done": ["自动采集"], "tasks_evidence": {"自动采集": "采集完成"}}))
    e._flush_pending()
    check("第3趟跑通：marker 为 OK、_pending 清空、零群报警", (marker(e).get("result"), dict(e._pending), alarms(e)),
          (makeup.OK, {}, []))
    print("\n[b] 同版本号死循环（v3.4.0 -> v3.4.0）：直接 FAILED、报 1 条补跑也没成、不触发 WARNING")
    e = build()
    wg = Grab()
    makeup.log.addHandler(wg)
    try:
        handle._handle(e, upd(at(10), "v3.4.0"))
        makeup.maybe_run(e, at(10, 1))
        d2 = upd(at(10, 2), "v3.4.0")
        handle._handle(e, d2)
        md = marker(e)
        check("同版本号记 FAILED 且保留 record", (md.get("result"), md.get("record")), (makeup.FAILED, d2.run_id))
        check("同版本号未刷 WARNING（防 errwatch 重复报错）", any("没成" in msg for msg in wg.lines), False)
        check("after_makeup 报补跑也没成而非补跑一天只有一次", unresolved.after_makeup(e, d2, at(10, 2, 35)),
              (unresolved.UNRESOLVED, "补跑也没成"))
        e._flush_pending()
        al_b = alarms(e)
        check("同版本号推 1 条群报警且写明补跑也没成",
              (len(al_b), al_b[0][0], "补跑也没成" in al_b[0][1], "补跑一天只有一次" in al_b[0][1]),
              (1, texts.unresolved("终末地", "早班"), True, False))
    finally:
        makeup.log.removeHandler(wg)
    print("\n[c] 连续装不同新版超过 MAX_UPDATE_RESTARTS=3（v1->v2->v3->v4）：第4次落 FAILED")
    e = build()
    for idx, (mm, ver) in enumerate(((10, "v1"), (12, "v2"), (14, "v3")), start=1):
        handle._handle(e, upd(at(10, mm), ver))
        e._flush_pending()
        check(f"第{idx}跳({ver})可派发", makeup.maybe_run(e, at(10, mm + 1)), True)
    rec_4 = upd(at(10, 16), "v4")
    handle._handle(e, rec_4)
    mc_end = marker(e)
    check("第4次(v4)触上限落 FAILED 且仅派过 3 次", (mc_end.get("result"), mc_end.get("record"), len(dispatched)),
          (makeup.FAILED, rec_4.run_id, 3))
    e._flush_pending()
    al_c = alarms(e)
    check("超上限推 1 条群报警写明补跑也没成", (len(al_c), "补跑也没成" in al_c[0][1]), (1, True))
    print("\n[d] 更新重启后第2趟遭遇真实失败：不续派、报1条真实失败群报警")
    e = build()
    handle._handle(e, upd(at(11), "v3.4.0-rc.1"))
    makeup.maybe_run(e, at(11, 1))
    handle._handle(e, rec(at(11, 2), failed=["自动采集"]))
    e._flush_pending()
    check("真实失败不再继续派第2趟", makeup.maybe_run(e, at(11, 3)), False)
    al_d = alarms(e)
    check("marker=FAILED、共派1次、报警写明自动采集与补跑也没成",
          (marker(e).get("result"), len(dispatched), len(al_d), "自动采集" in al_d[0][1] and "补跑也没成" in al_d[0][1]),
          (makeup.FAILED, 1, 1, True))
    print("\n[e] 先真实失败 -> 补跑遇到装新版重启 -> 再接续派发跑通：仍报原真实失败重试通过")
    e = build()
    re1 = rec(at(12), failed=["自动采集"])
    handle._handle(e, re1)
    makeup.maybe_run(e, at(12, 1))
    handle._handle(e, upd(at(12, 2), "v3.4.0"))
    e._flush_pending()
    check("_pending 保留原真实失败 re1 且未报失败",
          (list(e._pending), e._pending[("MaaEnd", "endfield")].run_id, alarms(e)),
          ([("MaaEnd", "endfield")], re1.run_id, []))
    check("补跑第2跳正常派发", makeup.maybe_run(e, at(12, 3)), True)
    m_e = marker(e)
    check("第2跳递增 update_restarts=1 且 run_id 仍指向 re1", (m_e.get("update_restarts"), m_e.get("run_id")), (1, re1.run_id))
    handle._handle(e, rec(at(12, 4), ok=True, raw={"tasks_done": ["自动采集"], "tasks_evidence": {"自动采集": "采集完成"}}))
    e._flush_pending()
    al_e = alarms(e)
    check("第3趟成功后仍推原真实失败补跑走通群报警（含自动采集）", (len(al_e), al_e[0][0], "自动采集" in al_e[0][1]),
          (1, texts.makeup_passed("终末地", "早班"), True))


if __name__ == "__main__":
    sys.exit(run_parts([_part_alert_dedup, _part_first_error_alert, _part_failure_alert, _part_group_long_alarm,
                        _part_uptime_alarm, _part_errwatch_midnight_counts, _part_known_fixed_live, _part_unresolved,
                        _part_maaend_chained_update_restart, _part_silent_green_guards, _part_alertlog_main,
                        _part_alertlog_channel, _part_alertlog_no_lock_on_cos, _part_macpush, _part_every_failure_pushed,
                        _part_recovered_daily_only, _part_manual_stop_backfill, _part_manual_stop_not_selfheal,
                        _part_notify_routing_main, _part_notify_channels, _part_notify_resilience]))
