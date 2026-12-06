"""AUTO-MAS 配置项中文标签与可选项提取层（解析 v5.8+/v5.10 Pydantic 配置模型）。

只把手机页面实际展示的 `SHOWN` 字段中文名随状态发给 App，避免整份大表撑爆单条消息体积。
"""
from __future__ import annotations

import ast
import logging
from pathlib import Path

log = logging.getLogger("ark.phone")

# 三个脚本分别对应各自的配置类，避免同名 section.key 串台。
_CLASS_OF = {"MaaUserConfig": "MAA", "MaaEndUserConfig": "MaaEnd",
             "OkwwUserConfig": "OK-WW"}


def _mas_model_files(automas_dir) -> tuple[list[Path], bool]:
    """定位 AUTO-MAS 配置模型源码文件（兼容 v5.7 单文件、v5.8/v5.9 config 包及 v5.10 repo+plugins 结构）。"""
    root = Path(automas_dir)
    roots: list[Path] = []
    # 优先匹配 v5.8+ config 包（避免 v5.10 升级后根目录残留的旧 app/models/config.py 盖掉新版）。
    for cand in (root / "repo" / "app" / "models" / "config",
                 root / "app" / "models" / "config"):
        if cand.is_dir():
            roots.append(cand)
            break
    else:
        for cand in (root / "repo" / "app" / "models",
                     root / "app" / "models"):
            if cand.is_dir():
                roots.append(cand)
                break
    if not roots:
        return [], False
    # v5.10+ 把各脚本适配器拆到 plugins/pypi/site-packages 下，一并纳入扫描。
    sp_candidates = [root / "plugins" / "pypi" / "site-packages"]
    if root.name == "repo":
        sp_candidates.append(root.parent / "plugins" / "pypi" / "site-packages")
    for sp in sp_candidates:
        if sp.is_dir():
            for pkg in sorted(sp.iterdir()):
                if not pkg.is_dir() or pkg.name.startswith(".") or pkg.name.endswith((".dist-info", ".egg-info")):
                    continue
                cfg_dir = pkg / "config"
                if cfg_dir.is_dir():
                    roots.append(cfg_dir)
            break
    files: list[Path] = []
    for base in roots:
        for f in sorted(base.rglob("*.py")):
            rel = f.relative_to(base).parts
            if any(p.startswith(".") or p in ("__pycache__", "legacy_config") for p in rel):
                continue
            files.append(f)
    return files, True


def _ast_dotted(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        left = _ast_dotted(node.value)
        return f"{left}.{node.attr}" if left else node.attr
    return None


def _ast_tail(node: ast.AST) -> str:
    """The last segment of a dotted name (`typing.Annotated` -> `Annotated`); "" when not a name."""
    name = _ast_dotted(node)
    return name.rsplit(".", 1)[-1] if name else ""


def _ast_str(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _ast_str(node.left), _ast_str(node.right)
        if left is not None and right is not None:
            return left + right
    return None


def _ast_literal_options(expr: ast.AST, aliases: dict[str, list[str]]) -> list[str] | None:
    if isinstance(expr, ast.Name):
        return list(aliases[expr.id]) if expr.id in aliases else None
    if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.BitOr):
        if isinstance(expr.right, ast.Constant) and expr.right.value is None:
            return _ast_literal_options(expr.left, aliases)
        if isinstance(expr.left, ast.Constant) and expr.left.value is None:
            return _ast_literal_options(expr.right, aliases)
        return None
    if isinstance(expr, ast.Subscript):
        tail = _ast_tail(expr.value)
        if tail == "Literal":
            elts = expr.slice.elts if isinstance(expr.slice, ast.Tuple) else [expr.slice]
            vals = [e.value for e in elts if isinstance(e, ast.Constant) and isinstance(e.value, str)]
            return vals if vals and len(vals) == len(elts) else None
        if tail == "Annotated":
            if isinstance(expr.slice, ast.Tuple) and expr.slice.elts:
                return _ast_literal_options(expr.slice.elts[0], aliases)
        if tail in ("list", "List", "set", "Set", "tuple", "Tuple", "Optional"):
            inner = expr.slice.elts[0] if isinstance(expr.slice, ast.Tuple) and expr.slice.elts else expr.slice
            return _ast_literal_options(inner, aliases)
    return None


def _ast_group_type(expr: ast.AST) -> str | None:
    if isinstance(expr, ast.Subscript):
        if _ast_tail(expr.value) == "Annotated" and isinstance(expr.slice, ast.Tuple) and expr.slice.elts:
            return _ast_group_type(expr.slice.elts[0])
        return None
    return _ast_dotted(expr)


def _ast_field_desc(value: ast.AST | None) -> str | None:
    if not isinstance(value, ast.Call):
        return None
    if _ast_tail(value.func) != "Field":
        return None
    for kw in value.keywords:
        if kw.arg == "description":
            text = _ast_str(kw.value)
            if text is not None and text.strip():
                return text.strip()
    return None


def _is_skipped_annotation(expr: ast.AST) -> bool:
    return _ast_tail(expr.value if isinstance(expr, ast.Subscript) else expr) in ("ClassVar", "ConfigCollection")


def _ann_fields(cls_node: ast.ClassDef):
    """Yield `(name, annotation, value)` for every public non-skipped annotated field on `cls_node`."""
    for stmt in cls_node.body:
        if not (isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name)):
            continue
        name = stmt.target.id
        if name.startswith("_") or _is_skipped_annotation(stmt.annotation):
            continue
        yield name, stmt.annotation, stmt.value


class _PydanticModelIndex:
    """用 AST 索引 AUTO-MAS v5.8+/v5.10 的 Pydantic ConfigGroup / DomainEntry 定义（支持跨文件继承）。"""

    def __init__(self, texts: list[str], names: list[str] | None = None, *, log_errors: bool = True) -> None:
        self.file_classes: list[dict[str, ast.ClassDef]] = []
        self.top_classes: dict[str, tuple[int, ast.ClassDef]] = {}
        self.literal_aliases: dict[str, list[str]] = {}
        self.tuple_aliases: dict[str, list[str]] = {}
        self._log_errors = log_errors
        for idx, text in enumerate(texts):
            fname = names[idx] if names and idx < len(names) else f"#{idx}"
            self._index_file(idx, text, fname)

    def _index_file(self, idx: int, text: str, fname: str = "") -> None:
        try:
            tree = ast.parse(text)
        except SyntaxError as exc:
            if self._log_errors:
                log.debug("解析 AUTO-MAS 配置模型文件 %s 语法失败：%s", fname or f"#{idx}", exc)
                log.info("解析调度程序设置说明文件失败，已跳过该文件", exc_info=True)
            self.file_classes.append({})
            return
        local_cls: dict[str, ast.ClassDef] = {}
        for stmt in tree.body:
            if isinstance(stmt, ast.ClassDef):
                local_cls[stmt.name] = stmt
                self.top_classes.setdefault(stmt.name, (idx, stmt))
            elif isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
                self._index_alias(stmt.targets[0].id, stmt.value)
            elif hasattr(ast, "TypeAlias") and isinstance(stmt, ast.TypeAlias) and isinstance(stmt.name, ast.Name):
                opts = _ast_literal_options(stmt.value, self.literal_aliases)
                if opts:
                    self.literal_aliases[stmt.name.id] = opts
        self.file_classes.append(local_cls)

    def _index_alias(self, name: str, value: ast.AST) -> None:
        opts = _ast_literal_options(value, self.literal_aliases)
        if opts:
            self.literal_aliases[name] = opts
        elif isinstance(value, (ast.Tuple, ast.List)):
            names = [n for e in value.elts if (n := _ast_dotted(e))]
            if names and len(names) == len(value.elts):
                self.tuple_aliases[name] = names

    def lookup(self, name: str, file_idx: int,
               outer_nested: dict[str, ast.ClassDef]) -> tuple[int, ast.ClassDef] | None:
        if name in outer_nested:
            return file_idx, outer_nested[name]
        if "." in name:
            owner, sub = name.split(".", 1)
            local = self.file_classes[file_idx]
            hit = (file_idx, local[owner]) if owner in local else self.top_classes.get(owner)
            if hit:
                h_idx, o_cls = hit
                for s in o_cls.body:
                    if isinstance(s, ast.ClassDef) and s.name == sub:
                        return h_idx, s
            return None
        if name in self.file_classes[file_idx]:
            return file_idx, self.file_classes[file_idx][name]
        return self.top_classes.get(name)

    def expand_bases(self, cls_node: ast.ClassDef) -> list[str]:
        names: list[str] = []
        for b in cls_node.bases:
            if isinstance(b, ast.Starred):
                sn = _ast_dotted(b.value)
                if sn and sn in self.tuple_aliases:
                    names.extend(self.tuple_aliases[sn])
            elif (bn := _ast_dotted(b)):
                names.append(bn)
        return names

    def group_fields(self, file_idx: int, cls_node: ast.ClassDef,
                     outer_nested: dict[str, ast.ClassDef], seen: set[int]) -> dict[str, dict]:
        if id(cls_node) in seen:
            return {}
        seen = seen | {id(cls_node)}
        fields: dict[str, dict] = {}
        for key, ann, val in _ann_fields(cls_node):
            desc = _ast_field_desc(val)
            if desc:
                fields[key] = {
                    "label": desc,
                    "options": _ast_literal_options(ann, self.literal_aliases),
                }
        for bn in self.expand_bases(cls_node):
            hit = self.lookup(bn, file_idx, outer_nested)
            if hit:
                for k, v in self.group_fields(hit[0], hit[1], outer_nested, seen).items():
                    fields.setdefault(k, v)
        return fields

    def entry_labels(self, file_idx: int, cls_node: ast.ClassDef, seen: set[int]) -> dict[str, dict]:
        if id(cls_node) in seen:
            return {}
        seen = seen | {id(cls_node)}
        nested = {s.name: s for s in cls_node.body if isinstance(s, ast.ClassDef)}
        found: dict[str, dict] = {}
        for grp, ann, _ in _ann_fields(cls_node):
            gtype = _ast_group_type(ann)
            hit = self.lookup(gtype, file_idx, nested) if gtype else None
            if hit:
                for key, info in self.group_fields(hit[0], hit[1], nested, set()).items():
                    found[f"{grp}.{key}"] = info
        for bn in self.expand_bases(cls_node):
            hit = self.lookup(bn, file_idx, {})
            if hit:
                for path, info in self.entry_labels(hit[0], hit[1], seen).items():
                    found.setdefault(path, info)
        return found


def _pydantic_labels(texts: list[str], names: list[str] | None = None) -> dict[str, dict[str, dict]]:
    """从 Pydantic 模型文本提取 `{游戏: {"Group.Key": {"label": 中文名, "options": 可选项}}}`。"""
    out: dict[str, dict[str, dict]] = {"MAA": {}, "MaaEnd": {}, "OK-WW": {}}
    index = _PydanticModelIndex(texts, names=names)
    for file_idx, local_cls in enumerate(index.file_classes):
        for name, cls_node in local_cls.items():
            game = _CLASS_OF.get(name)
            if game:
                out[game].update(index.entry_labels(file_idx, cls_node, set()))
    return out


def _mas_labels(automas_dir) -> dict:
    """读取三个游戏在 AUTO-MAS v5.8+/v5.10 Pydantic 模型里的字段中文标注与合法枚举值。"""
    out: dict = {"MAA": {}, "MaaEnd": {}, "OK-WW": {}}
    if not automas_dir:
        return out
    model_files, found_dir = _mas_model_files(automas_dir)
    if not found_dir:
        log.info("找不到调度程序的设置说明目录，手机上只能显示英文选项名")
        return out
    texts: list[str] = []
    names: list[str] = []
    for f in model_files:
        try:
            texts.append(f.read_text(encoding="utf-8", errors="replace"))
            names.append(f.name)
        except OSError:
            log.debug("读取 AUTO-MAS 配置模型文件失败：%s", f)
            log.info("读取调度程序设置说明文件失败，已跳过该文件", exc_info=True)
            continue
    for game, items in _pydantic_labels(texts, names=names).items():
        if items:
            out[game].update(items)
    return out


# 仅向手机下发页面实际展示的字段名，避免 150+ 字段撑爆单条状态包。
SHOWN = (
    "Info.Stage", "Info.StageMode", "Info.MedicineNumb", "Info.SeriesNumb",
    "Info.Annihilation",
    "Stage.Stage", "Stage.StageMode", "Stage.MedicineNumb", "Stage.SeriesNumb",
    "Task.Annihilation", "Task.IfFight", "Task.IfActivityFirst",
    "Task.ActivityStageIndex", "Task.ActivityMedicineNumb",
    "Task.IfProtocolSpace", "Task.IfAutoEssence",
    "Task.IfAutoUseSpMedication", "Task.SanityTaskType",
    "Task.AutoEssenceSpecifiedLocation",
    "Task.WhichToFarm", "Task.WhichTacetSuppressionToFarm",
    "Task.WhichForgeryChallengeToFarm", "Task.MaterialSelection",
    "Task.FarmNightmareNestForDailyEcho", "Task.TaskIndex",
)


def _options(cfg) -> dict:
    """整理发往手机的状态字段中文名表（读不到时静默回退英文，不影响状态上报）。"""
    out: dict = {"MAA": {}, "MaaEnd": {}, "OK-WW": {}}
    try:
        names: dict = {}
        for game, items in _mas_labels(getattr(cfg, "automas_dir", None)).items():
            for path, info in items.items():
                if path not in SHOWN:
                    continue
                names[f"{game}|{path}"] = info["label"]
        out["_labels"] = names
    except Exception:
        log.warning("AUTO-MAS 的中文标注读不到", exc_info=True)
    return out
