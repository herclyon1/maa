"""校验本机已安装的 AUTO-MAS 版本是否完整保留了中继依赖的所有配置项与 HTTP 接口契约。

已彻底淘汰海外 GitHub AST 爬虫（api.github.com / raw.githubusercontent.com / gh api），
纯离线扫描本机 AUTO-MAS 安装目录或导出的模型目录/单文件：
1. 自动识别本机安装版本（res/version.json 或 pyproject.toml）；
2. 读取本机配置模型源码：
   - v5.8+ / v5.10+：repo/app/models/config/*.py（或 app/models/config/*.py），以及
     plugins/pypi/site-packages/*/config/*.py 中的插件适配器模型；
   - 旧版回退：repo/app/models/config.py 或 app/models/config.py；
3. 读取本机后端路由源码（repo/app/api/*.py 或 app/api/*.py），核对中继依赖的全部 API 端点；
4. 与 relay/ark_relay/core/mastercfg.py（CONTRACT）及 preupdate.py 端点清单逐项比对。

用法：
    /opt/homebrew/bin/python3 scripts/mac/lib/automas_contract_watch.py --dir <AUTO-MAS目录> [--tag vX.Y.Z]
    /opt/homebrew/bin/python3 scripts/mac/lib/automas_contract_watch.py --file <模型文件或目录> [--tag vX.Y.Z]
    ARK_AUTOMAS_DIR=<AUTO-MAS目录> /opt/homebrew/bin/python3 scripts/mac/lib/automas_contract_watch.py

退出码：0 = 契约完全一致；2 = 发现配置项或接口变动；3 = 未提供有效本机目录或未解析到配置类。
"""
from __future__ import annotations

import ast
import fnmatch
import json
import os
import re
import sys
from pathlib import Path

CONFIG_DIR = "app/models/config"
CONFIG_PATH = "app/models/config.py"
API_DIR = "app/api"
_RELAY = Path(__file__).resolve().parents[3] / "relay"

_CLASS = re.compile(r"^class\s+(\w+)\s*(?:\(([^)]*)\))?\s*:", re.M)
_DEF = re.compile(r"^def\s+(\w+)\s*\(", re.M)
# A line at column 0 that is not blank, a comment or the close of a wrapped signature.
_TOP_LEVEL = re.compile(r"^(?=[^\s#)\]])", re.M)
_CALL = re.compile(r"\bConfigItem\(")
_STR = re.compile(r"""\s*(f?)(?:"([^"\\]*)"|'([^'\\]*)')\s*$""", re.S)
_KW = re.compile(r"""\b(legacy_group|legacy_name)\s*=\s*["']([^"']+)["']""")
WILD = "*"


# ------------------------------------------------------------------ upstream source (legacy ConfigItem)

def _call_args(text: str, start: int) -> str:
    """The text between the "(" at `start` - 1 and its matching ")", quotes respected."""
    depth, i, quote = 1, start, ""
    while i < len(text):
        c = text[i]
        if quote:
            if c == "\\":
                i += 1
            elif c == quote:
                quote = ""
        elif c in "\"'":
            quote = c
        elif c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return text[start:i]
        i += 1
    return text[start:]


def _split_top(args: str) -> list[str]:
    """`args` split at commas outside brackets and quotes."""
    out, depth, quote, cur = [], 0, "", []
    i = 0
    while i < len(args):
        c = args[i]
        if quote:
            if c == "\\" and i + 1 < len(args):
                cur.append(c)
                i += 1
                c = args[i]
            elif c == quote:
                quote = ""
        elif c in "\"'":
            quote = c
        elif c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
        elif c == "," and depth == 0:
            out.append("".join(cur))
            cur = []
            i += 1
            continue
        cur.append(c)
        i += 1
    if "".join(cur).strip():
        out.append("".join(cur))
    return out


def _literal(arg: str) -> str:
    """A string literal's value; an f-string as a pattern with "*" for each {...}
    (f"If{MAAEND_DELIVERY_TASK}" -> "If*"); WILD for anything else (a loop variable)."""
    m = _STR.match(arg)
    if not m:
        return WILD
    value = m.group(2) if m.group(2) is not None else m.group(3)
    return re.sub(r"\{[^}]*\}", "*", value) if m.group(1) else value


def _items(body: str) -> dict[tuple[str, str], "tuple[str, str] | None"]:
    """{(group, key): (legacy group, legacy key) or None} of the ConfigItem calls in `body`."""
    out: dict = {}
    for m in _CALL.finditer(body):
        args = _split_top(_call_args(body, m.end()))
        if len(args) < 2:
            continue
        group, key = _literal(args[0]), _literal(args[1])
        kws = dict(_KW.findall(",".join(args[2:])))
        legacy = None
        if kws:
            legacy = (kws.get("legacy_group", group), kws.get("legacy_name", key))
        out[(group, key)] = legacy
    return out


def _helpers(text: str) -> dict[str, str]:
    """Module-level functions: name -> source, up to the next top-level line."""
    out = {}
    for m in _DEF.finditer(text):
        line_end = text.find("\n", m.end())
        nxt = _TOP_LEVEL.search(text, line_end + 1) if line_end >= 0 else None
        out[m.group(1)] = text[m.start():nxt.start() if nxt else len(text)]
    return out


def _parse_legacy(texts: list[str]) -> dict[str, dict]:
    """Legacy pre-v5.8 ConfigItem parser across one or more source texts."""
    if not any("ConfigItem(" in t for t in texts):
        return {}
    all_helpers: dict[str, str] = {}
    file_helpers: list[tuple[str, dict[str, str]]] = []
    for text in texts:
        h = _helpers(text)
        file_helpers.append((text, h))
        for name, src in h.items():
            all_helpers.setdefault(name, src)
    own: dict[str, dict] = {}
    bases: dict[str, str] = {}
    for text, helpers in file_helpers:
        marks = list(_CLASS.finditer(text))
        for i, cm in enumerate(marks):
            end = marks[i + 1].start() if i + 1 < len(marks) else len(text)
            nxt = _TOP_LEVEL.search(text, text.find("\n", cm.end()) + 1)
            if nxt and nxt.start() < end:
                end = nxt.start()
            body = text[cm.end():end]
            found = _items(body)
            for name in dict.fromkeys(re.findall(r"\b(\w+)\(self\)", body)):
                src = helpers.get(name) or all_helpers.get(name, "")
                for k, v in _items(src).items():
                    found.setdefault(k, v)
            own[cm.group(1)] = found
            bases[cm.group(1)] = (cm.group(2) or "").split(",")[0].strip()
    out = {}
    for name in own:
        merged: dict = {}
        seen, cur = set(), name
        while cur in own and cur not in seen:       # own items first, then the bases'
            seen.add(cur)
            for k, v in own[cur].items():
                merged.setdefault(k, v)
            cur = bases.get(cur, "")
        out[name] = merged
    return out


# ------------------------------------------------------------------ upstream source (v5.8+ Pydantic AST)

def _ast_dotted(node: ast.AST) -> "str | None":
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        left = _ast_dotted(node.value)
        return f"{left}.{node.attr}" if left else node.attr
    return None


def _ast_group_type(expr: ast.AST) -> "str | None":
    if isinstance(expr, ast.Subscript):
        name = _ast_dotted(expr.value)
        tail = name.rsplit(".", 1)[-1] if name else ""
        if tail == "Annotated" and isinstance(expr.slice, ast.Tuple) and expr.slice.elts:
            return _ast_group_type(expr.slice.elts[0])
        return None
    return _ast_dotted(expr)


def _is_skipped_ann(expr: ast.AST) -> bool:
    name = _ast_dotted(expr.value) if isinstance(expr, ast.Subscript) else _ast_dotted(expr)
    tail = name.rsplit(".", 1)[-1] if name else ""
    return tail in ("ClassVar", "ConfigCollection")


def _ast_legacy(expr: ast.AST, group: str, key: str) -> "tuple[str, str] | None":
    """Extract (legacy_group, legacy_name) from Annotated[T, ..., legacy(group=..., name=...)]."""
    if not (isinstance(expr, ast.Subscript) and isinstance(expr.slice, ast.Tuple)):
        return None
    name = _ast_dotted(expr.value)
    if not name or name.rsplit(".", 1)[-1] != "Annotated":
        return None
    for meta in expr.slice.elts[1:]:
        if not isinstance(meta, ast.Call):
            continue
        fn = _ast_dotted(meta.func)
        if not fn or fn.rsplit(".", 1)[-1] != "legacy":
            continue
        lg, ln = group, key
        if len(meta.args) >= 1 and isinstance(meta.args[0], ast.Constant) and isinstance(meta.args[0].value, str):
            lg = meta.args[0].value
        if len(meta.args) >= 2 and isinstance(meta.args[1], ast.Constant) and isinstance(meta.args[1].value, str):
            ln = meta.args[1].value
        for kw in meta.keywords:
            if isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
                if kw.arg == "group":
                    lg = kw.value.value
                elif kw.arg == "name":
                    ln = kw.value.value
        return (lg, ln)
    return None


class _PydanticModelIndex:
    """AST index over AUTO-MAS v5.8+/v5.10 Pydantic ConfigGroup / DomainEntry files."""

    def __init__(self, texts: list[str]) -> None:
        self.file_classes: list[dict[str, ast.ClassDef]] = []
        self.top_classes: dict[str, tuple[int, ast.ClassDef]] = {}
        self.tuple_aliases: dict[str, list[str]] = {}
        for idx, text in enumerate(texts):
            self._index_file(idx, text)

    def _index_file(self, idx: int, text: str) -> None:
        try:
            tree = ast.parse(text)
        except SyntaxError:
            self.file_classes.append({})
            return
        local_cls: dict[str, ast.ClassDef] = {}
        for stmt in tree.body:
            if isinstance(stmt, ast.ClassDef):
                local_cls[stmt.name] = stmt
                self.top_classes.setdefault(stmt.name, (idx, stmt))
            elif (isinstance(stmt, ast.Assign) and len(stmt.targets) == 1
                  and isinstance(stmt.targets[0], ast.Name)
                  and isinstance(stmt.value, (ast.Tuple, ast.List))):
                names = [n for e in stmt.value.elts if (n := _ast_dotted(e))]
                if names and len(names) == len(stmt.value.elts):
                    self.tuple_aliases[stmt.targets[0].id] = names
        self.file_classes.append(local_cls)

    def lookup(self, name: str, file_idx: int,
               outer_nested: dict[str, ast.ClassDef]) -> "tuple[int, ast.ClassDef] | None":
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

    def group_fields(self, file_idx: int, cls_node: ast.ClassDef, group: str,
                     outer_nested: dict[str, ast.ClassDef], seen: set[int]) -> dict[tuple[str, str], "tuple[str, str] | None"]:
        if id(cls_node) in seen:
            return {}
        seen = seen | {id(cls_node)}
        fields: dict[tuple[str, str], "tuple[str, str] | None"] = {}
        for stmt in cls_node.body:
            if not (isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name)):
                continue
            key = stmt.target.id
            if key.startswith("_") or _is_skipped_ann(stmt.annotation):
                continue
            fields[(group, key)] = _ast_legacy(stmt.annotation, group, key)
        for bn in self.expand_bases(cls_node):
            hit = self.lookup(bn, file_idx, outer_nested)
            if hit:
                for k, v in self.group_fields(hit[0], hit[1], group, outer_nested, seen).items():
                    fields.setdefault(k, v)
        return fields

    def entry_items(self, file_idx: int, cls_node: ast.ClassDef, seen: set[int]) -> dict[tuple[str, str], "tuple[str, str] | None"]:
        if id(cls_node) in seen:
            return {}
        seen = seen | {id(cls_node)}
        nested = {s.name: s for s in cls_node.body if isinstance(s, ast.ClassDef)}
        found: dict[tuple[str, str], "tuple[str, str] | None"] = {}
        for stmt in cls_node.body:
            if not (isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name)):
                continue
            grp = stmt.target.id
            if grp.startswith("_") or _is_skipped_ann(stmt.annotation):
                continue
            gtype = _ast_group_type(stmt.annotation)
            hit = self.lookup(gtype, file_idx, nested) if gtype else None
            if hit:
                for k, v in self.group_fields(hit[0], hit[1], grp, nested, set()).items():
                    found[k] = v
        for bn in self.expand_bases(cls_node):
            hit = self.lookup(bn, file_idx, {})
            if hit:
                for k, v in self.entry_items(hit[0], hit[1], seen).items():
                    found.setdefault(k, v)
        return found


def _parse_pydantic(texts: list[str]) -> dict[str, dict]:
    """Parse AUTO-MAS v5.8+/v5.10 Pydantic ConfigGroup / DomainEntry classes across files."""
    index = _PydanticModelIndex(texts)
    out: dict[str, dict] = {}
    for file_idx, local_cls in enumerate(index.file_classes):
        for name, cls_node in local_cls.items():
            items = index.entry_items(file_idx, cls_node, set())
            if items:
                out.setdefault(name, {}).update(items)
    return out


def parse(source: "str | dict[str, str] | list[str]") -> dict[str, dict]:
    """{class name: {(group, key): legacy or None}} for every config class in AUTO-MAS model
    source(s), supporting both pre-v5.8 ConfigItem and v5.8+/v5.10 Pydantic ConfigGroup models."""
    if isinstance(source, str):
        texts = [source]
    elif isinstance(source, dict):
        texts = list(source.values())
    else:
        texts = list(source)
    out = _parse_legacy(texts)
    for name, items in _parse_pydantic(texts).items():
        if items:
            merged = dict(out.get(name) or {})
            merged.update(items)
            out[name] = merged
    return out


# ------------------------------------------------------------------ upstream FastAPI route AST

_HTTP_METHODS = frozenset({"get", "post", "put", "delete", "patch", "api_route"})


def _join_route(prefix: str, subpath: str) -> str:
    left = (prefix or "").strip().rstrip("/")
    right = (subpath or "").strip()
    if right and not right.startswith("/"):
        right = "/" + right
    joined = (left + right) or "/"
    return re.sub(r"/{2,}", "/", joined)


def _str_const(node: ast.AST | None) -> "str | None":
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _router_prefix_from_call(call: ast.Call) -> "str | None":
    fn = _ast_dotted(call.func)
    if not fn or fn.rsplit(".", 1)[-1] != "APIRouter":
        return None
    for kw in call.keywords:
        if kw.arg == "prefix":
            return _str_const(kw.value) or ""
    return ""


def _parse_api_file(text: str) -> tuple[dict[str, str], list[tuple[str, str]], list[tuple[str, str, str]]]:
    """Return ({router_var: prefix}, [(router_var, route_path)], [(parent_var, child_expr, extra_prefix)])."""
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return {}, [], []
    routers: dict[str, str] = {}
    routes: list[tuple[str, str]] = []
    includes: list[tuple[str, str, str]] = []
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign) and isinstance(stmt.value, ast.Call):
            pref = _router_prefix_from_call(stmt.value)
            if pref is not None:
                for t in stmt.targets:
                    if isinstance(t, ast.Name):
                        routers[t.id] = pref
        elif isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
            call = stmt.value
            if isinstance(call.func, ast.Attribute) and call.func.attr == "include_router":
                parent = _ast_dotted(call.func.value) or ""
                child = _ast_dotted(call.args[0]) if call.args else ""
                extra = ""
                for kw in call.keywords:
                    if kw.arg == "prefix":
                        extra = _str_const(kw.value) or ""
                if parent and child:
                    includes.append((parent, child, extra))
        elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for dec in stmt.decorator_list:
                if not (isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute)):
                    continue
                if dec.func.attr not in _HTTP_METHODS:
                    continue
                owner = _ast_dotted(dec.func.value)
                if not owner:
                    continue
                sub = _str_const(dec.args[0]) if dec.args else None
                if sub is None:
                    for kw in dec.keywords:
                        if kw.arg == "path":
                            sub = _str_const(kw.value)
                if sub is not None:
                    routes.append((owner, sub))
    return routers, routes, includes


def parse_api_routes(source: "str | dict[str, str]") -> set[str]:
    """Extract full FastAPI route paths from AUTO-MAS app/api/*.py source(s)."""
    items = {"<inline>": source} if isinstance(source, str) else dict(source)
    parsed: dict[str, tuple[dict[str, str], list[tuple[str, str]], list[tuple[str, str, str]]]] = {
        k: _parse_api_file(v) for k, v in items.items()
    }
    # Package __init__.py prefixes: map (dir_key, child_module_stem) -> parent prefix.
    pkg_child_prefix: dict[tuple[str, str], str] = {}
    pkg_dir_prefix: dict[str, str] = {}
    for key, (routers, _routes, includes) in parsed.items():
        norm = key.replace("\\", "/")
        if norm.endswith("/__init__.py"):
            dir_key = norm.rsplit("/", 1)[0]
            default_pref = routers.get("router", "")
            if default_pref:
                pkg_dir_prefix[dir_key] = default_pref
            for parent, child, extra in includes:
                pref = _join_route(routers.get(parent, ""), extra) if extra else routers.get(parent, "")
                if pref:
                    mod = child.split(".", 1)[0]
                    pkg_child_prefix[(dir_key, mod)] = pref
    found: set[str] = set()
    for key, (routers, routes, includes) in parsed.items():
        norm = key.replace("\\", "/")
        dir_key = norm.rsplit("/", 1)[0] if "/" in norm else ""
        stem = norm.rsplit("/", 1)[-1].removesuffix(".py")
        inherited = pkg_child_prefix.get((dir_key, stem)) or pkg_dir_prefix.get(dir_key, "")
        # In-file sub-router include_router(_sub, prefix=...)
        eff = dict(routers)
        for parent, child, extra in includes:
            if child in eff and parent in eff:
                eff[child] = _join_route(_join_route(eff[parent], extra), eff[child])
        for owner, sub in routes:
            own_pref = eff.get(owner, "")
            if inherited and not own_pref.startswith("/api/"):
                full_pref = _join_route(inherited, own_pref) if own_pref else inherited
            else:
                full_pref = own_pref
            found.add(_join_route(full_pref, sub))
    return found


def compare_endpoints(routes: set[str], core_paths, *,
                      v510_update=(), legacy_update=(), version: str = "") -> list[str]:
    """Flag every AUTO-MAS HTTP path the relay depends on that is absent from `routes`."""
    have = _ver_key(version)
    gaps: list[str] = []
    for p in core_paths:
        if p not in routes:
            gaps.append(f"API {p}: endpoint missing (required by relay)")
    if "/api/update/check" in routes:
        upd_req = legacy_update
    elif have is not None and have < (5, 10, 0, 0, 0):
        upd_req = legacy_update
    else:
        upd_req = v510_update
    for p in upd_req:
        if p not in routes:
            gaps.append(f"API {p}: endpoint missing (required by relay preupdate)")
    return gaps


# ------------------------------------------------------------------ the comparison

def _defines(items: dict, group: str, key: str) -> bool:
    return any(fnmatch.fnmatchcase(group, g) and fnmatch.fnmatchcase(key, k) for g, k in items)


_TAG_VER = re.compile(r"v\d+\.\d+\.\d+(?:-beta\.\d+)?")


def _ver_key(version: str):
    m = _TAG_VER.search(str(version or ""))
    if not m:
        return None
    base, _, beta = m.group(0).lstrip("v").partition("-beta.")
    parts = [int(x) for x in base.split(".")]
    return (*parts, 0 if beta else 1, int(beta or 0))


def compare(classes: dict[str, dict], contract, moved: "dict[str, str] | None" = None,
            version: str = "", split_keys: "dict[tuple[str, str, str], str] | None" = None) -> list[str]:
    """One plain line per listed item `classes` (parse()) no longer keeps where the relay
    reads it; [] when every item is kept. `moved` is masuser.MOVED: those keys are read from
    their new group or from Info. `split_keys` is mastercfg.SPLIT_USER_KEYS: pre-split schemas
    keeping only the legacy key count as kept. When `version` is given, items introduced after
    it (`since`) are skipped."""
    moved = moved or {}
    split_keys = split_keys or {}
    have = _ver_key(version)
    out = []
    for it in contract:
        if have is not None and getattr(it, "since", ""):
            need = _ver_key(it.since)
            if need is not None and have < need:
                continue
        items = classes.get(it.owner)
        if items is None:
            out.append(f"{it.owner} {it.group}.{it.key}: class {it.owner} is gone (feature {it.use}; read by {it.source})")
            continue
        if _defines(items, it.group, it.key):
            continue
        if it.key in moved and _defines(items, "Info", it.key):
            continue
        legacy_key = split_keys.get((it.kind, it.group, it.key))
        if legacy_key and _defines(items, it.group, legacy_key):
            siblings = [k for (kd, g, k), lk in split_keys.items()
                        if kd == it.kind and g == it.group and lk == legacy_key]
            if not any(_defines(items, it.group, k) for k in siblings):
                continue
        # Moved: the release defines the key somewhere else and names the old place as its legacy.
        to = [f"{g}.{k}" for (g, k), legacy in items.items()
              if legacy == (it.group, it.key) and (g, k) != (it.group, it.key)]
        where = f"moved to {', '.join(to)}" if to else "no longer defined"
        out.append(f"{it.owner} {it.group}.{it.key}: {where} (feature {it.use}; read by {it.source})")
    return out


# ------------------------------------------------------------------ 本机已安装 AUTO-MAS 目录契约校验

def detect_local_version(path: Path) -> str:
    """从本机 AUTO-MAS 目录自动识别已安装版本号（res/version.json 或 pyproject.toml）。"""
    if not path.is_dir():
        return ""
    for cand in (path / "res" / "version.json", path / "repo" / "res" / "version.json"):
        if cand.is_file():
            try:
                data = json.loads(cand.read_text(encoding="utf-8"))
                ver = str(data.get("version") or "").strip()
                if ver:
                    return ver if ver.startswith(("v", "V")) else f"v{ver}"
            except (OSError, ValueError, TypeError, AttributeError):
                pass
    for cand in (path / "repo" / "pyproject.toml", path / "pyproject.toml"):
        if cand.is_file():
            try:
                m = re.search(r'(?m)^\s*version\s*=\s*["\']([^"\']+)["\']', cand.read_text(encoding="utf-8", errors="replace"))
                if m:
                    ver = m.group(1).strip()
                    ver = re.sub(r"b(\d+)$", r"-beta.\1", ver)
                    return ver if ver.startswith(("v", "V")) else f"v{ver}"
            except OSError:
                pass
    return ""


def _read_local(path: Path) -> dict[str, str]:
    """读取本机 AUTO-MAS 模型源码：支持单文件、v5.8+/v5.10+ 多文件目录（含插件适配器）及旧版单文件 config.py。"""
    if path.is_file():
        return {path.name: path.read_text(encoding="utf-8", errors="replace")}
    if not path.is_dir():
        raise FileNotFoundError(str(path))
    roots: list[Path] = []
    for cand in (path / "repo" / "app" / "models" / "config",
                 path / "app" / "models" / "config"):
        if cand.is_dir():
            roots.append(cand)
            break
    else:
        for legacy in (path / "repo" / "app" / "models" / "config.py",
                       path / "app" / "models" / "config.py"):
            if legacy.is_file():
                return {str(legacy): legacy.read_text(encoding="utf-8", errors="replace")}
        roots.append(path)
    sp = path / "plugins" / "pypi" / "site-packages"
    if sp.is_dir():
        for pkg in sorted(sp.iterdir()):
            if pkg.is_dir() and not pkg.name.startswith(".") and not pkg.name.endswith((".dist-info", ".egg-info")):
                if (pkg / "config").is_dir():
                    roots.append(pkg / "config")
    out: dict[str, str] = {}
    for base in roots:
        for f in sorted(base.rglob("*.py")):
            rel = f.relative_to(base).parts
            if any(p.startswith(".") or p in ("__pycache__", "legacy_config") for p in rel):
                continue
            out[str(f)] = f.read_text(encoding="utf-8", errors="replace")
    return out


def _read_local_api(path: Path) -> dict[str, str]:
    """读取本机 AUTO-MAS 目录下的 app/api/*.py 路由源码，用于核对中继依赖的 HTTP 接口。"""
    if not path.is_dir():
        return {}
    api_root = None
    for cand in (path / "repo" / "app" / "api", path / "app" / "api"):
        if cand.is_dir():
            api_root = cand
            break
    if api_root is None:
        return {}
    out: dict[str, str] = {}
    for f in sorted(api_root.rglob("*.py")):
        rel = f.relative_to(api_root).parts
        if any(p.startswith(".") or p == "__pycache__" for p in rel):
            continue
        out[str(f)] = f.read_text(encoding="utf-8", errors="replace")
    return out


def _relay_contract():
    sys.path.insert(0, str(_RELAY))
    from ark_relay.core import mastercfg as masuser, mastercfg as mascontract  # noqa: PLC0415
    return mascontract.CONTRACT, masuser.MOVED, masuser.SPLIT_USER_KEYS


def _relay_endpoints():
    sys.path.insert(0, str(_RELAY))
    from ark_relay.features import preupdate  # noqa: PLC0415
    return (
        preupdate._MAS_CORE_PATHS,
        preupdate._MAS_V510_UPDATE_PATHS,
        preupdate._MAS_LEGACY_UPDATE_PATHS,
    )


def main(argv: list[str]) -> int:
    """入口：仅校验本机已装 AUTO-MAS 目录或本地模型文件，零海外网络请求。"""
    tag, target = "", ""
    args = list(argv)
    while args:
        a = args.pop(0)
        if a == "--tag" and args:
            tag = args.pop(0)
        elif a in ("--file", "--dir") and args:
            target = args.pop(0)
        elif not a.startswith("-") and not target:
            target = a
        else:
            print(__doc__)
            return 3
    if not target:
        target = os.environ.get("ARK_AUTOMAS_DIR", "").strip()
    if not target:
        print("请指定本机 AUTO-MAS 安装目录或模型文件（--dir / --file，或设置环境变量 ARK_AUTOMAS_DIR）；本工具已停止远程爬 GitHub。")
        return 3

    contract, moved, split_keys = _relay_contract()
    core_eps, v510_eps, legacy_eps = _relay_endpoints()
    p = Path(target)
    try:
        sources = _read_local(p)
        api_sources = _read_local_api(p)
        detected = detect_local_version(p)
        tag = tag or detected or target
        classes = parse(sources)
    except (OSError, ValueError, KeyError) as exc:
        print(f"本机 AUTO-MAS 目录不可读：{type(exc).__name__}: {exc}")
        return 3
    if not classes:
        print(f"{tag}: {CONFIG_DIR} / {CONFIG_PATH} 未解析到配置模型类，请确认目录是否为 AUTO-MAS 安装目录")
        return 3
    gaps = compare(classes, contract, moved, version=tag, split_keys=split_keys)
    ep_count = 0
    if api_sources:
        routes = parse_api_routes(api_sources)
        ep_count = len(core_eps) + (len(legacy_eps) if "/api/update/check" in routes else len(v510_eps))
        gaps.extend(compare_endpoints(
            routes, core_eps, v510_update=v510_eps, legacy_update=legacy_eps, version=tag))
    if not gaps:
        ep_note = f" + {ep_count} API endpoints" if ep_count else ""
        print(f"{tag}: all {len(contract)} AUTO-MAS settings{ep_note} the relay reads are still there")
        return 0
    print(f"{tag}: {len(gaps)} of {len(contract)} AUTO-MAS settings/endpoints the relay reads changed:")
    for g in gaps:
        print(f"  - {g}")
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
