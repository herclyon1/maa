"""Read AUTO-MAS run records off disk.

AUTO-MAS writes, per run:
    history/<YYYY-MM-DD>/<username>/<HH-MM-SS>.json   result
    history/<YYYY-MM-DD>/<username>/<HH-MM-SS>.log    full log

The JSON says which script ran and whether it succeeded:
    MAA     -> {"maa_result": "Success!", "drop_statistics": {...}, "sanity": 1, ...}
    MaaEnd  -> {"maaend_result": "MaaEnd 部分任务执行失败: ⚔️协议空间"}

The filename is the start time (UTC+4, see AUTOMAS_NAME_TZ); the times inside
the log are preferred when there are any (_log_span).

This module walks the history directory, works out which program a record
belongs to, judges success or failure, and hands the log to that game's parser
(features/verify: collector_maa / collector_maaend / collector_okww). The
parsers' public names are re-exported, so callers write collector.<name>.
"""
from __future__ import annotations

import sys as _sys
import json
import logging
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from ark_relay.features.collector_maa import never_started as _maa_never_started, parse_maa_log
from ark_relay.features.collector_maaend import _END_SANITY_SEC_PER_POINT, CLAIM_UNCONFIRMED, maaend_unreachable, parse_maaend_log, _maaend_all_done, _split_failed
from ark_relay.features.outcome import _okww_error, okww_info, parse_okww_log, normalize_okww_log
from ark_relay.core.config import SERVER_TZ, RunRecord, Config
from typing import Protocol
collector = _sys.modules[__name__]

log = logging.getLogger("ark.collector")

# The result keys _judge_result recognises: a JSON carrying one is a run record.
_RESULT_KEYS = ("maa_result", "maaend_result", "general_result")
# Records whose name does not parse. Every scan re-reads them and a WARNING is a
# group message, so scan() says the new ones together, once (_say_unparsed):
# after a boot with N of them that is one message, not N.
_unparsed_warned: set[str] = set()     # already said in this process
_unparsed_new: list[str] = []          # found, not said yet
_corrupt_warned: set[str] = set()      # corrupt/unreadable history records already warned
_refresh_warned: set[str] = set()      # refresh_raw failures already warned
_rejudge_said: set[str] = set()        # run_ids whose re-judged verdict differs, already said

# Only public names are re-exported. `_maaend_all_done` and `_split_failed` are
# imported because `_judge_result` calls them; other private names are imported
# from the module that defines them.

# AUTO-MAS names history folders and files on a UTC+4 clock (`self.curdate =
# datetime.now(tz=UTC4)` in its AutoProxy); the machine runs on UTC+8. The
# filename time is used only when the run left no timestamped log.
AUTOMAS_NAME_TZ = timezone(timedelta(hours=4))


_LOG_TS = re.compile(r"^\[?(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})")
_MAA_SUCCESS = "Success!"
_OKWW_EXITED = ("在完成任务前退出", "未连接游戏客户端")
_OKWW_DONE = "Daily Task Completed"

# Results AUTO-MAS writes for an attempt it restarts right away. A real result
# always follows, so such a record is neither a success nor a failure. The first
# two are AUTO-MAS's own strings (task/Okww/AutoProxy.py:52, in
# _OKWW_BUILTIN_FATAL).
_TRANSITIONAL = (
    "游戏更新成功，即将重启任务",
    "游戏更新成功, 游戏即将重启",
    # AUTO-MAS failed to start the emulator: the attempt's log is the single line
    # 「模拟器启动失败, 无日志记录」 and the next attempt starts a second later.
    "模拟器启动失败",
    # AUTO-MAS launched MaaEnd while MaaEnd was installing its own update and
    # restarting: the record is a 30-byte stub with this result. It is not a run:
    # no retry is judged on it and it is not counted in 「尝试 N 次」.
    "未捕获到日志",
)


# AUTO-MAS v5.7.0-beta.2 puts the MaaEnd stage in front of the result as
# 「[<label>] <result>」 (app/core/config.py save_maaend_log). The stage labels are
# app/utils/constants.py MAAEND_RUN_MOOD_BOOK; 「更新」 is the record AUTO-MAS
# writes for installing a MaaEnd update between stages (app/task/MaaEnd/AutoProxy.py
# _update_after_first_stage and its history loop).
_STAGE_PREFIX = re.compile(r"^\[([^\]]*)\]\s*")
_STAGE_LABELS = ("送货", "日常", "自动采集")
_UPDATE_LABEL = "更新"
# The update record's results that mean nothing went wrong: installed, or no
# finished download to install (_update_after_first_stage). Any other update
# result (「MaaEnd 更新失败，已停止后续任务: ...」, 「MaaEnd 更新被中止」) stops
# the users after it (AUTO-MAS manager.py), so it is booked as a failure.
_UPDATE_FINE = (_MAA_SUCCESS, "跳过更新")
# Update records and unknown prefixes already logged: scan() re-reads every
# record not booked, so each is said once per process.
_stage_said: set[str] = set()


def _split_stage(result: str, json_path: Path) -> tuple[str, str]:
    """(stage label, result without it). An unknown label keeps the whole result,
    so it is judged like any result text the collector does not recognise: booked
    failed with AUTO-MAS's words (the failure path alarms on it), and named once
    in the technical log."""
    m = _STAGE_PREFIX.match(result.strip())
    if not m:
        return "", result
    label = m.group(1).strip()
    if label in _STAGE_LABELS or label == _UPDATE_LABEL:
        return label, result.strip()[m.end():]
    if str(json_path) not in _stage_said:
        _stage_said.add(str(json_path))
        log.info("运行记录 %s 的结果前面有认不出的阶段「[%s]」（AUTO-MAS 又加了新阶段？），"
                 "没法判成功，按失败记：%s", json_path.name, label, result.strip())
    return "", result


def _is_transitional(result: str) -> bool:
    r = result.strip()
    return any(t in r for t in _TRANSITIONAL)


def _log_span(log_path: Path) -> tuple[datetime, datetime] | None:
    """First and last timestamp inside a run log: the run's real span.

    The record's filename is hours off on this install (AUTOMAS_NAME_TZ) and its
    mtime is when AUTO-MAS wrote the record after the attempt ended (about 20 s
    later, relay.log 10-02 23:41:33), so neither is used for the duration when the
    log has timestamps.
    """
    try:
        text = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    stamps = [m.group(1) for ln in text.splitlines() if (m := _LOG_TS.match(ln))]
    if not stamps:
        return None
    try:
        first = datetime.strptime(stamps[0], "%Y-%m-%d %H:%M:%S")
        last = datetime.strptime(stamps[-1], "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None
    return first.replace(tzinfo=SERVER_TZ), last.replace(tzinfo=SERVER_TZ)


def _full_at_sentence(current: int, cap: int, sec_per_point: int,
                      ref: datetime) -> str:
    """"Full at" in the words of MAA's own result sentence, so ledger_rows._sanity_full
    reads MaaEnd and OK-WW the same way it reads MAA (one wording, one time
    conversion for all three games).
    """
    if current >= cap:
        return ""
    when = ref + timedelta(seconds=(cap - current) * sec_per_point)
    return f"理智将在 {when.astimezone(SERVER_TZ):%Y-%m-%d %H:%M} 回满。"


def flatten_drops(raw: dict) -> dict:
    """Flatten stage-nested drops into {item: count}.

    AUTO-MAS (from v5.4.0-beta.8) writes `drop_statistics` nested by stage:
    `{"AT-4": {"龙门币": 1296, ...}}`. Returns {} when the field is missing,
    empty or not nested.
    """
    src = raw.get("drop_statistics")
    if not isinstance(src, dict) or not src:
        return {}
    if all(isinstance(v, dict) for v in src.values()):
        flat: dict[str, int] = {}
        for per_stage in src.values():
            for name, count in per_stage.items():
                try:
                    flat[name] = flat.get(name, 0) + int(count)
                except (TypeError, ValueError):
                    continue
        return flat
    return {}


# Recovery rates, used to work out "full at what time" for the two games whose
# result JSON does not carry it (MAA writes it itself):
#   Endfield: collector_maaend._END_SANITY_SEC_PER_POINT.
#   Wuthering Waves: 1 point every 6 minutes, cap 240, empty to full in 24 hours.
_OKWW_STAMINA_CAP = 240
_OKWW_SEC_PER_POINT = 360


def resolve_history_log(history_root, entry: dict) -> Path | None:
    """The AUTO-MAS history log of one ledger entry; None when it is not on disk."""
    if not history_root or not entry:
        return None
    run_id = str(entry.get("run_id") or "")
    if not run_id:
        return None
    old = Path(history_root) / (run_id + ".log")
    if old.is_file():
        return old
    raw = entry.get("raw") if isinstance(entry.get("raw"), dict) else {}
    if rid := raw.get("automas_record_id"):
        new = Path(history_root) / run_id.split("/", 1)[0] / str(rid) / "0.log"
        if new.is_file():
            return new
    return None


def _refresh_maaend_sanity(raw: dict, parsed: dict, out: dict) -> None:
    """用最新 parse_maaend_log 结果修正 MaaEnd 账本旧条目的剩余理智与满理智时间。"""
    if parsed.get("maaend_sanity_spent") and not parsed.get("maaend_sanity_runs_only"):
        raw.pop("maaend_sanity_runs_only", None)
    if not parsed.get("maaend_sanity_unfit"):
        raw.pop("maaend_sanity_unfit", None)
    if parsed.get("sanity") is None:
        return
    out["sanity"] = parsed["sanity"]
    try:
        sanity_val = int(parsed["sanity"])
        cap_val = int(raw.get("sanity_cap") or 360)
    except (TypeError, ValueError):
        return
    floored = raw.get("sanity_floored")
    if floored is None:
        floored = bool(raw.get("sanity_exhausted")) and sanity_val == 0
    if floored:
        raw["sanity_full_at"] = ""
        out["sanity_full_at"] = ""
        return
    ref = None
    if at := raw.get("sanity_read_at"):
        try:
            ref = datetime.strptime(str(at), "%Y-%m-%d %H:%M:%S").replace(tzinfo=SERVER_TZ)
        except ValueError:
            ref = None
    if ref is None and out.get("finished"):
        try:
            ref = datetime.fromisoformat(str(out["finished"])).astimezone(SERVER_TZ)
        except (TypeError, ValueError):
            ref = None
    if ref is not None:
        full_s = _full_at_sentence(sanity_val, cap_val, _END_SANITY_SEC_PER_POINT, ref)
        raw["sanity_full_at"] = full_s
        out["sanity_full_at"] = full_s


def refresh_raw(entry: dict, history_root: Path | None, maaend_dir: Path | None = None) -> dict:
    """Recompute an old ledger entry's `raw` from its history log before reporting.

    `raw` is what the parser produced at bookkeeping time, so older entries lack
    fields added later. The log is found by run_id; new keys overwrite old ones.
    If the log cannot be found or the recompute fails, the entry is returned as is.

    `maaend_dir` is handed to parse_maaend_log so a full bag can still be
    proven from MaaEnd's framework log (collector_maaend._maaend_fail_causes).
    A cause proven at bookkeeping time is kept: MaaEnd wipes its debug folder on
    every restart, so a later recompute can usually only say CLAIM_UNCONFIRMED.
    """
    if not history_root:
        return entry
    raw = dict(entry.get("raw") or {})
    script = entry.get("script")
    try:
        run_id = str(entry.get("run_id") or "")
        log_path = resolve_history_log(history_root, entry)
        if log_path is None:
            return entry
        if script == "MAA":
            parsed = parse_maa_log(log_path)
        elif script == "MaaEnd":
            parsed = parse_maaend_log(log_path, maaend_dir)
            if proven := {k: v for k, v in (raw.get("maaend_fail_causes") or {}).items()
                          if v != CLAIM_UNCONFIRMED}:
                parsed["maaend_fail_causes"] = {**(parsed.get("maaend_fail_causes") or {}), **proven}
        elif script == "OK-WW":
            parsed = parse_okww_log(log_path)
        else:
            return entry
    except Exception:  # if the recompute fails, warn once and keep the original
        rid_key = str(entry.get("run_id") or "")
        log.debug("refresh_raw 重算运行记录 %s 失败", rid_key or "?", exc_info=True)
        if rid_key not in _refresh_warned:
            from ark_relay.features import errwatch  # noqa: PLC0415
            _refresh_warned.add(rid_key)
            log.warning("重算运行记录（%s）没成功，暂沿用旧账本里的数值", rid_key or "没有编号", extra=errwatch.no_hold())
        return entry
    raw.update(parsed)
    out = dict(entry)
    out["raw"] = raw
    if script == "MaaEnd":
        _refresh_maaend_sanity(raw, parsed, out)
    elif parsed.get("sanity") is not None and out.get("sanity") is None:
        out["sanity"] = parsed["sanity"]
    # The same never-read rule bookkeeping applies (_enrich_record), so an entry
    # booked before it reads as unread rather than 0.
    if _mark_sanity_unread(raw, str(script)) and out.get("sanity") == 0 and not out.get("sanity_full_at"):
        out["sanity"] = None
    _rejudge(out, raw, log_path, run_id)
    return out


def _rejudge(out: dict, raw: dict, log_path: Path, run_id: str) -> None:
    """Judge a history.db entry again with today's rules (_judge_result on a copy of its raw).
    A verdict that differs from the booked one - either way - is taken and said: a WARNING,
    once per run, naming both. A transitional record (superseded by the next attempt) and a
    record that cannot be judged keep the booked verdict."""
    rid = str(raw.get("automas_record_id") or "")
    if not rid:
        return
    stem = run_id.rsplit("/", 1)[-1]
    if stem.endswith(tail := f"-{rid[:8]}"):       # scan's suffix for a second row of the same second
        stem = stem[:-len(tail)]
    copy = dict(raw)
    try:
        judged = _judge_result(copy, log_path.with_suffix(".json"), stem)
    except Exception as exc:  # noqa: BLE001 - the booked verdict stays; said once
        if run_id not in _rejudge_said:
            _rejudge_said.add(run_id)
            log.debug("运行记录 %s 重判失败（%s: %s）", run_id or "没有编号", type(exc).__name__, exc)
            log.info("运行记录按现在的规则重判失败，沿用记账时的结论", exc_info=True)
        return
    if judged is None or _is_transitional(judged[1]) or bool(judged[2]) == bool(out.get("ok")):
        return
    _script, _result, ok, failed = judged
    if run_id not in _rejudge_said:
        _rejudge_said.add(run_id)
        log.info("运行记录 %s 按现在的规则重判和记账时不一样：记账时%s，现在%s%s",
                    run_id or "没有编号", "成功" if out.get("ok") else "失败", "成功" if ok else "失败",
                    "" if ok else f"（{'、'.join(map(str, failed))}）")
    out["ok"], out["failed_tasks"] = bool(ok), ([] if ok else list(failed))
    for k in ("maaend_name_mismatch", "maaend_done_then_hung", "okww_exit_race"):
        if k in copy:
            raw[k] = copy[k]
        else:
            raw.pop(k, None)


def parse_record(json_path: Path, history_root: Path,
                 maaend_dir: Path | None = None) -> RunRecord | None:
    """Parse one result JSON (the record shape AUTO-MAS wrote before history.db; scan no longer
    reads that layout, the tests feed _build_record through it). None if it is not a run record.

    `maaend_dir` (Config.maaend_dir) reaches parse_maaend_log, which reads
    MaaEnd's framework log there to prove a full bag.
    """
    got = _record_identity(json_path, history_root)
    if got is None:
        return None
    raw, date_str, user, stem, started, finished = got
    return _build_record(raw, json_path, history_root, maaend_dir, date_str, user, stem, started, finished)


def _build_record(raw: dict, json_path: Path, history_root: Path, maaend_dir: Path | None,
                  date_str: str, user: str, stem: str, started, finished) -> RunRecord | None:
    """Judge one record and read its log; shared by the JSON layout (parse_record) and the
    history.db one (parse_db_record). The log is `json_path` with a .log suffix in both."""
    judged = _judge_result(raw, json_path, stem)
    if judged is None:
        return None
    script, result, ok, failed = judged

    # Superseded by the next attempt when one follows (ledger / shutdown / handle decide that
    # from the records after it); the reason stays, so a transitional record that turns out
    # to be the last one is not a failure without words.
    transitional = _is_transitional(result)

    log_path = json_path.with_suffix(".log")
    # Prefer the log's own timestamps; fall back to filename/mtime only when
    # the log is missing or has none (e.g. 「未捕获到日志」 runs).
    duration_known = False
    if log_path.exists() and (span := _log_span(log_path)):
        started, finished = span
        duration_known = True
    # A timed-out attempt's log stops where the script hung, not where AUTO-MAS
    # killed it; AUTO-MAS's own result line in app.log has the kill time. Not for
    # a MaaEnd that finished its work and then hung (ok above): its work ended
    # where its log ends.
    if not ok and "超时" in result and (killed := _automas_result_time(history_root, script, started)):
        finished = max(finished, killed)

    # AUTO-MAS hands over empty drop/recruit stats; _enrich_record fills them
    # from the log.
    failed = _enrich_record(raw, script, log_path, ok, failed, finished, maaend_dir)

    return RunRecord(
        run_id=f"{date_str}/{user}/{stem}",
        script=script,
        user=user,
        started=started,
        finished=finished,
        ok=ok,
        failed_tasks=failed,
        transitional=transitional,
        raw=raw,
        log_path=log_path if log_path.exists() else None,
        duration_known=duration_known,
    )


_RESULT_LINE = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)\.\d+ \|[^|]*\| (\S+) 自动代理 \| \S+ 任务结果: ")


def _automas_result_time(history_root: Path, script: str, started) -> "datetime | None":
    """When AUTO-MAS wrote the first result line for `script` at or after `started`.

    Read from <automas>/debug/app.log (history_root's sibling). None when the
    file is unreadable or holds no such line - AUTO-MAS rotates app.log at each
    start, so older days are simply not there and keep their log-based end.
    """
    app_log = Path(history_root).parent / "debug" / "app.log"
    try:
        text = app_log.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    for line in text.splitlines():
        if "任务结果" not in line:
            continue
        m = _RESULT_LINE.match(line)
        if not m or m.group(2) != script:
            continue
        try:
            at = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S").replace(tzinfo=SERVER_TZ)
        except ValueError:
            continue
        if at >= started:
            return at
    return None


# AUTO-MAS v5.7.0-beta.2 ending a MaaEnd that finished its queue but did not exit
# (upstream MistEO/MXU#371): app/task/MaaEnd/AutoProxy.py _wait_maaend_stage logs this
# right after the run's result line (check_log first, then the kill).
_MAAEND_ENDED_LINE = re.compile(
    r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)\.\d+ \|[^|]*\| MaaEnd 自动代理 \| MaaEnd 队列已结束但进程未退出")
# How far after the result line that kill line may sit. Nothing runs between the two
# in AutoProxy.py (check_log returns, the warning is the next statement); 60 s only
# keeps a later run's line from being claimed.
MAAEND_ENDED_WITHIN = timedelta(seconds=60)


def _automas_ended_maaend(history_root: Path, result_at) -> "datetime | None":
    """When AUTO-MAS ended a finished MaaEnd that did not exit, within
    MAAEND_ENDED_WITHIN after `result_at` (its result line for the run); else None.

    Read from the same <automas>/debug/app.log as _automas_result_time.
    """
    app_log = Path(history_root).parent / "debug" / "app.log"
    try:
        text = app_log.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    for line in text.splitlines():
        m = _MAAEND_ENDED_LINE.match(line)
        if not m:
            continue
        try:
            at = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S").replace(tzinfo=SERVER_TZ)
        except ValueError:
            continue
        if result_at <= at <= result_at + MAAEND_ENDED_WITHIN:
            return at
    return None

# AUTO-MAS v5.8.0-beta.2 history.db: script_name -> the result key _judge_result reads.
# OK-WW is a 通用脚本 there, under general_result with the script named by the stem prefix.
_DB_RESULT_KEY = {"MAA": "maa_result", "MaaEnd": "maaend_result"}
_db_fail_streak = [0]          # history.db reads failed in a row (a scan runs on each wake of the loop)
_db_log_missing: dict[str, float] = {}   # record id -> when its 0.log was first found missing
# When each record the last scan put off (its log still missing, waited out for 120 s) is
# booked without it; rebuilt by every scan, read by next_moment.
_put_off: list[float] = []


def _db_rows(history_root: Path) -> list[tuple]:
    """The run rows of AUTO-MAS's data/history.db (v5.8.0-beta.2 on), oldest first; [] when
    there is no such file (older AUTO-MAS) or it cannot be read this time."""
    db = history_root.parent / "data" / "history.db"
    try:
        try:
            db.stat()
        except FileNotFoundError:
            return []
        con = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
        try:
            rows = con.execute("SELECT id, time, date, username, script_name, message, data, log_path"
                               " FROM records ORDER BY timestamp, id").fetchall()
        finally:
            con.close()
    except (sqlite3.Error, OSError) as e:
        _db_fail_streak[0] += 1
        if _db_fail_streak[0] == 1:      # the first failure of a streak: the group hears it without locking shutdown
            from ark_relay.features import errwatch  # noqa: PLC0415
            log.debug("AUTO-MAS 的 history.db 读不了：%s", e)
            log.warning("调度程序的历史记录库读不了，读回来之前跑完的记录都记不上账，下一轮再读",
                        exc_info=True, extra=errwatch.no_hold())
        return []
    if _db_fail_streak[0]:
        log.info("AUTO-MAS 的 history.db 又读得了（之前连续 %d 次读不了）", _db_fail_streak[0])
    _db_fail_streak[0] = 0
    return rows


def _db_identity(row: tuple, history_root: Path):
    """(raw, json_path, date, user, stem, started) of a history.db row; None when its time
    does not parse. json_path is the row's 0.log with a .json suffix (no such file), so
    _build_record and _judge_result find the log the way they do for the JSON layout; the
    stem is "<script>-HH-MM-SS" on the UTC+4 clock, as the JSON layout's file name was, which
    gives run_ids of the same shape (date/user/MAA-05-00-03)."""
    rid, time_s, date_str, user, script_name, message, data, log_rel = row
    try:
        at = datetime.fromisoformat(str(time_s))
    except ValueError:
        return None
    if at.tzinfo is None:
        at = at.replace(tzinfo=AUTOMAS_NAME_TZ)
    try:
        raw = json.loads(data or "{}")
    except (ValueError, TypeError):
        raw = {}
    if not isinstance(raw, dict):
        raw = {}
    # history.db wraps each statistic as {"kind": "counter" | "snapshot", "value": v} where the JSON
    # layout had v itself ("sanity": 2, "drop_statistics": {"1-7": {...}}); unwrapped here so the
    # parsers read one shape.
    raw = {k: v["value"] if isinstance(v, dict) and set(v) == {"kind", "value"} else v for k, v in raw.items()}
    raw[_DB_RESULT_KEY.get(script_name, "general_result")] = message or ""
    raw["automas_record_id"] = rid
    stem = f"{script_name}-{at.astimezone(AUTOMAS_NAME_TZ):%H-%M-%S}"
    log_path = history_root / (log_rel or f"{date_str}/{rid}/0.log")
    return raw, log_path.with_suffix(".json"), str(date_str), str(user), stem, at.astimezone(SERVER_TZ)


def parse_db_record(row: tuple, history_root: Path,
                    maaend_dir: Path | None = None, suffix: str = "") -> RunRecord | None:
    """Parse one history.db row (AUTO-MAS v5.8.0-beta.2 on). None if it is not a run record.
    `suffix` goes on the run_id, not the stem the script name is read from (scan: a second
    row of the same second)."""
    got = _db_identity(row, history_root)
    if got is None:
        return None
    raw, json_path, date_str, user, stem, started = got
    try:
        finished = datetime.fromtimestamp(json_path.with_suffix(".log").stat().st_mtime, tz=SERVER_TZ)
    except (OSError, OverflowError, ValueError):
        finished = started
    if finished < started:
        finished = started
    rec = _build_record(raw, json_path, history_root, maaend_dir, date_str, user, stem, started, finished)
    if rec is not None and suffix:
        rec.run_id += suffix
    return rec


def _record_identity(json_path: Path, history_root: Path):
    """Read the JSON and work out date / account / start time from the path
    and file name. Returns None when it is not a run record.
    """
    p_str = str(json_path)
    raw_text = ""
    try:
        raw_text = json_path.read_text(encoding="utf-8")
        raw = json.loads(raw_text)
    except FileNotFoundError:
        _corrupt_warned.discard(p_str)
        return None
    except (OSError, ValueError) as exc:
        if isinstance(exc, OSError) or raw_text.strip():
            log.debug("读取运行记录 %s 失败：%s: %s", p_str, type(exc).__name__, exc)
            if p_str not in _corrupt_warned:
                from ark_relay.features import errwatch  # noqa: PLC0415
                _corrupt_warned.add(p_str)
                log.warning("有一条历史运行记录读不出来，这次记账先跳过", extra=errwatch.no_hold())
        return None
    _corrupt_warned.discard(p_str)
    if not isinstance(raw, dict):
        return None

    try:
        rel = json_path.relative_to(history_root)
        date_str, user, stem = rel.parts[0], rel.parts[1], json_path.stem
    except (ValueError, IndexError):
        return None

    # AUTO-MAS names these files by the run's start time on a UTC+4 clock.
    # From v5.4.0-beta.7 the name carries the script as a prefix: "05-00-01.json"
    # before, "MAA-05-00-00.json" after. Both forms parse here.
    stem_time = stem.rsplit("-", 3)[-3:]
    stem_time = "-".join(stem_time) if len(stem_time) == 3 else stem
    try:
        started = datetime.strptime(f"{date_str} {stem_time}", "%Y-%m-%d %H-%M-%S")
    except ValueError:
        # A run record (by its contents) whose name does not parse would be
        # skipped on every scan; it is collected for one WARNING (_say_unparsed).
        if any(k in raw for k in _RESULT_KEYS) and str(json_path) not in _unparsed_warned:
            _unparsed_warned.add(str(json_path))
            _unparsed_new.append(rel.as_posix())
        return None
    started = started.replace(tzinfo=AUTOMAS_NAME_TZ).astimezone(SERVER_TZ)
    try:
        finished = datetime.fromtimestamp(json_path.stat().st_mtime, tz=SERVER_TZ)
    except (OSError, OverflowError, ValueError):
        finished = started
    if finished < started:  # clock skew or a copied file; don't produce negatives
        finished = started
    return raw, date_str, user, stem, started, finished


def _judge_result(raw: dict, json_path: Path, stem: str):
    """The success criteria of each of the three programs. Returns
    (script, raw result, ok, failure list); None when it is not recognised.
    """

    # Which script produced this record, and did it succeed?
    if "maa_result" in raw:
        script = "MAA"
        result = str(raw.get("maa_result") or "")
        ok = result.strip() == _MAA_SUCCESS
        failed = [] if ok else ([result] if result else ["未知错误"])
    elif "maaend_result" in raw:
        script = "MaaEnd"
        stage, result = _split_stage(str(raw.get("maaend_result") or ""), json_path)
        if stage == _UPDATE_LABEL:
            # AUTO-MAS installing a MaaEnd update is not a run: not booked, not an
            # attempt, no evidence. Only a failed or aborted update is a failure.
            if result.strip() in _UPDATE_FINE:
                if str(json_path) not in _stage_said:
                    _stage_said.add(str(json_path))
                    log.info("AUTO-MAS 装 MaaEnd 更新的记录 %s（%s），不算一趟运行",
                             json_path.name, raw.get("maaend_result"))
                return None
            raw["automas_update_step"] = True
            return script, result, False, [result.strip() or "未知错误"]
        # Only 「Success!」 is a success; a timeout (「MaaEnd 进程超时」) is not.
        ok = result.strip() == _MAA_SUCCESS
        failed = _split_failed(result) if not ok else []
        # AUTO-MAS matches the log against its own table of task display names,
        # so when MaaEnd renames a task AUTO-MAS records 「部分任务执行失败: X」
        # although X completed. MaaEnd's own log decides instead: every
        # 「任务开始」 has a matching 「任务完成」, there is no 「任务失败」, and
        # either the round's closing task (关闭游戏 / 结束进程) ran last and
        # completed or every X is a key AUTO-MAS could not name (_maaend_all_done).
        # A listed display name that never started is a MaaEnd that stopped
        # between tasks, not a finished round.
        if not ok and failed and "未捕获" not in result:
            try:
                text = json_path.with_suffix(".log").read_text(encoding="utf-8", errors="replace")
            except OSError:
                text = ""
            if text and _maaend_all_done(text, failed):
                ok, failed = True, []
                raw["maaend_name_mismatch"] = _split_failed(result)
        # Timed out after the work was done: MaaEnd logged every task complete
        # and then did not exit, so AUTO-MAS's silence limit ran out. Counted as
        # done only when the log reaches the closing task (_maaend_all_done): a
        # MaaEnd killed between two tasks also has every started task complete.
        if not ok and "超时" in result:
            try:
                text = json_path.with_suffix(".log").read_text(encoding="utf-8", errors="replace")
            except OSError:
                text = ""
            if text and _maaend_all_done(text):
                ok, failed = True, []
                # A ledger trace of which branch booked it (tests tell the two
                # timeout paths apart by it); no report reads it.
                raw["maaend_done_then_hung"] = True
        if not ok and not failed:
            failed = [result or "未知错误"]
    elif "general_result" in raw:
        # AUTO-MAS files OK-WW under the generic key it uses for 通用脚本; the
        # filename prefix ("<script>-HH-MM-SS.json", from v5.4.0-beta.7) names
        # the script.
        prefix = stem.rsplit("-", 3)[0] if len(stem.rsplit("-", 3)) == 4 else ""
        script = prefix or "通用脚本"
        result = str(raw.get("general_result") or "")
        ok = result.strip() == _MAA_SUCCESS
        # OK-WW exits or closes its hwnd within seconds of writing its end-of-run
        # completion line; when AUTO-MAS sees that before its English success line,
        # it records _OKWW_EXITED. OK-WW's own log decides: if it ended a line with
        # _OKWW_DONE (not the start-of-round "每日任务已完成，开始传送并刷取4C声骸")
        # and had no inner task error, the round is done.
        if not ok and any(s in result for s in _OKWW_EXITED):
            try:
                log_text = normalize_okww_log(json_path.with_suffix(".log").read_text(encoding="utf-8", errors="replace"))
                if _OKWW_DONE in log_text and not _okww_error(log_text):
                    ok = True
                    raw["okww_exit_race"] = True
            except OSError:
                pass
        failed = [] if ok else ([result] if result else ["未知错误"])
    else:
        return None
    return script, result, ok, failed


def _mark_sanity_unread(raw: dict, script: str) -> bool:
    """MAA writes `"sanity": 0` and an empty `sanity_full_at` when it never read
    sanity that round (fixtures: tests/fixtures/maa-2026-10-10/MAA-05-02-18.json,
    tests/replay/2026-09-04/arknights/MAA-08-40-31.json). A round that really
    ends on 0 carries MAA's refill sentence. Unread is stored as None plus
    `sanity_unread`, not 0. True when it marked `raw`."""
    if script == "MAA" and type(raw.get("sanity")) is int and raw["sanity"] == 0 and not raw.get("sanity_full_at"):
        raw["sanity"] = None
        raw["sanity_unread"] = True
        return True
    return False


def _enrich_record(raw: dict, script: str, log_path: Path, ok: bool, failed: list, finished,
                   maaend_dir: Path | None = None) -> list:
    """Merge the fields parsed from the log into raw (only keys raw lacks or has
    empty) and work out the full-again time. Returns the failure list, which for
    OK-WW is replaced by the real reason from the log when there is one.
    """
    if log_path.exists():
        if script == "MAA":
            parsed = parse_maa_log(log_path)
        elif script == "MaaEnd":
            parsed = parse_maaend_log(log_path, maaend_dir)
        else:
            parsed = parse_okww_log(log_path)
        for key, value in parsed.items():
            if not raw.get(key):
                raw[key] = value
        # OK-WW's failure list holds only AUTO-MAS's vague sentence; use the
        # log's reason when there is one.
        if script not in ("MAA", "MaaEnd") and not ok and raw.get("okww_error"):
            failed = [raw["okww_error"]]
    if flat := flatten_drops(raw):
        raw["drop_statistics"] = flat
    _mark_sanity_unread(raw, script)
    # 「Could not get into the game」 for this one record (collector_maa.never_started):
    # gameupdate.needs_rerun looks at it before it checks the whole round by the
    # make-up's rule, and the machine check #65 reads it. Not an alarm or make-up
    # exemption for MAA.
    if script == "MAA" and not ok and _maa_never_started(failed, raw):
        raw["maa_unreachable"] = True
    # Full-again time: MAA writes it itself; for the other two it is computed.
    # MaaEnd's counts from the log time of its last 「当前理智」 reading
    # (sanity_read_at), else the record's finish. A 0 the parser floored from a
    # negative result (sanity_floored) is a lower bound, not a reading: no time
    # is given for it. An exact 0 from the per-claim rule is a reading and gets
    # one. A record without the flag falls back to 0 after 「理智不足，结束任务」.
    if not raw.get("sanity_full_at"):
        if script == "MaaEnd" and raw.get("sanity") is not None:
            try:
                sanity_val = int(raw["sanity"])
                cap_val = int(raw.get("sanity_cap") or 360)
            except (TypeError, ValueError):
                sanity_val = cap_val = None
            if sanity_val is not None and cap_val is not None:
                floored = raw.get("sanity_floored")
                if floored is None:
                    floored = bool(raw.get("sanity_exhausted")) and sanity_val == 0
                if not floored:
                    ref = finished
                    try:
                        if at := raw.get("sanity_read_at"):
                            ref = datetime.strptime(str(at), "%Y-%m-%d %H:%M:%S").replace(tzinfo=SERVER_TZ)
                    except ValueError:
                        pass
                    raw["sanity_full_at"] = _full_at_sentence(
                        sanity_val, cap_val, _END_SANITY_SEC_PER_POINT, ref)
        elif raw.get("okww_stamina_left") is not None:
            try:
                stamina_val = int(raw["okww_stamina_left"])
            except (TypeError, ValueError):
                stamina_val = None
            if stamina_val is not None:
                raw["sanity_full_at"] = _full_at_sentence(
                    stamina_val, _OKWW_STAMINA_CAP, _OKWW_SEC_PER_POINT, finished)
    return failed


def scan(history_root: Path, seen: set[str], maaend_dir: Path | None = None) -> list[RunRecord]:
    """Return the history.db records (AUTO-MAS v5.8.0-beta.2 on) not in `seen`, oldest first.
    `maaend_dir` goes to parse_db_record.

    A row whose 0.log is not there yet is waited out for 120 s: a run still being written
    would otherwise be booked without its log.
    """
    out: list[RunRecord] = []
    now = datetime.now(tz=SERVER_TZ).timestamp()
    _put_off.clear()
    taken: set[str] = set()
    for row in _db_rows(history_root):
        got = _db_identity(row, history_root)
        if got is None:
            continue
        rid_ = str(row[0])
        base = f"{got[2]}/{got[3]}/{got[4]}"
        suffix = f"-{rid_[:8]}" if base in taken else ""
        taken.add(base)
        if base + suffix in seen:
            _db_log_missing.pop(rid_, None)
            continue
        # The row is written after its 0.log (above); a 0.log still missing is waited out
        # for 120 s like the JSON layout's .log, then the run is booked without it.
        log_file = got[1].with_suffix(".log")
        if not log_file.exists():
            first = _db_log_missing.setdefault(rid_, now)
            if now - first < 120:
                _put_off.append(first + 120)
                continue
        else:
            _db_log_missing.pop(rid_, None)
        rec = parse_db_record(row, history_root, maaend_dir, suffix=suffix)
        if rec and rec.run_id not in seen:
            out.append(rec)
    _say_unparsed()
    out.sort(key=lambda r: r.started)
    return out


def next_moment(now: datetime) -> "tuple[datetime, str] | None":
    """When the loop must look at AUTO-MAS's records again for what the last scan could not
    book (engine.next_deadline): a record put off for its missing log, at the moment it is
    booked without it; a history.db read that failed, statestore.UNREAD_RETRY_S later (the
    same spacing as a refused state.json read; that is the read it was measured on). The
    directory watch wakes the loop on a write only, and neither case writes again, so both
    waited for the hour backstop (dispatch relay-audit-round2-1108 N-05). None when nothing
    is waiting."""
    from ark_relay.core.statestore import UNREAD_RETRY_S  # noqa: PLC0415 - keep this module's imports light
    cands = [(datetime.fromtimestamp(t, tz=SERVER_TZ), "补记缺日志的运行记录")
             for t in _put_off if t > now.timestamp()]
    if _db_fail_streak[0]:
        cands.append((now + timedelta(seconds=UNREAD_RETRY_S), "重读 AUTO-MAS 的 history.db"))
    return min(cands) if cands else None


def _say_unparsed() -> None:
    """One WARNING for the run records found since the last one whose file name no
    longer parses: the count and the first few names."""
    if not _unparsed_new:
        return
    names = sorted(_unparsed_new)
    _unparsed_new.clear()
    shown = "、".join(names[:3]) + (f" 等 {len(names)} 个" if len(names) > 3 else "")
    log.warning("%d 个运行记录的文件名认不出开始时间（AUTO-MAS 又改了命名？），没记进账本：%s",
                len(names), shown)


def log_tail(rec: RunRecord, lines: int = 60) -> str:
    """Last N meaningful log lines, for failure diagnosis.

    MaaFramework spams template-matcher errors that are noise, not causes.
    """
    if not rec.log_path:
        return ""
    try:
        text = rec.log_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    keep = [
        ln for ln in text.splitlines()
        if ln.strip() and "TemplateMatcher.cpp" not in ln
    ]
    return "\n".join(keep[-lines:])


class Source(Protocol):
    """Where new run records come from."""

    def fetch(self, seen: set[str]) -> list[RunRecord]: ...


class LocalSource:
    """Read AUTO-MAS history straight off the local disk."""

    def __init__(self, cfg: Config):
        if not cfg.history_dir:
            raise ValueError("local 模式需要 ARK_HISTORY_DIR")
        self.root = cfg.history_dir
        # MaaEnd's install: its framework log proves a full bag
        # (collector_maaend._maaend_fail_causes). Config resolves it from
        # AUTO-MAS when ARK_MAAEND_DIR is unset.
        self.maaend_dir = cfg.maaend_dir

    def fetch(self, seen: set[str]) -> list[RunRecord]:
        return collector.scan(self.root, seen, self.maaend_dir)


def record_to_payload(rec: RunRecord) -> dict:
    """Serialise a record for the wire."""
    return {
        "run_id": rec.run_id,
        "script": rec.script,
        "user": rec.user,
        "started": rec.started.isoformat(),
        "finished": rec.finished.isoformat(),
        "ok": rec.ok,
        "failed_tasks": rec.failed_tasks,
        "raw": rec.raw,
        # Carried so a held failure reloaded after a restart (pending is kept on
        # disk) still knows its times came from the filename (UTC+4 clock, hours
        # off), not from the log.
        "duration_known": rec.duration_known,
        # Carried so a record superseded by the next attempt stays one (not a
        # failure) in replays and in the daily report.
        "transitional": rec.transitional,
        "log_tail": "" if (rec.ok or rec.transitional)
                    else collector.log_tail(rec),
    }


def payload_to_record(p: dict) -> RunRecord:
    """Rebuild a record on the receiving side. Log tail rides along separately."""
    rec = RunRecord(
        run_id=str(p["run_id"]),
        script=str(p.get("script") or "未知"),
        user=str(p.get("user") or ""),
        started=datetime.fromisoformat(p["started"]).astimezone(SERVER_TZ),
        finished=datetime.fromisoformat(p["finished"]).astimezone(SERVER_TZ),
        ok=bool(p.get("ok")),
        failed_tasks=list(p.get("failed_tasks") or []),
        raw=dict(p.get("raw") or {}),
        log_path=None,
        # Absent in older payloads: default True.
        duration_known=bool(p.get("duration_known", True)),
        # Absent in older payloads: default False.
        transitional=bool(p.get("transitional", False)),
    )
    return rec

__all__ = ['AUTOMAS_NAME_TZ', 'flatten_drops', 'log_tail', 'maaend_unreachable', 'okww_info', 'parse_maa_log', 'parse_maaend_log', 'parse_okww_log', 'parse_db_record', 'parse_record', 'refresh_raw', 'scan']
