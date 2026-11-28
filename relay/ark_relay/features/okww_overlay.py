"""把中继的 OK-WW 覆盖层装到 `ok_tasks/ark_overrides.py`，并核对安装与生效状态。

ok-script 在启动时会执行工作目录下 `ok_tasks/` 里的 `.py` 文件。我们不改任何 OK-WW 上游源文件，
而是在仓库 `okww_files/parts/` 内按业务拆分维护，安装期确定性组装为**单一原子文件**
`ok_tasks/ark_overrides.py` 落盘（目标目录严格 1 个文件、零 `BaseTask` 子类、`-t 1 -e` 下标零偏移，
同字节跳过不触碰 `mtime` 防热重载重复套壳）。

上游兼容性校验已彻底拔除 6 处全文源码 SHA 死盯，改为结构契约＋参数签名探针；报告新鲜度同时校验
`overlay_sha`（已安装文件字节 SHA-256 前 16 位）与 `mtime`/`written_ts`，根治同秒重装误读旧报告（#208）。
"""
from __future__ import annotations

import ast
import hashlib
import inspect
import json
import logging
import re
from pathlib import Path

from ark_relay.core.config import atomic_write_text, master_config_dir, programdata_path

log = logging.getLogger("ark.okww_overlay")

# ok-script 按工作目录查找 ok_tasks/，OK-WW 始终从该目录启动。
_WORKING = ("data", "apps", "ok-ww", "working")
TASKS_DIR = "ok_tasks"
FILE_NAME = "ark_overrides.py"
REPORT = Path(programdata_path("ark-okww-overlay.json"))
# 覆盖层读取母本 ConfigFile 目录的指路文件：ok-script 加载 configs/ 时会丢弃未知键，必须回读母本。
MASTER_POINTER = Path(programdata_path("ark-okww-master.txt"))

_FILES_DIR = Path(__file__).with_name("okww_files")
_PARTS_DIR = _FILES_DIR / "parts"
_SOURCE = _FILES_DIR / "ark_overrides.tasks.py"
# 确定性装配顺序：common 居首（保留模块文档字符串与全局导入），entry 居末（执行安装与写报告）。
# 子模块使用 .py.txt 模板后缀：既被 make-manifest.py / packaging/build.py / selfupdate.py 完整打进游戏机包，
# 又不会让仓库级 .py 静态扫描器（如 USER-SWITCHES 门禁）把模板碎片与装配体 ark_overrides.tasks.py 重复计数。
PART_FILES = (
    "common.py.txt",
    "weekly_boss.py.txt",
    "boss_material.py.txt",
    "stamina_daily.py.txt",
    "echo_nest.py.txt",
    "entry.py.txt",
)

# 上游源码根目录（用于开跑前静态契约探针检查）。
_SRC = ("data", "apps", "ok-ww", "working", "src")
_NEST_TOP_RE = re.compile(r"self\.ocr\(\s*0\.35\s*,\s*(0?\.\d+)\s*,\s*1\s*,\s*0\.96")
_NEST_TOP_BASELINE = 0.25


def assemble_source() -> str:
    """将仓库 `okww_files/parts/` 下业务子模块按固定顺序确定性组装为单份 `ark_overrides.py` 文本。"""
    if not _PARTS_DIR.is_dir():
        return _SOURCE.read_text(encoding="utf-8")
    chunks: list[str] = []
    for idx, name in enumerate(PART_FILES):
        raw = (_PARTS_DIR / name).read_text(encoding="utf-8").replace("\r\n", "\n").rstrip("\n")
        if idx == 0:
            chunks.append(raw)
        else:
            chunks.append(f"# === [okww_files/parts/{name}] ===\n{raw}")
    return "\n\n\n".join(chunks) + "\n"


def source_text() -> str:
    """返回本次要安装到目标 `ok_tasks/ark_overrides.py` 的完整源码文本。"""
    return assemble_source()


def file_sha(path: Path) -> str:
    """计算目标文件字节的 SHA-256 前 16 位；文件不可读时返回空串。"""
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()[:16]
    except OSError:
        return ""


def target(okww_dir) -> "Path | None":
    if not okww_dir:
        return None
    return Path(okww_dir).joinpath(*_WORKING, TASKS_DIR, FILE_NAME)


class OverlayTrouble(Exception):
    """install() 或 write_master_pointer() 失败时抛出；str(exc) 为白话中文告警句。"""


def install(okww_dir) -> str:
    """将组装后的单文件覆盖层原子装入 `ok_tasks/ark_overrides.py`；字节无变化返回空串且不碰 mtime。

    安装后文件未就位或读回不一致时抛 OverlayTrouble。
    """
    dest = target(okww_dir)
    if dest is None:
        raise OverlayTrouble("找不到 OK-WW 目录，中继的改动文件没装上，OK-WW 会按原版跑")
    want = source_text()
    data = want.encode("utf-8")          # atomic_write_text 原样写出这些 UTF-8 字节
    try:
        # 逐字节比对：内容完全一致时不写入、不触碰 mtime，避免 ok-script 监听 ok_tasks/ 热重载重复套壳。
        if dest.is_file() and dest.read_bytes() == data:
            _pending.clear()
            return ""
        if okww_running():
            # OK-WW 运行中暂缓替换；等中继下次自启任务或预更新关掉 OK-WW 后由 retry_pending 补装。
            _pending["dir"] = okww_dir
            return ("OK-WW 正在运行，中继的改动文件这次先不换（换了它会把新文件再执行一遍，改动套两层），"
                    "中继下次自己开跑或预更新前再装")
        dest.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(dest, want)
        if dest.read_bytes() != data:
            raise OverlayTrouble("**中继的改动文件写下去了，但读出来和写的不一样**，OK-WW 会按原版跑")
    except OSError as exc:
        raise OverlayTrouble(f"**中继的改动文件装不上（{exc}）**，OK-WW 会按原版跑") from exc
    _pending.clear()
    return f"中继给 OK-WW 的改动文件已装到 {dest}"


# 因 OK-WW 正在运行而暂缓安装的目录；空闲时为空。
_pending: dict = {}


def retry_pending(where: str) -> str:
    """在发车前或预更新关闭 OK-WW 后补装之前暂缓的覆盖层。"""
    if "dir" not in _pending:
        return ""
    try:
        line = install(_pending["dir"])
    except OverlayTrouble as exc:
        _pending.clear()
        log.warning("%s：%s", where, exc)
        return str(exc)
    if "dir" in _pending:
        line = (f"{where}：OK-WW 还开着，中继的改动文件还是旧的那份没换（中继重启时 OK-WW 正在跑），"
                "这一趟 OK-WW 按旧改动跑")
        log.warning("%s", line)
        return line
    if line:
        log.info("%s：%s", where, line)
    return line


def okww_running() -> "bool | None":
    """判断 OK-WW 进程是否在跑（python.exe/pythonw.exe 命令行含 OKWW_CMDLINE）；无法判断返 None。"""
    from ark_relay.core import config, desktop as procs  # noqa: PLC0415

    if not config.IS_WINDOWS:
        return None
    from ark_relay.core.config import OKWW_CMDLINE, PYTHON_HOSTS  # noqa: PLC0415
    rows = procs.python_processes(hosts=PYTHON_HOSTS, warn=False)
    if rows is None:
        log.info("程序列表读不到，不知道 OK-WW 开没开着，照常装中继的改动文件")
        return None
    return any(OKWW_CMDLINE in cmd.lower() for _pid, cmd in rows)


def write_master_pointer(automas_dir) -> str:
    """写出 AUTO-MAS 下 OK-WW 母本 ConfigFile 的指路路径；已一致返回空串，失败抛 OverlayTrouble。"""
    d = master_config_dir(automas_dir, "DailyTask.json")
    if d is None:
        raise OverlayTrouble("找不到 OK-WW 的母本目录，「只刷指定残象聚落」这项设置 OK-WW 跑的时候读不到")
    try:
        if MASTER_POINTER.is_file() and MASTER_POINTER.read_text(encoding="utf-8").strip() == str(d):
            return ""
        atomic_write_text(MASTER_POINTER, str(d))
        if MASTER_POINTER.read_text(encoding="utf-8").strip() != str(d):
            raise OverlayTrouble("母本目录的指路文件写下去了，但读出来和写的不一样，「只刷指定残象聚落」这项设置 OK-WW 跑的时候读不到")
    except OSError as exc:
        raise OverlayTrouble(f"母本目录的指路文件写不了（{exc}），「只刷指定残象聚落」这项设置 OK-WW 跑的时候读不到") from exc
    return ""


def last_report() -> dict:
    """读取 OK-WW 上次启动写下的覆盖层报告；无报告或损坏返回 {}。"""
    try:
        return json.loads(REPORT.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _report_is_stale(got: dict, okww_dir) -> bool:
    """校验磁盘报告是否已过期（#208）：先严校 overlay_sha，再校 mtime 与 written_ts。

    只要当前已安装的 `ark_overrides.py` 与报告内 `overlay_sha` 不匹配，即使两者落在同一秒或
    文件保留了旧/新时间戳，也坚决判为旧报告并拒绝误读。
    """
    if okww_dir is None:
        return False
    dest = target(okww_dir)
    if dest is None or not dest.is_file():
        return False
    try:
        dest_bytes = dest.read_bytes()
        dest_mtime = dest.stat().st_mtime
        rep_mtime = REPORT.stat().st_mtime
    except OSError:
        return False
    cur_sha = hashlib.sha256(dest_bytes).hexdigest()[:16]
    rep_sha = str(got.get("overlay_sha") or "").strip()
    if rep_sha:
        if rep_sha != cur_sha:
            return True
    else:
        # 新版覆盖层启动后必写 overlay_sha；若已安装文件支持该字段而报告缺失，必为升级前遗留旧报告。
        if b'"overlay_sha"' in dest_bytes or rep_mtime <= dest_mtime:
            return True
    if rep_mtime < dest_mtime:
        return True
    written_ts = got.get("written_ts")
    if isinstance(written_ts, (int, float)) and not isinstance(written_ts, bool):
        if written_ts < dest_mtime:
            return True
    return False


def report_snapshot() -> dict:
    """返回当前磁盘报告的快照（含 applied/skipped/adapted/error/written，及可选 overlay_sha/written_ts）。"""
    got = last_report()
    if not isinstance(got, dict) or not got:
        return {}
    try:
        mtime = REPORT.stat().st_mtime
    except OSError:
        return {}
    from datetime import datetime  # noqa: PLC0415
    from ark_relay.core.config import SERVER_TZ  # noqa: PLC0415
    out = {k: got.get(k) for k in ("applied", "skipped", "adapted", "error")}
    if "overlay_sha" in got:
        out["overlay_sha"] = got.get("overlay_sha")
    if "written_ts" in got:
        out["written_ts"] = got.get("written_ts")
    out["written"] = datetime.fromtimestamp(mtime, tz=SERVER_TZ).isoformat(timespec="seconds")
    return out


def report_line(okww_dir=None) -> str:
    """有未贴上/报错/已适配项时返回白话中文说明，全部正常或报告已过期返回空串。"""
    got = last_report()
    if not got:
        return ""
    if _report_is_stale(got, okww_dir):
        return ""
    if err := got.get("error"):
        return _error_line(got, str(err))
    skipped = got.get("skipped") or []
    adapted = got.get("adapted") or []
    parts = []
    if skipped:
        parts.append("OK-WW 有改动没贴上（上游契约和预期不一致）：" +
                     "；".join(f"{s.get('what')}（{s.get('why')}）" for s in skipped))
    if adapted:
        parts.append("OK-WW 升级改了这几处，中继已按新版适配：" +
                     "、".join(str(a.get("what")) for a in adapted))
    return "\n".join(parts)


# 扫描覆盖层源码里的全部挂载点（@override 与 _farm_hook）。
_SITE = re.compile(r'(?:@override|_farm_hook)\((\w+), "(\w+)"')


def _error_line(got: dict, err: str) -> str:
    """覆盖层执行到半路抛异常时，点名哪些已生效、哪些未生效。"""
    applied = [str(a) for a in (got.get("applied") or [])]
    if not applied:
        return "中继给 OK-WW 的改动文件自己报错了，改动一条都没生效：" + err[-300:]
    done = applied + [str(s.get("what", "")).split("（")[0] for s in (got.get("skipped") or [])
                      if isinstance(s, dict)]
    try:
        sites = [f"{c}.{m}" for c, m in _SITE.findall(source_text())]
    except OSError:
        sites = []
    missing = [t for t in dict.fromkeys(sites)
               if not any(a == t or a.endswith("." + t) for a in done)]
    line = (f"中继给 OK-WW 的改动文件自己报错了，停在半路：已生效 {len(applied)} 条（{'、'.join(applied)}）"
            + (f"；没生效 {len(missing)} 条（{'、'.join(missing)}）" if missing else "；之后的没装上"))
    return line + "。报错：" + err[-300:]


def nest_patch_present(okww_dir) -> bool | None:
    """根据上次有效报告判断残象聚落过滤钩子（find_nest）是否已绑上；无法判断返 None。"""
    if not okww_dir:
        return None
    got = last_report()
    if got and not _report_is_stale(got, okww_dir):
        bound = got.get("applied") or []
        if any(b.endswith(".find_nest") for b in bound):
            return True
        if got.get("error"):
            return False
        if any(s.get("what", "").endswith(".find_nest") for s in (got.get("skipped") or [])):
            return False
    return None


def _norm_sha(data: bytes) -> str:
    """统一折算 CRLF 为 LF 后的 SHA-256，消除 Windows 与 Mac 换行差异。"""
    return hashlib.sha256(data.replace(b"\r\n", b"\n")).hexdigest()


def nest_source_pristine(okww_dir) -> "tuple[bool, str]":
    """核对运行目录的 NightmareNestTask.py 是否与 OK-WW 自己的 git 副本完全一致。"""
    root = Path(okww_dir)
    work = root.joinpath(*_SRC, "task", "NightmareNestTask.py")
    repo = root.joinpath("data", "apps", "ok-ww", "repo", "src", "task", "NightmareNestTask.py")
    try:
        cur = work.read_bytes()
    except OSError as exc:
        return False, f"读不了运行的那份（{exc}）"
    sha = hashlib.sha1(cur).hexdigest()[:10]
    try:
        ref = repo.read_bytes()
    except OSError as exc:
        return False, f"OK-WW 自己的 git 副本读不了（{exc}），没法核对；运行的那份 sha1 {sha}"
    if _norm_sha(cur) != _norm_sha(ref):
        return False, (f"运行的那份（{len(cur)} 字节，sha1 {sha}）和 OK-WW 自己的 git 副本"
                       f"（{len(ref)} 字节，sha1 {hashlib.sha1(ref).hexdigest()[:10]}）不一样，有人改过")
    return True, f"{len(cur)} 字节，sha1 {sha}"


# -- 开跑前静态结构契约探针（彻底替代 6 处全文源码 SHA 校验） ------------------------

def contracts(text: str | None = None) -> dict:
    """从覆盖层源码解析 `_CONTRACTS` 结构契约表；解析不到返回 {}。"""
    text = source_text() if text is None else text
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return {}
    for node in tree.body:
        if (isinstance(node, ast.Assign) and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name) and node.targets[0].id == "_CONTRACTS"):
            try:
                got = ast.literal_eval(node.value)
            except ValueError:
                return {}
            return got if isinstance(got, dict) else {}
    return {}


def _classes(src_dir: Path) -> dict:
    """扫描 `src_dir/**/*.py`，返回 `{类名: (源码行列表, {方法名: (起始行号, AST节点)}, 父类名列表)}`。"""
    out = {}
    for f in sorted(src_dir.rglob("*.py")):
        try:
            text = f.read_text(encoding="utf-8")
            tree = ast.parse(text)
        except (OSError, SyntaxError, ValueError):
            continue
        lines = text.splitlines(keepends=True)
        for node in tree.body:
            if not isinstance(node, ast.ClassDef):
                continue
            methods = {}
            for fn in node.body:
                if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    start = min([d.lineno for d in fn.decorator_list] + [fn.lineno]) - 1
                    methods[fn.name] = (start, fn)
            bases = [b.id for b in node.bases if isinstance(b, ast.Name)]
            out.setdefault(node.name, (lines, methods, bases))
    return out


def _find_method(classes: dict, cls: str, name: str, seen=None) -> "tuple[str, ast.AST | None]":
    """沿类及已知父类查找方法源码与 AST 节点；找不到返回 ('', None)。"""
    seen = set() if seen is None else seen
    if cls in seen or cls not in classes:
        return "", None
    seen.add(cls)
    lines, methods, bases = classes[cls]
    if name in methods:
        start, node = methods[name]
        return "".join(inspect.getblock(lines[start:])), node
    for b in bases:
        text, node = _find_method(classes, b, name, seen)
        if node is not None:
            return text, node
    # 上游 CombatCheck 位于 src/combat/，若最小测试目录仅含 src/task/，沿 BaseWWTask 补查一次。
    if "BaseCombatTask" in bases and "BaseWWTask" in classes and "BaseWWTask" not in seen:
        return _find_method(classes, "BaseWWTask", name, seen)
    return "", None


def _ast_sig_mismatch(fn_node, expected_params: tuple[str, ...]) -> str:
    """静态校验上游方法 AST 参数列表能否由我们按 `expected_params` 签名的覆盖函数安全顶替。"""
    args = fn_node.args
    up_pos = [a.arg for a in list(args.posonlyargs) + list(args.args)]
    up_kwonly = [a.arg for a in args.kwonlyargs]
    gaps = []
    for i, pname in enumerate(up_pos):
        if i >= len(expected_params):
            gaps.append(f"多出位置参数 {pname}")
        elif pname != expected_params[i]:
            gaps.append(f"第 {i + 1} 个参数改名为 {pname}")
    for i, ename in enumerate(expected_params):
        if i >= len(up_pos) and args.vararg is None:
            gaps.append(f"缺少参数 {ename}")
    for kname in up_kwonly:
        if kname not in expected_params:
            gaps.append(f"多出关键字参数 {kname}")
    return f"上游参数变了（{'；'.join(gaps)}）" if gaps else ""


def _extract_nest_top(method_src: str) -> "float | None":
    m = _NEST_TOP_RE.search(method_src or "")
    if not m:
        return None
    try:
        top = float(m.group(1))
    except ValueError:
        return None
    return top if 0.0 < top < 0.6 else None


def _check_one_contract(classes: dict, label: str, spec: dict) -> "dict | None":
    """对单条契约做静态结构探针校验；通过返回 None，违约或坐标变化返回说明字典。"""
    cls, name = label.split(".", 1)
    if cls not in classes:
        return None
    method_src, fn_node = _find_method(classes, cls, name)
    if fn_node is None:
        # FarmEchoTask.click_team_challenge 在上游定义于 BaseWWTask；若目录仅放单文件则跳过误报。
        if cls == "FarmEchoTask" and name == "click_team_challenge" and "BaseWWTask" not in classes:
            return None
        return {"what": label, "why": "上游没有这个方法了（改名或删了）", "got": "missing", "adapt": False}
    expected_params = tuple(spec.get("params", ("self",)))
    if why := _ast_sig_mismatch(fn_node, expected_params):
        return {"what": label, "why": why, "got": "sig", "adapt": False}
    # 校验位于 OK-WW 自有 src/ 内的必调支撑方法（仅在对应类树完整出现时校验，避免局部目录误报）。
    missing_hooks = []
    for req in spec.get("src_methods", ()):
        if cls != "NightmareNestTask" and "BaseWWTask" not in classes:
            continue
        _, req_node = _find_method(classes, cls, req)
        if req_node is None:
            missing_hooks.append(req)
    if missing_hooks:
        return {
            "what": label,
            "why": f"上游缺少必调支撑方法（{'、'.join(missing_hooks)}）",
            "got": "missing-hook:" + ",".join(missing_hooks),
            "adapt": False,
        }
    if label == "NightmareNestTask.find_nest":
        top = _extract_nest_top(method_src)
        if top is None:
            return {"what": label, "why": "上游 find_nest 里读不到点位列表识字区的上沿",
                    "got": "top=unread", "adapt": False}
        if abs(top - _NEST_TOP_BASELINE) > 1e-6:
            return {"what": label, "why": f"上游识字区上沿调整为 {top}", "got": f"top={top}", "adapt": True}
    return None


def drift(okww_dir) -> list[dict]:
    """用结构契约＋签名探针静态扫描磁盘上的 OK-WW 源码；全部满足返回 []（加注释/空行/微调 0 误报）。"""
    if not okww_dir:
        return []
    src = Path(okww_dir).joinpath(*_SRC)
    if not src.is_dir():
        return []
    classes = _classes(src)
    if not classes:
        return []
    out = []
    for label, spec in contracts().items():
        if hit := _check_one_contract(classes, label, spec):
            out.append(hit)
    return out


def drift_line(okww_dir, state_dir=None) -> str:
    """把静态契约探针发现的问题拼成一句白话中文；全部正常或纯适配项已报过时返回空串。"""
    found = drift(okww_dir)
    if not found:
        return ""
    adapted = [d["what"] for d in found if d.get("adapt")]
    skipped = [d for d in found if not d.get("adapt")]
    sig = ";".join(f"{d['what']}={d['got']}" for d in found)
    mark = Path(state_dir) / "okww-drift.txt" if state_dir else None
    try:
        if (not skipped and mark is not None and mark.is_file()
                and mark.read_text(encoding="utf-8") == sig):
            return ""
        if mark is not None:
            atomic_write_text(mark, sig)
    except OSError:
        pass
    adapt_part = (
        f"OK-WW 升级改了 {'、'.join(adapted)}，中继会按新版适配后换上，适配不了就不换，并另外报出来"
        if adapted else ""
    )
    if not skipped:
        return adapt_part
    skipped_names = "、".join(f"{d['what']}（{d['why']}）" for d in skipped)
    line = (f"OK-WW 升级后，中继的改动有 {len(skipped)} 处和新版契约对不上："
            f"{skipped_names}，这一处先按 OK-WW 新版跑，等我们适配")
    return line + (f"；另外 {adapt_part}" if adapt_part else "")
