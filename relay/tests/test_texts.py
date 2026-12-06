"""Plain-Chinese notification wording, USER-SWITCHES contract, daily ledger/report, config, and engine core."""
from __future__ import annotations

# ruff: noqa: PLC0415
import ast
import http.client
import importlib.util
import inspect
import json
import logging
import logging.handlers
import os
import re
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import types
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _parts import check, fails, fx_dir, mas_queue, mas_script, require, run_parts, tmpdir, write_mas_yaml

RELAY_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(RELAY_ROOT))


# ------------------------------------------------------------ shared helpers

def _raised(fn, *a, **k) -> str:
    try:
        fn(*a, **k)
    except Exception as exc:  # noqa: BLE001
        return f"{type(exc).__name__}: {exc}"
    return ""


def _stub_win32() -> None:
    from _fakes import _Stub
    for name in ("win32serviceutil", "win32service", "win32event", "win32api", "win32con", "win32file",
                 "servicemanager", "win32process", "win32security", "win32ts", "win32profile", "wmi", "pythoncom"):
        sys.modules.setdefault(name, _Stub(name))


def _rec_1013(hms: str, ok: bool = True):
    from ark_relay.core.config import RunRecord, SERVER_TZ
    t = datetime(2026, 10, 13, int(hms[:2]), int(hms[3:5]), int(hms[6:]), tzinfo=SERVER_TZ)
    return RunRecord(run_id=f"2026-10-13/arknights/{hms}", script="MAA", user="arknights",
                     started=t, finished=t + timedelta(minutes=20), ok=ok)


def _write_rows(path: Path, rows) -> None:
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")


def _grab(logger, level: int = 0) -> list:
    msgs = type("Msgs", (list,), {})()
    h = logging.Handler(level)
    h.emit = lambda r: msgs.append(r.getMessage())
    msgs.handler = h
    logger.addHandler(h)
    return msgs


def _stub_report(report, schedule) -> None:
    report.plan = types.SimpleNamespace(schedule=schedule, next_plan=lambda automas_dir: "",
                                        activity_countdown=lambda automas_dir: "")
    report.banners = types.SimpleNamespace(
        collect=lambda now, skland_token="", failed=None, notes=None, trace=None, versions=None, leads=None,
        read_image=None, state_dir=None: ([], {}),
        image_reader=lambda state_dir: None,
        render=lambda rows, now, nxt, notes=None, trace=None, failed=None, leads=None: "",
        Trace=types.SimpleNamespace(new=lambda: None),
        save_trace=lambda state_dir, now, text, tr: None,
        update_history=lambda state_dir, now: [],
    )


class _ReportNotifier:
    def __init__(self):
        self.sent: list = []
        self.groups: list = []
        self.broken = False

    def send(self, title, body, *, alert=False, daily=False):
        self.sent.append((title, body, alert, daily))
        return ["Server酱: 假装挂了"] if self.broken else []

    def send_group(self, title, body):
        self.groups.append((title, body))
        return []

    def send_group_image(self, path):
        return []

    def titles(self):
        return [t for t, *_ in self.sent]


class _ReportEng:
    def __init__(self, state, *, interim: bool = True, last_run_after: str = "21:30", state_dir=None):
        self.cfg = types.SimpleNamespace(
            automas_dir=None, history_dir=None, okww_dir=None, skland_token="",
            state_dir=state_dir, last_run_after=last_run_after, interim_report=interim)
        self.state = state
        self.notifier = _ReportNotifier()
        self.running = False
        self.unfinished: list = []
        self.manual = False

    def _report_cutoff(self, now):
        from ark_relay.features import report
        return report._report_cutoff(self, now)

    def _scripts_running(self):
        return self.running

    def _unfinished_queues(self, now, entries):
        return list(self.unfinished)

    def _round_is_manual(self, new_entries):
        return self.manual

    def _compose_daily(self, day, entries):
        from ark_relay.features import report
        return report._compose_daily(self, day, entries)

    def _announce_banners(self, now, nxt):
        return None

    def send_daily_now(self, mark: bool = True, label: str = "临时查看"):
        from ark_relay.features import report
        return report.send_daily_now(self, mark, label)


def text_samples() -> list[str]:
    """测试专用样例集（从生产 texts.py 移出，覆盖所有文案常量与格式化函数过 plain() 闸门）。"""
    from ark_relay.core import texts as t
    t0, t1, t2 = datetime(2026, 10, 1, 9, 0), datetime(2026, 10, 1, 9, 18), datetime(2026, 10, 1, 11, 20)
    drops = {"总捡": 61, "未读出": 2, "套装未读出": 3, "套装": {("治疗效果加成", "茜染怀想之花"): 4}, "治疗效果加成": 9}
    return [
        t.echo_farm_drops(drops, "治疗效果加成", "茜染怀想之花"), t.echo_farm_drops(drops, "治疗效果加成"), t.echo_farm_drops(None, "治疗效果加成"),
        t.attempt_timeout_body(1, 3, t1, t2), t.attempt_timeout_body(3, 3, t1, t2), t.attempt_timeout_body(0, 0, None, t2),
        t.shift_overrun_body("早班", t0, datetime(2026, 10, 1, 13, 10), 220, 30, "MAA 完成、OK-WW 运行、MaaEnd 等待", "正在启动游戏..."),
        t.own_turn_note("MaaEnd", datetime(2026, 11, 16, 10, 12), datetime(2026, 11, 16, 11, 47), 64, 30),
        t.shift_no_result_body("早班", t0, datetime(2026, 10, 1, 12, 31), "MaaEnd", 180, 30),
        t.shift_overrun_body("早班", t0, datetime(2026, 10, 1, 12, 31), 180, 30, "", "", 0),
        t.shift_overrun_body("晚班", datetime(2026, 11, 8, 21, 30), datetime(2026, 11, 9, 1, 44), 21, 30, "MAA 运行", "", 7, started=datetime(2026, 11, 9, 0, 52, 21)),
        t.shift_no_result_body("早班", t0, datetime(2026, 10, 1, 12, 31), "MaaEnd", 180, 30, 0),
        t.annihilation_off_body("明日方舟 · 剿灭"),
        t.alarm_hold_expired_body("这一轮没干完", "2026-11-24 21:20", True), t.alarm_hold_expired_body("这一轮没干完", "2026-11-24 21:20", False),
        t.alarm_shutdown_aborted_body(True, 0, "本机账号", "关机命令", "手动关机"), t.alarm_shutdown_aborted_body(False, 5, "", "", ""),
        t.alarm_early_shutdown_body("这一轮没干完", "2026-11-24 21:10", t.ALARM_EARLY_NO_1074),
        t.essence_filler_failed("写进去之后读出来和写的不一样"), t.essence_filler_on(["玉中身", "唤月"]), t.essence_filler_on([]),
        t.essence_filler_friend_body(["玉中身", "唤月"]), t.essence_filler_friend_body([]),
        t.ak_activity_open_body("雪山降临1101", "支线活动", "11-22 04:00（北京时间）", "12-02 03:59（北京时间）", rerun=True),
        t.ak_activity_open_body("昨日海", "支线活动", "10-09 12:00（北京时间）", opening_today=True),
        *(t.spmed_unrecognised_body(k) for k in ("broken", "unknown", "missing", "unreadable")),
        t.claim_lines_fw_none("框架日志的文件夹不在"), t.claim_lines_head("基质刷取"), t.claim_lines_skipped(12),
        t.phone_busy_reason("run_now"), t.phone_busy_reason("echo_farm"),
        t.unresolved("明日方舟", "早班"), t.unresolved_undone("终末地", "早班"), t.unresolved_settings("终末地", "早班"),
        t.unresolved_head("明日方舟", "早班", "补跑也没成", "开始唤醒", "https://gofile.io/d/xxxx"),
        t.unresolved_head("终末地", "早班", t.MAKEUP_STOPPED_PHRASE, "自动采集", ""),
        t.run_limit_stuck_body("终末地", 3, 1, "调度程序没有接受这次修改：正在运行，无法更新配置项"),
        t.unresolved_head("明日方舟", "晚班", "没补跑：这一轮已经开始干活（打过关），再跑一遍会再吃一份理智药", "开始唤醒", ""),
        t.unresolved_head("终末地", "早班", "补跑没能开跑（找不到终末地的母本）", "基质刷取（背包满了）", ""),
        t.unresolved_head("明日方舟", "晚班", "没补跑：补跑一天只有一次，今天的已经用过了", "", ""),
        t.unresolved_head("终末地", "早班", "没补跑：没等到补跑就过了零点，补跑只补当天的", "送礼", ""),
        t.unresolved_undone_head("明日方舟", "早班", "基建换班", "https://gofile.io/d/xxxx"),
        t.unresolved_settings_head("终末地", "早班", "自动囤货的设置", "https://gofile.io/d/xxxx"),
        t.unverified_alarm("终末地", "早班", 1),
        t.unverified_alarm_head("终末地", "早班", "赠送干员礼物、基建任务", t.maaend_unverified_why(["赠送干员礼物"], ["基建任务"]), "https://gofile.io/d/xxxx"),
        t.maaend_unverified_why(["装备制造"], []), t.maaend_unverified_why([], ["基建任务"]),
        t.retry_outcome(["基建任务", "选剑演武"], "10:35（东京 11:35）开始的", ["基建任务"], ["选剑演武"]),
        t.retry_outcome(["装备制造", "转交委托"], "10:35（东京 11:35）开始的", [], ["装备制造", "转交委托"]),
        t.unverified_trail_lines([("装备制造", "终末地自己检查画面没过，把后面的任务全停了，这一项没做成")]),
        t.makeup_restore_failed_body(r"D:\ark\automas\data\x\Default\ConfigFile\mxu-MaaEnd.json", r"C:\ProgramData\ark-relay\state\makeup\narrow.json"),
        t.relay_error_body("ark.service", "ConnectionRefusedError: [WinError 10061]", "21:21"), t.relay_error_body("ark.report", "日报没发出去", "10:47"),
        t.relay_error_recurred("20261005151027"), t.relay_error_recurred(""),
        t.relay_error_recurred_body("ark.banners", "库街区官方资讯里没找到 3.7 版本资讯帖", "21:47", "库街区官方资讯翻得不够多页，找不到当期版本资讯帖"),
        t.relay_faults_section([{"where": "ark.banners", "line": "官方图转 PNG 失败，原样交给系统 OCR", "count": 3, "level": "WARNING", "fixed_in": "20261005151027", "pushed": 3},
                                {"where": "ark.report", "line": "日报没发出去", "count": 1, "level": "ERROR", "pushed": 1},
                                {"where": "ark.engine", "line": "处理运行记录失败", "count": 2, "level": "ERROR", "pushed": 1},
                                {"where": "ark.notify", "line": "x", "count": 1, "level": "ERROR"}]),
        t.relay_errors_merged(t.RELAY_ERROR, 3), t.hand_fixed_note("12:05"), t.skland_multi_role_body(["1234567", "7654321"]),
        t.relay_error_line("ark.report", "日报没发出去", "21:21:05 起共 3 次，最后一次 21:25:10"),
        t.relay_error_body("ark.maintenance", "维护公告：终末地 官方公告取不到（官网：<urlopen error [Errno 11001] getaddrinfo failed>），这次不知道它有没有停服维护", "05:20:16"),
        t.relay_error_line("ark.service", "Traceback: KeyError 'x'", "09:00:01"),
        t.format_fault_reason("关游戏失败 ｜ taskkill /F /IM Endfield.exe returned non-zero exit status 128"),
        t.format_fault_reason("官方数据返回异常 ｜ HTTP/1.1 502 Bad Gateway"),
        t.relay_error_body("ark.service", "中继更新出错", "09:20:01"),
        t.relay_error_line("ark.banners", "官方图转 PNG 失败，原样交给系统 OCR", "21:47:01", "20261005151027", "游戏机缺读图组件，官方长图读不了"),
        t.automas_contract_body("v5.7.0-beta.3", ["中继读不到方舟的关卡设置（关卡一栏里找不到），开跑前查关卡、明日安排、手机上显示和修改关卡都不对了"]),
        t.selfcheck_failed_body(11, [("读得到每个程序是怎么启动的（系统自带的那条路）", "读不到"), ("调度程序的开机任务计划还在", "退出码 1")]),
        t.shiftcheck_summary("晚班", 4, [], []),
        t.shiftcheck_summary("早班", 4, [(t.SHIFTCHECK_ANNIHILATION, t.annihilation_off_body("明日方舟 · 剿灭")), (t.SHIFTCHECK_TEST_WINDOW, t.shiftcheck_test_window_on("2026-10-11 09:12:00"))],
                             [(t.SHIFTCHECK_ANNIHILATION, t.SHIFTCHECK_ANNIHILATION_UNREAD)], [(t.SHIFTCHECK_SKIP, t.SHIFTCHECK_SKIP_ON), (t.SHIFTCHECK_DEBUG, t.shiftcheck_debug_on("2026-10-11 20:50"))]),
        t.shiftcheck_summary("晚班", 4, [], [], [(t.SHIFTCHECK_SKIP, t.SHIFTCHECK_SKIP_ON)]),
        t.shiftcheck_summary("早班", 4, [(t.SHIFTCHECK_SKIP, t.SHIFTCHECK_STATE_UNREAD)], []),
        t.shiftcheck_test_window_on(""), t.shiftcheck_broken("晚班"),
        t.okww_untranslated_alarm_body("凝素领域"), t.okww_untranslated_alarm_body("世界 Boss", "连接或读写超时"),
        t.okww_untranslated_reason("凝素领域"), t.okww_untranslated_reason("无音区", "完全没见过的错"), t.okww_untranslated_reason("模拟领域", "", "连接或读写超时"),
        t.collect_second_round(["采集协议纹石（路线2）"]),
        *(t.collect_retry_ahead(["采集血菌", "采集协议纹石（路线2）"], st) for st in ("ahead", "debug", "spent")),
        t.gamelog_unknown_errors("鸣潮"), t.gamelog_unknown_errors_body("鸣潮", "09:12", 2), t.gamelog_unknown_errors_body("终末地", "", 1),
        t.collect_retry_body(["路线16"], ["路线15"], [], ""),
        t.collect_blocked_check("路线10：重红柱状菌"), t.collect_blocked_row(["路线10：重红柱状菌"]),
        t.collect_blocked_row(["路线10：重红柱状菌"], again=True), t.collect_blocked_row(["路线10：重红柱状菌"], first=True),
        t.collect_recurrent_body(["路线15：红矛叶"]), t.evidence_saved_body("MaaEnd", "09-11 10:18", 3, "https://example.cos.ap-shanghai.myqcloud.com/x/index.html"),
        t.patches(3), t.unconfirmed("预更新", 2), t.failed("MaaEnd"), t.self_healed("OK-WW"),
        t.cant_enter("MaaEnd"), t.missing(t.not_run("早班")), t.missing(t.not_run_in("OK-WW", "早班")), t.healed_after_update("OK-WW"),
        t.restart_was_last("游戏更新成功，即将重启任务", "09:18"), t.restart_was_last("", "09:18"), t.makeup_passed("明日方舟", "早班"),
        t.stage_gate("早班"), t.stage_gate_warn("早班"),
        t.stage_gate_warn_body("早班", "12-17", t.stage_why("no_task", "12-17")), t.stage_refused("12-17", t.stage_why("no_task", "12-17")),
        *(t.stage_why(c, "12-17-1", "12", h) for c in ("no_chapter", "bad_difficulty", "no_reopen", "no_difficulty") for h in (True, False)),
        *(t.stage_gate_body("12-17", t.stage_why("no_task", "12-17"), v) for v in (True, False, None)),
        t.stage_gate_report([("早班", "12-17", t.stage_why("no_task", "12-17"))]),
        t.maa_sanity_short_body(17, 25, "09:02"),
        t.maa_rejected_line(t.maa_config_rejected("理智作战", "序列化失败", "1-7")),
        t.makeup_config_rejected(t.maa_config_rejected("理智作战", "序列化失败", "1-7")), t.makeup_config_rejected(t.maa_config_rejected("", "添加任务失败", "")),
        t.makeup_no_fight("基建换班"), t.makeup_unsure("MAA 在完成任务前中止"), t.makeup_only_gathering("10:24"), t.makeup_only_gathering(""),
        t.cant_enter_body("MaaEnd", 3, False, "官方公告：今天 10:00「雪凇幽梦」版本更新", 30), t.cant_enter_body("MaaEnd", 3, True, "", 30),
        t.failed_body_head(3), t.rerun_body(["OK-WW"]), t.watch_lost_body(), t.automas_down_body(4), t.automas_boot_down_body(),
        t.preupdate_unconfirmed_tail(), t.missed_queue_body(30), t.missed_item_body(["MAA"], "OK-WW", 75),
        t.config_skip_body("终末地", t.config_skip_why("未找到终末地官方启动器, 请选择鹰角官方启动器 Launcher.exe 或 Games.exe！"), "10-16 09:34（东京 10:34）", "早班"),
        t.config_skip_body("终末地", t.config_skip_why("未完成URL配置, 请检查"), "09:34", ""),
        t.attempt_timeout("鸣潮", "OK-WW"), t.shift_overrun("早班"), t.shift_no_result("早班"), t.maaend_watch_blind_body(10),
        t.maa_start_stuck_body("09:03", 5, 69, True, "", 5), t.maa_start_stuck_body("09:03", 25, 0, True, "", 5), t.maa_start_stuck_body("09:03", 5, 69, False, "退出码 128", 5),
        t.maaend_stuck_body(t.maaend_crash_reason("0xc0000005"), True, ""), t.maaend_stuck_body(t.maaend_crash_reason(""), False, "退出码 128"),
        t.maaend_stuck_body(t.maaend_plugin_gone_reason(60), True, ""), t.maaend_stuck_body(t.maaend_plugin_gone_reason(60), True, "", ["agent\\go-service.exe"]),
        t.maaend_stuck_body(t.maaend_stall_reason(10, "15:30:03"), False, "结束命令 30 秒没返回"),
        t.maaend_stuck_body(t.maaend_agreement_reason(), True, ""), t.maaend_stuck_body(t.maaend_logged_out_reason(), True, ""),
        t.estop_farm_left_body("", "MAA、OK-WW"), t.estop_not_clean_body("鸣潮；AUTO-MAS 还记着有任务在跑：早班", "MAA", ""),
        t.echo_farm_game_left(["鸣潮（读不到正在运行的程序列表，查不到它还开没开着）"]), t.echo_farm_no_claim_left(r"C:\ProgramData\ark-okww-farm.no-claim"),
        t.echo_farm_boss_not_back(True), t.echo_farm_boss_not_back(False), t.okww_autostart_not_restored(True), t.okww_autostart_not_restored(False),
        t.skip_restore_failed("早班", "写不进队列设置"), t.makeup_restore_skipped(""), t.makeup_restore_skipped("读不出母本"),
        t.essence_followup_failed(169, "读写母本失败"),
    ]


# ------------------------------------------------------------ 1. texts gate & wording

def _part_texts_gate():
    """通知文案与命名总闸门：全常量/对照表/用户可见中文过 plain()，零写死标题，文案口径与代码一致。"""
    from ark_relay.core import ledger as core, texts
    from ark_relay.features import annihilation, evidence as _ev, outcome as collector_okww, weeklyboss

    relay_py = sorted(p for p in (RELAY_ROOT / "ark_relay").rglob("*.py") if "okww_files" not in p.parts) \
        + [RELAY_ROOT / "service.py", RELAY_ROOT / "boot_stages.py"]

    check("text_samples() 全过 plain()", [s[:40] for s in text_samples() if texts.plain(s)], [])

    word_lists = {"VAGUE", "JARGON", "ALLOWED_WORDS", "_THEIR_TERMS"}
    const_bad, const_n = [], 0
    for name, val in vars(texts).items():
        if name.startswith("__") or name in word_lists:
            continue
        vals = ([val] if isinstance(val, str)
                else [x for x in val if isinstance(x, str)] if isinstance(val, (tuple, list, set, frozenset))
                else [x for x in val.values() if isinstance(x, str)] if isinstance(val, dict) else [])
        for v in vals:
            const_n += 1
            if texts.plain(v):
                const_bad.append(f"{name}: {v[:30]!r} {texts.plain(v)}")
    check("每个模块常量都过 plain()", (const_bad, const_n >= 150), ([], True))

    loggers: set[str] = set()
    for f in relay_py:
        loggers |= set(re.findall(r"""getLogger\(\s*["'](ark(?:\.[\w.]+)?)["']""", f.read_text(encoding="utf-8")))
    check("全部 logger 均登记在 _RELAY_PARTS", (len(loggers) >= 40, sorted(loggers - set(texts._RELAY_PARTS))), (True, []))

    tables = (core._KIND_NOTE.values(), collector_okww._OKWW_TASK_ZH.values(), collector_okww._OKWW_EXC_ZH.values(),
              (zh for _, zh in collector_okww._OKWW_MSG_ZH),
              (annihilation.GardenGate.NAME, annihilation.WeeklyGate.NAME, weeklyboss.WeeklyBossGate.NAME))
    check("各处中文对照表均过 plain()", [s[:40] for tb in tables for s in tb if texts.plain(s)], [])

    han = re.compile(r"[\u4e00-\u9fff]")
    hedge_only = [v for v in texts.VAGUE if v not in ("未知错误", "这一步", "有问题", "出错")] + list(texts.JARGON)
    vague_hits, scanned = [], 0
    for f in relay_py:
        if f.name in ("statestore.py", "desktop.py"):
            continue
        tree = ast.parse(f.read_text(encoding="utf-8"))
        skip: set[int] = set()
        for n in ast.walk(tree):
            if (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                    and n.func.attr in ("info", "warning", "error", "exception", "debug", "critical")):
                skip.update(id(c) for c in ast.walk(n))
            if isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant):
                skip.add(id(n.value))
        for n in ast.walk(tree):
            if id(n) in skip or not isinstance(n, ast.Constant) or not isinstance(n.value, str) or not han.search(n.value):
                continue
            scanned += 1
            if f.name == "texts.py" and (n.value in texts.VAGUE or n.value in texts.JARGON):
                continue
            val = n.value
            for term in texts._THEIR_TERMS:
                val = val.replace(term, " ")
            for v in hedge_only:
                if v in val:
                    vague_hits.append(f"{f.name}:{n.lineno} 「{v}」 {val[:50]!r}")
    check("用户可见中文无含糊词与工程术语", (vague_hits, scanned >= 300), ([], True))

    hardcoded = [
        f"{f.name}:{i}" for f in relay_py if f.name != "texts.py"
        for i, ln in enumerate(f.read_text(encoding="utf-8").splitlines(), 1)
        if not ln.strip().startswith("#") and re.search(r'notifier\.send(?:_group)?\(\s*f?"', ln)
    ]
    check("全仓无写死通知标题", (hardcoded, len(relay_py) >= 20), ([], True))

    check("plain() 判别基线", (
        texts.plain("FarmEchoTask 抛 WaitFailedException"),
        texts.plain("周本：这一步出错"),
        texts.plain("MaaEnd 已更新：v2.28.0-beta.1 → v2.28.0-beta.2"),
        texts.plain(r"只更新了反作弊组件，文件位于 AntiCheatExpert\pld.dat"),
        texts.plain("旧日志 maafw.bak.log.gz变成压缩的了，file_ops.rs也改了"),
        [bool(texts.plain(x)) for x in ("看 file.ops", "参见 readme.rst")],
    ), (["英文「FarmEchoTask」", "英文「WaitFailedException」"], ["模糊词「这一步」", "模糊词「出错」"],
        [], [], [], [True, True]))

    # 文案口径对齐代码常量与文档
    keeper_ast = ast.parse((RELAY_ROOT / "ark_relay/features/automas_keeper.py").read_text(encoding="utf-8"))
    kconst = {t.id: n.value.value for n in keeper_ast.body if isinstance(n, ast.Assign)
              for t in n.targets if isinstance(t, ast.Name) and isinstance(n.value, ast.Constant)}
    b_down = texts.automas_boot_down_body()
    check("AUTO-MAS 开机没起来文案与常量一致",
          (kconst["REVIVE_FIRST_WAIT"], "3 分钟后" in b_down, "翻倍" in b_down, "每 3 分钟" in b_down,
           f"连拉 {kconst['REVIVE_ALERT_AFTER']} 次" in b_down), (180, True, True, False, True))
    b_err = texts.relay_error_body("ark.selfcheck", "开机自检 ✗ 调度程序的后台程序在跑", "16:14")
    check("中继报错结尾不打包票", ("不代表脚本没跑" in b_err, b_err.endswith("已交给我们这边去修。")), (False, True))
    b_stuck = texts.maaend_stuck_body(texts.maaend_plugin_gone_reason(60), True, "", [r"agent\go-service.exe"])
    b_stuck_ok = texts.maaend_stuck_body(texts.maaend_plugin_gone_reason(60), True, "")
    check("MaaEnd 卡死插件文案", ("和它还开着的插件" in b_stuck, r"agent\go-service.exe" in b_stuck and "没结束掉" in b_stuck,
                                  "已结束 MaaEnd 和它还开着的插件" in b_stuck_ok), (False, True, True))
    check("证据包推送末尾带下载页",
          texts.evidence_saved_body("MaaEnd", "09-11 10:18", 3, "https://x/i.html").endswith("下载页：https://x/i.html"), True)
    doc = (RELAY_ROOT.parent / "docs" / "NOTIFICATIONS.md").read_text(encoding="utf-8")
    check("NOTIFICATIONS.md 含终末地标题", all(f"\n| {getattr(texts, k)} | " in doc for k in ("MAAEND_MIGRATED", "MAAEND_WATCH_BLIND")), True)
    b_sc = texts.selfcheck_failed_body(11, [("调度程序的开机任务计划还在", "退出码 1")])
    check("开机自检分轻重", ("后果：这一班跑不了" in b_sc, "重的" in b_sc and "轻的" in b_sc), (False, True))

    # 英文报错翻译、去盲盒、上游钉死文件名放行
    err_cases = [
        ("维护公告：终末地 官方公告取不到（官网：<urlopen error [Errno 11001] getaddrinfo failed>），这次不知道它有没有停服维护", "域名解析失败"),
        ("卡池信息这次没取到 ｜ TimeoutError: The read operation timed out", "连接或读写超时"),
        ("发到手机信箱没成 ｜ ConnectionResetError: [WinError 10054] An existing connection was forcibly closed", "中途断开"),
        ("调度程序的设置没写进去 ｜ PermissionError: [WinError 32] The process cannot access the file because it is being used by another process", "文件正被其他程序占用"),
        ("状态没存上 ｜ PermissionError: [Errno 13] Permission denied: 'state.json'", "没有权限读写"),
        ("公告取不到（HTTP Error 503: Service Unavailable）", "状态码 503"),
        ("读不到脚本设置 ｜ FileNotFoundError: [WinError 2] The system cannot find the file specified", "找不到要用的文件"),
        ("森空岛的回答读不出 ｜ JSONDecodeError: Expecting value: line 1 column 1 (char 0)", "数据格式是坏的"),
        ("官网取不到 ｜ SSLError: [SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed", "加密连接没建立起来"),
        ("公告取不到 ｜ URLError: <urlopen error [WinError 10065] A socket operation was attempted>", "网络请求没发出去"),
    ]
    for what, want in err_cases:
        body = texts.relay_error_body("ark.maintenance", what, "05:20:16")
        check(f"报错翻译 {want}", (want in body, texts.plain(body), any(w in body for w in ("urlopen", "Error", "WinError", "Errno"))), (True, [], False))
    check("占用优先于权限 & 分隔符前缀保留 & 去盲盒", (
        "没有权限" in texts.relay_error_body("ark.config", err_cases[3][0], ""),
        "官方公告取不到" in texts.relay_error_body("ark.maintenance", err_cases[0][0], ""),
        "卡池信息这次没取到" in texts.relay_error_body("ark.banners", err_cases[1][0], ""),
        "读取数据时缺少必要内容" in texts.relay_error_body("ark.service", "Traceback: KeyError 'x'", "09:00:01"),
        not hasattr(texts, "RELAY_ERROR_UNREAD"),
    ), (False, False, True, True, True))
    for pin_name in ("MaaEnd 导出（MXU file_ops.rs）", "MAA 生成日志压缩包（IssueReportUserControlModel.cs）", "OK-WW 导出日志（diagnostics.py）"):
        said = f"上游导出代码变了：{pin_name}"
        b = texts.relay_error_body("ark.service", said, "09:09:46")
        check(f"PIN 放行 {pin_name[:16]}", (texts.plain(said), f"它说：{said}" in b, texts.plain(b)), ([], True, []))
    jb = texts.relay_error_body("ark.service", "AUTO-MAS 拉起后 45 秒内接口仍不通", "21:21")
    check("中文术语规整 & 合并/复发原因", (
        "它说：AUTO-MAS 启动后 45 秒内数据入口仍不通" in jb and not texts.plain(jb),
        "域名解析失败" in texts.relay_error_line("ark.maintenance", err_cases[0][0], "05:20 起共 5 次"),
        "连接或读写超时" in texts.relay_error_recurred_body("ark.banners", err_cases[1][0], "21:47:01", "游戏机缺读图组件"),
        "它说：日报没发出去" in texts.relay_error_body("ark.report", "日报没发出去", "10:47"),
    ), (True, True, True, True))


# ------------------------------------------------------------ 2. structured faults & strict plain()

def _part_texts_faults_and_plain():
    """源头活异常 fault_from_exc、errwatch 透传、HTTP/退出码精准分类与严格 plain() 防穿透回归。"""
    from ark_relay.core import texts
    from ark_relay.features import errwatch

    class _FakeResp:
        def __init__(self, code): self.status_code = code

    class _FakeReqHTTP(Exception):
        def __init__(self, code): super().__init__(f"{code} Bad Gateway"); self.response = _FakeResp(code)

    class _FakeAioHTTP(Exception):
        def __init__(self, status): super().__init__(f"{status}, message='Internal Server Error'"); self.status = status

    class _ReqHTTPError(Exception):
        def __init__(self, msg): super().__init__(msg); self.response = None

    class _CustomErr(Exception):
        pass

    pe32 = PermissionError(13, "locked", "state.json")
    pe32.winerror = 32
    for exc, want_code, want_sub in (
        (urllib.error.HTTPError("https://cos.example.com/a", 503, "Service Unavailable", {}, None), "http_error", "状态码 503"),
        (_FakeReqHTTP(502), "http_error", "状态码 502"),
        (_FakeAioHTTP(500), "http_error", "状态码 500"),
        (pe32, "file_locked", "文件正被其他程序占用"),
        (PermissionError(13, "denied", "cfg.json"), "permission_denied", "没有权限读写"),
        (FileNotFoundError(2, "missing", "QueueConfig.json"), "file_not_found", "QueueConfig.json"),
        (subprocess.CalledProcessError(128, ["git", "pull"]), "process_exit", "退出码 128"),
        (subprocess.TimeoutExpired(["pwsh"], 30), "timeout", "连接或读写超时"),
        (urllib.error.URLError(socket.gaierror(11001, "getaddrinfo failed")), "dns_failed", "域名解析失败"),
        (ConnectionResetError(10054, "reset"), "conn_reset", "中途断开"),
        (json.JSONDecodeError("Expecting value", "", 0), "bad_json", "数据格式是坏的"),
        (KeyError("stage"), "key_error", "读取数据时缺少必要内容"),
        (ValueError("bad"), "value_error", "数据数值或格式不对"),
    ):
        f = texts.fault_from_exc(exc)
        out = texts.format_fault_reason("拉取配置失败", fault=f)
        check(f"fault_from_exc {want_code}", (f["code"], want_sub in out, "拉取配置失败——" in out, texts.plain(out)),
              (want_code, True, True, []))
    check("fault_from_exc 边界优先级", (
        "没有权限" in texts.format_fault_reason("写配置失败", fault=texts.fault_from_exc(pe32)),
        texts.fault_from_exc(_ReqHTTPError("502 Server Error: Bad Gateway")),
        texts.fault_from_exc(urllib.error.HTTPError("https://x", 302, "Found", {}, None)),
        texts.fault_from_exc(_CustomErr("WinError 193: %1 is not a valid Win32 application")),
        texts.fault_from_exc(_CustomErr("[Errno 13] Permission denied: '/Library/Logs/ark-relay/relay.log'")),
        texts.fault_from_exc(FileNotFoundError(2, "missing", "/Users/herclyon/Money/手机迁移/dsh_web/redmi_adb.py")),
    ), (False, {"code": "http_error", "http": 502}, {"code": "net_error"},
        {"code": "os_error", "winerror": 193},
        {"code": "permission_denied", "errno": 13, "file": "/Library/Logs/ark-relay/relay.log"},
        {"code": "file_not_found", "errno": 2, "file": "/Users/herclyon/Money/手机迁移/dsh_web/redmi_adb.py"}))

    h = errwatch.ErrorKindAlert(None, state_dir=tmpdir("ew-fault-"), known={})
    try:
        try:
            raise _FakeReqHTTP(502)
        except _FakeReqHTTP:
            rec_http = logging.LogRecord("ark.banners", logging.ERROR, __file__, 1, "拉取活动失败", None, sys.exc_info())
        item_http = h._item(rec_http, "sig-http", "2026-11-28 09:05:00")
        try:
            raise subprocess.CalledProcessError(128, ["git", "pull"])
        except subprocess.CalledProcessError:
            rec_cmd = logging.LogRecord("ark.service", logging.ERROR, __file__, 1, "同步仓库失败", None, sys.exc_info())
        item_cmd = h._item(rec_cmd, "sig-cmd", "2026-11-28 09:05:05")
        _, b_http = errwatch.render(item_http)
        _, b_mrg = errwatch.merge([item_http, item_cmd])
        _, b_leg = errwatch.render({"title": texts.RELAY_ERROR, "where": "ark.banners",
                                    "line": "拉取失败 ｜ HTTP Error 503: Service Unavailable",
                                    "first": "2026-11-28 09:00:00", "last": "2026-11-28 09:00:00", "n": 1})
        check("errwatch 活异常透传与旧队列兼容", (
            item_http.get("fault"), "状态码 502" in b_http and not texts.plain(b_http),
            "状态码 502" in b_mrg and "退出码 128" in b_mrg and not texts.plain(b_mrg),
            "状态码 503" in b_leg and not texts.plain(b_leg),
        ), ({"code": "http_error", "http": 502}, True, True, True))
    finally:
        h.close()

    # HTTP 客户端报错 & <400 隔离
    for raw, code, keep_prefix in (
        ("拉取活动失败 ｜ requests.exceptions.HTTPError: 502 Server Error: Bad Gateway for url: https://cos.example.com/api/v1", 502, True),
        ("下载更新失败：HTTPError: 403 Client Error: Forbidden for url: https://cos.example.com/manifest.json", 403, False),
        ("pwsh 调接口失败 ｜ System.Net.Http.HttpRequestException: Response status code does not indicate success: 502 (Bad Gateway).", 502, False),
        ("拉取失败 ｜ Invoke-RestMethod: Response status code does not indicate success: 503 (Service Unavailable).", 503, True),
        ("curl 下载失败 ｜ curl: (22) The requested URL returned error: 503", 503, False),
        ("拉取失败 ｜ httpx.HTTPStatusError: Server error '502 Bad Gateway' for url 'https://cos.example.com/api'", 502, True),
        ("拉取失败 ｜ aiohttp.client_exceptions.ClientResponseError: 500, message='Internal Server Error', url='https://cos.example.com/api'", 500, True),
        ("拉取失败 ｜ {\"httpStatus\": 502}", 502, True),
        ("拉取超时 ｜ status_code=524 Cloudflare", 524, True),
        ("拉取失败 ｜ HTTP/2 429 Too Many Requests", 429, True),
    ):
        r, out = texts.classify_fault(raw), texts.format_fault_reason(raw)
        check(f"HTTP {code}", (r.code, r.http, r.exit_code, f"状态码 {code}" in out, "——" in out, texts.plain(out)),
              (texts.ErrorCode.HTTP_ERROR, code, None, True, keep_prefix, []))
    check("HTTP 200 不抢占真实异常，200+503 取 503", (
        texts.classify_fault("解析接口数据失败 ｜ HTTP/1.1 200 OK, JSONDecodeError: Expecting value").code,
        texts.classify_fault("解析失败 ｜ HTTP/1.1 200 OK KeyError: 'data'").code,
        texts.classify_fault("上游转发失败 ｜ HTTP/1.1 200 OK -> HTTP/1.1 503 Service Unavailable").http,
    ), (texts.ErrorCode.BAD_JSON, texts.ErrorCode.KEY_ERROR, 503))

    # 退出码与非退出码隔离
    for raw, code in (
        ("CalledProcessError: Command '['git', 'pull']' returned non-zero exit status 128.", 128),
        ("任务执行失败 ｜ returncode=255", 255),
        ("脚本失败 退出码-1073741819 RuntimeError: crash", -1073741819),
        ("同步失败 ｜ exit_status-127", 127),
        ("exit status 0xc0000005", "0xc0000005"),
        ("waitpid failed: status=127", 127),
        ("PowerShell script failed with EXIT\tSTATUS 255", 255),
    ):
        r, out = texts.classify_fault(raw), texts.format_fault_reason(raw)
        check(f"退出码 {code}", (r.code, r.exit_code, f"退出码 {code}" in out, texts.plain(out)),
              (texts.ErrorCode.PROCESS_EXIT, code, True, []))
    for raw, want_code in (
        ("任务记录 MaaEnd exited 2026-11-28 ValueError: parse failed", texts.ErrorCode.VALUE_ERROR),
        ("同步状态失败 ｜ exited 09:30:00 ValueError: bad", texts.ErrorCode.VALUE_ERROR),
        ("脚本失败 rc=1.5 ValueError: bad", texts.ErrorCode.VALUE_ERROR),
        ("终末地版本校验失败 ｜ MaaEnd v2.34.0-rc-2 ValueError: bad", texts.ErrorCode.VALUE_ERROR),
        ("exit status 0 ValueError: bad", texts.ErrorCode.VALUE_ERROR),
        ("pwsh 运行完成 ｜ exit_code=0x00000000 JSONDecodeError: Expecting value", texts.ErrorCode.BAD_JSON),
        ("测试版本 RC 1 校验失败 ｜ KeyError: 'x'", texts.ErrorCode.KEY_ERROR),
    ):
        r = texts.classify_fault(raw)
        check(f"不误判退出码 {raw[:24]}", (r.code, r.exit_code, r.hex_code), (want_code, None, ""))
    url_hex = "拉取 https://cos.example.com/obj/0x12345678.bin 失败 ｜ TimeoutError: timed out"
    check("rc=1 保留、URL 0x 不误判、模糊词规整", (
        [texts.classify_fault(s).exit_code for s in ("命令失败 rc=1", "命令失败 rc: 1", "命令失败 rc 1")],
        texts.classify_fault(url_hex).code, texts.classify_fault(url_hex).hex_code,
        texts.format_fault_reason("可能，大概，落盘失败"),
        texts.format_fault_reason("中继更新出错"),
        "系统调用失败（系统错误码 128）" in texts.format_fault_reason("OSError: [WinError 128] No child"),
    ), ([1, 1, 1], texts.ErrorCode.TIMEOUT, "", "程序发生运行异常，原文已记日志", "中继更新失败", True))

    # URL / Unix / Windows 路径放行与尾随/英文异常防穿透
    cos_url = "https://bucket-123.cos.ap-shanghai.myqcloud.com/a.json?q-header-list=host;x-cos-date&q-sign-algorithm=sha1"
    cos_out = texts.format_fault_reason(f"拉取 {cos_url} 失败 ｜ TimeoutError")
    check("COS 预签名 URL 完整保留", (cos_url in cos_out, "; &" in cos_out, texts.plain(cos_out)), (True, False, []))
    for ok_msg in (
        "查看 https://api.bilibili.com/x/web-interface/view?bvid=BV1xx&fields=title,pubdate 失败",
        "查看 https://prts.wiki/w/Arknights_(game)", "访问 http://[::1]:36163/api 失败",
        "检查 /opt/homebrew/Cellar/python@3.15/3.15.2/bin/python3 失败",
        "读取 logs/error/2026-11-28.log 失败", "检查 /Users/herclyon/Money/手机迁移/dsh_web/redmi_adb.py 失败",
        r"打开 'C:\Program Files\Node.js Runtime\node.exe' 失败",
        r"启动 C:\Program Files (x86)\AUTO-MAS\AUTO-MAS.exe 失败",
        r"读取 \\fileserver\共享 文件夹\日志\err.log 失败",
        "任务于 2026-11-28T20:45:00+08:00 失败", "升级 v2.28.0-beta.1 到 v3.15.2-RC1", "程序崩溃 0xc0000005",
    ):
        check(f"合规文本放行 {ok_msg[:30]}", texts.plain(ok_msg), [])
    for leak, want_code in (
        ("拉取 https://cos.example.com/a.json:PermissionError", texts.ErrorCode.PERMISSION_DENIED),
        ("拉取 https://cos.example.com/a.json,HTTP/1.1 503 Service Unavailable", texts.ErrorCode.HTTP_ERROR),
        ("拉取 https://cos.example.com/a.json;SSLError", texts.ErrorCode.SSL_ERROR),
        ("拉取 https://cos.example.com/a.json(TimeoutError)", texts.ErrorCode.TIMEOUT),
        (r"打开 C:\ark\readme ConnectionReset logs\a.log", texts.ErrorCode.CONN_RESET),
        (r"打开 C:\ark\readme AccessDenied logs\a.log", texts.ErrorCode.PERMISSION_DENIED),
        ("抛出 JSONDecodeError/config.json", texts.ErrorCode.BAD_JSON),
        ("抛出 ReadTimeoutError/a.json", texts.ErrorCode.TIMEOUT),
        ("抛出 NameResolutionError/a.json", texts.ErrorCode.DNS_FAILED),
        (r"读取 'C:\ark\a.json JSONDecodeError' 失败", texts.ErrorCode.BAD_JSON),
        ("升级到 v1.2.3-JSONDecodeError 失败", texts.ErrorCode.BAD_JSON),
        ("调用 ptr->value 失败", texts.ErrorCode.UNKNOWN),
    ):
        body = texts.relay_error_body("ark.service", leak, "09:00:00")
        check(f"防穿透拦截 {leak[:30]}", (bool(texts.plain(leak)), "它说：" in body, texts.classify_fault(leak).code, texts.plain(body)),
              (True, False, want_code, []))


# ------------------------------------------------------------ 3. USER-SWITCHES contract

def _part_user_switches_contract():
    """USER-SWITCHES.txt 完整性、stagegate 不擅自踢队列、D210 全仓零限流/压错常量。"""
    from ark_relay.features import stagegate

    list_file = RELAY_ROOT / "USER-SWITCHES.txt"
    require("relay/USER-SWITCHES.txt 存在", list_file.is_file())
    rows = [ln.strip() for ln in list_file.read_text(encoding="utf-8").splitlines()
            if ln.strip() and not ln.strip().startswith("#")]
    check("USER-SWITCHES.txt 非空", len(rows) >= 5, True)

    bad_rows: list[str] = []
    date_re = re.compile(r"\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}")
    for i, line in enumerate(rows, 1):
        cols = [c.strip() for c in line.split("|")]
        if len(cols) < 5 or ":" not in cols[0]:
            bad_rows.append(f"#{i}: 列数/格式不对 {line[:40]}")
            continue
        rel_file = cols[0].split(":", 1)[0]
        if rel_file != "ark_relay/features/okww_files/ark_overrides.py" and not (RELAY_ROOT / rel_file).is_file():
            bad_rows.append(f"#{i}: 文件不存在 {rel_file}")
        if "「" not in cols[2] or "」" not in cols[2]:
            bad_rows.append(f"#{i}: 缺少「用户原话」")
        if not date_re.search(cols[3]):
            bad_rows.append(f"#{i}: 缺少时间戳 YYYY-MM-DD HH:MM")
        if not re.match(r"^verdict:\s*(task-switch|normal-state\s*-\s*not-a-fault|fixed\s+[0-9a-f]{7,})", cols[4]):
            bad_rows.append(f"#{i}: 非法 verdict {cols[4][:40]}")
    check("USER-SWITCHES.txt 每行格式/路径/原话/verdict 合规", bad_rows, [])
    check("stagegate.PULL_FROM_QUEUE 默认关闭（不擅自踢队列）", stagegate.PULL_FROM_QUEUE, False)

    # D210: 禁止任何限流/压错常量名重新混入生产代码
    ban_re = re.compile(r"^\s*(?:MAX_PER_(?:HOUR|DAY)|RATE_LIMIT|MAX_(?:PUSH|ALERT|ALARM)|SOFT_FAIL|SUPPRESS_ALARM)\s*=", re.M)
    ban_hits = [
        p.relative_to(RELAY_ROOT).as_posix()
        for p in sorted((RELAY_ROOT / "ark_relay").rglob("*.py"))
        if ban_re.search(p.read_text(encoding="utf-8"))
    ]
    check("D210 生产代码零限流/压错常量", ban_hits, [])


# ------------------------------------------------------------ 4. daily format & techlog

def _part_daily_and_techlog():
    """真实三游日志解析、日报纯白名单模板、技术日志 5 段分流、跨零点红项与零模型调用。"""
    from ark_relay.core import collector, ledger as core, statestore as techlog
    from ark_relay.core.config import Config, SERVER_TZ
    from ark_relay.core.ledger import State
    from ark_relay.features import errwatch, handle, makeup, report

    fx = fx_dir(Path(__file__), "fixtures")

    def ent(run_id, script, hh, mm, dur, ok=True, **kw):
        st = datetime(2026, 9, 2, hh, mm, tzinfo=SERVER_TZ)
        e = {"run_id": run_id, "script": script, "user": "u", "ok": ok,
             "started": st.isoformat(), "finished": (st + timedelta(minutes=dur)).isoformat(),
             "duration_known": True, "transitional": False, "failed_tasks": [] if ok else ["x"],
             "raw": {}, "drops": {}, "recruits": {}, "sanity": None, "sanity_full_at": ""}
        e.update(kw)
        return e

    ww = collector.parse_okww_log(fx / "okww_sim_2026-09-02.log")
    ef = collector.parse_maaend_log(fx / "maaend_full_2026-09-01.log")
    bad_log = tmpdir() / "bad.log"
    bad_log.write_text("2026-09-02 09:18:58,791 ERROR ok.core.start_controller start_controller:waiting for game to start error 鸣潮 is not connected\n", encoding="utf-8")
    check("OK-WW 真实日志解析", (ww.get("okww_farm"), ww.get("okww_runs"), ww.get("okww_stamina_spent"),
                                 ww.get("okww_stamina_left"), ww.get("okww_runs_double"), ww.get("okww_farm_drops"),
                                 collector.parse_okww_log(bad_log).get("okww_unreachable")),
          ("模拟领域·贝币", 2, 160, 8, 2, {"贝币": 336000}, True))
    check("MaaEnd 真实日志解析", (ef.get("maaend_farm"), ef.get("maaend_farm_place"), ef.get("maaend_farm_runs"),
                                  ef.get("maaend_sanity_spent"), ef.get("maaend_farm_drops"), ef.get("sanity"), ef.get("sanity_cap")),
          ("基质刷取", "枢纽区", 2, 160, {"无暇基质": 6, "高纯基质": 4}, 74, 360))

    ww["sanity_full_at"] = "2026-09-03 08:53"
    entries = [
        ent("maa", "MAA", 9, 0, 17, raw={"stages": ["1-7"], "run_times": 10, "sanity_spent": 120, "medicine_used": 1},
            drops={"龙门币": 1440, "固源岩": 25}, recruits={"3★": 2}, sanity=0, sanity_full_at="理智将在 2026-09-03 06:07 回满"),
        ent("ww", "OK-WW", 9, 28, 13, raw=ww),
        ent("ef", "MaaEnd", 9, 42, 25, raw=ef, sanity=ef["sanity"], sanity_full_at="2026-09-02 21:00"),
        ent("bad", "OK-WW", 21, 30, 5, ok=False, failed_tasks=["OK-WW 流程产生错误"]),
    ]
    title, body = core.format_daily("2026-09-02", entries)
    blocks = [b for b in body.split("\n\n") if b.strip()]
    check("三家五行语义与失败行不进日报", (
        len(blocks), blocks[0].splitlines()[1:], blocks[1].splitlines()[1:], blocks[2].splitlines()[1:],
        any(w in body for w in ("❌", "没跑成", "没证据", "体力不够")),
        title.endswith("今日日报") and "全绿" not in title,
        core.daily_footnote(entries), core.daily_footnote(entries[:2]),
    ), (3,
        ["· 做了　刷 1-7 ×10", "· 消耗　理智 120，吃药 1", "· 产出　龙门币×1440 固源岩×25",
         "· 剩余　理智 0，次日 06:07 回满（东京 07:07）", "· 备注　公招 3★×2"],
        ["· 做了　刷 模拟领域·贝币 ×2（双倍）", "· 消耗　波片 160，备用体力 0", "· 产出　贝币×336000",
         "· 剩余　波片 8/240，备用 0，次日 08:53 回满（东京 09:53）", "· 备注　残象聚落（已刷满）；周本（已完成，本周已领满）"],
        ["· 做了　刷 基质刷取·枢纽区 ×2", "· 消耗　理智 160，加强剂 0", "· 产出　无暇基质×6 高纯基质×4",
         "· 剩余　理智 74/360，本日 21:00 回满（东京 22:00）", "· 备注　日常 1-5 项完成"],
        False, True, "———————\n日常：1.基建任务 2.信用点购物 3.应急理智加强剂 4.选剑演武 5.日常奖励领取", ""))

    # 作战关理智 0 / 非采集日跳过 / 剿灭连试三次合并 / 未核实项不报全绿 / 局部失败白名单 / 1-N 前缀
    nf = {"script": "MAA", "ok": True, "sanity": 0, "started": "2026-09-04T12:41:00+08:00",
          "finished": "2026-09-04T12:52:00+08:00", "raw": {}, "drops": {}, "recruits": {}}
    blk_nf = "\n".join(core._block(nf, datetime.fromisoformat(nf["finished"])))
    blk_f = "\n".join(core._block(dict(nf, raw={"stages": ["1-7"], "sanity_spent": 120}), datetime.fromisoformat(nf["finished"])))
    check("作战关理智0不印、真刷到0照印", ("只做日常" in blk_nf and "理智 0" not in blk_nf, "理智 0" in blk_f), (True, True))

    skip = ent("2026-09-13/endfield/s", "MaaEnd", 10, 2, 1, True, raw={"tasks_done": ["自动采集", "结束进程"], "maaend_collect_skipped": "周日"})
    real = ent("2026-09-13/endfield/r", "MaaEnd", 9, 37, 25, True, raw={"tasks_done": ["赠送干员礼物"], "tasks_evidence": {"赠送干员礼物": "获得 信用 ×400"}})
    t_sk, b_sk = core.format_daily("2026-09-13", [real, skip])
    check("非采集日跳过记录不列", (b_sk.count("终末地　"), "全绿" in t_sk), (1, True))

    a_rows = [ent(f"2026-09-14/arknights/a{i}", "MAA", 9, mm, dur, False, failed_tasks=["MAA 部分任务执行失败"],
                  raw={"annihilation": True, "maa_sanity_short": {"have": 17, "cost": 25}})
              for i, (mm, dur) in enumerate(((0, 2), (3, 1), (5, 1)))]
    t_an, b_an = core.format_daily("2026-09-14", [*a_rows, ent("2026-09-14/arknights/d", "MAA", 9, 7, 11, True, raw={"tasks_done": ["基建换班"]})])
    check("剿灭理智不够三次合并一行", ("全绿 ✅（有一关理智不够没打）" in t_an, b_an.count("剿灭检查"), "连试 3 次" in b_an, "09:00→09:06" in b_an),
          (True, 1, True, True))

    unv = {"run_id": "2026-11-08/endfield/1", "script": "MaaEnd", "user": "endfield", "ok": True,
           "started": "2026-11-08T09:30:00+08:00", "finished": "2026-11-08T10:20:00+08:00", "failed_tasks": [],
           "raw": {"tasks_done": ["赠送干员礼物", "日常奖励领取"], "tasks_trail_miss": 1,
                   "tasks_trail": {"赠送干员礼物": {"found": False, "unread": True}}, "tasks_evidence": {"日常奖励领取": "获得 x"}}}
    t_unv, _ = core.format_daily("2026-11-08", [unv])
    check("未核实项不报全绿", (core.day_unjudged_items([unv]), core.day_unverified_items([unv]), "今日日报" in t_unv and "全绿" not in t_unv),
          ([], [("MaaEnd", ["赠送干员礼物"])], True))

    es09 = json.loads((fx / "daily-2026-09-09.json").read_text(encoding="utf-8"))
    for e in es09:
        if (e.get("raw") or {}).get("tasks_done"):
            e["raw"]["tasks_evidence"] = {t: "获得 信用 ×400" for t in e["raw"]["tasks_done"]}
    tech09: list[str] = []
    t09, b09 = core.format_daily("2026-09-09", es09, tech=tech09)
    check("局部失败进技术日志、日报 0 失败/重试词",
          (any("据点交易" in x for x in tech09), any(w in (t09 + b09) for w in ("失败", "重试", "❌", "没跑成")), "全绿" in t09),
          (True, False, False))

    es08 = [json.loads(x) for x in (fx / "ledger-1008-maaend-two-lists.jsonl").read_text(encoding="utf-8").splitlines()]
    _, b08 = core.format_daily("2026-10-08", es08, "", "")
    _, b08_ok = core.format_daily("2026-10-08", [dict(e, ok=True, failed_tasks=[]) for e in es08], "", "")
    check("1-N 范围前缀与失败行过滤", ("09:30→10:30" not in b08, "自动采集、日常奖励领取" in b08, "日常 1-13 项完成" in b08_ok),
          (True, True, True))

    # 技术日志 5 段分流 + 重试幂等 + 临时查看不写 + 写盘失败不阻日报 + 红项跨零点 + 无模型调用
    _stub_report(report, lambda automas_dir: [{"name": "早班", "times": ["09:00"]}, {"name": "晚班", "times": ["21:30"]}])
    today = datetime.now(tz=SERVER_TZ).strftime("%Y-%m-%d")
    url = "https://ark-evidence-1.cos.ap-shanghai.myqcloud.com/MAA-21-30.zip?q-signature=abc"
    pak = r"Content\Paks\pakchunk0.pak"
    tech_re = re.compile(r"Traceback|myqcloud\.com|证据包|v\d+\.\d+\.\d+|v20\d{12}|pakchunk|重试后成功|今天中继改了什么|中继自己记下的报错|中继体检|测试跑过")
    tool_re = re.compile(r"(?<![A-Za-z])(MaaEnd|MAA|OK-WW|AUTO-MAS)(?![A-Za-z])")

    def run_row(rid, script, hhmm, mins, ok, failed=(), transitional=False, **raw):
        st = datetime.fromisoformat(f"{today}T{hhmm}:00+08:00")
        return {"run_id": f"{today}/x/{rid}", "script": script, "user": "u", "started": st.isoformat(),
                "finished": (st + timedelta(minutes=mins)).isoformat(), "ok": ok, "failed_tasks": list(failed),
                "duration_known": True, "transitional": transitional, "raw": raw}

    seeded = [
        run_row("ww1", "OK-WW", "09:00", 1, False, transitional=True, okww_restart_dialog=True, okww_client_change="patch", okww_client_files=[pak]),
        run_row("ww2", "OK-WW", "09:02", 10, True, tasks_done=["日常"]),
        run_row("ef1", "MaaEnd", "09:20", 2, False, failed=["MaaEnd 进程超时"], maaend_update_restart="v2.32.0-beta.1"),
        run_row("ef2", "MaaEnd", "09:23", 20, True, tasks_done=["赠送干员礼物"], tasks_shot=["赠送干员礼物"]),
        run_row("test", "MAA", "12:00", 5, True, tasks_done=["日常"]),
        run_row("maa", "MAA", "21:30", 3, False, failed=["基建换班"], evidence_page=url),
    ]

    def machine():
        root = tmpdir()
        sd = root / "state"
        sd.mkdir()
        e = _ReportEng(State(sd), state_dir=sd)
        _write_rows(e.state.ledger_path(today), seeded)
        (sd / "test-windows.json").write_text(json.dumps([{"since": f"{today}T11:59:00+08:00", "until": f"{today}T12:10:00+08:00"}]), encoding="utf-8")
        report.remember_change(sd, "周本领奖补回来了。", "20261011104917", day=today)
        report.remember_change(sd, "通知分三路。", "20261011104918", day=today)
        (sd / errwatch.DAY_DIR).mkdir()
        (sd / errwatch.DAY_DIR / f"{today}.json").write_text(json.dumps(
            {"k1": {"where": "ark.notify", "line": "推送重试后成功，耗时 3 秒", "count": 2, "pushed": 2, "first": f"{today} 10:00:00"}},
            ensure_ascii=False), encoding="utf-8")
        logf = root / "relay.log"
        logf.write_text(f"{today[5:]} 10:00:00 ERROR    ark.report 日报推送重试后成功\n", encoding="utf-8")
        os.environ["ARK_LOG_FILE"] = str(logf)
        return e

    at = lambda hhmm: datetime.fromisoformat(f"{today}T{hhmm}:00+08:00").astimezone(SERVER_TZ)  # noqa: E731
    tech_of = lambda e: (techlog.path_for(today, e.cfg.state_dir).read_text(encoding="utf-8")  # noqa: E731
                         if techlog.path_for(today, e.cfg.state_dir).exists() else "")

    e = machine()
    report._maybe_daily_report(e, at("22:00"))
    dt, db = e.notifier.sent[-1][:2]
    t_txt = tech_of(e)
    check("技术日志 5 段齐全且正文零技术/零工具名", (
        all(re.search(rf"^## \d\d:\d\d {re.escape(h)}$", t_txt, re.M)
            for h in ("今天中继改了什么", "中继自己记下的报错", "中继体检", "测试窗口里的记录（不计入日报）", "日报各行的证据包、版本和文件")),
        f"{today}/x/maa 证据包 {url}" in t_txt and pak in t_txt,
        tech_re.findall(db), tool_re.findall(dt + db), db.rstrip().endswith("今天中继更新了 2 次"),
        "　10m　" in db and "　20m　" in db and "12:00→" not in db,
    ), (True, True, [], [], True, True))

    e_retry = machine()
    e_retry.notifier.broken = True
    report._maybe_daily_report(e_retry, at("22:00"))
    e_retry.notifier.broken = False
    report._maybe_daily_report(e_retry, at("22:05"))
    check("重试发送不重复写技术日志", (e_retry.state.report_sent(today), tech_of(e_retry).count("今天中继改了什么")), (True, 1))

    e_tmp = machine()
    check("临时查看不写技术日志、mark=True 写", (e_tmp.send_daily_now(mark=False), tech_of(e_tmp), e_tmp.send_daily_now(mark=True), "日报各行的证据包" in tech_of(e_tmp)),
          (True, "", True, True))

    e_ro = machine()
    (e_ro.cfg.state_dir.parent / "tech").write_text("not a dir", encoding="utf-8")
    report._maybe_daily_report(e_ro, at("22:00"))
    check("技术日志写盘失败不阻日报", (len(e_ro.notifier.sent), e_ro.state.report_sent(today), e_ro.notifier.sent[-1][1] == db, e_ro.state.techlog_written(today)),
          (1, True, True, set()))

    # 没自己退出进技术日志 + 红项编号与跨零点不撞号 + 零模型调用
    t_rows: list[str] = []
    th, bh = core.format_daily(today, [run_row("ef9", "MaaEnd", "09:20", 20, True, tasks_done=["赠送干员礼物"], tasks_shot=["赠送干员礼物"], maaend_no_self_exit=1)], tech=t_rows)
    check("跑完没自己退出只进技术日志", (th.endswith("全绿 ✅"), "没自己退出" in bh, "空等 1 分钟" in t_rows[0]), (True, False, True))

    d_red = tmpdir() / "state"
    after_mid = datetime(2026, 10, 13, 0, 20, tzinfo=SERVER_TZ)
    r1 = techlog.add_red("2026-10-12", "游戏日志", ["a"], state_dir=d_red, now=after_mid)
    r2 = techlog.self_heal("ark.gamelog_errors", "自己好了", state_dir=d_red, now=after_mid)
    r3 = techlog.add_red("2026-10-12", "游戏日志", ["b"], state_dir=d_red, now=after_mid)
    joined = "".join(techlog.path_for(x, d_red).read_text(encoding="utf-8") for x in ("2026-10-12", "2026-10-13"))
    check("跨零点红项不撞号 & handled 识别", (
        len(set(r1 + r2 + r3)), len(techlog.unhandled(joined)),
        techlog.unhandled(f"🔴 {r1[0]} x\n🔴 {r3[0]} y\n{techlog.handled_line(r1[0], 'abc')}"),
    ), (3, 3, [(r3[0], "y")]))

    all_src = "".join(p.read_text(encoding="utf-8") for p in (RELAY_ROOT / "ark_relay").rglob("*.py"))
    check("全仓零模型调用", (
        importlib.util.find_spec("ark_relay.core.summary"),
        "diagnose" not in inspect.getsource(handle._diagnosis),
        [f for f in Config.__dataclass_fields__ if f.startswith("llm_")],
        "ARK_LLM_" not in all_src,
    ), (None, True, [], True))
    # 确认 makeup 失败标记不漏工具名到日报
    e_mk = machine()
    _write_rows(e_mk.state.ledger_path(today), [run_row("m1", "MAA", "09:00", 1, False, failed=["MAA 在完成任务前中止"])])
    makeup._write_marker(e_mk.cfg.state_dir, today, {"MAA": {"result": makeup.GAVE_UP, "run_id": f"{today}/x/m1", "note": "不补跑"}})
    tm, bm = e_mk._compose_daily(today, e_mk.state.read_ledger(today))
    check("补跑放弃不泄工具名", (tool_re.findall(tm + bm), "补跑" in bm), ([], False))


# ------------------------------------------------------------ 5. report due & cross-midnight

def _part_report_due_and_midnight():
    """日报 cutoff、补发与幂等、白天速览、未完等待与跨零点昨日补发保护。"""
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.core.ledger import State
    from ark_relay.features import activity, makeup, report

    sched: list = []
    _stub_report(report, lambda automas_dir: list(sched))
    grab = _grab(report.log, logging.WARNING)
    today = datetime.now(tz=SERVER_TZ).strftime("%Y-%m-%d")
    yday = (datetime.now(tz=SERVER_TZ) - timedelta(days=1)).strftime("%Y-%m-%d")

    def entry(day, n=1, script="MAA", ok=True):
        st = datetime.fromisoformat(f"{day}T09:0{n}:00+08:00")
        return {"run_id": f"{day}/ark/0{n}", "script": script, "user": "ark", "started": st.isoformat(),
                "finished": (st + timedelta(minutes=20)).isoformat(), "ok": ok, "failed_tasks": [] if ok else ["错"], "raw": {}}

    def make(by_day=None, **kw):
        sd = tmpdir() / "state"
        sd.mkdir()
        st = State(sd)
        for d, rows in (by_day or {}).items():
            _write_rows(st.ledger_path(d), rows)
        return _ReportEng(st, state_dir=sd, **kw)

    at = lambda d, hhmm: datetime.fromisoformat(f"{d}T{hhmm}:00+08:00").astimezone(SERVER_TZ)  # noqa: E731

    try:
        sched[:] = [{"name": "早班", "times": ["09:00"]}, {"name": "晚班", "times": ["21:25"]}]
        check("cutoff 随队列走、缺失/写坏兜底 21:30", (
            make()._report_cutoff(at(today, "12:00")).strftime("%H:%M"),
            (sched.clear() or make()._report_cutoff(at(today, "12:00")).strftime("%H:%M")),
            make(last_run_after="晚上")._report_cutoff(at(today, "12:00")).strftime("%H:%M"),
        ), ("21:25", "21:30", "21:30"))

        e = make({yday: [entry(yday)], today: [entry(today)]})
        report._maybe_daily_report(e, at(today, "22:00"))
        check("昨日补发排第一且今日照发", (e.notifier.titles()[0].endswith("（补发）"), len(e.notifier.sent),
                                          e.state.report_sent(yday), e.state.report_sent(today)), (True, 2, True, True))
        report._maybe_daily_report(e, at(today, "22:05"))
        check("同日不重发", len(e.notifier.sent), 2)

        e_fail = make({yday: [entry(yday)]})
        e_fail.notifier.broken = True
        report._maybe_daily_report(e_fail, at(today, "22:00"))
        check("推失败不落记号", e_fail.state.report_sent(yday), False)
        e_fail.notifier.broken = False
        report._maybe_daily_report(e_fail, at(today, "22:01"))
        check("恢复后补发落记号", e_fail.state.report_sent(yday), True)

        # 未到点/在跑/队列未完/空日均不发不落记号
        e_wait = make({today: [entry(today)]})
        report._maybe_daily_report(e_wait, at(today, "20:00"))
        e_wait.running = True
        report._maybe_daily_report(e_wait, at(today, "22:00"))
        e_wait.running, e_wait.unfinished = False, ["晚班未完"]
        report._maybe_daily_report(e_wait, at(today, "22:00"))
        check("等待条件满足前不发不落记号", (e_wait.notifier.sent, e_wait.state.report_sent(today)), ([], False))
        e_wait.unfinished = []
        report._maybe_daily_report(e_wait, at(today, "22:00"))
        check("全部就绪才发", len(e_wait.notifier.sent), 1)

        e_empty = make({today: []})
        report._maybe_daily_report(e_empty, at(today, "22:00"))
        sent_before = list(e_empty.notifier.sent)
        sent_mark = e_empty.state.report_sent(today)
        check("空日不发不落记号、手动即发", (sent_before, sent_mark,
                                            e_empty.send_daily_now(), "今天没有任何运行记录。" in e_empty.notifier.sent[0][1]),
              ([], False, True, True))

        # 采集补跑进技术日志不进日报 + 记分牌不印进日报 + 无 WARNING
        grab.clear()
        e_cr = make({today: [entry(today)]})
        (e_cr.cfg.state_dir / "collect-retry").mkdir()
        (e_cr.cfg.state_dir / "collect-retry" / f"{today}.json").write_text(json.dumps(
            {"run_id": "x", "routes": ["R1", "R2"], "passed": ["R1"], "failed": ["R2"], "unknown": [], "note": ""}), encoding="utf-8")
        e_cr.state.store.set("versions", "code", "9.9.9")
        report.record(e_cr.state.store, "9.9.9", ok=True)
        report._maybe_daily_report(e_cr, at(today, "22:00"))
        body_cr = e_cr.notifier.sent[-1][1]
        tech_cr = (e_cr.cfg.state_dir.parent / "tech" / f"{today}.md").read_text(encoding="utf-8")
        check("采集补跑进技术日志 & 记分牌不进日报 & 零 WARNING",
              ("自动采集补跑" in body_cr, "自动采集补跑：走通 R1；仍失败 R2" in tech_cr, "代码 v" in body_cr, list(grab)),
              (False, True, False, []))

        # 白天速览 6 种不发 + 正常发送不吃掉当日日报
        for label, rows, kw, setup, hhmm in (
            ("关开关", [entry(today)], {"interim": False}, None, "12:00"),
            ("过 cutoff", [entry(today)], {}, None, "22:00"),
            ("日报已发", [entry(today)], {}, lambda x: x.state.mark_report_sent(today), "12:00"),
            ("无记录", [], {}, None, "12:00"),
            ("在跑", [entry(today)], {}, lambda x: setattr(x, "running", True), "12:00"),
            ("队列未完", [entry(today)], {}, lambda x: setattr(x, "unfinished", ["早班"]), "12:00"),
        ):
            ex = make({today: rows}, **kw)
            if setup:
                setup(ex)
            report._maybe_interim_report(ex, at(today, hhmm))
            check(f"白天速览不发:{label}", ex.notifier.sent, [])
        e_int = make({today: [entry(today, 1), entry(today, 2)]})
        report._maybe_interim_report(e_int, at(today, "12:00"))
        check("白天速览发出但不吃掉当日日报",
              (e_int.notifier.titles()[0].startswith("🔎"), "（临时查看）" in e_int.notifier.titles()[0], e_int.state.report_sent(today)),
              (True, True, False))

        # 跨零点昨日日报等待：在跑 / 队列未完 / 补跑在途 / 活跃补在途 -> 等待；收尾 -> 补发；过期 booked -> 不阻塞次晨
        yd, td = "2026-11-25", "2026-11-26"
        at_0005, at_0900 = datetime(2026, 11, 26, 0, 5, tzinfo=SERVER_TZ), datetime(2026, 11, 26, 9, 0, tzinfo=SERVER_TZ)
        seen_e: list = []
        em = make({yd: [entry(yd)], td: [entry(td)]}, interim=False)
        em._unfinished_queues = lambda now, es: (seen_e.append([x["run_id"] for x in es]), list(em.unfinished))[1]
        em._compose_daily = lambda day, es: (f"📋 {day[5:]} · 全绿", "ok")
        em.running = True
        report._maybe_daily_report(em, at_0005)
        check("跨零点在跑不补发", em.state.report_sent(yd), False)
        em.running, em.unfinished = False, ["晚班未完"]
        report._maybe_daily_report(em, at_0005)
        check("跨零点队列未完不补发且合并两日账本", (em.state.report_sent(yd), len(seen_e[-1])), (False, 2))
        em.unfinished = []
        makeup._write_marker(em.cfg.state_dir, yd, {"MAA": {"dispatched_at": f"{yd}T23:55:00+08:00", "result": makeup.DISPATCHED, "tries": 1}})
        report._maybe_daily_report(em, at_0005)
        check("跨零点补跑在途不补发", em.state.report_sent(yd), False)
        makeup._write_marker(em.cfg.state_dir, yd, {"MAA": {"dispatched_at": f"{yd}T23:55:00+08:00", "result": makeup.OK, "tries": 1}})
        activity._write(em.cfg.state_dir, yd, {"booked": f"{yd}T09:30:00+08:00", "due": f"{yd}T21:30:00+08:00",
                                               "dispatched_at": f"{yd}T23:55:00+08:00", "result": "dispatched", "tries": 1})
        report._maybe_daily_report(em, at_0005)
        check("跨零点活跃补在途不补发", em.state.report_sent(yd), False)
        activity._write(em.cfg.state_dir, yd, {"booked": f"{yd}T09:30:00+08:00", "due": f"{yd}T21:30:00+08:00",
                                               "dispatched_at": f"{yd}T23:55:00+08:00", "result": "landed", "tries": 1})
        report._maybe_daily_report(em, at_0005)
        check("跨零点全部结束后补发", (em.notifier.titles(), em.state.report_sent(yd)), ([f"📋 {yd[5:]} · 全绿（补发）"], True))

        em2 = make({yd: [entry(yd)], td: [entry(td)]}, interim=False)
        em2._compose_daily = lambda day, es: (f"📋 {day[5:]} · 全绿", "ok")
        activity._write(em2.cfg.state_dir, yd, {"booked": f"{yd}T09:30:00+08:00", "due": f"{yd}T21:30:00+08:00", "result": "booked", "tries": 0})
        report._maybe_daily_report(em2, at_0900)
        check("未派出的 booked 不阻塞次日早间补发", em2.state.report_sent(yd), True)
    finally:
        report.log.removeHandler(grab.handler)


# ------------------------------------------------------------ 6. ledger & scoreboard

def _part_ledger_and_scoreboard():
    """版本记分牌（计数/上限/损坏隔离/测试窗/本地时钟）与账本健壮性（坏行/去重/incomplete/并发改写）。"""
    from ark_relay.core import ledger as core
    from ark_relay.core.config import RunRecord, SERVER_TZ
    from ark_relay.core.ledger import State
    from ark_relay.features import outcome, report as sb

    def rec(ok=True, transitional=False, run_id="r1", started=None):
        now = started or datetime.now(tz=SERVER_TZ)
        return RunRecord(run_id=run_id, script="OK-WW", user="wuwa", started=now, finished=now + timedelta(minutes=5),
                         ok=ok, failed_tasks=[] if ok else ["错"], duration_known=True, transitional=transitional, raw={})

    d = tmpdir()
    st = State(d)
    st.store.set("versions", "code", "v1")
    for r in (rec(True, False, "a"), rec(False, False, "b"), rec(False, True, "c")):
        st.append_ledger(r)
    b1 = st.store.get("versions", "scoreboard")["v1"]
    ln1 = sb.line(st.store, "v1")
    check("记分牌计数与文案", (b1["runs"], b1["failed"], "跑过 3 趟" in ln1 and "失败 1 趟" in ln1, sb.line(st.store, "")),
          (3, 1, True, ""))
    st.store.set("versions", "scoreboard", {"20261012033118": {"runs": 1, "since": "2026-10-12T11:38:15+08:00"}})
    check("记分牌自起时间走机器时钟", "（自 10-12 11:38 起）" in sb.line(st.store, "20261012033118"), True)

    st_cap = State(tmpdir())
    for i in range(sb.KEEP_VERSIONS + 4):
        st_cap.store.set("versions", "code", f"v{i:03d}")
        st_cap.append_ledger(rec(run_id=f"n{i}"))
    check("记分牌只留最新 KEEP_VERSIONS 个", len(st_cap.store.get("versions", "scoreboard")), sb.KEEP_VERSIONS)

    # 记分牌异常不阻记账 + 跨午夜记入开始日 + 测试窗口不计数
    st_boom = State(tmpdir())
    st_boom.store.set("versions", "code", "v9")
    orig_rec = sb.record
    try:
        sb.record = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))
        st_boom.append_ledger(rec(run_id="boom", started=datetime(2026, 9, 18, 23, 58, tzinfo=SERVER_TZ)))
    finally:
        sb.record = orig_rec
    check("记分牌炸了账本照写且落开始日", (st_boom.ledger_path("2026-09-18").exists(), st_boom.ledger_path("2026-09-19").exists()), (True, False))

    d_tw = tmpdir()
    st_tw = State(d_tw)
    (d_tw / "test-windows.json").write_text(json.dumps([{"since": "2026-10-13T11:05:49+08:00", "until": "2026-10-13T11:57:41+08:00"}]), encoding="utf-8")
    sb.record(st_tw.store, "V", True, started=datetime(2026, 10, 13, 11, 10, tzinfo=SERVER_TZ))
    check("测试窗内不计分", (st_tw.store.get("versions", "scoreboard") or {}).get("V"), None)
    sb.record(st_tw.store, "V", True, started=datetime(2026, 10, 13, 9, 0, tzinfo=SERVER_TZ))
    check("测试窗外计分", st_tw.store.get("versions", "scoreboard")["V"]["runs"], 1)

    # 坏行容错与单次告警
    good = {"run_id": "a", "script": "MAA", "user": "u", "ok": True,
            "started": "2026-09-06T09:00:00+08:00", "finished": "2026-09-06T09:20:00+08:00", "failed_tasks": [], "raw": {}}
    d_bad = tmpdir()
    st_bad = State(d_bad)
    st_bad.ledger_path("2026-09-06").write_text("\n".join([
        json.dumps(good), json.dumps({**good, "run_id": "b", "started": "2026-09-06 09:0"}),
        json.dumps({"script": "MaaEnd"}), "[1,2,3]", '{"run_id": "torn' + "x" * 150,
    ]) + "\n", encoding="utf-8")
    said = _grab(core.log, logging.WARNING)
    try:
        rows = st_bad.read_ledger("2026-09-06")
        st_bad.read_ledger("2026-09-06")
        torn = [x for x in said if "不是完整的 JSON" in x]
        _, bd = core.format_daily("2026-09-06", rows)
        check("坏行过滤+单次告警+日报照渲", ([r["run_id"] for r in rows], len(torn), "明日方舟" in bd), (["a"], 1, True))
    finally:
        core.log.removeHandler(said.handler)

    # incomplete 写回、白名单隔离、单趟去重、并发改写不丢新行、started 透传
    st_i = State(tmpdir())
    st_i.store.set("versions", "code", "v1")
    r_a = _rec_1013("05-00-00")
    for _ in range(3):
        st_i.append_ledger(r_a)
    check("同趟多次 append 只留一行且记分一次", (len(st_i.read_ledger("2026-10-13")), st_i.store.get("versions", "scoreboard")["v1"]["runs"]), (1, 1))
    why = outcome.summarize([outcome.Check("ok", True), *outcome._dropped_checks(["AutoStockBuyDailyGoodsValleyIV"])], "MaaEnd")
    check("mark_incomplete 写回与未知 run_id", (st_i.mark_incomplete("2026-10-13", r_a.run_id, why), st_i.mark_incomplete("2026-10-13", "nope", why)), (True, False))
    st_i.append_ledger(r_a)
    back = st_i.read_ledger("2026-10-13")
    t_inc: list[str] = []
    ti, bi = core.format_daily("2026-10-13", back, tech=t_inc)
    check("incomplete 保留在账本与技术日志、不进日报", (back[0].get("incomplete"), "今日日报" in ti and "全绿" not in ti,
                                                      "没干完" in bi, any("自动囤货" in x for x in t_inc)), (why, True, False, True))

    real_write = core.atomic_write_text
    other: list = []

    def slow_write(path, text, *a, **k):
        if not other:
            t = threading.Thread(target=lambda: st_i.append_ledger(_rec_1013("06-00-00")))
            other.append(t)
            t.start()
            time.sleep(0.08)
        return real_write(path, text, *a, **k)

    core.atomic_write_text = slow_write
    try:
        st_i.mark_incomplete("2026-10-13", r_a.run_id, "re-mark")
    finally:
        core.atomic_write_text = real_write
    other[0].join(5)
    ids = {e["run_id"]: e.get("incomplete") for e in st_i.read_ledger("2026-10-13")}
    check("并发改写不丢新追加记录", (ids.get(r_a.run_id), "2026-10-13/arknights/06-00-00" in ids), ("re-mark", True))


# ------------------------------------------------------------ 7. collector truth & record names

def _part_collector_truth_and_names():
    """被杀超时记录结束时刻、MaaEnd done-then-hung 4 态、旧新文件名解析与 history.db 扫描。"""
    from ark_relay.core import collector
    from ark_relay.core.config import SERVER_TZ

    root = tmpdir() / "AUTO-MAS"
    hist = root / "history"
    (root / "debug").mkdir(parents=True)
    (root / "debug" / "app.log").write_text("\n".join([
        "2026-10-01 11:20:12.246 | INFO | OK-WW 自动代理 | OK-WW 任务结果: OK-WW 运行超时, 日志锁已释放",
        "2026-10-01 16:10:00.012 | INFO | MaaEnd 自动代理 | MaaEnd 任务结果: MaaEnd 进程超时, 日志锁已释放",
    ]) + "\n", encoding="utf-8")

    def rec(user, stem, verdict, lines):
        d = hist / "2026-10-01" / user
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{stem}.json").write_text(json.dumps(verdict, ensure_ascii=False), encoding="utf-8")
        (d / f"{stem}.log").write_text("\n".join(lines) + "\n", encoding="utf-8")
        return collector.parse_record(d / f"{stem}.json", hist)

    at = lambda hh, mm, ss=0: datetime(2026, 10, 1, hh, mm, ss, tzinfo=SERVER_TZ)  # noqa: E731
    r_ww = rec("wuwa", "OK-WW-05-18-20", {"general_result": "OK-WW 运行超时"},
               ["2026-10-01 09:18:37,787 INFO init", "2026-10-01 09:19:16,632 INFO end"])
    r_ef_to = rec("endfield", "MaaEnd-11-23-07", {"maaend_result": "MaaEnd 进程超时"},
                  ["[2026-10-01 15:24:12.047] 任务开始: 🎁赠送干员礼物", "[2026-10-01 15:29:59.681] 信用 ×300"])
    r_ef_part = rec("endfield", "MaaEnd-12-10-02", {"maaend_result": "MaaEnd 部分任务执行失败: 🎁赠送干员礼物、🔧装备制造"},
                    ["[2026-10-01 16:11:06.462] 正在连接窗口"])
    r_ef_hung = rec("endfield", "MaaEnd-07-22-00", {"maaend_result": "MaaEnd 进程超时"}, [
        "[2026-10-01 10:29:47.000] 任务开始: 🎁赠送干员礼物", "[2026-10-01 10:40:00.000] 任务完成: 🎁赠送干员礼物",
        "[2026-10-01 11:22:10.000] 任务开始: ❌关闭游戏（PC）", "[2026-10-01 11:22:10.500] 任务完成: ❌关闭游戏（PC）"])
    r_ef_noclose = rec("endfield", "MaaEnd-07-30-00", {"maaend_result": "MaaEnd 进程超时"}, [
        "[2026-10-01 10:29:47.000] 任务开始: 🎁赠送干员礼物", "[2026-10-01 10:40:00.000] 任务完成: 🎁赠送干员礼物"])
    check("被杀超时记录真相判定", (
        (r_ww.ok, r_ww.started, r_ww.finished),
        (r_ef_to.ok, r_ef_to.failed_tasks, r_ef_to.finished),
        (r_ef_part.ok, r_ef_part.failed_tasks, r_ef_part.finished),
        (r_ef_hung.ok, r_ef_hung.raw.get("maaend_done_then_hung"), r_ef_hung.finished),
        (r_ef_noclose.ok, r_ef_noclose.raw.get("maaend_done_then_hung")),
    ), ((False, at(9, 18, 37), at(11, 20, 12)), (False, ["MaaEnd 进程超时"], at(16, 10, 0)),
        (False, ["赠送干员礼物", "装备制造"], at(16, 11, 6)), (True, True, at(11, 22, 10)), (False, None)))

    (root / "debug" / "app.log").unlink()
    r_noapp = rec("wuwa", "OK-WW-01-00-00", {"general_result": "OK-WW 运行超时"},
                  ["2026-10-01 05:00:00,000 INFO a", "2026-10-01 05:01:00,000 INFO b"])
    check("无 app.log 回退日志末行时间", r_noapp.finished, at(5, 1, 0))

    # 新旧命名 + history.db + 不可解析文件单次降噪告警
    def add_db(base: Path, rid: str, day: str, ts_s: str, ts: float):
        db = base / "data" / "history.db"
        db.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(db)
        con.execute("CREATE TABLE IF NOT EXISTS records (id TEXT, time TEXT, date TEXT, username TEXT, script_name TEXT, message TEXT, data TEXT, log_path TEXT, timestamp REAL)")
        lf = base / "history" / day / rid / "0.log"
        lf.parent.mkdir(parents=True, exist_ok=True)
        lf.write_text("", encoding="utf-8")
        con.execute("INSERT INTO records VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", (rid, ts_s, day, "arknights", "MAA", "Success!", '{"sanity": 1}', f"{day}/{rid}/0.log", ts))
        con.commit()
        con.close()

    r_old = rec("arknights", "05-00-01", {"maa_result": "Success!"}, [])
    r_new = rec("arknights", "MAA-05-00-00", {"maa_result": "Success!"}, [])
    r_junk = rec("arknights", "readme", {"maa_result": "Success!"}, [])
    add_db(root, "r1", "2026-08-22", "2026-08-22T05:00:01", 1.0)
    add_db(root, "r2", "2026-08-23", "2026-08-23T05:00:00", 2.0)
    days = {r.started.astimezone(SERVER_TZ).strftime("%Y-%m-%d") for r in collector.scan(hist, set())}
    check("旧新命名与 history.db 多日扫描", (r_old is not None, r_new.started.astimezone(SERVER_TZ).strftime("%H:%M"), r_junk, "2026-08-22" in days and "2026-08-23" in days),
          (True, "09:00", None, True))

    warned = _grab(collector.log, logging.WARNING)
    boot = tmpdir()
    (boot / "history").mkdir()
    try:
        for attr in ("_unparsed_warned", "_unparsed_new"):
            getattr(collector, attr, set()).clear()
        for i in range(4):
            d = boot / "history" / "2026-10-10" / "arknights"
            d.mkdir(parents=True, exist_ok=True)
            jp = d / f"MAA_05h{i:02d}m00s.json"
            jp.write_text('{"maa_result":"Success!"}', encoding="utf-8")
            (d / f"MAA_05h{i:02d}m00s.log").write_text("", encoding="utf-8")
            collector.parse_record(jp, boot / "history")
        np = boot / "history" / "2026-10-10" / "arknights" / "notes.json"
        np.write_text('{"x":1}', encoding="utf-8")
        collector.parse_record(np, boot / "history")
        add_db(boot, "r3", "2026-10-10", "2026-10-10T09:00:00", 3.0)
        warned.clear()
        recs = collector.scan(boot / "history", set())
        collector.scan(boot / "history", set())
        check("坏命名单次汇总告警且忽略非记录 JSON", ([r.run_id for r in recs], len(warned), "4" in warned[0] and "notes" not in warned[0]),
              (["2026-10-10/arknights/MAA-09-00-00"], 1, True))
    finally:
        collector.log.removeHandler(warned.handler)


# ------------------------------------------------------------ 8. logfile rotation & relay poweroff

def _part_logfile_and_poweroff():
    """relay.log 大小轮转、WinError 32 占用护旧备份、.rotating 收尾、跨 .1 读取及中继自发关机判定。"""
    _stub_win32()
    import boot_stages
    from ark_relay import __main__ as relay_main
    from ark_relay.core import statestore as logfile
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features import errwatch, evidence, selfcheck, shutdown

    d = tmpdir()
    root_lg = logging.getLogger()
    saved = root_lg.handlers[:]
    root_lg.handlers.clear()
    os.environ["ARK_LOG_FILE"] = str(d / "relay.log")
    try:
        relay_main._setup_logging(verbose=False)
        fh = [h for h in root_lg.handlers if isinstance(h, logging.FileHandler)]
        check("_setup_logging 配置轮转 handler", (len(fh), isinstance(fh[0], logging.handlers.RotatingFileHandler),
                                                  fh[0].maxBytes >= 8 * 1024 * 1024, fh[0].backupCount > 0), (1, True, True, True))
    finally:
        for h in root_lg.handlers:
            h.close()
        root_lg.handlers[:] = saved

    lg = logging.getLogger("ark.test_texts_rot")
    lg.propagate = False
    d2 = tmpdir()
    for i, c in ((1, "A"), (2, "B"), (3, "C")):
        (d2 / f"relay.log.{i}").write_text(c * 10 + "\n", encoding="utf-8")
    h = logfile.RelayLogHandler(d2 / "relay.log", max_bytes=200, backups=3)
    lg.addHandler(h)
    real_rot = h.rotate
    try:
        h.rotate = lambda s, t: (_ for _ in ()).throw(PermissionError(32, "in use"))
        for k in range(3):
            h._retry_at = time.monotonic() - 1
            lg.warning("held %d %s", k, "z" * 250)
        baks = lambda: {i: (d2 / f"relay.log.{i}").read_text(encoding="utf-8")[:1] for i in (1, 2, 3)}  # noqa: E731
        check("占用期间旧备份 A/B/C 原封不动且无残件", (baks(), (d2 / "relay.log.rotating").exists()), ({1: "A", 2: "B", 3: "C"}, False))
        h.rotate = real_rot
        h._retry_at = time.monotonic() - 1
        lg.warning("free %s", "z" * 250)
        check("放开后正常轮转", ({2: baks()[2], 3: baks()[3]}, "held 2" in (d2 / "relay.log.1").read_text(encoding="utf-8")),
              ({2: "A", 3: "B"}, True))
        (d2 / "relay.log.rotating").write_text("HALF\n", encoding="utf-8")
        h._retry_at = time.monotonic() - 1
        lg.warning("after half %s", "z" * 250)
        check(".rotating 残局收尾进备份", (any((d2 / f"relay.log.{i}").read_text(encoding="utf-8").startswith("HALF") for i in (1, 2, 3)),
                                           (d2 / "relay.log.rotating").exists()), (True, False))
    finally:
        lg.removeHandler(h)
        h.close()

    # 跨 .1 读取
    now = datetime.now(tz=SERVER_TZ)
    md = now.strftime("%m-%d")
    d3 = tmpdir()
    lp = d3 / "relay.log"
    Path(f"{lp}.1").write_text(f"{md} 12:20:00 INFO    ark.engine  本轮已处理完毕，60 秒后关机\n", encoding="utf-8")
    lp.write_text(f"{md} 12:30:00 INFO    ark.service  服务模式启动，监视 x\n", encoding="utf-8")
    day_s, day_e = now.replace(hour=0, minute=0, second=0, microsecond=0), now.replace(hour=23, minute=59, second=59)
    data, _ = evidence._day_tail(lp, day_s, day_e, 10_000)
    sliced = evidence.slice_log(lp, (day_s.timestamp(), day_e.timestamp()), d3 / "s" / "relay.log")
    sc_calls: list[str] = []
    orig_dl = selfcheck.daily_lines
    selfcheck.daily_lines = lambda day, text: sc_calls.append(text) or []
    try:
        selfcheck.daily_section(now.strftime("%Y-%m-%d"), str(lp))
    finally:
        selfcheck.daily_lines = orig_dl
    got_t, cut_t = logfile.tail_bytes(lp, 10)
    check("跨 relay.log.1 读取与 tail_bytes", (
        "本轮已处理完毕" in data.decode("utf-8") and "服务模式启动" in data.decode("utf-8"),
        sliced is not None and "本轮已处理完毕" in sliced.read_text(encoding="utf-8"),
        bool(sc_calls) and "本轮已处理完毕" in sc_calls[0],
        (len(got_t), cut_t),
    ), (True, True, True, (10, True)))

    # _relay_poweroff_live & errwatch.relay_shutdown_issued
    t0 = datetime(2026, 10, 6, 22, 0, tzinfo=SERVER_TZ)
    eng = types.SimpleNamespace(_shutdown_issued=False, _shutdown_issued_at=None)
    check("未发/刚发/超时 关机归属", (
        boot_stages._relay_poweroff_live(eng, t0),
        (setattr(eng, "_shutdown_issued", True), setattr(eng, "_shutdown_issued_at", t0 - timedelta(minutes=1)),
         boot_stages._relay_poweroff_live(eng, t0))[2],
        (setattr(eng, "_shutdown_issued_at", t0 - timedelta(minutes=shutdown.ISSUED_STUCK_MIN)),
         boot_stages._relay_poweroff_live(eng, t0))[1],
    ), (False, True, False))
    errwatch._relay_poweroff[0] = lambda: False
    errwatch.mark_stopping()
    try:
        check("going_down 与 relay_shutdown_issued 隔离", (errwatch.going_down(), errwatch.relay_shutdown_issued()), (True, False))
    finally:
        errwatch._stopping.clear()
    errwatch._relay_poweroff[0] = lambda: 1 / 0
    check("损坏探针 fail-closed", errwatch.relay_shutdown_issued(), False)
    errwatch._relay_poweroff[0] = lambda: False


# ------------------------------------------------------------ 9. config writers, warn-once & dotenv

def _part_config_and_writers():
    """配置校验、单次去重告警、MAA 母本写入（含双任务同步）、spmed_shape 7 态与 .env 解析。"""
    from ark_relay import __main__ as relay_main
    from ark_relay.core import mastercfg, plan
    from ark_relay.core.config import Config
    from ark_relay.features import gameupdate

    # 无群机器人仅 Server酱允许启动并告警；仅企微应用无群通道拒绝
    os.environ.update(ARK_HISTORY_DIR=str(tmpdir()), WECOM_BOT_URL="", SERVERCHAN_KEY="SCT-test",
                      WECOM_CORPID="", WECOM_SECRET="", WECOM_AGENTID="")
    said = _grab(logging.getLogger("ark"), logging.WARNING)
    try:
        check("仅 Server酱启动并发 WARNING", (Config().validate(), any("WECOM_BOT_URL" in m and "Server酱" in m for m in said)), ([], True))
    finally:
        logging.getLogger("ark").removeHandler(said.handler)
    os.environ.update(SERVERCHAN_KEY="", WECOM_CORPID="c", WECOM_SECRET="s", WECOM_AGENTID="1")
    check("无群通道拒绝启动", len(Config().validate()), 1)

    # 配置读不到告警单次去重
    w_grab = _grab(logging.getLogger("ark.mastercfg"), logging.WARNING)
    p_grab = _grab(logging.getLogger("ark.plan"), logging.WARNING)
    try:
        r = tmpdir()
        am = r / "am"
        (am / "data" / "s" / "Default" / "ConfigFile").mkdir(parents=True)
        mf = am / "data" / "s" / "Default" / "ConfigFile" / "mxu-MaaEnd.json"
        me = r / "me"
        (me / "tasks").mkdir(parents=True)
        (me / "interface.json").write_text('{"import": ["tasks/A.json"]}', encoding="utf-8")
        (me / "tasks" / "A.json").write_text('{"task":[{"name":"AutoCollect","label":"$task.AutoCollect.label","option":["AutoCollectMode"]}],"option":{"AutoCollectMode":{"type":"select","label":"$opt.AutoCollectMode","cases":[]}}}', encoding="utf-8")
        mastercfg.read_maaend(am, me)
        mastercfg.read_maaend(am, me)
        check("母本缺失告警一次", sum("母本配置文件不在" in m for m in w_grab), 1)
        mf.write_text('{"instances":[{"id":"automas","tasks":[{"taskName":"AutoCollect","enabled":true,"optionValues":{"AutoCollectMode":{"type":"select","caseName":"Always"}}}]}]}', encoding="utf-8")
        for _ in range(3):
            mastercfg.read_maaend(am, me)
        mf.unlink()
        mastercfg.read_maaend(am, me)
        check("恢复再失踪重报、缺中文名只报一次", (sum("母本配置文件不在" in m for m in w_grab), sum("没有中文名" in m for m in w_grab)), (2, 1))
        (am / "config").mkdir()
        (am / "config" / "queues.yaml").write_text(":\n  - [bad", encoding="utf-8")
        for _ in range(3):
            plan.schedule(am)
            plan.next_plan(r / "nope")
        check("plan 告警去重", (sum("读取 queues.yaml 失败" in m for m in p_grab), sum("找不到 AUTO-MAS 配置目录" in m for m in p_grab)), (1, 1))
    finally:
        logging.getLogger("ark.mastercfg").removeHandler(w_grab.handler)
        logging.getLogger("ark.plan").removeHandler(p_grab.handler)

    # MAA 母本读写与双任务同步（不碰运行目录）
    rt = tmpdir()
    write_mas_yaml(rt / "AUTO-MAS", scripts=[mas_script("abc", "MaaConfig", {"Info": {"Name": "MAA"}})])
    m_dir = rt / "AUTO-MAS" / "data" / "abc" / "Default" / "ConfigFile"
    r_dir = rt / "MAA" / "config"
    award_off = {"Award": True, "Mail": False, "FreeGacha": False, "Orundum": False, "Mining": False, "SpecialAccess": False, "SignInEvent": False}
    doc = {"Current": "Default", "Configurations": {"Default": {"TaskQueue": [
        {"TaskType": "Infrast", "Name": "", "UsesOfDrones": "PureGold"},
        {"TaskType": "Award", "Name": "", **award_off, "Mail": True},
        {"TaskType": "Infrast", "Name": "基建换班", "UsesOfDrones": "Money"},
        {"TaskType": "Award", "Name": "领取奖励", **award_off},
    ]}}}
    for d in (m_dir, r_dir):
        d.mkdir(parents=True)
        (d / "gui.new.json").write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    shown = mastercfg.read_maa(rt / "AUTO-MAS")["values"]
    ok1, m1 = mastercfg.write_maa(rt / "AUTO-MAS", "Infrast/UsesOfDrones", "Chip")
    ok2, m2 = mastercfg.write_maa(rt / "AUTO-MAS", "Infrast/UsesOfDrones", "Chip")
    ok3, _ = mastercfg.write_maa(rt / "AUTO-MAS", "Infrast/UsesOfDrones", "非法值")
    ok4, _ = mastercfg.write_maa(rt / "AUTO-MAS", "Infrast/Drones", "Money")
    ok5, _ = mastercfg.write_maa(rt / "AUTO-MAS", "Award/SignInEvent", True)
    ok6, _ = mastercfg.write_maa(rt / "AUTO-MAS", "Award/Mail", "yes")
    ok7, _ = mastercfg.write_maa(tmpdir(), "Infrast/UsesOfDrones", "Money")
    mq = json.loads((m_dir / "gui.new.json").read_text(encoding="utf-8"))["Configurations"]["Default"]["TaskQueue"]
    rq = json.loads((r_dir / "gui.new.json").read_text(encoding="utf-8"))["Configurations"]["Default"]["TaskQueue"]
    check("MAA 母本读写、双任务同步与非法拒绝", (
        shown.get("Award/Mail"), shown.get("Infrast/UsesOfDrones"),
        ok1, ok2 and "本来就用在" in m2, ok3, ok4, ok5, ok6, ok7,
        [t["UsesOfDrones"] for t in mq if t["TaskType"] == "Infrast"],
        [t["SignInEvent"] for t in mq if t["TaskType"] == "Award"],
        [t["SignInEvent"] for t in rq if t["TaskType"] == "Award"],
    ), (False, "Money", True, True, False, False, True, False, False, ["Chip", "Chip"], [True, True], [False, False]))

    # spmed_shape 7 态 + .env '#' 解析
    def nodes(n):
        d = tmpdir()
        (d / "resource" / "pipeline").mkdir(parents=True)
        (d / "resource" / "pipeline" / "nodes.json").write_text(json.dumps({"AutoUseSpMedicationQuickUse": n} if n is not None else {}), encoding="utf-8")
        return d

    check("spmed_shape 7 态", [
        gameupdate.spmed_shape(nodes({"recognition": {"param": {"all_of": [{"recognition": "OCR", "expected": "确认"}]}}})),
        gameupdate.spmed_shape(nodes({"recognition": {"param": {"all_of": [{"expected": "确认"}]}}})),
        gameupdate.spmed_shape(nodes({"recognition": {"param": {"all_of": []}}})),
        gameupdate.spmed_shape(nodes(None)), gameupdate.spmed_shape(nodes("str")),
        gameupdate.spmed_shape(tmpdir()), gameupdate.spmed_shape(None),
    ], ["fixed", "broken", "unknown", "missing", "unknown", "unreadable", ""])

    ef = tmpdir() / ".env"
    ef.write_text('# cmt\nARKT_Q="https://x/h#f"  # note\nARKT_S=\'p#s w\'\nARKT_B=a#b\nARKT_C=p # n\nARKT_E= # n\nARKT_U="abc\n', encoding="utf-8")
    keys = ("ARKT_Q", "ARKT_S", "ARKT_B", "ARKT_C", "ARKT_E", "ARKT_U")
    for k in keys:
        os.environ.pop(k, None)
    relay_main._load_dotenv(ef)
    check(".env 引号与 # 解析", [os.environ.get(k) for k in keys], ["https://x/h#f", "p#s w", "a#b", "p", None, "abc"])


# ------------------------------------------------------------ 10. AUTO-MAS config-skip alarm

def _part_config_skip():
    """AUTO-MAS 开跑前配置检查拒绝启动脚本：立即群报、记账失败、阻关机、去重、延迟唤醒与失败留队。"""
    from ark_relay.core import engine as eng, ledger as core, texts
    from ark_relay.core.config import Config, SERVER_TZ
    from ark_relay.core.ledger import State
    from ark_relay.features import errwatch, handle as missed, runwatch, shutdown

    tmp = tmpdir()
    am, hist = tmp / "AUTO-MAS", tmp / "history"
    (am / "debug").mkdir(parents=True)
    hist.mkdir()
    s_maa, s_ww, s_ef = "754d129e-d587-435b-b75f-a0b91aac7020", "c5e96ddc-aae9-4a73-b6fe-1312a417382d", "59da8762-8fa7-4260-8aee-10f9ca00097a"
    write_mas_yaml(am, queues=[
        mas_queue("q1", {"Name": "早班", "TimeEnabled": True}, times=[("0", {"Enabled": True, "Time": "09:00"})],
                  items=[(str(i), {"ScriptId": s}) for i, s in enumerate((s_maa, s_ww, s_ef))]),
        mas_queue("q2", {"Name": "晚班", "TimeEnabled": True}, times=[("0", {"Enabled": True, "Time": "21:30"})], items=[("0", {"ScriptId": s_maa})]),
    ], scripts=[
        mas_script(s_maa, "MaaConfig", {"Info": {"Name": "maa明日方舟", "Path": r"D:\ark\MAA"}}, users=[("u1", {"Info": {"Name": "arknights"}})]),
        mas_script(s_ww, "OkwwConfig", {"Info": {"Name": "鸣潮", "Path": r"D:\ark\okww"}}, users=[("u1", {"Info": {"Name": "wuwa"}})]),
        mas_script(s_ef, "MaaEndConfig", {"Info": {"Name": "MaaEnd", "Path": r"D:\ark\maaend"}}, users=[("u1", {"Info": {"Name": "endfield"}})]),
    ])
    os.environ.update(ARK_HISTORY_DIR=str(hist), ARK_AUTOMAS_DIR=str(am), ARK_STATE_DIR=str(tmp / "state"),
                      ARK_SHUTDOWN_AFTER_RUN="1", ARK_SHUTDOWN_MIN_UPTIME="600", SERVERCHAN_KEY="", WECOM_BOT_URL="", ARK_PHONE_TOPIC="")
    lines = [
        "2026-10-16 09:00:00.780 | INFO | 业务调度 | 创建任务: tid1, 模式: AutoProxy, 触发来源: scheduled_task",
        f"2026-10-16 09:34:04.988 | INFO | 业务调度 | 任务开始: {s_ef}",
        "2026-10-16 09:34:05.023 | WARNING | MaaEnd 调度器 | 未通过配置检查: 未找到终末地官方启动器, 请选择鹰角官方启动器 Launcher.exe 或 Games.exe！",
        "2026-10-16 09:34:05.030 | INFO | 业务调度 | 任务结束: tid1",
    ]
    at = lambda hh, mm, ss=0: datetime(2026, 10, 16, hh, mm, ss, tzinfo=SERVER_TZ)  # noqa: E731
    ledger_rows = [
        {"run_id": "2026-10-16/arknights/m1", "script": "MAA", "user": "arknights", "started": at(9, 0, 27).isoformat(), "finished": at(9, 18, 20).isoformat(), "ok": True, "failed_tasks": [], "transitional": False, "raw": {}},
        {"run_id": "2026-10-16/wuwa/w1", "script": "OK-WW", "user": "wuwa", "started": at(9, 21, 26).isoformat(), "finished": at(9, 33, 54).isoformat(), "ok": True, "failed_tasks": [], "transitional": False, "raw": {}},
    ]

    class _N:
        def __init__(self, up=True): self.sent, self.up = [], up
        def send(self, t, b="", **kw):
            if not self.up:
                return ["wecom: down"]
            self.sent.append((t, b, kw.get("alert", False)))
            return []

    def build(sd=None, n_lines=None, up=True):
        (am / "debug" / "app.log").write_text("\n".join(lines[:n_lines]) + "\n", encoding="utf-8")
        cfg = Config()
        cfg.state_dir = sd or tmpdir()
        st = State(cfg.state_dir)
        if sd is None:
            _write_rows(st.ledger_path("2026-10-16"), ledger_rows)
        e = eng.Engine(cfg, source=types.SimpleNamespace(fetch=lambda s: []), state=st, notifier=_N(up))
        e._scripts_running = lambda: False
        e._boot_time, e._started_at, e._handled_any = (lambda now: at(8, 45)), at(8, 45, 18), True
        e.state.report_sent = lambda d: True
        return e

    alarms = lambda e: [(t, b) for t, b, a in e.notifier.sent if a]  # noqa: E731
    e = build()
    e._run_watch(at(9, 34, 7))
    got = alarms(e)
    rows = [r for r in e.state.read_ledger("2026-10-16") if r["script"] == "MaaEnd"]
    limit, _ = runwatch.planned_minutes(e, 9, 0, at(9, 0))
    od_at = at(9, 0) + timedelta(minutes=limit + runwatch.OVERRUN_SLACK_MIN + 1)
    e._check_missed_runs(at(10, 34, 12))
    shutdown._alarm_shift_overdue(e, od_at)
    v = shutdown.decide(e, at(9, 35))
    t2, b2 = core.format_daily("2026-10-16", e.state.read_ledger("2026-10-16"))
    e_re = build(sd=e.cfg.state_dir)
    e_re._run_watch(at(9, 50))
    check("配置跳过立报、落账、防重、阻关机、重启幂等", (
        len(got), got[0][0], "找不到终末地官方启动器" in got[0][1] and not texts.plain(got[0][1]),
        (len(rows), rows[0]["ok"]), len(alarms(e)), (v.code, "终末地" in v.reason),
        ("全绿" in t2, "开跑前检查没过" in b2), alarms(e_re),
    ), (1, "🔌 MaaEnd 没有运行（早班）", True, (1, False), 1, ("shift-failed", True), (False, False), []))

    # 跳过行晚 100ms 落地唤醒 + 缺项 10:15 闹钟 + 发不出留队恢复补发
    e3 = build(n_lines=2)
    e3._run_watch(at(9, 34, 4))
    m_run = runwatch.next_moments(e3, at(9, 34, 4), True)
    m_done = runwatch.next_moments(e3, at(9, 34, 7), False)
    (am / "debug" / "app.log").write_text("\n".join(lines) + "\n", encoding="utf-8")
    e3._run_watch(m_done[0][0])
    check("停止后短唤醒补读配置跳过", ([m for m, _ in m_run], len(m_done), len(alarms(e3))), ([at(9, 35, 4)], 1, 1))

    e4 = build(n_lines=2)
    e4._run_watch(at(9, 34, 7))
    cap: list = []
    ch = logging.Handler()
    ch.emit = cap.append
    missed._log_missed.addHandler(ch)
    try:
        nd = e4.next_deadline(at(9, 34, 7))
        e4._check_missed_runs(at(10, 15, 5))
    finally:
        missed._log_missed.removeHandler(ch)
    check("缺项按 10:15 唤醒并标已推", (nd and nd[0], [t for t, _ in alarms(e4)],
                                      [bool(getattr(r, errwatch.PUSHED, False)) for r in cap if r.levelno >= logging.WARNING]),
          (at(10, 15), ["🔌 MaaEnd 没有运行（早班）"], [True]))

    e6 = build(up=False)
    e6._run_watch(at(9, 34, 7))
    v6 = shutdown.decide(e6, at(9, 34, 8))
    e6.notifier.up = True
    e6._run_watch(at(9, 35, 7))
    check("配置跳过发不出留队阻关机、恢复后补发", (v6.code, len(alarms(e6)), e6._unsent_skips, shutdown.decide(e6, at(9, 35, 8)).code),
          ("pending", 1, [], "shift-failed"))


# ------------------------------------------------------------ 11. engine pending, caching, isolation & unsent

def _part_engine_and_unsent():
    """Engine 待推落盘、首启接管、scripts_running 缓存、tick 异常隔离、放弃清单与 unsent 落盘。"""
    from _fakes import Notes6 as Notes
    from ark_relay.core import collector, engine as eng, winproc
    from ark_relay.core.config import Config, RunRecord, SERVER_TZ
    from ark_relay.core.ledger import State
    from ark_relay.features import errwatch, handle, modes, okww_overlay

    tmp = tmpdir()
    am, hist = tmp / "AUTO-MAS", tmp / "history"
    write_mas_yaml(am, queues=[], scripts=[])
    hist.mkdir()
    os.environ.update(ARK_HISTORY_DIR=str(hist), ARK_AUTOMAS_DIR=str(am), ARK_STATE_DIR=str(tmp / "state"),
                      SERVERCHAN_KEY="", WECOM_CORPID="", WECOM_SECRET="", WECOM_BOT_URL="", ARK_PHONE_TOPIC="")

    class _Src:
        def __init__(self, rs=()): self.rs = list(rs)
        def fetch(self, seen): return [r for r in self.rs if r.run_id not in (seen or set())]

    def rec(rid, ok=False):
        now = datetime.now(tz=SERVER_TZ)
        return RunRecord(run_id=rid, script="OK-WW", user="wuwa", started=now - timedelta(minutes=10), finished=now,
                         ok=ok, failed_tasks=[] if ok else ["错"], raw={})

    def build(sd=None, src=None):
        cfg = Config()
        cfg.state_dir = sd or tmpdir()
        e = eng.Engine(cfg, source=src or _Src(), state=State(cfg.state_dir), notifier=Notes())
        e._scripts_running = lambda: False
        return e

    # 待推落盘、日志尾巴跨重启、清空、残缺隔离
    sd = tmpdir()
    logf = sd / "r.log"
    logf.write_text("2026-09-08 05:30:01 某个错\n", encoding="utf-8")
    e1 = build(sd)
    r0 = rec("2026-09-08/wuwa/1")
    r0.log_path = logf
    e1._pending[("OK-WW", "wuwa")] = r0
    e1._persist_pending()
    logf.unlink()
    e2 = build(sd)
    e2._persist_pending()
    e3 = build(sd)
    e3._pending.clear()
    e3._persist_pending()
    check("待推告警与日志尾巴跨重启并可清空", (
        hasattr(e1, "_recovered"), list(e2._pending), "某个错" in e3.log_tails.get(r0.run_id, ""), dict(build(sd)._pending),
    ), (False, [("OK-WW", "wuwa")], True, {}))

    sd_bad = tmpdir()
    State(sd_bad).save_pending({"pending": [collector.record_to_payload(rec("ok-1")), {"run_id": "缺时间"}], "recovered": []})
    w_eng = _grab(eng.log, logging.WARNING)
    try:
        eb = build(sd_bad)
    finally:
        eng.log.removeHandler(w_eng.handler)
    check("残缺 pending 不拖垮好记录且告警", ([r.run_id for r in eb._pending.values()], any("缺时间" in m for m in w_eng)), (["ok-1"], True))

    # bootstrap 首启接管
    sd_b = tmpdir()
    old = [rec(f"2026-09-01/wuwa/{i}") for i in range(3)]
    eb1 = build(sd_b, _Src(old))
    eb1._maybe_shutdown = eb1._maybe_daily_report = lambda *a, **k: False
    check("bootstrap 仅首次接管", (eb1.bootstrap(), eb1.tick(), build(sd_b, _Src(old)).bootstrap()), (3, 0, 0))

    # _scripts_running 3s 缓存 + 未知保守 + 进程名 + OK-WW 活性
    real_win, real_busy, real_any, real_okww = eng.config.IS_WINDOWS, eng._automas_busy, winproc.any_running, okww_overlay.okww_running
    real_okdir = os.environ.get("ARK_OKWW_DIR")
    asked: list[int] = []
    ans = [True]
    try:
        eng.config.IS_WINDOWS = True
        eng._automas_busy = lambda: (asked.append(1), ans[0])[1]
        winproc.any_running = lambda names: (winproc.ProcState.GONE, set())
        eng._SCRIPTS_CACHE.update(at=-1e9, val=False)
        a1, a2 = eng.Engine._scripts_running(), eng.Engine._scripts_running()
        ans[0] = False
        eng._SCRIPTS_CACHE["at"] -= eng._SCRIPTS_TTL + 1
        a3 = eng.Engine._scripts_running()
        n_asked = len(asked)
        ans[0] = None
        winproc.any_running = lambda names: (winproc.ProcState.UNKNOWN, set())
        eng._SCRIPTS_CACHE.update(at=-1e9, val=False)
        a_unk = eng.Engine._scripts_running()
        winproc.any_running = lambda names: (winproc.ProcState.ALIVE, {"Endfield.exe"}) if "Endfield.exe" in set(names) else (winproc.ProcState.GONE, set())
        eng._SCRIPTS_CACHE.update(at=-1e9, val=False)
        a_ef = eng.Engine._scripts_running()
        okd = tmpdir()
        logs = okd / "data" / "apps" / "ok-ww" / "working" / "logs"
        logs.mkdir(parents=True)
        (logs / "ok-script.log").write_text("x", encoding="utf-8")
        os.environ["ARK_OKWW_DIR"] = str(okd)
        winproc.any_running = lambda names: (winproc.ProcState.GONE, set())
        okww_overlay.okww_running = lambda: True
        eng._SCRIPTS_CACHE.update(at=-1e9, val=False)
        a_ok_act = eng.Engine._scripts_running()
        os.utime(logs / "ok-script.log", (time.time() - eng.OKWW_QUIET_MIN * 60 - 60,) * 2)
        eng._SCRIPTS_CACHE.update(at=-1e9, val=False)
        a_ok_quiet = eng.Engine._scripts_running()
        check("_scripts_running 缓存/保守/Endfield/OK-WW 活性",
              (a1, a2, n_asked, a3, eng._SCRIPTS_TTL <= 3.0, a_unk, a_ef, a_ok_act, a_ok_quiet),
              (True, True, 2, False, True, True, True, True, False))
    finally:
        eng.config.IS_WINDOWS, eng._automas_busy, winproc.any_running, okww_overlay.okww_running = real_win, real_busy, real_any, real_okww
        eng._SCRIPTS_CACHE.update(at=-1e9, val=False)
        if real_okdir is None:
            os.environ.pop("ARK_OKWW_DIR", None)
        else:
            os.environ["ARK_OKWW_DIR"] = real_okdir

    # tick 8 段 + fetch + modes 异常隔离 & HANDLE_TRIES 放弃与新版重跑
    steps = ("_monthcard_notice", "_flush_pending", "_weekly_gates", "_check_missed_runs",
             "_maybe_interim_report", "_maybe_deferred_update", "_maybe_daily_report", "_maybe_shutdown")
    e_iso = build()
    for broken in steps:
        ran: list[str] = []
        for s in steps:
            setattr(e_iso, s, (lambda n=s: (lambda *a, **k: (ran.append(n), (_ for _ in ()).throw(RuntimeError(n)) if n == broken else None)))())
        check(f"tick 隔离 {broken}", (_raised(e_iso.tick), [s for s in steps if s not in ran]), ("", []))
    e_iso.source = types.SimpleNamespace(fetch=lambda s: (_ for _ in ()).throw(OSError("unreadable")))
    ran2: list[str] = []
    for s in steps:
        setattr(e_iso, s, (lambda n=s: (lambda *a, **k: ran2.append(n)))())
    check("fetch 异常不阻其余 tick 段", (_raised(e_iso.tick), "_maybe_shutdown" in ran2), ("", True))

    real_skip = modes.process_skip
    try:
        modes.process_skip = lambda *a, **k: ["队列「早班」不见了"]
        es = build()
        for _ in range(4):
            es._observe_modes()
        check("跳过模式同类错只推一次", len(es.notifier.sent), 1)
    finally:
        modes.process_skip = real_skip

    sd_gu = tmpdir()
    src_gu = _Src([rec("bad")])
    eg = build(sd_gu, src_gu)
    eg.state.store.set("versions", "code", "v1")
    for s in steps:
        setattr(eg, s, lambda *a, **k: None)
    broken_flag, calls_gu = [True], []
    eg._handle = lambda r: (calls_gu.append(r.run_id), (_ for _ in ()).throw(RuntimeError("bad")) if broken_flag[0] else None)
    taken: list[str] = []
    gh = errwatch.ErrorKindAlert(Notes(), state_dir=tmpdir())
    gh._take = lambda r: taken.append(r.getMessage())
    logging.getLogger("ark").addHandler(gh)
    try:
        for _ in range(6):
            eg.tick()
    finally:
        logging.getLogger("ark").removeHandler(gh)
    eg2 = build(sd_gu, src_gu)
    eg2.state.store.set("versions", "code", "v2")
    for s in steps:
        setattr(eg2, s, lambda *a, **k: None)
    broken_flag[0] = False
    eg2._handle = lambda r: calls_gu.append(r.run_id)
    eg2.tick()
    check("HANDLE_TRIES 放弃与部署新版重跑", (len(taken), "不再重试" in "".join(taken), len(calls_gu), "bad" in eg2.state.seen, eg2.state.store.get("queues", "given_up")),
          (2, True, eng.HANDLE_TRIES + 1, True, None))

    # _flush_pending & retry_unsent 持久化
    sd_u = tmpdir()
    cfg_u = Config()
    cfg_u.state_dir, cfg_u.automas_dir = sd_u, None

    class _UN:
        def __init__(self): self.broken, self.sent = True, []
        def send(self, t, b, *, alert=False, daily=False):
            if self.broken or "第三条" in t:
                return ["down"]
            self.sent.append(t)
            return []

    un = _UN()
    eu = eng.Engine(cfg_u, source=None, state=State(sd_u), notifier=un)
    eu._scripts_running = lambda: False
    eu._script_running = lambda n: False
    handle._push_now(eu, "2026-11-26", "没干完", "r1", "⚠️ 一", "b")
    un.broken = False
    handle._flush_pending(eu)
    check("_flush_pending 清空内存与盘上 unsent", (eu._unsent_unresolved, State(sd_u).load_pending().get("unsent")), ([], []))
    un.broken = True
    handle._push_now(eu, "2026-11-26", "没干完", "r2", "⚠️ 第二条", "b")
    handle._push_now(eu, "2026-11-26", "没干完", "r3", "⚠️ 第三条", "b")
    un.broken = False
    handle.retry_unsent(eu)
    check("retry_unsent 部分送达仅留未送达项", ([x[2] for x in eu._unsent_unresolved], [x[2] for x in State(sd_u).load_pending().get("unsent", [])]), (["r3"], ["r3"]))


# ------------------------------------------------------------ 12. main loop parts & netretry

def _part_loop_and_netretry():
    """目录监听退避与 10 分钟告警、保活宽限、主循环推迟补做，以及 netretry/COS/官网/建表重试。"""
    _stub_win32()
    import boot_stages
    import service
    from _fakes import Clock, Log, Rows, _Stub
    from ark_relay.core import notify as netretry
    from ark_relay.features import automas_keeper as ak, maintenance as efstatus, needtable as build, phone, procwatch

    def set_time(t):
        for m in (service, procwatch, ak):
            m.time = t

    ak.win32con.FILE_NOTIFY_CHANGE_FILE_NAME, ak.win32con.FILE_NOTIFY_CHANGE_LAST_WRITE = 0x1, 0x10

    class _N:
        def __init__(self): self.sent = []
        def send(self, t, b, **k): self.sent.append(t); return []

    class _RL:
        def __init__(self): self.lines = []
        def _a(self, lv, f, *a, **k): self.lines.append((lv, f % a if a else f))
        def info(self, f, *a, **k): self._a("INFO", f, *a, **k)
        def warning(self, f, *a, **k): self._a("WARNING", f, *a, **k)
        def exception(self, f, *a, **k): self._a("ERROR", f, *a, **k)
        def loud(self): return [m for lv, m in self.lines if lv != "INFO"]

    now = [1000.0]
    set_time(types.SimpleNamespace(monotonic=lambda: now[0], sleep=lambda s: None))
    boom = _Stub("win32file")
    boom.FindFirstChangeNotification = lambda *a: (_ for _ in ()).throw(OSError("no"))
    ok_file = _Stub("win32file")
    ok_file.FindFirstChangeNotification = lambda *a: "h9"
    rearm_fail = _Stub("win32file")
    rearm_fail.FindNextChangeNotification = lambda h: (_ for _ in ()).throw(OSError("rearm"))
    rearm_fail.FindCloseChangeNotification = lambda h: None

    orig_file = ak.win32file
    try:
        ak.win32file = boom
        w = ak._DirWatch(types.SimpleNamespace(history_dir=Path("/nope"), poll_seconds=300), _N(), Log())
        w.handle = None
        delays = []
        for _ in range(5):
            now[0] = w.retry_at
            w.maybe_rebuild()
            delays.append(w.retry_delay)
        check("目录监听退避封顶 60s", delays, [10.0, 20.0, 40.0, 60.0, 60.0])

        # 断满 10 分钟仅报一次 WATCH_LOST，重建记 INFO 闭环，停服记 WARNING
        lg, n = _RL(), _N()
        ak.win32file = rearm_fail
        w2 = ak._DirWatch(types.SimpleNamespace(history_dir=Path("/nope"), poll_seconds=300), n, lg)
        w2.rearm()
        ak.win32file = boom
        now[0] = w2.lost_since + procwatch.OUTAGE_ALARM_SECONDS + 1
        w2.retry_at = now[0]
        w2.maybe_rebuild()
        now[0] += 61
        w2.retry_at = now[0]
        w2.maybe_rebuild()
        ak.win32file = ok_file
        now[0] += 61
        w2.retry_at = now[0]
        w2.maybe_rebuild()
        check("目录监听 10 分钟告警一次+重建闭环", (len(lg.loud()), n.sent, any("期间报过群" in m for _, m in lg.lines)),
              (1, [ak.texts.WATCH_LOST], True))

        w2.handle, w2.retry_at = None, now[0] + 5.0
        check("cap_wait 限睡眠不越重建/定时扫描", (w2.cap_wait(3600.0), (setattr(w2, "retry_at", now[0] + 9999), w2.cap_wait(3600.0))[1]), (5.0, 300.0))
    finally:
        ak.win32file = orig_file

    # _AutomasKeeper 阈值告警与窗口宽限 + _fired + _loop 推迟补做
    orig_k = (ak._automas_running, ak._automas_shell_running, ak._installer_running, boot_stages._revive_automas)
    try:
        revived: list[int] = []
        k = ak._AutomasKeeper.__new__(ak._AutomasKeeper)
        k.log, k.notifier, k.handle, k.wmi_alive, k.gone = Log(), _N(), None, {"ok": True}, None
        k.revive_failures, k.revive_alerted, k.shell_only_since, k.shell_grace_noted = ak.REVIVE_ALERT_AFTER - 1, False, None, False
        k.revive_deadline, k.revive_wait, k.next_check = now[0] + 30.0, float(ak.REVIVE_FIRST_WAIT), 0.0
        check("保活 cap_wait 限到 deadline", k.cap_wait(3600.0), 30.0)
        ak._automas_running, ak._automas_shell_running, ak._installer_running = (lambda: False), (lambda: False), (lambda: False)
        boot_stages._revive_automas = lambda: revived.append(1)
        k._revive(1000.0)
        k._revive(1000.0)
        check("保活连败达阈值只告一次", k.notifier.sent, [ak.texts.AUTOMAS_DOWN])
        ak._automas_shell_running = lambda: True
        k.shell_only_since, revived[:] = None, []
        k._revive(2000.0)
        k._revive(2000.0 + ak.SHELL_GRACE_SECONDS - 1)
        r_before = list(revived)
        k._revive(2000.0 + ak.SHELL_GRACE_SECONDS)
        check("保活窗口在先宽限超时再拉", (r_before, revived), ([], [1]))
    finally:
        ak._automas_running, ak._automas_shell_running, ak._installer_running, boot_stages._revive_automas = orig_k

    lit = {1, 2, 3}
    ak.win32event = types.SimpleNamespace(WAIT_OBJECT_0=0, WaitForSingleObject=lambda h, ms: 0 if h in lit else 258,
                                          WaitForMultipleObjects=lambda h, a, ms: next(waits))
    check("_fired 返回所有就绪句柄", ak._fired([0, 1, 2, 3], 1), {1, 2, 3})
    waits, order = iter([258, 0]), []
    saved_loop = (ak.automas_keeper._AutomasKeeper, ak.day_roll._DayRoll, ak.dirwatch._DirWatch)
    try:
        ak.automas_keeper._AutomasKeeper = lambda *a: types.SimpleNamespace(proc_evt="p", handle=None, cap_wait=lambda w: w, on_process_started=lambda: None, stopping=lambda: None, check=lambda *x: None)
        ak.day_roll._DayRoll = lambda *a: types.SimpleNamespace(cap_wait=lambda w: w, check=lambda: order.append("dayroll"))
        ak.dirwatch._DirWatch = lambda *a: types.SimpleNamespace(handle=None, maybe_rebuild=lambda: None, cap_wait=lambda w: w, stopping=lambda: None, close=lambda: None)
        ak._loop(types.SimpleNamespace(stop_event="s"), types.SimpleNamespace(),
                 types.SimpleNamespace(next_deadline=lambda: None, scripts_running=lambda: False, tick=lambda: order.append("tick")),
                 _N(), types.SimpleNamespace(last_fetch_ok=True), lambda why: order.append(f"collect:{why}"), [True], Log())
    finally:
        ak.automas_keeper._AutomasKeeper, ak.day_roll._DayRoll, ak.dirwatch._DirWatch = saved_loop
    check("推迟待办在 tick 前补做", order, ["collect:推迟补做", "tick", "dayroll"])

    # netretry.transient / call / COS / 公告 / 需求表重试
    http_err = lambda c: urllib.error.HTTPError("https://x.invalid/k", c, "t", {}, None)  # noqa: E731
    for exc, want in ((TimeoutError(), True), (http.client.IncompleteRead(b""), True), (ConnectionResetError(54, "r"), True),
                      (http_err(502), True), (http_err(503), True), (http_err(504), True),
                      (http_err(404), False), (http_err(403), False), (http_err(500), False), (ValueError(), False)):
        check(f"transient {type(exc).__name__}", netretry.transient(exc), want)

    rows = Rows()
    netretry._log_netretry.addHandler(rows)
    netretry._log_netretry.setLevel(logging.DEBUG)
    netretry._rng.seed(7)

    def run_call(ans_list, limit=8.0, cost=0.3):
        clk, seen = Clock(), []
        rows.rows.clear()
        def fn(left):
            seen.append(round(left, 2))
            clk.t += cost
            g = ans_list.pop(0)
            if isinstance(g, BaseException):
                raise g
            return g
        try:
            return netretry.call(fn, "测", limit, detail="https://x.invalid", clock=clk, sleep=clk.sleep), seen, list(rows.rows)
        except Exception as exc:  # noqa: BLE001
            return exc, seen, list(rows.rows)

    o1, s1, l1 = run_call([ConnectionResetError(54, "r"), "ok"])
    o2, s2, _ = run_call([http_err(503), http_err(502), http_err(504)])
    o3, s3, _ = run_call([http_err(404)])
    o4, s4, _ = run_call([TimeoutError("to"), "ok"], limit=8.0, cost=8.0)
    check("netretry.call 时限/重试/非瞬态", (o1, s1[0], 0 < s1[1] < 7.7, [lv for lv, _ in l1], getattr(o2, "code", None), len(s2), len(s3), len(s4)),
          ("ok", 8.0, True, ["INFO", "INFO"], 504, netretry._RETRIES, 1, 1))

    class _Resp:
        def __init__(self, body=b"", status=200): self.body, self.status = body, status
        def read(self): return self.body
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def scripted(ans_list):
        cs = []
        def uo(req, timeout=None):
            cs.append(timeout)
            g = ans_list.pop(0)
            if isinstance(g, BaseException):
                raise g
            return g
        return uo, cs

    real_uo, real_sl, real_bsl = urllib.request.urlopen, netretry._sleep, build.time.sleep
    netretry._sleep = build.time.sleep = lambda s: None
    cos = types.SimpleNamespace(host="b.cos.example.invalid", authorization=lambda m, k: "sig")
    try:
        urllib.request.urlopen, cs = scripted([ConnectionResetError(54, "r"), _Resp()])
        check("COS 写入瞬态重试", (phone.cos_put(cos, "k", b"{}", 8), len(cs)), (None, 2))
        urllib.request.urlopen, cs = scripted([http_err(403)])
        check("COS 403 不重试", (phone.cos_put(cos, "k", b"{}", 8), len(cs)), ("回 403", 1))
        urllib.request.urlopen, cs = scripted([http_err(503), _Resp(b"body")])
        check("COS 读取 503 重试", (phone.cos_get(cos, "k", 8), len(cs)), ((b"body", ""), 2))
        urllib.request.urlopen, cs = scripted([http_err(404)])
        check("COS 404 不重试", (phone.cos_get(cos, "k", 8), len(cs)), ((None, ""), 1))
        hb = phone.Heartbeat("ark-t", tmpdir(), post=lambda p, t: None, cos=cos)
        urllib.request.urlopen, cs = scripted([ConnectionResetError(54, "r"), _Resp()])
        check("平时心跳不重试", (hb.cos_beat(), len(cs)), (False, 1))
        urllib.request.urlopen, cs = scripted([ConnectionResetError(54, "r"), _Resp()])
        check("关机 bye 心跳重试", (hb.cos_beat(bye=True), len(cs)), (True, 2))
        urllib.request.urlopen, cs = scripted([http_err(503), _Resp(b'{"data":{"list":[]}}')])
        check("终末地公告 503 重试", (efstatus.update_hint(strict=True), len(cs)), ("", 2))
        seq = [http_err(503), ConnectionResetError(54, "r"), "ok"]
        check("需求表建表重试", build._retry(lambda: (_ for _ in ()).throw(seq.pop(0)) if isinstance(seq[0], BaseException) else seq.pop(0)), "ok")
    finally:
        urllib.request.urlopen, netretry._sleep, build.time.sleep = real_uo, real_sl, real_bsl
        netretry._log_netretry.removeHandler(rows)


if __name__ == "__main__":
    sys.exit(run_parts([
        _part_texts_gate,
        _part_texts_faults_and_plain,
        _part_user_switches_contract,
        _part_daily_and_techlog,
        _part_report_due_and_midnight,
        _part_ledger_and_scoreboard,
        _part_collector_truth_and_names,
        _part_logfile_and_poweroff,
        _part_config_and_writers,
        _part_config_skip,
        _part_engine_and_unsent,
        _part_loop_and_netretry,
    ]))
