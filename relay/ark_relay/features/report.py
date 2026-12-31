"""Score every code version by how the real runs under it went.

`record` is called from append_ledger (core/ledger.py), which every finished run
passes through, and counts the run against the code version running at the time
(runs the red button cut short are not counted, nor runs inside a test window,
like the daily report's rows: ledger_report.split_test). A run counts as failed only when
it failed and was not superseded by a retry (`transitional`): a round fixed by a
retry is not a failure of the code.

`line` is the one-line summary; report._compose_daily logs it.
"""
from __future__ import annotations

import sys as _sys
import logging
import re
from datetime import datetime, timedelta
from ark_relay.core.config import SERVER_TZ, atomic_write_text, read_json_loud
from ark_relay.core.ledger import split_test, test_windows
from ark_relay.core.statestore import StateCorruptError
from pathlib import Path
from ark_relay.core import texts, collector, ledger as core, ledger as ledger_report, plan
from ark_relay.features import banners
scoreboard = _sys.modules[__name__]

# One version's scoreboard: {"runs": total runs, "failed": failed runs not
# superseded by a retry, "since": timestamp of the first run}.
# Only this many versions are kept (by sorted version string) so state.json stays bounded.
KEEP_VERSIONS = 8


def record(store, code_version: str, ok: bool, transitional: bool = False,
           started: "datetime | None" = None) -> None:
    """Count one finished run against the code version that ran it.

    A run inside a test window (state/test-windows.json, by `started`, else by
    now: the run is booked while its window is still open) is not counted."""
    if not code_version:
        return                     # no version, no record: an empty key is never written
    at = started or datetime.now(tz=SERVER_TZ)
    if split_test([{"started": at.isoformat()}], test_windows(getattr(store, "dir", None)))[1]:
        return
    board = dict(store.get("versions", "scoreboard") or {})
    row = dict(board.get(code_version) or {})
    row["runs"] = int(row.get("runs") or 0) + 1
    if not ok and not transitional:
        row["failed"] = int(row.get("failed") or 0) + 1
    row.setdefault("since", datetime.now(tz=SERVER_TZ).isoformat(timespec="seconds"))
    board[code_version] = row
    if len(board) > KEEP_VERSIONS:
        def _since_key(ver: str) -> tuple[float, str]:
            raw_since = (board.get(ver) or {}).get("since")
            try:
                t = datetime.fromisoformat(str(raw_since))
                if t.tzinfo is None:
                    t = t.replace(tzinfo=SERVER_TZ)
                return (t.timestamp(), ver)
            except (TypeError, ValueError):
                return (0.0, ver)
        for old in sorted(board, key=_since_key)[:-KEEP_VERSIONS]:
            board.pop(old, None)
    store.set("versions", "scoreboard", board)


def line(store, code_version: str) -> str:
    """One line on how `code_version` has run so far. '' when there is no version."""
    if not code_version:
        return ""
    row = (store.get("versions", "scoreboard") or {}).get(code_version)
    if not row or not row.get("runs"):
        return f"代码 v{code_version} · 这版还没跑过一趟"
    runs, failed = int(row["runs"]), int(row.get("failed") or 0)
    since = ""
    raw_since = row.get("since")
    if raw_since:
        try:
            t = datetime.fromisoformat(str(raw_since))
            # Machine time, like every other line of relay.log.
            since = f"（自 {t.astimezone(SERVER_TZ):%m-%d %H:%M} 起）"
        except ValueError as exc:
            log.debug("版本 v%s 记分起始时间 %r 解析失败：%s", code_version, raw_since, exc)
            log.info("版本记分起始时间格式异常，已跳过展示", exc_info=True)
    if failed:
        return f"代码 v{code_version} · 这版跑过 {runs} 趟，失败 {failed} 趟{since}"
    return f"代码 v{code_version} · 这版跑过 {runs} 趟，一趟没失败{since}"


log = logging.getLogger("ark.report")

# 日报正向白名单区块注册表（显式声明，顺序即最终展示顺序）：
# 仅允许已注册的正常业务产出、正常预告与更新次数进入用户日报；
# 任何未注册区块 ID（以及任何报错、失败、自愈、没读到、兜底警告）一律硬拒绝。
DAILY_WHITELIST_SECTIONS: tuple[str, ...] = (
    "runs",               # 当日正常已完成的运行产出
    "tomorrow_plan",      # 明日排班与已确认的官方维护预告
    "event_countdown",    # 活动倒计时
    "banner_countdown",   # 已核实通过的当期/下期卡池倒计时
    "endfield_footnote",  # 终末地已完成日常编号脚注
    "deploy_summary",     # 当日中继正常更新次数
)
_DAILY_WHITELIST_SET = frozenset(DAILY_WHITELIST_SECTIONS)


def render_daily_whitelisted(title: str, sections: list[tuple[str, str]]) -> tuple[str, str]:
    """按正向白名单注册表装配日报正文，硬拒绝任何未登记的区块。"""
    bucket: dict[str, list[str]] = {}
    for sec_id, content in sections:
        if sec_id not in _DAILY_WHITELIST_SET:
            raise ValueError(f"不允许把未登记内容放进日报：{sec_id}")
        text = str(content or "").strip()
        if text:
            bucket.setdefault(sec_id, []).append(text)
    parts: list[str] = []
    for sec_id in DAILY_WHITELIST_SECTIONS:
        if sec_id not in bucket:
            continue
        joined = "\n\n".join(bucket[sec_id])
        if sec_id == "tomorrow_plan":
            parts.append("———————\n" + joined)
        else:
            parts.append(joined)
    body = "\n\n".join(parts)
    # 用户日报不出现工具名，统一转为游戏中文名（D-1010）
    return ledger_report.plain_words(title), ledger_report.plain_words(body)


_MISSING_READING_MARK = "日报缺读数:"


def _alert_daily_missing_readings(entries: list[dict], *, state=None, day: str = "") -> None:
    """日报白名单省略缺读数/缺证据项前，将本应存在的读数异常与缺证据项直推企微群。

    已报过失败或未干完（ok=False 或带 incomplete）的记录不再借日报二次复报；
    已推过的 (day, run_id, reason) 持久化到 state.store marks["alerted:<day>"]，
    避免早班临时日报报过的同一项在晚班正式日报重播。
    """
    store = getattr(state, "store", None) if state is not None else None
    can_persist = bool(store is not None and day and hasattr(store, "get") and hasattr(store, "update"))
    alerted: set[str] = set()
    if can_persist:
        try:
            got = store.get("marks", f"alerted:{day}")
            if isinstance(got, list):
                alerted = {str(x) for x in got}
        except StateCorruptError as exc:
            log.error("日报缺读数检查读取已告警标记失败（%s），本轮仅按内存防重", exc)
    new_marks: list[str] = []

    def _emit_once(key: str, msg: str, *args, **kw) -> None:
        mark = f"{_MISSING_READING_MARK}{key}"
        if mark in alerted:
            return
        log.warning(msg, *args, **kw)
        alerted.add(mark)
        new_marks.append(mark)

    eligible: list[dict] = []
    try:
        for e in entries:
            if not e.get("ok") or core.manual_stop(e) or e.get("incomplete"):
                continue
            eligible.append(e)
            raw = e.get("raw") or {}
            script = str(e.get("script") or "")
            rid = str(e.get("run_id") or "?")
            if script == "MaaEnd":
                farm = raw.get("maaend_farm")
                runs = raw.get("maaend_farm_runs") or raw.get("protocol_runs") or 0
                if raw.get("maaend_sanity_unfit") or (
                    farm and runs and not raw.get("maaend_sanity_spent") and not raw.get("maaend_medicine")
                    and not raw.get("sanity_exhausted")
                ):
                    _emit_once(f"{rid}:maaend_sanity_spent",
                               "终末地理智消耗读数异常，已从日报省略（记录 %s）", rid)
                elif farm and runs and e.get("sanity") is None and not raw.get("sanity_exhausted"):
                    _emit_once(f"{rid}:maaend_sanity_left",
                               "终末地剩余理智读数缺失，已从日报省略（记录 %s）", rid)
            elif script == "OK-WW":
                raw_steps = list(raw.get("okww_steps") or []) + list(raw.get("okww_step_errors") or [])
                unread_steps = [str(s) for s in raw_steps
                                if "没读到" in str(s) and core.UNVERIFIED_STEP not in str(s)]
                if unread_steps:
                    _emit_once(f"{rid}:okww_unread:{'、'.join(unread_steps)}",
                               "鸣潮今日有 %d 项步骤未读到完整结果，已从日报省略：%s（记录 %s）",
                               len(unread_steps), "、".join(unread_steps), rid)
                other_step_errs = [str(s) for s in (raw.get("okww_step_errors") or [])
                                   if str(s) not in unread_steps and core.UNVERIFIED_STEP not in str(s)]
                if other_step_errs:
                    from ark_relay.features import errwatch  # noqa: PLC0415
                    _emit_once(f"{rid}:okww_step_errors:{'、'.join(other_step_errs)}",
                               "鸣潮今日有 %d 项步骤异常，已从日报省略：%s（记录 %s）",
                               len(other_step_errs), "、".join(other_step_errs), rid,
                               extra=errwatch.no_hold())
        elig_unv = dict(core.day_unverified_items(eligible))
        for script, items in core.day_unverified_items(entries):
            keep = [it for it in items if it in set(elig_unv.get(script) or ())]
            if not keep:
                continue
            already_pushed = {
                it
                for m in alerted
                if m.startswith(f"没证据|{script}:")
                for it in m.rsplit(":", 1)[-1].split("、")
            }
            fresh_items = [
                it for it in keep
                if it not in already_pushed
                and f"{_MISSING_READING_MARK}unverified:{script}:{it}" not in alerted
            ]
            if not fresh_items:
                continue
            log.warning("%s 今日有 %d 项没读到游戏内完成证据，已从日报省略：%s",
                        core._game(script), len(fresh_items), "、".join(fresh_items))
            for it in fresh_items:
                mark = f"{_MISSING_READING_MARK}unverified:{script}:{it}"
                alerted.add(mark)
                new_marks.append(mark)
    finally:
        if new_marks and can_persist:
            def _add_many(cur):
                lst = list(cur) if isinstance(cur, list) else []
                for m in new_marks:
                    if m not in lst:
                        lst.append(m)
                return lst
            try:
                store.update("marks", f"alerted:{day}", _add_many)
            except StateCorruptError as exc:
                log.error("日报缺读数检查写入已告警标记失败（%s）", exc)


def _has_day_external_anomalies(state_dir, day: str) -> bool:
    """检查当日外部异常状态（采集补跑失败/未结、脚本补跑失败/未结、关卡门拦截），
    任一为真时阻止日报标题误标「全绿 ✅」，改为中性白名单标题「今日日报」。
    """
    if not state_dir:
        return False
    # 1. 当日自动采集补跑记录存在失败、无结论、复发、二次受阻、未结案或文件损坏
    retry_file = Path(state_dir) / "collect-retry" / f"{day}.json"
    if retry_file.is_file():
        retry_doc, corrupt = read_json_loud(retry_file, what=f"自动采集补跑记录（{day}）", logger=log, expect_type=dict)
        if corrupt or not isinstance(retry_doc, dict):
            return True
        if ("passed" not in retry_doc and "failed" not in retry_doc) or any(
            retry_doc.get(k) for k in ("failed", "unknown", "recurrent", "blocked_again")
        ):
            return True
    # 2. 当日脚本自动补跑存在失败、无记录、放弃或未结案（或补跑标记文件损坏）
    try:
        from ark_relay.features import makeup  # noqa: PLC0415
        marker = makeup.read_marker(state_dir, day)
        if (str(state_dir), day) in makeup._unreadable:
            return True
        for ent in marker.values():
            if isinstance(ent, dict) and ent.get("result") != makeup.OK:
                return True
    except Exception:
        log.warning("检查当日自动补跑状态失败，日报标题按非全绿处理", exc_info=True)
        return True
    # 3. 当日关卡门存在拦截或关卡走不到告警记录（verdict == NO）
    try:
        from ark_relay.features import stagegate  # noqa: PLC0415
        dues = stagegate._dues(state_dir).get(day) or {}
        if any(isinstance(row, dict) and row.get("verdict") == stagegate.NO for row in dues.values()):
            return True
    except Exception:
        log.warning("检查当日关卡门拦截记录失败，日报标题按非全绿处理", exc_info=True)
        return True
    return False


def _fill_single_run_sanity(entries: list[dict]) -> None:
    """For an Endfield record with only one run, the sanity spent has to be
    filled in from the previous entry's remaining sanity that same day.

    来龙去脉见 docs/CODE-HISTORY.md「report.py:_fill_single_run_sanity」。
    """
    prev_left: dict[str, int] = {}
    for e in entries:
        raw = e.get("raw") or {}
        script = str(e.get("script") or "")
        left = e.get("sanity")
        if raw.get("maaend_sanity_runs_only") and not raw.get("maaend_sanity_spent"):
            before = prev_left.get(script)
            if before is not None and isinstance(left, int) and before > left:
                raw["maaend_sanity_spent"] = before - left
                e["raw"] = raw
        if isinstance(left, int):
            prev_left[script] = left


def _report_cutoff(eng, now: datetime) -> datetime:
    """The time of day after which the report is due.

    Taken from AUTO-MAS's own last scheduled queue time whenever that can
    be read, so moving a queue inside AUTO-MAS moves the report with it.
    ARK_LAST_RUN_AFTER is only the fallback. The report, the interim look and
    the shutdown decision all use this one cutoff, measured by the clock.
    """
    times = sorted(t for q in plan.schedule(eng.cfg.automas_dir)
                   for t in q.get("times", []))
    hhmm = times[-1] if times else eng.cfg.last_run_after
    try:
        hh, mm = (int(x) for x in hhmm.split(":"))
    except ValueError as exc:
        log.debug("日报截止时刻 %r 格式无效：%s", hhmm, exc)
        log.info("日报截止时刻格式无效，暂按 21:30 处理", exc_info=True)
        hh, mm = 21, 30
    return now.replace(hour=hh, minute=mm, second=0, microsecond=0)


def _report_wait(eng, now: datetime, entries: list[dict]) -> str | None:
    """None when the daily report may go out; '' when scripts are running (quiet wait),
    else the reason logged as 「日报再等等」."""
    if eng._scripts_running():
        return ""
    if unfinished := eng._unfinished_queues(now, entries):
        return "；".join(unfinished)
    try:
        from ark_relay.features import makeup  # noqa: PLC0415
        if going := makeup.in_flight(eng.cfg.state_dir, now):
            return f"{'、'.join(going)} 的补跑还没出结果"
    except Exception:
        log.exception("读补跑状态出错，日报不等它")
    try:
        from ark_relay.features import activity  # noqa: PLC0415
        if why := activity.holding(eng, now):
            return why
    except Exception:
        log.exception("读鸣潮活跃晚班补的状态出错，日报不等它")
    try:
        from ark_relay.features import essence  # noqa: PLC0415
        if why := essence.holding(eng, now):
            return why
    except Exception:
        log.exception("读终末地基质补刷状态出错，日报不等它")
    return None


def _maybe_interim_report(eng, now: datetime | None = None) -> None:
    """Report once the day's earlier queues are done, hours before the
    daily summary is due.

    Independent of the shutdown setting: what decides it is that the earlier
    queues finished, not that a power-off is coming.
    """
    if not eng.cfg.interim_report:
        return
    now = (now or datetime.now(tz=SERVER_TZ)).astimezone(SERVER_TZ)
    day = now.strftime("%Y-%m-%d")
    try:
        if eng.state.report_sent(day):
            return
    except StateCorruptError as exc:
        log.error("临时查看读取状态库失败（%s），本轮不发送", exc)
        return
    if now >= eng._report_cutoff(now):
        return          # the real daily report is due; let it do the talking
    entries = eng.state.read_ledger(day)
    # Whatever holds the daily report (_report_wait) holds the interim look too.
    if not entries or _report_wait(eng, now, entries) is not None:
        return
    # Once per finished daytime round, not once per day: a later run adds
    # entries past the covered mark and gets its own interim.
    try:
        covered = eng.state.interim_covered(day)
    except StateCorruptError as exc:
        log.error("临时查看读取覆盖条数失败（%s），本轮不发送", exc)
        return
    if len(entries) <= covered:
        return
    # Our own test runs (run-one.sh --test) never reach his phone: a round
    # made only of test-window records is marked covered without a push.
    fresh, _tests = core.split_test(entries[covered:], test_windows(eng.cfg.state_dir))
    if not fresh:
        try:
            eng.state.mark_interim_sent(day, len(entries))
        except StateCorruptError as exc:
            log.error("临时查看写入跳过测试窗标记失败（%s）", exc)
        log.info("%s 这一轮只有测试窗口里的记录，不推速览", day)
        return
    # Judge manual-vs-scheduled from this round's new entries only; the
    # earlier rounds have each already been reported on their own.
    label = "手动执行" if eng._round_is_manual(fresh) else "临时查看"
    if eng.send_daily_now(mark=False, label=label):
        try:
            eng.state.mark_interim_sent(day, len(entries))
        except StateCorruptError as exc:
            log.error("临时查看发送后写入覆盖标记失败（%s）", exc)
        log.info("🔎 %s 已推送「%s」（覆盖 %d 条记录）", day, label, len(entries))


def _maybe_daily_report(eng, now: datetime | None = None) -> None:
    now = (now or datetime.now(tz=SERVER_TZ)).astimezone(SERVER_TZ)
    day = now.strftime("%Y-%m-%d")
    # Yesterday first: every check below is written against "today", so if
    # yesterday's report never went out, past midnight there is no other chance
    # to make it up. It has to be settled here - but only once nothing from a
    # cross-midnight evening shift, make-up or activity top-up is still running,
    # otherwise it sends an incomplete summary right at 00:00 and locks report:<yday>.
    # 来龙去脉见 docs/CODE-HISTORY.md「report.py:_maybe_daily_report」
    yday = (now - timedelta(days=1)).strftime("%Y-%m-%d")
    try:
        yday_sent = eng.state.report_sent(yday)
    except StateCorruptError as exc:
        # 状态库损坏时保守暂停日报发送，防止丢失已发标记后每轮重复刷屏
        log.error("日报检查读取状态库失败（%s），本轮暂停发送日报", exc)
        return
    if not yday_sent and (
            y_entries := eng.state.read_ledger(yday)):
        wait = _report_wait(eng, now, eng.state.read_ledger(day) + y_entries)
        if wait is not None:
            if wait:
                log.info("昨日日报再等等：%s", wait)
        else:
            title, body = eng._compose_daily(yday, y_entries)
            write_daily_techlog(eng, yday)
            if errors := eng.notifier.send(title + "（补发）", body, daily=True):
                log.error("昨日日报补发失败，稍后重试: %s", "；".join(errors))
            else:
                try:
                    eng.state.mark_report_sent(yday)
                except StateCorruptError as exc:
                    log.error("昨日日报补发后写入已发标记失败（%s）", exc)
                log.info("📋 %s 日报已补发（%d 条记录）", yday, len(y_entries))
    try:
        if eng.state.report_sent(day):
            return
    except StateCorruptError as exc:
        log.error("日报检查读取当日已发标记失败（%s），本轮暂停发送日报", exc)
        return
    entries = eng.state.read_ledger(day)
    if not entries:
        return
    # Due once the clock is past the day's last queue and nothing is still
    # working - never based on when a run happened to finish.
    if now < eng._report_cutoff(now):
        return
    # The cutoff is the last queue's start time, so right after it that queue's
    # game may still be launching with no process yet. Wait until every queue
    # that came due has recorded its scripts (the shutdown decision does the same).
    wait = _report_wait(eng, now, entries)
    if wait is not None:
        if wait:
            log.info("日报再等等：%s", wait)
        return

    title, body = eng._compose_daily(day, entries)
    write_daily_techlog(eng, day)
    errors = eng.notifier.send(title, body, daily=True)
    if errors:
        # Do not mark it sent - retry on the next tick rather than lose the day.
        log.error("日报推送失败，稍后重试: %s", "；".join(errors))
        return
    try:
        eng.state.mark_report_sent(day)
    except StateCorruptError as exc:
        log.debug("当日日报发送后写入已发标记失败：%s", exc)
        log.error("当日日报发送后写入已发记录失败", exc_info=True)
    log.info("📋 %s 日报已推送（%d 条记录）", day, len(entries))
    _attach_tacet_shots(eng, day)


def _compose_daily(eng, day: str, entries: list[dict]) -> tuple[str, str]:
    """按严格正向白名单 Schema 组装用户日报（单家卡池未读到留纯中文中性占位，其余照常显示；报错一律推企微群）。"""
    # 先从原始历史日志刷新 raw，保证解析升级后字段一致
    entries = [collector.refresh_raw(e, eng.cfg.history_dir, getattr(eng.cfg, "maaend_dir", None))
               for e in entries]
    _fill_single_run_sanity(entries)
    tomorrow = plan.next_plan(eng.cfg.automas_dir)
    act = plan.activity_countdown(eng.cfg.automas_dir)
    # 卡池倒计时按 12-01 拍板：单家未读到时交给 banners.render 留中性占位并保留其余两家；
    # 含非白话/英文异常名时先收敛为游戏名，外层整体异常仅走 log.warning 推群，绝不把 str(exc) 塞进日报正文
    pool = ""
    try:
        bnow = datetime.now(tz=SERVER_TZ).replace(tzinfo=None)
        banner_failed: list[str] = []
        notes: dict[str, str] = {}
        tr = banners.Trace.new()
        leads: dict[str, str] = {}
        rows, nxt = banners.collect(bnow, skland_token=eng.cfg.skland_token, failed=banner_failed, notes=notes,
                                    trace=tr, leads=leads,
                                    read_image=banners.image_reader(eng.cfg.state_dir),
                                    state_dir=eng.cfg.state_dir)
        safe_failed: list[str] = []
        for f in banner_failed:
            if not texts.plain(f):
                safe_failed.append(f)
            else:
                log.debug("卡池失败原因含非白话词，日报占位只保留游戏名：%s", f)
                game_head = next((g for g in ("明日方舟", "终末地", "鸣潮") if str(f).startswith(g)), "")
                if game_head:
                    safe_failed.append(game_head)
        pool = banners.render(rows, bnow, nxt, notes, tr, safe_failed, leads)
        banners.save_trace(eng.cfg.state_dir, bnow, pool, tr)
        eng._announce_banners(bnow, nxt)
        for changed in banners.update_history(eng.cfg.state_dir, bnow):
            log.info("%s", changed)
    except Exception as exc:
        from ark_relay.features import errwatch  # noqa: PLC0415
        log.debug("卡池那一段整体失败：%s: %s", type(exc).__name__, exc)
        log.warning("卡池那一段整体失败（已从日报省略）", exc_info=True, extra=errwatch.no_hold())
        pool = ""
    # 代码版本记分仅记日志，不入用户日报
    log.info("记分：%s", scoreboard.line(eng.state.store, str(eng.state.store.get("versions", "code") or "")))
    log.info("日报用白名单结构化模板（报错一律推群，绝不进日报）")
    entries, tests = core.split_test(entries, test_windows(eng.cfg.state_dir))
    _alert_daily_missing_readings(entries, state=getattr(eng, "state", None), day=day)
    shifts = _shifts(eng)
    ext_anomalies = _has_day_external_anomalies(eng.cfg.state_dir, day)
    title2, runs_body = core.format_daily(day, entries, "", "", shifts=shifts,
                                          extra_anomalies=ext_anomalies)
    if tests:
        log.info("日报：%d 条测试窗口里的记录不列出来（%s）", len(tests),
                 "、".join(m.get("run_id", "?") for m in tests))
    foot = core.daily_footnote(entries)
    deploy_note = deploys_line(eng.cfg.state_dir, day)
    # 严格通过正向白名单装配器输出（采集补跑/补跑失败/关卡拦截均直推企微群并仅记技术日志，绝不塞进日报）
    sections: list[tuple[str, str]] = [
        ("runs", runs_body),
        ("tomorrow_plan", tomorrow),
        ("event_countdown", act),
        ("banner_countdown", pool),
        ("endfield_footnote", foot),
        ("deploy_summary", deploy_note),
    ]
    return render_daily_whitelisted(title2, sections)


def _shifts(eng) -> list[tuple[str, str]]:
    """[(queue name, "HH:MM")] from AUTO-MAS's queue config; [] when unreadable."""
    try:
        return [(str(q.get("name") or ""), str(t)) for q in plan.schedule(eng.cfg.automas_dir)
                for t in q.get("times", [])]
    except Exception:
        log.info("日报读不到排班，班次名不写", exc_info=True)
        return []


def _announce_banners(eng, now: datetime,
                      nxt: "dict[str, tuple[datetime, str]]") -> None:
    """Announce in the WeCom group, the day before, a banner that opens tomorrow.

    Every banner opening tomorrow is named with its pool, UP characters, opening and
    end; one the source did not give a field for says so (banners.group_notice).
    来龙去脉见 docs/CODE-HISTORY.md「report.py:_announce_banners」。
    """
    fresh = []
    for d in banners.opening_tomorrow(now, nxt):
        try:
            if not eng.state.banner_announced(f"{d[0]}-{d[1]:%Y%m%d%H%M}"):
                fresh.append(d)
        except StateCorruptError as exc:
            log.debug("读取明日新卡池已播报标记失败：%s", exc)
            log.error("读取明日新卡池已播报记录失败，本轮暂不重复播报", exc_info=True)
            return
    if not fresh:
        return
    from ark_relay.features import hardlock  # noqa: PLC0415
    cfg_sd = getattr(getattr(eng, "cfg", None), "state_dir", None)
    sd = cfg_sd or getattr(getattr(eng, "state", None), "dir", None)
    if hardlock.active(sd, "wechat"):
        log.info("明天开新卡池播报暂缓（微信推送硬锁中，解锁后补发）：%s", "、".join(g for g, _, _ in fresh))
        return
    snap: dict = {}
    if cfg_sd:
        got_s, _bad = read_json_loud(Path(cfg_sd) / "banners" / f"{now:%Y-%m-%d}.json",
                                     what="卡池来源记录", logger=log, expect_type=dict)
        snap = got_s if isinstance(got_s, dict) else {}
    def _parse_bt(x):
        try:
            return datetime.strptime(x, "%Y-%m-%d %H:%M") if x else None
        except (TypeError, ValueError):
            return None
    ends = {(g, who): en for g, (_w, who) in (nxt or {}).items() if (en := _parse_bt((snap.get("until") or {}).get(g)))}
    also: dict = {}
    for g, rows in (snap.get("also") or {}).items():
        for row in rows if isinstance(rows, list) else ():
            if isinstance(row, list) and len(row) == 3 and (st := _parse_bt(row[0])) and row[1]:
                en = _parse_bt(row[2])
                also.setdefault(g, []).append((st, str(row[1]), en))
                if en:
                    ends[(g, str(row[1]))] = en
    notes = {g: str(v) for g, v in (snap.get("notes") or {}).items()}
    listed = sorted(fresh + [(g, st, w) for g, _, _ in fresh for st, w, _en in also.get(g, ())
                             if st.date() == (now + timedelta(days=1)).date()],
                    key=lambda x: x[1])
    title, body = banners.group_notice(listed, ends, notes)
    if not title or eng.notifier.send_group(title, body):
        return                      # Not delivered, so do not mark it; retry next round
    for game, when, _ in fresh:
        try:
            eng.state.mark_banner_announced(f"{game}-{when:%Y%m%d%H%M}")
        except StateCorruptError as exc:
            log.debug("明日新卡池播报后写入已播报标记失败：%s", exc)
            log.error("明日新卡池播报后写入已播报记录失败", exc_info=True)
    try:
        from ark_relay.features import friend_events  # noqa: PLC0415
        for game, when, who in fresh:
            rows = [(game, when, who)] + [(game, st, w) for st, w, _en in also.get(game, ())]
            items = [banners.notice_item(g, st, w, ends, notes) for g, st, w in rows]
            friend_events.emit_next_day_banner(eng.cfg, game, when, who, now=now, items=items)
    except Exception:
        log.warning("明日新卡池好友提醒入队失败", exc_info=True)
    log.info("📣 已在群里播报明天开的卡池：%s", "、".join(g for g, _, _ in fresh))


def send_daily_now(eng, mark: bool = True, label: str = "临时查看") -> bool:
    """Force today's report out (used by the `report` command and tests).

    `mark=False` sends an interim look at the day so far without consuming
    the day's report - the evening summary still goes out on schedule.
    Marking it would silently cancel that summary, which is the opposite of
    what someone asking for a mid-day check wants.

    `label` distinguishes the two non-consuming kinds: 「临时查看」for a
    scheduled daytime round, 「手动执行」for a round someone triggered by
    hand. See docs/NOTIFICATIONS.md - that distinction is required, not
    cosmetic: the operator has to be able to tell why a summary appeared.
    """
    now = datetime.now(tz=SERVER_TZ)
    day = now.strftime("%Y-%m-%d")
    entries = eng.state.read_ledger(day)
    title, body = eng._compose_daily(day, entries)
    if mark:
        write_daily_techlog(eng, day)
    else:
        title = title.replace("📋", "🔎", 1) + f"（{label}）"
    errors = eng.notifier.send(title, body, daily=True)
    if errors:
        log.error("日报推送失败: %s", "；".join(errors))
        return False
    if mark:
        try:
            eng.state.mark_report_sent(day)
        except StateCorruptError as exc:
            log.debug("手动日报发送后写入已发标记失败：%s", exc)
            log.error("手动日报发送后写入已发记录失败", exc_info=True)
    _attach_tacet_shots(eng, day)
    return True


def _tacet_caption(eng, day: str = "") -> str:
    """The caption line: 「实际刷了第 N 个：名字，掉 套装」.

    The index is the teleport target OK-WW itself reported (okww_info in the
    ledger), not the one written in the config. When the two differ, both are
    said. Only when the reported one cannot be read does it fall back to the
    configured one, and then it says that it is the configured value.
    """
    from ark_relay.features import weeklyboss  # noqa: PLC0415
    from ark_relay.core.wuwa_tables import wuwa_tacet  # noqa: PLC0415
    want = None
    try:
        daily = weeklyboss._read(weeklyboss._file(eng.cfg.automas_dir, "DailyTask.json"))
        want = int((daily or {}).get("Which Tacet Suppression to Farm") or 0) or None
    except Exception:  # noqa: BLE001
        log.info("读取无音区母本配置序号失败", exc_info=True)
        want = None
    got = None
    try:
        raw_entries = eng.state.read_ledger(day or "")
        sd = getattr(getattr(eng, "cfg", None), "state_dir", None) or getattr(getattr(eng, "state", None), "dir", None)
        real_entries, _tests = core.split_test(raw_entries, test_windows(sd))
        for e in reversed(real_entries):
            if not e.get("ok") or core.manual_stop(e):
                continue
            v = (e.get("raw") or {}).get("okww_info") or {}
            if v.get("tacet_target") is not None:
                got = int(v["tacet_target"])   # Canonical 1-based target resolved by outcome.okww_tacet_target
                break
            if "Teleport to Tacet Suppression" in v:
                got = int(v["Teleport to Tacet Suppression"]) + 1   # Legacy ledger entries (0-based)
                break
    except Exception:  # noqa: BLE001
        log.info("读取当日账本无音区实际刷取序号失败", exc_info=True)
        got = None
    if got is not None:
        line = f"实际刷了第 {got} 个：{wuwa_tacet.label(got, day)}，掉 {wuwa_tacet.reward(got, day)}"
        if want is not None and want != got:
            from ark_relay.features import errwatch  # noqa: PLC0415
            # 设置与实际不一致仅走 log.warning 推群告警，图注严守纯白名单不混入告警文案
            log.warning("无音区实际刷取第 %d 个，与设置第 %d 个不一致（设置：%s）",
                        got, want, wuwa_tacet.label(want, day), extra=errwatch.no_hold())
        return line
    if want is not None:
        # 读不到实际无音区序号时走 log.warning 直推企微群，产出图说明只保留干净白名单信息
        log.warning("无音区实际刷取序号未读到，产出说明暂按配置第 %d 个标注", want)
        return f"第 {want} 个：{wuwa_tacet.label(want, day)}，掉 {wuwa_tacet.reward(want, day)}"
    log.warning("无音区配置与实际刷取序号均未读到")
    return "鸣潮无音区结算页"


def remember_change(state_dir, notes: str, version: str = "", day: str | None = None) -> None:
    """Keep a deploy's release notes for the day's report (the push is log-only)."""
    day = day or datetime.now(tz=SERVER_TZ).strftime("%Y-%m-%d")
    f = Path(state_dir) / f"changes-{day}.txt"
    f.parent.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(tz=SERVER_TZ).strftime("%H:%M")
    with f.open("a", encoding="utf-8") as fh:
        fh.write(f"· {stamp}{'（v' + version + '）' if version else ''}\n{notes.strip()}\n")


def changes_of_day(state_dir, day: str) -> str:
    """The day's accumulated release notes, '' when nothing was deployed."""
    if not state_dir:
        return ""
    f = Path(state_dir) / f"changes-{day}.txt"
    try:
        return f.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return ""
    except OSError as exc:
        log.debug("读取当日更新说明 %s 失败：%s", f.name, exc)
        log.info("读取当日更新说明失败", exc_info=True)
        return ""


_DEPLOY_STAMP = re.compile(r"^· \d{2}:\d{2}(?:（v[^）]*）)?$", re.M)


def deploys_line(state_dir, day: str) -> str:
    """The report's one sentence on the day's deploys, '' when there was none.

    Counted from remember_change's stamp lines. The notes themselves go to the
    technical log; whether a deploy changes what the games do is not guessed here.
    """
    n = len(_DEPLOY_STAMP.findall(changes_of_day(state_dir, day)))
    return f"今天中继更新了 {n} 次" if n else ""


def daily_tech_sections(eng, day: str) -> list[tuple[str, str]]:
    """(heading, text) of everything technical the day's report used to carry (D-1010)."""
    from ark_relay.features import errwatch  # noqa: PLC0415
    from ark_relay.features import selfcheck  # noqa: PLC0415
    sd = eng.cfg.state_dir
    out: list[tuple[str, str]] = []

    if changes := changes_of_day(sd, day):
        out.append(("今天中继改了什么", changes))
    for text in (selfcheck.daily_section(day), errwatch.daily_section(sd, day)):
        head, _, rest = (text or "").strip().partition("\n")
        if rest.strip():
            out.append((head.strip(), rest.strip()))
    # Same steps as _compose_daily, so the lines match the rows the report shows.
    entries = [collector.refresh_raw(e, eng.cfg.history_dir, getattr(eng.cfg, "maaend_dir", None))
               for e in eng.state.read_ledger(day)]
    _fill_single_run_sanity(entries)
    entries, tests = core.split_test(entries, test_windows(sd))
    if tests:
        out.append(("测试窗口里的记录（不计入日报）",
                    f"另外测试跑过 {len(tests)} 趟：" + "、".join(str(m.get("run_id", "?")) for m in tests)))
    # 当日采集补跑、脚本补跑与关卡拦截明细归档至技术日志（绝不进入用户日报）
    shifts = _shifts(eng)
    if retry_tech := _retry_tech_line(sd, day, getattr(eng.cfg, "maaend_dir", None)):
        out.append(("当日采集补跑记录", retry_tech))
    if makeup_tech := _makeup_tech_line(sd, day, entries, shifts):
        out.append(("当日自动补跑记录", makeup_tech))
    from ark_relay.features import stagegate  # noqa: PLC0415
    if gate_tech := stagegate.tech_report_line(sd, day):
        out.append(("当日关卡门拦截记录", gate_tech))
    # 证据包、版本、未完成等技术详情仅写入技术日志
    rows: list[str] = []
    core.format_daily(day, entries, tech=rows, shifts=shifts)
    if rows:
        out.append(("日报各行的证据包、版本和文件", "\n".join(rows)))
    return out


def write_daily_techlog(eng, day: str) -> bool:
    """Append the day's technical sections to the technical log, once per day.

    Called only where the day's report is sent and marked (an interim look does
    not write), and a section whose heading is already marked for the day is not
    written again, so a retried send does not duplicate it. Never raises and never
    changes the report: the user reads the report, we read this file.
    """
    sd = getattr(eng.cfg, "state_dir", None)
    if not sd:
        return False
    try:
        from ark_relay.core import statestore as techlog  # noqa: PLC0415
        done = eng.state.techlog_written(day)
        todo = [(h, t) for h, t in daily_tech_sections(eng, day) if h not in done]
        wrote = {h for h, t in todo if techlog.append(day, h, t, state_dir=sd)}
        if wrote:
            eng.state.mark_techlog_written(day, done | wrote)
        return len(wrote) == len(todo)
    except Exception as exc:  # noqa: BLE001
        log.warning("日报的技术部分没写进技术日志：%s: %s", type(exc).__name__, exc)
        return False


def _retry_tech_line(state_dir, day: str, maaend_dir=None) -> str:
    """仅供技术日志记录当日自动采集补跑结果，绝不输出到用户日报。"""
    if not state_dir:
        return ""
    p = Path(state_dir) / "collect-retry" / f"{day}.json"
    d, corrupt = read_json_loud(p, what=f"自动采集补跑记录（{day}）", logger=log, expect_type=dict)
    if corrupt or not isinstance(d, dict):
        return ""
    if "passed" not in d and "failed" not in d:
        return "自动采集补跑：已启动，尚无结果"
    from ark_relay.features import collect_retry  # noqa: PLC0415
    zh = collect_retry._locale(Path(maaend_dir)) if maaend_dir else {}
    name = lambda r: collect_retry.route_label(r, zh)  # noqa: E731
    # (key, its routes' names -> the part), in the order the parts are said.
    says = (("blocked", lambda names: texts.collect_blocked_row(names, first=True)),
            ("passed", lambda names: "走通 " + "、".join(names)),
            ("failed", lambda names: "仍失败 " + "、".join(names)),
            ("blocked_again", lambda names: texts.collect_blocked_row(names, again=True)),
            ("unknown", lambda names: "没结论 " + "、".join(names)),
            ("recurrent", lambda names: "连续两天没走通 " + "、".join(names)))
    parts = [say([name(r) for r in d[key]]) for key, say in says if d.get(key)]
    if d.get("note"):
        parts.append(str(d["note"]))
    return "自动采集补跑：" + ("；".join(parts) if parts else "没有要补的")


def retry_line(state_dir, day: str, maaend_dir=None) -> str:
    """日报白名单硬门禁：采集补跑异常与复发一律直推企微群，日报绝不渲染采集补跑失败/异常行。"""
    _ = (state_dir, day, maaend_dir)
    return ""


_MAKEUP_GAME = {"MAA": "明日方舟", "MaaEnd": "终末地"}


def _makeup_tech_line(state_dir, day: str, entries: "list[dict] | None" = None,
                      shifts: "list[tuple[str, str]] | None" = None) -> str:
    """仅供技术日志记录当日自动补跑明细，绝不输出到用户日报（补跑成败均已直推企微群）。"""
    from ark_relay.features import makeup  # noqa: PLC0415
    by_id = {e.get("run_id"): e for e in entries or []}
    lines = []
    for script, ent in sorted(makeup.read_marker(state_dir, day).items()):
        if not isinstance(ent, dict):
            continue
        failed_run = by_id.get(ent.get("run_id"))
        shift = ledger_report.shift_of(failed_run.get("started"), shifts) if failed_run else ""
        what = "、".join(ent.get("tasks") or ent.get("failed") or [])
        head = _MAKEUP_GAME.get(script, script) + shift
        redo = f"「{what}」" if what and not what.startswith("整个") else ""
        note = str(ent.get("note") or "").strip()
        res = ent.get("result")
        if res == makeup.OK:
            failed = "、".join(ent.get("failed") or [])
            said = ([f"原来失败于：{failed}"] if failed and failed != what else []) + ([note] if note else [])
            line = f"{head}失败后自动补跑{redo}，走通了" + (f"（{'；'.join(said)}）" if said else "")
        elif res == makeup.FAILED:
            line = f"{head}失败后自动补跑{redo}，还是没成" + (f"（{note}）" if note else "")
        elif res == makeup.DISPATCHED:
            line = f"{head}失败后自动补跑{redo}已开跑，还没有结果"
        elif res == makeup.NO_RECORD:
            line = f"{head}失败后派了自动补跑{redo}，{makeup.STALE_MIN} 分钟没跑出记录"
        elif res == makeup.GAVE_UP and note.startswith("不补跑"):
            why = note.removeprefix("不补跑：").strip()
            plain_why = ("拿不准第一次打没打过仗，怕重复花理智" if ("拿不准" in why and "打过仗" in why)
                         else "第一次开起来了但没做完、一仗没打，这种不自动整轮重跑" if "一仗都没打" in why
                         else ledger_report.plain_rejected(m.group(1)) + "，原样补跑还是一样" if (m := re.search(r"不接受这份配置（(.*)）", why))
                         else "第一次已经开始干活，再跑一遍会再吃一份理智药" if "已经开始干活" in why
                         else ledger_report.plain_words(why))
            line = f"{head}失败后没有自动补跑（{plain_why}）"
            if failed_run and (later := ledger_report.later_success(entries or [], failed_run, shifts)):
                line += f"，{later[0]} " + ("已手动补上" if later[1] else "已补上")
        else:
            line = f"{head}失败后想自动补跑{redo}，没能开跑" + (f"（{note}）" if note else "")
        lines.append(ledger_report.plain_words(line))
    return "\n".join(lines)


def makeup_line(state_dir, day: str, entries: "list[dict] | None" = None,
                shifts: "list[tuple[str, str]] | None" = None) -> str:
    """日报白名单硬门禁：自动补跑成败与原因一律直推企微群并仅留技术日志，日报绝不渲染补跑异常行。"""
    _ = (state_dir, day, entries, shifts)
    return ""


# The test windows run-one.sh marked; kept under this name for its callers.


def _attach_tacet_shots(eng, day: str) -> list[str]:
    """After the daily report goes out, send the day's Tacet Suppression
    settlement screen (captured by the OK-WW tacetshot patch) to the group bot,
    with a caption saying which one was farmed (`_tacet_caption`).

    Each image is sent only once (file names are recorded in
    tacet-shots-<day>.sent in the state dir). Returns the file names sent.
    """
    from ark_relay.features import modes  # noqa: PLC0415
    if not modes.tacet_shots_on(eng.state.dir):
        return []
    root = getattr(eng.cfg, "okww_dir", None)
    shots = Path(root) / "data" / "apps" / "ok-ww" / "working" / "screenshots" if root else None
    if shots is None or not shots.is_dir():
        return []
    sent_file = Path(eng.state.dir) / f"tacet-shots-{day}.sent"
    try:
        already = set(sent_file.read_text(encoding="utf-8").split())
    except FileNotFoundError:
        already = set()
    except OSError as exc:
        from ark_relay.features import errwatch  # noqa: PLC0415
        log.debug("读取无音区截图已发记录 %s 失败：%s", sent_file.name, exc)
        log.warning("读取无音区截图已发记录失败，本轮暂停补发防重复刷图",
                    exc_info=True, extra=errwatch.no_hold())
        return []
    # Send exactly one: the newest settlement screen of the day not sent yet.
    cands = [p for p in shots.glob("*_tacet_drops_original.png")
             if datetime.fromtimestamp(p.stat().st_mtime, tz=SERVER_TZ).strftime("%Y-%m-%d") == day
             and p.name not in already]
    if not cands:
        return []
    pick = max(cands, key=lambda p: p.stat().st_mtime)
    # The caption says what the picture is; without it the picture is not sent
    # either, and nothing is marked, so a later send of the day tries both again.
    if eng.notifier.send_group(texts.TACET_DROPS, f"{_tacet_caption(eng, day)}。下面是刷完的结算页。"):
        return []
    done = [] if eng.notifier.send_group_image(pick) else [pick.name]
    if done:
        # Mark the earlier captures as handled too: the next report only sends
        # ones captured after this point.
        try:
            atomic_write_text(sent_file, "\n".join(sorted(already | {p.name for p in cands})))
        except OSError:
            log.warning("无音区截图的记账写不下来", exc_info=True)
        log.info("🖼️ 无音区截图已发 %d 张：%s", len(done), "、".join(done))
    return done
