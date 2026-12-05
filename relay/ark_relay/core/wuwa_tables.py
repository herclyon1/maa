"""鸣潮强敌/周本、凝素领域、无音区序号与名称掉落对照表。

优先从本机 OK-WW 任务定义（`FarmEchoTask.py` / `ForgeryTask.py` / `TacetTask.py`）和本地 JSON
配置覆写动态读取，读不到或解析失败时自动回退到现役已实测默认值，不因游戏新增周本/副本/声骸炸掉。
"""
from __future__ import annotations

import ast
import json
import logging
import os
import threading
import types
from pathlib import Path

from ark_relay.core.config import okww_root

log = logging.getLogger("ark.wuwa_tables")

_TASK_REL = ("data", "apps", "ok-ww", "working", "src", "task")
_CFG_REL = ("data", "apps", "ok-ww", "working", "configs", "ark_wuwa_tables.json")
_JSON_CACHE: dict[str, tuple[tuple[int, int], dict]] = {}
# 按 (路径, (mtime_ns, size)) 记录已告警的损坏对照表，避免每次查询刷屏重复报警。
_BAD_WARNED: dict[str, tuple[int, int]] = {}
_AST_WARNED: dict[str, tuple[int, int]] = {}
_LOCK = threading.Lock()       # the caches above: the phone and the engine read from their own threads


def _okww_from_automas(automas_dir) -> "Path | None":
    """若给定 AUTO-MAS 目录，从其 scripts.yaml 里 OK-WW 脚本（type OkwwConfig）的
    Info.RootPath 读取 OK-WW 安装路径。"""
    if not automas_dir:
        return None
    from ark_relay.core import mastercfg  # noqa: PLC0415 - mastercfg imports config, keep this module light
    sc = Path(automas_dir) / "config" / mastercfg.SCRIPTS
    try:
        doc = mastercfg.read(sc)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        log.warning("调度程序的脚本设置读不了，鸣潮对照表不从它找鸣潮脚本的位置", exc_info=True)
        log.debug("读 %s 失败：%s: %s", sc, type(exc).__name__, exc)
        return None
    for entry, node in mastercfg.iter_nodes(doc):
        if entry.get("type") == "OkwwConfig":
            path = str((node.get("Info") or {}).get("RootPath") or "").strip()
            if path:
                return Path(path)
    return None


def _candidate_okww_roots(okww_dir=None, automas_dir=None) -> list[Path]:
    """按优先级收集存在的本机 OK-WW 根目录（显式参数 → 环境变量 → AUTO-MAS 配置 → 默认安装路径）。"""
    raw: list[Path] = []
    if okww_dir:
        raw.append(Path(okww_dir))
    if env_dir := os.environ.get("ARK_OKWW_DIR", "").strip():
        raw.append(Path(env_dir))
    if am_root := _okww_from_automas(automas_dir):
        raw.append(am_root)
    default_root = Path(okww_root())
    if default_root.exists():
        raw.append(default_root)
    out: list[Path] = []
    seen: set[str] = set()
    for p in raw:
        key = str(p)
        if key not in seen:
            seen.add(key)
            out.append(p)
    return out


def _task_file(filename: str, okww_dir=None, automas_dir=None) -> "Path | None":
    """定位 OK-WW 本地任务源码文件（支持标准 working/src/task 与精简测试目录）。"""
    for root in _candidate_okww_roots(okww_dir=okww_dir, automas_dir=automas_dir):
        for cand in (root.joinpath(*_TASK_REL, filename), root / "src" / "task" / filename):
            if cand.is_file():
                return cand
    return None


def _parse_file_ast(path: "Path | None") -> "ast.Module | None":
    if path is None:
        return None
    try:
        return ast.parse(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, SyntaxError, ValueError) as exc:
        try:
            st = path.stat()
            sig = (st.st_mtime_ns, st.st_size)
        except OSError:
            sig = (0, 0)
        with _LOCK:
            said = _AST_WARNED.get(str(path)) == sig
            _AST_WARNED[str(path)] = sig
        if not said:
            log.warning("鸣潮脚本的任务定义读不了，鸣潮对照表这一项用内置默认值", exc_info=True)
            log.debug("解析 %s 失败：%s: %s", path, type(exc).__name__, exc)
        return None


def _assign_matches(target: ast.AST, attr_name: str) -> bool:
    if isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name):
        return target.value.id == "self" and target.attr == attr_name
    return isinstance(target, ast.Name) and target.id == attr_name


def read_okww_int(filename: str, attr_name: str, default: int, okww_dir=None, automas_dir=None) -> int:
    """从 OK-WW 本地任务源码 AST 中读取正整数属性（如 `self.total_weekly_number = 9`），失败回退 default。"""
    tree = _parse_file_ast(_task_file(filename, okww_dir=okww_dir, automas_dir=automas_dir))
    if tree is None:
        return default
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign):
            continue
        if not any(_assign_matches(t, attr_name) for t in node.targets):
            continue
        if isinstance(node.value, ast.Constant) and isinstance(node.value.value, int) and not isinstance(node.value.value, bool):
            if node.value.value > 0:
                return node.value.value
    return default


def _read_structure_total(filename: str, default: int, okww_dir=None, automas_dir=None) -> int:
    """从 OK-WW 任务源码 AST 中读取 `self.structure = [...]` 求和（或 `total_number`），失败回退 default。"""
    tree = _parse_file_ast(_task_file(filename, okww_dir=okww_dir, automas_dir=automas_dir))
    if tree is None:
        return default
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign):
            continue
        if not any(_assign_matches(t, "structure") for t in node.targets):
            continue
        if isinstance(node.value, (ast.List, ast.Tuple)):
            nums = [
                elt.value for elt in node.value.elts
                if isinstance(elt, ast.Constant) and isinstance(elt.value, int) and not isinstance(elt.value, bool)
            ]
            if nums and len(nums) == len(node.value.elts) and sum(nums) > 0:
                return sum(nums)
    return read_okww_int(filename, "total_number", default, okww_dir=okww_dir, automas_dir=automas_dir)


def read_okww_boss_levels(
    okww_dir=None,
    automas_dir=None,
    default: tuple[str, ...] = ("50", "60", "70", "80", "90"),
) -> tuple[str, ...]:
    """从 OK-WW `FarmEchoTask.py` 的 `config_type['Boss Level']['options']` 读取等级列表，失败回退 default。"""
    tree = _parse_file_ast(_task_file("FarmEchoTask.py", okww_dir=okww_dir, automas_dir=automas_dir))
    if tree is None:
        return default
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign):
            continue
        hit = False
        for t in node.targets:
            if (isinstance(t, ast.Subscript)
                    and isinstance(t.value, ast.Attribute)
                    and t.value.attr == "config_type"
                    and isinstance(t.slice, ast.Constant)
                    and t.slice.value == "Boss Level"):
                hit = True
        if not hit:
            continue
        try:
            val = ast.literal_eval(node.value)
        except (ValueError, SyntaxError):
            continue
        if isinstance(val, dict) and isinstance(val.get("options"), (list, tuple)):
            opts = [str(n) for x in val["options"] if (n := _to_pos_int(x)) is not None]
            if opts:
                return tuple(sorted(dict.fromkeys(opts), key=int))
    return default


def _local_override_paths(okww_dir=None) -> list[Path]:
    """本地 JSON 对照表覆写候选路径（显式环境变量 → OK-WW configs → 中继 state 目录）。"""
    cands: list[Path] = []
    if env_f := os.environ.get("ARK_WUWA_TABLES_FILE", "").strip():
        cands.append(Path(env_f))
    if okww_dir:
        cands.append(Path(okww_dir).joinpath(*_CFG_REL))
    if env_okww := os.environ.get("ARK_OKWW_DIR", "").strip():
        cands.append(Path(env_okww).joinpath(*_CFG_REL))
    if env_state := os.environ.get("ARK_STATE_DIR", "").strip():
        cands.append(Path(env_state) / "wuwa_tables.json")
    return cands


def _load_local_overrides(okww_dir=None) -> dict:
    """读取首个存在且合法的本地 JSON 对照表覆写（带 mtime/size 缓存）；损坏或非字典对象时告警再回退默认表。"""
    for p in _local_override_paths(okww_dir):
        try:
            st = p.stat()
        except OSError:
            continue
        key = str(p)
        sig = (st.st_mtime_ns, st.st_size)
        with _LOCK:
            cached = _JSON_CACHE.get(key)
        if cached and cached[0] == sig:
            return cached[1]
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            with _LOCK:
                _JSON_CACHE.pop(key, None)
                said = _BAD_WARNED.get(key) == sig
                _BAD_WARNED[key] = sig
            if not said:
                # WARNING 经 errwatch 直推企微群，严禁夹带路径或英文异常原文；原文仅记入 debug 日志。
                log.warning("鸣潮本地对照表格式坏了（第 %d 行附近），已改用内置默认表", exc.lineno)
                log.debug("鸣潮本地对照表解析失败：%s ｜ %s: %s", p, type(exc).__name__, exc)
            continue
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            with _LOCK:
                _JSON_CACHE.pop(key, None)
                said = _BAD_WARNED.get(key) == sig
                _BAD_WARNED[key] = sig
            if not said:
                if isinstance(exc, UnicodeDecodeError):
                    log.warning("鸣潮本地对照表编码坏了，已改用内置默认表")
                else:
                    log.warning("鸣潮本地对照表读不出，已改用内置默认表")
                log.debug("鸣潮本地对照表读取失败：%s ｜ %s: %s", p, type(exc).__name__, exc)
            continue
        if isinstance(data, dict):
            with _LOCK:
                _BAD_WARNED.pop(key, None)
                _JSON_CACHE[key] = (sig, data)
            return data
        with _LOCK:
            _JSON_CACHE.pop(key, None)
            said = _BAD_WARNED.get(key) == sig
            _BAD_WARNED[key] = sig
        if not said:
            log.warning("鸣潮本地对照表内容结构不对（顶层不是键值表），已改用内置默认表")
            log.debug("鸣潮本地对照表顶层类型错误：%s ｜ root=%s", p, type(data).__name__)
    return {}


def _to_pos_int(index) -> "int | None":
    """把序号安全转成正整数；布尔值、None、上标字符（如 `²`）、非十进制或 `<= 0` 一律返回 None。"""
    if isinstance(index, bool) or index is None:
        return None
    if isinstance(index, int):
        return index if index > 0 else None
    s = str(index).strip()
    if not s or not s.isdecimal():
        return None
    try:
        val = int(s)
    except ValueError:
        return None
    return val if val > 0 else None


def _make_wuwa_boss():
    # 1-based 序号 -> (名称, 所在地区)；现役已实测默认表，可由本地配置动态扩展/覆盖。
    BOSSES: dict[int, tuple[str, str]] = {
        1: ("天傀劫煞", "瑝珑·梦州"),
        2: ("万囿牢·朽躯", "瑝珑·梦州"),
        3: ("梦魇亚当·重锤", "索拉里斯之极·拉海洛"),
        4: ("无铭探索者", "索拉里斯之极·拉海洛"),
    }

    def _merged(okww_dir=None) -> dict[int, tuple[str, str]]:
        extra = _load_local_overrides(okww_dir).get("bosses")
        if not isinstance(extra, dict):
            return BOSSES
        out = dict(BOSSES)
        for k, v in extra.items():
            idx = _to_pos_int(k)
            if idx is None:
                continue
            if isinstance(v, (list, tuple)) and len(v) >= 1 and str(v[0]).strip():
                out[idx] = (str(v[0]).strip(), str(v[1]).strip() if len(v) >= 2 else "")
            elif isinstance(v, str) and v.strip():
                out[idx] = (v.strip(), "")
        return out

    def label(index: int, okww_dir=None) -> str:
        """返回人话名称；对照表未登记时直说「第 N 个」，绝不瞎编。"""
        idx = _to_pos_int(index)
        row = _merged(okww_dir).get(idx) if idx is not None else None
        return row[0] if row else f"第 {index} 个"

    def choices(okww_dir=None) -> list[tuple[int, str]]:
        """返回手机页选项列表 [(序号, 名称), ...]。"""
        tbl = _merged(okww_dir)
        return [(i, tbl[i][0]) for i in sorted(tbl)]

    def total_weekly_count(okww_dir=None, automas_dir=None) -> int:
        """优先从 OK-WW `FarmEchoTask.py` 动态读取周本总数，读不到回退 9。"""
        return read_okww_int("FarmEchoTask.py", "total_weekly_number", 9,
                             okww_dir=okww_dir, automas_dir=automas_dir)

    def total_boss_count(okww_dir=None, automas_dir=None) -> int:
        """优先从 OK-WW `FarmEchoTask.py` 动态读取强敌总数，读不到回退 20。"""
        return read_okww_int("FarmEchoTask.py", "total_boss_number", 20,
                             okww_dir=okww_dir, automas_dir=automas_dir)

    return types.SimpleNamespace(
        BOSSES=BOSSES,
        label=label,
        choices=choices,
        total_weekly_count=total_weekly_count,
        total_boss_count=total_boss_count,
    )


wuwa_boss = _make_wuwa_boss()
BOSSES = wuwa_boss.BOSSES


def _make_wuwa_forgery():
    # 1-based 序号 -> (副本名, 武器材料类别, 地区)；可由本地配置动态扩展/覆盖。
    FORGERY: dict[int, tuple[str, str, str]] = {
        1: ("陨翼云渊", "迅刀", "瑝珑·梦州"),
        2: ("静灭云渊", "音感仪", "瑝珑·梦州"),
        3: ("裂斩云渊", "长刃", "瑝珑·梦州"),
        4: ("碎蚀云渊", "臂铠", "瑝珑·梦州"),
        5: ("沉熄云渊", "佩枪", "瑝珑·梦州"),
        6: ("荒蓁旧殿", "迅刀", "索拉里斯之极·拉海洛"),
        7: ("残照终课", "音感仪", "索拉里斯之极·拉海洛"),
        8: ("灾逆旧殿", "长刃", "索拉里斯之极·拉海洛"),
        9: ("虚诞终课", "臂铠", "索拉里斯之极·拉海洛"),
        10: ("余烬终课", "佩枪", "索拉里斯之极·拉海洛"),
        11: ("赦罪庭园", "迅刀", "黎那汐塔"),
        12: ("浸礼海渊", "音感仪", "黎那汐塔"),
        13: ("赞颂庭园", "长刃", "黎那汐塔"),
        14: ("祝祭海渊", "臂铠", "黎那汐塔"),
        15: ("告解海渊", "佩枪", "黎那汐塔"),
        16: ("熔毁废都", "迅刀", "瑝珑·今州"),
        17: ("旋雾之森", "音感仪", "瑝珑·今州"),
        18: ("侵蚀废都", "长刃", "瑝珑·今州"),
        19: ("流月之森", "臂铠", "瑝珑·今州"),
        20: ("欲燃之森", "佩枪", "瑝珑·今州"),
    }

    def _merged(okww_dir=None) -> dict[int, tuple[str, str, str]]:
        extra = _load_local_overrides(okww_dir).get("forgery")
        if not isinstance(extra, dict):
            return FORGERY
        out = dict(FORGERY)
        for k, v in extra.items():
            idx = _to_pos_int(k)
            if idx is None or not isinstance(v, (list, tuple)) or len(v) < 2:
                continue
            nm, mat = str(v[0]).strip(), str(v[1]).strip()
            reg = str(v[2]).strip() if len(v) >= 3 else ""
            if nm and mat:
                out[idx] = (nm, mat, reg)
        return out

    def label(index: int, okww_dir=None) -> str:
        """返回展示名（如「凝素领域·陨翼云渊（迅刀）」）；未登记则如实说明。"""
        idx = _to_pos_int(index)
        hit = _merged(okww_dir).get(idx) if idx is not None else None
        if not hit:
            return f"凝素领域（第 {index} 个，对照表没登记）"
        return f"凝素领域·{hit[0]}（{hit[1]}）"

    def reward(index: int, okww_dir=None) -> str:
        """返回对应武器突破材料说明。"""
        idx = _to_pos_int(index)
        hit = _merged(okww_dir).get(idx) if idx is not None else None
        return f"{hit[1]}突破材料" if hit else "武器突破材料"

    def choices(okww_dir=None) -> list[tuple[int, str]]:
        """返回手机页/快照选项列表，按 F2 列表顺序排列。"""
        tbl = _merged(okww_dir)
        return [(i, f"{i} · {tbl[i][1]}（{tbl[i][0]}）") for i in sorted(tbl)]

    def total_count(okww_dir=None, automas_dir=None) -> int:
        """优先从 OK-WW `ForgeryTask.py` 的 `structure` 动态计算总数，读不到回退 20。"""
        return _read_structure_total("ForgeryTask.py", len(FORGERY),
                                     okww_dir=okww_dir, automas_dir=automas_dir)

    return types.SimpleNamespace(
        FORGERY=FORGERY,
        label=label,
        reward=reward,
        choices=choices,
        total_count=total_count,
    )


wuwa_forgery = _make_wuwa_forgery()
FORGERY = wuwa_forgery.FORGERY


def _make_wuwa_tacet():
    TACET: dict[int, tuple[str, tuple[str, str]]] = {
        1: ("沉心域", ("衔梦照世之心", "茜染怀想之花")),
        2: ("烬心域", ("衔梦照世之心", "镜影流电之瞬")),
        3: ("方擎西峰", ("羽落空尘之歌", "冥途夜行之灯")),
        4: ("玄幽东岳", ("羽落空尘之歌", "清邪荡煞之心")),
        5: ("落日堤屿", ("雪落无声之愿", "剪心辑梦之影")),
        6: ("冰原运输港", ("听唤语义之愿", "长路启航之星")),
        7: ("加拉尔冠阶", ("长路启航之星", "斑驳粉饰之沫")),
    }

    def _table(day: "str | None", okww_dir=None) -> dict:
        """当前版本的无音区表，合并本地 JSON 覆写。`day` 不再用来选表（3.7 之前的旧表已退场），
        留着只为调用方不用改签名。"""
        _ = day
        extra = _load_local_overrides(okww_dir).get("tacet")
        if not isinstance(extra, dict):
            return TACET
        out = dict(TACET)
        for k, v in extra.items():
            idx = _to_pos_int(k)
            if idx is None or not isinstance(v, (list, tuple)) or len(v) < 2:
                continue
            nm = str(v[0]).strip()
            pair = v[1]
            if nm and isinstance(pair, (list, tuple)) and len(pair) == 2:
                s1, s2 = str(pair[0]).strip(), str(pair[1]).strip()
                if s1 and s2:
                    out[idx] = (nm, (s1, s2))
        return out

    def label(index: int, day: "str | None" = None, okww_dir=None) -> str:
        """返回无音区名称（如「无音区·玄幽东岳」）；未登记则明确说明。"""
        idx = _to_pos_int(index)
        hit = _table(day, okww_dir).get(idx) if idx is not None else None
        return f"无音区·{hit[0]}" if hit else f"第 {index} 个无音区（对照表没登记）"

    def sets(index: int, day: "str | None" = None, okww_dir=None) -> "tuple[str, str] | None":
        """返回该无音区固定掉落的两套声骸名；未登记返回 None。"""
        idx = _to_pos_int(index)
        if idx is None:
            return None
        hit = _table(day, okww_dir).get(idx)
        return hit[1] if hit else None

    def sets_label(index: int, day: "str | None" = None, okww_dir=None) -> str:
        """供快照与遥控页展示的两套声骸拼接名。"""
        pair = sets(index, day, okww_dir)
        if not pair:
            return f"第 {index} 个无音区（声骸套装没登记）"
        return " ＋ ".join(pair)

    def choices(day: "str | None" = None, okww_dir=None) -> list[tuple[int, str]]:
        """返回手机页/快照无音区选项列表，按 F2 列表顺序排列。"""
        tbl = _table(day, okww_dir)
        return [(i, " ＋ ".join(tbl[i][1])) for i in sorted(tbl)]

    def reward(index: int, day: "str | None" = None, okww_dir=None) -> str:
        """返回该无音区固定掉落产出说明。"""
        idx = _to_pos_int(index)
        hit = _table(day, okww_dir).get(idx) if idx is not None else None
        if not hit:
            return f"声骸（第 {index} 个无音区，套装没登记）"
        return "声骸套装 " + "、".join(hit[1]) + "（按无音区固定掉落）"

    def total_count(okww_dir=None, automas_dir=None) -> int:
        """优先从 OK-WW `TacetTask.py` 的 `structure` 动态计算总数，读不到回退 21。"""
        return _read_structure_total("TacetTask.py", 21,
                                     okww_dir=okww_dir, automas_dir=automas_dir)

    return types.SimpleNamespace(
        TACET=TACET,
        _table=_table,
        label=label,
        sets=sets,
        sets_label=sets_label,
        choices=choices,
        reward=reward,
        total_count=total_count,
    )


wuwa_tacet = _make_wuwa_tacet()
TACET = wuwa_tacet.TACET
