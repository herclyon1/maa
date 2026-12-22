"""The sanity-booster step check, and the names of the old switch-off records.

spmed_check reports when the sanity-booster step in MaaEnd's nodes.json has a
shape this module does not recognise; it changes nothing.

Re-exported from gameupdate, so callers write gameupdate.xxx.
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from ark_relay.core import texts
from ark_relay.core.config import SERVER_TZ, atomic_write_text
from ark_relay.core.desktop import Desktop, acquire_desktop_lock, kill
from ark_relay.core.ledger import manual_stop
from ark_relay.features.needtable import open_domestic_url
from ark_relay.features.preupdate import _note

log = logging.getLogger("ark.gameupdate")


# The sanity-booster (应急理智加强剂) step in MaaEnd's resource/pipeline/nodes.json
# is only inspected here; no task is switched off because of it.
# SPMED_NODE is the confirm node's name before v2.32. Its recognition.param.all_of
# lists nodes; an inline recognition must sit inside its own "recognition" block
# (the shape after upstream PR #5453, "fixed"); an inline element with type/param
# directly on it is not understood by the framework ("broken").
# Fixtures: tests/fixtures/maaend-v2.30.0-beta.4-spmed (node absent),
# tests/fixtures/maaend-v2.32-spmed (SPMED_NODE_V232),
# tests/fixtures/maaend-v2.33.0-rc.1-spmed (SPMED_NODE_V232, "ocr").
SPMED_NODE = "AutoUseSpMedicationQuickUse"
SPMED_NODE_V232 = "__AutoUseSpMedicationUseEmergencySpBooster"
SPMED_NODES = (SPMED_NODE, SPMED_NODE_V232)


def spmed_shape(maaend_dir) -> str:
    """How the booster's confirm node reads in this MaaEnd install:
    "fixed" (the shape upstream PR #5453 produced), "ocr" (v2.33.0-rc.1 on: the
    v2.32 node clicks the text its own OCR finds in a fixed region; see
    _spmed_confirm), "broken" (inline element without its own recognition block),
    "unknown" (the node is there in a shape this file does not know), "missing"
    (no node of that name: renamed or removed upstream), "unreadable" (nodes.json
    cannot be read), "" (no MaaEnd directory configured)."""
    if not maaend_dir:
        return ""
    f = Path(maaend_dir) / "resource" / "pipeline" / "nodes.json"
    try:
        doc = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return "unreadable"
    if not isinstance(doc, dict):
        return "unreadable"
    # 同时保留新旧入口时，两者都须可确认，旧节点不能遮住坏掉的新节点。
    shape = "missing"
    for name in SPMED_NODES:
        if name in doc:
            shape = _spmed_confirm(name, doc)
            if shape not in ("ocr", "fixed"):
                break
    return shape


SPMED_OCR_ROI = [860, 465, 300, 90]
SPMED_OCR_ROIS = (SPMED_OCR_ROI, [860, 465, 390, 120])
SPMED_OCR_WORDS = frozenset({"确认", "確定", "(?i)Confirm", "확인"})


def _valid_spmed_ocr_param(expected, roi) -> bool:
    return (isinstance(expected, list) and all(isinstance(x, str) for x in expected)
            and "确认" in expected and set(expected) <= SPMED_OCR_WORDS
            and type(roi) is list and len(roi) == 4
            and all(type(x) is int for x in roi) and roi in SPMED_OCR_ROIS)


def _spmed_confirm(name: str, doc: dict) -> str:
    """只展开唯一的命中框。平铺与嵌套写法同验，缺引用、环、多义或改向都报未知。"""
    node, seen = doc[name], {name}
    legacy_filter = False
    for depth in range(32):
        if not isinstance(node, dict) or node.get("enabled", True) is not True or node.get("inverse", False) is not False:
            return "unknown"
        reco = node.get("recognition")
        keys = node.keys() - {"desc", "enabled", "inverse", "recognition"}
        if not depth:
            keys -= {"action", "anchor", "focus", "next", "pre_delay", "post_delay", "pre_wait_freezes", "post_wait_freezes"}
        nested = isinstance(reco, dict)
        if nested:
            if keys or set(reco) != {"type", "param"} or not isinstance(reco["param"], dict):
                return "unknown"
            reco, args = reco["type"], reco["param"]
        else:
            args = {key: node[key] for key in keys}
        children = args.get("all_of")
        if reco == "And" and isinstance(children, list) and any(isinstance(c, dict) and "recognition" not in c for c in children):
            return "broken"
        if not depth and node.get("action") != "Click":
            return "unknown"
        if legacy_filter:
            return ("fixed" if reco == "OCR" and set(args) == {"expected"}
                    and args["expected"] in ("确认", ["确认"], "使用", ["使用"]) else "unknown")
        if reco == "OCR":
            if name == SPMED_NODE_V232 and set(args) == {"roi", "expected"} and _valid_spmed_ocr_param(args["expected"], args["roi"]):
                return "ocr"
            return "unknown"
        index = args.get("box_index", 0)
        if (reco != "And" or type(index) is not int or index != 0 or args.keys() - {"all_of", "box_index"}
                or not isinstance(children, list) or not children):
            return "unknown"
        # 旧版黄色按钮来自独立资源，实机 2.30/2.32 的 nodes.json 不含该定义。
        if not depth and nested and children[0] == "YellowConfirmButtonType2" and "YellowConfirmButtonType2" not in doc:
            if len(children) == 1:
                return "fixed"
            if name == SPMED_NODE and len(children) == 2 and isinstance(children[1], dict):
                node, legacy_filter = children[1], True
                continue
        if len(children) != 1:
            return "unknown"
        node = children[0]
        if isinstance(node, str):
            if not node or node in seen:
                return "unknown"
            seen.add(node)
            node = doc.get(node)
    return "unknown"


def spmed_check(cfg) -> str:
    """The booster step's shape when it calls for the boot alarm (texts.SPMED_UNRECOGNISED,
    body texts.spmed_unrecognised_body), '' when it is a known-good shape ("fixed" or
    "ocr") or there is no MaaEnd directory.

    Called at every boot; the task itself is never changed here."""
    shape = spmed_shape(getattr(cfg, "maaend_dir", None))
    if not shape:
        return ""
    if shape == "fixed":
        log.info("开机：应急理智加强剂那段是认得的修好写法")
        return ""
    if shape == "ocr":
        log.info("开机：应急理智加强剂那段是认得的写法（v2.33 起按文字认确认按钮）")
        return ""
    # INFO, not WARNING: the caller sends the alarm, and errwatch forwards every
    # relay WARNING to the group as well.
    log.info("开机：应急理智加强剂那段认不出（%s），报群", shape)
    return shape


_ESSENCE_SCALING_PRE = "AutoEssenceChooseScalingPre"
_ESSENCE_SCALING_1 = "AutoEssenceChooseScaling1"
_ESSENCE_AFTER_SCALING = "AutoEssenceAfterChooseScaling"
_ESSENCE_CONFIRM = "AutoEssenceConfirmObtain"
_NODE_PREFIX_RE = re.compile(r"^(?:\[(?:JumpBack|Anchor)\])+")
# #281: 奖励弹窗点击关闭后的「关闭成功」判定节点，上游误把入口的 And 取反写成 inverse+Or，
# 导致在本身也带奖励箱图标的界面（如基质领奖页）补理智后，关闭按钮虽已消失仍误判弹窗未关，卡死 20 秒。
_REWARDS_CLOSE_PAIRS = (
    ("SceneNoticeRewardsConfirmClick", "SceneNoticeRewardsConfirmClickSuccess"),
    ("SceneNoticeRewardsConfirmWithAnchorClick", "SceneNoticeRewardsConfirmWithAnchorClickSuccess"),
)
_REWARDS_CLOSE_COND = ["InNoticeRewards", "CloseRewardsButton"]


def _has_recognition(node: object) -> bool:
    """节点是否带有非空识别条件（区别于无 recognition 的 DirectHit 节点）。"""
    return isinstance(node, dict) and isinstance(node.get("recognition"), dict) and bool(node["recognition"])


def _patch_essence_scaling_race(doc: dict) -> str:
    """原地展开 AutoEssenceChooseScalingPre.next（#265）；结构不符或已修则返回空串。"""
    pre, after = doc.get(_ESSENCE_SCALING_PRE), doc.get(_ESSENCE_AFTER_SCALING)
    if not isinstance(pre, dict) or not isinstance(after, dict):
        return ""
    if pre.get("next") != [_ESSENCE_SCALING_1, _ESSENCE_AFTER_SCALING]:
        return ""
    if _has_recognition(after):
        return ""
    after_next = after.get("next")
    if (not isinstance(after_next, list) or not after_next
            or not all(isinstance(x, str) and x for x in after_next)
            or _ESSENCE_CONFIRM not in after_next):
        return ""
    # 展开后的每个后续节点都必须带真实识别条件，避免引入新的无条件跳过。
    for item in after_next:
        target = _NODE_PREFIX_RE.sub("", item)
        if not _has_recognition(doc.get(target)):
            return ""
    pre["next"] = [_ESSENCE_SCALING_1, *after_next]
    return "终末地基质选倍数抢跑已修补（去掉选倍数前的无条件跳过，等领奖界面出来再选）"


def _patch_rewards_close_or(doc: dict) -> tuple[list[str], str]:
    """原地修补奖励弹窗关闭成功节点 inverse+Or -> inverse+And（#281）。"""
    fixed: list[str] = []
    for click_name, ok_name in _REWARDS_CLOSE_PAIRS:
        click_node, ok_node = doc.get(click_name), doc.get(ok_name)
        if not isinstance(click_node, dict) or not isinstance(ok_node, dict):
            continue
        crec = click_node.get("recognition")
        if (not isinstance(crec, dict) or crec.get("type") != "And"
                or (crec.get("param") or {}).get("all_of") != _REWARDS_CLOSE_COND):
            continue
        orec = ok_node.get("recognition")
        oparam = orec.get("param") if isinstance(orec, dict) else None
        if (ok_node.get("inverse") is True and isinstance(orec, dict) and orec.get("type") == "Or"
                and isinstance(oparam, dict) and set(oparam.keys()) == {"any_of"}
                and oparam.get("any_of") == _REWARDS_CLOSE_COND):
            orec["type"] = "And"
            orec["param"] = {"all_of": list(_REWARDS_CLOSE_COND)}
            fixed.append(ok_name)
    if not fixed:
        return [], ""
    return fixed, "终末地奖励弹窗关闭判定已修补（改为图标与关闭按钮都还在才算没关，避免在基质领奖页补理智后卡死）"


def heal_essence_scaling_race(maaend_dir) -> tuple[bool, str]:
    """修补 MaaEnd `resource/pipeline/nodes.json` 中已知上游缺陷：
    1) #265 基质选倍数抢跑（AutoEssenceChooseScalingPre 无条件跳过）；
    2) #281 奖励弹窗关闭判定 inverse+Or 误判基质领奖页顶图标导致补理智后卡死 20 秒。
    仅当结构与已知缺陷严格一致时原子写回并回读核对；已修补、上游已修复或结构不符时零改动。
    """
    if not maaend_dir:
        return False, ""
    f = Path(maaend_dir) / "resource" / "pipeline" / "nodes.json"
    try:
        doc = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False, ""
    if not isinstance(doc, dict):
        return False, ""
    notes: list[str] = []
    expected_scaling = None
    if note1 := _patch_essence_scaling_race(doc):
        expected_scaling = list(doc[_ESSENCE_SCALING_PRE]["next"])
        notes.append(note1)
    fixed_rewards, note2 = _patch_rewards_close_or(doc)
    if note2:
        notes.append(note2)
    if not notes:
        return False, ""
    try:
        atomic_write_text(f, json.dumps(doc, ensure_ascii=False, indent=4))
        back = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False, ""
    if expected_scaling is not None and (back.get(_ESSENCE_SCALING_PRE) or {}).get("next") != expected_scaling:
        return False, ""
    for ok_name in fixed_rewards:
        rec = (back.get(ok_name) or {}).get("recognition") or {}
        if rec.get("type") != "And" or (rec.get("param") or {}).get("all_of") != _REWARDS_CLOSE_COND:
            return False, ""
    return True, "；".join(notes)


# Public names of gameupdate_games and gameupdate_maaend are re-exported; the
# private names imported here are used by this module (_store) or by callers.


# ─────────────────────────── scheduling ───────────────────────────

def should_run(state_dir: Path | None, now: datetime, *, boot_id: str) -> bool:
    """True unless the check already ran in this boot (a service restart within
    one boot does not count as a new boot)."""
    if not state_dir:
        return False
    d = _store(state_dir).get("updates", "gameupdate")
    return not isinstance(d, dict) or d.get("boot") != boot_id


def mark_run(state_dir: Path | None, now: datetime, *, boot_id: str) -> None:
    if state_dir:
        _store(state_dir).set("updates", "gameupdate",
                              {"boot": boot_id, "at": now.isoformat()})


# ─────────────────── register which game needs updating ───────────────────
# The boot only registers; run_deferred updates after the queue has finished.

def pending(state_dir: Path) -> dict[str, str]:
    """{game: why}."""
    d = _store(state_dir).get("updates", "gameupdate_pending")
    return {str(k): str(v) for k, v in d.items()} if isinstance(d, dict) else {}


def mark_pending(state_dir: Path, game: str, why: str) -> bool:
    """Register one entry; a game already registered is not registered twice.
    Returns whether this was a new registration."""
    d = pending(state_dir)
    if game in d:
        return False
    d[game] = why
    _store(state_dir).set("updates", "gameupdate_pending", d)
    log.info("游戏更新：已登记 %s 待更新（%s）", game, why)
    return True


def clear_pending(state_dir: Path, game: str) -> None:
    d = pending(state_dir)
    if game in d:
        d.pop(game)
        _store(state_dir).set("updates", "gameupdate_pending", d)
    from ark_relay.features import maintenance  # noqa: PLC0415
    if script := maintenance.SCRIPT_OF.get(game, ""):
        _clear_update_skipped(state_dir, script)


def _update_skipped_today(state_dir: Path, now: datetime) -> set[str]:
    """今天因官方维护跳过或撞维护未跑、仍待开服补跑的脚本集合（跨热更新重启不丢）。"""
    d = _store(state_dir).get("updates", "update_skipped")
    if isinstance(d, dict) and d.get("day") == now.strftime("%Y-%m-%d"):
        return {str(x) for x in (d.get("scripts") or []) if x}
    return set()


def _mark_update_skipped(state_dir: Path, day: str, script: str) -> None:
    if not day or not script:
        return
    d = _store(state_dir).get("updates", "update_skipped")
    scripts = set(d.get("scripts") or []) if isinstance(d, dict) and d.get("day") == day else set()
    if script not in scripts:
        scripts.add(script)
        _store(state_dir).set("updates", "update_skipped", {"day": day, "scripts": sorted(scripts)})


def _clear_update_skipped(state_dir: Path, script: str) -> None:
    if not script:
        return
    d = _store(state_dir).get("updates", "update_skipped")
    if not isinstance(d, dict):
        return
    scripts = [str(x) for x in (d.get("scripts") or []) if x and str(x) != script]
    if len(scripts) != len(d.get("scripts") or []):
        _store(state_dir).set("updates", "update_skipped", {"day": str(d.get("day") or ""), "scripts": scripts})


def _last_today(state_dir: Path, now: datetime, script: str) -> dict | None:
    """Today's last ledger line of this script, manual stops skipped."""
    last = None
    for e in _today(state_dir, now):
        if e.get("script") == script and not manual_stop(e):
            last = e
    return last


def last_run_ok(state_dir: Path, now: datetime, script: str) -> bool | None:
    """Whether this script's last round today succeeded; None when it has not run
    today. A round stopped by the red button (core.ledger.manual_stop) is
    skipped: the one before it decides."""
    last = _last_today(state_dir, now, script)
    return None if last is None else bool(last.get("ok"))


def _today(state_dir: Path, now: datetime) -> list[dict]:
    p = Path(state_dir) / f"ledger-{now:%Y-%m-%d}.jsonl"
    try:
        lines = p.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return []
    except (OSError, ValueError):
        log.debug("游戏更新：读取当日账本 %s 失败", p, exc_info=True)
        log.warning("游戏更新：读取当日账本失败", exc_info=True)
        return []
    # Parsed line by line, so one torn line (power-off mid-append) skips only that
    # line. core.State.read_ledger is the reader that reports torn lines.
    out = []
    bad = 0
    for ln in lines:
        if not ln.strip():
            continue
        try:
            e = json.loads(ln)
        except ValueError:
            bad += 1
            continue
        if isinstance(e, dict):
            out.append(e)
    if bad:
        log.debug("游戏更新：当日账本 %s 有 %d 条损坏行已跳过", p.name, bad)
        log.warning("游戏更新：当日账本有 %d 条损坏行已跳过", bad)
    return out


# The ledger flag per script that says "could not get into the game". The
# collector writes maa_unreachable when MAA's log says the round never got into
# the game and nothing shows work (collector_maa.never_started).
_UNREACHABLE_FLAG = {"MaaEnd": "maaend_unreachable", "OK-WW": "okww_unreachable",
                     "MAA": "maa_unreachable"}


def stopped_today(state_dir: Path, now: datetime, script: str) -> str:
    """The red button's label (「HH:MM 停一切」) when a run of this script was cut
    short by it today, else ''.

    A script the operator stopped with the red button today is not re-run after
    a client update (_rerun_script; the daily report says 「已停，未补」).
    """
    for e in _today(state_dir, now):
        if e.get("script") == script and manual_stop(e):
            return str((e.get("raw") or {}).get("manual_stop"))
    return ""


def needs_rerun(state_dir: Path, now: datetime, script: str) -> bool:
    """Whether the script should be re-run after its client update.

    True when the update skipped it in today's queue, or today's last round failed
    with the "could not get into the game" flag (_UNREACHABLE_FLAG) or during
    maintenance. An ordinary task failure is not re-run: a re-run would fail
    again and take the account from the user for nothing. False when the
    operator stopped it today (stopped_today).

    MAA is re-run only when the whole round never got going, by the make-up's
    rule (makeup.maa_round_work_done): an earlier attempt of the same round may
    have fought and used sanity potions before the last one failed to log in or
    ran into the maintenance, and a second whole run would use them again.
    """
    return rerun_verdict(state_dir, now, script)[0]


def rerun_verdict(state_dir: Path, now: datetime, script: str) -> tuple[bool, str]:
    """(needs_rerun, why not): the second part is the round rule's reason when it
    alone refused an MAA re-run that the last record asked for, '' otherwise.
    _rerun_script sends that reason as a plain GAME_UPDATE note, which routes to
    the info channels (notify.route_of 'info'), not the group: it is not an alarm, and no
    group message promised MAA a re-run."""
    if stopped_today(state_dir, now, script):
        return False, ""
    # A skip the user ordered through a queue command (source "queue") is his
    # choice for the day, not the update's, so it does not ask for a re-run - also
    # when the update holds the same item (both sources on one record).
    cur_skips = skips(state_dir)
    if any(r.get("script") == script and "queue" in _sources(r) for r in cur_skips):
        return False, ""
    if (any(r.get("script") == script and _sources(r) == {"update"} for r in cur_skips)
            or script in _update_skipped_today(state_dir, now)):
        return (False, "") if last_run_ok(state_dir, now, script) is True else (True, "")
    last = _last_today(state_dir, now, script)   # manual stops are skipped
    if last is None or last.get("ok"):
        return False, ""
    raw = last.get("raw") or {}
    if not (raw.get(_UNREACHABLE_FLAG.get(script, "")) or raw.get("maintenance")):
        return False, ""
    if script == "MAA":
        from ark_relay.core.ledger import State  # noqa: PLC0415
        from ark_relay.features import makeup  # noqa: PLC0415
        try:
            why = makeup.maa_round_work_done(State(Path(state_dir)).read_ledger, last,
                                             downtime=bool(raw.get("maintenance")))
        except Exception:
            # Unsure: a second run may use sanity potions again.
            log.warning("游戏更新：没查成明日方舟这一轮有没有打过仗，不补跑", exc_info=True)
            why = "没查成这一轮前面有没有打过仗"
        if why:
            log.info("游戏更新：明日方舟不补跑：%s", why)
            return False, why
    return True, ""


def off(state_dir: Path) -> bool:
    """Master switch: when state.json's updates.gameupdate_off is true, none of this runs."""
    return bool(_store(state_dir).get("updates", "gameupdate_off"))


# ─────────────────────── boot: only the cheap checks ───────────────────────

def boot_check(cfg, *, budget_s: float, now: datetime | None = None,
               hint=None, maint_sources=None,
               skipper=None, launcher_check=None, desk=None, sleep=time.sleep) -> tuple[list[str], list[str]]:
    """开机核对公告和维护时段，时间充足才就地升级鹰角启动器。其他游戏交给 AUTO-MAS。"""
    now = now or datetime.now(tz=SERVER_TZ)
    notes: list[str] = []
    problems: list[str] = []
    # Skips made on an earlier day (or with no day recorded) are undone first; the
    # maintenance step below skips again if today needs it. An update's skip still
    # open is a missed put-back (WARNING); a queue command's is meant to end today.
    day = now.strftime("%Y-%m-%d")
    if done := restore_skips(cfg.state_dir, before_day=day, manual_too=False):
        log.warning("游戏更新：之前为更新在队列里跳过、一直没改回的，开机改回了：%s", "、".join(done))
    if done := restore_skips(cfg.state_dir, before_day=day):
        log.info("游戏更新：前一天按指令在队列里跳过的，开机改回了：%s", "、".join(done))
    if off(cfg.state_dir):
        log.info("游戏更新：总开关关着（state.json 的 updates.gameupdate_off），不检查")
        return notes, problems
    from ark_relay.features import maintenance as efstatus  # noqa: PLC0415
    n0 = now.replace(tzinfo=None) if now.tzinfo else now
    try:
        # strict: without it update_hint returns "" on any error, the same answer
        # as "no update today".
        h = hint(n0) if hint else efstatus.update_hint(n0, strict=True)
    except Exception:  # unknown, not "no update today"
        log.warning("游戏更新：终末地公告读不到，今天有没有版本更新不知道", exc_info=True)
        problems.append("终末地：官方公告读不到，今天有没有版本更新不知道")
        h = None
    # _register_if_due does not register a script that already succeeded today.
    # Every branch logs one line.
    if h:
        _register_if_due(cfg.state_dir, now, "终末地", "MaaEnd", h, "公告")
    elif h is not None:  # None = unreadable, already said above
        log.info("游戏更新：终末地公告——今天没有版本更新")
    # 鹰角启动器自身版本预检（0.15s，无新版不碰桌面；有新版且距开班预算充足时在班前就地完成自更新，避免 MaaEnd 撞更新弹窗）
    ef_game, ef_launcher = endfield_paths(getattr(cfg, "maaend_dir", None))
    if ef_launcher is not None:
        l_needs, l_local, l_remote = (
            launcher_check(ef_launcher) if launcher_check else endfield_launcher_needs_update(ef_launcher)
        )
        if l_needs is True:
            l_why = f"鹰角启动器有新版本（本机 {l_local} → 官方 {l_remote}）"
            if last_run_ok(cfg.state_dir, now, "MaaEnd") is True:
                log.info("游戏更新：终末地启动器——%s，但 MaaEnd 今天已成功过，不处理", l_why)
            elif budget_s >= 180 and ef_game is not None:
                log.info("游戏更新：%s，距开班还有 %.0f 秒，开机就地完成启动器自更新", l_why, budget_s)
                l_desk = desk or Desktop(cfg.state_dir)
                mark = len(problems)
                note = update_endfield(
                    l_desk, ef_game, ef_launcher,
                    budget_s=min(300.0, max(60.0, budget_s - 60.0)),
                    problems=problems, sleep=sleep,
                    fetch_launcher_latest=(lambda: l_remote),
                )
                if note and len(problems) == mark:
                    notes.append(f"{note}（依据：{l_why}）")
                else:
                    _register_if_due(cfg.state_dir, now, "终末地", "MaaEnd", l_why, "启动器")
            else:
                _register_if_due(cfg.state_dir, now, "终末地", "MaaEnd", l_why, "启动器")
        elif l_needs is False:
            log.info("游戏更新：鹰角启动器已是最新（%s）", l_local)
    # The official maintenance bulletins (maintenance.py): for a game under
    # maintenance today, save the window and register the game; run_deferred waits
    # for the servers, updates and re-runs.
    # For a bulletin that could not be read, the window saved earlier today stays
    # (handle._maintenance_today and in_maintenance read it).
    failed: list[str] | None = []
    try:
        from ark_relay.features import maintenance  # noqa: PLC0415
        wins = maintenance.today(now, sources=maint_sources, failed=failed)
    except Exception:  # logged below
        log.warning("游戏更新：维护公告整体读不到", exc_info=True)
        wins, failed = {}, None            # None: every game unread
    if failed != []:
        day_d = now.date()
        wins = {**{g: w for g, w in windows(cfg.state_dir).items()
                   if g not in wins and (failed is None or g in failed) and w[0].date() <= day_d <= w[1].date()},
                **wins}
    save_windows(cfg.state_dir, wins)
    fresh = {g: w for g, w in wins.items() if failed is not None and g not in failed}
    span = lambda ws: "、".join(f"{g} {s:%H:%M}–{e:%H:%M}" for g, (s, e, _w) in ws.items())  # noqa: E731
    if failed == []:
        log.info("游戏更新：维护公告——%s", span(wins) or "今天没有游戏停服维护")
    else:
        kept = {g: w for g, w in wins.items() if g not in fresh}
        log.warning("游戏更新：维护公告读不到（%s），沿用已存窗口：%s；读到的：%s",
                    "全部" if failed is None else "、".join(failed),
                    span(kept) or "今天没存过", span(fresh) or ("—" if failed is None else "今天没有停服维护"))
    for game, (start, end, why) in fresh.items():
        script = maintenance.SCRIPT_OF[game]
        if not _register_if_due(cfg.state_dir, now, game, script, why, "维护"):
            continue
        # A queue time from 30 minutes before the window to 45 minutes after it
        # (time for the client update): skip the script in that queue for today
        # through the AUTO-MAS API; restore_skips undoes it after the re-run.
        for q in _queues_today(cfg.automas_dir, now):
            for due in q["dues"]:
                if start - timedelta(minutes=30) <= due <= end + timedelta(minutes=45):
                    try:
                        got = skipper(q["name"], script) if skipper else _skip_default(q["name"], script)
                    except Exception as exc:  # noqa: BLE001
                        # Items whose run days may already be trimmed: keep their
                        # undo records, or the weekday stays removed for good.
                        for rec in getattr(exc, "recs", []):
                            rec["why"] = why
                            _add_skip(cfg.state_dir, rec)
                        problems.append(f"{game}：在队列「{q['name']}」里今天跳过 {script} 失败（{exc}）")
                        continue
                    # One record per queue item: a script may sit in the queue twice.
                    for rec in (got if isinstance(got, list) else [got] if got else []):
                        rec["why"] = why
                        _add_skip(cfg.state_dir, rec)
                    if got:
                        log.info("游戏更新：%s 维护（%s），队列「%s」今天跳过 %s", game, why, q["name"], script)
                    break
        # 若维护覆盖了今天早些时候的排期（如早班 09:00 撞 04:00–11:00 维护、且至今未跑过），
        # 晚班开机（21:20）同样补记 update_skipped，确保跑完晚班后自动补跑当天漏掉的那一趟。
        if (last_run_ok(cfg.state_dir, now, script) is None
                and not stopped_today(cfg.state_dir, now, script)
                and _past_slot_in_window(cfg.automas_dir, cfg.state_dir, now, script, start, end)):
            _mark_update_skipped(cfg.state_dir, day, script)
            log.info("游戏更新：%s 维护（%s）覆盖了今天早些时候的排期，已登记待开服后补跑 %s", game, why, script)
    return notes, problems


def _register_if_due(state_dir: Path, now: datetime, game: str, script: str,
                     why: str, source: str) -> bool:
    """`why` says today is the game's update/maintenance day: register it unless
    the script already succeeded today (a manual stop does not count). Logs one
    line whichever way it goes (mark_pending logs a new registration); returns
    whether the day is due (registered now or before)."""
    if last_run_ok(state_dir, now, script) is True:
        log.info("游戏更新：%s%s——%s，但 %s 今天已成功过，不登记", game, source, why, script)
        return False
    if not mark_pending(state_dir, game, why):
        log.info("游戏更新：%s%s——%s，之前已登记", game, source, why)
    return True


def _skip_default(queue: str, script: str) -> list[dict]:
    from ark_relay.features import commands  # noqa: PLC0415
    return commands.skip_script_all_items(queue, script)


def _past_slot_in_window(automas_dir, state_dir: Path, now: datetime, script: str,
                         start: datetime, end: datetime) -> bool:
    """今天早于 `now` 且包含 `script` 的某趟有效排期（未被有意 skip_today）是否落在维护窗内。"""
    if not automas_dir:
        return False
    from ark_relay.core import config as names, plan  # noqa: PLC0415
    from ark_relay.features import modes  # noqa: PLC0415
    day = now.strftime("%Y-%m-%d")
    try:
        sat = modes.sat_out(state_dir, day)
    except Exception:  # noqa: BLE001
        sat = set()
    for q in plan.schedule(automas_dir):
        if names.canonical(q["name"]) in sat:
            continue
        kinds = q.get("kinds") or ()
        if not kinds or script not in kinds:
            continue
        for hhmm in q.get("times", []):
            try:
                hh, mm = (int(x) for x in hhmm.split(":"))
            except ValueError:
                continue
            due = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
            if due < now and plan.runs_at(q, hhmm, due) and start - timedelta(minutes=30) <= due <= end + timedelta(minutes=45):
                return True
    return False


def _queues_today(automas_dir, now: datetime) -> list[dict]:
    """Today's queue times that have not come yet and run something today
    (plan.runs_at): [{name, dues:[datetime]}]."""
    from ark_relay.core import plan  # noqa: PLC0415
    out = []
    for q in plan.schedule(automas_dir) if automas_dir else []:
        dues = []
        for hhmm in q.get("times", []):
            try:
                hh, mm = (int(x) for x in hhmm.split(":"))
            except ValueError:
                continue
            due = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
            if due >= now and plan.runs_at(q, hhmm, due):
                dues.append(due)
        out.append({"name": q["name"], "dues": dues})
    return out


def skips(state_dir: Path) -> list[dict]:
    d = _store(state_dir).get("updates", "queue_skips")
    return list(d) if isinstance(d, list) else []


def _sources(rec: dict) -> set[str]:
    got = rec.get("sources")
    if isinstance(got, list) and got:
        return {str(x) for x in got}
    return {"queue"} if rec.get("source") == "queue" else {"update"}


def _with_sources(rec: dict, srcs: set[str]) -> dict:
    out = dict(rec, sources=sorted(srcs))
    if "queue" in srcs:
        out["source"] = "queue"
    else:
        out.pop("source", None)
    return out


def _key(rec: dict) -> tuple:
    """A record's queue item: by item id; a record without one, by script id."""
    item = rec.get("queueItemId")
    return (rec.get("queueId"), "item", item) if item else (rec.get("queueId"), "script", rec.get("scriptId"))


def _add_skip(state_dir: Path, rec: dict) -> None:
    """Record a skip. A record of the same queue item already kept is merged into:

    * its `days` stay - they were read before any skip trimmed the item, so they
      are the true original. A skip made on a later day while an earlier day's
      record is still open (a queue command replayed at the next boot) reads
      days that still lack the earlier weekday; saving those would lose it.
    * the same day: the holders add up ("queue" and "update").
    * an earlier day: that record is stale (its put-back was missed); the new
      skip's day and holder replace it, so the boot restore of earlier-day
      records (before_day) does not undo today's skip.
    """
    lst, new = skips(state_dir), _with_sources(rec, _sources(rec))
    for i, old in enumerate(lst):
        if _key(old) != _key(rec):
            continue
        if str(old.get("day") or "") == str(rec.get("day") or ""):
            merged = _with_sources({**old, **rec}, _sources(old) | _sources(rec))
        else:
            merged = new
        if isinstance(old.get("days"), list):
            merged["days"] = list(old["days"])
        lst[i] = merged
        break
    else:
        lst.append(new)
    _store(state_dir).set("updates", "queue_skips", lst)
    if "update" in _sources(new):
        _mark_update_skipped(state_dir, str(new.get("day") or ""), str(new.get("script") or ""))


def _drop_skip(state_dir: Path, rec: dict) -> None:
    _store(state_dir).set("updates", "queue_skips",
                          [r for r in skips(state_dir) if _key(r) != _key(rec)])


def _release(state_dir: Path, rec: dict, source: str) -> None:
    """Take `source` off the record of rec's item, keeping the skip for the other holder."""
    _store(state_dir).set("updates", "queue_skips",
                          [_with_sources(r, _sources(r) - {source}) if _key(r) == _key(rec) else r
                           for r in skips(state_dir)])


def restore_skips(state_dir: Path, restorer=None, before_day: str = "", manual_too: bool = True,
                  updates_too: bool = True) -> list[str]:
    """Undo today-only queue skips; returns which items got their days back.

    With `before_day`, only records made on an earlier day or with no day. With
    manual_too False the queue-command holder ("queue", which lasts the whole
    day) is left alone; with updates_too False the update holder is. A record
    whose other holder is left keeps the skip and only loses the released
    holder. Only the records undone are dropped, so a failure is retried next call.
    """
    from ark_relay.features import commands  # noqa: PLC0415
    restorer = restorer or commands.restore_script_in_queue
    release = ({"queue"} if manual_too else set()) | ({"update"} if updates_too else set())
    left, done = [], []
    for rec in skips(state_dir):
        srcs = _sources(rec)
        if (before_day and str(rec.get("day") or "") >= before_day) or not srcs & release:
            left.append(rec)
            continue
        if srcs - release:
            left.append(_with_sources(rec, srcs - release))
            continue
        try:
            if restorer(rec):
                done.append(f"{rec['script']}→「{rec['queue']}」")
                continue
        except Exception:
            log.exception("队列运行日改回失败：%s", rec)
        left.append(rec)
    _store(state_dir).set("updates", "queue_skips", left)
    return done


def restore_queue_skips_new_day(state_dir: Path, now: datetime, restorer=None) -> tuple[list[str], bool]:
    """Put back the queue-command skips of earlier days once the day has turned.

    A queue command's skip lasts the day it was made on. The boot restore ends it
    on a machine that is switched off overnight; on one left running this is
    called when the main loop passes local midnight (machine time is server
    time), so the item does not keep the weekday off. The update's holder is left
    to run_deferred. Returns (items put back, whether an earlier day's
    queue-command hold is still open - a failed put-back, to try again).
    """
    today = now.strftime("%Y-%m-%d")
    done = restore_skips(state_dir, restorer=restorer, before_day=today, updates_too=False)
    open_ = any(str(r.get("day") or "") < today and "queue" in _sources(r) for r in skips(state_dir))
    return done, open_


def save_windows(state_dir: Path, wins: dict) -> None:
    _store(state_dir).set("updates", "maintenance_windows",
        {g: {"start": w[0].isoformat(), "end": w[1].isoformat(), "why": w[2]} for g, w in wins.items()})


def windows(state_dir: Path) -> dict[str, tuple[datetime, datetime, str]]:
    d = _store(state_dir).get("updates", "maintenance_windows")
    if not isinstance(d, dict):
        return {}
    out: dict[str, tuple[datetime, datetime, str]] = {}
    for g, v in d.items():
        try:
            if not isinstance(v, dict):
                raise TypeError(f"not dict: {type(v).__name__}")
            out[g] = (datetime.fromisoformat(v["start"]), datetime.fromisoformat(v["end"]), str(v.get("why") or ""))
        except (ValueError, KeyError, TypeError) as exc:
            # 单条窗口损坏只跳过该游戏并记 WARNING，绝不连带清空其余游戏的有效维护窗口
            log.debug("游戏更新：已存维护窗口 %s 数据损坏已跳过（%s: %s）", g, type(exc).__name__, exc)
            log.warning("游戏更新：已存维护窗口「%s」数据损坏，已跳过", g, exc_info=True)
    return out


def in_maintenance(state_dir: Path, script: str, at: datetime) -> str:
    """Whether `at` falls in this script's saved maintenance window, from 30 minutes
    before it to 45 minutes after it. Returns the evidence sentence, or ''.

    状态库损坏或无 state_dir 时 fail-closed 返回 ''：不把缺失脚本误当成已豁免，也不中断关机/超时巡查。
    """
    if not state_dir:
        return ""
    from ark_relay.core.statestore import StateCorruptError  # noqa: PLC0415
    from ark_relay.features import maintenance  # noqa: PLC0415
    game = next((g for g, s in maintenance.SCRIPT_OF.items() if s == script), "")
    if not game:
        return ""
    try:
        w = windows(state_dir).get(game)
    except StateCorruptError as exc:
        log.error("查询维护窗口时状态库损坏（%s），保守按未在维护窗处理", exc)
        return ""
    if not w:
        return ""
    start, end, why = w
    at_tz = at if at.tzinfo else at.replace(tzinfo=SERVER_TZ)
    if start - timedelta(minutes=30) <= at_tz.astimezone(start.tzinfo) <= end + timedelta(minutes=45):
        return why
    return ""


# ─────────────── after the queue finishes: update + re-run ───────────────

def relay_updates_client(game: str) -> bool:
    """Whether the relay itself updates this game's client (_prepare_client): only
    Endfield. AUTO-MAS checks and installs the Arknights and Wuthering Waves
    clients before their next MAA / OK-WW run."""
    return game == "终末地"


# What the game says when the update package it needs is not out yet: the wait
# _prepare_until_ready retries for, not a fault (gameupdate_games.update_endfield).
NOT_OUT_YET = "客户端已过时"


def _prepare_client(cfg, desk: Desktop, game: str, problems: list[str], sleep, budget_s: float = 2400.0) -> tuple[bool, str]:
    if not relay_updates_client(game):
        return True, ""
    g_exe, launcher = endfield_paths(cfg.maaend_dir)
    if not (g_exe and launcher):
        problems.append("终末地：找不到启动器")
        return False, ""
    mark = len(problems)
    note = update_endfield(desk, g_exe, launcher, budget_s=budget_s, problems=problems, sleep=sleep)
    return len(problems) == mark, note


def _prepare_until_ready(cfg, desk: Desktop, game: str, *, deadline: datetime, clock, sleep,
                         problems: list[str]) -> tuple[bool, str]:
    """Update every 10 minutes until the client is ready or the deadline passes.
    Returns (ready, every round's notification sentence joined).
    """
    ready, note = False, ""
    outdated = False
    said: list[str] = []     # every round's sentence, so an earlier round's 「已更新」 is kept
    earlier: list[str] = []  # problems of rounds that were not ready, other than NOT_OUT_YET
    start = clock()          # when the next round starts
    while True:
        mark = len(problems)
        # One round's download wait ends by the deadline, not 40 minutes past it
        # (s18 F6): the deadline is otherwise checked only between rounds.
        left = max(0.0, (deadline - start).total_seconds())
        ready, note = _prepare_client(cfg, desk, game, problems, sleep, budget_s=min(2400.0, left))
        if note and note not in said:
            said.append(note)
        if outdated and ready and not note:
            # An earlier round's game said its client was outdated; a later "no update
            # needed" from the launcher is the same client, not a ready one.
            ready = False
            problems.append(f"{game}：更新后游戏说客户端已过时，启动器却显示无需更新，客户端没准备好")
        at = clock()
        # No round after the 10-minute wait when it would start at or past the
        # deadline: it would run with no budget and report a bogus 「0 分钟内没等到」.
        if ready or at + timedelta(seconds=600) >= deadline:
            break
        # Not ready (often the update package is not out yet): take out every problem
        # this round wrote - one round can write several - and retry in 10 minutes.
        log.info("游戏更新：%s 还没准备好（%s），10 分钟后再试", game, problems[-1] if problems else "")
        outdated = outdated or any(NOT_OUT_YET in p for p in problems[mark:])
        earlier += [p for p in problems[mark:] if NOT_OUT_YET not in p and p not in earlier]
        del problems[mark:]
        sleep(600)
        start = at + timedelta(seconds=600)
    if ready and earlier:
        # 前几轮真实出现过启动器/识别异常才在后续轮次成功：保持 warning 直推企微群暴露根因，绝不压出群或进日报。
        log.warning("游戏更新：%s 前面几轮没准备好，后来一轮准备好了\n%s", game, "；".join(earlier))
    elif not ready:
        problems.extend(f"{p}（之前一轮）" for p in earlier if p not in problems[mark:])
    return ready, "；".join(said)


def _rerun_script(cfg, now: datetime, dispatch, script: str,
                  reran: list[str], problems: list[str], notes: list[str] | None = None) -> None:
    """Once the client is updated, re-run the script when needs_rerun says so.

    A script the red button stopped today is not re-run (stopped_today); that is
    said in `notes`, not `problems`. So is an MAA round that already fought
    (rerun_verdict's reason): not an alarm, so it goes to the info channels only, telling
    the user why the round he may expect to run again after the update did not.
    """
    if stop := stopped_today(cfg.state_dir, now, script):
        log.info("游戏更新：%s 今天被停一切停过（%s），不自动补跑", script, stop)
        if notes is not None:
            notes.append(f"{script}：今天 {stop}停过，已停，未补")
        return
    rerun, why = rerun_verdict(cfg.state_dir, now, script)
    if why and notes is not None:
        notes.append(f"{script}：客户端更新好了，这一轮不再整轮补跑：{why}")
    if rerun and dispatch is not None:
        ok, msg = dispatch(script)
        log.info("游戏更新：补跑 %s → %s", script, msg)
        if ok:
            reran.append(script)
        else:
            problems.append(f"{script}：更新后没能补跑（{msg}）")


def run_deferred(cfg, *, now: datetime | None = None, desk: Desktop | None = None,
                 dispatch=None, sleep=time.sleep, clock=None,
                 stopping=None) -> tuple[list[str], list[str], list[str]]:
    """Work through everything registered. Returns (update notices, problems, scripts
    that were re-run).

    Runs after the queue: update each registered game's client up to its login
    screen (READY_WORDS) without waiting for the servers; once ready, if the
    servers return more than 10 minutes later, close the game; wait for the
    servers, then re-run. A client that is not ready is retried every 10 minutes,
    up to 2 hours after the maintenance window ends (1 hour from now without a
    window). The update's queue skips are undone on every way out.
    """
    now = now or datetime.now(tz=SERVER_TZ)
    clock = clock or (lambda: datetime.now(tz=SERVER_TZ))
    if stopping is None:
        from ark_relay.features.preupdate import going_down as stopping  # noqa: PLC0415
    notes: list[str] = []
    problems: list[str] = []
    reran: list[str] = []
    todo = pending(cfg.state_dir)
    idle = not todo or off(cfg.state_dir)
    try:
        if not idle:
            desk = desk or Desktop(cfg.state_dir)
            wins = windows(cfg.state_dir)
            from ark_relay.features import maintenance  # noqa: PLC0415
            for game, why in list(todo.items()):
                if stopping():
                    log.info("游戏更新：中继正在停止，不再处理 %s", game)
                    break
                script = maintenance.SCRIPT_OF.get(game, "")
                if not relay_updates_client(game) and not needs_rerun(cfg.state_dir, now, script):
                    # Nothing to prepare (AUTO-MAS updates this client before its next
                    # run) and nothing to re-run: the round ran before the maintenance,
                    # or the operator stopped it. Waiting for the servers would only hold
                    # the shift's power-off: a 10:00-16:00 window kept the machine on
                    # from a 09:45 morning finish to 16:02 (BOARD 清单-1108 A-03).
                    log.info("游戏更新：%s 不用中继更新客户端、%s 也不用补跑，不等开服", game, script)
                    _rerun_script(cfg, now, dispatch, script, reran, problems, notes)
                    clear_pending(cfg.state_dir, game)
                    continue
                start, end = (wins.get(game) or (None, None, ""))[:2]
                deadline = (end + timedelta(hours=2)) if end else clock() + timedelta(hours=1)
                ready, note = _prepare_until_ready(cfg, desk, game, deadline=deadline, clock=clock,
                                                   sleep=sleep, problems=problems)
                if note:
                    notes.append(note + f"（依据：{why}）")
                if not ready:
                    problems.append(f"{game}：到 {deadline:%m-%d %H:%M} 仍没准备好客户端，今天不补跑")
                    # Pending carries no date: clear it once this deadline gives up, or a
                    # restart (deadline < now -> budget_s 0) and later days keep retrying and
                    # alarming until cleared by hand. Next boot / failure re-registers if needed.
                    clear_pending(cfg.state_dir, game)
                    continue
                # Ready. Servers still down: only wait when the script actually needs a
                # re-run; otherwise finish now instead of holding the shift's power-off.
                # Use the same ledger day `now` as `_rerun_script` below so a maintenance
                # window crossing midnight never reads an empty Day2 ledger here and then
                # dispatches Day1's failed script before `end`.
                if end:
                    at = clock()
                    if at < end:
                        if not needs_rerun(cfg.state_dir, now, script):
                            log.info("游戏更新：%s 客户端已就绪，%s 不用补跑，不等开服", game, script)
                        else:
                            # Only Endfield is opened here (_prepare_client): 明日方舟 and 鸣潮 open
                            # nothing, so any client of theirs is one the owner opened (s18 F2).
                            if game == "终末地" and end - at > timedelta(minutes=10):
                                kill("Endfield.exe")
                            log.info("游戏更新：%s 客户端已就绪，等 %s 开服再补跑", game, end.strftime("%H:%M"))
                            if stopping() or any(not _sleep_interruptible(60, sleep, stopping) for _ in iter(lambda: clock() < end, False)) or not _sleep_interruptible(120, sleep, stopping):
                                log.info("游戏更新：中继正在停止，不再等 %s 开服", game)
                                break
                _rerun_script(cfg, now, dispatch, script, reran, problems, notes)
                clear_pending(cfg.state_dir, game)
    finally:
        if done := restore_skips(cfg.state_dir, manual_too=False):
            log.info("游戏更新：已把跳过的改回队列：%s", "、".join(done))
    return notes, problems, reran


def _sleep_interruptible(seconds: float, sleep, stopping) -> bool:
    """可响应停机信号的等待：实机 time.sleep 切片走 Event.wait 快速响应停机；单测注入自定义 sleep 时直调保兼容。"""
    if sleep is not time.sleep:
        sleep(seconds)
        return not stopping()
    ev = threading.Event()
    deadline = time.monotonic() + max(0.0, seconds)
    while True:
        if stopping():
            return False
        rem = deadline - time.monotonic()
        if rem <= 0:
            return True
        ev.wait(timeout=min(2.0, rem))



# --- 终末地客户端启动器更新动作（合并自原 gameupdate_games.py） ---
# 鹰角终末地官方版本预检接口（国内直连实测 ~0.17s）：启动器更新前先比对本机版本，同版直接跳过，
# 避免无更新时白白唤醒桌面拉起启动器跑 OCR。
EF_LATEST_API = "https://launcher.hypergryph.com/api/game/get_latest?appcode=6LL0KJuqHBVz33WK&channel=1&sub_channel=1"
EF_LAUNCHER_LATEST_API = "https://launcher.hypergryph.com/api/launcher/get_latest?appcode=abYeZZ16BPluCFyT&channel=1&sub_channel=1"
_EF_LATEST_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) ArkRelay/1.0"
_EF_VER_RE = re.compile(r"^\s*(?:game_version|client_version|res_version|version)\s*=\s*([^\r\n#;]+)", re.M | re.I)
_EF_LAUNCHER_VER_DIR_RE = re.compile(r"^\d+(?:\.\d+){1,3}$")


def read_endfield_launcher_version(launcher: Path | None) -> str:
    """只认含 Games.exe 的版本目录，下载刚建出的空目录不算装好；找不到返回 ''。"""
    if not launcher:
        return ""
    ldir = Path(launcher).parent
    try:
        if not ldir.is_dir():
            return ""
        vers = [
            (tuple(int(x) for x in p.name.split(".")), p.name)
            for p in ldir.iterdir()
            if _EF_LAUNCHER_VER_DIR_RE.match(p.name) and (p / "Games.exe").is_file()
        ]
    except OSError:
        return ""
    return max(vers)[1] if vers else ""


def _ef_latest(url, get, timeout, *fields) -> str:
    if get is not None:
        raw = get(url)
    else:
        req = urllib.request.Request(url, headers={"User-Agent": _EF_LATEST_UA})
        with open_domestic_url(req, timeout=timeout) as resp:
            raw = resp.read()
    payload = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
    if isinstance(payload, dict):
        box = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        for field in fields:
            if ver := _norm_ef_version(box.get(field)):
                return ver
    raise ValueError("鹰角官方版本查询结果里没有版本号")


def fetch_endfield_launcher_latest(get=None, timeout: float = 8.0) -> str:
    return _ef_latest(EF_LAUNCHER_LATEST_API, get, timeout, "version")


def endfield_launcher_needs_update(launcher: Path | None, *,
                                   fetch_latest=None) -> tuple[bool | None, str, str]:
    """比对本机鹰角启动器版本号与官方最新版本：返回 (是否需更新/None不确定, 本机版, 官方版)。"""
    local_ver = read_endfield_launcher_version(launcher)
    if not local_ver:
        return None, "", ""
    try:
        remote_ver = _norm_ef_version((fetch_latest or fetch_endfield_launcher_latest)())
    except Exception as exc:  # noqa: BLE001 - 网络预检失败一律回退，不误报也不漏更
        log.info("游戏更新：鹰角启动器官方版本预检失败（%s: %s）", type(exc).__name__, exc)
        return None, local_ver, ""
    if not remote_ver:
        return None, local_ver, ""
    return (local_ver != remote_ver), local_ver, remote_ver


def _norm_ef_version(raw: str) -> str:
    """规范化版本号文本（去空白、引号与前导 v/V），空或无法识别返回 ''。"""
    s = str(raw or "").strip().strip('"').strip("'").lstrip("vV").strip()
    return s if s and any(ch.isdigit() for ch in s) else ""


def read_endfield_local_version(game: Path | None, launcher: Path | None = None) -> str:
    """从终末地本机安装目录读取已装客户端版本号；文件不存在或读不出返回 ''。"""
    cands: list[Path] = []
    if game:
        gdir = Path(game).parent
        cands.extend([
            gdir / "config.ini",
            gdir / "version.json",
            gdir / "Endfield_Data" / "StreamingAssets" / "version.json",
        ])
    if launcher:
        ldir = Path(launcher).parent
        cands.extend([ldir / "config.ini", ldir / "version.json"])
    for fp in cands:
        if not fp.is_file():
            continue
        try:
            text = fp.read_text(encoding="utf-8", errors="replace")
        except OSError:
            log.debug("游戏更新：读取终末地本地版本文件 %s 失败", fp, exc_info=True)
            log.warning("游戏更新：读取终末地本地版本文件失败", exc_info=True)
            continue
        if fp.suffix.lower() == ".json":
            try:
                obj = json.loads(text)
            except ValueError:
                log.debug("游戏更新：解析终末地本地版本文件 %s 失败", fp, exc_info=True)
                log.warning("游戏更新：解析终末地本地版本文件失败", exc_info=True)
                continue
            if isinstance(obj, dict):
                for key in ("version", "client_version", "game_version", "resVersion"):
                    if ver := _norm_ef_version(str(obj.get(key) or "")):
                        return ver
        else:
            if m := _EF_VER_RE.search(text):
                if ver := _norm_ef_version(m.group(1)):
                    return ver
    return ""


def fetch_endfield_latest_version(get=None, timeout: float = 8.0) -> str:
    return _ef_latest(EF_LATEST_API, get, timeout, "version", "client_version")


def endfield_needs_update(game: Path | None, launcher: Path | None = None, *,
                          fetch_latest=None, fetch_launcher_latest=None) -> tuple[bool | None, str, str]:
    """先保留启动器目标版本；游戏同版不能覆盖启动器查询超时。"""
    needs, local, remote = endfield_launcher_needs_update(launcher, fetch_latest=fetch_launcher_latest)
    if needs is True:
        return True, f"启动器 {local}", f"启动器 {remote}"
    local_ver = read_endfield_local_version(game, launcher)
    if not local_ver:
        return None, "", ""
    try:
        remote_ver = _norm_ef_version((fetch_latest or fetch_endfield_latest_version)())
    except Exception as exc:  # noqa: BLE001 - 接口异常时仍查实际界面
        log.info("游戏更新：终末地官方版本预检失败（%s: %s），退回拉起启动器检查", type(exc).__name__, exc)
        return None, local_ver, ""
    if not remote_ver or (needs is None and local and local_ver == remote_ver):
        return None, local_ver, ""
    return local_ver != remote_ver, local_ver, remote_ver


# ─────────────────────────── common ───────────────────────────

def _spawn(exe: Path, cwd: Path | None = None) -> bool:
    """在全局桌面排他锁保护下把游戏启动器拉到交互桌面。"""
    from ark_relay.features.preupdate import _spawn_interactive  # noqa: PLC0415
    with acquire_desktop_lock(timeout=30.0):
        return _spawn_interactive(exe, cwd or exe.parent, require_console=True)


def _unread(scr) -> str:
    """Why nothing of this screen counts, or "" when it was read. Covers the focus
    window not being found and the desktop agent itself failing (did not start,
    timed out, threw - Screen.error): either way the state is unknown, and an empty
    screen must not read as "no button" or lead to a blind tap."""
    if bool(getattr(scr, "focus_missing", False)):
        return "窗口没找到"
    err = getattr(scr, "error", "")
    return f"桌面助手读屏失败：{err}" if err else ""


def _launcher_note(desk, game: str, stage: str, scr, busy_words, ready_words,
                   dialog_words=()) -> None:
    """What a launcher screen read as: the working word on it (正在下载 / 下载中 ...),
    whether the ready button was there, whether a dialog the flow knows was up
    (the disk-space 「系统提示」: a recognised screen, not one without words), and the
    raw text and screenshot."""
    try:
        why = _unread(scr)
        busy = "" if why else next((w for w in busy_words if scr.has(w)), "")
        line = scr.find(busy) if busy else None
        if callable(note_fn := getattr(desk, "note", None)):
            note_fn(what="launcher", game=game, stage=stage, unread=why, busy=busy,
                    ready=bool(not why and any(scr.has(w) for w in ready_words)),
                    dialog=bool(not why and dialog_words and scr.has(*dialog_words)),
                    line=getattr(line, "text", ""), dump=scr.dump(8), shot=str(scr.shot))
    except Exception:  # evidence only, never in the flow's way
        log.debug("游戏更新：这一屏没记进核对用的记录", exc_info=True)


# ─────────────────────────── Endfield 终末地 ───────────────────────────

def endfield_paths(maaend_dir: Path | None) -> tuple[Path | None, Path | None]:
    """(game exe, launcher exe). The game path is parsed as JSON from MaaEnd's own config, never guessed."""
    if not maaend_dir:
        return None, None
    cfg = Path(maaend_dir) / "config" / "mxu-MaaEnd.json"
    try:
        doc = json.loads(cfg.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None, None
    except (OSError, ValueError):
        log.warning("游戏更新：读取或解析 %s 获取终末地路径失败", cfg, exc_info=True)
        return None, None
    raw_path = ""
    if isinstance(doc, dict):
        for inst in doc.get("instances") or []:
            if not isinstance(inst, dict):
                continue
            p = (inst.get("savedDevice") or {}).get("connectedProgramPath")
            if isinstance(p, str) and p.strip():
                raw_path = p.strip()
                break
        if not raw_path and isinstance(doc.get("savedDevice"), dict):
            p = doc["savedDevice"].get("connectedProgramPath")
            if isinstance(p, str) and p.strip():
                raw_path = p.strip()
    if not raw_path:
        return None, None
    game = Path(raw_path)
    # D:\endfield\Hypergryph Launcher\games\Endfield Game\Endfield.exe -> three
    # levels up is the launcher directory
    launcher = game.parents[2] / "Launcher.exe" if len(game.parents) >= 3 else None
    return game, (launcher if launcher and launcher.exists() else None)


# Words on the Hypergryph launcher while it downloads, verifies or installs. Seen on
# the first look, it is resuming an earlier download: wait, do not click, do not kill.
_EF_BUSY = ("正在下载", "安装中", "校验中")
# Extra clicks of 「开始游戏」 when Endfield's window still has not appeared and the
# launcher is still sitting on 「开始游戏」 (e.g. an earlier click missed the button).
_EF_START_RETRIES = 2
# Consecutive missing-window reads during the download wait before re-spawning the
# launcher to bring it back from the tray (and cap on re-spawns per update).
_EF_MISSING_RESPAWN = 2
_EF_RESPAWN_TRIES = 3


def _read_quiet(desk, focus: str, *, wait_at: float | None = None,
                seen_err: set | None = None):
    """Read `focus` inside a polling wait loop without firing per-poll WARNING storms.

    Missing window (`focus_missing`) stays INFO until the loop decides; a desktop-agent
    error (`scr.error`) warns once per `(wait_at, error)` within this wait instance
    (re-warning on any different error, after a healthy read recovers, or in a new wait),
    while the loop's final failure always pushes via `_note(problems, ...)`.
    """
    if isinstance(desk, Desktop):
        scr = desk.read(focus=focus, warn_missing=False, warn_error=False)
    else:
        scr = desk.read(focus=focus)
    err = getattr(scr, "error", "")
    if err:
        if seen_err is not None and wait_at is not None:
            fault_at = (wait_at, err)
            # one fault, one push: same desktop read error within one wait_at polling loop
            if fault_at not in seen_err:
                seen_err.add(fault_at)
                log.warning("桌面读屏失败：%s", err)
            else:
                log.info("桌面读屏仍失败（同次等待已报过）：%s", err)
        else:
            log.warning("桌面读屏失败：%s", err)
    elif seen_err is not None and not bool(getattr(scr, "focus_missing", False)):
        seen_err.clear()
    return scr


def _click_uia_first(desk, text: str, focus: str, *, warn_missing: bool = True) -> tuple[bool, str]:
    """点击按钮时优先走 UIAutomation 控件树（免疫 40px 斜图 OCR 偏移），未命中再回退 WinRT OCR。"""
    click_uia = getattr(desk, "click_uia", None)
    if callable(click_uia) and click_uia(text, focus=focus):
        return True, "UIA 控件树"
    if isinstance(desk, Desktop):
        ok = desk.click_text(text, focus=focus, warn_missing=warn_missing)
    else:
        ok = desk.click_text(text, focus=focus)
    return bool(ok), ("按字" if ok else "")


_EF_SPACE_WORDS = ("系统提示", "所需空间", "剩余空间")
_EF_LAUNCHER_UPD_WORDS = ("检测到启动器版本更新", "请您前往更新")
# Neither OCR pass reads 「确认」/「更新」 reliably on the white pill button, so the button is
# placed from a line that is read. Offsets from that line's top-left corner to the
# middle of the right white button, measured on 1920x1080 screenshots (shot-0956fb2a.png &
# 2026-12-14 launcher_live.png): button spans x 967-1170, y 587-628; 「系统提示」 starts at (929, 416).
_EF_CONFIRM_FROM = (("系统提示", 140, 190), ("所需空间", 320, 131))
_EF_LAUNCHER_UPD_FROM = (("系统提示", 140, 190), ("检测到启动器版本更新", 320, 120))
# Clicks of 「确认」/「更新」 before the dialog that will not go away is reported.
_EF_CONFIRM_TRIES = 3


def _launcher_state(scr) -> str:
    """弹窗底下可能仍能读到「开始游戏」。只按前景状态行动，首屏、下载和补点共用。"""
    if _unread(scr):
        return "unread"
    if scr.has(*_EF_LAUNCHER_UPD_WORDS):
        return "launcher"
    if scr.has(*_EF_SPACE_WORDS[1:]):
        return "space"
    if scr.has(*_EF_BUSY):
        return "busy"
    if scr.has("系统提示"):
        return "unknown"
    if scr.has("更新游戏"):
        return "update"
    return "ready" if scr.has("开始游戏") else "unknown"


def _confirm_space(desk, scr, launcher=False) -> str:
    """先按弹窗按钮本身，再用同一弹窗的实测相对位置。"""
    ok, how = _click_uia_first(desk, "更新" if launcher else "确认", "Games", warn_missing=False)
    if ok:
        return how
    for word, dx, dy in (_EF_LAUNCHER_UPD_FROM if launcher else _EF_CONFIRM_FROM):
        line = scr.find(word)
        if line is not None and desk.click(line.x + dx, line.y + dy, focus="Games"):
            return f"按「{word}」的位置"
    return ""


def _wait_endfield_title(desk, launcher: Path, *, poll_s: float,
                         problems: list[str] | None, sleep) -> bool:
    """Wait up to 15 minutes for Endfield to reach the title screen; retry 「开始游戏」
    if the launcher is still sitting on it, and restart once on 「请重启游戏」."""
    wait_at = time.monotonic()
    deadline = wait_at + 900
    restarted = False
    seen_game = False
    missing_runs = 0
    start_retries = 0
    seen_err: set = set()
    scr = None
    while time.monotonic() < deadline:
        scr = _read_quiet(desk, "Endfield", wait_at=wait_at, seen_err=seen_err)
        if not _unread(scr) and scr.has(*READY_WORDS["终末地"]):
            log.info("游戏更新：终末地已到标题画面（读到「点击任意位置继续」），客户端可用")
            return True
        if bool(getattr(scr, "focus_missing", False)):
            missing_runs += 1
            if missing_runs >= 2 and start_retries < _EF_START_RETRIES:
                lscr = _read_quiet(desk, "Games", wait_at=wait_at, seen_err=seen_err)
                if _launcher_state(lscr) == "ready":
                    start_retries += 1
                    missing_runs = 0
                    log.info("游戏更新：还没找到终末地窗口，启动器还停在「开始游戏」，补点一次（第 %d 次）",
                             start_retries)
                    _click_uia_first(desk, "开始游戏", "Games")
                    sleep(60)
                    continue
            if not seen_game and start_retries >= _EF_START_RETRIES and missing_runs >= 2:
                _note(problems, f"终末地：点了 {1 + start_retries} 次「开始游戏」仍没等到游戏窗口（最后一屏截图 {scr.shot}）")
                kill("Endfield.exe", "Games.exe")
                return False
            sleep(poll_s)
            continue
        if _unread(scr):
            sleep(poll_s)
            continue
        seen_game = True
        missing_runs = 0
        if scr.has("请重启游戏") and not restarted:
            if not _click_uia_first(desk, "确认", "Endfield")[0]:
                # The kill below closes the game either way; only say it.
                log.warning("游戏更新：终末地「请重启游戏」的「确认」没点上，直接关掉重开")
            sleep(8)
            kill("Endfield.exe")
            sleep(3)
            if not _click_uia_first(desk, "开始游戏", "Games", warn_missing=False)[0]:
                _spawn(launcher)
                sleep(25)
                if not _click_uia_first(desk, "开始游戏", "Games")[0]:
                    log.warning("游戏更新：终末地「请重启游戏」后启动器的「开始游戏」没点上，等它自己到标题画面")
            restarted = True
            sleep(60)
            continue
        if scr.has("客户端版本已过时"):
            _note(problems, "终末地：更新后游戏仍说客户端已过时")
            kill("Endfield.exe", "Games.exe")
            # A problem plus 「已更新」 contradicts itself in the daily report.
            return False
        sleep(poll_s)
    shot = scr.shot if scr is not None else None
    _note(problems, f"终末地：更新后 15 分钟没走到标题画面，中继不再等（最后一屏截图 {shot}）")
    kill("Endfield.exe", "Games.exe")
    return False


def update_endfield(desk: Desktop, game: Path, launcher: Path, *,
                    budget_s: float = 2400, poll_s: float = 30,
                    problems: list[str] | None = None, sleep=time.sleep,
                    fetch_latest=None, fetch_launcher_latest=None) -> str:
    """启动、下载、静默切版和预热共用一次时间预算。未确认时留窗，交原有补跑路径。"""
    deadline = time.monotonic() + budget_s

    class OutOfTime(Exception):
        pass

    def pause(seconds):
        nonlocal budget_s
        left = min(budget_s, deadline - time.monotonic())
        if left <= 0:
            raise OutOfTime
        if seconds:
            sleep(min(seconds, left))
        budget_s -= seconds
        if budget_s <= 0 or time.monotonic() >= deadline:
            raise OutOfTime

    try:
        if budget_s <= 0:
            raise OutOfTime
        needs, local, remote = endfield_needs_update(
            game, launcher, fetch_latest=fetch_latest, fetch_launcher_latest=fetch_launcher_latest)
        if needs is False:
            log.info("游戏更新：终末地官方版本预检已是最新（%s），跳过拉起启动器", local)
            return ""
        if deadline - time.monotonic() <= 25:
            raise OutOfTime
        target = remote.removeprefix("启动器 ") if remote.startswith("启动器 ") else ""
        return _drive_endfield(desk, launcher, target, poll_s, problems, pause)
    except OutOfTime:
        _note(problems, "终末地：本轮时间已用尽，没等到「开始游戏」或标题画面，保留现场下次确认")
        return ""


def _drive_endfield(desk, launcher, target, poll_s, problems, pause):
    previous = read_endfield_launcher_version(launcher) if not target else ""
    kill("Endfield.exe")
    if not _spawn(launcher):
        _note(problems, "终末地：启动器没能在桌面会话里起来")
        return ""
    wait_at = time.monotonic()
    delay = 25
    missing = respawns = unknown = 0
    confirms = {"launcher": 0, "space": 0}
    seen_err = set()
    game_update = launcher_update = False
    first = True
    waiting = 0
    while True:
        pause(delay)
        scr = _read_quiet(desk, "Games", wait_at=wait_at, seen_err=seen_err)
        _launcher_note(desk, "终末地", "first" if first else "wait", scr, _EF_BUSY, ("开始游戏",), _EF_SPACE_WORDS)
        first = False
        state = _launcher_state(scr)
        pause(0)
        delay = max(0.1, poll_s)
        missing = missing + 1 if scr.focus_missing else 0
        if state in ("unread", "unknown"):
            unknown += 1
            if not (game_update or launcher_update) and unknown >= 3:
                why = ("没找到启动器窗口（Games）" if scr.focus_missing else
                       _unread(scr) or f"启动器画面没读到按钮：{scr.dump(12)}")
                _note(problems, f"终末地：{why}，启动器没关（截图 {scr.shot}）")
                return ""
            if missing >= _EF_MISSING_RESPAWN and respawns < _EF_RESPAWN_TRIES:
                respawns += 1
                missing = 0
                log.info("游戏更新：尝试拉回启动器（第 %d 次，拉起结果 %s）", respawns, _spawn(launcher))
            delay = min(5, delay) if not (game_update or launcher_update) else delay
            continue
        unknown = 0
        if state in confirms:
            if confirms[state] >= _EF_CONFIRM_TRIES:
                label = "启动器自更新弹窗" if state == "launcher" else "系统提示"
                _note(problems, f"终末地：{label}尝试 {_EF_CONFIRM_TRIES} 次后仍在，启动器没关（截图 {scr.shot}）")
                return ""
            confirms[state] += 1
            how = _confirm_space(desk, scr, launcher=state == "launcher")
            if state == "space":
                game_update = True
            else:
                launcher_update = True
            log.info("游戏更新：终末地启动器弹窗 %s，%s", state, how or "未命中，等下一屏")
        elif state == "busy":
            game_update = game_update or not (launcher_update or target)
        elif state == "update":
            if not game_update:
                if not _click_uia_first(desk, "更新游戏", "Games")[0]:
                    _note(problems, f"终末地：点「更新游戏」没点上，启动器没关（截图 {scr.shot}）")
                    return ""
                game_update = True
        if state != "ready":
            continue
        if target or launcher_update:
            # 后台切版仍可能显示旧窗的开始按钮；接口不可用时，至少要看到新版本落地。
            current = read_endfield_launcher_version(launcher)
            installed = current == target if target else current and current != previous
            if not installed:
                if waiting >= 120:
                    _note(problems, f"终末地：鹰角启动器未确认装好 {target or '新版'}，启动器没关（截图 {scr.shot}）")
                    return ""
                delay = min(10, delay, 120 - waiting)
                waiting += delay
                continue
        if not game_update:
            kill("Games.exe")
            return "终末地 鹰角启动器已自更新" if target or launcher_update else ""
        break
    # Installed. Start the game once so 「资源初始化」 and shader compilation are done
    # before the next round.
    if not _click_uia_first(desk, "开始游戏", "Games")[0]:
        # Said in the returned sentence, not as a problem: the update is installed,
        # and a problem would make _prepare_until_ready redo the update, which would
        # then read 「开始游戏」 as "no update needed".
        log.warning("游戏更新：终末地装完了，但「开始游戏」没点上，没预热（截图 %s）", scr.shot)
        kill("Games.exe")
        return "终末地 客户端已通过启动器更新，但「开始游戏」没点上，没预热，早班第一轮会卡在资源初始化"
    pause(90)
    if not _wait_endfield_title(desk, launcher, poll_s=max(.1, poll_s), problems=problems, sleep=pause):
        return ""
    kill("Endfield.exe", "Games.exe")
    return "终末地 客户端已通过启动器更新"


# ─────────────── "reached the title screen" ───────────────
# The title-screen string, read from screenshots of the game. Readiness is only
# ever this string on screen, never inferred from elapsed time.
READY_WORDS = {
    "终末地": ("点击任意位置继续",),
}


def _store(state_dir):
    from ark_relay.core.statestore import StateStore  # noqa: PLC0415 - avoid an import cycle
    return StateStore(state_dir)


__all__ = ['READY_WORDS', 'SPMED_NODE', 'SPMED_NODES', 'SPMED_NODE_V232', 'boot_check', 'clear_pending', 'endfield_paths', 'heal_essence_scaling_race', 'in_maintenance', 'last_run_ok', 'log', 'mark_pending', 'mark_run', 'needs_rerun', 'off', 'pending', 'rerun_verdict', 'restore_queue_skips_new_day', 'restore_skips', 'run_deferred', 'save_windows', 'should_run', 'skips', 'spmed_check', 'spmed_shape', 'stopped_today', 'update_endfield', 'windows']
