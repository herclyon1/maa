"""Entry point.

python -m ark_relay local     runs on the game machine: reads history directly,
                                  judges for itself and pushes for itself

python -m ark_relay check     self-check: config, directories, push channels
    python -m ark_relay test      send one test message
    python -m ark_relay report    push today's daily report right now
"""
from __future__ import annotations

import argparse
import atexit
import json
import logging
import os
import re
import sys
import threading
import time
import traceback
from pathlib import Path

from filelock import FileLock, Timeout as FileLockTimeout

from ark_relay.core import watch, winproc

from ark_relay.core.config import SERVER_TZ, Config, both_clocks
from ark_relay.core.ledger import State
from ark_relay.core.engine import Engine
from ark_relay.core.notify import Notifier
from ark_relay.core.collector import LocalSource


def _force_utf8_console() -> None:
    """Make stdout/stderr accept the emoji this program prints everywhere.

    The console on this machine runs the GBK codepage, and every status line
    here carries a ✅ / ❌ / 📋. Printing one raises UnicodeEncodeError, which
    killed `check` and `test` on their final success line - reporting failure
    for work that had in fact succeeded. Logging survives it (handlers swallow
    their own errors) but silently drops the line from the stream, which is
    exactly the wrong thing to lose while debugging.

    The UTF-8 log file is written separately and was never affected.
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError, ValueError):
            pass  # redirected to something that cannot be reconfigured - fine


# The OSError when relay.log could not be set up. Logging it here would reach
# stderr only: errwatch is installed later (boot_stages._stage_bootstrap), which
# says it once it is listening.
_LOG_FILE_ERROR: "list[OSError | None]" = [None]


def log_file_error() -> "OSError | None":
    return _LOG_FILE_ERROR[0]


_SENSITIVE_KEY_RE = re.compile(
    r"(?i)(?:token|secret|password|passwd|apikey|api_key|authorization|cookie|(?:^|_)(?:key|pin)(?:_code)?$)"
)
# JSON / Python 字典文本中的敏感字段脱敏（兼容双引号、单引号与纯数字 pin，保留原有引号格式）
_SENSITIVE_JSON_RE = re.compile(
    r'(?i)(["\'](?:[A-Za-z0-9_]*(?:token|secret|password|passwd|apikey|api_key|authorization|cookie)'
    r'|(?:[A-Za-z0-9_]+_)?(?:key|pin)(?:_code)?)["\']\s*:\s*)'
    r'("(?:\\.|[^"\\\r\n])*"|\'(?:\\.|[^\'\\\r\n])*\'|\d+(?:\.\d+)?)'
)
# Authorization 头脱敏（含 Authorization: Bearer/Basic <tok> 或原始签名串），值仅限 ASCII，绝不吞后续中文
_SENSITIVE_AUTH_HDR_RE = re.compile(
    r'(?i)(?<![A-Za-z0-9_])(authorization\s*[:=]\s*)'
    r'(?:(Bearer|Basic)\s+)?'
    r'("(?:\\.|[^"\\\r\n])*"|\'(?:\\.|[^\'\\\r\n])*\'|[A-Za-z0-9._~+/=%&-]+)'
)
# 独立 Bearer / Basic 令牌脱敏（仅限 ASCII 凭据字符，不跨中文/空格/标点误吞）
_SENSITIVE_BEARER_RE = re.compile(
    r"(?i)\b(Bearer|Basic)(\s+)[A-Za-z0-9._~+/=%-]+"
)
# URL 查询参数与键值文本脱敏（key=/secret=/token=/pin=/password=...）：仅匹配 ASCII 凭据字符集或引号串，绝不吞无空格中文
_SENSITIVE_KV_RE = re.compile(
    r'(?i)(?<![A-Za-z0-9_])('
    r'(?:[A-Za-z0-9_]*(?:secret|token|password|passwd|apikey|api_key|cookie)'
    r'|(?:[A-Za-z0-9_]+_)?(?:key|pin)(?:_code)?)'
    r'\s*=\s*)'
    r'("(?:\\.|[^"\\\r\n])*"|\'(?:\\.|[^\'\\\r\n])*\'|[A-Za-z0-9._~+/=%-]+)'
)


class _RedactedException(Exception):
    """脱敏后的异常替身：保留异常文本供 errwatch/Formatter 读取，彻底剥离原始敏感载荷。"""


class _RedactLogFilter(logging.Filter):
    """将 structlog 脱敏后的异常堆栈写入 LogRecord.exc_text，避免 Formatter 回读原始堆栈。"""

    def filter(self, record: logging.LogRecord) -> bool:
        tb_text = getattr(record, "_ark_redacted_exc_text", None)
        if tb_text is not None:
            if not record.exc_text:
                record.exc_text = tb_text
            try:
                delattr(record, "_ark_redacted_exc_text")
            except AttributeError:
                pass
        return True


def _attach_redact_filter(target) -> None:
    """幂等挂载 _RedactLogFilter 到 logger 或 handler，不重复叠加。"""
    if not any(isinstance(f, _RedactLogFilter) for f in getattr(target, "filters", ())):
        target.addFilter(_RedactLogFilter())


def _redact_text(text: str) -> str:
    """对任意文本执行全通道脱敏：JSON 字段、Authorization/Bearer/Basic、URL/键值敏感参数，且绝不吞无空格中文。"""
    if not text:
        return text

    def _sub_json(m: re.Match) -> str:
        val = m.group(2)
        if val.startswith("'"):
            return f"{m.group(1)}'***'"
        return f'{m.group(1)}"***"'

    def _sub_auth(m: re.Match) -> str:
        scheme = m.group(2)
        val = m.group(3)
        if scheme:
            return f"{m.group(1)}{scheme} ***"
        if val.startswith('"'):
            return f'{m.group(1)}"***"'
        if val.startswith("'"):
            return f"{m.group(1)}'***'"
        return f"{m.group(1)}***"

    def _sub_kv(m: re.Match) -> str:
        val = m.group(2)
        if val.startswith('"'):
            return f'{m.group(1)}"***"'
        if val.startswith("'"):
            return f"{m.group(1)}'***'"
        return f"{m.group(1)}***"

    out = _SENSITIVE_JSON_RE.sub(_sub_json, text)
    out = _SENSITIVE_AUTH_HDR_RE.sub(_sub_auth, out)
    out = _SENSITIVE_BEARER_RE.sub(r"\1\2***", out)
    out = _SENSITIVE_KV_RE.sub(_sub_kv, out)
    return out


def _redact_value(val, _depth: int = 0):
    """递归脱敏字符串与嵌套 dict/list/tuple/set 容器值（限制最大深度防循环引用）。"""
    if isinstance(val, str):
        return _redact_text(val)
    if _depth >= 8:
        return val
    if isinstance(val, dict):
        out = {}
        for k, v in val.items():
            if _SENSITIVE_KEY_RE.search(str(k)):
                out[k] = "***"
            else:
                out[k] = _redact_value(v, _depth + 1)
        return out
    if isinstance(val, list):
        return [_redact_value(item, _depth + 1) for item in val]
    if isinstance(val, tuple):
        return tuple(_redact_value(item, _depth + 1) for item in val)
    if isinstance(val, set):
        return {_redact_value(item, _depth + 1) for item in val}
    if isinstance(val, frozenset):
        return frozenset(_redact_value(item, _depth + 1) for item in val)
    return val


def _sanitize_exc_info(exc_info):
    """解析并脱敏 exc_info（兼容 True / Exception / 三元组），返回 (脱敏三元组, 脱敏堆栈文本)。"""
    if not exc_info:
        return None, None
    if exc_info is True:
        typ, val, tb = sys.exc_info()
    elif isinstance(exc_info, BaseException):
        typ, val, tb = type(exc_info), exc_info, exc_info.__traceback__
    elif isinstance(exc_info, tuple) and len(exc_info) == 3:
        typ, val, tb = exc_info
    else:
        return None, None
    if typ is None:
        return None, None
    try:
        raw_tb = "".join(traceback.format_exception(typ, val, tb)).rstrip("\r\n")
    except Exception:  # noqa: BLE001 - 极端异常对象无法 format_exception 时安全退回短描述
        raw_tb = f"{typ.__name__}: {val}"
    tb_text = _redact_text(raw_tb)
    safe_msg = _redact_text("" if val is None else str(val))
    safe_val = _RedactedException(safe_msg)
    # 置 tb=None 避免任何下游直接 format_exception(*record.exc_info) 漏出源码行明文；
    # 完整脱敏堆栈已通过 _ark_redacted_exc_text -> record.exc_text 交给 Formatter 落盘。
    return (typ, safe_val, None), tb_text


def _redact_structlog(_logger, _method_name: str, event_dict: dict) -> dict:
    """统一脱敏处理器：覆盖 event、嵌套容器、extra 及 exc_info 异常消息与堆栈全通道。"""
    for k in list(event_dict.keys()):
        if k == "event":
            if isinstance(event_dict[k], str):
                event_dict[k] = _redact_text(event_dict[k])
            else:
                event_dict[k] = _redact_value(event_dict[k])
            continue
        if k == "exc_info":
            sanitized, tb_text = _sanitize_exc_info(event_dict[k])
            if sanitized is not None:
                event_dict["exc_info"] = sanitized
                if tb_text:
                    cur_extra = event_dict.get("extra")
                    merged = dict(cur_extra) if isinstance(cur_extra, dict) else {}
                    merged["_ark_redacted_exc_text"] = tb_text
                    event_dict["extra"] = merged
            else:
                event_dict[k] = None
            continue
        if k == "extra":
            if isinstance(event_dict[k], dict):
                red_extra = {}
                for ek, ev in event_dict[k].items():
                    if ek == "_ark_redacted_exc_text":
                        red_extra[ek] = ev
                    elif _SENSITIVE_KEY_RE.search(str(ek)):
                        red_extra[ek] = "***"
                    else:
                        red_extra[ek] = _redact_value(ev)
                event_dict[k] = red_extra
            continue
        if k in ("logger", "level", "stack_info"):
            continue
        if _SENSITIVE_KEY_RE.search(str(k)):
            event_dict[k] = "***"
        else:
            event_dict[k] = _redact_value(event_dict[k])
    return event_dict


def _render_stdlib_kwargs(_logger, _method_name: str, event_dict: dict):
    """将结构化上下文渲染为标准库 logging 参数，完整保留 exc_info/extra 供 errwatch 与 relay.log 使用。"""
    exc_info = event_dict.pop("exc_info", None)
    extra = event_dict.pop("extra", None)
    stack_info = event_dict.pop("stack_info", False)
    event = str(event_dict.pop("event", ""))
    event_dict.pop("logger", None)
    event_dict.pop("level", None)
    if event_dict:
        extras = " ".join(f"{k}={v}" for k, v in event_dict.items())
        msg = f"{event} | {extras}" if event else extras
    else:
        msg = event
    kw: dict = {}
    if exc_info is not None:
        kw["exc_info"] = exc_info
    if extra is not None:
        kw["extra"] = extra
    if stack_info:
        kw["stack_info"] = stack_info
    return (msg,), kw


def _configure_structlog() -> bool:
    """配置 structlog 包装标准库 logging：100% 保留既有 errwatch 管道与 relay.log 行格式。"""
    try:
        import structlog  # noqa: PLC0415
    except ImportError:
        return False

    class _RedactingLoggerFactory(structlog.stdlib.LoggerFactory):
        def __call__(self, *args):
            lg = super().__call__(*args)
            _attach_redact_filter(lg)
            return lg

    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.stdlib.filter_by_level,
            structlog.stdlib.PositionalArgumentsFormatter(),
            _redact_structlog,
            _render_stdlib_kwargs,
        ],
        wrapper_class=structlog.stdlib.BoundLogger,
        logger_factory=_RedactingLoggerFactory(),
        cache_logger_on_first_use=False,
    )
    return True


def get_struct_logger(name: str = "ark"):
    """返回绑定至标准库 logging 的 structlog 记录器（缺依赖时优雅退回标准 logging.Logger）。"""
    try:
        import structlog  # noqa: PLC0415
    except ImportError:
        return logging.getLogger(name)
    return structlog.stdlib.get_logger(name)


def _setup_logging(verbose: bool) -> None:
    """Log to stderr, and to a UTF-8 file when ARK_LOG_FILE is set.

    Python writes the file itself rather than going through a shell redirect:
    PowerShell's `*>>` produces UTF-16 and mixes its own error stream in, which
    left the log unreadable exactly when it was needed for debugging. The file
    is rotated by size (logfile.py: why the sizes, and how the readers see
    across a rotation); a plain FileHandler let it grow without end.
    """
    from ark_relay.core.statestore import RelayLogHandler  # noqa: PLC0415
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    _LOG_FILE_ERROR[0] = None
    if path := os.environ.get("ARK_LOG_FILE"):
        try:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            handlers.append(RelayLogHandler(path))
        except OSError as exc:
            _LOG_FILE_ERROR[0] = exc    # a missing log file must not stop the relay
    for _h in handlers:
        _attach_redact_filter(_h)
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s  %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=handlers,
    )
    _configure_structlog()


def _parse_dotenv_value(raw: str) -> str:
    """解析单条 .env 值：原样保留 Windows 路径反斜杠、引号内 # 与 ${...}，不做 C 转义解码或变量展开。"""
    v = raw.strip()
    if v[:1] in ('"', "'"):
        if (end := v.find(v[0], 1)) > 0:
            return v[1:end]
        return v.strip('"').strip("'")
    if v.startswith("#"):
        return ""
    return re.split(r"\s#", v, maxsplit=1)[0].strip()


def _parse_dotenv_text(text: str) -> dict[str, str]:
    """按 Windows 语义解析 .env：去 UTF-8 BOM、支持 CRLF、原样反斜杠、同名首条生效、拒绝 export 前缀。

    技术阻塞说明：实测 python-dotenv==1.2.4 的 dotenv.parser.parse_value() 无条件对双引号做
    C 转义解码（会将 "C:\\ProgramData\\ark-relay\\new_state" 破坏为 BEL/换行），无开关可关；
    且强制剥离 export、未闭合引号跨行吞噬后续键、同名键后条覆盖且默认展开 ${VAR}，
    与看门狗/部署脚本/pkg_layout 语义冲突，故统一使用本 Windows 安全解析器。
    """
    parsed: dict[str, str] = {}
    for raw_line in text.removeprefix("\ufeff").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, raw_val = line.partition("=")
        key = key.strip()
        if not key or any(ch.isspace() for ch in key):
            continue
        val = _parse_dotenv_value(raw_val)
        if val and key not in parsed:
            parsed[key] = val
    return parsed


def _load_dotenv(path: Path, *, strict: bool = False) -> bool:
    """加载 .env（支持 UTF-8 BOM、CRLF、引号内 #、Windows 原样反斜杠与首条生效），仅填充尚未设置的环境变量。"""
    if not path.is_file():
        return True
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        detail = f"无法读取环境配置文件 {path}：{type(exc).__name__}: {exc}"
        if strict:
            print(f"✗ {detail}", file=sys.stderr)
            return False
        _ark_log = logging.getLogger("ark")
        _ark_log.debug(detail)
        _ark_log.error("无法读取环境配置文件", exc_info=True)
        return False
    for key, value in _parse_dotenv_text(text).items():
        if key not in os.environ:
            os.environ[key] = value
    return True


# ---------- commands ----------

def cmd_check(cfg: Config) -> int:
    print(f"history 目录  {cfg.history_dir or '(未设置)'}")
    print(f"状态目录      {cfg.state_dir}")
    print(f"定时扫描      {cfg.poll_seconds} 秒（仅当目录变化通知挂不上时才用）")
    print(f"日报触发      {cfg.last_run_after} 之后（服务器时间，实际以 AUTO-MAS "
          f"最后一个队列时刻为准）")
    # The switches that decide behaviour, printed together. "Why did no interim
    # report arrive" and "why did it not power off" are both one line each, and
    # answering them by reading .env over SSH is how a wrong guess gets made.
    def _sw(on: bool) -> str:
        return "开" if on else "关"
    print(f"跑完关机      {_sw(cfg.shutdown_after_run)}"
          f"（ARK_SHUTDOWN_AFTER_RUN）")
    print(f"临时查看      {_sw(cfg.interim_report)}"
          f"（ARK_INTERIM_REPORT，白天每轮收尾各一条，不占日报名额）")
    print(f"关机前补发    {_sw(cfg.report_before_shutdown)}"
          f"（ARK_REPORT_BEFORE_SHUTDOWN，临时查看没送出去时的补发）")
    n = Notifier(cfg)
    print(f"推送渠道      {'、'.join(n.channels) or '(无)'}")
    for w in cfg.warnings():
        print(f"  ⚠️ {w}")
    problems = cfg.validate()
    if problems:
        print("\n有问题：")
        for p in problems:
            print(f"  ✗ {p}")
        return 1
    print("\n✅ 配置可用")
    return 0


def cmd_test(cfg: Config) -> int:
    from datetime import datetime  # noqa: PLC0415
    n = Notifier(cfg)
    if not n.channels:
        print("✗ 没有配置任何推送渠道")
        return 1
    now = datetime.now(tz=SERVER_TZ)
    delivered, failed = n._fan_out("🔧 中继自检", f"这是一条测试消息。\n当前 {both_clocks(now)}",
                                   order=tuple(n.channels), stop_on_first=False)
    for name, err in failed.items():
        print(f"  ✗ {name}: {err}")
    if delivered:
        print(f"✅ 已通过 {'、'.join(delivered)} 发出")
    return 1 if failed else 0


def _build_local_engine(cfg: Config) -> Engine:
    return Engine(cfg, LocalSource(cfg), State(cfg.state_dir), Notifier(cfg))


def cmd_report(cfg: Config, mark: bool = True) -> int:
    return 0 if _build_local_engine(cfg).send_daily_now(mark=mark) else 1


def cmd_collect_retry(cfg: Config, day: str = "") -> int:
    """Run the per-route gathering retry now (the same code the shutdown path calls); `day` picks the ledger."""
    from ark_relay.features import collect_retry  # noqa: PLC0415
    eng = _build_local_engine(cfg)
    ran = collect_retry.maybe_run(eng, day=day or None)
    print("补跑已执行" if ran else "今天没有要补跑的路线（或已经补跑过）")
    return 0


def _ledger_runs(cfg: Config, script: str, days: int = 3) -> list[dict]:
    """The last `days` days of ledger entries for `script`, newest first."""
    from datetime import datetime, timedelta  # noqa: PLC0415

    from ark_relay.core.config import SERVER_TZ  # noqa: PLC0415
    st = State(cfg.state_dir)
    now = datetime.now(tz=SERVER_TZ)
    out: list[dict] = []
    for d in range(days):
        day = (now - timedelta(days=d)).strftime("%Y-%m-%d")
        out += [e for e in st.read_ledger(day) if e.get("script") == script]
    out.sort(key=lambda e: e.get("started", ""), reverse=True)
    return out


# The longest a round with retries has taken on this machine is under three hours.
UNKNOWN_END_SECONDS = 3 * 3600


def evidence_window(cfg: Config, script: str, run_id: str = "", hours: float = 0.0,
                    since: str = "") -> tuple[str, tuple[float, float]]:
    """(run_id, window) for a hand-made bundle. A window is never optional:
    `--hours N` = the last N hours, `--since` = from that moment until now,
    `--run-id` = that run's own window, nothing = the latest run of the script.
    """
    from datetime import datetime, timedelta  # noqa: PLC0415

    from ark_relay.features import evidence  # noqa: PLC0415
    from ark_relay.core.config import SERVER_TZ  # noqa: PLC0415
    now = datetime.now(tz=SERVER_TZ)
    if hours and hours > 0:
        return run_id or f"manual/{script}-{now:%Y%m%d-%H%M%S}", (now.timestamp() - hours * 3600, now.timestamp())
    if since:
        t0 = datetime.fromisoformat(since)
        if t0.tzinfo is None:
            t0 = t0.replace(tzinfo=SERVER_TZ)
        return run_id or f"manual/{script}-{now:%Y%m%d-%H%M%S}", (t0.timestamp(), now.timestamp())
    runs = _ledger_runs(cfg, script)
    if run_id:
        runs = [e for e in runs if e.get("run_id") == run_id]
        if not runs:
            raise SystemExit(f"账本最近三天里没有 {run_id}；给 --hours 或 --since 也行")
    if not runs:
        raise SystemExit(f"账本最近三天里没有 {script} 的运行；给 --hours N 或 --since 时间")
    e = runs[0]
    started = datetime.fromisoformat(e["started"])
    finished = datetime.fromisoformat(e["finished"]) if e.get("finished") and e.get("duration_known", True) else None
    if finished is None:
        # A record whose end is not trustworthy (AUTO-MAS's wrap-up stubs) must not
        # open the window up to "now" hours later; no round runs longer than this.
        finished = started + timedelta(seconds=UNKNOWN_END_SECONDS)
    return e["run_id"], evidence.run_window(started, finished)


def cmd_evidence(cfg: Config, script: str, run_id: str, hours: float = 0.0, since: str = "") -> int:
    """Build and upload the upstream-format evidence bundle for one time window."""
    from ark_relay.core import collector  # noqa: PLC0415
    from ark_relay.features import evidence  # noqa: PLC0415
    run_id, window = evidence_window(cfg, script, run_id, hours, since)
    extra: list[Path] = []
    if cfg.history_dir and not run_id.startswith("manual/"):
        entry = next((e for e in _ledger_runs(cfg, script) if e.get("run_id") == run_id), None)
        resolved = collector.resolve_history_log(cfg.history_dir, entry or {"run_id": run_id})
        if resolved is not None and resolved.is_file():
            extra.append(resolved)
        for suffix in (".log", ".json"):
            cand = Path(cfg.history_dir) / (run_id + suffix)
            if cand.is_file() and cand not in extra:
                extra.append(cand)
    res = evidence.save_and_upload(cfg, script, run_id, extra, window=window)
    res["window"] = [datetime_str(window[0]), datetime_str(window[1])]
    print(json.dumps(res, ensure_ascii=False, indent=1))
    return 0 if res.get("uploaded") else 1


def datetime_str(ts: float) -> str:
    from datetime import datetime  # noqa: PLC0415

    from ark_relay.core.config import SERVER_TZ  # noqa: PLC0415
    return datetime.fromtimestamp(ts, tz=SERVER_TZ).strftime("%Y-%m-%d %H:%M:%S")


def cmd_banners(cfg: Config) -> int:
    """Print the banner section as the report would, plus every source it came from
    and the cross-check results - the audit view of that section."""
    from datetime import datetime  # noqa: PLC0415

    from ark_relay.features import banners  # noqa: PLC0415
    from ark_relay.core.config import SERVER_TZ  # noqa: PLC0415
    now = datetime.now(tz=SERVER_TZ).replace(tzinfo=None)
    failed: list[str] = []
    notes: dict[str, str] = {}
    tr = banners.Trace.new()
    leads: dict[str, str] = {}
    rows, nxt = banners.collect(now, skland_token=cfg.skland_token, failed=failed, notes=notes, trace=tr, leads=leads,
                                read_image=banners.image_reader(cfg.state_dir), state_dir=cfg.state_dir)
    text = banners.render(rows, now, nxt, notes, tr, failed, leads)
    print(text)
    if failed:
        print("没取到：" + "、".join(failed))
    print("--- 来源")
    for line in tr.sources:
        print("  " + line)
    if tr.withheld:
        print("--- 扣下的行")
        for line in tr.withheld:
            print("  " + line)
    if tr.problems:
        # a source that answered but could not be read, with its raw shape
        print("--- source problems")
        for line in tr.problems:
            print("  " + line)
    return 0 if not failed and not tr.withheld else 1


class _SingletonLock:
    """基于 filelock 的跨平台 OS 内核非阻塞单实例锁句柄（持久保留 relay.lock，绝不 unlink）。"""

    def __init__(self, lock: FileLock, path: Path) -> None:
        self._lock: FileLock | None = lock
        self.path = path
        self._guard = threading.Lock()
        atexit.register(self.release)

    def release(self) -> None:
        """幂等释放内核文件锁（保留 relay.lock 文件本身，杜绝 unlink TOCTOU 竞态）。"""
        with self._guard:
            lock = self._lock
            if lock is None:
                return
            self._lock = None
        try:
            atexit.unregister(self.release)
        except Exception:  # noqa: BLE001 - 解释器退出阶段忽略注销异常
            pass
        try:
            lock.release()
        except OSError:
            pass

    # 兼容既有调用方与测试的 .close() 释放接口
    close = release

    def __enter__(self) -> _SingletonLock:
        return self

    def __exit__(self, *_exc) -> None:
        self.release()


def _write_lock_pid(fd: int) -> None:
    """在已持有内核锁的文件描述符上覆写当前进程编号并刷盘（作为 filelock on_acquired 回调）。"""
    os.lseek(fd, 0, os.SEEK_SET)
    os.ftruncate(fd, 0)
    payload = f"{os.getpid()}\n".encode("ascii")
    view = memoryview(payload)
    written = 0
    while written < len(payload):
        n = os.write(fd, view[written:])
        if n <= 0:
            raise OSError("写入中继锁文件返回 0 字节")
        written += n
    os.fsync(fd)


def _read_lock_pid(path: Path) -> int:
    """尽力从锁文件读取当前持锁编号；读不到（含 Windows 字节锁拒读）或格式非法返回 0。"""
    try:
        raw = path.read_text(encoding="ascii", errors="ignore").strip()
        pid = int(raw) if raw else 0
        return pid if pid > 0 else 0
    except (OSError, ValueError):
        return 0


def _acquire_singleton(cfg: Config) -> _SingletonLock | None:
    """本机模式单实例锁：使用开源 filelock.FileLock（POSIX flock / Windows LockFileEx）持久锁 relay.lock。

    - thread_local=False：每次调用创建独立 FileLock 实例，同进程多线程并发抢锁仍经独立 OS 描述符严格互斥，
      同时支持跨线程或退出钩子可靠调用 release()/close() 释放；
    - preserve_lock_file=True：释放锁时绝不删除 relay.lock，彻底根治「查死 PID 再 unlink」的 TOCTOU 竞态；
    - on_acquired=_write_lock_pid：持锁后立刻覆写当前编号并刷盘，写失败由 filelock 自动回滚释放。
    """
    cfg.state_dir.mkdir(parents=True, exist_ok=True)
    lock_path = cfg.state_dir / "relay.lock"
    lock = FileLock(
        str(lock_path),
        timeout=0,
        mode=0o600,
        thread_local=False,
        blocking=False,
        preserve_lock_file=True,
        on_acquired=_write_lock_pid,
    )
    try:
        lock.acquire(timeout=0)
    except FileLockTimeout:
        pid = _read_lock_pid(lock_path)
        if pid > 0:
            print(f"✗ 已有中继在运行（编号 {pid}），本次不启动", file=sys.stderr)
        else:
            print("✗ 已有中继在运行，本次不启动", file=sys.stderr)
        return None
    return _SingletonLock(lock, lock_path)


def _pid_alive(pid: int) -> bool:
    """检查锁文件里的 PID 是否还活着（fail-closed：读不到状态 UNKNOWN 一律按存活算）。"""
    return winproc.pid_state(pid) is not winproc.ProcState.GONE


def cmd_local(cfg: Config) -> int:
    problems = cfg.validate()
    if problems:
        for p in problems:
            print(f"✗ {p}", file=sys.stderr)
        return 1
    _singleton_lock: _SingletonLock | None = None
    try:
        _singleton_lock = _acquire_singleton(cfg)
        if _singleton_lock is None:
            return 1
    except Exception:
        logging.getLogger("ark").exception("中继防双开锁异常，拒绝启动以防双开中继")
        return 1
    engine = _build_local_engine(cfg)
    log = get_struct_logger("ark")
    log.info("本机模式启动，监视 %s", cfg.history_dir)
    engine.bootstrap()  # never replay pre-existing history as fresh alerts
    log.info("注意：本机模式无法监督「机器没开机」——它自己也在这台机器上")
    # Deployed Windows machines run service.py, where new records arrive as
    # directory-change events through pywin32. This mode gets the same shape
    # from watch.py (ctypes / kqueue, zero dependencies): a record landing on
    # disk wakes the loop at once, and the clock-based work still sleeps to
    # its exact moment. Only when no watcher can be started does record
    # pickup fall back to the scan interval.
    wake = threading.Event()
    watching = watch.start(cfg.history_dir, wake)
    try:
        from ark_relay.features import collect_watch  # noqa: PLC0415
        collect_watch.start(cfg, engine.notifier)
    except Exception:
        log.exception("挂 MaaEnd 日志监听出错，MaaEnd 卡死看门狗和任务截图不工作")
    try:
        from ark_relay.features import display_wake  # noqa: PLC0415
        display_wake.start(cfg)
    except Exception:
        log.exception("挂调度程序日志监听出错，终末地开游戏时不会叫醒屏幕")
    try:
        from ark_relay.features import maa_start_watchdog  # noqa: PLC0415
        maa_start_watchdog.start(cfg, engine.notifier)
    except Exception:
        log.exception("挂明日方舟开游戏看门狗出错，开游戏卡住时要等 AUTO-MAS 自己的时限")
    log.info("已挂上目录变更通知，记录一落盘立即处理" if watching
             else f"本平台没有目录变化通知，退回 {cfg.poll_seconds} 秒定时扫描")
    backstop = 3600.0 if watching else float(cfg.poll_seconds)
    while True:
        try:
            engine.tick()
        except KeyboardInterrupt:
            log.info("退出")
            return 0
        except Exception:
            log.exception("本轮处理出错，继续")
        try:
            if wake.wait(timeout=_sleep_until_alarm(engine, backstop)):
                wake.clear()
                time.sleep(2)  # AUTO-MAS writes the .json and .log separately
        except KeyboardInterrupt:
            log.info("退出")
            return 0


def _sleep_until_alarm(engine, cap: float) -> float:
    """Seconds until the engine's next clock moment, bounded by the backstop."""
    from ark_relay.core.config import SERVER_TZ  # noqa: PLC0415
    from datetime import datetime  # noqa: PLC0415
    try:
        if alarm := engine.next_deadline():
            due, _why = alarm
            return max(1.0, min((due - datetime.now(tz=SERVER_TZ)).total_seconds() + 1, cap))
    except Exception:
        logging.getLogger("ark").exception("计算下一个时刻出错，退回备用间隔")
    return cap


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="ark_relay", description="MAA 通知中继")
    p.add_argument("command", choices=["local", "check", "test", "report", "collect-retry", "evidence", "banners"])
    p.add_argument("--script", default="MaaEnd", help="evidence 模式：MAA / MaaEnd / OK-WW")
    p.add_argument("--run-id", default="", help="evidence 模式：账本里的 run_id（默认取该脚本最近一趟）")
    p.add_argument("--hours", type=float, default=0.0, help="evidence 模式：只带最近 N 小时的文件")
    p.add_argument("--since", default="", help="evidence 模式：只带这个时刻之后的文件，如 2026-09-17T10:20")
    p.add_argument("--day", default="", help="collect-retry 模式：看哪一天的账本（默认今天）")
    p.add_argument("--env", type=Path, default=Path(".env"), help="配置文件（默认 ./.env）")
    p.add_argument("--again", action="store_true",
                   help="report 模式：只看一眼当天进度，不占用当天的日报名额")
    p.add_argument("-v", "--verbose", action="store_true")
    args = p.parse_args(argv)

    _force_utf8_console()   # before anything prints or logs
    if not _load_dotenv(args.env, strict=True):
        return 1
    _setup_logging(args.verbose)

    cfg = Config()

    if args.command == "check":
        return cmd_check(cfg)
    if args.command == "test":
        return cmd_test(cfg)
    if args.command == "report":
        return cmd_report(cfg, mark=not args.again)
    if args.command == "collect-retry":
        return cmd_collect_retry(cfg, args.day)
    if args.command == "evidence":
        return cmd_evidence(cfg, args.script, args.run_id, args.hours, args.since)
    if args.command == "banners":
        return cmd_banners(cfg)
    return cmd_local(cfg)


if __name__ == "__main__":
    raise SystemExit(main())
