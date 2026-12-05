"""Wave-2 永久防复发硬门禁测试（只读扫描生产源码 relay/ark_relay/ 与 relay/boot_stages.py）。

守住 Wave-2 根治成果，防止下列 5 类已拔除的坏模式在后续迭代中回流：
1. 禁回归旧 AUTO-MAS v5.7 配置文件名（ScriptConfig.json / QueueConfig.json / PlanConfig.json）与 `def legacy(`；
2. 禁回归已拔除的后门/死兜底函数名（dedup_maa_task_queue / heal_maa_master /
   guard_maaend_protocol_space / _estop_stop_by_config_ids）；
3. 禁在生产代码字符串里出现直连海外域名 `cdn.jsdelivr.net` / `raw.githubusercontent.com`（注释与文档串除外）；
4. 禁直接往 `ConfigFile/` 写 `.bak` 备份文件（备份统一走 `ark_relay.core.config.backup_file`）；
5. 禁回归过期一次性试点 `#217`（`_OBS217_UNTIL`）或旧版 `TACET_BEFORE_3_7`。
"""
from __future__ import annotations

# ruff: noqa: PLC0415
import ast
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _parts import check, fails, require, run_parts, tmpdir

_SHARED = (check, fails, require, tmpdir)

RELAY = Path(__file__).resolve().parents[1]
PROD_PY_FILES = sorted(list((RELAY / "ark_relay").rglob("*.py")) + [RELAY / "boot_stages.py"])
PROD_TXT_FILES = sorted((RELAY / "ark_relay").rglob("*.py.txt"))


def _non_docstring_strings(tree: ast.AST) -> list[tuple[int, str]]:
    """提取 Python AST 中所有非 docstring 字符串常量（含 f-string 片段），跳过纯注释与模块/类/函数文档串。"""
    doc_ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            if (node.body and isinstance(node.body[0], ast.Expr)
                    and isinstance(node.body[0].value, ast.Constant)
                    and isinstance(node.body[0].value.value, str)):
                doc_ids.add(id(node.body[0].value))
    out: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in doc_ids:
            out.append((node.lineno, node.value))
    return out


def _part_no_legacy_v57_config_or_def_legacy():
    """门禁 1：禁回归旧 ScriptConfig.json / QueueConfig.json / PlanConfig.json 读写与 def legacy(。"""
    legacy_cfgs = ("ScriptConfig.json", "QueueConfig.json", "PlanConfig.json")
    cfg_hits: list[str] = []
    def_hits: list[str] = []

    for path in PROD_PY_FILES:
        rel = path.relative_to(RELAY).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "legacy":
                def_hits.append(f"{rel}:{node.lineno}")
        for lineno, text in _non_docstring_strings(tree):
            for cfg in legacy_cfgs:
                if cfg in text:
                    cfg_hits.append(f"{rel}:{lineno} ({cfg})")

    for path in PROD_TXT_FILES:
        rel = path.relative_to(RELAY).as_posix()
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            if re.search(r"\bdef\s+legacy\s*\(", stripped):
                def_hits.append(f"{rel}:{lineno}")
            for cfg in legacy_cfgs:
                if cfg in stripped:
                    cfg_hits.append(f"{rel}:{lineno} ({cfg})")

    check("生产源码零旧版 v5.7 ScriptConfig/QueueConfig/PlanConfig.json 读写", cfg_hits, [])
    check("生产源码零 def legacy( 回流", def_hits, [])


def _part_no_removed_backdoors():
    """门禁 2：禁回归已拔除的后门/死兜底函数名。"""
    forbidden = frozenset({
        "dedup_maa_task_queue",
        "heal_maa_master",
        "guard_maaend_protocol_space",
        "_estop_stop_by_config_ids",
    })
    hits: list[str] = []

    for path in PROD_PY_FILES:
        rel = path.relative_to(RELAY).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in forbidden:
                hits.append(f"{rel}:{node.lineno} def {node.name}")
            elif isinstance(node, ast.Name) and node.id in forbidden:
                hits.append(f"{rel}:{node.lineno} ref {node.id}")
            elif isinstance(node, ast.Attribute) and node.attr in forbidden:
                hits.append(f"{rel}:{node.lineno} attr {node.attr}")
        for lineno, text in _non_docstring_strings(tree):
            for name in forbidden:
                if name in text:
                    hits.append(f"{rel}:{lineno} str {name}")

    for path in PROD_TXT_FILES:
        rel = path.relative_to(RELAY).as_posix()
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if line.strip().startswith("#"):
                continue
            for name in forbidden:
                if name in line:
                    hits.append(f"{rel}:{lineno} {name}")

    check("生产源码零已拔除后门函数定义/引用", hits, [])


def _part_no_overseas_cdn_strings():
    """门禁 3：禁在生产代码字符串里出现直连海外域名 cdn.jsdelivr.net / raw.githubusercontent.com（注释与文档串除外）。"""
    domains = ("cdn.jsdelivr.net", "raw.githubusercontent.com")
    hits: list[str] = []

    for path in PROD_PY_FILES:
        rel = path.relative_to(RELAY).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        for lineno, text in _non_docstring_strings(tree):
            low = text.lower()
            for dom in domains:
                if dom in low:
                    hits.append(f"{rel}:{lineno} ({dom})")

    for path in PROD_TXT_FILES:
        rel = path.relative_to(RELAY).as_posix()
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            low = stripped.lower()
            for dom in domains:
                if dom in low:
                    hits.append(f"{rel}:{lineno} ({dom})")

    check("生产源码字符串零直连海外域名 cdn.jsdelivr.net / raw.githubusercontent.com", hits, [])


def _part_no_direct_bak_in_configfile():
    """门禁 4：禁直接往 ConfigFile/ 或配置目录旁路写 .bak 备份文件（备份统一走 config.backup_file 落入 state_dir/backups/）。"""
    # 允许名单：
    # - ark_relay/core/config.py：统一 backup_file() 实现（落入 state_dir/backups/<name>/，绝不在原目录）
    # - ark_relay/core/statestore.py：损坏 SQLite 数据库隔离迁移（落入 state_dir，非 ConfigFile）
    allowed_bak_files = frozenset({
        "ark_relay/core/config.py",
        "ark_relay/core/statestore.py",
    })
    # 只拦截以 .bak 结尾或带路径后缀的备份文件名，不误杀 MaaFW/MAA 只读轮转日志（maafw.bak.*.log / asst.bak.log）
    bak_suffix_pat = re.compile(r"\.bak(?:$|[-_.\d]*$)", re.I)
    direct_bak_pat = re.compile(r"""(?:with_suffix\s*\(\s*["'][^"']*\.bak|\.bak["']\s*\))""", re.I)
    hits: list[str] = []

    for path in PROD_PY_FILES:
        rel = path.relative_to(RELAY).as_posix()
        if rel in allowed_bak_files:
            continue
        src = path.read_text(encoding="utf-8")
        tree = ast.parse(src, filename=rel)
        for lineno, text in _non_docstring_strings(tree):
            if ".bak" in text.lower() and bak_suffix_pat.search(text.strip()):
                hits.append(f"{rel}:{lineno} str={text!r}")
        for lineno, line in enumerate(src.splitlines(), 1):
            if line.strip().startswith("#"):
                continue
            if direct_bak_pat.search(line):
                hits.append(f"{rel}:{lineno} direct-bak")

    for path in PROD_TXT_FILES:
        rel = path.relative_to(RELAY).as_posix()
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            if direct_bak_pat.search(stripped):
                hits.append(f"{rel}:{lineno}")

    check("生产源码禁止绕过 config.backup_file 直接在 ConfigFile/ 或旁路生成 .bak 备份", hits, [])


def _part_no_expired_pilots_or_old_tacet():
    """门禁 5：禁出现未登记的过期一次性试点 #217（_OBS217_UNTIL / obs217）或旧版 TACET_BEFORE_3_7。"""
    expired_tokens = ("_OBS217_UNTIL", "obs217", "TACET_BEFORE_3_7")
    hits: list[str] = []

    for path in PROD_PY_FILES:
        rel = path.relative_to(RELAY).as_posix()
        src = path.read_text(encoding="utf-8")
        tree = ast.parse(src, filename=rel)
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if any(tok.lower() in node.name.lower() for tok in expired_tokens):
                    hits.append(f"{rel}:{node.lineno} def {node.name}")
            elif isinstance(node, ast.Name):
                if any(tok.lower() in node.id.lower() for tok in expired_tokens):
                    hits.append(f"{rel}:{node.lineno} name {node.id}")
            elif isinstance(node, ast.Attribute):
                if any(tok.lower() in node.attr.lower() for tok in expired_tokens):
                    hits.append(f"{rel}:{node.lineno} attr {node.attr}")
        for lineno, text in _non_docstring_strings(tree):
            low = text.lower()
            for tok in expired_tokens:
                if tok.lower() in low:
                    hits.append(f"{rel}:{lineno} str {tok}")

    for path in PROD_TXT_FILES:
        rel = path.relative_to(RELAY).as_posix()
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            low = stripped.lower()
            for tok in expired_tokens:
                if tok.lower() in low:
                    hits.append(f"{rel}:{lineno} {tok}")

    check("生产源码零过期 #217 试点（_OBS217_UNTIL / obs217）与旧版 TACET_BEFORE_3_7", hits, [])


if __name__ == "__main__":
    raise SystemExit(run_parts([
        _part_no_legacy_v57_config_or_def_legacy,
        _part_no_removed_backdoors,
        _part_no_overseas_cdn_strings,
        _part_no_direct_bak_in_configfile,
        _part_no_expired_pilots_or_old_tacet,
    ]))
