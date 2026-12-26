"""AUTO-MAS's own settings, read and written as AUTO-MAS keeps them, and the game configs the
relay reads and writes through it.

AUTO-MAS (v5.10 on the machine, checked 12-05) keeps its settings in config/scripts.yaml,
queues.yaml and plans.yaml. Each file, and each collection inside one (a script's users, a
queue's TimeSet / QueueItem), is {"order": [{"uid", "type"}], "data": {uid: item}}:
iter_nodes walks one in AUTO-MAS's order; script_users gives a script's users from the one
key its type keeps them under (USERS_KEY_OF). Times are UTC ISO ('2000-01-01T01:00:00Z');
local_time puts one on the server clock.

The YAML goes through ruamel.yaml (relay/requirements.txt): loads/read give plain dicts, lists
and scalars (YAML 1.2; a timestamp stays the text AUTO-MAS wrote), set_scalar replaces one
value in the file's own text and leaves every other byte as it was.
"""
from __future__ import annotations

import io
import re
import json
import logging
import threading
from datetime import datetime
from pathlib import Path
from dataclasses import dataclass
from typing import Any

from ruamel.yaml import YAML
from ruamel.yaml.constructor import SafeConstructor
from ruamel.yaml.error import YAMLError

from ark_relay.core.config import atomic_write_text, backup_file, master_config_dir
from ark_relay.features import errwatch
from ark_relay.core import texts

log = logging.getLogger("ark.mastercfg")

# AUTO-MAS's settings files under <automas>/config.
SCRIPTS, QUEUES, PLANS, GAMES = "scripts.yaml", "queues.yaml", "plans.yaml", "games.yaml"


class _Constructor(SafeConstructor):
    """The safe constructor, but a timestamp stays a string: AUTO-MAS writes its times as
    quoted UTC ISO text and the relay reads them as that text (local_time)."""


_Constructor.add_constructor("tag:yaml.org,2002:timestamp", SafeConstructor.construct_yaml_str)


def loads(text: str):
    """The YAML document in `text` as dicts, lists and scalars (None when it is empty).
    Raises ValueError when it is not YAML (a repeated key included)."""
    y = YAML(typ="safe", pure=True)
    y.Constructor = _Constructor
    try:
        return y.load(text)
    except YAMLError as exc:
        raise ValueError(str(exc)) from exc


def read(path: Path) -> dict:
    """The settings file at `path` (scripts.yaml, queues.yaml, plans.yaml). Raises OSError when
    it cannot be read and ValueError when it is not a YAML mapping."""
    path = Path(path)
    doc = loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(doc, dict):
        raise ValueError(f"{path.name}: not a mapping")
    return doc


def is_collection(v) -> bool:
    """Whether `v` is one of AUTO-MAS's {"order", "data"} collections."""
    return isinstance(v, dict) and isinstance(v.get("order"), list) and isinstance(v.get("data"), dict)


def iter_nodes(coll) -> list[tuple[dict, dict]]:
    """[(entry, item)] of an {"order", "data"} collection, in its order: entry is the order row
    ({"uid", "type"}), item the data under that uid. A row with no item is left out."""
    if not is_collection(coll):
        return []
    data = coll["data"]
    return [(entry, item) for entry in coll["order"]
            if isinstance(entry, dict) and isinstance(item := data.get(entry.get("uid")), dict)]


# The key each script type keeps its users under in scripts.yaml:
#   <= v5.10.0-beta.1: MaaConfig uses `users`, MaaEndConfig / OkwwConfig use `UserData`;
#   >= v5.10.0-beta.4: all three plugin adapters uniformly use `users`.
USERS_KEY_OF: dict[str, str] = {
    "MaaConfig": "users",
    "MaaEndConfig": "UserData",
    "OkwwConfig": "UserData",
}
USERS_KEYS_OF: dict[str, tuple[str, ...]] = {
    "MaaConfig": ("users",),
    "MaaEndConfig": ("users", "UserData"),
    "OkwwConfig": ("users", "UserData"),
}
_users_key_said: set[tuple[str, str]] = set()

_GROUP_ALIASES: dict[str, tuple[str, ...]] = {
    "Info": ("Info", "info"),
    "Run": ("Run", "run"),
    "Stage": ("Stage", "stage"),
    "Task": ("Task", "task"),
    "Data": ("Data", "data"),
    "Game": ("Game", "game_options", "game_settings"),
    "Update": ("Update", "program_update", "updates"),
    "ALL": ("ALL", "all"),
}
_KEY_ALIASES: dict[str, tuple[str, ...]] = {
    "Status": ("Status", "enabled"),
}
_TASK_CANONICAL_KEYS: tuple[str, ...] = (
    "IfFight", "Annihilation", "AnnihilationStartWeekday", "InfrastMode", "InfrastName",
    "IfActivityFirst", "ActivityStageIndex", "ActivityMedicineNumb",
    "IfProtocolSpace", "IfAutoEssence", "IfAutoUseSpMedication",
    "SanityTaskType", "AutoEssenceSpecifiedLocation",
    "OperatorProgression", "WeaponProgression", "CrisisDrills", "Essence",
    "WhichToFarm", "WhichTacetSuppressionToFarm", "WhichForgeryChallengeToFarm",
    "MaterialSelection", "FarmNightmareNestForDailyEcho", "AdditionalTasks",
)
_MAAEND_RETIRED_GAME_KEYS = frozenset({
    "Path", "LaunchMode", "LauncherPath", "CloseOnFinish", "RestoreDisplayType", "RestoreResolution",
})


def to_snake(name: str) -> str:
    """PascalCase/camelCase field or group name -> snake_case (matches AUTO-MAS v5.10.0-beta.4+ models)."""
    s = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", str(name))
    s = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", s)
    return s.lower()


def _group_candidates(group: str) -> tuple[str, ...]:
    if group in _GROUP_ALIASES:
        return _GROUP_ALIASES[group]
    sn = to_snake(group)
    return (group,) if sn == group else (group, sn)


def _key_candidates(key: str) -> tuple[str, ...]:
    if key in _KEY_ALIASES:
        return _KEY_ALIASES[key]
    sn = to_snake(key)
    return (key,) if sn == key else (key, sn)


def group_dict(node: dict | None, group: str) -> dict:
    """Return the sub-mapping for `group` in `node` across legacy PascalCase and v5.10.0-beta.4 snake_case."""
    if not isinstance(node, dict):
        return {}
    for cand in _group_candidates(group):
        if isinstance(v := node.get(cand), dict):
            return v
    return {}


def field_has(group_obj: dict | None, key: str) -> bool:
    if not isinstance(group_obj, dict):
        return False
    return any(cand in group_obj for cand in _key_candidates(key))


def field_get(group_obj: dict | None, key: str, default=None):
    if not isinstance(group_obj, dict):
        return default
    for cand in _key_candidates(key):
        if cand in group_obj:
            return group_obj[cand]
    return default


def resolve_native_path(node: dict | None, dotted_path: str) -> str:
    """Resolve a canonical `Group.Key` path to the exact native keys present in `node`
    (preserving fail-closed behavior: returns `dotted_path` unchanged if absent under all aliases)."""
    if not isinstance(node, dict) or "." not in dotted_path:
        return dotted_path
    parts = dotted_path.split(".")
    if len(parts) != 2:
        return dotted_path
    grp, key = parts
    for g_cand in _group_candidates(grp):
        sub = node.get(g_cand)
        if not isinstance(sub, dict):
            continue
        for k_cand in _key_candidates(key):
            if k_cand in sub:
                return f"{g_cand}.{k_cand}"
    return dotted_path


def script_name(sc: dict | None) -> str:
    """Display name of a script config dict (supports Info.Name and info.name)."""
    return str(field_get(group_dict(sc, "Info"), "Name") or "")


def script_path(sc: dict | None) -> str:
    """Install path of a script config dict (supports Info.Path/RootPath and info.path/root_path)."""
    info = group_dict(sc, "Info")
    return str(field_get(info, "Path") or field_get(info, "RootPath") or "")


def users_key(entry: dict, node: dict) -> str | None:
    """Actual collection key holding `node`'s users (`users` or legacy `UserData`), or None if missing."""
    kind = str((entry or {}).get("type") or "")
    cands = USERS_KEYS_OF.get(kind)
    if not cands or not isinstance(node, dict):
        return None
    for k in cands:
        if is_collection(node.get(k)):
            return k
    return None


def script_users(entry: dict, node: dict) -> dict[str, dict]:
    """{user uid: user} of the script `node` (`entry` its scripts.yaml order row), in
    AUTO-MAS's order, from the key its type keeps them under. {} for a type with no users;
    users moved elsewhere are said once (a WARNING) rather than looked for."""
    kind = str((entry or {}).get("type") or "")
    cands = USERS_KEYS_OF.get(kind)
    if not cands or not isinstance(node, dict):
        return {}
    key = users_key(entry, node)
    if key is None:
        want = "/".join(cands)
        if (kind, want) not in _users_key_said:
            _users_key_said.add((kind, want))
            log.debug("AUTO-MAS 的 %s 脚本账号不在 %s 下了（这一层有：%s）",
                      kind, want, "、".join(sorted(k for k, v in node.items() if is_collection(v))) or "没有账号集合")
            log.warning("调度程序的脚本账号结构变了，中继读不到它的账号")
        return {}
    return {str(e.get("uid")): u for e, u in iter_nodes(node[key])}


_ISO_Z = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z")
# The form the relay reads and shows each AUTO-MAS time in.
_TIME_FORM = {"Time": "%H:%M", "LastTimedStart": "%Y-%m-%d %H:%M", "LastStartupTime": "%Y-%m-%d",
              "LastProxyDate": "%Y-%m-%d"}


def local_time(v, key: str = ""):
    """An AUTO-MAS UTC ISO time ('2000-01-01T01:00:00Z') on the server clock, in the form for
    `key` (_TIME_FORM: a queue's Time is '09:00'); any other value as it is."""
    if isinstance(v, str) and _ISO_Z.fullmatch(v):
        from ark_relay.core.config import SERVER_TZ  # noqa: PLC0415 - config imports a lot
        at = datetime.fromisoformat(v.replace("Z", "+00:00")).astimezone(SERVER_TZ)
        return at.strftime(_TIME_FORM.get(key, "%Y-%m-%d %H:%M:%S"))
    return v


def set_scalar(raw: str, path: tuple, value: Any) -> str:
    """`raw` (a YAML file's text) with the scalar at `path` (keys from the top) replaced by
    `value`. Only that value's characters change: comments, quoting, indentation, CRLF and a
    BOM stay. Raises KeyError when `path` is not there and ValueError when its value is not a
    scalar or the edited text does not read back as exactly that one change."""
    from ruamel.yaml.nodes import MappingNode, ScalarNode  # noqa: PLC0415
    from ruamel.yaml.scalarstring import DoubleQuotedScalarString, SingleQuotedScalarString  # noqa: PLC0415

    path = tuple(path)
    dotted = ".".join(map(str, path))
    has_bom = raw.startswith("\ufeff")
    body = raw[1:] if has_bom else raw
    crlf = "\r\n" in body
    norm = body.replace("\r\n", "\n") if crlf else body
    y = YAML(typ="rt")
    y.width = 4096
    try:
        root = y.compose(norm)
    except YAMLError as exc:
        raise ValueError(str(exc)) from exc
    node, found = root, None
    for key in path:
        if not isinstance(node, MappingNode):
            raise ValueError(f"{dotted}：上一层不是映射")
        matches = [(node, k_node, v_node) for k_node, v_node in node.value if getattr(k_node, "value", None) == str(key)]
        if len(matches) > 1:
            raise ValueError(f"{dotted}：键 {key} 出现了不止一次")
        if not matches:
            raise KeyError(dotted)
        found = matches[0]
        node = found[2]
    map_node, key_node, val_node = found
    if not isinstance(val_node, ScalarNode):
        raise ValueError(f"{dotted} 不是单个值")
    style = getattr(val_node, "style", None)
    val = (DoubleQuotedScalarString(value) if style == '"' else SingleQuotedScalarString(value) if style == "'" else value) if (
        isinstance(value, str) and "\n" not in value and "\r" not in value) else value
    y_dump = YAML(typ="rt")
    y_dump.width = 4096
    buf = io.StringIO()
    if getattr(map_node, "flow_style", False):
        y_dump.default_flow_style = True
        y_dump.dump([val], buf)
        rendered = buf.getvalue().strip()[1:-1].strip()
    else:
        y_dump.dump({"_": val}, buf)
        rendered = buf.getvalue().rstrip("\n").split(":", 1)[1].lstrip(" ")
    start, end = val_node.start_mark.index, val_node.end_mark.index
    if start < end:
        old = norm[start:end]
        tail = "\n" * (len(old) - len(old.rstrip("\n"))) if style in ("|", ">") else ""
        cand = norm[:start] + rendered + tail + norm[end:]
    else:
        # An empty value (`key:`): it goes after the colon.
        colon = norm.find(":", key_node.end_mark.index)
        if colon < 0:
            raise ValueError(f"{dotted} 后面找不到冒号")
        after = norm[colon + 1:]
        if after.startswith(" "):
            pad = "" if (len(after) == 1 or after[1] in " \t\n,}") else " "
            cand = norm[:colon + 2] + rendered + pad + norm[colon + 2:]
        else:
            cand = norm[:colon + 1] + " " + rendered + norm[colon + 1:]
    want, got = loads(norm), loads(cand)
    w_cur = want
    for k in path[:-1]:
        w_cur = w_cur[k]
    w_cur[path[-1]] = value
    g_cur = got
    if got == want:
        for k in path:
            g_cur = g_cur[k]
    if got != want or type(g_cur) is not type(value):
        raise ValueError(f"{dotted} 改写后读回来不对，已拒绝改写")
    out = cand.replace("\n", "\r\n") if crlf else cand
    return ("\ufeff" + out) if has_bom else out


# key -> the group AUTO-MAS keeps it in for a user (scripts.yaml, AUTO-MAS v5.10 on the
# machine, checked 12-05); every other user key the relay reads is in Info.
MOVED = {
    "Stage": "Stage", "Stage_1": "Stage", "Stage_2": "Stage", "Stage_3": "Stage",
    "StageMode": "Stage", "MedicineNumb": "Stage", "SeriesNumb": "Stage",
    "Annihilation": "Task", "AnnihilationStartWeekday": "Task",
    "InfrastMode": "Task", "InfrastName": "Task",
}


def get(user: dict, key: str, default=None):
    """The value of `key` in the group that holds it (supports PascalCase and v5.10.0-beta.4 snake_case)."""
    return field_get(group_dict(user, MOVED.get(key, "Info")), key, default)


def resolve(user: dict, old_path: str) -> str:
    """An "Info.<key>" path rewritten to the group that holds the key, then matched to the
    exact native group/key casing present in `user` (`Stage.Stage` -> `stage.stage` on v5.10.0-beta.4)."""
    group, _, key = old_path.partition(".")
    canonical = f"{MOVED[key]}.{key}" if group == "Info" and key in MOVED else old_path
    return resolve_native_path(user, canonical)


def info_view(user: dict) -> dict:
    """把账号配置里的 Info/info 与 Stage/stage、Task/task 分组里的配置合并成统一 PascalCase 视图。

    MOVED 里的键只从它所在的分组取（Info 里同名的不算）。兼容 <= v5.10.0-beta.1 大写分组与
    >= v5.10.0-beta.4 全小写蛇形分组（info/stage/task）。
    """
    if not isinstance(user, dict):
        return {}
    out = {k: v for k, v in (user.get("Info") or {}).items() if k not in MOVED}
    if isinstance(low := user.get("info"), dict):
        for dst, sk, truthy in (
            ("Name", "name", True),
            ("Status", "enabled", False),
            ("RemainedDay", "remained_day", False),
            ("IfQuickConfig", "if_quick_config", False),
        ):
            if dst not in out and (low.get(sk) if truthy else sk in low):
                out[dst] = low[sk]
    for key, group in MOVED.items():
        src = group_dict(user, group)
        if field_has(src, key):
            out[key] = field_get(src, key)
    return out


def task_view(user: dict) -> dict:
    """把账号配置里的 Task/task 分组合并为兼容视图（原样保留原生键，并补齐常用 PascalCase 别名）。"""
    raw = group_dict(user, "Task")
    if not raw:
        return {}
    out = dict(raw)
    for k in _TASK_CANONICAL_KEYS:
        if k not in out and field_has(raw, k):
            out[k] = field_get(raw, k)
    return out


def runs(info: dict) -> bool:
    """Whether AUTO-MAS runs this user at all: app/task/manager_base.py is_user_selected
    (AUTO-MAS-Project/AUTO-MAS 9e605ff7, 2026-10-13) takes a user only when Info.Status is
    on and Info.RemainedDay is not 0 (defaults True and -1, app/models/config.py)."""
    return bool(info.get("Status", True)) and info.get("RemainedDay", -1) != 0


def pick(users) -> "tuple[str, dict] | None":
    """(user id, user) of a script's users ({uid: user}: script_users, or the backend's
    /api/scripts/user/get reply): the first user AUTO-MAS runs, else the first user; None when
    there is none. One choice for every reader and writer (audit 11-08 D-11: the phone's
    changes went to the first user while its snapshot and the plan showed the last)."""
    found = [(str(k), v) for k, v in (users or {}).items() if isinstance(v, dict)]
    return next((x for x in found if runs(info_view(x[1]))), found[0] if found else None)


@dataclass(frozen=True)
class Item:
    kind: str       # "MAA" | "MaaEnd" | "OK-WW" | "queue" | "plan"
    level: str      # "script" | "user" | "queue" | "timeset" | "queueitem" | "plan"
    group: str
    key: str
    use: str        # feature id: texts.MAS_SETTING_WHAT / MAS_SETTING_BREAKS
    source: str     # where the relay reads (or writes) it
    since: str = "" # the AUTO-MAS version that brought it in; judged only from that version on

    @property
    def owner(self) -> str:
        """The AUTO-MAS model class that defines it (app/models/config.py)."""
        return OWNER[(self.kind, self.level)]

    @property
    def path(self) -> str:
        return f"{self.group}.{self.key}"


OWNER = {
    ("MAA", "script"): "MaaConfig", ("MAA", "user"): "MaaUserConfig",
    ("MaaEnd", "script"): "MaaEndConfig", ("MaaEnd", "user"): "MaaEndUserConfig",
    ("OK-WW", "script"): "OkwwConfig", ("OK-WW", "user"): "OkwwUserConfig",
    ("queue", "queue"): "QueueConfig", ("queue", "timeset"): "TimeSet",
    ("queue", "queueitem"): "QueueItem", ("plan", "plan"): "MaaPlanConfig",
}
# A scripts.yaml order row's "type" -> script kind.
TYPE_KIND = {"MaaConfig": "MAA", "MaaEndConfig": "MaaEnd", "OkwwConfig": "OK-WW"}


CONTRACT: tuple[Item, ...] = tuple(
    Item(kind, level, group, k, use, src, *since)
    for kind, level, group, keys, use, src, *since in (
        # ---- script level (scripts.yaml data.<script uid>.<group>)
        ("MAA", "script", "Info", ("Path",), "script_path", "plan.py:_scripts/_script_kind, stagegate.py:_maa_script, annihilation.py:_maa_users"),
        ("MaaEnd", "script", "Info", ("Path",), "script_path", "plan.py:_scripts/_script_kind, plan.py:script_dir, sanity_plan.py"),
        ("OK-WW", "script", "Info", ("RootPath",), "script_path", "plan.py:_scripts/_script_kind, plan.py:script_dir"),
        ("MAA", "script", "Info", ("Name",), "script_name", "snapshot.py:maa_from_files, commands.py:_find_user"),
        ("MaaEnd", "script", "Info", ("Name",), "script_name", "commands.py:_find_user"),
        ("OK-WW", "script", "Info", ("Name",), "script_name", "plan.py:_okww_quick_overrides, commands.py:_find_user"),
        ("MAA", "script", "Run", ("IfCheckGameUpdate", "IfAutoInstallGameApk"), "client_update", "selfcheck.py:_handed_updates_gaps"),
        ("OK-WW", "script", "Game", ("Enabled", "Path", "IfAutoUpdate"), "client_update", "selfcheck.py:_handed_updates_gaps"),
        ("MaaEnd", "script", "Game", ("WaitTime",), "maaend_wait", "commands.py:_set_wait_time (write)"),
        ("MaaEnd", "script", "Game", ("Path",), "maaend_launch", "efstart_setup.py:install/launcher_for (write)"),
        ("MaaEnd", "script", "Game", ("LaunchMode", "LauncherPath"), "maaend_launch", "efstart_setup.py:install/launcher_for (write LaunchMode)", "v5.7.0-beta.4"),
        ("MaaEnd", "script", "Game", ("ControllerType",), "maaend_launch", "efstart_setup.py:install (maaend_launch.check)"),
        ("MaaEnd", "script", "Game", ("SetResolution", "CloseOnFinish", "RestoreDisplayType", "RestoreResolution"), "maaend_window", "efstart_setup.py:install/restore (write)"),
        ("MaaEnd", "script", "Update", ("TakeoverEnabled", "Channel"), "maaend_update", "mastercfg.py:check_maaend_preupdate, selfcheck.py:_handed_updates_gaps", "v5.8.0"),
        # ---- MAA user (script_users); Stage.* and Task.Annihilation (MOVED)
        ("MAA", "user", "Stage", ("StageMode", "Stage", "Stage_1", "Stage_2", "Stage_3", "SeriesNumb"), "stage", "plan.py:_scripts, stagegate.py:run_verdict, snapshot.py:maa_fields, commands.py:_set_stage (write)"),
        ("MAA", "user", "Stage", ("MedicineNumb",), "medicine", "plan.py:_stage_bits, snapshot.py:maa_fields, commands.py:_set_medicine (write)"),
        # Whether AUTO-MAS runs the user at all (app/task/manager_base.py is_user_selected): the
        # stage gate leaves out a user it does not run, and the phone and the plan take the
        # first one it does run (pick).
        ("MAA", "user", "Info", ("Status", "RemainedDay"), "stage", "mastercfg.py:runs/pick, stagegate.py:run_verdict, commands.py:_find_user, snapshot.py"),
        ("MAA", "user", "Task", ("IfFight",), "fight", "plan.py:_scripts, stagegate.py:run_verdict, snapshot.py:maa_fields"),
        ("MAA", "user", "Task", ("Annihilation",), "annihilation", "plan.py:_scripts, annihilation.py:WeeklyGate._status, snapshot.py:maa_fields"),
        ("MAA", "user", "Data", ("AnnihilationCompletedWeek",), "annihilation", "annihilation.py:WeeklyGate._status"),
        ("MAA", "user", "Task", ("IfActivityFirst", "ActivityStageIndex"), "activity", "snapshot.py:maa_fields, phone.py:state_payload"),
        # ---- MaaEnd user: the items the phone shows and changes (mas_labels.SHOWN)
        ("MaaEnd", "user", "Task", ("IfProtocolSpace", "IfAutoEssence", "IfAutoUseSpMedication", "SanityTaskType", "AutoEssenceSpecifiedLocation"), "maaend_phone", "snapshot.py:_mas, mas_labels.py:SHOWN, commands.py:_set_config (write)"),
        # ---- OK-WW user: the quick config the plan shows instead of OK-WW's own file
        ("OK-WW", "user", "Info", ("IfQuickConfig",), "okww_quick", "plan.py:_okww_quick_overrides"),
        ("OK-WW", "user", "Task", ("WhichToFarm", "WhichTacetSuppressionToFarm", "WhichForgeryChallengeToFarm", "MaterialSelection", "FarmNightmareNestForDailyEcho", "AdditionalTasks"), "okww_quick", "plan.py:_okww_quick_overrides, mas_labels.py:SHOWN"),
        # ---- queues.yaml
        ("queue", "queue", "Info", ("Name", "TimeEnabled", "CycleEnabled"), "queue_timer", "plan.py:_queues/queue_rows, queues.py:apply (write TimeEnabled), commands.py:skip_script_in_queue"),
        ("queue", "queue", "Info", ("AfterAccomplish",), "queue_after", "plan.py:_queues/next_plan"),
        ("queue", "queue", "Info", ("StartUpMode",), "queue_startup", "plan.py:_startup_runs"),
        ("queue", "timeset", "Info", ("Enabled", "Time", "Days"), "queue_timer", "plan.py:_queues/_queue_times"),
        ("queue", "queueitem", "Info", ("ScriptId",), "queue_items", "plan.py:_queues/queue_rows, commands.py:skip_script_in_queue, snapshot.py"),
        ("queue", "queueitem", "Schedule", ("Days",), "queue_items", "plan.py:_queues, commands.py:skip_script_in_queue (write)"),
        # ---- plans.yaml (the MAA stage plan a user's StageMode may point at)
        ("plan", "plan", "Info", ("Mode",), "plan_table", "plan.py:_stage_bits, stagegate.py"),
        ("plan", "plan", "ALL", ("Stage", "Stage_1", "Stage_2", "Stage_3", "MedicineNumb"), "plan_table", "plan.py:_stage_bits, stagegate.py"),
    ) for k in keys
)


@dataclass
class Result:
    missing: list          # [Item] not found where the relay reads it
    unreadable: list       # [file name] that could not be read
    judged: int            # how many items had at least one node to be judged on


def version_key(version: str):
    """用 packaging.version.Version 解析 AUTO-MAS 版本号（原生支持 beta/rc/正式版排序）；
    无法识别或不足三段版本号返回 None。"""
    from packaging.version import InvalidVersion, Version  # noqa: PLC0415

    if not (raw := str(version or "").strip()):
        return None
    try:
        parsed = Version(raw)
    except InvalidVersion:
        return None
    return parsed if len(parsed.release) >= 3 else None


def check(automas_dir, version: str = "") -> Result:
    """Every CONTRACT item a node of its kind does not have, read from <automas_dir>/config.

    `version` is the installed AUTO-MAS's own (the backend's /api/core/health; its
    res/version.json is not rewritten by newer builds). An item with `since` is judged only
    when that version is known and not older: an older AUTO-MAS never had it, and the
    recorded days of the day simulator run v5.6.2 to v5.7.0-beta.3."""
    cfg_dir = Path(automas_dir) / "config" if automas_dir else None
    if cfg_dir is None or not cfg_dir.is_dir():
        return Result([], ["config"], 0)
    unreadable, docs = [], {}
    for name in (SCRIPTS, QUEUES, PLANS):
        try:
            docs[name] = read(cfg_dir / name)
        except FileNotFoundError:
            docs[name] = None
        except (OSError, ValueError):
            unreadable.append(name)
            docs[name] = None
    by_level: dict = {k: [] for k in OWNER}
    for entry, node in iter_nodes(docs[SCRIPTS]):
        if (kind := TYPE_KIND.get(str(entry.get("type") or ""))):
            by_level[(kind, "script")].append(node)
            by_level[(kind, "user")] += list(script_users(entry, node).values())
    for _, node in iter_nodes(docs[QUEUES]):
        by_level[("queue", "queue")].append(node)
        by_level[("queue", "timeset")] += [t for _, t in iter_nodes(node.get("TimeSet"))]
        by_level[("queue", "queueitem")] += [q for _, q in iter_nodes(node.get("QueueItem"))]
    for entry, node in iter_nodes(docs[PLANS]):
        # Only the MAA stage plans: the file may hold MaaEnd / BAAH / MSS plans as well.
        if entry.get("type") == "MaaPlanConfig" and group_dict(node, "ALL"):
            by_level[("plan", "plan")].append(node)
    have, missing, judged = version_key(version), [], 0
    for item in CONTRACT:
        nodes = by_level.get((item.kind, item.level)) or []
        if not nodes or (item.since and (have is None or have < version_key(item.since))):
            continue
        if item.kind == "MaaEnd" and item.level == "script" and item.group == "Game" and item.key in _MAAEND_RETIRED_GAME_KEYS:
            # v5.10.0-beta.4+ MaaEndConfig 改由 game.game_id（绑定 games.yaml 的 EndfieldGame）+
            # game_settings.{controller_type,wait_time,set_resolution} 托管启动与窗口，不再保留旧 Game.* 键。
            legacy_nodes = [n for n in nodes if not (isinstance(n.get("game_settings"), dict) and "Game" not in n)]
            if not legacy_nodes:
                # 仅在检查 Game.Path 时顺带核验新版 game.game_id 绑定存在
                if item.key == "Path":
                    judged += 1
                    if not all(isinstance(n.get("game"), dict) and "game_id" in n["game"] for n in nodes):
                        missing.append(item)
                continue
            nodes = legacy_nodes
        judged += 1
        if not all(field_has(group_dict(n, item.group), item.key) for n in nodes):
            missing.append(item)
    return Result(missing, unreadable, judged)


MAAEND_PREUPDATE_WANT_CHANNEL = "beta"


def check_maaend_preupdate(automas_dir=None, scripts=None) -> list[str]:
    """What keeps AUTO-MAS from updating MaaEnd before a run (Update.TakeoverEnabled / Channel,
    or v5.10.0-beta.4+ program_update.takeover_enabled / channel): [] when nothing."""
    node = next((sc for sc in (scripts.values() if isinstance(scripts, dict) else ())
                 if isinstance(sc, dict) and script_name(sc).lower() == "maaend"), None)
    if node is None and automas_dir:
        try:
            data = read(Path(automas_dir) / "config" / SCRIPTS)
        except (OSError, ValueError):
            data = None
        node = next((n for e, n in iter_nodes(data) if TYPE_KIND.get(str(e.get("type") or "")) == "MaaEnd"), None)
    if node is None:
        return ["终末地开跑前由调度程序接管更新：调度程序里没有 MaaEnd 这个脚本"]
    upd = group_dict(node, "Update")
    if not upd:
        return ["终末地开跑前由调度程序接管更新：读不到更新设置"]
    gaps: list[str] = []
    if (takeover := field_get(upd, "TakeoverEnabled")) is not True:
        gaps.append(f"终末地开跑前由调度程序接管更新：{'读不到这一项' if takeover is None else '关着' if takeover is False else '不是开着'}")
    if (chan_norm := str(field_get(upd, "Channel") or "").strip().lower()) != MAAEND_PREUPDATE_WANT_CHANNEL:
        gaps.append(f"终末地更新通道：{'读不到这一项' if not chan_norm else '现在是稳定版而不是测试版' if chan_norm == 'stable' else '现在不是测试版'}")
    return gaps


# read_maa / read_okww / read_maaend run on every phone publish and a WARNING is a group message
# (errwatch): each condition is said once (site -> what was said) and forgotten once it clears.
_said: dict[str, str] = {}
_last_error = _said


def _warn_once(site: str, why: str, msg: str, *args, exc_info: bool = False) -> None:
    if _said.get(site) != why:
        log.warning(msg, *args, exc_info=exc_info)
        _said[site] = why


MAA_DRONES: tuple[tuple[str, str], ...] = (
    ("_NotUse", "不使用"),
    ("Money", "贸易站 · 龙门币"),
    ("SyntheticJade", "贸易站 · 合成玉"),
    ("CombatRecord", "制造站 · 作战记录"),
    ("PureGold", "制造站 · 赤金"),
    ("OriginStone", "制造站 · 源石碎片"),
    ("Chip", "制造站 · 芯片"),
)
MAA_DRONES_PATH = "Infrast/UsesOfDrones"
MAA_AWARD: tuple[tuple[str, str], ...] = (
    ("Award", "领取每日/每周任务奖励"),
    ("Mail", "领取所有邮件奖励"),
    ("FreeGacha", "每日免费单抽"),
    ("Orundum", "领取幸运墙的每日合成玉奖励"),
    ("Mining", "领取限时开采许可的每日合成玉奖励"),
    ("SpecialAccess", "领取周年赠送月卡奖励"),
    ("SignInEvent", "限时签到活动领取"),
)
# MAA's one-of-a-kind tasks and the names AUTO-MAS gives them (MAA_TASKS /
# MAA_TASKS_ZH in app/utils/constants.py, pinned by test_gl's guinew case).
MAA_SINGLETON_TASKS: dict[str, str] = {
    "StartUp": "开始唤醒",
    "Infrast": "基建换班",
    "Recruit": "自动公招",
    "Mall": "信用收支",
    "Award": "领取奖励",
}
MAA_AWARD_PATHS = {f"Award/{k}": zh for k, zh in MAA_AWARD}


def maa_master(automas_dir) -> Path | None:
    """data/<MAA script uid>/Default/ConfigFile/gui.new.json, the uid being the one MAA script
    scripts.yaml lists. None (said) when scripts.yaml cannot be read or does not list exactly
    one MAA script: a guess could write another script's folder."""
    if not automas_dir:
        return None
    root = Path(automas_dir)
    try:
        doc = read(root / "config" / SCRIPTS)
    except (OSError, ValueError) as exc:
        _warn_once("maa:master_uid", f"{type(exc).__name__}: {exc}",
                   "读不到调度程序的 scripts.yaml（%s），找不到 MAA 的母本", type(exc).__name__)
        return None
    uids = [str(e.get("uid")) for e, _ in iter_nodes(doc) if e.get("type") == "MaaConfig"]
    if len(uids) != 1:
        _warn_once("maa:master_uid", f"{len(uids)}", "调度程序里有 %d 个 MAA 脚本，母本认不准，不读也不改", len(uids))
        return None
    _said.pop("maa:master_uid", None)
    return root / "data" / uids[0] / "Default" / "ConfigFile" / "gui.new.json"


def _maa_tasks(doc: dict, kind: str) -> list[dict]:
    """Every task in the current configuration's TaskQueue for `kind` ("Infrast" / "Award"),
    the one named `MAA_SINGLETON_TASKS[kind]` first: the entry AUTO-MAS hands MAA
    (_find_task_source returns an exact (TaskType, Name) match before anything else).
    """
    cfgs = doc.get("Configurations") or {}
    c = cfgs.get(doc.get("Current") or "Default") or cfgs.get("Default") or {}
    found = [t for t in c.get("TaskQueue") or [] if isinstance(t, dict) and (
        t.get("TaskType") == kind or t.get("Type") == kind
        or ("UsesOfDrones" in t if kind == "Infrast" else ("Mail" in t and "FreeGacha" in t)))]
    found.sort(key=lambda t: t.get("Name") != MAA_SINGLETON_TASKS[kind])   # stable: queue order otherwise
    return found


def _maa_infrast(doc: dict) -> dict | None:
    return next(iter(_maa_tasks(doc, "Infrast")), None)


def read_maa(automas_dir) -> dict:
    out: dict = {"values": {}, "options": {}, "labels": {}}
    f = maa_master(automas_dir)
    if not f or not f.is_file():
        # Said, so the phone page's missing section has a cause in the log.
        _warn_once("maa:master", f"missing: {f}", "母本配置文件不在：%s（手机页那一段会标成读不到）", f or "没找到路径")
        return out
    try:
        doc = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        _warn_once("maa:master", f"unreadable: {type(exc).__name__}: {exc}", "母本 gui.new.json 读不出来", exc_info=True)
        return out
    _said.pop("maa:master", None)
    if (task := _maa_infrast(doc)) is not None:
        out["values"][MAA_DRONES_PATH] = str(task.get("UsesOfDrones") or "")
        out["options"][MAA_DRONES_PATH] = [[label, key] for key, label in MAA_DRONES]
        out["labels"][MAA_DRONES_PATH] = "基建无人机用在哪"
    if (award := next(iter(_maa_tasks(doc, "Award")), None)) is not None:
        for key, zh in MAA_AWARD:
            out["values"][f"Award/{key}"] = bool(award.get(key, False))
            out["labels"][f"Award/{key}"] = zh
    return out


def write_maa(automas_dir, path: str, value) -> tuple[bool, str]:
    """Change what the infrastructure drones are used on, or one switch of the
    领取奖励 task, in the master gui.new.json (_write_maa_copies); for the drones
    only the seven values MAA itself declares are accepted.
    """
    p = str(path)
    if p in MAA_AWARD_PATHS:
        if not isinstance(value, bool):
            return False, f"{p} 只接受开/关，已拒绝 {value!r}"
        key, zh = p.split("/", 1)[1], MAA_AWARD_PATHS[p]
        err, before, _written = _write_maa_copies(
            automas_dir, "Award", key, value, "里找不到领取奖励任务，已拒绝", lambda t: bool(t.get(key, False)))
        if err:
            return False, err
        state = "开" if value else "关"
        return (True, f"「{zh}」本来就是{state}的") if before is value else (True, f"「{zh}」：{'开' if before else '关'} → {state}")
    if p != MAA_DRONES_PATH:
        return False, f"MAA 只开放 {MAA_DRONES_PATH} 和 {sorted(MAA_AWARD_PATHS)} 这几项，已拒绝 {path!r}"
    zh = dict(MAA_DRONES)
    if str(value) not in zh:
        return False, f"无人机用途不认识取值 {value!r}，它只接受 {sorted(zh)}"
    err, before, _written = _write_maa_copies(
        automas_dir, "Infrast", "UsesOfDrones", str(value),
        "里找不到带 UsesOfDrones 的基建任务，已拒绝", lambda t: t.get("UsesOfDrones"))
    if err:
        return False, err
    if before == str(value):
        return True, f"基建无人机本来就用在{zh[str(value)]}"
    return True, f"基建无人机用在哪：{zh.get(str(before), before)} → {zh[str(value)]}"


def _write_maa_copies(automas_dir, find_all, key: str, value, no_task: str,
                      read_before) -> "tuple[str, object, list[str]]":
    """Set t[key] = value for every t in find_all(doc) in the master gui.new.json,
    the only copy that counts: before every run AUTO-MAS copies
    data/<script>/Default/ConfigFile over MAA's own config folder, one way
    (AutoProxy.py, manager.py; UpdateMAA.py only touches MAA's updater flags
    there and never writes back - read on the machine, AUTO-MAS v5.10, 12-05).
    find_all puts the entry AUTO-MAS uses first; every entry of the task is
    written, so whichever one is used carries the value. The file is written
    atomically and read back. `read_before(task)` gives the old value, from the
    first entry. Returns (error, old value, names of the files written); error
    is "" on success.
    """
    master = maa_master(automas_dir)
    if not master or not master.is_file():
        return "找不到 AUTO-MAS 里 MAA 的母本配置，没改", None, []
    try:
        doc = json.loads(master.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return f"{master} 读不出来（{type(exc).__name__}），没改", None, []
    pick_all = find_all if callable(find_all) else (lambda d: _maa_tasks(d, find_all))
    if not (tasks := pick_all(doc)):
        return f"{master.name} {no_task}", None, []
    before = read_before(tasks[0])
    for t in tasks:
        t[key] = value
    try:
        atomic_write_text(master, json.dumps(doc, ensure_ascii=False, indent=4))
        back = pick_all(json.loads(master.read_text(encoding="utf-8")))
        problem = "写进去之后读出来和写的不一样"
    except (OSError, ValueError) as exc:
        back, problem = [], f"写的时候出错（{type(exc).__name__}）"
    if not back or any(t.get(key) != value for t in back):
        return f"{master} {problem}", before, []
    return "", before, [master.name]


OKWW_SHOWN: dict[str, tuple[str, ...]] = {
    "DailyTask.json": (
        "Which to Farm",
        "Material Selection",
        "Which Forgery Challenge to Farm",
        "Which Tacet Suppression to Farm",
    ),
}
OKWW_READONLY: dict[str, tuple[str, ...]] = {"NightmareNestTask.json": ("Only Farm These Nests",)}
# The nests that order names, in list order; the master's value is these joined by ",".
ONLY_NESTS: tuple[str, ...] = ("荒弃平原",)


def nest_names(raw) -> list[str]:
    """The setting split the way the overrides split it: on ASCII or full-width commas."""
    return [n.strip() for n in re.split(r"[,，]", str(raw or "")) if n.strip()]


def okww_file(automas_dir, name: str) -> Path | None:
    d = master_config_dir(automas_dir, "DailyTask.json")
    return (d / name) if d else None


# Which sub-setting appears below depends on which entry of "what to farm" is
# selected. Taken from OK-WW's own sub_configs.
OKWW_SUBS = {
    "Tacet Suppression": ["DailyTask.json/Which Tacet Suppression to Farm"],
    "Forgery Challenge": ["DailyTask.json/Which Forgery Challenge to Farm"],
    "Simulation Challenge": ["DailyTask.json/Material Selection"],
}
_LIST = {
    "Which to Farm": r"support_tasks\s*=\s*\[([^\]]*)\]",
    "Material Selection": r"material_option_list\s*=\s*\[([^\]]*)\]",
}
# The serial keys and the task file whose `self.structure = [...]` sums to the list
# length; upstream raises IndexError past it (v3.7.4: TacetTask.py:18 [4, 5, 5, 7]
# and :69 / :111-112, index = serial - 1 must be < 21; ForgeryTask.py:23
# [5, 5, 5, 5] and :39 / :63-64, serial must be <= 20).
_SERIAL = {"Which Tacet Suppression to Farm": "TacetTask.py", "Which Forgery Challenge to Farm": "ForgeryTask.py"}
_STRUCTURE = re.compile(r"self\.structure\s*=\s*\[([\d,\s]+)\]")


def _okww_src_text(okww_dir, fname: str) -> "tuple[Path | None, str | None]":
    """Read an OK-WW task source file, warning once per condition when unreadable."""
    if not okww_dir:
        return None, None
    f = Path(okww_dir) / "data" / "apps" / "ok-ww" / "working" / "src" / "task" / fname
    try:
        text = f.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        why = f"{type(exc).__name__}: {exc}"
        if _said.get(f"src:{f}") != why:
            log.debug("读不到 OK-WW 自己的源码 %s（%s）", f.name, why)
            _warn_once(f"src:{f}", why, "读不到鸣潮脚本的选项源码，手机上鸣潮的候选和改值核对用不了", exc_info=True)
        return f, None
    _said.pop(f"src:{f}", None)
    return f, text


def _okww_cases(okww_dir) -> dict[str, list[str]]:
    """The dropdown candidates are read from OK-WW's **own source**, never invented here."""
    _f, text = _okww_src_text(okww_dir, "DailyTask.py")
    if text is None:
        return {}
    return {k: vals for k, pat in _LIST.items()
            if (m := re.search(pat, text, re.S)) and (vals := re.findall(r"""['"]([^'"]+)['"]""", m.group(1)))}


def _okww_index_display(key: str, value) -> "str | None":
    """Human-readable label for WuWa F2 serial keys; None for non-serial keys."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    from ark_relay.core.wuwa_tables import wuwa_forgery, wuwa_tacet  # noqa: PLC0415
    if key == "Which Tacet Suppression to Farm":
        return wuwa_tacet.sets_label(value)
    return wuwa_forgery.label(value) if key == "Which Forgery Challenge to Farm" else None


def read_okww(automas_dir, okww_dir) -> dict:
    """Values, candidates and Chinese names. Every Chinese name comes from the
    ok.po that ships with OK-WW (`Forgery Challenge` is officially 「凝素领域」,
    `Tacet Suppression` 「无音区」). Tacet Suppression and Forgery Challenge indices
    carry echo-set / weapon-material options and display names from wuwa_tables.
    """
    out: dict = {"values": {}, "options": {}, "labels": {}, "display": {}, "readonly": {}, "subs": OKWW_SUBS}
    from ark_relay.core import plan  # noqa: PLC0415
    from ark_relay.core.wuwa_tables import wuwa_forgery, wuwa_tacet  # noqa: PLC0415
    zh = plan._okww_zh(Path(okww_dir) if okww_dir else None)
    cases = _okww_cases(okww_dir)
    idx_tables = {"Which Tacet Suppression to Farm": wuwa_tacet, "Which Forgery Challenge to Farm": wuwa_forgery}
    for mapping, readonly in ((OKWW_SHOWN, False), (OKWW_READONLY, True)):
        for name, wanted in mapping.items():
            f = okww_file(automas_dir, name)
            if not f or not f.is_file():
                continue
            try:
                doc = json.loads(f.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                _warn_once(str(f), f"{type(exc).__name__}: {exc}",
                           "鸣潮母本 %s 读不到（%s），手机页上它那几项这次不显示", f.name, f"{type(exc).__name__}: {exc}")
                continue
            _said.pop(str(f), None)
            for key in wanted:
                if key not in doc:
                    continue
                path = f"{name}/{key}"
                if zh.get(key):
                    out["labels"][path] = zh[key]
                if readonly:
                    out["readonly"][path] = doc[key]
                    continue
                out["values"][path] = doc[key]
                if key in cases:
                    out["options"][path] = [[zh.get(v, v), v] for v in cases[key]]
                elif key in idx_tables:
                    out["options"][path] = [[lbl, idx] for idx, lbl in idx_tables[key].choices()]
                if (disp := _okww_index_display(key, doc[key])) is not None:
                    out["display"][path] = disp
    return out


def write_okww(automas_dir, path: str, value, okww_dir=None) -> tuple[bool, str]:
    """Write one phone-editable OK-WW master value. A dropdown key (_LIST) only takes
    one of the candidates read from OK-WW's own source (`okww_dir`): upstream sends
    any 「Which to Farm」 that is not Tacet or Forgery to the simulation domain
    (v3.7.4, DailyTask.py:125-127), so a stray string would farm the wrong thing
    without a word. When the source cannot be read nothing can be checked, and nothing
    is written."""
    name, _, key = str(path).partition("/")
    if key in OKWW_READONLY.get(name, ()):
        return False, f"{key} 在手机上是只读的（死命令：残象聚落只刷{'、'.join(ONLY_NESTS)}）"
    if key not in OKWW_SHOWN.get(name, ()):
        return False, f"{path} 不在手机可改的清单里，已拒绝"
    f = okww_file(automas_dir, name)
    if not f or not f.is_file():
        return False, f"找不到 OK-WW 的母本 {name}"
    try:
        doc = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        log.debug("鸣潮母本 %s 读不出来（%s: %s）", name, type(exc).__name__, exc)
        log.warning("鸣潮母本读不出来，手机上的改动没写", exc_info=True)
        return False, f"OK-WW 的母本 {name} 读不出来（{type(exc).__name__}），没改"
    if not isinstance(doc, dict):
        return False, f"OK-WW 的母本 {name} 不是一张设置表，没改"
    if key not in doc:
        return False, f"{name} 里没有「{key}」这一项，已拒绝（设置里本来没有它，中继不会自己新建）"
    before = doc[key]
    if isinstance(before, bool):
        new: object = bool(value)
    elif isinstance(before, int):
        try:
            new = int(value)
        except (TypeError, ValueError):
            return False, f"「{key}」要一个整数，收到 {value!r}"
        if key in _SERIAL:
            sf, text = _okww_src_text(okww_dir, _SERIAL[key])
            m = _STRUCTURE.search(text) if text is not None else None
            if text is not None and not m:
                why = "ValueError: 没有 self.structure 这一行"
                if _said.get(f"src:{sf}") != why:
                    log.debug("读不到 OK-WW 自己的源码 %s（%s）", sf.name, why)
                    _warn_once(f"src:{sf}", why, "读不到鸣潮脚本的选项源码，手机上鸣潮的候选和改值核对用不了", exc_info=True)
            if not m:
                return False, f"读不到 OK-WW 自己的列表，核对不了「{key}」能填几，没改"
            top = sum(int(x) for x in re.findall(r"\d+", m.group(1)))
            if not 1 <= new <= top:
                return False, f"「{key}」只能是 1 到 {top}（OK-WW 的列表就这么多个），收到 {new}，已拒绝"
    else:
        new = str(value)
        if key in _LIST:
            if not (allowed := _okww_cases(okww_dir).get(key)):
                return False, f"读不到 OK-WW 自己的候选列表，核对不了「{key}」，没改"
            if new not in allowed:
                return False, f"「{key}」只能是 {'、'.join(allowed)} 之一，收到 {new!r}，已拒绝"
    b_disp = _okww_index_display(key, before)
    b_s = f"{before}（{b_disp}）" if b_disp else repr(before)
    if before == new:
        return True, f"「{key}」本来就是 {b_s}，没有改动"
    doc[key] = new
    try:
        backup_file(f, "phone")
        atomic_write_text(f, json.dumps(doc, ensure_ascii=False, indent=2))
        now = json.loads(f.read_text(encoding="utf-8")).get(key)
    except (OSError, ValueError) as exc:
        log.debug("鸣潮母本 %s 写的时候出错（%s: %s）", name, type(exc).__name__, exc)
        log.warning("鸣潮母本写不进去", exc_info=True)
        return False, f"OK-WW 的母本 {name} 写的时候出错（{type(exc).__name__}）"
    if now != new:
        return False, f"写了但没生效：「{key}」现在是 {now!r}"
    n_disp = _okww_index_display(key, now)
    return True, f"「{key}」：{b_s} → {f'{now}（{n_disp}）' if n_disp else repr(now)}"


# The items that show up on the phone for tasks that list them by hand.
MAAEND_SHOWN: dict[str, tuple[str, ...]] = {
    "AutoCollect": (
        "@enabled",
        # Besides the switch: which days and which routes it gathers.
        "AutoCollectSchedule",          # Which days to gather (哪几天采)
        "AutoCollectValleyIV",
        "AutoCollectValleyIVRareItems",
        "AutoCollectValleyIVCommonItems",
        "AutoCollectWuling",
        "AutoCollectWulingRareItems",
        "AutoCollectWulingCommonItems",
        # The route lists stay listed for a MaaEnd still on the route format; a key with no definition and no
        # saved value is skipped quietly, so on v2.36 they show nothing once the master is migrated.
        "AutoCollectValleyIVRareRoutes",
        "AutoCollectValleyIVCommonRoutes",
        "AutoCollectWulingRareRoutes",
        "AutoCollectWulingCommonRoutes",
        "AutoCollectMode",              # Tick-list or target-inventory gathering
    ),
}

# Sanity tasks: the phone gets each one's whole option tree, straight from the
# MaaEnd definitions, so no choice MaaEnd offers is missing. MaaEnd itself puts
# exactly these two in the group "sanity_sink" (v2.30.0-rc.1 task declarations);
# any other task MaaEnd adds to that group is picked up too.
# ProtocolSpace sits before AutoEssence in the task list, so with both on it
# spends the sanity first.
MAAEND_TREE_TASKS: tuple[str, ...] = ("ProtocolSpace", "AutoEssence")
MAAEND_TREE_GROUP = "sanity_sink"


_HAN = re.compile(r"[一-鿿]")


_JSONC_CACHE: dict[tuple[str, int, int], bytes] = {}
_JSONC_CACHE_MAX = 256
_JSONC_CACHE_LOCK = threading.Lock()


def _strip_jsonc(text: str) -> str:
    """用 C 速严格 JSON 快路径 + 成熟开源 json5 回退解析带 // / /* */ 注释与尾逗号的 JSONC 文本，并输出标准 JSON 串。

    完整保留字符串内的 `https://`、`,}` 与正则量词 `\\d{6,}`，彻底淘汰手写字符状态机。
    """
    import msgspec  # noqa: PLC0415
    try:
        msgspec.json.decode(text)
        return text
    except ValueError:
        pass
    import json5  # noqa: PLC0415
    return json.dumps(json5.loads(text), ensure_ascii=False)


def jsonc(path: Path) -> dict:
    """读取 MaaEnd JSON / JSONC 定义文件：热路径走 (path, mtime_ns, size) 有界缓存 + C 速 msgspec.json.decode。

    - 严格 JSON 文件直接由 msgspec.json.decode（缺依赖时退回 json.loads）毫秒级解析，绝不进入 json5；
    - 仅当严格 JSON 解析抛 ValueError/DecodeError（确实含 // 注释或尾逗号）时回退 _strip_jsonc（json5），
      并将规范化后的标准 JSON 字节按 (path_str, mtime_ns, size) 缓存（文件任意变更自动失效）；
    - 缓存只存标准 JSON 字节，每次命中再 C 速解码成独立 dict，零共享可变对象污染且 336KB 仅 ~1 ms。
    """
    import msgspec  # noqa: PLC0415
    p = Path(path)
    st = p.stat()
    path_str = str(p)
    cache_key = (path_str, st.st_mtime_ns, st.st_size)
    with _JSONC_CACHE_LOCK:
        cached = _JSONC_CACHE.get(cache_key)
    if cached is not None:
        return msgspec.json.decode(cached)

    raw = p.read_bytes()
    try:
        data, norm_bytes = msgspec.json.decode(raw), raw
    except ValueError:
        norm_bytes = _strip_jsonc(raw.decode("utf-8")).encode("utf-8")
        data = msgspec.json.decode(norm_bytes)

    with _JSONC_CACHE_LOCK:
        for k in [k for k in _JSONC_CACHE if k[0] == path_str and k != cache_key]:
            _JSONC_CACHE.pop(k, None)
        if len(_JSONC_CACHE) >= _JSONC_CACHE_MAX and cache_key not in _JSONC_CACHE:
            _JSONC_CACHE.pop(next(iter(_JSONC_CACHE)), None)
        _JSONC_CACHE[cache_key] = norm_bytes
    return data


class _Locale:
    """`$key` -> Chinese. On a miss, strip the `$` and return it as is. Never invent one."""

    def __init__(self, maaend_dir: Path | None) -> None:
        self.table: dict[str, str] = {}
        if not maaend_dir:
            return
        f = Path(maaend_dir) / "locales" / "interface" / "zh_cn.json"
        try:
            self.table = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            _warn_once("locale", f"{f}: {type(exc).__name__}", "读不到 MaaEnd 的中文语言包，手机上只能显示英文键名")
            return
        _said.pop("locale", None)

    def __call__(self, ref: object) -> str:
        s = str(ref or "")
        return self.table.get(s[1:], s[1:]) if s.startswith("$") else s


def maaend_master(automas_dir) -> Path | None:
    d = master_config_dir(automas_dir, "mxu-MaaEnd.json")
    return (d / "mxu-MaaEnd.json") if d else None


def _maaend_instance(doc: dict) -> dict:
    """The AUTO-MAS instance (id "automas"), as plan.py and sanity_plan read it;
    the first one when none is marked (11-08 [D-08]: a second instance listed
    first had its tasks edited instead)."""
    ins = [i for i in (doc.get("instances") or []) if isinstance(i, dict)]
    return next((i for i in ins if i.get("id") == "automas" or i.get("name") == "AUTO-MAS"),
                ins[0] if ins else {})


def _maaend_task(doc: dict, name: str) -> dict | None:
    return next((t for t in _maaend_instance(doc).get("tasks", []) if t.get("taskName") == name), None)


def set_maaend_enabled(task: dict, on: bool, controller_name) -> bool:
    """Switch a MaaEnd task on or off the way MXU's own UI saves it; True when
    anything changed.

    MXU keeps a per-controller copy of the switch: on every save
    (`src/stores/appStore.ts` generateConfig) it writes
    `enabledByController = cacheTaskEnabledForController(cache, inst.controllerName,
    enabled)` (`src/utils/taskControllerCache.ts`, the same at v2.7.1 and v2.8.0):
    no controller name -> the cache as it was; otherwise `{...cache,
    [controllerName]: enabled}`, so a bare boolean (spread to nothing) becomes a
    dict and other controllers' entries are kept. Writing only `enabled` leaves a
    stale copy that MXU reads when the instance moves to another controller.
    `controller_name` is the task's instance's `controllerName`."""
    before = (task.get("enabled"), task.get("enabledByController"))
    task["enabled"] = on
    if controller_name:
        ctl = task.get("enabledByController")
        cache = dict(ctl) if isinstance(ctl, dict) else {}
        cache[str(controller_name)] = on
        task["enabledByController"] = cache
    return (task.get("enabled"), task.get("enabledByController")) != before


def _maaend_defs(maaend_dir) -> tuple[dict, dict]:
    """(option definitions, task declarations) for the whole MaaEnd install.

    Read from the files `interface.json` imports, which is MaaEnd's own list of
    where its definitions live (a task's file is not always tasks/<task>.json:
    AutoEssence is tasks/AutoEssence/AutoEssence.json). Option names are unique
    across the install, so one flat index is enough. A file that fails to parse
    is skipped and logged.
    """
    return _read_maaend_defs(maaend_dir)[:2]


def _read_maaend_defs(maaend_dir) -> "tuple[dict, dict, list[tuple[Path, str | None]], bool]":
    """_maaend_defs plus what it could not see: (opts, tasks, unread, listed).

    `unread` is every existing definition file that did not parse, with its raw
    text (None when it could not even be opened; a listed file that does not
    exist defines nothing and is not in it); `listed` is False when the file list is
    the fallback glob because interface.json - MaaEnd's own list - was unreadable.
    """
    opts, tasks, unread = {}, {}, []
    if not maaend_dir:
        return opts, tasks, unread, False
    root, files = Path(maaend_dir), []
    try:
        files = [root / rel for rel in (jsonc(root / "interface.json").get("import") or []) if isinstance(rel, str)]
    except (OSError, ValueError, TypeError) as exc:
        _warn_once("interface", f"{root}: {type(exc).__name__}", "读不到 MaaEnd 的 interface.json，退回按文件名找定义")
    else:
        _said.pop("interface", None)
    listed = bool(files)
    for f in (files or sorted((root / "tasks").glob("**/*.json"))):
        try:
            d = jsonc(f)
        except (OSError, ValueError, TypeError) as exc:
            log.debug("MaaEnd 定义文件读不了 %s: %s", f.name, exc)
            if not f.exists():
                continue            # nothing on disk: it defines nothing
            try:
                unread.append((f, f.read_text(encoding="utf-8", errors="replace")))
            except OSError:
                unread.append((f, None))
            continue
        for name, spec in (d.get("option") or {}).items():
            opts.setdefault(name, spec or {})
        for t in d.get("task") or []:
            if isinstance(t, dict) and t.get("name"):
                tasks.setdefault(t["name"], t)
    return opts, tasks, unread, listed


_SWITCH_ON = frozenset({"Yes", "yes", "Y", "y"})
_MD_IMAGE = re.compile(r"!\[[^\]]*\]\([^)]*\)\s*")


def _maaend_default(d: dict) -> dict | None:
    """The config entry MaaEnd would run for an option absent from the config,
    in the same shape the config uses. None when the definition gives no
    default (a select without default_case)."""
    kind = str(d.get("type") or "")
    if kind == "select":
        return {"type": "select", "caseName": d["default_case"]} if d.get("default_case") is not None else None
    if kind == "switch":
        return {"type": "switch", "value": str(d.get("default_case")) in _SWITCH_ON}
    if kind == "checkbox":
        return {"type": "checkbox", "caseNames": [str(x) for x in d.get("default_case") or []]}
    if kind == "input" and (boxes := [i for i in d.get("inputs") or [] if i.get("name")]):
        return {"type": "input", "values": {str(i["name"]): str(i.get("default", "")) for i in boxes}}
    return None


def read_maaend(automas_dir, maaend_dir) -> dict:
    """Returns `{"values": {"task/option": value},
    "options": {"task/option": [[Chinese label, value]]},
    "labels": {"task/option": Chinese name}}`. Empty when it cannot be read,
    and the page then hides that section.
    """
    out: dict = {"values": {}, "options": {}, "labels": {}}
    f = maaend_master(automas_dir)
    if not f or not f.is_file():
        # Said, so the phone page's missing section has a cause in the log.
        _warn_once("master", f"missing: {f}", "母本配置文件不在：%s（手机页那一段会标成读不到）", f or "没找到路径")
        return out
    try:
        doc = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        _warn_once("master", f"unreadable: {type(exc).__name__}: {exc}", "母本 mxu-MaaEnd.json 读不出来", exc_info=True)
        return out
    _said.pop("master", None)
    zh = _Locale(Path(maaend_dir) if maaend_dir else None)
    all_opts, all_tasks = _maaend_defs(maaend_dir)
    # A task the config still carries but no definition file declares any more.
    if all_tasks:
        # MXU's own entries (__MXU_WEBHOOK__ and the like) are not MaaEnd tasks and
        # never appear in its definitions; they are not orphans.
        out["orphans"] = sorted({t.get("taskName") for inst in doc.get("instances") or []
                                 for t in inst.get("tasks") or []
                                 if t.get("taskName") and not str(t.get("taskName")).startswith("__")
                                 and t.get("taskName") not in all_tasks})
    # The page must never show a raw key. Anything that fails to translate is
    # listed here, logged, and shown on the page as untranslated, not as English.
    # For the tree tasks the page also gets the shape of the tree: the task's
    # top-level options ("roots") and which choice opens which options
    # ("children", keyed by case name; a switch is keyed "true"/"false").
    # An option whose parent does not currently open it is still listed, with
    # the value MaaEnd would run if it were opened.
    # Options with several input boxes: [[Chinese label, input name]] per box;
    # their value is then {input name: text} instead of one string.
    out.update(untranslated=[], roots={}, children={}, inputs={})
    shown: dict[str, tuple[str, ...]] = dict(MAAEND_SHOWN)
    tree_tasks = list(MAAEND_TREE_TASKS) + sorted(
        n for n, t in all_tasks.items()
        if MAAEND_TREE_GROUP in (t.get("group") or []) and n not in MAAEND_TREE_TASKS)
    for n in tree_tasks:
        roots = [str(o) for o in (all_tasks.get(n) or {}).get("option") or []]
        seen, stack = [], list(reversed(roots))
        while stack:
            if (o := stack.pop()) not in seen:
                seen.append(o)
                stack.extend(reversed([str(sub) for c in (all_opts.get(o) or {}).get("cases") or [] for sub in c.get("option") or []]))
        shown[n] = ("@enabled", *seen)
        out["roots"][n] = [f"{n}/{o}" for o in roots]
    untranslated_items: list[tuple[str, str]] = []
    no_cases_items: list[str] = []
    for task_name, wanted in shown.items():
        if (task := _maaend_task(doc, task_name)) is None:
            continue
        decl = all_tasks.get(task_name) or {}
        out["labels"][f"{task_name}/@enabled"] = zh(decl.get("label") or f"$task.{task_name}.label")
        for opt in wanted:
            key = f"{task_name}/{opt}"
            if opt == "@enabled":
                out["values"][key] = bool(task.get("enabled"))
                continue
            d = all_opts.get(opt) or {}
            cur = (task.get("optionValues") or {}).get(opt)
            if cur is None:
                # Not in the config yet: MaaEnd then runs its default. Show the
                # default so the page can offer the choice (and write_maaend may
                # create the key, since the definition declares it).
                cur = _maaend_default(d) if d else None
                if cur is None and d.get("type") == "select":
                    # No declared default (ProtocolSpaceTab, the lines, the A/B
                    # sets): the value is unknown (None), the choices still go out.
                    cur = {"type": "select", "caseName": None}
                if cur is None:
                    continue
            label = zh(d.get("label"))
            if not label or label == d.get("label", "").lstrip("$") or not _HAN.search(label):
                out["untranslated"].append(key)
                untranslated_items.append((key, "找到了" if d else "找不到"))
            out["labels"][key] = _MD_IMAGE.sub("", str(label or "")).strip() or opt
            kind = str(cur.get("type") or d.get("type") or "")
            if kind == "switch":
                out["values"][key] = bool(cur.get("value"))
            elif kind == "select":
                out["values"][key] = cur.get("caseName")
            elif kind == "checkbox":
                out["values"][key] = list(cur.get("caseNames") or [])
            elif kind == "input":
                vals = cur.get("values") or {}
                boxes = [i for i in d.get("inputs") or [] if i.get("name")]
                if len(boxes) > 1:
                    out["values"][key] = {str(i["name"]): str(vals.get(i["name"], i.get("default", ""))) for i in boxes}
                    out["inputs"][key] = [[_MD_IMAGE.sub("", str(zh(i.get("label")) or "")).strip() or str(i["name"]), str(i["name"])] for i in boxes]
                else:
                    out["values"][key] = next(iter(vals.values()), "")
            if task_name in tree_tasks:
                kids = {("true" if str(c["name"]) in _SWITCH_ON else "false") if kind == "switch" else str(c["name"]): sub
                        for c in d.get("cases") or []
                        if c.get("name") is not None and (sub := [f"{task_name}/{o}" for o in c.get("option") or []])}
                if kids:
                    out["children"][key] = kids
            if kind in ("select", "checkbox"):
                cases = [[_MD_IMAGE.sub("", str(zh(c.get("label")) or "")).strip() or str(c.get("name")), str(c.get("name"))]
                         for c in (d.get("cases") or []) if c.get("name")]
                if cases:
                    out["options"][key] = cases
                else:
                    if key not in out["untranslated"]:
                        out["untranslated"].append(key)
                    # Missing definition already explains absent cases; only report
                    # no_cases separately when the option definition itself exists.
                    if d:
                        no_cases_items.append(key)
    if untranslated_items:
        sig = "|".join(f"{k}:{st}" for k, st in sorted(untranslated_items))
        if len(untranslated_items) == 1:
            _warn_once("maaend_untranslated", sig, "MaaEnd 选项 %s 没有中文名（定义%s），手机页会标成没翻译", *untranslated_items[0])
        else:
            desc = "、".join(f"{k}（定义{st}）" for k, st in untranslated_items)
            _warn_once("maaend_untranslated", sig, "MaaEnd 有 %d 个选项没有中文名（%s），手机页会标成没翻译", len(untranslated_items), desc)
    else:
        _said.pop("maaend_untranslated", None)
    if no_cases_items:
        _warn_once("maaend_no_cases", "|".join(sorted(no_cases_items)),
                   "MaaEnd 选项 %s 是选择项但没有可选值，手机页只能给个文本框", "、".join(no_cases_items))
    else:
        _said.pop("maaend_no_cases", None)
    return out


def write_maaend(automas_dir, maaend_dir, path: str, value) -> tuple[bool, str]:
    """Change one item in the master copy. Write only what already exists, then
    read it back -- the same rule as `commands._set_config`.
    """
    task_name, _, opt = str(path).partition("/")
    f = maaend_master(automas_dir)
    if not f or not f.is_file():
        return False, "找不到 MaaEnd 的母本配置"
    try:
        doc = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        log.debug("MaaEnd 母本 %s 读不出来（%s: %s）", f.name, type(exc).__name__, exc)
        log.warning("终末地母本读不出来，手机上的改动没写", exc_info=True)
        return False, f"MaaEnd 的母本读不出来（{type(exc).__name__}），没改"
    if (task := _maaend_task(doc, task_name)) is None:
        return False, f"母本里没有任务 {task_name}，已拒绝"
    label, kind, cur, box = task_name, "@enabled", None, None
    if opt == "@enabled":
        before = bool(task.get("enabled"))
        ctrl, ctl = _maaend_instance(doc).get("controllerName"), task.get("enabledByController")
        ctrl_mismatch = bool(ctrl and isinstance(ctl, dict) and str(ctrl) in ctl and bool(ctl[str(ctrl)]) != bool(value))
        if before == bool(value) and not ctrl_mismatch:
            return True, f"{task_name} 本来就是{'开' if before else '关'}着的"
        set_maaend_enabled(task, bool(value), ctrl)
    else:
        d = _maaend_defs(maaend_dir)[0].get(opt) or {}
        if not d:
            # The values a write may take come from MaaEnd's own definition of the item:
            # without it nothing can be checked, and nothing is written.
            log.warning("读不到 MaaEnd 对 %s 的 %s 的定义，手机上的改动没写", task_name, opt)
            return False, f"读不到 MaaEnd 自己对 {opt} 的定义，核对不了，没改"
        # The value must be one this item itself declares; no filling in whatever
        allowed = {str(c.get("name")) for c in (d.get("cases") or [])}
        cur = (task.get("optionValues") or {}).get(opt)
        if cur is None:
            # Only a key MaaEnd's own definition declares for this task may be
            # created, in the shape the definition gives it; nothing else is
            # invented.
            made = _maaend_default(d)
            if made is None and d.get("type") == "select" and str(value) in allowed:
                # A select with no default_case (ProtocolSpaceTab, the three
                # lines, the four A/B sets): created with the value being written.
                made = {"type": "select", "caseName": None}
            if made is None:
                return False, f"{task_name} 里没有 {opt} 这一项，已拒绝（设置里本来没有它，中继不会自己新建）"
            cur = task.setdefault("optionValues", {})[opt] = made
            log.info("母本里 %s 还没有 %s，按 MaaEnd 定义建了这一项：%r", task_name, opt, made)
        kind = str(cur.get("type") or "")
        if kind == "switch":
            before = bool(cur.get("value"))
            if isinstance(value, bool):
                cur["value"] = value
            elif str(value).lower() in ("true", "false"):
                cur["value"] = str(value).lower() == "true"
            else:
                return False, f"{opt} 是开关，只接受真或假，收到的是 {value!r}"
        elif kind == "select":
            before = cur.get("caseName")
            if str(value) not in allowed:
                return False, f"{opt} 不认识取值 {value!r}，它只接受 {sorted(allowed)}"
            cur["caseName"] = str(value)
        elif kind == "checkbox":
            before = list(cur.get("caseNames") or [])
            picked = [str(v) for v in (value if isinstance(value, list) else [value])]
            if not set(picked) <= allowed:
                return False, f"{opt} 里有不认识的取值：{sorted(set(picked) - allowed)}"
            if not picked:
                return False, f"{opt} 不能一个都不选"
            cur["caseNames"] = picked
        elif kind == "input":
            vals = cur.setdefault("values", {})
            boxes = {str(i["name"]): i for i in d.get("inputs") or [] if i.get("name")}
            if isinstance(value, dict):
                # Several boxes: change only the ones named.
                want = {str(k): str(v) for k, v in value.items()}
            else:
                if not (name := next(iter(vals), "") or next(iter(boxes), "")):
                    return False, f"{opt} 没有可填的输入框"
                want = {name: str(value)}
            if (unknown := sorted(set(want) - set(boxes or vals))):
                return False, f"{opt} 没有这些输入框：{unknown}"
            for name, text in want.items():
                if (rule := (boxes.get(name) or {}).get("verify")) and not re.fullmatch(rule, text):
                    return False, f"{opt} 的 {name} 填的 {text!r} 不合格式（{rule}）"
            box = next(iter(want))
            before = dict(vals) if len(want) > 1 or isinstance(value, dict) else vals.get(box)
            vals.update(want)
        else:
            return False, f"{opt} 是没见过的类型 {kind!r}，不敢动"
        label = f"{task_name} 的 {opt}"
    try:
        backup_file(f, "phone")
        atomic_write_text(f, json.dumps(doc, ensure_ascii=False, indent=2))
    except OSError as exc:
        log.debug("MaaEnd 母本 %s 写的时候出错（%s: %s）", f.name, type(exc).__name__, exc)
        log.warning("终末地母本写不进去", exc_info=True)
        return False, f"MaaEnd 的母本写的时候出错（{type(exc).__name__}），原文件没动"
    try:
        back_task = _maaend_task(json.loads(f.read_text(encoding="utf-8")), task_name) or {}
    except (OSError, ValueError) as exc:
        return False, f"{label} 写进去之后读不回来（{type(exc).__name__}），没确认改成"
    if kind == "@enabled":
        if (now := back_task.get("enabled")) is not task["enabled"]:
            return False, f"{task_name} 的开关写进去之后读出来和写的不一样，没改成"
        return True, f"{label}：{before!r} → {now!r}"
    if (back := (back_task.get("optionValues") or {}).get(opt)) != cur:
        return False, f"{label} 写进去之后读出来和写的不一样，没改成"
    now = (back.get({"switch": "value", "select": "caseName", "checkbox": "caseNames"}[kind]) if kind != "input"
           else back.get("values") if isinstance(before, dict) else (back.get("values") or {}).get(box))
    return True, f"{label}：{before!r} → {now!r}"


def prune_maaend_orphans(automas_dir, maaend_dir) -> tuple[list[str], str]:
    """Remove config entries for tasks this MaaEnd no longer has. Returns (removed, note).

    A dead entry (MaaEnd v2.28 dropped AutoUseSpMedication, for one) would be
    warned about on the phone page every day; it is removed instead.

    It never removes an entry MaaEnd still defines. Two independent signals are
    required, because the definition index alone is not proof: a definition file
    that fails to parse makes every task it declares look absent. A task
    that is missing from the definitions **and** has no `task.<name>.label` in
    MaaEnd's own language pack is one MaaEnd does not know. On top of that it
    refuses outright - ([], reason) - when it cannot see every definition:
    interface.json (MaaEnd's list of definition files) unreadable, a listed file
    that cannot be opened, or a candidate named in a file that does not parse.
    MXU's internal entries (`__*`) are never touched. The file is backed up first.

    Every deletion and every refusal is a WARNING logged here, so it reaches the
    group (errwatch) each time: a deletion names each entry and whether it was
    switched on. The caller need not log the note again.
    """
    f = maaend_master(automas_dir)
    if not f or not f.is_file():
        return _prune_refused("找不到 MaaEnd 的母本")
    opts, tasks, unread, listed = _read_maaend_defs(maaend_dir)
    if why := _defs_blind(opts, tasks, unread, listed, for_prune=True):
        return _prune_refused(why)
    zh = _Locale(Path(maaend_dir) if maaend_dir else None)
    if not zh.table:
        return _prune_refused("读不到 MaaEnd 的语言包，不动配置")
    try:
        doc = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return _prune_refused(f"MaaEnd 的母本读不出来（{type(exc).__name__}），不动配置")
    removed, named = [], []        # 「name（开着/关着）」 for the warning
    for inst in doc.get("instances") or []:
        keep = []
        for t in inst.get("tasks") or []:
            name = str(t.get("taskName") or "")
            dead = bool(name and not name.startswith("__") and name not in tasks and f"task.{name}.label" not in zh.table)
            if dead and (why := _named_in_unread((name,), unread, "任务")):
                return _prune_refused(why)
            if dead:
                removed.append(name)
                named.append(f"{name}（{'开着' if t.get('enabled') else '关着'}）")
            else:
                keep.append(t)
        inst["tasks"] = keep
    if not removed:
        return [], ""
    try:
        bak = backup_file(f, "orphans")
        atomic_write_text(f, json.dumps(doc, ensure_ascii=False, indent=2))
        back = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return _prune_refused(f"删 MaaEnd 的死条目时写出错（{type(exc).__name__}），不动配置")
    left = [t.get("taskName") for inst in back.get("instances") or [] for t in inst.get("tasks") or []]
    if any(n in left for n in removed):
        return _prune_refused(f"删 MaaEnd 的死条目时写进去之后读出来和写的不一样，{bak.name} 是原样")
    msg = f"MaaEnd 这一版已经没有这些任务了，已从配置里删掉：{'、'.join(named)}（原文件备份为 {bak.name}）"
    # Every removal reaches the group under its own title (errwatch pushes WARNINGs).
    log.warning("%s", msg, extra=errwatch.alarm(texts.MAAEND_PRUNED, msg))
    return removed, (f"MaaEnd 这一版已经没有这些任务，配置里的死条目已清掉：{'、'.join(removed)}"
                     f"（原文件备份为 {bak.name}）")


def _prune_refused(note: str) -> tuple[list[str], str]:
    msg = f"MaaEnd 配置里失效的任务没有删：{note}"
    log.warning("%s", msg, extra=errwatch.alarm(texts.MAAEND_PRUNED_REFUSED, msg))
    return [], note


_COLLECT_ITEMS = {
    "AutoCollectValleyIVRareRoutes": ("AutoCollectValleyIVRareItems", {
        "Route4": ["item_plant_crylplant_1_2"], "Route5": ["item_plant_spcstone_1_1"],
        "Route6": ["item_plant_mushroom_1_1"], "Route13": ["item_plant_spcstone_1_2"],
        "Route14": ["item_plant_crylplant_1_1"]}),
    "AutoCollectValleyIVCommonRoutes": ("AutoCollectValleyIVCommonItems", {
        "CommonRoute1": ["item_plant_moss_spc_1"], "CommonRoute2": ["item_plant_moss_spc_2"]}),
    "AutoCollectWulingRareRoutes": ("AutoCollectWulingRareItems", {
        "Route1": ["item_plant_crylplant_2_1"], "Route2": ["item_plant_crylplant_2_2"],
        "Route3": ["item_plant_crylplant_1_3"], "Route7": ["item_plant_mushroom_2_1", "item_plant_spcstone_2_2"],
        "Route8": ["item_plant_mushroom_2_2"], "Route9": ["item_plant_spcstone_2_1"],
        "Route10": ["item_plant_mushroom_1_3"], "Route11": ["item_plant_spcstone_1_3"],
        "Route12": ["item_plant_mushroom_1_2"], "Route15": ["item_plant_crylplant_2_3"],
        "Route16": ["item_plant_spcstone_2_3"], "Route17": ["item_plant_mushroom_2_3"]}),
    "AutoCollectWulingCommonRoutes": ("AutoCollectWulingCommonItems", {
        "CommonRoute3": ["item_plant_tundra_insect_2"], "CommonRoute4": ["item_plant_tundra_insect_1"],
        "CommonRoute5": ["item_plant_grass_spc_1"], "CommonRoute6": ["item_plant_sp_3"],
        "CommonRoute7": ["item_plant_grass_spc_2"], "CommonRoute8": ["item_plant_sp_4"]}),
}
_COLLECT_SPLIT = {
    "AutoCollectRoutes": ("AutoCollectValleyIVRareRoutes", "AutoCollectWulingRareRoutes"),
    "AutoCollectCommonRoutes": ("AutoCollectValleyIVCommonRoutes", "AutoCollectWulingCommonRoutes"),
}


def _checkbox_to_switch(task: str, key: str, ov: dict, opts: dict, zh) -> "str | None":
    """Carry a checkbox of items over to the switch + `<key>Items` that replaced it.

    MaaEnd v2.31/v2.32 turned each 自动囤货 buy list (e.g.
    AutoStockBuyDailyGoodsValleyIV) from a checkbox of items into a switch whose
    on case opens `<key>Items`, a checkbox of the same item names. MaaEnd resets
    a saved value whose type changed to the default (「选项 "…" 的类型已从
    "checkbox" 变更为 "switch"，已重置为默认值」). The picks go to `<key>Items` unchanged; the switch is on when
    anything was picked and off when nothing was (an empty list bought nothing).
    Only that exact shape is translated, and only when every picked item is a
    choice of the new list - otherwise the value is left for the check to report.
    Returns the change line (named by MaaEnd's own Chinese labels: the option
    that opens it, then its own), or None when nothing was done.
    """
    cur, spec = ov.get(key) or {}, opts.get(key) or {}
    if cur.get("type") != "checkbox" or spec.get("type") != "switch":
        return None
    items = key + "Items"
    on = next((c for c in spec.get("cases") or [] if str(c.get("name")) in _SWITCH_ON), None)
    if not on or items not in (on.get("option") or []) or (opts.get(items) or {}).get("type") != "checkbox":
        return None
    picked = [str(x) for x in cur.get("caseNames") or []]
    valid = {c.get("name") for c in (opts.get(items) or {}).get("cases") or [] if c.get("name")}
    if any(x not in valid for x in picked):
        return None
    ov[key], ov[items] = {"type": "switch", "value": bool(picked)}, {"type": "checkbox", "caseNames": picked}
    parent = next((o for o in opts.values() if any(key in (c.get("option") or []) for c in o.get("cases") or [])), {})
    what = " · ".join(x for x in (zh(parent.get("label")), zh(spec.get("label"))) if x)
    return (f"{what or key}：改成了开关，设为{'开' if picked else '关'}"
            + (f"，原来勾的 {len(picked)} 样照旧勾上" if picked else "（原来一样都没勾）"))


def _stale_entry(entry: dict, opts: dict, tasks: dict) -> bool:
    """A closed-tab record whose task (definition read) carries a key MaaEnd no longer has."""
    return any(str(t.get("taskName") or "") in tasks
               and any(k not in opts for k in (t.get("optionValues") or {}))
               for t in entry.get("tasks") or [])


def _prune_recently_closed(doc: dict, opts: dict, tasks: dict) -> int:
    """Drop stale records from MXU's recentlyClosed list; returns how many went.

    MXU keeps the tabs the user closed under recentlyClosed, option values and
    all, and re-validates them on every load, logging 「已不存在」 for each dead
    key in them.
    """
    before = doc.get("recentlyClosed") or []
    kept = [e for e in before if not _stale_entry(e, opts, tasks)]
    if len(kept) != len(before):
        doc["recentlyClosed"] = kept
    return len(before) - len(kept)


def _defs_blind(opts, tasks, unread, listed, *, for_prune: bool = False) -> "str | None":
    """prune_maaend_orphans / migrate_maaend_options' refusal when it cannot see every definition."""
    noun, pfx = ("任务", "任务") if for_prune else ("选项", "")
    if (not tasks) if for_prune else (not opts or not tasks):
        return f"读不到 MaaEnd 的{noun}定义，不动配置"
    if not listed:
        return f"读不到 MaaEnd 的{pfx}定义{'清单' if for_prune else '文件清单'}（interface.json），不知道定义全不全，不动配置"
    if blind := [x.name for x, text in unread if text is None]:
        return f"MaaEnd 的{pfx}定义文件打不开（{'、'.join(blind)}），不知道里面有哪些{noun}，不动配置"
    return None


def _named_in_unread(keys, unread, noun: str = "选项") -> "str | None":
    """The refusal when a key about to be dropped is named in a file that did not parse."""
    for k in keys:
        if seen := [x.name for x, text in unread if f'"{k}"' in (text or "")]:
            return f"MaaEnd 的「{k}」不在读得出的{noun}定义里，但读不了的定义文件（{'、'.join(seen)}）里提到它；定义看不全，就不动配置"
    return None


def migrate_maaend_options(automas_dir, maaend_dir) -> tuple[list[str], str]:
    """Rewrite option values in the master that this MaaEnd no longer understands.

    Returns (changes, note). A key is dead only when its task's definition file
    was read successfully **and** the key is absent from the whole install's
    option index - a definition file that fails to parse must not make its
    options look dead (9 of MaaEnd v2.32's tasks take options from other files,
    e.g. StashBackpack.json, Location/*.json). So, as prune_maaend_orphans does,
    it refuses outright - ([], reason) - when it cannot see every definition:
    interface.json unreadable (the file list is a guess), a listed file that
    cannot be opened, or a key it would drop named in a file that does not parse.
    MXU's own `__*` tasks are never touched. The file is backed up first and
    read back after.
    """
    f = maaend_master(automas_dir)
    if not f or not f.is_file():
        return [], "找不到 MaaEnd 的母本"
    opts, tasks, unread, listed = _read_maaend_defs(maaend_dir)
    if why := _defs_blind(opts, tasks, unread, listed):
        return [], why

    zh = _Locale(Path(maaend_dir))
    try:
        doc = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [], f"MaaEnd 的母本读不出来（{type(exc).__name__}: {exc}）"
    # Items a new MaaEnd added that the master has no value for: what to pick is the
    # player's call (collecting on, the random menu, eating potions), not the relay's.
    changes, switched, asks = [], [], []
    for inst in doc.get("instances") or []:
        for task in inst.get("tasks") or []:
            name = str(task.get("taskName") or "")
            if not name or name.startswith("__") or name not in tasks or not isinstance(ov := task.get("optionValues"), dict):
                continue
            # 自动采集: one route list -> per-region switch + rare/common lists.
            for old, (valley, wuling) in _COLLECT_SPLIT.items():
                if old not in ov or valley in ov or wuling in ov:
                    continue
                picked = set((ov[old] or {}).get("caseNames") or [])
                for new in (valley, wuling):
                    mine = [c.get("name") for c in (opts.get(new) or {}).get("cases") or [] if c.get("name") in picked]
                    ov[new] = {"type": "checkbox", "caseNames": mine}
                    # On only where routes were picked: the old list ran exactly those.
                    ov.setdefault("AutoCollectValleyIV" if "ValleyIV" in new else "AutoCollectWuling", {"type": "switch", "value": bool(mine)})
                changes.append(f"{name}/{old} → 按区域拆成 {valley}、{wuling}（保留原来勾的 {len(picked)} 条）")
            for old, (new_key, items) in _COLLECT_ITEMS.items():
                if old not in ov or new_key in ov or new_key not in opts:
                    continue
                picked = list((ov[old] or {}).get("caseNames") or [])
                valid = {c.get("name") for c in (opts.get(new_key) or {}).get("cases") or [] if c.get("name")}
                mine, unknown = [], []
                for route in picked:
                    if (got := [i for i in items.get(route, []) if i in valid]):
                        mine.extend(i for i in got if i not in mine)
                    else:
                        unknown.append(route)
                ov[new_key] = {"type": "checkbox", "caseNames": mine}
                changes.append(f"{name}/{old} → {new_key}（原来勾的 {len(picked)} 条路线换成 {len(mine)} 样采集物"
                               + (f"；对不上的：{'、'.join(unknown)}" if unknown else "") + "）")
            for task_of, key in (("AutoCollect", "AutoCollectMode"), ("AutoEssence", "AutoEssenceMenu"), ("AutoEssence", "AutoUseSpMedication")):
                if name == task_of and key in opts and key not in ov:
                    asks.append(f"{name}/{key}")
            for k in list(ov):
                if line := _checkbox_to_switch(name, k, ov, opts, zh):
                    changes.append(line)
                    switched.append(k)
            dead = [k for k in list(ov) if k not in opts]
            if why := _named_in_unread(dead, unread):
                return [], why
            for k in dead:
                del ov[k]
            if dead:
                changes.append(f"{name} 去掉新版本没有的 {len(dead)} 项：{'、'.join(dead)}")
    if why := _named_in_unread((k for e in doc.get("recentlyClosed") or [] for t in e.get("tasks") or []
                                for k in (t.get("optionValues") or {}) if k not in opts), unread):
        return [], why
    if dropped := _prune_recently_closed(doc, opts, tasks):
        changes.append(f"清掉界面里 {dropped} 条「最近关闭」的旧记录（全是旧格式的设置）")
    if asks:
        _warn_once("migrate_ask", "、".join(asks),
                   "MaaEnd 新版本多了这几项、母本里还没有值，中继不替你挑：%s（在 MaaEnd 界面里选一次就有了）", "、".join(asks))
    else:
        _said.pop("migrate_ask", None)
    if not changes:
        return [], ""
    try:
        bak = backup_file(f, "migrate")
        atomic_write_text(f, json.dumps(doc, ensure_ascii=False, indent=2))
        back = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [], f"MaaEnd 母本改写出错（{type(exc).__name__}: {exc}）"
    what = next((w for inst in back.get("instances") or [] for t in inst.get("tasks") or []
                 for w in (("旧写法的项还在" if str(t.get("taskName") or "") in tasks and any(k not in opts for k in (t.get("optionValues") or {})) else ""),
                           ("改成开关的项还是多选" if any(((t.get("optionValues") or {}).get(k) or {}).get("type") == "checkbox" for k in switched) else "")) if w),
                "「最近关闭」里旧写法的项还在" if any(_stale_entry(e, opts, tasks) for e in back.get("recentlyClosed") or []) else None)
    if what:
        return [], f"写进去之后再读，{what}，{bak.name} 是原样"
    return changes, ("MaaEnd 换了版本后旧设置的写法它不认了，母本已按原意改写：\n"
                     + "\n".join(f"· {c}" for c in changes)
                     + f"\n（原文件备份为 {bak.name}）")

# This module's names that callers and tests say mastercfg.<name> for; pyflakes and ruff
# count a listed name as used.
__all__ = ['MAAEND_SHOWN', 'MAAEND_TREE_GROUP', 'MAAEND_TREE_TASKS', 'MAA_AWARD', 'MAA_AWARD_PATHS', 'MAA_DRONES', 'MAA_DRONES_PATH', 'MAA_SINGLETON_TASKS', 'OKWW_READONLY', 'OKWW_SHOWN', 'OKWW_SUBS', '_LIST', '_last_error', '_maa_infrast', '_maa_tasks', '_okww_cases', '_write_maa_copies', 'log', 'maa_master', 'maaend_master', 'migrate_maaend_options', 'okww_file', 'prune_maaend_orphans', 'read_maa', 'read_maaend', 'read_okww', 'set_maaend_enabled', 'write_maa', 'write_maaend', 'write_okww']
