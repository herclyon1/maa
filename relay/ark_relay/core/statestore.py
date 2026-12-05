"""relay.log: rotated by size, and read across the rotation.

Sizes. MAX_BYTES = 16 MB is about a year of ordinary days at that rate and
still 180 of the busiest one, so a rotation is a rare event - the forensics in
this codebase read months of relay.log at a time (selfupdate.py quotes 521
rounds from 08-16 to 09-18). BACKUPS = 3 bounds the whole thing at 64 MB.

Readers. Five places read relay.log by seeking to its tail: the daily upload
(error_evidence._day_tail), the evidence slice (evidence.slice_log), the
machine checks (machinechecks/system.read_tail, runs._relay_today) and the
daily self-check (selfcheck.daily_section). Right after a rotation the tail
they want is partly in relay.log.1 - the boot checks' "previous session" would
be cut in two - so they all read through tail_bytes, which reaches into
relay.log.1 when the current file is shorter than what was asked for. One
older file is enough: each holds MAX_BYTES, far more than any reader's window.

Windows. A rotation renames relay.log, and Windows refuses to rename a file
another handle holds open without FILE_SHARE_DELETE - Python's own open(),
PowerShell's Get-Content, scp. RotatingFileHandler then drops the record that
triggered the rotation, and every record after it (each one retries the
rename and fails again) until the other handle closes. RelayLogHandler keeps
writing to the current file instead and tries again RETRY_SECONDS later. It
says so through logging (ark.logfile), so errwatch sees it: a WARNING at the
first failure of a streak, INFO at each failed retry. That record is logged
after the handler's own handle() has returned and released its lock - logged
from inside, it would re-enter this handler. The service is the only writer: ARK_LOG_FILE is set inside
its own process (boot_stages._stage_bootstrap), and the command-line entry
(__main__.main) sets up logging before it reads .env, so a hand-run command
never opens relay.log for writing.
"""
from __future__ import annotations

import copy
import fnmatch
import json
import logging.handlers
import os
import re
import shutil
import sqlite3
import stat
import tempfile
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from ark_relay.core.config import SERVER_TZ, atomic_write_text

_log_logfile = logging.getLogger("ark.logfile")

MAX_BYTES = 16 * 1024 * 1024
BACKUPS = 3
RETRY_SECONDS = 300.0


class RelayLogHandler(logging.handlers.RotatingFileHandler):
    """RotatingFileHandler that never loses a record to a failed rotation (see the module docstring)."""

    def __init__(self, filename, max_bytes: int = MAX_BYTES, backups: int = BACKUPS) -> None:
        super().__init__(filename, maxBytes=max_bytes, backupCount=backups, encoding="utf-8")
        self._retry_at = 0.0
        self._path = os.fspath(filename)
        self._failing = False                 # inside a streak of failed rotations
        self._pending: "tuple[int, str] | None" = None   # (level, message) to log after handle()
        self._reporting = False
        self._pending_lock = threading.Lock()

    def handle(self, record):
        rv = super().handle(record)
        if self._pending is not None and not self._reporting:
            with self._pending_lock:
                pending, self._pending = self._pending, None
            if pending is not None:
                self._reporting = True
                try:
                    _log_logfile.log(*pending)
                finally:
                    self._reporting = False
        return rv

    def shouldRollover(self, record) -> bool:  # noqa: N802 - logging's name
        if self._retry_at and time.monotonic() < self._retry_at:
            return False
        return bool(super().shouldRollover(record))

    def _roll(self) -> None:
        """RotatingFileHandler.doRollover with the steps reordered so a refused
        rename of relay.log moves nothing.
        """
        if self.stream:
            self.stream.close()
            self.stream = None
        if self.backupCount > 0:
            base = self.baseFilename
            hold = base + self.HOLD
            if os.path.exists(hold):
                # A rotation interrupted between its steps (the service killed):
                # finish it before starting this one, so the held lines are kept.
                self._shift_in(hold)
            # self.rotate is the stdlib's hook for the rename (a test makes it refuse).
            self.rotate(base, hold)
            if os.path.exists(hold):
                try:
                    self._shift_in(hold)
                except OSError:
                    os.replace(hold, base)
                    raise
        if not self.delay:
            self.stream = self._open()

    HOLD = ".rotating"

    def _shift_in(self, hold: str) -> None:
        """.N-1 -> .N down to .1 -> .2, then `hold` -> .1."""
        base = self.baseFilename
        for i in range(self.backupCount - 1, 0, -1):
            src, dst = f"{base}.{i}", f"{base}.{i + 1}"
            if os.path.exists(src):
                os.replace(src, dst)
        os.replace(hold, f"{base}.1")

    def doRollover(self) -> None:  # noqa: N802 - logging's name
        try:
            self._roll()
        except OSError as exc:
            self._retry_at = time.monotonic() + RETRY_SECONDS
            if self.stream is None:
                self.stream = open(self._path, "a", encoding="utf-8")
            # Logged by handle() once this record is written (see the module
            # docstring): the group hears it once per streak, not every retry.
            if not self._failing:
                self._failing = True
                self._pending = (logging.WARNING,
                                 f"relay.log 轮转没成（{exc}），接着写在原文件里，"
                                 f"{RETRY_SECONDS / 60:.0f} 分钟后再试；一直不成的话它会一直变大")
            else:
                self._pending = (logging.INFO, f"relay.log 轮转还是没成（{exc}），"
                                               f"{RETRY_SECONDS / 60:.0f} 分钟后再试")
        else:
            self._retry_at = 0.0
            self._failing = False


def tail_bytes(path, nbytes: int) -> "tuple[bytes, bool]":
    """The last `nbytes` of the log at `path`, reaching into `<path>.1` when the
    current file holds fewer (it was rotated recently).

    Returns (data, cut): `cut` is True when older bytes exist before `data`, so
    its first line may be partial. Raises OSError when the current file cannot
    be read, as open() would; a missing or unreadable `<path>.1` is no older part.
    """
    p = Path(path)
    with p.open("rb") as fh:
        fh.seek(0, 2)
        size = fh.tell()
        start = max(0, size - nbytes)
        fh.seek(start)
        data = fh.read()
    if start > 0:
        return data, True
    need = nbytes - len(data)
    try:
        with Path(f"{p}.1").open("rb") as fh:
            fh.seek(0, 2)
            osize = fh.tell()
            ostart = max(0, osize - need)
            fh.seek(ostart)
            older = fh.read()
    except OSError:
        return data, False
    if older and not older.endswith(b"\n"):
        older += b"\n"
    return older + data, ostart > 0


_log_techlog = logging.getLogger("ark.techlog")

RED = "🔴"
DONE = "✅"
RED_LINE = re.compile(r"^🔴 (R-\d{8}-\d{4}-\d+) (.*)$")
DONE_LINE = re.compile(r"^✅ (R-\d{8}-\d{4}-\d+) 已处理（(.+?)）")


def _tmp_roots() -> set[Path]:
    """收集当前进程可能使用的临时目录根（解析符号链接），防止将临时根目录直接作 state_dir 时越界写 $TMPDIR/tech。"""
    roots: set[Path] = set()
    candidates = [
        tempfile.gettempdir(),
        os.environ.get("TMPDIR", ""),
        os.environ.get("TEMP", ""),
        os.environ.get("TMP", ""),
        "/tmp",
    ]
    for raw in candidates:
        if not raw:
            continue
        try:
            roots.add(Path(raw).resolve())
        except OSError:
            pass
    return roots


def tech_dir(state_dir: "Path | str | None" = None) -> Path:
    """<state dir>/../tech - next to state/ and relay.log on the machine.

    当 state_dir 本身就是系统临时目录根或其一级子目录（如单测直接把 mkdtemp() 根目录当作 state_dir）时，
    落到 <state dir>/tech，杜绝越界污染 $TMPDIR/tech。
    """
    base = Path(state_dir or os.environ.get("ARK_STATE_DIR", "./ark-state")).resolve()
    roots = _tmp_roots()
    if base in roots or base.parent in roots:
        return base / "tech"
    return base.parent / "tech"


def path_for(day: str, state_dir=None) -> Path:
    return tech_dir(state_dir) / f"{day}.md"


def append(day: str, heading: str, text: str, *, state_dir=None, now: "datetime | None" = None) -> bool:
    """Append one section to the day's file. False (and a log line) when it cannot be written."""
    text = (text or "").strip()
    if not text:
        return True
    at = (now or datetime.now(tz=SERVER_TZ)).strftime("%H:%M")
    try:
        p = path_for(day, state_dir)
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "a", encoding="utf-8") as fh:
            fh.write(f"\n## {at} {heading}\n{text}\n")
        return True
    except OSError as exc:
        _log_techlog.warning("技术日志写不进 %s：%s", day, type(exc).__name__)
        return False


_ids = threading.Lock()


def add_red(day: str, heading: str, texts: "list[str]", *, state_dir=None,
            now: "datetime | None" = None) -> list[str]:
    """Append one section of red items, each with an id not used yet.

    Numbering from 1 on every call would write the same id twice for two calls in
    the same minute, and one `handled` would clear both; this continues after the
    highest number already written for that minute. Returns the ids written ([]
    when nothing was written)."""
    at = now or datetime.now(tz=SERVER_TZ)
    texts = [" ".join(str(t).split())[:400] for t in texts if str(t).strip()]
    if not texts:
        return []
    stamp = at.strftime("%Y%m%d-%H%M")
    with _ids:
        old = ""
        at_day = at.strftime("%Y-%m-%d")
        prev_day = (at - timedelta(days=1)).strftime("%Y-%m-%d")
        for d in dict.fromkeys((day, at_day, prev_day)):
            try:
                old += path_for(d, state_dir).read_text(encoding="utf-8", errors="replace") + "\n"
            except OSError:
                pass
        used = [int(m.group(1)) for m in re.finditer(rf"^{RED} R-{stamp}-(\d+) ", old, re.M)]
        start = max(used, default=0)
        lines = [f"{RED} R-{stamp}-{start + i} {t}" for i, t in enumerate(texts, 1)]
        if not append(day, heading, "\n".join(lines), state_dir=state_dir, now=at):
            return []
    return [ln.split(" ", 2)[1] for ln in lines]


SELF_HEAL = "自愈待查"


def self_heal(where: str, why: str, *, state_dir=None, now: "datetime | None" = None) -> list[str]:
    """One red item for a fault that fixed itself and so stayed out of the group."""
    at = now or datetime.now(tz=SERVER_TZ)
    return add_red(at.strftime("%Y-%m-%d"), SELF_HEAL, [f"{SELF_HEAL}：{where}：{why or '没记下原因'}"],
                   state_dir=state_dir, now=at)


def unhandled(text: str) -> list[tuple[str, str]]:
    """(id, text) of every red item in `text` without a handled line for it."""
    reds: dict[str, str] = {}
    done: set[str] = set()
    for line in text.splitlines():
        if m := RED_LINE.match(line.strip()):
            reds.setdefault(m.group(1), m.group(2))
        elif m := DONE_LINE.match(line.strip()):
            done.add(m.group(1))
    return [(i, t) for i, t in reds.items() if i not in done]


def handled_line(item_id: str, commit: str) -> str:
    return f"{DONE} {item_id} 已处理（{commit}）"


log = logging.getLogger("ark.statestore")

FILE = "state.json"
DB_FILE = "state.db"
JSON_BACKUP_FILE = "state.json.pre-wal.bak"
MIRROR_REV_KEY = "_db_mirror_rev"
STRAY_TMP_AGE_S = 24 * 3600
SECTIONS = ("marks", "modes", "weekly", "versions", "updates", "queues")
# SQLite WAL 事务配置（单文件并发读写、避免 Windows WinError 32 锁冲突、断电不丢已提交状态）
WAL_BUSY_TIMEOUT_MS = 5000
# 证据目录默认轮转上限：保留 14 天、总容量不超过 2 GiB（根治游戏机 6.72 GB 证据无限增长）
EVIDENCE_MAX_DAYS = 14
EVIDENCE_MAX_BYTES = 2 * 1024 ** 3
_EVIDENCE_PROTECTED_FILES = frozenset({"index.jsonl", "gofile.json"})


class StateCorruptError(sqlite3.DatabaseError, OSError):
    """状态数据库或旧状态文件已损坏时的 fail-closed 异常：拒绝按空返回或覆写清盘。"""

# The field table: section -> {key (may contain a * wildcard): description}.
# Changing this changes the contract - change docs/STATE-MODEL.md along with it.
FIELDS: dict[str, dict[str, str]] = {
    "weekly": {
        "annihilation": "剿灭：{done_week, restore_to}",
        "garden": "周常乐园：{done_week}",
        "boss": "周本：{index, name, done_week}",
    },
    "marks": {
        "report:*": "某天日报已发（值=时刻）",
        "interim:*": "某天临时日报覆盖到第几条记录",
        "techlog:*": "某天日报的技术部分哪几段已写进技术日志（值=标题列表；report.write_daily_techlog）",
        "banner:*": "某个卡池的开服播报已发（键=游戏+开始时刻）",
        "ak_activity:*": "某个明日方舟活动开启提醒已发（键=活动唯一标识）",
        "alerted:*": "某天已经告警过的事（键=日期，值=告警标识列表）",
        "noted:*": "某天已经记进日报的不关机原因（10-10 23:22 起不再写，旧的留着无害）",
        "handled_boot": "这次开机里中继看到运行记录落账：{boot, at}（重启后同一次开机接着判关机；shutdown.note_handled）",
        "relay_poweroff": "中继自己发出关机命令的时刻（看门服务代发停止前状态时据此认出是中继自己关的机；取消倒计时清掉；shutdown.relay_poweroff_recorded）",
        "relay_poweroff_why": "中继自己关机的原因：{why, shift, due, finished, at}（哪一班、几点跑完；最后一跳心跳带给 App；取消倒计时清掉；shutdown.poweroff_note）",
        "shutdown_forfeit": "哪一班不再自动关机：{shift, why, at}（只在本班关机倒计时被 1075 人工取消、或发出 10 分钟没关下去时写入：shutdown._give_up_poweroff；补跑、游戏更新只暂缓关机不写；下一班照常关机）",
        "shiftcheck_shift": "收工体检查过的最后一班的排期时刻（每班只查一次，中继重启后不重查；shiftcheck.maybe_run）",
    },
    "modes": {
        "skip_next_shutdown": "「下次跑完不关机」标记还没用上（一次性，人按的；下一趟早班/晚班跑完时用掉）",
        "shutdown_skipped": "哪一次关机机会已经跳过（机会标识；调试模式、倒计时里按的、用掉的「下次跑完不关机」或故障留机锁写的；手动关调试模式只清调试模式自己写的那条，其余的留着）",
        "debug_until": "调试模式到什么时候（YYYY-MM-DD HH:MM）",
        "alarm_hold": "故障留机锁：{until, boot, reason, created_at, at, boot_at}（本班有未修完群报警时挂起，防机器自动/提前关机）",
        "alarm_hold_cleared_at": "最近一次解锁故障留机锁的北京时间高水位（ISO +08:00，防迟到外部留机指令僵尸复锁）",
        "maa_fight_restore_after": "临时关闭明日方舟理智作战的截止北京日期（YYYY-MM-DD）；次日开机或循环自动开回 Task.IfFight=true 后清掉",
        "hardlock": "硬锁（features/hardlock.py）：{since, file}；见过一次 HARDLOCK.json 就记下，删文件不解锁，只有带合格 release 的锁文件才解除",
        "hardlock_wechat": "微信推送硬锁（features/hardlock.py KINDS[\"wechat\"]）：{since, file}；见过一次 HARDLOCK_WECHAT.json 就记下，规矩同上",
    },
    "versions": {
        "announced_notes": "上一条「已更新」推送的说明原文（一模一样就不再推）",
        "okww": "上次贴补丁时 OK-WW 的版本",
        "maaend": "上次预更新确认过的 MaaEnd 版本",
        "code": "本机中继代码版本",
        "announced": "已经播报过更新的那个版本，避免重复推送",
        "scoreboard": "每个代码版本跑过几趟、失败几趟（日报末尾那一行的来源）",
    },
    "updates": {
        "preupdate": "预更新今天跑过没有：{day, at, clean}",
        "gameupdate": "游戏客户端更新这次开机跑过没有：{boot, at}",
        "gameupdate_pending": "待更新登记：{游戏: 为什么}",
        "gameupdate_off": "游戏更新总开关（真=整套不动）",
        "arknights_client": "记下的明日方舟客户端版本：{version, at}",
        "arknights_prewarmed": "装完后进游戏到过登录界面的明日方舟版本：{version, at}",
        "queue_skips": "今天在队列里跳过的队列项（为更新、按队列指令，sources 记着谁要跳），记着原运行日，一项一条",
        "maintenance_windows": "今天各游戏的停服维护时段：{游戏: {start,end,why}}",
        "ak_activity_stages": "从 StageActivityV2.json 记下的近期明日方舟活动关卡及结束时刻（{stage: {name, end}}），用于活动表轮换后仍识别过期活动关并自动切回 1-7",
        "stagegate_skips": "关卡门为 MAA 走不到的关卡从队列里拿掉、还没放回的记录，列表（stagegate.py）",
        "stagegate_dues": "关卡门最近几天每一班查过的结论：{日期: {队列/HH:MM: {verdict, stage, why, pulled, others}}}",
        "essence_filler_pending": "基质刷取目标都齐了、等没有任务在跑时切成刷垫子的那趟记录：{run_id, day, at, sanity_left}（essence.on_record 写，essence.step 切完或切不成清掉）",
        "essence_filler_done_for": "上一趟已经处理过切刷垫子的运行标识（同一趟记录重新记账时不再切；essence.step）",
        "protocol_space_guard": "MaaEnd 母本当前启用的理智任务开关记录：{active: [...]}（用于发现「设置脚本」意外取消协议空间勾选并自动恢复）",
        # Leftovers only: nothing writes these any more, and since 840c3f4c nothing
        # switches their tasks back on or drops them either (machine check #63 reads them).
        "maaend_disabled_1_5_3": "旧记录：9 月初为 1.5.3 关掉的 MaaEnd 任务 {disabled 或 tasks, since}；开机开回那一步 10-13 已删，留下的不动",
        "maaend_reenable_next_boot": "旧记录：补跑时关掉的 MaaEnd 任务 {tasks}；开机开回那一步 10-13 已删，留下的不动",
        "maaend_disabled_spmed": "旧记录：9 月初关掉的应急理智加强剂 {tasks, since}；开机开回那一步 10-13 已删，留下的不动",
    },
    "queues": {
        "echo_farm": "正在刷的声骸 boss：{boss, name, weekly, until, started, started_s（到秒）, saved, restarts, restarted；按主词条刷时还有 target_stat, target_set, target_count 和 tick 写的 已出, 总捡, 未读出, 参考剩余分钟}",
        "pending": "还没推出去的失败告警：{脚本|账号: 记录}",
        "phone_seen": "手机指令去重用的消息 id 列表",
        "phone_order": "手机配置类指令各目标键已执行的最新发出时刻（毫秒），防止跨通道或重启后旧指令覆写新设置",
        "phone_mark": "手机信箱读到的最新 ntfy 时间（unix 秒），下次开机据此算读不到的时段",
        "phone_blind": "手机信箱读不到的时段（关机超过 ntfy 12 小时缓存）：[{from, to, boot}]，最多留 10 段",
        "inbox_version": "待办清单处理到哪一版",
        "skip_restore": "跳过模式停用了哪个队列，用于过后恢复（一个队列存一条，两个以上存列表）",
        "skip_day:*": "某天要跳过哪个队列（值=队列名；两个以上是队列名列表）",
        "skip_done:*": "某天跳过后已恢复的队列（队列名列表），漏跑和超时检查据此不把那天那趟算漏跑",
        "channels_down": "哪些推送渠道正挂着，避免每次重启都重报一遍",
        "given_up": "连续处理失败、先不记账的运行记录：{运行标识: {code, at}}，代码版本变了（部署）再试一轮（engine.tick）",
    },
}

# Old file -> (section, key, how to read). How: json = the whole file is JSON;
# text = plain text, stripped.
# Wildcard migration: filename pattern -> (section, key template, how to read).
# Whatever `*` captures is filled into the {} of the key template.
LEGACY_GLOB = {
    "report-*.sent": ("marks", "report:{}", "flag"),
    "interim-*.sent": ("marks", "interim:{}", "text"),
    "banner-*.sent": ("marks", "banner:{}", "flag"),
    "alerted-*.json": ("marks", "alerted:{}", "json"),
    "skip-*.flag": ("queues", "skip_day:{}", "text"),
}

LEGACY = {
    "annihilation.json": ("weekly", "annihilation", "json"),
    "pending.json": ("queues", "pending", "json"),
    "skip-next-shutdown.flag": ("modes", "skip_next_shutdown", "flag"),
    "preupdate.json": ("updates", "preupdate", "json"),
    "gameupdate.json": ("updates", "gameupdate", "json"),
    "gameupdate-pending.json": ("updates", "gameupdate_pending", "json"),
    "gameupdate-off.flag": ("updates", "gameupdate_off", "flag"),
    "arknights-client.json": ("updates", "arknights_client", "json"),
    "queue-skips.json": ("updates", "queue_skips", "json"),
    "maaend-disabled-for-1.5.3.json": ("updates", "maaend_disabled_1_5_3", "json"),
    "maaend-reenable-next-boot.json": ("updates", "maaend_reenable_next_boot", "json"),
    "maaend-disabled-spmed.json": ("updates", "maaend_disabled_spmed", "json"),
    "channels-down.json": ("queues", "channels_down", "json"),
    "phone-seen.json": ("queues", "phone_seen", "json"),
    "inbox-version.txt": ("queues", "inbox_version", "text"),
    "skip-restore.json": ("queues", "skip_restore", "json"),
    "maintenance-today.json": ("updates", "maintenance_windows", "json"),
    "shutdown-skipped.txt": ("modes", "shutdown_skipped", "text"),
    "garden.json": ("weekly", "garden", "json"),
    "weeklyboss.json": ("weekly", "boss", "json"),
    "okww-version.txt": ("versions", "okww", "text"),
    "code-version.txt": ("versions", "code", "text"),
    "announced-version.txt": ("versions", "announced", "text"),
    "maaend-version.txt": ("versions", "maaend", "text"),
    "debug-until.txt": ("modes", "debug_until", "text"),
}


def _read_legacy(f: Path, how: str):
    """Read an old file into a value per `how`. Returns None if unreadable (the caller skips it)."""
    try:
        raw = f.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        log.warning("旧状态文件 %s 读不出来，跳过", f.name)
        return None
    if how == "json":
        try:
            return json.loads(raw)
        except ValueError:
            log.warning("旧状态文件 %s 不是 JSON，跳过", f.name)
            return None
    if how == "flag":
        return True         # the file existing is itself the value
    return raw.strip()


def _registered(section: str, key: str) -> bool:
    return any(fnmatch.fnmatchcase(key, pat) for pat in FIELDS.get(section, {}))


# Directories whose old files this process has already swept. The sweep runs
# once per process, not only when state.json is missing: old files can sit next
# to an existing state.json, and an unmigrated `report-*.sent` would make
# yesterday's daily report count as unsent and go out again.
_SWEPT: set = set()

# Unreadable state.json files already said and copied aside: path -> the mtime
# that was. A StateStore is built fresh at most call sites (phone state, notify,
# inbox ...), so an instance cache alone would say it on every read; module-level,
# like _SWEPT. Dropped once the file reads again.
_CORRUPT_SAID: dict[str, float] = {}

# The last state.json content this process read or wrote, per path: what a plain read
# answers with while the file refuses to be read (a Windows lock), for the StateStore
# built fresh at most call sites as for the long-lived ones. Never written to disk
# from here: a write reads the file itself (_load fresh).
_LAST_GOOD: dict[str, dict] = {}
# Every write this process made, per file: a cached copy read before another
# instance's write is stale even when the file's mtime reads the same (two writes
# inside the clock's resolution, or a clock step back). _load serves its cache only
# when no write came in between (清单-1108 A-07).
_WRITE_SEQ: dict[str, int] = {}

UNREAD_RETRY_S = 45
UNREAD_WARN_S = 600
# path -> [time.monotonic() of the first refusal of the current run, its WARNING sent].
_UNREAD: dict[str, list] = {}


def _refused(path: Path, exc: OSError) -> None:
    """A read of `path` was refused for good this time: start or go on with its run of
    refusals; one INFO line when the run starts, one WARNING once it lasts UNREAD_WARN_S."""
    now = time.monotonic()
    run = _UNREAD.get(str(path))
    if run is None:
        run = _UNREAD[str(path)] = [now, False]
        log.info("%s 这次读不出来（%s），先用上次读到的；读回来之前写不进去，每 %d 秒再读一次",
                 path.name, type(exc).__name__, UNREAD_RETRY_S)
    if not run[1] and now - run[0] >= UNREAD_WARN_S:
        run[1] = True
        log.warning("中继自己的状态文件 %s 已经 %d 分钟读不出来（%s: %s）。这期间只能用上次读到的内容，"
                    "要写进去的报警记号、运行记录和手机指令都写不进去；读回来后自动接着用",
                    path.name, int((now - run[0]) // 60), type(exc).__name__, exc)


def _read_back(path: Path) -> None:
    """状态文件/数据库重新可读：结束本轮拒读计时并记一条 INFO 日志。"""
    p = Path(path)
    run = None
    for cand in (p, p.with_name(DB_FILE), p.with_name(FILE)):
        got = _UNREAD.pop(str(cand), None)
        if got is not None and run is None:
            run = got
    if run is not None:
        log.info("%s 读回来了（读不出来持续了约 %d 分钟%s）", p.name,
                 int((time.monotonic() - run[0]) // 60), "，之前已报过一条「读不出来」" if run[1] else "")


def refused_since(path: Path) -> "float | None":
    """返回该状态目录当前连续拒读开始的单调时钟秒数；正常可读时返回 None（engine.next_deadline 使用）。"""
    p = Path(path)
    for cand in (p, p.with_name(DB_FILE), p.with_name(FILE)):
        run = _UNREAD.get(str(cand))
        if run is not None:
            return run[0]
    return None


def set_aside(path: Path, mtime: float, said: "dict[str, float] | None" = None) -> "str | None":
    """Copy an unreadable state file aside as <name>.corrupt-<mtime> before anything
    overwrites it; the one line saying where it went (for the caller's log line), or
    None when this mtime of it was set aside already (`said`, default _CORRUPT_SAID:
    path -> mtime; the caller drops the path once the file reads again)."""
    said = _CORRUPT_SAID if said is None else said
    if said.get(str(path)) == mtime:
        return None
    said[str(path)] = mtime
    copy = path.with_name(f"{path.name}.corrupt-{datetime.fromtimestamp(mtime):%Y%m%d-%H%M%S}")
    try:
        shutil.copy2(path, copy)
        return f"旧内容已另存为 {copy.name}"
    except OSError as exc:
        return f"旧内容没能另存（{type(exc).__name__}），下一次写入会把它盖掉"


# A Windows lock on a state file is waited out this long before a read or write of it
# is given up (seconds between tries): an antivirus scan or backup tool holding the
# file open makes os.replace fail with ERROR_ACCESS_DENIED (5) or
# ERROR_SHARING_VIOLATION (32), which Python raises as PermissionError, for a moment.
LOCK_WAITS = (0.05, 0.15, 0.3)
_LOCK_WINERRORS = (5, 32, 33)


def locked(exc: OSError) -> bool:
    """`exc` is how Windows refuses a file another handle holds open."""
    return isinstance(exc, PermissionError) or getattr(exc, "winerror", None) in _LOCK_WINERRORS


def write_waiting(path: Path, text: str, write=None, waits=None) -> None:
    """write(path, text) (default: this module's atomic_write_text, looked up at call
    time, as tests replace it), tried again after each of `waits` (default LOCK_WAITS)
    while the file is locked (locked()); raises the last OSError when it never gets
    through, or at once for any other OSError."""
    write = write or atomic_write_text
    for wait in (*(LOCK_WAITS if waits is None else waits), None):
        try:
            write(path, text)
            return
        except OSError as exc:
            if wait is None or not locked(exc):
                raise
            time.sleep(wait)

# Held around every load-modify-write of state.json. The phone listen thread
# (queues.phone_seen, modes.* from live commands) and the engine thread write the
# same file through StateStore instances of their own; without one lock for the
# process, the slower writer overwrote the other's key with the copy it had read.
# Re-entrant: _sweep_legacy runs inside __init__, which a caller may reach while
# holding it.
_WRITE_LOCK = threading.RLock()
_WRITE_DEPTH = threading.local()


def in_store_write() -> bool:
    """Whether the current thread is inside a StateStore write lock."""
    return getattr(_WRITE_DEPTH, "n", 0) > 0


# 记录本进程已完成建表与 WAL 校验的数据库路径，读连接可免去重复切 WAL 的写锁竞争
_DB_INITIALIZED: set[str] = set()


def _is_sqlite_lock_error(exc: BaseException) -> bool:
    """判断 SQLite OperationalError 是否属于并发锁忙或暂时打不开（区别于真正的库损坏）。"""
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    msg = str(exc).lower()
    return any(tok in msg for tok in ("locked", "busy", "unable to open"))


def _is_sqlite_readonly_error(exc: BaseException) -> bool:
    """判断 SQLite OperationalError 是否属于只读目录/只读文件权限受限（绝非数据库损坏）。"""
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    msg = str(exc).lower()
    return any(tok in msg for tok in ("readonly", "read-only"))


def _wal_has_data(db_path: Path) -> bool:
    """判断 state.db 旁边是否存在非空 -wal 文件（有未合并进主库的 WAL 事务帧）。"""
    wal_path = db_path.with_name(db_path.name + "-wal")
    try:
        return wal_path.is_file() and wal_path.stat().st_size > 0
    except OSError:
        return False


def _open_conn(db_path: Path, *, init: bool = False) -> sqlite3.Connection:
    """打开单文件 SQLite WAL 连接，强制配置 WAL 模式、5 秒忙等和 FULL 落盘同步。"""
    conn = sqlite3.connect(
        str(db_path),
        timeout=WAL_BUSY_TIMEOUT_MS / 1000.0,
        isolation_level=None,
        check_same_thread=False,
    )
    try:
        conn.execute(f"PRAGMA busy_timeout={WAL_BUSY_TIMEOUT_MS}")
        conn.execute("PRAGMA synchronous=FULL")
        key = str(db_path)
        if init:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS kv ("
                "  section TEXT NOT NULL,"
                "  key TEXT NOT NULL,"
                "  value TEXT NOT NULL,"
                "  updated_at TEXT NOT NULL,"
                "  PRIMARY KEY (section, key)"
                ")"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS meta ("
                "  k TEXT PRIMARY KEY,"
                "  v TEXT NOT NULL"
                ")"
            )
            _DB_INITIALIZED.add(key)
        elif key not in _DB_INITIALIZED:
            row = conn.execute("PRAGMA journal_mode").fetchone()
            if row and str(row[0]).lower() == "wal":
                _DB_INITIALIZED.add(key)
            else:
                conn.execute("PRAGMA journal_mode=WAL")
                _DB_INITIALIZED.add(key)
    except BaseException:
        conn.close()
        raise
    return conn


def _open_conn_readonly(db_path: Path, *, immutable: bool = False) -> sqlite3.Connection:
    """以 SQLite URI 纯只读打开 state.db（immutable=True 时绝不建 -shm/-wal，零写盘）。"""
    resolved = db_path.resolve()
    suffix = "?mode=ro&immutable=1" if immutable else "?mode=ro"
    conn = sqlite3.connect(
        resolved.as_uri() + suffix,
        uri=True,
        timeout=WAL_BUSY_TIMEOUT_MS / 1000.0,
        isolation_level=None,
        check_same_thread=False,
    )
    try:
        conn.execute(f"PRAGMA busy_timeout={WAL_BUSY_TIMEOUT_MS}")
    except BaseException:
        conn.close()
        raise
    return conn


def _read_kv_via_temp_snapshot(db_path: Path) -> dict:
    """将 state.db 与非空 -wal 复制到系统临时目录读取最新 WAL 合并态（对原 state_dir 零写盘）。"""
    with tempfile.TemporaryDirectory(prefix="ark-ro-snap-") as td:
        td_path = Path(td)
        tmp_db = td_path / db_path.name
        shutil.copyfile(db_path, tmp_db)
        wal_src = db_path.with_name(db_path.name + "-wal")
        if wal_src.is_file():
            shutil.copyfile(wal_src, td_path / wal_src.name)
        tmp_conn = sqlite3.connect(
            str(tmp_db),
            timeout=WAL_BUSY_TIMEOUT_MS / 1000.0,
            isolation_level=None,
            check_same_thread=False,
        )
        try:
            tmp_conn.execute(f"PRAGMA busy_timeout={WAL_BUSY_TIMEOUT_MS}")
            return _read_kv(tmp_conn)
        finally:
            tmp_conn.close()


def _read_kv_readonly(db_path: Path) -> dict:
    """对 state.db 执行真正零写盘的只读查询（覆盖可写目录与 chmod 555 只读目录）。

    1. 若旁边没有非空 -wal 文件：直接用 `?mode=ro&immutable=1` 打开并执行 SELECT，
       在可写目录也 100% 不生成 -shm/-wal 副文件，在 chmod 555 目录也绝不报 readonly 错。
    2. 若存在非空 -wal 且已有 -shm（活跃写入者打开中）：先用 `?mode=ro` 挂载现有 -shm 读最新提交，
       若遇只读目录权限受限再走临时目录快照合并读取（仍不碰原 state_dir）。
    3. 若存在非空 -wal 但没有 -shm：直接走临时目录快照合并读取，避免 SQLite 在原目录顺手建出 -shm；
       若复制快照本身遇权限/IO 失败，再回退到 `?mode=ro&immutable=1` 读主库。
    """
    if not _wal_has_data(db_path):
        conn = _open_conn_readonly(db_path, immutable=True)
        try:
            return _read_kv(conn)
        finally:
            conn.close()

    shm_path = db_path.with_name(db_path.name + "-shm")
    if shm_path.exists():
        conn = None
        try:
            conn = _open_conn_readonly(db_path, immutable=False)
            return _read_kv(conn)
        except sqlite3.OperationalError as exc:
            if not (_is_sqlite_readonly_error(exc) or "unable to open" in str(exc).lower()):
                raise
        finally:
            if conn is not None:
                conn.close()

    try:
        return _read_kv_via_temp_snapshot(db_path)
    except OSError:
        conn = _open_conn_readonly(db_path, immutable=True)
        try:
            return _read_kv(conn)
        finally:
            conn.close()


def _read_kv(conn: sqlite3.Connection) -> dict:
    """从已打开的 SQLite 连接读取全量分区键值并反序列化 JSON；任意行损坏直接抛异常。"""
    data: dict = {sec: {} for sec in SECTIONS}
    for sec, key, raw_val in conn.execute("SELECT section, key, value FROM kv"):
        val = json.loads(raw_val)
        if sec in data:
            data[sec][key] = val
    return data


def _normalize_sections(raw: dict) -> dict:
    """规范化提取全部 6 个正式分区字典，忽略顶层元数据标记键（如 _db_mirror_rev）。"""
    return {sec: raw[sec] if isinstance(raw.get(sec), dict) else {} for sec in SECTIONS}


def _canonical_sections_json(data: dict) -> str:
    """将 6 分区状态序列化为与键序/缩进无关的紧凑 JSON，用于主库三方对账基线存档。"""
    return json.dumps(_normalize_sections(data), ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _serialize_mirror_json(data: dict, *, rev: int | None = None) -> str:
    """将状态表序列化为只读兼容快照 state.json（附带单调写入代次 _db_mirror_rev 供回退对账）。"""
    payload: dict = {}
    if rev is not None and rev > 0:
        payload[MIRROR_REV_KEY] = int(rev)
    for sec in SECTIONS:
        payload[sec] = data[sec] if isinstance(data.get(sec), dict) else {}
    return json.dumps(payload, ensure_ascii=False, indent=1)


def _read_meta_int(conn: sqlite3.Connection, key: str) -> int:
    """从 meta 表读取整数代次；缺失或非数字返回 0。"""
    try:
        row = conn.execute("SELECT v FROM meta WHERE k=?", (key,)).fetchone()
        return int(row[0]) if row and row[0] is not None else 0
    except (sqlite3.Error, ValueError, TypeError):
        return 0


def _bump_mirror_rev(conn: sqlite3.Connection) -> int:
    """在当前 SQLite 写事务内单调递增写入代次 mirror_rev 并返回新代次。"""
    rev = _read_meta_int(conn, "mirror_rev") + 1
    conn.execute("INSERT OR REPLACE INTO meta(k, v) VALUES ('mirror_rev', ?)", (str(rev),))
    return rev


def _record_mirror_exported(conn: sqlite3.Connection, rev: int, data: dict) -> None:
    """记录最近一次成功导出到 state.json 的写入代次与 6 分区基线快照（三方对账唯一基线）。"""
    conn.execute("INSERT OR REPLACE INTO meta(k, v) VALUES ('mirror_exported_rev', ?)", (str(int(rev)),))
    conn.execute(
        "INSERT OR REPLACE INTO meta(k, v) VALUES ('mirror_exported_json', ?)",
        (_canonical_sections_json(data),),
    )


def _read_mirror_baseline(conn: sqlite3.Connection) -> tuple[int, int, dict | None]:
    """读取主库代次 mirror_rev、最近成功导出代次 mirror_exported_rev 及导出基线 6 分区。

    有效基线要求同时具备正整数导出代次（mirror_exported_rev > 0）与合法的 6 分区字典；
    任一项缺失、损坏或类型异常均返回 base_sections=None，由对账层走 fail-safe 主库优先。
    """
    db_rev = _read_meta_int(conn, "mirror_rev")
    exp_rev = _read_meta_int(conn, "mirror_exported_rev")
    if exp_rev <= 0:
        return db_rev, exp_rev, None
    base_sections: dict | None = None
    try:
        row = conn.execute("SELECT v FROM meta WHERE k='mirror_exported_json'").fetchone()
        if row and row[0]:
            loaded = json.loads(str(row[0]))
            if (
                isinstance(loaded, dict)
                and set(loaded.keys()) == set(SECTIONS)
                and all(isinstance(loaded[k], dict) for k in SECTIONS)
            ):
                base_sections = _normalize_sections(loaded)
    except (sqlite3.Error, ValueError):
        base_sections = None
    return db_rev, exp_rev, base_sections


def _union_list(old_val, new_val) -> list:
    """合并去重列表（保持原顺序），确保回退再升级不丢 phone_seen / alerted:* 记号。"""
    out: list = []
    for src in (old_val, new_val):
        if isinstance(src, list):
            for item in src:
                if item not in out:
                    out.append(item)
    return out


def _merge_rollback_state(db_data: dict, json_data: dict) -> dict:
    """将回退旧版期间更新的 state.json 安全合并入 state.db：以新版 state.json 为主，并集保留去重记号。"""
    merged: dict = {}
    for sec in SECTIONS:
        raw_sec = json_data.get(sec)
        merged[sec] = copy.deepcopy(raw_sec) if isinstance(raw_sec, dict) else {}
    # 手机已处理指令名单（phone_seen）与按日已告警记号（alerted:*）取并集，防双边漏记或重放
    db_q = db_data.get("queues") or {}
    if isinstance(db_q.get("phone_seen"), list) or isinstance(merged["queues"].get("phone_seen"), list):
        merged["queues"]["phone_seen"] = _union_list(db_q.get("phone_seen"), merged["queues"].get("phone_seen"))
    db_m = db_data.get("marks") or {}
    for k, old_v in db_m.items():
        if str(k).startswith("alerted:") and isinstance(old_v, list):
            merged["marks"][k] = _union_list(old_v, merged["marks"].get(k))
    return merged


def _now_iso() -> str:
    """返回带年份与时区的完整 ISO-8601 北京时间戳。"""
    return datetime.now(tz=SERVER_TZ).isoformat(timespec="seconds")


class StateStore:
    """单一 SQLite WAL 状态与锁引擎（<state_dir>/state.db）。

    对外 100% 保持既有 API（section/get/set/update/pop/atomic），首次启动自动平滑迁移
    既有 state.json（保留 state.json.pre-wal.bak 备份不丢旧数据）及更早的单文件遗留标记；
    支持回退旧版后再升级的安全重迁（D-31）及 `read_only=True` 纯只读巡检（零写盘）；
    遇到损坏数据库或损坏旧 state.json 一律 fail-closed（另存 .corrupt 并显式报错，绝不按空覆写清盘）。
    """

    _seq = -1           # 上次读到的写入序号，便于同进程缓存一致性追踪

    def __init__(self, state_dir: Path, *, read_only: bool = False):
        self.dir = Path(state_dir)
        self.db_path = self.dir / DB_FILE
        self.json_path = self.dir / FILE
        # self.path 指向权威主库 state.db（refused_since 同时兼容传 state.db 或 state.json）
        self.path = self.db_path
        self._read_only = bool(read_only)
        self._data: dict | None = None
        self._mtime = -1.0
        if not self._read_only and str(self.dir) not in _SWEPT:
            _SWEPT.add(str(self.dir))
            try:
                with _WRITE_LOCK:
                    _WRITE_DEPTH.n = getattr(_WRITE_DEPTH, "n", 0) + 1
                    try:
                        self._sweep_legacy()
                    finally:
                        _WRITE_DEPTH.n -= 1
            except (OSError, sqlite3.Error):
                # 迁入阶段若遇文件被锁或损坏，不标已清扫、不建空库、不动遗留文件，留待下次重试或人工排查
                _SWEPT.discard(str(self.dir))
                log.warning("清扫或迁移旧状态文件时出错，下一次再试", exc_info=True)
            self._sweep_stray_tmp()

    def _sweep_stray_tmp(self) -> None:
        """清理超过 STRAY_TMP_AGE_S 的残留临时写盘文件（state.json.*.tmp / state.db.*.tmp）。"""
        if not self.dir.is_dir():
            return
        cut = time.time() - STRAY_TMP_AGE_S
        for pat in (FILE + ".*tmp", DB_FILE + ".*tmp"):
            for f in self.dir.glob(pat):
                try:
                    if f.is_file() and f.stat().st_mtime < cut:
                        f.unlink()
                        log.info("删掉了没写完的状态临时文件: %s", f.name)
                except OSError:
                    log.warning("删不掉没写完的状态临时文件 %s，下次进程启动再试", f.name, exc_info=True)

    # ---------- 底层文件状态与损坏保护 ----------

    @staticmethod
    def _stat_path(path: Path, waits: tuple[float, ...]) -> tuple[os.stat_result | None, OSError | None]:
        """读取文件 stat：返回 (stat_result, None)；不存在返 (None, None)；被锁或 IO 错误返 (None, exc)。"""
        for wait in (*waits, None):
            try:
                return path.stat(), None
            except FileNotFoundError:
                return None, None
            except OSError as exc:
                if wait is not None and locked(exc):
                    time.sleep(wait)
                    continue
                return None, exc
        return None, None

    def _handle_corrupt(self, path: Path, mtime: float, exc: BaseException):
        """发现状态库或旧 state.json 损坏：另存副本（只读模式不写盘）、打 ERROR 日志并 fail-closed 抛 StateCorruptError。"""
        if self._read_only:
            log.error("只读检查发现状态文件 %s 已损坏（%s: %s），fail-closed 拒绝返回空表",
                      path.name, type(exc).__name__, exc)
            raise StateCorruptError(f"状态文件 {path.name} 已损坏，拒绝静默按空覆写清盘: {exc}") from exc
        where = set_aside(path, mtime)
        if where:
            log.error("状态文件 %s 已损坏（%s: %s），fail-closed 拒绝按空覆写清盘；%s",
                      path.name, type(exc).__name__, exc, where)
        else:
            log.error("状态文件 %s 仍处于损坏状态（%s: %s），fail-closed 拒绝按空覆写清盘",
                      path.name, type(exc).__name__, exc)
        raise StateCorruptError(f"状态文件 {path.name} 已损坏，拒绝静默按空覆写清盘: {exc}") from exc

    def _migrate_json_if_needed(self, *, fresh: bool = True) -> bool:
        """首次启动若目录里有既有 state.json 且尚无 state.db，平滑迁入 SQLite WAL 并保留原备份。"""
        if self.db_path.is_file() or not self.json_path.is_file():
            return False
        waits = LOCK_WAITS if fresh else ()
        jst, jerr = self._stat_path(self.json_path, waits)
        if jerr is not None:
            _refused(self.db_path, jerr)
            if fresh:
                raise jerr
            return False
        if jst is None:
            return False

        raw_text = None
        for wait in (*waits, None):
            try:
                raw_text = self.json_path.read_text(encoding="utf-8")
                break
            except FileNotFoundError:
                return False
            except OSError as exc:
                if wait is not None and locked(exc):
                    time.sleep(wait)
                    continue
                _refused(self.db_path, exc)
                if fresh:
                    raise
                return False
        if raw_text is None:
            return False

        try:
            parsed = json.loads(raw_text)
        except ValueError as exc:
            self._handle_corrupt(self.json_path, jst.st_mtime, exc)
        if not isinstance(parsed, dict):
            self._handle_corrupt(self.json_path, jst.st_mtime,
                                 ValueError(f"顶层必须是 JSON 对象，实际是 {type(parsed).__name__}"))

        # 保留原 state.json 的只读历史备份，确保升级 SQLite WAL 绝不丢失旧数据
        bak = self.dir / JSON_BACKUP_FILE
        if not bak.exists():
            try:
                shutil.copy2(self.json_path, bak)
            except OSError as exc:
                log.warning("留存旧状态备份 %s 失败（%s），仍继续安全迁入 %s", bak.name, exc, DB_FILE)

        self.dir.mkdir(parents=True, exist_ok=True)
        now_s = _now_iso()
        conn = _open_conn(self.db_path, init=True)
        try:
            conn.execute("BEGIN IMMEDIATE")
            for sec in SECTIONS:
                sec_map = parsed.get(sec)
                if not isinstance(sec_map, dict):
                    continue
                for k, v in sec_map.items():
                    conn.execute(
                        "INSERT OR IGNORE INTO kv(section, key, value, updated_at) VALUES (?, ?, ?, ?)",
                        (sec, str(k), json.dumps(v, ensure_ascii=False), now_s),
                    )
            conn.execute(
                "INSERT OR REPLACE INTO meta(k, v) VALUES ('migrated_from_json', ?)",
                (now_s,),
            )
            conn.execute(
                "INSERT OR REPLACE INTO meta(k, v) VALUES ('schema_version', '1')"
            )
            data = _read_kv(conn)
            rev = _bump_mirror_rev(conn)
            _record_mirror_exported(conn, rev, data)
            conn.execute("COMMIT")
        except BaseException:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

        _CORRUPT_SAID.pop(str(self.json_path), None)
        _read_back(self.db_path)
        self._data = data
        _LAST_GOOD[str(self.db_path)] = data
        _WRITE_SEQ[str(self.db_path)] = self._seq = _WRITE_SEQ.get(str(self.db_path), 0) + 1
        log.info("状态已从 %s 平滑迁入 SQLite WAL（%s），原备份保留为 %s", FILE, DB_FILE, bak.name)
        return True

    def _reconcile_mirror_json(self) -> bool:
        """D-31 三方对账与代次印章回退重迁（零 mtime 比较、零哈希猜谜，免疫时钟偏移或同时间戳）。

        启动时同时存在 state.db 与 state.json，用三份状态做确定性判定：
        - DB：state.db 当前 6 分区状态与单调写入代次 mirror_rev；
        - BASE：主库 meta 记录的最近一次成功导出到 state.json 的 6 分区基线与 mirror_exported_rev；
        - JSON：磁盘上当前 state.json 的 6 分区内容与写入代次印章 _db_mirror_rev。

        1. JSON == DB：双边内容完全一致 → 立即跳过（正常重启、touch、时钟偏移均 0 备份、0 写入；若升级初启
           尚无基线则顺手补建基线）；
        2. BASE 缺失、损坏、代次倒挂或落后于 state.json 自带的本库代次（exp_rev < json_rev <= db_rev）：
           无法证明 state.json 经外部改写（含老版升级遇杀软锁盘、基线写盘失败后又遇锁盘等）
           → fail-safe 主库必胜！记中文 WARNING，按主库刷新 state.json 并补齐/修复基线（0 备份）；
        3. BASE 有效且 JSON == BASE：state.json 仍是本程序上次导出的未改动滞后镜像（如上次写盘遇杀软锁住）
           → 绝不拿滞后镜像覆写主库，只按主库最新态补写 state.json 并推进导出基线（0 备份）；
        4. BASE 有效且 JSON != DB 且 JSON != BASE：数学上确证 state.json 曾被旧版中继或外部写入改过
           （即使旧版保留了原 _db_mirror_rev、即使改回早期历史状态 S0、即使修改时间相同或时钟倒拨）
           → 先用在线备份把主库连同未合并日志页完整存进 .pre-reimport-*.bak，
             再并集保留 phone_seen / alerted:* 合并迁入主库、递增 mirror_rev 并回写新代次快照。
        """
        if self._read_only or not self.db_path.is_file() or not self.json_path.is_file():
            return False
        jst, jerr = self._stat_path(self.json_path, ())
        dst, derr = self._stat_path(self.db_path, ())
        if jerr is not None or derr is not None or jst is None or dst is None or dst.st_size == 0:
            return False
        try:
            raw_text = self.json_path.read_text(encoding="utf-8")
        except OSError:
            return False
        try:
            parsed = json.loads(raw_text)
        except ValueError as exc:
            log.warning("兼容快照 %s 无法解析（%s），保留主库 %s 不重迁", FILE, exc, DB_FILE)
            return False
        if not isinstance(parsed, dict) or not any(sec in parsed for sec in SECTIONS):
            log.warning("兼容快照 %s 结构异常，保留主库 %s 不重迁", FILE, DB_FILE)
            return False
        if any(sec in parsed and not isinstance(parsed[sec], dict) for sec in SECTIONS):
            log.warning("兼容快照 %s 分区格式异常，保留主库 %s 不重迁", FILE, DB_FILE)
            return False

        json_sections = _normalize_sections(parsed)
        raw_rev = parsed.get(MIRROR_REV_KEY)
        json_rev = raw_rev if isinstance(raw_rev, int) and not isinstance(raw_rev, bool) else None

        conn = _open_conn(self.db_path, init=False)
        try:
            db_rev, exp_rev, base_sections = _read_mirror_baseline(conn)
            db_sections = _read_kv(conn)

            # 情形 1：双边 6 分区完全一致，直接跳过（免疫 touch 与时钟偏移；缺基线或基线落后时顺手对齐）
            if json_sections == db_sections:
                if db_rev <= 0:
                    conn.execute("BEGIN IMMEDIATE")
                    db_rev = _bump_mirror_rev(conn)
                    _record_mirror_exported(conn, db_rev, db_sections)
                    conn.execute("COMMIT")
                elif base_sections is None or ((exp_rev != db_rev or base_sections != db_sections) and json_rev == db_rev):
                    self._save_mirror_baseline(conn, db_rev, db_sections)
                return False

            # 情形 2：基线缺失、损坏、代次倒挂，或 state.json 携带本库更高代次（上次写基线失败后又遇锁盘）
            # 无法证明外部改写 → fail-safe 主库必胜，记中文 WARNING 并按主库重新对齐镜像与基线（0 备份）
            base_behind_json = json_rev is not None and exp_rev < json_rev <= db_rev
            if base_sections is None or db_rev <= 0 or exp_rev > db_rev or base_behind_json:
                log.warning("状态镜像基线缺失或已损坏，以主状态库为准并重新对齐镜像")
                if db_rev <= 0:
                    conn.execute("BEGIN IMMEDIATE")
                    db_rev = _bump_mirror_rev(conn)
                    conn.execute("COMMIT")
                if self._mirror_json_best_effort(db_sections, rev=db_rev):
                    self._save_mirror_baseline(conn, db_rev, db_sections)
                return False

            # 情形 3：state.json 与上次本程序成功导出基线一致 → 未被外部改动，仅滞后于主库，按主库补齐
            if json_sections == base_sections:
                if self._mirror_json_best_effort(db_sections, rev=db_rev):
                    self._save_mirror_baseline(conn, db_rev, db_sections)
                log.info("兼容快照 %s 仍是本程序上次导出的旧镜像，已按主库 %s 补齐同步", FILE, DB_FILE)
                return False

            # 情形 4：BASE 有效且 JSON != DB 且 JSON != BASE → 确认为回退旧版或外部修改，完整备份并合并
            stamp = datetime.now(tz=SERVER_TZ).strftime("%Y%m%d-%H%M%S")
            db_bak = self.dir / f"{DB_FILE}.pre-reimport-{stamp}.bak"
            try:
                # 优先使用 SQLite 在线备份接口产出独立单文件备份，连同尚未合并的日志副文件提交页一并保全
                bak_conn = sqlite3.connect(str(db_bak))
                try:
                    conn.backup(bak_conn)
                finally:
                    bak_conn.close()
            except (sqlite3.Error, OSError) as exc:
                log.warning("回退重迁前在线备份 %s 失败（%s），改用文件拷贝并附带状态库日志副文件", db_bak.name, exc)
                try:
                    shutil.copy2(self.db_path, db_bak)
                    wal_src = self.dir / f"{DB_FILE}-wal"
                    if wal_src.is_file() and wal_src.stat().st_size > 0:
                        shutil.copy2(wal_src, self.dir / f"{db_bak.name}-wal")
                except OSError as exc2:
                    log.warning("回退重迁前留存备份 %s 失败（%s），继续安全合并", db_bak.name, exc2)
            json_bak = self.dir / f"{FILE}.reimport-{stamp}.bak"
            try:
                shutil.copy2(self.json_path, json_bak)
            except OSError as exc:
                log.warning("回退重迁前留存备份 %s 失败（%s），继续安全合并", json_bak.name, exc)

            merged = _merge_rollback_state(db_sections, json_sections)
            now_s = _now_iso()
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("DELETE FROM kv")
            for sec in SECTIONS:
                for k, v in merged[sec].items():
                    conn.execute(
                        "INSERT INTO kv(section, key, value, updated_at) VALUES (?, ?, ?, ?)",
                        (sec, str(k), json.dumps(v, ensure_ascii=False), now_s),
                    )
            new_rev = _bump_mirror_rev(conn)
            conn.execute(
                "INSERT OR REPLACE INTO meta(k, v) VALUES ('reimported_from_json', ?)",
                (now_s,),
            )
            conn.execute("COMMIT")
            if self._mirror_json_best_effort(merged, rev=new_rev):
                self._save_mirror_baseline(conn, new_rev, merged)
        except BaseException:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

        self._finish_write(merged)
        log.info("检测到回退旧版期间改写的 %s，已留存备份并安全合并迁入状态库 %s", FILE, DB_FILE)
        return True

    def _mirror_json_best_effort(self, data: dict, *, rev: int | None = None) -> bool:
        """状态库提交成功后，尽力导出带代次印章的只读兼容快照 state.json（供外部脚本查询）。

        若 state.json 恰好被杀软锁住（WinError 32），返回 False 且绝不反过来导致主库写入失败。
        """
        try:
            text = _serialize_mirror_json(data, rev=rev)
            atomic_write_text(self.json_path, text)
            return True
        except OSError as exc:
            log.debug("兼容快照 %s 写入被跳过（%s），主库 %s 已安全保存", FILE, exc, DB_FILE)
            return False

    def _save_mirror_baseline(self, conn: sqlite3.Connection, rev: int, data: dict) -> None:
        """在兼容快照 state.json 成功写盘后，将导出代次与 6 分区基线记入主库 meta。"""
        if rev <= 0:
            return
        try:
            conn.execute("BEGIN IMMEDIATE")
            _record_mirror_exported(conn, rev, data)
            conn.execute("COMMIT")
        except (sqlite3.Error, OSError) as exc:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            log.warning("记录状态镜像基线失败（%s），主状态库已安全保存", exc)

    # ---------- 读操作 ----------

    def _load_readonly_json(self, waits: tuple[float, ...], fresh: bool, last: dict | None) -> dict:
        """只读模式下尚无 state.db 时直接内存解析旧 state.json，零建库、零写盘。"""
        jst, jerr = self._stat_path(self.json_path, waits)
        if jerr is not None:
            _refused(self.db_path, jerr)
            if fresh:
                raise jerr
            return last if last is not None else {sec: {} for sec in SECTIONS}
        if jst is None:
            return {sec: {} for sec in SECTIONS}
        try:
            parsed = json.loads(self.json_path.read_text(encoding="utf-8"))
        except OSError as exc:
            _refused(self.db_path, exc)
            if fresh:
                raise
            return last if last is not None else {sec: {} for sec in SECTIONS}
        except ValueError as exc:
            self._handle_corrupt(self.json_path, jst.st_mtime, exc)
        if not isinstance(parsed, dict):
            self._handle_corrupt(self.json_path, jst.st_mtime,
                                 ValueError(f"顶层必须是 JSON 对象，实际是 {type(parsed).__name__}"))
        return {sec: dict(parsed.get(sec) or {}) if isinstance(parsed.get(sec), dict) else {} for sec in SECTIONS}

    def _load(self, fresh: bool = False) -> dict:
        """以字典形式返回当前全部状态；主库来自 SQLite WAL，遇损坏一律 fail-closed 抛错。"""
        key = str(self.db_path)
        last = self._data if self._data is not None else _LAST_GOOD.get(key)
        waits = LOCK_WAITS if fresh or last is None else ()

        st, stat_err = self._stat_path(self.db_path, waits)
        if stat_err is not None:
            _refused(self.db_path, stat_err)
            if fresh:
                raise stat_err
            return last if last is not None else {sec: {} for sec in SECTIONS}

        if st is None:
            # 尚未生成 state.db：只读模式直接内存读旧 state.json 零写盘；读写模式自动平滑迁入
            if self.json_path.is_file():
                if self._read_only:
                    return self._load_readonly_json(waits, fresh, last)
                with _WRITE_LOCK:
                    _WRITE_DEPTH.n = getattr(_WRITE_DEPTH, "n", 0) + 1
                    try:
                        self._migrate_json_if_needed(fresh=fresh)
                    finally:
                        _WRITE_DEPTH.n -= 1
                st, stat_err = self._stat_path(self.db_path, waits)
                if stat_err is not None:
                    _refused(self.db_path, stat_err)
                    if fresh:
                        raise stat_err
                    return last if last is not None else {sec: {} for sec in SECTIONS}
                if st is None:
                    return last if last is not None else {sec: {} for sec in SECTIONS}
            else:
                _read_back(self.db_path)
                empty = {sec: {} for sec in SECTIONS}
                self._data = empty
                return empty

        # 已落盘的 state.db 绝不可能是 0 字节；0 字节代表文件被截断损坏，必须 fail-closed
        if st.st_size == 0:
            self._handle_corrupt(self.db_path, st.st_mtime, sqlite3.DatabaseError("state.db 长度为 0 字节（截断损坏）"))

        for wait in (*waits, None):
            conn = None
            try:
                if self._read_only:
                    data = _read_kv_readonly(self.db_path)
                else:
                    conn = _open_conn(self.db_path, init=False)
                    data = _read_kv(conn)
            except sqlite3.OperationalError as exc:
                if _is_sqlite_lock_error(exc) or _is_sqlite_readonly_error(exc):
                    if wait is not None and _is_sqlite_lock_error(exc):
                        time.sleep(wait)
                        continue
                    err = PermissionError(13, f"state.db 被占用或目录只读暂时读不出: {exc}")
                    _refused(self.db_path, err)
                    if fresh:
                        raise err from exc
                    return last if last is not None else {sec: {} for sec in SECTIONS}
                self._handle_corrupt(self.db_path, st.st_mtime, exc)
            except (sqlite3.DatabaseError, ValueError) as exc:
                self._handle_corrupt(self.db_path, st.st_mtime, exc)
            except OSError as exc:
                if wait is not None and locked(exc):
                    time.sleep(wait)
                    continue
                _refused(self.db_path, exc)
                if fresh:
                    raise
                return last if last is not None else {sec: {} for sec in SECTIONS}
            else:
                _CORRUPT_SAID.pop(key, None)
                _read_back(self.db_path)
                self._data = data
                self._mtime = st.st_mtime
                self._seq = _WRITE_SEQ.get(key, 0)
                _LAST_GOOD[key] = data
                return data
            finally:
                if conn is not None:
                    conn.close()

        return last if last is not None else {sec: {} for sec in SECTIONS}

    def section(self, name: str) -> dict:
        if name not in SECTIONS:
            raise KeyError(f"没有 {name!r} 这一段")
        return copy.deepcopy(self._load()[name])

    def get(self, section: str, key: str, default=None, *, fresh: bool = False):
        return copy.deepcopy(self._load(fresh=fresh).get(section, {}).get(key, default))

    # ---------- 写操作（统一走 SQLite WAL BEGIN IMMEDIATE 事务） ----------

    def _prepare_write_conn(self) -> tuple[sqlite3.Connection, dict]:
        """在 _WRITE_LOCK 内准备好可写 SQLite WAL 连接，并验证现有库完好（损坏绝不覆写）。"""
        if self._read_only:
            raise PermissionError("StateStore 以只读模式打开，禁止写入")
        # 1. 若尚无 state.db 但存在旧 state.json，先做安全迁移（旧文件损坏会直接抛 StateCorruptError）
        if not self.db_path.is_file() and self.json_path.is_file():
            self._migrate_json_if_needed(fresh=True)

        # 2. 若 state.db 已存在，先检查 stat 和字节长度，防止对损坏/被锁库强行建表覆写
        st, stat_err = self._stat_path(self.db_path, LOCK_WAITS)
        if stat_err is not None:
            _refused(self.db_path, stat_err)
            raise stat_err
        if st is not None and st.st_size == 0:
            self._handle_corrupt(self.db_path, st.st_mtime, sqlite3.DatabaseError("state.db 长度为 0 字节（截断损坏）"))

        self.dir.mkdir(parents=True, exist_ok=True)
        existed = st is not None
        for wait in (*LOCK_WAITS, None):
            conn = None
            try:
                conn = _open_conn(self.db_path, init=not existed)
                conn.execute("BEGIN IMMEDIATE")
                if existed:
                    # 确认现有库结构与数据完好（若库损坏这里立即抛 DatabaseError 并回滚，绝不覆写）
                    data = _read_kv(conn)
                else:
                    data = {sec: {} for sec in SECTIONS}
                return conn, data
            except sqlite3.OperationalError as exc:
                if conn is not None:
                    try:
                        conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                    conn.close()
                if _is_sqlite_lock_error(exc) or _is_sqlite_readonly_error(exc):
                    if wait is not None and _is_sqlite_lock_error(exc):
                        time.sleep(wait)
                        continue
                    err = PermissionError(13, f"state.db 写锁超时或目录只读: {exc}")
                    _refused(self.db_path, err)
                    raise err from exc
                mtime = st.st_mtime if st is not None else time.time()
                self._handle_corrupt(self.db_path, mtime, exc)
            except (sqlite3.DatabaseError, ValueError) as exc:
                if conn is not None:
                    try:
                        conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                    conn.close()
                mtime = st.st_mtime if st is not None else time.time()
                self._handle_corrupt(self.db_path, mtime, exc)
            except OSError as exc:
                if conn is not None:
                    try:
                        conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                    conn.close()
                if wait is not None and locked(exc):
                    time.sleep(wait)
                    continue
                if locked(exc):
                    _refused(self.db_path, exc)
                raise
            except BaseException:
                if conn is not None:
                    try:
                        conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                    conn.close()
                raise
        raise PermissionError(13, "state.db 写锁超时")

    def _finish_write(self, data: dict) -> None:
        """SQLite 主库提交并关闭连接后刷新本进程状态缓存与写入序号。"""
        key = str(self.db_path)
        _CORRUPT_SAID.pop(key, None)
        _read_back(self.db_path)
        try:
            self._mtime = self.db_path.stat().st_mtime
        except OSError:
            self._mtime = -1.0
        self._data = data
        _WRITE_SEQ[key] = self._seq = _WRITE_SEQ.get(key, 0) + 1
        _LAST_GOOD[key] = data

    def _finalize_committed_write(self, conn: sqlite3.Connection, data: dict, rev: int) -> None:
        """主库事务提交后尽力导出带代次印章的 state.json 并推进三方基线，随后关闭连接并刷新缓存。"""
        try:
            if self._mirror_json_best_effort(data, rev=rev):
                self._save_mirror_baseline(conn, rev, data)
        finally:
            conn.close()
        self._finish_write(data)

    def set(self, section: str, key: str, value) -> None:
        if self._read_only:
            raise PermissionError("StateStore 以只读模式打开，禁止写入")
        if not _registered(section, key):
            raise KeyError(f"state.{section}.{key} 没在字段表里登记，拒绝写入（见 docs/STATE-MODEL.md）")
        encoded = json.dumps(value, ensure_ascii=False)
        with _WRITE_LOCK:
            _WRITE_DEPTH.n = getattr(_WRITE_DEPTH, "n", 0) + 1
            try:
                conn, data = self._prepare_write_conn()
                committed = False
                rev = 0
                try:
                    data[section][key] = json.loads(encoded)
                    conn.execute(
                        "INSERT OR REPLACE INTO kv(section, key, value, updated_at) VALUES (?, ?, ?, ?)",
                        (section, key, encoded, _now_iso()),
                    )
                    rev = _bump_mirror_rev(conn)
                    conn.execute("COMMIT")
                    committed = True
                except BaseException:
                    try:
                        conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                    raise
                finally:
                    if not committed:
                        conn.close()
                self._finalize_committed_write(conn, data, rev)
            finally:
                _WRITE_DEPTH.n -= 1

    def update(self, section: str, key: str, change) -> None:
        """在单次 SQLite BEGIN IMMEDIATE 事务内完成读-改-写，消除多线程并发覆盖丢键。"""
        if self._read_only:
            raise PermissionError("StateStore 以只读模式打开，禁止写入")
        if not _registered(section, key):
            raise KeyError(f"state.{section}.{key} 没在字段表里登记，拒绝写入（见 docs/STATE-MODEL.md）")
        with _WRITE_LOCK:
            _WRITE_DEPTH.n = getattr(_WRITE_DEPTH, "n", 0) + 1
            try:
                conn, data = self._prepare_write_conn()
                committed = False
                rev = 0
                try:
                    new_val = change(copy.deepcopy(data[section].get(key)))
                    encoded = json.dumps(new_val, ensure_ascii=False)
                    data[section][key] = json.loads(encoded)
                    conn.execute(
                        "INSERT OR REPLACE INTO kv(section, key, value, updated_at) VALUES (?, ?, ?, ?)",
                        (section, key, encoded, _now_iso()),
                    )
                    rev = _bump_mirror_rev(conn)
                    conn.execute("COMMIT")
                    committed = True
                except BaseException:
                    try:
                        conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                    raise
                finally:
                    if not committed:
                        conn.close()
                self._finalize_committed_write(conn, data, rev)
            finally:
                _WRITE_DEPTH.n -= 1

    def pop(self, section: str, key: str) -> None:
        if self._read_only:
            raise PermissionError("StateStore 以只读模式打开，禁止写入")
        with _WRITE_LOCK:
            _WRITE_DEPTH.n = getattr(_WRITE_DEPTH, "n", 0) + 1
            try:
                conn, data = self._prepare_write_conn()
                changed = False
                rev = 0
                try:
                    if key in data.get(section, {}):
                        del data[section][key]
                        conn.execute("DELETE FROM kv WHERE section=? AND key=?", (section, key))
                        rev = _bump_mirror_rev(conn)
                        conn.execute("COMMIT")
                        changed = True
                    else:
                        conn.execute("ROLLBACK")
                except BaseException:
                    try:
                        conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                    raise
                finally:
                    if not changed:
                        conn.close()
                if changed:
                    self._finalize_committed_write(conn, data, rev)
            finally:
                _WRITE_DEPTH.n -= 1

    def atomic(self, section: str, fn):
        """在单次 SQLite BEGIN IMMEDIATE 事务内原子修改整个 `section` 字典，仅发生变更时提交。"""
        if self._read_only:
            raise PermissionError("StateStore 以只读模式打开，禁止写入")
        if section not in SECTIONS:
            raise KeyError(f"没有 {section!r} 这一段")
        with _WRITE_LOCK:
            _WRITE_DEPTH.n = getattr(_WRITE_DEPTH, "n", 0) + 1
            try:
                conn, data = self._prepare_write_conn()
                changed = False
                rev = 0
                try:
                    sec = data[section]
                    before = copy.deepcopy(sec)
                    res = fn(sec)
                    if sec != before:
                        now_s = _now_iso()
                        for k, v in sec.items():
                            if k not in before or before[k] != v:
                                if not _registered(section, k):
                                    raise KeyError(
                                        f"state.{section}.{k} 没在字段表里登记，拒绝写入（见 docs/STATE-MODEL.md）"
                                    )
                        for gone in set(before) - set(sec):
                            conn.execute("DELETE FROM kv WHERE section=? AND key=?", (section, gone))
                        for k, v in sec.items():
                            if k not in before or before[k] != v:
                                conn.execute(
                                    "INSERT OR REPLACE INTO kv(section, key, value, updated_at) VALUES (?, ?, ?, ?)",
                                    (section, k, json.dumps(v, ensure_ascii=False), now_s),
                                )
                        data[section] = copy.deepcopy(sec)
                        rev = _bump_mirror_rev(conn)
                        conn.execute("COMMIT")
                        changed = True
                    else:
                        conn.execute("ROLLBACK")
                except BaseException:
                    try:
                        conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                    raise
                finally:
                    if not changed:
                        conn.close()
                if changed:
                    self._finalize_committed_write(conn, data, rev)
                return res
            finally:
                _WRITE_DEPTH.n -= 1

    def _writable(self) -> dict:
        """返回从磁盘新鲜读取的深拷贝副本，供兼容旧测试调用。"""
        return copy.deepcopy(self._load(fresh=True))

    def _flush(self, data: dict) -> None:
        """将整张状态表原子写入 SQLite WAL 主库（供兼容迁移及旧测试直接调用）。"""
        if self._read_only:
            raise PermissionError("StateStore 以只读模式打开，禁止写入")
        with _WRITE_LOCK:
            _WRITE_DEPTH.n = getattr(_WRITE_DEPTH, "n", 0) + 1
            try:
                conn, _cur = self._prepare_write_conn()
                now_s = _now_iso()
                clean = {sec: dict(data.get(sec) or {}) for sec in SECTIONS}
                committed = False
                rev = 0
                try:
                    conn.execute("DELETE FROM kv")
                    for sec in SECTIONS:
                        for k, v in clean[sec].items():
                            conn.execute(
                                "INSERT INTO kv(section, key, value, updated_at) VALUES (?, ?, ?, ?)",
                                (sec, k, json.dumps(v, ensure_ascii=False), now_s),
                            )
                    rev = _bump_mirror_rev(conn)
                    conn.execute("COMMIT")
                    committed = True
                except BaseException:
                    try:
                        conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                    raise
                finally:
                    if not committed:
                        conn.close()
                self._finalize_committed_write(conn, clean, rev)
            finally:
                _WRITE_DEPTH.n -= 1

    # ---------- 历史文件迁移 ----------

    def _sweep_legacy(self) -> None:
        """首次启动自动迁移既有 state.json 与更早期的散落状态文件到 SQLite WAL。

        主库里已有的键绝不被旧文件覆盖；旧文件迁入成功后统一改名为 `.migrated` 留档。
        """
        if not self.dir.is_dir():
            return
        # 第一步：优先将既有 state.json 平滑迁入 state.db（保留 state.json.pre-wal.bak 备份）；
        # 若两者皆在，走 D-31 三方对账与代次印章校验，识别回退旧版或外部修改并安全合并迁入。
        if not self.db_path.is_file() and self.json_path.is_file():
            self._migrate_json_if_needed(fresh=True)
        elif self.db_path.is_file() and self.json_path.is_file():
            self._reconcile_mirror_json()

        data = None
        moved = []

        def take(section: str, key: str, value) -> bool:
            nonlocal data
            if value in ("", {}, None) and value is not False:
                return False
            if data is None:
                data = self._writable()
            if key in data.get(section, {}):
                return False        # 主库已有值，以主库为准
            data.setdefault(section, {})[key] = value
            return True

        for name, (section, key, how) in LEGACY.items():
            f = self.dir / name
            if not f.is_file():
                continue
            value = _read_legacy(f, how)
            if value is None:
                continue
            take(section, key, value)
            moved.append(name)
        for pattern, (section, tmpl, how) in LEGACY_GLOB.items():
            head, _, tail = pattern.partition("*")
            for f in sorted(self.dir.glob(pattern)):
                if f.name in LEGACY:
                    continue        # 避免 skip-next-shutdown.flag 与 skip-*.flag 重叠
                stem = f.name[len(head):-len(tail)] if tail else f.name[len(head):]
                value = _read_legacy(f, how)
                if value is None:
                    continue
                if value == "" and how == "text":
                    if data is None:
                        data = self._writable()
                    data.setdefault(section, {}).setdefault(tmpl.format(stem), "")
                    moved.append(f.name)
                    continue
                take(section, tmpl.format(stem), value)
                moved.append(f.name)
        if not moved:
            return
        if data is not None:
            self._flush(data)
        for name in moved:
            try:
                (self.dir / name).replace(self.dir / f"{name}.migrated")
            except OSError:
                log.warning("旧状态文件 %s 收不走，下次启动再试（不影响读写）", name)
        log.info("旧状态文件已迁入 %s：%s", DB_FILE, "、".join(sorted(moved)))


# ---------------------------------------------------------------------------
# 证据目录自动轮转清理（按保留天数 + 容量上限双闸门，根治 6.72 GB 无限增长）
# ---------------------------------------------------------------------------

def _entry_size_and_mtime(path: Path) -> tuple[int, float]:
    """计算单个文件或整棵子目录的总字节数，以及最新有效修改时间（全程 lstat 绝不跟随符号链接）。"""
    try:
        st = path.lstat()
    except OSError:
        return 0, 0.0
    # 符号链接绝不跟随外部目标：按 0 字节计、仅取链接自身 lstat 时间，防止外部大文件虚增容量误删本地证据
    if stat.S_ISLNK(st.st_mode):
        return 0, st.st_mtime
    if not stat.S_ISDIR(st.st_mode):
        return st.st_size, st.st_mtime
    total = 0
    newest = st.st_mtime
    for top, _dirs, files in os.walk(path, followlinks=False):
        for fn in files:
            fp = Path(top) / fn
            try:
                fst = fp.lstat()
            except OSError:
                continue
            if stat.S_ISLNK(fst.st_mode):
                continue
            total += fst.st_size
            if fst.st_mtime > newest:
                newest = fst.st_mtime
    return total, newest


def _delete_entry(path: Path) -> bool:
    """安全删除单个证据文件或子目录，成功返 True，遇锁/权限报错仅记告警返 False。"""
    try:
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink(missing_ok=True)
        return True
    except OSError as exc:
        log.warning("证据目录轮转删除 %s 失败（%s: %s），跳过继续清理其余项",
                    path.name, type(exc).__name__, exc)
        return False


def prune_evidence_dir(
    evidence_dir: "Path | str",
    *,
    max_days: float = EVIDENCE_MAX_DAYS,
    max_bytes: int = EVIDENCE_MAX_BYTES,
    now: "float | None" = None,
) -> dict:
    """按「保留天数 + 总容量上限」双闸门轮转清理证据目录，根治本地证据无限膨胀。

    规则说明：
    1. 保护根目录索引/凭证文件（index.jsonl、gofile.json），绝不误删；
    2. `daily/` 子目录因为每天写入新文件导致自身 mtime 永远很新，因此按其内部逐个文件独立评估；
    3. 第一轮先删所有超过 `max_days` 天（按最新内容 mtime 计算）的旧证据；
    4. 第二轮若总占用仍超过 `max_bytes`（默认 2 GiB），按最旧优先逐项删除直至压回上限以内。

    返回统计字典：`{"removed", "freed_bytes", "remaining_bytes", "removed_paths"}`。
    """
    root = Path(evidence_dir)
    if not root.is_dir():
        return {"removed": 0, "freed_bytes": 0, "remaining_bytes": 0, "removed_paths": []}

    cur_ts = time.time() if now is None else float(now)
    protected_bytes = 0
    # 候选项：(mtime, rel_name, path, size_bytes)
    items: list[tuple[float, str, Path, int]] = []

    try:
        children = sorted(root.iterdir(), key=lambda p: p.name)
    except OSError as exc:
        log.warning("扫描证据目录 %s 失败（%s），本次跳过清理", root, exc)
        return {"removed": 0, "freed_bytes": 0, "remaining_bytes": 0, "removed_paths": []}

    for child in children:
        if not child.is_symlink() and child.is_file() and child.name in _EVIDENCE_PROTECTED_FILES:
            sz, _ = _entry_size_and_mtime(child)
            protected_bytes += sz
            continue
        if child.is_dir() and not child.is_symlink() and child.name == "daily":
            try:
                daily_children = sorted(child.iterdir(), key=lambda p: p.name)
            except OSError:
                continue
            for sub in daily_children:
                sz, mt = _entry_size_and_mtime(sub)
                items.append((mt, f"daily/{sub.name}", sub, sz))
            continue
        sz, mt = _entry_size_and_mtime(child)
        items.append((mt, child.name, child, sz))

    removed_paths: list[str] = []
    freed_bytes = 0
    kept: list[tuple[float, str, Path, int]] = []

    # 第一轮：按保留天数清理过期证据
    cutoff = (cur_ts - float(max_days) * 86400.0) if (max_days is not None and max_days >= 0) else None
    for item in items:
        mt, rel, path, sz = item
        if cutoff is not None and mt < cutoff:
            if _delete_entry(path):
                removed_paths.append(rel)
                freed_bytes += sz
            else:
                kept.append(item)
        else:
            kept.append(item)

    # 第二轮：按总容量上限（最旧优先）继续轮转清理
    total_bytes = protected_bytes + sum(it[3] for it in kept)
    if max_bytes is not None and max_bytes >= 0 and total_bytes > max_bytes:
        kept.sort(key=lambda it: (it[0], it[1]))
        survivors: list[tuple[float, str, Path, int]] = []
        for item in kept:
            mt, rel, path, sz = item
            if total_bytes > max_bytes:
                if _delete_entry(path):
                    removed_paths.append(rel)
                    freed_bytes += sz
                    total_bytes -= sz
                    continue
            survivors.append(item)
        kept = survivors

    remaining_bytes = protected_bytes + sum(it[3] for it in kept)
    if removed_paths:
        log.info("证据目录轮转清理完成：删除 %d 项，释放 %.1f MB，剩余 %.1f MB（上限 %d 天 / %.1f MB）",
                 len(removed_paths), freed_bytes / (1024 * 1024), remaining_bytes / (1024 * 1024),
                 int(max_days) if max_days is not None else -1,
                 (max_bytes / (1024 * 1024)) if max_bytes is not None else -1.0)
    return {
        "removed": len(removed_paths),
        "freed_bytes": freed_bytes,
        "remaining_bytes": remaining_bytes,
        "removed_paths": removed_paths,
    }
