"""Stage gate: before MAA is handed a stage, check that MAA can navigate to it.

Why: when MAA core cannot navigate to the Fight task's stage it logs 「Cannot set
stage」, set_params fails, and the whole MAA run stops (infrastructure, recruiting,
everything), on every AUTO-MAS retry. stages.json knowing a stage is not enough: the
navigation task (e.g. "YW-4" in resource/tasks/Stages/YW.json) must exist.

**MAA's own decision, replicated** (MAA dev-v2):

* src/MaaCore/Task/Interface/FightTask.cpp ~124-151 (set_params): stage "" ->
  LastOrCurBattleBegin, no navigation, always fine. "SSReopen-XX" (exactly 11
  characters) -> set_stage_name("XX-OpenOpt") must succeed. Anything else ->
  set_stage_name(stage) must succeed, or 「Cannot set stage」 and set_params fails.
* src/MaaCore/Task/Fight/StageNavigationTask.cpp 43-135 (set_stage_name): a task
  named exactly `stage` exists -> fine. Otherwise the name must match
  `^([A-Za-z]{0,3})(\\d{1,2})-(\\d{1,2})(?:-?(\\w+))*$` (YW-4 does not: no digit after
  the prefix, so 「not main line stage」), and task `Episode<chapter>` must exist. A
  difficulty suffix (the last `(\\w+)` repetition, capitalised by MAA) is allowed only
  for chapter 10-14 (Normal / Hard -> ChapterDifficultyNormal / ChapterDifficultyHard)
  and chapter >= 15 (Hard -> ChangeToRaidDifficulty + RaidConfirm, Normal ->
  ChangeToNormalDifficulty + NormalConfirm), and those tasks must exist. The chapter
  modes are integer ranges in get_chapter_difficulty_mode, replicated exactly.
* "Tasks that exist" = the top-level keys of every *.json under
  `<maa>/resource/tasks` (recursive: tasks.json, Stages/, MiniGame/, Roguelike/ ...)
  and `<maa>/cache/resource/tasks` (hot updates; MAA's log at 09:03:04 loads both).
  Only these two bounded folders are read. A name containing "@" that is not a key
  is "unknown": MAA can derive such a task from a template, which is not replicated.
  boost's \\w / \\d on std::string are ASCII, hence re.ASCII here.

**Safety.** A false "no" would cancel a whole MAA run, so "no" is answered only when
both folders were read and the rules above say the task is definitely absent.
`resource/tasks` missing, any file that cannot be read or parsed -> "unknown", never a
block, with one WARNING (errwatch pushes every WARNING to the group, so a broken MAA
install is still heard about) - at most once per due on the tick (kept in the due's
row, `warned`), once per refused order at set time. A missing `cache/resource/tasks` is no hot update.

**Which stage AUTO-MAS will send** (app/task/Maa/AutoProxy.py set_maa, ~842-897):
StageMode "Fixed" -> Info.Stage / Stage_1 / Stage_2 / Stage_3, otherwise
plans.yaml data[<StageMode uuid>] with Info.Mode ALL -> group "ALL", Weekly -> the weekday
group of the game day (MaaPlanConfig.get_current_info: game_now, UTC+4 for the CN
servers, i.e. 04:00 Beijing). "-" is dropped, "*" is sent as "" (current stage).
Only when the user's Task.IfFight is on. Deliberately NOT checked, so never blocked on:
* the activity stage of 「活动关优先」: AUTO-MAS fetches it from the network at dispatch
  time (Config.get_stage_info(refresh=True)); the relay does not poll the network;
* Stage_Remain: AutoProxy reads it from plan_data, but upstream's MAA_STAGE_KEY has no
  Stage_Remain, so it is never filled - checking it could block on a stage never sent.
With several stages in StagePlan, MAA's GUI (UseOptionalStage) picks the first one
open today - not replicated - so the run is "no" only when every stage is "no"; a
"no" first stage with a reachable alternate is "unknown" (logged at INFO). Weekly
plans: when the weekday by the UTC+4 game day and by Beijing local time give
different plans (around 04:00), "unknown". Several users: "no" when any user AUTO-MAS runs
is "no" (a user it does not run - Info.Status off, RemainedDay 0 - is not looked at); a pull
(PULL_FROM_QUEUE) only when every one is, since it takes MAA out for all of them.

**Where it runs.**
1. commands._set_stage / commands._set_config (Info.Stage*): a stage that is a
   definite "no" is refused before anything is saved, with 「MAA 走不到，修改失败」,
   the stage and the reason (texts.stage_refused); "unknown" goes through. Every
   order that sets the stage ends there (commands.apply_command): the phone page /
   App / scripts/mac/order-now.sh through boot_stages._phone_execute (live, drained
   after a run, boot backlog; the refusal is the phone's receipt), and
   scripts/mac/order.sh through inbox.Inbox._apply. The user's words asking for this
   are USER_SAID in tests/test_stagegate.py.
   Not gated: scripts/mac/mas-api.py and AUTO-MAS's own screen (they write
   AUTO-MAS directly) - the tick below still checks before the due.
2. Engine tick (`step`, every ~30 s, local files only): for each queue containing
   MAA, one check per due in [due - LEAD_MIN, due), persisted (state.json
   updates.stagegate_dues), so a relay restart does not check or alarm twice. And
   once at boot, right after AUTO-MAS answers and before the pre-update
   (boot_stages._stage_stagegate), with BOOT_LEAD_MIN: the machine is powered on at
   08:45 / 21:20 for the 09:00 / 21:30 queues (docs/OPERATIONS.md; relay.log shows the
   relay up at 08:45:2x / 21:20:2x), and the
   boot stages (the morning pre-update is budgeted up to 90 s before the queue) can
   eat the whole last 10 minutes before the loop's first tick. A boot-time "yes" /
   "unknown" is not final (row `final: False`), so the tick checks again. A "no"
   sends ONE group alarm per due. As shipped (PULL_FROM_QUEUE off) that is all
   (texts.stage_gate_warn): MAA stays in the queue and refuses the stage itself. With
   PULL_FROM_QUEUE on it also pulls MAA out of that queue only
   (commands.skip_script_in_queue; texts.stage_gate), and a boot-time "no" that a
   later file change (MAA's pre-update) turns into "yes" is put back before the due.
   Another queue / due is checked on its own.

**Putting MAA back** (PULL_FROM_QUEUE on only; records in updates.stagegate_skips, survive restarts):
* the stage becomes reachable before the due (task or config files changed) -> back
  at once, the run happens after all;
* the due is RESTORE_AFTER_MIN past and no script is running (the queue started
  without MAA and finished) -> back;
* a record from an earlier day (relay down, machine off) -> back, once nothing runs.
A failed put-back is retried every RETRY_MIN minutes (each failure is a WARNING).

**What the rest of the relay makes of a pull** (none with PULL_FROM_QUEUE off). The day's verdicts stay in
updates.stagegate_dues (KEEP_DAYS days) after the put-back: `excused` keeps the
missed-run / missing-item checks (missed.py) and the shutdown wait
(shutdown._unfinished_queues) from treating MAA's absence as a fault; for a queue the
pull left empty (an MAA-only shift) `settled_alone` silences 「没有运行」 and
`recent_pulled` lets shutdown._work_is_done count the shift as done. The daily report
lists the stopped shifts with the reason (`report_line`).
"""
from __future__ import annotations

import email.utils
import hashlib
import json
import logging
import os
import re
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ark_relay.core import config, texts
from ark_relay.core.config import SERVER_TZ
from ark_relay.core import mastercfg
from ark_relay.features import ak_activity

log = logging.getLogger("ark.stagegate")

YES, NO, UNKNOWN = "yes", "no", "unknown"

# Pull MAA out of the queue run whose stage it cannot navigate to (and put it back
# afterwards). OFF: the due only gets one group alarm (texts.stage_gate_warn), MAA
# stays in the queue, starts and is refused by MAA itself, and nothing else in the
# relay treats that run specially. Taking a script out of a queue switches part of
# the user's run off: turning this on needs a line in relay/USER-SWITCHES.txt with
# the user's own words (tests/test_user_switches.py SWITCHED_PULLS fails without it).
PULL_FROM_QUEUE = False
LEAD_MIN = 10            # check this many minutes before a due
BOOT_LEAD_MIN = 60       # the boot pass: the machine boots 15 / 10 min before the 09:00 / 21:30 due
RESTORE_AFTER_MIN = 5    # put MAA back no earlier than this after the due
RETRY_MIN = 10           # between two failed put-backs
KEEP_DAYS = 3            # verdicts kept for the report / missed checks

# StageNavigationTask.cpp stage_regex; boost \w, \d on std::string are ASCII.
_STAGE_RE = re.compile(r"^([A-Za-z]{0,3})(\d{1,2})-(\d{1,2})(?:-?(\w+))*$", re.ASCII)
_SIDESTORY_STAGE_RE = re.compile(r"^([A-Z]{2,4})-(\d{1,2})$")
_CUSTOM_STAGE_FILE = "_ark_relay_stages.json"
_STAGE_KEYS = ("Stage", "Stage_1", "Stage_2", "Stage_3")
_WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
_GAME_DAY_TZ = timezone(timedelta(hours=4))     # AUTO-MAS ARKNIGHTS_GAME_DAY_TZ, Official / Bilibili
_FMT = "%Y-%m-%d %H:%M"

_cache: dict = {"sig": None, "keys": None}
_stages_cache: dict = {"sig": None, "codes": None}
_official_acts_cache: dict = {"at": 0.0, "acts": ()}
_OFFICIAL_CACHE_TTL_S = 900.0
_STAGE_ACT_ENDPOINTS = (
    ("https://api.maa.plus/MaaAssistantArknights/api/gui/StageActivityV2.json", "StageActivityV2.json"),
    ("https://api2.maa.plus/MaaAssistantArknights/api/gui/StageActivityV2.json", "StageActivityV2.json.api2"),
)


def _fetch_stage_activity(url: str, headers: dict[str, str], timeout: float = 6.0) -> tuple[int, bytes, dict[str, str]]:
    """Conditional HTTP GET for MAA StageActivityV2.json; returns (status, body, lower-cased headers)."""
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            hdrs = {k.lower(): v for k, v in resp.headers.items()}
            return int(resp.status), resp.read(), hdrs
    except urllib.error.HTTPError as exc:
        if exc.code == 304:
            return 304, b"", {}
        raise


def _sync_stage_activity_cache(maa_dir) -> bool:
    """Do MAA's own conditional fetch of StageActivityV2.json first: newer upstream table into
    MAA's cache, with the ETag / Last-Modified upstream sent for it (nothing made up).

    MAA asks with If-None-Match from cache/etag.json when it starts. On a 200 it writes the cache
    but runs on the response body in memory (MaaApiService.TryRequest -> StageManager.LoadWebStages,
    MAA dev-v2 b97fb8a2c4), so the event stage patched into the file afterwards is not in that run's
    list, and a watcher re-patching the file on change cannot help (replayed in test_r14_and_friend_events).
    Done here, MAA gets a 304 and reads the patched file. Upstream changing between this and MAA's
    start still loses it: that run fights nothing (outcome.NO_OPEN_STAGE) and the make-up takes it.
    """
    cache_dir = Path(maa_dir) / "cache"
    etag_path = cache_dir / "etag.json"
    lm_path = cache_dir / "last_modified.json"
    if not etag_path.is_file():
        return False
    try:
        etags = json.loads(etag_path.read_text(encoding="utf-8-sig"))
        if not isinstance(etags, dict):
            return False
    except (OSError, ValueError):
        return False
    try:
        lms = json.loads(lm_path.read_text(encoding="utf-8-sig")) if lm_path.is_file() else {}
        if not isinstance(lms, dict):
            lms = {}
    except (OSError, ValueError):
        lms = {}

    gui_dir = cache_dir / "gui"
    updated = False
    for url, fname in _STAGE_ACT_ENDPOINTS:
        if fname != "StageActivityV2.json" and url not in etags and not (gui_dir / fname).is_file():
            continue
        hdrs = {"User-Agent": "MaaAssistantArknights/relay-sync"}
        if isinstance(etags.get(url), str) and etags[url].strip():
            hdrs["If-None-Match"] = etags[url].strip()
        if isinstance(lms.get(url), str) and lms[url].strip():
            try:
                dt = datetime.fromisoformat(lms[url].strip())
                hdrs["If-Modified-Since"] = email.utils.format_datetime(dt.astimezone(timezone.utc), usegmt=True)
            except ValueError:
                pass
        try:
            status, body, rh = _fetch_stage_activity(url, hdrs)
        except Exception as exc:  # noqa: BLE001 - best-effort pre-sync, never block offline shift
            log.debug("关卡门：预同步 %s 跳过（%s: %s）", fname, type(exc).__name__, exc)
            continue
        if status != 200 or not body:
            continue
        try:
            parsed = json.loads(body.decode("utf-8-sig"))
        except (UnicodeDecodeError, ValueError):
            continue
        if not isinstance(parsed, dict):
            continue
        try:
            gui_dir.mkdir(parents=True, exist_ok=True)
            config.atomic_write_text(gui_dir / fname, body.decode("utf-8-sig"))
            if rh.get("etag"):
                etags[url] = rh["etag"].strip()
            if rh.get("last-modified"):
                try:
                    dt_lm = email.utils.parsedate_to_datetime(rh["last-modified"]).astimezone(timezone.utc)
                    lms[url] = dt_lm.isoformat()
                except (TypeError, ValueError):
                    pass
            config.atomic_write_text(etag_path, json.dumps(etags, ensure_ascii=False, indent=2) + "\n")
            config.atomic_write_text(lm_path, json.dumps(lms, ensure_ascii=False, indent=2) + "\n")
            updated = True
            log.info("关卡门：已预同步上游活动表并刷新 ETag → %s", gui_dir / fname)
        except OSError as exc:
            log.debug("关卡门：写入预同步活动表失败（%s）：%s", fname, exc)
    return updated


# ---------- MAA's task names ----------

def _task_files(maa_dir) -> list[Path]:
    root = Path(maa_dir)
    return [f for d in (root / "resource" / "tasks", root / "cache" / "resource" / "tasks")
            if d.is_dir() for f in sorted(d.rglob("*.json"))]


def load_keys(maa_dir) -> tuple[frozenset | None, str]:
    """(every task name MAA loads, "") or (None, why it could not be read)."""
    if not maa_dir:
        return None, "MAA 的安装位置没配"
    main = Path(maa_dir) / "resource" / "tasks"
    if not main.is_dir():
        return None, f"{main} 不是文件夹"
    try:
        files = _task_files(maa_dir)
        sig = tuple((str(f), f.stat().st_mtime_ns, f.stat().st_size) for f in files)
    except OSError as exc:
        return None, f"列不出 {main} 里的文件（{exc}）"
    if sig == _cache["sig"]:
        return _cache["keys"], ""
    keys: set[str] = set()
    for f in files:
        try:
            data = json.loads(f.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            return None, f"{f} 读不了（{type(exc).__name__}: {exc}）"
        if not isinstance(data, dict):
            return None, f"{f} 最外层不是一组任务"
        keys.update(str(k) for k in data)
    _cache.update(sig=sig, keys=frozenset(keys))
    return _cache["keys"], ""


def _open_ocr_texts(maa_dir, prefix: str) -> tuple[str, ...]:
    """从 MAA 任务表读取 `<PREFIX>-OpenOcr` 的活动名 OCR 词条（用于与官网公告精确对号）。"""
    key, texts_out = f"{prefix}-OpenOcr", []
    for f in _task_files(maa_dir):
        if f.name == _CUSTOM_STAGE_FILE:
            continue
        try:
            data = json.loads(f.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        node = data.get(key) if isinstance(data, dict) else None
        raw = node.get("text") if isinstance(node, dict) else None
        if isinstance(raw, list):
            texts_out.extend(str(t).strip() for t in raw if isinstance(t, str) and str(t).strip())
    return tuple(dict.fromkeys(texts_out))


def _official_active_activity(maa_dir, prefix: str, cur: datetime, *, official_acts=None):
    """上游 StageActivityV2 尚未收录某活动组时，按官网公告与 `<PREFIX>-OpenOcr` 对号找进行中的活动。"""
    ocr_norms = tuple(n for t in _open_ocr_texts(maa_dir, prefix) if (n := ak_activity._norm_name(t)))
    if not ocr_norms:
        return None
    if official_acts is not None:
        acts = tuple(official_acts)
    else:
        if os.environ.get("ARK_AK_ACTIVITY_NO_NET") == "1":
            return None
        now_m = time.monotonic()
        if _official_acts_cache["at"] and now_m - _official_acts_cache["at"] < _OFFICIAL_CACHE_TTL_S:
            acts = _official_acts_cache["acts"]
        else:
            try:
                acts = tuple(ak_activity.fetch_official_activities())
            except Exception as exc:  # noqa: BLE001 - 联网失败时不阻断关卡门
                log.info("关卡门：拉方舟官网公告补活动表失败（%s: %s），本轮不合成活动组", type(exc).__name__, exc)
                return None
            _official_acts_cache.update(at=now_m, acts=acts)
    for act in acts:
        if act.end is None:
            continue
        start_bj, end_bj = act.start.astimezone(SERVER_TZ), act.end.astimezone(SERVER_TZ)
        if not (start_bj.date() <= cur.date() and cur < end_bj):
            continue
        an = ak_activity._norm_name(act.name)
        if an and any(an == o or (len(an) >= 2 and an in o) or (len(o) >= 2 and o in an) for o in ocr_norms):
            return act
    return None


def ensure_sidestory_stage_task(stage: str, maa_dir, *, now: datetime | None = None, sync_remote: bool = False,
                                official_acts=None) -> tuple[bool, str]:
    """Ensure missing `<PREFIX>-N` SideStory navigation tasks and active StageActivityV2 entry exist.

    MAA's hot-update `DS.json` / `StageActivityV2.json` often only ships the last 3 farming
    stages (e.g. `DS-6..8`), while earlier stages like `DS-2` exist in `stages.json` and share
    `<PREFIX>-OpenOpt`. Never overwrites official task keys, refuses stages absent from `stages.json`
    or lacking `<PREFIX>-OpenOpt`, and keeps `StageActivityV2` self-healed for MAA GUI.
    """
    code = str(stage or "").strip().upper()
    if not (m := _SIDESTORY_STAGE_RE.match(code)) or not maa_dir or (prefix := m.group(1)) in ak_activity._PERMANENT_STAGE_PREFIXES:
        return False, ""
    keys, _err = load_keys(maa_dir)
    if keys is None or f"{prefix}-OpenOpt" not in keys:
        return False, ""
    stages_path = Path(maa_dir) / "resource" / "stages.json"
    try:
        st = stages_path.stat()
        sig = (str(stages_path), st.st_mtime_ns, st.st_size)
    except OSError:
        return False, ""
    if sig == _stages_cache["sig"]:
        codes = _stages_cache["codes"]
    else:
        try:
            raw = json.loads(stages_path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            log.debug("关卡门：stages.json 读不了（%s）：%s", stages_path, exc)
            log.warning("关卡门：活动关卡表读不了", exc_info=True)
            return False, ""
        if not isinstance(raw, list):
            log.debug("关卡门：stages.json 不是关卡列表（%s 是 %s）", stages_path, type(raw).__name__)
            log.warning("关卡门：活动关卡表格式不对，不是关卡列表")
            return False, ""
        codes = frozenset(str(it.get("code") or "").strip().upper() for it in raw if isinstance(it, dict) and it.get("code"))
        _stages_cache.update(sig=sig, codes=codes)
    if code not in keys and code not in codes:
        return False, ""

    nav_written, target = "", Path(maa_dir) / "resource" / "tasks" / "Stages" / _CUSTOM_STAGE_FILE
    if code not in keys:
        ex_norm, official = os.path.normcase(os.path.abspath(target)), set()
        for f in _task_files(maa_dir):
            if os.path.normcase(os.path.abspath(f)) == ex_norm:
                continue
            try:
                data = json.loads(f.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError) as exc:
                log.debug("关卡门：MAA 任务文件 %s 读不了（%s: %s）", f, type(exc).__name__, exc)
                log.warning("关卡门：明日方舟脚本任务文件读不了，活动关导航这次不补", exc_info=True)
                official = None
                break
            if isinstance(data, dict):
                official.update(str(k) for k in data)
        existing: "dict | None" = {}
        if official is not None and target.is_file():
            # Unreadable or not an object: leave it as it is. Writing ours over it
            # would drop every other event stage's navigation it holds.
            try:
                loaded = json.loads(target.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError) as exc:
                loaded = exc
            if isinstance(loaded, dict):
                existing = loaded
            else:
                existing = None
                log.debug("关卡门：%s 读不了（%s），活动关 %s 不补", target, loaded if isinstance(loaded, Exception) else type(loaded).__name__, code)
                log.warning("关卡门：导航覆盖文件读不了，不覆盖它，活动关 %s 的导航这次不补", code)
        if official is not None and existing is not None and code not in official and f"{code}@SideStoryStage" not in official:
            merged = {
                str(k): v for k, v in existing.items()
                if str(k) not in official and not ((bm := _SIDESTORY_STAGE_RE.match(str(k).split("@", 1)[0])) and f"{bm.group(1)}-OpenOpt" not in keys)
            }
            merged[code] = {"algorithm": "JustReturn", "sub": [f"{code}@{prefix}-OpenOpt"],
                            "next": [f"{code}@SideStoryStage", f"{code}@SwipeToStage"]}
            merged[f"{code}@SideStoryStage"] = {"text": [code]}
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                config.atomic_write_text(target, json.dumps(merged, ensure_ascii=False, indent=4) + "\n")
                _cache.update(sig=None, keys=None)
                nav_written = str(target)
                log.info("关卡门：已为活动关 %s 自动补齐导航定义 → %s", code, target)
            except OSError as exc:
                log.debug("关卡门：写入活动导航补全文件失败（%s -> %s）：%s", code, target, exc)
                log.warning("关卡门：写入活动关 %s 导航补全文件失败", code, exc_info=True)

    if sync_remote:
        _sync_stage_activity_cache(maa_dir)

    cur, act_written, gui_dir = (now or datetime.now(tz=SERVER_TZ)).astimezone(SERVER_TZ), "", Path(maa_dir) / "cache" / "gui"
    for name in ("StageActivityV2.json", "StageActivityV2.json.api2"):
        p = gui_dir / name
        if not p.is_file():
            continue
        try:
            data = json.loads(p.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            log.debug("关卡门：活动表 %s 读不了（%s: %s）", p, type(exc).__name__, exc)
            log.warning("关卡门：活动表读不了，这份不补", exc_info=True)
            continue
        side = (data.get("Official") if isinstance(data, dict) else None)
        side = side.get("sideStoryStage") if isinstance(side, dict) else None
        if not isinstance(side, dict):
            continue
        file_changed, matched_recent, has_active, synth_name = False, False, False, ""
        for grp_key, grp in side.items():
            stages = grp.get("Stages") if isinstance(grp, dict) else None
            if not isinstance(stages, list):
                continue
            existing_s = {str(s.get("Value") or s.get("Display") or "").strip().upper() for s in stages if isinstance(s, dict)}
            # The group is the event's: keyed by its prefix, or holding its SSReopen / another <prefix>-N.
            if not (str(grp_key).strip().upper() == prefix or ak_activity._entry_matches_stage(code, existing_s)):
                continue
            act = grp.get("Activity")
            if isinstance(act, dict) and (raw_exp := str(act.get("UtcExpireTime") or "").strip()):
                if (exp_dt := ak_activity._parse_maa_time(raw_exp, act.get("TimeZone", 8))) is not None and cur >= exp_dt:
                    if cur - exp_dt < timedelta(days=ak_activity._STAGE_CACHE_KEEP_DAYS):
                        matched_recent = True
                    continue
            has_active = True
            if code in existing_s:
                continue
            stages.append({"Display": code, "Value": code})
            file_changed = True
        if not has_active and not matched_recent and (sync_remote or official_acts is not None):
            if (off := _official_active_activity(maa_dir, prefix, cur, official_acts=official_acts)) is not None:
                tip = f"SideStory「{off.name}」复刻" if off.rerun else f"SideStory「{off.name}」"
                side[prefix] = {
                    "Activity": {
                        "Tip": tip,
                        "StageName": off.name,
                        "UtcStartTime": off.start.astimezone(SERVER_TZ).strftime("%Y/%m/%d %H:%M:%S"),
                        "UtcExpireTime": off.end.astimezone(SERVER_TZ).strftime("%Y/%m/%d %H:%M:%S"),
                        "TimeZone": 8,
                    },
                    "Stages": [{"Display": code, "Value": code}],
                }
                file_changed, synth_name = True, off.name
        if not file_changed:
            continue
        try:
            config.atomic_write_text(p, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
        except OSError as exc:
            log.debug("关卡门：更新活动表失败（%s -> %s）：%s", code, p, exc)
            log.warning("关卡门：更新活动表写不进去（%s）", code, exc_info=True)
            continue
        act_written = act_written or str(p)
        if synth_name:
            log.info("关卡门：MAA 上游活动表尚未收录「%s」，已按官网公告自动补齐 %s 活动组 → %s", synth_name, code, p)
        else:
            log.info("关卡门：已将活动关 %s 补进活动表（MAA GUI 识别开放）→ %s", code, p)
    return bool(nav_written or act_written), (nav_written or act_written)


def navigable(stage: str, keys) -> tuple[str, str]:
    """FightTask::set_params' stage handling on `keys`: (verdict, reason for a "no")."""
    if stage == "":
        return YES, ""
    reopen = stage.startswith("SSReopen-") and len(stage) == 11
    name = stage[9:] + "-OpenOpt" if reopen else stage
    if name in keys:
        return YES, ""
    if "@" in name:
        return UNKNOWN, f"{name} 带 @，MAA 会按模板现生成任务，中继不复刻"
    if reopen:
        return NO, texts.stage_why("no_reopen", stage)
    if not (m := _STAGE_RE.match(name)):
        return NO, texts.stage_why("no_task", name)
    _prefix, chapter, _index, difficulty = m.groups()
    if f"Episode{chapter}" not in keys:
        return NO, texts.stage_why("no_chapter", name, chapter)
    if difficulty:
        up, n = difficulty[0].upper() + difficulty[1:].lower(), int(chapter)
        need = ([f"ChapterDifficulty{up}"] if 10 <= n <= 14 and up in ("Hard", "Normal")
                else ["ChangeToRaidDifficulty", "RaidConfirm"] if n >= 15 and up == "Hard"
                else ["ChangeToNormalDifficulty", "NormalConfirm"] if n >= 15 and up == "Normal" else None)
        if need is None:
            return NO, texts.stage_why("bad_difficulty", name, chapter)
        if any(t not in keys for t in need):
            return NO, texts.stage_why("no_difficulty", name, chapter, hard=up == "Hard")
    return YES, ""


def check(stage: str, maa_dir, problems: list | None = None) -> tuple[str, str]:
    """Can MAA navigate to `stage` with the task files in `maa_dir`? (verdict, reason).

    problems: when given, an unreadable task file is added to it instead of being
    logged as a WARNING (the tick says it once per due, see _gate_due)."""
    if stage == "":
        return YES, ""
    if not maa_dir:
        log.info("关卡门：没配 MAA 的安装位置，%s 走不走得到不查", stage)
        return UNKNOWN, "MAA 的安装位置没配"
    keys, problem = load_keys(maa_dir)
    if keys is None:
        said = f"MAA 的关卡资料读不了（{problem}），{stage} 走不走得到不知道，不拦"
        if problems is None:
            log.warning("关卡门：%s", said)
        else:
            problems.append(said)
        return UNKNOWN, problem
    v, why = navigable(stage, keys)
    if v == UNKNOWN:
        log.info("关卡门：%s", why)
    return v, why


# ---------- what AUTO-MAS will send ----------

def _load(path: Path):
    return mastercfg.read(path)


def _user_plan(info: dict, cfg_dir: Path, at: datetime) -> tuple[list[str] | None, str]:
    mode = info.get("StageMode", "Fixed")
    if mode == "Fixed":
        groups = [info]
    else:
        try:
            tables = _load(cfg_dir / mastercfg.PLANS)
        except (OSError, ValueError) as exc:
            return None, f"计划表读不了（{type(exc).__name__}）"
        table = next((node for entry, node in mastercfg.iter_nodes(tables) if entry.get("uid") == str(mode)), None)
        if not isinstance(table, dict):
            return None, f"选关模式指向的计划表 {mode} 不在 plans.yaml 里"
        pinfo = mastercfg.group_dict(table, "Info")
        pmode = mastercfg.field_get(pinfo, "Mode", "ALL")
        if pmode == "ALL":
            groups = [mastercfg.group_dict(table, "ALL") or None]
        elif pmode == "Weekly":
            # AUTO-MAS: game_now(server).strftime("%A"), falling back to ALL when that
            # group is missing. Read by the game day and by Beijing local time: an older
            # AUTO-MAS used local time, and the two differ between 00:00 and 04:00.
            days = {_WEEKDAYS[at.astimezone(tz).weekday()] for tz in (_GAME_DAY_TZ, SERVER_TZ)}
            groups = [(mastercfg.group_dict(table, d) or mastercfg.group_dict(table, "ALL") or None) for d in sorted(days)]
        else:
            return None, f"计划表模式 {pmode} 不认识"
    plans: list[list[str]] = []
    for g in groups:
        if not isinstance(g, dict):
            return None, "计划表里缺这一天的那组"
        vals = [mastercfg.field_get(g, k, "-") for k in _STAGE_KEYS]
        if not all(isinstance(v, str) for v in vals):
            return None, "关卡项不是文字" if mode == "Fixed" else "按游戏日和按北京时间算出的计划表那一天不一样，或关卡项不是文字"
        plans.append(["" if v == "*" else v for v in vals if v != "-"])
    if any(p != plans[0] for p in plans):
        return None, "按游戏日和按北京时间算出的计划表那一天不一样，或关卡项不是文字"
    return plans[0], ""


def _maa_script(data: dict) -> "tuple[str, dict] | None":
    """(display name, users) of the one MAA script in scripts.yaml, None unless exactly one."""
    found = [(mastercfg.script_name(node) or "MAA", mastercfg.script_users(entry, node))
             for entry, node in mastercfg.iter_nodes(data) if entry.get("type") == "MaaConfig"]
    return found[0] if len(found) == 1 else None


_live_said: set = set()


def _live_fallback(why: str) -> None:
    """Say once per reason that the live backend was not used (cleared on a good read).
    Suppressed to DEBUG while AUTO-MAS v5.10 is in a workspace-stage hot-update restart window."""
    try:
        from ark_relay.features import automas_keeper  # noqa: PLC0415
        if automas_keeper.hot_update_in_progress():
            log.debug("关卡门：AUTO-MAS 热更新切换中，在线设置暂不可达（%s），改按磁盘设置判", why)
            return
    except Exception:  # noqa: BLE001 - never block fallback on hot-update probe failure
        pass
    key = "api_unreachable" if ":" in why else why
    if key not in _live_said:
        _live_said.add(key)
        log.debug("关卡门：调度程序的在线设置读不到：%s", why)
        log.info("关卡门：调度程序的在线设置读不到，改按磁盘上的设置判，刚在手机上改的关卡还没写进去时会有延迟")


def _live_maa_users(mas_get=None) -> "list[dict] | None":
    """Active MAA users from the live AUTO-MAS backend, or None when unavailable.

    On boot, inbox/phone `set_stage` updates AUTO-MAS in memory seconds before
    `_stage_stagegate` runs, while disk `scripts.yaml` can
    still hold the pre-update stage (verify-ledger #179: 08:46:43 logged TL-4 right
    after confirming 1-7). Only queries the live backend on Windows (or when
    `mas_get` is injected); falling back to the disk files is said (INFO)."""
    if mas_get is None:
        if not config.IS_WINDOWS:
            return None
        from ark_relay.features import commands  # noqa: PLC0415
        mas_get = lambda path, body=None: commands._mas(path, body, timeout=3)  # noqa: E731
    try:
        from ark_relay.core import plan  # noqa: PLC0415
        scripts = (mas_get("/api/scripts/get") or {}).get("data")
        if not isinstance(scripts, dict):
            return _live_fallback("脚本清单不是对象")
        maa = [sid for sid, sc in scripts.items() if isinstance(sc, dict)
               and plan._script_kind(mastercfg.script_path(sc)) == "MAA"]
        if len(maa) != 1:
            return _live_fallback(f"MAA 脚本有 {len(maa)} 个")
        raw_users = (mas_get("/api/scripts/user/get", {"scriptId": maa[0]}) or {}).get("data")
        if not isinstance(raw_users, dict):
            return _live_fallback("MAA 的用户清单不是对象")
    except Exception as exc:  # noqa: BLE001 - the disk files are the fallback, said
        return _live_fallback(f"{type(exc).__name__}: {exc}")
    _live_said.clear()
    return [u for u in raw_users.values() if isinstance(u, dict) and mastercfg.runs(mastercfg.info_view(u))]


def _resolve_maa_users(cfg_dir: Path | None, *, mas_get=None) -> "tuple[list[dict] | None, str, str]":
    """Resolve enabled MAA users from live API or disk scripts.yaml: (users, err_type, err_msg)."""
    if (users := _live_maa_users(mas_get)) is not None:
        return users, "", ""
    try:
        data = _load(cfg_dir / mastercfg.SCRIPTS) if cfg_dir else None
    except (OSError, ValueError) as exc:
        return None, type(exc).__name__, "脚本设置读不了"
    if (script := _maa_script(data) if data else None) is None:
        return None, "", "找不到唯一的 MAA 脚本"
    return [u for u in script[1].values() if isinstance(u, dict) and mastercfg.runs(mastercfg.info_view(u))], "", ""


def heal_planned_stages(automas_dir, maa_dir, at: datetime, *, sync_remote: bool = False, mas_get=None) -> None:
    """开着理智作战的每个 MAA 用户在 `at` 要打的活动关，都补好导航和活动表（ensure_sidestory_stage_task，幂等）。
    关卡门开跑前、补跑派跑前、补跑候选判走不走得到前都调它；补不上不拦，走不走得到由 run_verdict 判。"""
    if not (automas_dir and maa_dir):
        return
    cfg_dir = Path(automas_dir) / "config"
    try:
        users = _resolve_maa_users(cfg_dir, mas_get=mas_get)[0] or []
        stages = [s for u in users if (u.get("Task") or {}).get("IfFight")
                  for s in _user_plan(mastercfg.info_view(u), cfg_dir, at)[0] or [] if s]
    except Exception as exc:  # noqa: BLE001 - self-heal failure falls through to the verdict
        log.warning("关卡门：读不出要打的活动关，导航这次不补（%s: %s）", type(exc).__name__, exc)
        return
    for s in dict.fromkeys(stages):
        try:
            ensure_sidestory_stage_task(s, maa_dir, now=at, sync_remote=sync_remote)
        except Exception as exc:  # noqa: BLE001 - self-heal failure falls through to the verdict
            log.warning("关卡门：自愈活动关导航失败（%s）：%s", s, exc)


def run_verdict(automas_dir, maa_dir, at: datetime, problems: list | None = None,
                every: list | None = None, *, mas_get=None, state_dir=None) -> tuple[str, str, str]:
    """Will MAA accept the Fight stage AUTO-MAS sends at `at`? (verdict, stage, reason).

    problems: as in check - files that could not be read are added to it, not logged.
    every: when given, gets each user's own (verdict, stage, reason), users AUTO-MAS
    does not run left out.
    mas_get: optional live AUTO-MAS API reader `(path, body=None) -> dict`; on Windows
    defaults to `commands._mas(..., timeout=3)` so boot stagegate sees stages just updated
    in memory by inbox/phone `set_stage` (#179), falling back to disk when unavailable.

    "no" when any user AUTO-MAS runs is "no" (audit 11-08 B-D23: until then only when all
    were, so a second account's stage that MAA cannot reach went unsaid while the first
    one's could); the reason names that user when there are several."""
    cfg_dir = Path(automas_dir) / "config" if automas_dir else None
    users, err_type, err_msg = _resolve_maa_users(cfg_dir, mas_get=mas_get)
    if users is None:
        if err_type:
            said = f"AUTO-MAS 的脚本设置读不了（{err_type}），MAA 这一班的关卡不查"
            (problems.append(said) if problems is not None else log.warning("关卡门：%s", said))
        return UNKNOWN, "", err_msg
    verdicts: list[tuple[str, str, str]] = []
    for u in users:
        # info_view: the stage items live in the Stage group, StageMode with them.
        info, task = mastercfg.info_view(u), u.get("Task") or {}
        if "IfFight" not in task:
            res = (UNKNOWN, "", "用户设置里没有理智作战开关")
        elif not task.get("IfFight"):
            res = (YES, "", "理智作战关着")
        elif (stages := _user_plan(info, cfg_dir, at))[0] is None:
            res = (UNKNOWN, "", stages[1])
        else:
            each = []
            for s in stages[0]:
                v, w = check(s, maa_dir, problems)
                if v == YES and (exp := ak_activity.expired_stage_info(s, automas_dir, maa_dir=maa_dir, state_dir=state_dir, now=at)):
                    v, w = NO, f"活动「{exp['name']}」已于 {exp['end']:%m-%d %H:%M} 结束，关卡 {s} 已关闭"
                each.append((s, v, w))
            if not each:
                res = (YES, "", "")
            elif all(v == NO for _s, v, _w in each):
                res = (NO, each[0][0], each[0][2])
            elif any(v == NO for _s, v, _w in each) and all(v != UNKNOWN for _s, v, _w in each):
                log.info("关卡门：首选/备选关卡里 %s 走不到、其余走得到，MAA 界面按开放日挑哪一关中继不复刻，不拦",
                         "、".join(s for s, v, _w in each if v == NO))
                res = (UNKNOWN, each[0][0], "有走得到的备选关卡")
            elif (first := next((x for x in each if x[1] == UNKNOWN), None)):
                res = (UNKNOWN, first[0], first[2])
            else:
                res = (YES, each[0][0], "")
        if len(users) > 1 and res[0] == NO:
            res = (res[0], res[1], f"用户「{info.get('Name') or '?'}」：{res[2]}")
        verdicts.append(res)
    if every is not None:
        every.extend(verdicts)
    if not verdicts:
        return YES, "", "MAA 没有用户"
    if no := next((x for x in verdicts if x[0] == NO), None):
        return no
    if all(v == YES for v, _s, _w in verdicts):
        return YES, verdicts[0][1], verdicts[0][2]
    return next((x for x in verdicts if x[0] == UNKNOWN), (UNKNOWN, "", "几个用户结论不一样"))


# ---------- state ----------

def _store(state_dir):
    from ark_relay.core.statestore import StateStore  # noqa: PLC0415 - avoid an import cycle
    return StateStore(state_dir)


def skips(state_dir) -> list[dict]:
    d = _store(state_dir).get("updates", "stagegate_skips")
    return list(d) if isinstance(d, list) else []


def _dues(state_dir) -> dict:
    d = _store(state_dir).get("updates", "stagegate_dues")
    return dict(d) if isinstance(d, dict) else {}


def _note_due(state_dir, due: datetime, queue: str, row: dict) -> None:
    dues = _dues(state_dir)
    day = due.strftime("%Y-%m-%d")
    dues.setdefault(day, {})[f"{queue}/{due:%H:%M}"] = row
    keep = sorted(dues)[-KEEP_DAYS:]
    _store(state_dir).set("updates", "stagegate_dues", {d: dues[d] for d in keep})


def _row(state_dir, queue: str, due: datetime) -> dict:
    row = (_dues(state_dir).get(due.strftime("%Y-%m-%d")) or {}).get(f"{queue}/{due:%H:%M}")
    return row if isinstance(row, dict) else {}


def note_pull(state_dir, rec: dict, *, due: datetime, stage: str, why: str, others: list,
              sig: str = "") -> None:
    """Keep a stage-gate pull: the put-back record and the due's verdict."""
    rec = dict(rec, due=due.strftime(_FMT), stage=stage, why=why, others=list(others), sig=sig)
    lst = [r for r in skips(state_dir)
           if not (r.get("queueId") == rec.get("queueId") and r.get("scriptId") == rec.get("scriptId"))]
    _store(state_dir).set("updates", "stagegate_skips", lst + [rec])
    _note_due(state_dir, due, rec["queue"], {"verdict": NO, "pulled": True, "stage": stage, "why": why,
                                             "others": list(others)})


def _read_or(state_dir, read, default, said: str):
    """`read()`, or `default` when there is no state_dir or the store is corrupt (fail-closed:
    logged at ERROR with `said`, never interrupting the shutdown / overrun checks)."""
    if not state_dir:
        return default
    from ark_relay.core.statestore import StateCorruptError  # noqa: PLC0415
    try:
        return read()
    except StateCorruptError as exc:
        log.error(said, exc)
        return default


def excused(state_dir, queue: str, due: datetime) -> bool:
    """Did the gate take MAA out of this queue run (`due` = that run's time)?

    状态库损坏时 fail-closed 返回 False：不把缺失脚本误当成已豁免，也不中断关机/超时巡查。
    """
    return _read_or(state_dir, lambda: _row(state_dir, queue, due).get("pulled") is True, False,
                    "关卡门查询豁免标记时状态库损坏（%s），保守按未豁免处理")


def settled_alone(state_dir, queue: str, due: datetime) -> bool:
    """... and was MAA all that run had (an MAA-only shift: nothing was left to run)?"""
    row = _read_or(state_dir, lambda: _row(state_dir, queue, due), {},
                   "关卡门查询单脚本班次标记时状态库损坏（%s），保守按未撤出处理")
    return row.get("pulled") is True and not row.get("others")


def recent_pulled(state_dir, now: datetime, window_min: int = 120) -> list[dict]:
    """Shifts the gate emptied within the last `window_min`, shaped like plan.recent_due_queues."""
    dues = _read_or(state_dir, lambda: _dues(state_dir), {},
                    "关卡门查询已撤出班次时状态库损坏（%s），保守按无撤出处理")
    out = []
    for day, rows in dues.items():
        for key, row in (rows or {}).items():
            if not (isinstance(row, dict) and row.get("pulled") is True and not row.get("others")):
                continue
            queue, _, hhmm = key.rpartition("/")
            try:
                due = datetime.strptime(f"{day} {hhmm}", _FMT).replace(tzinfo=SERVER_TZ)
            except ValueError:
                continue
            if due <= now < due + timedelta(minutes=window_min):
                out.append({"name": queue, "due": due, "kinds": []})
    return out


def tech_report_line(state_dir, day: str) -> str:
    """供技术日志记录当日关卡门拦截明细（绝不进入用户日报，拦截当时已直推企微群）。"""
    rows = []
    for key, row in sorted((_dues(state_dir).get(day) or {}).items()) if state_dir else ():
        if isinstance(row, dict) and row.get("verdict") == NO and (
                row.get("pulled") in (True, False) or row.get("alarm_only") or row.get("absent")):
            rows.append((key.rpartition("/")[0], row.get("stage", ""), row.get("why", "")))
    return ("" if not rows else "关卡走不到、没开跑的班次\n" + "\n".join(f"· 明日方舟{q}：关卡 {st} MAA 走不到（{w}）" for q, st, w in rows))


def report_line(state_dir, day: str) -> str:
    """日报严格白名单门禁：关卡拦截属于异常报警（拦截当下已直推企微群），日报绝不渲染此段。"""
    _ = (state_dir, day)
    return ""


# ---------- the tick ----------

def _files_sig(cfg) -> str:
    """A cheap fingerprint of every file the verdict reads (stat only, no parsing)."""
    parts = []
    try:
        files = (_task_files(cfg.maa_dir) if cfg.maa_dir else []) + [
            Path(cfg.automas_dir) / "config" / n for n in (mastercfg.SCRIPTS, mastercfg.PLANS)]
        for f in files:
            if f.exists():
                st = f.stat()
                parts.append(f"{f}|{st.st_mtime_ns}|{st.st_size}")
    except OSError:
        return ""
    return hashlib.sha1("\n".join(parts).encode("utf-8")).hexdigest()


def _skip_default(queue: str, script: str):
    from ark_relay.features import commands  # noqa: PLC0415
    return commands.skip_script_in_queue(queue, script)


def _put_back(cfg, now: datetime, busy, restorer) -> None:
    if not (recs := skips(cfg.state_dir)):
        return
    today, left, idle, changed, sig = now.strftime("%Y-%m-%d"), [], None, False, None
    for rec in recs:
        try:
            due = datetime.strptime(rec["due"], _FMT).replace(tzinfo=SERVER_TZ)
        except (KeyError, ValueError):
            due = now - timedelta(days=1)       # a record without a due: put it back
        why = ""
        if now < due and due.strftime("%Y-%m-%d") == today:
            sig = _files_sig(cfg) if sig is None else sig
            if rec.get("sig") != sig:
                rec["sig"], changed = sig, True
                if run_verdict(cfg.automas_dir, cfg.maa_dir, due, [], state_dir=cfg.state_dir)[0] == YES:
                    why = "关卡现在走得到了"
        elif now >= due + timedelta(minutes=RESTORE_AFTER_MIN):
            idle = (not busy()) if idle is None else idle
            if idle:
                why = "这一班已经过去" if due.strftime("%Y-%m-%d") == today else "之前哪天留下的"
        if why and (tried := rec.get("tried")):
            try:
                if now - datetime.strptime(tried, _FMT).replace(tzinfo=SERVER_TZ) < timedelta(minutes=RETRY_MIN):
                    why = ""
            except ValueError:
                pass
        if why:
            try:
                if restorer(rec):
                    log.info("关卡门：%s，MAA 已放回队列「%s」", why, rec.get("queue"))
                    changed = True
                    continue
                problem = "放回去之后读回来还是没有"
            except Exception as exc:  # noqa: BLE001 - kept and retried
                problem = f"{type(exc).__name__}: {exc}"
            rec["tried"], changed = now.strftime(_FMT), True
            due_err = f"{rec.get('due', '')}|{problem}"
            # one fault, one push: same put-back failure for this due record
            if rec.get("warned_err") != due_err:
                rec["warned_err"] = due_err
                log.warning("关卡门：MAA 没能放回队列「%s」（%s），放回之前这个队列不跑 MAA，%d 分钟后再试", rec.get("queue"), problem, RETRY_MIN)
            else:
                log.info("关卡门：MAA 仍没能放回队列「%s」（%s），%d 分钟后再试", rec.get("queue"), problem, RETRY_MIN)
        left.append(rec)
    if changed:
        _store(cfg.state_dir).set("updates", "stagegate_skips", left)


def _alarm(cfg, notifier, queue: str, due: datetime) -> None:
    """Send the group alarm for the "no" row kept for this due. A send that failed
    leaves the row not final, so the next tick before the due sends it again
    (and only the alarm: the pull itself is already done and kept)."""
    from ark_relay.features import errwatch  # noqa: PLC0415
    row = _row(cfg.state_dir, queue, due)
    stage, why = row.get("stage", ""), row.get("why", "")
    if row.get("alarm_only"):
        title, what = texts.stage_gate_warn(queue), "MAA 照跑"
        body = f"明日方舟{queue}开跑前核到关卡 {stage} MAA 走不到（{why}）。MAA 照跑，会被它拒掉；换一关，或等 MAA 更新关卡资料。"
    else:
        pulled = None if row.get("absent") else row.get("pulled") is True
        title = texts.stage_gate(queue)
        body = {None: f"关卡 {stage} MAA 走不到（{why}）。这一班的队列里本来就没有 MAA，下一班还会是这一关。换一关，或等 MAA 更新关卡资料。",
                True: f"明日方舟这一班没开跑：关卡 {stage} MAA 走不到（{why}）。换一关，或等 MAA 更新关卡资料。这一班中继先把 MAA 从队列里拿掉，班次过后放回去。",
                False: f"关卡 {stage} MAA 走不到（{why}）。中继没能把 MAA 从这一班的队列里拿掉（原文已记日志），到点 MAA 会一开始就停下，这一班什么都不做。换一关，或等 MAA 更新关卡资料。"}[pulled]
        what = {True: "这一班先拿掉 MAA", False: "没能拿掉 MAA", None: "这一班队列里本来就没有 MAA"}[pulled]
    errs = notifier.send(title, body, alert=True)
    log.warning("关卡门：%s %s 的 MAA 关卡 %s 走不到（%s），%s", queue, f"{due:%H:%M}", stage, why, what,
                extra=errwatch.group_pushed(title, errs, notifier))
    if errs:
        _note_due(cfg.state_dir, due, queue, dict(row, final=False))
    elif row.get("final") is False:
        _note_due(cfg.state_dir, due, queue, {k: v for k, v in row.items() if k != "final"})


def step(cfg, notifier, now: datetime | None = None, *, busy=lambda: False,
         skipper=None, restorer=None, lead_min: int = LEAD_MIN, mas_get=None) -> None:
    """One pass: put back what is due to go back, then check the MAA dues coming up.

    lead_min: how far ahead a due is checked. The boot pass uses BOOT_LEAD_MIN; only a
    "no" found that early is kept (and acted on), so the tick still checks again in
    the last LEAD_MIN minutes - a stage changed after boot is not missed."""
    from ark_relay.core import plan  # noqa: PLC0415
    from ark_relay.core.statestore import StateCorruptError  # noqa: PLC0415
    now = (now or datetime.now(tz=SERVER_TZ)).astimezone(SERVER_TZ)
    if not getattr(cfg, "automas_dir", None):
        return
    try:
        if restorer is None:
            from ark_relay.features import commands  # noqa: PLC0415
            restorer = commands.restore_script_in_queue
        _put_back(cfg, now, busy, restorer)
        cfg_dir = Path(cfg.automas_dir) / "config"
        scripts = plan._scripts(cfg_dir)
        maa = [uid for uid, s in scripts.items() if s.get("kind") == "MAA"]
        if len(maa) != 1:
            return
        maa_uid, maa_name = maa[0], scripts[maa[0]].get("name") or "MAA"
        kinds = {uid: (s.get("kind") or s.get("name") or "?") for uid, s in scripts.items()}
        day, skip_fn = now.strftime("%Y-%m-%d"), skipper or _skip_default
        for q in plan.schedule(cfg.automas_dir):
            if maa_uid not in q.get("items", []):
                continue
            q_name = q["name"]
            for hhmm in q.get("times", []):
                try:
                    hh, mm = (int(x) for x in hhmm.split(":"))
                except ValueError:
                    continue
                due = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
                if not (due - timedelta(minutes=lead_min) <= now < due) or maa_uid not in (running := plan.runs_at(q, hhmm, due)):
                    continue
                row = (_dues(cfg.state_dir).get(day) or {}).get(f"{q_name}/{hhmm}")
                if isinstance(row, dict) and row.get("final", True):
                    continue
                if isinstance(row, dict) and row.get("verdict") == NO:
                    _alarm(cfg, notifier, q_name, due)     # decided already; its alarm did not go out
                    continue
                heal_planned_stages(cfg.automas_dir, cfg.maa_dir, due, sync_remote=True, mas_get=mas_get)
                problems, every = [], []
                v, stage, why = run_verdict(cfg.automas_dir, cfg.maa_dir, due, problems, every, mas_get=mas_get, state_dir=cfg.state_dir)
                log.info("关卡门：%s %s 的 MAA 关卡 %s —— %s%s", q_name, f"{due:%H:%M}", stage or "（当前关）",
                         {YES: "走得到", NO: "走不到", UNKNOWN: "不知道，不拦"}[v], f"（{why}）" if why else "")
                # Files that could not be read: one WARNING per due (errwatch pushes each WARNING
                # to the group), kept in the due's row so the boot pass, every tick and a relay
                # restart do not say it again.
                warned = bool(_row(cfg.state_dir, q_name, due).get("warned"))
                if problems and not warned:
                    log.warning("关卡门：%s %s：%s", q_name, f"{due:%H:%M}", "；".join(dict.fromkeys(problems)))
                    warned = True
                if v != NO:
                    # A boot-pass (early) "yes" / "unknown" is kept as not final: the tick checks
                    # again in the last LEAD_MIN minutes.
                    out_row = {"verdict": v, "stage": stage, "why": why, **({"warned": True} if warned else {}),
                               **({"final": False} if now < due - timedelta(minutes=LEAD_MIN) else {})}
                    if out_row.get("warned") or "final" not in out_row:
                        _note_due(cfg.state_dir, due, q_name, out_row)
                    continue
                # Pulling MAA out takes it from every user: only when no user's stage is reachable.
                if not PULL_FROM_QUEUE or not all(x[0] == NO for x in every):
                    _note_due(cfg.state_dir, due, q_name, {"verdict": NO, "alarm_only": True, "stage": stage, "why": why})
                else:
                    try:
                        rec = skip_fn(q_name, maa_name)
                    except Exception as exc:  # noqa: BLE001 - the alarm below says it
                        log.info("关卡门：从队列「%s」拿掉 MAA 失败（%s: %s）", q_name, type(exc).__name__, exc)
                        _note_due(cfg.state_dir, due, q_name, {"verdict": NO, "pulled": False, "stage": stage, "why": why})
                    else:
                        if rec:
                            others = list(dict.fromkeys(kinds.get(u, "?") for u in running if u != maa_uid))
                            note_pull(cfg.state_dir, rec, due=due, stage=stage, why=why, others=others, sig=_files_sig(cfg))
                        else:
                            # Already out of the queue (a maintenance pull got there first): this run
                            # does not hand MAA the stage, the next one will - still said, once.
                            log.info("关卡门：队列「%s」里已经没有 MAA，不用拿", q_name)
                            _note_due(cfg.state_dir, due, q_name, {"verdict": NO, "absent": True, "stage": stage, "why": why})
                _alarm(cfg, notifier, q_name, due)
    except StateCorruptError as exc:
        # The gate's records cannot be read: no put-back or pull is decided blind.
        # The relay keeps running; the corrupt store is said where it is detected.
        log.debug("关卡门：状态库读不了：%s", exc)
        log.error("关卡门：状态库读不了，这一轮不放回也不拿掉明日方舟脚本", exc_info=True)
