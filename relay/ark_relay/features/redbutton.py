"""The AUTO-MAS backend API client used by commands.py and redbutton.py.

commands.py re-exports `_mas` and `mas_post`; tests that fake the backend replace
`commands._mas` (for the command gates) or `redbutton._mas` (for the red button).
"""
from __future__ import annotations

import json
import urllib.request
import logging
from ark_relay.features import selfcheck as tape
from datetime import datetime, timedelta
from pathlib import Path
from ark_relay.core import config, texts, winproc
from ark_relay.core.config import SERVER_TZ, atomic_write_text, quarantine_corrupt_file

# The address has exactly one source; see config.mas_base()
def _mas_api() -> str:
    from ark_relay.core.config import mas_base  # noqa: PLC0415 - avoids an import cycle
    return mas_base()


def mas_post(path: str, body: "dict | None" = None, timeout: int = 20) -> dict:
    """POST `body` as JSON to the AUTO-MAS backend and return the decoded JSON reply.

    Every AUTO-MAS endpoint is POST, the read-only ones included (GET answers
    Method Not Allowed). snapshot.py reads through this too.
    """
    req = urllib.request.Request(
        _mas_api() + path, data=json.dumps(body or {}).encode(),
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
    except Exception as exc:
        tape.answer("mas", path, req=body, error=exc)
        raise
    tape.answer("mas", path, req=body, body=raw, resp=r)
    return json.loads(raw.decode())


def _mas(path: str, body: "dict | None" = None, timeout: int = 20) -> dict:
    """The AUTO-MAS backend, for every command in commands.py and redbutton.py (see mas_post).

    Commands go through the API rather than editing files: while the backend is
    running it overwrites the file from its in-memory copy, so a value written
    straight into the file is lost. Each of those modules binds this name itself;
    tests replace `commands._mas` or `redbutton._mas` to fake the backend.
    """
    return mas_post(path, body, timeout)


log = logging.getLogger("ark.commands")


# What the red button has to leave dead. MaaEnd has no process of its own, so
# Endfield.exe stands in for it; Games.exe is the Endfield launcher, which is what
# runs on a client-update day. 鸣潮 shows up under three names and none of them is
# ok-ww.exe, so checking ok-ww.exe alone would miss a running game.
# exe -> what to call it when telling the operator. The push has to be in Chinese
# and a process name is not something he should have to decode at a glance.
_ESTOP_NAMES = {
    "MAA.exe": "明日方舟的脚本",
    "MaaEnd.exe": "终末地的脚本",
    "dnplayer.exe": "雷电模拟器",
    "Endfield.exe": "终末地",
    "Games.exe": "终末地启动器",
    "ok-ww.exe": "鸣潮的脚本",
    "Wuthering Waves.exe": "鸣潮",
    "Client-Win64-Shipping.exe": "鸣潮",
    "KRSDKExternal.exe": "鸣潮的登录组件",
}
_ESTOP_EXES = tuple(_ESTOP_NAMES)
# OK-WW itself runs as pythonw.exe with its path on the command line, which a
# name-only tasklist check cannot see (config.py, "process names"); _estop_alive
# reports it under this name, told as 鸣潮的脚本.
_OKWW_PYTHON = "OK-WW (python)"
_ESTOP_LABELS = {**_ESTOP_NAMES, _OKWW_PYTHON: "鸣潮的脚本"}


def _okww_python_alive() -> bool:
    """Whether OK-WW's python may still be up (okww_overlay.okww_running). None,
    the process list unread, counts as alive: not knowing must never read as
    "all clear" (audit 11 #3, 2026-10-13)."""
    from ark_relay.features.okww_overlay import okww_running  # noqa: PLC0415
    try:
        return okww_running() is not False
    except Exception:
        log.info("红按钮：查不了 OK-WW 的 python 还在不在，按还活着算", exc_info=True)
        return True


def _estop_alive() -> list[str]:
    """查询红按钮关停清单里哪些进程和 OK-WW Python 仍在运行；空列表表示已全部清零。

    fail-closed：底层 winproc 进程表不可读（UNKNOWN）时返回 ["读不到正在运行的程序列表"]，
    绝不把查不到伪装成已全部关净。
    """
    if not config.IS_WINDOWS:
        return []
    state, matched = winproc.any_running(_ESTOP_EXES)
    if state is winproc.ProcState.UNKNOWN:
        return ["读不到正在运行的程序列表"]
    alive = [e for e in _ESTOP_EXES if e in matched]
    if _okww_python_alive():
        alive.append(_OKWW_PYTHON)
    return alive


def _estop_live_tasks() -> "list[tuple[str, str]] | None":
    """AUTO-MAS's unfinished dispatch tasks: [(taskId, label)]. None when it cannot be asked."""
    from ark_relay.core.config import mas_base  # noqa: PLC0415 - avoids an import cycle
    from ark_relay.core.engine import _RUNTIME_PATH, _task_items, _task_unfinished  # noqa: PLC0415
    try:
        with urllib.request.urlopen(mas_base() + _RUNTIME_PATH, timeout=10) as r:
            snap = json.loads(r.read().decode("utf-8"))
        tasks = list((snap or {}).get("tasks") or [])
    except Exception as exc:  # noqa: BLE001
        log.warning("红按钮：读不到 AUTO-MAS 的 runtime-snapshot（%s）", exc)
        return None
    live: list[tuple[str, str]] = []
    for t in tasks:
        if not _task_unfinished(t):
            continue
        names = [str(i.get("name") or "") for i in _task_items(t) if i.get("name")]
        live.append((str(t.get("taskId") or ""), "、".join(names) or str(t.get("mode") or "?")))
    log.info("红按钮：runtime-snapshot 里 %d 个任务，未结束 %d 个 %s",
             len(tasks), len(live), [(tid[:8], label) for tid, label in live])
    return live


def _estop_stop_via_mas() -> list[str]:
    """Stop every unfinished AUTO-MAS task by its dispatch taskId. Returns the labels stopped.

    Only the dispatch taskId stops a task; when runtime-snapshot cannot be read,
    go straight to process termination instead of sending useless script/queue IDs.
    """
    live = _estop_live_tasks()
    if live is None:
        log.warning("红按钮：读不到在跑的任务，直接转强杀程序")
        return []
    stopped: list[str] = []
    for tid, label in live:
        if not tid:
            log.warning("红按钮：任务「%s」没有 taskId，停不了，只能靠杀", label)
            continue
        try:
            r = _mas("/api/dispatch/stop", {"taskId": tid})
            # AUTO-MAS answers a stop it could not do with code 500 and the reason
            # (app/api/dispatch.py stop_task -> OutBase(code=500, status="error")),
            # not an HTTP error: only code 200 is a stop (audit 11 #6).
            if not isinstance(r, dict) or r.get("code") != 200:
                log.warning("红按钮：停「%s」(%s) AUTO-MAS 没停：%s", label, tid[:8],
                            r.get("message", r) if isinstance(r, dict) else r)
                continue
            log.info("红按钮：停「%s」(%s)：%s", label, tid[:8], r.get("message", r))
            stopped.append(label)
        except Exception as exc:  # noqa: BLE001
            log.warning("红按钮：停「%s」(%s) 失败：%s", label, tid[:8], exc)
    return stopped


_ESTOP_KILL_TIMEOUT = 15


def _estop_kill() -> None:
    """紧急停止收尾：通过 winproc 连带子进程树（tree=True）终止全部脚本与游戏进程，再清场 OK-WW。"""
    from ark_relay.features.preupdate import _okww_quiesce  # noqa: PLC0415
    for exe in _ESTOP_EXES:
        try:
            ok, why = winproc.terminate_by_name((exe,), tree=True, timeout=float(_ESTOP_KILL_TIMEOUT))
            if not ok:
                log.debug("红按钮：结束 %s 未完成（%s）", exe, why)
                log.info("红按钮：结束「%s」未完成，继续停其余程序", _ESTOP_LABELS.get(exe, "相关程序"))
        except Exception as exc:  # noqa: BLE001
            log.debug("红按钮：结束 %s 出错（%s）", exe, exc)
            log.info("红按钮：结束「%s」失败，继续停其余程序", _ESTOP_LABELS.get(exe, "相关程序"), exc_info=True)
    try:
        _okww_quiesce()
    except Exception:
        log.info("红按钮：收尾鸣潮脚本没完成，继续复查还在跑的程序", exc_info=True)


# When the red button was pressed. handle._handle reads it back so that the run
# the button cut short is booked as a manual stop, not as the success that heals
# the failures before it (AUTO-MAS can record a stopped run as Success!).
ESTOP_WINDOWS_FILE = "estop-windows.json"
_ESTOP_WINDOWS_KEEP = 20


def _estop_windows_path(state_dir) -> Path:
    if state_dir:
        return Path(state_dir) / ESTOP_WINDOWS_FILE
    from ark_relay.core.config import _env_path  # noqa: PLC0415 - the same default as Config.state_dir
    return Path(_env_path("ARK_STATE_DIR", "./ark-state")) / ESTOP_WINDOWS_FILE


_UNCLOSED_WINDOW_MINUTES = 5


def _estop_windows_raw(path: Path) -> list[dict]:
    try:
        got = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except ValueError:
        # 坏文件隔离备份后再返回空，避免无声吞错或覆盖原始证据。
        quarantine_corrupt_file(path)
        log.debug("红按钮时间记录 %s 读不懂", path)
        log.warning("红按钮时间记录读不懂，已隔离并从空的重新记", exc_info=True)
        return []
    if not isinstance(got, list):
        quarantine_corrupt_file(path)
        log.debug("红按钮时间记录 %s 格式不是列表", path)
        log.warning("红按钮时间记录格式不是列表，已隔离并从空的重新记")
        return []
    return [w for w in got if isinstance(w, dict)]


def _estop_window_mark(state_dir, start: str, end: "str | None" = None) -> None:
    """Record the start of a press, or fill in its end. Never raises: the stop comes first."""
    try:
        path = _estop_windows_path(state_dir)
        rows = _estop_windows_raw(path)
        if end is None:
            rows.append({"start": start})
        else:
            for w in reversed(rows):
                if w.get("start") == start:
                    w["end"] = end
                    break
            else:
                rows.append({"start": start, "end": end})
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(path, json.dumps(rows[-_ESTOP_WINDOWS_KEEP:], ensure_ascii=False, indent=1))
        log.info("红按钮：%s %s → %s", "结束" if end else "开始", end or start, path)
    except Exception:
        log.exception("红按钮：按下的时间没记下（不影响停）")


def estop_windows(state_dir=None) -> "list[tuple[datetime, datetime]]":
    """Every recorded press as (start, end), SERVER_TZ-aware.

    A press with no end (relay crashed mid-stop) is conservatively kept as
    [start, start + 5min] with a WARNING so runs cut short by the red button
    cannot be washed into ok=True.
    """
    out = []
    try:
        rows = _estop_windows_raw(_estop_windows_path(state_dir))
    except Exception:
        log.exception("红按钮时间记录读不了")
        return []
    unclosed = 0
    for w in rows:
        try:
            start = datetime.fromisoformat(str(w["start"]))
        except (KeyError, TypeError, ValueError):
            log.info("红按钮时间记录里有一条开始时刻解析失败，已跳过")
            continue
        if start.tzinfo is None:
            start = start.replace(tzinfo=SERVER_TZ)
        if not w.get("end"):
            unclosed += 1
            end = start + timedelta(minutes=_UNCLOSED_WINDOW_MINUTES)
        else:
            try:
                end = datetime.fromisoformat(str(w["end"]))
            except (TypeError, ValueError):
                log.info("红按钮时间记录里有一条结束时刻解析失败，按 %d 分钟保守计入急停窗口",
                            _UNCLOSED_WINDOW_MINUTES)
                end = start + timedelta(minutes=_UNCLOSED_WINDOW_MINUTES)
            if end.tzinfo is None:
                end = end.replace(tzinfo=SERVER_TZ)
        out.append((start, end))
    if unclosed:
        log.info("红按钮时间记录里有 %d 条缺少结束时刻，已按 %d 分钟保守计入急停窗口",
                    unclosed, _UNCLOSED_WINDOW_MINUTES)
    return out


def estop_label(windows, started: datetime, finished: datetime) -> str:
    """「HH:MM 停一切」 for the first press that cut [started, finished] short, else ''.

    Cut short = the run was going while the press was (started before it ended)
    and it finished inside the press. A run that went on past the end of the
    press was not stopped by it.

    One rule for both readers: handle._estop_overlap at record time and
    handle.backfill_manual_stops at boot. Naive times are server time.
    """
    if started.tzinfo is None:
        started = started.replace(tzinfo=SERVER_TZ)
    if finished.tzinfo is None:
        finished = finished.replace(tzinfo=SERVER_TZ)
    for w_start, w_end in windows:
        if started < w_end and w_start <= finished <= w_end:
            return w_start.astimezone(SERVER_TZ).strftime("%H:%M") + " 停一切"
    return ""


# What the last red-button press saw in its final check, before it answered:
# {"alive": [exe names], "live": [(taskId, label)] or None (AUTO-MAS could not be
# asked), "rounds": 1 or 2, "at": ISO time}; {} before any press.
ESTOP_LAST: dict = {}


def _wait_quiet(seconds: float, sleep, *, custom_sleep: bool) -> bool:
    """有界等待脚本/游戏退出：真实环境一旦目标进程清零即提前返回 True，避免白睡满 24–38 秒。"""
    if custom_sleep:
        sleep(seconds)
        return False
    import time  # noqa: PLC0415
    deadline = time.monotonic() + max(0.0, float(seconds))
    while True:
        if not _estop_alive():
            return True
        left = deadline - time.monotonic()
        if left <= 0:
            return False
        sleep(min(0.5, left))


def estop(sleep=None, state_dir=None, cfg=None) -> tuple[bool, str]:
    """The red button: stop every script and game. The red one on the phone page."""
    import time  # noqa: PLC0415
    custom_sleep = sleep is not None
    sleep = sleep or time.sleep
    began = datetime.now(tz=SERVER_TZ).isoformat(timespec="seconds")
    _estop_window_mark(state_dir, began)
    ESTOP_LAST.clear()
    rounds = 1
    try:
        farm, farm_ok = _estop_echo_farm(state_dir, cfg=cfg)
        stopped = _estop_stop_via_mas()
        _wait_quiet(12 if stopped else 2, sleep, custom_sleep=custom_sleep)
        _estop_kill()
        if not _wait_quiet(6, sleep, custom_sleep=custom_sleep):
            _estop_kill()
            _wait_quiet(6, sleep, custom_sleep=custom_sleep)

        alive, live = _estop_alive(), _estop_live_tasks()
        if alive or live is None or live:
            # Relaunched from under us, or AUTO-MAS moved on to the next member:
            # another stop round, then the truth either way.
            log.warning("红按钮：杀完还活着 %s，AUTO-MAS 未结束任务 %s，再停一轮", alive, live)
            stopped += [s for s in _estop_stop_via_mas() if s not in stopped]
            _wait_quiet(8, sleep, custom_sleep=custom_sleep)
            _estop_kill()
            _wait_quiet(6, sleep, custom_sleep=custom_sleep)
            alive, live = _estop_alive(), _estop_live_tasks()
            rounds = 2
    finally:
        _estop_window_mark(state_dir, began, datetime.now(tz=SERVER_TZ).isoformat(timespec="seconds"))
    ESTOP_LAST.update(alive=list(alive), live=None if live is None else [tuple(x) for x in live],
                      rounds=rounds, at=datetime.now(tz=SERVER_TZ).isoformat(timespec="seconds"))

    head = "、".join(stopped) if stopped else "AUTO-MAS 那边一个都没停到"
    farm = f"。{farm}" if farm else ""
    if not farm_ok:
        return False, f"刷声骸没结束{farm}。中继几分钟后会把鸣潮的脚本重新开起来，已交给我们这边去结束刷声骸。其余已停：{head}"
    if alive or live is None or live:
        left = []
        if alive:
            left.append("、".join(sorted({_ESTOP_LABELS.get(a, a) for a in alive})))
        if live is None:
            left.append("问不到 AUTO-MAS 还有没有任务在跑")
        elif live:
            left.append("AUTO-MAS 还记着有任务在跑：" + "、".join(label for _, label in live))
        return False, f"没停干净：{'；'.join(left)}。AUTO-MAS 那边停掉的：{head}。AUTO-MAS 会把被停掉的队列整队重跑，中继拦不住它；已交给我们这边跑紧急停止的脚本，它会先把中继停掉再停其余的{farm}"
    return True, f"已停一切：{head}；脚本和游戏都确认没了，AUTO-MAS 也没有在跑的任务了{farm}"


def _estop_echo_farm(state_dir, cfg=None) -> tuple[str, bool]:
    """End a running echo farm first, so the red button stops it for good."""
    from ark_relay.features import echofarm  # noqa: PLC0415
    from ark_relay.core.config import Config  # noqa: PLC0415
    try:
        active_cfg = cfg if cfg is not None else Config()
        if state_dir and getattr(active_cfg, "state_dir", None) != Path(state_dir):
            active_cfg = Config(state_dir=Path(state_dir)) if cfg is None else active_cfg
            if cfg is None:
                active_cfg.state_dir = Path(state_dir)
        note = echofarm.finish(active_cfg, "停止一切")
    except Exception as exc:
        log.exception("红按钮：结束刷声骸失败")
        return f"结束刷声骸时出错：{exc}", False
    return (f"刷声骸也停了：{note}" if note else ""), True
