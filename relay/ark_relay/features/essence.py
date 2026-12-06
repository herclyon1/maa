"""MaaEnd's essence farming (基质刷取, task AutoEssence) in the AUTO-MAS master.

* `pick_weapons` - target mode (AutoEssenceMenu = Target) farms toward exactly the given
  weapons: each weapon-type switch on when one of its weapons is given, off otherwise, and
  that type's list holds exactly the given ones. Run once by hand
  (scripts/mac/lib/maaend_essence_pick.py).
* `to_filler` - filler mode (刷垫子): AutoEssenceMenu = Random, AutoEssenceDoOverride
  (使用刻写券) off, AutoEssenceChooseLocation = every region. The upstream description
  that 藏剑谷 / 清波寨 succeed most often is outdated per the owner; every region is
  ticked. Nothing else in the task changes (领取方式, 循环, 应急理智加强剂 stay).
  The relay does this by itself (`on_record` + `step`) once a MaaEnd record shows target
  mode ending with 「勾选武器的基质均已满足，结束任务」 (raw["maaend_essence_met"],
  collector_maaend._farm_one), and only while the master is still in target mode: the
  master's own mode is the idempotency key, so a later run already in filler mode, or one
  the owner put back in another mode by hand, is left alone until the next such ending.
  Once switched, `step` writes the ledger note and enqueues an `endfield_essence_filler`
  friend WeChat notice (`friend_events.py`, never pushed to the group).

Every option name, case and default comes from MaaEnd's own definitions
(tasks/AutoEssence/AutoEssence.json, Location/ChooseLocation.json, Target/Target.json,
v2.33.0-rc.1); a definition that is not there refuses the change. A write happens only
when no AUTO-MAS task runs and no make-up or collect retry has a temporary change in the
master; the whole file is read, changed, backed up (config.backup_file, tag
essence-<what>), written atomically and read back whole.
"""
from __future__ import annotations

import copy
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from ark_relay.core import notify, texts
from ark_relay.core.config import SERVER_TZ, atomic_write_text, backup_file, quarantine_corrupt_file, read_json_loud
from ark_relay.features.makeup import _at  # an ISO stamp read back, naive ones on SERVER_TZ

log = logging.getLogger("ark.essence")

TASK, MENU, TARGET, RANDOM = "AutoEssence", "AutoEssenceMenu", "Target", "Random"
OVERRIDE, REGIONS, TYPE_PREFIX = "AutoEssenceDoOverride", "AutoEssenceChooseLocation", "AutoEssenceWeaponType"

# State store: the SATISFIED record waiting for a safe moment, and the last one handled.
SECTION, PENDING, DONE_FOR = "updates", "essence_filler_pending", "essence_filler_done_for"
# Ledger raw key on the SATISFIED record's line once filler mode is set (ledger_rows).
RAW_KEY = "maaend_essence_filler"


class Refused(Exception):
    """The change is not made; the message says why (Chinese, it may reach the group)."""


@dataclass
class Result:
    changed: bool = False
    before: dict = field(default_factory=dict)
    after: dict = field(default_factory=dict)
    note: str = ""            # why nothing changed, or the backup file name
    names: list = field(default_factory=list)   # the target weapons' names, for the report


# ---------------------------------------------------------------- definitions

def _weapon_types(opts: dict) -> dict[str, str]:
    """{type switch: its weapon list} from the Target case of AutoEssenceMenu: each
    AutoEssenceWeaponType* switch whose "Yes" case opens one checkbox list."""
    out: dict[str, str] = {}
    target_case = next((c for c in opts[MENU].get("cases") or () if c.get("name") == TARGET), {})
    for sw in target_case.get("option") or ():
        if not str(sw).startswith(TYPE_PREFIX):
            continue
        d = opts.get(sw) or {}
        lists = next((c for c in d.get("cases") or () if c.get("name") == "Yes"), {}).get("option") or ()
        if d.get("type") != "switch" or len(lists) != 1 or (opts.get(lists[0]) or {}).get("type") != "checkbox":
            raise Refused(f"MaaEnd 的 {sw} 不是「开关 + 一张武器表」的样子，不动配置")
        out[str(sw)] = str(lists[0])
    if not out:
        raise Refused("MaaEnd 的目标选择里找不到武器类型，不动配置")
    return out


def mode(doc: dict) -> str:
    """The master's AutoEssenceMenu case ('' when it is not set)."""
    from ark_relay.core import mastercfg  # noqa: PLC0415
    task = mastercfg._maaend_task(doc, TASK) or {}
    return str(((task.get("optionValues") or {}).get(MENU) or {}).get("caseName") or "")


# ---------------------------------------------------------------- the two changes (pure)

def pick_weapons(doc: dict, opts: dict, ids: list[str]) -> Result:
    """Target mode farms toward exactly `ids`. Refused unless the master is in target mode."""
    from ark_relay.core import mastercfg  # noqa: PLC0415
    if (task := mastercfg._maaend_task(doc, TASK)) is None:
        raise Refused("母本里没有基质刷取（AutoEssence），不动配置")
    ov = task.setdefault("optionValues", {})
    if (cur := mode(doc)) != TARGET:
        raise Refused(f"基质刷取现在不是「目标选择」（是 {cur or '没设'}），不动武器")
    types = _weapon_types(opts)
    by_weapon = {str(c["name"]): lst for lst in types.values() for c in (opts[lst].get("cases") or ()) if c.get("name")}
    want: dict[str, list[str]] = {}
    for wid in ids:
        if (lst := by_weapon.get(wid)) is None:
            raise Refused(f"MaaEnd 的武器表里没有 {wid}，不动配置")
        if wid not in want.setdefault(lst, []):
            want[lst].append(wid)
    if not want:
        raise Refused("一把武器都没给，不动配置")
    res = Result(before={"weapons": {lst: list((ov.get(lst) or {}).get("caseNames") or ())
                                     for sw, lst in types.items() if (ov.get(sw) or {}).get("value")}})
    for sw, lst in types.items():
        on = lst in want
        if bool((ov.get(sw) or {}).get("value")) != on or (ov.get(sw) or {}).get("type") != "switch":
            ov[sw] = {"type": "switch", "value": on}
        if on and (ov.get(lst) or {}).get("caseNames") != want[lst]:
            # Created when missing: with the switch on and no list, MaaEnd would take
            # the definition's default, every ★6 weapon of the type (Target.json).
            ov[lst] = {"type": "checkbox", "caseNames": list(want[lst])}
    res.after = {"weapons": {lst: list((ov.get(lst) or {}).get("caseNames") or ())
                             for sw, lst in types.items() if (ov.get(sw) or {}).get("value")}}
    return res


def to_filler(doc: dict, opts: dict) -> Result:
    """Filler mode, from target mode only; anything else is left as it is."""
    from ark_relay.core import mastercfg  # noqa: PLC0415
    if (task := mastercfg._maaend_task(doc, TASK)) is None:
        raise Refused("母本里没有基质刷取（AutoEssence），不动配置")
    ov, cur = task.setdefault("optionValues", {}), mode(doc)
    res = Result(before={MENU: cur, OVERRIDE: bool((ov.get(OVERRIDE) or {}).get("value")),
                         REGIONS: list((ov.get(REGIONS) or {}).get("caseNames") or ())})
    if cur != TARGET:
        res.after = dict(res.before)
        res.note = ("基质刷取已经是随机模式，不用再切" if cur == RANDOM else f"基质刷取现在是 {cur or '没设'}，不是目标选择，不动")
        return res
    # The weapons it was farming toward, for the daily report; read only when switching,
    # so a master already in another mode is never refused over the Target definitions.
    res.names = [w for sw, lst in _weapon_types(opts).items() if (ov.get(sw) or {}).get("value")
                 for w in (ov.get(lst) or {}).get("caseNames") or ()]
    regions = [str(c["name"]) for c in (opts[REGIONS].get("cases") or ()) if c.get("name")]
    if not regions:
        raise Refused(f"MaaEnd 的 {REGIONS} 一个地区都没有，不动配置")
    if RANDOM not in {str(c["name"]) for c in (opts[MENU].get("cases") or ()) if c.get("name")}:
        raise Refused(f"MaaEnd 的 {MENU} 没有 {RANDOM} 这一项，不动配置")
    ov[MENU] = {"type": "select", "caseName": RANDOM}
    ov[OVERRIDE] = {"type": "switch", "value": False}
    ov[REGIONS] = {"type": "checkbox", "caseNames": regions}
    res.after = {MENU: RANDOM, OVERRIDE: False, REGIONS: regions}
    return res


# ---------------------------------------------------------------- the file

FILLER_MIN_SANITY, FOLLOWUP_MAX_TRIES, FOLLOWUP_RETRY_GAP_S = 80, 3, 120
FOLLOWUP_STALE, FOLLOWUP_SLACK = timedelta(minutes=45), timedelta(minutes=2)

_narrow_overdue_warned: set[tuple[str, str]] = set()
_orphan_restore_warned: set[tuple[str, str]] = set()


def _followup_file(state_dir, day: str) -> Path:
    return Path(state_dir) / "essence" / f"followup-{day}.json"


def _narrow_file(state_dir) -> Path:
    return Path(state_dir) / "essence" / "narrow.json"


def _backup_file(state_dir) -> Path:
    return Path(state_dir) / "essence" / "master-backup.json"


def _broken_file(state_dir) -> Path:
    return Path(state_dir) / "essence" / "restore-failed.json"


def restore_broken(state_dir) -> bool:
    """基质补刷临时改动母本后没能恢复原样，等人工清掉之前不再碰母本。"""
    return bool(state_dir) and _broken_file(state_dir).exists()


def busy(cfg, scripts_running) -> str:
    """Why the master must not be written now; '' when it may."""
    from ark_relay.features import makeup  # noqa: PLC0415
    if scripts_running():
        return "AUTO-MAS 还有任务在跑"
    if (sd := getattr(cfg, "state_dir", None)) is not None:
        if "MaaEnd" in makeup.in_flight(sd):
            return "终末地补跑还没跑完"
        if makeup._narrow_file(sd).exists():
            return "补跑临时改过的母本还没改回"
        if _narrow_file(sd).exists():
            return "基质刷垫子补刷临时改过的母本还没改回"
    return ""


def narrow_for_filler(cfg, run_id: str, now: datetime) -> "tuple[bool, str]":
    """临时把 MaaEnd 母本收紧成只勾 AutoEssence（保留各任务原有参数与顺序），并保存完整备份。"""
    from ark_relay.core import mastercfg  # noqa: PLC0415
    from ark_relay.features import makeup  # noqa: PLC0415
    sd = getattr(cfg, "state_dir", None)
    if not sd:
        return False, "没有状态目录"
    if restore_broken(sd) or makeup.restore_broken(sd):
        return False, "上次临时改过的母本还没改回，先不动"
    if makeup._narrow_file(sd).exists():
        return False, "补跑正在临时改动母本"
    if (f := makeup._master_file(cfg)) is None:
        return False, "找不到终末地的母本"
    text = f.read_text(encoding="utf-8")
    doc = json.loads(text)
    if (cur := mode(doc)) != RANDOM:
        return False, f"基质刷取当前不是随机地区刷垫子（是 {cur or '没设'}），先不动"
    if not any(t.get("taskName") == TASK for inst in doc.get("instances") or () for t in inst.get("tasks") or ()):
        return False, "母本里没有基质刷取这一项"
    before = copy.deepcopy(makeup._snapshot(doc))
    ess_opts0 = [next((copy.deepcopy(x.get("optionValues")) for x in inst.get("tasks") or () if x.get("taskName") == TASK), None)
                 for inst in doc.get("instances") or ()]
    for inst in doc.get("instances") or ():
        ctrl = inst.get("controllerName")
        for t in inst.get("tasks") or ():
            if not (tn := str(t.get("taskName") or "")).startswith("__"):
                mastercfg.set_maaend_enabled(t, tn == TASK, ctrl)
    nf, bf = _narrow_file(sd), _backup_file(sd)
    nf.parent.mkdir(parents=True, exist_ok=True)
    if not nf.exists():
        atomic_write_text(bf, text)
        atomic_write_text(nf, json.dumps({"v": 2, "run_id": run_id, "at": now.isoformat(), "instances": before}, ensure_ascii=False))
    atomic_write_text(f, json.dumps(doc, ensure_ascii=False, indent=2))
    back = json.loads(f.read_text(encoding="utf-8"))
    flags_ok = all(bool(t.get("enabled")) == (t.get("taskName") == TASK)
                   for inst in back.get("instances") or () for t in inst.get("tasks") or ()
                   if not str(t.get("taskName") or "").startswith("__"))
    back_opts = [next((x.get("optionValues") for x in inst.get("tasks") or () if x.get("taskName") == TASK), None)
                 for inst in back.get("instances") or ()]
    if not flags_ok or mode(back) != RANDOM or back_opts != ess_opts0:
        log.warning("基质刷垫子补刷：单跑设置写完后核对不对，改回原样")
        _, r_err = try_restore(cfg)
        if r_err:
            log.debug("基质刷垫子补刷：核对失败后把终末地母本改回原样也没成（%s）", r_err)
            log.warning("基质刷垫子补刷：核对失败后把终末地母本改回原样也没成")
            return False, f"单跑基质刷取后读出来不对，且改回原样失败（{r_err}）"
        return False, "单跑基质刷取后读出来不对，已改回原样"
    return True, ""


def restore(cfg, notifier=None) -> str:
    return try_restore(cfg, notifier)[0]


def try_restore(cfg, notifier=None) -> "tuple[str, str]":
    """把临时改为只跑基质刷取的 MaaEnd 母本改回原样；永不向外抛异常。"""
    from ark_relay.features import makeup  # noqa: PLC0415
    if not (sd := getattr(cfg, "state_dir", None)):
        return "", ""
    return makeup.restore_narrowed_master(
        cfg, narrow_file=_narrow_file(sd), backup_file=_backup_file(sd), broken_file=_broken_file(sd),
        alert_title=texts.ESSENCE_FOLLOWUP_RESTORE_FAILED, label="基质刷垫子补刷",
        ok_suffix="切刷垫子补刷时临时改过", notifier=notifier, logger=log)


def _read_followup(state_dir, day: str) -> dict:
    if not state_dir:
        return {}
    f = _followup_file(state_dir, day)
    data, corrupt = read_json_loud(f, what=f"终末地基质补刷记录（{day}）", logger=log, expect_type=dict)
    if corrupt:
        # 坏文件不能卡住关机和日报：挪开当作没有记录，隔离不了也照样放行
        moved = quarantine_corrupt_file(f)
        if moved is not None:
            log.info("终末地基质补刷记录（%s）损坏已隔离至 %s，不阻塞日报与关机", day, moved.name)
        else:
            log.info("终末地基质补刷记录（%s）损坏且未能隔离，跳过本记录，不阻塞日报与关机", day)
        return {}
    return data if isinstance(data, dict) else {}


def _write_followup(state_dir, day: str, rec: dict) -> None:
    f = _followup_file(state_dir, day)
    f.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(f, json.dumps(rec, ensure_ascii=False, indent=1))


def filler_still_running(state_dir, now: "datetime | None" = None) -> bool:
    """开机恢复用：判断是否有切刷垫子后的单跑补刷还在 AUTO-MAS 里运行。"""
    if not state_dir:
        return False
    cur = (now or datetime.now(tz=SERVER_TZ)).astimezone(SERVER_TZ)
    days = ((cur - timedelta(days=1)).strftime("%Y-%m-%d"), cur.strftime("%Y-%m-%d"))
    if not any((rec := _read_followup(state_dir, d)).get("result") == "dispatched"
               and (sent := _at(rec.get("dispatched_at"))) is not None and cur - sent <= FOLLOWUP_STALE
               for d in days):
        return False
    from ark_relay.core import engine  # noqa: PLC0415
    snap = engine._automas_snapshot()
    return snap is not None and engine._script_unfinished(snap, "MaaEnd")


def _narrow_created_at(sd) -> "datetime | None":
    """narrow.json 是什么时候写下的：优先读里面的 at，读不出来就用文件修改时间。"""
    nf = _narrow_file(sd)
    if not nf.exists():
        return None
    saved, _corrupt = read_json_loud(nf, what="基质补刷临时改动记录", logger=log, expect_type=dict)
    if isinstance(saved, dict) and (t := _at(saved.get("at"))) is not None:
        return t
    try:
        return datetime.fromtimestamp(nf.stat().st_mtime, tz=SERVER_TZ)
    except OSError:
        return None


def holding(eng, now: "datetime | None" = None) -> str:
    """日报与关机等待：切刷垫子后正在等/跑单跑补刷时返回中文原因，否则返回 ''。"""
    if not (sd := getattr(getattr(eng, "cfg", None), "state_dir", None)):
        return ""
    cur = (now or datetime.now(tz=SERVER_TZ)).astimezone(SERVER_TZ)
    today = cur.strftime("%Y-%m-%d")
    for d in ((cur - timedelta(days=1)).strftime("%Y-%m-%d"), today):
        rec = _read_followup(sd, d)
        if (d == today and rec.get("result") in ("booked", "couldnt_run")) or (
                rec.get("result") == "dispatched" and (sent := _at(rec.get("dispatched_at"))) is not None and cur - sent <= FOLLOWUP_STALE):
            return texts.ESSENCE_FOLLOWUP_WAIT
    if not _narrow_file(sd).exists():
        _narrow_overdue_warned.difference_update({k for k in _narrow_overdue_warned if k[0] == str(sd)})
        _orphan_restore_warned.difference_update({k for k in _orphan_restore_warned if k[0] == str(sd)})
        return ""
    if restore_broken(sd):
        return ""                       # 改回已经彻底失败并发过群告警，不再挡关机和日报
    if (created := _narrow_created_at(sd)) is None:
        return ""
    if -FOLLOWUP_SLACK <= cur - created <= FOLLOWUP_STALE:
        return texts.ESSENCE_FOLLOWUP_WAIT
    key = (str(sd), created.isoformat())
    if key not in _narrow_overdue_warned:
        _narrow_overdue_warned.add(key)
        log.warning("基质刷垫子临时母本记录超过 45 分钟仍未改回，不再卡住关机与日报，已交由这边核查")
    return ""


def next_moment(state_dir, now: "datetime | None" = None) -> "tuple[datetime, str] | None":
    """Engine.next_deadline：到点重试失败的补刷派跑，或核对派下去的补刷是否超时。"""
    if not state_dir:
        return None
    cur = (now or datetime.now(tz=SERVER_TZ)).astimezone(SERVER_TZ)
    today, cands = cur.strftime("%Y-%m-%d"), []
    for d in ((cur - timedelta(days=1)).strftime("%Y-%m-%d"), today):
        rec = _read_followup(state_dir, d)
        if not rec or (sent := _at(rec.get("dispatched_at"))) is None:
            continue
        res = rec.get("result")
        if res == "couldnt_run" and d == today and (at := sent + timedelta(seconds=FOLLOWUP_RETRY_GAP_S)) > cur:
            cands.append((at, "基质刷垫子补刷再派一次"))
        elif res == "dispatched" and (at := sent + FOLLOWUP_STALE + timedelta(seconds=1)) > cur:
            cands.append((at, "核对基质刷垫子补刷有没有跑起来"))
    if _narrow_file(state_dir).exists() and not restore_broken(state_dir) and (created := _narrow_created_at(state_dir)) is not None:
        if (at := created + FOLLOWUP_STALE + timedelta(seconds=1)) > cur:
            cands.append((at, "核对基质刷垫子临时母本是否已改回"))
    return min(cands) if cands else None


def apply(cfg, change, tag: str, *args) -> Result:
    """Read the master, run `change(doc, opts, *args)`, and when it changed something
    back the file up, write it and read it back whole. Raises Refused."""
    from ark_relay.core import mastercfg  # noqa: PLC0415
    f = mastercfg.maaend_master(cfg.automas_dir) if cfg.automas_dir else None
    if not f or not f.is_file():
        raise Refused("找不到 MaaEnd 的母本")
    doc = json.loads(f.read_bytes().decode("utf-8"))
    orig = copy.deepcopy(doc)
    opts, _ = mastercfg._maaend_defs(cfg.maaend_dir)
    for name in (MENU, OVERRIDE, REGIONS):
        if not opts.get(name):
            raise Refused(f"MaaEnd 的定义里找不到 {name}，不动配置")
    res = change(doc, opts, *args)
    if doc == orig:
        res.changed, res.note = False, res.note or "母本本来就是这样，没有改动"
        return res
    bak = backup_file(f, f"essence-{tag}")
    atomic_write_text(f, json.dumps(doc, ensure_ascii=False, indent=2))
    try:
        back = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise Refused(f"写进去之后读不出来（{type(exc).__name__}），{bak.name} 是原样") from exc
    if back != doc:
        raise Refused(f"写进去之后读出来和写的不一样，{bak.name} 是原样")
    res.changed, res.note = True, bak.name
    return res


_STAR_PREFIX = re.compile(r"^★\d+\s*")


def weapon_names(maaend_dir, ids: list[str]) -> list[str]:
    """Chinese names from MaaEnd's own language pack (iconRecognition.name.<id>,
    falling back to weapon.<id> without its leading ★N rarity prefix); an id it
    does not name stays as it is."""
    from ark_relay.core import mastercfg  # noqa: PLC0415
    table = mastercfg._Locale(Path(maaend_dir) if maaend_dir else None).table
    return [str(table.get(f"iconRecognition.name.{w}")
                or ((_STAR_PREFIX.sub("", str(raw)).strip()) if (raw := table.get(f"weapon.{w}")) else "")
                or w) for w in ids]


# ---------------------------------------------------------------- the relay's part

def _store(eng):
    return eng.state.store


def on_record(eng, rec, day: str) -> None:
    """A MaaEnd record whose essence task ended with every ticked weapon satisfied:
    remember it, so `step` switches to filler mode at the next safe moment. `day` is
    the ledger day the record is booked on (records.run_day). Also settle any
    dispatched filler follow-up run (including manual-stop runs) and restore the master."""
    raw, cfg = rec.raw or {}, eng.cfg
    sd = getattr(cfg, "state_dir", None)
    if rec.script == "MaaEnd" and not getattr(rec, "transitional", False) and sd:
        started = rec.started if rec.started.tzinfo else rec.started.replace(tzinfo=SERVER_TZ)
        rec_day_dt = started.astimezone(SERVER_TZ)
        for d in ((rec_day_dt - timedelta(days=1)).strftime("%Y-%m-%d"), rec_day_dt.strftime("%Y-%m-%d")):
            fup = _read_followup(sd, d)
            if fup.get("result") != "dispatched" or (sent := _at(fup.get("dispatched_at"))) is None or started < sent - FOLLOWUP_SLACK:
                continue
            if fup.get("record") != rec.run_id:
                finished = rec.finished if rec.finished.tzinfo else rec.finished.replace(tzinfo=SERVER_TZ)
                fup.update(result="landed", record=rec.run_id, finished_at=finished.astimezone(SERVER_TZ).isoformat())
                _write_followup(sd, d, fup)
            back, r_err = try_restore(cfg, getattr(eng, "notifier", None))
            if back:
                log.info("🔁 %s", back)
            elif r_err:
                log.debug("基质刷垫子补刷：这一趟跑完后把终末地母本改回原样失败（%s）", r_err)
                log.warning("基质刷垫子补刷：这一趟跑完后把终末地母本改回原样失败")
            log.info("基质刷垫子补刷：这一趟的记录到了（%s）", rec.run_id)
            break
    if rec.script != "MaaEnd" or not raw.get("maaend_essence_met") or raw.get("manual_stop"):
        return
    st = _store(eng)
    if st.get(SECTION, DONE_FOR) == rec.run_id:
        return              # this record was already acted on (a replayed record)
    st.set(SECTION, PENDING, {"run_id": rec.run_id, "day": day, "at": datetime.now(tz=SERVER_TZ).isoformat(),
                              "sanity_left": getattr(rec, "sanity", None)})
    log.info("基质刷取：%s 勾选的武器基质都已齐，等没有任务在跑时切成随机地区刷垫子", rec.run_id)


# A pending switch's count of reads / writes of the master that failed with an OSError, and
# the last one's words. The step runs once a tick; this many in a row is a fault (the same
# number of tries as a push, notify._RETRIES).
OS_TRIES, OS_LAST = "os_tries", "os_last"
OS_ATTEMPTS = notify._RETRIES


def _restore_logged(cfg, notifier, failed: str) -> None:
    """try_restore, its success said at info and its failure logged as `failed` (one %s: why)."""
    back, err = try_restore(cfg, notifier)
    if back:
        log.info("🔁 %s", back)
    elif err:
        log.warning(failed, err)


def _alarm_followup(state_dir, d: str, fup: dict, why: str, at: datetime) -> None:
    """基质刷垫子单跑补刷彻底没成时：记成放弃（result=gave_up，note=why）写回，同一份记录只发一次群警报。"""
    fup.update(result="gave_up", note=why)
    if fup.get("alarmed"):
        _write_followup(state_dir, d, fup)
        return
    from ark_relay.features import errwatch  # noqa: PLC0415
    fup["alarmed"] = at.isoformat()
    _write_followup(state_dir, d, fup)
    left = fup.get("sanity_left")
    left_i = int(left) if isinstance(left, int) and not isinstance(left, bool) else 0
    body = f"基质刷取已切成随机地区刷垫子，还剩 {left_i} 点理智，原本要单跑一次刷掉，但没安排下去：{why}。剩余理智等下一班再刷"
    log.warning("%s", body, extra=errwatch.alarm(texts.ESSENCE_FOLLOWUP_FAILED, body))


def _settle_followup(eng, at: datetime) -> None:
    """检查基质刷垫子补刷是否超时、跨天未跑，或残留窄化母本需改回。"""
    cfg = eng.cfg
    if not (sd := getattr(cfg, "state_dir", None)):
        return
    notifier = getattr(eng, "notifier", None)
    yday, today, any_active = (at - timedelta(days=1)).strftime("%Y-%m-%d"), at.strftime("%Y-%m-%d"), False
    for d in (yday, today):
        if not (fup := _read_followup(sd, d)):
            continue
        res = fup.get("result")
        fresh = res == "dispatched" and (sent := _at(fup.get("dispatched_at"))) is not None and at - sent <= FOLLOWUP_STALE
        if res == "dispatched" and not fresh:
            if filler_still_running(sd, at) or eng._scripts_running():
                continue
            _restore_logged(cfg, notifier, "基质刷垫子补刷超时后母本没能改回（%s）")
            _alarm_followup(sd, d, fup, "派下去超过 45 分钟还没出结果", at)
        elif d == yday and res in ("booked", "couldnt_run"):
            if not eng._scripts_running():
                _restore_logged(cfg, notifier, "跨天清理基质刷垫子补刷时母本没能改回（%s）")
            _alarm_followup(sd, d, fup, "跨天了还没安排上", at)
        elif res in ("landed", "gave_up") and _narrow_file(sd).exists() and not eng._scripts_running():
            _restore_logged(cfg, notifier, "基质刷垫子补刷收尾时母本没能改回（%s）")
        if (d == today and fup.get("result") in ("booked", "couldnt_run")) or fresh:
            any_active = True
    if not _narrow_file(sd).exists() or restore_broken(sd) or any_active or eng._scripts_running() or filler_still_running(sd, at):
        return
    back, err = try_restore(cfg, notifier)
    if back:
        log.info("🔁 %s", back)
        _orphan_restore_warned.difference_update({k for k in _orphan_restore_warned if k[0] == str(sd)})
    elif err and (str(sd), err) not in _orphan_restore_warned:
        _orphan_restore_warned.add((str(sd), err))
        log.warning("基质刷垫子补刷残留临时母本没能改回（%s），已交由这边核查", err)


def step(eng, now: datetime | None = None, *, friend_post=None, friend_sync: bool = False) -> None:
    """Engine tick step: settle/dispatch filler follow-up and carry out pending Target->Random switches."""
    at, cfg = (now or datetime.now(tz=SERVER_TZ)).astimezone(SERVER_TZ), eng.cfg
    sd, today = getattr(cfg, "state_dir", None), at.strftime("%Y-%m-%d")
    if sd:
        _settle_followup(eng, at)
    st = _store(eng)
    pending = st.get(SECTION, PENDING)
    if isinstance(pending, dict) and pending.get("run_id"):
        if why := busy(cfg, eng._scripts_running):
            if why != getattr(eng, "_essence_wait_note", ""):
                eng._essence_wait_note = why
                log.info("基质刷取：切刷垫子等着（%s）", why)
            return
        eng._essence_wait_note = ""
        run_id, tries, fail_why = str(pending["run_id"]), int(pending.get(OS_TRIES) or 0), ""
        from ark_relay.features import errwatch  # noqa: PLC0415
        # Whatever the switch came to, the follow-up run below still gets its turn this tick.
        try:
            res = apply(cfg, to_filler, "filler")
        except OSError as exc:
            tries += 1
            if tries < OS_ATTEMPTS:
                st.set(SECTION, PENDING, dict(pending, **{OS_TRIES: tries, OS_LAST: f"{type(exc).__name__}: {exc}"}))
                log.info("基质刷取：切刷垫子时母本读写没成（第 %d 次，%s: %s），下一轮再试", tries, type(exc).__name__, exc)
            else:
                fail_why = f"连着 {tries} 次读写母本没成：{type(exc).__name__}: {exc}"
        except Exception as exc:  # noqa: BLE001 - Refused or a broken file: said once, not retried
            fail_why = str(exc) if isinstance(exc, Refused) else f"{type(exc).__name__}: {exc}"
        else:
            st.pop(SECTION, PENDING)
            st.set(SECTION, DONE_FOR, run_id)
            if tries:
                # 瞬态文件占用重试成功：记 info（不进日报、不刷群）；连败耗尽已由 _give_up 直推企微群。
                log.info("基质刷取：切刷垫子前面 %d 次读写母本没成，这次成了\n上一次：%s", tries, pending.get(OS_LAST) or "?")
            if not res.changed:
                log.info("基质刷取：%s 之后没切（%s）", run_id, res.note)
            else:
                names = weapon_names(cfg.maaend_dir, res.names)
                eng.state.mark_raw(str(pending.get("day") or ""), run_id, RAW_KEY, {"at": at.isoformat(), "weapons": names})
                log.info("基质刷取：已切成随机地区刷垫子、刻写券关了（%s 之后；%s → %s；原文件备份为 %s）", run_id, res.before, res.after, res.note)
                if (target := cfg if sd else getattr(getattr(eng, "state", None), "dir", None)) is not None:
                    try:
                        from ark_relay.features import friend_events  # noqa: PLC0415
                        friend_events.emit_endfield_essence_filler(target, run_id=run_id, weapons=names, now=at, post=friend_post, sync=friend_sync)
                    except Exception:
                        log.warning("基质切刷垫子好友提醒入队失败（%s）", run_id, exc_info=True)
                if sd and str(pending.get("day") or "") == today:
                    left = pending.get("sanity_left")
                    if not (isinstance(left, int) and not isinstance(left, bool)):
                        log.info("基质刷垫子：这次没读到剩余理智，不自动补刷")
                    elif left < FILLER_MIN_SANITY:
                        log.info("基质刷垫子：只剩 %d 点理智（不足 %d），不单独补刷", left, FILLER_MIN_SANITY)
                    elif _read_followup(sd, today):
                        log.info("基质刷垫子：今天（%s）已有补刷记录，不再重复安排", today)
                    else:
                        _write_followup(sd, today, {"v": 1, "day": today, "run_id": run_id, "sanity_left": left,
                                                    "booked_at": at.isoformat(), "result": "booked", "tries": 0})
                        log.info("基质刷垫子：还剩 %d 点理智（≥%d），先记下等空闲时单跑一次刷垫子", left, FILLER_MIN_SANITY)
                if (push := getattr(eng, "_push_state", None)) is not None:
                    try:
                        push("基质切刷垫子")
                    except Exception:
                        log.exception("基质切刷垫子后状态没能上报到手机")
        if fail_why:
            st.pop(SECTION, PENDING)
            st.set(SECTION, DONE_FOR, run_id)
            body = texts.essence_filler_failed(fail_why)
            log.warning("%s", body, extra=errwatch.alarm(texts.ESSENCE_FILLER_FAILED, body))
    if not sd or (fup := _read_followup(sd, today)).get("result") not in ("booked", "couldnt_run"):
        return
    if fup.get("result") == "couldnt_run" and (last := _at(fup.get("dispatched_at"))) is not None and (at - last).total_seconds() < FOLLOWUP_RETRY_GAP_S:
        return
    from ark_relay.features import hardlock, makeup, modes  # noqa: PLC0415
    why = (
        "调试模式开着" if modes.debug_active(sd, at) else
        "硬锁生效中" if hardlock.active(sd) else
        "快到早晨断电点了" if hardlock.before_power_cut(at) else
        makeup._blocked(eng, at) or (
            "AUTO-MAS 还有任务在跑" if eng._scripts_running() else
            "终末地补跑还没跑完" if "MaaEnd" in makeup.in_flight(sd) else
            "补跑临时改过的母本还没改回" if makeup._narrow_file(sd).exists() else ""
        )
    )
    if why:
        if why != getattr(eng, "_essence_followup_wait_note", ""):
            eng._essence_followup_wait_note = why
            log.info("基质刷垫子补刷等着（%s）", why)
        return
    eng._essence_followup_wait_note = ""
    ok_narrow, why_narrow = narrow_for_filler(cfg, str(fup.get("run_id") or ""), at)
    if not ok_narrow:
        _alarm_followup(sd, today, fup, why_narrow, at)
        return
    tries = int(fup.get("tries") or 0) + 1
    fup.update(result="dispatched", dispatched_at=at.isoformat(), tries=tries)
    _write_followup(sd, today, fup)      # write before dispatch: crash safety against double run
    try:
        ok, msg = makeup._dispatch("MaaEnd")
    except Exception as exc:  # noqa: BLE001 - dispatch failure must restore master & not crash tick
        ok, msg = False, f"{type(exc).__name__}: {exc}"
    if not ok:
        _restore_logged(cfg, getattr(eng, "notifier", None), "基质刷垫子补刷没派出去后母本没能改回（%s）")
        res_next = "gave_up" if tries >= FOLLOWUP_MAX_TRIES else "couldnt_run"
        fup.update(result=res_next, note=msg)
        _write_followup(sd, today, fup)
        log.info("基质刷垫子补刷：没派下去（第 %d 次，%s）", tries, msg)
        if res_next == "gave_up":
            _alarm_followup(sd, today, fup, msg, at)
        return
    from ark_relay.core import engine  # noqa: PLC0415
    engine.forget_scripts_cache()
    log.info("🔁 基质刷垫子补刷：还剩 %s 点理智，已单跑一次终末地 → %s", fup.get("sanity_left", "?"), msg)
