"""The make-up's day marker (state/makeup/<day>.json) and what is read from it:
which held failures a make-up is still due for, which make-ups are running, and
when the next clock-only change of that is due.

Re-exported by makeup.py; callers use the makeup module.
"""
from __future__ import annotations

import json
import logging
import types
from datetime import datetime, timedelta
from pathlib import Path
from ark_relay.core.config import SERVER_TZ, atomic_write_text
from ark_relay.features import collector_maa as _collector_maa

log = logging.getLogger("ark.makeup")

SCRIPTS = ("MAA", "MaaEnd")
# A dispatch that did not take is retried no sooner than this.
RETRY_GAP_S = 120
# A dispatched make-up with no record and not seen running for this long is
# closed as NO_RECORD (AUTO-MAS took the order and ran nothing).
STALE_MIN = 10

# Results kept in the marker. `couldnt_run` is the only one that does not count
# as today's attempt.
DISPATCHED, COULDNT_RUN, GAVE_UP, OK, FAILED, NO_RECORD, UPDATE_RESTARTED = (
    "dispatched", "couldnt_run", "gave_up", "ok", "failed", "no_record", "update_restarted")
# 补跑过程中若 MaaEnd 连续装新版自重启（如 beta -> rc -> 正式版），最多允许接续派发几次（防死循环）。
MAX_UPDATE_RESTARTS = 3
# The note makeup.on_record gives a make-up the red button (停一切) stopped; unresolved.after_makeup
# says it as stopped, not as failed.
STOPPED_NOTE = "被停一切停掉"


# ------------------------------------------------------------------ marker

def _dir(state_dir) -> Path:
    return Path(state_dir) / "makeup"


def _marker_file(state_dir, day: str) -> Path:
    return _dir(state_dir) / f"{day}.json"


# (state_dir, day) of marker files that exist but cannot be read. read_marker
# runs every tick, so each is logged once; a key is dropped once its file reads
# again. attempted() treats a day in this set as spent.
_unreadable: set = set()


def read_marker(state_dir, day: str) -> dict:
    """{script: {...}} for the day, {} when there is none or it cannot be read.

    A marker that is there but unreadable also reads as {}, and its day is
    remembered in `_unreadable` so attempted() treats every script as spent: a
    second whole make-up the same day would spend the stamina again. Nothing
    writes over that file then (no candidate, no entry to settle)."""
    if not state_dir:
        return {}
    f = _marker_file(state_dir, day)
    key = (str(state_dir), day)
    try:
        d = json.loads(f.read_text(encoding="utf-8"))
    except FileNotFoundError:
        _unreadable.discard(key)
        return {}                       # no make-up yet that day: the normal case
    except (OSError, ValueError) as exc:
        if key not in _unreadable:
            log.warning("补跑记录 %s 读不出来（%s），当天按已补过处理，不再补跑", f.name, type(exc).__name__)
            _unreadable.add(key)
        return {}
    if not isinstance(d, dict):
        if key not in _unreadable:
            log.warning("补跑记录 %s 不是字典，当天按已补过处理，不再补跑", f.name)
            _unreadable.add(key)
        return {}
    _unreadable.discard(key)
    return d


def _write_marker(state_dir, day: str, data: dict) -> None:
    f = _marker_file(state_dir, day)
    f.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(f, json.dumps(data, ensure_ascii=False, indent=1))


def _put(state_dir, day: str, marker: dict, script: str, ent: dict) -> None:
    """Set `script`'s entry in the day's marker and write the marker."""
    marker[script] = ent
    _write_marker(state_dir, day, marker)


def _day(t: datetime) -> str:
    return t.astimezone(SERVER_TZ).strftime("%Y-%m-%d")


def _at(v) -> datetime | None:
    try:
        t = datetime.fromisoformat(str(v))
    except (TypeError, ValueError):
        return None
    return t if t.tzinfo else t.replace(tzinfo=SERVER_TZ)


def _now(now: datetime | None) -> datetime:
    return (now or datetime.now(tz=SERVER_TZ)).astimezone(SERVER_TZ)


def attempted(state_dir, day: str, script: str) -> bool:
    """True once the day's make-up for `script` is spent: dispatched (whatever came of
    it) or given up. `couldnt_run` and chained `update_restarted` hops are not spent."""
    ent = read_marker(state_dir, day).get(script)
    if (str(state_dir), day) in _unreadable:
        return True                     # the day's marker is there but unreadable: see read_marker
    return bool(ent) and ent.get("result") not in (COULDNT_RUN, UPDATE_RESTARTED)


# ------------------------------------------------------------- candidates

def eligible(rec, now: datetime | None = None) -> bool:
    """Whether a held failure is one a make-up is for: MAA / MaaEnd, started today,
    not a maintenance day, not a game it could not even enter, not stopped by hand,
    not a run a person started at AUTO-MAS (handle._hold_hand_started holds those only
    until their task's retries are over; one whose alarm could not go out yet must
    not get a make-up in the meantime, and shutdown counts it as an alarm to send)."""
    if getattr(rec, "script", None) not in SCRIPTS:
        return False
    if _day(rec.started) != _day(_now(now)):
        return False
    raw = rec.raw or {}
    # The 「协议更新」 dialog waits for a person's 同意: a make-up would stop at it again. A logout
    # (the account logged in elsewhere) is NOT a reason to skip one: the user, 2026-11-20 (B 10426,
    # 10451), on 「怕顶下线，暂未重新派跑」 and on stopping AUTO-MAS's retries for it.
    return not (raw.get("maintenance") or raw.get("maaend_unreachable") or raw.get("manual_stop")
                or raw.get("hand_started") or raw.get("maaend_agreement_at"))


def _maa_zero_fight_candidate(eng, today: str, now: datetime):
    """Today's latest MAA ledger row exited normally yet skipped fighting (0 sanity / 0 fights /
    0 stages) while the configured stage is reachable now -> emit a make-up candidate so
    shutdown waits and one bounded make-up farms the missed sanity without AI intervention."""
    cfg = getattr(eng, "cfg", None)
    state_dir = getattr(cfg, "state_dir", None)
    if attempted(state_dir, today, "MAA"):
        return None
    from ark_relay.features import modes  # noqa: PLC0415
    if modes.debug_active(state_dir, now=now):
        return None
    state = getattr(eng, "state", None)
    if not state or not hasattr(state, "read_ledger"):
        return None
    maa_rows = [e for e in (state.read_ledger(today) or []) if isinstance(e, dict) and e.get("script") == "MAA"]
    if not maa_rows:
        return None
    last = maa_rows[-1]
    inc = str(last.get("incomplete") or "")
    if "理智作战实际刷了关" not in inc and "理智作战未刷任何关卡" not in inc:
        return None
    started = _at(last.get("started"))
    if started is None or _day(started) != today:
        return None
    raw = last.get("raw") or {}
    if raw.get("maa_sanity_short") or raw.get("maintenance") or raw.get("manual_stop") or raw.get("hand_started"):
        return None
    if int(raw.get("sanity_spent") or 0) > 0 or int(raw.get("fight_count") or 0) > 0 or int(raw.get("run_times") or 0) > 0 or raw.get("stages"):
        return None
    automas_dir, maa_dir = getattr(cfg, "automas_dir", None), getattr(cfg, "maa_dir", None)
    if not (automas_dir and maa_dir):
        return None
    from ark_relay.core import mastercfg  # noqa: PLC0415
    from ark_relay.features import stagegate  # noqa: PLC0415
    rid = str(last.get("run_id") or "")
    if rid and getattr(eng, "_makeup_stage_healed_id", "") != rid:
        eng._makeup_stage_healed_id = rid
        try:
            cfg_dir = Path(automas_dir) / "config"
            users = stagegate._resolve_maa_users(cfg_dir)[0] or []
            for u in users:
                if (u.get("Task") or {}).get("IfFight"):
                    for s in (stagegate._user_plan(mastercfg.info_view(u), cfg_dir, now)[0] or []):
                        if s:
                            stagegate.ensure_sidestory_stage_task(s, maa_dir, now=now, sync_remote=True)
        except Exception as exc:  # noqa: BLE001 - best-effort self-heal before verdict
            log.debug("补跑：自愈活动关导航跳过（%s）", exc)
    verdict, _, _ = stagegate.run_verdict(automas_dir, maa_dir, now, state_dir=state_dir)
    if verdict != stagegate.YES:
        return None
    return types.SimpleNamespace(
        script="MAA",
        run_id=rid,
        started=started,
        user=str(last.get("user") or ""),
        failed_tasks=["理智作战实际刷了关"],
        raw={**raw, "_makeup_zero_fight": True},
    )


def candidates(eng, now: datetime | None = None) -> list:
    """Held failures + today's reachable 0-fight MAA rows awaiting a make-up."""
    now_dt = _now(now)
    today = _day(now_dt)
    out = [r for r in eng._pending.values()
           if eligible(r, now_dt) and not attempted(eng.cfg.state_dir, today, r.script)]
    if not any(r.script == "MAA" for r in out):
        if (extra := _maa_zero_fight_candidate(eng, today, now_dt)) is not None:
            out.append(extra)
    return out


def holding(eng, rec, now: datetime | None = None) -> bool:
    """_flush_pending keeps `rec` held (no push, no drop): its make-up is still to come."""
    return eligible(rec, now) and not attempted(eng.cfg.state_dir, _day(_now(now)), rec.script)


def _recent(state_dir, now: datetime) -> list[tuple[str, dict]]:
    """(day, marker) for today and yesterday. A make-up dispatched at 23:55 is still
    running after midnight, and its entry sits in the day it was dispatched on."""
    return [(d, read_marker(state_dir, d)) for d in (_day(now - timedelta(days=1)), _day(now))]


def _last_stamp(ent: dict) -> datetime | None:
    stamps = [t for t in (_at(ent.get("dispatched_at")), _at(ent.get("seen_running_at"))) if t]
    return max(stamps) if stamps else None


def _fresh(ent, now: datetime) -> bool:
    """A dispatched make-up that has not gone stale."""
    if not isinstance(ent, dict) or ent.get("result") != DISPATCHED:
        return False
    last = _last_stamp(ent)
    return last is not None and now - last <= timedelta(minutes=STALE_MIN)


def in_flight(state_dir, now: datetime | None = None) -> list[str]:
    """Scripts whose dispatched make-up has not produced a record yet and is not stale,
    whichever day it was dispatched on."""
    now = _now(now)
    return sorted({script for _, marker in _recent(state_dir, now)
                   for script, ent in marker.items() if _fresh(ent, now)})


def maaend_still_running(state_dir, now: datetime | None = None) -> bool:
    """A MaaEnd make-up is in flight and AUTO-MAS says MaaEnd has not finished.

    For the boot-time restore: a relay restart in the middle of the make-up
    must not put the full master back under it. AUTO-MAS not answering counts as
    not running (a real boot: nothing can be running yet)."""
    if "MaaEnd" not in in_flight(state_dir, now):
        return False
    from ark_relay.core import engine  # noqa: PLC0415
    snap = engine._automas_snapshot()
    return snap is not None and engine._script_unfinished(snap, "MaaEnd")


def next_moment(state_dir, now: datetime | None = None) -> tuple[datetime, str] | None:
    """The next moment a make-up decision changes by the clock alone, for engine.next_deadline."""
    now = _now(now)
    out: list[tuple[datetime, str]] = []
    for script, ent in (kv for _, marker in _recent(state_dir, now) for kv in marker.items()):
        if not isinstance(ent, dict):
            continue
        last = _last_stamp(ent)
        if last is None:
            continue
        if ent.get("result") == COULDNT_RUN:
            out.append((last + timedelta(seconds=RETRY_GAP_S), f"补跑 {script} 再派一次"))
        elif ent.get("result") == DISPATCHED:
            out.append((last + timedelta(minutes=STALE_MIN, seconds=1), f"补跑 {script} 有没有跑起来"))
    out = [m for m in out if m[0] > now]
    return min(out) if out else None


def waiting(eng, now: datetime | None = None) -> list[str]:
    """What the shutdown decision and the reports wait for: make-ups still to dispatch or running."""
    names = {r.script for r in candidates(eng, now)} | set(in_flight(eng.cfg.state_dir, now))
    return sorted(names)


# The day marker lives in marker.py. Names that only other modules and tests read
# off this module are bound here too (the same objects).


MAX_TRIES = 3
# A record starting up to this long before the dispatch can still be the
# make-up's: the log's first line and the dispatch time come from two clocks.
SLACK = timedelta(minutes=2)
STASH = "StashBackpack"
GAME_EXE = "Endfield.exe"
# What a MaaEnd make-up runs, for the marker and the daily report's line.
WHOLE_MAAEND = "按原设置整轮再跑"

# AUTO-MAS retries a failed attempt at once (the next attempt's log starts
# seconds after the last one ends, collector._TRANSITIONAL); a record starting
# this soon after the booked one's end is the make-up's own retry, anything
# later (the evening queue) is not the make-up.
RETRY_CHAIN = timedelta(minutes=10)

# MAA's whole script is re-run only after a run that never got going. The rule
# is collector_maa's (never_started): the collector writes raw['maa_unreachable']
# by the same one, so the flag and the make-up cannot disagree about a record.
MAA_NOT_STARTED, MAA_WORK_KEYS = _collector_maa.MAA_NOT_STARTED, _collector_maa.MAA_WORK_KEYS


# ------------------------------------- MaaEnd master: 存放背包 in front

def _narrow_file(state_dir) -> Path:
    # Older relay versions wrote their narrowed-master save to this same file, so
    # a leftover from them is put back by the same restore.
    return _dir(state_dir) / "narrow.json"


def _strip(name: str) -> str:
    from ark_relay.features.collector_maaend import _strip_emoji  # noqa: PLC0415
    return _strip_emoji(str(name or ""))


def _labels(maaend_dir) -> dict[str, str]:
    """{taskName: label as MaaEnd prints it in 「任务失败: …」, emoji stripped}."""
    from ark_relay.core import mastercfg  # noqa: PLC0415
    zh = mastercfg._Locale(Path(maaend_dir) if maaend_dir else None)
    _, decls = mastercfg._maaend_defs(maaend_dir)
    out: dict[str, str] = {}
    for name, decl in decls.items():
        if ref := (decl or {}).get("label"):
            out[name] = _strip(zh(ref))
    for key, val in zh.table.items():
        if key.startswith("task.") and key.endswith(".label") and key.count(".") == 2:
            out.setdefault(key[5:-6], _strip(val))
    return out


def _set_flag(task: dict, on: bool, controller_name) -> None:
    """Set `enabled` and the instance's controller's copy of it the way MXU saves
    them (mastercfg.set_maaend_enabled)."""
    from ark_relay.core import mastercfg  # noqa: PLC0415
    mastercfg.set_maaend_enabled(task, on, controller_name)


def bag_full(causes: dict | None) -> bool:
    """A failure of the held run was proven a full bag (the storage-full notice was
    seen after the claim; collector_maaend._maaend_fail_causes)."""
    from ark_relay.features.collector_maaend import BAG_FULL  # noqa: PLC0415
    return any(c == BAG_FULL for c in (causes or {}).values())


def has_stash(doc: dict) -> bool:
    return any(t.get("taskName") == STASH for inst in doc.get("instances") or []
               for t in inst.get("tasks") or [])


def _master_file(cfg) -> Path | None:
    """The MaaEnd master file (mxu-MaaEnd.json under AUTO-MAS), None when it is not there."""
    from ark_relay.core import mastercfg  # noqa: PLC0415
    f = mastercfg.maaend_master(cfg.automas_dir) if cfg.automas_dir else None
    return f if f and f.is_file() else None


def _backup_file(state_dir) -> Path:
    return _dir(state_dir) / "master-backup.json"


def _broken_file(state_dir) -> Path:
    return _dir(state_dir) / "restore-failed.json"


_FLAG_KEYS = ("enabled", "enabledByController")


def _flags_of(task: dict) -> dict:
    """The task's enabled flags that are present."""
    return {f: task[f] for f in _FLAG_KEYS if f in task}


def _keys(tasks: list) -> list[str]:
    """One key per task that survives moving a task: its id, else its taskName and
    how many id-less tasks of that name come before it."""
    out: list[str] = []
    seen: dict[str, int] = {}
    for t in tasks:
        if t.get("id"):
            out.append(f"id:{t.get('id')}")
        else:
            n = str(t.get("taskName") or "")
            k = seen.get(n, 0)
            seen[n] = k + 1
            out.append(f"name:{n}#{k}")
    return out


def _snapshot(doc: dict) -> list[dict]:
    """Per instance: the tasks' order and their enabled flags (present keys only)."""
    out = []
    for inst in doc.get("instances") or []:
        tasks = inst.get("tasks") or []
        keys = _keys(tasks)
        out.append({"order": keys,
                    "flags": {k: _flags_of(t) for k, t in zip(keys, tasks, strict=True)}})
    return out


def _read_json(path: Path):
    """The parsed file, None when it is missing or cannot be read."""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _saved_ok(saved) -> bool:
    return (isinstance(saved, dict) and saved.get("v") == 2 and isinstance(saved.get("instances"), list)
            and all(isinstance(i, dict) and isinstance(i.get("order"), list) and isinstance(i.get("flags"), dict)
                    for i in saved["instances"]))


def restore_broken(state_dir) -> bool:
    """A temporary change that could not be put back is waiting for a person (the
    make-up does not touch the master until then)."""
    return bool(state_dir) and _broken_file(state_dir).exists()


def stash_first(cfg, run_id: str, now: datetime) -> tuple[bool, str]:
    """Switch 存放背包 on and move it in front of the first enabled task, in every
    instance that has it; every other task keeps its switch and its place. The
    original flags and order go to state/makeup/narrow.json first, a full copy of
    the master to master-backup.json before that (both written atomically); an
    existing save is kept, never overwritten. Read back: anything but 存放背包
    changed, or 存放背包 not on, puts the original back.

    Returns (changed, why 存放背包 will not run first - '' when it will, whether it
    was changed now or was already on and in front)."""
    f = _master_file(cfg)
    if f is None:
        return False, "找不到终末地的母本"
    if restore_broken(cfg.state_dir):
        from ark_relay.core import texts  # noqa: PLC0415
        return False, texts.MAKEUP_RESTORE_PENDING
    text = f.read_text(encoding="utf-8")
    doc = json.loads(text)
    if not has_stash(doc):
        return False, "母本里没有存放背包这一项，没法先清背包"
    # Copies, not views: the snapshot must not share dicts with the doc _set_flag edits.
    before = json.loads(json.dumps(_snapshot(doc)))
    others0 = json.loads(json.dumps(_others(doc)))
    changed = False
    for inst in doc.get("instances") or []:
        tasks = inst.get("tasks") or []
        stash = next((t for t in tasks if t.get("taskName") == STASH), None)
        if stash is None:
            continue
        # Off: its switch, or this instance's controller's copy of it, says off. A
        # stale copy alone (a bare boolean, another controller's entry) is no reason
        # to write; when something else is written it goes out as MXU saves it.
        ctl, ctrl = stash.get("enabledByController"), inst.get("controllerName")
        off = not stash.get("enabled") or ctl is False or (isinstance(ctl, dict) and ctl.get(ctrl) is False)
        _set_flag(stash, True, ctrl)
        if off:
            changed = True
        first = next((i for i, t in enumerate(tasks)
                      if t.get("enabled") and t is not stash
                      and not str(t.get("taskName") or "").startswith("__")), None)
        if first is not None and tasks.index(stash) > first:
            tasks.remove(stash)
            tasks.insert(first, stash)
            changed = True
    if not changed:
        return False, ""
    nf, bf = _narrow_file(cfg.state_dir), _backup_file(cfg.state_dir)
    nf.parent.mkdir(parents=True, exist_ok=True)
    if not nf.exists():
        # The full copy first: a narrow.json that exists always has its backup.
        atomic_write_text(bf, text)
        atomic_write_text(nf, json.dumps({"v": 2, "run_id": run_id, "at": now.isoformat(),
                                          "instances": before}, ensure_ascii=False))
    atomic_write_text(f, json.dumps(doc, ensure_ascii=False, indent=2))
    back = json.loads(f.read_text(encoding="utf-8"))
    stash_on = all(t.get("enabled") for inst in back.get("instances") or []
                   for t in inst.get("tasks") or [] if t.get("taskName") == STASH)
    others_same = json.loads(json.dumps(_others(back))) == others0
    if not stash_on or not others_same:
        log.warning("补跑：开存放背包后回读不对（存放背包%s、其他任务%s），改回原样、按原设置跑",
                    "开着" if stash_on else "没开", "没动" if others_same else "变了")
        _, err = try_restore(cfg)
        if err:
            log.debug("补跑：开存放背包回读失败后回滚母本也没成（%s）", err)
            log.warning("补跑：开存放背包核对失败后，恢复母本也没成")
        return False, "开存放背包后读出来不对，已改回原样"
    return True, ""


def _others(doc: dict) -> list:
    """Per instance: the order and the switches of every task but 存放背包 - what
    stash_first must leave exactly as it found it."""
    out = []
    for inst in doc.get("instances") or []:
        tasks = inst.get("tasks") or []
        pairs = [(k, t) for k, t in zip(_keys(tasks), tasks, strict=True) if t.get("taskName") != STASH]
        out.append(([k for k, _ in pairs], {k: _flags_of(t) for k, t in pairs}))
    return out


def restore_narrowed_master(
    cfg,
    *,
    narrow_file: Path,
    backup_file: Path,
    broken_file: Path,
    alert_title: str,
    label: str,
    ok_suffix: str,
    notifier=None,
    logger=None,
) -> tuple[str, str]:
    """公共母本恢复事务（makeup 与 essence 共用）：把临时改过的 MaaEnd 母本改回原样。

    - 若 narrow.json 不存在，说明人工已按告警指引删掉 narrow.json（或本就未临时改动），
      自动清理残留的 restore-failed.json 与孤立备份 master-backup.json；
    - narrow.json 损坏时回退完整备份 master-backup.json；两者皆损坏时写 restore-failed.json 并群告警；
    - 全部异常一律按 WARNING 记录，严禁静默降到 DEBUG。
    """
    lg = logger or log
    try:
        if not narrow_file.exists():
            if broken_file.exists():
                lg.info("%s：narrow.json 已不在，自动清理残留恢复失败标记 %s", label, broken_file.name)
                broken_file.unlink(missing_ok=True)
            if backup_file.exists():
                lg.info("%s：清理孤立的母本备份 %s（无对应 narrow.json）", label, backup_file.name)
                backup_file.unlink(missing_ok=True)
            return "", ""
        f = _master_file(cfg)
        if f is None:
            return "", "找不到终末地的母本"
        saved = _read_json(narrow_file)
        if not _saved_ok(saved):
            return _restore_narrowed_from_backup(
                f, narrow_file, backup_file, broken_file,
                alert_title=alert_title, label=label, notifier=notifier, logger=lg,
            )
        try:
            doc = json.loads(f.read_text(encoding="utf-8"))
            for inst, s in zip(doc.get("instances") or [], saved["instances"], strict=False):
                tasks = inst.get("tasks") or []
                rank = {k: n for n, k in enumerate(s["order"])}
                pairs = sorted(zip(_keys(tasks), tasks, strict=True), key=lambda kt: rank.get(kt[0], len(rank)))
                for k, t in pairs:
                    if not isinstance(old := s["flags"].get(k), dict):
                        continue
                    for fk in _FLAG_KEYS:
                        if fk in old:
                            t[fk] = old[fk]
                        else:
                            t.pop(fk, None)
                if "tasks" in inst:
                    inst["tasks"] = [t for _, t in pairs]
            atomic_write_text(f, json.dumps(doc, ensure_ascii=False, indent=2))
            back = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError, AttributeError) as exc:
            lg.warning("%s：母本改回时读写不成", label, exc_info=True)
            return "", f"母本改回时读写不成（{type(exc).__name__}: {exc}）"
        got = _snapshot(back)
        for i, s in enumerate(saved["instances"][:len(got)]):
            g = got[i]
            if (any(g["flags"].get(k) != v for k, v in s["flags"].items() if k in g["flags"])
                    or [k for k in g["order"] if k in s["flags"]] != [k for k in s["order"] if k in g["flags"]]):
                return "", "母本改回后读出来和原样不一样"
        narrow_file.unlink()
        backup_file.unlink(missing_ok=True)
        broken_file.unlink(missing_ok=True)
        return f"母本里的终末地任务已改回原样（{saved.get('run_id', '')} {ok_suffix}）", ""
    except Exception as exc:  # noqa: BLE001
        lg.warning("%s：母本改回时发生未预期异常", label, exc_info=True)
        return "", f"母本改回时出错（{type(exc).__name__}: {exc}）"


def _restore_narrowed_from_backup(
    f: Path,
    nf: Path,
    bf: Path,
    bfile: Path,
    *,
    alert_title: str,
    label: str,
    notifier,
    logger,
) -> tuple[str, str]:
    try:
        text = bf.read_text(encoding="utf-8")
        json.loads(text)
    except (OSError, ValueError):
        _stamp_restore_failed(f, nf, bfile, alert_title=alert_title, label=label, notifier=notifier, logger=logger)
        return "", "临时改动的记录和完整备份都读不出来，母本没法自动改回"
    try:
        atomic_write_text(f, text)
        same = f.read_text(encoding="utf-8") == text
    except OSError as exc:
        logger.warning("%s：母本用完整备份改回时写不进去", label, exc_info=True)
        return "", f"母本用完整备份改回时写不进去（{type(exc).__name__}: {exc}）"
    if not same:
        return "", "母本用完整备份改回后读出来不一样"
    nf.unlink()
    bf.unlink(missing_ok=True)
    bfile.unlink(missing_ok=True)
    logger.warning("%s：临时改动的记录读不出来，母本已用完整备份改回", label)
    return "母本里的终末地任务已用完整备份改回原样（临时改动的记录读不出来）", ""


def _stamp_restore_failed(
    f: Path,
    nf: Path,
    bfile: Path,
    *,
    alert_title: str,
    label: str,
    notifier,
    logger,
) -> None:
    from ark_relay.core import texts  # noqa: PLC0415
    stamp = _read_json(bfile)
    if not isinstance(stamp, dict):
        stamp = {"at": datetime.now(tz=SERVER_TZ).isoformat(), "alerted": False,
                 "master": str(f), "narrow": str(nf)}
        logger.warning("%s：终末地母本临时改过，记录和备份都读不出来，没法自动改回（%s）", label, nf)
    if not stamp.get("alerted") and notifier is not None:
        errs = notifier.send(alert_title, f"终末地设置被临时改过，自动改回失败，已交给我们这边去改回。\n终末地设置文件：{f}\n临时改动前的开关记录（读不出来）：{nf}\n我们这边改好后会删掉这份记录，补跑才会再用；在那之前补跑不再改终末地的设置。", alert=True)
        stamp["alerted"] = not errs
    try:
        bfile.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(bfile, json.dumps(stamp, ensure_ascii=False))
    except OSError:
        logger.warning("%s：没能记下母本改回失败（%s）", label, bfile, exc_info=True)


def restore(cfg, notifier=None) -> str:
    """Put the saved enabled flags and task order back. '' when there is nothing to
    restore or it did not work (see `try_restore` for why)."""
    return try_restore(cfg, notifier)[0]


def try_restore(cfg, notifier=None) -> tuple[str, str]:
    """(log line, '') when the master was put back, ('', '') when there was nothing to
    put back, ('', why) when it could not be. Never raises on a bad file."""
    from ark_relay.core import texts  # noqa: PLC0415
    state_dir = getattr(cfg, "state_dir", None)
    if not state_dir:
        return "", ""
    return restore_narrowed_master(
        cfg,
        narrow_file=_narrow_file(state_dir),
        backup_file=_backup_file(state_dir),
        broken_file=_broken_file(state_dir),
        alert_title=texts.MAKEUP_RESTORE_FAILED,
        label="补跑",
        ok_suffix="补跑时临时改过",
        notifier=notifier,
        logger=log,
    )


# ---------------------------------------------------------------- dispatch

def _kill_game() -> None:
    from ark_relay.core.desktop import kill  # noqa: PLC0415
    kill(GAME_EXE)


def _dispatch(script: str) -> tuple[bool, str]:
    from ark_relay.features import commands  # noqa: PLC0415
    return commands.run_script(script)


def _blocked(eng, now: datetime) -> str:
    """Why the queue is not idle enough for a make-up; '' when it is."""
    from ark_relay.features import echofarm  # noqa: PLC0415
    if eng._scripts_running():
        return "脚本或游戏还在跑"
    if echofarm.current(eng.cfg.state_dir):
        return "正在刷声骸"
    if eng._deferred_update_busy():
        return "游戏客户端正在更新或重跑"
    if unfinished := eng._unfinished_queues(now, eng._recent_entries(now)):
        return "；".join(unfinished)
    return ""


def _settle_stale(eng, now: datetime) -> bool:
    """Note a running make-up, and close out one that never ran - today's or one
    dispatched before midnight. True if a marker changed."""
    changed_any = False
    for day, marker in _recent(eng.cfg.state_dir, now):
        changed = False
        for script, ent in marker.items():
            if not isinstance(ent, dict) or ent.get("result") != DISPATCHED:
                continue
            if eng._script_running(script):
                last = _at(ent.get("seen_running_at"))
                if last is None or now - last >= timedelta(seconds=60):
                    ent["seen_running_at"] = now.isoformat()
                    changed = True
            elif not _fresh(ent, now):
                ent["result"] = NO_RECORD
                changed = True
                log.warning("补跑：%s 派下去了，但 AUTO-MAS 没跑出记录", script)
        if changed:
            _write_marker(eng.cfg.state_dir, day, marker)
            changed_any = True
    return changed_any


def _yesterday_tail(read_ledger, script: str, user: str, day: str, first_start: datetime) -> list[tuple[str, dict]]:
    """(ledger day, row) for the failed attempts on the ledger of the day before `day`
    that belong to a round still going at midnight: AUTO-MAS's retries chain on
    (each starts within RETRY_CHAIN of the previous one's end) up to `first_start`,
    the round's earliest attempt on `day`. The ledger files each record by its own
    start day, so a round that crossed midnight is split over two files. Stops at
    the first ok row or the first gap. `read_ledger` is State.read_ledger. Raises
    if the ledger cannot be read."""
    yday = _day(datetime.fromisoformat(day).replace(tzinfo=SERVER_TZ) - timedelta(days=1))
    rows = []
    for e in read_ledger(yday):
        if e.get("script") != script or e.get("user") != user:
            continue
        started, finished = _at(e.get("started")), _at(e.get("finished"))
        if started is None or started >= first_start:
            continue
        rows.append((started, finished, e))
    out, nxt = [], first_start
    for started, finished, e in sorted(rows, key=lambda x: x[0], reverse=True):
        if e.get("ok") or (finished or started) + RETRY_CHAIN < nxt:
            break
        out.append((yday, e))
        nxt = started
    return out


def maa_work_done(eng, rec) -> str:
    """Why a whole-MAA make-up would spend sanity a second time; '' when the failed
    round never got going (and the make-up may run). maa_round_work_done over
    the held record."""
    return maa_round_work_done(eng.state.read_ledger, _held_row(rec))


def _held_row(rec) -> dict:
    """The held record in the shape of a ledger row (maa_round_work_done, maaend_round_only_gathering)."""
    return {"script": rec.script, "user": rec.user, "run_id": rec.run_id, "started": rec.started,
            "failed_tasks": list(rec.failed_tasks or []), "raw": dict(rec.raw or {})}


def maa_round_work_done(read_ledger, last: dict, *, downtime: bool = False) -> str:
    """Why running MAA's whole script again would spend sanity a second time; ''
    when the round that `last` ended never got going.

    `last` is a ledger row (or the held record in its shape): the round's latest
    failed attempt. Looks at it and at every failed attempt of the same round
    before it on the ledger (AUTO-MAS's earlier attempts may have fought before
    the last one failed to log in). Anything not clearly 「never started」 is a no.
    `read_ledger` is State.read_ledger.

    Two readers, one rule: makeup.maa_work_done (the make-up) and
    gameupdate.needs_rerun (the re-run after a client update). With `downtime`
    (the re-run after an official maintenance), an attempt the relay marked as
    started inside the maintenance window (raw['maintenance']) also counts as never
    started when nothing on it shows work and its log shows no fight (fight_count
    0): the servers were down, so it could not fight. The marked span reaches past
    the window, so an attempt whose log was not read still counts as unsure."""
    rows = [last]
    started_at = _at(last.get("started"))
    if started_at is None:
        return "账本里有一条没有开始时间，拿不准前面几次有没有打过仗"
    try:
        ledger = read_ledger(_day(started_at))
    except Exception:  # noqa: BLE001
        return "账本读不出来，拿不准前面几次有没有打过仗"
    earlier, undated = _round_before(ledger, last, started_at)
    if undated:
        return "账本里有一条没有开始时间，拿不准前面几次有没有打过仗"
    first_start = started_at
    for started, e in earlier:
        if e.get("ok"):
            break                      # the round before this one; its spending was its own
        rows.append(e)
        first_start = started
    else:
        # No ok row today: the round may have started before midnight (s16 #1).
        try:
            rows += [e for _, e in _yesterday_tail(read_ledger, last.get("script"), last.get("user"),
                                                   _day(started_at), first_start)]
        except Exception:  # noqa: BLE001
            return "账本读不出来，拿不准前面几次有没有打过仗"
    from ark_relay.core import texts  # noqa: PLC0415
    for row in rows:
        failed = [str(x) for x in row.get("failed_tasks") or []]
        raw = row.get("raw") or {}
        if _collector_maa.never_started(failed, raw):
            continue
        # Why not, in the rule's own order. MAA refused the config (collector_maa):
        # the same config run again is refused again, whatever else is on record.
        if rejected := raw.get("maa_config_rejected"):
            return f"MAA 不接受这份配置（{rejected}），原样补跑还是一样"
        worked = _collector_maa.work_evidence(raw)
        # A fight count of 0 means the log was read and shows no fight; a missing
        # one (log unreadable) does not clear the attempt.
        if downtime and raw.get("maintenance") and not worked and raw.get("fight_count") == 0:
            continue
        if not _collector_maa.failures_not_started(failed):
            what = "、".join(failed) or "没写失败项"
            # A fight count of 0 means the log was read and shows no fight (a
            # missing count means nothing). Still no make-up: only a round that
            # never got going is run again.
            if raw.get("fight_count") == 0 and not worked:
                return f"失败的不只是开始唤醒或连模拟器（{what}），日志里这一轮一仗都没打"
            if not worked:
                return f"失败的不只是开始唤醒或连模拟器（{what}），拿不准有没有打过仗"
            # The record shows work: say that, not "unsure".
        return "这一轮已经开始干活（" + "、".join(worked) + "），再跑一遍会再吃一份理智药"
    return ""


def _round_before(ledger: list, last: dict, started_at: datetime) -> tuple[list[tuple[datetime, dict]], bool]:
    """(started, row) of the ledger's other attempts of `last`'s script and user that started
    before `started_at`, latest first, and whether any of those rows has no start time."""
    earlier, undated = [], False
    for e in ledger:
        if (e.get("script") != last.get("script") or e.get("user") != last.get("user")
                or e.get("run_id") == last.get("run_id")):
            continue
        started = _at(e.get("started"))
        if started is None:
            undated = True
        elif started < started_at:
            earlier.append((started, e))
    return sorted(earlier, key=lambda x: x[0], reverse=True), undated


GATHERING = "自动采集"     # MaaEnd's AutoCollect task as its failure sentence names it, emoji stripped


def maaend_only_gathering_left(eng, rec) -> str:
    """Why a whole MaaEnd make-up would only redo finished work; '' when it may run.
    maaend_round_only_gathering over the held record."""
    return maaend_round_only_gathering(eng.state.read_ledger, _held_row(rec),
                                       history_dir=getattr(eng.cfg, "history_dir", None) or None)


def maaend_round_only_gathering(read_ledger, last: dict, history_dir=None) -> str:
    """Why running MaaEnd's whole script again would only redo finished work: an attempt of the
    round that `last` ended ran to its end with gathering (自动采集) the only task AUTO-MAS
    found unfinished, so every other task was done in that attempt; '' otherwise.
    """
    from ark_relay.features import collector_maaend  # noqa: PLC0415
    from ark_relay.core import texts  # noqa: PLC0415
    started_at = _at(last.get("started"))
    if started_at is None:
        return ""
    try:
        ledger = read_ledger(_day(started_at))
    except Exception:  # noqa: BLE001
        log.warning("补跑：读终末地账本失败，保守按无法确认跳过整轮补跑", exc_info=True)
        return "账本读不出来，拿不准前面几次是不是只差自动采集"
    rows = [last]
    for _, e in _round_before(ledger, last, started_at)[0]:
        if e.get("ok"):
            break                      # the round before this one
        rows.append(e)
    for row in rows:
        result = str((row.get("raw") or {}).get("maaend_result") or "")
        other_failed = any(
            not collector_maaend._strip_emoji(str(x)).startswith(GATHERING)
            for x in (row.get("failed_tasks") or [])
        )
        if collector_maaend._split_failed(result) == [GATHERING] and not other_failed:
            if history_dir:
                from ark_relay.core.collector import resolve_history_log  # noqa: PLC0415
                if resolve_history_log(history_dir, row) is None:
                    # INFO: the safe way is taken (the whole make-up runs), nothing to fix by hand.
                    log.info("补跑：%s 只差自动采集，但读不到它的 AUTO-MAS 日志，单路线补跑不知道补哪几条，"
                                "照旧整轮补跑", row.get("run_id"))
                    return ""
            when = _at(row.get("started"))
            return texts.makeup_only_gathering(when.strftime("%H:%M") if when else "")
    return ""


def refuse_rejected(eng, rec, now: datetime | None = None) -> None:
    """Spend today's MAA make-up at once for a held record whose config MAA refused
    (collector_maa `maa_config_rejected`), with maa_work_done's reason.

    Called by handle._flush_pending before it asks unresolved.after_makeup, so the
    alarm goes out on the tick the records land instead of waiting for maybe_run's
    tick. Nothing is stopped or changed in AUTO-MAS or the config."""
    if getattr(rec, "script", None) != "MAA" or not (rec.raw or {}).get("maa_config_rejected"):
        return
    now = _now(now)
    if not holding(eng, rec, now):
        return
    why = maa_work_done(eng, rec)
    day = _day(now)
    log.info("补跑：明日方舟这次不补（%s），失败马上进群", why)
    _give_up(eng.cfg.state_dir, day, read_marker(eng.cfg.state_dir, day), "MAA", f"不补跑：{why}", rec.run_id)


def _give_up(state_dir, day: str, marker: dict, script: str, note: str, run_id: str = "") -> None:
    """Spend the day's make-up of `script` without running it (a no-op once it is spent).
    `run_id` is the held failure it was for (unresolved.after_makeup tells it from a
    later round of the same day)."""
    ent = marker.get(script)
    if isinstance(ent, dict) and ent.get("result") not in (None, COULDNT_RUN, UPDATE_RESTARTED):
        return
    ent = dict(ent or {})
    ent.update(result=GAVE_UP, note=note)
    if run_id and not ent.get("run_id"):
        ent["run_id"] = run_id
    _put(state_dir, day, marker, script, ent)


def _restore_at_top(eng, now: datetime, day: str, marker: dict) -> None:
    """Put the make-up's change to the master back whenever no MaaEnd make-up is running.
    When that fails, today's MaaEnd make-up is given up with the reason, so the
    shutdown decision and the reports do not wait for it."""
    if "MaaEnd" in in_flight(eng.cfg.state_dir, now):
        return
    try:
        back, err = try_restore(eng.cfg, eng.notifier)
    except Exception as exc:  # noqa: BLE001 - a bad master must not raise every tick
        back, err = "", f"{type(exc).__name__}: {exc}"
    if back:
        log.info("补跑：%s", back)
    if err != getattr(eng, "_makeup_restore_note", ""):
        eng._makeup_restore_note = err
        if err:
            # WARNING 直推企微群（errwatch），同一错误按 _makeup_restore_note 去重。
            log.warning("补跑：终末地母本没能改回（%s）", err)
    if err and (held := [r for r in candidates(eng, now) if r.script == "MaaEnd"]):
        _give_up(eng.cfg.state_dir, day, marker, "MaaEnd", f"母本没能改回原样（{err}）", held[0].run_id)


def maybe_run(eng, now: datetime | None = None) -> bool:
    """Dispatch one make-up when the queue is idle. True when something was dispatched
    (or a dispatch that did not take is to be tried again), False otherwise.

    Its own tick step (engine.tick), before the interim and daily reports and the
    shutdown decision: a held failure keeps the shutdown decision at "pending", so
    it could not host this step.
    """
    now = _now(now)
    day = _day(now)
    state_dir = eng.cfg.state_dir
    _settle_stale(eng, now)
    marker = read_marker(state_dir, day)
    _restore_at_top(eng, now, day, marker)
    for r in candidates(eng, now):
        if r.script == "MAA" and not (r.raw or {}).get("_makeup_zero_fight") and (why := maa_work_done(eng, r)):
            log.info("补跑：明日方舟这次不补（%s），失败照常进群", why)
            _give_up(state_dir, day, marker, "MAA", f"不补跑：{why}", r.run_id)
        elif r.script == "MaaEnd" and (why := maaend_only_gathering_left(eng, r)):
            log.info("补跑：终末地这次不整轮补（%s），失败照常进群", why)
            _give_up(state_dir, day, marker, "MaaEnd", f"不补跑：{why}", r.run_id)
    # Debug mode: no make-up, and the held failures are not kept waiting for one.
    from ark_relay.features import modes  # noqa: PLC0415
    if modes.debug_active(state_dir):
        for r in candidates(eng, now):
            log.info("补跑：%s 这次不补（调试模式开着），失败照常进群", r.script)
            _give_up(state_dir, day, marker, r.script, "不补跑：调试模式开着", r.run_id)
    todo = candidates(eng, now)
    if not todo:
        return False
    if why := _blocked(eng, now):
        if why != getattr(eng, "_makeup_wait_note", ""):
            eng._makeup_wait_note = why
            log.info("补跑：%s 等着（%s）", "、".join(sorted({r.script for r in todo})), why)
        return False
    eng._makeup_wait_note = ""
    rec = sorted(todo, key=lambda r: r.started)[0]   # one at a time: two games at once is not what a person does
    ent = dict(marker.get(rec.script) or {})
    prev_result = ent.get("result")
    if prev_result == COULDNT_RUN and (last := _at(ent.get("dispatched_at"))) is not None and (now - last).total_seconds() < RETRY_GAP_S:
        return True
    tries = 1 if prev_result == UPDATE_RESTARTED else int(ent.get("tries") or 0) + 1
    upd_ver = str((rec.raw or {}).get("maaend_update_restart") or "").strip() if rec.script == "MaaEnd" else ""
    if upd_ver:
        ent["update_restart_dispatch"] = True
        vers = list(ent.get("update_versions") or [])
        if upd_ver not in vers:
            vers.append(upd_ver)
        ent["update_versions"] = vers
        if ent.get("last_update_run_id") != rec.run_id:
            ent["update_restarts"] = int(ent.get("update_restarts") or 0) + 1
            ent["last_update_run_id"] = rec.run_id
    elif prev_result == UPDATE_RESTARTED:
        ent["update_restarts"] = int(ent.get("update_restarts") or 0) + 1
        ent.pop("update_restart_dispatch", None)
    else:
        ent.pop("update_restart_dispatch", None)
    if prev_result == UPDATE_RESTARTED:
        for _k in ("record", "record_user", "record_finished", "seen_running_at"):
            ent.pop(_k, None)
    ent.update({"dispatched_at": now.isoformat(), "tries": tries, "run_id": rec.run_id,
                "failed": list(rec.failed_tasks or []), "result": DISPATCHED, "note": ""})
    if rec.script == "MaaEnd":
        try:
            ok, ent = _prepare_maaend(eng, rec, ent, now)
        except Exception as exc:  # a bad master must not raise every tick
            log.warning("补跑：准备终末地母本出错", exc_info=True)
            _, r_err = try_restore(eng.cfg, eng.notifier)    # never raises
            if r_err:
                log.debug("补跑：准备终末地母本出错后回滚也没成（%s）", r_err)
                log.warning("补跑：准备终末地母本失败后，恢复母本也没成")
            ok = False
            ent.update(result=GAVE_UP, note=f"母本读写出错（{type(exc).__name__}: {exc}）")
        if not ok:
            _put(state_dir, day, marker, rec.script, ent)
            log.warning("补跑：终末地这次不补（%s）", ent.get("note"))
            return False
    else:
        ent["tasks"] = ["补刷漏掉的理智作战"] if (rec.raw or {}).get("_makeup_zero_fight") else ["整个 MAA"]
    _put(state_dir, day, marker, rec.script, ent)        # before the dispatch: a crash after it must not dispatch twice
    if rec.script == "MaaEnd":
        _kill_game()
    try:
        ok, msg = _dispatch(rec.script)
    except Exception as exc:  # noqa: BLE001 - a make-up must never take the service down
        ok, msg = False, f"{type(exc).__name__}: {exc}"
    if not ok:
        if rec.script == "MaaEnd":
            _, r_err = try_restore(eng.cfg, eng.notifier)
            if r_err:
                log.debug("补跑：终末地派跑失败后母本没能改回（%s）", r_err)
                log.warning("补跑：终末地派跑失败后母本没能改回")
        ent["result"] = COULDNT_RUN if tries < MAX_TRIES else GAVE_UP
        ent["note"] = msg
        _put(state_dir, day, marker, rec.script, ent)
        log.warning("补跑：%s 没派下去（第 %d 次，%s）", rec.script, tries, msg)
        return ent["result"] == COULDNT_RUN
    # The run has just been started: drop the cached "nothing runs" read so this
    # tick's shutdown decision does not use it. commands.run_script's dispatch note
    # records that the relay started it (read by shutdown._relay_dispatched).
    from ark_relay.core import engine  # noqa: PLC0415
    engine.forget_scripts_cache()
    log.info("🔁 补跑：%s 只补一次（%s）→ %s", rec.script, "、".join(ent.get("tasks") or []), msg)
    return True


def _prepare_maaend(eng, rec, ent: dict, now: datetime) -> tuple[bool, dict]:
    """The user's master runs as it is; on a full bag 存放背包 goes in front first.
    (False, ent marked gave_up) when the master cannot be found, or an earlier
    temporary change to it cannot be put back."""
    cfg = eng.cfg
    if _master_file(cfg) is None:
        ent.update(result=GAVE_UP, tasks=[WHOLE_MAAEND], note="找不到终末地的母本")
        return False, ent
    from ark_relay.features import essence  # noqa: PLC0415
    # A leftover change (the make-up's own, then essence's) is not the user's own master.
    for put_back, broken, narrow_file in ((try_restore, restore_broken, _narrow_file),
                                          (essence.try_restore, essence.restore_broken, essence._narrow_file)):
        _, err = put_back(cfg, eng.notifier)
        if err or broken(cfg.state_dir) or narrow_file(cfg.state_dir).exists():
            from ark_relay.core import texts  # noqa: PLC0415
            ent.update(result=GAVE_UP, tasks=[WHOLE_MAAEND],
                       note=f"上次临时改过的终末地设置没能自动改回（{err or texts.MAKEUP_WAIT_FOR_US}），这次不补")
            return False, ent
    tasks, note = [WHOLE_MAAEND], ""
    if bag_full((rec.raw or {}).get("maaend_fail_causes")):
        changed, why_not = stash_first(cfg, rec.run_id, now)
        if why_not:
            note = f"背包满了，但{why_not}"
            log.info("补跑：终末地背包满了，%s；按原设置跑", why_not)
        else:
            tasks = [_labels(cfg.maaend_dir).get(STASH) or "存放背包", WHOLE_MAAEND]
            log.info("补跑：终末地背包满了，%s", "存放背包暂时开着并排到最前" if changed
                     else "存放背包本来就开着、排在最前")
    ent["tasks"] = tasks
    ent["note"] = ent["prep_note"] = note
    return True, ent


# ------------------------------------------------------- the make-up's record

def _find_entry(state_dir, script: str, started: datetime):
    """(day, marker, entry, dispatched_at) of the make-up `started` can belong to: the
    latest one dispatched before it (less SLACK), looked up on the dispatch day,
    which is not always the record's own day (dispatched 23:59, started 00:01)."""
    best = None
    days = {_day(started - timedelta(days=1)), _day(started), _day(started + SLACK)}
    for day in sorted(days):
        marker = read_marker(state_dir, day)
        ent = marker.get(script)
        if not isinstance(ent, dict) or ent.get("result") not in (DISPATCHED, OK, FAILED, NO_RECORD):
            continue
        since = _at(ent.get("dispatched_at"))
        if since is None or started < since - SLACK:
            continue
        if best is None or since > best[3]:
            best = (day, marker, ent, since)
    return best


def _belongs(ent: dict, rec, since: datetime) -> bool:
    """Is `rec` the make-up's record, rather than a later run of the same script?

    Not yet booked (dispatched / no_record): its first attempt starts soon after the
    dispatch, or while it was last seen running. Booked as passed: final. Booked as
    failed: only AUTO-MAS's own retry of the booked attempt (same user, starting
    within RETRY_CHAIN of its end) can still change it; the evening queue cannot."""
    res = ent.get("result")
    if ent.get("record") == rec.run_id:
        return False
    if res in (DISPATCHED, NO_RECORD):
        last = _last_stamp(ent) or since
        return rec.started <= last + timedelta(minutes=STALE_MIN) + SLACK
    if res == FAILED:
        booked_end = _at(ent.get("record_finished"))
        return (booked_end is not None and ent.get("record_user") == rec.user
                and booked_end - SLACK <= rec.started <= booked_end + RETRY_CHAIN)
    return False


def on_record(eng, rec) -> None:
    """Book the make-up's own record into the marker; on success, tie the earlier
    failures to it on the ledger (raw.makeup_ok), so the report reads them as retried."""
    is_upd_restart = bool(rec.script == "MaaEnd" and (rec.raw or {}).get("maaend_update_restart"))
    if rec.script not in SCRIPTS or (rec.transitional and not is_upd_restart):
        return
    found = _find_entry(eng.cfg.state_dir, rec.script, rec.started)
    if found is None:
        return
    day, marker, ent, since = found
    if not _belongs(ent, rec, since):
        return
    from ark_relay.core import texts  # noqa: PLC0415
    stopped = bool((rec.raw or {}).get("manual_stop")) or any(texts.AUTOMAS_MANUAL_STOP in str(t) for t in (rec.failed_tasks or []))
    ent["record"] = rec.run_id
    ent["record_user"] = rec.user
    ent["record_finished"] = rec.finished.astimezone(SERVER_TZ).isoformat()
    if is_upd_restart and not rec.ok and not stopped:
        ver = str((rec.raw or {}).get("maaend_update_restart") or "").strip()
        prev_vers = list(ent.get("update_versions") or [])
        restarts = int(ent.get("update_restarts") or 0)
        if (ver and ver in prev_vers) or restarts >= MAX_UPDATE_RESTARTS:
            ent["result"] = FAILED
            ent["note"] = (f"MaaEnd 重复安装同一版本 {ver} 后重启" if (ver and ver in prev_vers)
                           else f"MaaEnd 连续装新版重启超过 {MAX_UPDATE_RESTARTS} 次（最新 {ver}）")
            _put(eng.cfg.state_dir, day, marker, rec.script, ent)
            log.info("补跑：%s %s 没成（%s）", rec.script, rec.run_id, ent["note"])
            return
        if ver and ver not in prev_vers:
            prev_vers.append(ver)
        ent["update_versions"] = prev_vers
        ent["result"] = UPDATE_RESTARTED
        ent["note"] = f"补跑中又装新版 {ver} 后重启，接着再派一趟"
        _put(eng.cfg.state_dir, day, marker, rec.script, ent)
        log.info("🔁 补跑：MaaEnd %s 又装新版 %s 后重启（已重派 %d/%d 次），接着再派一趟",
                 rec.run_id, ver, restarts, MAX_UPDATE_RESTARTS)
        return
    ent["result"] = OK if rec.ok and not stopped else FAILED
    if stopped:
        ent["note"] = STOPPED_NOTE
    elif not rec.ok:
        ent["note"] = "、".join(rec.failed_tasks or []) or ent.get("note", "")
    else:
        # A retry that went through: the failed attempt's note no longer applies;
        # what the preparation said (a full bag it could not clear first) still does.
        ent["note"] = ent.get("prep_note", "")
    _put(eng.cfg.state_dir, day, marker, rec.script, ent)
    if ent["result"] != OK:
        log.info("补跑：%s %s 没成（%s）", rec.script, rec.run_id, ent.get("note"))
        return
    when = rec.finished.astimezone(SERVER_TZ).strftime("%H:%M")
    # The failures it makes up for sit on the dispatch day's ledger, and on the day
    # before for a round that crossed midnight.
    rows, first_start, any_ok = [], since - SLACK, False
    for e in eng.state.read_ledger(day):
        if e.get("script") != rec.script or e.get("user") != rec.user:
            continue
        started = _at(e.get("started"))
        if started is None or started >= since - SLACK:
            continue
        rows.append((day, e))
        first_start = min(first_start, started)
        any_ok = any_ok or bool(e.get("ok"))
    if not any_ok:
        try:
            rows += _yesterday_tail(eng.state.read_ledger, rec.script, rec.user, day, first_start)
        except Exception:
            log.warning("补跑：前一天的账本读不出来，跨午夜那几次没记上补跑做成", exc_info=True)
    _TIE_UP[rec.run_id] = (day, rec.script, rows, when)
    # 持久化 _TIE_UP 到当日 marker，防止 on_record 与 after_outcome 之间中继重启后丢失待结账列表
    ent["tie_up"] = {
        "day": day,
        "script": rec.script,
        "when": when,
        "rows": [[d, e.get("run_id"), bool(e.get("ok")), bool(e.get("incomplete"))]
                 for d, e in rows if e.get("run_id")],
    }
    _put(eng.cfg.state_dir, day, marker, rec.script, ent)
    log.info("✅ 补跑：%s %s AUTO-MAS 记成功，等结果核对过了再记到之前那几次上", rec.script, rec.run_id)


# run_id -> (dispatch day, script, ledger rows, HH:MM) of a make-up provisionally booked OK,
# until its outcome check is done.
_TIE_UP: dict[str, tuple] = {}


def _pop_persisted_tie_up(state_dir, script: str, started: datetime, run_id: str):
    """重启恢复：从 marker 里取回持久化的 tie_up 账目（并清掉 marker 上的 tie_up 字段）。"""
    if not state_dir or script not in SCRIPTS or started is None:
        return None
    for d, marker, ent in _booked_ok(state_dir, script, started, run_id):
        tu = ent.pop("tie_up", None)
        if isinstance(tu, dict):
            _write_marker(state_dir, d, marker)
            rows = [
                (str(r[0]), {"run_id": r[1], "ok": bool(r[2]), "incomplete": bool(r[3])})
                for r in (tu.get("rows") or [])
                if isinstance(r, (list, tuple)) and len(r) >= 4 and r[1]
            ]
            return str(tu.get("day") or d), str(tu.get("script") or script), rows, str(tu.get("when") or "")
    return None


def _booked_ok(state_dir, script: str, started: datetime, run_id: str):
    """(day, marker, entry) of each make-up of `script` on_record booked OK with the record
    `run_id`, on the markers of `started`'s day and the day before (_recent)."""
    for d, marker in _recent(state_dir, started):
        ent = marker.get(script)
        if isinstance(ent, dict) and ent.get("record") == run_id and ent.get("result") == OK:
            yield d, marker, ent


def _clear_persisted_tie_up(state_dir, day: str, script: str, run_id: str) -> None:
    if not state_dir:
        return
    marker = read_marker(state_dir, day)
    ent = marker.get(script)
    if isinstance(ent, dict) and ent.get("record") == run_id and "tie_up" in ent:
        ent.pop("tie_up", None)
        _put(state_dir, day, marker, script, ent)


def is_pending_ok(state_dir, rec) -> bool:
    """True when `rec` is a make-up on_record provisionally booked OK whose outcome check
    has not settled yet (either in `_TIE_UP` or on disk after a mid-booking replay)."""
    run_id = getattr(rec, "run_id", None)
    if not run_id:
        return False
    if run_id in _TIE_UP:
        return True
    script = getattr(rec, "script", None)
    started = getattr(rec, "started", None)
    if script not in SCRIPTS or started is None or not state_dir:
        return False
    return any(True for _ in _booked_ok(state_dir, script, started, run_id))


def _undone_note(undone: str) -> str:
    """Short plain-Chinese reason for a make-up AUTO-MAS booked OK but outcome check rejected."""
    from ark_relay.core import texts  # noqa: PLC0415
    from ark_relay.features.handle import undone_label  # noqa: PLC0415
    label = undone_label(undone)
    if texts.outcome_settings_only(undone):
        return "跑完了，但设置被重置成默认值" + (f"：{label}" if label else "")
    return "跑完了但没干完" + (f"：{label}" if label else "")


def _mark_outcome_failed(eng, day: str, script: str, run_id: str, undone: str) -> bool:
    """Revert a make-up marker that on_record provisionally booked OK back to FAILED
    when _verify_outcome found work undone. Returns True when the marker changed."""
    marker = read_marker(eng.cfg.state_dir, day)
    ent = marker.get(script)
    if not isinstance(ent, dict) or ent.get("record") != run_id or ent.get("result") != OK:
        return False
    why = _undone_note(undone)
    prep = str(ent.get("prep_note") or "").strip()
    ent["result"] = FAILED
    ent["note"] = f"{why}；{prep}" if prep else why
    ent.pop("tie_up", None)
    _put(eng.cfg.state_dir, day, marker, script, ent)
    return True


def after_outcome(eng, rec, undone: "str | None") -> None:
    """The make-up `rec`'s outcome check is done (`undone`: its 没干成 paragraph, None when
    all was done). Done: mark the failures it made up for (raw.makeup_ok) and clear the
    earlier rounds' incomplete. Undone: revert the day's make-up marker from OK back to
    FAILED (with what was left undone) and leave the earlier rows as they are - the
    record's own alarm says what is still missing. A record that is not a make-up booked
    OK does nothing."""
    run_id = getattr(rec, "run_id", None)
    got = _TIE_UP.pop(run_id, None)
    if got is None and run_id:
        got = _pop_persisted_tie_up(
            getattr(eng.cfg, "state_dir", None),
            getattr(rec, "script", ""),
            getattr(rec, "started", None),
            run_id,
        )
    if got is None:
        # Replay after a crash between on_record and _verify_outcome: on_record skipped
        # re-booking the same run_id, so still revert the marker on disk when undone.
        if not (undone and getattr(rec, "script", None) in SCRIPTS and getattr(rec, "started", None) is not None):
            return
        found = next(_booked_ok(eng.cfg.state_dir, rec.script, rec.started, run_id), None)
        if found is None:
            return
        got = (found[0], rec.script, [], "")
    day, script, rows, when = got
    if undone:
        _mark_outcome_failed(eng, day, script, run_id, undone)
        log.info("补跑：%s %s AUTO-MAS 记成功，但结果核对没过，改记为补跑没成、之前那几次不算补上",
                 rec.script, rec.run_id)
        return
    for d, e in rows:
        if not e.get("ok"):
            eng.state.mark_raw(d, e["run_id"], "makeup_ok", when)
        elif e.get("incomplete"):
            # The make-up ran the whole script again and it went through.
            eng.state.mark_incomplete(d, e["run_id"], "")
    _clear_persisted_tie_up(getattr(eng.cfg, "state_dir", None), day, script, run_id)
    r_raw = getattr(rec, "raw", None) or {}
    if rec.script == "MAA" and (r_raw.get("stages") or r_raw.get("sanity_spent")):
        st_s = "/".join(str(x) for x in (r_raw.get("stages") or [])) or "当前关"
        log.info("✅ 补跑：%s %s 走通（补刷了 %s、花了 %d 理智）", rec.script, rec.run_id, st_s, int(r_raw.get("sanity_spent") or 0))
    else:
        log.info("✅ 补跑：%s %s 走通", rec.script, rec.run_id)
