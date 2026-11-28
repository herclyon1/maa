"""Batch 3B 全套回归与对抗测试：
1. maafw_parser 唯一结构化事件/OCR 解析层（免疫 param_.expected 投毒、双目录/毫秒名/.tmp/.gz/双进程去重）；
2. collector_maaend + machinechecks #30 同源漏洞堵死（时间窗 + 结构化 OCR 命中）；
3. outcome.py 行级中英归一化（废除全文 str.replace 洗绿、修复反向条目、保留 #213 拆壳）+ echofarm/activity zh_CN；
4. handle.py 收紧 MAAEND_NOTHING_TO_RUN 整段存根判定；
5. collect_watch + maaend_watchdog 双目录与抗活锁（go-service 缺席但日志推进 0 误杀、停滞才杀、保留 #187）；
6. maa_start_watchdog 三信号联合判断（陌生热更新节点 / AUTO-MAS app.log / winproc 模拟器 I/O 增量）；
7. scripts/windows/smoke.py AST 导入图与 scripts/windows/run-probe.py SQLite history.db + JSON 回退。
"""
from __future__ import annotations

# ruff: noqa: PLC0415
import contextlib
from datetime import datetime, timedelta
import gzip
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import types

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _parts import check, fx_dir, run_parts, tmpdir

ROOT = Path(__file__).resolve().parents[2]
RELAY = ROOT / "relay"
sys.path.insert(0, str(RELAY))


def _load_script(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------------------
# 1. maafw_parser 结构化事件/OCR 解析、投毒免疫、双目录与轮转去重 + #30
# ---------------------------------------------------------------------------

def _part_maafw_parser_and_poison_immunity():
    from ark_relay.core import maafw_parser as mp, texts
    from ark_relay.core.config import RunRecord, SERVER_TZ
    from ark_relay.features import collector_maaend as cm, machinechecks as mc_runs

    check("K2: maafw_parser 日志器严格遵循 ark.<模块名> 并在 texts._RELAY_PARTS 登记",
          (mp.log.name, mp.log.name in texts._RELAY_PARTS),
          ("ark.maafw_parser", True))

    print("[1.1 param_.expected 投毒免疫（仓储空间已满 / 登录认证已失效 / 协议更新）]")
    poison_ocr = (
        '[2026-11-28 09:32:10.123][DBG][Px6464][Tx100][OCRer.cpp][L90][MaaNS::VisionNS::OCRer::analyze] '
        'CheckNotice [cache_=null] [all_results_=[{"box":[10,10,50,20],"score":0.99,"text":"正常战斗中"}]] '
        '[filtered_results_=[]] [best_result_=null] [cost=20ms] '
        '[param_.expected=["仓储空间已满","登录认证已失效","请您仔细阅读并同意以下协议"]]'
    )
    check("ocr_hit_texts 物理丢弃 param_.expected 只返真实识别文本", mp.ocr_hit_texts(poison_ocr), ["正常战斗中"])
    check("投毒行不含仓储空间已满", mp.ocr_hit_contains(poison_ocr, "仓储空间已满"), False)
    check("投毒行不含登录认证已失效", mp.ocr_hit_contains(poison_ocr, "登录认证已失效"), False)
    check("投毒行不含协议更新", mp.ocr_hit_contains(poison_ocr, cm.AGREEMENT_TEXT), False)

    # 真实 OCR 命中（含原始 UTF-8 与 \uXXXX 转义）
    real_ocr = (
        '[2026-11-28 09:33:11.456][DBG][Px6464][Tx100][OCRer.cpp][L90][MaaNS::VisionNS::OCRer::analyze] '
        'CheckBag [all_results_=[{"box":[10,10,90,20],"score":0.99,"text":"因仓储空间已满，部分物品未能完全领取"}]] '
        '[param_.expected=["获得道具"]]'
    )
    escaped_logout = (
        '[2026-11-28 09:34:12.789][DBG][Px6464][Tx100][OCRer.cpp][L90] '
        '[all_results_=[{"text":"' + json.dumps("登录认证已失效，请重新登录").strip('"') + '"}]] '
        '[param_.expected=[]]'
    )
    check("真实 OCR 命中仓储空间已满", mp.ocr_hit_contains(real_ocr, "仓储空间已满"), True)
    check("JSON \\uXXXX 转义命中登录认证已失效", mp.ocr_hit_contains(escaped_logout, "登录认证已失效"), True)

    # 回归 Defect 3：大小写/混合大小写/半转义 \uXXXX、含 [param_. 的事件行、前置 [param_.expected] 的非事件行
    upper_u_line = (
        '[2026-11-28 09:34:20.000][DBG][Px6464][Tx100][OCRer.cpp][L90] '
        r'[all_results_=[{"text":"\u4ED3\u50A8\u7A7A\u95F4\u5DF2\u6EE1"}]] [param_.expected=[]]'
    )
    mixed_u_line = (
        '[2026-11-28 09:34:21.000][DBG][Px6464][Tx100][OCRer.cpp][L90] '
        r'[all_results_=[{"text":"仓储\u7A7a\u95F4已满"}]] [param_.expected=[]]'
    )
    wire_forms = mp._needle_wire_forms(["仓储空间已满"])
    check("_needle_wire_forms 同时生成小写与大写 \\uXXXX",
          (r"\u4ed3\u50a8\u7a7a\u95f4\u5df2\u6ee1" in wire_forms,
           r"\u4ED3\u50A8\u7A7A\u95F4\u5DF2\u6EE1" in wire_forms),
          (True, True))
    check("大写 \\uXXXX: ocr_hit_texts 与 ocr_hit_contains 口径一致",
          (mp.ocr_hit_texts(upper_u_line), mp.ocr_hit_contains(upper_u_line, "仓储空间已满")),
          (["仓储空间已满"], True))
    check("混合大小写/半转义 \\uXXXX: ocr_hit_texts 与 ocr_hit_contains 口径一致",
          (mp.ocr_hit_texts(mixed_u_line), mp.ocr_hit_contains(mixed_u_line, "仓储空间已满")),
          (["仓储空间已满"], True))

    ev_with_param_token = (
        '[2026-11-28 09:35:05.100][INF][Px6464][Tx200][Utils/EventDispatcher.hpp][L77]'
        '[MaaNS::EventDispatcher::notify] !!!OnEventNotify!!! [handle=true] '
        '[msg=Node.Recognition.Succeeded] '
        '[details={"name":"check[param_.x]","param":{"expected":["仓储空间已满"]},'
        '"reco_detail":{"best":{"text":"登录认证已失效"}}}]'
    )
    check("结构化事件行含 [param_.x] 节点名：优先 parse_event_line 不截坏 JSON，命中真实 text 且跳过 param.expected",
          (mp.ocr_hit_texts(ev_with_param_token),
           mp.ocr_hit_contains(ev_with_param_token, "登录认证已失效"),
           mp.ocr_hit_contains(ev_with_param_token, "仓储空间已满")),
          (["登录认证已失效"], True, False))

    reordered_ocr = (
        '[2026-11-28 09:35:10.000][DBG][Px6464][Tx100][OCRer.cpp][L90] '
        '[param_.expected=["登录认证已失效"]] [param_.replace=[["[a]","b"]]] '
        '[all_results_=[{"box":[1,2,3,4],"score":0.98,"text":"仓储空间已满"}]]'
    )
    check("非事件行 [param_.expected] 排在 [all_results_=] 前面：仅剥离配置块，保留后续真实识别结果",
          (mp.ocr_hit_texts(reordered_ocr),
           mp.ocr_hit_contains(reordered_ocr, "仓储空间已满"),
           mp.ocr_hit_contains(reordered_ocr, "登录认证已失效")),
          (["仓储空间已满"], True, False))

    edge_dir = tmpdir("mp-edge-")
    (edge_dir / "debug").mkdir()
    (edge_dir / "debug" / "maafw.log").write_text(
        upper_u_line + "\n" + mixed_u_line + "\n" + ev_with_param_token + "\n" + reordered_ocr + "\n",
        encoding="utf-8",
    )
    check("find_ocr_hits 同步检出大写/半转义/前置param非事件行中的仓储空间已满（3条，排除事件行param投毒）",
          len(mp.find_ocr_hits(edge_dir, "仓储空间已满", dedup=False)), 3)
    check("find_ocr_hits 同步检出含 [param_.x] 事件行中的登录认证已失效（1条，排除前置param投毒）",
          len(mp.find_ocr_hits(edge_dir, "登录认证已失效", dedup=False)), 1)

    # 结构化事件行 parse_event_line（同时跳过事件内的 param/expected 规则配置区）
    ev_poison = (
        '[2026-11-28 09:35:00.250][INF][Px6464][Tx200][Utils/EventDispatcher.hpp][L77]'
        '[MaaNS::EventDispatcher::notify] !!!OnEventNotify!!! [handle=true] '
        '[msg=Node.Recognition.Succeeded] '
        '[details={"name":"CheckDialog","param":{"expected":["仓储空间已满","登录认证已失效"]},'
        '"reco_detail":{"all":[{"text":"常规界面"}]}}]'
    )
    ev = mp.parse_event_line(ev_poison)
    check("parse_event_line 正确解出 msg/handle/pid/notify",
          (ev is not None and ev.msg, ev is not None and ev.handle,
           ev is not None and ev.pid, ev is not None and ev.is_notify),
          ("Node.Recognition.Succeeded", "true", 6464, True))
    check("事件 JSON 中 param.expected 被物理跳过，仅抽 reco_detail.all.text",
          mp.ocr_hit_texts(ev_poison), ["常规界面"])
    check("事件 JSON 规则投毒不命中", mp.ocr_hit_contains(ev_poison, ("仓储空间已满", "登录认证已失效")), False)

    print("[1.2 双目录 debug/ + cpp-algo/debug/ + .93 毫秒名 + .tmp + .gz + 双进程回显去重]")
    check("bak_time 兼容不补零毫秒 .93 = 93 ms",
          mp.bak_time("maafw.bak.2026.11.20-09.40.02.93.log.gz"),
          datetime(2026, 11, 20, 9, 40, 2, 93000))
    check("bak_time 忽略 .tmp", mp.bak_time("maafw.bak.2026.11.20-09.40.02.93.log.gz.tmp"), None)

    end_dir = tmpdir("mp-dual-")
    dbg = end_dir / "debug"
    cpp_dbg = dbg / "cpp-algo" / "debug"
    cpp_dbg.mkdir(parents=True)

    # 主目录：同一轮转同时有 .log 与 .log.gz（应只读 .log 一次）+ 未写完 .tmp（应忽略）+ 活跃 maafw.log
    rot_line = (
        '[2026-11-28 09:31:00.100][DBG][Px1001][Tx1][OCRer.cpp] '
        '[all_results_=[{"text":"因仓储空间已满，无法领取"}]] [param_.expected=[]]\n'
    )
    (dbg / "maafw.bak.2026.11.28-09.32.00.93.log").write_text(rot_line, encoding="utf-8")
    (dbg / "maafw.bak.2026.11.28-09.32.00.93.log.gz").write_bytes(gzip.compress(rot_line.encode("utf-8")))
    (dbg / "maafw.bak.2026.11.28-09.32.00.93.log.gz.tmp").write_bytes(b"corrupt half-written")
    # 活跃主日志：含投毒行 + 双进程回显事件行（Px1001）
    ev_main = (
        '[2026-11-28 09:33:05.100][INF][Px1001][Tx1][Utils/EventDispatcher.hpp][L77]'
        '[MaaNS::EventDispatcher::notify] !!!OnEventNotify!!! [handle=true] '
        '[msg=Tasker.Task.Starting] [details={"entry":"AutoCollectSchedule","task_id":1}]\n'
    )
    ev_echo = (
        '[2026-11-28 09:33:05.900][INF][Px2002][Tx9][Utils/EventDispatcher.hpp][L77]'
        '[MaaNS::EventDispatcher::notify] !!!OnEventNotify!!! [handle=true] '
        '[msg=Tasker.Task.Starting] [details={"entry":"AutoCollectSchedule","task_id":1}]\n'
    )
    (dbg / "maafw.log").write_text(poison_ocr + "\n" + ev_main, encoding="utf-8")
    # cpp-algo/debug/：独立 .log.gz（含协议更新 OCR）+ 活跃 maafw.log（含双进程回显与更新的事件时间戳）
    cpp_gz_line = (
        '[2026-11-28 09:31:30.200][DBG][Px2002][Tx9][OCRer.cpp] '
        '[all_results_=[{"text":"请您仔细阅读并同意以下协议。"}]] [param_.expected=[]]\n'
    )
    (cpp_dbg / "maafw.bak.2026.11.28-09.32.10.50.log.gz").write_bytes(gzip.compress(cpp_gz_line.encode("utf-8")))
    ev_cpp_new = (
        '[2026-11-28 09:36:12.400][INF][Px2002][Tx9][Utils/EventDispatcher.hpp][L77]'
        '[MaaNS::EventDispatcher::notify] !!!OnEventNotify!!! [handle=true] '
        '[msg=Node.PipelineNode.Succeeded] [details={"name":"AutoCollectRoute1","task_id":1}]\n'
    )
    (cpp_dbg / "maafw.log").write_text(ev_echo + ev_cpp_new, encoding="utf-8")

    files = mp.fw_files(end_dir, datetime(2026, 11, 28, 9, 30), datetime(2026, 11, 28, 9, 37))
    names = [f.name for f in files]
    check("同次轮转 .log 与 .log.gz 只保留纯文本 .log 一次", sum("09.32.00.93" in n for n in names), 1)
    check("自动忽略 .tmp 临时文件", any(n.endswith(".tmp") for n in names), False)
    check("同步覆盖 cpp-algo/debug .log.gz", any("09.32.10.50.log.gz" in n for n in names), True)

    dedup_lines = list(mp.iter_fw_lines(end_dir, datetime(2026, 11, 28, 9, 33), datetime(2026, 11, 28, 9, 34), dedup=True))
    check("双进程 0.8s 回显事件去重为 1 条",
          sum("AutoCollectSchedule" in ln for ln in dedup_lines), 1)

    hits_bag = mp.find_ocr_hits(end_dir, "仓储空间已满", datetime(2026, 11, 28, 9, 30), datetime(2026, 11, 28, 9, 37))
    check("find_ocr_hits 仅命中真实仓储已满 1 条（不重复读 .gz、不受 param_.expected 投毒）", len(hits_bag), 1)
    hits_agr = mp.find_ocr_hits(end_dir, cm.AGREEMENT_TEXT, datetime(2026, 11, 28, 9, 30), datetime(2026, 11, 28, 9, 37))
    check("find_ocr_hits 命中 cpp-algo/debug/.log.gz 里的协议更新", len(hits_agr), 1)
    check("latest_progress_stamp 跨双目录取到最新事件时间戳", mp.latest_progress_stamp(end_dir), "2026-11-28 09:36:12.400")

    print("[1.3 堵死 collector_maaend + machinechecks #30 同源漏洞（投毒 + 跨时间窗）]")
    poison_dir = tmpdir("mp-c30-")
    (poison_dir / "debug").mkdir()
    # 写入：昨天真满包行（窗口外）+ 今天同秒 param_.expected 投毒行（规则定义非真实命中）
    old_real = (
        '[2026-11-27 09:53:40.000][DBG][Px1][Tx1][OCRer.cpp] '
        '[all_results_=[{"text":"因仓储空间已满，部分物品未能完全领取"}]] [param_.expected=[]]\n'
    )
    today_poison = (
        '[2026-11-28 09:53:40.000][DBG][Px1][Tx1][OCRer.cpp] '
        '[all_results_=[{"text":"确认领取"}]] [param_.expected=["仓储空间已满"]]\n'
    )
    (poison_dir / "debug" / "maafw.log").write_text(old_real + today_poison, encoding="utf-8")

    run_log = (
        "[2026-11-28 09:50:00.000] 任务开始: 🎱基质刷取\n"
        "[2026-11-28 09:53:13.000] 👆点击确认领取按钮\n"
        "[2026-11-28 09:53:38.000] 任务失败: 🎱基质刷取\n"
    )
    lp = poison_dir / "run.log"
    lp.write_text(run_log, encoding="utf-8")
    parsed = cm.parse_maaend_log(lp, poison_dir)
    check("投毒 + 昨日旧行不误判为今天背包满了", parsed.get("maaend_fail_causes"), None)
    check("未满包时仍附带原始失败日志", bool((parsed.get("maaend_claim_lines") or {}).get("基质刷取")), True)

    rec = RunRecord(
        run_id="2026-11-28/endfield/MaaEnd-05-50-00",
        script="MaaEnd",
        user="endfield",
        started=datetime(2026, 11, 28, 9, 50, 0, tzinfo=SERVER_TZ),
        finished=datetime(2026, 11, 28, 9, 53, 38, tzinfo=SERVER_TZ),
        ok=False,
        failed_tasks=["基质刷取"],
        raw=parsed,
    )
    res30 = mc_runs._c30({"rec": rec, "raw": parsed, "log_text": run_log, "maaend_dir": str(poison_dir)})
    check("#30 走时间窗 + 结构化 OCR：免疫昨日真行与今日 param_.expected 投毒，判 PASS 带原始日志",
          (res30 is not None and res30.status, "原始日志" in (res30.evidence if res30 else "")),
          ("PASS", True))

    # 回归口径对齐：run_log 混入真实框架 OCR 行时 collector_maaend 与 machinechecks #30 100% 一致
    mixed_dir = tmpdir("mp-c30-align-")
    (mixed_dir / "debug").mkdir()
    run_log_with_fw_hit = (
        "[2026-11-28 09:50:00.000] 任务开始: 🎱基质刷取\n"
        "[2026-11-28 09:53:13.000] 👆点击确认领取按钮\n"
        '[2026-11-28 09:53:20.000][DBG][Px1][Tx1][OCRer.cpp] '
        '[all_results_=[{"text":"因仓储空间已满，部分物品未能完全领取"}]] [param_.expected=[]]\n'
        "[2026-11-28 09:53:38.000] 任务失败: 🎱基质刷取\n"
    )
    lp_mix = mixed_dir / "run_mix.log"
    lp_mix.write_text(run_log_with_fw_hit, encoding="utf-8")
    parsed_mix = cm.parse_maaend_log(lp_mix, mixed_dir)
    check("run_log 混入真实框架 OCR 满包行 -> collector_maaend 认出背包满了",
          parsed_mix.get("maaend_fail_causes"), {"基质刷取": cm.BAG_FULL})
    rec_mix = RunRecord(
        run_id="2026-11-28/endfield/MaaEnd-05-50-01",
        script="MaaEnd",
        user="endfield",
        started=datetime(2026, 11, 28, 9, 50, 0, tzinfo=SERVER_TZ),
        finished=datetime(2026, 11, 28, 9, 53, 38, tzinfo=SERVER_TZ),
        ok=False,
        failed_tasks=["基质刷取"],
        raw=parsed_mix,
    )
    res30_mix = mc_runs._c30({"rec": rec_mix, "raw": parsed_mix, "log_text": run_log_with_fw_hit, "maaend_dir": str(mixed_dir)})
    check("#30 与 collector_maaend 口径统一：混入 run_log 的真实框架 OCR 满包行同样判 PASS",
          (res30_mix is not None and res30_mix.status, cm.BAG_FULL in (res30_mix.evidence if res30_mix else "")),
          ("PASS", True))


# ---------------------------------------------------------------------------
# 2. outcome.py 防洗绿 + 反向条目修复 + echofarm / activity zh_CN 统一
# ---------------------------------------------------------------------------

def _part_outcome_echofarm_activity_zh():
    from ark_relay.core.config import SERVER_TZ
    from ark_relay.features import activity, echofarm, outcome, weeklyboss

    print("[2.1 outcome.py ERROR/CRITICAL/Traceback/OCR 堆栈内嵌状态词 → 0 洗绿]")
    real_cat = tmpdir("okww-cat-")
    (real_cat / outcome.PO_REL).parent.mkdir(parents=True)
    shutil.copy(fx_dir(Path(__file__), "fixtures") / "okww-i18n" / "ok-v3.7.19.po", real_cat / outcome.PO_REL)
    old_env = os.environ.get("ARK_OKWW_DIR")
    os.environ["ARK_OKWW_DIR"] = str(real_cat)
    try:
        err_stack = (
            "2026-11-28 09:20:00,000 ERROR TaskExecutor DailyTask:每日任务已完成\n"
            "2026-11-28 09:20:01,000 CRITICAL TaskExecutor TacetTask:体力已用尽\n"
            "2026-11-28 09:20:02,000 ERROR TaskExecutor DailyTask:崩溃时包含「每日任务已完成」与「体力已用尽」 Traceback (most recent call last):\n"
            "  File \"DailyTask.py\", line 88, in run\n"
            "    assert msg == '每日任务已完成'\n"
            "RuntimeError: 每日任务已完成 / 体力已用尽 / 体力不足\n"
            "2026-11-28 09:20:03,000 INFO TaskExecutor DailyTask:ocr_result [Box(每日任务已完成), Box(体力已用尽)]\n"
            "2026-11-28 09:20:04,000 INFO TaskExecutor FarmEchoTask:整屏读到 [每日任务已完成_1.00, 体力已用尽_1.00]\n"
        )
        norm = outcome.normalize_okww_log(err_stack)
        check("ERROR/CRITICAL/Traceback/OCR 中 0 处被洗成 Daily Task Completed",
              "Daily Task Completed" in norm, False)
        check("ERROR/CRITICAL/Traceback/OCR 中 0 处被洗成 used all stamina",
              "used all stamina" in norm, False)
        check("ERROR/CRITICAL/Traceback/OCR 中 0 处被洗成 not enough stamina",
              "not enough stamina" in norm, False)
        check("原始报错文本完好保留", ("RuntimeError: 每日任务已完成 / 体力已用尽 / 体力不足" in norm), True)

        # 修复第 443 行反向条目：中文「乐园任务完成, 已达到上限」-> 英文，且 _okww_steps 照常识别完成
        garden_zh = "2026-11-28 09:25:00,000 INFO TaskExecutor GardenTask:乐园任务完成, 已达到上限\n"
        garden_norm = outcome.normalize_okww_log(garden_zh)
        check("修复第 443 行反向条目：乐园任务完成 -> Garden task completed; limit reached",
              "Garden task completed; limit reached" in garden_norm, True)
        check("_okww_steps 识别归一化后的周常乐园完成",
              outcome._okww_steps(garden_norm, 0), ["周常乐园（本周已完成）"])

        # 保留 #213 拆壳与已知/未知报错白话告警
        tb_213 = (
            "2026-11-28 09:21:00,000 ERROR TaskExecutor TaskExecutor:📅 每日任务异常停止 Traceback (most recent call last):\n"
            '  File "D:\\ark\\okww\\src\\task\\ForgeryTask.py", line 102, in run\n'
            "RuntimeError: wait condition failed while walking\n"
        )
        check("#213 拆壳与走位超时翻译完好保留",
              outcome._okww_error(tb_213), "凝素领域：进场走位时等不到进入战斗（超时）")
    finally:
        if old_env is None:
            os.environ.pop("ARK_OKWW_DIR", None)
        else:
            os.environ["ARK_OKWW_DIR"] = old_env

    print("[2.2 echofarm 纯中文 zh_CN 日志正常识别进度，免疫 ERROR 假进度]")
    ef_dir = tmpdir("ef-zh-")
    ef_log = ef_dir / "ok-script.log"
    ef_log.write_text(
        "2026-11-28 23:00:00,000 INFO TaskExecutor FarmEchoTask:首领传送准备结果：True\n"
        "2026-11-28 23:01:00,000 INFO TaskExecutor FarmEchoTask:进入战斗，控物状态：True\n"
        "2026-11-28 23:02:00,000 INFO TaskExecutor FarmEchoTask:行走搜索声骸成功\n"
        "2026-11-28 23:03:00,000 INFO TaskExecutor FarmEchoTask:重新传送后行走搜索声骸成功\n"
        "2026-11-28 23:10:00,000 ERROR TaskExecutor FarmEchoTask:崩溃：进入战斗，控物状态：True 行走搜索声骸成功\n",
        encoding="utf-8",
    )
    orig_log = weeklyboss._okww_log
    weeklyboss._okww_log = lambda: ef_log
    try:
        t_start = datetime(2026, 11, 28, 22, 55, 0, tzinfo=SERVER_TZ)
        t_now = datetime(2026, 11, 28, 23, 11, 0, tzinfo=SERVER_TZ)
        cnt = echofarm.progress_since(t_start)
        qm = echofarm.quiet_minutes(now=t_now, since=t_start)
    finally:
        weeklyboss._okww_log = orig_log
    check("zh_CN 4 条真实进度行全部计入，第 5 条 ERROR 假进度不计入", cnt, 4)
    check("quiet_minutes 从 23:03（最后真实进展）算起为 8 分钟，而非 23:10 ERROR 行",
          qm is not None and 7.9 <= qm <= 8.1, True)

    print("[2.3 activity.morning 支持 zh_CN 体力已用尽 / 体力不足，拒绝 ERROR 洗绿触发]")
    automas = tmpdir("act-zh-")
    (automas / "config").mkdir()
    (automas / "config" / "QueueConfig.json").write_text(json.dumps({
        "instances": [{"uid": "q1"}],
        "q1": {
            "Info": {"Name": "Evening", "TimeEnabled": True},
            "SubConfigsInfo": {
                "TimeSet": {"t1": {"Info": {"Enabled": True, "Time": "21:30"}}},
                "QueueItem": {"i1": {"Info": {"ScriptId": "s1"}}},
            },
        },
    }), encoding="utf-8")

    def _run_morning(log_text: str):
        sd = tmpdir("act-sd-")
        group = []
        eng = types.SimpleNamespace(
            cfg=types.SimpleNamespace(state_dir=sd, automas_dir=automas),
            notifier=types.SimpleNamespace(send_group=lambda t, b: (group.append((t, b)), [])[1]),
        )
        rec = types.SimpleNamespace(
            script="OK-WW",
            run_id="OK-WW-05-20-00",
            started=datetime(2026, 11, 28, 9, 20, tzinfo=SERVER_TZ),
            finished=datetime(2026, 11, 28, 9, 30, tzinfo=SERVER_TZ),
        )
        checks = [outcome.Check(activity.LABEL, False, "今天活跃 80 分，未满 100")]
        activity.morning(eng, rec, log_text, checks)
        return checks[0].ok, bool(activity.read(sd, "2026-11-28")), len(group)

    ok_used, booked_used, pushed_used = _run_morning(
        "2026-11-28 09:28:00,000 INFO TaskExecutor TacetTask:体力已用尽\n"
    )
    check("zh_CN 体力已用尽 -> 正常记晚班补", (ok_used, booked_used, pushed_used), (True, True, 1))
    ok_short, booked_short, pushed_short = _run_morning(
        "2026-11-28 09:28:00,000 INFO TaskExecutor DomainTask:体力不足\n"
    )
    check("zh_CN 体力不足 -> 正常记晚班补", (ok_short, booked_short, pushed_short), (True, True, 1))
    ok_err, booked_err, pushed_err = _run_morning(
        "2026-11-28 09:28:00,000 ERROR TaskExecutor TacetTask:体力已用尽\n"
        "RuntimeError: 体力不足\n"
    )
    check("ERROR / Traceback 中夹带体力已用尽 -> 绝不误记晚班补",
          (ok_err, booked_err, pushed_err), (False, False, 0))

    # 回归 Defect 1：自定义 ok.po 含未枚举词条（not enough to continue / nightmare nest unreachable），
    # 严禁 normalize() 在任何非 INFO/DEBUG 行上调用词表洗绿
    custom_cat = tmpdir("okww-custom-po-")
    (custom_cat / outcome.PO_REL).parent.mkdir(parents=True)
    (custom_cat / outcome.PO_REL).write_text(
        'msgid "not enough to continue"\n'
        'msgstr "体力不足以继续"\n\n'
        'msgid "nightmare nest unreachable"\n'
        'msgstr "梦魇巢穴无法到达"\n',
        encoding="utf-8",
    )
    old_env2 = os.environ.get("ARK_OKWW_DIR")
    os.environ["ARK_OKWW_DIR"] = str(custom_cat)
    try:
        err_cont = "2026-11-28 09:35:00,100 ERROR TaskExecutor TacetTask:体力不足以继续\n"
        warn_nest = "2026-11-28 09:35:01,100 WARNING TaskExecutor NightmareNestTask:梦魇巢穴无法到达\n"
        crit_cont = "2026-11-28 09:35:02,100 CRITICAL TaskExecutor TacetTask:体力不足以继续\n"
        err_known = "2026-11-28 09:35:03,100 ERROR ok.core.start_controller start_controller:当前游戏或模拟器不支持选择的截图方式!\n"
        info_cont = "2026-11-28 09:35:04,100 INFO TaskExecutor TacetTask:体力不足以继续\n"

        check("ERROR 行严禁被 ok.po 洗绿成 not enough to continue",
              "not enough to continue" in outcome.normalize_okww_log(err_cont), False)
        check("WARNING 行严禁被 ok.po 洗绿成 nightmare nest unreachable",
              "nightmare nest unreachable" in outcome.normalize_okww_log(warn_nest), False)
        check("CRITICAL 行严禁被 ok.po 洗绿成 not enough to continue",
              "not enough to continue" in outcome.normalize_okww_log(crit_cont), False)
        check("ERROR 行仍正常走 _normalize_error_msg 规范化已知报错文案",
              "Selected capture method is not supported by the game or your system!" in outcome.normalize(err_known, custom_cat),
              True)
        check("ERROR 体力不足以继续 喂给 activity.morning -> 0 洗绿、0 晚班补、0 群通知",
              _run_morning(err_cont), (False, False, 0))
        check("INFO 体力不足以继续 仍正常通过 ok.po 还原并触发晚班补",
              _run_morning(info_cont), (True, True, 1))

        # 回归 N1/N2/N3/N4：有状态记录级别过滤（英文原版 ERROR、Traceback 异常行、ERROR/WARNING/小写级别续行）
        check("N1: 英文原版 ERROR 行含 not enough to continue -> 0 晚班补",
              _run_morning("2026-11-28 09:35:00,100 ERROR TaskExecutor TacetTask:current stamina: 19 not enough to continue\n"),
              (False, False, 0))
        check("N1 扩展: WARNING/WARN/CRITICAL 英文体力词 -> 全部 0 晚班补",
              [_run_morning(f"2026-11-28 09:35:00,100 {lv} TaskExecutor TacetTask:used all stamina\n")
               for lv in ("WARNING", "WARN", "CRITICAL")],
              [(False, False, 0)] * 3)
        check("N2: Traceback 末行 RuntimeError 含 used all stamina -> 0 晚班补",
              _run_morning(
                  "2026-11-28 09:35:00,100 ERROR TaskExecutor TacetTask:任务异常\n"
                  "Traceback (most recent call last):\n"
                  '  File "x.py", line 1\n'
                  "RuntimeError: used all stamina guard tripped\n"
              ),
              (False, False, 0))
        check("N2 扩展: 无行头裸 RuntimeError / StopIteration -> 0 晚班补",
              (_run_morning("RuntimeError: used all stamina\n"),
               _run_morning("StopIteration: not enough stamina\n")),
              ((False, False, 0), (False, False, 0)))

        n3_raw = "2026-11-28 09:35:00,100 ERROR TaskExecutor TacetTask:异常如下\nTacetTask:体力已用尽\n"
        check("N3: ERROR 续行裸任务行 TacetTask:体力已用尽 原样保留不译且 0 晚班补",
              ("used all stamina" in outcome.normalize_okww_log(n3_raw), _run_morning(n3_raw)),
              (False, (False, False, 0)))
        n3_en_hdr = "2026-11-28 09:35:00,100 ERROR TaskExecutor TacetTask:something failed\n\nTacetTask:体力已用尽\n"
        check("N3 扩展: 纯英文 ERROR 行 + 空行后的中文裸任务续行同样原样保留且 0 晚班补",
              ("used all stamina" in outcome.normalize_okww_log(n3_en_hdr), _run_morning(n3_en_hdr)),
              (False, (False, False, 0)))
        n3_lower = "2026-11-28 09:35:00,100 error TaskExecutor TacetTask:oops\nTacetTask:体力已用尽\n"
        n3_lower_info = "2026-11-28 09:35:00,100 info TaskExecutor TacetTask:oops\nTacetTask:体力已用尽\n"
        check("N4 扩展: 小写 error / info 行头及其裸续行一律不译且 0 晚班补",
              ("used all stamina" in outcome.normalize_okww_log(n3_lower),
               "used all stamina" in outcome.normalize_okww_log(n3_lower_info),
               _run_morning(n3_lower),
               _run_morning(n3_lower_info)),
              (False, False, (False, False, 0), (False, False, 0)))
        n3_tb_bare = "Traceback (most recent call last):\n  File \"a.py\", line 1\nTacetTask:体力已用尽\n"
        check("N3 扩展: 裸 Traceback 后的裸任务续行同样不译且 0 晚班补",
              ("used all stamina" in outcome.normalize_okww_log(n3_tb_bare), _run_morning(n3_tb_bare)),
              (False, (False, False, 0)))
        v7_slice = '  File "x.py", line 3, in run\n    self.check()\nTacetTask:体力已用尽\n'
        check("V7: 无行头/无 Traceback 标题的中间堆栈帧切片后紧跟裸体力词 -> 不译且 0 晚班补",
              ("used all stamina" in outcome.normalize_okww_log(v7_slice), _run_morning(v7_slice)),
              (False, (False, False, 0)))
        v7_recover = (
            '  File "x.py", line 3, in run\n'
            "    self.check()\n"
            "TacetTask:体力已用尽\n"
            "2026-11-28 09:36:00,100 INFO TaskExecutor TacetTask:体力已用尽\n"
        )
        check("V7 恢复: 堆栈帧切片之后的新时间戳 INFO 行仍正常触发晚班补",
              ("TacetTask:体力已用尽" in outcome.normalize_okww_log(v7_recover).splitlines()[2],
               _run_morning(v7_recover)),
              (True, (True, True, 1)))
        # 回归 B2：切片从缩进代码行 / Python 3.11+ 插入符行 / [Previous line repeated ...] 开头均进入 ERROR 上下文
        for label, head in (
            ("缩进代码行", "    self.check()\n"),
            ("3.11 插入符行", "    ^^^^^^^^^^^^\n"),
            ("缩进重复帧提示", "  [Previous line repeated 996 more times]\n"),
            ("顶格重复帧提示", "[Previous line repeated 12 more times]\n"),
        ):
            b2_slice = head + "TacetTask:体力已用尽\n"
            check(f"B2 ({label}): 堆栈续行切片后裸体力词 -> 不译且 0 晚班补",
                  ("used all stamina" in outcome.normalize_okww_log(b2_slice), _run_morning(b2_slice)),
                  (False, (False, False, 0)))
        check("B2 正向对照: 无前置缩进的纯裸体力行仍正常触发晚班补",
              ("used all stamina" in outcome.normalize_okww_log("TacetTask:体力已用尽\n"),
               _run_morning("TacetTask:体力已用尽\n")),
              (True, (True, True, 1)))
        n3_recover = (
            "2026-11-28 09:35:00,100 ERROR TaskExecutor TacetTask:异常如下\n"
            "TacetTask:体力已用尽\n"
            "2026-11-28 09:36:00,100 INFO TaskExecutor DailyTask:每日任务已完成\n"
            "2026-11-28 09:36:01,100 INFO TaskExecutor TacetTask:体力已用尽\n"
        )
        n3_rec_norm = outcome.normalize_okww_log(n3_recover)
        check("ERROR 续行之后出现新的真实 INFO 行：前段续行保持中文、后段新 INFO 行正常翻译并触发晚班补",
              ("TacetTask:体力已用尽" in n3_rec_norm,
               "Daily Task Completed" in n3_rec_norm,
               "INFO TaskExecutor TacetTask:used all stamina" in n3_rec_norm,
               _run_morning(n3_recover)),
              (True, True, True, (True, True, 1)))
    finally:
        if old_env2 is None:
            os.environ.pop("ARK_OKWW_DIR", None)
        else:
            os.environ["ARK_OKWW_DIR"] = old_env2


# ---------------------------------------------------------------------------
# 3. handle.py 收紧 MAAEND_NOTHING_TO_RUN 整段存根判定
# ---------------------------------------------------------------------------

def _part_handle_nothing_to_run_stub():
    from ark_relay.core.config import RunRecord, SERVER_TZ
    from ark_relay.features import handle

    print("[3. handle.py 严格整段存根判定：真实跑了一半夹带「没有可执行任务」绝不跳过核对]")
    td = tmpdir("handle-stub-")
    eng = types.SimpleNamespace(cfg=types.SimpleNamespace(maaend_dir=td, automas_dir=td, maa_dir=td))

    def _verify(name: str, text: str):
        lp = td / f"{name}.log"
        lp.write_text(text, encoding="utf-8")
        rec = RunRecord(
            run_id=f"2026-11-28/endfield/{name}",
            script="MaaEnd",
            user="endfield",
            started=datetime(2026, 11, 28, 9, 30, 0, tzinfo=SERVER_TZ),
            finished=datetime(2026, 11, 28, 9, 35, 0, tzinfo=SERVER_TZ),
            ok=True,
            log_path=lp,
        )
        return handle._verify_outcome(eng, rec)

    check("纯收尾存根 -> 跳过核对 (None)",
          _verify("pure_stub", "MaaEnd 没有可执行任务，请检查任务配置, 无日志记录\n"), None)
    check("带阶段前缀的单行存根 -> 跳过核对 (None)",
          _verify("stage_stub", "[自动采集] MaaEnd 没有可执行任务，请检查任务配置, 无日志记录\n"), None)

    half_run = (
        "[2026-11-28 09:30:01.000] 任务开始: 🎁赠送干员礼物\n"
        "[2026-11-28 09:30:20.000] 任务失败: 🎁赠送干员礼物\n"
        "[2026-11-28 09:30:21.000] 提示：没有可执行任务\n"
    )
    res_half = _verify("half_run", half_run)
    check("真实跑了一半夹带「没有可执行任务」-> 绝不跳过核对，照常报出没干成",
          res_half is not None and "没干成" in res_half, True)

    err_one_line = "[2026-11-28 09:30:21.000] ERROR: 没有可执行任务导致流程异常中断\n"
    check("单行带时间戳报错夹带该词 -> 绝不跳过核对",
          handle._is_maaend_nothing_to_run_stub(err_one_line), False)

    # 回归 Defect 4：严禁带真实时间戳或日志级别前缀的行被误判为无任务存根
    check("带真实时间戳 [2026-11-28 09:05:12] 行 -> 拒绝判存根 (False)",
          handle._is_maaend_nothing_to_run_stub("[2026-11-28 09:05:12] MaaEnd 没有可执行任务，请检查任务配置"), False)
    check("带毫秒时间戳行 -> 拒绝判存根 (False)",
          handle._is_maaend_nothing_to_run_stub("[2026-11-28 09:05:12.000] MaaEnd 没有可执行任务，请检查任务配置, 无日志记录"), False)
    check("带日志级别 [INF] 行 -> 拒绝判存根 (False)",
          handle._is_maaend_nothing_to_run_stub("[INF] MaaEnd 没有可执行任务，请检查任务配置"), False)
    check("已知阶段前缀 [日常]/[送货]/[更新] 存根仍正常识别",
          (handle._is_maaend_nothing_to_run_stub("[日常] MaaEnd 没有可执行任务，请检查任务配置"),
           handle._is_maaend_nothing_to_run_stub("[送货] MaaEnd 没有可执行任务，请检查任务配置, 无日志记录"),
           handle._is_maaend_nothing_to_run_stub("[更新] 没有可执行任务")),
          (True, True, True))
    # 回归 N8：带 UTF-8 BOM + CRLF + 空行的合法存根照常识别，BOM 后跟时间戳或纯 BOM 空文件仍拒绝
    check("N8: 带前导 UTF-8 BOM 与 CRLF 的合法存根照常识别；BOM+时间戳/纯 BOM 仍拒绝",
          (handle._is_maaend_nothing_to_run_stub("\ufeff没有可执行任务\r\n"),
           handle._is_maaend_nothing_to_run_stub("\ufeff\r\n[日常] 没有可执行任务\r\n"),
           handle._is_maaend_nothing_to_run_stub("\ufeff[2026-11-28 09:05:12] MaaEnd 没有可执行任务，请检查任务配置\r\n"),
           handle._is_maaend_nothing_to_run_stub("\ufeff")),
          (True, True, False, False))


# ---------------------------------------------------------------------------
# 4. collect_watch + maaend_watchdog 双目录、投毒免疫与抗活锁
# ---------------------------------------------------------------------------

def _part_maaend_watchdog_antilivelock():
    from ark_relay.core import texts
    from ark_relay.features import collect_watch, maaend_watchdog

    print("[4.1 collect_watch 双目录监听 + param_.expected 投毒 0 触发]")
    root = tmpdir("cw-dual-")
    dbg = root / "debug"
    cpp_dbg = dbg / "cpp-algo" / "debug"
    cpp_dbg.mkdir(parents=True)
    cfg = types.SimpleNamespace(maaend_dir=str(root), state_dir=root / "state")
    w = collect_watch.Watcher(cfg, types.SimpleNamespace(send=lambda *a, **k: []))

    # 写入规则配置投毒行到主目录：绝不增加 agreement_seen / logout_seen
    (dbg / "maafw.log").write_text(
        '[2026-11-28 09:32:00.000][DBG][Px1][Tx1][OCRer.cpp] '
        '[all_results_=[{"text":"游戏大厅"}]] '
        '[param_.expected=["登录认证已失效","请您仔细阅读并同意以下协议"]]\n',
        encoding="utf-8",
    )
    w.poll()
    check("param_.expected 投毒不触发 agreement_seen / logout_seen",
          (w.agreement_seen, w.logout_seen, w.lines_seen), (0, 0, 1))

    # 真实协议更新仅写在 debug/cpp-algo/debug/maafw.log 中：双目录监听必须准确抓到！
    (cpp_dbg / "maafw.log").write_text(
        '[2026-11-28 09:34:28.100][DBG][Px2][Tx2][OCRer.cpp] '
        '[all_results_=[{"text":"请您仔细阅读并同意以下协议。"}]] [param_.expected=[]]\n',
        encoding="utf-8",
    )
    w.poll()
    check("cpp-algo/debug 里的真实协议更新弹窗被准确捕获且更新最新时间戳",
          (w.agreement_seen, w.last_stamp), (1, "2026-11-28 09:34:28"))

    print("[4.2 maaend_watchdog: go-service.exe 缺席但日志推进 -> 0 误杀；停滞 -> 准确介入]")
    RUNNING = {"tasks": [{"task_info": [{"name": "MaaEnd", "status": "运行"}]}]}
    PROCS_NO_GO = [("MaaEnd.exe", 21260), ("cpp-algo.exe", 21940), ("Endfield.exe", 18800)]
    agent = str(root / "agent")
    paths = {21940: os.path.join(agent, "cpp-algo.exe")}

    t = [1000.0]
    killed: list[tuple[int, str]] = []
    sent: list[str] = []
    dog = maaend_watchdog.Watchdog(
        types.SimpleNamespace(send=lambda title, body="", **kw: sent.append(title) or []),
        dbg,
        clock=lambda: t[0],
        snapshot=lambda: RUNNING,
        processes=lambda: list(PROCS_NO_GO),
        kill=lambda pid, img: (killed.append((pid, img)), (True, ""))[1],
        plugin_paths=lambda: paths,
        active=True,
    )
    lines = 0
    # 模拟上游改名/按需启停 go-service.exe：持续运行 20 分钟但 maafw.log 每分钟都有新行推进
    for i in range(20):
        t[0] += 60
        lines += 15
        dog.tick(lines, f"2026-11-28 09:{10 + i:02d}:00")
    check("go-service.exe 缺席 20 分钟但日志持续推进 -> 0 误杀、0 报警", (killed, sent), ([], []))

    # 此时日志完全停滞：60 秒首次确认停滞 + 60 秒二次确认 -> 精准介入（绝不杀 Endfield.exe）
    t[0] += 60
    dog.tick(lines, "2026-11-28 09:29:00")
    check("刚停滞 60 秒首次确认不急杀", killed, [])
    t[0] += 60
    dog.tick(lines, "2026-11-28 09:29:00")
    check("go-service.exe 缺席且日志持续停滞 -> 准确杀 MaaEnd.exe 与 cpp-algo.exe，不碰 Endfield.exe",
          (killed, sent),
          ([(21260, "MaaEnd.exe"), (21940, "cpp-algo.exe")], [texts.MAAEND_STUCK_KILLED]))

    # 回归 B3 + H3：_taskkill 调用 terminate_pid 抛异常时：
    # 1. 返回值绝不泄漏原始英文异常类名，且双方看门狗正文均过 texts.plain()；
    # 2. 同时按 INFO 级别落 ERROR + 完整 exc_info 堆栈，errwatch 能从源头活异常提取结构化中文原因且推群全文过 texts.plain()。
    import logging
    from ark_relay.core import winproc as _wp
    from ark_relay.features import errwatch as _errwatch

    orig_term = _wp.terminate_pid
    wlog = maaend_watchdog.log
    orig_level, orig_prop = wlog.level, wlog.propagate
    alert = _errwatch.ErrorKindAlert(types.SimpleNamespace(), state_dir=None)
    try:
        wlog.setLevel(logging.INFO)
        wlog.propagate = False
        for exc_obj, expect_code in (
            (PermissionError(13, "Access is denied"), "permission_denied"),
            (RuntimeError("kill boom"), "runtime_error"),
        ):
            recs: list[logging.LogRecord] = []
            handler = logging.Handler()
            handler.emit = recs.append  # type: ignore[method-assign]
            wlog.addHandler(handler)
            try:
                def _boom(*_a, _exc=exc_obj, **_kw):
                    raise _exc
                _wp.terminate_pid = _boom
                ok_b3, why_b3 = maaend_watchdog._taskkill(21260, "MAA.exe")
            finally:
                wlog.removeHandler(handler)
            rec = recs[0] if recs else None
            item = (
                alert._item(rec, _errwatch.record_signature(rec), "2026-11-29 09:06:30")
                if rec is not None else {}
            )
            err_title, err_body = _errwatch.render(item) if item else ("", "")
            check(f"B3/H3({type(exc_obj).__name__}): 返回纯白话过 plain()，且 INFO 级别记 ERROR+exc_info、errwatch 结构化推群也过 plain()",
                  (ok_b3,
                   why_b3,
                   type(exc_obj).__name__ in why_b3,
                   texts.plain(why_b3),
                   texts.plain(texts.maa_start_stuck_body("09:00", 25, 0, ok_b3, why_b3, 20)),
                   texts.plain(texts.maaend_stuck_body(texts.maaend_stall_reason(10, "15:30:03"), ok_b3, why_b3)),
                   len(recs),
                   rec.levelno if rec is not None else 0,
                   rec is not None and rec.exc_info is not None and rec.exc_info[0] is type(exc_obj),
                   (item.get("fault") or {}).get("code"),
                   texts.plain(err_title),
                   texts.plain(err_body)),
                  (False,
                   "结束命令执行失败",
                   False,
                   [],
                   [],
                   [],
                   1,
                   logging.ERROR,
                   True,
                   expect_code,
                   [],
                   []))
    finally:
        _wp.terminate_pid = orig_term
        wlog.setLevel(orig_level)
        wlog.propagate = orig_prop


# ---------------------------------------------------------------------------
# 5. maa_start_watchdog 三信号热更新抗误杀 + 真冻屏精准介入
# ---------------------------------------------------------------------------

def _part_maa_start_watchdog_3signals():
    from ark_relay.core import texts, winproc
    from ark_relay.features import maa_start_watchdog as msw

    T0 = datetime(2026, 11, 28, 9, 0, 0)
    PID = 16328
    SNAP = {"tasks": [{"task_info": [{"name": "MAA", "status": "运行"}]}]}
    PROCS = [("MAA.exe", PID), ("dnplayer.exe", 9000), ("Ld9BoxHeadless.exe", 9001)]

    def _ln(at: datetime, body: str) -> bytes:
        return f"[{at:%Y-%m-%d %H:%M:%S}.123][INF][Px{PID}][Tx1] {body}\n".encode("utf-8")

    def _chain(kind: str) -> str:
        return f'Assistant::append_callback | {kind} {{"taskchain":"StartUp","taskid":1}}'

    def _sub(task: str) -> str:
        return f'Assistant::append_callback | SubTaskStart {{"details":{{"task":"{task}"}},"taskchain":"StartUp"}}'

    print("[5.1 陌生节点名热更新（非硬编码两节点）-> 15 分钟 0 误杀]")
    d1 = tmpdir("msw-node-")
    (d1 / "debug").mkdir()
    asst1 = d1 / "debug" / "asst.log"
    asst1.write_bytes(_ln(T0, _chain("TaskChainStart")))
    now1 = [T0]
    kills1 = []
    dog1 = msw.Watchdog(
        types.SimpleNamespace(send=lambda *a, **k: []),
        d1,
        now=lambda: now1[0],
        snapshot=lambda: SNAP,
        processes=lambda: PROCS,
        kill=lambda pid, img: (kills1.append((pid, img)), (True, ""))[1],
        active=True,
        emu_io=lambda: (winproc.ProcState.GONE, 0),
    )
    for m in range(1, 16):
        cur = T0 + timedelta(minutes=m)
        with asst1.open("ab") as fh:
            fh.write(_ln(cur - timedelta(seconds=10), _sub("GameStartDownloadHotfixV99")))
        now1[0] = cur
        dog1.tick()
    check("陌生节点名持续推进 15 分钟 -> 0 误杀", kills1, [])

    print("[5.2 无节点推进但模拟器 I/O 持续增长（下载热更新）-> 12 分钟 0 误杀；停滞后 5 分钟真冻屏精准介入]")
    d2 = tmpdir("msw-io-")
    (d2 / "debug").mkdir()
    (d2 / "debug" / "asst.log").write_bytes(_ln(T0, _chain("TaskChainStart")))
    now2 = [T0]
    io_bytes = [10_000_000]
    kills2 = []
    dog2 = msw.Watchdog(
        types.SimpleNamespace(send=lambda *a, **k: []),
        d2,
        now=lambda: now2[0],
        snapshot=lambda: SNAP,
        processes=lambda: PROCS,
        kill=lambda pid, img: (kills2.append((pid, img)), (True, ""))[1],
        active=True,
        emu_io=lambda: (winproc.ProcState.ALIVE, io_bytes[0]),
    )
    dog2.tick()  # t=0 建立基线
    for m in range(1, 13):
        now2[0] = T0 + timedelta(minutes=m)
        io_bytes[0] += 5 * 1024 * 1024  # 每分钟下载 5 MiB（高于 2 MiB/30s 速率阈值）
        dog2.tick()
    check("模拟器 I/O 持续增长 12 分钟 -> 判定正在下载热更新，0 误杀", kills2, [])

    # 随后模拟真正 ANR 冻屏：零节点推进、I/O 仅 4 KB 零星抖动（低于阈值）持续 5 分钟 -> 必须准确介入
    for m in range(13, 17):
        now2[0] = T0 + timedelta(minutes=m)
        io_bytes[0] += 4 * 1024
        dog2.tick()
    check("冻屏 4 分钟还不介入", kills2, [])
    now2[0] = T0 + timedelta(minutes=17)
    res2 = dog2.tick()
    check("零节点推进 + 零有效 I/O 增长满 5 分钟 -> 精准介入结束 MAA.exe",
          (res2, kills2), (texts.MAA_START_STUCK_KILLED, [(PID, "MAA.exe")]))

    print("[5.3 AUTO-MAS app.log 热更新信号 -> 容忍期拉长至 15 分钟]")
    d3 = tmpdir("msw-mas-")
    (d3 / "debug").mkdir()
    (d3 / "debug" / "asst.log").write_bytes(_ln(T0, _chain("TaskChainStart")))
    mas3 = tmpdir("mas-hot-")
    (mas3 / "debug").mkdir()
    (mas3 / "debug" / "app.log").write_text(
        "2026-11-28 08:59:50.100 | INFO | MAA 自动代理 | 检测到待下载的游戏资源热更新，等待下载完成\n",
        encoding="utf-8",
    )
    now3 = [T0 + timedelta(minutes=8)]
    kills3 = []
    dog3 = msw.Watchdog(
        types.SimpleNamespace(send=lambda *a, **k: []),
        d3,
        now=lambda: now3[0],
        snapshot=lambda: SNAP,
        processes=lambda: PROCS,
        kill=lambda pid, img: (kills3.append((pid, img)), (True, ""))[1],
        active=True,
        automas_dir=mas3,
        emu_io=lambda: (winproc.ProcState.ALIVE, 5_000_000),
    )
    check("检测到 AUTO-MAS 热更新信号：静默 8 分钟不误杀", (dog3.tick(), kills3), (None, []))
    now3[0] = T0 + timedelta(minutes=16)
    check("超过 15 分钟且全程零进展零 I/O：仍能兜底介入",
          (dog3.tick(), kills3), (texts.MAA_START_STUCK_KILLED, [(PID, "MAA.exe")]))

    print("[5.4 回归 Defect 2：中继重启冷接管正在下载热更新的 MAA 时首拍暂缓出手，次拍凭真实 I/O 增量裁决]")
    d4 = tmpdir("msw-cold-hot-")
    (d4 / "debug").mkdir()
    (d4 / "debug" / "asst.log").write_bytes(_ln(T0, _chain("TaskChainStart")))
    now4 = [T0 + timedelta(minutes=6)]  # 中继在 StartUp 第 6 分钟冷接管
    io4 = [50_000_000]
    kills4 = []
    dog4 = msw.Watchdog(
        types.SimpleNamespace(send=lambda *a, **k: []),
        d4,
        now=lambda: now4[0],
        snapshot=lambda: SNAP,
        processes=lambda: PROCS,
        kill=lambda pid, img: (kills4.append((pid, img)), (True, ""))[1],
        active=True,
        emu_io=lambda: (winproc.ProcState.ALIVE, io4[0]),
    )
    check("冷接管首拍刚建 I/O 基线 -> 暂缓出手 0 误杀", (dog4.tick(), kills4), (None, []))
    now4[0] = T0 + timedelta(minutes=6, seconds=30)
    io4[0] += 10 * 1024 * 1024  # 下一拍真实 I/O 暴涨 10 MB（正在下载热更新）
    check("冷接管次拍拿到 +10 MB I/O 增量 -> 刷新进度时钟 0 误杀", (dog4.tick(), kills4), (None, []))

    # 模拟器重启导致 I/O 计数器回落：同样重建基线并暂缓该拍，下一拍再裁决
    now4[0] = T0 + timedelta(minutes=12)
    io4[0] = 1_000_000  # 低于基线 -> 计数回落重建基线
    check("模拟器 I/O 计数回落重建基线 -> 本拍暂缓出手", (dog4.tick(), kills4), (None, []))
    now4[0] = T0 + timedelta(minutes=12, seconds=30)
    # 保持 I/O 不再增长 -> 次拍确认真冻屏精准介入
    check("重建基线后次拍零 I/O 增量且已超 5 分钟 -> 精准介入结束 MAA.exe",
          (dog4.tick(), kills4), (texts.MAA_START_STUCK_KILLED, [(PID, "MAA.exe")]))

    # 冷接管遇到真冻屏（I/O 全程不涨）：首拍建基线暂缓，次拍零增量立刻介入
    d5 = tmpdir("msw-cold-frozen-")
    (d5 / "debug").mkdir()
    (d5 / "debug" / "asst.log").write_bytes(_ln(T0, _chain("TaskChainStart")))
    now5 = [T0 + timedelta(minutes=6)]
    kills5 = []
    dog5 = msw.Watchdog(
        types.SimpleNamespace(send=lambda *a, **k: []),
        d5,
        now=lambda: now5[0],
        snapshot=lambda: SNAP,
        processes=lambda: PROCS,
        kill=lambda pid, img: (kills5.append((pid, img)), (True, ""))[1],
        active=True,
        emu_io=lambda: (winproc.ProcState.ALIVE, 20_000_000),
    )
    check("真冻屏冷接管首拍先建基线暂缓出手", (dog5.tick(), kills5), (None, []))
    now5[0] = T0 + timedelta(minutes=6, seconds=30)
    check("真冻屏冷接管次拍确认零 I/O 增量 -> 立即精准介入",
          (dog5.tick(), kills5), (texts.MAA_START_STUCK_KILLED, [(PID, "MAA.exe")]))

    print("[5.5 回归 N5/N5b & D-41：回落宽限封顶 1 次、抗震荡、过滤 500 KB/30s 噪音与 20 分钟纯 I/O 上限]")
    def _run_seq(io_seq, *, start_offset_min=6, step_sec=30):
        d = tmpdir("msw-seq-")
        (d / "debug").mkdir()
        (d / "debug" / "asst.log").write_bytes(_ln(T0, _chain("TaskChainStart")))
        now_box = [T0 + timedelta(minutes=start_offset_min)]
        it = iter(io_seq)
        kills = []
        dog = msw.Watchdog(
            types.SimpleNamespace(send=lambda *a, **k: []),
            d,
            now=lambda: now_box[0],
            snapshot=lambda: SNAP,
            processes=lambda: PROCS,
            kill=lambda pid, img: (kills.append((pid, img)), (True, ""))[1],
            active=True,
            emu_io=lambda: (winproc.ProcState.ALIVE, next(it)),
        )
        counts = []
        for _ in range(len(io_seq)):
            dog.tick()
            counts.append(len(kills))
            now_box[0] += timedelta(seconds=step_sec)
        return counts

    # N5: 100→50→99.999→40→90 反复震荡无净高水位突破 -> 第 4 拍（索引 3）即杀
    osc = _run_seq([100e6, 50e6, 100e6 - 1, 40e6, 90e6, 30e6, 80e6, 20e6, 70e6, 10e6, 60e6, 5e6])
    check("N5: I/O 来回震荡无净进展 -> 迅速杀掉，不无限推迟", (osc[0], osc[-1]), (0, 1))
    # N5b: 每拍回落 1 MB -> 仅宽限 1 次后第 3 拍（索引 2）即杀
    drop = _run_seq([100e6 - i * 1e6 for i in range(12)])
    check("N5b: I/O 连续回落 -> 最多宽限 1 次，第 3 拍立即杀掉", (drop[0], drop[1], drop[2]), (0, 0, 1))
    # 单次真模拟器重启后连续真下载（5→15→25→35→45 MB）-> 0 误杀
    restart_dl = _run_seq([100e6, 5e6, 15e6, 25e6, 35e6, 45e6])
    check("单次模拟器重启后持续真下载 -> 0 误杀", restart_dl, [0, 0, 0, 0, 0, 0])
    # D-41: 冻屏模拟器 500 KB/30s 背景噪音（低于 2 MiB 且逐拍滚基线，不跨拍累加）-> 满 5 分钟照常杀
    noise = _run_seq([10e6 + i * 500_000 for i in range(12)], start_offset_min=0, step_sec=30)
    check("D-41: 冻屏模拟器 500 KB/30s 背景写盘噪音 -> 满 5 分钟照常介入", (noise[9], noise[10]), (0, 1))
    # D-41: 纯 I/O 无日志推进满 20 分钟宽限封顶 -> 20 分钟内保护真热更新，满 25 分钟必杀防异常写盘死循环
    rogue = _run_seq([10e6 + i * 10e6 for i in range(28)], start_offset_min=0, step_sec=60)
    check("D-41: 纯 I/O 连续增长受 20 分钟封顶（第 20 分钟不误杀，满 25 分钟兜底介入）",
          (rogue[20], rogue[25]), (0, 1))
    # 结构校验：确认旧多变量补丁与墙钟 io_ts 已彻底清除，只保留单令牌漏桶 + 拍距缩放 4 字段
    check("单令牌漏桶结构校验：仅保留 io_bytes / io_gap_ticks / io_active_streak / io_drop_token，无旧补丁字段",
          (hasattr(msw, "MAX_IO_DROP_RESETS"),
           "io_drop_resets" in msw.Start.__slots__,
           "io_high_water" in msw.Start.__slots__,
           "io_post_drop_streak" in msw.Start.__slots__,
           "io_ts" in msw.Start.__slots__,
           {"io_bytes", "io_gap_ticks", "io_active_streak", "io_drop_token"}.issubset(set(msw.Start.__slots__))),
          (False, False, False, False, False, True))
    # V5b: 模拟器先后重启两次（中间有累计 2 拍真下载补回令牌），第二次掉到 30 MiB 后持续 10 MiB/拍 -> 全程 0 误杀
    MiB = 1024 * 1024
    v5b_seq = [5000 * MiB, 200 * MiB, 210 * MiB, 220 * MiB, 30 * MiB] + [30 * MiB + 10 * MiB * i for i in range(1, 30)]
    v5b = _run_seq(v5b_seq, start_offset_min=6, step_sec=30)
    check("V5b: 模拟器先后重启两次后再持续下载 10 MiB/拍 -> 令牌经累计 2 拍补回，0 误杀",
          v5b[-1], 0)
    # V5c: 连续两拍掉数 [5000, 200, 30, 40, 50, ...]
    # - 正常 5 分钟窗口内（start_offset_min=0）：基线照常落到 30，随后 40->50 恢复，不误杀
    # - 已过 5 分钟超时后（start_offset_min=6）：连续掉数不给无限宽限，第 2 拍（索引 2）立即杀
    v5c_seq = [5000 * MiB, 200 * MiB, 30 * MiB] + [30 * MiB + 10 * MiB * i for i in range(1, 15)]
    v5c_early = _run_seq(v5c_seq, start_offset_min=0, step_sec=30)
    v5c_late = _run_seq([5000 * MiB, 200 * MiB, 30 * MiB, 40 * MiB, 50 * MiB], start_offset_min=6, step_sec=30)
    check("V5c: 正常窗口内连续两拍回落也能降基线并在真下载后恢复；超时后连续回落第 2 拍即杀",
          (v5c_early[-1], v5c_late[0], v5c_late[1], v5c_late[2]),
          (0, 0, 0, 1))
    # 回归 H2：单次回落后隔拍交替下载 [3 MiB, 1 MiB]（静默拍不清零累计增长拍数）-> 20 分钟上限内 0 误杀；
    # 同时 A3d（回落 -> 单拍暴涨 100 MiB -> 0.5 MiB 噪音）仍满 5 分钟即杀
    h2_base = [100 * MiB + 10 * MiB * i for i in range(6)]
    h2_v = 20 * MiB
    h2_seq = h2_base + [h2_v]
    for j in range(32):
        h2_v += (3 * MiB) if j % 2 == 0 else (1 * MiB)
        h2_seq.append(h2_v)
    h2_counts = _run_seq(h2_seq[:38], start_offset_min=0, step_sec=30)
    a3d_seq = [100 * MiB, 50 * MiB, 150 * MiB] + [150 * MiB + int(0.5 * MiB) * i for i in range(1, 20)]
    a3d_counts = _run_seq(a3d_seq, start_offset_min=0, step_sec=30)
    check("H2: 单次回落后隔拍 [3 MiB, 1 MiB] 下载累计 2 拍补回令牌 0 误杀；单拍暴涨+0.5 MiB 噪音仍满 5 分钟即杀",
          (h2_counts[-1], a3d_counts[9], a3d_counts[10]),
          (0, 0, 1))

    # 回归 B1：冻屏背景写盘 1.5 MiB/30s 且每隔一拍采样失败（UNKNOWN / OSError / GONE），
    # 跨 60 秒时速率阈值等比放大至 4 MiB（3 MiB < 4 MiB），必须和读数全程正常一样第 10 拍（满 5 分钟）即杀
    def _run_raw_io(samples):
        d = tmpdir("msw-b1-")
        (d / "debug").mkdir()
        (d / "debug" / "asst.log").write_bytes(_ln(T0, _chain("TaskChainStart")))
        now_box = [T0]
        it = iter(samples)
        kills = []

        def _emu():
            val = next(it)
            if isinstance(val, BaseException):
                raise val
            return val

        dog = msw.Watchdog(
            types.SimpleNamespace(send=lambda *a, **k: []),
            d,
            now=lambda: now_box[0],
            snapshot=lambda: SNAP,
            processes=lambda: PROCS,
            kill=lambda pid, img: (kills.append((pid, img)), (True, ""))[1],
            active=True,
            emu_io=_emu,
        )
        for idx in range(len(samples)):
            dog.tick()
            if kills:
                return idx
            now_box[0] += timedelta(seconds=30)
        return None

    b1_step = int(1.5 * MiB)
    b1_ctrl = _run_raw_io([(winproc.ProcState.ALIVE, 100 * MiB + i * b1_step) for i in range(25)])
    b1_unk = _run_raw_io(
        [(winproc.ProcState.ALIVE, 100 * MiB + i * b1_step) if i % 2 == 0 else (winproc.ProcState.UNKNOWN, 0)
         for i in range(25)]
    )
    b1_exc = _run_raw_io(
        [(winproc.ProcState.ALIVE, 100 * MiB + i * b1_step) if i % 2 == 0 else OSError("io read failed")
         for i in range(25)]
    )
    b1_gone = _run_raw_io(
        [(winproc.ProcState.ALIVE, 100 * MiB + i * b1_step) if i % 2 == 0 else (winproc.ProcState.GONE, 0)
         for i in range(25)]
    )
    check("B1: 1.5 MiB/30s 冻屏背景噪音遇隔拍读失败（UNKNOWN/OSError/GONE）仍按拍距阈值第 10 拍精准介入",
          (b1_ctrl, b1_unk, b1_exc, b1_gone),
          (10, 10, 10, 10))

    # 回归 B4：真下载 10 MiB/30s 途中第 12 拍系统墙钟 NTP 往前跳 +6/+10 分钟（实际仅过 1 拍），
    # 拍距计数器 io_gap_ticks == 1 不放大阈值，绝不误杀真下载；同时隔 2 拍漏读仍按 3*2 MiB=6 MiB 精准拦截
    def _run_wall_jump(jump_sec: int, *, step_bytes: int = 10 * MiB, ticks: int = 30):
        d = tmpdir("msw-b4-")
        (d / "debug").mkdir()
        (d / "debug" / "asst.log").write_bytes(_ln(T0, _chain("TaskChainStart")))
        now_box = [T0]
        idx_box = [0]
        kills = []
        dog = msw.Watchdog(
            types.SimpleNamespace(send=lambda *a, **k: []),
            d,
            now=lambda: now_box[0],
            snapshot=lambda: SNAP,
            processes=lambda: PROCS,
            kill=lambda pid, img: (kills.append((pid, img)), (True, ""))[1],
            active=True,
            emu_io=lambda: (winproc.ProcState.ALIVE, 100 * MiB + step_bytes * idx_box[0]),
        )
        for idx in range(ticks):
            idx_box[0] = idx
            if idx == 12:
                now_box[0] += timedelta(seconds=jump_sec)
            dog.tick()
            if kills:
                return idx
            now_box[0] += timedelta(seconds=30)
        return None

    check("B4: 真下载 10 MiB/30s 遇墙钟 NTP 前跳 +6/+10 分钟或回拨 -10 分钟均 0 误杀",
          (_run_wall_jump(6 * 60), _run_wall_jump(10 * 60), _run_wall_jump(-10 * 60, step_bytes=3 * MiB)),
          (None, None, None))


# ---------------------------------------------------------------------------
# 6. smoke.py AST 导入图追踪 + run-probe.py SQLite history.db / JSON 回退
# ---------------------------------------------------------------------------

def _part_smoke_ast_and_runprobe_db():
    print("[6.1 scripts/windows/smoke.py AST 导入图追踪子包、相对导入与传递依赖]")
    smoke = _load_script("smoke_ast_test", ROOT / "scripts" / "windows" / "smoke.py")
    tree = tmpdir("smoke-tree-")
    (tree / "ark_relay" / "core").mkdir(parents=True)
    (tree / "ark_relay" / "features").mkdir(parents=True)
    (tree / "ark_relay" / "__init__.py").write_text("", encoding="utf-8")
    (tree / "ark_relay" / "core" / "__init__.py").write_text("", encoding="utf-8")
    (tree / "ark_relay" / "features" / "__init__.py").write_text("", encoding="utf-8")
    (tree / "ark_relay" / "core" / "alpha.py").write_text("X = 1\n", encoding="utf-8")
    # 各种导入写法：同包相对、跨子包相对、绝对子包、多行括号、间接传递
    (tree / "ark_relay" / "core" / "rel_sib.py").write_text("from . import alpha\n", encoding="utf-8")
    (tree / "ark_relay" / "features" / "rel_up.py").write_text(
        "from ..core import (\n    alpha,\n)\n", encoding="utf-8"
    )
    (tree / "ark_relay" / "features" / "abs_sub.py").write_text(
        "import ark_relay.core.alpha as a\n", encoding="utf-8"
    )
    (tree / "ark_relay" / "features" / "from_sym.py").write_text(
        "from ark_relay.core.alpha import X\n", encoding="utf-8"
    )
    (tree / "ark_relay" / "features" / "transitive.py").write_text(
        "from . import abs_sub\n", encoding="utf-8"
    )
    (tree / "ark_relay" / "features" / "unrelated.py").write_text("Y = 2\n", encoding="utf-8")

    mods = sorted(
        p.relative_to(tree).with_suffix("").as_posix().replace("/", ".")
        for p in (tree / "ark_relay").rglob("*.py")
        if p.name != "__init__.py"
    )
    picked = smoke.select_modules(tree, mods, {"ark_relay/core/alpha.py"})
    check("AST 完整抓出直接、相对、跨子包与传递导入方，不漏子包也不误拉无关模块",
          picked,
          [
              "ark_relay.core.alpha",
              "ark_relay.core.rel_sib",
              "ark_relay.features.abs_sub",
              "ark_relay.features.from_sym",
              "ark_relay.features.rel_up",
              "ark_relay.features.transitive",
          ])
    # 语法损坏的模块也必须强制进入冒烟清单
    (tree / "ark_relay" / "features" / "broken.py").write_text("def oops(:\n", encoding="utf-8")
    mods2 = sorted([*mods, "ark_relay.features.broken"])
    picked2 = smoke.select_modules(tree, mods2, {"ark_relay/core/alpha.py"})
    check("含 SyntaxError 的模块强制纳入冒烟以便暴露真实报错", "ark_relay.features.broken" in picked2, True)

    # 回归 Defect 5：含 SyntaxError 的未改动子包 __init__.py（无论有无子模块、增量或全量模式）均 100% 强制纳入冒烟
    badpkg = tree / "ark_relay" / "features" / "badpkg"
    badpkg.mkdir()
    (badpkg / "__init__.py").write_text("def broken_init(:\n", encoding="utf-8")
    (badpkg / "child.py").write_text("Z = 3\n", encoding="utf-8")
    badempty = tree / "ark_relay" / "features" / "badempty"
    badempty.mkdir()
    (badempty / "__init__.py").write_text("def broken_empty(:\n", encoding="utf-8")
    mods3 = sorted([*mods2, "ark_relay.features.badpkg.child"])
    picked3 = smoke.select_modules(tree, mods3, {"ark_relay/core/alpha.py"})
    check("增量模式：含 SyntaxError 的未改动子包 __init__.py 强制纳入冒烟（有子模块与无子模块均捕获）",
          ("ark_relay.features.badpkg" in picked3, "ark_relay.features.badempty" in picked3),
          (True, True))
    picked_full = smoke.select_modules(tree, mods3, {"manifest.json"})
    check("全量模式：无子模块的损坏子包 __init__.py 同样纳入冒烟",
          "ark_relay.features.badempty" in picked_full, True)

    # 回归 N9 / N10：原始 bytes 喂 ast.parse，精确捕获非法 UTF-8、NUL 字节与无效 PEP 263 编码声明
    badutf8 = tree / "ark_relay" / "features" / "badutf8"
    badutf8.mkdir()
    (badutf8 / "__init__.py").write_bytes(b"# \xff\xfe bad bytes\nX = 1\n")
    (badutf8 / "sub.py").write_text("V = 1\n", encoding="utf-8")
    badnul = tree / "ark_relay" / "features" / "badnul"
    badnul.mkdir()
    (badnul / "__init__.py").write_bytes(b"X = 1\x00\n")
    badcodec = tree / "ark_relay" / "features" / "badcodec"
    badcodec.mkdir()
    (badcodec / "__init__.py").write_bytes(b"# -*- coding: no_such_codec_999 -*-\nX = 1\n")
    goodbom = tree / "ark_relay" / "features" / "goodbom.py"
    goodbom.write_bytes(b"\xef\xbb\xbffrom ..core import alpha\n")
    mods4 = sorted([*mods3, "ark_relay.features.badutf8.sub", "ark_relay.features.goodbom"])
    picked4 = smoke.select_modules(tree, mods4, {"ark_relay/core/alpha.py"})
    check("N9/N10: 非法 UTF-8 / NUL 字节 / 无效编码声明子包 __init__.py 全部强制纳入冒烟，合法 BOM 模块正常追踪依赖",
          ("ark_relay.features.badutf8" in picked4,
           "ark_relay.features.badnul" in picked4,
           "ark_relay.features.badcodec" in picked4,
           "ark_relay.features.goodbom" in picked4),
          (True, True, True, True))

    # 回归 L12 & H1：_load_missing_cos_env 与常驻服务 __main__._load_dotenv 保持 100% 相同解析口径
    # （不剥 export 前缀，防止非法 .env 写法在冒烟里假绿，同时补齐合法缺失 COS_* 且不覆盖已有环境变量）
    from ark_relay import __main__ as relay_main
    from ark_relay.features import selfupdate as _selfupdate

    cos_keys = ("COS_SECRET_ID", "COS_SECRET_KEY", "COS_BUCKET", "COS_REGION", "COS_F", "COS_G")
    saved_env = {
        k: v for k, v in os.environ.items()
        if k.upper().startswith("COS_") or k.lower().startswith("export ") or k == "ARK_OTHER"
    }

    def _clear_cos_env() -> None:
        for k in list(os.environ):
            if k.upper().startswith("COS_") or k.lower().startswith("export ") or k == "ARK_OTHER":
                os.environ.pop(k, None)

    try:
        _clear_cos_env()
        os.environ["COS_SECRET_ID"] = "already-set"
        mixed_env = (
            "# COS_SECRET_KEY=ignored\n"
            'COS_SECRET_ID="should-not-override"\n'
            "COS_SECRET_KEY='k-secret'\n"
            "COS_BUCKET=my-bucket # trailing comment\n"
            "COS_REGION=ap-shanghai\n"
            "export COS_F=导出写法\n"
            '  export   COS_G = "带空格与引号"  \n'
            "ARK_OTHER=skip-me\n"
        )
        smoke._load_missing_cos_env(mixed_env)
        smk_mixed = {k: os.environ.get(k) for k in cos_keys}
        smk_other = "ARK_OTHER" in os.environ
        # 用同一份 .env 跑常驻服务 _load_dotenv 核对 COS_* 键 100% 一致
        env_dir = tmpdir("smoke-env-parity-")
        env_mixed = env_dir / "mixed.env"
        env_mixed.write_text(mixed_env, encoding="utf-8")
        _clear_cos_env()
        os.environ["COS_SECRET_ID"] = "already-set"
        relay_main._load_dotenv(env_mixed)
        svc_mixed = {k: os.environ.get(k) for k in cos_keys}
        check("L12/H1: _load_missing_cos_env 与 __main__._load_dotenv 读出 COS_* 完全一致，不覆盖已有变量也不导入非 COS 键",
              (smk_mixed, smk_other, smk_mixed == svc_mixed),
              ({"COS_SECRET_ID": "already-set",
                "COS_SECRET_KEY": "k-secret",
                "COS_BUCKET": "my-bucket",
                "COS_REGION": "ap-shanghai",
                "COS_F": None,
                "COS_G": None},
               False,
               True))

        # H1 关键对抗：全用 export 写 4 个 COS 键时，服务与冒烟均无 COS 门（绝不假绿）
        env_export = env_dir / "export.env"
        env_export.write_text(
            "export COS_SECRET_ID=AKIDxxxx\n"
            "export COS_SECRET_KEY=yyyy\n"
            "export COS_BUCKET=bkt-1250000000\n"
            "export COS_REGION=ap-shanghai\n",
            encoding="utf-8",
        )
        _clear_cos_env()
        relay_main._load_dotenv(env_export)
        service_has_cos = _selfupdate._cos() is not None
        _clear_cos_env()
        smoke._load_missing_cos_env(env_export.read_text(encoding="utf-8"))
        smoke_has_cos = _selfupdate._cos() is not None
        check("H1: export 前缀 .env 在常驻服务与冒烟两侧均不可用（service_has_cos == smoke_has_cos == False），杜绝假绿",
              (service_has_cos, smoke_has_cos),
              (False, False))

        # 回归 B5：小写 cos_* 键名在 Windows（大小写不敏感 env）与 POSIX 两种口径下均与 __main__._load_dotenv 100% 一致，
        # 且绝不覆盖已有环境变量、仍严格拒绝 export 前缀
        from collections.abc import MutableMapping

        class _WinEnv(MutableMapping):
            def __init__(self, initial: dict[str, str] | None = None):
                self._d: dict[str, str] = {}
                for ek, ev in (initial or {}).items():
                    self._d[ek.upper()] = ev

            def __getitem__(self, k: str) -> str:
                return self._d[k.upper()]

            def __setitem__(self, k: str, v: str) -> None:
                self._d[k.upper()] = v

            def __delitem__(self, k: str) -> None:
                del self._d[k.upper()]

            def __iter__(self):
                return iter(list(self._d))

            def __len__(self) -> int:
                return len(self._d)

        env_lower = env_dir / "lower.env"
        lower_text = (
            "cos_secret_id=ak-lower\n"
            "cos_secret_key=sk-lower\n"
            "cos_bucket=bkt-1250000000\n"
            "cos_region=ap-shanghai\n"
            "export cos_extra=nope\n"
        )
        env_lower.write_text(lower_text, encoding="utf-8")

        # POSIX 口径：与 __main__._load_dotenv 保持 100% 相同（按 key not in os.environ 判定，大小写敏感，
        # 两边均不认小写键作为 COS_SECRET_ID，且已有精确键不被覆写）
        _clear_cos_env()
        relay_main._load_dotenv(env_lower)
        posix_svc_cos = _selfupdate._cos() is not None
        _clear_cos_env()
        smoke._load_missing_cos_env(lower_text)
        posix_smk_cos = _selfupdate._cos() is not None
        _clear_cos_env()
        os.environ["COS_SECRET_ID"] = "pre-set"
        env_case = env_dir / "case.env"
        env_case.write_text("cos_secret_id=overwrite-me\n", encoding="utf-8")
        relay_main._load_dotenv(env_case)
        svc_posix_keep = (os.environ.get("COS_SECRET_ID"), os.environ.get("cos_secret_id"))
        _clear_cos_env()
        os.environ["COS_SECRET_ID"] = "pre-set"
        smoke._load_missing_cos_env("cos_secret_id=overwrite-me\n")
        posix_keep = (os.environ.get("COS_SECRET_ID"), os.environ.get("cos_secret_id"))

        # Windows 大小写不敏感口径：两边均有 COS 门（同 True），且已有变量不被小写键覆写、export 仍被拒
        from unittest import mock

        with mock.patch.object(os, "environ", _WinEnv()):
            relay_main._load_dotenv(env_lower)
            win_svc_cos = _selfupdate._cos() is not None
            win_svc_export = "COS_EXTRA" in os.environ

        with mock.patch.object(os, "environ", _WinEnv()):
            smoke._load_missing_cos_env(lower_text)
            win_smk_cos = _selfupdate._cos() is not None
            win_smk_export = "COS_EXTRA" in os.environ

        with mock.patch.object(os, "environ", _WinEnv({"COS_SECRET_ID": "pre-set"})):
            smoke._load_missing_cos_env("cos_secret_id=overwrite-me\n")
            win_keep = os.environ.get("COS_SECRET_ID")

        check("B5/B8: 小写 cos_* 在 Windows/POSIX 口径下与 __main__._load_dotenv 100% 一致，不覆写已有键且仍拒 export",
              (posix_svc_cos, posix_smk_cos, posix_keep, posix_keep == svc_posix_keep,
               win_svc_cos, win_smk_cos, win_svc_export, win_smk_export, win_keep),
              (False, False, ("pre-set", "overwrite-me"), True,
               True, True, False, False, "pre-set"))
    finally:
        _clear_cos_env()
        for k, v in saved_env.items():
            os.environ[k] = v

    print("[6.2 scripts/windows/run-probe.py 优先读 SQLite data/history.db（UTC+4 对齐），缺表/无库回退 JSON]")
    probe = _load_script("run_probe_db_test", ROOT / "scripts" / "windows" / "run-probe.py")
    mas = tmpdir("probe-mas-")
    hist = mas / "history"
    data = mas / "data"
    hist.mkdir()
    data.mkdir()
    db = data / "history.db"
    con = sqlite3.connect(db)
    con.execute(
        "CREATE TABLE records (id TEXT, timestamp REAL, time TEXT, date TEXT, "
        "username TEXT, script_name TEXT, message TEXT, data TEXT, log_path TEXT)"
    )
    con.executemany(
        "INSERT INTO records VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            ("r1", 100.0, "2026-11-28T05:00:10", "2026-11-28", "arknights", "MAA", "Success!", "{}", ""),
            ("r2", 200.0, "2026-11-28T05:30:00", "2026-11-28", "endfield", "MaaEnd", "[更新] Success!", "{}", ""),
            ("r3", 300.0, "2026-11-28T05:35:00", "2026-11-28", "endfield", "MaaEnd", "[日常] Success!", "{}", ""),
            ("r4", 400.0, "2026-11-28T05:50:00", "2026-11-28", "wuwa", "OK-WW", "Success!", "{}", ""),
            # UTC+8 凌晨 02:15（东四区为前一天 2026-11-27 22:15），date 留空验证 UTC+4 自动对齐
            ("r5", 50.0, "2026-11-28T02:15:00+08:00", "", "arknights", "MAA", "Success!", "{}", ""),
        ],
    )
    con.commit()
    con.close()

    def _run_probe(day: str) -> dict[str, tuple[str, str, str, str]]:
        probe.HISTORY = str(hist)
        buf = io.StringIO()
        saved_argv = list(sys.argv)
        sys.argv = ["run-probe.py", day]
        try:
            with contextlib.redirect_stdout(buf):
                probe.main()
        finally:
            sys.argv = saved_argv
        out = {}
        for ln in buf.getvalue().splitlines():
            tag, stem, kind, ok, res = ln.split("|", 4)
            out[stem] = (tag, kind, ok, json.loads(res))
        return out

    rows28 = _run_probe("2026-11-28")
    check("history.db 读出今日 4 条（含 MAA/MaaEnd 更新/MaaEnd 日常/OK-WW）", len(rows28), 4)
    check("MaaEnd [更新] Success! 判 UPD", rows28.get("MaaEnd-05-30-00"), ("UPD", "MaaEnd", "1", "[更新] Success!"))
    check("MaaEnd [日常] Success! 判 REC ok=1", rows28.get("MaaEnd-05-35-00"), ("REC", "MaaEnd", "1", "[日常] Success!"))
    check("OK-WW 判 REC ok=1", rows28.get("OK-WW-05-50-00"), ("REC", "OK-WW", "1", "Success!"))
    rows27 = _run_probe("2026-11-27")
    check("UTC+8 02:15 按东四区营业日归入前一天 2026-11-27 且 stem 为 22-15-00",
          rows27.get("MAA-22-15-00"), ("REC", "MAA", "1", "Success!"))

    # 缺 records 表时无缝回退旧 JSON 目录
    db.unlink()
    con_empty = sqlite3.connect(db)
    con_empty.execute("CREATE TABLE other_table (k TEXT)")
    con_empty.commit()
    con_empty.close()
    jdir = hist / "2026-11-28" / "wuwa"
    jdir.mkdir(parents=True)
    (jdir / "OK-WW-05-55-00.json").write_text(json.dumps({"general_result": "Success!"}), encoding="utf-8")
    rows_fb = _run_probe("2026-11-28")
    check("history.db 缺 records 表时无缝回退旧 JSON 目录",
          rows_fb.get("OK-WW-05-55-00"), ("REC", "OK-WW", "1", "Success!"))


if __name__ == "__main__":
    sys.exit(run_parts([
        _part_maafw_parser_and_poison_immunity,
        _part_outcome_echofarm_activity_zh,
        _part_handle_nothing_to_run_stub,
        _part_maaend_watchdog_antilivelock,
        _part_maa_start_watchdog_3signals,
        _part_smoke_ast_and_runprobe_db,
    ]))
