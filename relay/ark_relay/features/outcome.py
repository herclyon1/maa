"""Turn OK-WW's translated (zh_CN) log lines back into the English source strings our checks look for.

Here the reverse table is read from the catalogs the machine itself has, so the upgrade that
translates a string also ships what turns it back. Only a whole log message is turned back (the
text after 「<logger>:」 in an OK-WW log line), never a piece of a longer line: a short catalog entry
such as 「完成」 must not rewrite our own Chinese lines or OCR text quoted in a line. Two shapes
besides an exact whole message:

* concatenation: a message that starts with a translation whose source ends in a space or a colon,
  the way upstream builds a line from self.tr(prefix) + value, e.g. 「进入战斗，控物状态：…」 for
  "enter combat " + state;
* placeholders: a source with {}, {0}, {name}, %s or %1 holes, whose translation becomes a pattern
  that takes the values and puts them back into the source.

A translation that more than one source maps to is left alone: turning it back would be a guess.
The catalogs are read again only when one of the files changes (an OK-WW upgrade), so a long-lived
relay picks up the new ones without a restart.
"""
from __future__ import annotations

from collections import Counter, namedtuple
from dataclasses import asdict, dataclass, field
from datetime import datetime
import bisect
import logging
import os
from pathlib import Path
import re
import threading
import xml.etree.ElementTree as ET
from ark_relay.core import config, texts
from ark_relay.core.wuwa_tables import wuwa_forgery, wuwa_tacet
from ark_relay.features import collector_maa, collector_maaend, weeklyboss

PO_REL = Path("data") / "apps" / "ok-ww" / "working" / "i18n" / "zh_CN" / "LC_MESSAGES" / "ok.po"
# OK-WW's Qt catalog: on the machine only the working copy exists (checked 12-05).
TS_REL = Path("data") / "apps" / "ok-ww" / "working" / "ok" / "ui" / "qt" / "i18n" / "zh_CN.ts"

_HAN = re.compile(r"[\u4e00-\u9fff]")
_LATIN = re.compile(r"[A-Za-z]")
# str.format ({}, {0}, {name}, {name:>3}), printf (%s, %d, %(name)s) and Qt's %1 .. %99.
_HOLE = re.compile(r"\{[^{}]*\}|%\(\w+\)[sdfr]|%[sdfr]|%\d{1,2}")
_LINE = re.compile(
    r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d[,.]\d+ +(DEBUG|INFO|WARNING|WARN|ERROR|CRITICAL) +\S+ +[^\s:]+:)(.*)$"
)
# OCR 原文转储与堆栈/异常行特征：禁止将其中任何中文状态词洗成英文成功标记
_OCR_RAW_LINE = re.compile(r"Box\(|整屏读到|原文[:：]|boss_string is \[|\bocr(?:_result)?\s*[:=(]", re.I)
_TB_OR_EXC_LINE = re.compile(
    r"^(?:\s+|Traceback \(most recent call last\):|"
    r"(?:[A-Za-z_][\w.]*(?:Error|Exception|Warning|Exit|Interrupt)|"
    r"(?:[A-Za-z_][\w.]*\.)?Stop(?:Async)?Iteration)\b(?::|\s*$))"
)
_CONCAT_END = (" ", ":", "：")


def po_pairs(text: str) -> list[tuple[str, str]]:
    """用 polib 解析 gettext .po 的 (msgid, msgstr) 对：保留 BOM 与多行拼接，自动过滤 fuzzy、废弃(#~)、复数与空译文。"""
    clean = str(text or "").lstrip("\ufeff")
    if "\n" not in clean and "\r" not in clean:
        return []
    import polib  # noqa: PLC0415
    try:
        catalog = polib.pofile(clean)
    except (OSError, ValueError):
        return []
    return [(e.msgid, e.msgstr) for e in catalog
            if not e.obsolete and not e.fuzzy and not e.msgid_plural and e.msgid and e.msgstr]


def ts_pairs(text: str) -> list[tuple[str, str]]:
    """(source, translation) of a Qt Linguist .ts file. A translation marked unfinished, obsolete or
    vanished is not compiled into the .qm the program runs with, so it is left out."""
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        logging.getLogger("ark.outcome").info("解析鸣潮脚本界面翻译表失败", exc_info=True)
        return []
    return [(src.text, tr.text) for msg in root.iter("message")
            if (src := msg.find("source")) is not None and (tr := msg.find("translation")) is not None
            and src.text and tr.text and tr.get("type") not in ("unfinished", "obsolete", "vanished")]


@dataclass
class _Pattern:
    rx: re.Pattern
    source_parts: list[str]
    order: list[int]          # order[k]: the translation's hole that fills the source's k-th hole
    probe: str                # the translation's longest literal piece, to skip messages cheaply


@dataclass
class Tables:
    exact: dict[str, str] = field(default_factory=dict)        # translation -> source
    prefix: list[tuple[str, str]] = field(default_factory=list)  # (translation, source), longest first
    patterns: list[_Pattern] = field(default_factory=list)

    def message(self, msg: str) -> str | None:
        """The source string for a whole translated message, None when it is not one."""
        if (hit := self.exact.get(msg) or self.exact.get(msg.rstrip())) is not None:
            return hit
        for zh, en in self.prefix:
            if msg.startswith(zh):
                return en + msg[len(zh):]
        for p in self.patterns:
            if (not p.probe or p.probe in msg) and (m := p.rx.fullmatch(msg)):
                vals = m.groups()
                return p.source_parts[0] + "".join(vals[p.order[k]] + part for k, part in enumerate(p.source_parts[1:]))
        return None


_CACHE_LOCK = threading.Lock()
_CACHE: dict[str, tuple[tuple, Tables]] = {}
_PLAIN_HOLES = frozenset(("{}", "%s", "%d", "%f", "%r"))


def tables(okww_dir: Path | None = None) -> Tables:
    """The reverse tables from the catalogs under OK-WW's install root, rebuilt when a file changes;
    empty tables when neither catalog is there."""
    root = Path(okww_dir) if okww_dir else config.okww_root()
    po, ts = root / PO_REL, root / TS_REL
    stamp_list = []
    for p in (po, ts):
        try:
            st = p.stat()
            stamp_list.append((str(p), st.st_mtime_ns, st.st_size))
        except OSError:
            stamp_list.append((str(p), None, None))
    stamp = tuple(stamp_list)
    with _CACHE_LOCK:
        if (got := _CACHE.get(str(root))) and got[0] == stamp:
            return got[1]
    pairs: list[tuple[str, str]] = []
    read_failed = False
    for path, parse_fn in ((po, po_pairs), (ts, ts_pairs)):
        try:
            pairs += parse_fn(path.read_text(encoding="utf-8", errors="replace"))
        except FileNotFoundError:
            pass
        except OSError:
            read_failed = True
            logging.getLogger("ark.outcome").info("读取鸣潮脚本翻译文件失败", exc_info=True)
    by_zh: dict[str, set[str]] = {}
    for en, zh in pairs:
        if en != zh and _HAN.search(zh) and _LATIN.search(en):
            by_zh.setdefault(zh, set()).add(en)
    t = Tables()
    for zh, ens in by_zh.items():
        if len(ens) != 1:
            continue
        en = next(iter(ens))
        src_holes, dst_holes = _HOLE.findall(en), _HOLE.findall(zh)
        if not src_holes and not dst_holes:
            t.exact[zh] = en
            if en.endswith(_CONCAT_END):
                t.prefix.append((zh, en))
            continue
        if len(src_holes) != len(dst_holes):
            continue
        order, used, plain_dst, plain_i = [], set(), [i for i, h in enumerate(dst_holes) if h in _PLAIN_HOLES], 0
        for h in src_holes:
            if h not in _PLAIN_HOLES:
                idx = next((i for i, d in enumerate(dst_holes) if d == h and i not in used), None)
            else:
                idx, plain_i = (plain_dst[plain_i] if plain_i < len(plain_dst) else None), plain_i + 1
            if idx is None or idx in used:
                order = None
                break
            used.add(idx)
            order.append(idx)
        dst_parts = _HOLE.split(zh)
        if order is None or not any(_HAN.search(x) for x in dst_parts):
            continue
        body = "".join(re.escape(part) + ("(.*?)" if k < len(dst_holes) else "") for k, part in enumerate(dst_parts))
        if dst_parts[-1] == "" and body.endswith("(.*?)"):
            body = body[:-5] + "(.*)"
        t.patterns.append(_Pattern(re.compile(body, re.S), _HOLE.split(en), order, max(dst_parts, key=len)))
    t.prefix.sort(key=lambda p: len(p[0]), reverse=True)
    t.patterns.sort(key=lambda p: len(p.probe), reverse=True)
    if not read_failed:
        with _CACHE_LOCK:
            _CACHE[str(root)] = (stamp, t)
    return t


def normalize(text: str, okww_dir: Path | None = None) -> str:
    """按日志行把 OK-WW 词表整句译文还原成上游英文原文；严禁词表改写任何非 INFO/DEBUG 级别行。

    - INFO / DEBUG 行（非 OCR 原文、非 Traceback）：使用本机 ok.po / zh_CN.ts 词表还原；
    - 非 INFO / DEBUG 行（WARNING / WARN / ERROR / CRITICAL）：彻底禁止走 ok.po / zh_CN.ts 词表反译，
      仅走报错文案白名单 `_normalize_error_msg`，杜绝任何未枚举状态/体力词（如「体力不足以继续」
      -> 「not enough to continue」）在报错行被洗绿。
    """
    if not _HAN.search(text) or not ((t := tables(okww_dir)).exact or t.patterns):
        return text
    out, changed = [], False
    for line in text.splitlines(keepends=True):
        body = line.rstrip("\r\n")
        if (m := _LINE.match(body)) and _HAN.search(msg := m.group(3)) and not _OCR_RAW_LINE.search(msg):
            if m.group(2) in ("INFO", "DEBUG"):
                new = None if "Traceback (most recent call last):" in msg else t.message(msg)
            else:
                # 非 INFO/DEBUG 级别行禁止 ok.po/zh_CN.ts 词表反译，只走纯报错文案规范化
                new = _normalize_error_msg(msg)
            if new is not None and new != msg:
                line, changed = m.group(1) + new + line[len(body):], True
        out.append(line)
    return "".join(out) if changed else text


_log_gamelog_errors = logging.getLogger("ark.gamelog_errors")

REGISTRY = Path(__file__).with_name("gamelog_errors.txt")
VERDICT = re.compile(r"^verdict:\s+(recovered|not-a-fault)\s+-\s+(\S.*)$")

# The ERROR marker of each script's log, and how much of a line to quote.
_MARK = {
    "MAA": re.compile(r"\[ERR\]"),                  # MAA's gui.log copy
    "MaaEnd": re.compile(r"\[ERR\]"),               # MaaFramework's log copy
    "OK-WW": re.compile(r" (?:ERROR|CRITICAL|FATAL) "),                # OK-WW's ok-script log copy
}
_NUM = re.compile(r"\d+")
QUOTE = 300


Entry = namedtuple("Entry", ("script", "pattern", "kind", "why", "source", "line_no"))


def parse(text: str) -> "tuple[list[Entry], list[str]]":
    """(entries, problems) of a registry text; problems name the line."""
    entries, problems = [], []
    for i, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = [p.strip() for p in line.split(" | ")]
        if len(parts) != 4:
            problems.append(f"line {i}: not `script | regex | verdict: ... | source`")
        elif parts[0] not in _MARK:
            problems.append(f"line {i}: unknown script {parts[0]!r}")
        elif not (m := VERDICT.match(parts[2])):
            problems.append(f"line {i}: verdict is not `verdict: recovered - why` / `verdict: not-a-fault - why`")
        else:
            try:
                entries.append(Entry(parts[0], re.compile(parts[1]), m.group(1), m.group(2), parts[3], i))
            except re.error as exc:
                problems.append(f"line {i}: bad regex ({exc})")
    return entries, problems


_cache: dict = {}


def known(script: str, line: str, entries=None) -> "Entry | None":
    if entries is None:
        if "entries" not in _cache:
            try:
                ents, problems = parse(REGISTRY.read_text(encoding="utf-8"))
            except OSError as exc:
                ents, problems = [], [f"{REGISTRY.name} unreadable: {type(exc).__name__}"]
            if problems:
                _log_gamelog_errors.warning("游戏日志报错清单有 %d 行读不了，这些行不算登记：%s", len(problems), "；".join(problems[:3]))
            _cache["entries"] = ents
        entries = _cache["entries"]
    return next((e for e in entries if e.script == script and e.pattern.search(line)), None)


def _navigation_recoveries(lines):
    """只认同一次基质任务里的「导航出错 → 重传 → 刷取成功 → 任务完成」。"""
    end = collector_maaend
    recovered = set()
    for task, first, last in end._task_segments(lines):
        if "基质刷取" not in task or last is None or not (m := end._END_TASK_DONE.search(lines[last])):
            continue
        if end._strip_emoji(m[1]) != task:
            continue
        pending, retry = [], False
        for i in range(first + 1, last):
            line = lines[i]
            if "[ERR]" in line and "FailNavigation]" in line:
                pending.append(i)
                retry = False
            elif pending and not end._END_FW_LINE.match(line) and "[ERR]" not in line:
                if end._END_PLACE.search(line):
                    pending.clear()
                elif line.rstrip().endswith("准备传送到最近锚点"):
                    retry = True
                elif end._END_ESSENCE_DONE.search(line):
                    if retry and line.rstrip().endswith("已完成一次基质刷取"):
                        recovered.update(pending)
                    pending.clear()
    return recovered


def _log_errors(script: str, text: str, entries=None):
    """Classify each error once. Evidence for a retry never excuses an unknown error."""
    if (mark := _MARK.get(script)) is None:
        return [], []
    lines = (normalize_okww_log(text) if script == "OK-WW" else text).splitlines()
    proven = _navigation_recoveries(lines) if script == "MaaEnd" and "FailNavigation]" in text else set()
    unknown, healed = {}, {}
    for i, raw in enumerate(lines):
        if not (m := mark.search(raw)):
            continue
        line = raw.rstrip()
        e = known(script, line, entries)
        if e is None or (script == "MaaEnd" and "FailNavigation]" in line and i not in proven):
            shape = _NUM.sub("#", line[m.start():])[:160]
            unknown.setdefault(shape, [line[:QUOTE], 0])[1] += 1
        elif e.kind == "recovered":
            healed.setdefault(id(e), [e, line[:QUOTE], 0])[2] += 1
    return [tuple(v) for v in unknown.values()], [tuple(v) for v in healed.values()]


def unregistered(script: str, text: str, entries=None) -> "list[tuple[str, int]]":
    return _log_errors(script, text, entries)[0]


def recovered_kinds(script: str, text: str, entries=None) -> "list[tuple[Entry, str, int]]":
    return _log_errors(script, text, entries)[1]


def check_round(eng, rec) -> "list[tuple[str, int]]":
    """Push the unregistered ERROR lines of a round AUTO-MAS booked as a success.

    One WARNING per round, titled and worded for him (texts.gamelog_unknown_errors),
    the raw lines to the technical log as one red item. Known upstream self-healing
    entries in gamelog_errors.txt log INFO only (never written to the daily report);
    `not-a-fault` entries: nothing. Returns what was unregistered.
    Never raises: a log that cannot be read is said (a WARNING), never taken as clean."""
    from ark_relay.core import statestore as techlog  # noqa: PLC0415
    from ark_relay.core.config import GAME_ZH, SERVER_TZ  # noqa: PLC0415
    from ark_relay.features import errwatch  # noqa: PLC0415
    script = getattr(rec, "script", "")
    if script not in _MARK or not getattr(rec, "log_path", None):
        return []
    try:
        text = Path(rec.log_path).read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        _log_gamelog_errors.warning("%s %s 的日志读不了（%s），这一趟日志里的报错没查", script, rec.run_id, type(exc).__name__)
        return []
    game = GAME_ZH.get(script, script)
    found, healed = _log_errors(script, text)
    if healed:
        # 成功轮次日志中已登记的已知上游自恢复行：仅记 info（不进日报、不刷群）；
        # 未登记的未知 ERROR 行仍在下方 100% 走 errwatch.alarm 直推企微群。
        _log_gamelog_errors.info(
            "%s那一趟跑成功了，日志里有 %d 种已登记的自恢复行\n%s %s: %s",
            game, len(healed), script, rec.run_id,
            "; ".join(f"{line} ({n} lines, line {e.line_no} of {REGISTRY.name})" for e, line, n in healed[:8]))
    if not found:
        return []
    started = getattr(rec, "started", None)
    shown = "；".join(f"{line}（{n} 行）" for line, n in found[:8])
    techlog.add_red((started or datetime.now(tz=SERVER_TZ)).strftime("%Y-%m-%d"), "游戏日志里没登记的报错",
                    [f"{script} {rec.run_id}：{len(found)} 种没登记的报错：{shown}"],
                    state_dir=getattr(eng.cfg, "state_dir", None))
    _log_gamelog_errors.warning(
        "%s %s 跑成功了，日志里有 %d 种没登记的报错：%s", script, rec.run_id, len(found), shown,
        extra=errwatch.alarm(texts.gamelog_unknown_errors(game),
                             texts.gamelog_unknown_errors_body(game, started.strftime("%H:%M") if started else "", len(found))))
    return found


log = logging.getLogger("ark.outcome")


@dataclass
class Check:
    """One verification result. `ok=False` gets reported."""

    label: str          # plain language, goes straight into the notification
    ok: bool
    detail: str = ""    # why it was judged this way, for troubleshooting
    # "" = a task that did or did not do its job; SETTINGS = the run went by defaults
    # because a new version reset the user's settings (failed, but not 「没干成」);
    # SKIPPED = the task's own schedule says not today (passed, but not 「干成的」);
    # SATISFIED = essence target mode found the ticked weapons' essences already
    # owned and stopped without farming (passed, but not 「干成的」 either);
    # RETRY = a gathering route that gathered nothing and is handed to the per-route
    # retry before power-off, whose outcome decides the group alarm (not 「干成的」).
    kind: str = ""
    # 机器读的：这一项是哪件事（下面的 *_KEY），和判它用的数（data）。下游按 key 找、按 data 取，不认 label / detail 的中文
    key: str = ""
    data: dict = field(default_factory=dict)


SETTINGS = "settings"
FIGHT_KEY, DAILY_ACTIVITY_KEY, WEEKLY_BOSS_KEY, WEEKLY_GARDEN_KEY = "fight", "daily_activity", "weekly_boss", "weekly_garden"
SKIPPED = "skipped"
SATISFIED = "satisfied"
RETRY = "retry"


# 任务状态/完成/进度类中英对照表：仅允许作用于 INFO/DEBUG 级真实任务消息（绝不触碰 ERROR/CRITICAL/堆栈/OCR 原文）
_OKWW_STATUS_PREFIX = (
    ("每日任务已完成，开始传送并刷取", "Daily task completed, start teleport to farm "),
    ("进入战斗，控物状态：", "enter combat "),
    ("梦魇巢穴无法到达，跳过本次：", "nightmare nest unreachable, skip this run: "),
    ("首领传送准备结果：", "teleport_to_boss prepared as "),
)
_OKWW_STATUS_EXACT_MAP = {
    "每日任务已完成": "Daily Task Completed",
    "每周乐园任务已完成": "weekly garden already completed",
    "乐园任务完成, 已达到上限": "Garden task completed; limit reached",
    "重新传送后行走搜索声骸成功": "farm echo walk find true after re-teleport",
    "行走搜索声骸成功": "farm echo walk find true",
    "梦魇巢穴：拾取后检测到战斗": "nightmare nest: combat detected after pick",
    "战斗中已吸收声骸，跳过搜索。": "Captured echo during combat, skipping search.",
    "战斗中已吸收声骸": "Captured echo during combat",
    "已打开残象探寻": "opened gray_book_boss",
    "开始走向奖励": "start walk_to_treasure",
    "体力已用尽": "used all stamina",
    "体力不足": "not enough stamina",
}

# 上游报错文案中英对照表（仅用于把中文报错名统一成规范英文报错名，绝不含任何完成/进度洗绿词）
_OKWW_ERROR_ZH_TO_EN = (
    ("梦魇巢穴任务失败", "NightmareNestTask Failed"),
    ("无法领取先约电台奖励", "can not battle pass"),
    ("未识别到先约电台页面，跳过奖励领取。", "Battle Pass page not detected. Skipping rewards."),
    ("每日任务已结束。未识别到先约电台页面，已跳过奖励领取。",
     "Daily tasks finished. Battle Pass rewards skipped because the page was not detected."),
    ("请在大世界并在队伍中开始", "Please start in game world and in team"),
    ("传送到首领失败", "Teleport to boss failed"),
    ("找不到boss列表", "can't find gray_book_boss"),
    ("找不到前往挑战按钮", "can't find boss_proceed"),
    ("未进入战斗", "not in combat"),
    ("每日任务异常停止", "Daily Task exception stopped"),
    ("等待游戏启动错误", "waiting for game to start error"),
    ("游戏窗口未连接", "Game window is not connected"),
    ("未连接，请选择正确的游戏窗口。", " is not connected, please select the game window."),
    ("当前游戏或模拟器不支持选择的截图方式!", "Selected capture method is not supported by the game or your system!"),
)

# 标准 OK-WW 日志行：<ts> <LEVEL> <thread> [<logger>:]<msg>（兼容测试中省略 <logger>: 的形式）
_OKWW_STRUCT_LINE = re.compile(
    r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d[,.]\d+ +)(DEBUG|INFO|WARNING|WARN|ERROR|CRITICAL)( +\S+ +(?:[^\s:]+:)?)(.*)$"
)
# 任意时间戳行头（含无毫秒、ISO T、带方括号或大小写/未知级别），用于跨行跟踪日志记录归属级别
_OKWW_ANY_TS_LINE = re.compile(r"^\[?\d{4}-\d\d-\d\d[ T]\d\d:\d\d:\d\d")
_OKWW_ANY_TS_LEVEL = re.compile(r"^\d{4}-\d\d-\d\d[ T]\d\d:\d\d:\d\d(?:[,.]\d+)? +([A-Za-z]+)\b")
# Python Traceback 行头、异常链过渡句及顶层异常行（命中即把当前记录切换为 ERROR，阻断后续续行被误判）
_OKWW_TB_HEADER_OR_EXC = re.compile(
    r"^(?:Traceback \(most recent call last\):|"
    r"During handling of the above exception, another exception occurred:|"
    r"The above exception was the direct cause of the following exception:|"
    r"(?:[A-Za-z_][A-Za-z0-9_.]*(?:Error|Exception|Warning|Exit|Interrupt)|"
    r"(?:[A-Za-z_][A-Za-z0-9_.]*\.)?Stop(?:Async)?Iteration)\b(?::|\s*$))"
)
# Python 堆栈帧行与重复帧省略行（即使日志切片恰好从堆栈中间截入、没有前置行头或 Traceback 标题，也视为进入 ERROR 上下文）
_OKWW_STACK_FRAME = re.compile(
    r'^(?:\s+File\s+"[^"]+",\s+line\s+\d+|[ \t]*\[Previous line repeated \d+ more times\])'
)
# Python 堆栈续行形态（切片从缩进代码行/3.11+ 插入符行开头且当前无前置级别时，视为进入 ERROR 上下文）
_OKWW_TB_CONT = re.compile(r"^(?:[ \t]+\S|\[Previous line repeated \d+ more times\])")
# 无时间戳但带任务/模块前缀的精简测试行（如 DailyTask:每日任务已完成；严禁匹配 RuntimeError: ...）
_OKWW_BARE_TASK_LINE = re.compile(
    r"^((?:[A-Za-z][A-Za-z0-9_]*Task|CombatCheck|BaseCombatTask|TaskExecutor|start_controller|ok):)(.*)$"
)


def _advance_record_level(body: str, cur_level: "str | None") -> "tuple[str | None, bool, re.Match[str] | None]":
    """按有状态日志记录机推进单行 OK-WW 日志的归属级别。

    返回 `(next_level, is_info_like, struct_match)`：
    - `next_level`：供下一行继承的记录级别（如 INFO/DEBUG/ERROR/WARNING/CRITICAL/UNKNOWN/OCR_RAW）；
      空行保持原级别，避免 ERROR 记录中的空行把状态洗回 None；
    - `is_info_like`：仅当本行属于真实 INFO/DEBUG 记录（或无前置行头的精简非异常测试行）且不是
      OCR 原文转储、堆栈/异常行或缩进代码帧时为 True；
    - `struct_match`：命中标准 `_OKWW_STRUCT_LINE` 时的正则匹配对象，否则为 None。
    """
    if not body.strip():
        return cur_level, False, None
    if m := _OKWW_STRUCT_LINE.match(body):
        level, msg = m.group(2), m.group(4)
        if level not in ("INFO", "DEBUG"):
            return level, False, m
        if "Traceback (most recent call last):" in msg or _OKWW_TB_HEADER_OR_EXC.match(msg.lstrip()):
            return "ERROR", False, m
        return ("OCR_RAW", False, m) if _OCR_RAW_LINE.search(msg) else (level, True, m)
    if _OKWW_ANY_TS_LINE.match(body):
        # 带时间戳但不符合标准 OK-WW 行头的行（如无毫秒、小写 error/warn/info、未知级别或管道分隔）：
        # 严格只把大写 INFO/DEBUG 视为信息行，其余一律标为大写报错级别或 UNKNOWN，防止其续行被洗绿
        raw_lv = mt.group(1) if (mt := _OKWW_ANY_TS_LEVEL.match(body)) else ""
        if raw_lv in ("INFO", "DEBUG") and "Traceback (most recent call last):" not in body:
            return ("OCR_RAW", False, None) if _OCR_RAW_LINE.search(body) else (raw_lv, True, None)
        lv_up = raw_lv.upper()
        return (lv_up if lv_up in ("WARNING", "WARN", "ERROR", "CRITICAL", "FATAL") else "UNKNOWN"), False, None
    # 非时间戳续行 / 堆栈帧 / 异常行 / 无行头精简测试行
    if ("Traceback (most recent call last):" in body or _OKWW_TB_HEADER_OR_EXC.match(body)
            or _OKWW_STACK_FRAME.match(body) or (cur_level is None and _OKWW_TB_CONT.match(body))):
        return "ERROR", False, None
    ok_info = cur_level in (None, "INFO", "DEBUG") and not _TB_OR_EXC_LINE.match(body) and not _OCR_RAW_LINE.search(body)
    return cur_level, ok_info, None


def iter_okww_info_lines(text: str):
    """只产出 OK-WW 日志中属于 INFO/DEBUG 记录的有效文本行（含无前置行头的非异常精简单测行）。

    彻底过滤掉 ERROR/WARNING/WARN/CRITICAL/UNKNOWN 记录及其全部续行、Python 堆栈、异常行与 OCR 原文转储，
    供 activity.morning 等业务信号匹配共用，避免把报错文案误当正常状态。
    """
    cur_level: str | None = None
    for raw in (text or "").splitlines():
        cur_level, is_info_like, _ = _advance_record_level(body := raw.rstrip("\r\n"), cur_level)
        if is_info_like:
            yield body


def _normalize_error_msg(msg: str) -> str:
    """仅把已知上游中文报错短语归一为规范英文报错短语（绝不改写任何任务完成/体力/进度词，也不改写堆栈正文）。"""
    if not msg or not _HAN.search(msg):
        return msg
    out, sep, tail = msg.partition("Traceback (most recent call last):")
    for zh, en in _OKWW_ERROR_ZH_TO_EN:
        out = out.replace(zh, en)
    return out + sep + tail


def normalize_okww_log(text: str) -> str:
    """按日志行结构化把 zh_CN OK-WW 日志还原为规范上游英文消息，彻底杜绝全文替换与续行洗绿报错。

    1. 优先用本机 OK-WW 词表（ok.po / zh_CN.ts）按整句安全还原 INFO/DEBUG 行（非 INFO/DEBUG 行彻底禁止词表改写，仅走报错白名单）；
    2. 再逐行按有状态记录机解析：跨行跟踪当前记录级别，严禁改写 ERROR/WARNING/CRITICAL/UNKNOWN/
       Traceback/异常堆栈/OCR 原文及其续行中的任何状态词，仅对 INFO/DEBUG 真实任务消息做中→英规范化。
    """
    if not text or not _HAN.search(text):
        return text
    try:
        text = normalize(text)
    except Exception:  # 词表读不出时照常走手写结构化行级对照表
        from ark_relay.features import errwatch  # noqa: PLC0415
        log.warning("OK-WW 翻译表读不出来，只用手写对照表", exc_info=True, extra=errwatch.no_hold())
    if not _HAN.search(text):
        return text
    out: list[str] = []
    cur_level: str | None = None
    for line in text.splitlines(keepends=True):
        body = line.rstrip("\r\n")
        eol = line[len(body):]
        cur_level, is_info_like, struct_m = _advance_record_level(body, cur_level)
        if body and _HAN.search(body):
            prefix = msg = None
            status_mode = False
            if struct_m is not None:
                prefix, level, msg = struct_m.group(1) + struct_m.group(2) + struct_m.group(3), struct_m.group(2), struct_m.group(4)
                if level in ("INFO", "DEBUG") and is_info_like:
                    status_mode = True
                elif level not in ("INFO", "DEBUG") and not _OCR_RAW_LINE.search(msg):
                    # ERROR / CRITICAL / WARNING：仅做纯报错短语归一，绝对不触碰任何完成/进度/体力状态词
                    new_msg = _normalize_error_msg(msg)
                    if new_msg != msg:
                        line = prefix + new_msg + eol
            elif is_info_like and (m := _OKWW_BARE_TASK_LINE.match(body)):
                # 仅在当前记录属于 INFO/DEBUG 或无前置行头的裸单测行时翻译裸任务行；
                # ERROR/WARNING/CRITICAL/UNKNOWN/Traceback 续行绝不翻译
                prefix, msg, status_mode = m.group(1), m.group(2), True
            if status_mode and msg and _HAN.search(msg) and not _OCR_RAW_LINE.search(msg) and "Traceback (most recent call last):" not in msg:
                stripped = msg.rstrip()
                trail = msg[len(stripped):]
                if hit := _OKWW_STATUS_EXACT_MAP.get(stripped):
                    new_msg = hit + trail
                elif (pfx := next(((zh, en) for zh, en in _OKWW_STATUS_PREFIX if stripped.startswith(zh)), None)):
                    new_msg = pfx[1] + stripped[len(pfx[0]):] + trail
                elif stripped.startswith("info_set 错误 "):
                    new_msg = "info_set 错误 " + _normalize_error_msg(stripped[len("info_set 错误 "):]) + trail
                else:
                    new_msg = _normalize_error_msg(msg)
                if new_msg != msg:
                    line = prefix + new_msg + eol
        out.append(line)
    new = "".join(out)
    return new if new != text else text


# Lines that mean a nest fight happened (opening the book, teleporting and reading the
# list do not count). Only the nest task's own lines: other words showed up only in other
# tasks' traceback frames (tests/fixtures/m6-okww/0921-weekly.log:27-28) and booked an unreachable nest as fought.
_NEST_ENGAGED = re.compile(r"NightmareNestTask:(enter combat|farm echo walk|nightmare nest: combat detected)")
# Printed by our patch when every chosen nest is at its cap (a normal skip).
_NEST_ALL_FULL = "指定点位都已打满，跳过"
# The overrides log the nest filter they applied; every nest entered is clicked
# through its count box:
#   NightmareNestTask:nightmare nest: 只刷 ['落渊南丘']（设置来自母本）
#   NightmareNestTask:left_click 已击败残象：0/41 (1729, 347) after_sleep 2
_NEST_FILTER_LINE = re.compile(r"nightmare nest: 只刷 \[")
_NEST_CLICK = re.compile(r"left_click 已击败残象[：:]\s*\d+/(\d+)")
# The overlay's combat_nest names the nest it clicks, as OCR read it beside the count
# (ark_overrides NEST_NAME_LINE; 「?」 when no name was read):
#   NightmareNestTask:nightmare nest: nest name: 落渊南丘残象聚落
_NEST_NAME = re.compile(r"nightmare nest: nest name: ([^\n]*)")
_NEST_NOT_FOUND = "列表里没找到指定的点位"
# Upstream's line when travel to a nest did not happen (NightmareNestTask
# _travel_to_nest_or_skip), e.g. 「nightmare nest unreachable, skip this run: go_nest:48:18」.
_NEST_UNREACHABLE = re.compile(r"nightmare nest unreachable")
# The overrides' line when a nest's travel failed a second time in the run (ark_overrides
# NEST_GAVE_UP_LINE; the first failure is retried at once):
#   NightmareNestTask:nightmare nest: 传送两次都不过去，这一轮不打了 go_nest:48:18（梦枢天罗残象聚落）
_NEST_GAVE_UP = re.compile(r"nightmare nest: 传送两次都不过去，这一轮不打了 \S+（([^）\n]*)）")
# The overrides' line when find_nest could not be installed at all: no nests this run
# rather than upstream's 「every nest that reads 0」 (okww_files/parts/echo_nest.py.txt, NightmareNestTask.run).
_NEST_FILTER_MISSING = "只刷指定点位的改动没装上，这一轮不刷巢穴"
# The overrides' find_nest when a wanted nest's name was read and its count was not
# (NEST_COUNT_UNREAD there): stopped on that page, with screenshot nest_count_unread.
_NEST_COUNT_UNREAD = "指定点位的名字读到了，计数没读到"
# The overrides' line when find_nest went in adapted to a changed upstream body
# (NEST_ADAPTED there): installed, but not checked against the new body by us.
_NEST_ADAPTED = "只刷指定点位的过滤是按 OK-WW 新版适配装上的"
# Marker that DailyTask finished (printed by upstream itself; since v3.8.35, DailyTask.run
# logs _DAILY_DONE_NO_BP instead when claim_battle_pass returned False, e.g. between seasons).
_DAILY_DONE = "Daily Task Completed"
_DAILY_DONE_NO_BP = "Daily tasks finished. Battle Pass rewards skipped because the page was not detected."


def okww_daily_done(text: str) -> bool:
    """只认最后一次启动中的日常收尾。上游改词时需完整的日常操作链及执行器成功退出。"""
    level, done, phase = None, False, 0
    for line in normalize_okww_log(text).splitlines():
        level, info, m = _advance_record_level(line, level)
        if not m:
            if info and (line.strip() == "DailyTask:" + _DAILY_DONE or level is None and line.strip() == _DAILY_DONE):
                done = True
            continue
        src, msg = m[3].strip(), m[4].strip()
        if (src == "MainThread ok:" and msg.startswith(("pyappify ", "ok-script init "))
                or src == "TaskExecutor TaskExecutor:" and msg.startswith("get queued onetime_task ")):
            done, phase = False, 0
        elif src == "TaskExecutor DailyTask:":
            if (info and msg == _DAILY_DONE or
                    level in ("INFO", "WARNING", "WARN") and msg == _DAILY_DONE_NO_BP):
                done = True
            elif not info:
                phase = 0
            elif msg == "info_set current task claim mail":
                phase = 1
            elif phase == 1 and msg == "battle pass":
                phase = 2
            elif phase == 2 and msg == "info_set current task in main esc=True":
                phase = 3
        elif (src == "TaskExecutor TaskExecutor:" and info and phase == 3
              and msg == "Successfully Executed Task, Exiting Game and App!"):
            done = True
        elif src.startswith("TaskExecutor ") and (not info or src.endswith("Task:")):
            phase = 0
    return done


# Stamina is farmed by TacetTask, ForgeryTask or SimulationTask (upstream DailyTask.py:117-128).
# Only their own lines count: 「enter combat」 / 「start walk_to_treasure」 are logged by every
# fighting task, and the weekly boss and the nest run before stamina farming.
_STAMINA_TASK = r"(?:TacetTask|ForgeryTask|SimulationTask):"
# A stamina fight happened.
_STAMINA_SPENT = re.compile(_STAMINA_TASK + r"(?:enter combat|start walk_to_treasure)")
# Nothing (more) to farm: TacetTask.py:105 (not_enough_stamina, logged when the total
# is under one run) and DomainTask.py:63 / :106.
_STAMINA_SHORT = re.compile(_STAMINA_TASK + r"(?:used all stamina|not enough stamina)")
_BOSS_FAILED = re.compile(_STAMINA_TASK + r"强敌领奖：(出错，[^\n]*|培养目标不是[^\n]*|设置读不出[^\n]*|已经打了[^\n]*)")
_BOSS_FULL = re.compile(_STAMINA_TASK + r"强敌领奖：(\S+?)的(\S+?)已经够了（([^）\n]*)）")
_BOSS_SHORT = re.compile(_STAMINA_TASK + r"强敌领奖：体力 -?\d+ \+ 备用 -?\d+ 不够领一次")
# Three revives and upstream stops farming and returns quietly: TacetTask.py:79,
# DomainTask.py:73 (FarmEchoTask's own 「farm 4c: …」 is not stamina farming).
_STAMINA_DIED = re.compile(_STAMINA_TASK + r"farm_(?:tacet|domain): exceeded recovery retries \((\d+)\)")
# A stamina reading. Our get_stamina override logs 「…按没读到处理（-1）…」 and returns -1 when it
# could not read, and upstream then says 「used all stamina」 though nothing was read
# (TacetTask.py:61-66). A real reading is logged by info_set (-1 does not match).
_STAMINA_READ = re.compile(_STAMINA_TASK + r"(?:[^\n]*(按没读到处理（-1）)|info_set current_stamina \d)")
STAMINA_UNREAD_SAY = "体力读不出来，没刷"
# The 「不刷体力」 flag file was there: the overlay's farm hook logs this line and
# returns without farming (okww_files/parts/stamina_daily.py.txt, _farm_hook). Only the
# line's start is matched: the rest names the file, a word the texts gate keeps out
# of the relay's literals; no other overlay line starts this way.
_STAMINA_FLAGGED = re.compile(_STAMINA_TASK + r"刷体力已禁用（")
STAMINA_FLAG_SAY = "不刷体力的标记还在"


# The activity points read after open_daily opens the dailies page. A first reading
# already >= 100 means the dailies were finished before this run started, and OK-WW
# only claims the rewards.
_DAILY_POINTS = re.compile(r"info_set total daily points (\d+)")
# open_daily's reading of the 180-waveplate daily task (upstream DailyTask.py:225-233).
# Upstream farms only while it is under 180 and the points are under 100 (:88-89);
# at 180 it skips the farm with no line of its own (:117-128).
_DAILY_PROGRESS = re.compile(r"DailyTask:info_set current daily progress (\d+)")
# The overlay's claim_daily then farms what upstream skipped (「刷到空」), saying so
# first, and logs an error line when that farm raised (okww_files/parts/stamina_daily.py.txt
# claim_daily_after_farm).
_LEFTOVER_FARM = re.compile(r"DailyTask:(上游这趟不刷体力（[^）\n]*）)")
_LEFTOVER_FAILED = re.compile(r"DailyTask:补刷体力出错，照常领日常奖励: ([^\n]*)")
# The overlay's line when a failed step had the game's 「账号在别处登录」 notice on screen
# (okww_files/parts/common.py.txt KICKED_LINE): that is the reason, not the step's own error.
KICKED_LINE = "鸣潮账号在别处登录，游戏被顶下线："
KICKED_SAY = "这个号在别处登录了，游戏被顶下线"
# How long before the error it explains a KICKED_LINE may be (the claim can wait out ensure_main's 180 s).
KICKED_WINDOW_S = 300
# Where one OK-WW run ends and the next begins: a KICKED_LINE before either explains nothing after it.
_RUN_BOUNDS = (_DAILY_DONE, _DAILY_DONE_NO_BP, " MainThread ok:pyappify ")
# Full value of the daily activity meter; the reading can go above it.
_DAILY_POINTS_TARGET = 100

# The overlay's daily-chest lines (okww_files/parts/stamina_daily.py.txt DAILY_*): every
# chest up to the points is clicked and checked for the claimed tick. A chest not
# claimed is an item undone; so are points under 100, saying only the score
# (docs/NOTIFICATIONS.md, 「⚠️ 这一轮没干完」).
_DAILY_REWARD_POINTS = re.compile(r"活跃奖励：活跃度 (\d+)")
_DAILY_REWARD_FAILED = re.compile(r"活跃奖励没领到：(.+)")
_DAILY_REWARD_OK = "活跃奖励：领完核对通过"
_DAILY_REWARD_UNCHECKED = re.compile(r"活跃奖励：没有核对，(.+)")

_BATTLE_PASS_OK = "战令：页面打开了，点了领取（等级 "
_BATTLE_PASS_RETRY = "战令：第一次没打开，回大世界再开一次"
_BATTLE_PASS_FAILED = "战令没领到："
_BATTLE_PASS_UNCHECKED = "战令：没有重试，"
# upstream's 「can not battle pass, maybe ended」 (<= v3.8.34) or 「Battle Pass page not detected」 (>= v3.8.35)
_BATTLE_PASS_UPSTREAM_FAILED = ("can not battle pass", "Battle Pass page not detected")
_BATTLE_PASS_CLOSED = "暂未开播"

# ── weekly boss claims ──
# 「周本领奖：已点确认」 is logged right after the click and proves nothing on its
# own. A claim counts only when the overlay re-reads the game's weekly counter and
# logs one of the three read-back lines (written verbatim by the overlay).
WEEKLY_CLICKED = "周本领奖：已点确认"
WEEKLY_CLAIM_OK = re.compile(r"周本领奖：回读确认领到，本周剩余 (\d+)/3→(\d+)/3")
# 只认到括号为止：覆盖层后半句改过措辞（82745ae9 起是「这次多半没领到，照常接着打」），旧正则从此一条也认不到
WEEKLY_CLAIM_SAME = re.compile(r"周本领奖：回读次数没变（(\d+)/3）")
WEEKLY_CLAIM_UNREAD = "周本领奖：回读没读到本周剩余次数"
# The pre-entry reading, e.g. 「本周剩余可收取次数：2/3」 inside 周本本周剩余次数原文.
WEEKLY_READ = re.compile(r"本周剩余可收取次数[：:]\s*(\d+)\s*[/／]\s*(\d+)")
# The overlay's end-as-failed mark (okww_files/parts/common.py.txt FAILED_MARK)
# and the line it starts.
FAILED_MARK = "这一趟按失败结束："
_WEEKLY_FAILED = re.compile(FAILED_MARK + r"(.+)")
_SCREEN_DUMP = re.compile(r"[。，,；;\s]*整屏读到.*$", re.S)


def without_screen_dump(reason: str) -> str:
    """`reason` without the overlay's trailing 「整屏读到 …」 OCR dump."""
    return _SCREEN_DUMP.sub("", reason).strip()
# The overlay's waveplate-shortage skip lines (current and old wording); both
# overlay paths log one before ending the run. Also read by
# collector_okww._okww_steps.
WEEKLY_SHORT = re.compile(r"波片不足挡住开启挑战|结晶波片不足，取消并跳过本次周本")
WEEKLY_SHORT_SAY = "周本奖励没领：结晶波片不足"
# A weekly fight happened. 「teleport_to_boss prepared as」 is only the landing and
# 「周本领奖：打完了」 can be logged without a fight; a real fight logs upstream's
# 「FarmEchoTask:enter combat」, and the claim dialog appears only after a won fight.
_WEEKLY_FOUGHT = re.compile(r"FarmEchoTask:enter combat|周本领奖：认出弹窗|周本领奖：回读确认领到")
_ADDITIONAL_FAILED = re.compile(r"附加任务出错[^:：\n]*[:：][ \t]*(.*)")
_TRACEBACK_TAIL = re.compile(r"\s*Traceback \(most recent call last\):.*$")


# An OK-WW log also holds other loggers' lines (e.g. pyappify's changelog) with the words the
# checks look for, so the run checks read only TaskExecutor's lines; a bare 「TaskName:msg」
# line (no timestamp, no level, the tests' form) is kept too.
_OKWW_LINE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3} \w+ (\S+)")


def _task_lines(text: str) -> str:
    """Keep only the task executor's own lines of an OK-WW run log.

    Drops every line of a logger other than TaskExecutor. Idempotent.
    """
    kept = [line for line in normalize_okww_log(text).splitlines()
            if (m := _OKWW_LINE.match(line)) is None or m.group(1) == "TaskExecutor"]
    return "\n".join(kept)


_UNVERIFIED_MSG = (
    ("no_readback", "点了确认 {} 次、领完没再读次数，没核实领到"),
    ("unchanged", "领完再读次数没变 {} 次，没领到"),
    ("unread", "领完再读没读到剩余次数 {} 次，没核实领到"),
)


def weekly_claims(text: str) -> dict:
    """Count the weekly claim attempts of one log by what the read-back said.

    verified: the counter dropped. unchanged: it did not. unread: the read-back
    failed. no_readback: a click with no read-back line at all (logs from before
    the read-back existed). attempted: clicks, or read-backs if more.
    """
    verified, unchanged, unread = len(WEEKLY_CLAIM_OK.findall(text)), len(WEEKLY_CLAIM_SAME.findall(text)), text.count(WEEKLY_CLAIM_UNREAD)
    attempted = max(text.count(WEEKLY_CLICKED), verified + unchanged + unread)
    return {"verified": verified, "unchanged": unchanged, "unread": unread,
            "no_readback": attempted - verified - unchanged - unread, "attempted": attempted}


def weekly_left(text: str) -> "int | None":
    """Claims left this week: the newest reading of the game's own counter in the log.

    Readings are the pre-entry OCR and the read-back after a claim (its 「after」, or
    the unchanged count). A click without a read-back changes nothing here, so an
    old log keeps its pre-entry number; the 0/3 gate on the next entry catches an
    overshoot. None when the log has no reading at all.
    """
    found = [(m.start(), int(m.group(grp)))
             for rx, grp in ((WEEKLY_READ, 1), (WEEKLY_CLAIM_OK, 2), (WEEKLY_CLAIM_SAME, 1))
             for m in rx.finditer(text)]
    return max(max(found)[1], 0) if found else None


def weekly_unverified(c: dict) -> str:
    """The claim attempts that are not a confirmed claim, in words; "" when none."""
    return "；".join(tpl.format(c[k]) for k, tpl in _UNVERIFIED_MSG if c[k])


WEEKLY_GO_CLAIM = "周本领奖：打完了，去结晶按 F"


def weekly_incomplete_reason(text: str, c: "dict | None" = None) -> str:
    """Why a weekly-boss run that confirmed >=1 claim still silently dropped a reward; '' when ok.

    Unverified claims are never excused by a later shortage or failed mark. The other
    silent-drop heuristics apply only when neither WEEKLY_SHORT nor _WEEKLY_FAILED fired,
    so explicit reasons keep their own wording (2026-11-23: a lap exited silently with 1/3 left).
    """
    t = _task_lines(text)
    c = weekly_claims(t) if c is None else c
    if not c["verified"]:
        return ""
    if c["attempted"] > c["verified"]:
        return weekly_unverified(c)
    if WEEKLY_SHORT.search(t) or _WEEKLY_FAILED.search(t):
        return ""
    remain, go_claim = weekly_left(t), t.count(WEEKLY_GO_CLAIM)
    if remain != 0 and go_claim > c["verified"]:
        return f"周本打了 {go_claim} 圈去领奖，只领到了 {c['verified']} 次" + (f"（本周还剩 {remain} 次未领）" if remain is not None else "")
    if remain is not None and remain > 0 and _STAMINA_SPENT.search(t):
        return f"周本只领到了 {c['verified']} 次（本周还剩 {remain} 次），不是波片不足，后续又刷了体力，存在漏领"
    if remain != 0 and "farm 4c error" in t:
        return f"周本只领到了 {c['verified']} 次" + (f"（本周还剩 {remain} 次）" if remain is not None else "") + "，之后报错退出，存在漏领"
    return ""


def latest_okww_run_log(history_dir) -> "tuple[Path, str] | None":
    """(path, text) of the newest OK-WW run log AUTO-MAS kept, looking back a week. None when there is none."""
    hist = Path(history_dir)
    if not hist.is_dir():
        return None
    days = sorted((d for d in hist.iterdir() if d.is_dir()), reverse=True)[:7]
    logs = [f for d in days for f in d.rglob("OK-WW-*.log")]
    from ark_relay.core.collector import _db_rows  # noqa: PLC0415 - collector imports this module
    week = {d.name for d in days}
    logs += [f for rid, _t, date_s, _u, script_name, _m, _d, log_rel in _db_rows(hist)
             if str(script_name).startswith("OK-WW") and str(date_s) in week
             and (f := hist / (log_rel or f"{date_s}/{rid}/0.log")).is_file()]
    best: tuple[float, Path] | None = None
    for f in logs:
        try:
            mt = f.stat().st_mtime
        except OSError:
            log.info("读取鸣潮脚本日志时间失败，已跳过该文件", exc_info=True)
            continue
        if best is None or mt > best[0]:
            best = (mt, f)
    if best is None:
        return None
    try:
        return best[1], best[1].read_text(encoding="utf-8", errors="replace")
    except OSError:
        from ark_relay.features import errwatch  # noqa: PLC0415
        log.warning("读取最新鸣潮脚本运行日志失败", exc_info=True, extra=errwatch.no_hold())
        return None


_PATCH_EFFECTS = (
    ("周本改动在跑（进本前读剩余次数）",
     r"FarmEchoTask:left_click boss_proceed",
     r"周本本周剩余次数原文: .*次数[^0-9]{0,6}\d\s*[/／]\s*3", "周本任务点了「前往」"),
    # Triggered only by a real fight (see _WEEKLY_FOUGHT): a 0/3 or short-on-waveplates
    # skip never reaches the crystal, so it has nothing to claim. Done means the
    # read-back confirmed a claim, or the game said this week is already capped.
    ("周本领奖改动在跑（打完按 F 领奖）",
     r"(?s)Teleport to Boss Weekly Challenge.*FarmEchoTask:enter combat",
     r"周本领奖：回读确认领到|收取物资次数已达到上限", "周本打了一场"),
    ("巢穴改动在跑（只刷指定点位）",
     r"NightmareNestTask:opened gray_book_boss", r"nightmare nest: 只刷 \[", "巢穴任务打开了残象聚落页"),
    ("巢穴进点位留图在跑（点进点位前截图）",
     r"NightmareNestTask:(farm echo walk find true|Captured echo during combat|nightmare nest unreachable)",
     r"nightmare nest: 点进点位", "巢穴任务进了点位"),
    ("巢穴传送不过去留图在跑（传送前后截图）",
     r"NightmareNestTask:nightmare nest unreachable", r"nightmare nest: 传送不过去", "巢穴传送不过去"),
    ("刷到空改动在跑（上游不刷时补刷体力）",
     r"DailyTask:info_set current daily progress 180\b", r"上游这趟不刷体力", "日常读到已用 180/180"),
    ("体力读数改动在跑（读字原文进日志）",
     r"(Tacet|Forgery|Simulation)Task:info_set current_stamina", r"体力读字原文", "读了体力"),
    # Upstream's own first line of claim_battle_pass, which our copy keeps; the
    # effect is our line after the page opened (its retry included).
    ("战令改动在跑（没打开时同一趟再开一次）",
     r"(?m)DailyTask:battle pass\s*$", r"战令：页面打开了，点了领取", "日常走到了领战令"),
)


# Which override each effect check vouches for. test_okww_overlay_copies refuses
# an @override that is neither here nor in BEHAVIOUR_TESTS - that is the gate
# against 「贴了补丁，实际没运行」 recurring: every binding must come with a way to see it ran.
PATCH_COVERAGE = {
    "FarmEchoTask.click_configured_boss_level": "周本改动在跑（进本前读剩余次数）",
    "FarmEchoTask.incr_drop": "周本领奖改动在跑（打完按 F 领奖）",
    "FarmEchoTask.handle_claim_button": "周本领奖改动在跑（打完按 F 领奖）",
    "NightmareNestTask.find_nest": "巢穴改动在跑（只刷指定点位）",
    "NightmareNestTask.run": "巢穴改动在跑（只刷指定点位）",
    "NightmareNestTask.run_capture_mode": "巢穴改动在跑（只刷指定点位）",
    "NightmareNestTask.get_nest_to_go": "巢穴改动在跑（只刷指定点位）",
    "NightmareNestTask.combat_nest": "巢穴进点位留图在跑（点进点位前截图）",
    "NightmareNestTask._travel_to_nest_or_skip": "巢穴传送不过去留图在跑（传送前后截图）",
    "DailyTask.claim_daily": "刷到空改动在跑（上游不刷时补刷体力）",
    "TacetTask.use_stamina": "无音区改动在跑（结算页留图）",
    "BaseWWTask.get_stamina": "体力读数改动在跑（读字原文进日志）",
    "DailyTask.claim_battle_pass": "战令改动在跑（没打开时同一趟再开一次）",
}
# Overrides whose path has no upstream line to check against in a run log (a death
# in the realm, three failed laps, a late teleport screen...). Each is pinned by a
# behaviour test instead: the file named here drives that method with a fake task.
# The gate checks the file exists and names the method.
BEHAVIOUR_TESTS = {
    "FarmEchoTask.combat_once": "test_okww.py",
    "FarmEchoTask.click_team_challenge": "test_okww.py",
    "FarmEchoTask.click_solo_challenge": "test_okww.py",
    "BaseWWTask.click_on_book_target": "test_okww.py",
    "FarmEchoTask.teleport_to_configured_boss": "test_okww.py",
    "FarmEchoTask.teleport_to_configured_boss_and_prepare": "test_okww.py",
    "FarmEchoTask.run": "test_okww.py",
    "TacetTask.farm_tacet": "test_okww.py",
    "ForgeryTask.farm_forgery": "test_okww.py",
    "SimulationTask.farm_simulation": "test_okww.py",
    "BaseWWTask.walk_to_treasure": "test_okww.py",
    "BaseWWTask.find_f_with_text": "test_okww.py",
    "BaseWWTask.pick_f": "test_okww.py",
    "BaseWWTask.tr": "test_okww.py",
    "DailyTask.run": "test_okww.py",
    "DailyTask.open_daily": "test_okww.py",
    "DailyTask.get_total_daily_points": "test_okww.py",
}


def patch_effect_checks(text: str, tacet_shot_today: bool | None = None) -> list[Check]:
    """Did each override actually run where its trigger appeared? Empty entries for paths not triggered."""
    text = normalize_okww_log(text)
    out: list[Check] = []
    for label, trig, effect, what in _PATCH_EFFECTS:
        if not re.search(trig, text):
            continue
        ok = bool(re.search(effect, text))
        fail_msg = f"{what}，但日志里没有我们那句做成了的话：改动没跑到或没做成"
        out.append(Check(label, ok, "" if ok else fail_msg))
    if tacet_shot_today is not None and re.search(r"TacetTask:info_set current_stamina", text):
        out.append(Check("无音区改动在跑（结算页留图）", tacet_shot_today,
                         "" if tacet_shot_today else "今天刷了无音区，screenshots 里却没有今天的 tacet_drops 图"))
    return out


_MAA_SANITY = re.compile(r"analyze_sanity_remain Current Sanity: (\d+) , Max Sanity: (\d+)")
_MAA_COST = re.compile(r'"sanity_cost":(\d+),"series":\d+,"times_finished":(\d+)')


def maa_annihilation_no_proxy(text: str) -> bool:
    """Whether this run's annihilation stopped at a locked auto-deploy (MAA's
    Annihilation@UnableToAgent template, asst.log 2026-10-26 09:02:39)."""
    return "Annihilation@UnableToAgent" in _one_run_only(text)


def maa_sanity_short(text: str) -> "dict | None":
    """{'have': 17, 'cost': 25} when the Fight chain never ran because sanity was below the cost; else None.
    """
    text = _one_run_only(text)
    have = [int(m.group(1)) for m in _MAA_SANITY.finditer(text)]
    costs = [(int(m.group(1)), int(m.group(2))) for m in _MAA_COST.finditer(text)]
    if have and costs and costs[-1][1] == 0 and have[-1] < costs[-1][0]:
        return {"have": have[-1], "cost": costs[-1][0]}
    return None


def nest_filter_checks(text: str, only_nest: str) -> list[Check]:
    """Did the run honour 「only these nests」? Empty when no filter is configured.

    Facts from lines the run itself writes: the overrides announce the filter they
    loaded (no announcement = the filter code never had a name to work with); each
    nest entered is clicked through its 「已击败残象 N/D」 box, so more different
    denominators than names asked for mean a nest outside the setting; and the
    overlay names each nest it enters (「nightmare nest: nest name: …」, 「?」 when
    unread). Both rules must pass. The names alone cannot go red while the filter
    works - the overlay only clicks a row next to a wanted name and logs that name -
    so the cap rule stays: it is what catches a click on the neighbouring row.
    """
    text = _task_lines(text)
    if not (only_nest or "").strip() or "NightmareNestTask" not in text:
        return []
    announced, denoms = bool(_NEST_FILTER_LINE.search(text)), list(dict.fromkeys(_NEST_CLICK.findall(text)))
    if announced:
        why = ""
    else:
        # Say what the log shows: nests entered, or entered and unreachable.
        entered = (f"点了 {len(denoms)} 个点位，都没传送过去，一个都没刷"
                   if denoms and len(_NEST_UNREACHABLE.findall(text)) >= len(denoms)
                   else f"进了 {len(denoms)} 个点位（计数上限 {'、'.join(denoms)}）" if denoms
                   else "一个点位都没进")
        why = f"日志里没有「nightmare nest: 只刷 […]」这一行，只刷{only_nest}的过滤没生效；这一趟{entered}"
    out = [Check("残象聚落只刷指定点位（过滤生效）", announced, why)]
    if len(denoms) <= 1 and not _NEST_ENGAGED.search(text):
        return out      # nothing was fought, so 「没进别的点位」 says nothing worth a green line
    events = sorted([(m.start(), "click", m.group(1)) for m in _NEST_CLICK.finditer(text)]
                    + [(m.start(), "name", m.group(1).strip()) for m in _NEST_NAME.finditer(text)])
    clicks: list[list[str]] = []
    pending = ""
    for i, (_pos, kind, val) in enumerate(events):
        if kind == "click":
            clicks.append([val, pending])
            pending = ""
        else:
            name = "" if val in ("", "?") else val
            if not pending and clicks and not clicks[-1][1] and (i + 1 >= len(events) or events[i + 1][1] != "click"):
                clicks[-1][1] = name
            else:
                pending = name
    names = [n.strip() for n in re.split(r"[,，]", only_nest) if n.strip()]
    problems = [f"这一趟进了 {len(denoms)} 个不同的点位（计数上限 {'、'.join(denoms)}）"] if len(denoms) > max(1, len(names)) else []
    if outside := list(dict.fromkeys(n for _d, n in clicks if n and not any(w in n for w in names))):
        problems.append(f"进了设置以外的点位：{'、'.join(outside)}")
    # One wanted name read beside two different caps: one of those clicks was on
    # another row (nests sharing a cap cannot be told apart by the cap alone).
    for w in names:
        if len(caps := list(dict.fromkeys(d for d, n in clicks if n and w in n))) > 1:
            problems.append(f"「{w}」这个名字点进了 {len(caps)} 个计数上限不同的点位（{'、'.join(caps)}），有一次点到了别的行")
    out.append(Check("残象聚落没进别的点位", not problems,
                     "" if not problems else "；".join(problems) + f"，设置是只刷{only_nest}"))
    return out


def daily_reward_checks(text: str) -> list[Check]:
    """The daily activity chests and points, from the overlay's lines (none: nothing said)."""
    out: list[Check] = []
    if failed := _DAILY_REWARD_FAILED.findall(text):
        out.append(Check("每日活跃奖励领到了", False, failed[-1].strip()))
    elif unchecked := _DAILY_REWARD_UNCHECKED.findall(text):
        out.append(Check("每日活跃奖励领到了", False, "领完没有核对：" + unchecked[-1].strip()))
    elif _DAILY_REWARD_OK in text:
        out.append(Check("每日活跃奖励领到了", True, ""))
    if points := _DAILY_REWARD_POINTS.findall(text):
        n = int(points[-1])
        out.append(Check("每日活跃满 100", n >= _DAILY_POINTS_TARGET, "" if n >= _DAILY_POINTS_TARGET else f"今天活跃 {n} 分，没满 100",
                         key=DAILY_ACTIVITY_KEY, data={"points": n}))
    return out


def battle_pass_checks(text: str) -> list[Check]:
    """The battle-pass claim, from the overlay's lines or upstream's own (none: step not reached).

    Not owed (SKIPPED) when the overlay's last miss shows the game's between-seasons notice.
    Red when the page did not open after the overlay's second try, or when upstream's
    「can not battle pass」 is there (a run without the overlay, or our fallback to
    upstream's body). The overlay logs that sentence too on its final miss, so it is
    read only after the overlay's own lines."""
    text = normalize_okww_log(text)
    if _BATTLE_PASS_FAILED in text:
        if _BATTLE_PASS_CLOSED in [ln for ln in text.splitlines() if _BATTLE_PASS_FAILED in ln][-1]:
            return [Check(texts.OKWW_BATTLE_PASS_CLOSED, True, kind=SKIPPED)]
        return [Check(texts.OKWW_BATTLE_PASS_LABEL, False, texts.OKWW_BATTLE_PASS_FAILED)]
    if any(m in text for m in _BATTLE_PASS_UPSTREAM_FAILED):
        return [Check(texts.OKWW_BATTLE_PASS_LABEL, False, texts.OKWW_BATTLE_PASS_UNCLAIMED)]
    if _BATTLE_PASS_OK in text:
        return [Check(texts.OKWW_BATTLE_PASS_LABEL, True, texts.OKWW_BATTLE_PASS_RETRIED if _BATTLE_PASS_RETRY in text else "")]
    if _BATTLE_PASS_UNCHECKED in text:
        return [Check(texts.OKWW_BATTLE_PASS_LABEL, False, texts.OKWW_BATTLE_PASS_UNCHECKED)]
    return []


# nest_state() keys -> the verdict's (label, ok, detail). collector_okww._nest_step
# maps the same keys to the daily report's step text.
_NEST_VERDICT = {
    # Not farming the other nests is right when the filter is gone, but the nest he
    # asked for was not farmed either: that is a failure and goes to the group now.
    # The boot drift line alone can arrive only at the next relay boot (a refused
    # find_nest), i.e. after the run.
    "filter_missing": ("残象聚落", False, "只刷指定点位的补丁没贴上，这一轮没刷巢穴（没去乱刷别的点位）"),
    "not_found": ("残象聚落", False, "配置里的点位名在游戏列表里没找到，请核对配置里的名字和游戏里的写法"),
    "count_unread": ("残象聚落", False, "列表里指定点位的计数没读到，停下没刷（截图 nest_count_unread）"),
    "full": ("残象聚落（已满，跳过）", True, "指定点位都打满了"),
    "fought": ("残象聚落", True, "有进本/战斗记录"),
    "partly": ("残象聚落", False, "有一处点位传送两次都不过去，那一处没打"),
    "unreachable": ("残象聚落", False, "点了点位，但传送不过去，一次没打"),
    "failed": ("残象聚落", False, "任务中途出错退出，一次没打"),
    "quit": ("残象聚落", False, "任务起来了，但既没打、也没说点位已满——开了界面就原地退出了"),
    "not_run": ("残象聚落", False, "这一轮根本没跑到这个任务"),
}


def nest_state(text: str) -> str:
    """What the nightmare-nest task did in one OK-WW run log, as one key of _NEST_VERDICT.

    The one classifier behind both the run's verdict (okww_checks) and the daily
    report's step (collector_okww._nest_step), so the two cannot disagree. Reads only
    the task executor's lines (_task_lines), whatever text it is given.
    """
    text = _task_lines(text)
    engaged = bool(_NEST_ENGAGED.search(text))
    rules = (
        (_NEST_FILTER_MISSING in text, "filter_missing"),
        (_NEST_NOT_FOUND in text, "not_found"),
        (_NEST_COUNT_UNREAD in text and not engaged, "count_unread"),
        (bool(_NEST_GAVE_UP.search(text)), "partly" if engaged else "unreachable"),
        (engaged, "fought"),
        (_NEST_ALL_FULL in text, "full"),
        (bool(_NEST_UNREACHABLE.search(text)), "unreachable"),
        ("NightmareNestTask Failed" in text, "failed"),
        ("NightmareNestTask" in text, "quit"),
    )
    return next((state for cond, state in rules if cond), "not_run")


def stamina_failure(text: str) -> str:
    """Why stamina farming failed in one OK-WW run log, or "" when no known failure.

    Read by okww_checks (the 刷体力 item) and collector_okww._okww_progress (why it
    stopped), so the two say the same. Three failures:
      - the 「不刷体力」 flag file was there and nothing was farmed (_STAMINA_FLAGGED);
      - upstream gave up after three revives (_STAMINA_DIED);
      - the stamina task stopped right after a reading our override could not make
        (-1), with no stamina fight at all: its 「used all stamina」 / 「not enough
        stamina」 was judged on nothing. A -1 followed by a real reading (TacetTask's
        click and second read, TacetTask.py:63-64) is a real reading.
    """
    text = _task_lines(text)
    if _STAMINA_FLAGGED.search(text):
        return STAMINA_FLAG_SAY
    if m := _BOSS_FAILED.search(text):
        return "刷培养目标的突破材料没刷完：" + without_screen_dump(m.group(1))[:160]
    if m := _STAMINA_DIED.search(text):
        return f"刷体力时角色死了 {m.group(1)} 次，OK-WW 停止刷体力，体力没刷完"
    if _STAMINA_SPENT.search(text):
        return ""
    reads = list(_STAMINA_READ.finditer(text))
    for stop in _STAMINA_SHORT.finditer(text):
        if (last := [r for r in reads if r.start() < stop.start()]) and last[-1].group(1):
            return STAMINA_UNREAD_SAY
    return ""


def okww_checks(text: str, *, expect_nest: bool, expect_daily: bool = True,
                expect_stamina: bool = True, only_nest: str = "") -> list[Check]:
    """Verify one OK-WW run. `text` is the full log of that run.

    `expect_nest` comes from DailyTask.json by upstream's own rule
    (gamelogs._okww_nest_expected: 「Auto Farm all Nightmare Nest」 ticked, or the
    daily-echo option on with a farm target other than Tacet Suppression); the
    nest filter only narrows a run that happens.
    `only_nest` is the configured 「Only Farm These Nests」 value; when set, the run
    must show the filter was active and must not have walked into other nests.
    """
    done = okww_daily_done(text)
    text = _task_lines(text)
    out: list[Check] = nest_filter_checks(text, only_nest)
    m = _DAILY_POINTS.search(text)
    if m and int(m.group(1)) >= _DAILY_POINTS_TARGET:
        out.append(Check("今日日常此前已完成，本轮仅领奖", done, "" if done else "但连领奖收尾都没跑完"))
        expect_daily, expect_nest = False, expect_nest and "NightmareNestTask" in text
    if expect_daily:
        out.append(Check("每日任务跑完", done, "" if done else f"日志里没有「{_DAILY_DONE}」"))
    out.extend(daily_reward_checks(text) + battle_pass_checks(text))
    if expect_nest:
        label, ok, why = _NEST_VERDICT[nest_state(text)]
        if names := list(dict.fromkeys(_NEST_GAVE_UP.findall(text))):
            why += f"（{'、'.join(names)}）"
        out.append(Check(label, ok, why))
    # The weekly boss passes only on a confirmed reward claim.
    if "Teleport to Boss Weekly Challenge" in text:
        c, stopped, short = weekly_claims(text), _WEEKLY_FAILED.search(text), bool(WEEKLY_SHORT.search(text))
        capped = "收取物资次数已达到上限" in text or bool(re.search(r"本周剩余可收取次数[：:]\s*0\s*/", text))
        incomplete = weekly_incomplete_reason(text, c)
        # 「info_set Teleport to Boss Weekly Challenge 0」 is logged before the book
        # is opened (the 0 is the boss's index). Getting in is 「teleport_to_boss
        # prepared as …」 (FarmEchoTask.py:240); fighting is _WEEKLY_FOUGHT.
        if (c["verified"] > 0 or capped or "本周周本次数已领满" in text) and not (stopped or short or incomplete):
            out.append(Check("周本领到了奖励", True, ""))
        elif short:
            label = (f"周本（这一趟领到了 {c['verified']} 次，之后结晶波片不足，剩下的奖励没领）"
                     if c["verified"] else "周本（结晶波片不足，奖励没领）")
            unv = weekly_unverified(c)
            out.append(Check(label, False, f"{WEEKLY_SHORT_SAY}；另有{unv}" if unv else WEEKLY_SHORT_SAY))
        elif stopped:
            out.append(Check("周本领到了奖励", False, without_screen_dump(stopped.group(1))
                             + (f"（这一趟领到了 {c['verified']} 次）" if c["verified"] else "")))
        elif incomplete or c["attempted"]:
            out.append(Check("周本领到了奖励", False, incomplete or weekly_unverified(c)))
        elif "teleport_to_boss prepared as" not in text:
            why = "选了等级后没等到「开启挑战」" if re.search(r"找不到开启挑战|都没进开启挑战", text) else "传送去 Boss 没成"
            out.append(Check("周本", False, f"没进本，一次没打：{why}"))
        elif not _WEEKLY_FOUGHT.search(text):
            out.append(Check("周本", False, "进了本，但日志里没有开打的记录：一次没打"))
        else:
            out.append(Check("周本领到了奖励", False, "周本打了，但没有领奖那一步：奖励没拿到"))
    if expect_stamina:
        if why := stamina_failure(text):
            out.append(Check("刷体力", False, why))
        elif _STAMINA_SPENT.search(text):
            out.append(Check("刷体力", True, ""))
        elif m := _BOSS_FULL.search(text):
            out.append(Check("刷体力", True, f"{m.group(1)}的{m.group(2)}已经够了（{m.group(3)}），体力先留着不刷（无音区关着，等定下一个刷什么）"))
        elif "无音区刷取已关闭（" in text:
            out.append(Check("刷体力", True, "无音区刷取已关闭，保留波片"))
        elif _STAMINA_SHORT.search(text) or _BOSS_SHORT.search(text):
            out.append(Check("刷体力", True, "体力不足，本来就没得刷"))
        else:
            out.append(Check("刷体力", False, _no_farm_reason(text)))
    weekly_red = any(c.label.startswith("周本") and not c.ok for c in out)
    extra: list[Check] = []
    for label, rx in (("这一趟按失败结束", _WEEKLY_FAILED), ("附加任务出错", _ADDITIONAL_FAILED)):
        for m in rx.finditer(text):
            why = without_screen_dump(_TRACEBACK_TAIL.sub("", m.group(1)))
            if ((why and any(why in c.detail for c in out + extra if not c.ok))
                    or (why.startswith("周本") and weekly_red)
                    or (not why and any(c.label == label for c in extra))):
                continue
            extra.append(Check(label, False, why or "日志里只有这一句，没写原因"))
    return out + extra


def _no_farm_reason(text: str) -> str:
    """Why no stamina was farmed when the log shows neither a fight nor 「not enough」."""
    t = _task_lines(text)
    if m := _LEFTOVER_FARM.search(t):
        if e := _LEFTOVER_FAILED.search(t):
            # Only the overlay's line from the farm's own except (between its error and the claim):
            # a kick at the claim's F2 after a farm that failed by itself is not the farm's reason.
            claim = t.find("info_set current task claim daily", e.end())
            if KICKED_LINE in t[e.end():claim if claim >= 0 else len(t)]:
                return f"{m.group(1)}，中继按「刷到空」补刷时{KICKED_SAY}"
            return f"{m.group(1)}，中继按「刷到空」补刷时出错：{without_screen_dump(e.group(1))}"
        return f"{m.group(1)}，中继按「刷到空」补刷了，但既没进本，也没说体力不足"
    if (progress := [int(x) for x in _DAILY_PROGRESS.findall(t)]) and max(progress) >= 180:
        return f"上游读到每日波片任务已到 {max(progress)}/180，按它自己的规矩不刷体力；中继「刷到空」的补刷没有跑到（日志里没有它那句）"
    return "既没进本，也没说体力不足"


_MAAEND_DONE = "自动执行任务完成"
_MAAEND_STUCK = re.compile(r"SceneAnyEnterWorld|PipelineTask bad next")
_MAAEND_DROPPED = re.compile(r'选项 "([^"]+)" (?:已不存在，已丢弃保存值'
                             r'|的类型已从 "[^"]*" 变更为 "[^"]*"，已重置为默认值)')
_DROPPED_OWNER = (
    ("AutoStockBuy", "自动囤货", "购买", "买"),
    ("AutoCollect", "自动采集", "路线", "走"),
)


def _dropped_checks(dropped: list[str]) -> list[Check]:
    """One failed SETTINGS Check per task whose saved options MaaEnd threw away."""
    groups: dict[tuple[str, str, str], list[str]] = {}
    for key in dropped:
        groups.setdefault(next(((t, w, v) for p, t, w, v in _DROPPED_OWNER if key.startswith(p)), ("其他", "", "跑")), []).append(key)
    return [Check(f"{task}的设置", False,
                  f"{len(keys)} 个{what}选项被 MaaEnd 新版本重置成默认值，今天没按你的设置{verb}（{'、'.join(keys[:5])}{'…' if len(keys) > 5 else ''}）",
                  kind=SETTINGS)
            for (task, what, verb), keys in groups.items()]


_MAAEND_WORK = (
    ("自动采集", re.compile(r"(?:路线|线路)\d+[：:]|(?m:^(?:\[[^\]]+\]\s*)?采集(?!失败\s*$)[^\s：:]+\s*$)|库存已达目标，本次跳过"), "走了路线"),
    ("基质刷取", re.compile(r"已完成一次基质刷取|理智不足|体力不足[，,]\s*任务结束"), "刷了"),
    ("协议空间", re.compile(r"进入协议空间成功|理智不足|体力不足[，,]\s*任务结束"), "进了"),
)
_MAAEND_SKIPPED = re.compile(r"根据执行周期跳过")
_MAAEND_ESSENCE_MET = re.compile(r"勾选武器的基质均已满足")
_MAAEND_TS = re.compile(r"^\[(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)")
_MAAEND_SCHEDULED = re.compile(r"开始执行任务, 数量: (\d+)")


def maaend_no_self_exit(text: str, own_log: bool = False) -> bool:
    """Every scheduled task finished, none failed, and MaaEnd never wrote its wrap-up line."""
    if not own_log or _MAAEND_DONE in text or re.search(r"任务失败[:：]", text):
        return False
    if not (counts := [int(n) for n in _MAAEND_SCHEDULED.findall(text)]):
        return False
    stop = collector_maaend._END_STOP_MARK
    started = [n for m in re.findall(r"任务开始[:：]\s*(\S.+?)\s*$", text, re.M) if (n := collector_maaend._strip_emoji(m)) != stop]
    finished = [n for m in re.findall(r"任务完成[:：]\s*(\S.+?)\s*$", text, re.M) if (n := collector_maaend._strip_emoji(m)) != stop]
    return bool(started) and not (Counter(started) - Counter(finished)) and len(finished) >= counts[-1]


def _maaend_cut_short(text: str) -> list[Check]:
    """Failed checks for a round MaaEnd cut short although AUTO-MAS booked it ok: a task with
    more 「任务开始」 than 「任务完成/失败」, and MaaEnd's own stop (「任务开始: 停止任务」) before
    the round's closing task with fewer tasks finished than it was given.

    The stop alone is not enough: MXU prints it also when AUTO-MAS stops a MaaEnd that
    finished everything (collector_maaend._maaend_round_closed). Without the scheduled count
    a stop before the closing task counts."""
    stop = collector_maaend._END_STOP_MARK
    starts = [collector_maaend._strip_emoji(n) for n in re.findall(r"任务开始[:：]\s*(\S.+?)\s*$", text, re.M)]
    ends = [collector_maaend._strip_emoji(n) for n in re.findall(r"任务(?:完成|失败)[:：]\s*(\S.+?)\s*$", text, re.M)]
    sc, ec = Counter(starts), Counter(ends)
    out = [Check(f"{name} 跑完", False, f"{name} 开始了 {sc[name]} 次，只结束了 {ec[name]} 次")
           for name in (Counter(n for n in starts if n != stop) - ec)]
    if stop in starts and not collector_maaend._maaend_round_closed(text):
        counts = [int(n) for n in _MAAEND_SCHEDULED.findall(text)]
        finished = sum(1 for n in ends if n != stop)
        if not counts or finished < counts[-1]:
            out.append(Check("MaaEnd 没被中途停掉", False, "日志里有「停止任务」，停在收尾之前"
                             + (f"，排了 {counts[-1]} 个任务只结束了 {finished} 个" if counts else "")))
    return out


def maaend_checks(text: str, on_error_names: list[str], own_log: bool = False,
                  maaend_dir=None) -> list[Check]:
    """Verify one MaaEnd run.

    `on_error_names` are the screenshot filenames newly added during that run.
    `own_log`: MaaEnd's own app log is part of `text` (see maaend_no_self_exit).
    """
    done = _MAAEND_DONE in text
    all_done_no_exit = maaend_no_self_exit(text, own_log)
    out: list[Check] = [Check("任务全部完成（跑完没自己退出）", True) if all_done_no_exit
                        else Check("MaaEnd 跑完", done, "" if done else "日志里没有「自动执行任务完成」")]
    done = done or all_done_no_exit
    out += _maaend_cut_short(text) + (_dropped_checks(sorted(set(_MAAEND_DROPPED.findall(text)))) or [Check("新版本认得全部旧设置", True)])
    lines, start = text.splitlines(), None
    for i, line in enumerate(lines):
        if m := re.search(r"任务开始[:：]\s*(\S.+?)\s*$", line):
            start = (i, m.group(1).strip())
        elif start is not None and (m := re.search(r"任务(?:完成|失败)[:：]\s*(\S.+?)\s*$", line)) and m.group(1).strip() == start[1]:
            name, seg, secs = start[1], "\n".join(lines[start[0]:i + 1]), 0
            if (t0 := _MAAEND_TS.match(lines[start[0]])) and (t1 := _MAAEND_TS.match(line)):
                try:
                    secs = int((datetime.strptime(t1.group(1), "%Y-%m-%d %H:%M:%S")
                                - datetime.strptime(t0.group(1), "%Y-%m-%d %H:%M:%S")).total_seconds())
                except ValueError:
                    log.info("解析终末地任务耗时时间失败，耗时暂记为 0", exc_info=True)
            for key, evidence, what in _MAAEND_WORK:
                if key not in name:
                    continue
                out.append(Check(f"{key} 真的{what}", True, key=key) if evidence.search(seg)
                           else Check(key, True, kind=SATISFIED) if key == "基质刷取" and _MAAEND_ESSENCE_MET.search(seg)
                           else Check(key, True, kind=SKIPPED) if _MAAEND_SKIPPED.search(seg)
                           else Check(f"{key} 真的{what}", False, f"{key} {secs} 秒就报「任务完成」，日志里没有{what}的痕迹", key=key))
            start = None
    # A route that hit 「战斗中无法使用」 gathered nothing (collector_maaend.blocked_routes): booked
    # as RETRY for collect_retry before power-off, not a failed Check; the retry decides the group alarm.
    blocked = collector_maaend.blocked_routes(text, on_error_names, maaend_dir=maaend_dir)
    out += [Check(texts.collect_blocked_check(label), True, "出错截图：" + "、".join(pics[:3]), kind=RETRY)
            for label, pics in blocked.items()]
    # Only a finished run drops those pictures from the count below (they would read
    # "recovered by retry"); an unfinished run keeps every name in its failed stuck-UI line.
    used = {n for pics in blocked.values() for n in pics}
    rest = [n for n in on_error_names if n not in used]
    if stuck := [n for n in rest if _MAAEND_STUCK.search(n)]:
        out.append(Check("界面没卡住", False, f"万能跳转失败 {len(stuck)} 次，存了截图：" + "、".join(stuck[:3])))
    elif on_error_names and not done:
        out.append(Check("界面没卡住", False, f"有 {len(on_error_names)} 张出错截图：" + "、".join(on_error_names[:3])))
    elif rest:
        out.append(Check(f"出错截图 {len(rest)} 张（已重试恢复）", True))
    else:
        out.append(Check("界面没卡住", True))
    return out


# ── MAA ────────────────────────────────────────────────────────────
# MAA prints a pair for every task chain:
#   TaskChainStart  {"taskchain":"Infrast", ...}
#   TaskChainCompleted {"taskchain":"Infrast", ...}
# A chain started and never completed, or ended by Error / Stopped, is a failure.
# Error strings in the log are not counted: harmless ones (`skill has no
# recognition result`, `Unknown task`) appear in normal runs.
_MAA_CHAIN = re.compile(r'TaskChain(Start|Completed|Error|Stopped)\b.*?"taskchain":"(\w+)"')
_MAA_STARTUP = re.compile(r'TaskChainStart\b.*?"taskchain":"StartUp"')
_MAA_PROCESS = re.compile(r"^\[[^\]]*\]\[\w+\]\[Px(\d+)\]", re.M)


def _one_run_only(text: str) -> str:
    """Keep only this run: from the first line another MAA process wrote, and from
    the second StartUp, the rest belongs to the next run and is cut off.
    """
    procs = list(_MAA_PROCESS.finditer(text))
    if procs and (other := next((m for m in procs if m.group(1) != procs[0].group(1)), None)):
        text = text[:other.start()].rstrip("\n")
    hits = list(_MAA_STARTUP.finditer(text))
    if len(hits) >= 2 and (cut := text.rfind("\n", 0, hits[1].start())) > 0:
        return text[:cut]
    return text


def _closedown_after_all_done(text: str) -> bool:
    """The last CloseDown start comes after an AllTasksCompleted receipt (MAA's post-action)."""
    start = text.rfind('TaskChainStart {"taskchain":"CloseDown"')
    return start > 0 and "AllTasksCompleted" in text[:start]


# 理智作战这一趟的结论（fight_state）。handle 把它写进账本 raw["fight_state"]，maa_checks、makeup 只读它，
# 中文只在推送那一刻按它渲染。
FOUGHT, SANITY_SHORT, NO_OPEN_STAGE, REJECTED, NOT_FOUGHT = "fought", "sanity_short", "no_open_stage", "rejected", "not_fought"
# 一仗没打、关卡走得到时再跑一遍不会多花理智的两种（makeup 补跑候选）
ZERO_FIGHT = frozenset({NO_OPEN_STAGE, NOT_FOUGHT})


def fight_state(text: str, raw: dict | None, expect_fight: bool | None) -> str:
    """这一趟理智作战的结论；'' 是这一趟不归理智作战管（开关关着、剿灭，或设置读不到、日志里也没打理智作战）。

    只认日志结构和采集出的字段，不认提示措辞：打过的证据（collector_maa.work_evidence）、
    理智不够一次（maa_sanity_short）、挑关挑出 null（collector_maa 写的 fight_unopen）、
    MAA 不接受配置（maa_config_rejected）；都不是就是一仗没打。
    """
    raw = raw or {}
    if raw.get("annihilation") or expect_fight is False:
        return ""
    text = _one_run_only(text)
    unopen = raw.get("fight_unopen") is not None
    if expect_fight is None and not unopen and not (
            "fight_count" in raw and any(k == "Start" and c == "Fight" for k, c in _MAA_CHAIN.findall(text))):
        return ""
    if collector_maa.work_evidence(raw):
        return FOUGHT
    if raw.get("maa_sanity_short") or maa_sanity_short(text):
        return SANITY_SHORT
    if unopen:
        return NO_OPEN_STAGE
    return REJECTED if raw.get("maa_config_rejected") else NOT_FOUGHT


def maa_checks(text: str, *, raw: dict | None = None, expect_fight: bool | None = None,
               stage: str = "") -> list[Check]:
    """Verify one MAA run. `text` is the asst.log within that run's time window."""
    text = _one_run_only(text)
    started, ended, bad = Counter(), Counter(), []
    for kind, chain in _MAA_CHAIN.findall(text):
        if kind == "Start":
            started[chain] += 1
        elif not (kind == "Stopped" and ended[chain] >= started[chain] > 0):
            # A Stopped receipt for a chain that already completed is not an
            # abort (MAA can log TaskChainStopped CloseDown after
            # TaskChainCompleted CloseDown).
            ended[chain] += 1
            if kind in ("Error", "Stopped"):
                bad.append(f"{chain}({'报错' if kind == 'Error' else '被中止'})")
    if not started:
        # No task chain event at all: the window or the log is wrong; not a pass.
        return [Check("MAA 的日志里有这一轮的记录", False, "MAA 自己的日志里没有这一轮开始的记录，核对不了")]
    dangling = started - ended
    if dangling.get("CloseDown") and _closedown_after_all_done(text):
        del dangling["CloseDown"]
    out = [
        Check("每一项都做到了结尾", not dangling, "" if not dangling else "开了没收尾：" + "、".join(sorted(dangling)),
              data={"items": sorted(dangling)} if dangling else {}),
        Check("没有哪一项报错或被中止", not bad, "" if not bad else "、".join(sorted(set(bad)))),
    ]
    fs = fight_state(text, raw, expect_fight) if raw is not None else ""
    if fs == FOUGHT:
        out.append(Check("理智作战实际刷了关", True, "", key=FIGHT_KEY, data={"state": fs}))
    elif fs in (NO_OPEN_STAGE, REJECTED, NOT_FOUGHT):
        stage_note = f"（当前设的关卡是 {stage}）" if stage else ""
        detail = (f"理智作战未刷任何关卡（关卡计划内没有当日开放的关卡：{raw['fight_unopen'] or stage or '当前关'}）"
                  if fs == NO_OPEN_STAGE
                  else f"理智作战未刷任何关卡（{raw['maa_config_rejected']}）" if fs == REJECTED
                  else f"理智作战开关开着{stage_note}，但这一轮没有执行理智作战任务、消耗 0 理智" if "Fight" not in started
                  else f"理智作战开关开着{stage_note}，但消耗 0 理智、未进任何关卡（活动关已过期或没能进入关卡）")
        out.append(Check("理智作战实际刷了关", False, detail, key=FIGHT_KEY, data={"state": fs}))
    return out


def summarize(checks: list[Check], who: str) -> str | None:
    """Return a plain-language paragraph if anything failed; None if all succeeded."""
    if not (bad := [c for c in checks if not c.ok]):
        return None
    undone, reset = [c for c in bad if c.kind != SETTINGS], [c for c in bad if c.kind == SETTINGS]
    lines: list[str] = []
    if undone:
        lines += [f"{who} 这一轮有 {len(undone)} 项没干成，但它自己没报错："] + [f"· {c.label}：{c.detail}" if c.detail else f"· {c.label}" for c in undone]
    if reset:
        lines += [f"{who} {texts.OUTCOME_SETTINGS_HEAD}" if not undone else f"另外{texts.OUTCOME_SETTINGS_HEAD}"] + [f"· {c.label}：{c.detail}" if c.detail else f"· {c.label}" for c in reset]
    for kind, prefix in ((SKIPPED, "按周期今天不跑："), (SATISFIED, texts.OUTCOME_ESSENCE_MET_HEAD)):
        if items := [c.label for c in checks if c.ok and c.kind == kind]:
            lines.append(prefix + "、".join(items))
    lines += [c.label for c in checks if c.ok and c.kind == RETRY]
    if ok := [c.label for c in checks if c.ok and c.kind not in (SKIPPED, SATISFIED, RETRY)]:
        lines.append("干成的：" + "、".join(ok))
    return "\n".join(lines)


# 账本 incomplete 存的「没干完」：{"who", "checks"}，下游按 key / kind / data 判，中文只在推送和日报那一刻由
# summarize 渲染。12-08 前的旧账本、以及结果核对本身出错时，存的是一段中文：照原样显示，不拆项。
def verdict(checks: list[Check], who: str) -> "dict | None":
    return {"who": who, "checks": [asdict(c) for c in checks]} if any(not c.ok for c in checks) else None


def _bad(v) -> list[Check]:
    return [c for c in (Check(**d) for d in v["checks"]) if not c.ok] if isinstance(v, dict) else []


def text(v) -> str:
    return (summarize([Check(**d) for d in v["checks"]], v["who"]) or "") if isinstance(v, dict) else str(v or "")


def undone_items(v) -> list[str]:
    """没干成的事（「基建换班」「自动采集」，开了没收尾的按任务链逐个列）；只剩设置被重置时列设置项。"""
    bad = _bad(v)
    return [x for c in ([c for c in bad if c.kind != SETTINGS] or bad) for x in (c.data.get("items") or [c.key or c.label])]


def settings_only(v) -> bool:
    return bool(bad := _bad(v)) and all(c.kind == SETTINGS for c in bad)


def without(v, key: str):
    """去掉 key 那一项没干成之后还剩的；什么都不剩时 None。旧账本的中文段落拆不了，原样返回。"""
    if not isinstance(v, dict):
        return v
    checks = [d for d in v["checks"] if d["ok"] or d.get("key") != key]
    return {**v, "checks": checks} if any(not d["ok"] for d in checks) else None


# The module logger, so tests can capture it as <module>.log (scripts/mac/lib/loggernames.py).
_log_collector_okww = logging.getLogger("ark.collector")


# Stamina reading, logged by `info_set` before each run.
_OKWW_STAMINA = re.compile(r"info_set current_stamina (\d+)")
# The reserve (green) stamina reading.
_OKWW_BACKUP = re.compile(r"info_set back_up_stamina (\d+)")
# OK-WW's own remainder line when it stops; two wordings follow the number
# (「not enough to continue」, 「must_use completed, no need to use back_up」), so
# only the first half is matched.
_OKWW_STAMINA_END = re.compile(r"current stamina:\s*(\d+)")
# One of these is logged per domain entry, so counting them counts the runs.
_OKWW_ENTRY = re.compile(r"使用单倍体力|当前体力大于等于双倍|使用双倍")
_OKWW_NEST_FULL = re.compile(r"指定点位都已打满")

_OKWW_FORGERY_INDEX = re.compile(r"info_set Teleport to Forgery Challenge (\d+)")
# The Simulation Challenge target (one of three in OK-WW's SimulationTask);
# translations from OK-WW's ok.po.
_OKWW_SIM_TARGET = re.compile(r"info_set Target Simulation Challenge (.+?)\s*$", re.M)
_SIM_ZH = {"Shell Credit": "贝币", "Resonator EXP": "共鸣者经验", "Weapon EXP": "武器经验"}
# Shell Credits per single run at full difficulty (game8 / fandom data, 2026-09);
# a double run gives two lots.
_SIM_REWARD_PER_RUN = {"贝币": 84000}
_OKWW_DOUBLE = re.compile(r"当前体力大于等于双倍|使用双倍")
_OKWW_SINGLE = re.compile(r"使用单倍体力")
_OKWW_TACET_INDEX = re.compile(r"info_set Teleport to Tacet Suppression (\d+)")
# OK-WW v4.0.3 (#1978): zh_CN 16:9 uses TacetTask._enter_guide_target(number), which logs
# 1-based `info_set Teleport to Tacet Suppression <number>` plus `无音区已核对名称和套装图标 <NN>  <name>`,
# while legacy / non-zh_CN `teleport_to_tacet(index)` still logs 0-based `index`.
_OKWW_TACET_GUIDE_VERIFIED = re.compile(r"无音区已核对名称和套装图标\s+(\d+)")
_OKWW_TACET_GUIDE_ATTEMPT = re.compile(r"(?:未找到指定无音区\s+(\d+)|无音区\s+(\d+)\s+未能确认编队)")


def okww_tacet_target(text: str, info: dict | None = None) -> int | None:
    """Resolve the canonical 1-based Tacet Suppression number actually targeted by OK-WW.

    Handles both OK-WW v4.0.3+ zh_CN 16:9 guide-target runs (1-based `info_set` +
    `无音区已核对名称和套装图标 <NN>`) and legacy / non-zh_CN `teleport_to_tacet` runs (0-based `info_set`).
    """
    if verified := _OKWW_TACET_GUIDE_VERIFIED.findall(text):
        return int(verified[-1])
    info = okww_info(text) if info is None else info
    got = (info.get("fields") or {}).get("Teleport to Tacet Suppression")
    hits = _OKWW_TACET_INDEX.findall(text)
    raw = int(got) if got is not None else (int(hits[-1]) if hits else None)
    if raw is None:
        return None
    if _OKWW_TACET_GUIDE_ATTEMPT.search(text):
        return raw if raw >= 1 else None
    return raw + 1


_LOG_DAY = re.compile(r"\d{4}-\d{2}-\d{2}(?= \d\d:\d\d)")
# The overlay's boss-material lines (okww_files/parts/boss_material.py.txt BOSS_LINE): a claim, and the count read
# on the 培养目标 page before each lap (「强敌领奖：莉莉的共鸣者突破材料 1/46」).
_OKWW_BOSS_CLAIM = "强敌领奖：领了一次"
_OKWW_BOSS_COUNT = re.compile(r"强敌领奖：(\S+?)的(\S+?) (\d+)/(\d+)")


def _okww_farm(text: str, info: dict | None = None) -> "tuple[str, str]":
    """(the domain farmed, the yield category). OK-WW never reads the reward
    screen, so the yield can only be stated as a category.
    """
    info = okww_info(text) if info is None else info
    if "SimulationTask:" in text:
        tgt = _SIM_ZH.get(raw, raw) if (hits := _OKWW_SIM_TARGET.findall(text)) and (raw := hits[-1].strip()) else ""
        return (f"模拟领域·{tgt}" if tgt else "模拟领域", tgt or "模拟领域奖励")
    if "ForgeryTask:" in text:
        hits = _OKWW_FORGERY_INDEX.findall(text)
        return (_forgery_label(text), wuwa_forgery.reward(int(hits[-1]) + 1 if hits else 0))
    if _OKWW_BOSS_CLAIM in text:
        hits = _OKWW_BOSS_COUNT.findall(text)
        who, row, owned, need = hits[-1] if hits else ("", "共鸣者突破材料", "", "")
        label = (f"强敌·{who}{row}" + (f"（最后读到 {owned}/{need}）" if owned else "")
                 + ("，余下的刷了无音区" if "info_set Teleport to Tacet Suppression" in text else ""))
        return (label, row)
    if "TacetTask:" in text:
        # Name and drop sets come from wuwa_tacet's table; okww_tacet_target normalizes
        # both v4.0.3+ 1-based guide-target logs and legacy 0-based teleport_to_tacet logs.
        idx = okww_tacet_target(text, info)
        if idx is None:
            if m := _BOSS_FULL.search(text):
                return (f"强敌·{m.group(1)}{m.group(2)}（已满，未刷）", "")
            if _BOSS_SHORT.search(text) or _BOSS_FAILED.search(text) or "无音区刷取已关闭（" in text or _STAMINA_FLAGGED.search(text):
                return ("", "")
            return ("无音区（日志里没有序号）", "声骸（无音区序号没读到，套装不明）")
        # The list moved in 3.7 (wuwa_tacet.NEW_LIST_FROM): read it as of the run's own day.
        day = (_LOG_DAY.search(text) or [None])[0]
        return (wuwa_tacet.label(idx, day), wuwa_tacet.reward(idx, day))
    return ("", "")


def _forgery_label(text: str) -> str:
    """Which instance follows 「凝素领域」. When it cannot be identified, only
    the index is stated.

    The index in the log counts from 0 (`Teleport to Forgery Challenge 0`);
    the lookup table counts from 1 (matching the game's F2 list). **The
    conversion happens only here**, and callers always get plain language.
    """
    hits = _OKWW_FORGERY_INDEX.findall(text)
    return wuwa_forgery.label(int(hits[-1]) + 1) if hits else "凝素领域"  # The step list reads 「做了 凝素领域 ×5」; do not stuff brackets in


_OKWW_GAME_ERR = "waiting for game to start error"
_OKWW_ACTIVITY = re.compile(r" INFO TaskExecutor \w+:")
_OKWW_TB_HEAD = re.compile(r" ERROR TaskExecutor (\w+):(.*?) Traceback \(most recent call last\):")
_OKWW_EXC_LINE = re.compile(r"^\s*([\w.]*(?:Exception|Error)\w*)\b(.*)$", re.M)


# 任务类名、异常类名与已知英文报错原文的白话中文对照表；
# 没登记过的新报错一律在 relay.log 记全原文，推群走纯白话中文模板（见 _okww_say）。
_OKWW_TASK_ZH = {
    "DailyTask": "日常清单", "FarmEchoTask": "周本", "TacetTask": "无音区",
    "NightmareNestTask": "残象聚落", "GardenTask": "周常乐园", "DomainTask": "模拟领域",
    "ForgeryTask": "凝素领域", "SimulationTask": "模拟领域",
    "FarmWorldBossTask": "世界 Boss", "CombatCheck": "战斗", "BaseCombatTask": "战斗",
    "TaskExecutor": "任务执行", "AutoCombatTask": "战斗",
    "RedeemCodeTask": "兑换码", "CultivationTask": "培养目标",
    "MultiAccountDailyTask": "多账号日常", "AutoLoginTask": "自动登录", "FastTravelTask": "传送",
}
_OKWW_EXC_ZH = {
    "WaitFailedException": "等一个画面没等到", "CannotFindException": "画面上找不到要点的东西",
    "NotInCombatException": "没有进入战斗", "CharDeadException": "角色倒下了",
    "TimeoutError": "超时", "TaskDisabledException": "任务被关掉了",
    "CultivationError": "培养目标步骤没走通",
}
_OKWW_MSG_ZH = (
    ("Teleport to boss failed", "传送去打 Boss 没成（图鉴传送、选关卡、进本其中一步没过），没进本，一次没打"),
    ("can't find gray_book_boss", "按 F2 打不开图鉴——先核对键位是不是游戏默认"),
    ("NightmareNestTask Failed", "没打成"),
    ("Logger.error() got an unexpected keyword", "旧版补丁自己的日志调用写错（已撤回）"),
    ("can not battle pass", texts.OKWW_BATTLE_PASS_UNCLAIMED),
    ("Battle Pass page not detected", texts.OKWW_BATTLE_PASS_UNCLAIMED),
    ("Game window is not connected", "连不上游戏窗口"),
    ("not in combat", "没有进入战斗"),
    ("wait condition failed while walking", "进场走位时等不到进入战斗（超时）"),
    ("can't find boss_proceed", "图鉴里找不到「前往」按钮"),
    ("Please start in game world and in team",
     "开跑时游戏不在大世界、或者没有出战队伍，OK-WW 不肯开工"),
    ("Redemption code dialog did not open", "点完兑换按钮没等到输入框弹出来"),
    ("Code redemption failed", "兑换码领取失败"),
    ("Cultivation target page did not open", "培养目标页没打开"),
    ("The map opened instead of the challenge", "点完前往打开了地图而不是挑战页"),
    ("Team page did not open", "没等到编队挑战页打开"),
    ("Claim dialog did not open", "走到领奖处没等到领取奖励弹窗"),
    ("Leaving the challenge timed out", "退出副本回大世界超时"),
    ("Could not verify the Rechallenge button", "没认出重新挑战按钮"),
    ("Rechallenge did not finish loading", "点完重新挑战后加载超时"),
)
_OKWW_WRAPPER = "Daily Task exception stopped"
_OKWW_WAIT_SEC = re.compile(r"wait_until timeout .*? (\d+(?:\.\d+)?) seconds")
_OKWW_ANY_ERR = re.compile(r" ERROR TaskExecutor (\w+):(.*)")
# 从 Traceback 的 src\task\<XxxTask>.py 调用栈反推实际执行的业务任务名：
# 跳过外层调度壳（DailyTask 等）与通用基类（DomainTask / BaseCombatTask 等），优先取具体业务任务（如 ForgeryTask）。
_OKWW_TB_FRAME = re.compile(r'File "[^"\n]*[\\/]src[\\/]task[\\/](\w+Task)\.py"')
_OKWW_TB_WRAPPERS = frozenset({"DailyTask", "MultiAccountDailyTask", "TaskExecutor"})
_OKWW_TB_BASES = frozenset({"BaseWWTask", "BaseCombatTask", "SkipBaseTask", "WWOneTimeTask", "DomainTask"})
_OKWW_UNTRANSLATED: set = set()


_OKWW_INFO = re.compile(r" INFO TaskExecutor (\w+):info_set (.+)$", re.M)
_OKWW_INFO_NUM = ("current_stamina", "back_up_stamina", "current daily progress",
                  "total daily points", "Teleport to Tacet Suppression",
                  "Teleport to Boss Weekly Challenge")
# Keys whose value contains spaces: the rest of the line is the value, so it
# must not be split on the last space
_OKWW_INFO_REST = ("Chars", "Revive", "Target Simulation Challenge")


def okww_info(text: str, until: int | None = None) -> dict:
    """The structured state OK-WW writes itself (`info_set key value`), taking
    the last occurrence of each key.

    `current task` is the step OK-WW is on, `错误` is the failure reason it
    logged, and `Teleport to Tacet Suppression` is the Tacet Suppression it
    teleported to (counting from 0).

    Returns {"fields": {key: value}, "tasks": [current task in order of
    appearance], "error": the reason, or empty}.
    """
    fields, tasks, error = {}, [], ""
    for m in _OKWW_INFO.finditer(text):
        if until is not None and m.start() >= until:
            break           # Only the state before this point
        body = m.group(2).strip()
        if body.startswith("current task"):
            if (what := body[len("current task"):].strip()) and not what.startswith(("wait main", "in main")):
                tasks.append(what)
            continue
        if body == "错误" or body.startswith("错误 "):
            error = body[len("错误"):].strip()
            continue
        key, _, value = body.rpartition(" ")
        for whole in _OKWW_INFO_REST:
            if body.startswith(whole + " "):
                key, value = whole, body[len(whole) + 1:]
                break
        if not key:
            continue
        if key in _OKWW_INFO_NUM:
            try:
                fields[key] = int(value)
            except ValueError:
                pass
        else:
            fields[key] = value
    return {"fields": fields, "tasks": tasks, "error": error}


def _okww_error(text: str) -> str:
    """The real reason for the failure, in plain language. Taken from the
    innermost task's section of the last traceback cluster.

    When OK-WW raises, it prints three tracebacks in a row (the task itself,
    DailyTask.run_task_by_class, and TaskExecutor's
    「Daily Task exception stopped」) for the same event; the innermost one
    carries the explanation.
    """
    text = normalize_okww_log(text)
    info = okww_info(text)
    if not (heads := list(_OKWW_TB_HEAD.finditer(text))):
        # No traceback, but upstream said 「错误 …」itself: write what it said
        if info["error"] and info["tasks"]:
            step = info["tasks"][-1].split()[0]
            task = _OKWW_TASK_BY_STEP.get(step, step)
            said = text.rfind("info_set 错误")
            if _kicked_before(text, said if said >= 0 else None):
                return f"{_OKWW_TASK_ZH.get(task) or '某个任务'}：{KICKED_SAY}"
            return _okww_say(task, info["error"], "")
        return ""
    cluster = _last_event(text, heads)
    head = ([m for m in cluster if m.group(1) not in ("DailyTask", "TaskExecutor")] or cluster)[0]
    task, msg = head.group(1), head.group(2).strip()
    idx = heads.index(head)
    tb_block = text[head.end():heads[idx + 1].start() if idx + 1 < len(heads) else len(text)]
    excs = _OKWW_EXC_LINE.findall(tb_block)
    exc = excs[-1][0].rsplit(".", 1)[-1] if excs else ""
    # 提取本段 Traceback 末行异常正文（如 Exception: <err> / RuntimeError: <err>），
    # 供 farm 4c error 直接采用，以及 Daily Task exception stopped 缺少 info_set 错误时兜底拆壳。
    tb_msg = excs[-1][1].lstrip(": ").strip() if excs else ""
    if ("farm 4c error" in msg or "Code redemption failed" in msg) and tb_msg:
        # The catch-all sentence (see _OKWW_MSG_ZH): the reason is the exception
        # printed under it, e.g. 「RuntimeError: Teleport to boss failed」.
        msg = tb_msg
    if task in ("DailyTask", "TaskExecutor"):
        # Raised by the wrapper layer itself (such as
        # 「NightmareNestTask Failed」or 「run_task_by_class <class …>」): the real
        # task name is in that sentence, and the real reason is in the ERROR
        # line before it
        if m := (re.search(r"<class '[\w.]*\.(\w+)'>", msg) or re.match(r"(\w+Task) Failed", msg)):
            task = m.group(1)
        prior = [m for m in _OKWW_ANY_ERR.finditer(text[max(0, head.start() - 1500):head.start()])
                 if m.group(1) not in ("DailyTask", "TaskExecutor", "CombatCheck", "BaseCombatTask")]
        if prior:
            task, msg = prior[-1].group(1), prior[-1].group(2).strip()
    # 最外层仍是 DailyTask / TaskExecutor 且前置 ERROR 未抓到内层任务时，
    # 从本段 Traceback 调用栈里的 src\task\<XxxTask>.py 反推真实内层业务任务（如 ForgeryTask）。
    if task in ("DailyTask", "TaskExecutor"):
        frames = _OKWW_TB_FRAME.findall(tb_block)
        concrete = [n for n in frames if n not in _OKWW_TB_WRAPPERS and n not in _OKWW_TB_BASES]
        known_bases = [n for n in frames if n in _OKWW_TB_BASES and n in _OKWW_TASK_ZH]
        non_combat = [n for n in known_bases if n != "BaseCombatTask"]
        if tb_task := (concrete[-1] if concrete else non_combat[-1] if non_combat else known_bases[-1] if known_bases else ""):
            task = tb_task
    # 仍停在包装层（例如 Traceback 里只有 DailyTask.py）时，再退回上游记录的 current task 推断。
    if task in ("DailyTask", "TaskExecutor") and (before_tasks := okww_info(text, until=head.start())["tasks"]):
        task = _OKWW_TASK_BY_STEP.get(before_tasks[-1].split()[0], task)
    return _okww_say(task, msg, exc, text, head.start(), tb_msg=tb_msg)


_EVENT_GAP_SECONDS = 2.0
_HEAD_TS = re.compile(r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}),(\d{1,6})")


def _last_event(text: str, heads: list) -> list:
    """The traceback headers of the last event: walking back from the last header,
    each one within _EVENT_GAP_SECONDS of the next.
    """
    cluster = [heads[-1]]
    for m in reversed(heads[:-1]):
        nxt = cluster[0]
        a, b = _pos_time(text, m.start()), _pos_time(text, nxt.start())
        if not ((b - a <= _EVENT_GAP_SECONDS) if a is not None and b is not None else nxt.start() - m.start() < 6000):
            break
        cluster.insert(0, m)
    return cluster


_OKWW_TASK_BY_STEP = {
    "garden_start_game": "GardenTask", "garden": "GardenTask",
    "check": "GardenTask", "claim": "DailyTask", "farm": "FarmEchoTask",
    "tacet": "TacetTask", "nest": "NightmareNestTask", "redeem": "RedeemCodeTask",
}


def _kicked_before(text: str, at: "int | None") -> bool:
    """Whether the overlay's KICKED_LINE explains the error at offset `at` (None: the end of
    `text`): the last one before it, in the same OK-WW run (no _RUN_BOUNDS line between), and,
    when both lines are stamped, at most KICKED_WINDOW_S before the error's line."""
    end = len(text) if at is None else at
    k = text.rfind(KICKED_LINE, 0, end)
    if k < 0 or any(text.find(b, k, end) >= 0 for b in _RUN_BOUNDS):
        return False
    kt, et = _pos_time(text, k), (_pos_time(text, at) if at is not None else None)
    return (0 <= et - kt <= KICKED_WINDOW_S) if kt is not None and et is not None else True


def _okww_say(task: str, msg: str, exc: str, text: str = "", at: "int | None" = None,
              *, _unwrapped: bool = False, tb_msg: str = "") -> str:
    """Turn (task, raw message, exception name) into one plain-language
    sentence. When it cannot be translated, say so outright -- never be vague.
    """
    msg, task_zh = _normalize_error_msg(msg), _OKWW_TASK_ZH.get(task)
    if text and _kicked_before(text, at):
        # The overlay saw 「账号在别处登录」 just before this error: that is why the step failed.
        return f"{task_zh or '某个任务'}：{KICKED_SAY}"
    if FAILED_MARK in msg:
        # The overlay ended the run as failed and logged why in Chinese.
        why, who = without_screen_dump(msg.split(FAILED_MARK, 1)[1]), task_zh or "某个任务"
        return why if why.startswith(who) else f"{who}：{why}"
    if msg.startswith("强敌领奖："):
        why = without_screen_dump(msg.removeprefix("强敌领奖：").strip())
        return f"培养目标强敌：{why}"
    if msg.startswith("周本领奖："):
        why = without_screen_dump(msg.removeprefix("周本领奖：").strip())
        return f"周本：{why}"
    if msg.startswith("周本优先执行未完成"):
        return f"{task_zh or '日常清单'}：{without_screen_dump(msg)}"
    if msg.startswith("补刷体力出错，照常领日常奖励"):
        why = without_screen_dump(msg.split(":", 1)[0].strip())
        return f"{task_zh or '日常清单'}：{why}"
    if msg.startswith("限时提前开放确认后"):
        return f"{task_zh or '周本'}：{without_screen_dump(msg)}"
    if msg.startswith("nightmare nest:") and re.search(r"[\u4e00-\u9fff]", msg):
        why = without_screen_dump(msg.split("nightmare nest:", 1)[1].strip())
        return f"{task_zh or '残象聚落'}：{why}"
    msg_zh, exc_zh = next((zh for en, zh in _OKWW_MSG_ZH if en in msg), ""), _OKWW_EXC_ZH.get(exc)
    if not _unwrapped and not (msg_zh or exc_zh) and _OKWW_WRAPPER in msg:
        # 只抓到最外层「Daily Task exception stopped」时，无论 task 是否登记中文名，一律先拆壳找真错：
        # 优先取上游自己写的 `info_set 错误`，缺失时再回退本段 Traceback 末行异常正文 tb_msg；
        # 递归时保留原异常名 exc 与日志定位 text/at（由 _unwrapped 防止二次递归），不丢「（等了 N 秒）」。
        err = _normalize_error_msg((okww_info(text).get("error") or "").strip()) if text else ""
        if not err or _OKWW_WRAPPER in err:
            err = _normalize_error_msg((tb_msg or "").strip())
        if err and _OKWW_WRAPPER not in err:
            return _okww_say(task, err, exc, text=text, at=at, _unwrapped=True)
        if task_zh is not None:
            return f"{task_zh}：日常清单整个停了（真正的原因在它上面那条）"
    if task_zh is None or not (msg_zh or exc_zh):
        who, raw = task_zh or "某个任务", " ".join((msg or "").split())[:110]
        # 优先复用已译消息/异常说明，其次识别标准系统/网络异常类别；未命中时由白话模板报 OK-WW 新报错
        cause = msg_zh or exc_zh or texts.fault_cause(f"{exc}: {msg}" if exc else msg)
        sig = (task, exc, msg[:80])
        if sig not in _OKWW_UNTRANSLATED:      # 同一进程内相同未翻译原文只告警一次
            _OKWW_UNTRANSLATED.add(sig)
            from ark_relay.features import errwatch  # noqa: PLC0415
            # relay.log 保留完整英文原文与任务/异常类名方便排查；
            # 推往企微群的告警走纯白话中文模板（过 texts.plain()），避免退化成看不懂的通用报错。
            _log_collector_okww.warning(
                "OK-WW 报错中继还没有翻译，通知里只能说不认识：任务 %s，异常 %s，原文「%s」",
                task, exc or "（没抓到异常名）", msg,
                extra=errwatch.alarm(texts.RELAY_ERROR, texts.okww_untranslated_alarm_body(who, cause)),
            )
        return texts.okww_untranslated_reason(who, raw, cause)
    what, pos = msg_zh or exc_zh, at if at is not None else 0     # the helpers below as before (0 when not given)
    if "Teleport to boss failed" in msg and text:
        head_t = _pos_time(text, pos)
        no_chal = (bool(_NO_CHALLENGE.search(text, max(0, pos - 3000), pos)) if head_t is None
                   else any((t := _pos_time(text, m.start())) is not None and 0 <= head_t - t <= _EVENT_GAP_SECONDS
                            for m in _NO_CHALLENGE.finditer(text, max(0, pos - 200_000), pos)))
        if no_chal:
            what = "选了等级后没等到「开启挑战」，没进本，一次没打"
    # The 「wait_until timeout … N seconds」 line right before the traceback says
    # how long it waited.
    if (w := _wait_before(text, pos)) and "等" in what:
        what += f"（等了 {w[:-2] if w.endswith('.0') else w} 秒）"
    return f"{task_zh}：{what}"


def _wait_before(text: str, at: int) -> str:
    """Seconds of the 「wait_until timeout」 that raised the traceback at `at`; '' when none."""
    if not text:
        return ""
    if (head_t := _pos_time(text, at)) is None:
        return got[-1] if (got := _OKWW_WAIT_SEC.findall(text[max(0, at - 4000):at])) else ""
    best = ""
    for m in _OKWW_WAIT_SEC.finditer(text, max(0, at - 200_000), at):
        if (t := _pos_time(text, m.start())) is not None and 0 <= head_t - t <= _EVENT_GAP_SECONDS:
            best = m.group(1)
    return best


# The overlay's lines when the boss level was chosen but 「开启挑战」 never came (the
# teleport then fails with 「Teleport to boss failed」).
_NO_CHALLENGE = re.compile(r"找不到开启挑战|都没进开启挑战")
_OKWW_LOG_READ_ERRS: set[str] = set()
# Waveplates one weekly-boss reward claim costs (the game's own price; the overlay's
# claim code checks for the same 60 before it confirms).
_WEEKLY_CLAIM_WAVEPLATES = 60
# The overlay's claim lines: the game's 「用备用体力补足」 dialog was answered, and (from
# okww-fix-a on) the top bar it read before confirming.
_WEEKLY_TOPUP = "周本领奖：波片不够，动用备用体力"
_WEEKLY_TOPBAR = re.compile(r"周本领奖：顶栏读到波片 (\d+)/240，备用 (\d+)")
# Waveplates come back one per 6 minutes, so a drop between two readings can be up
# to (minutes / 6) short of what was spent between them.
_REGEN_SECONDS = 360


def _pos_time(text: str, pos: int) -> "float | None":
    """The timestamp of the line holding `pos`; None past the end or without one."""
    if pos >= len(text) or not (t := _HEAD_TS.match(text, text.rfind("\n", 0, pos) + 1)):
        return None
    try:
        return datetime.strptime(t.group(1), "%Y-%m-%d %H:%M:%S").timestamp() + float("0." + t.group(2))
    except ValueError:
        return None


def parse_okww_log(log_path: Path) -> dict:
    """Recover stamina spend / entry count / daily progress from an OK-WW log.

    Stamina is summed from the *drops* between consecutive readings rather than
    from first-minus-last: the reserve tops the bar back up mid-run, and a
    naive subtraction reads that refill as if it had never been spent.
    """
    p_str = str(log_path)
    try:
        text = normalize_okww_log(log_path.read_text(encoding="utf-8", errors="replace"))
    except FileNotFoundError:
        _OKWW_LOG_READ_ERRS.discard(p_str)
        return {}
    except OSError as exc:
        log.debug("读取 OK-WW 运行日志 %s 失败：%s: %s", p_str, type(exc).__name__, exc)
        if p_str not in _OKWW_LOG_READ_ERRS:
            _OKWW_LOG_READ_ERRS.add(p_str)
            log.warning("鸣潮运行记录读不出来，这一趟体力和步骤详情无法补全")
        return {}
    _OKWW_LOG_READ_ERRS.discard(p_str)

    out: dict = {}
    marks, back_marks = list(_OKWW_STAMINA.finditer(text)), list(_OKWW_BACKUP.finditer(text))
    readings, backs = [int(m.group(1)) for m in marks], [int(m.group(1)) for m in back_marks]
    # The wrap-up line 「current stamina: 8 not enough to continue」 is the last
    # reading and holds the final run's cost.
    tail = [int(x) for x in _OKWW_STAMINA_END.findall(text)]
    series = readings + tail[-1:]
    costs: list[tuple[int, int | None, int | None]] = []
    prev = 0
    for m in WEEKLY_CLAIM_OK.finditer(text):
        seg, prev = text[prev:m.start()], m.end()
        if _WEEKLY_TOPUP not in seg:
            costs.append((m.start(), _WEEKLY_CLAIM_WAVEPLATES, 0))
        elif bars := _WEEKLY_TOPBAR.findall(seg):
            wave, spare = (int(x) for x in bars[-1])
            backup = min(spare, max(0, _WEEKLY_CLAIM_WAVEPLATES - wave))
            costs.append((m.start(), _WEEKLY_CLAIM_WAVEPLATES - backup, backup))
        else:
            costs.append((m.start(), None, None))
    for out_key, pos, vals, items in (
        ("okww_stamina_spent", [m.start() for m in marks] + [len(text)] * len(tail[-1:]), series, [(at, w) for at, w, _b in costs if w]),
        ("okww_backup_spent", [m.start() for m in back_marks], backs, [(at, b) for at, _w, b in costs if b]),
    ):
        total = sum(a - b for a, b in zip(vals, vals[1:], strict=False) if a > b)
        per_gap: dict[int, int] = {}
        for at, amount in items:
            i = bisect.bisect_right(pos, at)
            per_gap[i] = per_gap.get(i, 0) + amount
        for i, need in per_gap.items():
            if 0 < i < len(vals):
                a, b = _pos_time(text, pos[i - 1]), _pos_time(text, pos[i])
                margin = int((b - a) // _REGEN_SECONDS) + 1 if a is not None and b is not None and b >= a else 10
                if vals[i - 1] - vals[i] + margin >= need:
                    continue
            total += need
        if total:
            out[out_key] = total
    entries = len(_OKWW_ENTRY.findall(text))
    boss_claims = text.count(_OKWW_BOSS_CLAIM)
    if total_runs := (entries + boss_claims):
        out["okww_runs"] = total_runs
    if backs:
        out["okww_backup_stamina"] = backs[-1]
    if unread := sum(1 for _at, w, _b in costs if w is None):
        out["okww_weekly_topup_unread"] = unread
    # Never got into the game: the window wait errored, no run started, and no
    # task worked after the last window error (a transient window error can be
    # followed by a normal run).
    if _OKWW_GAME_ERR in text and not entries and not _OKWW_ACTIVITY.search(text, max(0, text.rfind(_OKWW_GAME_ERR))):
        out["okww_unreachable"] = True
    if err := _okww_error(text):
        out["okww_error"] = err
        if KICKED_SAY in err:
            out["okww_kicked_offline"] = KICKED_SAY
    info = okww_info(text)
    tacet_target = okww_tacet_target(text, info)
    if info["fields"] or info["tasks"] or tacet_target is not None:
        okww_fields = dict(info["fields"])
        if tacet_target is not None:
            okww_fields["tacet_target"] = tacet_target
        out["okww_info"] = okww_fields
    farm, reward = _okww_farm(text, info)
    if farm:
        out["okww_farm"] = farm
        if reward:
            out["okww_farm_reward"] = reward
        double, single = len(_OKWW_DOUBLE.findall(text)), len(_OKWW_SINGLE.findall(text))
        if double:
            out["okww_runs_double"] = double
        if single:
            out["okww_runs_single"] = single
        if (per := _SIM_REWARD_PER_RUN.get(reward)) and (double or single):
            out["okww_farm_drops"] = {reward: per * (2 * double + single)}
    if tail:
        out["okww_stamina_left"], out["okww_stamina_left_exact"] = tail[-1], True
    elif readings:
        # No wrap-up line: the last pre-run reading, flagged as not final.
        out["okww_stamina_left"], out["okww_stamina_left_exact"] = readings[-1], False
    if _OKWW_NEST_FULL.search(text):
        out["okww_nest_full"] = True
    if points := _DAILY_POINTS.findall(text):
        top = max(int(x) for x in points)
        out["okww_daily_points"] = top
        out["okww_points"] = f"{top}/{_DAILY_POINTS_TARGET}" + ("（已满）" if top >= _DAILY_POINTS_TARGET else "")
        # The first reading already at the target: the dailies were done before
        # this run started, so farming nothing is expected.
        if int(points[0]) >= _DAILY_POINTS_TARGET:
            out["okww_daily_done_at_start"] = True
    # Why it stopped, in its own words. A failure the 刷体力 verdict reports
    # (outcome.stamina_failure: three revives, or a stop judged on a stamina reading
    # that failed) comes first, in the verdict's words. Otherwise "used all stamina"
    # is the good ending.
    if why := stamina_failure(text):
        out["okww_stopped"] = why
    elif "used all stamina" in text:
        # OK-WW's `used all stamina` means what is left is less than one run,
        # not that 0 is left.
        out["okww_stopped"] = "体力不够再开一局"
    elif "not enough stamina" in text:
        out["okww_stopped"] = "体力不够，一局都没开成"
    steps, step_errors = _okww_steps_split(text, entries, done := set())
    if steps:
        out["okww_steps"] = steps
    if done:
        out["okww_done"] = sorted(done)
    if step_errors:
        out["okww_step_errors"] = step_errors
    if "游戏更新成功, 游戏即将重启" in text:
        out["okww_restart_dialog"] = True
        out["okww_client_change"], out["okww_client_files"] = _client_change(log_path, text)
    return out


_OKWW_TS = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})", re.M)
_CLIENT_SCAN_LIMIT = 4000
_CLIENT_SKIP_DIRS = frozenset({"saved", "logs", "crashes", "cache", "webcache", "shader_cache"})


def _client_change(log_path: Path, text: str) -> "tuple[str, list[str]]":
    """What the game client changed on disk during this run: (「none」 (nothing
    outside saves) / 「anticheat」 (only files under AntiCheatExpert) / 「patch」
    (anything else) / 「unknown」 (game root not found), the changed paths relative
    to the game root, at most twelve).

    优先只扫描游戏可执行目录（Client/Binaries/Win64）与资源包目录（Client/Content/Paks），
    并跳过 Saved/Logs 等目录、设置文件上限，彻底杜绝同步全量 rglob("*") 扫描数万文件卡死。
    """
    if not (stamps := _OKWW_TS.findall(text)):
        return "unknown", []
    try:
        lo_ts, hi_ts = (datetime.strptime(s, "%Y-%m-%d %H:%M:%S").timestamp() for s in (stamps[0], stamps[-1]))
    except ValueError:
        return "unknown", []
    if (root := wuwa_game_root(log_path)) is None:
        return "unknown", []
    if not (client_dir := root / "Client").is_dir():
        return "none", []
    anticheat, other, seen, scanned = [], [], set(), 0
    # 优先惰性扫描关键更新目录（Win64 含 AntiCheatExpert，Paks 含资源热更包），再补扫 Client 根层，达上限即停 walk
    def _iter_batches():
        for sub in (client_dir / "Binaries" / "Win64", client_dir / "Content" / "Paks"):
            if not sub.is_dir():
                continue
            for cur_root, dirnames, filenames in os.walk(sub):
                dirnames[:] = [d for d in dirnames if d.lower() not in _CLIENT_SKIP_DIRS]
                yield cur_root, filenames
        try:
            with os.scandir(client_dir) as it:
                yield str(client_dir), [ent.name for ent in it if ent.is_file(follow_symlinks=False)]
        except OSError:
            pass
    for cur_root, filenames in _iter_batches():
        cur_path = Path(cur_root)
        for fn in filenames:
            if scanned >= _CLIENT_SCAN_LIMIT:
                break
            p = cur_path / fn
            if (key := str(p)) in seen:
                continue
            seen.add(key)
            scanned += 1
            try:
                rel = str(p.relative_to(root))
                if "\\Saved\\" not in rel and "/Saved/" not in rel and ".quality" not in rel and lo_ts <= p.stat().st_mtime <= hi_ts:
                    short = rel.split("Win64" + ("\\" if "\\" in rel else "/"), 1)[-1]
                    (anticheat if "AntiCheatExpert" in rel else other).append(short)
            except OSError:
                pass
        if scanned >= _CLIENT_SCAN_LIMIT:
            break
    if other:
        return "patch", sorted(other)[:12]
    return ("anticheat", sorted(anticheat)[:12]) if anticheat else ("none", [])


def wuwa_game_root(log_path: Path) -> "Path | None":
    """The game install root, from OK-WW's own devices.json (the exe it launches)."""
    dev = config.okww_root() / "data" / "apps" / "ok-ww" / "working" / "configs" / "devices.json"
    try:
        # JSON-escaped Windows path (D:\\Wuthering...) on the machine; a plain
        # POSIX path in the tests.
        m = re.search(r"(?:[A-Z]:\\\\|/)[^\"]*?Client-Win64-Shipping\.exe", dev.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return None
    if not m:
        return None
    exe = Path(m.group(0).replace("\\\\", "\\"))
    # <root>\Client\Binaries\Win64\Client-Win64-Shipping.exe
    return exe.parents[3] if len(exe.parents) > 3 and exe.parents[3].is_dir() else None


# outcome.nest_state() keys -> the note after the nest's name in the step list.
_NEST_STEP = {
    "filter_missing": "（只刷指定点位的补丁没贴上，一次没打）",
    "not_found": "（点位名对不上，一次没打）",
    "count_unread": "（计数没读到，停下没刷）",
    "full": "（已刷满）",
    "fought": "",
    "partly": "（有一处传送两次都不过去，那一处没打）",
    "unreachable": "（传送不过去，一次没打）",
    "failed": "（失败，一次没打）",
    "quit": "（开了界面就退出，一次没打）",
    "not_run": "（没跑到，一次没打）",
}


def _nest_step(text: str) -> str:
    """The nightmare-nest item of the daily report's step list."""
    nest = "残象聚落" if "canxiang" in text else "梦魇巢穴"
    # The verdict's own classifier (outcome.nest_state), so the step and the
    # 残象聚落 item of the result check cannot disagree. A nest counts as farmed
    # only on a fight line, not on the task appearing in the log; the bare name
    # means farmed (selfcheck #25 reads it that way).
    line = nest + _NEST_STEP[nest_state(text)]
    if names := list(dict.fromkeys(_NEST_GAVE_UP.findall(_task_lines(text)))):
        line += f"（{'、'.join(names)}）"
    if _NEST_ADAPTED in text:
        # find_nest was installed adapted to a changed upstream body.
        line += "（只刷指定点位的过滤按 OK-WW 新版适配，请核对）"
    return line


_CLEAN_NEST_STATES = frozenset({"fought", "full"})


def _okww_steps_split(text: str, entries: int, done: "set | None" = None) -> "tuple[list[str], list[str]]":
    """把 OK-WW 步骤拆分为纯白名单完成项 (`okww_steps`) 与异常/报错明细 (`okww_step_errors`)。

    - `okww_steps` 严格只放正常完成的业务产出（供用户日报与 handle._weekly_gates 使用），绝不含任何报错文案；
    - `okww_step_errors` 存放未进本、传送失败、补丁缺失、周本异常、周常乐园未读到完成等异常项（仅推群与技术日志）。
    - 给了 `done` 就把做完的周常记进去（WEEKLY_BOSS_KEY / WEEKLY_GARDEN_KEY），handle._weekly_gates 按它记账。
    """
    steps, step_errors, t, done = [], [], _task_lines(text), set() if done is None else done
    for needle, name in (("ForgeryTask:", _forgery_label(text)), ("SimulationTask:", "模拟领域")):
        if needle in text:
            (steps if entries else step_errors).append(f"{name} ×{entries}" if entries else f"{name}（未进本）")
    if "TacetTask:" in text:
        boss_n = text.count(_OKWW_BOSS_CLAIM)
        if boss_n:
            hits = _OKWW_BOSS_COUNT.findall(text)
            who, row, _, _ = hits[-1] if hits else ("", "共鸣者突破材料", "", "")
            steps.append(f"强敌·{who}{row} ×{boss_n}")
            if "info_set Teleport to Tacet Suppression" in text and entries:
                steps.append(f"无音区 ×{entries}")
        elif _BOSS_FULL.search(text) or _BOSS_SHORT.search(text) or "无音区刷取已关闭（" in text or _STAMINA_FLAGGED.search(text):
            pass
        elif _BOSS_FAILED.search(text):
            step_errors.append("培养目标强敌（未进本）")
        else:
            (steps if entries else step_errors).append(f"无音区 ×{entries}" if entries else "无音区（未进本）")
    if "NightmareNestTask:" in text:
        nst, nest = nest_state(text), ("残象聚落" if "canxiang" in text else "梦魇巢穴")
        if nst in _CLEAN_NEST_STATES:
            steps.append(nest + _NEST_STEP[nst])
            if _NEST_ADAPTED in text:
                step_errors.append(f"{nest}（只刷指定点位的过滤按 OK-WW 新版适配，请核对）")
        else:
            step_errors.append(_nest_step(text))
    # The weekly boss; handle.py books the week from WEEKLY_BOSS_KEY in `done`.
    if "Teleport to Boss Weekly Challenge" in t:
        c = weekly_claims(t)
        claims, tried, unverified = c["verified"], c["attempted"], weekly_unverified(c)
        left = [int(m) for m in re.findall(r"本周剩余可收取次数[：:]\s*(\d+)\s*/", t)]
        short, stopped, incomplete = bool(WEEKLY_SHORT.search(t)), _WEEKLY_FAILED.search(t), weekly_incomplete_reason(t, c)
        if "本周周本次数已领满" in t and not tried:
            steps.append("周本（已完成：进本前读到本周 0/3，早已领满，这一趟没领）"); done.add(WEEKLY_BOSS_KEY)
        elif "Teleport to boss failed" in t and not tried:
            step_errors.append("周本（没进本，一次没打，原因见失败于）")
        elif short and not tried:
            step_errors.append("周本（奖励没领：结晶波片不足，这一趟没打）")
        elif "farm 4c error" in t:
            step_errors.append(f"周本（领了 {claims} 次，之后出错，原因见失败于）" if claims
                               else f"周本（{unverified}，之后出错，原因见失败于）" if tried else "周本（没做完，原因见失败于）")
        elif not claims and ("收取物资次数已达到上限" in t or (left and left[-1] == 0 and not tried)):
            steps.append("周本（已完成，本周已领满）"); done.add(WEEKLY_BOSS_KEY)
        elif claims:
            remain = weeklyboss.left_after_claims(t)
            where = "本周剩余次数没读到" if remain is None else "本周已领满" if remain == 0 else f"本周还剩 {remain} 次"
            extra = (f"；另有{unverified}" if unverified else "") + ("；剩下的奖励没领：结晶波片不足" if short else "")
            # 还剩次数一律不算完成（09-29 Claude 定的：周一一次打完，不许一天一次拆成三天）
            if stopped or incomplete or unverified or short or remain != 0:
                step_errors.append(f"周本（{'未领满：只领了' if remain is not None and remain > 0 else '领奖有异常：领了'} {claims} 次，{where}{extra}）")
            else:
                steps.append(f"周本（已完成，领了 {claims} 次，{where}）"); done.add(WEEKLY_BOSS_KEY)
        else:
            step_errors.append(f"周本（{unverified}）" if tried else "周本（打了，没领到奖励）" if _WEEKLY_FOUGHT.search(t)
                               else "周本（进了本，没打起来，没领到奖励）" if "teleport_to_boss prepared as" in t else "周本（没进本，一次没打）")
    # 仅匹配结构化任务行（_task_lines），绝不拿原始整份日志裸搜「乐园任务完成」防堆栈/OCR 误判
    if any(k in t for k in ("weekly garden already completed", "Garden task completed; limit reached", "乐园任务完成")):
        steps.append("周常乐园（本周已完成）"); done.add(WEEKLY_GARDEN_KEY)
    elif "GardenTask:" in t:
        step_errors.append("周常乐园（没读到做完，不算完成）")
    return steps, step_errors


def _okww_steps(text: str, entries: int) -> list[str]:
    """返回纯白名单的 OK-WW 正常完成步骤列表（异常明细已拆分至 _okww_steps_split / okww_step_errors）。"""
    return _okww_steps_split(text, entries)[0]
