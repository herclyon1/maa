"""Daily activity short of 100 because the waveplates ran out: the evening shift tops it up.

That morning OK-WW started with 98/240 and no backup (he had spent them himself the day
before), spent 80 and stopped (「current stamina: 19 not enough to continue」, 「used all
stamina」): 「累计消耗 180 点结晶波片」 stayed at 80/180 and the points at 80. Upstream's
DailyTask spends what that task still needs (farm_forgery / farm_tacet: must_use = 180 -
used), counting the backup in (BaseWWTask.use_stamina: total = current + back_up), so a
second DailyTask run once the waveplates have come back finishes it.

* morning(): an OK-WW round whose 「每日活跃满 100」 failed after its waveplates ran out, on
  a day with no top-up booked yet and a queue still to come today: the check passes as
  「晚班补」, the top-up is booked for that queue's time and the group hears it once
  (send_group: a notice, not an alarm).
* maybe_run(): from the first idle moment at or after that time OK-WW is dispatched once
  through AUTO-MAS (commands.run_script), tried again RETRY_GAP_S apart up to MAX_TRIES.
* That round is judged like any other, and a booked day is not booked again: short of
  100 once more is the usual 「⚠️ 这一轮没干完」 alarm.
* holding(): from the booked time until the top-up's record lands (or STALE after its
  dispatch) the daily report and the shutdown decision wait for it.
* A top-up that never got to run - not dispatched after MAX_TRIES, no record STALE after
  its dispatch, or the evening never came (still booked the next day) - leaves the day
  short of 100 as well: one 「⚠️ 这一轮没干完」 alarm says so (_alarm).
"""
from __future__ import annotations

import json
import dataclasses
import logging
import math
import re
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

from ark_relay.core import texts
from ark_relay.core.config import SERVER_TZ, atomic_write_text, quarantine_corrupt_file, read_json_loud

log = logging.getLogger("ark.activity")

SCRIPT = "OK-WW"
# 库街区官方国内接口（api.kurobbs.com 已列入国内严格白名单，与 ark-remote/Stamina.swift 协议一致）
KUROBBS_BASE = "https://api.kurobbs.com"
_KURO_CACHE_STALE_S = 600.0
# 兼容英文原句及 zh_CN 归一化后的体力耗尽信号（体力已用尽 -> used all stamina，体力不足 -> not enough stamina）
_STAMINA_OUT = re.compile(r"not enough to continue|used all stamina|not enough stamina")
MAX_TRIES = 3
RETRY_GAP_S = 300
STALE = timedelta(hours=2)
# A record starting up to this long before the dispatch can still be the top-up's: the
# log's first line and the dispatch time come from two clocks (makeup.SLACK).
SLACK = timedelta(minutes=2)


def _file(state_dir, day: str) -> Path:
    return Path(state_dir) / "activity-topup" / f"{day}.json"


def read(state_dir, day: str) -> dict:
    if not state_dir:
        return {}
    f = _file(state_dir, day)
    rec, corrupt = read_json_loud(f, what=f"鸣潮活跃晚班补记录（{day}）", logger=log, expect_type=dict)
    if corrupt:
        # 坏文件不能卡住关机和日报：挪开当作没有记录，隔离不了也照样放行；
        # 这一天的晚班补记录丢了（补没补、报没报都不知道），所以是 WARNING（群里知道）。
        from ark_relay.features import errwatch  # noqa: PLC0415
        moved = quarantine_corrupt_file(f)
        if moved is not None:
            log.debug("鸣潮活跃晚班补记录（%s）损坏，已隔离到 %s", day, moved.name)
            log.warning("鸣潮活跃晚班补记录（%s）损坏，已移走隔离并按没有记录处理（这天的晚班补将跳过且不再补报）", day,
                        extra=errwatch.no_hold())
        else:
            log.warning("鸣潮活跃晚班补记录（%s）损坏且挪不开，按没有记录处理（这天的晚班补将跳过且不再补报）", day,
                        extra=errwatch.no_hold())
        return {}
    return rec if isinstance(rec, dict) else {}


def _write(state_dir, day: str, rec: dict) -> None:
    f = _file(state_dir, day)
    f.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(f, json.dumps(rec, ensure_ascii=False, indent=1))


def _at(s) -> "datetime | None":
    try:
        return datetime.fromisoformat(str(s)).astimezone(SERVER_TZ)
    except (TypeError, ValueError):
        return None


def next_queue_time(automas_dir, after: datetime) -> "datetime | None":
    """The first queue time today later than `after`, on a weekday it fires (plan.schedule)."""
    from ark_relay.core import plan  # noqa: PLC0415
    after = after.astimezone(SERVER_TZ)
    weekday = after.strftime("%A")
    best = None
    for q in plan.schedule(automas_dir):
        for hhmm in q.get("times") or []:
            if weekday not in ((q.get("days") or {}).get(hhmm) or [weekday]):
                continue
            hh, mm = (int(x) for x in hhmm.split(":"))
            at = after.replace(hour=hh, minute=mm, second=0, microsecond=0)
            if at > after and (best is None or at < best):
                best = at
    return best


# 鸣潮国服每日刷新线（北京时间 UTC+8 凌晨 04:00）与允许的最大服务器时钟向前偏移
_WUWA_RESET_HOUR = 4
_KURO_MAX_FUTURE_SKEW = timedelta(minutes=15)


def _safe_int(raw) -> "int | None":
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    try:
        if isinstance(raw, str) and (s := raw.strip()):
            try:
                return int(s)
            except ValueError:
                pass
        val = float(raw)
        return int(val) if math.isfinite(val) else None
    except (TypeError, ValueError):
        return None


def _wuwa_reset_boundary(ref: datetime) -> datetime:
    """计算 ref 所在鸣潮游戏日的最近一次 04:00（北京时间 UTC+8）每日刷新边界。"""
    local = ref.astimezone(SERVER_TZ)
    boundary = local.replace(hour=_WUWA_RESET_HOUR, minute=0, second=0, microsecond=0)
    if local.hour < _WUWA_RESET_HOUR:
        boundary -= timedelta(days=1)
    return boundary


def _parse_server_time(raw) -> "tuple[int | None, datetime | None]":
    """解析库街区 serverTime（兼容秒级与毫秒级时间戳），非法或非有限值返回 (None, None)。"""
    ts = _safe_int(raw)
    if ts is None or ts <= 0:
        return None, None
    sec = ts / 1000.0 if ts >= 10**12 else float(ts)
    try:
        dt = datetime.fromtimestamp(sec, tz=SERVER_TZ)
    except (OSError, OverflowError, ValueError):
        return None, None
    return int(sec), dt


def _widget_usable_for_day(widget: "dict | None", now: datetime, rec=None) -> "tuple[bool, str]":
    """核验库街区小组件快照是否确属当前鸣潮游戏日（>= 今日 04:00 UTC+8 且未超前异常时钟）。

    宁可不误吞、绝不漏补：缺少可信时间戳、早于今日 04:00 刷新线、或记录与当前不在同一游戏日时一律拒用。
    """
    if not isinstance(widget, dict):
        return False, "快照为空"
    now_bj = now.astimezone(SERVER_TZ)
    reset_at = _wuwa_reset_boundary(now_bj)
    rec_at = getattr(rec, "finished", None) or getattr(rec, "started", None) if rec is not None else None
    if isinstance(rec_at, datetime) and _wuwa_reset_boundary(rec_at) != reset_at:
        return False, "历史记录与当前不在同一鸣潮游戏日"
    raw_ts = widget.get("server_time")
    if raw_ts is None:
        raw_ts = widget.get("serverTime")
    _sec, snap_dt = _parse_server_time(raw_ts)
    if snap_dt is None:
        return False, "缺少可信服务器时间戳"
    if isinstance(rec_at, datetime) and snap_dt < rec_at.astimezone(SERVER_TZ):
        return False, "快照早于这趟任务结束"
    if snap_dt < reset_at:
        return False, f"记录时间 {snap_dt:%m-%d %H:%M} 早于今日 04:00 刷新线"
    if snap_dt > now_bj + _KURO_MAX_FUTURE_SKEW:
        return False, f"服务器时间 {snap_dt:%Y-%m-%d %H:%M} 异常超前"
    return True, ""


def _kuro_post(path: str, headers: dict[str, str], form_pairs: list[tuple[str, str]],
               *, timeout: float = 10.0, opener=None):
    """向库街区官方国内接口发起只读表单 POST（统一经 open_domestic_url 白名单护栏）。"""
    from ark_relay.features.needtable import open_domestic_url  # noqa: PLC0415

    hdrs = {
        "source": "android",
        "version": "3.1.3",
        "Content-Type": "application/x-www-form-urlencoded; charset=utf-8",
        **headers,
    }
    body = urllib.parse.urlencode(form_pairs).encode("utf-8")
    req = urllib.request.Request(KUROBBS_BASE + path, data=body, headers=hdrs, method="POST")
    with open_domestic_url(req, timeout=timeout, opener=opener or urllib.request.urlopen) as resp:
        payload = json.loads(resp.read().decode("utf-8", errors="replace"))
    if not isinstance(payload, dict) or not payload.get("success") or payload.get("code") != 200:
        raise ValueError(f"库街区返回不对（状态码 {payload.get('code') if isinstance(payload, dict) else '?'}）")
    data = payload.get("data")
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except ValueError:
            pass
    return data


def fetch_wuwa_widget(
    did: str,
    token: str,
    *,
    role_id: str = "",
    server_id: str = "",
    refresh: bool = False,
    timeout: float = 10.0,
    opener=None,
    now: "datetime | None" = None,
) -> "dict | None":
    """只读查询库街区官方鸣潮小组件（活跃度、结晶波片、备用波片与周常积分）。

    未配齐 `did`/`token`、接口不可达、响应异常、或 `/refresh` 失败后仅剩跨日/缺时间戳旧缓存时
    一律返回 None（绝不抛异常、绝不拿昨日缓存误核销今日活跃度，平滑回落 OK-WW 日志）。
    优先读缓存接口 `/gamer/widget/game3/getData`；仅缓存超 10 分钟、早于今日 04:00 刷新线、缺时间戳
    或显式 `refresh=True` 时尝试 `/gamer/widget/game3/refresh`。
    """
    did_s = str(did or "").strip()
    tok_s = str(token or "").strip()
    if not did_s or not tok_s:
        return None
    now_dt = (now.astimezone(SERVER_TZ) if now is not None else datetime.now(tz=SERVER_TZ))
    reset_at = _wuwa_reset_boundary(now_dt)
    try:
        rid, sid = str(role_id or "").strip(), str(server_id or "").strip()
        if not rid or not sid:
            roles = _kuro_post(
                "/gamer/role/list",
                {"token": tok_s, "devCode": did_s},
                [("gameId", "3")],
                timeout=timeout,
                opener=opener,
            )
            matches = {(str(r.get("roleId") or "").strip(), str(r.get("serverId") or "").strip())
                       for r in (roles if isinstance(roles, list) else [])
                       if isinstance(r, dict) and _safe_int(r.get("gameId")) == 3}
            if len(matches) != 1:
                return None
            rid, sid = matches.pop()
            if not rid or not sid:
                return None
        args = [("gameId", "3"), ("serverId", sid), ("roleId", rid), ("type", "1"), ("sizeType", "1")]
        hdr = {"token": tok_s, "did": did_s}
        widget = _kuro_post("/gamer/widget/game3/getData", hdr, args, timeout=timeout, opener=opener)
        if not isinstance(widget, dict):
            return None
        srv_sec, snap_dt = _parse_server_time(widget.get("serverTime"))
        stale = (
            snap_dt is None
            or snap_dt < reset_at
            or (now_dt.timestamp() - float(srv_sec)) > _KURO_CACHE_STALE_S
        )
        refreshed = False
        if refresh or stale:
            try:
                fresh = _kuro_post("/gamer/widget/game3/refresh", hdr, args, timeout=timeout, opener=opener)
                if isinstance(fresh, dict):
                    widget = fresh
                    refreshed = True
                    srv_sec, snap_dt = _parse_server_time(widget.get("serverTime"))
            except Exception as exc:  # noqa: BLE001 - 刷新接口频控或失败时，仅在原缓存可证属今日有效快照时才采用
                log.info("库街区鸣潮小组件刷新未成功（%s），核验原缓存时效", type(exc).__name__)
        # 防跨日旧缓存误吞晚班补：最终快照必须具备可信的当期游戏日（>= 今日 04:00 UTC+8）服务器时间
        if snap_dt is None or snap_dt < reset_at or snap_dt > now_dt + _KURO_MAX_FUTURE_SKEW:
            log.info(
                "库街区鸣潮小组件快照不可证属今日有效数据（%s），放弃采用，回落 OK-WW 日志",
                snap_dt.strftime("%Y-%m-%d %H:%M") if snap_dt else "缺少 serverTime",
            )
            return None
        if str(widget.get("roleId", rid)) != rid or str(widget.get("serverId", sid)) != sid:
            return None
        out = {"role_id": rid, "server_id": sid, "server_time": srv_sec,
               "snapshot_at": snap_dt.isoformat(), "refreshed": refreshed}
        for dst, src in (("waveplates", "energyData"), ("reserve", "storeEnergyData"),
                         ("activity", "livenessData"), ("weekly", "weeklyData")):
            blk = widget.get(src) if isinstance(widget.get(src), dict) else {}
            out[dst], out[f"{dst}_max"] = _safe_int(blk.get("cur")), _safe_int(blk.get("total"))
        return out
    except Exception as exc:  # noqa: BLE001 - 官方小组件仅作可选交叉核验，不可达时平滑回落
        log.info("库街区鸣潮小组件交叉核验未取到（%s），继续按 OK-WW 日志判定", type(exc).__name__)
        return None


def morning(eng, rec, text: str, checks: list) -> None:
    """Turn a waveplate-short 「每日活跃满 100」 into 「晚班补」 and book the top-up (see above)."""
    from ark_relay.features import outcome  # noqa: PLC0415
    i = next((k for k, c in enumerate(checks) if c.key == outcome.DAILY_ACTIVITY_KEY and not c.ok), None)
    if i is None:
        return
    # 若已配置库街区小组件凭证，先只读交叉核验官服真实活跃度：仅当快照可证实属今日有效数据且已满 100 时核销，否则回落日志。
    k_did = str(getattr(eng.cfg, "kurobbs_did", "") or "").strip()
    k_tok = str(getattr(eng.cfg, "kurobbs_token", "") or "").strip()
    widget = fetch_wuwa_widget(k_did, k_tok) if (k_did and k_tok) else None
    if widget is not None:
        usable, why_skip = _widget_usable_for_day(widget, datetime.now(tz=SERVER_TZ), rec=rec)
        if not usable:
            log.info("库街区鸣潮小组件快照未通过今日时效校验（%s），回落 OK-WW 日志判定", why_skip)
            widget = None
    if widget is not None and (widget.get("activity") or 0) >= (widget.get("activity_max") or 100):
        act_v = widget.get("activity")
        act_m = widget.get("activity_max") or 100
        checks[i] = dataclasses.replace(checks[i], ok=True, detail=f"库街区核验今日活跃已满 {act_v}/{act_m}")
        log.info("库街区小组件核验鸣潮活跃已满（%s/%s，波片 %s/%s），无需晚班补",
                 act_v, act_m, widget.get("waveplates"), widget.get("waveplates_max"))
        return
    # 先走有状态行级中→英归一化，并只在 INFO/DEBUG 记录有效行里匹配体力用尽信号；
    # 严禁对包含 ERROR/WARNING/CRITICAL/堆栈/异常行的整段原文裸扫 _STAMINA_OUT，杜绝报错文案误触发晚班补
    norm_text = outcome.normalize_okww_log(text)
    if not any(_STAMINA_OUT.search(ln) for ln in outcome.iter_okww_info_lines(norm_text)):
        return
    from ark_relay.features.handle import run_day  # noqa: PLC0415
    day = run_day(rec)
    state_dir = eng.cfg.state_dir
    if read(state_dir, day):
        return                          # booked already: this is the top-up or a later round
    due = next_queue_time(eng.cfg.automas_dir, rec.finished or rec.started)
    if due is None:
        log.info("鸣潮活跃没满（%s），今天后面没有排期，补不了，照常报", checks[i].detail)
        return
    points = checks[i].data.get("points", widget.get("activity") if widget else None)
    _write(state_dir, day, {"booked": datetime.now(tz=SERVER_TZ).isoformat(), "run_id": rec.run_id,
                            "points": points, "due": due.isoformat(), "tries": 0, "result": "booked"})
    checks[i] = dataclasses.replace(checks[i], ok=True, detail=(f"{'早班 {0} 分'.format(points) if points is not None else '早班没满'}，波片不够，晚班（北京 {due:%H:%M}）补"))
    send = getattr(eng.notifier, "send_group", None)
    errs = send(texts.ACTIVITY_TOPUP, (f"今天早班鸣潮每日活跃 {'{0} 分'.format(points) if points is not None else '没满 100'}：波片（连备用）不够，「累计消耗 180 点结晶波片」那一项没做完。晚班（北京 {due:%H:%M}）跑完后中继再让鸣潮跑一次每日任务，把波片刷完补满；晚班还没满会再报。")) if send else ["没有群机器人通道"]
    if errs:
        log.warning("鸣潮活跃晚班补：群里那一声没发出去（%s）", "；".join(errs))
    log.info("鸣潮活跃 %s 分没满（波片用完），记下 %s 补", points, f"{due:%H:%M}")


def holding(eng, now: "datetime | None" = None) -> str:
    """Why the report and the power-off wait for the top-up; '' when they need not.

    日报和关机都只问这一处：今天订了还没落地的那一趟要等；昨天派出去、跨过零点
    还没出结果的那一趟也要等（原来只有日报认昨天这条，关机不等，补刷跑到一半被关）。
    """
    now = (now or datetime.now(tz=SERVER_TZ)).astimezone(SERVER_TZ)
    rec = read(eng.cfg.state_dir, now.strftime("%Y-%m-%d"))
    due = _at(rec.get("due"))
    sent = _at(rec.get("dispatched_at"))
    if (rec and due is not None and now >= due and rec.get("result") not in ("landed", "gave_up")
            and (sent is None or now - sent <= STALE)):
        return texts.ACTIVITY_TOPUP_WAIT
    old = read(eng.cfg.state_dir, (now - timedelta(days=1)).strftime("%Y-%m-%d"))
    sent = _at(old.get("dispatched_at"))
    if old.get("result") == "dispatched" and not old.get("alarmed") and sent is not None and now - sent <= STALE:
        return texts.ACTIVITY_TOPUP_WAIT
    return ""


def maybe_run(eng, now: "datetime | None" = None) -> bool:
    """Dispatch today's booked top-up once the queue is idle at or after its time."""
    now = (now or datetime.now(tz=SERVER_TZ)).astimezone(SERVER_TZ)
    day = now.strftime("%Y-%m-%d")
    state_dir = eng.cfg.state_dir
    rec = read(state_dir, day)
    due = _at(rec.get("due"))
    _missed(eng, now)
    if not rec or due is None or now < due or rec.get("result") not in ("booked", "couldnt_run"):
        return False
    if (last := _at(rec.get("dispatched_at"))) is not None and (now - last).total_seconds() < RETRY_GAP_S:
        return False
    from ark_relay.features import makeup, modes  # noqa: PLC0415
    if modes.debug_active(state_dir, now):
        why = "调试模式开着"
    else:
        why = makeup._blocked(eng, now)
    if why:
        if why != getattr(eng, "_activity_wait_note", ""):
            eng._activity_wait_note = why
            log.info("鸣潮活跃晚班补：等着（%s）", why)
        return False
    eng._activity_wait_note = ""
    tries = int(rec.get("tries") or 0) + 1
    rec.update(dispatched_at=now.isoformat(), tries=tries, result="dispatched")
    _write(state_dir, day, rec)          # before the dispatch: a crash after it must not dispatch twice
    try:
        ok, msg = makeup._dispatch(SCRIPT)
    except Exception as exc:  # noqa: BLE001 - a top-up must never take the service down
        ok, msg = False, f"{type(exc).__name__}: {exc}"
    if not ok:
        rec.update(result="couldnt_run" if tries < MAX_TRIES else "gave_up", note=msg)
        _write(state_dir, day, rec)
        log.info("鸣潮活跃晚班补：没派下去（第 %d 次，%s）", tries, msg)
        if rec["result"] == "gave_up":
            _alarm(eng, day, rec, f"晚班派了 {tries} 次都没派下去（{msg}）")
        return False
    from ark_relay.core import engine  # noqa: PLC0415
    engine.forget_scripts_cache()
    log.info("🔁 鸣潮活跃晚班补：再跑一次每日任务 → %s", msg)
    return True


def _alarm(eng, day: str, rec: dict, why: str) -> None:
    """The day stays short of 100 with no top-up round to judge: one alarm, then marked."""
    if rec.get("alarmed"):
        return
    body = (f"鸣潮今天每日活跃 {'{0} 分'.format(rec.get('points')) if rec.get('points') is not None else '没满 100'}，早班波片不够、说好晚班补，但{why}，所以今天没满 100。")
    errs = eng.notifier.send(texts.ROUND_INCOMPLETE, body, alert=True)
    if errs:
        # Not marked: the next look sends it again. INFO here: Notifier.send has already
        # said (ERROR) that nobody received it.
        log.info("鸣潮活跃晚班补没补成，报警没送到（%s），下一轮再报：%s", "；".join(errs), why)
        return
    rec["alarmed"] = datetime.now(tz=SERVER_TZ).isoformat()
    _write(eng.cfg.state_dir, day, rec)
    log.info("鸣潮活跃晚班补没补成，已报：%s", why)


def _missed(eng, now: datetime) -> None:
    """Alarm a top-up that will not run: no record STALE after its dispatch today, or one
    still waiting from yesterday (the evening never came)."""
    today = now.strftime("%Y-%m-%d")
    rec = read(eng.cfg.state_dir, today)
    sent = _at(rec.get("dispatched_at"))
    if rec.get("result") == "dispatched" and sent is not None and now - sent > STALE:
        _alarm(eng, today, rec, f"晚班 {sent:%H:%M} 派下去了，过了两个小时还没有这一趟的记录")
    yday = (now - timedelta(days=1)).strftime("%Y-%m-%d")
    old = read(eng.cfg.state_dir, yday)
    if old.get("result") in ("booked", "couldnt_run", "dispatched"):
        _alarm(eng, yday, old, texts.ACTIVITY_TOPUP_NEVER_RAN)


def on_record(eng, rec) -> None:
    """An OK-WW record that started after today's dispatch is the top-up's: booked as landed.
    Not a transitional one (「游戏更新成功，即将重启任务」): the real record follows it, and booked
    first it took the top-up's place (audit 2026-11-08 B-07)."""
    if rec.script != SCRIPT or getattr(rec, "transitional", False):
        return
    day = rec.started.astimezone(SERVER_TZ).strftime("%Y-%m-%d")
    top = read(eng.cfg.state_dir, day)
    sent = _at(top.get("dispatched_at"))
    if top.get("result") != "dispatched" or sent is None or rec.started < sent - SLACK:
        return
    top.update(result="landed", record=rec.run_id)
    _write(eng.cfg.state_dir, day, top)
    log.info("鸣潮活跃晚班补：这一趟的记录到了（%s）", rec.run_id)


def next_moment(state_dir, now: datetime) -> "tuple[datetime, str] | None":
    """When the loop must wake for the top-up: its time, or a retry after a dispatch that did not take."""
    now = now.astimezone(SERVER_TZ)
    rec = read(state_dir, now.strftime("%Y-%m-%d"))
    due = _at(rec.get("due"))
    if due is None:
        return None
    if rec.get("result") == "booked" and due > now:
        return due, "到点给鸣潮补活跃"
    if rec.get("result") == "couldnt_run" and (last := _at(rec.get("dispatched_at"))) is not None:
        at = last + timedelta(seconds=RETRY_GAP_S)
        if at > now:
            return at, "鸣潮活跃晚班补再派一次"
    return None
