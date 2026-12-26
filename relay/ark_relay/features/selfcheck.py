"""After-shift check: the sign-off items the relay had no check of its own for.

scripts/mac/lib/healthcheck.py is the hand-run sign-off check. Everything else in it
is already judged by the relay itself (boot self-check, the daily report's relay
lines). These four were not, so they run here once after every
finished morning / evening shift. The 游戏-中继二 session's scope cut of 10-10 23:3x
listed six; 验收 dropped MAA's IfActivityFirst and IfFight on 10-11 (his own phone
settings - his 09-11 「管我刷什么干嘛」 - and the daily report is for him to read):

1. MAA's annihilation switch is not "Close" with this game-week not done
   (annihilation.WeeklyGate.switch_off_line - the same rule as the boot alarm);
2. (a note, not a fault) the one-shot 「下次跑完不关机」 mark is not armed when the shift ends (modes.skip_armed;
   armed, it skips this shift's power-off and the machine stays on until the next shift);
3. (a note, not a fault) debug mode is not on (modes.debug_active);
4. no test window run-one.sh opened is still open (report.test_windows).

When: the first tick after a scheduled shift on this boot has every script
recorded and its records seen landing (shutdown._not_shift returns None - which
already leaves out a run started by hand and a relay restarted after the shift).
Once per shift: the shift's due time is kept in state.json marks. It runs before
the daily report and the shutdown decision of that tick: the report then carries
the line, and the 「下次跑完不关机」 mark is read before the shutdown step spends it.

A due shift whose scripts all recorded but that _not_shift rules out (started by
hand, records not seen landing) gets one INFO line 「收工体检（晚班）这班没查：<why>」
instead, so the daily report says the shift went unchecked.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import subprocess
import sys
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path, PureWindowsPath
from ark_relay.core import config as names, texts

_log_shiftcheck = logging.getLogger("ark.shiftcheck")

MARK = "shiftcheck_shift"     # state.json marks: the due time of the last shift checked
_last_failure = [""]          # the last reason maybe_run could not tell whether a shift finished
_last_unjudged = [""]         # the last "<due> <why>" a due shift was said not to be judged
_last_broken = [""]           # the last "<due> <why>" the check itself crashed on


def judge(annihilation_line: "str | None", skip_armed: "bool | None", debug_on: bool,
          debug_until: "str | None", windows: list) -> list[Check]:
    """The four items from what was read. `annihilation_line` is switch_off_line's text
    ('' when the switch is fine, None when it could not be read); `skip_armed` /
    `debug_until` None: the state store could not be read - not known, so not 「对」."""
    still = [w for w in windows if isinstance(w, dict) and w.get("until") is None]
    # Items 2 and 3 are switches the owner sets himself (USER-SWITCHES.txt): on, they
    # hold (ok) and carry a detail, which summary prints as a note, never as 「不对」.
    return [
        Check(texts.SHIFTCHECK_ANNIHILATION, None if annihilation_line is None else not annihilation_line,
              texts.SHIFTCHECK_ANNIHILATION_UNREAD if annihilation_line is None else annihilation_line),
        Check(texts.SHIFTCHECK_SKIP, skip_armed is not None,
              texts.SHIFTCHECK_STATE_UNREAD if skip_armed is None else (texts.SHIFTCHECK_SKIP_ON if skip_armed else "")),
        Check(texts.SHIFTCHECK_DEBUG, debug_until is not None,
              texts.SHIFTCHECK_STATE_UNREAD if debug_until is None else (texts.shiftcheck_debug_on(debug_until) if debug_on else "")),
        Check(texts.SHIFTCHECK_TEST_WINDOW, not still,
              f"{str(still[0].get('since') or '') or '时刻没记'} 起开着，这期间跑的记录不进日报正文" if still else ""),
    ]


def summary(shift: str, checks: list[Check]) -> str:
    return texts.shiftcheck_summary(
        shift, len(checks),
        [(c.name, c.detail) for c in checks if c.ok is False],
        [(c.name, c.detail) for c in checks if c.ok is None],
        [(c.name, c.detail) for c in checks if c.ok is True and c.detail],
    )


def read(eng, now: datetime) -> list[Check]:
    """Read the four items on the machine and judge them."""
    from ark_relay.core.statestore import StateCorruptError  # noqa: PLC0415
    from ark_relay.features import modes, report  # noqa: PLC0415
    state_dir = eng.cfg.state_dir
    gate = getattr(eng, "_annihilation", None)
    try:
        ann = gate.switch_off_line(now) if gate is not None else None
    except Exception as exc:  # noqa: BLE001 - an unreadable switch is a 「判不了」, not a crash
        _log_shiftcheck.warning("收工体检：剿灭开关读不到（%s: %s）", type(exc).__name__, exc)
        ann = None
    try:
        armed = modes.skip_armed(state_dir)
    except StateCorruptError as exc:
        _log_shiftcheck.debug("收工体检读取跳过关机标记失败：%s", exc)
        _log_shiftcheck.error("收工体检读取跳过关机记录失败，这一项记成不对", exc_info=True)
        armed = None
    dbg_on = modes.debug_active(state_dir, now)
    try:
        dbg_until = modes.debug_until(state_dir)
    except StateCorruptError as exc:
        _log_shiftcheck.debug("收工体检读取调试模式截止时刻失败：%s", exc)
        _log_shiftcheck.error("收工体检读取调试模式截止时刻失败，这一项记成不对", exc_info=True)
        dbg_until = None
    return judge(ann, armed, dbg_on, dbg_until, report.test_windows(state_dir))


def finished_shift(eng, now: datetime) -> "dict | None":
    """The scheduled shift on this boot that has just finished (the latest-due queue of
    it), or None when none has (the same test the shutdown decision uses)."""
    from ark_relay.features import shutdown  # noqa: PLC0415
    booted = eng._boot_time(now)
    shift = shutdown._shift_queues(eng, now, booted) if booted is not None else None
    if not shift:
        return None
    last = max(shift, key=lambda q: q["due"])
    reason = shutdown._not_shift(eng, now, eng._recent_entries(now), booted, shift)
    # 「shift-held」: the shift finished; only its power-off was cancelled (1075) or never went down.
    if reason is None or reason[0] == "shift-held":
        return last
    code, why = reason
    if code == "not-shift":
        # Due, every script recorded, yet not a shift that may be judged (started by
        # hand, records not seen landing): one line per shift and reason, so the daily
        # report shows the shift was skipped rather than nothing at all.
        said = f"{last['due'].isoformat()} {why}"
        if _last_unjudged[0] != said:
            _last_unjudged[0] = said
            shift_name = names.canonical(str(last.get("name") or "")).strip("?") or (
                names.MORNING if last["due"].hour < 12 else names.EVENING)   # plan gives "?" for no name
            _log_shiftcheck.info("%s%s）这班没查：%s", texts.SHIFTCHECK_HEAD, shift_name, why)
    return None


LEAD = timedelta(minutes=5)
_GAMES = {"MAA": ("明日方舟", "sanity_spent", 360), "MaaEnd": ("终末地", "maaend_sanity_spent", 432),
          "OK-WW": ("鸣潮", "okww_stamina_spent", 360)}


def _before_shift(eng, now):
    """由开班时刻唤醒，重启不覆盖已取得的班前读数。"""
    from ark_relay.core import plan  # noqa: PLC0415
    from ark_relay.features import resources  # noqa: PLC0415
    if not (getattr(eng.cfg, "skland_token", "") or resources.kuro_session(eng.cfg)):
        return
    for q in plan.recent_due_queues(eng.cfg.automas_dir, now + LEAD, window_minutes=5):
        key = q["due"].isoformat()
        if getattr(eng, "_official_due", None) == key:
            return
        store = eng.state.store
        if (store.get("queues", "shift_official") or {}).get("due") != key:
            games = _GAMES.keys() & set(q["kinds"])
            store.set("queues", "shift_official", {"due": key, "games": resources.shift_readings(eng.cfg, games)})
        eng._official_due = key
        return


def _compare_progress(game, before, after, entries):
    from ark_relay.features import activity, shutdown  # noqa: PLC0415
    name, cost, seconds = _GAMES[game]
    name += "官服进度"
    if not before or not after or not entries:
        return Check(name, None, "缺班前或班后读数，或没有可对照的运行记录")
    if any(before[k] != after[k] for k in ("role", "cap", "total")) or len({e.get("user") for e in entries}) > 1:
        return Check(name, None, "角色或进度上限不一致")
    first = min(shutdown._entry_time(e) for e in entries)
    last = max(shutdown._entry_time(e, "finished") for e in entries)
    if not (activity._wuwa_reset_boundary(first).timestamp() <= before["saved"] <= before["at"] <= first.timestamp()
            <= last.timestamp() <= after["saved"] <= after["at"] + 5 and after["at"] >= last.timestamp()
            and after["saved"] < (activity._wuwa_reset_boundary(first) + timedelta(days=1)).timestamp()):
        return Check(name, None, "存档跨日或未覆盖本班")
    detail = f"体力 {before['energy']}→{after['energy']}，日常 {before['daily']}→{after['daily']}"
    raws = [e.get("raw") or {} for e in entries]
    if any(not e.get("ok") or e.get("incomplete") or not e.get("duration_known") for e in entries):
        return Check(name, None, detail + "，运行未完成或缺少结束时刻")
    if game == "MAA" and not any(r.get("fight_state") == "fought" for r in raws):
        return Check(name, None, detail + "，本班没有确认要打的理智作战")
    if after["daily"] < before["daily"]:
        return Check(name, None, detail + "，进度倒退")
    if after["energy"] < before["energy"] or after["daily"] > before["daily"]:
        return Check(name, True, detail)
    spent = sum(int(r.get(cost) or 0) for r in raws)
    recover = (after["at"] - before["at"] + seconds - 1) // seconds
    if (game == "OK-WW" and before["daily"] < before["total"]
            and any((r.get("okww_daily_points") or 0) >= before["total"] and not r.get("okww_daily_done_at_start") for r in raws)):
        return Check(name, False, detail + "，本地称日常已经满分")
    if (spent <= recover or before["energy"] < spent or after["energy"] > before["energy"] + recover
            or any(r.get(k) for r in raws for k in ("medicine_used", "maaend_medicine", "maaend_sanity_runs_only",
                                                      "okww_backup_spent", "maa_sanity_short", "annihilation"))):
        return Check(name, None, detail + "，体力消耗和补充无法分清")
    return Check(name, False, detail + f"，本地称消耗 {spent}，自然最多恢复 {recover}")


def _official_checks(eng, last, now):
    from ark_relay.features import resources, shutdown  # noqa: PLC0415
    if not (getattr(eng.cfg, "skland_token", "") or resources.kuro_session(eng.cfg)):
        return []
    saved = eng.state.store.get("queues", "shift_official") or {}
    baseline = saved.get("games", {}) if saved.get("due") == last["due"].isoformat() else {}
    games = [g for g in _GAMES if g in last.get("kinds", ())]
    entries = eng._recent_entries(now)
    off = shutdown._off_shift(eng, entries)
    after = resources.shift_readings(eng.cfg, games)
    since = last["due"] - LEAD
    return [_compare_progress(g, baseline.get(g), after.get(g),
                              [e for e in entries if e["script"] == g and id(e) not in off and not e.get("transitional")
                               and since <= shutdown._entry_time(e) <= now]) for g in games]


def maybe_run(eng, now: datetime) -> "list[Check] | None":
    """Run the check once for a shift that just finished. Returns the checks, or None
    when there was nothing to do now. Never raises."""
    try:
        _before_shift(eng, now)
    except Exception as exc:
        _log_shiftcheck.info("班前官服进度无法核实（%s）", type(exc).__name__)
    try:
        last = finished_shift(eng, now)
        if last is None:
            return None
        key, store = last["due"].isoformat(), eng.state.store
        if store.get("marks", MARK) == key:
            return None
        shift = names.canonical(str(last.get("name") or "")).strip("?") or (
            names.MORNING if last["due"].hour < 12 else names.EVENING)
    except Exception as exc:  # noqa: BLE001
        # Asked again on every tick: logged once per distinct failure, not once a tick.
        why = f"{type(exc).__name__}: {exc}"
        if _last_failure[0] != why:
            _last_failure[0] = why
            _log_shiftcheck.exception("收工体检：判不了这班跑完没有，这一轮不查")
        return None
    _last_failure[0] = ""
    try:
        checks = read(eng, now)
    except Exception as exc:  # noqa: BLE001
        # Not marked: the next tick checks this shift again. Said once per failure.
        said = f"{key} {type(exc).__name__}: {exc}"
        if _last_broken[0] != said:
            _last_broken[0] = said
            _log_shiftcheck.exception(texts.shiftcheck_broken(shift))
        return []
    _last_broken[0] = ""
    try:
        external = _official_checks(eng, last, now)
    except Exception as exc:
        external = [Check("官服进度", None, type(exc).__name__)]
    try:
        store.set("marks", MARK, key)       # marked once the shift is judged
    except Exception:  # noqa: BLE001 - the verdict below still goes out
        _log_shiftcheck.warning("收工体检：这班查过的记号没写进状态记录，下一轮会再查一次", exc_info=True)
    msg = summary(shift, checks)
    for c in external:
        state = "有进展" if c.ok else ("无法核实" if c.ok is None else "与本地记录矛盾")
        msg += f"；{c.name}{state}（{c.detail}）"
    if any(c.ok is False for c in external):
        from ark_relay.features import errwatch  # noqa: PLC0415
        _log_shiftcheck.error(msg, extra=errwatch.alarm(f"{shift}游戏进度与本地记录矛盾", msg))
    else:
        (_log_shiftcheck.info if all(c.ok is True for c in checks) else _log_shiftcheck.warning)(msg)
    return checks + external


_log_tape = logging.getLogger("ark.tape")

BEIJING = timezone(timedelta(hours=8))
DIR = "tape"
DAY_CAP_BYTES = 4 * 1024 * 1024
# Day files kept, today included: two weeks of days to pull and replay.
KEEP_DAYS = 14
# A body longer than this is kept as an excerpt (`cut`) plus the hash of the whole.
# Measured in the same replay: the biggest single answer was 210 425 bytes (a banner
# source); every answer of those days fits whole.
BODY_CAP = 256 * 1024
# AUTO-MAS config files the relay reads (grep "...Config.json" over relay/: only these).
CONFIG_FILES = ("queues.yaml", "scripts.yaml", "plans.yaml")
_DAY_FILE = re.compile(r"^(\d{8})\.jsonl$")
_ERROR_CAP = 300

# ---------------------------------------------------------------- masking
# (name, pattern, replacement). The lookahead keeps an already masked value from
# matching again; values are token characters only. relay/tests/daysim/slice.py imports
# this tuple, so the corpus and the tape mask the same shapes.
SECRET_PATTERNS = (
    ("cos-akid", rb"AKID(?!REDACTED)[0-9A-Za-z]{12,}", rb"AKIDREDACTED"),
    ("cos-signature", rb"(q-signature=)(?!REDACTED)[0-9a-fA-F]{16,}", rb"\1REDACTED"),
    ("wecom-webhook-key", rb"(webhook/send\?key=)(?!REDACTED)[0-9A-Za-z-]{16,}", rb"\1REDACTED"),
    ("wecom-corpsecret", rb"(corpsecret=)(?!REDACTED)[0-9A-Za-z_-]{16,}", rb"\1REDACTED"),
    ("access-token", rb"(access_token=)(?!REDACTED)[0-9A-Za-z_-]{16,}", rb"\1REDACTED"),
    ("serverchan-key", rb"\bSCT(?!REDACTED)[0-9A-Za-z]{16,}", rb"SCTREDACTED"),
    ("github-token", rb"\bgh[pousr]_[0-9A-Za-z]{30,}", rb"ghx_REDACTED"),
    ("api-key", rb"\bsk-(?!REDACTED)[0-9A-Za-z_-]{30,}", rb"sk-REDACTED"),
    ("cdk", rb"(?i)(cdk[\"']?\s*[:=]\s*[\"']?)(?!REDACTED)[0-9A-Za-z]{16,}", rb"\1REDACTED"),
)
_SECRET_RES = [(re.compile(p.decode("ascii")), r.decode("ascii")) for _n, p, r in SECRET_PATTERNS]
# The game UID as OK-WW's OCR reads it off the screen: the label, a colon, the digits
# (lint-repo.sh item 3). The digits become UIDREDACT cut to their length.
UID_RE = re.compile("(特征码(?::|：) *)([0-9]+)")
MASK = "<已隐藏>"          # scripts/mac/redact.py's MASK
# scripts/mac/redact.py SECRET_KEY_HINTS / SECRET_KEY_ALLOW (test_verify.py keeps them equal).
KEY_HINTS = ("key", "cdk", "secret", "token", "password", "passwd", "credential",
             "sendkey", "webhook", "cookie", "authorization", "auth", "corpsecret",
             "apikey", "access", "private", "signature")
KEY_ALLOW = ("keyboard", "keymap", "hotkey", "keyword", "monkey", "keep",
             "accesskeytype", "privateworld")


def mask_text(s: str) -> str:
    """Every SECRET_PATTERNS shape and the game UID masked in `s`."""
    for rx, rep in _SECRET_RES:
        s = rx.sub(rep, s)
    return UID_RE.sub(lambda m: m.group(1) + ("UIDREDACT" * 4)[:len(m.group(2))], s)


def mask_json(obj):
    """A JSON value with every secret-named non-empty string replaced by MASK
    (scripts/mac/redact.py walk) and every other string through mask_text."""
    if isinstance(obj, dict):
        return {k: (MASK if isinstance(v, str) and v and (kl := str(k).lower())
                    and not any(a in kl for a in KEY_ALLOW) and any(h in kl for h in KEY_HINTS)
                    else mask_json(v)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [mask_json(v) for v in obj]
    return mask_text(obj) if isinstance(obj, str) else obj


# ---------------------------------------------------------------- the file
_lock = threading.Lock()
_st: dict = {"dir": None, "automas_dir": None, "day": None, "size": 0, "full": False,
             "last": {}, "events": set(), "config": False}


def _now(now: "datetime | None") -> datetime:
    return (now or datetime.now(timezone.utc)).astimezone(BEIJING)


def _err(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"[:_ERROR_CAP]


def install(state_dir, automas_dir=None, now: "datetime | None" = None) -> None:
    """Start the tape in <state_dir>/tape: a `boot` line and, unless today's tape has
    them already, AUTO-MAS's config files."""
    try:
        with _lock:
            _st.update(dir=Path(state_dir) / DIR, automas_dir=Path(automas_dir) if automas_dir else None,
                       day=None, size=0, full=False, last={}, events=set(), config=False)
        _write({"kind": "boot", "pid": os.getpid()}, now)
    except Exception as exc:  # noqa: BLE001 - recording never stops the relay
        _log_tape.debug("tape install: %s", exc)


def uninstall() -> None:
    """Back to recording nothing (the tests' tear-down)."""
    with _lock:
        _st.update(dir=None, automas_dir=None, day=None, last={}, events=set())


def _write(rec: dict, now: "datetime | None") -> None:
    """Append one line to the day's file; opening a new day prunes old files and adds
    the config snapshot when the day has none."""
    t = _now(now)
    day, stamp = t.strftime("%Y%m%d"), t.isoformat(timespec="milliseconds")
    with _lock:
        d = _st["dir"]
        if d is None:
            return
        if _st["day"] != day:
            d.mkdir(parents=True, exist_ok=True)
            p = d / f"{day}.jsonl"
            size, full, has_config, last, events = 0, False, False, {}, set()
            if p.exists():
                data = p.read_bytes()
                if data and not data.endswith(b"\n"):
                    # A line cut by a power-off: end it, so the next line starts a line of its own.
                    with open(p, "ab") as f:
                        f.write(b"\n")
                    data += b"\n"
                size, full, has_config = len(data), b'"kind":"truncated"' in data[-200:], b'"kind":"config"' in data
                for ln in data.splitlines():
                    try:
                        r = json.loads(ln)
                        if r.get("kind") in ("mas", "web"):
                            k = (r["kind"], r.get("path") or r.get("url"),
                                 json.dumps(r.get("req"), sort_keys=True, ensure_ascii=False))
                            fp = (f"error|{r.get('status')}|{str(r['error']).split(':', 1)[0]}"
                                  if "error" in r else f"{r.get('status')}|{r['sha256']}")
                            last[k] = {"fp": fp, "seen": datetime.fromisoformat(r["t"]), "n": 0}
                        elif r.get("kind") == "syslog":
                            events.update(hashlib.sha256(mask_text(x).encode("utf-8")).hexdigest()
                                          for x in r.get("events") or [])
                    except (ValueError, TypeError, KeyError, AttributeError):
                        continue
            _st.update(day=day, size=size, full=full, last=last, events=events, config=has_config)
            oldest = (t - timedelta(days=KEEP_DAYS - 1)).strftime("%Y%m%d")
            for old_p in d.iterdir():
                if (m := _DAY_FILE.match(old_p.name)) and m.group(1) < oldest:
                    try:
                        old_p.unlink()
                    except OSError as exc:
                        _log_tape.debug("tape: cannot delete %s: %s", old_p, exc)
        recs = [{"t": stamp, **rec}]
        if not _st["config"]:
            _st["config"] = True
            if (base := _st["automas_dir"]) is not None:
                for name in CONFIG_FILES:
                    cp = base / "config" / name
                    try:
                        raw = cp.read_bytes()
                        mt = datetime.fromtimestamp(cp.stat().st_mtime, BEIJING).isoformat(timespec="seconds")
                        recs.append({"t": stamp, "kind": "config", "file": name, "mtime": mt,
                                     "len": len(raw), "sha256": hashlib.sha256(raw).hexdigest(), **_content(raw)})
                    except OSError as exc:
                        recs.append({"t": stamp, "kind": "config", "file": name, "error": _err(exc)})
        for item in recs:
            _append(d, day, item, stamp)


def _append(d: Path, day: str, item: dict, stamp: str) -> None:
    if _st["full"]:
        return
    line = mask_text(json.dumps(item, ensure_ascii=False, separators=(",", ":"))) + "\n"
    n = len(line.encode("utf-8"))
    if _st["size"] + n > DAY_CAP_BYTES:
        line = mask_text(json.dumps({"t": stamp, "kind": "truncated", "cap": DAY_CAP_BYTES},
                                    ensure_ascii=False, separators=(",", ":"))) + "\n"
        _st["full"], n = True, len(line.encode("utf-8"))
    with open(d / f"{day}.jsonl", "a", encoding="utf-8", newline="\n") as f:
        f.write(line)
    _st["size"] += n


# ---------------------------------------------------------------- what gets recorded
def _content(raw: bytes) -> dict:
    """The content as `json` / `text`, or an `excerpt` with `cut` past BODY_CAP."""
    text = raw.decode("utf-8-sig", "replace")
    if len(raw) > BODY_CAP:
        return {"excerpt": mask_text(text[:BODY_CAP]), "cut": True}
    try:
        return {"json": mask_json(json.loads(text))}
    except ValueError:
        return {"text": mask_text(text)}


def answer(kind: str, where: str, *, req=None, body=None, resp=None, error: "BaseException | None" = None,
           now: "datetime | None" = None) -> None:
    """One answer the relay received: `kind` "mas" (where = API path) or "web" (where =
    URL); `req` the request body; `body` the received bytes / text and `resp` the
    response (for its status), or `error` the exception the call raised (an HTTPError's
    code becomes `status`)."""
    try:
        if _st["dir"] is None:
            return
        rec: dict = {"kind": kind, ("path" if kind == "mas" else "url"): mask_text(str(where))}
        if req:
            if isinstance(req, (bytes, bytearray)):
                rs = bytes(req).decode("utf-8", "replace")
                try:
                    rec["req"] = mask_json(json.loads(rs))
                except ValueError:
                    rec["req"] = mask_text(rs)
            else:
                rec["req"] = mask_json(req)
        src = error if error is not None else resp
        st = next((v for attr in ("status", "code") if isinstance(v := getattr(src, attr, None), int)), None)
        if st is not None:
            rec["status"] = st
        raw = b""
        if error is not None:
            rec["error"] = _err(error)
            fp = f"error|{rec.get('status')}|{str(rec['error']).split(':', 1)[0]}"
        else:
            raw = body.encode("utf-8") if isinstance(body, str) else bytes(body or b"")
            sha = hashlib.sha256(raw).hexdigest()
            rec.update(len=len(raw), sha256=sha)
            fp = f"{rec.get('status')}|{sha}"
        key = (rec["kind"], rec.get("path") or rec.get("url"),
               json.dumps(rec.get("req"), sort_keys=True, ensure_ascii=False))
        # The content is masked and parsed only when the line is written.
        _changed(rec, key, fp, now, more=None if error is not None else lambda: _content(raw))
    except Exception as exc:  # noqa: BLE001 - recording never stops the relay
        _log_tape.debug("tape %s %s: %s", kind, where, exc)


def _changed(rec: dict, key, fp: str, now, more=None) -> None:
    """Write `rec` (plus `more()`) unless the last answer recorded today for `key` had
    fingerprint `fp`."""
    t = _now(now)
    day = t.strftime("%Y%m%d")
    with _lock:
        last = _st["last"].get(key) if _st["day"] == day else None
        if last is not None and last["fp"] == fp:
            last["seen"], last["n"] = t, last["n"] + 1
            return
    if more is not None:
        rec.update(more())
    if last is not None:
        rec.update(prev_seen=last["seen"].isoformat(timespec="milliseconds"), repeats=last["n"])
    _write(rec, now)
    with _lock:
        if _st["day"] == day:
            _st["last"][key] = {"fp": fp, "seen": t, "n": 0}


def syslog(ids, window_s, xmls: "list[str] | None", error: "BaseException | None" = None,
           now: "datetime | None" = None) -> None:
    """One read of the System log (shutdown.shutdown_event_xml): the events not yet on
    today's tape, or the read's failure (written again only once it changes)."""
    try:
        if _st["dir"] is None:
            return
        base = {"kind": "syslog", "ids": [int(i) for i in ids], "window_s": int(window_s)}
        if xmls is None:
            why = _err(error) if error is not None else "unreadable"
            _changed({**base, "error": why}, ("syslog-error",), why.split(":", 1)[0], now)
            return
        day = _now(now).strftime("%Y%m%d")
        shas = [hashlib.sha256(mask_text(x).encode("utf-8")).hexdigest() for x in xmls]
        with _lock:
            seen = _st["events"] if _st["day"] == day else set()
            new = [x for x, h in zip(xmls, shas, strict=True) if h not in seen]
        if not new:
            return
        _write({**base, "events": new}, now)
        with _lock:
            if _st["day"] == day:
                _st["events"].update(shas)
                _st["last"].pop(("syslog-error",), None)
    except Exception as exc:  # noqa: BLE001 - recording never stops the relay
        _log_tape.debug("tape syslog: %s", exc)


log = logging.getLogger("ark.selfcheck")

AUTOMAS_TASK = "AUTO-MAS_AutoStart"
_is_file = os.path.isfile      # tests replace it: the launcher path is a Windows path


# The update settings the switch-over handed AUTO-MAS (relay/handover/automas_handover.py
# steps 10a and 10b; the relay's own client updates were removed, da65e68d and a0a7b7f2):
# (script name, setting path, what it does in plain words, holds when).
HANDED_UPDATES = (
    ("MAA", "Run.IfCheckGameUpdate", "明日方舟开跑前查客户端有没有新版", lambda v: v is True),
    ("MAA", "Run.IfAutoInstallGameApk", "明日方舟有新版就自己装上", lambda v: v is True),
    ("OK-WW", "Game.Enabled", "鸣潮由调度程序开关游戏", lambda v: v is True),
    ("OK-WW", "Game.Path", "鸣潮官方启动器的位置",
     lambda v: isinstance(v, str) and PureWindowsPath(v).name.lower() == "launcher.exe" and _is_file(v)),
    ("OK-WW", "Game.IfAutoUpdate", "鸣潮开跑前更新客户端", lambda v: v is True),
)
UPDATES_NAME = "调度程序还管着两个游戏客户端的更新（明日方舟、鸣潮）"


def _handed_updates_gaps(scripts: dict) -> list[str]:
    """The HANDED_UPDATES settings that are not as handed over, in plain words; [] when
    all hold. `scripts` is /api/scripts/get's data: {script id: {Info/info, Run/run, Game/game_options, ...}}."""
    from ark_relay.core import mastercfg  # noqa: PLC0415
    by_name = {mastercfg.script_name(sc).lower(): sc
               for sc in scripts.values() if isinstance(sc, dict)}
    gaps = []
    for script, path, words, holds in HANDED_UPDATES:
        sc = by_name.get(script.lower())
        if sc is None:
            gaps.append(f"{words}：调度程序里没有 {script} 这个脚本")
            continue
        grp, _, key = path.partition(".")
        value = mastercfg.field_get(mastercfg.group_dict(sc, grp), key) if key else sc.get(grp)
        if holds(value):
            continue
        # The path itself is left out: a folder name like 「Wuthering Waves」 is English.
        now = ("读不到这一项" if value is None
               else ("开着" if value else "关着") if isinstance(value, bool)
               else ("指的不是官方启动器，或者那个文件已经不在了" if value else "空着") if path.endswith(".Path")
               else f"现在是「{value}」")
        gaps.append(f"{words}：{now}")
    return gaps


@dataclass
class Check:
    name: str      # plain language, shown in the alarm
    ok: "bool | None"   # None: cannot be judged because a check it depends on failed
    detail: str = ""


def _writable(d: "Path | None") -> tuple[bool, str]:
    if not d:
        return False, "没配置"
    try:
        Path(d).mkdir(parents=True, exist_ok=True)
        probe = Path(d) / ".selfcheck-probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        return True, ""
    except OSError as exc:
        return False, type(exc).__name__


def _has_module(name: str) -> bool:
    import importlib.util  # noqa: PLC0415
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


# Python packages the relay imports lazily, so a missing one fails only when the
# code that needs it runs: (import name, pip package, what it is used for).
NEEDED_MODULES = (("PIL", "Pillow", "读官方长图（卡池几点几分）、压缩报警截图"),)


VIRT_NAME = "雷电模拟器能用上硬件加速（系统没开「基于虚拟化的安全」）"
_VIRT_PS = ("$d = Get-CimInstance -Namespace root\\Microsoft\\Windows\\DeviceGuard -ClassName Win32_DeviceGuard "
            "-ErrorAction Stop; $c = Get-CimInstance Win32_ComputerSystem -ErrorAction Stop; "
            "'VBS=' + $d.VirtualizationBasedSecurityStatus + ' HV=' + $c.HypervisorPresent")


def _live_automas_version() -> str:
    """The running AUTO-MAS's own version ('' when it cannot be asked)."""
    try:
        from ark_relay.features.preupdate import _live_version  # noqa: PLC0415
        return _live_version()
    except Exception:  # noqa: BLE001 - unknown: the items new in a version are not judged
        return ""


def _contract(cfg, contract=None, version: "str | None" = None) -> "tuple[Check, list[str]]":
    """(the check, its plain lines per feature that cannot be read) - every AUTO-MAS setting
    the relay reads is where it looks (mascontract.check).

    Not judged (None) when no file could tell: the settings folder or a file is unreadable
    (the queue line above covers that) and nothing was found missing, or the files hold no
    script, queue or plan at all. `contract` replaces mascontract.check in tests."""
    from ark_relay.core import mastercfg as mascontract  # noqa: PLC0415
    name = texts.MAS_CONTRACT_CHECK
    try:
        adir = getattr(cfg, "automas_dir", None)
        res = contract(adir) if contract is not None else mascontract.check(
            adir, _live_automas_version() if version is None else version)
    except Exception as exc:  # noqa: BLE001 - reported, not raised
        return Check(name, False, f"核对时出了 {type(exc).__name__}"), []
    if res.missing:
        return Check(name, False, texts.mas_contract_detail(res)), texts.mas_contract_lines(res.missing)
    if res.unreadable or not res.judged:
        return Check(name, None, "判不了：" + (
            texts.mas_contract_detail(res) if res.unreadable else "设置里一个脚本、队列都没有")), []
    return Check(name, True), []


def contract_check(cfg, contract=None) -> Check:
    """The self-check line for the AUTO-MAS settings the relay reads (_contract)."""
    return _contract(cfg, contract)[0]


def run(cfg, *, procs=None, mas_up=None, schedule=None, channels=None,
        run_ok=None, proc_probe=None, has_module=_has_module, contract=None, mas_waited: float = 0.0,
        virt=None) -> list[Check]:
    """All checks, in the order they are reported. Dependencies are injectable for tests.

    `mas_waited`: seconds the boot step waited for AUTO-MAS to answer before this ran
    (boot_stages.await_backend); said in the not-answering line."""
    from ark_relay.core import desktop as _procs, mastercfg, plan, winproc  # noqa: PLC0415
    from ark_relay.features import commands  # noqa: PLC0415
    from ark_relay.features.automas_keeper import is_backend  # noqa: PLC0415
    if proc_probe is not None:
        ok_proc, why_proc = proc_probe()
    else:
        # 通过 Win32 原生 winproc.snapshot() 核验本机程序列表可读（零 tasklist 子进程）。
        state, snap_rows = winproc.snapshot()
        ok_proc, why_proc = (
            (False, "程序列表读不到（系统读取失败）") if state is winproc.ProcState.UNKNOWN
            else (False, "程序列表读回来是空的") if not snap_rows else (True, "")
        )
    rows = (procs or (lambda: _procs.python_processes(warn=False)))()
    why_procs = f"（{w}）" if (w := _procs.last_failure()) else ""
    up = bool((mas_up or commands.mas_up)())
    if run_ok is not None:
        ok_task, why_task = run_ok(["schtasks", "/query", "/tn", AUTOMAS_TASK])
    else:
        try:
            r = subprocess.run(["schtasks", "/query", "/tn", AUTOMAS_TASK], capture_output=True, timeout=25)
            ok_task, why_task = r.returncode == 0, f"退出码 {r.returncode}"
        except (OSError, subprocess.SubprocessError) as exc:
            ok_task, why_task = False, type(exc).__name__
    # Not answering is the line above's failure: this one cannot be judged then (None).
    if not up:
        upd_chk = Check(UPDATES_NAME, None, "判不了：调度程序没应答")
    else:
        try:
            scripts_data = commands._mas("/api/scripts/get")["data"]
            gaps = list(dict.fromkeys([
                *_handed_updates_gaps(scripts_data),
                *mastercfg.check_maaend_preupdate(getattr(cfg, "automas_dir", None), scripts=scripts_data),
            ]))
            upd_chk = Check(UPDATES_NAME, not gaps,
                            "；".join(gaps) + ("——这个游戏出新版时没人更新客户端" if gaps else ""))
        except Exception as exc:  # noqa: BLE001 - reported, not raised
            upd_chk = Check(UPDATES_NAME, False, f"读不到调度程序的脚本设置（{type(exc).__name__}）")
    try:
        sched = (schedule or (lambda: plan.schedule(getattr(cfg, "automas_dir", None))))()
        why_sched = "" if sched else NO_TIMED_QUEUE
    except Exception as exc:  # noqa: BLE001 - reported, not raised
        sched, why_sched = None, type(exc).__name__
    log_file = os.environ.get("ARK_LOG_FILE", "")
    ok_log, why_log = (False, "没配置") if not log_file else _writable(Path(log_file).parent)
    ok_state, why_state = _writable(getattr(cfg, "state_dir", None))
    hist = getattr(cfg, "history_dir", None)
    try:
        if virt is not None:
            virt_out = virt()
        else:
            from ark_relay.core.desktop import resolve_pwsh  # noqa: PLC0415
            from ark_relay.features.preupdate import PWSH_GUARD_S  # noqa: PLC0415
            r = subprocess.run([str(resolve_pwsh()), "-NoProfile", "-Command", _VIRT_PS],
                               capture_output=True, text=True, timeout=PWSH_GUARD_S,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            if r.returncode != 0:
                raise subprocess.SubprocessError(f"pwsh 退出码 {r.returncode}：{(r.stderr or '').strip()[:200]}")
            virt_out = (r.stdout or "").strip()
    except (OSError, subprocess.SubprocessError) as exc:
        virt_chk = Check(VIRT_NAME, None, f"判不了：问系统没问出来（{type(exc).__name__}）")
    else:
        m = re.search(r"VBS=(\d)\s+HV=(\w+)", virt_out or "")
        virt_chk = (
            Check(VIRT_NAME, None, "判不了：系统没答出来") if not m
            else Check(VIRT_NAME, False, "系统打开了「基于虚拟化的安全」：雷电只能走慢路，早上头一次冷开机从 20 多秒"
                       "拖到 70 多秒，还会弹「系统界面没有响应」挡住游戏。11-04 晚系统自己开过一次，关它要改系统的安全设置") if m.group(1) == "2"
            else Check(VIRT_NAME, False, "有别的虚拟化软件占着硬件加速：雷电只能走慢路，冷开机会慢好几倍") if m.group(2).lower() == "true"
            else Check(VIRT_NAME, True)
        )
    # Without the process table this cannot be judged (None), so an unreadable
    # table is one failure, not two.
    return [
        Check("看得到机器上在跑哪些程序", ok_proc, why_proc),
        Check("读得到每个程序是怎么启动的（系统自带的那条路）", rows is not None,
              "" if rows is not None else f"读不到{why_procs}——看门狗只能靠调度程序有没有应答来判断，它退出时不会立刻察觉；"
              "调度程序的后台程序在不在跑也就判不了"),
        Check("调度程序有应答", up, "开机后中继叫过它一次" + (f"，又等了 {mas_waited:.0f} 秒" if mas_waited else "") + "，仍然没有应答"),
        Check("调度程序的后台程序在跑", None if rows is None else any(is_backend(c) for _, c in rows),
              "判不了：程序列表读不到" if rows is None else "在跑的程序里没有它的后台"),
        Check("调度程序的开机任务计划还在", ok_task, why_task),
        upd_chk,
        Check("队列的排期读得到、至少一条开着定时", bool(sched), why_sched),
        contract_check(cfg, contract),
        Check("日志文件所在目录能写", ok_log, why_log),
        Check("状态目录能写", ok_state, why_state),
        Check("调度程序的历史目录在", bool(hist) and Path(hist).is_dir(), "" if hist else "没配置"),
        Check("至少一条通知通道配好了", bool(channels() if channels else []), "一条都没配，报警发不出去"),
        Check("手机通道配好了", bool(getattr(cfg, "phone_topic", "") and getattr(cfg, "phone_pin", "")), "手机页会一直显示关机"),
        *[Check(f"中继装了读图组件（{used}）", bool(has_module(mod)), f"没装：用中继那份 python.exe 跑 pip install {pkg}")
          for mod, pkg, used in NEEDED_MODULES],
        virt_chk,
    ]


def report_contract(cfg, notifier, version: str, log_=None, contract=None) -> Check:
    """Right after the pre-update installed a new AUTO-MAS (preupdate_automas.run_automas's
    after_update): check the settings the relay reads again and push a miss to the group.

    The boot self-check runs before the pre-update (boot_stages: _stage_selfcheck, then
    _stage_preupdate), so on 10-14 the 08:45 boot check passed on the old AUTO-MAS and the
    08:46 install went unchecked until the next boot."""
    from ark_relay.features import errwatch  # noqa: PLC0415
    lg = log_ or log
    c, lines = _contract(cfg, contract, version)
    if c.ok is False:
        body = (f"中继刚把调度程序（AUTO-MAS）升级到 {version}，升级后：\n"
                + "\n".join(f"· {x}" for x in (lines or [c.detail]))
                + "\n调度程序照常跑，读不到的这几处中继会当成没设。已交给我们这边去修。")
        extra = errwatch.group_pushed(texts.AUTOMAS_CONTRACT, notifier.send(texts.AUTOMAS_CONTRACT, body, alert=True), notifier)
        lg.warning("调度程序升级到 %s 后，%s：%s", version, c.name, c.detail, extra=extra)
    elif c.ok is None:
        # At boot the queue line covers unreadable files; after an update nothing else looks
        # again until the next boot, so this goes out (errwatch pushes WARNINGs to the group).
        lg.warning("调度程序升级到 %s 后，核对「%s」%s", version, c.name, c.detail)
    else:
        lg.info("调度程序升级到 %s 后，%s：成立", version, c.name)
    return c


# Boot self-check lines not judged while hard-locked (report()): only queue timer enablement
# is turned off on purpose by the hard lock - the queues read fine and none is timed
# (NO_TIMED_QUEUE). A queue file that cannot be read stays ✗. Read-only contract checks
# (MAS_CONTRACT_CHECK) stay judged so upstream schema breaks surface as ✗ even while locked.
LOCK_NOT_JUDGED = frozenset({"队列的排期读得到、至少一条开着定时"})
NO_TIMED_QUEUE = "没有一条开着定时的队列"


def report(cfg, notifier, log_=None, mas_waited: float = 0.0) -> list[Check]:
    """Run, log every line, push the failures to the group. Returns the checks."""
    from ark_relay.features import errwatch, hardlock  # noqa: PLC0415
    lg = log_ or log
    try:
        checks = run(cfg, channels=lambda: list(getattr(notifier, "channels", []) or []), mas_waited=mas_waited)
    except Exception:  # noqa: BLE001 - the self-check itself must not take the boot down
        lg.exception("开机自检自己出错")
        return []
    # Hard-locked (hardlock.py): the queue timers are off on purpose, so that line is not judged
    # (the line keeps what it found); read-only contract checks still fail normally.
    held: set[str] = set()
    if hardlock.active(getattr(cfg, "state_dir", None)):
        for i, c in enumerate(checks):
            if c.ok is False and c.name in LOCK_NOT_JUDGED and c.detail == NO_TIMED_QUEUE:
                checks[i] = Check(f"{c.name}（硬锁中不判）", None, c.detail)
                held.add(checks[i].name)
    bad = [c for c in checks if c.ok is False]
    # The ✗ lines logged below repeat this alarm (see _push).
    pushed = (errwatch.group_pushed(texts.SELFCHECK_FAILED, notifier.send(
        texts.SELFCHECK_FAILED, texts.selfcheck_failed_body(len(checks), [(c.name, c.detail) for c in bad]),
        alert=True), notifier) if bad else {})
    for c in checks:
        mark = "✓" if c.ok else "✗" if c.ok is False else "？"
        # 「？」 (not judged) is said at WARNING too, except the one the hard lock holds.
        warn = c.ok is False or (c.ok is None and c.name not in held)
        lg.log(logging.WARNING if warn else logging.INFO, "开机自检 %s %s%s",
               mark, c.name, f"：{c.detail}" if (c.detail and not c.ok) else "",
               extra=pushed if c.ok is False else None)
    if not bad and all(c.ok or c.name in held for c in checks):
        lg.info("开机自检 %d 项全部成立", len(checks))
    return checks


# ---------- the daily report's 「中继体检」 lines ----------

_TS = re.compile(r"^(?:(\d{4})-)?(\d\d-\d\d) (\d\d:\d\d):\d\d (\w+)\s+(\S+)\s+(.*)$")
# A start that ends on purpose before the AUTO-MAS step: the self-update restart
# (boot_stages._stage_selfupdate / app_main.SELF_UPDATE_LINE) and a stop that came
# in mid-boot (service.ArkRelayService._stop_in_boot).
_SELF_UPDATE = ("代码已更新，重启以立即生效", "代码已更新，切到新版本文件夹并重启")
_BOOT_STOP = "开机还没走完就收到停止"


def daily_lines(day: str, log_text: str) -> list[str]:
    """What the sign-off check used to need a person for, from the day's relay.log.

    The after-shift check's line for each shift that day (shiftcheck.py) is quoted
    after the two lines below.

    `day` is YYYY-MM-DD; the log carries MM-DD stamps. ERROR lines are counted
    and the first one quoted (when it reads as plain language); every boot's
    AUTO-MAS start-up is summarised: came up by itself, had to be killed and
    relaunched, or never came up.
    """
    yr, md = day[:4], day[5:]
    errors: list[tuple[str, str, str]] = []
    boots: list[str] = []
    shifts: list[str] = []      # the after-shift check's one line per shift (shiftcheck.py)
    pending, reached = "", False
    for line in log_text.splitlines():
        m = _TS.match(line)
        if not m or m.group(2) != md or (m.group(1) and m.group(1) != yr):
            continue
        hhmm, level, name, msg = m.group(3), m.group(4), m.group(5), m.group(6)
        if level == "ERROR":
            errors.append((hhmm, name, msg))
        if name == "ark.shiftcheck" and msg.startswith(texts.SHIFTCHECK_HEAD):
            shifts.append(msg)
            continue
        if msg.startswith("服务模式启动"):
            if pending:
                boots.append(f"{pending} " + ("开机时已经在" if reached else "中继刚启动就停了，还没看调度程序在不在"))
            pending, reached = hhmm, False
            continue
        if msg.startswith("开机自检"):
            reached = True
        if pending and not reached:
            if msg.startswith(_SELF_UPDATE):
                boots.append(f"{pending} 装新版后自己重启了")
                pending = ""
                continue
            if msg.startswith(_BOOT_STOP):
                boots.append(f"{pending} 开机还没走完就被叫停了")
                pending = ""
                continue
        # The four outcomes ensure_automas logs (boot_stages.py), matched on
        # the parts of each line that are not engineering words.
        note = (f"自己起来了{msg[msg.index('（'):]}" if "自己起来了（等了" in msg
                else "等不到，杀掉重开" if "杀掉重" in msg
                else "重开后还是没应答" if ("秒内" in msg and "仍不通" in msg)
                else f"重开后起来了{msg[msg.index('（'):]}" if (msg.startswith("AUTO-MAS 已") and msg.endswith("秒）"))
                else "")
        if note:
            boots.append(f"{hhmm} {note}")
            pending = ""
    if pending:
        boots.append(f"{pending} 开机时已经在")
    if errors:
        hhmm, name, msg = errors[0]
        # 统一走结构化人话错误原因格式化，禁止回退到旧盲盒文案
        first = f"· 中继今天报错 {len(errors)} 条，第一条 {hhmm} 出在「{texts._RELAY_PARTS.get(name, '一个不常见的部分')}」：{texts.format_fault_reason(msg[:240])}"
    else:
        first = "· 中继今天没有报错"
    return [first, "· 调度程序开机：" + ("；".join(boots) if boots else "开机时已经在"), *(f"· {x}" for x in shifts)]


def daily_section(day: str, log_file: "str | None" = None) -> str:
    """The section appended to the daily report; '' when no log is configured.

    An unreadable log still gives the section, saying so (left out, it would read
    as "nothing to say")."""
    path = log_file or os.environ.get("ARK_LOG_FILE", "")
    if not path:
        return ""
    from ark_relay.core.statestore import tail_bytes  # noqa: PLC0415
    try:
        # 8 MB of bytes always holds the last 2 M characters (UTF-8 is at most 4
        # bytes each), and reaches into relay.log.1 after a rotation (logfile.py).
        text = tail_bytes(path, 8_000_000)[0].decode("utf-8", errors="replace")[-2_000_000:]
    except OSError as exc:
        # The report line is plain words; the exception stays in the log.
        log.warning("日报的中继体检读不了 %s：%s: %s", path, type(exc).__name__, exc)
        why = ("文件不在" if isinstance(exc, FileNotFoundError)
               else "被占用或没有权限" if isinstance(exc, PermissionError) else "打不开")
        return f"中继体检\n· 中继日志读不到（{why}）"
    return "中继体检\n" + "\n".join(daily_lines(day, text))


if __name__ == "__main__":
    # The deploy gate's replay moved to tests/replay_gate.py (Wave-2). Refuse rather
    # than exit 0, so a deploy script still calling this module stops instead of
    # passing the gate without replaying anything.
    print("部署前回放已搬到 tests/replay_gate.py，请用 python tests/replay_gate.py <日志> 跑", file=sys.stderr)
    sys.exit(2)
