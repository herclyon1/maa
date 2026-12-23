"""明日方舟芯片库存第一优先级保底（森空岛实时仓库 + 本机刚刷掉落对齐 + 按需吃理智药精准停刷）。

用户硬规则（2026-12-24 00:19 / 00:22）：
1. 两个芯片组折算一个双芯片；八大职业每种折算双芯片必须 >= 8 个（即 2 * 双芯片 + 芯片组 >= 16），
   普通芯片每种必须 >= 10 个。
2. 只要有任一职业未满足，在该职业对应芯片搜索关卡（PR-A/B/C/D-1/2）当天开放时，
   无视任何主线或限时活动关卡，以第一优先级切去刷对应芯片并按需吃理智药，刷够数量立即停刷并恢复原关卡设置。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import logging
import math
import os
from pathlib import Path
import time
from typing import Any

from ark_relay.core import config, texts
from ark_relay.core.config import SERVER_TZ
from ark_relay.features import ak_activity

log = logging.getLogger("ark.chip_guard")

MIN_CHIP = 10
MIN_EQUIV_DUAL = 8
MIN_EQUIV_PACKS = MIN_EQUIV_DUAL * 2  # 2 * 双芯片 + 芯片组 >= 16
DEPOT_TTL_S = 600.0
RECENT_DROP_WINDOW_S = 5400.0
CHIP_PLAN_FILENAME = "chip_fight_plan.json"
_GAME_DAY_TZ = timezone(timedelta(hours=4))  # 明日方舟国服每日 04:00（北京时间）换日


@dataclass(frozen=True)
class ChipClassSpec:
    """一个职业的三级芯片物品编号与所属芯片搜索系列。"""

    role: str
    series: str
    chip_id: str
    chip_name: str
    pack_id: str
    pack_name: str
    dual_id: str
    dual_name: str


# 物品编号与开放日严格对齐森空岛 cultivate/info 及 MAA StageManager.cs AddPermanentStages：
# 0=周一, 1=周二, 2=周三, 3=周四, 4=周五, 5=周六, 6=周日（按北京 04:00 换日的 UTC+4 游戏日计）
SERIES_OPEN_WEEKDAYS: dict[str, frozenset[int]] = {
    "PR-A": frozenset({0, 3, 4, 6}),  # 固若金汤（重装/医疗）：周一、四、五、日
    "PR-B": frozenset({0, 1, 4, 5}),  # 摧枯拉朽（狙击/术师）：周一、二、五、六
    "PR-C": frozenset({2, 3, 5, 6}),  # 势不可挡（先锋/辅助）：周三、四、六、日
    "PR-D": frozenset({1, 2, 5, 6}),  # 身先士卒（近卫/特种）：周二、三、六、日
}
STAGE_ZH: dict[str, str] = {
    "PR-A-1": "固若金汤·普通芯片关", "PR-A-2": "固若金汤·芯片组关",
    "PR-B-1": "摧枯拉朽·普通芯片关", "PR-B-2": "摧枯拉朽·芯片组关",
    "PR-C-1": "势不可挡·普通芯片关", "PR-C-2": "势不可挡·芯片组关",
    "PR-D-1": "身先士卒·普通芯片关", "PR-D-2": "身先士卒·芯片组关",
}


def _plain_stage_desc(stage: str, med: int) -> str:
    code = str(stage or "1-7").strip()
    label = code if not any(ch.isalpha() for ch in code) else STAGE_ZH.get(code.upper(), "原活动关卡")
    return f"{label}（理智药 {med} 个）"

CHIP_CLASSES: tuple[ChipClassSpec, ...] = (
    ChipClassSpec("先锋", "PR-C", "3211", "先锋芯片", "3212", "先锋芯片组", "3213", "先锋双芯片"),
    ChipClassSpec("近卫", "PR-D", "3221", "近卫芯片", "3222", "近卫芯片组", "3223", "近卫双芯片"),
    ChipClassSpec("重装", "PR-A", "3231", "重装芯片", "3232", "重装芯片组", "3233", "重装双芯片"),
    ChipClassSpec("狙击", "PR-B", "3241", "狙击芯片", "3242", "狙击芯片组", "3243", "狙击双芯片"),
    ChipClassSpec("术师", "PR-B", "3251", "术师芯片", "3252", "术师芯片组", "3253", "术师双芯片"),
    ChipClassSpec("医疗", "PR-A", "3261", "医疗芯片", "3262", "医疗芯片组", "3263", "医疗双芯片"),
    ChipClassSpec("辅助", "PR-C", "3271", "辅助芯片", "3272", "辅助芯片组", "3273", "辅助双芯片"),
    ChipClassSpec("特种", "PR-D", "3281", "特种芯片", "3282", "特种芯片组", "3283", "特种双芯片"),
)

_DROP_NAME_TO_ID: dict[str, str] = {
    name: iid
    for spec in CHIP_CLASSES
    for iid, name in ((spec.chip_id, spec.chip_name), (spec.pack_id, spec.pack_name), (spec.dual_id, spec.dual_name))
}
_ALL_CHIP_IDS: frozenset[str] = frozenset(_DROP_NAME_TO_ID.values())

_depot_mem: dict[str, Any] = {"key": "", "at_m": 0.0, "counts": None}
_warned: dict[str, str] = {}


@dataclass(frozen=True)
class ClassStatus:
    """单个职业当前的芯片库存与缺口。"""

    spec: ChipClassSpec
    chip: int
    pack: int
    dual: int
    need_chip: int
    need_pack: int

    @property
    def equiv_dual_text(self) -> str:
        whole, half = divmod(2 * self.dual + self.pack, 2)
        return f"{whole}.5" if half else str(whole)


def _as_bj(dt: datetime | None) -> datetime:
    return datetime.now(tz=SERVER_TZ) if dt is None else (
        dt.replace(tzinfo=SERVER_TZ) if dt.tzinfo is None else dt.astimezone(SERVER_TZ)
    )


def game_weekday(at: datetime) -> int:
    """明日方舟国服游戏日星期（0=周一..6=周日，每日北京 04:00 切换）。"""
    return _as_bj(at).astimezone(_GAME_DAY_TZ).weekday()


def game_day_str(at: datetime) -> str:
    return _as_bj(at).astimezone(_GAME_DAY_TZ).strftime("%Y-%m-%d")


def next_game_reset(at: datetime) -> datetime:
    g = _as_bj(at).astimezone(_GAME_DAY_TZ)
    nxt = g.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
    return nxt.astimezone(SERVER_TZ)


def is_resource_collection_open(automas_dir: Path | None, *, maa_dir: Path | None = None,
                                cache_path: Path | None = None, now: datetime | None = None) -> bool:
    """检查 MAA StageActivityV2.json 中官方「资源收集」全天开放活动是否正处于开启期。"""
    raw = ak_activity._load_activity_json(automas_dir, maa_dir, cache_path)
    official = raw.get("Official") if isinstance(raw, dict) else None
    rc = official.get("resourceCollection") if isinstance(official, dict) else None
    if not isinstance(rc, dict) or not rc.get("IsResourceCollection"):
        return False
    tz_h = rc.get("TimeZone", 8)
    start = ak_activity._parse_maa_time(str(rc.get("UtcStartTime") or ""), tz_h)
    end = ak_activity._parse_maa_time(str(rc.get("UtcExpireTime") or ""), tz_h)
    cur = _as_bj(now)
    return bool(start is not None and end is not None and start <= cur < end)


def is_series_open(series: str, at: datetime, *, all_open: bool = False) -> bool:
    if all_open:
        return series in SERIES_OPEN_WEEKDAYS
    return game_weekday(at) in SERIES_OPEN_WEEKDAYS.get(series, frozenset())


def evaluate_classes(depot: dict[str, int]) -> list[ClassStatus]:
    """计算八大职业的当前普通芯片、折算双芯片与各自缺口。"""
    out: list[ClassStatus] = []
    for spec in CHIP_CLASSES:
        chip = max(0, int(depot.get(spec.chip_id, 0) or 0))
        pack = max(0, int(depot.get(spec.pack_id, 0) or 0))
        dual = max(0, int(depot.get(spec.dual_id, 0) or 0))
        need_chip = max(0, MIN_CHIP - chip)
        need_pack = max(0, MIN_EQUIV_PACKS - (2 * dual + pack))
        out.append(ClassStatus(spec=spec, chip=chip, pack=pack, dual=dual,
                               need_chip=need_chip, need_pack=need_pack))
    return out


def deficits_of(depot: dict[str, int]) -> list[ClassStatus]:
    return [st for st in evaluate_classes(depot) if st.need_chip > 0 or st.need_pack > 0]


def _medicine_caps(ap_cost: int, max_need: int, total_need: int) -> tuple[int, int]:
    """计算按需理智药上限：(AUTO-MAS 保底药数, 指定掉落精确停刷模式药数上限)。

    芯片搜索双职业 50%/50% 掉落：刷齐单侧 `max_need` 期望消耗 `2 * max_need * ap_cost` 理智；
    扣除开班自然理智（按 120 计），每瓶理智药按 80 理智保守折算。
    在启用 MAA 指定掉落数量停刷（EnableTargetDrop=True, Series=1）时，一刷够立即停手不再吃药，
    因此 hook_med 给足高分位余量以防脸黑断在半路，同时严禁给 999 无上限。
    """
    expected_ap = max(2 * max_need, total_need) * ap_cost
    automas_med = max(1, math.ceil(max(0, expected_ap - 120) / 80))
    hook_med = min(30, max(automas_med + 4, math.ceil((expected_ap * 1.8) / 60)))
    return automas_med, hook_med


def plan_for_moment(depot: dict[str, int], at: datetime, *, all_open: bool = False) -> list[dict[str, Any]]:
    """生成 `at` 所属游戏日当天已开放且未达标的芯片关卡刷取计划（按缺口理智量降序）。"""
    by_series: dict[str, list[ClassStatus]] = {}
    for st in evaluate_classes(depot):
        by_series.setdefault(st.spec.series, []).append(st)

    tasks: list[dict[str, Any]] = []
    for series in ("PR-A", "PR-B", "PR-C", "PR-D"):
        if not is_series_open(series, at, all_open=all_open):
            continue
        pair = by_series.get(series, ())
        # 1. 普通芯片（PR-X-1，18 理智）
        c_short = [(st.need_chip, st) for st in pair if st.need_chip > 0]
        if c_short:
            c_short.sort(key=lambda x: (-x[0], x[1].spec.chip_id))
            top_need, top_st = c_short[0]
            tot_need = sum(n for n, _ in c_short)
            mas_med, hook_med = _medicine_caps(18, top_need, tot_need)
            tasks.append({
                "stage": f"{series}-1",
                "series_code": series,
                "ap_cost": 18,
                "drop_id": top_st.spec.chip_id,
                "drop_name": top_st.spec.chip_name,
                "drop_count": top_need,
                "auto_mas_medicine": mas_med,
                "medicine": hook_med,
                "series": 1,
                "expected_ap": max(2 * top_need, tot_need) * 18,
                "reasons": [
                    f"{st.spec.role}普通芯片现 {st.chip} 个（缺 {st.need_chip} 个）"
                    for _, st in c_short
                ],
            })
        # 2. 芯片组 / 折算双芯片（PR-X-2，36 理智）
        p_short = [(st.need_pack, st) for st in pair if st.need_pack > 0]
        if p_short:
            p_short.sort(key=lambda x: (-x[0], x[1].spec.pack_id))
            top_need, top_st = p_short[0]
            tot_need = sum(n for n, _ in p_short)
            mas_med, hook_med = _medicine_caps(36, top_need, tot_need)
            tasks.append({
                "stage": f"{series}-2",
                "series_code": series,
                "ap_cost": 36,
                "drop_id": top_st.spec.pack_id,
                "drop_name": top_st.spec.pack_name,
                "drop_count": top_need,
                "auto_mas_medicine": mas_med,
                "medicine": hook_med,
                "series": 1,
                "expected_ap": max(2 * top_need, tot_need) * 36,
                "reasons": [
                    f"{st.spec.role}折算双芯片现 {st.equiv_dual_text} 个（双芯片 {st.dual} 个、芯片组 {st.pack} 个，缺 {st.need_pack} 个芯片组）"
                    for _, st in p_short
                ],
            })

    # 按该系列总缺口期望理智降序排列；同系列内先刷 -1（18 理智快补）再刷 -2
    series_weight: dict[str, int] = {}
    for t in tasks:
        series_weight[t["series_code"]] = series_weight.get(t["series_code"], 0) + int(t["expected_ap"])
    tasks.sort(key=lambda t: (-series_weight[t["series_code"]], t["series_code"], t["ap_cost"]))
    return tasks


def _load_state(state_dir: Path | None) -> dict[str, Any]:
    if not state_dir:
        return {}
    from ark_relay.core.statestore import StateStore  # noqa: PLC0415
    raw = StateStore(Path(state_dir)).get("updates", "chip_guard")
    return dict(raw) if isinstance(raw, dict) else {}


def _save_state(state_dir: Path | None, data: dict[str, Any]) -> None:
    if not state_dir:
        return
    from ark_relay.core.statestore import StateStore  # noqa: PLC0415
    StateStore(Path(state_dir)).set("updates", "chip_guard", data)


def reconcile_depot(sk_counts: dict[str, int], saved: dict[str, Any], now_ts: float) -> dict[str, int]:
    """合并森空岛仓库数与最近 90 分钟本机 MAA 刚刷出的芯片掉落（消除森空岛约 30 分钟延迟导致的重复刷）。

    若森空岛某项库存已低于本机开刷前基线（说明玩家刚在游戏里消耗芯片精二/精一了干员），
    立即以森空岛最新低库存为准，绝不拿旧基线掩盖新缺口。
    """
    out = {iid: max(0, int(sk_counts.get(iid, 0) or 0)) for iid in _ALL_CHIP_IDS}
    runs = saved.get("recent_runs")
    if not isinstance(runs, list) or not runs:
        return out
    fresh_runs = [
        r for r in runs
        if isinstance(r, dict) and isinstance(r.get("drops"), dict)
        and 0.0 <= (now_ts - float(r.get("at") or 0.0)) <= RECENT_DROP_WINDOW_S
    ]
    if not fresh_runs:
        return out
    for iid in _ALL_CHIP_IDS:
        added = 0
        base_val: int | None = None
        for r in fresh_runs:
            d = int((r["drops"] or {}).get(iid, 0) or 0)
            if d <= 0:
                continue
            pre = r.get("pre_depot")
            if isinstance(pre, dict) and iid in pre and base_val is None:
                base_val = int(pre[iid] or 0)
            added += d
        if added > 0 and base_val is not None and out[iid] >= base_val:
            out[iid] = max(out[iid], base_val + added)
    return out


def _parse_cultivate_items(payload: Any) -> dict[str, int] | None:
    data = payload.get("data") if isinstance(payload, dict) and "data" in payload else payload
    items = data.get("items") if isinstance(data, dict) else None
    if items is None:
        return None
    out = {iid: 0 for iid in _ALL_CHIP_IDS}
    if isinstance(items, list):
        for it in items:
            if isinstance(it, dict) and (iid := str(it.get("id") or "")) in _ALL_CHIP_IDS:
                out[iid] = max(0, int(it.get("count") or 0))
        return out
    if isinstance(items, dict):
        for k, v in items.items():
            iid = str(k)
            if iid in _ALL_CHIP_IDS:
                val = v.get("count", 0) if isinstance(v, dict) else v
                out[iid] = max(0, int(val or 0))
        return out
    return None


def fetch_depot(cfg, *, state_dir: Path | None = None, sk_get=None,
                force: bool = False, now_ts: float | None = None) -> dict[str, int] | None:
    """读取森空岛明日方舟芯片库存，并与本机近期已落地掉落对齐。"""
    sd = Path(state_dir) if state_dir is not None else (
        Path(cfg.state_dir) if getattr(cfg, "state_dir", None) else None
    )
    now_w = time.time() if now_ts is None else float(now_ts)
    now_m = time.monotonic()
    mem_key = str(sd or "")
    saved = _load_state(sd)

    raw_counts: dict[str, int] | None = None
    if sk_get is not None:
        raw_counts = _parse_cultivate_items(sk_get())
    elif not force and _depot_mem["key"] == mem_key and _depot_mem["counts"] is not None and (now_m - _depot_mem["at_m"]) < DEPOT_TTL_S:
        raw_counts = dict(_depot_mem["counts"])
    else:
        tok = str(getattr(cfg, "skland_token", "") or "").strip()
        if not tok:
            return None
        try:
            from ark_relay.core import skland  # noqa: PLC0415
            from ark_relay.features import resources  # noqa: PLC0415
            sess = resources.skland_session(cfg, state_dir=sd)
            if not isinstance(sess, dict) or not sess.get("cred"):
                raise RuntimeError(str((sess or {}).get("错误") or "森空岛会话未就绪"))
            cred = skland.Cred(
                cred=str(sess["cred"]),
                token=str(sess.get("token") or ""),
                dId=str(sess.get("dId") or ""),
            )
            uid = str(sess.get("uid") or "") or skland.arknights_uid(cred)
            resp = skland.get(cred, f"/api/v1/game/cultivate/player?uid={uid}")
            if isinstance(resp, dict) and resp.get("code") not in (0, None):
                raise RuntimeError(f"code={resp.get('code')} {resp.get('message') or ''}".strip())
            raw_counts = _parse_cultivate_items(resp)
            if raw_counts is None:
                raise RuntimeError("森空岛养成仓库返回缺少 items")
            _depot_mem.update(key=mem_key, at_m=now_m, counts=dict(raw_counts))
            _warned.pop(mem_key, None)
            saved["last_depot"] = dict(raw_counts)
            saved["last_depot_at"] = round(now_w, 3)
            _save_state(sd, saved)
        except Exception as exc:  # noqa: BLE001
            why = f"{type(exc).__name__}: {exc}"[:160]
            if _warned.get(mem_key) != why:
                _warned[mem_key] = why
                log.info("读取森空岛芯片仓库暂未成功（%s），先按最近一次记录判", why)
            prev = saved.get("last_depot")
            if isinstance(prev, dict):
                raw_counts = {iid: max(0, int(prev.get(iid, 0) or 0)) for iid in _ALL_CHIP_IDS}

    if raw_counts is None:
        return None
    return reconcile_depot(raw_counts, saved, now_w)


def on_record(eng, rec) -> bool:
    """MAA 运行结束记账时，提取本趟刷出的芯片数量写入状态库并刷新仓库节流，防森空岛延迟导致重复刷。"""
    if getattr(rec, "script", "") != "MAA":
        return False
    sd = getattr(getattr(eng, "cfg", None), "state_dir", None)
    if not sd:
        return False
    drops_raw = getattr(rec, "drops", None) or (getattr(rec, "raw", None) or {}).get("drop_statistics") or {}
    chip_drops: dict[str, int] = {}
    if isinstance(drops_raw, dict):
        for name, qty in drops_raw.items():
            if (iid := _DROP_NAME_TO_ID.get(str(name).strip())) and int(qty or 0) > 0:
                chip_drops[iid] = chip_drops.get(iid, 0) + int(qty)
    # 即使本趟 0 芯片掉落，也清一次内存 TTL 以便下一跳读最新仓库
    if _depot_mem.get("key") == str(sd):
        _depot_mem["at_m"] = 0.0
    if not chip_drops:
        return False
    now_w = time.time()
    saved = _load_state(Path(sd))
    runs = [
        r for r in (saved.get("recent_runs") or [])
        if isinstance(r, dict) and r.get("run_id") != rec.run_id
        and 0.0 <= (now_w - float(r.get("at") or 0.0)) <= RECENT_DROP_WINDOW_S
    ]
    pre = saved.get("last_depot") if isinstance(saved.get("last_depot"), dict) else {}
    runs.append({
        "run_id": str(rec.run_id),
        "at": round(now_w, 3),
        "pre_depot": {k: int(v or 0) for k, v in pre.items() if k in _ALL_CHIP_IDS},
        "drops": chip_drops,
    })
    saved["recent_runs"] = runs[-12:]
    _save_state(Path(sd), saved)
    summary = "、".join(
        f"{next( nm for nm, k in _DROP_NAME_TO_ID.items() if k == iid )}+{cnt}"
        for iid, cnt in sorted(chip_drops.items())
    )
    log.info("明日方舟芯片掉落已记入本机实时账（%s）：%s", rec.run_id, summary)
    return True


def _plan_file_paths(state_dir: Path | None) -> list[Path]:
    paths: list[Path] = []
    if state_dir:
        paths.append(Path(state_dir) / CHIP_PLAN_FILENAME)
    if os.name == "nt" and (pd := os.environ.get("ProgramData")):
        std_dir = Path(pd) / "ark-relay" / "state"
        cand = std_dir / CHIP_PLAN_FILENAME
        if std_dir.is_dir() and all(os.path.normcase(str(p.resolve())) != os.path.normcase(str(cand.resolve())) for p in paths):
            paths.append(cand)
    return paths


def _write_fight_plan_file(state_dir: Path | None, payload: dict[str, Any]) -> None:
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    for p in _plan_file_paths(state_dir):
        p.parent.mkdir(parents=True, exist_ok=True)
        config.atomic_write_text(p, text)


def _remove_fight_plan_file(state_dir: Path | None) -> None:
    for p in _plan_file_paths(state_dir):
        try:
            p.unlink(missing_ok=True)
        except OSError:
            log.debug("清理过期的芯片作战计划文件失败：%s", p, exc_info=True)


def _eval_moment(automas_dir: Path | None, cur: datetime) -> datetime:
    """若 90 分钟内就有下一趟包含明日方舟的排班（例如 03:50 预检 04:05 班次），按开班时刻判开放星期。"""
    if not automas_dir:
        return cur
    try:
        from ark_relay.core import plan  # noqa: PLC0415
        best: datetime | None = None
        for q in plan.schedule(automas_dir):
            if "MAA" not in (q.get("kinds") or ()) and not any(
                str(s).upper() == "MAA" for s in (q.get("scripts") or ())
            ):
                continue
            for hhmm in q.get("times") or ():
                hh, mm = (int(x) for x in str(hhmm).split(":"))
                due = cur.replace(hour=hh, minute=mm, second=0, microsecond=0)
                if due < cur - timedelta(minutes=1):
                    due += timedelta(days=1)
                if timedelta(0) <= (due - cur) <= timedelta(minutes=90) and plan.runs_at(q, hhmm, due):
                    if best is None or due < best:
                        best = due
        return best or cur
    except Exception:  # noqa: BLE001
        return cur


def _extract_user_base(user_node: dict[str, Any]) -> dict[str, Any]:
    from ark_relay.core import mastercfg  # noqa: PLC0415
    info = mastercfg.info_view(user_node)
    task = user_node.get("Task") if isinstance(user_node.get("Task"), dict) else {}
    return {
        "Stage": str(info.get("Stage") or "1-7").strip() or "1-7",
        "Stage_1": str(info.get("Stage_1") or "-").strip() or "-",
        "Stage_2": str(info.get("Stage_2") or "-").strip() or "-",
        "Stage_3": str(info.get("Stage_3") or "-").strip() or "-",
        "MedicineNumb": int(info.get("MedicineNumb") or 0),
        "SeriesNumb": str(info.get("SeriesNumb") or "0").strip() or "0",
        "IfActivityFirst": bool(task.get("IfActivityFirst", False)),
    }


def _sanitize_restore_base(base: dict[str, Any], root_dir: Path, *, maa_dir: Path | None,
                           state_dir: Path | None, cur: datetime,
                           cache_path: Path | None) -> dict[str, Any]:
    """恢复原关卡前检查该关卡是否属于刚结束的活动，若已过期则直接退回保底 1-7 + 理智药 0。"""
    out = dict(base)
    st = str(out.get("Stage") or "1-7").strip().upper()
    if st.startswith("PR-") or ak_activity.expired_stage_info(
        st, root_dir, maa_dir=maa_dir, state_dir=state_dir, now=cur, cache_path=cache_path
    ):
        out["Stage"] = "1-7"
        out["MedicineNumb"] = 0
        out["Stage_1"] = out["Stage_2"] = out["Stage_3"] = "-"
    else:
        for alt in ("Stage_1", "Stage_2", "Stage_3"):
            val = str(out.get(alt) or "-").strip().upper()
            if val != "-" and (val.startswith("PR-") or ak_activity.expired_stage_info(
                val, root_dir, maa_dir=maa_dir, state_dir=state_dir, now=cur, cache_path=cache_path
            )):
                out[alt] = "-"
    return out


def _base_stage_plan_for_hook(base: dict[str, Any]) -> dict[str, Any]:
    stages = [
        s for k in ("Stage", "Stage_1", "Stage_2", "Stage_3")
        if (s := str(base.get(k) or "").strip()) and s != "-"
    ] or ["1-7"]
    med = max(0, int(base.get("MedicineNumb") or 0))
    try:
        series = int(str(base.get("SeriesNumb") or "0"))
    except ValueError:
        series = 0
    return {
        "stage_plan": stages,
        "use_optional": len(stages) > 1,
        "use_medicine": med > 0,
        "medicine": med,
        "series": series,
    }


def enforce(cfg, notifier=None, *, now: datetime | None = None,
            mas_get=None, apply_cmd=None, sk_get=None,
            cache_path: Path | None = None) -> tuple[bool, str]:
    """检查森空岛八大职业芯片库存：有当日开放的芯片缺口即第一优先级接管刷取，刷齐或非开放日自动恢复原设置。"""
    automas_dir = getattr(cfg, "automas_dir", None)
    sd = Path(cfg.state_dir) if getattr(cfg, "state_dir", None) else None
    if not automas_dir:
        return False, ""
    from ark_relay.core import mastercfg  # noqa: PLC0415
    from ark_relay.features import commands, hardlock, stagegate  # noqa: PLC0415
    if sd and hardlock.active(sd):
        return False, ""

    cur = _as_bj(now)
    root_dir = Path(automas_dir)
    maa_dir = getattr(cfg, "maa_dir", None)
    raw_users, _err_t, _err_m = stagegate._resolve_maa_users(root_dir / "config", mas_get=mas_get)
    if not raw_users:
        return False, ""
    active_users = [
        u for u in raw_users
        if isinstance(u, dict)
        and mastercfg.info_view(u).get("Status", True) is not False
        and mastercfg.info_view(u).get("RemainedDay", -1) != 0
        and mastercfg.info_view(u).get("StageMode", "Fixed") == "Fixed"
    ]
    if not active_users:
        return False, ""

    user0 = active_users[0]
    cur_cfg = _extract_user_base(user0)
    saved = _load_state(sd)
    active_ov = saved.get("active_override") if isinstance(saved.get("active_override"), dict) else None
    saved_base = saved.get("saved_base") if isinstance(saved.get("saved_base"), dict) else None

    # 若接管期间外部（如用户或 order.sh）把关卡改成了非当前接管芯片关，将其记为新的原设置以便刷完芯片后恢复到它
    if active_ov and saved_base:
        owned_stage = str(active_ov.get("stage") or "").strip().upper()
        live_stage = str(cur_cfg["Stage"]).strip().upper()
        if live_stage and live_stage != owned_stage and not live_stage.startswith("PR-"):
            saved_base = dict(cur_cfg)
            saved["saved_base"] = saved_base
            _save_state(sd, saved)

    depot = fetch_depot(cfg, state_dir=sd, sk_get=sk_get, now_ts=cur.timestamp())
    if depot is None:
        return False, ""

    eval_at = _eval_moment(root_dir, cur)
    all_open = is_resource_collection_open(root_dir, maa_dir=maa_dir, cache_path=cache_path, now=eval_at)
    tasks = plan_for_moment(depot, eval_at, all_open=all_open)
    exec_cmd = apply_cmd or (lambda c: commands.apply_for_cfg(cfg, c))

    if tasks:
        if saved_base is None:
            saved_base = dict(cur_cfg) if not str(cur_cfg["Stage"]).upper().startswith("PR-") else {
                "Stage": "1-7", "Stage_1": "-", "Stage_2": "-", "Stage_3": "-",
                "MedicineNumb": 0, "SeriesNumb": "0", "IfActivityFirst": False,
            }
        clean_base = _sanitize_restore_base(
            saved_base, root_dir, maa_dir=maa_dir, state_dir=sd, cur=cur, cache_path=cache_path
        )
        primary = tasks[0]
        plan_doc = {
            "game_day": game_day_str(eval_at),
            "expires_at": round(next_game_reset(eval_at).timestamp(), 3),
            "tasks": [
                {
                    "stage": t["stage"],
                    "drop_id": t["drop_id"],
                    "drop_name": t["drop_name"],
                    "drop_count": t["drop_count"],
                    "medicine": t["medicine"],
                    "series": t["series"],
                }
                for t in tasks
            ],
            "base": _base_stage_plan_for_hook(clean_base),
        }
        try:
            _write_fight_plan_file(sd, plan_doc)
        except OSError as exc:
            log.warning("写入明日方舟芯片优先作战计划失败：%s", exc)

        want_stage = str(primary["stage"])
        want_med = int(primary["auto_mas_medicine"])
        cmds: list[tuple[dict[str, Any], str]] = []
        if str(cur_cfg["Stage"]).upper() != want_stage:
            cmds.append(({"action": "set_stage", "value": want_stage, "keep_medicine": True, "confirmed": True},
                         f"切主关卡到 {want_stage}"))
        for alt in ("Stage_1", "Stage_2", "Stage_3"):
            if str(cur_cfg[alt]).strip() != "-":
                cmds.append(({"action": "set_config", "script": "MAA", "path": f"Stage.{alt}", "value": "-", "confirmed": True},
                             f"清空备选关卡 {alt[-1]}"))
        if int(cur_cfg["MedicineNumb"]) != want_med:
            cmds.append(({"action": "set_medicine", "value": want_med, "confirmed": True},
                         f"设理智药上限为 {want_med} 个"))
        if str(cur_cfg["SeriesNumb"]) != "1":
            cmds.append(({"action": "set_config", "script": "MAA", "path": "Stage.SeriesNumb", "value": "1", "confirmed": True},
                         "设连战次数为 1"))
        if cur_cfg["IfActivityFirst"]:
            cmds.append(({"action": "set_config", "script": "MAA", "path": "Task.IfActivityFirst", "value": False, "confirmed": True},
                         "关闭活动关优先"))

        errs: list[str] = []
        for cmd, label in cmds:
            ok, msg = exec_cmd(cmd)
            if not ok:
                errs.append(f"{label}失败（{msg}）")
        if errs:
            why = "；".join(errs)
            log.warning("明日方舟芯片不足切换优先关卡没全改好：%s", why)
            return False, why

        sig = "|".join(f"{t['stage']}:{t['drop_id']}x{t['drop_count']}" for t in tasks)
        prev_sig = str((active_ov or {}).get("sig") or "")
        saved["saved_base"] = clean_base
        saved["active_override"] = {
            "stage": want_stage,
            "medicine": want_med,
            "sig": sig,
            "game_day": plan_doc["game_day"],
            "at": cur.isoformat(timespec="seconds"),
        }
        _save_state(sd, saved)

        if sig != prev_sig:
            lines = [
                f"· {STAGE_ZH.get(t['stage'], '芯片搜索关')}：{'；'.join(t['reasons'])} → 刷够 {t['drop_count']} 个{t['drop_name']}即停"
                for t in tasks
            ]
            base_desc = f"{clean_base['Stage']}（理智药 {clean_base['MedicineNumb']} 个）"
            plain_base = _plain_stage_desc(clean_base["Stage"], int(clean_base["MedicineNumb"]))
            detail = "；".join(f"{t['stage']}（{t['drop_name']}×{t['drop_count']}）" for t in tasks)
            log.info("明日方舟芯片保底接管：%s，刷完恢复 %s", detail, base_desc)
            if notifier is not None:
                body = (
                    "森空岛仓库有芯片未满保底线（普通芯片每种至少 10 个、折算双芯片每种至少 8 个），今日对应关卡已开放：\n"
                    + "\n".join(lines)
                    + f"\n已按第一优先级切去刷芯片并按需吃理智药，刷够数量立即恢复原设置：{plain_base}。"
                )
                notifier.send(texts.AK_CHIP_PRIORITY_SWITCH, body, alert=False)
            return True, detail
        return False, ""

    # 今日无已开放的芯片缺口：清理计划文件，若之前处于芯片接管态则恢复原关卡设置
    _remove_fight_plan_file(sd)
    if not active_ov and not saved_base:
        return False, ""

    restore = _sanitize_restore_base(
        saved_base or {"Stage": "1-7", "Stage_1": "-", "Stage_2": "-", "Stage_3": "-",
                       "MedicineNumb": 0, "SeriesNumb": "0", "IfActivityFirst": False},
        root_dir, maa_dir=maa_dir, state_dir=sd, cur=cur, cache_path=cache_path,
    )
    cmds_r: list[tuple[dict[str, Any], str]] = []
    if str(cur_cfg["Stage"]).upper() != str(restore["Stage"]).upper():
        cmds_r.append(({"action": "set_stage", "value": restore["Stage"], "keep_medicine": True, "confirmed": True},
                       f"恢复主关卡到 {restore['Stage']}"))
    for alt in ("Stage_1", "Stage_2", "Stage_3"):
        want_alt = str(restore.get(alt) or "-")
        if str(cur_cfg[alt]).strip() != want_alt:
            cmds_r.append(({"action": "set_config", "script": "MAA", "path": f"Stage.{alt}", "value": want_alt, "confirmed": True},
                           f"恢复备选关卡 {alt[-1]}"))
    if int(cur_cfg["MedicineNumb"]) != int(restore["MedicineNumb"]):
        cmds_r.append(({"action": "set_medicine", "value": int(restore["MedicineNumb"]), "confirmed": True},
                       f"恢复理智药上限为 {restore['MedicineNumb']} 个"))
    want_ser = str(restore.get("SeriesNumb") or "0")
    if str(cur_cfg["SeriesNumb"]) != want_ser:
        cmds_r.append(({"action": "set_config", "script": "MAA", "path": "Stage.SeriesNumb", "value": want_ser, "confirmed": True},
                       f"恢复连战次数为 {want_ser}"))
    want_af = bool(restore.get("IfActivityFirst", False))
    if bool(cur_cfg["IfActivityFirst"]) != want_af:
        cmds_r.append(({"action": "set_config", "script": "MAA", "path": "Task.IfActivityFirst", "value": want_af, "confirmed": True},
                       "恢复活动关优先开关"))

    errs_r: list[str] = []
    for cmd, label in cmds_r:
        ok, msg = exec_cmd(cmd)
        if not ok:
            errs_r.append(f"{label}失败（{msg}）")
    if errs_r:
        why = "；".join(errs_r)
        log.warning("明日方舟芯片刷完恢复原关卡设置没全改好：%s", why)
        return False, why

    saved.pop("active_override", None)
    saved.pop("saved_base", None)
    _save_state(sd, saved)
    rem = deficits_of(depot)
    base_desc = f"{restore['Stage']}（理智药 {restore['MedicineNumb']} 个）"
    plain_base = _plain_stage_desc(restore["Stage"], int(restore["MedicineNumb"]))
    log.info("明日方舟今日开放芯片已达标，已恢复原设置：%s", base_desc)
    if notifier is not None:
        tail = (
            "八大职业普通芯片与折算双芯片均已全部达标。"
            if not rem else
            "其余未满芯片所属关卡今日未开放，到开放日会自动继续补刷。"
        )
        notifier.send(
            texts.AK_CHIP_PRIORITY_RESTORE,
            f"今日开放的芯片关卡已刷够保底数量，已把明日方舟恢复为原设置：{plain_base}。\n{tail}",
            alert=False,
        )
    return True, base_desc
