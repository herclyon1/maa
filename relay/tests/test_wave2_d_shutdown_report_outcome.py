"""Wave-2 包 D 专项回归测试：shutdown（含真机 #233）、report 白名单、outcome 拆字段与 weeklyboss。"""
from __future__ import annotations

# ruff: noqa: PLC0415
import json
import logging
import os
import sys
import types
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from _parts import check, fails, require, run_parts, tmpdir

_SHARED = (check, fails, require, tmpdir)


class _LogGrab(logging.Handler):
    def __init__(self, level: int = logging.DEBUG):
        super().__init__(level)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)

    def at(self, level: int) -> list[str]:
        return [r.getMessage() for r in self.records if r.levelno == level]

    def gte(self, level: int) -> list[str]:
        return [r.getMessage() for r in self.records if r.levelno >= level]


def _make_queue_config(automas_dir: Path, name: str, hhmm: str, script_type: str = "MAA") -> None:
    cfg_dir = automas_dir / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    # Minimal AUTO-MAS v5.8 QueueConfig + ScriptConfig readable by plan.recent_due_queues
    qid = "q-evening-1"
    sid = "s-maa-1"
    (cfg_dir / "QueueConfig.json").write_text(
        json.dumps({
            qid: {
                "Info": {"Name": name},
                "Time": {"TimeEnabled": True, "TimeSet": {"t1": {"Enabled": True, "Time": hhmm}}},
                "Queue": {"Member": {"m1": {"ScriptId": sid, "Enabled": True}}},
            }
        }, ensure_ascii=False),
        encoding="utf-8",
    )
    (cfg_dir / "ScriptConfig.json").write_text(
        json.dumps({
            sid: {
                "Info": {"Name": script_type, "Type": script_type},
                "User": {"u1": {"Info": {"Name": "官服", "Status": True}}},
            }
        }, ensure_ascii=False),
        encoding="utf-8",
    )


def _part_shutdown_233_and_go_cut():
    """真机 #233 跳过晚班恢复后零假告警、GO_CUT 免疫 on_alarm_hold、坏时间戳 fail-closed。"""
    from ark_relay.core import plan
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.core.statestore import StateStore
    from ark_relay.features import modes, shutdown

    print("[1. 真机 #233 回归：20:41 开机、21:30 晚班跳过并于 22:51 恢复 → 正常 not-shift，零 WARNING / 零 alarm_hold / 不关机]")
    root = tmpdir()
    state_dir = root / "state"
    automas_dir = root / "automas"
    state_dir.mkdir()
    automas_dir.mkdir()

    booted = datetime(2026, 12, 5, 20, 41, 0, tzinfo=SERVER_TZ)
    due = datetime(2026, 12, 5, 21, 30, 0, tzinfo=SERVER_TZ)
    now = datetime(2026, 12, 5, 22, 51, 12, tzinfo=SERVER_TZ)
    modes._mark_sat_out(state_dir, "2026-12-05", "晚班")

    class _FakeState:
        def __init__(self, d: Path):
            self.dir = d
            self.store = StateStore(d)

        def read_ledger(self, _day: str) -> list[dict]:
            return []

        def report_sent(self, _day: str) -> bool:
            return True

        def interim_sent(self, _day: str) -> bool:
            return True

    powered = []
    sent_group = []

    class _FakeEng:
        def __init__(self):
            self.cfg = types.SimpleNamespace(
                state_dir=state_dir,
                automas_dir=automas_dir,
                shutdown_after_run=True,
                shutdown_min_uptime=300,
                report_before_shutdown=False,
                daily_report_hour=21,
                daily_report_minute=45,
                daily_report_time="21:45",
            )
            self.state = _FakeState(state_dir)
            self._started_at = booted
            self._shutdown_issued = False
            self._shutdown_issued_at = None
            self._shutdown_is_go_cut = False
            self._poweroff_window = None
            self._cancel_verdict = None
            self._cancel_noted = None
            self._last_wait_note = ""
            self._before_shutdown = None
            self.notifier = types.SimpleNamespace(
                send_group=lambda title, body: sent_group.append((title, body)) or []
            )

        def _boot_time(self, _now=None):
            return booted

        def _recent_entries(self, _now=None):
            return []

        def _scripts_running(self):
            return False

        def _last_round_manual(self, _now, _entries):
            return False

        def _shutdown_key(self, at):
            return at.strftime("%Y-%m-%d-%H%M")

        def _power_off(self):
            powered.append(1)
            return True

        def _abort_power_off(self):
            return 0

    eng = _FakeEng()
    orig_recent = plan.recent_due_queues
    plan.recent_due_queues = lambda _d, at, window_minutes=120: (
        [{"name": "晚班", "due": due, "kinds": ["MAA"]}]
        if due <= at and (at - due).total_seconds() <= window_minutes * 60
        else []
    )
    grab = _LogGrab()
    shutdown.log.addHandler(grab)
    old_lvl = shutdown.log.level
    shutdown.log.setLevel(logging.DEBUG)
    try:
        qs = shutdown._shift_queues(eng, now, booted)
        check("#233 _shift_queues 过滤掉今日已跳过晚班", qs, [])
        v = shutdown.decide(eng, now)
        check("#233 decide 不关机且 code=not-shift", (v.go, v.code), (False, "not-shift"))
        check("#233 不命中 LANDING_UNSEEN", shutdown.LANDING_UNSEEN not in v.reason, True)
        did = shutdown.execute_tick(eng, now)
        check("#233 execute_tick 严格不关机（D-1010）", (did, powered), (False, []))
        check("#233 零 WARNING/ERROR（不炸假「中继自己报错了」）", grab.gte(logging.WARNING), [])
        check("#233 零 alarm_hold", modes.alarm_hold_info(state_dir, now), None)
    finally:
        plan.recent_due_queues = orig_recent
        shutdown.log.removeHandler(grab)
        shutdown.log.setLevel(old_lvl)

    print("\n[2. GO_CUT（08:25–08:40）免疫 on_alarm_hold 与 gen 递增，普通关机照常撤回]")
    aborted_calls = []

    class _CutEng(_FakeEng):
        def _abort_power_off(self):
            aborted_calls.append("abort")
            return 0

    ceng = _CutEng()
    saved_issued = shutdown._ISSUED[0]
    saved_state = dict(shutdown._ISSUE_STATE)
    try:
        # 2a. issuing=True & go_cut=True -> on_alarm_hold 不置 abort
        with shutdown._SHUTDOWN_COND:
            shutdown._ISSUE_STATE.update(issuing=True, go_cut=True, abort=False, gen=10)
        shutdown.on_alarm_hold()
        with shutdown._SHUTDOWN_COND:
            check("GO_CUT 发出中：on_alarm_hold 不设 abort", shutdown._ISSUE_STATE["abort"], False)
            check("gen 仍递增", shutdown._ISSUE_STATE["gen"], 11)

        # 2b. 已发出倒计时 & _shutdown_is_go_cut=True -> on_alarm_hold 不撤回
        ceng._shutdown_issued = True
        ceng._shutdown_issued_at = now
        ceng._shutdown_is_go_cut = True
        with shutdown._SHUTDOWN_COND:
            shutdown._ISSUE_STATE.update(issuing=False, go_cut=False, abort=False)
            shutdown._ISSUED[0] = ceng
        shutdown.on_alarm_hold()
        check("GO_CUT 倒计时中：on_alarm_hold 不调用 _abort_power_off", aborted_calls, [])
        check("GO_CUT 倒计时标志保持 True", ceng._shutdown_issued, True)

        # 2c. 普通关机倒计时 -> on_alarm_hold 立即撤回
        ceng._shutdown_is_go_cut = False
        shutdown.on_alarm_hold()
        check("普通关机倒计时：on_alarm_hold 触发撤回", len(aborted_calls), 1)
        check("普通关机倒计时撤回后清空 _shutdown_issued", ceng._shutdown_issued, False)

        # 2d. _issue_poweroff(is_go_cut=True) 免疫 gen0 变化
        ceng._shutdown_issued = False
        powered.clear()
        with shutdown._SHUTDOWN_COND:
            gen0 = shutdown._ISSUE_STATE["gen"]
            shutdown._ISSUE_STATE["gen"] = gen0 + 3
        ok_cut = shutdown._issue_poweroff(ceng, now, False, gen0, {"why": "go-cut"}, is_go_cut=True)
        check("GO_CUT _issue_poweroff 忽略 gen 变更照常关机", (ok_cut, len(powered), ceng._shutdown_is_go_cut), (True, 1, True))
    finally:
        with shutdown._SHUTDOWN_COND:
            shutdown._ISSUED[0] = saved_issued
            shutdown._ISSUE_STATE.clear()
            shutdown._ISSUE_STATE.update(saved_state)

    print("\n[3. _cancel_noted 推群失败不锁死，重试推成功后锁定]")
    fail_once = [True]
    pushed = []
    ceng2 = _FakeEng()

    def _send_group(title, body):
        pushed.append(title)
        if fail_once[0]:
            fail_once[0] = False
            return ["wecom timeout"]
        return []

    ceng2.notifier = types.SimpleNamespace(send=lambda title, body, **_k: _send_group(title, body))
    ceng2._shutdown_issued_at = now - timedelta(minutes=12)
    verdict_1075 = shutdown.Verdict(False, "cancelled", "1075", "关机被取消（22:40）")
    shutdown._say_if_moment_passed(ceng2, now, verdict_1075)
    check("首次推群失败：_cancel_noted 未锁定", ceng2._cancel_noted, None)
    shutdown._say_if_moment_passed(ceng2, now, verdict_1075)
    check("二次重试推群成功：锁定 _cancel_noted 且总共发 2 次", (ceng2._cancel_noted is not None, len(pushed)), (True, 2))
    shutdown._say_if_moment_passed(ceng2, now, verdict_1075)
    check("锁定后不再重复推", len(pushed), 2)

    print("\n[4. 损坏时间戳 fail-closed + ShutdownFSM(force_hardlock=True) + 非 GO_CUT 钩子异常阻断]")
    bad_entries = [{"script": "MAA", "started": "not-an-iso", "ok": True}]
    grab2 = _LogGrab()
    shutdown.log.addHandler(grab2)
    orig_sched_times = shutdown._schedule_times
    shutdown._schedule_times = lambda _e: ["21:30"]
    try:
        unfixed = shutdown._shift_unfixed([{"name": "晚班", "due": due, "kinds": ["MAA"]}], bad_entries)
        check("_shift_unfixed 坏时间戳保守留机", len(unfixed) >= 1 and "损坏" in unfixed[0], True)
        check("_round_is_manual 坏时间戳保守判手动", shutdown._round_is_manual(ceng2, bad_entries), True)
        check("坏时间戳发出 WARNING", len(grab2.at(logging.WARNING)) >= 2, True)
    finally:
        shutdown._schedule_times = orig_sched_times
        shutdown.log.removeHandler(grab2)

    fsm_hl = shutdown.ShutdownFSM(ceng2, now, force_hardlock=True)
    check("ShutdownFSM(force_hardlock=True) 直接进入硬锁支路", fsm_hl.g_hardlock_active(), True)

    ceng2._before_shutdown = lambda: (_ for _ in ()).throw(RuntimeError("hook boom"))
    exec_fsm = shutdown.ShutdownExecutionFSM(ceng2, now)
    exec_fsm._invoke_hook(fail_open=False)
    check("普通关机 _invoke_hook 异常设置 _blocked=True", exec_fsm._blocked, True)
    exec_fsm2 = shutdown.ShutdownExecutionFSM(ceng2, now)
    exec_fsm2._invoke_hook(fail_open=True)
    check("GO_CUT _invoke_hook(fail_open=True) 不设 _blocked", exec_fsm2._blocked, False)


def _part_report_whitelist_and_tacet():
    """日报白名单零报错泄露、_tacet_caption 滤测试/失败且不混告警、坏库捕获、版本按时间淘汰。"""
    from ark_relay.core import collector, plan
    from ark_relay.core import texts
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.core.statestore import StateCorruptError, StateStore
    from ark_relay.features import banners, report

    print("[1. _compose_daily 卡池部分失败/整体异常：真实 banners.render 保两家+中性占位，整体异常 0 报错进日报 + WARNING 推群]")
    root = tmpdir()
    state_dir = root / "state"
    state_dir.mkdir()
    store = StateStore(state_dir)

    eng = types.SimpleNamespace(
        cfg=types.SimpleNamespace(
            state_dir=state_dir,
            history_dir=root / "hist",
            automas_dir=root / "automas",
            maaend_dir=None,
            okww_dir=None,
            skland_token="",
        ),
        state=types.SimpleNamespace(dir=state_dir, store=store),
        _announce_banners=lambda *a, **k: None,
    )
    (root / "hist").mkdir()
    (root / "automas").mkdir()

    saved = (
        collector.refresh_raw,
        plan.next_plan,
        plan.activity_countdown,
        plan.schedule,
        banners.collect,
        banners.render,
        banners.save_trace,
        banners.update_history,
        banners.image_reader,
    )
    grab = _LogGrab()
    grab_b = _LogGrab()
    report.log.addHandler(grab)
    banners.log.addHandler(grab_b)
    try:
        collector.refresh_raw = lambda e, *_a, **_k: e
        plan.next_plan = lambda _d: ""
        plan.activity_countdown = lambda _d: ""
        plan.schedule = lambda _d: []
        banners.image_reader = lambda _sd: None
        banners.save_trace = lambda *a, **k: None
        banners.update_history = lambda *a, **k: []

        # 1a. 部分来源失败（真实 banners.render 单换行拼块：鸣潮失败，方舟/终末地正常）
        def _partial_collect(bnow, *, failed=None, **_k):
            if failed is not None:
                failed.append("鸣潮（官网超时）")
            rows = [
                banners.Banner("明日方舟", "限定寻访", ("干员甲",),
                               bnow - timedelta(days=1), bnow + timedelta(days=3)),
                banners.Banner("终末地", "常驻寻访", ("管理员",),
                               bnow - timedelta(days=1), bnow + timedelta(days=5)),
            ]
            return rows, {}

        banners.collect = _partial_collect
        title, body = report._compose_daily(eng, "2026-12-05", [])
        check("部分失败：真实 banners.render 保留其余两家卡池块不被误清空",
              ("明日方舟" in body and "限定寻访" in body and "终末地" in body and "常驻寻访" in body), True)
        check("部分失败：失败游戏按 12-01 拍板保留中性占位行",
              (f"鸣潮\n{texts.BANNER_NOT_READ}" in body and "原因已推群" in body), True)
        check("部分失败：banners.render 发出 WARNING 推群",
              any("鸣潮" in m for m in grab_b.at(logging.WARNING)), True)

        # 1a-2. 失败原因夹带英文异常名时，日报中性占位绝不吐英文异常，其余两家仍完整保留
        grab_b.records.clear()

        def _partial_collect_raw_en(bnow, *, failed=None, **_k):
            if failed is not None:
                failed.append("鸣潮（TimeoutError: read timed out）")
            rows = [
                banners.Banner("明日方舟", "限定寻访", ("干员甲",),
                               bnow - timedelta(days=1), bnow + timedelta(days=3)),
                banners.Banner("终末地", "常驻寻访", ("管理员",),
                               bnow - timedelta(days=1), bnow + timedelta(days=5)),
            ]
            return rows, {}

        banners.collect = _partial_collect_raw_en
        _t_en, body_en = report._compose_daily(eng, "2026-12-05", [])
        check("部分失败(夹英文异常)：其余两家完整保留且鸣潮留纯中文占位",
              ("限定寻访" in body_en and "常驻寻访" in body_en and f"鸣潮\n{texts.BANNER_NOT_READ}" in body_en), True)
        check("部分失败(夹英文异常)：绝不吐原始英文异常名",
              ("TimeoutError" not in body_en and "timed out" not in body_en), True)

        # 1b. 卡池整体抛异常
        grab.records.clear()

        def _boom_collect(*_a, **_k):
            raise RuntimeError("network exploded")

        banners.collect = _boom_collect
        title2, body2 = report._compose_daily(eng, "2026-12-05", [])
        check("整体异常：日报零报错字样",
              any(w in (title2 + body2) for w in ("失败", "异常", "没读到", "exploded", "RuntimeError")), False)
        check("整体异常：发出 WARNING 推群",
              any("整体失败" in m for m in grab.at(logging.WARNING)), True)
    finally:
        (
            collector.refresh_raw,
            plan.next_plan,
            plan.activity_countdown,
            plan.schedule,
            banners.collect,
            banners.render,
            banners.save_trace,
            banners.update_history,
            banners.image_reader,
        ) = saved
        report.log.removeHandler(grab)
        banners.log.removeHandler(grab_b)

    print("\n[2. _tacet_caption 滤除测试/失败/手停，图注绝不混入不匹配警告]")
    from ark_relay.features import weeklyboss as wb_mod
    sd2 = tmpdir()
    # test-windows.json 字段为 since / until
    (sd2 / "test-windows.json").write_text(
        json.dumps([{"since": "2026-12-05T09:00:00+08:00", "until": "2026-12-05T09:30:00+08:00"}]),
        encoding="utf-8",
    )
    entries = [
        {"script": "OK-WW", "ok": True, "started": "2026-12-05T11:00:00+08:00",
         "raw": {"okww_info": {"Teleport to Tacet Suppression": 2}}},  # 正常第 3 个（0-indexed 2）
        {"script": "OK-WW", "ok": False, "started": "2026-12-05T11:30:00+08:00",
         "raw": {"okww_info": {"Teleport to Tacet Suppression": 4}}},  # 失败记录，应忽略
        {"script": "OK-WW", "ok": True, "started": "2026-12-05T09:10:00+08:00",
         "raw": {"okww_info": {"Teleport to Tacet Suppression": 5}}},  # 测试窗口内，应忽略
    ]
    eng2 = types.SimpleNamespace(
        cfg=types.SimpleNamespace(state_dir=sd2, automas_dir=sd2),
        state=types.SimpleNamespace(dir=sd2, read_ledger=lambda _d: entries),
    )
    orig_wb_read, orig_wb_file = wb_mod._read, wb_mod._file
    grab_t = _LogGrab()
    report.log.addHandler(grab_t)
    try:
        wb_mod._file = lambda _d, _name: sd2 / "DailyTask.json"
        wb_mod._read = lambda _p: {"Which Tacet Suppression to Farm": 1}  # 故意与实际第 3 个不同
        cap = report._tacet_caption(eng2, "2026-12-05")
        check("图注取正常那趟第 3 个（忽略失败与测试窗口记录）", "实际刷了第 3 个：" in cap, True)
        check("图注绝不混入「注意：设置里写的是」", "注意：" not in cap, True)
        check("不一致改走 log.warning 推群", any("与设置第 1 个不一致" in m for m in grab_t.at(logging.WARNING)), True)
    finally:
        wb_mod._read, wb_mod._file = orig_wb_read, orig_wb_file
        report.log.removeHandler(grab_t)

    print("\n[3. StateCorruptError 捕获 + scoreboard.record 按 since 时间淘汰]")
    s3 = StateStore(tmpdir())
    base_t = datetime(2026, 12, 1, 9, 0, tzinfo=SERVER_TZ)
    # 故意先写版本号字典序较大("9.0")但时间更早，再写字典序较小("10.0")但时间更新，确保淘汰最早时间而非按字典序踢掉 "10.0"
    board = {}
    for i in range(report.KEEP_VERSIONS):
        ver = f"{i + 2}.0"
        board[ver] = {"runs": 1, "since": (base_t + timedelta(hours=i)).isoformat(timespec="seconds")}
    s3.set("versions", "scoreboard", board)
    report.record(s3, "10.0", True, started=base_t + timedelta(hours=20))
    got_board = s3.get("versions", "scoreboard")
    check("保留条数不超过 KEEP_VERSIONS", len(got_board), report.KEEP_VERSIONS)
    check("最新的 '10.0' 保留，最早时间的 '2.0' 被淘汰", ("10.0" in got_board and "2.0" not in got_board), True)

    # _announce_banners 捕 StateCorruptError 不崩
    eng_bad = types.SimpleNamespace(
        cfg=types.SimpleNamespace(state_dir=sd2),
        state=types.SimpleNamespace(
            dir=sd2,
            banner_announced=lambda _k: (_ for _ in ()).throw(StateCorruptError("bad db")),
        ),
        notifier=types.SimpleNamespace(send_group=lambda *a: []),
    )
    grab_c = _LogGrab()
    report.log.addHandler(grab_c)
    try:
        report._announce_banners(
            eng_bad,
            datetime(2026, 12, 5, 21, 0),
            {"明日方舟": (datetime(2026, 12, 6, 16, 0), "测试池")},
        )
        check("_announce_banners 捕获 StateCorruptError 并记 ERROR",
              any("读取明日新卡池已播报记录失败" in m for m in grab_c.at(logging.ERROR)), True)
    finally:
        report.log.removeHandler(grab_c)


def _part_outcome_split_and_safety():
    """outcome: okww_steps 拆字段、乐园结构化行、未知 on_error 不洗白、战令未重试判 False、有界 Client 扫描。"""
    from ark_relay.features import outcome

    print("[1. _okww_steps_split 拆分白名单完成项与异常明细]")
    log_mix = "\n".join([
        "2026-12-05 09:00:01,000 INFO TaskExecutor TacetTask:not enough stamina",
        "2026-12-05 09:00:02,000 INFO TaskExecutor NightmareNestTask:nightmare nest unreachable, skip this run: go_nest",
        "2026-12-05 09:00:03,000 INFO TaskExecutor GardenTask:乐园任务完成",
    ])
    steps, errs = outcome._okww_steps_split(log_mix, entries=0)
    check("白名单 okww_steps 只含正常完成的周常乐园", steps, ["周常乐园（本周已完成）"])
    check("异常项全部进 okww_step_errors",
          any("无音区（未进本）" in e for e in errs) and any("梦魇巢穴" in e for e in errs), True)

    print("\n[2. 「乐园任务完成」在非 TaskExecutor 行中绝不误判为已完成]")
    log_fake_garden = "\n".join([
        "2026-12-05 09:00:01,000 INFO pyappify-update logger: changelog 乐园任务完成",
        "2026-12-05 09:00:02,000 INFO TaskExecutor GardenTask:started",
    ])
    steps2, errs2 = outcome._okww_steps_split(log_fake_garden, entries=0)
    check("非 TaskExecutor 行里的「乐园任务完成」不算完成", steps2, [])
    check("GardenTask 未完成进入 okww_step_errors", errs2, ["周常乐园（没读到做完，不算完成）"])

    print("\n[3. _BATTLE_PASS_UNCHECKED 判 ok=False，_DAILY_POINTS>=100 保留 expect_stamina]")
    bp = outcome.battle_pass_checks("DailyTask:战令：没有重试，未找到入口")
    check("战令未重试不洗白成 ok=True", bool(bp) and bp[0].ok is False, True)

    okww_log_100 = "\n".join([
        "2026-12-05 09:00:01,000 INFO TaskExecutor DailyTask:info_set total daily points 100",
        "2026-12-05 09:00:02,000 INFO TaskExecutor DailyTask:Daily Task Completed",
    ])
    checks_100 = outcome.okww_checks(okww_log_100, expect_stamina=True, expect_nest=False)
    stamina_chk = [c for c in checks_100 if c.label == "刷体力"]
    check("活跃度已满 100 仍保留刷体力核验（不丢 expect_stamina）",
          bool(stamina_chk) and stamina_chk[0].ok is False, True)

    print("\n[4. 未知 on_error 截图不洗白 ok=True]")
    err_log = (
        "[2026-12-05 09:05:00.000][INF][Px1] 任务开始\n"
        "[2026-12-05 09:05:10.000][ERR][Px1] on_error screenshot saved: debug/on_error/2026-12-05_09-05-10_SomeUnknownNode.png\n"
    )
    m_checks = outcome.maaend_checks(err_log, ["日常"])
    bad_on_err = [c for c in m_checks if not c.ok]
    check("未知 on_error 截图产生 ok=False 项", len(bad_on_err) >= 1, True)

    print("\n[5. _client_change 有界扫描：跳过 Saved/Logs，检出 Content/Paks 补丁]")
    groot = tmpdir()
    (groot / "Client" / "Saved" / "Logs").mkdir(parents=True)
    (groot / "Client" / "Content" / "Paks").mkdir(parents=True)
    fake_log = groot / "ok-ww.log"
    fake_log.write_text("", encoding="utf-8")
    t_mid = datetime(2026, 12, 5, 9, 5, 0).timestamp()
    saved_f = groot / "Client" / "Saved" / "Logs" / "game.log"
    saved_f.write_text("x", encoding="utf-8")
    os.utime(saved_f, (t_mid, t_mid))
    orig_root = outcome.wuwa_game_root
    outcome.wuwa_game_root = lambda _p: groot
    try:
        txt = "2026-12-05 09:00:00 INFO a\n2026-12-05 09:10:00 INFO b\n"
        kind0, files0 = outcome._client_change(fake_log, txt)
        check("仅 Saved/Logs 变动时返回 none", (kind0, files0), ("none", []))
        pak = groot / "Client" / "Content" / "Paks" / "patch_01.pak"
        pak.write_bytes(b"pak")
        os.utime(pak, (t_mid, t_mid))
        kind1, files1 = outcome._client_change(fake_log, txt)
        check("Content/Paks 变动检出 patch", (kind1, any("patch_01.pak" in f for f in files1)), ("patch", True))
    finally:
        outcome.wuwa_game_root = orig_root


def _part_weeklyboss_safety():
    """weeklyboss: current_index/restore_index、backup_file、naive since、窄日志匹配、单读按 since 过滤名。"""
    from ark_relay.features import weeklyboss

    print("[1. current_index / restore_index 与 enforce 备份]")
    root = tmpdir()
    state_dir = root / "state"
    mas_dir = root / "automas"
    state_dir.mkdir()
    okww_cfg = mas_dir / "data" / "apps" / "ok-ww" / "working" / "configs"
    okww_cfg.mkdir(parents=True)
    (okww_cfg / "DailyTask.json").write_text(json.dumps({"Additional Tasks": []}), encoding="utf-8")
    (okww_cfg / "FarmEchoTask.json").write_text(json.dumps({"Boss": 1}), encoding="utf-8")

    orig_master = weeklyboss._file
    weeklyboss._file = lambda _d, name: okww_cfg / name
    try:
        gate = weeklyboss.WeeklyBossGate(state_dir, mas_dir)
        check("初始 current_index 为 None", gate.current_index(), None)
        ok_cfg, _ = gate.configure(index=3)
        check("configure(index=3) 成功且 current_index=3", (ok_cfg, gate.current_index()), (True, 3))
        gate.restore_index(None)
        check("restore_index(None) 清空 index", gate.current_index(), None)
        gate.restore_index(2)
        check("restore_index(2) 恢复为 2", gate.current_index(), 2)
    finally:
        weeklyboss._file = orig_master

    print("\n[2. naive since 正常化与单次读盘按 since 过滤周本名称]")
    sample = "\n".join([
        "2026-12-05 08:00:00,000 INFO TaskExecutor 周本名称原文: ['旧周本_0.9']",
        "2026-12-05 09:30:00,000 INFO TaskExecutor 周本名称原文: ['新周本_0.9']",
        "2026-12-05 09:31:00,000 INFO TaskExecutor 周本领奖：回读确认领到，本周剩余 1/3→0/3",
    ])
    scoped = weeklyboss._since(sample, datetime(2026, 12, 5, 9, 0, 0))  # naive!
    check("naive since 仅保留 09:00 之后行", ("旧周本" not in scoped and "新周本" in scoped), True)
    check("name_from_log(scoped) 只读新周本名", weeklyboss.name_from_log(scoped), "新周本")

    print("\n[3. _OKWW_LOG_NAME 只匹配 .log / .log.N，忽略 .json/.txt]")
    check(".log 命中", bool(weeklyboss._OKWW_LOG_NAME.match("ok-ww.log")), True)
    check(".log.1 命中", bool(weeklyboss._OKWW_LOG_NAME.match("ok-ww.log.1")), True)
    check(".json 拒绝", bool(weeklyboss._OKWW_LOG_NAME.match("ok-ww.json")), False)
    check(".txt 拒绝", bool(weeklyboss._OKWW_LOG_NAME.match("notes.txt")), False)


if __name__ == "__main__":
    raise SystemExit(run_parts([
        _part_shutdown_233_and_go_cut,
        _part_report_whitelist_and_tacet,
        _part_outcome_split_and_safety,
        _part_weeklyboss_safety,
    ]))
