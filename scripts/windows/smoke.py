"""Post-deploy smoke test, run on the game machine by deploy-relay.sh.

Why this exists (user's order, 2026-09-06): 「『部署完成』这四个字只能由脚本打印。」

Hash-matching every file proves the bytes arrived. It does not prove the code
*runs*: a bad import, a typo in a module-level constant, a syntax error under
the machine's Python all pass a hash check and then break at the first tick -
hours later, with the service showing RUNNING the whole time. So before the
script is allowed to say "deployed", it imports the affected modules (tracked
via real `ast.parse` import graph, covering subpackages and relative imports)
with the machine's own interpreter and reads back the log the service wrote
after its restart.

Read-only by design: importing is enough to catch what needs catching, and
nothing here may dispatch a queue or spend the user's stamina.
"""
import ast
from collections import deque
import importlib
import os
import pathlib
import re
import sys


def _resolve_imports(
    mod_name: str,
    src: "bytes | str",
    known_mods: set[str],
    *,
    is_pkg: bool = False,
    filename: "str | None" = None,
) -> "set[str] | None":
    """用真实 `ast.parse` 提取单个模块导入的全部仓内模块名（完整支持子包绝对导入与相对导入）。

    覆盖语法形态：
    - `import a.b` / `import a.b as c`
    - `from a.b import c` / `from a.b.c import sym` / 多行括号导入
    - `from . import x` / `from .sub import y` / `from ..core import z` / `from .. import w`
    传入原始 `bytes` 时直接复用 Python 解释器自己的导入解码规则（含 PEP 263 编码声明、
    非法 UTF-8 字节与 NUL 字节检测）；任何语法或编码异常均返回 None，由调用方强制纳入冒烟清单。
    """
    try:
        tree = ast.parse(src, filename=filename or mod_name)
    except (SyntaxError, ValueError, UnicodeDecodeError):
        return None

    deps: set[str] = set()
    pkg_parts = mod_name.split(".") if is_pkg else mod_name.split(".")[:-1]

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in known_mods:
                    deps.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0:
                up = node.level - 1
                if up > len(pkg_parts):
                    continue
                base_parts = pkg_parts[: len(pkg_parts) - up]
                if node.module:
                    base_parts = [*base_parts, *node.module.split(".")]
                base = ".".join(base_parts)
            else:
                base = node.module or ""

            for alias in node.names:
                if alias.name == "*":
                    if base:
                        if base in known_mods:
                            deps.add(base)
                        prefix = base + "."
                        for km in known_mods:
                            if km.startswith(prefix) and "." not in km[len(prefix):]:
                                deps.add(km)
                else:
                    cand = f"{base}.{alias.name}" if base else alias.name
                    if cand in known_mods:
                        # `from pkg import submod` 精确指向子模块，不把整个父包拉成星型枢纽
                        deps.add(cand)
                    elif base and base in known_mods:
                        # `from mod import sym` 或 `from pkg import ReExportedSym` 指向源模块/包入口
                        deps.add(base)
    return deps


def _changed_to_seeds(mods: list[str], changed: set[str]) -> "tuple[set[str], bool]":
    """把 `--changed=` 传入的路径集合映射为精确模块名种子；命中非 .py 或顶层入口时要求全量导入。"""
    full = False
    seeds: set[str] = set()
    mod_set = set(mods)
    for raw in changed:
        norm = raw.strip().replace("\\", "/")
        if not norm:
            continue
        if not norm.endswith(".py"):
            full = True
            continue
        rel = norm[len("relay/"):] if norm.startswith("relay/") else norm
        p = pathlib.Path(rel)
        if ("/" not in rel and p.stem in ("service", "boot_stages")) or p.name == "__init__.py":
            full = True
            continue
        dotted = p.with_suffix("").as_posix().replace("/", ".")
        if dotted in mod_set:
            seeds.add(dotted)
            continue
        # 兼容只传相对子路径（如 core/maafw_parser.py）或文件名（如 maafw_parser.py）
        suffix = "." + dotted
        matched = [m for m in mods if m.endswith(suffix)]
        if matched:
            seeds.update(matched)
        else:
            stem = p.stem
            seeds.update(m for m in mods if m.rsplit(".", 1)[-1] == stem)
    return seeds, full


def select_modules(root: pathlib.Path, mods: list[str], changed: set[str]) -> list[str]:
    """按 AST 反向依赖图计算 `--changed=` 需要导入的全部模块（直接改动模块 + 所有直接/间接导入方）。"""
    seeds, full = _changed_to_seeds(mods, changed)
    if not full and not seeds:
        return []

    known = set(mods)
    # 同时记录子包 __init__.py 名称，支持 `from ark_relay.core import x` 这类经包入口的依赖传递
    pkg_inits: dict[str, pathlib.Path] = {}
    ark_root = root / "ark_relay"
    if ark_root.is_dir():
        for init_py in ark_root.rglob("__init__.py"):
            if "okww_files" in init_py.parts or init_py.name.startswith("._"):
                continue
            pkg_mod = init_py.parent.relative_to(root).as_posix().replace("/", ".")
            pkg_inits[pkg_mod] = init_py
            known.add(pkg_mod)

    rdeps: dict[str, set[str]] = {}
    forced: set[str] = set()

    def _index_file(mod_name: str, file_path: pathlib.Path, *, is_pkg: bool) -> None:
        try:
            # 直接按原始字节读取并交给 ast.parse，100% 复用 Python 解释器导入时的严格解码规则，
            # 杜绝 errors="replace" 掩盖非法 UTF-8 字节导致真机 import SyntaxError 漏网
            raw = file_path.read_bytes()
            deps = _resolve_imports(mod_name, raw, known, is_pkg=is_pkg, filename=str(file_path))
        except (OSError, SyntaxError, ValueError, UnicodeDecodeError):
            # 无论普通模块还是子包 __init__.py，读取/编码/语法损坏一律强制纳入冒烟以便暴露真实错误
            forced.add(mod_name)
            return
        if deps is None:
            # 语法/编码/NUL 字节损坏时无论 is_pkg 为 True 还是 False 一律加入 forced（importlib 支持直接导子包名）
            forced.add(mod_name)
            return
        for dep in deps:
            rdeps.setdefault(dep, set()).add(mod_name)

    if full:
        # 全量模式下同样检查所有子包 __init__.py 是否有语法/读取损坏，避免无子模块子包漏检
        for pkg_mod, init_py in pkg_inits.items():
            _index_file(pkg_mod, init_py, is_pkg=True)
        return sorted(set(mods) | forced)

    for m in mods:
        _index_file(m, root / (m.replace(".", "/") + ".py"), is_pkg=False)
    for pkg_mod, init_py in pkg_inits.items():
        _index_file(pkg_mod, init_py, is_pkg=True)

    # 反向广度优先遍历：任何直接或间接导入了改动模块的模块都纳入冒烟范围
    visited: set[str] = set(seeds)
    queue: deque[str] = deque(seeds)
    while queue:
        cur = queue.popleft()
        for parent in rdeps.get(cur, ()):
            if parent not in visited:
                visited.add(parent)
                queue.append(parent)

    mod_set = set(mods)
    pick = (visited & mod_set) | forced
    return sorted(pick)


def _load_missing_cos_env(env_text: str) -> None:
    """只读解析 data/.env 中的 COS_* 凭证并补入进程环境，
    与常驻服务 `ark_relay.__main__._load_dotenv` 保持 100% 相同解析口径（去 UTF-8 BOM、
    不剥 `export ` 前缀、拒绝含空白键名、按 `key not in os.environ` 写回，
    在 Windows 与 POSIX 下均与常驻服务完全一致；不改磁盘文件，不覆盖已有环境变量）。
    """
    for raw_line in env_text.removeprefix("\ufeff").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, raw_val = line.partition("=")
        key = key.strip()
        if not key or any(ch.isspace() for ch in key):
            continue
        if not key.upper().startswith("COS_"):
            continue
        val = raw_val.strip()
        if val[:1] in ('"', "'"):
            end = val.find(val[0], 1)
            val = val[1:end] if end > 0 else val.strip('"').strip("'")
        elif val.startswith("#"):
            val = ""
        else:
            val = re.split(r"\s#", val, maxsplit=1)[0].strip()
        if val and key not in os.environ:
            os.environ[key] = val


def main(argv: "list[str] | None" = None) -> None:
    args = sys.argv[1:] if argv is None else list(argv)
    root = data = pathlib.Path(r"C:\ProgramData\ark-relay")
    # The installed relay's code is a version folder ({app}\versions\<n>, relay/pkg_layout.py);
    # deploy-relay.sh passes --root=<that folder>. Its data (.env, relay.log) stays in root's place.
    _root_arg = next((a for a in args if a.startswith("--root=")), "")
    _pkg_arg = next((a for a in args if a.startswith("--pkg-version=")), "")
    if _root_arg:
        root = pathlib.Path(_root_arg.split("=", 1)[1])
    elif _pkg_arg:
        root = pathlib.Path(r"C:\Program Files\ArkRelay\versions") / _pkg_arg.split("=", 1)[1]
    _data_arg = next((a for a in args if a.startswith("--data=")), "")
    if _data_arg:
        data = pathlib.Path(_data_arg.split("=", 1)[1])
    sys.path.insert(0, str(root))

    bad: list[str] = []

    # 1. Every affected module must import cleanly under the machine's Python.
    pys = [p for p in (root / "ark_relay").rglob("*.py") if "okww_files" not in p.parts]
    # macOS 的 tar 会把扩展属性打成 `._文件名` 一起送过来（2026-09-08 撞过）。
    junk = [p for p in pys if p.name.startswith("._")]
    if junk:
        bad.append(f"目录里混进了 {len(junk)} 个不该有的文件，例如 {junk[0].name}"
                   f"（macOS 打包时带上了扩展属性，推送方式要修）")
    mods = sorted(p.relative_to(root).with_suffix("").as_posix().replace("/", ".")
                  for p in pys if p.name != "__init__.py" and not p.name.startswith("._"))

    changed_arg = next((a for a in args if a.startswith("--changed=")), "")
    if changed_arg:
        changed = {c.strip() for c in changed_arg.split("=", 1)[1].split(",") if c.strip()}
        mods_to_import = select_modules(root, mods, changed)
    else:
        mods_to_import = mods

    for m in mods_to_import:
        try:
            importlib.import_module(m)
        except Exception as e:   # noqa: BLE001 - 冒烟就是要接住所有导入失败
            bad.append(f"import {m} 失败：{type(e).__name__}: {e}")
    print(f"SMOKE 导入 {len(mods_to_import)} 个模块（共 {len(mods)} 个），失败 {sum(1 for b in bad if b.startswith('import'))} 个")

    # 2. The registry that every state write is checked against must still parse.
    # 优先读 data/state（避免独立目录 --root 未建目录联接时静默读空库），不存在再退回 root/state。
    try:
        from ark_relay.core import statestore  # noqa: PLC0415
        state_dir = (data / "state") if (data / "state").exists() else (root / "state")
        store = statestore.StateStore(state_dir, read_only=True)
        for sec in statestore.SECTIONS:
            store.section(sec)
        print(f"SMOKE 状态表 {len(statestore.SECTIONS)} 段全部可读")
    except Exception as e:       # noqa: BLE001 - 同上
        bad.append(f"状态表读不了：{type(e).__name__}: {e}")

    # 3. The notification wording gate is a module-level table.
    try:
        from ark_relay.core import texts  # noqa: PLC0415
        assert texts.failed("MAA")
        print("SMOKE 通知文案表可用")
    except Exception as e:       # noqa: BLE001 - 同上
        bad.append(f"通知文案表坏了：{type(e).__name__}: {e}")

    # 4. What the service itself wrote since it came back up: every line from the last start line on.
    log_path = data / "relay.log"
    lines: list[str] = []
    try:
        lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as e:
        bad.append(f"读不到 relay.log：{e}")
    start_idx = max((i for i, ln in enumerate(lines) if "服务模式启动" in ln), default=None)
    after = lines[start_idx:] if start_idx is not None else lines[-60:]
    hits = [ln for ln in after
            if re.search(r"\bERROR\b|Traceback|这一段出错|贴不上|叠了|写不进", ln)]
    if hits:
        bad += ["启动后日志里有报错：" + h.strip()[:160] for h in hits[:5]]
    print(f"SMOKE 启动后日志 {len(after)} 行，报错 {len(hits)} 行")

    # 5. The command channel must be reachable.
    try:
        from ark_relay.features import phone as _inbox  # noqa: PLC0415
        _env = (data / ".env").read_text(encoding="utf-8", errors="replace")
        _load_missing_cos_env(_env)
        _m = re.search(r"^ARK_INBOX_URL=(.*)$", _env, re.M)
        _url = (_m.group(1).strip().strip('"') if _m else "") or _inbox.DEFAULT_URL
        if _inbox._fetch(_url) is None:
            bad.append(f"待办通道取不到：{_url}（服务用的就是这个地址；.env 的 ARK_INBOX_URL 是不是指着已删掉的文件？）")
        else:
            print(f"  ✓ 待办通道能取到：{_url}")
    except Exception as _exc:  # noqa: BLE001
        bad.append(f"待办通道检查本身出错：{type(_exc).__name__}: {_exc}")

    if bad:
        print("SMOKE_FAIL")
        for b in bad:
            print("  " + b)
        sys.exit(1)
    print("SMOKE_OK")


if __name__ == "__main__":
    main()
