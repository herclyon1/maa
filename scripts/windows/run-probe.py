"""Print one ASCII-safe line per run record for a given day.

Runs on the game machine, called by scripts/mac/watch-run.sh. Everything is
decoded here and re-emitted as ASCII so no Chinese path, user directory or
failure string ever has to survive the machine's GBK console on its way out
over SSH - that round trip is what turned earlier watch loops into mojibake.

    python run-probe.py 2026-08-21

优先读取 AUTO-MAS v5.8+ `data/history.db` SQLite（UTC+4 营业日与 collector.py 完全对齐）；
若库文件缺失、缺 `records` 表、读取出错或当日无库记录，则回退扫描旧版 `history/<day>/*/*.json`。

Lines are `REC|stem|kind|ok|result`, or `UPD|stem|MaaEnd|1|result` for AUTO-MAS
installing a MaaEnd update (「[更新] Success!」 / 「[更新] 跳过更新」): not a run,
the same rule as the relay's collector (_judge_result, _UPDATE_FINE). A failed
update stays a REC with ok 0, as the relay books it.
"""
from datetime import datetime, timedelta, timezone
import glob
import json
import os
from pathlib import Path
import re
import sqlite3
import sys

HISTORY = r"D:\ark\automas\history"
# 与 relay/ark_relay/core/collector.py（AUTOMAS_NAME_TZ）对齐：AUTO-MAS 按东四区切营业日与命名
AUTOMAS_NAME_TZ = timezone(timedelta(hours=4))
# Mirrors relay/ark_relay/core/collector.py (_STAGE_PREFIX, _STAGE_LABELS,
# _UPDATE_LABEL, _UPDATE_FINE); this script runs alone on the machine, so it
# cannot import the relay.
STAGE_PREFIX = re.compile(r"^\[([^\]]*)\]\s*")
STAGE_LABELS = ("送货", "日常", "自动采集")
UPDATE_LABEL = "更新"
UPDATE_FINE = ("Success!", "跳过更新")


def judge(kind: str, result: str) -> "tuple[str, str]":
    """(tag, ok) for one record: tag REC or UPD, ok "1" / "0"."""
    text = result.strip()
    if kind == "MaaEnd" and (m := STAGE_PREFIX.match(text)):
        label, rest = m.group(1).strip(), text[m.end():].strip()
        if label == UPDATE_LABEL:
            return ("UPD", "1") if rest in UPDATE_FINE else ("REC", "0")
        if label in STAGE_LABELS:
            text = rest
    return "REC", "1" if text == "Success!" else "0"


def db_path(history_dir: "str | Path") -> Path:
    """推导与 `history/` 同级的 `data/history.db` 路径（与 collector._db_rows 一致）。"""
    return Path(history_dir).parent / "data" / "history.db"


def _parse_utc4_time(raw_time) -> "datetime | None":
    """解析 history.db 的 ISO 时间字段并转成东四区时间（无时区时按东四区补齐）。"""
    if not raw_time:
        return None
    try:
        at = datetime.fromisoformat(str(raw_time))
    except ValueError:
        return None
    if at.tzinfo is None:
        at = at.replace(tzinfo=AUTOMAS_NAME_TZ)
    return at.astimezone(AUTOMAS_NAME_TZ)


def _kind_from_script(script_name: str) -> str:
    """把 history.db 的 script_name 归一化为探针约定的脚本类别（MAA / MaaEnd / OK-WW）。"""
    name = str(script_name or "").strip()
    if name in ("MAA", "MaaEnd"):
        return name
    if name.startswith("OK-WW"):
        return "OK-WW"
    return name or "?"


def read_db_records(history_dir: "str | Path", day: str) -> "list[tuple[str, str, str, str, str]] | None":
    """优先只读查询 AUTO-MAS v5.8+ `data/history.db`；缺文件/缺表/库损坏时返回 None 触发 JSON 回退。"""
    db = db_path(history_dir)
    if not db.is_file():
        return None
    try:
        con = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
        try:
            rows = con.execute(
                "SELECT id, time, date, script_name, message FROM records ORDER BY timestamp, id"
            ).fetchall()
        finally:
            con.close()
    except (sqlite3.Error, OSError):
        return None

    out: list[tuple[str, str, str, str, str]] = []
    taken: set[str] = set()
    for rid, time_s, date_s, script_name, message in rows:
        at_u4 = _parse_utc4_time(time_s)
        # 营业日与 collector.py 对齐：优先表内 UTC+4 `date` 列，缺失时按东四区时间推导
        row_day = str(date_s or "").strip() or (at_u4.strftime("%Y-%m-%d") if at_u4 is not None else "")
        if day and row_day != day:
            continue
        kind = _kind_from_script(str(script_name or ""))
        base_name = str(script_name or kind)
        stem = f"{base_name}-{at_u4:%H-%M-%S}" if at_u4 is not None else f"{base_name}-{rid}"
        if stem in taken:
            stem = f"{stem}-{str(rid)[:8]}"
        taken.add(stem)
        result = str(message or "?")
        tag, ok = judge(kind, result)
        out.append((tag, stem, kind, ok, result))
    return out


def read_json_records(history_dir: "str | Path", day: str) -> "list[tuple[str, str, str, str, str]]":
    """回退读取旧版 `history/<day>/<user>/*.json` 目录布局。"""
    out: list[tuple[str, str, str, str, str]] = []
    for path in sorted(glob.glob(os.path.join(str(history_dir), day, "*", "*.json"))):
        try:
            with open(path, encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError):
            continue
        if "maa_result" in data:
            kind, result = "MAA", data.get("maa_result") or "?"
        elif "maaend_result" in data:
            kind, result = "MaaEnd", data.get("maaend_result") or "?"
        elif "general_result" in data:
            kind, result = "OK-WW", data.get("general_result") or "?"
        else:
            kind, result = "?", "?"
        tag, ok = judge(kind, str(result))
        out.append((tag, os.path.basename(path)[:-5], kind, ok, str(result)))
    return out


def collect_records(history_dir: "str | Path", day: str) -> "list[tuple[str, str, str, str, str]]":
    """先查 SQLite `data/history.db`，不可用或当日无记录时平滑回退旧 JSON 目录。"""
    db_rows = read_db_records(history_dir, day)
    if db_rows:
        return db_rows
    return read_json_records(history_dir, day)


def main() -> None:
    day = sys.argv[1] if len(sys.argv) > 1 else ""
    for tag, stem, kind, ok, result in collect_records(HISTORY, day):
        # json.dumps with ensure_ascii escapes every non-ASCII character.
        print("%s|%s|%s|%s|%s" % (tag, stem, kind, ok, json.dumps(result, ensure_ascii=True)))


if __name__ == "__main__":
    main()
