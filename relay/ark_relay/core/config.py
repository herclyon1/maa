"""Queue names (早班 / 晚班) and the tool -> game name table.

The queues' former names, 新队列 (AUTO-MAS's default for a new queue) and
"Evening-MAA", can still appear in commands queued on the phone page, skip
marker files and resume markers; canonical() maps them to the current names.
This module imports nothing, so anyone can import it with no cycles.
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path, PureWindowsPath
from typing import Any

MORNING = "早班"
EVENING = "晚班"

ALIASES = {
    "新队列": MORNING,
    "Evening-MAA": EVENING,
}


# Tool name -> the game it plays, for anything shown to the user.
GAME_ZH = {"MAA": "明日方舟", "MaaEnd": "终末地", "OK-WW": "鸣潮"}


def canonical(name: str) -> str:
    """Map an old name to the current one; current or unknown names pass through."""
    return ALIASES.get((name or "").strip(), (name or "").strip())


# The monitored machine runs on Asia/Shanghai; the operator lives in Asia/Tokyo.
# Every human-facing timestamp must say which clock it is on, so keep both.
SERVER_TZ = timezone(timedelta(hours=8), "服务器")
USER_TZ = timezone(timedelta(hours=9), "东京")

# Is this the game machine? The one platform question the relay asks; every gate
# reads `config.IS_WINDOWS` at call time (never `from ... import IS_WINDOWS`), so the
# day simulator can set it True on a Mac and run the Windows-only branches.
# Asked of the real host instead: pkg_layout.py and app_main.py (filesystem and
# console facts), and the OK-WW override, which runs in OK-WW's own Python
# (tests/test_daysim_gates.py keeps that list).
IS_WINDOWS = os.name == "nt"

# Windows' ProgramData folder: the fixed hand-off files shared with OK-WW and the
# scheduled tasks (flags, .bat files, reports) live in it. ARK_PROGRAMDATA moves it;
# only the day simulator sets it, to keep those files inside its own tree.
PROGRAMDATA = Path(os.environ.get("ARK_PROGRAMDATA", r"C:\ProgramData"))


def programdata_path(*parts: str) -> str:
    """A file under PROGRAMDATA, as a string.

    While PROGRAMDATA is the machine's own folder the result is spelt with
    backslashes on every host: those are the exact strings the OK-WW override
    hard-codes (test_verify), and off Windows a Path would join
    r"C:\\ProgramData" with "/".
    """
    machine = str(PROGRAMDATA) == r"C:\ProgramData"
    return str((PureWindowsPath(PROGRAMDATA) if machine else PROGRAMDATA).joinpath(*parts))


def both_clocks(dt: datetime) -> str:
    """Render one instant on both clocks, always dated.

        08-15 09:00（东京 10:00）

    The two zones are an hour apart, so around midnight they fall on different
    days. When that happens the Tokyo date is spelled out too, otherwise a
    reader has no way to tell which day is meant:

        08-15 23:30（东京 08-16 00:30）
    """
    srv = dt.astimezone(SERVER_TZ)
    usr = dt.astimezone(USER_TZ)
    if srv.date() == usr.date():
        return f"{srv:%m-%d %H:%M}（东京 {usr:%H:%M}）"
    return f"{srv:%m-%d %H:%M}（东京 {usr:%m-%d %H:%M}）"


def atomic_write_text(path: Path, text: str, newline: str | None = None) -> None:
    """Write via temp file + os.replace: a reader sees either the old file or
    the new one, never a truncated one. Configs AUTO-MAS cannot start without
    are written through here.
    """
    atomic_write_bytes(path, text.encode("utf-8") if not newline
                       else text.replace("\n", newline).encode("utf-8"))


def atomic_write_bytes(path: Path, data: bytes) -> None:
    """Same as above, for bytes (`.ps1` files need a BOM; `.py` files are code).

    The one implementation of "temp file + fsync + replace" in the relay
    (test_statestore.py checks no other copy exists). The temp file is
    removed when the write fails.

    The temp name is unique per call (mkstemp in the same folder, so the replace
    stays on one volume): two threads writing the same file used to share
    `<name>.tmp`, and the second rename then failed with FileNotFoundError.
    """
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    tmp = Path(name)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        for attempt in range(6):
            try:
                os.replace(tmp, path)
                break
            except PermissionError:
                if os.name != "nt" or attempt == 5:
                    raise
                time.sleep(0.01)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise


# How many backups of one file backup_file keeps.
BACKUP_KEEP = 5


def backup_dir(src: Path, state_dir=None) -> Path:
    """Where backup_file keeps the backups of `src`: <state dir>/backups/<file name>/."""
    sd = state_dir or os.environ.get("ARK_STATE_DIR") or "./ark-state"
    return Path(sd) / "backups" / Path(src).name


def backup_file(src: Path, tag: str = "", state_dir=None, keep: int = BACKUP_KEEP) -> Path:
    """The one way the relay backs a file up before changing it. Returns the backup.

    The copy goes to <state dir>/backups/<file name>/, never beside the file:
    AUTO-MAS copies a script's whole ConfigFile folder into the program's own
    config folder before every run, so a backup left there was carried along
    each time, and nothing ever cleared the ones left in automas/config. The
    name is `<file name>.<YYYYmmdd-HHMMSS-ffffff>[-<tag>].bak`, so name order is
    age order; only the newest `keep` of that file are kept (the one just made
    always among them). Raises OSError when the copy cannot be made, so the
    caller changes nothing; a backup that cannot be pruned is only logged.
    """
    src = Path(src)
    d = backup_dir(src, state_dir)
    d.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    bak = d / f"{src.name}.{stamp}{'-' + tag if tag else ''}.bak"
    atomic_write_bytes(bak, src.read_bytes())
    prefix = f"{src.name}."
    found = sorted(p for p in d.iterdir()
                   if p.is_file() and p.name.startswith(prefix) and p.name.endswith(".bak"))
    for old in found[:max(0, len(found) - max(1, keep))]:
        try:
            old.unlink()
        except OSError as exc:
            _CONFIG_LOG.info("旧备份 %s 删不掉（%s），留着下次再清", old.name, exc)
    return bak


_READ_JSON_ERRS: set[tuple[str, str]] = set()
_CONFIG_LOG = logging.getLogger("ark.config")


def reset_read_json_errs() -> None:
    """清空已去重的损坏文件告警记录（供单测隔离使用）。"""
    _READ_JSON_ERRS.clear()


def _cn_io_err(exc: BaseException) -> str:
    """将常见读盘或解析异常转为纯白话中文短语，原始异常详情记入 debug 日志。"""
    return next((msg for kind, msg in (
        (json.JSONDecodeError, "内容格式坏了"), (UnicodeDecodeError, "编码不对读不出"),
        (ValueError, "格式不对"), (PermissionError, "被占用或没权限"),
        (IsADirectoryError, "目标位置被文件夹占着"),
    ) if isinstance(exc, kind)), "读写不通")


def read_json_loud(
    path: Path,
    *,
    what: str,
    logger: logging.Logger | None = None,
    expect_type: "type | tuple[type, ...] | None" = dict,
) -> "tuple[Any, bool]":
    """读取 JSON 文件；文件不存在返回 (None, False)，文件存在但损坏或格式不对时
    去重打 WARNING 并返回 (None, True)。读取恢复后自动清除去重键。
    """
    dst, p_str = logger or _CONFIG_LOG, str(path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        _READ_JSON_ERRS.difference_update(k for k in tuple(_READ_JSON_ERRS) if k[0] == p_str)
        return None, False
    except (OSError, ValueError) as exc:
        key = (p_str, type(exc).__name__)
        dst.debug("读取 %s（%s）失败：%s: %s", what, p_str, type(exc).__name__, exc)
        if key not in _READ_JSON_ERRS:
            _READ_JSON_ERRS.add(key)
            dst.warning("%s读不出来（%s），已按安全降级跳过并交由这边核查", what, _cn_io_err(exc))
        return None, True
    if expect_type is not None and not isinstance(data, expect_type):
        key = (p_str, f"type:{type(data).__name__}")
        dst.debug("%s（%s）类型不符：得到 %s", what, p_str, type(data).__name__)
        if key not in _READ_JSON_ERRS:
            _READ_JSON_ERRS.add(key)
            dst.warning("%s内容结构不对，已按安全降级跳过并交由这边核查", what)
        return None, True
    _READ_JSON_ERRS.difference_update(k for k in tuple(_READ_JSON_ERRS) if k[0] == p_str)
    return data, False


def quarantine_corrupt_file(path: Path) -> "Path | None":
    """把读不出来的状态文件原子地挪成 `<名>.corrupt-<时间>`，让后续读取当作「没有记录」继续走；
    不是普通文件（目录、符号链接）或挪不动时返回 None，调用方照样要放行，不能因此卡住关机和日报。"""
    try:
        if not path.is_file() or path.is_symlink():
            return None
        ts = datetime.now(tz=SERVER_TZ).strftime("%Y%m%d%H%M%S")
        dest = path.with_name(f"{path.name}.corrupt-{ts}")
        n = 0
        while dest.exists():
            n += 1
            dest = path.with_name(f"{path.name}.corrupt-{ts}-{n}")
        os.replace(path, dest)
        return dest
    except OSError as exc:
        _CONFIG_LOG.debug("读不出来的状态文件 %s 没能挪开：%s", path, exc)
        _CONFIG_LOG.warning("读不出来的状态文件没能挪开，照常放行", exc_info=True)
        return None


def mas_base() -> str:
    """Base URL of the AUTO-MAS backend. **Must be a function, never a
    module-level constant.**

    A module-level constant is evaluated before .env is loaded (see the comment
    below), so `ARK_MAS_PORT` would be ignored. Every caller in the relay gets the
    address from here.
    """
    return f"http://127.0.0.1:{os.environ.get('ARK_MAS_PORT', '36163')}"


# Every env lookup below MUST be lazy (default_factory). Dataclass field
# defaults are evaluated at import time, which happens before .env is loaded -
# reading os.environ eagerly here silently yields empty config.
def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "")
    try:
        return int(raw or default)
    except ValueError:
        _CONFIG_LOG.debug("配置项 %s 不是整数（%r），按默认值 %d", name, raw, default)
        _CONFIG_LOG.warning("环境变量里有一项数字设置不是整数，改按默认值 %d", default)
        return default


def _env_path(name: str, default: str | None = None) -> Path | None:
    raw = os.environ.get(name, default)
    return Path(raw) if raw else None


def _from_env(read, *args):
    """A Config field filled by `read(*args)` (_env / _env_int / _env_path) when a Config is made."""
    return field(default_factory=lambda: read(*args))


@dataclass
class Config:
    # Where AUTO-MAS writes one JSON + one .log per run.
    history_dir: Path | None = _from_env(_env_path, "ARK_HISTORY_DIR")
    # AUTO-MAS install root; used to read tomorrow's plan out of its config.
    automas_dir: Path | None = _from_env(_env_path, "ARK_AUTOMAS_DIR")
    # Relay's own state: which runs have been handled, plus the daily ledger.
    state_dir: Path = _from_env(_env_path, "ARK_STATE_DIR", "./ark-state")  # type: ignore[arg-type]

    # Fallback scan interval, used ONLY when no directory watcher could be
    # started (watch.py / pywin32 both unavailable). On every deployed path
    # records arrive as directory-change events and this number never ticks.
    poll_seconds: int = _from_env(_env_int, "ARK_POLL_SECONDS", 300)

    # The pipe to the phone. Both empty = the whole feature is off.
    phone_topic: str = _from_env(_env, "ARK_PHONE_TOPIC")
    phone_pin: str = _from_env(_env, "ARK_PHONE_PIN")

    # Skland pass token, needed for the Endfield banner line at the end of the
    # daily report. Empty = that line is omitted.
    # The Wuthering Waves and Arknights banners need no token at all, see
    # banners.py.
    skland_token: str = _from_env(_env, "SKLAND_TOKEN")
    # 库街区（鸣潮官方国内小组件）可选凭证：用于早班鸣潮活跃度与结晶波片只读交叉核验；
    # 未配置时保持空串，100% 优雅回落至 OK-WW 日志判定，零副作用。
    kurobbs_did: str = _from_env(_env, "KUROBBS_DID")
    kurobbs_token: str = _from_env(_env, "KUROBBS_TOKEN")

    # Push channels. Empty string = channel disabled.
    serverchan_key: str = _from_env(_env, "SERVERCHAN_KEY")
    wecom_corpid: str = _from_env(_env, "WECOM_CORPID")
    wecom_secret: str = _from_env(_env, "WECOM_SECRET")
    wecom_agentid: str = _from_env(_env, "WECOM_AGENTID")
    wecom_touser: str = _from_env(_env, "WECOM_TOUSER", "@all")
    # WeCom group bot: a webhook URL with no trusted-IP list, so it works from
    # any machine on rotating consumer broadband - unlike the self-built app
    # above, which answers errcode=60020 the day the IP changes.
    # The URL contains its own key: treat the whole thing as a secret.
    wecom_bot_url: str = _from_env(_env, "WECOM_BOT_URL")
    # 腾讯云 COS 证据与状态存储凭证：全部四项配齐才生效；
    # 桶名形如「名称-appid」（如 ark-evidence-1250000000），地域如 ap-shanghai。
    cos_secret_id: str = _from_env(_env, "COS_SECRET_ID")
    cos_secret_key: str = _from_env(_env, "COS_SECRET_KEY")
    cos_bucket: str = _from_env(_env, "COS_BUCKET")
    cos_region: str = _from_env(_env, "COS_REGION")
    # 离线手机指令与诊断日志只写桶：App / order-now.sh 匿名写入 cmd/<ts>-<cmd_id>.json，
    # 中继用同一套 COS 密钥签名 LIST/GET/DELETE 补收 7 天内的离线指令。
    cos_diag_bucket: str = field(
        default_factory=lambda: (
            _env("ARK_COS_DIAG_BUCKET")
            or _env("COS_DIAG_BUCKET")
            or "ark-diag-1315873325"
        )
    )
    # Where each group alarm is also POSTed, as JSON, so the Mac gets it without
    # polling (macpush.py): the Mac's Tailscale address and the acceptance
    # session's port 8931. Empty turns it off.
    alert_push_url: str = _from_env(_env, "ARK_ALERT_PUSH_URL", "http://100.110.87.36:8931/alert")

    # Take over shutdown from AUTO-MAS: AUTO-MAS's own AfterAccomplish powers the
    # box off within seconds of a queue finishing, before the daily report is
    # sent. With this on, AUTO-MAS's AfterAccomplish is set to NoAction and the
    # relay powers down once it has delivered everything.
    shutdown_after_run: bool = field(
        default_factory=lambda: _env("ARK_SHUTDOWN_AFTER_RUN", "0") == "1")
    # Send an interim report just before powering off whenever the day's real
    # report has not gone out yet, so a morning round is heard about before the
    # evening. On by default.
    report_before_shutdown: bool = field(
        default_factory=lambda: _env("ARK_REPORT_BEFORE_SHUTDOWN", "1") == "1")
    # The interim summary after each finished daytime round (kind 2 in
    # docs/NOTIFICATIONS.md), separate from report_before_shutdown. On by default.
    interim_report: bool = field(
        default_factory=lambda: _env("ARK_INTERIM_REPORT", "1") == "1")

    # How long after a queue's time to wait before declaring one of its scripts
    # missing. The morning queue runs MAA first (~20 min) and only then MaaEnd
    # (~25 min), so a healthy MaaEnd record can legitimately be 45+ minutes
    # late; alerting at the same mark as "nothing ran" would fire every morning.
    partial_grace: int = _from_env(_env_int, "ARK_PARTIAL_GRACE_MIN", 75)
    # Stop looking this long after the queue's time. Past it the run is written
    # off - continuing to check would re-alert on yesterday's shape forever.
    partial_window: int = _from_env(_env_int, "ARK_PARTIAL_WINDOW_MIN", 240)
    # Never power off within this many seconds of the relay starting. Guards
    # against a boot -> immediate-shutdown loop if state is ever inconsistent.
    shutdown_min_uptime: int = _from_env(_env_int, "ARK_SHUTDOWN_MIN_UPTIME", 600)

    # Where queued config changes are fetched from, and the MaaEnd install they
    # may target. Empty URL falls back to the project's own repo path.
    inbox_url: str = _from_env(_env, "ARK_INBOX_URL")
    okww_dir: Path | None = _from_env(_env_path, "ARK_OKWW_DIR")
    maaend_dir: Path | None = _from_env(_env_path, "ARK_MAAEND_DIR")
    # Where MAA is installed. Needed to read MAA's **own** asst.log - AUTO-MAS's
    # history log has no subtask-level failures, so the whole base-management
    # task can collapse without it showing up there.
    maa_dir: Path | None = _from_env(_env_path, "ARK_MAA_DIR")

    # The last scheduled run of the day; the daily report goes out after it.
    # Server (Beijing) time, "HH:MM".
    last_run_after: str = _from_env(_env, "ARK_LAST_RUN_AFTER", "21:30")

    def __post_init__(self) -> None:
        """Fill `maaend_dir` from AUTO-MAS when the env var is unset.

        Also `maa_dir`. AUTO-MAS knows both install paths (plan.script_dir), so
        neither has to be configured; resolving here gives every consumer of
        Config the same paths. Import is deferred: `plan` imports this module.
        """
        if not self.automas_dir:
            return
        try:
            from ark_relay.core import plan  # noqa: PLC0415 - circular at module level
            if not self.maaend_dir:
                self.maaend_dir = plan.script_dir(self.automas_dir, "MaaEnd")
            if not self.maa_dir:
                self.maa_dir = plan.script_dir(self.automas_dir, "MAA")
        except Exception as exc:  # noqa: BLE001 - resolution must never break startup
            _CONFIG_LOG.debug("没从调度程序的脚本设置里找到 MAA / MaaEnd 安装位置：%s: %s", type(exc).__name__, exc)
            _CONFIG_LOG.warning("没从调度程序的脚本设置里找到明日方舟和终末地脚本的安装位置，"
                                "用到它们的功能这次没有位置可用", exc_info=True)
            self.maaend_dir = self.maaend_dir or None
            self.maa_dir = self.maa_dir or None

    def warnings(self) -> list[str]:
        """Setup that works but is not the intended one; never stops the relay."""
        out: list[str] = []
        if not self.wecom_bot_url and self.serverchan_key:
            out.append("没有配置群机器人（WECOM_BOT_URL）——报警改走 Server酱，群里看不到")
        return out

    def validate(self) -> list[str]:
        """Return a list of problems, empty if the config is usable."""
        problems: list[str] = []
        if not self.history_dir:
            problems.append("ARK_HISTORY_DIR 未设置（AUTO-MAS 的 history 目录）")
        elif not self.history_dir.is_dir():
            problems.append(f"ARK_HISTORY_DIR 不存在: {self.history_dir}")
        if not (self.serverchan_key or self.wecom_corpid or self.wecom_bot_url):
            problems.append("没有配置任何推送渠道（WECOM_BOT_URL、SERVERCHAN_KEY 或 WECOM_*）")
        elif not (self.wecom_bot_url or self.serverchan_key):
            # Group alarms go robot -> Server酱 (notify._GROUP_ORDER); the WeCom app
            # alone carries none of them.
            problems.append("群机器人（WECOM_BOT_URL）和 Server酱（SERVERCHAN_KEY）都没配——报警一条都送不出去")
        for w in self.warnings():
            logging.getLogger("ark.config").warning("配置提醒: %s", w)
        if self.wecom_corpid and not (self.wecom_secret and self.wecom_agentid):
            problems.append("企业微信缺少 WECOM_SECRET 或 WECOM_AGENTID")
        return problems


@dataclass
class RunRecord:
    """One AUTO-MAS run, parsed from history/<date>/<user>/<HH-MM-SS>.json."""

    run_id: str  # stable: "<date>/<user>/<HH-MM-SS>"
    # "MAA" | "MaaEnd" | "未知"; a general-script run is named by its filename
    # prefix (e.g. "OK-WW"), else "通用脚本" (collector).
    script: str
    user: str
    started: datetime
    finished: datetime
    ok: bool
    failed_tasks: list[str] = field(default_factory=list)
    raw: dict = field(default_factory=dict)
    log_path: Path | None = None
    # True only when start/finish came from the log's own timestamps. The
    # filename/mtime fallback is off by hours on this install, so a duration
    # derived from it must not be presented as fact.
    duration_known: bool = True
    # Superseded by the next attempt, not a failure: AUTO-MAS lists
    # 「游戏更新成功，即将重启任务」 among genuine faults in `_OKWW_BUILTIN_FATAL`
    # (`task/Okww/AutoProxy.py:50-54`), and a real result record follows it.
    transitional: bool = False

    @property
    def duration_min(self) -> int:
        return max(0, round((self.finished - self.started).total_seconds() / 60))

    @property
    def sanity(self) -> int | None:
        v = self.raw.get("sanity")
        return v if isinstance(v, int) and not isinstance(v, bool) else None

    @property
    def sanity_full_at(self) -> str:
        return str(self.raw.get("sanity_full_at") or "").strip()

    @property
    def drops(self) -> dict:
        d = self.raw.get("drop_statistics")
        return d if isinstance(d, dict) else {}

    @property
    def recruits(self) -> dict:
        r = self.raw.get("recruit_statistics")
        return r if isinstance(r, dict) else {}

def master_config_dir(automas_dir: "str | Path | None", marker: str) -> "Path | None":
    """The AUTO-MAS master config directory that contains `marker`.

    Before a script runs, AUTO-MAS copies
    `<automas>/data/<script id>/Default/ConfigFile/` wholesale into that
    script's own config directory, **unconditionally** (`AutoProxy.py:514-515`,
    unrelated to `IfQuickConfig`). So anything edited on the script's side is
    gone by the next run, and this is the only place a change survives.

    Script ids are not fixed, so the directory is identified by a marker file:
    `DailyTask.json` for OK-WW, `mxu-MaaEnd.json` for MaaEnd.


    **The script-side copy is not written.** AUTO-MAS's
    `app/task/Okww/AutoProxy.py:365-374`: while the configured `Mode` is not
    「直控」 (this machine is on 「脚本」), it runs `copytree(master -> OK-WW's
    configs)`, replacing the whole directory, outside the IfQuickConfig branch.
    Writing the master alone is enough, and a hand-written copy would hide a
    failed master write. To see the config actually in effect:
    `scripts/mac/lib/okww_effective.py`.
"""
    if not automas_dir:
        return None
    root = Path(automas_dir) / "data"
    if not root.is_dir():
        return None
    found = [sid / "Default" / "ConfigFile" for sid in sorted(root.iterdir())
             if (sid / "Default" / "ConfigFile" / marker).is_file()]
    if len(found) > 1:
        said = (str(root), marker, tuple(map(str, found)))
        if said not in _MULTI_MASTER_SAID:
            _MULTI_MASTER_SAID.add(said)
            _CONFIG_LOG.debug("调度程序里有 %d 个脚本的母本都带 %s，中继改的是第一个（%s）",
                              len(found), marker, found[0].parent.parent.name)
            _CONFIG_LOG.warning("调度程序里有 %d 个脚本的母本重复，中继只改第一个，别的不动", len(found))
    return found[0] if found else None


_MULTI_MASTER_SAID: set = set()   # (data dir, marker, the folders) already said


# ---------------------------------------------------------------- process names
# The one list of "what counts as the fleet running"; every check reads it. A
# list blind to a process reports "nothing is running", and that answer is acted
# on (the phone page shows idle, a script is dispatched on top of a running one).
#
# Two facts every one of these lists has to know:
#   * MaaEnd has no process of its own - AUTO-MAS's python drives it in-process,
#     so Endfield.exe stands in for a MaaEnd run.
#   * OK-WW does not run as ok-ww.exe. That is only the pyappify launcher and it
#     does not exist at all on an automated run; what runs is pythonw.exe with
#     working/main.py on its command line, so a name-only check is blind to it and
#     the game (Client-Win64-Shipping.exe) is the visible evidence.
#
# It lives in config.py rather than a module of its own because self-update never
# creates files: a new module reaches the machine only through a deploy.

# Games and emulators. Seeing any of these means something is being played.
GAME_PROCS: tuple[str, ...] = (
    "Endfield.exe",                 # Endfield itself; also the evidence that MaaEnd is running
    "Client-Win64-Shipping.exe",    # Wuthering Waves itself
    "Wuthering Waves.exe",          # its launcher
    "dnplayer.exe",                 # LDPlayer; Arknights lives inside it
)

# The scripts themselves.
SCRIPT_PROCS: tuple[str, ...] = (
    "MAA.exe",
    "MaaEnd.exe",
    "ok-ww.exe",                    # launcher only; absent on an automated run, see above
)

ORCHESTRATOR_PROC = "AUTO-MAS.exe"

# What closing Wuthering Waves has to leave behind (the farm's 「收工」, the pre-update
# quiesce): OK-WW's launcher, the game's launcher, the game, its login component.
WUWA_PROCS: tuple[str, ...] = ("ok-ww.exe", "Wuthering Waves.exe", "Client-Win64-Shipping.exe", "KRSDKExternal.exe")

# What shows a script run by process: the scripts, and Endfield.exe for MaaEnd (no
# process of its own). OK-WW's automated run is its python (OKWW_CMDLINE below).
SCRIPT_EVIDENCE: tuple[str, ...] = SCRIPT_PROCS + ("Endfield.exe",)

# 单脚本粒度的进程证据（按规范脚本名拆分，与 SCRIPT_EVIDENCE 同源）：
# OK-WW 自动化运行不走 ok-ww.exe，须配合 engine._okww_up() 核对 python 命令行。
SCRIPT_PROC_EVIDENCE: dict[str, tuple[str, ...]] = {
    "MAA": ("MAA.exe",),
    "MaaEnd": ("MaaEnd.exe", "Endfield.exe"),
    "OK-WW": ("ok-ww.exe",),
}

_SCRIPT_CANON: dict[str, str] = {
    "maa": "MAA",
    "maaconfig": "MAA",
    "arknights": "MAA",
    "ok-ww": "OK-WW",
    "okww": "OK-WW",
    "okwwconfig": "OK-WW",
    "wuwa": "OK-WW",
    "maaend": "MaaEnd",
    "maaendconfig": "MaaEnd",
    "endfield": "MaaEnd",
}


def canon_script(name: str) -> str:
    """将脚本名或 AUTO-MAS script_type 规范化为 MAA / OK-WW / MaaEnd；不认识返回空串（由调用方保守兜底）。"""
    return _SCRIPT_CANON.get((name or "").strip().lower(), "")

# What a "is anything running" check must be able to see.
BUSY_PROCS: tuple[str, ...] = SCRIPT_PROCS + GAME_PROCS

# A python process with this on its command line is OK-WW itself.
OKWW_CMDLINE = "ok-ww"
PYTHON_HOSTS: tuple[str, ...] = ("pythonw.exe", "python.exe")


# ---------------------------------------------------------------- one-shot flags
# The patched OK-WW checks for this file and skips stamina farming entirely while
# it is there. It is set by hand (weekly boss tests) and must be deleted afterwards;
# while it exists, tomorrow's plan says stamina is not farmed (plan._okww_farm_bit).
NO_STAMINA_FARM_FLAG = programdata_path("ark-relay", "state", "no-stamina-farm.flag")
NO_TACET_FARM_FLAG = programdata_path("ark-relay", "state", "no-tacet-farm.flag")
BOSS_MATERIAL_FILE = programdata_path("ark-okww-boss-material.json")


# OK-WW's install root when ARK_OKWW_DIR is not set: where it is on the machine.
OKWW_DIR_DEFAULT = r"D:\ark\okww"


def okww_root() -> Path:
    """OK-WW's install root: Config.okww_dir (ARK_OKWW_DIR), else OKWW_DIR_DEFAULT.

    For the callers that have no Config at hand; read at call time.
    """
    return _env_path("ARK_OKWW_DIR") or Path(OKWW_DIR_DEFAULT)


def no_stamina_farm() -> bool:
    """Is the hand-set "do not spend any stamina" flag in place?"""
    return Path(NO_STAMINA_FARM_FLAG).exists()


def no_tacet_farm() -> bool:
    """Is the hand-set "do not farm old Tacet Suppression" flag in place?"""
    return Path(NO_TACET_FARM_FLAG).exists()


def boss_material_target() -> "dict[str, str] | None":
    """Active OK-WW cultivation-target boss material override, or None."""
    p = Path(BOSS_MATERIAL_FILE)
    if not p.is_file():
        return None
    try:
        got = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(got, dict) or not str(got.get("target") or "").strip():
        return None
    return {
        "target": str(got["target"]).strip(),
        "row": str(got.get("row") or "共鸣者突破材料").strip(),
    }
