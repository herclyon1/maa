"""Endfield's failure retry limit in AUTO-MAS checked once per boot, and AUTO-MAS's queues.

The retry limit is 1 by the user's decision of 11-05 (USER-SWITCHES.txt): a failed MaaEnd run is
not run again by AUTO-MAS on its own; the relay judges what is missing and makes up only that.
It is AUTO-MAS's own setting, written through its API, and an AUTO-MAS update or one click in
its window puts it back to 3. So it is read once per boot (Engine._run_limit_guard) and a value
other than LIMIT is written back and read back (commands._script_item_via_api). AUTO-MAS refuses
the write while that script runs (「正在运行，无法更新配置项」, 11-05 13:1x); that look, and one
AUTO-MAS could not answer, is tried again on the next tick. A write that worked is a log line
only; a write refused for another reason, or a limit that cannot be found, is a group alarm.
"""
from __future__ import annotations

import logging
import os
import urllib.error
from ark_relay.core import texts, config as names
from datetime import datetime
from ark_relay.core.config import SERVER_TZ, atomic_write_text, backup_file
from pathlib import Path

_log_run_limit = logging.getLogger(__name__)

SCRIPT = "MaaEnd"
GAME = "终末地"
LIMIT = 1            # the user's 11-05 decision
PATH = "Run.RunTimesLimit"
BUSY = "正在运行"


def _read(script: str) -> "tuple[dict | None, object, str]":
    """(the /api/scripts/get reply, the current limit, why not): reply None and `why` empty when
    AUTO-MAS cannot be asked right now (look again later); reply None and `why` set when it
    answered but the limit cannot be read (nothing to look at again this boot)."""
    from ark_relay.features import commands  # noqa: PLC0415
    reply, why = commands._backend_scripts()
    scripts = reply.get("data") if isinstance(reply, dict) else None
    if not isinstance(scripts, dict):
        if why:
            _log_run_limit.info("读终末地失败重试上限：%s", why)
        return None, None, ""
    hits = [sc for sc in scripts.values()
            if isinstance(sc, dict) and str((sc.get("Info") or {}).get("Name") or "").lower() == script.lower()]
    if len(hits) != 1:
        return None, None, (f"调度程序里叫 {script} 的脚本有 {len(hits)} 个" if hits
                            else f"调度程序里没有叫 {script} 的脚本")
    try:
        return reply, commands._dig(hits[0], PATH), ""
    except KeyError:
        return None, None, f"{script} 的设置里没有「失败重试上限」这一项"


def _alarm(eng, cur, why: str) -> None:
    """The group alarm for a limit that is not LIMIT and could not be put back (or found)."""
    from ark_relay.features import errwatch  # noqa: PLC0415
    title, body = texts.RUN_LIMIT_STUCK, texts.run_limit_stuck_body(GAME, cur, LIMIT, why)
    errs = eng.notifier.send(title, body, alert=True)
    _log_run_limit.warning("%s 的失败重试上限是 %s，没能改回 %s：%s", SCRIPT, cur, LIMIT, why,
                           extra=errwatch.alarm(title, body) if errs else errwatch.group_pushed(title, errs, eng.notifier))


def step(eng) -> bool:
    """The once-per-boot look. True when done for this boot (the limit reads LIMIT, was written
    back, or the trouble was said); False to look again next tick (AUTO-MAS could not be asked,
    or the script is running)."""
    from ark_relay.features import commands  # noqa: PLC0415
    reply, cur, why = _read(SCRIPT)
    if why:
        _alarm(eng, "读不出", why)
        return True
    if reply is None:
        return False
    if cur == LIMIT:
        return True
    ok, msg = commands._script_item_via_api(reply, SCRIPT, PATH, LIMIT)
    if ok:
        _log_run_limit.info("%s 的失败重试上限被改成了 %s，已改回 %s：%s", SCRIPT, cur, LIMIT, msg)
        return True
    if BUSY in msg:
        _log_run_limit.info("%s 正在跑，失败重试上限 %s 先不改回 %s，下一轮再改", SCRIPT, cur, LIMIT)
        return False
    _alarm(eng, cur, msg)
    return True


log = logging.getLogger("ark.queues")

# 队列开关走调度程序（AUTO-MAS）接口时每一步各自的等待上限（秒）。
# 读列表、写开关、写完读回分开计时：一步慢不会把整次操作拖到默认的 20 秒，
# 超时时回执也能说清是哪一步慢、改动落没落地（D-48）。
QUEUE_READ_TIMEOUT_S = 5
QUEUE_UPDATE_TIMEOUT_S = 15
QUEUE_READBACK_TIMEOUT_S = 10

def _timed_out(exc: BaseException) -> bool:
    """这次调用是不是「等太久超时」：直接的 TimeoutError（socket.timeout 也是它），
    或 urllib 包了一层、原因是超时的 URLError。连接被拒、HTTP 报错都不算。"""
    if isinstance(exc, TimeoutError):
        return True
    return isinstance(exc, urllib.error.URLError) and isinstance(getattr(exc, "reason", None), TimeoutError)


def _why_zh(exc: BaseException, *, file_op: bool = False) -> str:
    """把底层异常翻成纯中文短因（英文异常类名和原文只写日志，绝不进用户回执）。"""
    if _timed_out(exc):
        return "慢响应超时"
    if isinstance(exc, urllib.error.HTTPError):
        return f"返回错误码 {exc.code}"
    if isinstance(exc, ConnectionRefusedError) or (
        isinstance(exc, urllib.error.URLError)
        and isinstance(getattr(exc, "reason", None), ConnectionRefusedError)
    ):
        return "连接被拒"
    if isinstance(exc, urllib.error.URLError):
        return "连接异常"
    if isinstance(exc, FileNotFoundError):
        return "找不到文件"
    if isinstance(exc, PermissionError):
        return "没有文件权限"
    if isinstance(exc, OSError):
        return "文件读写异常" if file_op else "连接异常"
    if isinstance(exc, (TypeError, ValueError, KeyError)):
        return "文件格式异常" if file_op else "返回内容异常"
    return "文件读写异常" if file_op else "响应异常"


def _no_answer(exc: BaseException, seconds: "int | None" = None) -> str:
    """调度程序没应答时回执里的那半句：只给纯中文短因，详细异常类型和原文只记日志。"""
    if _timed_out(exc):
        # 「没应答」三个字紧跟在「调度程序」后面不拆开：回执和测试都按「调度程序没应答」认这类失败。
        within = f"等了 {seconds} 秒，" if seconds else ""
        return f"没应答（{within}慢响应超时）"
    return f"没应答（{_why_zh(exc)}）"


def _path(automas_dir: Path) -> Path:
    from ark_relay.core.mastercfg import QUEUES  # noqa: PLC0415
    return Path(automas_dir) / "config" / QUEUES


def _apply_enabled(target: dict, enabled: bool, changes: list[str]) -> str | None:
    """Flip the queue's own schedule switch, recording edits into changes.

    Returns an error string, or None when there was no error. It is a separate
    step because it has to reject non-boolean values before touching the config:
    this step decides whether the queue runs at all tomorrow, and getting it
    wrong leaves the whole queue in the wrong state overnight - the write that
    follows has no structural diff that could catch it.
    """
    # The value arrives from a JSON file a person hand-edits. A string
    # "false" is truthy, so it would switch the queue ON while the push
    # reported it OFF; this writer has no structural diff to catch that.
    if not isinstance(enabled, bool):
        log.warning("队列定时开关值不是布尔值：%r", enabled)
        return "定时开关只能是开启或关闭"
    info = target.setdefault("Info", {})
    if bool(info.get("TimeEnabled")) != enabled:
        info["TimeEnabled"] = enabled
        changes.append(f"定时{'开启' if enabled else '关闭'}")
    return None


def _scripts_via_backend(state_dir: Path | None, name: str, scripts: list[str]) -> tuple[bool, str]:
    """_apply_scripts, with a failure's receipt also naming what it had already changed.

    A restore or skip that landed before a later step failed is real (AUTO-MAS was
    changed, updates.queue_skips holds it); a receipt with only the failing step
    would read as "nothing changed"."""
    done: list[str] = []
    ok, text = _apply_scripts(state_dir, name, scripts, done)
    if not ok and done:
        text += f"；这之前已经改了：{'；'.join(dict.fromkeys(done))}"
    return ok, text


def _apply_scripts(state_dir: Path | None, name: str, scripts: list[str],
                   changes: list[str]) -> tuple[bool, str]:
    """Run only `scripts` in queue `name` today: skip the rest, put back listed ones we skipped.
    Each change that landed is appended to `changes` as it happens.

    Backend only: a Schedule.Days edit in the file is overwritten from AUTO-MAS's
    memory while it runs, and on a powered-off machine there is no "today" to
    skip. A listed script the relay did not skip keeps whatever days the user
    gave it. Each skip is recorded in updates.queue_skips with source "queue",
    so the boot-time restore puts it back on the next day and the game-update
    re-run (restore_skips(manual_too=False)) leaves it alone.

    A skip the game update made (maintenance) is never undone here: listing that
    script only takes the queue command's hold off it, and the item stays out
    until the update's re-run puts it back. Skipping a script the update already
    took out adds the queue command as a second holder of that record, so the
    update's put-back does not bring it back today either (gameupdate._add_skip).
    """
    if state_dir is None:
        return False, f"队列「{name}」没改：找不到中继的状态目录，记不下明天要改回的跳过"
    from ark_relay.features import commands  # noqa: PLC0415 - avoids an import cycle
    from ark_relay.features import gameupdate  # noqa: PLC0415 - avoids an import cycle
    try:
        qid = commands._queue_id(name)
        listed = [(str((sc.get("Info") or {}).get("Name") or ""), sid)
                  for sid, sc in commands._mas("/api/scripts/get")["data"].items()]
        items = commands._mas("/api/queue/item/get", {"queueId": qid})
    except KeyError as exc:
        raw = str(exc.args[0] if exc.args else exc)
        log.warning("队列「%s」读取脚本清单缺少项：%s", name, raw)
        return False, raw if raw and not texts.plain(raw) else f"队列「{name}」没改：找不到对应队列或脚本"
    except Exception as exc:  # noqa: BLE001
        log.warning("队列「%s」读取脚本清单时调度程序没应答：%s: %s", name, type(exc).__name__, exc)
        return False, f"队列「{name}」没改：调度程序{_no_answer(exc)}"
    seen: dict[str, int] = {}
    for n, _sid in listed:
        seen[n.lower()] = seen.get(n.lower(), 0) + 1
    if twice := sorted(n for n, c in seen.items() if c > 1):
        # A name for two scripts: which one to skip or put back cannot be told.
        from ark_relay.features import errwatch  # noqa: PLC0415
        log.warning("队列「%s」没改：调度程序里脚本重名：%s", name, "、".join(twice or ["（空名）"]),
                    extra=errwatch.no_hold())
        return False, f"队列「{name}」没改：调度程序里有重名的脚本（{'、'.join(n or '空名' for n in twice)}），分不清是哪个"
    known = dict(listed)
    by_lower = {k.lower(): k for k in known}
    if unknown := [s for s in scripts if s.lower() not in by_lower]:
        return False, f"认不出脚本 {'、'.join(unknown)}（可用：{'、'.join(k for k in known if k)}）"
    want = {known[by_lower[s.lower()]] for s in scripts}
    back = {sid: n for n, sid in known.items()}
    in_queue = [((((items.get("data") or {}).get(i["uid"])) or {}).get("Info") or {}).get("ScriptId")
                for i in items.get("index") or []]
    today = datetime.now(tz=SERVER_TZ).strftime("%Y-%m-%d")
    for rec in [r for r in gameupdate.skips(state_dir) if r.get("queueId") == qid and r.get("scriptId") in want]:
        if gameupdate._sources(rec) != {"queue"}:
            # The game update holds it: the item stays out (only our hold, if any,
            # is dropped), and the receipt says why the listed script will not run.
            if "queue" in gameupdate._sources(rec):
                gameupdate._release(state_dir, rec, "queue")
            changes.append(f"{rec.get('script')} 今天为游戏更新先跳过，更新完由中继补跑")
            continue
        if not commands.restore_script_in_queue(rec):
            return False, f"队列「{name}」：{rec.get('script')} 今天的跳过没撤掉（调度程序读回来没变）"
        gameupdate._drop_skip(state_dir, rec)
        changes.append(f"恢复 {rec.get('script')}")
    for sid in dict.fromkeys(s for s in in_queue if s and s not in want):
        script = back.get(sid, sid)
        try:
            recs = commands.skip_script_all_items(name, script)
        except Exception as exc:  # noqa: BLE001
            # Items whose run days may already be trimmed: keep their undo
            # records, or the weekday stays removed for good.
            for rec in getattr(exc, "recs", []):
                rec["source"] = "queue"
                gameupdate._add_skip(state_dir, rec)
            cause: BaseException = exc
            while getattr(cause, "__cause__", None) is not None:
                cause = cause.__cause__  # type: ignore[assignment]
            log.warning("队列「%s」今天跳过 %s 失败：%s: %s", name, script, type(cause).__name__, cause)
            raw = str(exc)
            if _timed_out(cause):
                why = "调度程序慢响应超时"
            elif raw and not texts.plain(raw):
                why = raw
            else:
                why = _why_zh(cause)
            return False, f"队列「{name}」：今天跳过 {script} 失败（{why}）"
        for rec in recs:
            rec["source"] = "queue"
            gameupdate._add_skip(state_dir, rec)
        # Items the game update already took out today: hold them as well.
        held = [r for r in gameupdate.skips(state_dir) if r.get("queueId") == qid and r.get("scriptId") == sid
                and str(r.get("day") or "") == today and "queue" not in gameupdate._sources(r)]
        for rec in held:
            gameupdate._add_skip(state_dir, dict(rec, source="queue", sources=["queue"]))
        if recs or held:
            changes.append(f"今天跳过 {script}")
    if not changes:
        return True, "已经是这个状态，无需改动"
    changes = list(dict.fromkeys(changes))     # one line per script, not per item
    return True, f"队列「{name}」：{'；'.join(changes)}（调度程序已确认，跳过的明天开机改回）"


def _enabled_via_backend(name: str, enabled: bool) -> tuple[bool, str] | None:
    """Flip the switch through the running AUTO-MAS backend and read it back.

    None means the backend refused the connection (annihilation._backend_unreachable),
    so the file is safe to edit: it is read when AUTO-MAS starts. A timeout or an
    error from a backend that is there is a failure, never None. While the backend
    runs, it does not re-read the file and writes its in-memory copy back over a
    file edit. Success is reported only after /api/queue/get returns the new value.
    """
    from ark_relay.features.annihilation import _backend_unreachable  # noqa: PLC0415 - avoids an import cycle
    from ark_relay.features.commands import _mas  # noqa: PLC0415 - avoids an import cycle
    word = "开启" if enabled else "关闭"
    try:
        have = _mas("/api/queue/get", timeout=QUEUE_READ_TIMEOUT_S)["data"]
        if not isinstance(have, dict):
            raise TypeError(f"队列列表不是字典：{type(have).__name__}")
    except Exception as exc:  # noqa: BLE001
        if _backend_unreachable(exc):
            return None
        log.warning("队列「%s」读列表失败（%s 秒上限）：%s: %s",
                    name, QUEUE_READ_TIMEOUT_S, type(exc).__name__, exc)
        # Something answered, or accepted the connection and hung: a file edit now
        # is overwritten from AUTO-MAS's memory (see the docstring).
        return False, (f"队列「{name}」定时{word}没改：调度程序{_no_answer(exc, QUEUE_READ_TIMEOUT_S)}"
                       "；它开着时改文件，会被它用自己记着的那份盖回去")
    qid = next((k for k, q in have.items()
                if isinstance(q, dict) and (q.get("Info") or {}).get("Name") == name), None)
    if qid is None:
        listed = "、".join(
            str((q.get("Info") or {}).get("Name") or "")
            for q in have.values() if isinstance(q, dict)
        )
        return False, f"没有叫「{name}」的队列（现有：{listed}）"
    if bool((have[qid].get("Info") or {}).get("TimeEnabled")) == enabled:
        return True, "已经是这个状态，无需改动"
    # 写开关、写完读回各有自己的等待上限；超时和别的报错分开说（D-48），对外只给纯中文，异常细节只记日志。
    try:
        _mas("/api/queue/update", {"queueId": qid, "data": {"Info": {"TimeEnabled": enabled}}},
             timeout=QUEUE_UPDATE_TIMEOUT_S)
    except Exception as exc:  # noqa: BLE001
        log.warning("队列「%s」定时%s写入失败（%s 秒上限）：%s: %s",
                    name, word, QUEUE_UPDATE_TIMEOUT_S, type(exc).__name__, exc)
        if _timed_out(exc):
            # 请求可能已经被它收下、只是回得慢：改没改上不确定，不能说成「没改」。
            return False, (f"队列「{name}」定时{word}没确认：调度程序 {QUEUE_UPDATE_TIMEOUT_S} 秒内"
                           "没回写入结果（慢响应超时），改没改上要等下一次读回才知道")
        return False, f"队列「{name}」定时{word}失败：调度程序报错（{_why_zh(exc)}）"
    try:
        back = (_mas("/api/queue/get", timeout=QUEUE_READBACK_TIMEOUT_S)["data"].get(qid) or {}).get("Info") or {}
    except Exception as exc:  # noqa: BLE001
        log.warning("队列「%s」定时%s读回失败（%s 秒上限）：%s: %s",
                    name, word, QUEUE_READBACK_TIMEOUT_S, type(exc).__name__, exc)
        if _timed_out(exc):
            return False, (f"队列「{name}」定时{word}没确认：写入已发出，但读回时调度程序 "
                           f"{QUEUE_READBACK_TIMEOUT_S} 秒内没应答（慢响应超时），没法确认生效")
        return False, f"队列「{name}」定时{word}失败：调度程序报错（{_why_zh(exc)}）"
    if back.get("TimeEnabled") is not enabled:
        return False, (f"队列「{name}」定时{word}没生效：调度程序里它仍是"
                       f"{'开启' if back.get('TimeEnabled') else '关闭'}")
    log.info("queue %s TimeEnabled=%s via backend, read back", name, enabled)
    return True, f"队列「{name}」：定时{word}（调度程序已确认）"


def _find_queue_in_file_data(
    data, path_name: str, name: str,
) -> "tuple[dict | None, str, list, str | None]":
    """The queue called `name` in queues.yaml's {order, data} (type QueueConfig):
    (its node, its uid, every queue name, None), or a Chinese error as the last item when the
    file is not that shape or two queues share the name."""
    from ark_relay.core import mastercfg  # noqa: PLC0415
    if not mastercfg.is_collection(data):
        from ark_relay.features import errwatch  # noqa: PLC0415
        log.debug("读取 %s 失败：顶层不是 order/data 结构（%s）", path_name,
                  "、".join(map(str, data)) if isinstance(data, dict) else type(data).__name__)
        log.warning("读取排班设置失败：顶层结构不对", extra=errwatch.no_hold())
        return None, "", [], f"读不了 {path_name}（配置文件格式损坏）"
    hits: list[tuple[str, dict]] = []
    have = []
    for entry, node in mastercfg.iter_nodes(data):
        if entry.get("type") != "QueueConfig":
            from ark_relay.features import errwatch  # noqa: PLC0415
            log.debug("%s 里有一条不是队列（%s），已跳过", path_name, entry.get("type"))
            log.warning("排班设置里有一条不是队列，已跳过", extra=errwatch.no_hold())
            continue
        info = node.get("Info")
        if not isinstance(info, dict):
            from ark_relay.features import errwatch  # noqa: PLC0415
            log.debug("%s 里队列 %s 的 Info 不是对象（%s），已跳过", path_name, entry.get("uid"), type(info).__name__)
            log.warning("排班设置里有一条队列信息损坏，已跳过", extra=errwatch.no_hold())
            continue
        qn = info.get("Name")
        have.append(qn)
        if qn == name:
            hits.append((str(entry.get("uid")), node))
    if len(hits) > 1:
        from ark_relay.features import errwatch  # noqa: PLC0415
        log.debug("%s 里叫「%s」的队列有 %d 个", path_name, name, len(hits))
        log.warning("排班设置里叫「%s」的队列有 %d 个，不知道改哪个", name, len(hits),
                    extra=errwatch.no_hold())
        return None, "", have, f"叫「{name}」的队列有 {len(hits)} 个，没改（不知道是哪个）"
    if not hits:
        return None, "", have, None
    return hits[0][1], hits[0][0], have, None


def apply(automas_dir: Path, name: str, enabled: bool | None = None,
          scripts: list[str] | None = None, state_dir: Path | None = None) -> tuple[bool, str]:
    """Enable/disable a queue and/or set which scripts it runs today."""
    from ark_relay.features import hardlock  # noqa: PLC0415
    if (enabled is True or scripts is not None) and hardlock.active(
            state_dir or os.environ.get("ARK_STATE_DIR", "")):
        return False, hardlock.refused(f"恢复队列「{name}」的定时或改它的脚本")
    name = names.canonical(name)
    if enabled is not None and not isinstance(enabled, bool):
        log.warning("队列「%s」定时开关值不是布尔值：%r", name, enabled)
        return False, "定时开关只能是开启或关闭"
    if scripts is not None:
        out = []
        if enabled is not None:
            ok, detail = apply(automas_dir, name, enabled, state_dir=state_dir)
            if not ok:
                return ok, detail
            out.append(detail)
        ok, detail = _scripts_via_backend(state_dir, name, list(scripts))
        return ok, "；".join(out + [detail])
    if enabled is not None:
        if (via := _enabled_via_backend(name, enabled)) is not None:
            return via
    from ark_relay.core import mastercfg  # noqa: PLC0415
    path = _path(automas_dir)
    try:
        with path.open("r", encoding="utf-8", newline="") as _fh:
            original = _fh.read()
        data = mastercfg.loads(original)
    except (OSError, ValueError) as exc:
        from ark_relay.features import errwatch  # noqa: PLC0415
        log.debug("读取 %s 失败（%s: %s）", path.name, type(exc).__name__, exc)
        log.warning("队列设置文件读不出来，这次不改", exc_info=True, extra=errwatch.no_hold())
        return False, f"读不了 {path.name}（{_why_zh(exc, file_op=True)}）"

    target, target_uid, have, fmt_err = _find_queue_in_file_data(data, path.name, name)
    if fmt_err is not None:
        return False, fmt_err
    if target is None:
        return False, f"没有叫「{name}」的队列（现有：{'、'.join(n for n in have if n)}）"

    changes: list[str] = []
    if enabled is not None:
        if err := _apply_enabled(target, enabled, changes):
            return False, err

    if not changes:
        return True, "已经是这个状态，无需改动"

    try:
        # Only that one value's characters change (comments, quoting, CRLF stay); refused unless
        # the text reads back as exactly that one change.
        updated = mastercfg.set_scalar(original, ("data", target_uid, "Info", "TimeEnabled"), enabled)
    except (KeyError, ValueError) as exc:
        from ark_relay.features import errwatch  # noqa: PLC0415
        log.debug("改动 %s 失败：%s: %s", path.name, type(exc).__name__, exc)
        log.warning("改动排班设置失败", exc_info=True, extra=errwatch.no_hold())
        return False, f"改动 {path.name} 后核对不符，已放弃"

    try:
        backup = backup_file(path, "queue", state_dir)
    except OSError as exc:
        from ark_relay.features import errwatch  # noqa: PLC0415
        log.debug("备份 %s 失败：%s: %s", path.name, type(exc).__name__, exc)
        log.warning("备份排班设置失败，已放弃改动", exc_info=True, extra=errwatch.no_hold())
        return False, f"备份 {path.name} 失败，已放弃改动（{_why_zh(exc, file_op=True)}）"
    try:
        atomic_write_text(path, updated)
    except OSError as exc:
        from ark_relay.features import errwatch  # noqa: PLC0415
        # atomic_write_text replaces the file only at its last step: the original is as it was.
        log.debug("写入 %s 失败，原文件没动：%s: %s", path.name, type(exc).__name__, exc)
        log.warning("排班设置写不进去，原文件没动", exc_info=True, extra=errwatch.no_hold())
        return False, f"写入失败，原文件没动（{_why_zh(exc, file_op=True)}）"
    return True, f"队列「{name}」：{'；'.join(changes)}（备份 {backup.name}）"
