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
import re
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
            from ark_relay.core.config import boss_material_target, no_tacet_farm  # noqa: PLC0415
            override_note = {}
            if str(doc.get("Which to Farm") or "") == "Tacet Suppression":
                if bm := boss_material_target():
                    override_note["当前体力接管"] = f"强敌·{bm['target']}{bm['row']}（无音区不刷）"
                elif no_tacet_farm():
                    override_note["当前体力接管"] = "无音区刷取已关闭（老无音区不刷）"
            doc = {
                **doc,
                **_okww_readable_fields(
                    doc.get("Which Tacet Suppression to Farm"),
                    doc.get("Which Forgery Challenge to Farm"),
                ),
                **override_note,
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
_ACTIVE_RUN: dict = {"script": "", "started": 0, "queue": ""}
_SHIFT_ACTUAL: dict[str, int] = {}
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


_RE_MAA_PLAN = re.compile(r'Index\s+\d+,\s+Type\s+"[^"]+",\s+Name\s+([^,\r\n]+),\s+IsEnable\s+true')
_RE_MAA_STAGE = re.compile(r'GetFightStage:(?:\s*from\s*\[([^\]]*)\],)?[^\r\n]*selected\s+([A-Za-z0-9_-]+)')
_RE_MAA_SKIP = re.compile(r'<\d+>\s*[^:\r\n]+[:：]\s*([^\r\n]+?)\s+任务跳过')
_RE_MAA_START = re.compile(r'开始任务:\s*([^\r\n]+)')
_RE_MAA_DONE = re.compile(r'完成任务:\s*([^\r\n]+)')
_RE_MAA_ACTION = re.compile(r'开始行动\s*([^\r\n,，]+)')
_RE_MAA_FACILITY = re.compile(r'当前设施:\s*([^\r\n]+)')
_RE_EF_LOC = re.compile(r'目标地点[：:]\s*([^\r\n]+)')
_RE_MAA_TS = re.compile(r'^\[(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)')
_RE_EF_START = re.compile(r'任务开始:\s*([^\r\n]+)')
_RE_EF_DONE = re.compile(r'任务完成:\s*([^\r\n]+)')
_RE_OKWW_LINE = re.compile(r'^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d),\d+\s+\w+\s+TaskExecutor\s+(\w+):(.*)')
_RE_LEAD_EMOJI = re.compile(r'^[^\u4e00-\u9fffA-Za-z0-9]+')
_OKWW_TASK_UNIFIED = {
    "ForgeryTask": ("刷体力", "凝素领域"),
    "TacetTask": ("刷体力", "无音区"),
    "NightmareNestTask": ("刷聚落", ""),
    "FarmEchoTask": ("周本", "战歌重奏"),
    "GardenTask": ("周常乐园", ""),
    "CultivationTask": ("刷体力", "养成副本"),
    "SimulationTask": ("刷体力", "模拟领域"),
}


def _plain_maa_task(raw: str) -> "tuple[str, str]":
    """将 MAA 原生任务名（含英文内部 ID 与中文名）统一映射为三游通用大白话 (主动作, 简短位置/说明)。"""
    s = raw.strip()
    if "唤醒" in s or "StartUp" in s or "启动" in s:
        return ("启动登录", "")
    if "关闭" in s or "CloseDown" in s or "Closedown" in s:
        return ("收尾退出", "")
    if "剿灭" in s or "Annihilation" in s:
        return ("周本", "剿灭")
    if "理智" in s or "作战" in s or "Fight" in s:
        return ("刷体力", "")
    if "训练" in s or "Training" in s:
        return ("基建", "训练室")
    if "基建" in s or "Infrast" in s:
        return ("基建", "换班")
    if "公招" in s or "Recruit" in s:
        return ("公招", "")
    if "信用" in s or "Mall" in s:
        return ("基建", "信用商店")
    if "领取" in s or "奖励" in s or "Award" in s:
        return ("领奖励", "")
    if "肉鸽" in s or "Roguelike" in s:
        return ("肉鸽", "")
    if "生息" in s or "Reclamation" in s:
        return ("生息演算", "")
    if "仓库" in s or "Depot" in s:
        return ("基建", "仓库识别")
    if "干员" in s or "OperBox" in s:
        return ("基建", "干员识别")
    return (s, "")


def _maa_stage_with_type(stage: str) -> str:
    """为方舟关卡保留刷取类型标签（活动关/龙门币/经验/芯片/材料/主线），绝不砍信息。"""
    s = stage.strip()
    if not s or s.lower() in ("null", "none", "nil"):
        return ""
    up = s.upper()
    if up.startswith("CE-"):
        return f"龙门币 {s}"
    if up.startswith("LS-"):
        return f"经验 {s}"
    if up.startswith("PR-"):
        return f"芯片 {s}"
    if up.startswith(("CA-", "AP-", "SK-")):
        return f"材料 {s}"
    if re.match(r"^\d+-\d+", up):
        return f"主线 {s}"
    if re.match(r"^[A-Z]{2,}-\d+", up):
        return f"活动关 {s}"
    return s


# MaaEnd 常见 taskName 英文内部 ID 的离线兜底译表；在线优先从 MaaEnd 本体 interface.json + zh_cn.json 动态读取。
_MAAEND_TASK_ZH_FALLBACK: dict[str, str] = {
    "GiftOperator": "赠送干员礼物",
    "GearAssembly": "装备制造",
    "VisitFriends": "拜访好友",
    "DijiangRewards": "基建任务",
    "CreditShopping": "信用点购物",
    "CreditShoppingN2": "信用点购物",
    "DeliveryJobs": "转交委托",
    "SellProduct": "据点交易",
    "OutpostTrading": "据点交易",
    "EnvironmentMonitoring": "环境监测",
    "AutoStockpile": "自动囤货",
    "AutoSell": "售卖弹性物资",
    "AutoStockStaple": "购买稳定物资",
    "ProtocolSpace": "协议空间",
    "TrialOfSwordmancy": "选剑演武",
    "DecomposeWeaponEssence": "基质分解回收",
    "EssenceFilter": "基质筛选锁定",
    "AutoEssence": "基质刷取",
    "AutoCollect": "自动采集",
    "DailyRewards": "日常奖励领取",
    "UmbralMonument": "影拓丰碑",
    "WarEcho": "战争回响",
    "ArenaOfGames": "百趣演武",
    "AutoEcoFarm": "生态农场",
    "ResourceRecycleStation": "资源回收站",
    "ClaimSimulationRewards": "领取模拟空间奖励",
    "AutoDailyMission": "自动日常任务",
    "ExclusionZoneRebuilding": "重建禁区",
    "ReceiveProdManual": "简制手册领取",
    "StashBackpack": "背包存取与补给",
    "SanityExtractor": "萃取理智",
    "CloseGame": "关闭游戏",
    "CloseGamePC": "关闭游戏",
}


def _maaend_task_zh_map(maaend_dir) -> dict[str, str]:
    """从 MaaEnd 本体 interface.json 导入定义 + locales/interface/zh_cn.json 动态构建 taskName -> 中文名。"""
    out = dict(_MAAEND_TASK_ZH_FALLBACK)
    if not maaend_dir:
        return out
    try:
        from ark_relay.core import mastercfg  # noqa: PLC0415
        _, task_defs = mastercfg._maaend_defs(maaend_dir)
        loc = mastercfg._Locale(maaend_dir)
        for tn, td in task_defs.items():
            if not isinstance(td, dict):
                continue
            lbl = loc(td.get("label") or "")
            if lbl and not lbl.startswith("$") and lbl != tn:
                out[tn] = lbl
        # 兜底读取 locales/interface/zh_cn.json 中形如 task.<Name>.label 的直接条目
        for k, v in loc.table.items():
            if k.startswith("task.") and k.endswith(".label") and k.count(".") == 2 and isinstance(v, str) and v:
                out.setdefault(k.split(".")[1], v)
    except Exception:  # noqa: BLE001
        pass
    return out


def _endfield_step_key(title: str, detail: str) -> tuple[str, str]:
    """终末地子步骤规范去重键（忽略括号内动态地点，确保计划项与日志实跑项 1:1 严格对齐）。"""
    return (title.strip(), detail.split("（", 1)[0].strip())


def _plain_endfield_task(raw: str, loc: str = "", zh_map: dict[str, str] | None = None) -> "tuple[str, str]":
    """将 MaaEnd 任务名（支持中文日志名与英文 taskName）统一为三游大白话动词，绝不泄漏英文 ID、绝不让不同任务撞车。"""
    s0 = _RE_LEAD_EMOJI.sub("", raw.strip()).strip() or raw.strip()
    mapped = (zh_map or _MAAEND_TASK_ZH_FALLBACK).get(s0) or _MAAEND_TASK_ZH_FALLBACK.get(s0, s0)
    s = _RE_LEAD_EMOJI.sub("", mapped).strip() or s0
    if "关闭游戏" in s or "退出" in s:
        return ("收尾退出", "")
    if "启动" in s or "登录" in s or "唤醒" in s:
        return ("启动登录", "")
    # 先识别基质分解/筛选锁定，避免被下面的「基质」误归成「刷体力 · 基质」并与基质刷取撞车
    if any(k in s for k in ("分解", "筛选", "锁定")):
        return (s, "")
    if any(k in s for k in ("基质", "理智", "刷取", "协议空间", "副本", "钱币", "经验", "技能", "材料")):
        if "基质" in s:
            kind = "基质"
        elif "钱币" in s or "刷钱" in s:
            kind = "刷钱"
        else:
            kind = s.replace("消耗理智", "").replace("刷取", "").strip(" ·：:") or s
        detail = f"{kind}（{loc}）" if loc else kind
        return ("刷体力", detail)
    if any(k in s for k in ("采集", "稀土", "巡逻", "矿")):
        sub = "" if s in ("自动采集", "野外采集", "采集") else s.replace("采集", "").strip(" ·：:")
        return ("采集", sub)
    if any(k in s for k in ("周常", "周本", "影拓", "战争回响")):
        return ("周本", s)
    if any(k in s for k in ("帝江号", "基建", "制造", "生产", "线索", "会客", "收菜", "仓库", "换班")):
        return ("基建", s.replace("基建", "").strip(" ·：:") or "换班")
    if any(k in s for k in ("领", "邮件", "通行证", "日常", "签到", "礼物", "福利", "奖励", "活跃")):
        return ("领奖励", "" if s in ("领取奖励", "领奖励") else s)
    return (s, "")


def _okww_farm_detail(cls_name: str, default_place: str) -> str:
    """结合 OK-WW 母本 DailyTask.json 补齐刷取类型与具体目标（如 凝素领域（静灭云渊·音感仪）/ 模拟领域（刷钱·贝币））。"""
    try:
        d = master_config_dir(_env_path("ARK_AUTOMAS_DIR"), "DailyTask.json")
        if d is None:
            return default_place
        doc = json.loads((d / "DailyTask.json").read_text(encoding="utf-8"))
        if not isinstance(doc, dict):
            return default_place
        from ark_relay.core.wuwa_tables import wuwa_forgery, wuwa_tacet  # noqa: PLC0415
        if cls_name == "ForgeryTask":
            idx = doc.get("Which Forgery Challenge to Farm")
            if isinstance(idx, int) and not isinstance(idx, bool):
                lbl = wuwa_forgery.label(idx).removeprefix("凝素领域·").strip()
                rew = wuwa_forgery.reward(idx)
                sub = f"{lbl}·{rew}" if (lbl and rew) else (lbl or rew)
                return f"凝素领域（{sub}）" if sub else default_place
        if cls_name == "TacetTask":
            from ark_relay.core.config import boss_material_target, no_tacet_farm  # noqa: PLC0415
            if bm := boss_material_target():
                return f"强敌·{bm['target']}{bm['row']}"
            if no_tacet_farm():
                return "无音区已关（不刷）"
            idx = doc.get("Which Tacet Suppression to Farm")
            if isinstance(idx, int) and not isinstance(idx, bool):
                lbl = wuwa_tacet.label(idx).removeprefix("无音区·").strip()
                return f"无音区（{lbl}）" if lbl else default_place
        if cls_name == "SimulationTask":
            mat = str(doc.get("Material Selection") or "")
            mat_zh = {"Shell Credit": "刷钱·贝币", "Resonator EXP": "角色经验", "Weapon EXP": "武器经验"}.get(mat, mat)
            return f"模拟领域（{mat_zh}）" if mat_zh else default_place
    except Exception:  # noqa: BLE001
        pass
    return default_place


def _parse_log_ts(raw_ts: str) -> int:
    try:
        dt = datetime.strptime(raw_ts.strip(), "%Y-%m-%d %H:%M:%S").replace(tzinfo=SERVER_TZ)
        return int(dt.timestamp())
    except ValueError:
        return 0


def _read_okww_tail(max_bytes: int = 16384) -> str:
    """兜底读取 OK-WW 实时日志末尾（支持独立刷声骸或 AUTO-MAS 未回传 current.log 时）。"""
    try:
        from ark_relay.core import config as _cfg  # noqa: PLC0415
        logs_dir = _cfg.okww_root() / "data" / "apps" / "ok-ww" / "working" / "logs"
        files = sorted(logs_dir.glob("*.log"), key=lambda p: p.stat().st_mtime, reverse=True)
        if not files:
            return ""
        p = files[0]
        with p.open("rb") as fh:
            size = p.stat().st_size
            fh.seek(max(0, size - max_bytes))
            return fh.read().decode("utf-8", errors="replace")
    except OSError:
        return ""


def _line_ts_before(text: str, pos: int) -> int:
    """提取文本位置 pos 所在行首的日志时间戳（秒）。"""
    bol = text.rfind("\n", 0, pos) + 1
    line = text[bol : min(len(text), bol + 32)]
    if m := _RE_MAA_TS.match(line):
        return _parse_log_ts(m.group(1))
    return 0


def _okww_weekly_flags() -> tuple[bool, bool, int]:
    """读取 OK-WW 母本 DailyTask.json / FarmEchoTask.json，返回 (有周常乐园, 有战歌重奏周本, 第几个周本)。"""
    try:
        d = master_config_dir(_env_path("ARK_AUTOMAS_DIR"), "DailyTask.json")
        if d is None:
            return (False, False, 0)
        doc = json.loads((d / "DailyTask.json").read_text(encoding="utf-8"))
        if not isinstance(doc, dict):
            return (False, False, 0)
        extras = doc.get("Additional Tasks to Run After Daily Task") or doc.get("Additional Tasks") or []
        if not isinstance(extras, list):
            extras = []
        has_garden = any("Weekly Garden" in str(x) for x in extras)
        has_weekly_boss = False
        wb_idx = 0
        if any("Farm 4C Echo" in str(x) for x in extras):
            fe_p = d / "FarmEchoTask.json"
            if fe_p.is_file():
                fe = json.loads(fe_p.read_text(encoding="utf-8"))
                if isinstance(fe, dict) and str(fe.get("Teleport to Boss") or "") == "Weekly Challenge":
                    has_weekly_boss = True
                    wb_idx = int(fe.get("Which Weekly Boss to Teleport") or 1)
        return (has_garden, has_weekly_boss, wb_idx)
    except Exception:  # noqa: BLE001
        return (False, False, 0)


def _okww_planned_steps() -> list[tuple[str, str]]:
    """从 OK-WW 母本 DailyTask.json 按实际执行顺序读取统一大白话阶段（含周常乐园与战歌重奏周本）。"""
    try:
        d = master_config_dir(_env_path("ARK_AUTOMAS_DIR"), "DailyTask.json")
        if d is None:
            return []
        doc = json.loads((d / "DailyTask.json").read_text(encoding="utf-8"))
        if not isinstance(doc, dict):
            return []
        out: list[tuple[str, str]] = [("启动登录", "")]
        has_garden, has_weekly_boss, wb_idx = _okww_weekly_flags()
        if has_weekly_boss:
            out.append(("周本", f"战歌重奏第 {wb_idx} 个" if wb_idx else "战歌重奏"))
        which = str(doc.get("Which to Farm") or "")
        from ark_relay.core.config import boss_material_target, no_tacet_farm  # noqa: PLC0415
        farm_map = {
            "Forgery Challenge": ("刷体力", "凝素领域"),
            "Tacet Suppression": ("刷体力", "无音区"),
            "Simulation Challenge": ("刷体力", "模拟领域"),
        }
        if which == "Tacet Suppression":
            if bm := boss_material_target():
                out.append(("刷体力", f"强敌·{bm['target']}{bm['row']}"))
            elif not no_tacet_farm():
                out.append(("刷体力", "无音区"))
        elif which in farm_map:
            out.append(farm_map[which])
        extras = doc.get("Additional Tasks to Run After Daily Task") or doc.get("Additional Tasks") or []
        if not isinstance(extras, list):
            extras = []
        if doc.get("Farm Nightmare Nest for Daily Echo") or any("Nightmare Nest" in str(x) for x in extras):
            out.append(("刷聚落", ""))
        out.append(("领奖励", ""))
        if has_garden:
            out.append(("周常乐园", ""))
        return out
    except Exception:  # noqa: BLE001
        return []


def _maaend_planned_steps(now: "datetime | None" = None) -> list[tuple[str, str]]:
    """从 MaaEnd 母本 mxu-MaaEnd.json 按实际启用顺序读取当日（含周一/四采集与周常）统一大白话阶段。"""
    try:
        from ark_relay.features import sanity_plan  # noqa: PLC0415
        am = _env_path("ARK_AUTOMAS_DIR")
        d = master_config_dir(am, sanity_plan.MARKER)
        if d is None:
            return []
        doc = json.loads((d / sanity_plan.MARKER).read_text(encoding="utf-8"))
        ins = sanity_plan._automas_instance(doc) if isinstance(doc, dict) else None
        if not isinstance(ins, dict):
            return []
        today_wd = (now or datetime.now(tz=SERVER_TZ)).weekday()
        from ark_relay.core import plan  # noqa: PLC0415
        maaend_dir = plan.script_dir(am, "MaaEnd") if am else None
        zh_map = _maaend_task_zh_map(maaend_dir)
        out: list[tuple[str, str]] = []
        seen_keys: set[tuple[str, str]] = set()
        for t in ins.get("tasks") or []:
            if not isinstance(t, dict) or not t.get("enabled"):
                continue
            name = str(t.get("taskName") or t.get("name") or "").strip()
            if not name or name.startswith("__MXU_"):
                continue
            days = sanity_plan._ticked_days(t, maaend_dir)
            if days is not None and today_wd not in days:
                continue
            resolved = zh_map.get(name, name)
            item = _plain_endfield_task(resolved)
            key = _endfield_step_key(*item)
            if key not in seen_keys:
                seen_keys.add(key)
                out.append(item)
        return out
    except Exception:  # noqa: BLE001
        return []


def _maaend_active_zh_map() -> dict[str, str]:
    try:
        from ark_relay.core import plan  # noqa: PLC0415
        am = _env_path("ARK_AUTOMAS_DIR")
        maaend_dir = plan.script_dir(am, "MaaEnd") if am else None
        return _maaend_task_zh_map(maaend_dir)
    except Exception:  # noqa: BLE001
        return dict(_MAAEND_TASK_ZH_FALLBACK)


def _maa_planned_weekly_annihilation() -> bool:
    """检查 MAA 母本 scripts.yaml 是否启用了周常剿灭（在日志未打印计划前预先列出）。"""
    try:
        am = _env_path("ARK_AUTOMAS_DIR")
        if not am:
            return False
        mf = maa_from_files(am)
        ann = mf.get("剿灭")
        return bool(ann and str(ann).strip().lower() not in ("false", "0", "none", "off", "关闭"))
    except Exception:  # noqa: BLE001
        return False


def _parse_live_step(script: str, log_text: str) -> dict:
    """从当前运行脚本的实时日志里提取统一大白话的「此刻在干」+ 子步骤清单 steps + 进度 + 最新日志时间戳。"""
    text = str(log_text or "")
    if not text and script == "OK-WW":
        text = _read_okww_tail()
    if not text.strip():
        return {}
    lines = text.splitlines()
    last_ts = 0
    for line in reversed(lines[-80:]):
        if m := _RE_MAA_TS.match(line):
            last_ts = _parse_log_ts(m.group(1))
            if last_ts:
                break
        if m := _RE_OKWW_LINE.match(line):
            last_ts = _parse_log_ts(m.group(1))
            if last_ts:
                break

    if script == "MAA":
        planned = [m.group(1).strip() for m in _RE_MAA_PLAN.finditer(text)]
        # MAA 已打印权威 TaskQueueViewModel Index 列表时以本趟真实任务队列为准，不把周二..周日已关掉的剿灭硬塞进待跑
        has_authoritative_queue = "[TaskQueueViewModel]" in text and "Index " in text
        if (not has_authoritative_queue) and _maa_planned_weekly_annihilation() and not any("剿灭" in x or "Annihilation" in x for x in planned):
            planned.append("剿灭作战")
        stage_m = list(_RE_MAA_STAGE.finditer(text))
        stage, null_cands = "", ""
        if stage_m:
            last_sm = stage_m[-1]
            sel = last_sm.group(2).strip()
            if sel.lower() in ("null", "none", "nil"):
                cands = [c.strip().strip('"\' ') for c in (last_sm.group(1) or "").split(",")]
                null_cands = "/".join(c for c in cands if c)
            else:
                stage = _maa_stage_with_type(sel)
        skipped_names = {km.group(1).strip() for km in _RE_MAA_SKIP.finditer(text)}
        starts = list(_RE_MAA_START.finditer(text))
        dones = list(_RE_MAA_DONE.finditer(text))
        step_total = len(planned)
        if not starts:
            step = "启动登录 · 连接模拟器" if "模拟器" in text[-1200:] else "启动登录"
            steps = []
            for raw_t in planned:
                t_zh, d_zh = _plain_maa_task(raw_t)
                if raw_t in skipped_names:
                    det = (f"已跳过（{null_cands} 未开放）" if null_cands else "已跳过（无关卡开放）") if t_zh == "刷体力" else (f"{d_zh}（已跳过）" if d_zh else "已跳过")
                else:
                    det = stage if (t_zh == "刷体力" and stage) else d_zh
                steps.append({"title": t_zh, "status": "pending", "detail": det, "at": 0})
            return {"step": step, "step_idx": 0, "step_total": step_total, "step_at": last_ts, "steps": steps}
        cur_m = starts[-1]
        cur_raw = cur_m.group(1).strip()
        tail_after = text[cur_m.end():]
        step_idx = (planned.index(cur_raw) + 1) if cur_raw in planned else min(len(dones) + 1, max(1, step_total or len(dones) + 1))
        done_by_name: dict[str, int] = {}
        for dm in dones:
            dn = dm.group(1).strip()
            done_by_name[dn] = _line_ts_before(text, dm.start())
        cur_done = bool(dones and dones[-1].start() > cur_m.start())
        cur_title, cur_base_det = _plain_maa_task(cur_raw)
        cur_detail = cur_base_det
        if not cur_done:
            if cur_title == "刷体力":
                acts = list(_RE_MAA_ACTION.finditer(tail_after))
                if stage and acts:
                    cur_detail = f"{stage}（{acts[-1].group(1).strip()}）"
                elif stage:
                    cur_detail = stage
                elif acts:
                    cur_detail = acts[-1].group(1).strip()
            elif facs := list(_RE_MAA_FACILITY.finditer(tail_after)):
                fac = facs[-1].group(1).strip()
                cur_detail = f"{cur_base_det} · {fac}" if cur_base_det else fac
        ordered_raw: list[str] = []
        seen_maa_keys: set[tuple[str, str]] = set()
        for cand in list(planned) + [sm.group(1).strip() for sm in starts]:
            k = _plain_maa_task(cand)
            if cand not in ordered_raw and k not in seen_maa_keys:
                seen_maa_keys.add(k)
                ordered_raw.append(cand)
        steps: list[dict] = []
        for raw_t in ordered_raw:
            t_zh, d_zh = _plain_maa_task(raw_t)
            if raw_t == cur_raw and not cur_done:
                steps.append({"title": t_zh, "status": "running", "detail": cur_detail, "at": last_ts or _line_ts_before(text, cur_m.start())})
            elif raw_t in done_by_name:
                det = stage if (t_zh == "刷体力" and stage) else d_zh
                steps.append({"title": t_zh, "status": "done", "detail": det, "at": done_by_name[raw_t]})
            elif raw_t in skipped_names:
                det = (f"已跳过（{null_cands} 未开放）" if null_cands else "已跳过（无关卡开放）") if t_zh == "刷体力" else (f"{d_zh}（已跳过）" if d_zh else "已跳过")
                steps.append({"title": t_zh, "status": "pending", "detail": det, "at": 0})
            else:
                det = stage if (t_zh == "刷体力" and stage) else d_zh
                steps.append({"title": t_zh, "status": "pending", "detail": det, "at": 0})
        done_cnt = sum(1 for s in steps if s["status"] == "done")
        has_running = any(s["status"] == "running" for s in steps)
        if cur_done:
            done_zh, done_det = _plain_maa_task(dones[-1].group(1).strip())
            done_lbl = f"{done_zh} · {done_det}" if done_det else done_zh
            step = f"已完成 {done_lbl}，准备下一步"
            step_idx = done_cnt
        else:
            step = f"{cur_title} · {cur_detail}" if cur_detail else cur_title
            step_idx = (done_cnt + 1) if has_running else step_idx
        return {"step": step, "step_idx": step_idx, "step_total": len(steps) or step_total, "step_at": last_ts, "steps": steps}

    if script == "MaaEnd":
        ef_planned = _maaend_planned_steps()
        ef_zh_map = _maaend_active_zh_map()
        starts = list(_RE_EF_START.finditer(text))
        dones = list(_RE_EF_DONE.finditer(text))
        if not starts:
            tail = text[-1200:]
            if "更新" in tail:
                step = "启动登录 · 检查更新"
            elif "加载资源" in tail:
                step = "启动登录 · 加载资源"
            else:
                step = "启动登录"
            steps = [{"title": "启动登录", "status": "running", "detail": step.replace("启动登录 · ", "") if " · " in step else "", "at": last_ts}]
            for pt, pd in ef_planned:
                if pt != "启动登录":
                    steps.append({"title": pt, "status": "pending", "detail": pd, "at": 0})
            return {"step": step, "step_idx": 0, "step_total": len(ef_planned), "step_at": last_ts, "steps": steps}
        done_by_name: dict[str, int] = {}
        for dm in dones:
            dn = _RE_LEAD_EMOJI.sub("", dm.group(1).strip()).strip() or dm.group(1).strip()
            done_by_name[dn] = _line_ts_before(text, dm.start())
        cur_m = starts[-1]
        cur_raw = _RE_LEAD_EMOJI.sub("", cur_m.group(1).strip()).strip() or cur_m.group(1).strip()
        cur_done = bool(dones and dones[-1].start() > cur_m.start())
        steps = []
        seen_keys: set[tuple[str, str]] = set()
        step_by_key: dict[tuple[str, str], int] = {}
        for i, sm in enumerate(starts):
            sn = _RE_LEAD_EMOJI.sub("", sm.group(1).strip()).strip() or sm.group(1).strip()
            seg_end = starts[i + 1].start() if i + 1 < len(starts) else len(text)
            loc_m = list(_RE_EF_LOC.finditer(text[sm.end():seg_end]))
            loc = loc_m[-1].group(1).strip() if loc_m else ""
            t_zh, d_zh = _plain_endfield_task(sn, loc=loc, zh_map=ef_zh_map)
            key = _endfield_step_key(t_zh, d_zh)
            is_cur_running = (sn == cur_raw and not cur_done and i == len(starts) - 1)
            st_val = "running" if is_cur_running else "done"
            ts_val = (last_ts or _line_ts_before(text, sm.start())) if is_cur_running else (done_by_name.get(sn) or _line_ts_before(text, sm.start()))
            if key in step_by_key:
                prev = steps[step_by_key[key]]
                prev["status"] = st_val
                if d_zh:
                    prev["detail"] = d_zh
                if ts_val:
                    prev["at"] = ts_val
                continue
            seen_keys.add(key)
            step_by_key[key] = len(steps)
            steps.append({"title": t_zh, "status": st_val, "detail": d_zh, "at": ts_val})
        for pt, pd in ef_planned:
            key = _endfield_step_key(pt, pd)
            if key not in seen_keys:
                seen_keys.add(key)
                steps.append({"title": pt, "status": "pending", "detail": pd, "at": 0})
        done_cnt = sum(1 for s in steps if s["status"] == "done")
        has_running = any(s["status"] == "running" for s in steps)
        if cur_done:
            done_raw = _RE_LEAD_EMOJI.sub("", dones[-1].group(1).strip()).strip() or cur_raw
            dz, dd = _plain_endfield_task(done_raw, zh_map=ef_zh_map)
            done_lbl = f"{dz} · {dd}" if dd else dz
            step = f"已完成 {done_lbl}，切换下一步"
            idx = done_cnt
        else:
            cur_item = next((s for s in steps if s["status"] == "running"), steps[-1])
            step = f"{cur_item['title']} · {cur_item['detail']}" if cur_item["detail"] else cur_item["title"]
            idx = done_cnt + (1 if has_running else 0)
        total = len(steps) if ef_planned else 0
        return {"step": step, "step_idx": idx, "step_total": total, "step_at": last_ts, "steps": steps}

    if script == "OK-WW":
        stamina = ""
        for line in reversed(lines[-120:]):
            if "current_stamina" in line:
                parts = line.strip().split()
                if parts and parts[-1].isdigit():
                    stamina = parts[-1]
                    break
        observed: list[dict] = []
        obs_idx: dict[str, int] = {}
        all_done = False
        for line in lines[-2000:]:
            m = _RE_OKWW_LINE.match(line)
            if not m:
                continue
            ts = _parse_log_ts(m.group(1))
            cls_name, msg = m.group(2), m.group(3).strip()
            low = msg.lower()
            if "successfully executed task" in low:
                all_done = True
                continue
            title, detail = "", ""
            if cls_name == "DailyTask":
                if any(k in low for k in ("wait_login", "monthly_card", "wait_main", "login", "check_update")):
                    title, detail = "启动登录", ""
                elif any(k in low for k in ("open_daily", "daily progress", "daily points", "活跃度")):
                    # open_daily 在刷体力前只读体力与活跃，绝不能提前把结尾的「领奖励」标成已完成
                    title, detail = "核对日常", ""
                elif any(k in low for k in ("claim", "mail", "podcast", "battle_pass", "battle pass", "领奖", "战令")):
                    title, detail = "领奖励", "日常/邮件/战令"
                else:
                    continue
            elif cls_name == "NightmareNestTask":
                title = "刷聚落"
                detail = next((n for n in mastercfg.ONLY_NESTS if n in msg), "")
                if not detail and (nm := re.search(r"nest name:\s*([^\s（(]+)", msg)):
                    detail = nm.group(1).removesuffix("残象聚落")
            elif cls_name in _OKWW_TASK_UNIFIED:
                title, place = _OKWW_TASK_UNIFIED[cls_name]
                if title == "刷体力":
                    rich_place = _okww_farm_detail(cls_name, place)
                    if stamina:
                        detail = f"{rich_place} · 体力 {stamina}" if "（" in rich_place else f"{rich_place}（体力 {stamina}）"
                    else:
                        detail = rich_place
                else:
                    detail = place
            if not title:
                continue
            key = f"{title}:{detail.split('（')[0]}" if title in ("刷体力", "周本") and detail else title
            if key in obs_idx:
                item = observed[obs_idx[key]]
                if detail:
                    item["detail"] = detail
                if ts:
                    item["at"] = ts
            else:
                obs_idx[key] = len(observed)
                observed.append({"title": title, "status": "done", "detail": detail, "at": ts})
        # 一旦已经进到任意后续业务步骤，说明「启动登录」早在最开头就完成了（即使滚出日志窗口也绝不能排到末尾当待跑）
        if observed and not any(it["title"] == "启动登录" for it in observed):
            observed.insert(0, {"title": "启动登录", "status": "done", "detail": "", "at": 0})
        # 已完成的步骤按「启动登录固定置顶，其余按真实完成时间戳升序」排列，避免 10:34 排到 10:21 前面
        if len(observed) > 1:
            if all_done:
                observed = [it for _, it in sorted(
                    enumerate(observed),
                    key=lambda kv: (0 if kv[1]["title"] == "启动登录" else 1, kv[1]["at"] or 10**12, kv[0]),
                )]
            else:
                cur_item = observed[-1]
                done_sorted = [it for _, it in sorted(
                    enumerate(observed[:-1]),
                    key=lambda kv: (0 if kv[1]["title"] == "启动登录" else 1, kv[1]["at"] or 10**12, kv[0]),
                )]
                observed = done_sorted + [cur_item]
        steps = []
        seen_titles = {it["title"] for it in observed}
        if observed:
            for i, item in enumerate(observed):
                st = "done" if (all_done or i < len(observed) - 1) else "running"
                steps.append({**item, "status": st})
        if not all_done:
            for pt, pd in _okww_planned_steps():
                if pt not in seen_titles:
                    steps.append({"title": pt, "status": "pending", "detail": pd, "at": 0})
        if all_done:
            return {"step": "收尾退出", "step_idx": len(observed), "step_total": len(steps), "step_at": last_ts, "steps": steps}
        if observed:
            cur = observed[-1]
            step = f"{cur['title']} · {cur['detail']}" if cur["detail"] else cur["title"]
            return {"step": step, "step_idx": len(observed), "step_total": len(steps), "step_at": last_ts, "steps": steps}
        return {"step": "启动登录", "step_idx": 0, "step_total": len(steps), "step_at": last_ts, "steps": steps}

    return {}


def _snapshot_live_detail(snap) -> dict:
    """从 AUTO-MAS runtime-snapshot 提取当前脚本、起始时间、按队列真实顺序的分段与实时日志正文。"""
    if not isinstance(snap, dict):
        return {}
    from ark_relay.core import engine as _eng  # noqa: PLC0415
    fallback: dict = {}
    for task in snap.get("tasks") or []:
        if not _eng._task_unfinished(task):
            continue
        t_obj = task.get("task") if isinstance(task, dict) else None
        t_info = t_obj.get("info") if isinstance(t_obj, dict) else None
        t_cur = t_obj.get("current") if isinstance(t_obj, dict) else None
        q_name = str((t_info or {}).get("name") or "").strip() if isinstance(t_info, dict) else ""
        log_text = str((t_cur or {}).get("log") or "") if isinstance(t_cur, dict) else ""
        task_created = _parse_live_ts(task.get("createdAt") or (t_info or {}).get("startTime"))
        items = _eng._task_items(task)
        norm_items = [(item, sc) for item in items if (sc := _norm_script_name(item.get("name") or ""))]
        q_total = len(norm_items)
        for idx, (item, sc) in enumerate(norm_items, start=1):
            st = str(item.get("status") or "").strip().lower()
            if st in _LIVE_DONE:
                continue
            ts = _parse_live_ts(item.get("startTime") or item.get("startedAt") or task.get("createdAt"))
            q_next = [GAME_ZH.get(nsc, nsc) for _, nsc in norm_items[idx:]]
            raw_segments: list[dict] = []
            for j, (it_j, sc_j) in enumerate(norm_items, start=1):
                st_j = str(it_j.get("status") or "").strip().lower()
                seg_st = "done" if st_j in _LIVE_DONE else ("running" if j == idx else "pending")
                s_ts = _parse_live_ts(it_j.get("startTime") or it_j.get("startedAt"))
                e_ts = _parse_live_ts(it_j.get("endTime") or it_j.get("finishedAt"))
                dur_raw = it_j.get("duration")
                dur = int(dur_raw) if isinstance(dur_raw, (int, float)) and not isinstance(dur_raw, bool) and dur_raw > 0 else 0
                raw_segments.append({"script": sc_j, "status": seg_st, "started": s_ts, "finished": e_ts, "duration": dur})
            detail = {
                "script": sc, "started": ts, "queue": q_name, "task_created": task_created,
                "q_idx": idx, "q_total": q_total, "q_next": q_next, "log": log_text,
                "raw_segments": raw_segments,
            }
            if st not in _LIVE_WAIT:
                return detail
            if not fallback:
                fallback = detail
    return fallback


def _script_from_snapshot(snap) -> "tuple[str, int]":
    """从 AUTO-MAS runtime-snapshot 里提取当前正在执行的脚本名与可选起始时间戳（秒）。"""
    d = _snapshot_live_detail(snap)
    return str(d.get("script") or ""), int(d.get("started") or 0)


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
    """按近 30 天账本成功记录中位数估算脚本耗时（秒）；自动区分终末地周一/四采集日、鸣潮周常日（周常乐园/周本）与方舟周一剿灭日。"""
    if script == "MaaEnd":
        special_day = now_dt.weekday() in (0, 3)
    elif script == "OK-WW":
        has_garden, has_wb, _ = _okww_weekly_flags()
        special_day = has_garden or has_wb or (now_dt.weekday() == 0)
    elif script == "MAA":
        special_day = now_dt.weekday() == 0
    else:
        special_day = False
    defaults = {
        "MAA": 960 if special_day else 480,
        "MaaEnd": 2400 if special_day else 1200,
        "OK-WW": 2100 if special_day else 900,
    }
    if not state_dir:
        return defaults.get(script, 600)
    key = (str(state_dir), script, special_day)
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
        for back in range(30):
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
                    wd = s_dt.astimezone(SERVER_TZ).weekday()
                    if script == "MaaEnd":
                        if (wd in (0, 3)) == special_day:
                            same_day.append(dur)
                    elif script == "OK-WW":
                        e_steps = " ".join(str(x) for x in (e.get("steps") or []))
                        is_weekly = (wd == 0) or ("周常乐园" in e_steps) or ("战歌重奏" in e_steps)
                        if is_weekly == special_day:
                            same_day.append(dur)
                    elif script == "MAA":
                        if (wd == 0) == special_day:
                            same_day.append(dur)
    except Exception:  # noqa: BLE001 - 账本不可读时退回合理默认值
        pass
    if same_day:
        est = int(round(statistics.median(same_day)))
    elif special_day and script == "OK-WW" and all_durs:
        # 尚无历史周常样本时，在日常中位数上补周常乐园/周本增量，避免 15 分低估
        has_garden, has_wb, _ = _okww_weekly_flags()
        extra = (720 if has_garden else 0) + (300 if has_wb else 0) or 900
        est = int(round(statistics.median(all_durs))) + extra
    else:
        est = int(round(statistics.median(all_durs))) if all_durs else defaults.get(script, 600)
    est = max(120, est)
    with _LIVE_LOCK:
        _EST_CACHE[key] = (now_m, est)
    return est


def _recent_ledger_actual_sec(state_dir, script: str, now_dt: datetime, min_ts: int) -> int:
    """从今日账本查本班已跑完脚本的真实耗时（秒）；查不到返回 0。"""
    if not state_dir:
        return 0
    try:
        from ark_relay.core.ledger import State  # noqa: PLC0415
        entries = State(Path(state_dir)).read_ledger(now_dt.strftime("%Y-%m-%d"))
        floor = min_ts - 120 if min_ts > 0 else int(now_dt.timestamp()) - 10800
        for e in reversed(entries):
            if e.get("script") != script:
                continue
            try:
                s_dt = datetime.fromisoformat(str(e["started"]))
                f_dt = datetime.fromisoformat(str(e["finished"]))
            except (KeyError, ValueError, TypeError):
                continue
            if int(s_dt.timestamp()) >= floor:
                dur = int(round((f_dt - s_dt).total_seconds()))
                if 10 <= dur <= 14400:
                    return dur
    except Exception:  # noqa: BLE001
        return 0
    return 0


def _earliest_log_ts(log_text: str, now_i: int) -> int:
    """从当前脚本实时日志提取最早合法时间戳（用于中继热重启后恢复真实已跑时长，不归零重算）。"""
    best = 0
    for line in str(log_text or "").splitlines()[:2000]:
        ts = 0
        if m := _RE_MAA_TS.match(line):
            ts = _parse_log_ts(m.group(1))
        elif m := _RE_OKWW_LINE.match(line):
            ts = _parse_log_ts(m.group(1))
        if ts and now_i - 10800 <= ts <= now_i:
            if not best or ts < best:
                best = ts
    return best


def live_run_progress(cfg=None, state_dir=None, *, runtime_procs: "list[str] | None" = None,
                      automas_snap=None, now: "datetime | None" = None) -> "dict | None":
    """采集当前正在跑的脚本、按队列真实顺序的多游戏分段（含已跑完真实耗时 actual_sec）与子步骤清单。"""
    now_dt = (now or datetime.now(tz=SERVER_TZ)).astimezone(SERVER_TZ)
    now_i = int(now_dt.timestamp())
    sd = state_dir if state_dir is not None else getattr(cfg, "state_dir", None)
    procs = list(runtime_procs) if runtime_procs is not None else _active_procs_fast()
    snap = automas_snap if automas_snap is not None else _quick_automas_snapshot()
    detail = _snapshot_live_detail(snap)
    script, snap_started = str(detail.get("script") or ""), int(detail.get("started") or 0)
    q_name = str(detail.get("queue") or "")
    if not script:
        script = _script_from_procs(procs)
    with _LIVE_LOCK:
        if not script:
            _ACTIVE_RUN["script"] = ""
            _ACTIVE_RUN["started"] = 0
            _ACTIVE_RUN["queue"] = ""
            _SHIFT_ACTUAL.clear()
            return None
        prev_sc = str(_ACTIVE_RUN.get("script") or "")
        prev_st = int(_ACTIVE_RUN.get("started") or 0)
        prev_q = str(_ACTIVE_RUN.get("queue") or "")
        if q_name and prev_q and q_name != prev_q:
            _SHIFT_ACTUAL.clear()
        if prev_sc != script or prev_st <= 0:
            if prev_sc and prev_sc != script and prev_st > 0 and 10 <= now_i - prev_st <= 14400:
                _SHIFT_ACTUAL[prev_sc] = now_i - prev_st
            if snap_started and now_i - 10800 <= snap_started <= now_i + 60:
                use_start = snap_started
            else:
                raw_log = detail.get("log") or (_read_okww_tail() if script == "OK-WW" else "")
                log_start = _earliest_log_ts(raw_log, now_i)
                use_start = log_start if log_start else now_i
            _ACTIVE_RUN["script"] = script
            _ACTIVE_RUN["started"] = use_start
            _ACTIVE_RUN["queue"] = q_name or prev_q
        started = int(_ACTIVE_RUN["started"])
        shift_actual_copy = dict(_SHIFT_ACTUAL)
    est_sec = _estimate_script_sec(sd, script, now_dt)
    elapsed = max(0, now_i - started)
    step_info = _parse_live_step(script, detail.get("log") or "")
    # 若子步骤清单里仍有未跑完的耗时环节（如采集/周常乐园/周本），确保预计总耗时不低于「已跑 + 剩余底限」
    if step_info.get("steps"):
        rem_floor = 0
        for st_item in step_info["steps"]:
            st_state = st_item.get("status")
            st_title = str(st_item.get("title") or "")
            if st_state == "pending":
                rem_floor += 900 if st_title == "采集" else (600 if st_title == "周常乐园" else (300 if st_title == "周本" else 90))
            elif st_state == "running":
                rem_floor += 300 if st_title in ("采集", "周常乐园") else (180 if st_title == "周本" else 60)
        if rem_floor > 0:
            est_sec = max(est_sec, elapsed + rem_floor)
    pct = min(99, max(0, int(round(elapsed * 100.0 / est_sec))))
    left_sec = max(0, est_sec - elapsed)
    raw_segs = detail.get("raw_segments") or []
    task_created = int(detail.get("task_created") or 0)
    segments: list[dict] = []
    if raw_segs:
        for rs in raw_segs:
            s_sc = str(rs["script"])
            s_st = str(rs["status"])
            s_est = est_sec if s_sc == script else _estimate_script_sec(sd, s_sc, now_dt)
            s_act = 0
            if s_st == "done":
                if rs.get("duration", 0) > 0:
                    s_act = int(rs["duration"])
                elif rs.get("started", 0) > 0 and rs.get("finished", 0) > rs.get("started", 0):
                    s_act = int(rs["finished"] - rs["started"])
                elif shift_actual_copy.get(s_sc, 0) > 0:
                    s_act = int(shift_actual_copy[s_sc])
                else:
                    s_act = _recent_ledger_actual_sec(sd, s_sc, now_dt, task_created) or s_est
                s_el = s_act
            elif s_st == "running":
                s_el = elapsed
            else:
                s_el = 0
            segments.append({
                "script": s_sc,
                "name": GAME_ZH.get(s_sc, s_sc),
                "status": s_st,
                "est_sec": s_est,
                "actual_sec": s_act,
                "elapsed_sec": s_el,
            })
    else:
        segments.append({
            "script": script,
            "name": GAME_ZH.get(script, script),
            "status": "running",
            "est_sec": est_sec,
            "actual_sec": 0,
            "elapsed_sec": elapsed,
        })
    out = {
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
        "segments": segments,
    }
    if detail.get("queue"):
        out["queue"] = detail["queue"]
    if detail.get("q_total"):
        out["q_idx"] = int(detail.get("q_idx") or 0)
        out["q_total"] = int(detail["q_total"])
        if detail.get("q_next"):
            out["q_next"] = list(detail["q_next"])
    if step_info.get("step"):
        out["step"] = step_info["step"]
        if step_info.get("step_idx"):
            out["step_idx"] = int(step_info["step_idx"])
        if step_info.get("step_total"):
            out["step_total"] = int(step_info["step_total"])
        if step_info.get("step_at"):
            out["step_at"] = int(step_info["step_at"])
        if step_info.get("steps"):
            out["steps"] = step_info["steps"]
    return out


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
