"""What is scheduled to run next, read straight from AUTO-MAS's own config.

next_plan is the 「明日安排」 block at the end of the daily report and on the
phone page. schedule / recent_due_queues / queue_rows / script_dir give the
queues, their times and scripts to the rest of the relay. activity_countdown
reads MAA's event cache.
"""
from __future__ import annotations

import json
import os
import re
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ark_relay.core import mastercfg
from ark_relay.core.config import SERVER_TZ, USER_TZ, atomic_write_text
from ark_relay.core.config import GAME_ZH

log = logging.getLogger("ark.plan")

# The plan is rebuilt on every phone-state publish (phone.state_payload ->
# next_plan), and a WARNING is a group message: a source it cannot read is said
# once per condition (site -> the error last said) and forgotten once that source
# reads again.
_last_error: dict[str, str] = {}


def _say_once(site: str, exc: "BaseException | str", msg: str, *args, exc_info: bool = False) -> None:
    key = exc if isinstance(exc, str) else f"{type(exc).__name__}: {exc}"
    if _last_error.get(site) != key:
        log.warning(msg, *args, exc_info=exc_info)
        _last_error[site] = key

# How long the reminder for an ended event keeps showing. MAA's event cache keeps
# events that ended long ago, so there is a window; the reminder text says how
# much of it is left.
_EXPIRED_REMINDER = timedelta(days=3)

# MaaEnd SanityTaskType values -> the words the plan uses.
_SANITY_USE = {
    "OperatorProgression": "干员经验",
    "WeaponProgression": "武器经验",
    "CrisisDrills": "危机演习",
    "Essence": "精华",
}


def _load(path: Path) -> dict:
    try:
        doc = mastercfg.read(path)
    except (OSError, ValueError) as exc:
        # Read on every engine tick (schedule) and every phone publish (next_plan).
        _say_once(f"load:{path}", exc, "读取 %s 失败: %s", path.name, exc)
        return {}
    _last_error.pop(f"load:{path}", None)
    return doc


def _script_kind(path: str) -> str:
    """Classify a script the AUTO-MAS backend reports (/api/scripts/get, which carries no
    type) by its install path: "MAA" | "MaaEnd" | "OK-WW" | "".

    The display name is whatever the operator typed ("maa明日方舟", "新 MaaEnd
    脚本"), so the install path (set by AUTO-MAS, D:\\ark\\okww and the like) is
    matched instead; the kinds match the script names the collector books. The
    files carry each script's type (mastercfg.TYPE_KIND).
    """
    p = (path or "").lower()
    if "maaend" in p:
        return "MaaEnd"
    if "maa" in p:
        return "MAA"
    # The OK-WW path (D:\ark\okww) contains no "maa".
    if "okww" in p or "ok-ww" in p:
        return "OK-WW"
    return ""


# AUTO-MAS v5.7 task/MAA/AutoProxy.py builds MAA's StagePlan from these, in order.
_STAGE_KEYS = ("Stage", "Stage_1", "Stage_2", "Stage_3", "MedicineNumb")


def _scripts(cfg_dir: Path) -> dict[str, dict]:
    """{script_uid: {name, kind, path, fight, stage_mode, stage_info, annihilation, sanity_use}}

    Scripts and users are found by walking scripts.yaml in its order (opaque uids, the
    kind from each script's type), not by hard-coded ids.
    """
    out: dict[str, dict] = {}
    for inst, node in mastercfg.iter_nodes(_load(cfg_dir / mastercfg.SCRIPTS)):
        uid = str(inst.get("uid"))
        entry = {
            "name": mastercfg.script_name(node) or "?",
            "kind": mastercfg.TYPE_KIND.get(str(inst.get("type") or ""), ""),
            "path": mastercfg.script_path(node),
        }
        for _uid, user in [got] if (got := mastercfg.pick(mastercfg.script_users(inst, node))) else []:
            # The stage and annihilation items sit in their own groups (mastercfg.MOVED).
            info, task = mastercfg.info_view(user), mastercfg.task_view(user)
            # The combat switch: off means no stage is farmed, and the plan says so.
            if "IfFight" in task:
                entry["fight"] = bool(task.get("IfFight"))
            if info.get("StageMode"):
                # Fixed: the stages are these; otherwise StageMode is a
                # plans.yaml uid and the plan table supplies them (_stage_bits).
                entry["stage_mode"] = info["StageMode"]
                entry["stage_info"] = {k: info.get(k) for k in _STAGE_KEYS}
            if info.get("Annihilation"):
                entry["annihilation"] = info["Annihilation"]
            if task.get("SanityTaskType"):
                entry["sanity_use"] = _SANITY_USE.get(
                    task["SanityTaskType"], task["SanityTaskType"]
                )
        out[uid] = entry
    return out


def _hhmm(raw) -> "str | None":
    """A queue time as "HH:MM" on the server clock: AUTO-MAS's UTC ISO time
    ('2000-01-01T01:00:00Z', mastercfg.local_time) or "HH:MM[:SS]"; None when it does
    not read as a time of day."""
    try:
        hh, mm = (int(x) for x in str(mastercfg.local_time(raw, "Time")).split(":")[:2])
    except ValueError:
        return None
    return f"{hh:02d}:{mm:02d}" if 0 <= hh < 24 and 0 <= mm < 60 else None


# AUTO-MAS's weekday names (calendar.day_name under the C locale), the values of
# TimeSet.Info.Days and QueueItem.Schedule.Days; both default to all seven.
_WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


def _days(raw) -> tuple[str, ...]:
    if not isinstance(raw, list):
        return _WEEKDAYS
    return tuple(d for d in _WEEKDAYS if d in {str(x) for x in raw})


def _queues(cfg_dir: Path) -> list[dict]:
    """The timed queues, as AUTO-MAS v5.7 schedules them (app/core/timer.py
    _due_timed_slots, app/core/task_manager.py _queue_script_entries):

    * a cycle queue (Info.CycleEnabled) ignores its timed settings: left out;
    * each time fires only on its TimeSet's Info.Days ("days": {time: weekdays});
    * an item runs only on its own Schedule.Days ("entries": [(script id,
      weekdays)]); an item whose ScriptId is "-" (none picked) is not a script.
    """
    out = []
    bad_now: set[str] = set()
    for inst, node in mastercfg.iter_nodes(_load(cfg_dir / mastercfg.QUEUES)):
        info = node.get("Info") or {}
        times = []
        days: dict[str, tuple[str, ...]] = {}
        for _, t in mastercfg.iter_nodes(node.get("TimeSet")):
            ti = t.get("Info") or {}
            if not (ti.get("Enabled") and ti.get("Time")):
                continue
            # Every reader of these times (the overrun alarm, the
            # don't-power-off-mid-queue guard, the plan) parses "HH:MM";
            # a time that is not is skipped, and said once.
            if (hhmm := _hhmm(ti["Time"])) is not None:
                if hhmm not in days:
                    times.append(hhmm)
                days[hhmm] = _days([*days.get(hhmm, ()), *_days(ti.get("Days"))])
                continue
            site = f"time:{info.get('Name') or inst.get('uid')}:{ti['Time']}"
            bad_now.add(site)
            if site not in _last_error:
                log.warning("队列 %s 的定时「%s」认不出是几点几分，这个时刻不看超时、不防关机",
                            info.get("Name") or "?", ti["Time"])
                _last_error[site] = "unparsable"
        entries = [(sid, _days((q.get("Schedule") or {}).get("Days")))
                   for _, q in mastercfg.iter_nodes(node.get("QueueItem"))
                   if (sid := str((q.get("Info") or {}).get("ScriptId") or "").strip()) and sid != "-"]
        if info.get("TimeEnabled") and times and not info.get("CycleEnabled"):
            out.append({"uid": inst.get("uid"), "name": info.get("Name") or "?", "times": sorted(times),
                        "days": days, "after": info.get("AfterAccomplish"),
                        "items": [sid for sid, _ in entries], "entries": entries})
    for site in [k for k in _last_error if k.startswith("time:") and k not in bad_now]:
        _last_error.pop(site, None)
    out.sort(key=lambda q: q["times"][0])
    return out


def runs_at(q: dict, hhmm: str, when) -> list[str]:
    """Script ids queue `q` (from schedule) runs when its time `hhmm` comes up on
    `when`'s day (server clock): [] when that time does not fire that weekday or
    every item sits that weekday out."""
    day = _WEEKDAYS[when.weekday()]
    if day not in (q.get("days") or {}).get(hhmm, _WEEKDAYS):
        return []
    return [sid for sid, d in q.get("entries", [(s, _WEEKDAYS) for s in q.get("items", [])])
            if day in d]


def _startup_runs(info: dict) -> "bool | None":
    """Whether AUTO-MAS runs the queue when it starts: StartUpMode (Never / Always /
    DailyFirst, models/config.py) is not Never. None when it is not there."""
    mode = info.get("StartUpMode")
    return mode != "Never" if isinstance(mode, str) else None


def queue_rows(automas_dir) -> list[dict]:
    """Every queue as the phone state lists it: {"名", "定时", "开机跑", "脚本", "时刻"}.

    Read from the same queues.yaml / scripts.yaml next_plan reads (not
    from the AUTO-MAS backend, which snapshot.read skips once power-off is
    issued), so the queue list and the plan text in one state agree."""
    if not automas_dir:
        return []
    cfg_dir = Path(automas_dir) / "config"
    names = {uid: s["name"] for uid, s in _scripts(cfg_dir).items()}
    out = []
    for _, node in mastercfg.iter_nodes(_load(cfg_dir / mastercfg.QUEUES)):
        info = node.get("Info") or {}
        sids = [str((q.get("Info") or {}).get("ScriptId")) for _, q in mastercfg.iter_nodes(node.get("QueueItem"))]
        # A queue's enabled start times ("HH:MM"), kept whether or not the timer is on (App review 10-14).
        qtimes = sorted({h for _, t in mastercfg.iter_nodes(node.get("TimeSet"))
                         if (ti := t.get("Info") or {}).get("Enabled") and ti.get("Time")
                         and (h := _hhmm(ti["Time"])) is not None})
        out.append({"名": str(info.get("Name") or "?"), "定时": info.get("TimeEnabled"),
                    "开机跑": _startup_runs(info), "脚本": [names[s] for s in sids if s in names], "时刻": qtimes})
    return out


def schedule(automas_dir: Path | None) -> list[dict]:
    """[{name, times, items}] straight from AUTO-MAS's own queue config.
    Read rather than hard-coded, so a queue time changed in AUTO-MAS is the time
    the relay watches.
    """
    cfg_dir = Path(automas_dir) / "config" if automas_dir else None
    return _queues(cfg_dir) if cfg_dir and cfg_dir.is_dir() else []


# ok.po path -> (mtime_ns, its table): a table read once is kept until the file changes.
_OKWW_PO_CACHE: dict[str, tuple[int, dict[str, str]]] = {}


def _okww_zh(okww_dir: Path | None) -> dict[str, str]:
    """OK-WW's own official Simplified Chinese translation table (msgid -> msgstr),
    from its ok.po. Reports carry no English task names, and no translation is
    made up here. Cached per file until it changes; a file that cannot be read is
    said (once) and not cached, so the next read tries again.
    """
    if not okww_dir:
        return {}
    po = (Path(okww_dir) / "data" / "apps" / "ok-ww" / "working"
          / "i18n" / "zh_CN" / "LC_MESSAGES" / "ok.po")
    try:
        mtime = po.stat().st_mtime_ns
        hit = _OKWW_PO_CACHE.get(str(po))
        if hit and hit[0] == mtime:
            return hit[1]
        text = po.read_text(encoding="utf-8-sig", errors="replace")
    except OSError as exc:
        _say_once("okww_po", exc, "读不到 OK-WW 自己的中文翻译 ok.po（%s），鸣潮的选项这次只能显示英文", exc)
        return {}
    _last_error.pop("okww_po", None)
    # 统一复用 outcome.po_pairs（polib 主路径 + 条目边界对齐的纯标准库降级兜底），保持两处解析 100% 一致
    from ark_relay.features.outcome import po_pairs  # noqa: PLC0415
    table = dict(po_pairs(text))
    _OKWW_PO_CACHE[str(po)] = (mtime, table)
    return table


# The key for the 「刷满所有梦魇巢穴」 entry in OK-WW's additional-task list. The
# nest line uses it to write 「刷到打满」 and the additional-task line drops it.
_NEST_FULL = "Auto Farm all Nightmare Nest"


def _okww_farm_bit(daily: dict, zh: dict[str, str]) -> str:
    """The stamina line: which instance tomorrow's stamina goes into, and what it
    yields. "" means the line is omitted.
    """
    from ark_relay.features import outcome as collector_okww  # noqa: PLC0415 - reuse of the forgery name table, kept in one place
    # The hand-set "no stamina farm" flag wins over every configured value: the
    # patched OK-WW skips stamina entirely while it is there.
    from ark_relay.core.config import boss_material_target, no_stamina_farm, no_tacet_farm  # noqa: PLC0415
    if no_stamina_farm():
        return "⚠️ 今天不刷体力：「不刷体力」的开关开着，波片会一直涨到上限。关掉这个开关才恢复"
    which = daily.get("Which to Farm") or ""
    if which == "Tacet Suppression":
        if bm := boss_material_target():
            return f"体力刷 强敌·{bm['target']}{bm['row']}（刷满即停，无音区已关）"
        if no_tacet_farm():
            return "⚠️ 无音区刷取已关闭：老无音区不刷，波片先留着等定新目标"
    # Forgery and tacet names come from the shared tables (wuwa_forgery /
    # wuwa_tacet), always 1-based like the in-game F2 list.
    from ark_relay.core.wuwa_tables import wuwa_forgery, wuwa_tacet  # noqa: PLC0415 - avoids an import cycle
    # The index key is "Which <which> to Farm" for both.
    if (table := {"Forgery Challenge": wuwa_forgery, "Tacet Suppression": wuwa_tacet}.get(which)):
        idx = int(daily.get(f"Which {which} to Farm") or 1)
        return f"体力刷 {table.label(idx)}，出 {table.reward(idx)}"
    if which == "Simulation Challenge":
        tgt = str(daily.get("Material Selection") or "")
        tgt_zh = collector_okww._SIM_ZH.get(tgt, zh.get(tgt, tgt))
        return f"体力刷 模拟领域·{tgt_zh}" if tgt_zh else "体力刷 模拟领域"
    if which:
        return f"体力刷 {zh.get(which, which)}"
    return ""


def _okww_nest_bit(daily: dict, nest: dict, adds: list[str],
                   zh: dict[str, str]) -> str:
    """The tacet nest line: which spots get fought, and how far. "" means the line
    is omitted.

    Three config keys decide it: the farm-to-full entry in the additional-task
    list, the daily-echo checkbox in the daily task, and the nest task's own spot
    range.
    """
    nest_label = zh.get("Tacet Discord Nest", "残像聚落")
    # The 「自动刷所有梦魇巢穴」 entry only decides between farming to full and
    # stopping after one echo; the spots farmed come from the nest task's own
    # options. So it is folded into this line, not listed as an additional task.
    scope = (nest.get("Only Farm These Nests") or "").strip()
    # 「Only Farm These Nests」仅由中继的 OK-WW 覆盖补丁读取：
    # 补丁未贴上时直推企微群报警，日报严格省略该项，绝不把「⚠️ 补丁没贴上」塞进日报。
    from ark_relay.features.okww_overlay import nest_patch_present  # noqa: PLC0415
    patched = nest_patch_present(os.environ.get("ARK_OKWW_DIR"))
    if scope and patched is False:
        _say_once("nest_patch", scope,
                  "鸣潮残像聚落本该只打%s，但巢穴补丁没贴上，这一轮不会刷巢穴", scope)
        return ""
    if scope and patched is True:
        _last_error.pop("nest_patch", None)
    where = f"只打{scope}" if scope else "全部点位"
    if _NEST_FULL in adds:
        return f"{nest_label} {where}，刷到打满"
    if daily.get("Farm Nightmare Nest for Daily Echo"):
        return f"{nest_label} {where}，只取一个每日声骸就停"
    if scope:
        return f"{nest_label} {where}（未满才打）"
    return ""


def _okww_extra_bit(cfg_dir: Path, adds: list[str], zh: dict[str, str]) -> str:
    """The additional-task line. "" means the line is omitted.

    Reads FarmEchoTask.json and the relay's weekly-boss bookkeeping to tell
    whether the 「传送刷 4C 声骸」 entry farms echoes or is used by the
    weekly-boss patch.
    """
    # 「Teleport and Farm 4C Echo」 is used by the weekly-boss patch: when
    # FarmEchoTask's Teleport to Boss = Weekly Challenge it collects the weekly
    # boss reward rather than farming echoes, so the line names the weekly boss.
    farm_f = cfg_dir / "FarmEchoTask.json"
    unreadable = False
    try:
        farm_cfg = json.loads(farm_f.read_text(encoding="utf-8")) if farm_f.is_file() else {}
        _last_error.pop("farm", None)
    except (OSError, ValueError) as exc:
        # 配置文件读不到时直推企微群报警，日报严格省略该项（绝不往日报写「读不到」）。
        _say_once("farm", exc, "鸣潮 FarmEchoTask.json 读不到（%s），明日安排已省略周本/4C 设置项",
                  exc)
        farm_cfg, unreadable = {}, True
    weekly = str(farm_cfg.get("Teleport to Boss") or "") == "Weekly Challenge"
    rest = []
    for a in adds:
        if a == _NEST_FULL:
            continue
        if a == "Teleport and Farm 4C Echo" and unreadable:
            # 日报严格白名单：读不到的周本/4C 配置直接省略，异常已由上方 _say_once 推企微群。
            continue
        elif a == "Teleport and Farm 4C Echo" and weekly:
            lvl = str(farm_cfg.get("Boss Level") or "")
            idx = int(farm_cfg.get("Which Weekly Boss to Teleport") or 1)
            done, nm = _weekly_boss_state()
            if done is None:
                # 周本打满进度读不到时直推企微群报警，日报严格省略该项（绝不写「读不到」）。
                if "weekly_boss" not in _last_error:
                    _say_once("weekly_boss", "none", "周本本周打满进度读不到，明日安排已省略周本项")
                continue
            label = f"周本 {nm or f'战歌重奏第 {idx} 个'}" + (f"（{lvl} 级）" if lvl else "")
            # Once the week's quota is full the line says it will not be fought.
            rest.append(label + ("，本周已打满，明天不打" if done else "，明天会打"))
        else:
            rest.append(zh.get(str(a), str(a)))
    if rest:
        shown = "、".join(rest[:2])
        if len(rest) > 2:
            shown += f" 等 {len(rest)} 项"
        return "附加 " + shown
    # No additional tasks: no line at all.
    return ""


def _okww_plan_bits(automas_dir: Path | None,
                    okww_dir: Path | None = None) -> list[str]:
    """What OK-WW will farm tomorrow, read from the master config that takes
    effect (mastercfg.okww_file: `<automas>/data/<script id>/Default/ConfigFile/`,
    copied wholesale to OK-WW before each run), with the quick-config overrides on top.
    """
    daily_f = mastercfg.okww_file(automas_dir, "DailyTask.json") if automas_dir else None
    if daily_f is None:
        return []
    d = daily_f.parent
    try:
        daily = json.loads(daily_f.read_text(encoding="utf-8"))
        nest_f = d / "NightmareNestTask.json"
        nest = (json.loads(nest_f.read_text(encoding="utf-8"))
                if nest_f.is_file() else {})
        _last_error.pop(f"okww_cfg:{d}", None)
    except (OSError, ValueError) as exc:
        _say_once(f"okww_cfg:{d}", exc, "鸣潮配置文件读不到（%s）：%s", d, exc)
        return []
    # Quick config overrides the corresponding master keys with Task.* from
    # the AUTO-MAS user config, so the master's values are not the ones that run.
    quick = _okww_quick_overrides(automas_dir)
    if isinstance(quick, dict):
        daily = {**daily, **quick}

    zh = _okww_zh(okww_dir)
    adds = [str(a) for a in (daily.get(
        "Additional Tasks to Run After Daily Task") or [])]
    # 快速配置读不到时已由 _okww_quick_overrides 推企微群报警；日报严格省略附加任务项，绝不写「附加任务读不到」。
    extra = ("" if quick is _UNREADABLE
             else _okww_extra_bit(d, adds, zh))
    return [b for b in (_okww_farm_bit(daily, zh),
                        _okww_nest_bit(daily, nest, adds, zh),
                        extra) if b]


def _weekly_boss_state() -> "tuple[bool | None, str]":
    """(quota full this week?, boss name) - reads the relay's own weekly-boss
    bookkeeping (the weeklyboss module). None: it could not be read, which is
    neither 「明天会打」 nor 「本周已打满」."""
    try:
        from ark_relay.features.weeklyboss import WeeklyBossGate  # noqa: PLC0415
        state = Path(os.environ.get("ARK_STATE_DIR", "./ark-state"))
        v = WeeklyBossGate(state).settings()
    except Exception as exc:  # noqa: BLE001
        _say_once("weekly_boss", exc, "周本记账读不到（%s），明日安排已省略周本项", exc,
                  exc_info=True)
        return None, ""
    _last_error.pop("weekly_boss", None)
    return bool(v.get("本周已打")), str(v.get("名字") or "")


# _okww_quick_overrides: scripts.yaml exists but cannot be read, so it is
# unknown whether quick config is on.
_UNREADABLE = object()


def _okww_quick_overrides(automas_dir: Path | None) -> "dict | None | object":
    """The keys AUTO-MAS's 「快速配置」 (quick config) actually pushes to OK-WW.

    None means quick config is off (the master config takes effect as written).
    _UNREADABLE means scripts.yaml could not be read.
    The key mapping is copied from `app/task/Okww/AutoProxy.py`; when that
    changes, this has to change with it.
    """
    if not automas_dir:
        return None
    f = Path(automas_dir) / "config" / mastercfg.SCRIPTS
    if not f.is_file():
        return None
    try:
        root = mastercfg.read(f)
    except (OSError, ValueError) as exc:
        _say_once("quick", exc, "AUTO-MAS 的 scripts.yaml 读不到（%s），明日安排已省略鸣潮附加任务", exc)
        return _UNREADABLE
    _last_error.pop("quick", None)
    mapping = {
        "WhichToFarm": "Which to Farm",
        "WhichTacetSuppressionToFarm": "Which Tacet Suppression to Farm",
        "WhichForgeryChallengeToFarm": "Which Forgery Challenge to Farm",
        "MaterialSelection": "Material Selection",
        "FarmNightmareNestForDailyEcho": "Farm Nightmare Nest for Daily Echo",
        "AdditionalTasks": "Additional Tasks to Run After Daily Task",
    }
    for inst, script in mastercfg.iter_nodes(root):
        if inst.get("type") != "OkwwConfig":
            continue
        for user in mastercfg.script_users(inst, script).values():
            # 经 info_view 读取，兼容 v5.10 插件适配器仅含小写 info.if_quick_config 的账号条目
            if not mastercfg.info_view(user).get("IfQuickConfig"):
                continue
            task = mastercfg.task_view(user)
            return {dst: task[src] for src, dst in mapping.items()
                    if src in task}
    return None


def _maaend_extra_bits(automas_dir, maaend_dir: Path | None, when) -> list[str]:
    """What the MaaEnd round runs besides the dailies - for now, only AutoCollect.

    AutoCollect runs only on its selected weekdays and takes about half an hour,
    so the plan says whether tomorrow is one of them. Read from the master copy:
    phone edits land there, and AUTO-MAS copies it over MaaEnd's own file before
    each run, so MaaEnd's file lags one run behind. With no AutoCollectSchedule
    saved, MaaEnd uses the option's default_case from its definition.
    """
    f = mastercfg.maaend_master(automas_dir) if automas_dir else None
    if not f or not f.is_file():
        return []
    try:
        d = json.loads(f.read_text(encoding="utf-8", errors="replace"))
        _last_error.pop(f"maaend_master:{f}", None)
    except (OSError, ValueError) as exc:
        _say_once(f"maaend_master:{f}", exc, "终末地主配置读不到（%s）：%s", f.name, exc)
        return []
    days = {name: i for i, name in enumerate(_WEEKDAYS)}
    zh = "一二三四五六日"
    # The AUTO-MAS instance, found the one way mastercfg finds it.
    inst = mastercfg._maaend_instance(d)
    for t in inst.get("tasks") or []:
        if t.get("taskName") != "AutoCollect" or not t.get("enabled"):
            continue
        opts = (t.get("optionValues") or {}).get("AutoCollectSchedule")
        if opts is None:
            defs = mastercfg._maaend_defs(maaend_dir)[0] if maaend_dir else {}
            names = (defs.get("AutoCollectSchedule") or {}).get("default_case") or []
        else:
            names = opts.get("caseNames") or []
        picked = sorted(days[n.replace("AutoCollectSchedule", "")]
                        for n in names
                        if n.replace("AutoCollectSchedule", "") in days)
        if not picked:
            return []
        label = "周" + "、".join(zh[i] for i in picked)
        routes = _collect_route_count(t.get("optionValues") or {},
                                      mastercfg._maaend_defs(maaend_dir)[0] if maaend_dir else {})
        if when.weekday() in picked:
            return [f"⏳ 先跑自动采集（{routes} 条路线，上次实测 33 分钟）"]
        return [f"自动采集仅 {label} 跑"]
    return []


def _annihilation_done_tomorrow(automas_dir) -> "bool | None":
    """检查明天是否跳过剿灭（读取 AUTO-MAS 记录的 Data.AnnihilationCompletedWeek）：
    读不到或抛异常时经 _say_once 直推企微群报警并返回 None，日报严格省略该项（绝不写「读不到」）。
    """
    from ark_relay.features.annihilation import WeeklyGate  # noqa: PLC0415
    tomorrow_noon = _tomorrow().replace(hour=12, minute=0, second=0, microsecond=0)
    try:
        done = WeeklyGate(None, automas_dir).settings(tomorrow_noon)["本周已完成"]
    except Exception as exc:  # noqa: BLE001
        _say_once("annihilation", exc, "剿灭本周进度读不到，明日安排已省略剿灭项",
                  exc_info=True)
        return None
    if done is None:
        _say_once("annihilation", "none", "剿灭本周进度读不到，明日安排已省略剿灭项")
        return None
    _last_error.pop("annihilation", None)
    return bool(done)


def _collect_route_count(ov: dict, defs: "dict | None" = None) -> int:
    """Routes the gathering task will walk, from the master's option values.

    每个区域的勾选清单（AutoCollect<区域><Rare|Common><Routes|Items>，10-29 起 MaaEnd
    改成按采集物勾选）只在该区域开关没关时算。路线数按 MaaEnd 自己的选项定义数：
    勾中的每一项打开哪些「…Start」路线起点节点，去重后就是要走的路线（两样采集物
    同走一条线只算一条）。装好的定义里没有这个键（旧键残留）不算；定义读不到时每个勾选项算一条。
    """
    defs = defs or {}
    starts: set = set()
    plain = 0
    for key, val in ov.items():
        m = re.fullmatch(r"AutoCollect(\w+?)(?:Rare|Common)(?:Routes|Items)", key)
        if not m or (defs and key not in defs):
            continue
        switch = ov.get(f"AutoCollect{m.group(1)}")
        if isinstance(switch, dict) and switch.get("value") is False:
            continue
        cases = {c.get("name"): c for c in (defs.get(key) or {}).get("cases") or [] if isinstance(c, dict)}
        for name in (val or {}).get("caseNames") or []:
            override = (cases.get(name) or {}).get("pipeline_override") or {}
            nodes = {n for n, o in override.items() if n.endswith("Start") and isinstance(o, dict) and o.get("enabled")}
            if nodes:
                starts |= nodes
            else:
                plain += 1
    return len(starts) + plain


def _tomorrow():
    """Tomorrow in the server timezone. The plan is about that day, not today."""
    return datetime.now(SERVER_TZ) + timedelta(days=1)


# The plan shows game names, not tool names.
_GAME_OF = GAME_ZH                 # features/run/runwatch.py reads plan._GAME_OF


def maintenance_lines(day) -> list[str]:
    """Server-maintenance notices for `day`, for tomorrow's plan."""
    try:
        from ark_relay.features import maintenance  # noqa: PLC0415
        at = datetime(day.year, day.month, day.day, 8, 46, tzinfo=SERVER_TZ)
        unread: list[str] = []
        wins = maintenance.today(at, failed=unread)
    except Exception as exc:  # noqa: BLE001
        # A site that did not answer is WARNed inside maintenance.today; this is
        # anything else, and without it the plan reads as "no maintenance".
        _say_once("maintenance", exc, "明日安排的停服维护那一行没算出来，这次不写", exc_info=True)
        return []
    _last_error.pop("maintenance", None)
    tomorrow_user = (datetime.now(tz=USER_TZ) + timedelta(days=1)).date()
    lines = []
    for game, (start, end, _why) in wins.items():
        su, eu = start.astimezone(USER_TZ), end.astimezone(USER_TZ)
        when_s = "明天" if su.date() == tomorrow_user else f"{su:%m-%d}"
        lines.append(f"⚠️ {game} {when_s} {su:%H:%M}–{eu:%H:%M} 停服维护："
                     f"这一班先跳过它，跑完就更新它，{eu:%H:%M} 开服后单独补跑")
    # 日报严格白名单：未读到维护公告的游戏绝不往日报塞「公告没读到」警告（拉取失败已由 maintenance.today 直推企微群）。
    return lines


# The annihilation field's values are an English enum (Annihilation /
# Chernobog@Annihilation, ...); the Chinese names exist only inside the AUTO-MAS
# frontend bundle (resources/app.asar), read here.
_LABEL_PAIR = re.compile(
    r'label\s*:\s*"([^"]{1,40})"\s*,\s*value\s*:\s*"([^"]{1,60})"')


def _asar_value_labels(automas_dir, state_dir) -> dict:
    """`{English value: Chinese name}`, extracted from the frontend bundle and
    cached by size + mtime."""
    if not automas_dir:
        return {}
    asar = Path(automas_dir) / "resources" / "app.asar"
    try:
        st = asar.stat()
    except OSError as exc:
        _say_once("asar", exc, "找不到 app.asar，剿灭那一项会留下英文取值")
        return {}
    _last_error.pop("asar", None)
    stamp = f"{st.st_size}-{int(st.st_mtime)}"
    # A cache of derived data, rebuilt when lost; a file of its own, not state.json.
    cache = Path(state_dir) / "asar-labels.json"
    try:
        got = json.loads(cache.read_text(encoding="utf-8"))
        if got.get("stamp") == stamp:
            return got.get("map") or {}
    except (OSError, json.JSONDecodeError):
        pass
    try:
        text = asar.read_bytes().decode("utf-8", "replace")
    except OSError as exc:
        _say_once("asar_read", exc, "读不了 app.asar", exc_info=True)
        return {}
    _last_error.pop("asar_read", None)
    out: dict = {}
    for label, value in _LABEL_PAIR.findall(text):
        if any("\u4e00" <= ch <= "\u9fff" for ch in label):
            out.setdefault(value, label)
    try:
        atomic_write_text(cache, json.dumps({"stamp": stamp, "map": out},
                                            ensure_ascii=False))
    except OSError:
        pass
    return out


# queues.yaml Info.AfterAccomplish (AUTO-MAS models/config.py), labels from
# its frontend i18n/locales/zh-CN.ts queue.action. NoAction says nothing.
_AFTER_ZH = {"Shutdown": "关机", "ShutdownForce": "强制关机", "Reboot": "重启",
             "Hibernate": "休眠", "Sleep": "睡眠", "KillSelf": "退出 AUTO-MAS",
             "Logoff": "注销"}


def next_plan(automas_dir: Path | None) -> str:
    """Human-readable summary of what will run next. '' if it cannot be read."""
    return render_plan(plan_blocks(automas_dir))


def render_plan(pb: dict) -> str:
    """plan_blocks 渲染成文字：日报和手机页的文字与结构化版本出自同一份。"""
    if not pb["read"]:
        return ""
    lines = ["📅 明日安排", *pb["maintenance"]]
    for b in pb["blocks"]:
        lines += [f"🕘 {t['time']}　东京 {t['tokyo']}" for t in b["times"]]
        for g in b["games"]:
            # One thing per line: a phone wraps one long line into several.
            lines.append(f"▸ {g['name']}")
            lines += [f"　{h}" for h in g["hints"]]
        if b["after"]:
            lines.append(f"⏻ {b['after']}")
        lines.append("")
    return "\n".join(lines)


def plan_blocks(automas_dir: Path | None) -> dict:
    """明日安排的结构化版本（state.json 的 plan_blocks，手机 App 直接用，不再从文字反解析）：

    {"read": 读到了队列没有, "maintenance": [维护公告行],
     "blocks": [{"queue": 队列名, "times": [{"time": 机器时刻, "tokyo": 东京时刻}],
                 "games": [{"script": MAA/MaaEnd/OK-WW, "name": 游戏名, "hints": [每行一项]}],
                 "after": "跑完自动关机" 之类，没有是空串}]}
    """
    out: dict = {"read": False, "maintenance": [], "blocks": []}
    if not automas_dir:
        return out
    cfg_dir = Path(automas_dir) / "config"
    if not cfg_dir.is_dir():
        _say_once("cfg_dir", str(cfg_dir), "找不到 AUTO-MAS 配置目录: %s", cfg_dir)
        return out
    _last_error.pop("cfg_dir", None)

    scripts, queues = _scripts(cfg_dir), _queues(cfg_dir)
    if not queues:
        return out

    out["read"] = True
    out["maintenance"] = maintenance_lines((datetime.now(tz=SERVER_TZ) + timedelta(days=1)).date())
    tomorrow = _tomorrow()
    tz_shift = int((USER_TZ.utcoffset(None) - SERVER_TZ.utcoffset(None)).total_seconds() // 3600)
    for q in queues:
        times = [t for t in q["times"] if runs_at(q, t, tomorrow)]
        if not times:
            continue
        running = {uid for t in times for uid in runs_at(q, t, tomorrow)}
        block = {"queue": q["name"], "times": [], "games": [], "after": ""}
        out["blocks"].append(block)
        for t in times:
            try:
                hh, mm = (int(x) for x in t.split(":"))
                tokyo = f"{(hh + tz_shift) % 24:02d}:{mm:02d}"
            except ValueError:
                tokyo = ""
            block["times"].append({"time": t, "tokyo": tokyo})
        for uid in [u for u in q["items"] if u in running]:
            s = scripts.get(uid) or {}
            bits = []
            if s.get("fight") is False:
                # Combat off: no stage is farmed tomorrow.
                bits.append("不刷关卡（只做日常）")
            elif mode := s.get("stage_mode"):
                # StageMode "Fixed" takes Stage/Stage_1..3/MedicineNumb from user settings;
                # otherwise it is a plans.yaml uid ("ALL" or weekday row when Mode == "Weekly").
                info, how = s.get("stage_info") or {}, "固定"
                if mode != "Fixed":
                    node = {str(e.get("uid")): n for e, n in mastercfg.iter_nodes(_load(cfg_dir / mastercfg.PLANS))}.get(mode)
                    if not isinstance(node, dict):
                        # 找不到计划表时直推企微群报警，日报严格省略理智关卡项（绝不写「读不到计划表」）。
                        _say_once("plan_table", mode, "MAA 计划表 %s 在 plans.yaml 里找不到，明日安排已省略理智关卡项", mode)
                        info = None
                    else:
                        _last_error.pop("plan_table", None)
                        pinfo = mastercfg.group_dict(node, "Info")
                        day = _WEEKDAYS[tomorrow.weekday()] if mastercfg.field_get(pinfo, "Mode") == "Weekly" else "ALL"
                        raw_row = mastercfg.group_dict(node, day) or mastercfg.group_dict(node, "ALL")
                        info = {k: mastercfg.field_get(raw_row, k) for k in _STAGE_KEYS if mastercfg.field_has(raw_row, k)}
                        how = f"计划表「{mastercfg.field_get(pinfo, 'Name') or '?'}」"
                if info is not None:
                    stages = ["当前/上次关卡" if v == "*" else str(v)
                              for v in (info.get(k, "-") for k in _STAGE_KEYS[:4]) if v not in ("-", None, "")]
                    bits.append((f"理智 {stages[0]}（{how}）" + ("，打不了依次换 " + "、".join(stages[1:]) if len(stages) > 1 else ""))
                                if stages else f"理智 没设关卡（{how}）")
                    if (med := info.get("MedicineNumb")) is not None:
                        bits.append("不吃理智药" if int(med) <= 0 else f"理智药最多 {med} 个")
            if (anni := s.get("annihilation")):
                # "Close" is a switch closed by hand: nothing reopens it since the
                # relay stopped closing it weekly (hand-over item 13). Otherwise
                # AUTO-MAS skips the pass once its record says the week is done.
                # The values are an English enum; the Chinese names come from the
                # AUTO-MAS frontend bundle.
                zh = {}
                try:
                    zh = _asar_value_labels(automas_dir, Path(os.environ.get("ARK_STATE_DIR", "./ark-state")))
                    _last_error.pop("asar_labels", None)
                except Exception as exc:  # noqa: BLE001
                    _say_once("asar_labels", exc, "调度程序中文标签读不出来，明日安排部分选项暂按英文显示")
                if anni == "Close":
                    bits.append("剿灭 关闭")
                elif (done := _annihilation_done_tomorrow(automas_dir)) is None:
                    # 剿灭本周打满状态读不到：已由 _annihilation_done_tomorrow 推企微群（兜底防单测直返 None），日报严格省略。
                    if "annihilation" not in _last_error:
                        _say_once("annihilation", "none", "剿灭本周进度读不到，明日安排已省略剿灭项")
                else:
                    bits.append("剿灭 本周已打满，跳过" if done else f"剿灭 {zh.get(anni, anni)}")
            if s.get("kind") == "MaaEnd":
                # 读取终末地明日理智计划与自动采集安排：读不懂的异常页签直推企微群，日报仅保留正常白名单项。
                from ark_relay.features import sanity_plan  # noqa: PLC0415 - avoids a cycle
                sp = sanity_plan.read(automas_dir, when=tomorrow, maaend_dir=s.get("path"))
                if sp.get("understood") is False:
                    bad = "；".join(d.get("label") or d.get("tab") or "未知页签"
                                   for d in (sp.get("tasks") or [sp]) if not d.get("understood", True))
                    _say_once("maaend_sanity_plan", bad, "终末地理智计划配置读不懂（%s），明日安排已省略异常项", bad)
                    if good := [d.get("label") for d in (sp.get("tasks") or []) if d.get("understood", True) and d.get("label")]:
                        bits.append("理智用于 " + "，用完再 ".join(good))
                else:
                    _last_error.pop("maaend_sanity_plan", None)
                    if label := sp.get("label"):
                        bits.append(f"理智用于 {label}" if sp.get("enabled", True) else label)
                bits += _maaend_extra_bits(automas_dir, s.get("path"), tomorrow)
            elif s.get("sanity_use"):
                bits.append(f"理智用于 {s['sanity_use']}")
            if s.get("kind") == "OK-WW":
                bits += _okww_plan_bits(automas_dir, s.get("path"))
            if s.get("kind") == "MAA":
                if bits:
                    _last_error.pop(f"maa_stage:{uid}", None)
                elif s.get("fight") is not False and not s.get("stage_mode") and not s.get("annihilation"):
                    # 明日方舟关卡设置读不到：直推企微群报警，日报严格省略该项（绝不写「读不到关卡设置」）。
                    _say_once(f"maa_stage:{uid}", "missing",
                              "明日方舟关卡设置读不到（脚本 %s），明日安排已省略该项", s.get("name") or uid)
            game = _GAME_OF.get(str(s.get("kind") or ""), "")
            block["games"].append({"script": str(s.get("kind") or ""), "name": game or s.get("name", "?"), "hints": bits})
        if (act := _AFTER_ZH.get(q["after"] or "")):
            block["after"] = f"跑完自动{act}"
    return out


def recent_due_queues(automas_dir: Path | None, now, window_minutes: int = 120) -> list[dict]:
    """Queues whose time came up in the last `window_minutes`, with their scripts.

    [{"name": ..., "due": datetime, "kinds": ["MAA", "MaaEnd"]}]

    Two bounds:

    A queue that just became due may still be working through its items, and
    between two of them no game process exists at all (one has exited, the
    next is still launching). The shutdown guard uses this list so the machine
    does not power off in that gap.

    The wait is not open-ended: a script that never runs (crashed, game would
    not start) is written off once the window has passed.
    """
    cfg_dir = Path(automas_dir) / "config" if automas_dir else None
    if not (cfg_dir and cfg_dir.is_dir()):
        return []
    scripts, out = _scripts(cfg_dir), []
    for q in _queues(cfg_dir):
        for hhmm in q.get("times", []):
            # Always "HH:MM": _queues keeps only times _hhmm could read.
            hh, mm = (int(x) for x in hhmm.split(":"))
            # Yesterday's occurrence too: a 21:30 queue is still inside its window at 00:10.
            due = next((cand for shift in (0, -1)
                        if (cand := (now + timedelta(days=shift)).replace(hour=hh, minute=mm, second=0, microsecond=0))
                        <= now < cand + timedelta(minutes=window_minutes) and runs_at(q, hhmm, cand)), None)
            if due is None:
                continue
            # Only what AUTO-MAS runs at this time on this weekday: a time whose weekdays
            # exclude it does not fire, an item skipped that day is not waited for.
            kinds = list(dict.fromkeys(k for uid in runs_at(q, hhmm, due) if (k := (scripts.get(uid) or {}).get("kind"))))
            if kinds:
                out.append({"name": q.get("name", "?"), "due": due, "kinds": kinds})
    return out


def activity_countdown(automas_dir: Path | None, now=None,
                       cache_path: Path | None = None) -> str:
    """One line per current event: name, remaining time, end on both clocks.

    Read from MAA's own activity cache (cache/gui/StageActivityV2.json,
    maintained by the MAA resource repo and OTA-updated), so the relay holds no
    copy of event dates. Empty string when MAA is not set up; a cache that is
    there but cannot be read is also empty, and said once (_say_once).

    An event that ended within _EXPIRED_REMINDER gets a reminder to clear out
    the event shop, with how long the reminder keeps showing; older ones are
    dropped.
    """
    try:
        if cache_path is None:
            maa = script_dir(automas_dir, "MAA")
            if not maa:
                return ""
            cache_path = Path(maa) / "cache" / "gui" / "StageActivityV2.json"
        data = json.loads(cache_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        # MAA writes the cache when it first updates its resources: a fresh
        # install has none yet, which is not a fault. Said, not pushed.
        log.info("MAA 存的活动表还没有（%s），日报这次没有活动倒计时", cache_path)
        return ""
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        _say_once("activity", exc, "MAA 存的活动表读不了（%s），日报这次没有活动倒计时", cache_path, exc_info=True)
        return ""
    _last_error.pop("activity", None)
    now = now or datetime.now(tz=SERVER_TZ)
    lines: list[str] = []
    for node in ((data.get("Official") or {}).get("sideStoryStage") or {}).values():
        act = node.get("Activity") if isinstance(node, dict) else None
        if not isinstance(act, dict):
            continue
        name = str(act.get("StageName") or "").strip() or "当期活动"
        raw = str(act.get("UtcExpireTime") or "")
        try:
            tz_hours = int(act.get("TimeZone", 8))
            end = datetime.strptime(raw, "%Y/%m/%d %H:%M:%S").replace(
                tzinfo=timezone(timedelta(hours=tz_hours)))
        except (ValueError, TypeError):
            continue
        left = end - now
        end_txt = (f"{end.astimezone(SERVER_TZ):%m-%d %H:%M} 结束"
                   f"（东京 {end.astimezone(USER_TZ):%H:%M}）")
        if left.total_seconds() <= 0:
            # Only a recently ended event gets the reminder (the cache keeps
            # whole past events); it says how long it will keep showing.
            if left >= -_EXPIRED_REMINDER:
                gone = _EXPIRED_REMINDER + left    # how long until it stops showing
                g_days, g_rem = divmod(int(gone.total_seconds()), 86400)
                g_hours = g_rem // 3600
                g_span = (f"{g_days} 天 {g_hours} 时" if g_days
                          else f"{g_hours} 时")
                lines.append(
                    f"⚠️ 活动「{name}」已于 {end.astimezone(SERVER_TZ):%m-%d %H:%M}"
                    f" 结束——请及时检查活动商店的奖励是否已经搬空"
                    f"（此提醒还会出现 {g_span}）")
            continue
        days, rem = divmod(int(left.total_seconds()), 86400)
        hours, rem = divmod(rem, 3600)
        mins = rem // 60
        span = (f"{days} 天 {hours} 时" if days else
                (f"{hours} 时 {mins} 分" if hours else f"{mins} 分"))
        head = "⚠️ " if left <= timedelta(hours=36) else ""
        lines.append(f"{head}🗓️ 活动「{name}」剩 {span}，{end_txt}")
    return "\n".join(lines)


def script_dir(automas_dir: Path | None, kind: str) -> Path | None:
    """Where AUTO-MAS says a given script is installed. None if unknown.

    AUTO-MAS already knows each script's install path, so it is not configured
    a second time.
    """
    cfg_dir = Path(automas_dir) / "config" if automas_dir else None
    if not (cfg_dir and cfg_dir.is_dir()):
        return None
    return next((Path(s["path"]) for s in _scripts(cfg_dir).values() if s.get("kind") == kind and s.get("path")), None)
