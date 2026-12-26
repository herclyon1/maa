"""Config paths and fields: flatten / dig into / build nested config, and say a field change in plain words.

Pure helpers shared by the command gates in commands.py; no I/O, no AUTO-MAS calls.
"""
from __future__ import annotations

import logging
import os
import re
import threading
from typing import Any, Callable
from ark_relay.core import config as names, texts, mastercfg as masuser
from datetime import datetime
from pathlib import Path
from ark_relay.core.config import SERVER_TZ, atomic_write_text, backup_file
from ark_relay.features import hardlock
from ark_relay.features.redbutton import _mas, mas_post, ESTOP_LAST, ESTOP_WINDOWS_FILE, estop, estop_label, estop_windows

# Config field -> plain words. The push is read by a person on a phone, and
# something like `/59da8762-8fa7-.../Game/WaitTime` means nothing at all to
# the person reading it.
_FIELD_LABELS = {
    "Stage": "刷取关卡",
    "stage": "刷取关卡",
    "MedicineNumb": "理智药上限",
    "medicine_numb": "理智药上限",
    "WaitTime": "终末地启动后等待",
    "wait_time": "终末地启动后等待",
    "Annihilation": "剿灭",
    "annihilation": "剿灭",
    "TimeEnabled": "队列定时",
    "Enabled": "启用",
    "enabled": "启用",
    "RunTimesLimit": "失败重试上限",
    "run_times_limit": "失败重试上限",
    "StageMode": "选关模式",
    "stage_mode": "选关模式",
}
_FIELD_UNITS = {"WaitTime": " 秒", "wait_time": " 秒", "MedicineNumb": " 个", "medicine_numb": " 个"}


def _humanize(path: str, before: Any, after: Any) -> str:
    """'/x/Game/WaitTime', 60, 120 -> '终末地启动后等待：60 秒 → 120 秒'"""
    field = path.rsplit("/", 1)[-1]
    label = _FIELD_LABELS.get(field, field)
    unit = _FIELD_UNITS.get(field, "")
    fmt = lambda v: f"{v}{unit}" if not isinstance(v, bool) else ("开" if v else "关")  # noqa: E731
    return f"{label}：{fmt(before)} → {fmt(after)}"


def _flatten(obj: Any, path: str = "") -> dict[str, Any]:
    out: dict[str, Any] = {}
    if isinstance(obj, dict):
        for k, v in obj.items():
            out.update(_flatten(v, f"{path}/{k}"))
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            out.update(_flatten(v, f"{path}[{i}]"))
    else:
        out[path] = obj
    return out


def _dig(obj: dict, path: str):
    cur = obj
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            raise KeyError(path)
        cur = cur[part]
    return cur


def _nest(path: str, value) -> dict:
    out: dict = {}
    cur = out
    parts = path.split(".")
    for part in parts[:-1]:
        cur[part] = {}
        cur = cur[part]
    cur[parts[-1]] = value
    return out


# Config-field helpers, the AUTO-MAS client and the red button live in sibling
# modules. Names other code reaches as `commands.<name>` are re-exported here:
# mas_post (snapshot.py), the estop names (boot_stages.py, alarm/handle.py,
# alarm/records.py). `_mas` is bound here on
# purpose: the functions below read this module's `_mas`, so a test that
# replaces `commands._mas` fakes the backend for them.


log = logging.getLogger("ark.commands")

# Public names: this module's own plus the re-exported ones above.

# ---------- gate ① : the whitelist ----------

# Actions that only change what happens next, and undo themselves.
# `monthcard` only writes the relay's own record of the user's monthly-card purchases
# (monthcard.py), no script config, so it needs no confirmation either.
REVERSIBLE = {"skip_today", "unskip_today", "debug_mode", "alarm_hold", "skip_shutdown", "weekly_boss", "weekly_boss_plan",
              "echo_farm_stop", "echo_farm_until", "tacet_shots", "monthcard"}

# Actions that change configuration (AUTO-MAS through its API while the backend
# is up, otherwise its config file; or a script's master copy / relay state).
MUTATING = {"set_stage", "set_medicine", "set_wait_time",
            "set_config", "set_master", "run_now", "echo_farm"}

ALLOWED = REVERSIBLE | MUTATING

# Stage codes look like TO-5 / CE-6 / 1-7 / LS-6 / PR-A-1..PR-D-2 / 12-17-HARD / DS-EX-8.
# Refuse anything else outright rather than trusting a model not to invent one.
_STAGE_RE = re.compile(
    r"^(?:[A-Za-z0-9]{1,4}-[A-Za-z0-9]{1,3}|PR-[ABCD]-[12]|[A-Za-z]{2,4}-(?:EX|MO|TR|S)-\d{1,2}|[A-Za-z0-9]{1,4}-\d{1,2}-(?:HARD|NORMAL))$",
    re.I,
)


_CFG_OVERRIDE = threading.local()


def _state_dir() -> Path:
    """The relay's state dir, as _skip_today / _weekly_boss read it."""
    return Path(v) if (v := getattr(_CFG_OVERRIDE, "state_dir", None)) else Path(os.environ.get("ARK_STATE_DIR", "./ark-state"))


def _automas_dir() -> "str | None":
    return str(v) if (v := getattr(_CFG_OVERRIDE, "automas_dir", None)) else os.environ.get("ARK_AUTOMAS_DIR")


def _cfg():
    """The relay's Config for the commands that need more than the two paths: the one
    apply_for_cfg was handed, else one built from the environment."""
    if (cfg := getattr(_CFG_OVERRIDE, "cfg", None)) is not None:
        return cfg
    from ark_relay.core.config import Config  # noqa: PLC0415
    return Config()


# ---------- gate ③ : safe write ----------

def _safe_rewrite(path: Path, mutate: Callable[[str], str],
                  expect_changed: int) -> tuple[bool, str]:
    """Back up, edit, validate, diff scripts.yaml. Roll back unless exactly as expected."""
    if not path.exists():
        return False, f"配置文件不存在: {path}"
    # 以 newline="" 读取，完整保留 Windows 配置文件原有的 CRLF 换行符，避免落盘时清零 CRLF
    with path.open("r", encoding="utf-8", newline="") as fh:
        original = fh.read()
    try:
        before = masuser.loads(original.lstrip("\ufeff"))
    except ValueError as exc:
        return False, f"原文件已经不是合法 YAML，拒绝改动: {exc}"

    try:
        updated = mutate(original)
    except Exception as exc:  # noqa: BLE001 - a failed edit must not touch disk
        return False, f"生成改动失败: {exc}"

    try:
        after = masuser.loads(updated.lstrip("\ufeff"))
    except ValueError as exc:
        return False, f"改动后 YAML 非法，已放弃: {exc}"

    a, b = _flatten(before), _flatten(after)
    added, removed = set(b) - set(a), set(a) - set(b)
    changed = {k: (a[k], b[k]) for k in a.keys() & b.keys() if a[k] != b[k]}
    # Setting a value to what it already is must read as success, not as the
    # guard tripping - a re-sent batch (or the operator repeating the current
    # stage) is fine, and "diff 不符预期" for it is indistinguishable from a
    # real corruption catch.
    if not (added or removed or changed):
        return True, "已经是这个状态，无需改动"
    if added or removed or len(changed) != expect_changed:
        return False, (
            f"改动的地方和预期不符，已放弃："
            f"新增 {len(added)}、删除 {len(removed)}、改动 {len(changed)}"
            f"（预期改动 {expect_changed}、新增 0、删除 0）"
        )

    try:
        backup_file(path, "phone", _state_dir())
    except OSError as exc:
        return False, f"备份 {path.name} 失败，没改: {exc}"
    try:
        atomic_write_text(path, updated, newline="")
    except OSError as exc:
        # atomic_write_text replaces the file only once the new text is fully written.
        return False, f"写入失败，原文件没动: {exc}"

    detail = "；".join(_humanize(k, x, y) for k, (x, y) in sorted(changed.items()))
    return True, detail


def _native_path(raw: str, kind: str, path: str, *, user: bool) -> tuple:
    """The key path, from the top of scripts.yaml ({order, data}), of `path` ("Stage.Stage",
    "Game.WaitTime") in the one script of `kind` ("MAA", "MaaEnd": mastercfg.TYPE_KIND) - in
    its user (mastercfg.pick, the same one the backend path writes) when `user`. Raises
    ValueError when there is not exactly one such script or it has no user."""
    doc = masuser.loads(raw.lstrip("\ufeff"))
    hits = [(e, n) for e, n in masuser.iter_nodes(doc) if masuser.TYPE_KIND.get(str(e.get("type"))) == kind]
    if len(hits) != 1:
        raise ValueError(f"scripts.yaml 里 {kind} 脚本有 {len(hits)} 个，预期恰好 1 个")
    entry, node = hits[0]
    keys: tuple = ("data", str(entry.get("uid")))
    target_node = node
    if user:
        got = masuser.pick(masuser.script_users(entry, node))
        if got is None:
            raise ValueError(f"{kind} 脚本下面没有账号")
        ukey = masuser.users_key(entry, node) or masuser.USERS_KEY_OF[str(entry.get("type"))]
        keys += (ukey, "data", got[0])
        target_node = got[1]
        resolved = masuser.resolve(target_node, path)
    else:
        resolved = masuser.resolve_native_path(target_node, path)
    return keys + tuple(resolved.split("."))


# ---------- the actions ----------

# The stage items of an MAA user that AUTO-MAS hands to MAA's Fight task: Stage.*, and the
# phone's Info.* names for them (masuser.resolve writes those to Stage.*): both are gated.
_STAGE_PATHS = (
    "Info.Stage", "Info.Stage_1", "Info.Stage_2", "Info.Stage_3",
    "Stage.Stage", "Stage.Stage_1", "Stage.Stage_2", "Stage.Stage_3",
    "stage.stage", "stage.stage_1", "stage.stage_2", "stage.stage_3",
)


def _stage_refusal(stage: str) -> str:
    """Why `stage` is refused, '' when it is not: MAA has no navigation for it.

    A stage MAA cannot navigate to stops the MAA run at its first task
    (stagegate.py has the asst.log lines). Only a definite "no" refuses; task
    files that cannot be read never block a setting.
    """
    from ark_relay.features import stagegate  # noqa: PLC0415
    try:
        maa_dir = _cfg().maa_dir
    except Exception as exc:  # noqa: BLE001 - fail closed: no MAA folder, no setting
        log.debug("关卡门：读不出 MAA 的安装位置（%s: %s），%s 没改", type(exc).__name__, exc, stage)
        log.warning("关卡门：读不出 MAA 的安装位置，关卡设置未改", exc_info=True)
        return texts.stage_refused(stage, "读不出 MAA 的安装位置，走不走得到没法确认")
    try:
        stagegate.ensure_sidestory_stage_task(stage, maa_dir)
    except Exception as exc:  # noqa: BLE001 - auto-heal failure falls through to check
        log.debug("关卡门：补写活动关导航失败（%s）：%s: %s", stage, type(exc).__name__, exc)
        log.warning("关卡门：补写活动关导航失败", exc_info=True)
    problems: list = []
    verdict, why = stagegate.check(stage, maa_dir, problems)
    if verdict == stagegate.NO:
        return texts.stage_refused(stage, why)
    if verdict == stagegate.UNKNOWN and (problems or not maa_dir):
        # The task files could not be read (or MAA's folder is not known): fail closed.
        log.debug("关卡门：%s，%s 没改", "；".join(problems) or why, stage)
        log.warning("关卡门：MAA 关卡资料读不出来，关卡设置未改")
        return texts.stage_refused(stage, f"MAA 的关卡资料读不了（{why}），走不走得到没法确认")
    return ""


def _default_medicine_for_stage(stage: str) -> int | None:
    """切活动关默认无限吃理智药（999），切 1-7 默认不吃（0），其余常规关不改。"""
    from ark_relay.features import ak_activity  # noqa: PLC0415
    code = str(stage or "").strip().upper()
    if code == "1-7":
        return 0
    if ak_activity.is_candidate_event_stage(code):
        return 999
    return None


def _apply_set_stage(cmd: dict) -> tuple[bool, str]:
    ok, msg = _set_stage(cmd.get("value", ""))
    if not ok or cmd.get("keep_medicine"):
        return ok, msg
    if (med := _default_medicine_for_stage(cmd.get("value", ""))) is None:
        return ok, msg
    m_ok, m_msg = _set_medicine(med)
    if m_ok:
        return True, f"{msg}；{m_msg}"
    return True, f"{msg}（默认理智药改 {med} 失败：{m_msg}）"


def _set_stage(value: str) -> tuple[bool, str]:
    stage = str(value).strip().upper()
    if not _STAGE_RE.match(stage):
        return False, f"关卡格式不合法: {value!r}（应形如 TO-5 / CE-6 / 1-7）"
    if why := _stage_refusal(stage):
        return False, why
    return _backend_or_file("MAA", "Stage.Stage", stage, user=True)


def _backend_or_file(kind: str, path: str, value: Any, *, user: bool) -> tuple[bool, str]:
    """`path` of the `kind` script (its user when `user`) set to `value`, through the backend
    while it answers. Why the backend comes first: while AUTO-MAS runs it never re-reads
    ScriptConfig.json and writes its in-memory copy back over any edit. The file is
    edited only when it is down."""
    scripts, why = _backend_scripts()
    if why:
        return False, why
    if scripts is not None:
        return _user_item_report(kind, path, value) if user else _script_item_via_api(scripts, kind, path, value)
    if not (root := _automas_dir()):
        raise RuntimeError("ARK_AUTOMAS_DIR 未设置")
    return _safe_rewrite(Path(root) / "config" / masuser.SCRIPTS,
                         lambda raw: masuser.set_scalar(raw, _native_path(raw, kind, path, user=user), value),
                         expect_changed=1)


def _set_medicine(value: Any) -> tuple[bool, str]:
    try:
        if isinstance(value, (bool, float)):
            raise TypeError
        n = int(value)
    except (TypeError, ValueError):
        return False, f"理智药数量不是整数: {value!r}"
    if not 0 <= n <= 999:
        return False, f"理智药数量超出范围 0–999: {n}"
    return _backend_or_file("MAA", "Stage.MedicineNumb", n, user=True)


def _set_wait_time(value: Any) -> tuple[bool, str]:
    """MaaEnd's "seconds to wait after the game starts" - the one and only
    Game/WaitTime in ScriptConfig.

    Why this knob exists here: on a fresh boot the game recreates its window
    during first startup, and a MaaEnd that connects before that grabs the
    early handle and dies within seconds (docs/PITFALLS.md). Waiting past the
    recreation window avoids it.
    """
    try:
        if isinstance(value, (bool, float)):
            raise TypeError
        n = int(value)
    except (TypeError, ValueError):
        return False, f"等待秒数不是整数: {value!r}"
    if not 60 <= n <= 600:
        return False, f"等待秒数超出范围 60–600: {n}（AUTO-MAS 最小值就是 60，写小了会被它改回去）"
    # WaitTime is a script-level key (MaaEnd's top-level keys are Game/Info/Run),
    # so it goes through /api/scripts/update rather than the per-user endpoint
    # _set_config uses.
    return _backend_or_file("MaaEnd", "Game.WaitTime", n, user=False)


def _script_named(scripts: dict, script: str) -> "str | None":
    """The id of the script named `script` (case ignored) in `/api/scripts/get` data, else None."""
    return next((sid for sid, sc in scripts.items() if isinstance(sc, dict)
                 and masuser.script_name(sc).lower() == script.lower()), None)


def _find_user(script: str) -> "tuple[str, str, dict]":
    """Find (scriptId, userId, current user config) by script name."""
    sid = _script_id(script)
    if (got := masuser.pick(_mas("/api/scripts/user/get", {"scriptId": sid}).get("data") or {})) is None:
        raise KeyError(f"脚本「{script}」下面没有用户")
    return sid, got[0], got[1]


def _backend_scripts() -> "tuple[dict | None, str]":
    """(the backend's `/api/scripts/get` reply, failure text).

    (reply, "") - the backend is up; (None, "") - it refused the connection
    (annihilation._backend_unreachable), so editing the file is safe; (None, why) -
    something is there but did not answer properly (timeout, HTTP error, bad JSON).

    This alone decides API or file. It cannot be `_set_config` itself: its
    `_find_user` failure (backend down included) comes back as 「找不到脚本或用户」
    and would never reach the file path. Only a refused connection means "down":
    a timeout can come from a live AUTO-MAS, which would overwrite a file edit
    from its memory after the phone had been told success.
    """
    from ark_relay.features.annihilation import _backend_unreachable  # noqa: PLC0415 - annihilation imports this module
    try:
        return _mas("/api/scripts/get", timeout=5), ""
    except Exception as exc:  # noqa: BLE001
        if _backend_unreachable(exc):
            return None, ""
        return None, (f"调度程序没应答，没改（{type(exc).__name__}: {exc}）；"
                      "它开着时改文件，会被它用自己记着的那份盖回去")


def _api_write_verify(target: dict, script: str, path: str, value: Any,
                      update_ep: str, update_body: dict, read_back: Callable[[], dict],
                      mismatch_fmt: Callable[[Any], str]) -> "tuple[str, Any, Any]":
    """Read before, update via AUTO-MAS API (checking HTTP-200 failure `code`), read back & verify."""
    try:
        before = _dig(target, path)
    except KeyError:
        return f"「{script}」里没有 {path} 这一项，已拒绝（设置里本来没有它，中继不会自己新建）", None, None
    if before == value:
        return "", before, before
    try:
        resp = _mas(update_ep, update_body)
    except Exception as exc:  # noqa: BLE001
        return f"写入失败: {exc}", before, None
    if isinstance(resp, dict) and "code" in resp and resp.get("code") != 200:
        return f"调度程序没有接受这次修改：{resp.get('message') or ('返回码 ' + str(resp.get('code')))}", before, None
    try:
        now = _dig(read_back(), path)
    except Exception as exc:  # noqa: BLE001
        return f"写进去了，但读出来核对时失败，没法确认: {exc}", before, None
    return (mismatch_fmt(now), before, now) if now != value else ("", before, now)


def _user_item_via_api(script: str, path: str, value: Any) -> "tuple[str, Any, Any]":
    """Write one per-user item through the backend and read it back.

    Returns (failure text, value before, value now); an empty failure text is
    success, and `before == value` means nothing needed writing.
    """
    try:
        sid, uid, user = _find_user(script)
    except Exception as exc:  # noqa: BLE001
        return f"找不到脚本或用户: {exc}", None, None
    # The phone names the stage items Info.Stage / MedicineNumb / Annihilation ...; AUTO-MAS
    # keeps them under Stage or Task (masuser.MOVED) and refuses the Info path.
    path = masuser.resolve(user, path)
    return _api_write_verify(
        user, script, path, value, "/api/scripts/user/update",
        {"scriptId": sid, "userId": uid, "data": _nest(path, value)},
        lambda: _mas("/api/scripts/user/get", {"scriptId": sid})["data"][uid],
        lambda now: f"写了但没生效：{script} 的 {path} 现在是 {now!r}，不是 {value!r}",
    )


def _user_item_report(script: str, path: str, value: Any) -> tuple[bool, str]:
    """_user_item_via_api, reported the way the file path reports it."""
    failed, before, now = _user_item_via_api(script, path, value)
    if failed:
        return False, failed
    return (True, "已经是这个状态，无需改动") if before == value else (True, _humanize("/" + path.replace(".", "/"), before, now) + "（调度程序已确认）")


def _script_item_via_api(reply: Any, script: str, path: str,
                         value: Any) -> tuple[bool, str]:
    """Write one script-level item (not a user's) through the backend, read it back.

    `reply` is the `/api/scripts/get` answer the probe already fetched. The
    update sends only this one leaf: AUTO-MAS's ConfigBase.update
    (app/models/ConfigBase.py:1110) merges per group, so the rest of the group
    stays as it is.
    """
    scripts = reply.get("data") if isinstance(reply, dict) else None
    if not isinstance(scripts, dict):
        return False, "调度程序给的脚本列表读不懂，没有改"
    if (sid := _script_named(scripts, script)) is None:
        return False, f"没有叫「{script}」的脚本"
    native_path = masuser.resolve_native_path(scripts[sid], path)
    failed, before, now = _api_write_verify(
        scripts[sid], script, native_path, value, "/api/scripts/update",
        {"scriptId": sid, "data": _nest(native_path, value)},
        lambda: _mas("/api/scripts/get")["data"][sid],
        lambda n: f"写了但没生效：现在是 {n}",
    )
    if failed:
        return False, failed
    if before == value:
        return True, "已经是这个状态，无需改动"
    log.info("%s %s=%r via backend, read back", script, native_path, now)
    return True, _humanize("/" + native_path.replace(".", "/"), before, now) + "（调度程序已确认）"


def _set_config(cmd: dict) -> tuple[bool, str]:
    """Change any single config item. Every setting on the phone goes through this.

Three things are mandatory here and none may be skipped:
      * read the **current value** before changing it, so the report says
        "A -> B" rather than just B;
      * the path must actually exist in the current config, and is refused if it
        does not - no inventing fields out of thin air;
      * **read back and verify** after writing, checking whether that key really
        holds that value now.
    All three live in `_user_item_via_api` (shared with set_stage /
    set_medicine), which also refuses when the update reply carries a failure
    `code` in its body.
    """
    script, path = str(cmd.get("script") or "").strip(), str(cmd.get("path") or "").strip()
    if not script or not path:
        return False, "set_config 需要 script 和 path"
    if "value" not in cmd:
        return False, "set_config 需要 value"
    value = cmd["value"]
    is_maa = script.lower() == "maa"
    if automas := _automas_dir():
        from ark_relay.core import plan  # noqa: PLC0415
        for s in plan._scripts(Path(automas) / "config").values():
            if str(s.get("name") or "").lower() == script.lower():
                is_maa = s.get("kind") == "MAA"
                break
    # Same gate as _set_stage: the phone's stage picker writes Info.Stage / Stage.Stage through here.
    if is_maa and path in _STAGE_PATHS and isinstance(value, str) and value.strip() not in ("-", ""):
        if why := _stage_refusal("" if value.strip() == "*" else value.strip()):
            return False, why
    is_fight = is_maa and (
        path in ("IfFight", "if_fight")
        or path.endswith(".IfFight")
        or path.endswith(".if_fight")
    )
    restore_day = str(cmd.get("restore_after_day") or "").strip() if is_fight and value is False else ""
    if restore_day:
        try:
            datetime.strptime(restore_day, "%Y-%m-%d")
        except ValueError as exc:
            return False, f"restore_after_day 日期格式不对（应为 YYYY-MM-DD）：{exc}"
    failed, before, now = _user_item_via_api(script, path, value)
    if failed:
        return False, failed
    note = ""
    if is_fight:
        from ark_relay.features import modes  # noqa: PLC0415
        if value is False and restore_day:
            modes.set_maa_fight_restore_after(_state_dir(), restore_day)
            note = f"（将于 {restore_day} 次日自动恢复开启）"
        elif value is True:
            modes.clear_maa_fight_restore_after(_state_dir())
    if before == value:
        return True, f"{script} 的 {path} 本来就是 {value!r}，没有改动{note}"
    return True, f"{script} 的 {path}：{before!r} → {now!r}{note}"


def _set_master(cmd: dict) -> tuple[bool, str]:
    """Change the script's own config (the master copy).

    Endfield and Wuthering Waves have 「快速配置」 turned off, so those fields in
    the MAS user config are never pushed down at all (evidence at the top of the
    mastercfg module). On the phone, those two sections edit the master copy,
    not MAS.
    """
    from ark_relay.core import engine as engine_mod, mastercfg  # noqa: PLC0415
    game, path = str(cmd.get("game") or "").strip(), str(cmd.get("path") or "").strip()
    if not game or not path or "value" not in cmd:
        return False, "set_master 需要 game、path 和 value"
    if not (automas := _automas_dir()):
        return False, "ARK_AUTOMAS_DIR 未设置"
    if engine_mod.script_config_open():
        return False, "AUTO-MAS 正在「设置脚本」，现在改设置会在关窗时被覆盖，请先关掉设置脚本再改"
    writers = {
        "MaaEnd": lambda: mastercfg.write_maaend(automas, _cfg().maaend_dir, path, cmd["value"]),
        "OK-WW": lambda: mastercfg.write_okww(automas, path, cmd["value"], _cfg().okww_dir),
        "MAA": lambda: mastercfg.write_maa(automas, path, cmd["value"]),
    }
    if game not in writers:
        return False, f"不认识的游戏 {game!r}"
    if game == "MaaEnd":
        # 补跑 / 基质补刷临时改过的母本还没改回时先改回：改回是按改之前的快照整份放回开关和顺序，
        # 不先改回，这次改的开关会在那一下被悄悄冲掉（masterhold.restore 改不回就不写，说原因）
        from ark_relay.features import masterhold  # noqa: PLC0415
        if why := masterhold.restore(_cfg())[1]:
            return False, f"终末地母本被中继临时改过、没能先改回（{why}），这次没改"
    try:
        ok, msg = writers[game]()
    except Exception as exc:  # noqa: BLE001
        return False, f"写母本失败: {type(exc).__name__}: {exc}"
    if ok and game == "OK-WW" and cmd.get("clear_stamina_locks"):
        from ark_relay.core import config as _cfg_mod  # noqa: PLC0415
        cleared: list[str] = []
        for raw_p, label in (
            (_cfg_mod.NO_TACET_FARM_FLAG, "禁刷无音区开关"),
            (_cfg_mod.BOSS_MATERIAL_FILE, "强敌突破材料专刷"),
        ):
            fp = Path(raw_p)
            if fp.exists():
                try:
                    fp.unlink()
                    if fp.exists():
                        return False, f"{msg}；但清除{label}失败（文件仍在）"
                    cleared.append(label)
                except OSError as exc:
                    return False, f"{msg}；但清除{label}失败：{type(exc).__name__}"
        if cleared:
            msg = f"{msg}（已解除{'、'.join(cleared)}）"
    return ok, msg


def mas_up() -> bool:
    """Whether the AUTO-MAS backend API is alive."""
    try:
        _mas("/api/queue/get", timeout=5)
        return True
    except Exception:  # noqa: BLE001
        return False


def _queue_id(queue: str) -> str:
    for qid, q in _mas("/api/queue/get")["data"].items():
        if str((q.get("Info") or {}).get("Name") or "") == queue:
            return qid
    raise KeyError(f"没有叫「{queue}」的队列")


def _script_id(script: str) -> str:
    if (sid := _script_named(_mas("/api/scripts/get")["data"], script)) is None:
        raise KeyError(f"没有叫「{script}」的脚本")
    return sid


# The weekday words a queue item's Schedule.Days takes: AUTO-MAS
# app/models/schema.py QueueItem_Schedule.Days (a Literal of these seven) and
# config.py QueueItem.Schedule_Days (default: all of them, calendar.day_name).
WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


def _item_days(item: dict) -> list[str]:
    """The item's Schedule.Days; an item that never set it runs every day (AUTO-MAS's default)."""
    days = (item.get("Schedule") or {}).get("Days")
    return [d for d in days if d in WEEKDAYS] if isinstance(days, list) else list(WEEKDAYS)


def _queue_item(qid: str, uid: str = "", sid: str = "") -> tuple[str | None, int, dict]:
    """(item uid, position, item) by item uid, else by script id; (None, -1, {}) when absent."""
    items = _mas("/api/queue/item/get", {"queueId": qid})
    order = [i["uid"] for i in items.get("index") or []]
    data = items.get("data") or {}
    if uid and uid in order:
        return uid, order.index(uid), data.get(uid) or {}
    for pos, u in enumerate(order):
        if ((data.get(u) or {}).get("Info") or {}).get("ScriptId") == sid:
            return u, pos, data.get(u) or {}
    return None, -1, {}


def _write_item_days(qid: str, uid: str, days: list[str]) -> None:
    """Write one item's Schedule.Days. Only Schedule is sent, so AUTO-MAS's
    running-queue guard (Config.update_queue_item, which checks only an Info
    change) does not refuse it and no other field is touched."""
    r = _mas("/api/queue/item/update", {"queueId": qid, "queueItemId": uid,
                                        "data": {"Schedule": {"Days": days}}})
    if str(r.get("status")) != "success":
        raise RuntimeError(f"调度程序拒绝改运行日：{r.get('message')}")


class SkipError(RuntimeError):
    """A today-only skip that failed after a Schedule.Days write may have gone out.

    `recs` are the undo records of the items that may have changed (those
    already skipped, and the one that failed); the caller keeps them
    (gameupdate._add_skip) so the weekday is put back like any other skip,
    instead of staying removed for good. str() is the failure text alone.
    """

    def __init__(self, msg: str, recs: list[dict]):
        super().__init__(msg)
        self.recs = recs


def skip_script_in_queue(queue: str, script: str, uid: str = "") -> dict | None:
    """Skip one script in a queue for today only; returns the record needed to undo it.

This skips one item: the one with id `uid`, else the first item of the
    script. skip_script_all_items skips every item of the script in the queue.
    """
    qid, sid = _queue_id(queue), _script_id(script)
    uid, pos, item = _queue_item(qid, uid=uid, sid=sid)
    if uid is None:
        return None
    now = datetime.now(tz=SERVER_TZ)
    today = WEEKDAYS[now.weekday()]
    days = _item_days(item)
    if today not in days:
        log.info("队列「%s」里的 %s 今天本来就不跑（运行日 %s），不用跳过", queue, script, "、".join(days) or "无")
        return None
    run_days = [d for d in days if d != today]
    # The record is made before the write: once the write is sent, a failure
    # (a read-back that times out, a write whose reply is lost) may leave the
    # weekday removed, and only this record puts it back. Restoring an item
    # that did not change is a no-op (restore_script_in_queue compares first).
    rec = {"queue": queue, "queueId": qid, "queueItemId": uid, "script": script, "scriptId": sid,
           "position": pos, "day": now.strftime("%Y-%m-%d"), "days": days}
    try:
        _write_item_days(qid, uid, run_days)
        _, _, back = _queue_item(qid, uid=uid)
    except Exception as exc:  # re-raised with the record attached
        raise SkipError(str(exc), [rec]) from exc
    if today in _item_days(back):
        raise SkipError(f"跳不掉：改了运行日之后读回来，{today} 还在里面", [rec])
    log.info("队列「%s」今天跳过 %s（第 %d 项，运行日去掉 %s）", queue, script, pos + 1, today)
    return rec


def skip_script_all_items(queue: str, script: str) -> list[dict]:
    """Skip, for today only, every item of `script` in `queue`; one record per item.

    A script can sit in a queue more than once (two items with the same
    ScriptId); skipping only the first would leave the others running today.
    Items that already leave today out are not touched and get no record, for
    the reason given in skip_script_in_queue. A failure on any item raises
    SkipError carrying the records of the items already changed and of the
    failed one, so the caller can keep them.
    """
    qid, sid = _queue_id(queue), _script_id(script)
    items = _mas("/api/queue/item/get", {"queueId": qid})
    data = items.get("data") or {}
    uids = [i["uid"] for i in items.get("index") or []
            if ((data.get(i["uid"]) or {}).get("Info") or {}).get("ScriptId") == sid]
    recs: list[dict] = []
    for uid in uids:
        try:
            rec = skip_script_in_queue(queue, script, uid=uid)
        except Exception as exc:
            raise SkipError(str(exc), recs + list(getattr(exc, "recs", []))) from exc
        if rec:
            recs.append(rec)
    return recs


def restore_script_in_queue(rec: dict) -> bool:
    """Write back the run days the skip_script_in_queue record saved, and read them back."""
    if not isinstance(rec.get("days"), list):
        # Every skip record carries the run days it took out (skip_script_in_queue); one
        # without them cannot be put back. Said, and dropped rather than retried each tick.
        log.warning("队列「%s」里 %s 的跳过记录没有原来的运行日，没法改回，这条记录丢掉；请在调度程序里核对它的运行日",
                    rec.get("queue"), rec.get("script"))
        return True
    qid, want = rec["queueId"], list(rec["days"])
    uid, _, item = _queue_item(qid, uid=str(rec.get("queueItemId") or ""), sid=str(rec.get("scriptId") or ""))
    if uid is None:
        log.warning("队列「%s」里找不到 %s 这一项了，没法改回它的运行日，在它回到队列之前这个队列不会跑它",
                    rec["queue"], rec["script"])
        return False
    if _item_days(item) != want:
        _write_item_days(qid, uid, want)
        _, _, item = _queue_item(qid, uid=uid)
    ok = _item_days(item) == want
    if ok:
        log.info("队列「%s」已把 %s 的运行日改回 %s", rec["queue"], rec["script"], "、".join(want))
    else:
        # A WARNING, so it reaches the group (errwatch): until it is back, that game
        # does not run in this queue on that weekday. The caller keeps the record and retries.
        log.warning("队列「%s」没能把 %s 的运行日改回去（改了之后读回来还是 %s），在改回之前这个队列那天不会跑它，中继会再试",
                    rec["queue"], rec["script"], "、".join(_item_days(item)) or "无")
    return ok


def _note_dispatch(what: str, task_id: str = "") -> None:
    """AUTO-MAS labels this start 「manual」 like a click on its own screen; note it as
    the relay's, so its failures keep their alarms (trigger.py). Noted before the call and
    tagged with the taskId AUTO-MAS answers (TaskCreateOut) once it has."""
    from ark_relay.features import trigger  # noqa: PLC0415
    trigger.note_dispatch(_state_dir(), what, task_id=task_id)


# AUTO-MAS's /api/dispatch/start body: TaskCreateIn {mode, tasks} (app/api/dispatch.py, extra
# keys refused), `tasks` holding exactly one top node at index 0 (app/models/schema.py
# TaskSelectionNode: uid, params, children; indices from 0 without gaps). A queue is that node's
# uid and, with no children, runs every item of the queue in order; one script runs outside any
# queue as the one child of a "-" node (app/core/task_manager.py _launch), which is how AUTO-MAS
# itself starts one (app/core/notify/commands.py retry_script). Since its update of 2026-11-16
# 21:21 (Beijing) the old {"taskId", "mode"} is refused with 422; every start the relay made after
# it failed (11-17 10:05, commands.run_script("OK-WW")). Upstream dev 5daeb977 / the machine's
# 002d2cac, read 11-17.
DISPATCH_MODE = "AutoProxy"


def dispatch_body(*, script_id: str = "", queue_id: str = "") -> dict:
    """The /api/dispatch/start body that runs one script (`script_id`) or one queue (`queue_id`).
    scripts/windows/dispatch_guard.py builds the same two bodies (test_schedule checks they match)."""
    if bool(script_id) == bool(queue_id):
        raise ValueError("dispatch_body: give exactly one of script_id, queue_id")
    node = {"uid": queue_id} if queue_id else {"uid": "-", "children": {"0": {"uid": script_id}}}
    return {"mode": DISPATCH_MODE, "tasks": {"0": node}}


# What a start refused with 422 says: AUTO-MAS did not take the body's shape, which only an
# AUTO-MAS update that changed it can cause (11-16 21:21).
START_SHAPE_REFUSED = "调度程序不认这次派发的写法（它回 422），它升级后改过派发的格式，中继要跟着改"


def run_script(script: str) -> tuple[bool, str]:
    """Dispatch a single script (not a whole queue) through the AUTO-MAS dispatch API.

    Used when one game has to be re-run after its client update. Dispatching the
    whole queue would run the other games again too (and spend their stamina).
    """
    if hardlock.active(_state_dir()):
        return False, hardlock.refused(f"派发脚本「{script}」")
    try:
        scripts = _mas("/api/scripts/get")["data"]
    except Exception as exc:  # noqa: BLE001
        return False, f"取不到脚本列表: {exc}"
    if (sid := _script_named(scripts, script)) is None:
        return False, f"没有叫「{script}」的脚本"
    return _start_dispatch(f"脚本「{script}」", f"单独开跑「{script}」前", f"脚本 {script}",
                           f"脚本「{script}」已单独开跑", script_id=sid)


def _start_dispatch(label: str, where: str, what: str, started: str, **ids: str) -> tuple[bool, str]:
    """Start one script or queue (dispatch_body's `ids`) through the AUTO-MAS dispatch API."""
    try:
        from ark_relay.features import okww_overlay  # noqa: PLC0415
        okww_overlay.retry_pending(where)
    except Exception:      # the dispatch goes ahead regardless
        log.exception("%s：重装 OK-WW 改动文件这一步自己出错", where)
    # Noted after the overlay step, which has no time limit: noted before it, a
    # slow one put the dispatch outside trigger.MATCH_AFTER_S and the relay's
    # own run was booked as hand-started.
    _note_dispatch(what)
    try:
        # mode is one of AutoProxy / ScriptConfig / ScriptView (TaskMode in
        # app/models/task.py); a wrong mode or body shape gets a 422.
        r = _mas("/api/dispatch/start", dispatch_body(**ids))
    except Exception as exc:  # noqa: BLE001
        return False, f"{label}没能启动: {START_SHAPE_REFUSED if getattr(exc, 'code', None) == 422 else exc}"
    if str(r.get("status")) != "success":
        return False, f"{label}没能启动: {r.get('message')}"
    if tid := str(r.get("taskId") or ""):
        _note_dispatch(what, tid)
    return True, started


def _run_now(queue: str, *, shutdown_after: bool = False) -> tuple[bool, str]:
    """Run one round of a queue right now, through the AUTO-MAS dispatch API.
    `shutdown_after=True`: 记下「补跑完自动关机」约定，跑完且无未修异常时按约定自动软关机。"""
    if hardlock.active(_state_dir()):
        return False, hardlock.refused(f"开跑队列「{queue}」")
    queue = names.canonical(queue)
    try:
        queues = _mas("/api/queue/get")["data"]
    except Exception as exc:  # noqa: BLE001
        return False, f"取不到队列列表: {exc}"
    have = []      # do not call this `names`: it would shadow the module (see the comment in queues.apply)
    for qid, q in queues.items():
        name = str((q.get("Info") or {}).get("Name") or "")
        have.append(name)
        if name == queue:
            ok, msg = _start_dispatch(f"队列「{queue}」", f"开跑队列「{queue}」前", f"队列 {queue}",
                                      f"队列「{queue}」已开始跑", queue_id=qid)
            if ok and shutdown_after:
                from ark_relay.core import plan  # noqa: PLC0415
                from ark_relay.features import modes, shutdown  # noqa: PLC0415
                rows = plan.queue_rows(_automas_dir())
                kinds = next((list(r.get("脚本") or []) for r in rows if r.get("名") == queue), [])
                modes.arm_manual_shutdown(_state_dir(), queue, kinds=kinds, boot=shutdown._boot_time(None))
                return True, f"队列「{queue}」已开始跑，跑完后自动关机"
            return ok, msg
    return False, f"没有叫「{queue}」的队列（有的是：{'、'.join(have)}）"


def _skip_today(queue: str, want_day: str = "") -> tuple[bool, str]:
    # Must use the server clock: across time zones, or close to midnight, the
    # host's own local date lands on the wrong day.
    day = datetime.now(tz=SERVER_TZ).strftime("%Y-%m-%d")
    # The command travels through the inbox and is collected at the NEXT boot,
    # which may be the following morning - "skip today" queued at 23:00 after
    # the runs would then silently skip a day the operator never named. A
    # command carrying its intended date is refused once that date has passed.
    if want_day and want_day != day:
        return False, (f"skip_today 指定的是 {want_day}，今天已是 {day}——"
                       "指令在收件箱里过期了，未生效。需要就重新排一条")
    queue = names.canonical(queue)
    from ark_relay.features import modes  # noqa: PLC0415
    state_dir = _state_dir()
    # The page has one skip switch per queue, so a day holds several queues; a
    # second skip is added, not written over the first.
    if queue in modes.skipped_today_all(state_dir):
        return True, f"今天（{day}）已经在跳过队列「{queue}」"
    # Atomic write: an empty value would be read as the default queue name, so a
    # torn write means skipping a queue nobody asked to skip.
    modes.add_day_queue(state_dir, day, queue)
    return True, f"今天（{day}）将跳过队列「{queue}」"


def apply_command(cmd: dict) -> tuple[bool, str]:
    """Validate and apply one command. Never raises; always reports.

    `cmd` arrives over the network and is untrusted: every field is checked
    before anything touches disk.
    """
    action = str(cmd.get("action") or "").strip()
    if action not in ALLOWED:
        return False, texts.action_not_allowed(action)
    # 硬锁（hardlock.py）：只剩调试模式能下，别的指令一律不做。
    if action not in hardlock.ORDERS_WHILE_LOCKED and hardlock.active(_state_dir()):
        return False, hardlock.refused(f"指令「{action}」")
    # Gate ②: mutating actions must carry the operator's confirmation.
    if action in MUTATING and not cmd.get("confirmed"):
        return False, f"「{texts.action_name(action)}」需要人工确认，未确认前不执行"
    try:
        simple = {
            "set_stage": lambda: _apply_set_stage(cmd),
            "set_medicine": lambda: _set_medicine(cmd.get("value")),
            "set_wait_time": lambda: _set_wait_time(cmd.get("value")),
            "run_now": lambda: _run_now(str(cmd.get("queue") or names.MORNING), shutdown_after=bool(cmd.get("shutdown_after"))),
            "skip_today": lambda: _skip_today(str(cmd.get("queue") or names.MORNING), str(cmd.get("day") or "").strip()),
            "set_config": lambda: _set_config(cmd),
            "set_master": lambda: _set_master(cmd),
        }
        if action in simple:
            return simple[action]()
        if action in ("unskip_today", "debug_mode", "tacet_shots", "skip_shutdown", "alarm_hold"):
            from ark_relay.features import modes, shutdown  # noqa: PLC0415
            state_dir = _state_dir()
            if action == "unskip_today":
                # The phone's skip switch turned back on: drop the flag, or re-enable
                # the queue if the skip already engaged.
                return modes.unskip(state_dir, _automas_dir(), str(cmd.get("queue") or names.MORNING))
            if action == "debug_mode":
                # "cycles" counts scheduled power-ons to sit out. One cycle - the default -
                # means "until ten minutes before the next boot", not "until midnight".
                # Off from a person (phone / order-now.sh) also releases a skip the spent
                # skip-next-shutdown mark recorded (modes.set_debug release_skip).
                return modes.set_debug(state_dir, cmd.get("cycles", 1), bool(cmd.get("off")), release_skip=bool(cmd.get("off")))
            if action == "tacet_shots":
                return True, modes.set_tacet_shots(state_dir, bool(cmd.get("on", False)))
            if action == "skip_shutdown":
                # Both spellings of "pull back" are accepted. The canonical form is
                # off:true, but another action (weekly_boss) uses `on`,
                # and two spellings in one interface get sent wrongly sooner or
                # later, so both are treated as cancel.
                off = bool(cmd.get("off")) or cmd.get("on") is False
                if not off:
                    # Pressed inside the relay's own 60-second power-off countdown,
                    # where storing the mark would be too late: cancel the countdown.
                    # That uses the order up on this shutdown, so no mark is stored.
                    outcome, text = shutdown.abort_countdown()
                    if outcome in ("aborted", "failed"):
                        modes.clear_manual_shutdown(state_dir)
                        return outcome == "aborted", text
                    if modes.clear_manual_shutdown(state_dir):
                        return True, "已取消这次补跑完自动关机，跑完不会关机；下一趟早班/晚班照常关机"
                return modes.set_skip_shutdown(state_dir, not off)
            on_flag, off_flag = bool(cmd.get("on")), bool(cmd.get("off"))
            if on_flag == off_flag:
                return False, "故障留机锁指令必须明确只传 on:true 或 off:true"
            if on_flag:
                if alert_ts := str(cmd.get("alert_ts") or "").strip():
                    try:
                        modes._parse_bj(alert_ts)
                    except ValueError:
                        return False, f"故障时间格式不对：{alert_ts!r}"
                reason = str(cmd.get("reason") or "").strip() or "外部指令要求留机"
                if modes.set_alarm_hold(state_dir, reason, at=alert_ts or None, external=bool(cmd.get("internal") or alert_ts)):
                    shutdown.on_alarm_hold()
                    return True, f"故障留机锁已开启：{reason}"
                return True, "当前未开启故障留机锁（处于定时开机前缓冲窗，或已有更新的解锁记录）"
            return modes.clear_alarm_hold(state_dir, expected_at=str(cmd.get("expected_at") or "").strip(),
                                          expected_created_at=str(cmd.get("expected_created_at") or "").strip())
        if action == "weekly_boss":
            from ark_relay.features.weeklyboss import WeeklyBossGate  # noqa: PLC0415
            gate = WeeklyBossGate(_state_dir(), _automas_dir())
            before = gate.current_index()
            ok, msg = gate.configure(
                index=cmd.get("index"),
                name=cmd.get("name"),
                domain=cmd.get("domain"),
            )
            if ok:
                gate.enforce()
                if gate.last_error:
                    gate.restore_index(before)
                    return False, f"周本序号没改成：OK-WW 的设置文件写不进去或读回来不对（{gate.last_error}），还是原来的第 {before or 1} 个"
            return ok, msg
        if action == "weekly_boss_plan":
            from ark_relay.features.weeklyboss import WeeklyBossGate  # noqa: PLC0415
            gate = WeeklyBossGate(_state_dir(), _automas_dir())
            if cmd.get("clear"):
                ok, msg = gate.clear_plan()
            else:
                ok, msg = gate.set_plan(
                    cmd.get("steps"),
                    return_to=cmd.get("return_to"),
                    start_next_week=bool(cmd.get("start_next_week", False)),
                )
            if ok:
                gate.enforce()
            return ok, msg
        if action in ("echo_farm", "echo_farm_until", "echo_farm_stop"):
            from ark_relay.features import echofarm  # noqa: PLC0415
            if action == "echo_farm_until":
                return echofarm.retime(_cfg(), cmd.get("until"))
            if action == "echo_farm_stop":
                return True, echofarm.finish(_cfg(), "手动停止") or "本来就没有在刷声骸"
            # Farm one boss for its 4-cost echoes until a wall-clock time: an overworld
            # boss, or with "weekly": true the boss-th weekly boss.
            # The count OK-WW understands is set high; echofarm owns the clock.
            from ark_relay.core.wuwa_tables import wuwa_boss as _wt  # noqa: PLC0415
            # "sent" (the phone's send time, put in by run_phone_cmd) makes a
            # backlog order mean the deadline its sender meant - see echofarm.start.
            sent = cmd.get("sent")
            sent = datetime.fromtimestamp(sent, tz=SERVER_TZ) if isinstance(sent, int) and not isinstance(sent, bool) else None
            weekly = cmd.get("weekly") is True
            name = str(cmd.get("name") or "") or (f"周本第 {cmd.get('boss')} 个" if weekly else _wt.label(cmd.get("boss")))
            # "target_stat" + "target_count" (2026-11-20): stop once that many echoes with that
            # main stat were picked up; "until" is then the backstop. Without them, by time.
            return echofarm.start(_cfg(), cmd.get("boss"), cmd.get("until"), name, sent=sent, weekly=weekly,
                                  target_stat=cmd.get("target_stat") or "", target_count=cmd.get("target_count"),
                                  target_set=cmd.get("target_set") or "")
        if action == "monthcard":
            from ark_relay.features import phone as monthcard  # noqa: PLC0415
            return monthcard.apply(_state_dir(), cmd)
    except Exception as exc:
        log.exception("执行指令失败: %s", action)
        return False, f"执行出错: {exc}"
    return False, f"未处理的动作: {action}"


def apply_for_cfg(cfg, cmd: dict) -> tuple[bool, str]:
    """Apply one internal command using paths from `cfg` (falls back to env vars)."""
    prev = (getattr(_CFG_OVERRIDE, "state_dir", None), getattr(_CFG_OVERRIDE, "automas_dir", None),
            getattr(_CFG_OVERRIDE, "cfg", None))
    _CFG_OVERRIDE.state_dir = getattr(cfg, "state_dir", None)
    _CFG_OVERRIDE.automas_dir = getattr(cfg, "automas_dir", None)
    _CFG_OVERRIDE.cfg = cfg
    try:
        return apply_command(cmd)
    finally:
        _CFG_OVERRIDE.state_dir, _CFG_OVERRIDE.automas_dir, _CFG_OVERRIDE.cfg = prev


__all__ = ['ALLOWED', 'DISPATCH_MODE', 'ESTOP_LAST', 'ESTOP_WINDOWS_FILE', 'MUTATING', 'REVERSIBLE', 'START_SHAPE_REFUSED', 'apply_command', 'apply_for_cfg', 'dispatch_body', 'estop', 'estop_label', 'estop_windows', 'mas_post', 'mas_up', 'restore_script_in_queue', 'run_script', 'SkipError', 'skip_script_all_items', 'skip_script_in_queue']
