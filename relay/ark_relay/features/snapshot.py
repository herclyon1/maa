"""The config **actually in effect** on the machine: read in one place, used in two.

So what the phone shows and what the self-check reads come out of **the same
code**: two readers would sooner or later disagree. Both call read() here, inside
the relay, where .env is already loaded.

The data comes from AUTO-MAS's own backend API, not from its config files: while the
backend is running it overwrites those files from its in-memory copy, so reading a file
gets you a value that is about to be flushed away. OK-WW's own config is outside
AUTO-MAS's reach, so that one can only be read from file.
"""
from __future__ import annotations

import contextlib
import json
import logging
import statistics
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from ark_relay.core import mastercfg, winproc
from ark_relay.core.config import GAME_ZH, SERVER_TZ, _env_path, master_config_dir

log = logging.getLogger("ark.snapshot")

# read() runs on every phone-state publish and a WARNING is a group message: a
# queue whose item list cannot be read is said once per condition (queue -> the
# error last said, as WeeklyBossGate._last_error), forgotten once it reads again.
_last_error: dict[str, str] = {}

# OK-WW's python is found from the process command lines (redbutton._okww_python_alive),
# and an unreadable list retries 3 x 3 s (procs.python_processes): asked on every
# publish it stalled the 停止前 push inside SvcStop's 15 s timer. One answer serves
# OKWW_ALIVE_TTL seconds; the stop / power-off pushes never ask and report the last one.
OKWW_ALIVE_TTL = 30.0
_okww_alive: dict = {"at": None, "alive": None}
_okww_alive_lock = threading.Lock()
_no_query = threading.local()


@contextlib.contextmanager
def no_process_query():
    """Inside it, _runtime does not ask for OK-WW's python (the 停止前 / 关机前 pushes)."""
    prev = getattr(_no_query, "on", False)
    _no_query.on = True
    try:
        yield
    finally:
        _no_query.on = prev


def clear_okww_cache() -> None:
    """手机点刷新或脚本启停时立刻清空 OK-WW 进程存活缓存，避免 30s 滞后。"""
    with _okww_alive_lock:
        _okww_alive["at"] = None


def _okww_python_cached() -> "bool | None":
    """Whether OK-WW's python is up: cached for OKWW_ALIVE_TTL; inside no_process_query
    the last answer of any age, None when there is none yet (not asked)."""
    with _okww_alive_lock:
        at = _okww_alive["at"]
        if getattr(_no_query, "on", False):
            return _okww_alive["alive"] if at is not None else None
        if at is None or time.monotonic() - at >= OKWW_ALIVE_TTL:
            from ark_relay.features.redbutton import _okww_python_alive  # noqa: PLC0415
            _okww_alive["alive"] = _okww_python_alive()
            _okww_alive["at"] = time.monotonic()
        return _okww_alive["alive"]

# Read the **master copy**, not OK-WW's own. Before every run AUTO-MAS copies the
# master over wholesale (see the comment on config.master_config_dir), so the copy in
# the script directory reflects the config used on the **previous** round, not the one
# in effect now.
OKWW_FILES = ("NightmareNestTask.json", "DailyTask.json", "FarmEchoTask.json",
              "TacetTask.json", "ForgeryTask.json")


def _post(path: str, body: "dict | None" = None, timeout: int = 15) -> dict:
    """POST to the AUTO-MAS backend (commands.mas_post) with a 15-second default timeout."""
    from ark_relay.features.commands import mas_post  # noqa: PLC0415
    return mas_post(path, body, timeout)


def _mas(out: dict) -> None:
    scripts = _post("/api/scripts/get")["data"]
    for uid, sc in scripts.items():
        info = sc.get("Info", {})
        name = info.get("Name") or info.get("RootPath", uid)
        try:
            users = _post("/api/scripts/user/get", {"scriptId": uid}).get("data") or {}
        except Exception as exc:  # noqa: BLE001 - said in the section, as _queues does
            # Without a mark the script's section just vanished, as if it had no
            # user (audit 11 #5); _queues marks the same case 「脚本读不到」.
            sec = str(name) if name in ("MAA", "MaaEnd") else ("OK-WW(MAS侧)" if "ok-ww" in str(name).lower() else str(name))
            out[sec] = {"用户读不到": f"{type(exc).__name__}: {exc}"}
            continue
        for _, u in [got] if (got := mastercfg.pick(users)) else []:
            if name == "MAA":
                out["MAA"] = maa_fields(mastercfg.info_view(u), u.get("Task", {}))
            elif name == "MaaEnd":
                t = u.get("Task", {})
                st = t.get("SanityTaskType")
                # Info.IfQuickConfig off means AUTO-MAS never pushes these fields
                # down: MaaEnd runs from its own mxu-MaaEnd.json and this section
                # is a dead copy, so it is not printed under the 「真实生效」 heading.
                # 经 info_view 读取，兼容 v5.10 仅含小写 info.if_quick_config 的账号条目
                quick = bool(mastercfg.info_view(u).get("IfQuickConfig"))
                # 理智开关是 v5.8 起的两项（机器上 12-05 核过，scripts.yaml 里没有旧的 IfSanity）。
                if_ps = t.get("IfProtocolSpace")
                if_ae = t.get("IfAutoEssence")
                maaend_snap = {
                    "这些设置生效吗": "生效" if quick else
                        "❌ 不生效：快速配置是关的，真正跑的是 mxu-MaaEnd.json（母本）",
                    "理智任务": st,
                    "详细": t.get(st) if st else None,
                    "开理智": None if (if_ps is None and if_ae is None) else (bool(if_ps) or bool(if_ae)),
                    "协议空间": if_ps,
                    "自动刷基质": if_ae,
                }
                maaend_snap["自动吃药"] = t.get("IfAutoUseSpMedication")
                maaend_snap["基质地点"] = t.get("AutoEssenceSpecifiedLocation")
                out["MaaEnd"] = maaend_snap
            elif "OK-WW" in str(name) or "ok-ww" in str(name):
                # 经 info_view 读取，兼容 v5.10 仅含小写 info.if_quick_config 的账号条目
                quick = bool(mastercfg.info_view(u).get("IfQuickConfig"))
                task = dict(u.get("Task", {}) or {})
                out["OK-WW(MAS侧)"] = {
                    "这些设置生效吗": "生效" if quick else
                        "❌ 不生效：快速配置是关的，真正跑的是 OK-WW 自己的母本配置",
                    **task,
                    **_okww_readable_fields(
                        task.get("WhichTacetSuppressionToFarm"),
                        task.get("WhichForgeryChallengeToFarm"),
                    ),
                }


def maa_fields(i: dict, t: dict) -> dict:
    """The Arknights section from one MAA user's Info / Task, whichever side
    they were read from (the backend in _mas, the file in maa_from_files)."""
    return {
        "关卡": i.get("Stage"),
        "关卡链": [i.get(f"Stage_{n}") for n in (1, 2, 3)],
        "理智药": i.get("MedicineNumb"),
        "连战": i.get("SeriesNumb"),
        "关卡模式": i.get("StageMode"),
        "剿灭": i.get("Annihilation"),
        "活动关优先": t.get("IfActivityFirst"),
        "活动关序号": t.get("ActivityStageIndex"),
        "活动关理智药": t.get("ActivityMedicineNumb"),
        "作战开关": t.get("IfFight"),
    }


def maa_from_files(automas_dir) -> dict:
    """The Arknights section read from AUTO-MAS's scripts.yaml, the file
    the plan text reads (plan._scripts). Raises when it cannot be read or holds
    no MAA user, so the phone state says so instead of sending {}.

    The file is current: AUTO-MAS saves it on every committed set
    (app/models/ConfigBase.py set -> _commit_changes -> save). Unlike _mas it
    needs no backend, which read() skips once the machine is going down (the
    service-stop push)."""
    if not automas_dir:
        raise FileNotFoundError("没配 AUTO-MAS 目录")
    data = mastercfg.read(Path(automas_dir) / "config" / mastercfg.SCRIPTS)
    found = None
    for inst, node in mastercfg.iter_nodes(data):
        if inst.get("type") != "MaaConfig":
            continue
        # The same user _mas and the phone's changes pick (mastercfg.pick).
        if got := mastercfg.pick(mastercfg.script_users(inst, node)):
            u = got[1]
            found = maa_fields(mastercfg.info_view(u), u.get("Task") or {})
    if found is None:
        raise LookupError("scripts.yaml 里没有 MAA 脚本的用户")
    return found


def _queues(out: dict) -> None:
    names = {sid: str((v.get("Info") or {}).get("Name") or "")
             for sid, v in _post("/api/scripts/get")["data"].items()}
    from ark_relay.features.annihilation import _backend_unreachable, _going_down  # noqa: PLC0415
    from ark_relay.core.plan import _startup_runs  # noqa: PLC0415 - the one reading of StartUpMode
    out["队列"] = {}
    for qid, c in _post("/api/queue/get")["data"].items():
        info = c.get("Info") or {}
        why = ""
        try:
            items = _post("/api/queue/item/get", {"queueId": qid})["data"].values()
            scripts = [names.get(str((i.get("Info") or {}).get("ScriptId")), "")
                       for i in items]
            _last_error.pop(str(qid), None)
        except Exception as exc:  # don't sink the queue section for one queue
            if _backend_unreachable(exc):
                raise           # the backend is gone: read() reports the section
            # [] alone reads as a shift that runs no games: mark it.
            scripts, why = [], f"{type(exc).__name__}: {exc}"
            if _going_down():
                log.info("机器在关机，队列 %s 的脚本名单没读到", info.get("Name") or qid)
            elif _last_error.get(str(qid)) != why:
                log.warning("队列 %s 的脚本名单读不到（%s），快照里那一班的脚本是空的",
                            info.get("Name") or qid, why)
                _last_error[str(qid)] = why
        row = {
            "定时": info.get("TimeEnabled"),
            "开机跑": _startup_runs(info),
            "脚本": [x for x in scripts if x],
        }
        if why:
            row["脚本读不到"] = why
        out["队列"][str(info.get("Name") or "?")] = row


def _okww_readable_fields(tacet_idx, forgery_idx) -> dict:
    """Human-readable WuWa echo-set and forgery labels derived from F2 indices (R-07)."""
    from ark_relay.core.wuwa_tables import wuwa_forgery, wuwa_tacet  # noqa: PLC0415
    extra: dict = {}
    if isinstance(tacet_idx, int) and not isinstance(tacet_idx, bool):
        extra["无音区声骸套装"] = wuwa_tacet.sets_label(tacet_idx)
        extra["无音区名称"] = wuwa_tacet.label(tacet_idx)
    if isinstance(forgery_idx, int) and not isinstance(forgery_idx, bool):
        extra["凝素领域名称"] = wuwa_forgery.label(forgery_idx)
    return extra


def _okww(out: dict) -> None:
    d = master_config_dir(_env_path("ARK_AUTOMAS_DIR"), "DailyTask.json")
    if d is None:
        out["OK-WW(母本)"] = "找不到母本目录（ARK_AUTOMAS_DIR 没设或结构变了）"
        return
    ok: dict = {}
    for f in OKWW_FILES:
        p = d / f
        if not p.exists():
            continue
        try:
            doc = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            ok[f[:-5]] = f"读不了: {exc}"
            log.debug("鸣潮母本 %s 读不了（%s: %s）", f, type(exc).__name__, exc)
            log.warning("鸣潮母本读不了", exc_info=True)
            continue
        if f == "DailyTask.json" and isinstance(doc, dict):
            doc = {
                **doc,
                **_okww_readable_fields(
                    doc.get("Which Tacet Suppression to Farm"),
                    doc.get("Which Forgery Challenge to Farm"),
                ),
            }
        ok[f[:-5]] = doc
    out["OK-WW(母本·生效的)"] = ok


# Held by the packaged relay's main program for as long as it runs (app_main.MUTEX; the
# watchdog, packaging/watchdog/ark_watchdog.py, looks for the same name). Not called
# *_MUTEX here: tests/test_user_switches.py reads any *_MUTE* name as a muted alarm.
_MAIN_LOCK_NAME = "Global\\ArkRelayMain"
_SYNCHRONIZE = 0x00100000


def _relay_state() -> str:
    """RUNNING / STOPPED / ?. The packaged relay (scheduled task \\ArkRelay\\main) is
    running exactly while its mutex exists."""
    import pywintypes, win32api, win32event  # noqa: PLC0415 - Windows only
    try:
        win32api.CloseHandle(win32event.OpenMutex(_SYNCHRONIZE, False, _MAIN_LOCK_NAME))
        return "RUNNING"
    except pywintypes.error as exc:
        return "RUNNING" if exc.winerror == 5 else ("STOPPED" if exc.winerror == 2 else "?")


def _runtime(out: dict) -> None:
    """采集当前运行态快照（中继服务状态 + 业务进程存活表 + 一次性不刷体力开关）。
    进程表读不出来时整段抛给 read()，由它记进 _运行时错误 并告警。"""
    # A hand-set one-shot switch with no display anywhere is a switch that gets
    # forgotten. This one stops all stamina spending, so forgetting it means
    # waveplates sit at the cap overflowing while every other surface says farming
    # is happening.
    from ark_relay.core.config import BUSY_PROCS, ORCHESTRATOR_PROC, no_stamina_farm  # noqa: PLC0415
    if no_stamina_farm():
        out["⚠️ 不刷体力"] = "开着（一次性开关，关掉它才恢复）"
    try:
        out["ark-relay"] = _relay_state()
    except Exception as exc:  # noqa: BLE001 - pywin32 missing or broken: the rest still reads
        out["ark-relay"] = "?"
        log.debug("查不了中继自己在不在跑（%s: %s）", type(exc).__name__, exc)
        log.warning("查不了中继自己在不在跑", exc_info=True)
    # 共享 config.py 里定义的忙碌进程列表，底层走 Win32 原生 winproc.any_running（零 tasklist 子进程）。
    names = (ORCHESTRATOR_PROC,) + BUSY_PROCS
    state, matched = winproc.any_running(names)
    if state is winproc.ProcState.UNKNOWN:
        raise RuntimeError("看不出游戏机上有哪些程序在跑（winproc.any_running 没答上）")
    progs = {n[:-4] if n.endswith(".exe") else n: n in matched for n in names}
    # OK-WW 以 pythonw.exe 运行，继续通过带缓存的命令行查询确认（读不到保守按存活算）。
    py = _okww_python_cached()
    if py is None:
        out["OK-WW python"] = "没查"
    progs["ok-ww"] = progs.get("ok-ww", False) or bool(py)
    out["程序"] = progs


def read_runtime() -> dict:
    """Only the runtime section (_runtime): the relay service's state and the running
    programs, which is all of a snapshot the phone shows (phone.state_payload).

    The phone's queues and config come from the files (plan.queue_rows,
    maa_from_files), so a publish does not call the AUTO-MAS backend: every
    publish used to run _mas / _queues / _okww and throw them away, and their
    failures reached the group as 「快照的 _MAS错误 这一段读不到」 (audit 11 #2;
    relay.log 10-06 and 10-10)."""
    return read(only=("_运行时错误",))


# ---------- 极速在跑脚本识别与预计耗时/进度（同步随 COS 心跳 hb.json 下发） ----------

_LIVE_LOCK = threading.Lock()
_ACTIVE_RUN: dict = {"script": "", "started": 0}
_EST_CACHE: dict[tuple[str, str, bool], tuple[float, int]] = {}
_EST_TTL_S = 300.0
_LIVE_DONE = frozenset({"完成", "已结束", "成功", "失败", "错误", "中止", "跳过",
                        "done", "finished", "success", "failed", "error", "aborted", "cancelled", "skipped"})
_LIVE_WAIT = frozenset({"", "等待", "排队", "未开始", "waiting", "pending", "queued", "idle"})
_PROC_TO_SCRIPT: tuple[tuple[tuple[str, ...], str], ...] = (
    (("MAA", "dnplayer"), "MAA"),
    (("MaaEnd", "Endfield"), "MaaEnd"),
    (("ok-ww", "Client-Win64-Shipping", "Wuthering Waves"), "OK-WW"),
)


def _norm_script_name(raw: str) -> str:
    s = str(raw or "").strip()
    lo = s.lower()
    if s in ("MAA", "明日方舟") or lo == "maa":
        return "MAA"
    if s in ("MaaEnd", "终末地") or lo == "maaend":
        return "MaaEnd"
    if "ok-ww" in lo or "okww" in lo or s == "鸣潮":
        return "OK-WW"
    return ""


def _script_from_snapshot(snap) -> "tuple[str, int]":
    """从 AUTO-MAS runtime-snapshot 里提取当前正在执行的脚本名与可选起始时间戳（秒）。"""
    if not isinstance(snap, dict):
        return "", 0
    from ark_relay.core import engine as _eng  # noqa: PLC0415
    first_unfinished = ""
    first_ts = 0
    for task in snap.get("tasks") or []:
        if not _eng._task_unfinished(task):
            continue
        for item in _eng._task_items(task):
            sc = _norm_script_name(item.get("name") or "")
            if not sc:
                continue
            st = str(item.get("status") or "").strip().lower()
            if st in _LIVE_DONE:
                continue
            ts = _parse_live_ts(item.get("startTime") or item.get("startedAt") or task.get("createdAt"))
            if st not in _LIVE_WAIT:
                return sc, ts
            if not first_unfinished:
                first_unfinished, first_ts = sc, ts
    return first_unfinished, first_ts


def _parse_live_ts(raw) -> int:
    if isinstance(raw, (int, float)) and not isinstance(raw, bool) and raw > 1_000_000_000:
        return int(raw / 1000) if raw > 10_000_000_000 else int(raw)
    if isinstance(raw, str) and raw.strip():
        try:
            dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=SERVER_TZ)
            return int(dt.timestamp())
        except ValueError:
            return 0
    return 0


def _quick_automas_snapshot(timeout: float = 1.5):
    """低超时探测 AUTO-MAS runtime-snapshot，避免拖慢心跳与刷新。"""
    import urllib.request  # noqa: PLC0415
    from ark_relay.core import config as _cfg  # noqa: PLC0415
    if not _cfg.IS_WINDOWS or getattr(_no_query, "on", False):
        return None
    try:
        with urllib.request.urlopen(_cfg.mas_base() + "/api/dispatch/runtime-snapshot", timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception:  # noqa: BLE001 - 探测不到直接回退到进程表
        return None


def _active_procs_fast() -> list[str]:
    """极速枚举当前活跃的游戏/脚本进程（毫秒级 Win32 遍历 + OK-WW 缓存）。"""
    from ark_relay.core.config import BUSY_PROCS  # noqa: PLC0415
    state, matched = winproc.any_running(BUSY_PROCS)
    procs: list[str] = []
    if state is not winproc.ProcState.UNKNOWN:
        procs = [n[:-4] if n.endswith(".exe") else n for n in BUSY_PROCS if n in matched]
    if _okww_python_cached() and "ok-ww" not in procs:
        procs.append("ok-ww")
    return procs


def _script_from_procs(procs: list[str]) -> str:
    pset = set(procs)
    for group, sc in _PROC_TO_SCRIPT:
        if any(p in pset for p in group):
            return sc
    return ""


def _estimate_script_sec(state_dir, script: str, now_dt: datetime) -> int:
    """按近 14 天账本成功记录中位数估算脚本耗时（秒）；终末地自动区分周一/四采集日。"""
    gather_day = now_dt.weekday() in (0, 3) if script == "MaaEnd" else False
    defaults = {"MAA": 480, "MaaEnd": 2400 if gather_day else 1200, "OK-WW": 900}
    if not state_dir:
        return defaults.get(script, 600)
    key = (str(state_dir), script, gather_day)
    now_m = time.monotonic()
    with _LIVE_LOCK:
        hit = _EST_CACHE.get(key)
        if hit and now_m - hit[0] < _EST_TTL_S:
            return hit[1]
    same_day: list[float] = []
    all_durs: list[float] = []
    try:
        from ark_relay.core.ledger import State, manual_stop  # noqa: PLC0415
        st = State(Path(state_dir))
        for back in range(14):
            day = (now_dt - timedelta(days=back)).strftime("%Y-%m-%d")
            for e in st.read_ledger(day):
                if e.get("script") != script or not e.get("ok") or manual_stop(e):
                    continue
                try:
                    s_dt = datetime.fromisoformat(str(e["started"]))
                    f_dt = datetime.fromisoformat(str(e["finished"]))
                except (KeyError, ValueError, TypeError):
                    continue
                dur = (f_dt - s_dt).total_seconds()
                if 60 <= dur <= 7200:
                    all_durs.append(dur)
                    if script == "MaaEnd" and (s_dt.astimezone(SERVER_TZ).weekday() in (0, 3)) == gather_day:
                        same_day.append(dur)
    except Exception:  # noqa: BLE001 - 账本不可读时退回合理默认值
        pass
    samples = same_day if len(same_day) >= 2 else all_durs
    est = int(round(statistics.median(samples))) if samples else defaults.get(script, 600)
    est = max(120, est)
    with _LIVE_LOCK:
        _EST_CACHE[key] = (now_m, est)
    return est


def live_run_progress(cfg=None, state_dir=None, *, runtime_procs: "list[str] | None" = None,
                      automas_snap=None, now: "datetime | None" = None) -> "dict | None":
    """采集当前正在跑的脚本、开始时间、预计耗时与进度百分比，供 COS 心跳与手机快照共用。"""
    now_dt = (now or datetime.now(tz=SERVER_TZ)).astimezone(SERVER_TZ)
    now_i = int(now_dt.timestamp())
    sd = state_dir if state_dir is not None else getattr(cfg, "state_dir", None)
    procs = list(runtime_procs) if runtime_procs is not None else _active_procs_fast()
    snap = automas_snap if automas_snap is not None else _quick_automas_snapshot()
    script, snap_started = _script_from_snapshot(snap)
    if not script:
        script = _script_from_procs(procs)
    with _LIVE_LOCK:
        if not script:
            _ACTIVE_RUN["script"] = ""
            _ACTIVE_RUN["started"] = 0
            return None
        if _ACTIVE_RUN["script"] != script or _ACTIVE_RUN["started"] <= 0:
            use_start = snap_started if (snap_started and now_i - 10800 <= snap_started <= now_i + 60) else now_i
            _ACTIVE_RUN["script"] = script
            _ACTIVE_RUN["started"] = use_start
        started = int(_ACTIVE_RUN["started"])
    est_sec = _estimate_script_sec(sd, script, now_dt)
    elapsed = max(0, now_i - started)
    pct = min(99, max(0, int(round(elapsed * 100.0 / est_sec))))
    left_sec = max(0, est_sec - elapsed)
    return {
        "script": script,
        "name": GAME_ZH.get(script, script),
        "started": started,
        "est_sec": est_sec,
        "elapsed": elapsed,
        "pct": pct,
        "left_sec": left_sec,
        "eta": started + est_sec,
        "at": now_i,
        "procs": procs,
    }


def read(only: "tuple[str, ...] | None" = None) -> dict:
    """Read one full snapshot (the self-check); `only` limits it to the sections
    with those error labels. A section that fails records an error; the rest is unaffected.
    """
    out: dict = {}
    from ark_relay.features.annihilation import _going_down as down  # noqa: PLC0415

    for label, fn in (("_MAS错误", _mas), ("_队列错误", _queues),
                      ("_OKWW错误", _okww), ("_运行时错误", _runtime)):
        if only is not None and label not in only:
            continue
        if label in ("_MAS错误", "_队列错误") and down():
            continue
        try:
            fn(out)
        except Exception as exc:
            out[label] = f"{type(exc).__name__}: {exc}"
            if down():   # the shutdown began while this section was being read
                log.info("机器在关机，快照的 %s 这一段没读到", label)
            else:
                log.warning("快照的 %s 这一段读不到", label, exc_info=True)
    return out
