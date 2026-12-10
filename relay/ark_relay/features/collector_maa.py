"""Read a MAA run log: stage, drops, sanity spent, fights, annihilation progress,
and a task MAA refused to take.

MAA is the only one of the three programs that prints a drop table; the parse
is a line-by-line scan of the drop blocks of each stage. core.collector calls
`parse_maa_log` and `never_started`; makeup calls the never-started rule's parts;
collector_maaend reads its run log through `read_run_log`.
"""
from __future__ import annotations

from datetime import datetime, timedelta
import logging
import re
from pathlib import Path

from ark_relay.core import texts
from ark_relay.core.config import SERVER_TZ

log = logging.getLogger("ark.collector_maa")
# (logger, path) of run logs whose read failure has been said; cleared when the file reads again.
_LOG_READ_ERRS: set[tuple[str, str]] = set()


def read_run_log(log_path: Path, lg: logging.Logger, debug_fmt: str, warning: str) -> "str | None":
    """A run log's text; None when it is missing or unreadable. A read failure is said
    at DEBUG (`debug_fmt`: path, error type, error) and once per file at WARNING, on
    the caller's logger `lg` (parse_maa_log, collector_maaend.parse_maaend_log)."""
    key = (lg.name, str(log_path))
    try:
        text = log_path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        _LOG_READ_ERRS.discard(key)
        return None
    except OSError as exc:
        lg.debug(debug_fmt, key[1], type(exc).__name__, exc)
        if key not in _LOG_READ_ERRS:
            _LOG_READ_ERRS.add(key)
            lg.warning(warning)
        return None
    _LOG_READ_ERRS.discard(key)
    return text


# AUTO-MAS's result JSON has empty `drop_statistics`; the drops are only in MAA's
# own log:
#
#   [.. 09:04:12 ..] <2> 开始行动 1~6 次, -72理智
#   [.. 09:04:03 ..] <2> 已使用理智药 1(+1)
#   [.. 09:06:29 ..] <2> TO-5 掉落统计:
#   龙门币 : 864 (+864)
#
_STAGE_DROPS = re.compile(r"(\S+)\s*掉落统计[:：]")
# _STAGE_DROPS is searched only in lines that contain this word: `(\S+)`
# backtracks quadratically over a long run of non-blanks (MAA writes lines of
# ~9000 characters).
_STAGE_DROPS_WORD = "掉落统计"
_MAA_NUMBER = r"\d+(?:\.\d+)?[kMB]?"
_DROP_ITEM = re.compile(rf"^\s*(\S[^:：]*?)\s*[:：]\s*({_MAA_NUMBER})\s*\(\+({_MAA_NUMBER})\)\s*$")
_RUN_TIMES = re.compile(r"^\s*当前次数\s*[:：]\s*(\d+)\s*$")
# An item whose running total did not move in this block: "酯原料 : 2" with no
# "(+N)". It is still inside the block.
_DROP_ITEM_UNCHANGED = re.compile(rf"^\s*(\S[^:：]*?)\s*[:：]\s*({_MAA_NUMBER})\s*$")
_MAA_UNIT = {"k": 1_000, "M": 1_000_000, "B": 1_000_000_000}


def _maa_count(text: str) -> "tuple[int, bool]":
    """(value, exact) for a number as MAA prints it; a rounded "10.1k" gives (10100, False)."""
    if text[-1] in _MAA_UNIT:
        return round(float(text[:-1]) * _MAA_UNIT[text[-1]]), False
    return int(text), True


def _maa_total(previous: "int | None", total: str, delta: "str | None") -> int:
    """An item's exact running total from one drop line.

    MAA's total is the sum of its "(+N)" deltas (08-26 AT-4: 1440 x 8 + 576 = 12096,
    printed 「12.1k (+576)」), so a rounded total is the previous total plus an exact
    delta. A rounded delta, or no earlier total to add to, leaves only the rounded value.
    """
    value, exact = _maa_count(total)
    if exact:
        return value
    if delta is None:
        return previous if previous is not None else value
    add, add_exact = _maa_count(delta)
    if add_exact:
        return (previous or 0) + add
    return value
# MAA's own statement of which runs a batch covers: "开始行动 11~19 次" /
# "开始行动 21 次". Runs are numbered across the whole stage, so the highest
# number seen is how many times the stage was started - the drop blocks'
# "当前次数" are per batch and a batch can end without one.
_RUN_SPAN = re.compile(r"开始行动\s*(\d+)(?:\s*~\s*(\d+))?\s*次")
_SANITY_SPENT = re.compile(r"开始行动.*?-\s*(\d+)\s*理智")
# AUTO-MAS runs 剿灭 as a separate pass before the day's farming, so a queue
# produces two records; this marks the annihilation one.
_ANNIHILATION = re.compile(r'GetFightStage: from \["Annihilation"\]')
# "剿灭模式 : 1480 / 1800" - progress and the weekly cap. The pass is done when
# progress reaches the cap; MAA reports Success! even when it stopped early.
_ANNI_PROGRESS = re.compile(r"剿灭模式\s*[:：]\s*(\d+)\s*/\s*(\d+)")
_ANNI_NO_ENTRY = re.compile(r"未在终端待办中找到剿灭入口")
_MEDICINE = re.compile(r"已使用理智药\s*(\d+)")
# Lines inside a drop block are bare "name : count"; anything with a log
# timestamp has left the block.
_HAS_TS = re.compile(r"^\[\d{4}-\d{2}-\d{2}")

_REJECT_LINE = re.compile(r"<\d+>\s*(?:[^:：\s]+[:：]\s*)?(\S*?)\s*(?:序列化失败|添加任务失败)")
_REJECT_STAGE = re.compile(r"Cannot set stage\W*([A-Za-z0-9\-]+)")
# The queue as MAA lists it before starting: 「Index 1, Type "Fight", Name 理智作战, IsEnable true」.
_TASK_ROW = re.compile(r'Type "(\w+)", Name (\S+?),')
# The stage the Fight task was given: 「GetFightStage: from ["YW-4"], selected YW-4」 or 「..., selected null」.
_FIGHT_STAGE = re.compile(r"GetFightStage: from \[([^\]]*)\], selected (\S+)")
# MAA lists its queue (above) once it has connected; only then does the log say
# whether a fight happened. Without that line the log does not cover the queue
# and the number of fights is unknown, not 0.
_QUEUE_LISTED = re.compile(r'Index \d+, Type "\w+"')


def _maa_scan_lines(text: str) -> "tuple[dict[str, dict[str, int]], list[str], int, int, int]":
    """Scan the MAA log line by line, collecting stage, drops, run count,
    sanity spent and potions used in a single pass.

    Returns (drops per stage, stages in order of appearance, sanity spent,
    potions used, total run count).
    """
    # Per stage: each stage keeps its own running total, and one round can farm
    # more than one stage.
    per_stage: dict[str, dict[str, int]] = {}
    stages: list[str] = []
    spent = 0
    medicine = 0

    times = 0
    last_run = 0
    current = ""
    in_block = False
    for line in text.splitlines():
        if _STAGE_DROPS_WORD in line and (m := _STAGE_DROPS.search(line)):
            current = m.group(1)
            stages.append(current)
            per_stage.setdefault(current, {})
            in_block = True
            continue
        if in_block:
            # The block ends at the next timestamped line.
            if _HAS_TS.match(line):
                in_block = False
            elif m := _RUN_TIMES.match(line):
                times += int(m.group(1))
                continue
            elif m := _DROP_ITEM.match(line):
                # Each drop block holds the running total for its stage
                # ("龙门币 : 1440 (+1440)", then "龙门币 : 2448 (+1008)"), so the
                # last block per stage is kept; stages are summed in parse_maa_log.
                items = per_stage.setdefault(current, {})
                items[m.group(1)] = _maa_total(items.get(m.group(1)), m.group(2), m.group(3))
                continue
            elif m := _DROP_ITEM_UNCHANGED.match(line):
                items = per_stage.setdefault(current, {})
                items[m.group(1)] = _maa_total(items.get(m.group(1)), m.group(2), None)
                continue
            elif not line.strip():
                continue
            else:
                in_block = False
        if m := _RUN_SPAN.search(line):
            last_run = max(last_run, int(m.group(2) or m.group(1)))
        if m := _SANITY_SPENT.search(line):
            spent += int(m.group(1))
        if m := _MEDICINE.search(line):
            medicine = max(medicine, int(m.group(1)))

    # "当前次数" only says this is a counted farming stage (annihilation prints
    # none); the count itself comes from the run numbers.
    if times:
        times = max(times, last_run)
    return per_stage, stages, spent, medicine, times


def _maa_annihilation(text: str, out: dict) -> None:
    """Decide whether annihilation in this log hit the weekly cap; the verdict
    goes into `out`.

    The criterion is whether progress reached the cap, not whether MAA exited
    cleanly.
    """
    if _ANNIHILATION.search(text):
        out["annihilation"] = True
        if hits := _ANNI_PROGRESS.findall(text):
            got, cap = (int(x) for x in hits[-1])   # last line = final state
            out["annihilation_progress"] = [got, cap]
            out["annihilation_done"] = got >= cap
        else:
            # No progress line: MAA prints it after any fight, even with the week
            # already full, so no line means no fight. Not done - also when MAA skipped
            # because the terminal listed no annihilation (annihilation_no_entry): that
            # only says where to look, and handle._annihilation_checked_full looks.
            out["annihilation_done"] = False
            if _ANNI_NO_ENTRY.search(text):
                out["annihilation_no_entry"] = True


def _maa_fights(text: str) -> "int | None":
    """How many times this log started a fight, from MAA's 「开始行动 1~10 次」 lines;
    None when the log never reached MAA's queue listing (_QUEUE_LISTED).

    Not `run_times`: that needs a drop block's 「当前次数」, which annihilation never
    prints, and it is left out when 0; here 0 means no fight. Run numbers count up
    within one stage and start again at 1 for the next: a span that does not
    continue the count opens a new stage.
    """
    if not _QUEUE_LISTED.search(text):
        return None
    total = current = 0
    for line in text.splitlines():
        if "开始行动" in line and (m := _RUN_SPAN.search(line)):
            first, last = int(m.group(1)), int(m.group(2) or m.group(1))
            if first <= current:
                total, current = total + current, last
            else:
                current = max(current, last)
    return total + current


def _maa_rejected(text: str) -> str:
    """「理智作战 序列化失败，关卡 YW-4」 when MAA refused a task of its queue, else ''.

    The first refusal in the log is the one that stopped the queue. The stage is
    named only for the Fight task: it is the one MAA last chose (GetFightStage)
    before the refusal.
    """
    types: dict[str, str] = {}
    stage = ""
    for line in text.splitlines():
        if 'Type "' in line and (m := _TASK_ROW.search(line)):
            types[m.group(2)] = m.group(1)
        if "GetFightStage" in line and (m := _FIGHT_STAGE.search(line)):
            selected = m.group(2).strip()
            if selected.lower() == "null":
                candidates = [s.strip().strip('"\' ') for s in m.group(1).split(",")]
                stage = "/".join(c for c in candidates if c)
            else:
                stage = selected
        for word, why in texts.MAA_REJECT_WHY.items():
            if word not in line:
                continue
            if word.isascii():
                # MAA's English words are generic; only its error lines count.
                if "[ERR]" not in line:
                    continue
                task = next((n for n, t in types.items() if t == "Fight"), "") if "stage" in word else ""
                m = _REJECT_STAGE.search(line)
                return texts.maa_config_rejected(task, why, m.group(1) if m else (stage if task else ""))
            m = _REJECT_LINE.search(line)
            task = m.group(1) if m else ""
            return texts.maa_config_rejected(task, why, stage if types.get(task) == "Fight" else "")
    return ""


def _fight_unopen(text: str) -> "str | None":
    """MAA 最后一次给理智作战挑关时一个都没挑出来（「selected null」：计划里的关今天都没开，
    或 MAA 的活动表里没有它）：返回计划里的关（「DS-2」，可能是空串）；挑出来了或没挑过是 None。"""
    last = None
    for m in _FIGHT_STAGE.finditer(text):
        last = m
    if last is None or last.group(2).strip().lower() != "null":
        return None
    return "/".join(c for c in (s.strip().strip('"\' ') for s in last.group(1).split(",")) if c)


def parse_maa_log(log_path: Path) -> dict:
    """Recover stage / drops / sanity spend from a MAA log. {} when missing or unreadable."""
    text = read_run_log(log_path, log, "读取 MAA 运行日志 %s 失败：%s: %s",
                        "明日方舟运行记录读不出来，这一趟掉落和消耗详情无法补全")
    if text is None:
        return {}

    out: dict = {}
    per_stage, stages, spent, medicine, times = _maa_scan_lines(text)

    drops: dict[str, int] = {}
    for stage_drops in per_stage.values():
        for name, total in stage_drops.items():
            drops[name] = drops.get(name, 0) + total
    if drops:
        out["drop_statistics"] = drops
    if stages:
        # Keep order, drop repeats: one stage farmed ten times is still one stage.
        out["stages"] = list(dict.fromkeys(stages))
    if spent:
        out["sanity_spent"] = spent
    if medicine:
        out["medicine_used"] = medicine
    if times:
        out["run_times"] = times
    if (fights := _maa_fights(text)) is not None:
        out["fight_count"] = fights
    if rejected := _maa_rejected(text):
        out["maa_config_rejected"] = rejected
    if (unopen := _fight_unopen(text)) is not None:
        out["fight_unopen"] = unopen
    if (got_in := in_game(text)) is not None:
        out["in_game"] = got_in
    _maa_annihilation(text, out)
    return out


# ---------------------------------------------------------------- never got going

# A MAA round that never got into the game, read from MAA's own task chains in the
# log (in_game), not from AUTO-MAS's failure wording. One rule for every reader:
# core.collector writes raw['maa_unreachable'] by it when it books the record, and
# makeup.maa_round_work_done (the make-up, and gameupdate.needs_rerun after a client
# update) re-runs a round only when every attempt of the round passes it.
MAA_WORK_KEYS = {"drop_statistics": "有掉落", "sanity_spent": "花过理智", "medicine_used": "吃过理智药",
                 "run_times": "打过关", "stages": "进过关卡", "annihilation_progress": "打过剿灭",
                 "fight_count": "打过仗"}
_STARTUP = re.compile(r"(Start|Completed) Task Chain: StartUp\b")


def in_game(text: str) -> "bool | None":
    """这一轮 MAA 进没进到游戏，按 MAA 自己记的任务链：开始唤醒（StartUp）链完成了＝进了；开始唤醒链开了
    没完成、或者连任务表都没排出来（连不上模拟器，日志里没有 `Type "…"` 那几行）＝没进；
    日志是空的、或者任务表里没排开始唤醒（只排了肉鸽等）判不出，None。"""
    if not text.strip():
        return None
    marks = {m.group(1) for m in _STARTUP.finditer(text)}
    if "Completed" in marks:
        return True
    if "Start" in marks or not _TASK_ROW.search(text):
        return False
    return None


def work_evidence(raw: dict) -> list[str]:
    """What the record shows MAA did in the game (MAA_WORK_KEYS labels); [] for nothing."""
    return [v for k, v in MAA_WORK_KEYS.items() if (raw or {}).get(k)]


def never_started(raw: dict) -> bool:
    """One MAA record is 「never got into the game」: its log says so (in_game), nothing on
    it shows work, and MAA did not refuse its config (a refused config is refused again,
    so it is not a run to repeat). A row booked before in_game existed carries the
    collector's own verdict of that time (maa_unreachable)."""
    raw = raw or {}
    if "in_game" not in raw:
        return bool(raw.get("maa_unreachable"))
    return raw["in_game"] is False and not work_evidence(raw) and not raw.get("maa_config_rejected")


# ------------------------------------------------------------ 被挤号顶下线识别

# MAA 任务日志（asst.log）命中掉线弹窗/退登确认节点的强信号（仅匹配实际触发节点，不匹配候选列表）
_MAA_OFFLINE_HIT = re.compile(
    r'"task"\s*:\s*"(?:OfflineConfirm|OfflineConfirmAfterBattle|AccountLogoutConfirm)"'
    r'|MatchTemplate\s+(?:OfflineConfirm|AccountLogoutConfirm)\b'
)
# MAA 失败截图（debug/interface/YYYY.MM.DD-HH.MM.SS.*_raw.png）文件名时间戳
_MAA_IFACE_SHOT = re.compile(
    r"^(\d{4})\.(\d{2})\.(\d{2})-(\d{2})\.(\d{2})\.(\d{2})(?:\.\d+)?_raw\.png$"
)
# 截图文字命中掉线/他处登录弹窗
_MAA_KICKED_POPUP = re.compile(r"其他设备登[录陆]|别处登[录陆]|异地登[录陆]|登录认证已失效|返回登录界面")
# 已经成功进入游戏后退回到登录标题页（「开始唤醒」+ 登录页底栏按钮组合）
_MAA_TITLE_BUTTONS = ("账号管理", "扫码登录", "切换账号", "查看公告")


def _iface_shot_time(path: Path) -> "datetime | None":
    """从 MAA 失败截图文件名解析北京时间；不合格式时回退文件修改时间。"""
    if m := _MAA_IFACE_SHOT.match(path.name):
        try:
            y, mo, d, hh, mm, ss = (int(x) for x in m.groups())
            return datetime(y, mo, d, hh, mm, ss, tzinfo=SERVER_TZ)
        except ValueError:
            return None
    try:
        return datetime.fromtimestamp(path.stat().st_mtime, tz=SERVER_TZ)
    except OSError:
        return None


def _ocr_says_kicked(ocr_text: str) -> str:
    """判断 MAA 失败截图 OCR 文本是否命中掉线弹窗或登录后被退回标题页。"""
    compact = re.sub(r"\s+", "", str(ocr_text or ""))
    if not compact:
        return ""
    if _MAA_KICKED_POPUP.search(compact):
        return "账号在别处登录，游戏弹掉线提示"
    if "开始唤醒" in compact and any(w in compact for w in _MAA_TITLE_BUTTONS):
        return "账号在别处登录，游戏已退回「开始唤醒」登录页"
    return ""


def detect_maa_kicked_offline(
    maa_dir: "str | Path | None",
    started: datetime,
    finished: "datetime | None" = None,
    *,
    app_log: str = "",
    raw: "dict | None" = None,
    ocr_fn=None,
) -> str:
    """识别明日方舟运行中途被其他设备挤号顶下线；非顶下线返回空串。

    防误判硬前提：本趟必须已先完成「开始唤醒」进入游戏（raw['in_game'] is True），
    绝不把开机没进游戏/模拟器卡死误判成被挤号。
    """
    if not (raw or {}).get("in_game"):
        return ""
    if app_log and _MAA_OFFLINE_HIT.search(app_log):
        return "账号在别处登录，游戏弹掉线提示后中止"
    if not maa_dir:
        return ""
    iface = Path(maa_dir) / "debug" / "interface"
    if not iface.is_dir():
        return ""
    lo = started.astimezone(SERVER_TZ) - timedelta(seconds=5)
    hi = (finished.astimezone(SERVER_TZ) if finished else lo + timedelta(minutes=30)) + timedelta(seconds=30)
    shots: list[tuple[datetime, Path]] = []
    try:
        for p in iface.glob("*_raw.png"):
            ts = _iface_shot_time(p)
            if ts is not None and lo <= ts <= hi:
                shots.append((ts, p))
    except OSError:
        return ""
    if not shots:
        return ""
    shots.sort(key=lambda item: item[0])
    # 最多识首尾 2 张失败截图（<1 秒），首张命中即返回
    picks = [shots[0][1]] if len(shots) == 1 else [shots[0][1], shots[-1][1]]
    if ocr_fn is None:
        from ark_relay.core import desktop  # noqa: PLC0415
        ocr_fn = desktop.ocr_image_file
    for img in picks:
        try:
            text = ocr_fn(img) or ""
        except Exception:  # noqa: BLE001 - 读图异常保守按未识别处理
            continue
        if why := _ocr_says_kicked(text):
            return why
    return ""


