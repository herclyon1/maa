"""MaaFramework 日志唯一结构化解析层（收口 maafw.log 事件、OCR 命中与双目录轮转读取）。

设计目的（根治多处各自正则/裸子串扫日志造成的规则配置区投毒与双目录遗漏）：
1. 唯一事件解析：统一解析 MaaFramework 原生机读行
   `!!!OnEventNotify!!! [handle=...] [msg=<EventType>] [details=<JSON>]`
   （实机 MaaFramework.dll v6.0.0-beta.3 稳定输出），避免各模块手写脆弱正则；
2. 物理隔离 OCR 配置区：结构化 `!!!OnEventNotify!!!` 事件行直接走 `parse_event_line` 解析 JSON
   并跳过 `param` / `node_param` / `expected` / `replace` 配置键；非事件调试行仅剥离 `[param_. ... ]`
   规则配置块（完整保留其前后的 `[all_results_=` 等真实识别区），再读取真实 `"text":"..."` 字段
   （兼容原样 UTF-8 与大小写/混合大小写 `\\uXXXX` JSON 转义）；
3. 双目录与轮转统一收口：同步覆盖 `<maaend>/debug/` 与 `<maaend>/debug/cpp-algo/debug/`，
   支持 `.log` / `.bak.<stamp>.log` / `.bak.<stamp>.log.gz`、不补零毫秒（如 `.93` = 93 ms）、
   自动忽略未写完的 `.tmp` 与损坏压缩包、同次轮转纯文本与 `.gz` 去重以及双进程回显去重。
"""
from __future__ import annotations

from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
import gzip
import json
import logging
import os
from pathlib import Path
import re
import zlib

from ark_relay.core.config import SERVER_TZ

# 按仓库规范 ark.<模块名> 命名日志器（已在 texts._RELAY_PARTS 登记中文部件名）
log = logging.getLogger("ark.maafw_parser")

# MaaFramework 日志行头：[YYYY-MM-DD HH:MM:SS(.mmm)][LVL][Px...][Tx...]
_LINE_HEAD = re.compile(
    r"^\[(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)(?:\.(\d{1,6}))?\]"
    r"(?:\[([A-Z]{3})\])?"
    r"(?:\[Px(\d+)\])?"
)

# 剥离时间戳+日志级别之后的进程/线程/源文件名/行号/函数名方括号元数据，用于双进程回显去重
_FW_META = re.compile(
    r"^(\[[^\]]+\]\[[A-Z]{3}\])"
    r"(?:\[Px\d+\]\[Tx\d+\](?:\[[^\]]*\])?(?:\[L\d+\])?(?:\[[^\]]*\])?)?\s*"
)

# MaaFramework 原生机读事件行（兼容带或不带 !!!OnEventNotify!!! / [handle=...] 前缀的样本）
_EVENT_RE = re.compile(
    r"(?:!!!OnEventNotify!!!\s*(?:\[handle=([^\]]*)\]\s*)?)?"
    r"\[msg=([^\]]+)\]\s*"
    r"\[details=(\{.*\})\]\s*$"
)

# 真实 OCR 识别结果字段："text":"..."（仅在剥离 [param_. ... ] 规则配置块之后匹配）
_OCR_TEXT_VAL = re.compile(r'"text"\s*:\s*"((?:[^"\\]|\\.)*)"')
# RFC 8259 JSON \uXXXX 转义（同时兼容小写与大写十六进制数字，如 \u4ed3 与 \u4ED3）
_HEX_ESC = re.compile(r"\\u([0-9a-fA-F]{4})")

# 轮转文件名时间戳：maafw.bak.YYYY.MM.DD-HH.MM.SS(.mmm).log[.gz]
_BAK_END = re.compile(
    r"maafw\.bak\.(\d{4})\.(\d{2})\.(\d{2})-(\d{2})\.(\d{2})\.(\d{2})(?:\.(\d{1,6}))?"
)

# 事件 JSON 中属于规则定义而非识别结果的键名，递归抽取 OCR 文本时一律跳过
_CONFIG_KEYS = frozenset({
    "param",
    "node_param",
    "recognition_param",
    "expected",
    "replace",
    "roi",
    "roi_offset",
})

# 双进程（MaaEnd 主进程与插件代理进程）对同一事件回显的最大时间差（秒）
_ECHO_WINDOW_S = 2.0

# latest_progress_stamp 读取活跃日志尾部的字节上限（256 KB 足以覆盖最新推进记录）
_TAIL_READ_BYTES = 256 * 1024


@dataclass(frozen=True)
class FWEvent:
    """单条 MaaFramework 结构化事件（!!!OnEventNotify!!!）的解析结果。"""

    timestamp: datetime | None   # 机本地时间（不含时区，精确到微秒）
    stamp_str: str               # 原始时间戳文本（YYYY-MM-DD HH:MM:SS 或含毫秒）
    level: str                   # 日志级别（INF / DBG / WRN / ERR / TRC）
    pid: int | None              # 进程号 [Px...]
    msg: str                     # 事件类型，如 Tasker.Task.Starting / Node.Recognition.Succeeded
    details: dict                # JSON 解码后的 details 字典
    handle: str                  # handle 字段（如 true / 指针地址，缺省为空串）
    is_notify: bool              # 是否由 EventDispatcher::notify 发出（区分代理回显）
    raw: str                     # 原始日志行（去尾换行）


@dataclass(frozen=True)
class OCRHit:
    """单条真实 OCR 命中记录（物理排除 [param_. 规则配置区）。"""

    timestamp: datetime | None   # 机本地时间（不含时区，精确到微秒）
    stamp_str: str               # 原始时间戳文本
    texts: tuple[str, ...]       # 命中目标关键词的真实 OCR 识别文本
    line: str                    # 原始日志行（去尾换行）


def _naive(t: datetime) -> datetime:
    """把时间统一转成游戏机本地时钟（北京时间，不带时区），与 maafw.log 行头口径一致。"""
    return t.astimezone(SERVER_TZ).replace(tzinfo=None) if t.tzinfo else t


def _decode_json_str(raw_inner: str) -> str:
    """解码 JSON 字符串字面量内容（把 \\uXXXX 与转义引号还原成真实文本）。"""
    if "\\" not in raw_inner:
        return raw_inner
    try:
        val = json.loads(f'"{raw_inner}"')
        return val if isinstance(val, str) else raw_inner
    except ValueError:
        return raw_inner


def _normalize_needles(needles: Sequence[str] | str) -> list[str]:
    """把目标检索词统一成去重后的纯文本列表（兼容调用方传入 \\uXXXX 转义形式）。"""
    items = [needles] if isinstance(needles, str) else list(needles)
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        if not item:
            continue
        decoded = _decode_json_str(item) if "\\u" in item else item
        for candidate in (decoded, item):
            if candidate and candidate not in seen:
                seen.add(candidate)
                out.append(candidate)
    return out


def _needle_wire_forms(needles: Sequence[str]) -> tuple[str, ...]:
    """生成快速预筛用的原始形式与大小写 JSON \\uXXXX 转义形式（如 \\u4ed3 与 \\u4ED3），避免在 90 MB 日志上对无关行跑正则。"""
    forms: list[str] = []
    seen: set[str] = set()
    for n in needles:
        esc_low = json.dumps(n).strip('"')
        esc_up = _HEX_ESC.sub(lambda m: "\\u" + m.group(1).upper(), esc_low)
        for f in (n, esc_low, esc_up):
            if f and f not in seen:
                seen.add(f)
                forms.append(f)
    return tuple(forms)


def _char_wire_pairs(wanted: Sequence[str]) -> tuple[tuple[tuple[str, str], ...], ...]:
    """预计算每个目标词的逐字符 `(小写原字符, 小写 \\uXXXX 形式)`，供混合大小写或半转义 \\uXXXX 预筛兜底。"""
    out: list[tuple[tuple[str, str], ...]] = []
    for n in wanted:
        pairs: list[tuple[str, str]] = []
        for ch in n:
            esc = f"\\u{ord(ch):04x}" if ord(ch) <= 0xFFFF else json.dumps(ch).strip('"').lower()
            pairs.append((ch.lower(), esc))
        out.append(tuple(pairs))
    return tuple(out)


def _scope_may_contain(
    scope: str,
    wire: tuple[str, ...],
    char_pairs: tuple[tuple[tuple[str, str], ...], ...],
) -> bool:
    """快速预筛 `scope` 是否可能包含任一目标词（兼容原样 UTF-8、大小写/混合大小写与半转义 \\uXXXX）。"""
    if any(w in scope for w in wire):
        return True
    if "\\u" not in scope:
        return False
    low = scope.lower()
    if any(w.lower() in low for w in wire):
        return True
    # 兜底混合转义（例如同词里一半原字、一半大小写 \uXXXX）
    return any(all(c in low or esc in low for c, esc in pairs) for pairs in char_pairs)


def _strip_param_blocks(raw: str) -> str:
    """仅剥离非事件调试行中的 `[param_. ... ]` 规则配置块，完整保留其前后的真实识别区（如 `[all_results_=`）。

    带方括号深度与 JSON 引号感知，能准确跨越嵌套数组（如 `[param_.replace=[["[a]","b"]]]`）
    与字符串内的 `]`；若配置块未闭合则剥离至行尾，确保规则投毒绝不泄漏。
    """
    if "[param_." not in raw:
        return raw
    out: list[str] = []
    pos = 0
    n = len(raw)
    while pos < n:
        idx = raw.find("[param_.", pos)
        if idx < 0:
            out.append(raw[pos:])
            break
        out.append(raw[pos:idx])
        depth = 0
        in_str = False
        esc = False
        i = idx
        while i < n:
            ch = raw[i]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
            else:
                if ch == '"':
                    in_str = True
                elif ch == "[":
                    depth += 1
                elif ch == "]":
                    depth -= 1
                    if depth == 0:
                        i += 1
                        break
            i += 1
        pos = i
    return "".join(out)


def parse_line_time(line: str) -> datetime | None:
    """解析日志行开头 `[YYYY-MM-DD HH:MM:SS(.mmm)]` 时间戳（精确到微秒）；无时间返 None。"""
    m = _LINE_HEAD.match(line)
    if not m:
        return None
    try:
        base = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None
    frac = m.group(2)
    if not frac:
        return base
    return base.replace(microsecond=int(frac.ljust(6, "0")))


def _line_stamp_str(line: str) -> str:
    """提取日志行开头括号内的原始时间戳文本（如 2026-11-20 09:34:28.920）。"""
    m = _LINE_HEAD.match(line)
    if not m:
        return ""
    return f"{m.group(1)}.{m.group(2)}" if m.group(2) else m.group(1)


def strip_fw_meta(line: str) -> tuple[str, str]:
    """剥离行中 `[Px...][Tx...][文件][行号][函数]` 元数据，返回 `(精简行, 正文)`。"""
    short = _FW_META.sub(r"\1 ", line)
    return short, short.split("]", 2)[-1]


def parse_event_line(line: str) -> FWEvent | None:
    """解析单条 MaaFramework `!!!OnEventNotify!!!` 机读事件行；非事件行或 JSON 损坏返回 None。"""
    raw = line.rstrip("\r\n")
    if "[msg=" not in raw or "[details=" not in raw:
        return None
    m = _EVENT_RE.search(raw)
    if not m:
        return None
    try:
        details = json.loads(m.group(3))
    except ValueError:
        return None
    if not isinstance(details, dict):
        return None
    hm = _LINE_HEAD.match(raw)
    ts = parse_line_time(raw)
    stamp_str = _line_stamp_str(raw)
    level = (hm.group(3) or "") if hm else ""
    pid = int(hm.group(4)) if (hm and hm.group(4)) else None
    return FWEvent(
        timestamp=ts,
        stamp_str=stamp_str,
        level=level,
        pid=pid,
        msg=m.group(2).strip(),
        details=details,
        handle=(m.group(1) or "").strip(),
        is_notify="EventDispatcher::notify" in raw,
        raw=raw,
    )


def _collect_event_ocr_texts(obj, out: list[str], seen: set[str]) -> None:
    """递归抽取事件 JSON 中真实 OCR 识别到的 `text` 字段，物理跳过规则配置键。"""
    if isinstance(obj, dict):
        for key, val in obj.items():
            if key in _CONFIG_KEYS:
                continue
            if key == "text" and isinstance(val, str):
                if val and val not in seen:
                    seen.add(val)
                    out.append(val)
            else:
                _collect_event_ocr_texts(val, out, seen)
    elif isinstance(obj, list):
        for item in obj:
            _collect_event_ocr_texts(item, out, seen)


def _debug_line_texts(cleaned: str) -> list[str]:
    """非事件调试行（已剥离 `[param_. ... ]` 配置块）里真实 `"text":"..."` 字段解码 `\\uXXXX` 后的文本，按出现顺序去重。"""
    out: list[str] = []
    seen: set[str] = set()
    for m in _OCR_TEXT_VAL.finditer(cleaned):
        decoded = _decode_json_str(m.group(1))
        if decoded and decoded not in seen:
            seen.add(decoded)
            out.append(decoded)
    return out


def ocr_hit_texts(line: str) -> list[str]:
    """提取单条日志中真实 OCR 识别出的所有文本片段（物理隔离 `[param_. ... ]` 规则配置块）。

    - 结构化事件行（如 `!!!OnEventNotify!!!` / `Node.Recognition.Succeeded`）：优先走
      `parse_event_line` 解析 `details` JSON，仅抽取真实结果里的 `text` 字段，跳过
      `param` / `node_param` / `expected` 等规则定义键（绝不在 JSON 解析前按 `[param_.` 硬切）；
    - 视觉识别调试行（如 `OCRer.cpp` `[all_results_=...]`）：仅剥离 `[param_. ... ]` 配置块
      （保留其前后的 `[all_results_=` 等结果区），再仅抽取 JSON 字段 `"text":"..."` 并解码 `\\uXXXX`；
    - 纯裸文本或仅出现在 `[param_.expected=[...]]` 里的词一律返回空列表，彻底免疫规则投毒。
    """
    raw = line.rstrip("\r\n")
    if '"text"' not in raw:
        return []
    ev = parse_event_line(raw)
    if ev is not None:
        out: list[str] = []
        _collect_event_ocr_texts(ev.details, out, set())
        return out
    # 仅剥离 [param_. ... ] 规则配置块，保留其前后的 [all_results_= 等真实识别区
    cleaned = _strip_param_blocks(raw)
    if '"text"' not in cleaned:
        return []
    return _debug_line_texts(cleaned)


def _match_ocr_line(
    line: str,
    wanted: Sequence[str],
    wire: tuple[str, ...],
    char_pairs: tuple[tuple[tuple[str, str], ...], ...],
) -> tuple[str, ...]:
    """单行真实 OCR 命中统一入口（供 `ocr_hit_contains` 与 `find_ocr_hits` 共用，保证与 `ocr_hit_texts` 100% 同口径）。

    - 优先识别结构化事件行（含 `[msg=` 与 `[details=`）：不做 `[param_.` 截断，直接预筛并走
      `parse_event_line` 解析 JSON，由 `_collect_event_ocr_texts` 按键名物理跳过规则配置区；
    - 非事件调试行：仅剥离 `[param_. ... ]` 规则配置块（保留前后 `[all_results_=`），再做大小写
      `\\uXXXX` 兼容预筛与真实 `"text"` 抽取。
    """
    raw = line.rstrip("\r\n")
    if '"text"' not in raw:
        return ()
    # 1. 优先识别结构化事件行：绝不在 JSON 解析前按 [param_. 截断（避免节点名含 [param_. 被截断）
    if "[msg=" in raw and "[details=" in raw:
        if not _scope_may_contain(raw, wire, char_pairs):
            return ()
        ev = parse_event_line(raw)
        if ev is not None:
            texts: list[str] = []
            _collect_event_ocr_texts(ev.details, texts, set())
            return tuple(t for t in texts if any(n in t for n in wanted))
    # 2. 非事件调试行：仅剥离 [param_. ... ] 配置块，完整保留其前后的 [all_results_= 等真实识别区
    cleaned = _strip_param_blocks(raw)
    if '"text"' not in cleaned or not _scope_may_contain(cleaned, wire, char_pairs):
        return ()
    return tuple(t for t in _debug_line_texts(cleaned) if any(n in t for n in wanted))


def ocr_hit_contains(line: str, needles: Sequence[str] | str) -> bool:
    """判断单条日志的真实 OCR 识别结果中是否包含任一目标词（物理免疫 `param_.expected` 投毒）。"""
    wanted = _normalize_needles(needles)
    if not wanted:
        return False
    wire = _needle_wire_forms(wanted)
    char_pairs = _char_wire_pairs(wanted)
    return bool(_match_ocr_line(line, wanted, wire, char_pairs))


def bak_time(name: str) -> datetime | None:
    """解析轮转文件名 `maafw.bak.<stamp>.log[.gz]` 中的轮转时刻（兼容 `.93` 不补零毫秒）。"""
    if name.endswith(".tmp"):
        return None
    m = _BAK_END.search(name)
    if not m:
        return None
    try:
        base = datetime(*(int(x) for x in m.groups()[:6]))
    except ValueError:
        return None
    frac = m.group(7) or ""
    if not frac:
        return base
    # MaaFramework 写毫秒时不补零（如 .93 表示 93 ms，而非 930 ms）；超过 3 位按微秒小数处理
    if len(frac) <= 3:
        return base + timedelta(milliseconds=int(frac))
    return base + timedelta(microseconds=int(frac[:6].ljust(6, "0")))


def _bak_stem(path: Path) -> str:
    """去掉 .gz 后缀，用于识别同一次轮转同时遗留的 .log 与 .log.gz。"""
    return path.name[:-3] if path.suffix == ".gz" else path.name


def fw_dirs(maaend_dir: Path | str) -> tuple[Path, Path]:
    """返回 MaaEnd 双框架日志目录：主 `debug/` 与子代理 `debug/cpp-algo/debug/`。"""
    debug = Path(maaend_dir) / "debug"
    return (debug, debug / "cpp-algo" / "debug")


def _list_dir_fw_files(
    directory: Path,
    lo: datetime | None,
    hi: datetime | None,
    *,
    include_gz: bool,
) -> list[Path]:
    """收集单个日志目录中符合时间窗的活跃与轮转文件（同次轮转纯文本优先于 .gz，跳过 .tmp）。"""
    if not directory.is_dir():
        return []
    plain = [f for f in directory.glob("maafw*.log") if not f.name.endswith(".tmp")]
    picked: list[Path] = [f for f in plain if not _BAK_END.search(f.name)]

    candidates: list[Path] = list(plain)
    if include_gz:
        candidates.extend(f for f in directory.glob("maafw.bak.*.log.gz") if not f.name.endswith(".tmp"))

    rotated: list[tuple[datetime, bool, str, Path]] = []
    for f in candidates:
        end = bak_time(f.name)
        if end is not None:
            rotated.append((end, f.suffix == ".gz", _bak_stem(f), f))
    # 按轮转时刻升序排列；同一次轮转同时有 .log (False) 和 .log.gz (True) 时，纯文本排前面被优先保留
    rotated.sort()

    seen_stems: set[str] = set()
    for end, _is_gz, stem, f in rotated:
        if stem in seen_stems:
            continue
        if lo is not None and end < lo:
            continue
        seen_stems.add(stem)
        picked.append(f)
        if hi is not None and end.replace(microsecond=0) > hi:
            break
    return picked


def fw_files(
    maaend_dir: Path | str | None,
    t0: datetime | None = None,
    t1: datetime | None = None,
    *,
    include_gz: bool = True,
) -> list[Path]:
    """列出 `<maaend>/debug/` 与 `<maaend>/debug/cpp-algo/debug/` 中待读取的 MaaFW 日志文件。

    - 两个目录各自独立做轮转筛选，互不截断；
    - 同次轮转同时存在 `.log` 与 `.log.gz` 时只保留 `.log`，绝不重复读取；
    - 忽略尚未写完的 `.tmp` 文件与非法日期名；
    - 给定 `[t0, t1]` 时只选覆盖该时间窗的轮转文件与活跃 `maafw.log`。
    """
    if not maaend_dir:
        return []
    lo = _naive(t0).replace(microsecond=0) if t0 is not None else None
    hi = _naive(t1) if t1 is not None else None
    files: list[Path] = []
    for d in fw_dirs(maaend_dir):
        files.extend(_list_dir_fw_files(d, lo, hi, include_gz=include_gz))
    return sorted(files)


def _open_fw_text(path: Path):
    """按后缀打开纯文本或 gzip 压缩日志文件（统一 UTF-8 宽容解码）。"""
    if path.suffix == ".gz":
        return gzip.open(path, "rt", encoding="utf-8", errors="replace")
    return path.open("rt", encoding="utf-8", errors="replace")


def _read_file_lines(path: Path, lo: str | None, hi: str | None) -> list[str]:
    """安全读取单个日志文件中落入时间前缀 `[lo, hi]` 内的行；文件缺失忽略，读错或压缩包损坏记 WARNING。"""
    out: list[str] = []
    try:
        with _open_fw_text(path) as fh:
            for raw in fh:
                line = raw.rstrip("\r\n")
                if lo is not None or hi is not None:
                    prefix = line[:24]
                    if lo is not None and prefix < lo:
                        continue
                    if hi is not None and prefix > hi:
                        continue
                out.append(line)
    except FileNotFoundError:
        log.debug("MaaFW 日志 %s 读取时已不存在（轮转竞态）", path.name)
        return out
    except (OSError, EOFError, zlib.error) as exc:
        log.debug("读取 MaaFW 日志 %s 失败（%s: %s）", path.name, type(exc).__name__, exc)
        log.info("读取终末地运行日志失败，已跳过该文件", exc_info=True)
        return out
    return out


def iter_fw_lines(
    maaend_dir: Path | str | None,
    t0: datetime | None = None,
    t1: datetime | None = None,
    *,
    include_gz: bool = True,
    dedup: bool = False,
) -> Iterator[str]:
    """迭代双目录 MaaFW 日志在 `[t0, t1]` 时间窗内的行（支持 `.log.gz`、损坏包跳过与双进程回显去重）。

    - `dedup=True` 时，按时间排序后剥离 `[Px][Tx][文件][行号][函数]` 元数据，把 2 秒内来自不同
      进程（或相同内容）的双进程回显行去重，仅保留首条真实记录。
    """
    if not maaend_dir:
        return
    lo = f"[{_naive(t0):%Y-%m-%d %H:%M:%S}" if t0 is not None else None
    hi = f"[{_naive(t1):%Y-%m-%d %H:%M:%S}~" if t1 is not None else None
    files = fw_files(maaend_dir, t0, t1, include_gz=include_gz)
    if not dedup:
        for path in files:
            yield from _read_file_lines(path, lo, hi)
        return

    all_lines: list[str] = []
    for path in files:
        all_lines.extend(_read_file_lines(path, lo, hi))
    all_lines.sort()

    # 记录最近一次看到某条正文的时间戳，用于过滤 2 秒内的双进程回显重复行
    last_seen: dict[str, datetime | None] = {}
    for line in all_lines:
        _, body = strip_fw_meta(line)
        ts = parse_line_time(line)
        if body in last_seen:
            prev = last_seen[body]
            if prev is None or ts is None or abs((ts - prev).total_seconds()) <= _ECHO_WINDOW_S:
                continue
        last_seen[body] = ts
        yield line


def find_ocr_hits(
    maaend_dir: Path | str | None,
    needles: Sequence[str] | str,
    t0: datetime | None = None,
    t1: datetime | None = None,
    *,
    include_gz: bool = True,
    dedup: bool = True,
) -> list[OCRHit]:
    """在双目录 MaaFW 日志中检索真实 OCR 命中记录（物理免疫 `[param_.expected=...]` 投毒）。

    - 按 `[t0, t1]` 精确限定文件与日志行时间窗（传入 None 时读全量）；
    - 返回按时间升序排列的 `OCRHit` 列表；`dedup=True` 时过滤同毫秒/双进程回显重复命中。
    """
    wanted = _normalize_needles(needles)
    if not maaend_dir or not wanted:
        return []
    wire = _needle_wire_forms(wanted)
    char_pairs = _char_wire_pairs(wanted)
    hits: list[OCRHit] = []
    for line in iter_fw_lines(maaend_dir, t0, t1, include_gz=include_gz, dedup=False):
        matched = _match_ocr_line(line, wanted, wire, char_pairs)
        if not matched:
            continue
        hits.append(OCRHit(
            timestamp=parse_line_time(line),
            stamp_str=_line_stamp_str(line),
            texts=matched,
            line=line,
        ))

    hits.sort(key=lambda h: (h.timestamp or datetime.min, h.stamp_str))
    if not dedup:
        return hits

    out: list[OCRHit] = []
    # 记录每种命中文本最近一次出现时的 (时间戳, 进程号)，过滤同毫秒重行及 2 秒内不同进程回显
    seen_at: dict[tuple[str, ...], tuple[datetime | None, int | None]] = {}
    seen_exact: set[tuple[str, tuple[str, ...]]] = set()
    for h in hits:
        exact_key = (h.stamp_str, h.texts)
        if exact_key in seen_exact:
            continue
        hm = _LINE_HEAD.match(h.line)
        cur_pid = int(hm.group(4)) if (hm and hm.group(4)) else None
        prev = seen_at.get(h.texts)
        if prev is not None:
            prev_ts, prev_pid = prev
            if h.timestamp is not None and prev_ts is not None:
                if h.timestamp == prev_ts:
                    continue
                if (
                    prev_pid is not None
                    and cur_pid is not None
                    and prev_pid != cur_pid
                    and abs((h.timestamp - prev_ts).total_seconds()) <= _ECHO_WINDOW_S
                ):
                    continue
        seen_exact.add(exact_key)
        seen_at[h.texts] = (h.timestamp, cur_pid)
        out.append(h)
    return out


def _tail_lines(path: Path, max_bytes: int = _TAIL_READ_BYTES) -> list[str]:
    """高效读取单个日志文件尾部的完整行（避免把几十 MB 的日志整本读进内存）。"""
    try:
        if path.suffix == ".gz":
            with gzip.open(path, "rt", encoding="utf-8", errors="replace") as fh:
                return [ln.rstrip("\r\n") for ln in fh][-4000:]
        with path.open("rb") as fh:
            size = fh.seek(0, os.SEEK_END)
            fh.seek(max(0, size - max_bytes))
            raw = fh.read()
        text = raw.decode("utf-8", errors="replace")
        lines = text.splitlines()
        if size > max_bytes and lines:
            # 从文件中间截断读起时丢掉第一条不完整残行
            lines = lines[1:]
        return lines
    except FileNotFoundError:
        log.debug("MaaFW 尾部日志 %s 读取时已不存在", path.name)
        return []
    except (OSError, EOFError, zlib.error) as exc:
        log.debug("读取 MaaFW 尾部日志 %s 失败（%s: %s）", path.name, type(exc).__name__, exc)
        log.info("读取终末地运行日志尾部失败，已跳过该文件", exc_info=True)
        return []


def _later(best_ts: datetime | None, best: str, ts: datetime | None, stamp: str) -> tuple[datetime | None, str]:
    """把 `(ts, stamp)` 与当前最新 `(best_ts, best)` 比较取较新者：能解析出时间按时间比，否则按时间戳文本比（不动 best_ts）。"""
    if ts is not None:
        return (ts, stamp) if best_ts is None or ts > best_ts else (best_ts, best)
    return (best_ts, stamp) if not best or stamp > best else (best_ts, best)


def _rotated_sort_key(path: Path) -> tuple[datetime, float, str]:
    """跨双目录按真实轮转时刻（及 mtime）排序，避免按路径名排序漏掉更新的轮转日志。"""
    bt = bak_time(path.name) or datetime.min
    try:
        mt = path.stat().st_mtime
    except OSError:
        mt = 0.0
    return (bt, mt, str(path))


def latest_progress_stamp(maaend_dir: Path | str | None, *, include_gz: bool = False) -> str:
    """返回双目录 MaaFW 日志中最新的有效推进时间戳（优先结构化事件行，其次任意带时间戳行）。

    用于看门狗客观核验 MaaEnd 是否仍在正常推进；无可读日志时返回空串 `""`。
    """
    if not maaend_dir:
        return ""
    best_event_ts: datetime | None = None
    best_event = ""
    best_any_ts: datetime | None = None
    best_any = ""

    # 优先看双目录活跃 maafw.log（开销极低）；仅在活跃日志无记录且允许读压缩包时补查最新轮转
    active_files: list[Path] = []
    for d in fw_dirs(maaend_dir):
        if not d.is_dir():
            continue
        for f in sorted(d.glob("maafw*.log")):
            if not f.name.endswith(".tmp") and not _BAK_END.search(f.name):
                active_files.append(f)

    def _scan(paths: Sequence[Path]) -> None:
        nonlocal best_event_ts, best_event, best_any_ts, best_any
        for p in paths:
            for line in reversed(_tail_lines(p)):
                stamp = _line_stamp_str(line)
                if not stamp:
                    continue
                ts = parse_line_time(line)
                best_any_ts, best_any = _later(best_any_ts, best_any, ts, stamp)
                if parse_event_line(line) is not None:
                    best_event_ts, best_event = _later(best_event_ts, best_event, ts, stamp)
                    break

    _scan(active_files)
    if best_event:
        return best_event
    if include_gz and not best_any:
        rotated = [f for f in fw_files(maaend_dir, include_gz=True) if f not in active_files]
        rotated.sort(key=_rotated_sort_key)
        _scan(rotated[-4:])
    return best_event or best_any


__all__ = [
    "FWEvent",
    "OCRHit",
    "bak_time",
    "find_ocr_hits",
    "fw_dirs",
    "fw_files",
    "iter_fw_lines",
    "latest_progress_stamp",
    "ocr_hit_contains",
    "ocr_hit_texts",
    "parse_event_line",
    "parse_line_time",
    "strip_fw_meta",
]
